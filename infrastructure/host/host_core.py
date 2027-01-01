"""Decisions made on the EC2 host, kept apart from the code that acts on them.

Nothing here starts a program, opens a connection or writes a file, so the tests can cover it completely. Keep it that way.
"""
import json
import math
import re
from collections import Counter

PROJECTS = {
    "curriculum": {
        "folder": "curriculum-archival",
        "compose_name": "curriculum-archiver",
        "job_service": "agent",
        "build": ["egress-proxy", "browser", "converter", "agent", "registry", "test"],
        "pull": ["clamd"],
        "profiles": ["cli-openai", "cli-anthropic"],
        # Started by every "up". Verification fails if one is missing, because checks on running containers would not notice.
        "always": {"egress-proxy", "browser", "converter", "clamav-update", "clamd"},
        "secrets": {"agent": {"anthropic_api_key", "openai_api_key", "brave_api_key"}},
        # The only services that may join a network with a route out
        "internet": {"egress-proxy", "llm-proxy"},
        # Services that handle untrusted files, or tests, and must have no way out at all
        "offline": {"converter", "clamd", "test"},
    },
    "police": {
        "folder": "police-archival",
        "compose_name": "police-archive",
        "job_service": "collector",
        "verifier_service": "verifier",
        "wayback_service": "wayback",   # may run beside a collection
        "reviewer_service": "reviewer",   # may too
        "finder_service": "finder",   # searches for missing websites, apart from everything that collects
        "build": ["browser", "gateway", "collector", "processor", "test"],   # finder and lookup use the images of collector and gateway
        "pull": ["clamd"],
        "profiles": ["openai-api", "anthropic-api", "openai-cli", "anthropic-cli"],
        "always": {"browser", "gateway", "processor", "clamd"},
        "secrets": {"llm-openai-api": {"openai_api_key"}, "llm-anthropic-api": {"anthropic_api_key"},
                    "lookup": {"brave_api_key", "tavily_api_key", "exa_api_key", "youcom_api_key", "serper_api_key"},
                    "wayback": {"internet_archive_key"}},
        "internet": {"gateway", "lookup", "verifier", "wayback", "llm-openai-api", "llm-anthropic-api", "llm-openai-egress", "llm-anthropic-egress", "clamav-update"},
        "offline": {"processor", "clamd", "test"},
    },
}
VOLUME_LABEL = "archival-data"
# Police jobs with a route out and no gateway: network, user, and what they may read (True) or write.
ALONE = {
    "verifier": ("verify_egress", "10011:10011", {"/data/results": ("/srv/archival/police/finder/results", True), "/data/checks": ("/srv/archival/police/verifications", False)}),
    "wayback": ("wayback_egress", "10005:10005", {"/data/archive": ("/srv/archival/police/archive", True), "/data/reviews": ("/srv/archival/police/reviews", True), "/data/wayback": ("/srv/archival/police/wayback", False)}),
}


class Refused(Exception):
    """The operation is unsafe or the input is wrong. The message is for the operator."""


# ---------------------------------------------------------------- runtime
def parse_duration(text):
    """'6d', '2h', '90m' or '1h30m' in minutes."""
    match = re.fullmatch(r"(?:(\d{1,2})d)?(?:(\d{1,3})h)?(?:(\d{1,4})m)?", text or "")
    days, hours, minutes = (int(part or 0) for part in match.groups()) if match else (0, 0, 0)
    minutes += (days * 24 + hours) * 60
    if minutes < 1:
        raise Refused(f"not a duration: {text!r}. Use a form such as 6d, 2h, 90m or 1h30m")
    return minutes


def current_limit(extended, settings):
    """Seconds after boot at which the instance is off. Must agree with archival-autostop in cloudformation/main.yaml."""
    limit = settings["MAX_RUNTIME_MINUTES"] * 60
    digits = re.sub(r"[^0-9]", "", (extended or "")[:8])
    if digits:
        limit = int(digits)
    return min(limit, settings["MAX_EXTENDED_RUNTIME_MINUTES"] * 60)


def extend(extended, minutes, uptime, settings):
    limit = current_limit(extended, settings)
    if uptime >= limit - settings["STOP_GRACE_MINUTES"] * 60:
        raise Refused("too late to extend: the instance is already stopping. Start it again when it has stopped")
    wanted, cap = limit + minutes * 60, settings["MAX_EXTENDED_RUNTIME_MINUTES"] * 60
    if wanted > cap:
        raise Refused(f"at most {max(0, cap - limit) // 60} more minutes are possible, because MAX_EXTENDED_RUNTIME_MINUTES is "
                      f"{settings['MAX_EXTENDED_RUNTIME_MINUTES']}")
    return wanted


def merge_departments(old, sent):
    """The list with the departments of `sent` that it does not have yet behind its own, how many those are, and how many it had."""
    lists = []
    for text, where in ((old, "the list on the instance"), (sent, "the list that was sent")):
        head, found, body = text.partition("\ndepartments:\n")
        entries = re.split(r"(?m)^(?=  - id: )", body)
        ids = [match.group(1) for entry in entries[1:] if (match := re.match(r"  - id: [\"']?([a-z0-9-]+)[\"']?\n", entry))]
        if not found or not re.search(r"(?m)^schema_version: 1$", head) or len(ids) != len(entries) - 1 or not ids:
            raise Refused(f"{where} does not have the expected form: schema_version 1, then departments as the last part, each from '  - id:'")
        if re.search(r"(?m)^[^\s#]", body):
            raise Refused(f"{where} has something after its departments")
        if len(set(ids)) != len(ids):
            raise Refused(f"{where} has a department twice")
        lists.append(dict(zip(ids, entries[1:])))
    had, new = lists
    added = [entry.rstrip("\n") + "\n" for name, entry in new.items() if name not in had]
    return old.rstrip("\n") + "\n" + "".join(added), len(added), len(had)


def parse_settings(text):
    """KEY=value lines, as written by bootstrap. Whole numbers become integers."""
    values = {}
    for line in text.splitlines():
        if line.strip() and not line.startswith("#"):
            key, separator, value = line.partition("=")
            if not separator or not re.fullmatch(r"[A-Z][A-Z0-9_]*", key):
                raise Refused(f"invalid settings line: {line!r}")
            values[key] = int(value) if value.isdigit() else value
    return values


# ---------------------------------------------------------------- data volume
BLOCK = 4096


def never_written(data):
    """True if every block is all zeros or random, which is how AWS delivers new volumes. The tables of a file system are neither.

    4096 random bytes have an entropy of about 7.955 bits per byte, and rarely less than 7.93. Compressed files can come close, so
    this alone does not prove much: look at the places where a file system keeps its tables (see volume_samples).
    """
    for start in range(0, len(data), BLOCK):
        block = data[start:start + BLOCK]
        if any(block) and -sum(n / len(block) * math.log2(n / len(block)) for n in Counter(block).values()) < 7.9:
            return False
    return True


def volume_samples(size):
    """(offset, length) of the places to look at: both ends, and the start of the block groups of ext4, which are 128 MiB apart. Copies of
    its main tables are in groups 1, 3, 5, 7, 9, 25, 27, 49, 81 and 125, so a formatted volume is noticed even if its beginning is lost."""
    mib = 1024 * 1024
    groups = range(1, min(size // (128 * mib), 256))
    return [(0, 4 * mib), *((group * 128 * mib, 64 * 1024) for group in groups), (max(0, size - 4 * mib) // BLOCK * BLOCK, 4 * mib)]


def decide_volume(facts, may_initialize):
    """Return "mount" or "initialize", or refuse. Formatting needs every sign that the disk is new, and permission."""
    if facts["serial"] != facts["expected_serial"]:
        raise Refused(f"the device reports volume {facts['serial']!r}, not {facts['expected_serial']!r}")
    if facts["is_system_disk"]:
        raise Refused("the device is the system disk")
    if facts["type"] != "disk" or facts["children"]:
        raise Refused("the volume has partitions. The archive volume has a file system directly on the disk")
    if facts["mounted_at"]:
        raise Refused(f"the volume is already mounted at {', '.join(facts['mounted_at'])}")
    if facts["signatures"]:
        if facts["signatures"] == ["ext4"] and facts["label"] == VOLUME_LABEL:
            return "mount"
        raise Refused(f"the volume holds something else ({', '.join(facts['signatures'])}, label {facts['label']!r}). It was not changed")
    if not facts["looks_blank"]:
        raise Refused("the volume has no known file system, but holds something other than zeros or random filler. It was not changed")
    if not may_initialize:
        raise Refused("the volume is blank, but it was given as an existing archive volume, or this instance has used it before. It was not changed")
    return "initialize"


def check_marker(marker, entries, may_initialize):
    """After mounting: return "ok", or "write" if the marker file is still to be written."""
    if marker is not None:
        try:
            if json.loads(marker)["purpose"] == VOLUME_LABEL:
                return "ok"
        except (ValueError, KeyError, TypeError):
            pass
        raise Refused("the marker file on the volume is damaged. Look at the volume before using it")
    if may_initialize and not set(entries) - {"lost+found"}:
        return "write"
    raise Refused("the volume has files but no marker file, so it may not be an archive volume")


# ---------------------------------------------------------------- release archives
def check_members(members, project):
    """`members` are (name, kind) pairs, with kind "file", "dir" or anything else. Refuse what a tar file should not contain."""
    roots = (PROJECTS[project]["folder"], "images", "infrastructure/compose")
    if not members:
        raise Refused("the release is empty")
    for name, kind in members:
        parts = name.rstrip("/").split("/")
        if name.startswith("/") or ".." in parts or "" in parts or "\\" in name:
            raise Refused(f"unsafe path in the release: {name!r}")
        if kind not in ("file", "dir"):
            raise Refused(f"the release contains something other than files and folders: {name!r}")
        path = "/".join(parts)
        if not any(path == root or path.startswith(root + "/") or (kind == "dir" and root.startswith(path + "/")) for root in roots):
            raise Refused(f"unexpected path in the release: {name!r}")


# ---------------------------------------------------------------- what Compose is about to run
PINNED = r"[a-z0-9][a-z0-9._/-]{0,200}:[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}@sha256:[0-9a-f]{64}"


def external_images(service):
    """What a service takes from a registry: the image it runs, or the one that its Dockerfile builds on."""
    if service.get("build"):
        return [str(value) for name, value in ((service["build"].get("args") or {}).items()) if name.endswith("_IMAGE")]
    return [str(service.get("image") or "")]


def compose_problems(project, config, release, cpus):
    """Check the output of `docker compose config --format json`. An empty list means that the isolation is as designed."""
    rules, problems = PROJECTS[project], []
    services, networks = config.get("services") or {}, config.get("networks") or {}
    allowed = [release.rstrip("/") + "/", f"/srv/archival/{project}/", f"/etc/archival/{project}/"]

    def inside(path):
        return ".." not in path.split("/") and any((path + "/").startswith(root) for root in allowed)

    if config.get("name") != rules["compose_name"]:
        problems.append(f"the Compose project is named {config.get('name')!r}, not {rules['compose_name']!r}")
    if not services:
        problems.append("no services are defined")
    for name in sorted(rules["offline"] - set(services)):
        problems.append(f"{name}: missing")
    for name, service in sorted(services.items()):
        def bad(text, name=name):
            problems.append(f"{name}: {text}")

        images = external_images(service)
        if not images or not all(re.fullmatch(PINNED, image, re.ASCII) for image in images):
            bad(f"uses an image that is not pinned by digest: {', '.join(images) or 'unknown'}")
        for key in ("privileged", "cap_add", "devices", "device_cgroup_rules", "ports", "extra_hosts", "volumes_from", "external_links", "links",
                    "group_add", "gpus", "credential_spec", "use_api_socket"):
            if service.get(key):
                bad(f"{key} is not allowed")
        for key in ("pid", "ipc", "uts", "userns_mode", "cgroup", "network_mode"):
            if service.get(key) not in (None, "", "none", "private"):
                bad(f"{key}: {service[key]} is not allowed")
        if not service.get("read_only"):
            bad("the root file system is writable")
        if [str(c).upper() for c in service.get("cap_drop") or []] != ["ALL"]:
            bad("capabilities are not dropped")
        options = [str(option).replace("=", ":") for option in service.get("security_opt") or []]
        if not {"no-new-privileges:true", "no-new-privileges"} & set(options):
            bad("no-new-privileges is not set")
        if any(option.endswith(":unconfined") or option.startswith("label:disable") for option in options):
            bad("a security profile is turned off")
        if not service.get("mem_limit"):
            bad("no memory limit")
        if float(service.get("cpus") or 0) > cpus:
            bad(f"asks for {service['cpus']} CPUs, and the host has {cpus}")
        if service.get("restart") in ("always", "unless-stopped"):
            bad(f"restart: {service['restart']} would start it again after a reboot")
        for mount in service.get("volumes") or []:
            source = str(mount.get("source") or "")
            if mount.get("type") == "bind" and not inside(source):
                bad(f"mounts {source} from the host")
            elif mount.get("type") not in ("bind", "volume", "tmpfs"):
                bad(f"uses a mount of type {mount.get('type')}")
        extra = {secret.get("source") for secret in service.get("secrets") or []} - rules["secrets"].get(name, set())
        if extra:
            bad(f"must not have the secrets {', '.join(sorted(extra))}")
        for variable, value in (service.get("environment") or {}).items():
            if value and re.search(r"^AWS_|_API_KEY$|TOKEN$|SECRET|PASSWORD", variable):
                bad(f"the variable {variable} looks like a credential")
        joined = [] if service.get("network_mode") == "none" else list(service.get("networks") or {"default": None})
        if project == "police" and name in ALONE:
            network, user, expected = ALONE[name]
            if joined != [network] or any(network in (other.get("networks") or {}) for peer, other in services.items() if peer != name):
                bad("needs a network of its own")
            expected = {**expected, "/config/deployment-attestation.yaml": ("/etc/archival/police/deployment-attestation.yaml", True),
                        "/config/collection.yaml": (release.rstrip("/") + "/police-archival/config/collection.yaml", True)}
            actual = {m["target"]: (m.get("source"), bool(m.get("read_only"))) for m in service.get("volumes", [])}
            if actual != expected or service.get("user") != user:
                bad("has unexpected mounts or another user")
        if project == "police" and name == "reviewer":
            writable = {mount["target"] for mount in service.get("volumes") or [] if not mount.get("read_only")}
            if joined != ["review_llm_internal"] or writable != {"/data/reviews"}:
                bad("may reach only the model services, and write only its verdicts")
        exits = [network for network in joined if not (networks.get(network) or {}).get("internal")]
        if exits and name not in rules["internet"]:
            bad(f"has a route out through {', '.join(exits)}")
        if name in rules["offline"]:
            for other in sorted(rules["internet"]):
                shared = set(joined) & set((services.get(other) or {}).get("networks") or {})
                if shared:
                    bad(f"shares the network {', '.join(sorted(shared))} with {other}")
    for name, network in networks.items():
        if (network or {}).get("external") or (network or {}).get("driver") not in (None, "", "bridge"):
            problems.append(f"network {name}: only ordinary networks of this project are allowed")
    for name, volume in (config.get("volumes") or {}).items():
        options = (volume or {}).get("driver_opts") or {}
        device = options.get("device", "")
        if (volume or {}).get("external") or (device and options.get("type") != "tmpfs" and not inside(device)):
            problems.append(f"volume {name}: uses {device or 'storage of another project'}")
    for name, secret in (config.get("secrets") or {}).items():
        if not str((secret or {}).get("file", "")).startswith(f"/etc/archival/{project}/secrets/"):
            problems.append(f"secret {name}: is not read from /etc/archival/{project}/secrets/")
    return problems


def container_problems(details):
    """The same idea for running containers, from `docker inspect`: what Docker applied, not what was asked for."""
    problems = []
    for item in details:
        host, name = item["HostConfig"], item["Name"].lstrip("/")
        options = [str(option).replace("=", ":") for option in host.get("SecurityOpt") or []]
        checks = {
            "is privileged": host.get("Privileged"),
            "has a writable root file system": not host.get("ReadonlyRootfs"),
            "keeps capabilities": "ALL" not in [str(c).upper() for c in host.get("CapDrop") or []] or host.get("CapAdd"),
            "can gain privileges": not {"no-new-privileges:true", "no-new-privileges"} & set(options),
            "has no memory limit": not host.get("Memory"),
            "publishes a port": any(((item.get("NetworkSettings") or {}).get("Ports") or {}).values()) or host.get("PortBindings"),
            "shares a namespace with the host": "host" in (host.get("NetworkMode"), host.get("PidMode"), host.get("IpcMode"), host.get("UTSMode")),
            "runs as root": (item.get("Config") or {}).get("User", "").split(":")[0] in ("", "0", "root"),
            "can use the Docker socket": any("docker.sock" in str(mount.get("Source")) for mount in item.get("Mounts") or []),
        }
        problems += [f"{name} {text}" for text, wrong in checks.items() if wrong]
    return problems


def configured_profile(project, settings):
    """The police model broker that compose.env selects, such as "openai-cli", or None if it selects none."""
    chosen = [settings.get(f"ARCHIVE_LLM_{name}") or "" for name in ("PROVIDER", "BACKEND")]
    if project != "police" or not any(chosen):
        return None
    if "-".join(chosen) not in PROJECTS[project]["profiles"]:
        raise Refused(f"ARCHIVE_LLM_PROVIDER={chosen[0]} and ARCHIVE_LLM_BACKEND={chosen[1]} are not a valid choice: sudo archival edit police env")
    return "-".join(chosen)


EFFORTS = ("low", "medium", "high", "xhigh", "max")


def parse_models(text):
    """The default name or None, and {name: ARCHIVE_LLM_ values}, from templates/police-models.conf."""
    default, models = None, {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, separator, value = (part.strip() for part in line.partition("="))
        words = value.split()
        if separator and name == "default" and len(words) < 2:
            default = value or None
            continue
        if not separator or not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,39}", name) or name in models:
            raise Refused(f"models: each line needs its own name, as in: name = provider backend model effort. Not: {line!r}")
        if len(words) not in (3, 4) or "-".join(words[:2]) not in PROJECTS["police"]["profiles"]:
            raise Refused(f"models: {name} needs a provider (anthropic, openai), a backend (cli, api) and a model. Not: {value!r}")
        effort = words[3] if len(words) == 4 else ""
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]{0,199}", words[2]) or effort not in ("", *EFFORTS):
            raise Refused(f"models: {name} has an invalid model or effort ({', '.join(EFFORTS)}): {value!r}")
        models[name] = dict(zip(("ARCHIVE_LLM_PROVIDER", "ARCHIVE_LLM_BACKEND", "ARCHIVE_LLM_MODEL", "ARCHIVE_LLM_EFFORT"), (*words[:3], effort)))
    if default and default not in models:
        raise Refused(f"models: the default {default!r} is not in the list")
    return default, models


# ---------------------------------------------------------------- states
def readiness(bootstrap, release, built, tested, verified, authorized):
    """The states after "Systems Manager is connected". Each needs the ones it builds on, and only for the current release."""
    done = bootstrap == "succeeded"
    deployed = done and bool(release)
    ready = deployed and built == release
    checked = ready and verified == release
    return {
        "bootstrap completed": done,
        "application deployed": deployed,
        "ready for synthetic tests": ready,
        "synthetic tests passed": ready and tested == release,
        "isolation checks passed": checked,
        "live collection authorized by you": checked and tested == release and authorized == release,
    }


def printable(text):
    """Logs can hold text from websites. Remove control characters, which could take over the terminal that shows them."""
    return "".join(c if c in "\n\t" or (c.isprintable() and not 0x7f <= ord(c) < 0xa0) else "\ufffd" for c in text)
