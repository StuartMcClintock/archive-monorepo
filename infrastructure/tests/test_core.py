"""Tests of the decisions in infra_core.py and host_core.py. They use synthetic values only, and start no program."""
import copy
import json
import random
import re
import tempfile
import zlib
import unittest
from pathlib import Path

from .support import INFRASTRUCTURE

import data_volume
import host_core
import infra_core

DEFAULTS = INFRASTRUCTURE / "config/defaults.env"
LIMITS = {"MAX_RUNTIME_MINUTES": 240, "MAX_EXTENDED_RUNTIME_MINUTES": 720, "STOP_GRACE_MINUTES": 15}


class SettingsTests(unittest.TestCase):
    def load(self, text):
        with tempfile.TemporaryDirectory() as folder:
            local = Path(folder) / "local.env"
            local.write_text(text)
            return infra_core.load_settings(DEFAULTS, local)

    def refuse(self, text, message):
        with self.assertRaisesRegex(infra_core.Problem, message):
            self.load(text)

    def test_defaults(self):
        settings = infra_core.load_settings(DEFAULTS)
        self.assertEqual((settings["REGION"], settings["PROFILE"], settings["INSTANCE_TYPE"], settings["MAX_RUNTIME_MINUTES"]),
                         ("us-east-2", "archival", "m7i-flex.large", "240"))
        self.assertEqual(settings["ACCOUNT_ID"], "", "no account may be stored in Git")

    def test_local_values_win(self):
        self.assertEqual(self.load("# note\n\nACCOUNT_ID=111122223333\nMAX_RUNTIME_MINUTES=60\n")["MAX_RUNTIME_MINUTES"], "60")

    def test_wrong_values_are_refused(self):
        self.refuse("REGION=us-east-1\n", "HOME_REGION")
        self.refuse("REGION=ohio\n", "invalid value")
        self.refuse("ACCOUNT_ID=1234\n", "invalid value")
        self.refuse("ACOUNT_ID=111122223333\n", "not a setting")
        self.refuse("ACCOUNT_ID=111122223333\nACCOUNT_ID=111122223333\n", "set twice")
        self.refuse("MAX_RUNTIME_MINUTES=9999\n", "between")
        self.assertEqual(self.load("MAX_EXTENDED_RUNTIME_MINUTES=14400\n")["MAX_EXTENDED_RUNTIME_MINUTES"], "14400")
        self.refuse("MAX_EXTENDED_RUNTIME_MINUTES=14401\n", "between")
        self.refuse("MAX_RUNTIME_MINUTES=800\n", "MAX_EXTENDED")
        self.refuse("MAX_RUNTIME_MINUTES=30\nSTOP_GRACE_MINUTES=45\n", "STOP_GRACE")
        self.refuse("DATA_VOLUME_GIB=1\n", "between")
        self.refuse("NETWORK_MODE=existing\n", "EXISTING_VPC_ID")
        self.refuse("VPC_CIDR=10.999.0.0/24\n", "VPC_CIDR")
        self.refuse("PYTHON_IMAGE=python:3.12\n", "is not a setting")   # images come only from images/pins.conf

    def test_values_cannot_run_commands(self):
        for value in ("$(touch /tmp/x)", "`id`", "a;b", "a b", "'a'", "a\\", "é"):
            self.refuse(f"STACK_NAME={value}\n", "invalid value")


class StackTests(unittest.TestCase):
    OUTPUTS = {"InstanceId": "i-0123456789abcdef0", "DataVolumeId": "vol-0123456789abcdef0", "DataVolumeCreatedByStack": "yes",
               "AvailabilityZone": "us-east-2a", "VpcId": "vpc-0123456789abcdef0", "SecurityGroupId": "sg-0123456789abcdef0",
               "InstanceRoleName": "archival-mvp-InstanceRole-ABC", "ImageId": "ami-0123456789abcdef0"}

    def described(self, **changes):
        values = {**self.OUTPUTS, **changes}
        return {"Stacks": [{"Outputs": [{"OutputKey": k, "OutputValue": v} for k, v in values.items() if v is not None]}]}

    def test_states(self):
        for status, state in {"ABSENT": "absent", "REVIEW_IN_PROGRESS": "empty", "CREATE_COMPLETE": "ready", "UPDATE_ROLLBACK_COMPLETE": "ready",
                              "CREATE_IN_PROGRESS": "busy", "DELETE_IN_PROGRESS": "busy", "ROLLBACK_COMPLETE": "broken", "DELETE_FAILED": "broken"}.items():
            self.assertEqual(infra_core.stack_state(status), state, status)

    def test_outputs_must_be_complete_and_well_formed(self):
        self.assertEqual(infra_core.stack_outputs(self.described()), self.OUTPUTS)
        for changes in ({"InstanceId": None}, {"DataVolumeId": ""}, {"InstanceId": "i-1; rm -rf /"}):
            with self.assertRaisesRegex(infra_core.Problem, next(iter(changes))):
                infra_core.stack_outputs(self.described(**changes))

    @staticmethod
    def change(action, name, replacement=None, details=()):
        item = {"Action": action, "LogicalResourceId": name, "ResourceType": "AWS::X", "Details": list(details)}
        return {"ResourceChange": {**item, **({"Replacement": replacement} if replacement else {})}}

    def test_a_new_stack_only_adds(self):
        self.assertEqual(infra_core.review_changes({"Changes": [self.change("Add", "Instance")]}, "CREATE")[1], [])
        self.assertTrue(infra_core.review_changes({"Changes": [self.change("Remove", "DataVolume")]}, "CREATE")[1])
        self.assertTrue(infra_core.review_changes({"Changes": []}, "CREATE")[1])

    def test_an_update_never_replaces_or_removes(self):
        kind = [{"Target": {"Attribute": "Properties", "Name": "InstanceType"}, "ChangeSource": "DirectModification"}]
        image = [{"Target": {"Attribute": "Properties", "Name": "ImageId"}, "ChangeSource": "DirectModification"}]
        reference = [{"Target": {"Name": "InstanceId"}, "ChangeSource": "ResourceReference", "CausingEntity": "Instance"}]
        good = [self.change("Modify", "Instance", "Conditional", kind), self.change("Modify", "DataVolumeAttachment", "Conditional", reference),
                self.change("Modify", "DataVolume", "False")]
        self.assertEqual(infra_core.review_changes({"Changes": good}, "UPDATE")[1], [])
        for bad in (self.change("Modify", "Instance", "True", kind), self.change("Modify", "Instance", "Conditional", image),
                    self.change("Modify", "Instance", "Conditional"), self.change("Modify", "DataVolume", "Conditional", kind),
                    self.change("Remove", "DataVolume"), self.change("Add", "Something")):
            self.assertTrue(infra_core.review_changes({"Changes": [bad]}, "UPDATE")[1], bad)

    def test_updates_keep_the_image_and_everything_else(self):
        settings = infra_core.load_settings(DEFAULTS)
        found = {"ImageId": "-", "RootDeviceName": "-", "AvailabilityZone": "-"}
        request = infra_core.change_set_request(settings, "x", "UPDATE", found, "")
        changed = {item["ParameterKey"] for item in request["Parameters"] if "ParameterValue" in item}
        self.assertEqual(changed, {"InstanceType", "DataVolumeGiB"})
        self.assertEqual(request["Capabilities"], ["CAPABILITY_IAM"])

    def test_parameters_match_the_template(self):
        template = (INFRASTRUCTURE / "cloudformation/main.yaml").read_text()
        section = template.split("\nParameters:\n")[1].split("\nRules:\n")[0]
        self.assertEqual(set(re.findall(r"^  ([A-Za-z]+):$", section, re.M)), {*infra_core.PARAMETERS, *infra_core.LOOKED_UP})
        self.assertEqual(set(re.findall(r"^  ([A-Za-z]+): ", template.split("\nOutputs:\n")[1], re.M)), set(infra_core.OUTPUTS))

    def test_the_data_volume_must_be_kept(self):
        template = (INFRASTRUCTURE / "cloudformation/main.yaml").read_text()
        self.assertTrue(infra_core.keeps_data_volume(template))
        self.assertFalse(infra_core.keeps_data_volume(template.replace("DeletionPolicy: RetainExceptOnCreate", "DeletionPolicy: Delete")))
        self.assertFalse(infra_core.keeps_data_volume(template.replace("    DeletionPolicy: RetainExceptOnCreate\n", "")))
        self.assertFalse(infra_core.keeps_data_volume(""))

    def test_images(self):
        settings = infra_core.load_settings(DEFAULTS)
        image = {"OwnerId": "099720109477", "Architecture": "x86_64", "State": "available", "RootDeviceType": "ebs", "RootDeviceName": "/dev/sda1",
                 "Name": "ubuntu/images/hvm-ssd-gp3/ubuntu-noble-24.04-amd64-server-20990101",
                 "BlockDeviceMappings": [{"DeviceName": "/dev/sda1", "Ebs": {"VolumeSize": 8}}]}
        self.assertEqual(infra_core.check_image({"Images": [image]}, settings), image)
        for change in ({"OwnerId": "111122223333"}, {"Architecture": "arm64"}, {"State": "pending"}, {"Name": "something-else"},
                       {"BlockDeviceMappings": [{"DeviceName": "/dev/sda1", "Ebs": {"VolumeSize": 99}}]}):
            with self.assertRaises(infra_core.Problem):
                infra_core.check_image({"Images": [{**image, **change}]}, settings)
        with self.assertRaises(infra_core.Problem):
            infra_core.check_image({"Images": []}, settings)

    def test_existing_volumes(self):
        volume = {"VolumeId": "vol-0123456789abcdef0", "State": "available", "Encrypted": True, "AvailabilityZone": "us-east-2a",
                  "Tags": [{"Key": "ManagedBy", "Value": "archive-monorepo-infrastructure"}, {"Key": "Purpose", "Value": "archive-data"}]}
        self.assertEqual(infra_core.check_existing_volume({"Volumes": [volume]}), volume)
        for volumes in ([], [volume, volume], [{**volume, "State": "in-use"}], [{**volume, "Encrypted": False}], [{**volume, "Tags": []}]):
            with self.assertRaises(infra_core.Problem):
                infra_core.check_existing_volume({"Volumes": volumes})


class ReleaseTests(unittest.TestCase):
    @staticmethod
    def listing(*paths, mode="100644"):
        return "".join(f"{mode} blob {'a' * 40}\t{path}\0" for path in paths)

    def test_ordinary_files_pass(self):
        paths = ("police-archival/compose.yaml", "police-archival/.env.example", "police-archival/secrets/README.md",
                 "police-archival/src/police_archive/storage/archive.py", "infrastructure/compose/police.yaml")
        self.assertEqual(infra_core.check_tree(self.listing(*paths), "police"), len(paths))
        self.assertEqual(infra_core.check_tree(self.listing("curriculum-archival/data/curated/institution_links.csv"), "curriculum"), 1)

    def test_private_files_are_refused(self):
        for path in (".env", ".env.local", "secrets/openai_api_key", "x/.aws/credentials", "key.pem", "id_ed25519", "data/archive/a.pdf", "data/registry.sqlite",
                     "data/quarantine/x", "config/departments.yaml", "config/local.toml", "config/deployment-attestation.yaml", "vendor/claude",
                     ".git/config", ".venv/x", "a/__pycache__/b.pyc", ".DS_Store"):
            with self.subTest(path), self.assertRaisesRegex(infra_core.Problem, "Nothing was sent"):
                infra_core.check_tree(self.listing(f"police-archival/{path}"), "police")

    def test_links_other_folders_and_empty_commits_are_refused(self):
        for listing in (self.listing("police-archival/a", mode="120000"), self.listing("police-archival/a", mode="160000"),
                        self.listing("curriculum-archival/a"), ""):
            with self.assertRaises(infra_core.Problem):
                infra_core.check_tree(listing, "police")

    def test_departments_are_added_and_none_is_lost(self):
        def listing(*names, top="# a comment\nschema_version: 1\n"):
            return top + "departments:\n" + "".join(f"  - id: {name}\n    name: {name} PD\n    websites:\n      - https://{name}.example/\n" for name in names)
        old = listing("one", "two").replace("one PD", "one, edited by hand")
        text, added, had = host_core.merge_departments(old, listing("two", "three", "four"))
        self.assertEqual((added, had), (2, 2))
        self.assertTrue(text.startswith(old))
        self.assertEqual(re.findall(r"id: (\w+)", text), ["one", "two", "three", "four"])
        self.assertEqual(text.count("two PD"), 1)
        self.assertEqual(host_core.merge_departments(text, listing("three"))[1:], (0, 4))
        self.assertEqual(host_core.merge_departments(old.rstrip("\n"), listing("three"))[0], old + listing("three").split("departments:\n")[1])
        for bad in ("", "schema_version: 1\ndepartments: []\n", listing(), listing("one", "one"), listing("three") + "settings:\n  live: true\n",
                    listing("three", top="schema_version: 2\n"), listing("three", "x y"), listing("three").replace("  - id: three", "  - name: x\n    id: three")):
            with self.subTest(bad), self.assertRaises(host_core.Refused):
                host_core.merge_departments(old, bad)
            with self.subTest(old=bad), self.assertRaises(host_core.Refused):
                host_core.merge_departments(bad, listing("three"))

    def test_artifact_parts_rebuild_the_file(self):
        import base64
        import hashlib
        data = bytes(range(256)) * 300
        digest, requests = infra_core.artifact_requests("i-0123456789abcdef0", data)
        self.assertEqual(digest, hashlib.sha256(data).hexdigest())
        scripts = ["\n".join(request["Parameters"]["commands"]) for request in requests]
        self.assertGreater(len(scripts), 1)
        self.assertEqual(base64.b64decode("".join(re.search(r"printf %s '([A-Za-z0-9+/=]+)'", script).group(1) for script in scripts)), data)
        self.assertEqual([("rm -rf" in script) for script in scripts], [True] + [False] * (len(scripts) - 1))
        self.assertTrue(all(len(json.dumps(request)) < 25_000 for request in requests))

    def test_systems_manager_placeholders_are_refused(self):
        with self.assertRaises(infra_core.Problem):
            infra_core.command_request("i-1", "x", "echo {{ ssm:secret }}", 60)


class CostTests(unittest.TestCase):
    def test_bill_separates_usage_credits_and_the_rest(self):
        def group(kind, service, amount):
            return {"Keys": [kind, service], "Metrics": {"UnblendedCost": {"Amount": amount, "Unit": "USD"}}}
        text = infra_core.bill({"ResultsByTime": [{"Groups": [group("Usage", "EC2", "10"), group("Credit", "EC2", "-9"), group("Tax", "Tax", "0.5")]}]})
        for line in ("10.00  total usage", "-9.00  promotional credits", "1.50  out of pocket"):
            self.assertIn(line, text)
        self.assertIn("0.00  out of pocket", infra_core.bill({"ResultsByTime": []}))

    def test_estimate_is_labelled(self):
        self.assertIn("not a quote", infra_core.estimate(infra_core.load_settings(DEFAULTS)))


class RuntimeTests(unittest.TestCase):
    def test_durations(self):
        for text, minutes in {"2h": 120, "90m": 90, "1h30m": 90, "6d": 8640, "1d2h3m": 1563}.items():
            self.assertEqual(host_core.parse_duration(text), minutes)
        for text in ("", "0h", "2", "-1h", "2w", "100d", "2h1d", "1h 30m", "2h;id", None):
            with self.assertRaises(host_core.Refused):
                host_core.parse_duration(text)

    def test_limit_falls_back_to_the_maximum_runtime(self):
        for text in (None, "", "garbage", "\n"):
            self.assertEqual(host_core.current_limit(text, LIMITS), 240 * 60)
        self.assertEqual(host_core.current_limit("18000\n", LIMITS), 18000)
        self.assertEqual(host_core.current_limit("99999999", LIMITS), 720 * 60, "nothing goes beyond the cap")

    def test_extending(self):
        self.assertEqual(host_core.extend(None, 120, 3600, LIMITS), 360 * 60)
        self.assertEqual(host_core.extend(str(360 * 60), 60, 3600, LIMITS), 420 * 60)
        with self.assertRaisesRegex(host_core.Refused, "at most 480 more"):
            host_core.extend(None, 481, 3600, LIMITS)
        with self.assertRaisesRegex(host_core.Refused, "too late"):
            host_core.extend(None, 60, 226 * 60, LIMITS)

    def test_a_start_of_ten_days(self):
        longest = LIMITS | {"MAX_EXTENDED_RUNTIME_MINUTES": 14400}
        self.assertEqual(host_core.extend(None, 14400 - 240, 3600, longest), 10 * 86400)
        self.assertEqual(host_core.current_limit(f"{10 * 86400}\n", longest), 10 * 86400)
        with self.assertRaises(host_core.Refused):
            host_core.extend(None, 14400, 3600, longest)
        self.assertEqual(host_core.current_limit(None, longest), 240 * 60, "a start without an extension stays short")

    def test_settings_file(self):
        self.assertEqual(host_core.parse_settings("A=1\n# x\nB=vol-1\n"), {"A": 1, "B": "vol-1"})
        with self.assertRaises(host_core.Refused):
            host_core.parse_settings("oops\n")


class VolumeTests(unittest.TestCase):
    BLANK = {"serial": "vol01", "expected_serial": "vol01", "type": "disk", "children": [], "mounted_at": [], "is_system_disk": False,
             "signatures": [], "label": "", "looks_blank": True}
    USED = {**BLANK, "signatures": ["ext4"], "label": "archival-data", "looks_blank": False}

    def test_only_zeros_and_random_filler_count_as_new(self):
        """AWS delivered a volume of random filler with a zero block near each end on 2026-12-24."""
        noise, zeros = random.Random(1).randbytes(4 * 1024 * 1024), bytes(4096)
        for new in (zeros * 8, noise, zeros + noise[4096:], noise[:-4096] + zeros):
            self.assertTrue(host_core.never_written(new))
        table = b"".join(number.to_bytes(4, "little") for number in range(1024))   # like the tables of a file system
        text = (b"plain text of an archived document. " * 120)[:4096]
        for used in (b"\1" + bytes(4095), bytes(4095) + b"\1", table, text, noise[:2048] + bytes(2048), b"\xff" * 4096):
            for data in (used, noise[:40960] + used + noise[:40960], zeros * 4 + used):
                self.assertFalse(host_core.never_written(data))
        self.assertFalse(host_core.never_written(zlib.compress(text) + bytes(4096)))

    def test_a_damaged_archive_volume_is_not_taken_for_a_new_one(self):
        """Its beginning and end are lost, but one backup of the tables is left, in any of the places where ext4 puts them."""
        mib = 1024 * 1024
        for size in (10 * 1024 * mib, 20 * 1024 * mib, 2000 * 1024 * mib):
            samples = host_core.volume_samples(size)
            self.assertLess(sum(length for _, length in samples), 32 * mib)
            self.assertTrue(all(0 <= offset and offset + length <= size for offset, length in samples))
            for group in (1, 3, 5, 7, 9, 25, 27, 49):
                self.assertIn(group * 128 * mib, [offset for offset, _ in samples])
        with tempfile.NamedTemporaryFile() as disk:
            size = 1024 * mib
            disk.truncate(size)   # sparse
            self.assertTrue(data_volume.looks_blank(disk.name, size))
            disk.seek(3 * 128 * mib)
            superblock = bytearray(1024)
            superblock[56:58] = b"\x53\xef"
            disk.write(superblock)
            disk.flush()
            self.assertFalse(data_volume.looks_blank(disk.name, size))

    def test_a_volume_in_use_is_never_formatted_again(self):
        source = (INFRASTRUCTURE / "host/data_volume.py").read_text()
        self.assertIn('args.may_initialize == "yes" and not (USED.exists() and USED.read_text().strip() == args.volume_id)', source)
        self.assertLess(source.index("check_marker("), source.index("USED.write_text("), "only after the volume is known to be good")

    def test_a_new_volume_is_formatted_once(self):
        self.assertEqual(host_core.decide_volume(self.BLANK, True), "initialize")
        self.assertEqual(host_core.decide_volume(self.USED, True), "mount")
        self.assertEqual(host_core.decide_volume(self.USED, False), "mount")

    def test_nothing_else_is_ever_formatted(self):
        for change in ({"serial": "vol02"}, {"is_system_disk": True}, {"type": "part"}, {"children": ["nvme1n1p1"]}, {"mounted_at": ["/x"]},
                       {"signatures": ["xfs"]}, {"signatures": ["ext4"], "label": "other"}, {"signatures": ["gpt", "PMBR"]}, {"looks_blank": False}):
            with self.subTest(change), self.assertRaises(host_core.Refused):
                host_core.decide_volume({**self.BLANK, **change}, True)
        with self.assertRaisesRegex(host_core.Refused, "existing archive volume"):
            host_core.decide_volume(self.BLANK, False)

    def test_marker(self):
        good = json.dumps({"purpose": "archival-data", "volume_id": "vol-1"})
        self.assertEqual(host_core.check_marker(good, ["curriculum", "lost+found"], False), "ok")
        self.assertEqual(host_core.check_marker(None, ["lost+found"], True), "write")
        for marker, entries, allowed in ((None, ["lost+found"], False), (None, ["curriculum"], True), ("{", [], True), ("{}", [], True), ("[]", [], True)):
            with self.assertRaises(host_core.Refused):
                host_core.check_marker(marker, entries, allowed)


class MemberTests(unittest.TestCase):
    def test_release_members(self):
        good = [("infrastructure/", "dir"), ("infrastructure/compose/police.yaml", "file"), ("police-archival", "dir"), ("police-archival/a/b", "file")]
        host_core.check_members(good, "police")
        for bad in ([], [("/etc/passwd", "file")], [("police-archival/../../etc/x", "file")], [("police-archival/link", "other")],
                    [("curriculum-archival/x", "file")], [("infrastructure/host/archival", "file")], [("infrastructure", "file")]):
            with self.subTest(bad), self.assertRaises(host_core.Refused):
                host_core.check_members(bad, "police")


class ProfileTests(unittest.TestCase):
    def test_the_broker_follows_the_settings(self):
        def profile(project, provider, backend):
            return host_core.configured_profile(project, {"ARCHIVE_LLM_PROVIDER": provider, "ARCHIVE_LLM_BACKEND": backend})
        self.assertEqual(profile("police", "openai", "cli"), "openai-cli")
        self.assertIsNone(profile("police", "", ""))
        self.assertIsNone(host_core.configured_profile("police", {}))
        self.assertIsNone(profile("curriculum", "openai", "cli"))
        for wrong in (("openai", ""), ("", "cli"), ("other", "cli")):
            with self.assertRaises(host_core.Refused):
                profile("police", *wrong)


class ModelTests(unittest.TestCase):
    def test_the_template_and_mistakes(self):
        default, models = host_core.parse_models((INFRASTRUCTURE / "host/templates/police-models.conf").read_text())
        self.assertIsNone(default)
        self.assertEqual(list(models), ["claude", "codex"])
        self.assertEqual(host_core.parse_models(""), (None, {}))
        good = "claude = anthropic cli claude-sonnet-5-6 medium"
        for wrong in ("default = other", "claude", f"{good}\n{good}", "a = anthropic cli", "a = other cli m", "a = openai cli m huge",
                      "a = openai cli --config", "A B = openai cli m", "a = openai cli m low more"):
            with self.subTest(wrong), self.assertRaises(host_core.Refused):
                host_core.parse_models(wrong)


class PolicyTests(unittest.TestCase):
    """compose_problems on a small synthetic project. test_files.py applies it to the real files."""
    RELEASE = "/opt/archival/releases/police/abc"

    def setUp(self):
        def service(**extra):
            return {"image": f"clamav/clamav:1.5.5_base@sha256:{'0' * 64}", "read_only": True, "cap_drop": ["ALL"], "security_opt": ["no-new-privileges:true"], "mem_limit": "1", "cpus": 1, "restart": "no", **extra}
        self.config = {
            "name": "police-archive",
            "services": {
                "gateway": service(networks={"collect_internal": None, "gateway_egress": None}),
                "collector": service(networks={"collect_internal": None}, volumes=[{"type": "bind", "source": "/srv/archival/police/archive", "target": "/a"}]),
                "processor": service(network_mode="none"), "clamd": service(network_mode="none"), "test": service(network_mode="none"),
                "llm-openai-api": service(networks={"llm_egress": None}, secrets=[{"source": "openai_api_key"}]),
            },
            "networks": {"collect_internal": {"internal": True}, "gateway_egress": {}, "llm_egress": {}},
            "volumes": {"quarantine": {"driver_opts": {"type": "none", "device": "/srv/archival/police/quarantine"}}, "socket": {"driver_opts": {"type": "tmpfs", "device": "tmpfs"}}},
            "secrets": {"openai_api_key": {"file": "/etc/archival/police/secrets/openai_api_key"}},
        }

    def problems(self):
        return host_core.compose_problems("police", self.config, self.RELEASE, 2)

    def test_the_design_passes(self):
        self.assertEqual(self.problems(), [])

    def test_each_weakness_is_found(self):
        weaknesses = {
            "privileged": ("privileged", True), "ports": ("ports", [{"published": "80"}]), "cap_add": ("cap_add", ["SYS_ADMIN"]),
            "network_mode: host": ("network_mode", "host"), "network_mode: container": ("network_mode", "container:x"), "pid: host": ("pid", "host"),
            "writable": ("read_only", False), "capabilities": ("cap_drop", []), "no-new-privileges": ("security_opt", []),
            "turned off": ("security_opt", ["no-new-privileges:true", "seccomp:unconfined"]), "memory": ("mem_limit", None), "CPUs": ("cpus", 3),
            "after a reboot": ("restart", "always"), "docker.sock": ("volumes", [{"type": "bind", "source": "/var/run/docker.sock"}]),
            "mounts /srv/archival/curriculum": ("volumes", [{"type": "bind", "source": "/srv/archival/curriculum/data"}]),
            "mounts /srv/archival/police/..": ("volumes", [{"type": "bind", "source": "/srv/archival/police/../../../etc"}]),
            "must not have": ("secrets", [{"source": "openai_api_key"}]), "looks like a credential": ("environment", {"AWS_PROFILE": "x"}),
            "route out": ("networks", {"gateway_egress": None}), "through default": ("networks", None),
        }
        for message, (key, value) in weaknesses.items():
            with self.subTest(message):
                self.setUp()
                self.config["services"]["collector"][key] = value
                self.assertIn(message, "\n".join(self.problems()))

    def test_offline_services_share_no_network_with_the_way_out(self):
        self.config["services"]["processor"].update(network_mode=None, networks={"collect_internal": None})
        self.assertIn("shares the network", "\n".join(self.problems()))

    def test_storage_networks_and_secrets_of_others(self):
        for section, name, value in (("volumes", "x", {"external": True}), ("volumes", "x", {"driver_opts": {"type": "none", "device": "/etc"}}),
                                     ("networks", "x", {"external": True}), ("networks", "x", {"driver": "host"}), ("secrets", "x", {"file": "/root/.aws/credentials"})):
            with self.subTest(section=section, value=value):
                self.setUp()
                self.config[section][name] = value
                self.assertTrue(self.problems())

    def test_running_containers(self):
        good = {"Name": "/x", "Config": {"User": "10001:10001"}, "Mounts": [], "NetworkSettings": {"Ports": {"8080/tcp": None}},
                "HostConfig": {"ReadonlyRootfs": True, "CapDrop": ["ALL"], "SecurityOpt": ["no-new-privileges:true"], "Memory": 1, "NetworkMode": "none"}}
        self.assertEqual(host_core.container_problems([good]), [])
        for key, value in (("Privileged", True), ("ReadonlyRootfs", False), ("CapDrop", None), ("CapAdd", ["X"]), ("SecurityOpt", None), ("Memory", 0), ("PidMode", "host")):
            bad = copy.deepcopy(good)
            bad["HostConfig"][key] = value
            self.assertTrue(host_core.container_problems([bad]), key)
        self.assertTrue(host_core.container_problems([{**good, "Config": {"User": ""}}]))
        self.assertTrue(host_core.container_problems([{**good, "NetworkSettings": {"Ports": {"80/tcp": [{"HostPort": "80"}]}}}]))


class ReadinessTests(unittest.TestCase):
    def reached(self, *arguments):
        return [reached for reached in host_core.readiness(*arguments).values()]

    def test_states_build_on_each_other(self):
        self.assertEqual(self.reached("failed", "c", "c", "c", "c", "c"), [False] * 6)
        self.assertEqual(self.reached("succeeded", None, None, None, None, None), [True] + [False] * 5)
        self.assertEqual(self.reached("succeeded", "c", None, None, None, None), [True, True] + [False] * 4)
        self.assertEqual(self.reached("succeeded", "c", "c", "c", "c", "c"), [True] * 6)
        self.assertFalse(self.reached("succeeded", "c", "c", None, "c", "c")[-1], "not authorized without tests")
        self.assertEqual(self.reached("succeeded", "new", "old", "old", "old", "old"), [True, True] + [False] * 4)

    def test_control_characters_are_removed(self):
        self.assertEqual(host_core.printable("a\x1b[31mb\x9b1\x07\n\tü"), "a\ufffd[31mb\ufffd1\ufffd\n\tü")


if __name__ == "__main__":
    unittest.main()
