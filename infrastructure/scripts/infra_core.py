"""Decisions and text for the ./infra commands, kept apart from the scripts that call AWS.

Reads files and standard input, writes standard output (and one folder of request files for `send-artifact`). It never starts a program
or opens a connection, so the tests can cover it completely. Keep it that way. Python 3.9 or later, standard library only.
"""
import argparse
import base64
import hashlib
import json
import re
import sys
from pathlib import Path


class Problem(Exception):
    """The message is for the operator."""


# ---------------------------------------------------------------- settings
NUMBER = r"[0-9]{1,6}"
PRICE = r"[0-9]{1,4}(\.[0-9]{1,6})?"
SETTINGS = {
    "PROFILE": r"[A-Za-z0-9_.-]{1,64}", "REGION": r"[a-z]{2}(-[a-z]+)+-[0-9]", "HOME_REGION": r"[a-z]{2}(-[a-z]+)+-[0-9]",
    "ACCOUNT_ID": r"([0-9]{12})?", "STACK_NAME": r"[A-Za-z][A-Za-z0-9-]{0,99}", "ENVIRONMENT": r"[a-z][a-z0-9-]{0,19}",
    "INSTANCE_TYPE": r"[a-z][a-z0-9-]*\.[a-z0-9-]+", "ROOT_VOLUME_GIB": NUMBER, "DATA_VOLUME_GIB": NUMBER,
    "IMAGE_PARAMETER": r"/aws/service/[A-Za-z0-9/._-]+", "IMAGE_OWNER": r"[0-9]{12}",
    "AVAILABILITY_ZONE": r"([a-z]{2}(-[a-z]+)+-[0-9][a-z])?", "EXISTING_DATA_VOLUME_ID": r"(vol-[0-9a-f]{8,17})?",
    "NETWORK_MODE": r"dedicated|existing", "VPC_CIDR": r"10\.[0-9]{1,3}\.[0-9]{1,3}\.0/24",
    "EXISTING_VPC_ID": r"(vpc-[0-9a-f]{8,17})?", "EXISTING_SUBNET_ID": r"(subnet-[0-9a-f]{8,17})?",
    "MAX_RUNTIME_MINUTES": NUMBER, "MAX_EXTENDED_RUNTIME_MINUTES": NUMBER, "STOP_GRACE_MINUTES": NUMBER,
    "CONTAINER_MEMORY_PERCENT": NUMBER, "MIN_FREE_DISK_MIB": NUMBER,
    "PROJECTS": r"(curriculum|police)(,(curriculum|police))?", "DEPLOY_REF": r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}",
    "PRICE_INSTANCE_HOUR": PRICE, "PRICE_PUBLIC_IPV4_HOUR": PRICE, "PRICE_GP3_GIB_MONTH": PRICE,
}
LIMITS = {"ROOT_VOLUME_GIB": (16, 500), "DATA_VOLUME_GIB": (10, 2000), "MAX_RUNTIME_MINUTES": (30, 1440), "MAX_EXTENDED_RUNTIME_MINUTES": (30, 14400),
          "STOP_GRACE_MINUTES": (1, 60), "CONTAINER_MEMORY_PERCENT": (30, 95), "MIN_FREE_DISK_MIB": (256, 100000)}


def read_settings(path):
    values = {}
    for number, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip() or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        where = f"{Path(path).name}, line {number}"
        if not separator or key not in SETTINGS:
            raise Problem(f"{where}: {key.strip()!r} is not a setting. The form is KEY=value")
        if key in values:
            raise Problem(f"{where}: {key} is set twice")
        value = value.rstrip()
        if not re.fullmatch(SETTINGS[key], value, re.ASCII):
            raise Problem(f"{where}: {key} has an invalid value: {value!r}")
        values[key] = value
    return values


def load_settings(defaults, local=None):
    values = read_settings(defaults)
    missing = set(SETTINGS) - set(values)
    if missing:
        raise Problem(f"defaults.env lacks {', '.join(sorted(missing))}")
    if local and Path(local).exists():
        values.update(read_settings(local))
    if values["REGION"] != values["HOME_REGION"]:
        raise Problem(f"REGION is {values['REGION']}, but this account may only use HOME_REGION, {values['HOME_REGION']}")
    for key, (low, high) in LIMITS.items():
        if not low <= int(values[key]) <= high:
            raise Problem(f"{key} must be between {low} and {high}")
    runtime, cap, grace = (int(values[k]) for k in ("MAX_RUNTIME_MINUTES", "MAX_EXTENDED_RUNTIME_MINUTES", "STOP_GRACE_MINUTES"))
    if not grace < runtime <= cap:
        raise Problem("the runtime settings must satisfy STOP_GRACE_MINUTES < MAX_RUNTIME_MINUTES <= MAX_EXTENDED_RUNTIME_MINUTES")
    if values["NETWORK_MODE"] == "existing" and not (values["EXISTING_VPC_ID"] and values["EXISTING_SUBNET_ID"]):
        raise Problem("NETWORK_MODE=existing needs EXISTING_VPC_ID and EXISTING_SUBNET_ID")
    if any(int(part) > 255 for part in values["VPC_CIDR"].split("/")[0].split(".")):
        raise Problem("VPC_CIDR is not a valid address range")
    return values


# ---------------------------------------------------------------- the stack
TAGS = {"Project": "archival", "Purpose": "archival-collection-host", "ManagedBy": "archive-monorepo-infrastructure"}
PARAMETERS = {   # template parameter: setting
    "Environment": "ENVIRONMENT", "InstanceType": "INSTANCE_TYPE", "RootVolumeGiB": "ROOT_VOLUME_GIB", "DataVolumeGiB": "DATA_VOLUME_GIB",
    "ExistingDataVolumeId": "EXISTING_DATA_VOLUME_ID", "NetworkMode": "NETWORK_MODE", "VpcCidr": "VPC_CIDR", "ExistingVpcId": "EXISTING_VPC_ID",
    "ExistingSubnetId": "EXISTING_SUBNET_ID", "MaxRuntimeMinutes": "MAX_RUNTIME_MINUTES",
    "MaxExtendedRuntimeMinutes": "MAX_EXTENDED_RUNTIME_MINUTES", "StopGraceMinutes": "STOP_GRACE_MINUTES",
}
LOOKED_UP = ("ImageId", "RootDeviceName", "AvailabilityZone")
# An update may change these two. Anything else would replace the instance, or have no effect on an instance that exists.
UPDATABLE = ("InstanceType", "DataVolumeGiB")
OUTPUTS = {"InstanceId": r"i-[0-9a-f]{8,17}", "DataVolumeId": r"vol-[0-9a-f]{8,17}", "DataVolumeCreatedByStack": r"yes|no",
           "AvailabilityZone": r"[a-z0-9-]+", "VpcId": r"vpc-[0-9a-f]{8,17}", "SecurityGroupId": r"sg-[0-9a-f]{8,17}",
           "InstanceRoleName": r"[A-Za-z0-9+=,.@_-]+", "ImageId": r"ami-[0-9a-f]{8,17}"}


def stack_state(status):
    """absent, empty (only a change set was ever made), ready, busy or broken."""
    if status in ("ABSENT", "DELETE_COMPLETE"):
        return "absent"
    if status == "REVIEW_IN_PROGRESS":
        return "empty"
    if status in ("CREATE_COMPLETE", "UPDATE_COMPLETE", "UPDATE_ROLLBACK_COMPLETE"):
        return "ready"
    return "busy" if status.endswith("_IN_PROGRESS") else "broken"


def change_set_request(settings, name, kind, found, template):
    if kind == "CREATE":
        parameters = [{"ParameterKey": key, "ParameterValue": settings[setting]} for key, setting in PARAMETERS.items()]
        parameters += [{"ParameterKey": key, "ParameterValue": found[key]} for key in LOOKED_UP]
    else:
        parameters = [{"ParameterKey": key, **({"ParameterValue": settings[PARAMETERS[key]]} if key in UPDATABLE else {"UsePreviousValue": True})}
                      for key in (*PARAMETERS, *LOOKED_UP)]
    return {"StackName": settings["STACK_NAME"], "ChangeSetName": name, "ChangeSetType": kind, "TemplateBody": template,
            "Capabilities": ["CAPABILITY_IAM"], "Parameters": parameters,
            "Tags": [{"Key": key, "Value": value} for key, value in {**TAGS, "Environment": settings["ENVIRONMENT"]}.items()]}


def _only_restarts(item):
    """CloudFormation calls a new instance type a "conditional" replacement: it replaces only instances without an EBS root disk, and ours
    has one. The volume attachment is then listed as well, because it refers to the instance."""
    details = item.get("Details") or []
    if item["LogicalResourceId"] == "Instance":
        return bool(details) and all(detail.get("Target", {}).get("Name") == "InstanceType" for detail in details)
    if item["LogicalResourceId"] == "DataVolumeAttachment":
        return bool(details) and all(detail.get("ChangeSource") == "ResourceReference" and detail.get("CausingEntity") == "Instance" for detail in details)
    return False


def review_changes(change_set, kind):
    """Lines that describe a change set, and the reasons not to execute it."""
    lines, problems = [], []
    for change in change_set.get("Changes") or []:
        item = change["ResourceChange"]
        action, name, replaced = item["Action"], item["LogicalResourceId"], item.get("Replacement", "")
        if replaced == "Conditional" and _only_restarts(item):
            replaced, note = "False", "  the instance restarts"
        else:
            note = {"True": "  REPLACED", "Conditional": "  possibly REPLACED"}.get(replaced, "")
        lines.append(f"  {action:<7} {name:<22} {item['ResourceType']}{note}")
        if kind == "CREATE" and action != "Add":
            problems.append(f"{name}: a new stack should only add resources")
        if kind == "UPDATE" and (action != "Modify" or replaced not in ("", "False")):
            problems.append(f"{name}: {action.lower()}{note.lower()}. Updates must keep every resource. To replace the instance, use destroy and provision")
    if not lines:
        problems.append("it contains no changes")
    return lines, problems


def stack_outputs(described):
    values = {item["OutputKey"]: item["OutputValue"] for item in described["Stacks"][0].get("Outputs") or []}
    wrong = [key for key, pattern in OUTPUTS.items() if not re.fullmatch(pattern, values.get(key, ""))]
    if wrong:
        raise Problem(f"the stack does not report {', '.join(wrong)}. It may be unfinished, or not created by this repository")
    return {key: values[key] for key in OUTPUTS}


def keeps_data_volume(template):
    """Whether deleting a stack with this template (its text, as deployed) leaves the data volume."""
    match = re.search(r"^  DataVolume:\n((?:    .*\n|\s*\n|  +#.*\n)*)", template, re.M)
    return bool(match and re.search(r"^    DeletionPolicy: (Retain|RetainExceptOnCreate)\s*$", match.group(1), re.M))


def check_image(described, settings):
    images = described.get("Images") or []
    if len(images) != 1:
        raise Problem("the Ubuntu image was not found")
    image = images[0]
    expected = {"OwnerId": settings["IMAGE_OWNER"], "Architecture": "x86_64", "State": "available", "RootDeviceType": "ebs"}
    for key, value in expected.items():
        if image.get(key) != value:
            raise Problem(f"the image has {key} {image.get(key)!r}, not {value!r}. It was not used")
    if "ubuntu" not in image.get("Name", "") or "24.04" not in image.get("Name", ""):
        raise Problem(f"the image is not Ubuntu 24.04: {image.get('Name')!r}")
    root = [m["Ebs"]["VolumeSize"] for m in image.get("BlockDeviceMappings") or [] if m.get("DeviceName") == image["RootDeviceName"] and "Ebs" in m]
    if root and root[0] > int(settings["ROOT_VOLUME_GIB"]):
        raise Problem(f"the image needs a root volume of at least {root[0]} GiB")
    return image


def check_existing_volume(described):
    volumes = described.get("Volumes") or []
    if len(volumes) != 1:
        raise Problem("EXISTING_DATA_VOLUME_ID does not name exactly one volume")
    volume = volumes[0]
    tags = {tag["Key"]: tag["Value"] for tag in volume.get("Tags") or []}
    if tags.get("ManagedBy") != TAGS["ManagedBy"] or tags.get("Purpose") != "archive-data":
        raise Problem(f"{volume['VolumeId']} is not tagged as an archive volume of this repository")
    if not volume.get("Encrypted"):
        raise Problem(f"{volume['VolumeId']} is not encrypted")
    if volume["State"] != "available":
        raise Problem(f"{volume['VolumeId']} is {volume['State']}. It must not be attached to anything")
    return volume


# ---------------------------------------------------------------- cost
def estimate(settings):
    price = {key: float(settings[f"PRICE_{key}"]) for key in ("INSTANCE_HOUR", "PUBLIC_IPV4_HOUR", "GP3_GIB_MONTH")}
    root, data = int(settings["ROOT_VOLUME_GIB"]), int(settings["DATA_VOLUME_GIB"])
    hourly = price["INSTANCE_HOUR"] + price["PUBLIC_IPV4_HOUR"]
    hours = int(settings["MAX_RUNTIME_MINUTES"]) / 60
    monthly = (root + data) * price["GP3_GIB_MONTH"]
    return "\n".join([
        "Estimate (not a quote; prices are the unverified PRICE_ settings, without tax, and credits are not considered)",
        f"  while running   ${hourly:.4f} per hour: {settings['INSTANCE_TYPE']} ${price['INSTANCE_HOUR']}, public IPv4 address ${price['PUBLIC_IPV4_HOUR']}",
        f"  one full start  ${hourly * hours:.2f} for {hours:g} hours",
        f"  always          ${monthly:.2f} per month for {root + data} GiB of gp3 storage, also while stopped",
        f"  after destroy   ${data * price['GP3_GIB_MONTH']:.2f} per month for the kept {data} GiB data volume, until you delete it",
        f"  example month   ${monthly + 20 * hourly * hours:.2f} with 20 full starts",
        f"  if never stopped ${monthly + 730 * hourly:.2f} per month, which the automatic stop should prevent",
        "  not included    data sent to the internet beyond the free allowance, and everything that model providers bill",
    ])


def bill(answer):
    """Split a Cost Explorer answer, grouped by RECORD_TYPE and SERVICE, into usage and credits."""
    usage, credits, other = {}, 0.0, {}
    for period in answer.get("ResultsByTime") or []:
        for group in period.get("Groups") or []:
            kind, service = group["Keys"]
            amount = float(group["Metrics"]["UnblendedCost"]["Amount"])
            if kind == "Credit":
                credits += amount
            elif kind == "Usage":
                usage[service] = usage.get(service, 0.0) + amount
            else:
                other[kind] = other.get(kind, 0.0) + amount
    total = sum(usage.values())
    lines = ["Usage charges before credits:"]
    lines += [f"  ${amount:9.2f}  {service}" for service, amount in sorted(usage.items(), key=lambda pair: -pair[1]) if abs(amount) >= 0.005]
    lines += [f"  ${total:9.2f}  total usage", f"  ${credits:9.2f}  promotional credits applied"]
    lines += [f"  ${amount:9.2f}  {kind}" for kind, amount in sorted(other.items())]
    lines.append(f"  ${total + credits + sum(other.values()):9.2f}  out of pocket so far")
    return "\n".join(lines)


# ---------------------------------------------------------------- deployment
FOLDERS = {"curriculum": ["curriculum-archival", "images", "infrastructure/compose"], "police": ["police-archival", "images", "infrastructure/compose"],
           "host": ["infrastructure/host"]}
PRIVATE = [
    r"(^|/)\.env($|\.(?!example$))", r"(^|/)secrets/(?!README\.md$)", r"(^|/)(\.aws|\.ssh|\.codex|\.claude|\.git|\.venv|venv|vendor|__pycache__|node_modules)(/|$)",
    r"\.(pem|key|p12|pfx|sqlite|sqlite3|db|pyc)$", r"(^|/)(id_(rsa|dsa|ecdsa|ed25519)|credentials|\.netrc|\.DS_Store|auth\.json)$",
    r"^[^/]+/data/(?!curated/)", r"(^|/)(quarantine|archive)/", r"(^|/)config/(local\.(toml|env)|departments\.yaml|deployment-attestation\.yaml)$",
]


def check_tree(listing, project):
    """`listing` is `git ls-tree -r -z`. Return the number of files, or refuse files that must never leave the Mac."""
    files = 0
    for entry in filter(None, listing.split("\0")):
        details, path = entry.split("\t", 1)
        mode = details.split()[0]
        if mode not in ("100644", "100755"):
            raise Problem(f"{path} is a link or submodule, which a release must not contain")
        if not any(path.startswith(folder + "/") for folder in FOLDERS[project]):
            raise Problem(f"unexpected path: {path}")
        if any(re.search(pattern, path) for pattern in PRIVATE):
            raise Problem(f"{path} looks like a secret, archive data or a local file, but is tracked by Git. Nothing was sent")
        files += 1
    if not files:
        raise Problem(f"the commit has no files in {', '.join(FOLDERS[project])}. Commit them first")
    return files


def command_request(instance, comment, script, seconds):
    """Input for `aws ssm send-command`. The script and its output stay in the account's command history for 30 days."""
    if "{{" in script:
        raise Problem("Systems Manager would replace text in double braces")
    return {"DocumentName": "AWS-RunShellScript", "InstanceIds": [instance], "Comment": comment[:100], "TimeoutSeconds": 120,
            "Parameters": {"commands": script.splitlines(), "executionTimeout": [str(seconds)]}}


PART = 20_000   # characters, well below the size limit of a request


def artifact_requests(instance, data):
    """Requests that write an artifact to the instance in parts, and its checksum. Base64 needs no quoting."""
    digest, text = hashlib.sha256(data).hexdigest(), base64.b64encode(data).decode()
    parts = [text[i:i + PART] for i in range(0, len(text), PART)]
    folder = f"/var/lib/archival/incoming/{digest}"
    requests = []
    for number, part in enumerate(parts, 1):
        first = f"rm -rf {folder}\n" if number == 1 else ""
        script = f"set -eu\numask 077\n{first}mkdir -p {folder}\nprintf %s '{part}' > {folder}/{number:04d}.part\n"
        requests.append(command_request(instance, f"archival: part {number} of {len(parts)}", script, 60))
    return digest, requests


# ---------------------------------------------------------------- command line for the scripts
def _get(document, path):
    for part in path.split("."):
        document = document[int(part)] if isinstance(document, list) else document[part]
    return document


def main(arguments=None):
    parser = argparse.ArgumentParser(description="Used by the scripts in this folder.")
    commands = parser.add_subparsers(dest="command", required=True)

    def add(name, *names):
        command = commands.add_parser(name)
        for argument in names:
            command.add_argument(argument)
    add("settings", "defaults", "local")
    add("get", "path", "--default")
    add("stack-state", "status")
    add("change-set", "defaults", "local", "name", "kind", "template", "image", "device", "zone")
    add("review", "kind")
    add("outputs")
    add("keeps-data")
    add("check-image", "defaults", "local")
    add("check-volume")
    add("estimate", "defaults", "local")
    add("bill")
    add("check-tree", "project")
    add("command", "instance", "comment", "seconds")
    add("artifact", "instance", "file", "folder")
    args = parser.parse_args(arguments)

    def document():
        try:
            return json.load(sys.stdin)
        except ValueError:
            raise Problem("AWS CLI returned something that is not JSON") from None

    if args.command == "settings":
        print("\n".join(f"{key}={value}" for key, value in load_settings(args.defaults, args.local).items()))
    elif args.command == "get":
        try:
            value = _get(document(), args.path)
        except (KeyError, IndexError, TypeError, ValueError):
            if args.default is None:
                raise Problem(f"the answer from AWS has no {args.path}") from None
            value = args.default
        print("\n".join(map(str, value)) if isinstance(value, list) else value)
    elif args.command == "stack-state":
        print(stack_state(args.status))
    elif args.command == "change-set":
        found = {"ImageId": args.image, "RootDeviceName": args.device, "AvailabilityZone": args.zone}
        print(json.dumps(change_set_request(load_settings(args.defaults, args.local), args.name, args.kind, found, Path(args.template).read_text())))
    elif args.command == "review":
        lines, problems = review_changes(document(), args.kind)
        print("\n".join(lines))
        if problems:
            raise Problem("this change set must not be executed:\n  " + "\n  ".join(problems))
    elif args.command == "outputs":
        print("\n".join(f"{key}={value}" for key, value in stack_outputs(document()).items()))
    elif args.command == "keeps-data":
        if not keeps_data_volume(str(document().get("TemplateBody", ""))):
            raise Problem("the deployed stack does not say that it keeps the data volume. Nothing was deleted")
    elif args.command == "check-image":
        image = check_image(document(), load_settings(args.defaults, args.local))
        print(f"{image['RootDeviceName']} {image['Name']}")
    elif args.command == "check-volume":
        volume = check_existing_volume(document())
        print(volume["AvailabilityZone"])
    elif args.command == "estimate":
        print(estimate(load_settings(args.defaults, args.local)))
    elif args.command == "bill":
        print(bill(document()))
    elif args.command == "check-tree":
        print(check_tree(sys.stdin.buffer.read().decode("utf-8", "surrogateescape"), args.project))
    elif args.command == "command":
        print(json.dumps(command_request(args.instance, args.comment, sys.stdin.read(), args.seconds)))
    elif args.command == "artifact":
        digest, requests = artifact_requests(args.instance, Path(args.file).read_bytes())
        for number, request in enumerate(requests, 1):
            (Path(args.folder) / f"part-{number:04d}.json").write_text(json.dumps(request))
        print(f"{digest} {len(requests)}")


if __name__ == "__main__":
    try:
        main()
    except (Problem, OSError) as problem:
        sys.exit(f"error: {problem}")
