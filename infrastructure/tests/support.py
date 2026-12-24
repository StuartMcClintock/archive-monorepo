"""Helpers for the tests: reading YAML without extra packages, merging Compose files, and a sandbox in which AWS cannot be reached."""
import copy
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

INFRASTRUCTURE = Path(__file__).resolve().parents[1]
REPOSITORY = INFRASTRUCTURE.parent
sys.path[:0] = [str(INFRASTRUCTURE / "scripts"), str(INFRASTRUCTURE / "host"), str(REPOSITORY / "images")]

try:
    import yaml
except ImportError:
    yaml = None
RUBY = shutil.which("ruby")   # part of macOS, and brings a YAML parser
CAN_READ_YAML = bool(yaml or RUBY)


def load_yaml(path):
    """CloudFormation tags such as !Ref are dropped, and their value is kept."""
    if yaml:
        class Loader(yaml.SafeLoader):
            pass

        def plain(loader, _suffix, node):
            if isinstance(node, yaml.ScalarNode):
                return loader.construct_scalar(node)
            build = loader.construct_sequence if isinstance(node, yaml.SequenceNode) else loader.construct_mapping
            return build(node, deep=True)
        Loader.add_multi_constructor("!", plain)
        return yaml.load(Path(path).read_text(), Loader)
    program = "t = File.read(ARGV[0]); puts JSON.generate(YAML.respond_to?(:unsafe_load) ? YAML.unsafe_load(t) : YAML.load(t))"
    return json.loads(subprocess.run([RUBY, "-ryaml", "-rjson", "-e", program, str(path)], capture_output=True, text=True, check=True).stdout)


# ---------------------------------------------------------------- Compose
def synthetic_pins(**changes):
    """The real pins.conf with invented digests, for tests only."""
    text = (REPOSITORY / "images/pins.conf").read_text()
    for number, name in enumerate(re.findall(r"(?m)^([A-Z0-9_]+)=", text), 1):
        value = changes.get(name, f"sha256:{number:064x}")
        text = re.sub(rf"(?m)^({name}=[^@\n]*)@.*$", rf"\g<1>@{value}", text)
    return text


def merged_compose(project, folder, variables):
    """Roughly what `docker compose config` prints for a project with its override. An approximation: Docker is not involved."""
    release = f"/opt/archival/releases/{project}/{'0' * 40}"
    base, extra = (_normal(load_yaml(path), f"{release}/{folder}", variables)
                   for path in (REPOSITORY / folder / "compose.yaml", INFRASTRUCTURE / "compose" / f"{project}.yaml"))
    return _merge(base, extra), release


def _fill(value, variables):
    if isinstance(value, dict):
        return {key: _fill(item, variables) for key, item in value.items()}
    if isinstance(value, list):
        return [_fill(item, variables) for item in value]
    if not isinstance(value, str):
        return value

    def replace(match):
        name, _, default = match.groups()
        if match.group(2) == ":?" and not variables.get(name):
            raise KeyError(name)
        return variables.get(name) or (default if match.group(2) == ":-" else "") or ""
    return re.sub(r"\$\{([A-Z0-9_]+)(?:(:-|:\?)([^}]*))?\}", replace, value)


def _normal(config, folder, variables):
    config = {key: value for key, value in _fill(config, variables).items() if not key.startswith("x-")}

    def absolute(path):
        return os.path.normpath(path if path.startswith("/") else f"{folder}/{path}")
    for service in config["services"].values():
        if isinstance(service.get("networks"), list):
            service["networks"] = dict.fromkeys(service["networks"])
        if "secrets" in service:
            service["secrets"] = [{"source": name} for name in service["secrets"]]
        mounts = []
        for mount in service.get("volumes", []):
            if isinstance(mount, str):
                source, target, *mode = mount.split(":")
                mount = {"type": "bind" if source[0] in "./" else "volume", "source": source, "target": target, "read_only": mode == ["ro"]}
            if mount["type"] == "bind":
                mount["source"] = absolute(mount["source"])
            mounts.append(mount)
        if mounts:
            service["volumes"] = mounts
    for secret in config.get("secrets", {}).values():
        secret["file"] = absolute(secret["file"])
    return config


def _merge(base, extra):
    result = copy.deepcopy(base)
    for key, value in extra.items():
        if key == "volumes" and isinstance(value, list):
            result[key] = list({mount["target"]: mount for mount in [*result.get(key, []), *value]}.values())
        elif isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _merge(result[key], value)
        elif isinstance(value, list) and isinstance(result.get(key), list):
            result[key] = result[key] + value
        else:
            result[key] = value
    return result


# ---------------------------------------------------------------- sandbox for ./infra
class Sandbox:
    """A copy of ./infra in a small Git repository of its own, with a PATH that has the fake aws and no real one.

    Three things keep it from reaching AWS, Docker or a network: PATH holds only the programs listed here, HOME is an empty folder without
    credentials, and the fake fails for every request that a test has not prepared.
    """
    TOOLS = ("basename cat cut date dirname git grep gzip head ls mkdir mktemp mv printf rm sed sleep sort tail tar touch tr uname wc").split()

    def __init__(self):
        self.root = Path(tempfile.mkdtemp(prefix="archival-test-")).resolve()
        self.bin, self.home, self.repository = self.root / "bin", self.root / "home", self.root / "repository"
        for folder in (self.bin, self.home, self.repository):
            folder.mkdir()
        for tool in self.TOOLS:
            real = shutil.which(tool)
            if not real:
                raise RuntimeError(f"{tool} is needed for these tests")
            # rm can be a protective wrapper that looks for the next rm on PATH. With the sandbox's PATH, it would find itself again.
            path = f"PATH={shlex.quote(os.environ['PATH'])} " if tool == "rm" else ""
            self._program(tool, f'#!/bin/sh\n{path}exec "{real}" "$@"\n')
        self._program("python3", f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
        self._program("aws", f'#!/bin/sh\nexec "{sys.executable}" "{INFRASTRUCTURE / "tests/fakes/aws"}" "$@"\n')
        self._program("session-manager-plugin", "#!/bin/sh\necho 1.2.936.0\n")
        self.answers, self.local = self.root / "answers.json", self.root / "local.env"
        self.environment = {
            "PATH": str(self.bin), "HOME": str(self.home), "TMPDIR": str(self.root), "INFRA_LOCAL_CONFIG": str(self.local), "INFRA_POLL_SECONDS": "0",
            "FAKE_AWS_ANSWERS": str(self.answers), "AWS_CONFIG_FILE": "/dev/null", "AWS_SHARED_CREDENTIALS_FILE": "/dev/null",
            "AWS_EC2_METADATA_DISABLED": "true", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
        }
        found = shutil.which("aws", path=self.environment["PATH"])
        if found != str(self.bin / "aws") or any(shutil.which(name, path=self.environment["PATH"]) for name in ("docker", "ssh", "curl")):
            raise RuntimeError("the sandbox is not closed, so no test may run")

    def _program(self, name, text):
        path = self.bin / name
        path.write_text(text)
        path.chmod(0o755)

    def copy_repository(self):
        shutil.copy(REPOSITORY / "infra", self.repository)
        shutil.copytree(INFRASTRUCTURE, self.repository / "infrastructure", ignore=shutil.ignore_patterns("local.env", "__pycache__"))
        (self.repository / "images").mkdir()
        shutil.copy(REPOSITORY / "images/pins.py", self.repository / "images")
        (self.repository / "images/pins.conf").write_text(synthetic_pins())
        for folder in ("curriculum-archival", "police-archival"):
            (self.repository / folder).mkdir()
            (self.repository / folder / "compose.yaml").write_text("name: synthetic\n")
        self.git("init", "--quiet")
        self.commit("synthetic")

    def git(self, *arguments):
        subprocess.run([str(self.bin / "git"), "-C", str(self.repository), "-c", "user.name=test", "-c", "user.email=test@example.invalid",
                        *arguments], env=self.environment, check=True, capture_output=True)

    def commit(self, message):
        self.git("add", "--all", "--force")
        self.git("commit", "--quiet", "--message", message)

    def infra(self, *arguments, answers=None, typed="", local="ACCOUNT_ID=111122223333\n"):
        self.answers.write_text(json.dumps(answers or {}))
        self.answers.with_suffix(".log").unlink(missing_ok=True)
        self.local.write_text(local)
        return subprocess.run(["/bin/bash", str(self.repository / "infra"), *arguments], env=self.environment, input=typed,
                              capture_output=True, text=True, timeout=120)

    def requests(self):
        log = self.answers.with_suffix(".log")
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def names(self):
        return [request["name"] for request in self.requests()]

    def remove(self):
        shutil.rmtree(self.root, ignore_errors=True)
