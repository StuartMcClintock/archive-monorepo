"""Checks on the files as they are. Reads them, and runs nothing from this folder except the fake aws."""
import ast
import json
import re
import subprocess
import unittest

from .support import CAN_READ_YAML, INFRASTRUCTURE, REPOSITORY, Sandbox, load_yaml, merged_compose, synthetic_pins

import host_core
import infra_core
import pins

TEMPLATE = INFRASTRUCTURE / "cloudformation/main.yaml"
PINS = pins.variables(pins.read_pins(synthetic_pins()), "amd64")
VARIABLES = {"curriculum": PINS, "police": PINS}


@unittest.skipUnless(CAN_READ_YAML, "needs PyYAML or Ruby to read YAML")
class TemplateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = TEMPLATE.read_text()
        cls.template = load_yaml(TEMPLATE)
        cls.resources = cls.template["Resources"]

    def of_type(self, kind):
        return {name: item for name, item in self.resources.items() if item["Type"] == f"AWS::{kind}"}

    def test_cloudformation_can_read_it(self):
        self.assertLess(len(self.text.encode()), 51_200)
        self.assertNotRegex(self.text, r"(?m)^\s*(- |[A-Za-z]+: )[&*][a-z]", "CloudFormation does not support YAML anchors")

    def test_only_expected_resources(self):
        self.assertEqual({item["Type"] for item in self.resources.values()}, {f"AWS::{kind}" for kind in (
            "EC2::VPC", "EC2::InternetGateway", "EC2::VPCGatewayAttachment", "EC2::Subnet", "EC2::RouteTable", "EC2::Route",
            "EC2::SubnetRouteTableAssociation", "EC2::SecurityGroup", "IAM::Role", "IAM::InstanceProfile", "EC2::Volume", "EC2::VolumeAttachment",
            "EC2::Instance")})
        self.assertEqual(len(self.of_type("EC2::Instance")), 1)

    def test_no_inbound_access(self):
        (group,) = self.of_type("EC2::SecurityGroup").values()
        self.assertEqual(group["Properties"]["SecurityGroupIngress"], [])
        self.assertEqual({(rule["IpProtocol"], rule["FromPort"], rule["ToPort"]) for rule in group["Properties"]["SecurityGroupEgress"]}, {("tcp", 80, 80), ("tcp", 443, 443)})
        self.assertNotIn("KeyName", self.resources["Instance"]["Properties"])

    def test_instance(self):
        instance = self.resources["Instance"]["Properties"]
        self.assertEqual(instance["InstanceInitiatedShutdownBehavior"], "stop")
        self.assertEqual(instance["MetadataOptions"]["HttpTokens"], "required")
        self.assertEqual(instance["MetadataOptions"]["HttpPutResponseHopLimit"], 1)
        self.assertEqual(instance["MetadataOptions"]["HttpProtocolIpv6"], "disabled")
        self.assertTrue(instance["BlockDeviceMappings"][0]["Ebs"]["Encrypted"])

    def test_archive_volume_is_kept_and_encrypted(self):
        volume = self.resources["DataVolume"]
        self.assertEqual((volume["DeletionPolicy"], volume["UpdateReplacePolicy"]), ("RetainExceptOnCreate", "Retain"))
        self.assertTrue(volume["Properties"]["Encrypted"])
        self.assertFalse({"Iops", "Throughput"} & set(volume["Properties"]), "these cost extra")

    def test_role_allows_only_the_systems_manager_agent(self):
        role = self.resources["InstanceRole"]["Properties"]
        self.assertNotIn("ManagedPolicyArns", role)
        self.assertNotIn("RoleName", role, "a fixed name would need CAPABILITY_NAMED_IAM")
        actions = [action for policy in role["Policies"] for statement in policy["PolicyDocument"]["Statement"] for action in statement["Action"]]
        self.assertTrue(all(re.fullmatch(r"(ssm:(UpdateInstanceInformation|List\w*Associations)|ssmmessages:\w+|ec2messages:\w+)", action) for action in actions), actions)

    def test_nothing_personal_or_secret(self):
        self.assertNotRegex(self.text, r"\b\d{12}\b")
        self.assertNotRegex(self.text, r"ami-[0-9a-f]{8}|AKIA|(?i:password\s*[=:]|api_key)")

    def user_data(self):
        text = self.resources["Instance"]["Properties"]["UserData"]
        return text["Fn::Base64"]

    def test_user_data(self):
        text = self.user_data()
        self.assertTrue(text.startswith("#cloud-config\n"))
        self.assertLess(len(text.encode()), 16_000)
        self.assertEqual(set(re.findall(r"\$\{([^}]*)\}", text)), {"MaxRuntimeMinutes", "MaxExtendedRuntimeMinutes", "StopGraceMinutes"},
                         "Fn::Sub would replace anything else in braces")
        for unit in ("archival-autostop.timer", "archival-hardstop.timer"):
            self.assertRegex(text, rf"systemctl, enable, --now, .*{re.escape(unit)}")
        self.assertNotRegex(text, r"(?m)^\s+- default$", "the default account has passwordless sudo")

    def test_user_data_scripts_have_valid_syntax(self):
        text = re.sub(r"\$\{\w+\}", "60", self.user_data())
        script = re.search(r"(?m)^( +)#!/bin/bash\n(?:\1.*\n|\n)+", text)
        lines = "\n".join(line[len(script.group(1)):] for line in script.group().splitlines()) + "\n"
        self.assertIn("systemctl poweroff", lines)
        subprocess.run(["/bin/bash", "-n"], input=lines, text=True, check=True)


@unittest.skipUnless(CAN_READ_YAML, "needs PyYAML or Ruby to read YAML")
class ComposeTests(unittest.TestCase):
    def test_overrides_fit_the_applications(self):
        """Every service, mount point, secret and volume in an override must exist in the application, so that a rename there is noticed here."""
        for project, rules in host_core.PROJECTS.items():
            base = load_yaml(REPOSITORY / rules["folder"] / "compose.yaml")
            extra = load_yaml(INFRASTRUCTURE / "compose" / f"{project}.yaml")
            self.assertEqual(base["name"], rules["compose_name"])
            own = {"test"} if project == "police" else set()
            self.assertLessEqual(set(extra["services"]) - own, set(base["services"]))
            self.assertEqual(set(extra["secrets"]), set(base["secrets"]))
            bootstrap = (INFRASTRUCTURE / "host/bootstrap.sh").read_text()
            created = re.search(rf"for name in ([\w ]+); do secret /etc/archival/{project}/", bootstrap).group(1).split()
            self.assertEqual(set(created), set(base["secrets"]))
            for service, names in rules["secrets"].items():
                self.assertEqual(set(base["services"][service]["secrets"]), names, service)
            self.assertLessEqual(set(extra.get("volumes") or {}), set(base["volumes"]))
            for name, service in extra["services"].items():
                if name in own:
                    continue
                known = {mount["target"] if isinstance(mount, dict) else re.sub(r"\$\{\w+:-[^}]*\}", ".", mount).split(":")[1] for mount in base["services"][name].get("volumes", [])}
                added = {mount["target"] for mount in service.get("volumes", [])} - known
                self.assertLessEqual(added, {"/app/operator", "/app/data/curated"}, name)
                self.assertFalse(set(service) & {"privileged", "ports", "cap_add", "security_opt", "network_mode", "networks", "user", "read_only", "cap_drop"}, name)
            for service in (*rules["build"], *rules["pull"], rules["job_service"], *rules["internet"], *rules["offline"], *rules["secrets"]):
                self.assertIn(service, {*base["services"], *own})
            profiles = {profile for service in base["services"].values() for profile in service.get("profiles", [])}
            self.assertLessEqual(set(rules["profiles"]), profiles)

    def test_the_result_keeps_the_isolation(self):
        for project, rules in host_core.PROJECTS.items():
            config, release = merged_compose(project, rules["folder"], VARIABLES[project])
            self.assertEqual(host_core.compose_problems(project, config, release, 2), [], project)

    def test_police_browser_limits_and_overrides(self):
        for overrides, cpus, memory, tabs in (
            ({}, 1.5, "2g", "4"),
            ({"BROWSER_CPUS": "1.0", "BROWSER_MEMORY": "1536m"}, 1.0, "1536m", "4"),
            ({"BROWSER_CPUS": "3", "BROWSER_MEMORY": "5g", "BROWSER_TABS": "12"}, 3.0, "5g", "12"),
        ):
            with self.subTest(overrides=overrides):
                config, _ = merged_compose("police", "police-archival", {**VARIABLES["police"], **overrides})
                browser = config["services"]["browser"]
                self.assertEqual(float(browser["cpus"]), cpus)
                self.assertEqual(browser["mem_limit"], memory)
                self.assertEqual(browser["memswap_limit"], memory)
                self.assertEqual(str(browser["environment"]["BROWSER_TABS"]), tabs)

    def test_verifier_cannot_share_networks_or_modify_finder_results(self):
        config, release = merged_compose("police", "police-archival", VARIABLES["police"])
        verifier = config["services"]["verifier"]
        config["services"]["lookup"]["networks"]["verify_egress"] = {}
        next(m for m in verifier["volumes"] if m["target"] == "/data/results")["read_only"] = False
        problems = " ".join(host_core.compose_problems("police", config, release, 2))
        self.assertIn("verifier: needs a network of its own", problems)
        self.assertIn("verifier: has unexpected mounts", problems)

    def test_the_wayback_job_cannot_change_the_archive(self):
        config, release = merged_compose("police", "police-archival", VARIABLES["police"])
        next(m for m in config["services"]["wayback"]["volumes"] if m["target"] == "/data/archive")["read_only"] = False
        self.assertEqual(host_core.compose_problems("police", config, release, 2), ["wayback: has unexpected mounts or another user"])

    def test_the_reviewer_cannot_reach_websites_or_change_the_archive(self):
        for change in (lambda s: s["networks"].update(collect_internal={}),
                       lambda s: next(m for m in s["volumes"] if m["target"] == "/data/archive").update(read_only=False)):
            config, release = merged_compose("police", "police-archival", VARIABLES["police"])
            change(config["services"]["reviewer"])
            self.assertEqual(host_core.compose_problems("police", config, release, 2), ["reviewer: may reach only the model services, and write only its verdicts"])

    def test_without_the_overrides_the_checks_would_object(self):
        """Shows that the policy sees the problems which the overrides solve."""
        config, release = merged_compose("curriculum", "curriculum-archival", VARIABLES["curriculum"])
        config["services"]["converter"]["cpus"] = 3
        config["services"]["browser"]["restart"] = "unless-stopped"
        problems = "\n".join(host_core.compose_problems("curriculum", config, release, 2))
        self.assertIn("converter: asks for 3 CPUs", problems)
        self.assertIn("browser: restart", problems)

    def test_only_the_police_tests_can_run_programs_from_tmp(self):
        services = {**load_yaml(REPOSITORY / "police-archival/compose.yaml")["services"], **load_yaml(INFRASTRUCTURE / "compose/police.yaml")["services"]}
        self.assertEqual([name for name, service in services.items() if any("exec" in mount.split(":")[1].split(",") for mount in service.get("tmpfs", []))], ["test"])

    def test_verification_expects_every_service_that_up_starts(self):
        for project, rules in host_core.PROJECTS.items():
            services = load_yaml(REPOSITORY / rules["folder"] / "compose.yaml")["services"]
            self.assertEqual({name for name, service in services.items() if not service.get("profiles")}, rules["always"], project)

    def test_the_live_phrase_is_the_one_that_police_checks(self):
        phrase = re.search(r'^LIVE_PHRASE = "(.+?)"', (INFRASTRUCTURE / "host/archival").read_text(), re.M).group(1)
        self.assertIn(f'LIVE_VALUE = "{phrase}"', (REPOSITORY / "police-archival/src/police_archive/security/preflight.py").read_text())
        self.assertIn("\nPOLICE_ARCHIVE_LIVE=\n", (INFRASTRUCTURE / "host/templates/police.env").read_text())   # off until you set it

    def test_archives_are_on_the_data_volume(self):
        for project, service, target in (("curriculum", "agent", "/data/archive"), ("curriculum", "agent", "/data/state"), ("police", "collector", "/data/archive"), ("police", "finder", "/data/finder")):
            config, _ = merged_compose(project, host_core.PROJECTS[project]["folder"], VARIABLES[project])
            (mount,) = [m for m in config["services"][service]["volumes"] if m["target"] == target]
            self.assertTrue(mount["source"].startswith(f"/srv/archival/{project}/"))
            self.assertIs(mount["bind"]["create_host_path"], False, "a missing volume must be an error")


class HostTests(unittest.TestCase):
    def test_docker_and_the_firewall_agree(self):
        daemon = json.loads((INFRASTRUCTURE / "host/daemon.json").read_text())
        firewall = (INFRASTRUCTURE / "host/firewall.sh").read_text()
        for network in ("172.29.0.0/24", daemon["default-address-pools"][0]["base"]):
            self.assertIn(network, re.search(r'containers="(.*)"', firewall).group(1))
        self.assertTrue(daemon["bip"].startswith("172.29.0."))
        self.assertNotIn("hosts", daemon, "the Docker daemon must not listen on a network")
        self.assertEqual(firewall.count("policy drop"), 2)
        self.assertIn("169.254.0.0/16", firewall)

    def test_pure_modules_cannot_start_programs_or_connect(self):
        """What the other tests rely on when they import these modules."""
        allowed = {"argparse", "base64", "hashlib", "json", "re", "sys", "pathlib", "math", "collections"}
        for path in (INFRASTRUCTURE / "scripts/infra_core.py", INFRASTRUCTURE / "host/host_core.py"):
            tree = ast.parse(path.read_text())
            names = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
            names |= {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
            self.assertLessEqual(names, allowed, path.name)
            self.assertFalse({node.func.id for node in ast.walk(tree) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)} & {"eval", "exec", "__import__"})

    def test_python_files_parse(self):
        for path in (INFRASTRUCTURE / "host/archival", INFRASTRUCTURE / "host/archive_data.py", INFRASTRUCTURE / "host/dashboard.py", INFRASTRUCTURE / "host/data_volume.py", INFRASTRUCTURE / "tests/test_commands.py", INFRASTRUCTURE / "tests/fakes/aws"):
            ast.parse(path.read_text(), str(path))

    def test_the_two_runtime_calculations_use_the_same_files(self):
        template, host = TEMPLATE.read_text(), (INFRASTRUCTURE / "host/archival").read_text()
        for path in ("/run/archival/deadline",):
            self.assertIn(path, template)
            self.assertIn(path, host)
        self.assertIn("stop-jobs --all --grace-seconds", template)
        self.assertIn('"--grace-seconds"', host)

    def test_a_planned_stop_ends_in_a_stopped_instance(self):
        host, unit = (INFRASTRUCTURE / "host/archival").read_text(), (INFRASTRUCTURE / "host/systemd/archival-then-stop.service").read_text()
        path = re.search(r'THEN_STOP = Path\("(/run/[^"]+)"\)', host).group(1)   # /run is empty after every start
        self.assertIn("ExecStart=/usr/local/sbin/archival then-stop --check\n", unit)
        self.assertIn(f"rm -f {path}", (INFRASTRUCTURE / "host/bootstrap.sh").read_text())
        self.assertIn("InstanceInitiatedShutdownBehavior: stop\n", TEMPLATE.read_text())

    def test_the_runtime_limits_agree(self):
        """The template, the check on the Mac, and the script that reads five digits of minutes and eight of seconds."""
        allowed = re.search(r"  MaxExtendedRuntimeMinutes:\n(?:    .*\n)*?    MaxValue: (\d+)", TEMPLATE.read_text()).group(1)
        self.assertEqual(infra_core.LIMITS["MAX_EXTENDED_RUNTIME_MINUTES"][1], int(allowed))
        self.assertLessEqual(len(allowed), 5)
        self.assertLessEqual(len(str(int(allowed) * 60)), 8)

    def test_units_installed_by_bootstrap_exist(self):
        bootstrap = (INFRASTRUCTURE / "host/bootstrap.sh").read_text()
        for unit in ("archival-firewall.service", "archival-police-firewall.service", "archival-disk-guard.timer", "archival-then-stop.timer", "archival-definitions.timer", "archival-dashboard.service", "archival-dashboard.socket"):
            self.assertIn(unit, bootstrap)
            self.assertTrue((INFRASTRUCTURE / "host/systemd" / unit).exists())
        self.assertNotRegex(bootstrap, r"curl|wget|docker (compose )?(up|run)|\| *(ba)?sh\b")
        self.assertNotRegex(bootstrap, r"\bmkfs|\bwipefs", "only data_volume.py may format, after its checks")

    def test_the_dashboard_is_local_and_can_only_look(self):
        units = INFRASTRUCTURE / "host/systemd"
        port = re.findall(r"^Listen\w+=(.+)$", (units / "archival-dashboard.socket").read_text(), re.M)
        self.assertEqual(port, ["127.0.0.1:8700"])
        self.assertIn('"portNumber=8700,localPortNumber=$port"', (INFRASTRUCTURE / "scripts/dashboard.sh").read_text())
        service = (units / "archival-dashboard.service").read_text().splitlines()
        for line in ("DynamicUser=yes", "PrivateNetwork=yes", "RestrictAddressFamilies=none", "ProtectSystem=strict", "TemporaryFileSystem=/srv:ro", "CapabilityBoundingSet=", "NoNewPrivileges=yes"):
            self.assertIn(line, service)
        self.assertEqual([line for line in service if line.startswith(("Bind", "ReadWrite", "User", "Ambient"))], ["BindReadOnlyPaths=/srv/archival/police"])
        self.assertTrue(any(line.startswith("InaccessiblePaths=/srv/archival/police/quarantine ") for line in service))

    def test_formatting_happens_in_one_place(self):
        source = (INFRASTRUCTURE / "host/data_volume.py").read_text()
        self.assertEqual(source.count("mkfs.ext4"), 1)
        self.assertRegex(source, r'if action == "initialize":\n.*\n\s+run\("mkfs\.ext4"')
        self.assertNotRegex(source, r'mkfs\.ext4".*"-F"')


class ScriptTests(unittest.TestCase):
    SCRIPTS = sorted((INFRASTRUCTURE / "scripts").glob("*.sh"))

    def test_every_request_uses_the_profile_and_region(self):
        for path in self.SCRIPTS:
            for line in path.read_text().splitlines():
                if re.match(r"\s*(exec )?aws ", line) and "--version" not in line:
                    self.assertIn('--profile "$PROFILE" --region "$REGION"', line, path.name)

    def test_read_only_commands_send_only_read_only_requests(self):
        reading = r"(describe|list|get)-[a-z-]+|wait"
        for name in ("preflight", "status", "costs"):
            text = (INFRASTRUCTURE / f"scripts/{name}.sh").read_text()
            for service, operation in re.findall(r"\b(ec2|ssm|cloudformation|sts|ce|freetier|service-quotas|iam) ([a-z][a-z-]+)", text):
                self.assertRegex(operation, rf"^({reading})$", f"{name}: {service}")

    def test_deleting_a_volume_happens_in_one_place(self):
        self.assertEqual([path.name for path in self.SCRIPTS if "delete-volume" in path.read_text()], ["delete-archive-volume.sh"])
        text = (INFRASTRUCTURE / "scripts/delete-archive-volume.sh").read_text()
        self.assertEqual(text.split("delete-volume --volume-id")[0].count("\nconfirm "), 2)

    def test_no_script_offers_to_skip_a_confirmation(self):
        for path in self.SCRIPTS:
            self.assertNotRegex(path.read_text(), r"--(yes|force|assume-yes)\b", path.name)

    def test_the_mac_cannot_start_a_collection(self):
        for path in (*self.SCRIPTS, REPOSITORY / "infra"):
            self.assertNotRegex(path.read_text(), r"archival \S* ?(collect|scout|find|authorize)\b|\b(collect|scout|find|authorize)\)", path.name)

    def test_local_settings_are_ignored_by_git(self):
        self.assertIn("/config/local.env", (INFRASTRUCTURE / ".gitignore").read_text().splitlines())


class SandboxTests(unittest.TestCase):
    """The protection that test_commands.py relies on. Runs only the fake aws."""

    def setUp(self):
        self.sandbox = Sandbox()
        self.addCleanup(self.sandbox.remove)

    def aws(self, answers, *arguments):
        self.sandbox.answers.write_text(json.dumps(answers))
        return subprocess.run([str(self.sandbox.bin / "aws"), *arguments], env=self.sandbox.environment, capture_output=True, text=True)

    def test_unprepared_requests_fail(self):
        done = self.aws({}, "--profile", "x", "ec2", "run-instances")
        self.assertEqual((done.returncode, self.sandbox.names()), (97, ["ec2 run-instances"]))

    def test_answers_are_used_in_order(self):
        answers = {"sts get-caller-identity": [{"n": 1}, {"error": "ExpiredToken"}]}
        self.assertEqual(json.loads(self.aws(answers, "sts", "get-caller-identity").stdout), {"n": 1})
        for _ in range(2):
            self.assertEqual(self.aws(answers, "sts", "get-caller-identity").returncode, 254)

    def test_the_fake_cannot_reach_anything(self):
        source = (INFRASTRUCTURE / "tests/fakes/aws").read_text()
        names = {alias.name for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Import) for alias in node.names}
        self.assertEqual(names, {"json", "os", "sys"})


if __name__ == "__main__":
    unittest.main()
