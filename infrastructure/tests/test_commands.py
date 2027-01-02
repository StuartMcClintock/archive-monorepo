"""Simulated runs of ./infra. The scripts really run, but `aws` is tests/fakes/aws, and support.Sandbox keeps the real one out of reach.

They show how the scripts react to the answers written here. They do not show that AWS gives such answers.
"""
import hashlib
import json
import os
import shutil
import subprocess
import unittest

from .support import Sandbox, synthetic_pins

INSTANCE, VOLUME = "i-0123456789abcdef0", "vol-0123456789abcdef0"
IDENTITY = {"Account": "111122223333", "Arn": "arn:aws:iam::111122223333:user/operator"}
ABSENT = {"error": "An error occurred (ValidationError) when calling the DescribeStacks operation: Stack with id archival-mvp does not exist"}
EXPIRED = {"error": "An error occurred (ExpiredToken) when calling the GetCallerIdentity operation: The security token included in the request is expired"}
DENIED = {"error": "An error occurred (AccessDenied) when calling the operation: User is not authorized to perform: iam:CreateRole"}
OUTPUTS = {"InstanceId": INSTANCE, "DataVolumeId": VOLUME, "DataVolumeCreatedByStack": "yes", "AvailabilityZone": "us-east-2a",
           "VpcId": "vpc-0123456789abcdef0", "SecurityGroupId": "sg-0123456789abcdef0", "InstanceRoleName": "role", "ImageId": "ami-0123456789abcdef0"}
IMAGE = {"ImageId": "ami-0123456789abcdef0", "OwnerId": "099720109477", "Architecture": "x86_64", "State": "available", "RootDeviceType": "ebs",
         "RootDeviceName": "/dev/sda1", "Name": "ubuntu/images/hvm-ssd-gp3/ubuntu-noble-24.04-amd64-server-20990101", "BlockDeviceMappings": []}
KEPT = {"VolumeId": VOLUME, "State": "available", "Encrypted": True, "Size": 20, "AvailabilityZone": "us-east-2a", "CreateTime": "2099-01-01T00:00:00Z",
        "Tags": [{"Key": "ManagedBy", "Value": "archive-monorepo-infrastructure"}, {"Key": "Purpose", "Value": "archive-data"}]}
TEMPLATE = {"TemplateBody": "Resources:\n  DataVolume:\n    Type: AWS::EC2::Volume\n    DeletionPolicy: RetainExceptOnCreate\n"}


def stack(status="CREATE_COMPLETE", **outputs):
    values = {**OUTPUTS, **outputs}
    return {"Stacks": [{"StackId": "arn:aws:cloudformation:us-east-2:111122223333:stack/archival-mvp/x", "StackStatus": status,
                        "Outputs": [{"OutputKey": key, "OutputValue": value} for key, value in values.items() if value]}]}


def instance(state="running"):
    return {"Reservations": [{"Instances": [{"InstanceId": INSTANCE, "State": {"Name": state}, "InstanceType": "m7i-flex.large", "LaunchTime": "2099-01-01T00:00:00Z"}]}]}


def online(status="Online"):
    return {"InstanceInformationList": [{"InstanceId": INSTANCE, "PingStatus": status}]}


def invocation(status="Success", out="", err="", details=None):
    return {"Status": status, "StatusDetails": details or status, "StandardOutputContent": out, "StandardErrorContent": err}


REFUSED = invocation("Failed", details="AccessDenied")   # as AWS answered on 2026-12-27, 12 hours after a sign-in


def ready(**changes):
    """A finished stack with a running, connected instance."""
    answers = {
        "sts get-caller-identity": [IDENTITY], "cloudformation describe-stacks": [stack()], "ec2 describe-instances": [instance()],
        "ssm describe-instance-information": [online()], "ssm send-command": [{"Command": {"CommandId": "c-1"}}],
        "ssm get-command-invocation": [invocation(out="fine\n")], "ec2 wait": [{}],
    }
    return {**answers, **{name.replace("__", " ").replace("_", "-"): value for name, value in changes.items()}}


def new(**changes):
    """Everything that provisioning from nothing asks for."""
    answers = ready()
    answers.update({
        "cloudformation describe-stacks": [ABSENT, stack()], "ec2 describe-instances": [{"Reservations": []}, instance()], "ec2 describe-volumes": [{"Volumes": []}],
        "ec2 describe-instance-type-offerings": [{"InstanceTypeOfferings": [{"Location": "us-east-2b"}]}],
        "ssm get-parameters": [{"Parameters": [{"Value": IMAGE["ImageId"]}]}], "ec2 describe-images": [{"Images": [IMAGE]}],
        "cloudformation create-change-set": [{}],
        "cloudformation describe-change-set": [{"Status": "CREATE_COMPLETE", "Changes": [
            {"ResourceChange": {"Action": "Add", "LogicalResourceId": "Instance", "ResourceType": "AWS::EC2::Instance"}}]}],
        "cloudformation delete-change-set": [{}], "cloudformation delete-stack": [{}], "cloudformation execute-change-set": [{}],
        "cloudformation wait": [{}], "cloudformation update-termination-protection": [{}],
        "cloudformation describe-stack-events": [{"StackEvents": [
            {"LogicalResourceId": "InstanceRole", "ResourceStatus": "CREATE_FAILED", "ResourceStatusReason": "not authorized to perform iam:CreateRole"}]}],
    })
    return {**answers, **{name.replace("__", " ").replace("_", "-"): value for name, value in changes.items()}}


CHANGING = ("create", "delete", "execute", "update", "start", "stop", "send", "run", "terminate", "modify", "attach", "detach")
CONFIRMED = "create change set\narchival-mvp\n"


class Commands(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sandbox = Sandbox()
        cls.addClassCleanup(cls.sandbox.remove)
        cls.sandbox.copy_repository()

    def infra(self, *arguments, code=0, **options):
        done = self.sandbox.infra(*arguments, **options)
        self.text = done.stdout + done.stderr
        self.assertEqual(done.returncode, code, self.text)
        self.assertNotIn("no answer prepared", self.text)
        return self.text

    def changes(self):
        return [name for name in self.sandbox.names() if name.split()[1].split("-")[0] in CHANGING]

    def sent(self):
        """The scripts sent to the instance, without the parts of releases."""
        scripts = ["\n".join(request["input"]["Parameters"]["commands"]) for request in self.sandbox.requests() if request["name"] == "ssm send-command"]
        return [script for script in scripts if ".part" not in script or "bootstrap.sh" in script]


class IdentityTests(Commands):
    def test_plan_does_not_contact_aws(self):
        self.assertIn("AWS was not contacted", self.infra("plan"))
        self.assertEqual(self.sandbox.requests(), [])

    def test_wrong_region_stops_before_any_request(self):
        self.assertIn("HOME_REGION", self.infra("status", code=1, local="REGION=eu-west-1\n"))
        self.assertEqual(self.sandbox.requests(), [])

    def test_expired_sign_in(self):
        self.assertIn("aws login --profile archival", self.infra("provision", code=10, answers={"sts get-caller-identity": [EXPIRED]}))

    def test_failed_cleanup_keeps_the_exit_code(self):
        rm = self.sandbox.bin / "rm"
        self.addCleanup(rm.write_text, rm.read_text())
        rm.write_text("#!/bin/sh\nexit 1\n")
        self.infra("status", code=10, answers={"sts get-caller-identity": [EXPIRED]})

    def test_sign_in_that_expires_later(self):
        text = self.infra("runtime", code=10, answers=ready(ssm__get_command_invocation=[EXPIRED]))
        self.assertIn("may still be running", text)

    def test_commands_refused_after_12_hours(self):
        for arguments in (("runtime",), ("update", "police"), ("deploy", "police"), ("dashboard",)):
            with self.subTest(arguments):
                text = self.infra(*arguments, code=10, answers=ready(ssm__get_command_invocation=[REFUSED]))
                for part in ("AccessDenied", "did not run", "aws logout --profile archival", "aws login --profile archival"):
                    self.assertIn(part, text)
                self.assertNotIn("bootstrap", text)
                self.assertEqual(self.sandbox.names().count("ssm send-command"), 1)

    def test_wrong_account(self):
        text = self.infra("provision", code=1, answers=new(), local="ACCOUNT_ID=999988887777\n", typed=CONFIRMED)
        self.assertIn("Nothing was done", text)
        self.assertEqual(self.sandbox.names(), ["sts get-caller-identity"])

    def test_changes_need_an_expected_account(self):
        for command in ("provision", "start", "stop", "destroy", "bootstrap"):
            self.assertIn("set ACCOUNT_ID", self.infra(command, code=1, answers=ready(), local=""))
            self.assertEqual(self.changes(), [])

    def test_requests_name_the_profile_and_region(self):
        self.infra("runtime", answers=ready())
        for request in self.sandbox.requests():
            self.assertEqual(request["arguments"][:4], ["--profile", "archival", "--region", "us-east-2"])

    def test_missing_plugin(self):
        plugin = self.sandbox.bin / "session-manager-plugin"
        hidden = plugin.rename(plugin.with_suffix(".hidden"))
        self.addCleanup(hidden.rename, plugin)
        self.assertIn("plugin is not installed", self.infra("connect", code=1, answers=ready()))
        self.assertEqual(self.sandbox.requests(), [])


class PreflightTests(Commands):
    ANSWERS = {
        "sts get-caller-identity": [IDENTITY], "ec2 describe-availability-zones": [{}], "cloudformation list-stacks": [{}],
        "ec2 describe-instance-types": [{"InstanceTypes": [{"VCpuInfo": {"DefaultVCpus": 2}, "MemoryInfo": {"SizeInMiB": 8192}, "FreeTierEligible": True}]}],
        "ec2 describe-instance-type-offerings": [{"InstanceTypeOfferings": [{"Location": "us-east-2a"}]}],
        "ssm get-parameters": [{"Parameters": [{"Value": IMAGE["ImageId"]}]}], "ec2 describe-images": [{"Images": [IMAGE]}],
        "service-quotas get-service-quota": [{"Quota": {"Value": 8.0}}], "freetier get-account-plan-state": [{"accountPlanType": "FREE"}],
        "ssm describe-instance-information": [{}], "cloudformation describe-stacks": [ABSENT], "ec2 describe-volumes": [{"Volumes": []}],
    }

    def test_success_does_not_claim_write_permission(self):
        text = self.infra("preflight", answers=self.ANSWERS)
        self.assertIn("NOT CHECKED", text)
        self.assertNotIn("FAIL", text)
        self.assertEqual(self.changes(), [])

    def test_optional_checks_only_warn(self):
        answers = {**self.ANSWERS, "service-quotas get-service-quota": [DENIED], "freetier get-account-plan-state": [DENIED]}
        self.assertEqual(self.infra("preflight", answers=answers).count("WARN"), 2)

    def test_an_image_of_another_owner_fails(self):
        answers = {**self.ANSWERS, "ec2 describe-images": [{"Images": [{**IMAGE, "OwnerId": "999988887777"}]}]}
        self.assertIn("FAIL  image", self.infra("preflight", code=1, answers=answers))


class ProvisionTests(Commands):
    def test_nothing_is_created_without_both_confirmations(self):
        for typed in ("", "yes\n", "create change set\n", "create change set\nyes\n"):
            with self.subTest(typed):
                self.infra("provision", code=1, answers=new(), typed=typed)
                self.assertNotIn("cloudformation execute-change-set", self.sandbox.names())
                if "cloudformation create-change-set" in self.sandbox.names():
                    self.assertIn("cloudformation delete-change-set", self.sandbox.names(), "nothing may be left behind")

    def test_complete_run(self):
        text = self.infra("provision", answers=new(), typed=CONFIRMED)
        for state in ("[1/4]", "[2/4]", "[3/4]", "[4/4]"):
            self.assertIn(state, text)
        request = next(r["input"] for r in self.sandbox.requests() if r["name"] == "cloudformation create-change-set")
        parameters = {item["ParameterKey"]: item["ParameterValue"] for item in request["Parameters"]}
        self.assertEqual((parameters["ImageId"], parameters["AvailabilityZone"]), (IMAGE["ImageId"], "us-east-2b"))
        self.assertIn("cloudformation update-termination-protection", self.sandbox.names())
        (script,) = self.sent()
        self.assertIn(f"VOLUME_ID={VOLUME} MAY_INITIALIZE=yes MAX_RUNTIME_MINUTES=240", script)

    def test_an_existing_stack_is_not_created_again(self):
        self.assertIn("Nothing is created again", self.infra("provision", answers=ready()))
        self.assertNotIn("cloudformation create-change-set", self.sandbox.names())

    def test_other_instances_and_kept_volumes_prevent_duplicates(self):
        self.assertIn("in another stack", self.infra("provision", code=1, answers=new(ec2__describe_instances=[instance()]), typed=CONFIRMED))
        self.assertIn("EXISTING_DATA_VOLUME_ID", self.infra("provision", code=1, answers=new(ec2__describe_volumes=[{"Volumes": [KEPT]}]), typed=CONFIRMED))
        self.assertEqual(self.changes(), [])

    def test_a_kept_volume_is_attached_and_never_formatted(self):
        answers = new(cloudformation__describe_stacks=[ABSENT, stack(DataVolumeCreatedByStack="no")], ec2__describe_volumes=[{"Volumes": [KEPT]}])
        self.infra("provision", answers=answers, typed=CONFIRMED, local=f"ACCOUNT_ID=111122223333\nEXISTING_DATA_VOLUME_ID={VOLUME}\n")
        self.assertIn("MAY_INITIALIZE=no", self.sent()[0])

    def test_unfinished_and_broken_stacks(self):
        for status, message in (("CREATE_IN_PROGRESS", "still working"), ("ROLLBACK_COMPLETE", "./infra destroy")):
            self.assertIn(message, self.infra("provision", code=1, answers=new(cloudformation__describe_stacks=[stack(status)])))
            self.assertEqual(self.changes(), [])

    def test_failed_creation_gives_the_reason(self):
        text = self.infra("provision", code=1, answers=new(cloudformation__wait=[{"error": "Waiter StackCreateComplete failed"}]), typed=CONFIRMED)
        self.assertIn("InstanceRole: not authorized to perform iam:CreateRole", text)

    def test_missing_permission(self):
        self.assertIn("does not permit", self.infra("provision", code=11, answers=new(cloudformation__create_change_set=[DENIED]), typed=CONFIRMED))

    def test_missing_outputs(self):
        self.assertIn("DataVolumeId", self.infra("provision", code=1, answers=ready(cloudformation__describe_stacks=[stack(DataVolumeId="")])))
        self.assertEqual(self.changes(), [])

    def test_an_instance_that_never_connects_is_stopped(self):
        answers = ready(ssm__describe_instance_information=[{"InstanceInformationList": []}], ec2__stop_instances=[{}])
        self.assertIn("stopped to avoid charges", self.infra("provision", code=1, answers=answers))
        self.assertIn("ec2 stop-instances", self.sandbox.names())

    def test_failed_bootstrap(self):
        answers = ready(ssm__get_command_invocation=[invocation(), invocation("Failed", err="bootstrap FAILED in step \"install Docker\"")])
        text = self.infra("provision", code=1, answers=answers)
        self.assertIn("install Docker", text)
        self.assertNotIn("[4/4]", text)

    def test_an_update_that_replaces_the_instance_is_discarded(self):
        change = {"Action": "Modify", "LogicalResourceId": "Instance", "ResourceType": "AWS::EC2::Instance", "Replacement": "True"}
        answers = new(cloudformation__describe_stacks=[stack()], cloudformation__describe_change_set=[{"Status": "CREATE_COMPLETE", "Changes": [{"ResourceChange": change}]}])
        self.assertIn("must not be executed", self.infra("provision", "--update", code=1, answers=answers, typed=CONFIRMED))
        self.assertIn("cloudformation delete-change-set", self.sandbox.names())
        self.assertNotIn("cloudformation execute-change-set", self.sandbox.names())
        self.assertNotIn("cloudformation delete-stack", self.sandbox.names())


class LifecycleTests(Commands):
    def test_start(self):
        self.infra("start", answers=ready(ec2__describe_instances=[instance("stopped")], ec2__start_instances=[{}]))
        self.assertIn("ec2 start-instances", self.sandbox.names())
        self.assertIn("already running", self.infra("start", answers=ready()))
        self.assertNotIn("ec2 start-instances", self.sandbox.names())
        self.assertIn("still stopping", self.infra("start", code=1, answers=ready(ec2__describe_instances=[instance("stopping")])))
        self.assertIn("cannot be started", self.infra("start", code=1, answers=ready(ec2__describe_instances=[instance("terminated")])))

    def test_start_says_that_it_runs_if_the_check_fails(self):
        for answer, code in ((REFUSED, 10), (invocation("Failed"), 20)):
            text = self.infra("start", code=code, answers=ready(ec2__describe_instances=[instance("stopped")], ec2__start_instances=[{}],
                                                                ssm__get_command_invocation=[answer]))
            self.assertIn("is being charged", text)
            self.assertIn("./infra stop", text)

    def test_stop_ends_jobs_first(self):
        self.infra("stop", answers=ready(ec2__stop_instances=[{}]))
        names = self.sandbox.names()
        self.assertLess(names.index("ssm send-command"), names.index("ec2 stop-instances"))
        self.assertIn("stop-jobs --all --grace-seconds 900", self.sent()[0])

    def test_stop_works_when_jobs_cannot_be_ended(self):
        for changes in ({"ssm__describe_instance_information": [online("ConnectionLost")]}, {"ssm__get_command_invocation": [invocation("Failed")]},
                        {"ssm__send_command": [DENIED]}):
            self.assertIn("warning", self.infra("stop", answers=ready(ec2__stop_instances=[{}], **changes)))
            self.assertIn("ec2 stop-instances", self.sandbox.names())

    def test_a_stopped_instance_is_left_alone(self):
        self.infra("stop", answers=ready(ec2__describe_instances=[instance("stopped")]))
        self.assertEqual(self.changes(), [])

    def test_commands_need_a_connected_instance(self):
        self.assertIn("./infra start", self.infra("runtime", code=1, answers=ready(ec2__describe_instances=[instance("stopped")])))
        self.assertIn("ConnectionLost", self.infra("runtime", code=1, answers=ready(ssm__describe_instance_information=[online("ConnectionLost")])))

    def test_status_shows_each_state(self):
        answers = ready(ec2__describe_volumes=[{"Volumes": [KEPT]}], ec2__describe_instance_status=[{"InstanceStatuses": []}],
                        ssm__get_command_invocation=[invocation(out="bootstrap: failed\n")])
        text = self.infra("status", answers=answers)
        for part in ("CREATE_COMPLETE", "running", "Systems Manager: Online", "bootstrap: failed", "instance unknown"):
            self.assertIn(part, text)

    def test_text_from_the_instance_cannot_control_the_terminal(self):
        self.assertNotIn("\x1b", self.infra("logs", "police", answers=ready(ssm__get_command_invocation=[invocation(out="\x1b]0;x\x07 text")])))


class RemoteTests(Commands):
    def test_pull_findings(self):
        text = self.infra("pull-findings", "police", answers=ready(ssm__start_session=["FINDER 0\r\nEND-FINDER\r\n"]))
        self.assertIn("Verified 0 files", text)
        self.assertEqual(self.changes(), ["ssm start-session"])
        args = self.sandbox.requests()[-1]["arguments"]
        self.assertEqual(args[args.index("--target") + 1], INSTANCE)
        self.assertIn("AWS-StartInteractiveCommand", args)
        text = self.infra("pull-findings", "police", "--checks", answers=ready(ssm__start_session=["FINDER 0\nEND-FINDER\n"]))
        self.assertIn("0 website checks", text)
        self.assertIn("/srv/archival/police/verifications", self.sandbox.requests()[-1]["arguments"][-1])
        text = self.infra("pull-findings", "police", "--maps", answers=ready(ssm__start_session=["FINDER 0\nEND-FINDER\n"]))
        self.assertIn("police-archival/data/maps", text)
        self.assertIn("/srv/archival/police/archive/maps", self.sandbox.requests()[-1]["arguments"][-1])
        text = self.infra("pull-findings", "police", "--submissions", answers=ready(ssm__start_session=["FINDER 0\nEND-FINDER\n"]))
        self.assertIn("police-archival/data/wayback", text)
        self.assertIn("/srv/archival/police/wayback", self.sandbox.requests()[-1]["arguments"][-1])
        text = self.infra("wayback", "list", code=1, answers=ready(ssm__start_session=["FINDER 0\nEND-FINDER\n", "WAYBACK-RUNNING\n"]))
        self.assertIn("only one place may submit", text)
        self.assertIn("/srv/archival/police/archive", self.sandbox.requests()[-1]["arguments"][-1])
        self.assertIn("no finder output", self.infra("pull-findings", "police", code=1, answers=ready(ssm__start_session=["session ended"])))

    def test_arguments(self):
        for arguments, expected in ((("extend", "2h"), "extend 2h"), (("disk-usage",), "disk"), (("logs", "police", "--lines", "50"), "logs police --lines 50"),
                                    (("up", "police", "--profile", "anthropic-api"), "up police --profile anthropic-api")):
            self.infra(*arguments, answers=ready())
            self.assertEqual(self.sent(), [f"/usr/local/sbin/archival {expected}"])

    def test_the_wayback_job_on_this_mac(self):
        for arguments, code, expected in (((), 2, "usage"), (("list", "x"), 2, "usage"), (("show", "x"), 2, "usage"), (("count",), 1, "Python for this is missing"), (("run",), 1, "Python for this is missing")):
            self.assertIn(expected, self.infra("wayback", *arguments, code=code))
        project = self.sandbox.repository / "police-archival"
        for name in ("data", ".venv"):   # The tests of this class share one repository.
            self.addCleanup(shutil.rmtree, project / name, ignore_errors=True)
        python = project / ".venv/bin/python"
        python.parent.mkdir(parents=True)
        python.write_text('#!/bin/bash\necho "ran $* in $PYTHONPATH"\nexit 3\n')
        python.chmod(0o755)
        self.assertIn("no list yet", self.infra("wayback", "run", code=1))
        (project / "data/wayback").mkdir(parents=True, exist_ok=True)
        (project / "data/wayback/addresses.json").write_text("{}")
        (project / "data/wayback/submissions.jsonl").write_text('{"url": "https://x.example/", "status": "saved", "first_copy_before": "none"}\n')
        text = self.infra("wayback", "count", "--category", "news", code=3)
        self.assertIn(f"ran -m police_archive.wayback.submit --on-mac {project}/data/wayback --category news in {project}/src", text)
        text = self.infra("wayback", "run", "--limit", "5", code=3)
        self.assertIn(f"--on-mac {project}/data/wayback --live --limit 5", text)
        self.assertIn(f"ran -m police_archive.wayback.publish now {project}/data/wayback in {project}/src", text)   # however the job ended
        self.assertIn("publish now", self.infra("wayback", "fingerprint", code=3))
        python.write_text('#!/bin/bash\necho "$2 $3 $$" >>"$0.log"\n[[ $3 != daily ]] || exec sleep 60\n[[ $3 == now ]] || sleep 1\n')
        self.infra("wayback", "run")
        log = [line.split() for line in (python.parent / "python.log").read_text().splitlines()]
        self.assertEqual(sorted(line[0].rpartition(".")[2] for line in log[:2]), ["publish", "submit"])   # side by side
        self.assertEqual(log[2][:2], ["police_archive.wayback.publish", "now"])
        (daily,) = [int(line[2]) for line in log if line[1] == "daily"]
        with self.assertRaises(ProcessLookupError):   # It ends with the job.
            os.kill(daily, 0)
        self.assertEqual(self.sandbox.requests(), [])   # no AWS

    def test_wrong_arguments_are_not_sent(self):
        for arguments in (("extend", "2h;reboot"), ("extend",), ("extend", ""), ("logs", "$(id)"), ("logs", "police", "--lines", "1;id"), ("up", "all"),
                          ("up", "police", "--profile", "a b"), ("test",), ("runtime", "x"), ("deploy",), ("deploy", "other"), ("collect", "police"),
                          ("delete-archive-volume",), ("delete-archive-volume", "all"), ("pull-findings",), ("pull-findings", "curriculum"),
                          ("pull-findings", "police", "../file")):
            with self.subTest(arguments):
                self.infra(*arguments, code=2, answers=ready())
                self.assertEqual(self.sandbox.requests(), [])

    def test_failure_on_the_instance_is_passed_on(self):
        self.assertIn("ended with Failed", self.infra("test", "police", code=20, answers=ready(ssm__get_command_invocation=[invocation("Failed", err="archival: x")])))
        text = self.infra("test", "police", code=20, answers=ready(ssm__get_command_invocation=[invocation("TimedOut", details="Execution Timed Out")]))
        self.assertIn("ended with TimedOut (Execution Timed Out)", text)


class DeployTests(Commands):
    def test_both_projects_are_sent_separately(self):
        self.infra("deploy", "all", answers=ready())
        commands = [script.split()[1:3] for script in self.sent()]
        self.assertEqual(commands, [["install-release", "curriculum"], ["build", "curriculum"], ["install-release", "police"], ["build", "police"]])

    def test_every_project_needs_every_digest(self):
        path = self.sandbox.repository / "images/pins.conf"
        for name in ("PYTHON", "CLAMAV_AMD64"):
            path.write_text(synthetic_pins(**{name: "MISSING"}))
            self.sandbox.commit("a digest is missing")
            path.write_text(synthetic_pins())   # complete, but not committed: the commit counts
            for project in ("police", "curriculum"):
                with self.subTest(name, project=project):
                    text = self.infra("deploy", project, code=1, answers=ready())
                    self.assertIn(f"{name}: docker buildx imagetools inspect", text)
                    self.assertIn("Nothing was sent", text)
                    self.assertEqual(self.sandbox.requests(), [])
            self.sandbox.git("reset", "--quiet", "--hard", "HEAD~1")

    def test_departments_are_sent_as_a_list(self):
        path = self.sandbox.repository / "police-archival/data/remaining.yaml"
        path.parent.mkdir(exist_ok=True)
        self.addCleanup(path.unlink)
        path.write_text("schema_version: 1\ndepartments:\n  - id: one\n  - id: two\n")
        self.assertIn("2 departments", self.infra("send-departments", "police", str(path), answers=ready()))
        self.assertRegex(self.sent()[0], r"archival add-departments police --sha256 [0-9a-f]{64} --parts 1\b")
        for arguments, code in (((), 2), (("curriculum", str(path)), 2), (("police", str(path) + "x"), 1), (("police", str(self.sandbox.repository / "infra")), 1)):
            with self.subTest(arguments):
                before = len(self.sandbox.requests())
                self.infra("send-departments", *arguments, code=code, answers=ready())
                self.assertEqual(self.sandbox.requests()[before:], [])

    def test_the_arm64_scanner_is_not_needed_on_aws(self):
        (self.sandbox.repository / "images/pins.conf").write_text(synthetic_pins(CLAMAV_ARM64="MISSING"))
        self.sandbox.commit("no ARM64 digest")
        self.addCleanup(self.sandbox.git, "reset", "--quiet", "--hard", "HEAD~1")
        self.infra("deploy", "police", "--no-build", answers=ready())

    def test_uncommitted_files_are_not_sent(self):
        secret = self.sandbox.repository / "police-archival/.env"
        secret.write_text("KEY=not-for-aws\n")
        self.addCleanup(secret.unlink)
        self.assertIn("not included", self.infra("deploy", "police", "--no-build", answers=ready()))
        self.assertNotIn("not-for-aws", json.dumps(self.sandbox.requests()))

    def test_tracked_secrets_stop_the_deployment(self):
        secret = self.sandbox.repository / "police-archival/secrets"
        secret.mkdir()
        (secret / "openai_api_key").write_text("synthetic\n")
        self.sandbox.commit("a mistake")
        self.addCleanup(self.sandbox.git, "reset", "--quiet", "--hard", "HEAD~1")
        self.assertIn("Nothing was sent", self.infra("deploy", "police", code=1, answers=ready()))
        self.assertEqual(self.sent(), [])

    def test_unknown_commit(self):
        self.assertIn("not a commit", self.infra("deploy", "police", "--ref", "nowhere", code=1, answers=ready()))

    def test_commands_that_print_nothing_leave_no_empty_lines(self):
        text = self.infra("deploy", "police", "--no-build", answers=ready(ssm__get_command_invocation=[invocation(out="")]))
        self.assertIn("parts", text)
        self.assertNotIn("\n\n", text)

    def test_a_lost_part_stops_the_deployment(self):
        self.infra("deploy", "police", code=20, answers=ready(ssm__get_command_invocation=[invocation("TimedOut")]))
        self.assertEqual(self.sent(), [])


class DashboardTests(Commands):
    def test_wayback_record_on_this_mac(self):
        record = self.sandbox.repository / "police-archival/data/wayback/submissions.jsonl"
        record.parent.mkdir(parents=True, exist_ok=True)
        self.addCleanup(record.unlink)
        record.write_text('{"url":"https://pd.example/local"}\n')
        for fingerprint, verified in (("0 " + hashlib.sha256(b"").hexdigest(), True), ("3 " + "0" * 64, False)):
            text = self.infra("dashboard", "--port", "18743", answers=ready(ssm__get_command_invocation=[invocation(out=fingerprint + "\n")],
                                                                          ssm__start_session=[{}]))
            self.assertIn("http://localhost:18743", text)
            self.assertEqual("Wayback saves on this Mac are included" in text, verified)
            self.assertEqual("could not verify" in text, not verified)
            self.assertNotIn("pd.example", str(self.sandbox.requests()))
            self.assertIn("submissions.jsonl", self.sent()[0])
            parameter = self.sandbox.requests()[-1]["arguments"][-1]
            self.assertRegex(parameter, r"^portNumber=8700,localPortNumber=\d+$")
            self.assertFalse(parameter.endswith("=18743"))   # Either way the page adds the job on this Mac.
        program = self.sandbox.repository / "infrastructure/scripts/dashboard_local.py"
        self.addCleanup(program.write_text, program.read_text())
        program.write_text("import sys\nprint(sys.argv[2:])\n")   # The real one would wait for Ctrl+C.
        text = self.infra("dashboard", answers=ready(ec2__describe_instances=[instance("stopped")]))
        self.assertIn("['8700', 'off', 'stopped']", text)
        self.assertNotIn("ssm send-command", self.sandbox.names())
        record.write_text("")   # Nothing to show here.
        self.assertIn("./infra start", self.infra("dashboard", code=1, answers=ready(ec2__describe_instances=[instance("stopped")])))

    def test_it_forwards_one_port(self):
        for arguments, port in (((), "8700"), (("--port", "8800"), "8800")):
            text = self.infra("dashboard", *arguments, answers=ready(ssm__start_session=[{}]))
            self.assertIn(f"http://localhost:{port}", text)
            session = self.sandbox.requests()[-1]["arguments"]
            self.assertEqual(session[4:], ["ssm", "start-session", "--target", INSTANCE, "--document-name", "AWS-StartPortForwardingSession",
                                           "--parameters", f"portNumber=8700,localPortNumber={port}"])

    def test_before_it_is_installed(self):
        text = self.infra("dashboard", code=1, answers=ready(ssm__get_command_invocation=[invocation("Failed")]))
        self.assertIn("./infra bootstrap", text)
        self.assertNotIn("ssm start-session", self.sandbox.names())

    def test_wrong_arguments(self):
        for arguments in (("x",), ("--port", "80"), ("--port", "8700,host=x"), ("--port",)):
            self.infra("dashboard", *arguments, code=2, answers=ready())
            self.assertEqual(self.sandbox.requests(), [])


class UpdateTests(Commands):
    def commit(self, name):
        return subprocess.run(["git", "-C", str(self.sandbox.repository), "rev-parse", name], capture_output=True, text=True, check=True).stdout.strip()

    def update(self, *arguments, installed="HEAD", bootstrap="complete", jobs="no collection job is running", code=0, **changes):
        commit = self.commit(installed) if installed != "none" else "none"
        answers = ready(ssm__get_command_invocation=[invocation(out=f"{commit}\n{bootstrap}\n{jobs}\n"), invocation(out="fine\n")])
        text = self.infra("update", *arguments, code=code, answers={**answers, **changes})
        return text, ["bootstrap" if "bootstrap.sh" in script else script.split()[1] for script in self.sent()[1:]]

    def test_the_whole_way(self):
        text, steps = self.update("police")
        self.assertEqual(steps, ["down", "install-release", "build", "test", "up", "verify"])
        self.assertIn("No collection was started", text)
        self.assertNotRegex("\n".join(self.sent()), "authorize|collect ")

    def test_host_tools_are_updated_when_they_changed(self):
        expected = ["down", "bootstrap", "install-release", "build", "test", "up", "verify"]
        self.assertEqual(self.update("police", installed="none")[1], expected)
        self.assertEqual(self.update("police", bootstrap="incomplete")[1], expected)
        path = self.sandbox.repository / "infrastructure/host/firewall.sh"
        path.write_text(path.read_text() + "# changed\n")
        self.sandbox.commit("host tools")
        self.addCleanup(self.sandbox.git, "reset", "--quiet", "--hard", "HEAD~1")
        self.assertEqual(self.update("police", installed="HEAD~1")[1], expected)

    def test_a_running_collection_is_not_ended_by_accident(self):
        for jobs in ("archival-job-police-1  Up 2 hours", ""):
            text, steps = self.update("police", jobs=jobs, code=1)
            self.assertEqual(steps, [])
            self.assertIn("Nothing was changed", text)
        self.assertEqual(self.update("police", "--end-jobs", "--profile", "openai-cli", jobs="archival-job-police-1  Up 2 hours")[1][0], "down")
        self.assertIn("/usr/local/sbin/archival up police --profile openai-cli", self.sent())

    def test_an_error_ends_it(self):
        commit = self.commit("HEAD")
        answers = [invocation(out=f"{commit}\ncomplete\nno collection job is running\n"), invocation("Failed", err="archival: x")]
        self.infra("update", "police", code=20, answers=ready(ssm__get_command_invocation=answers))
        self.assertEqual(len(self.sent()), 2)   # nothing after "down"

    def test_wrong_arguments(self):
        for arguments in ((), ("all",), ("police", "--profile", "a b"), ("police", "x")):
            self.infra("update", *arguments, code=2, answers=ready())
            self.assertEqual(self.sandbox.requests(), [])


class DestroyTests(Commands):
    def answers(self, **changes):
        return ready(**{"cloudformation__get_template": [TEMPLATE], "ec2__describe_instances": [instance("stopped")],
                        "cloudformation__list_stack_resources": [{"StackResourceSummaries": [
                            {"LogicalResourceId": name, "ResourceType": "AWS::X", "ResourceStatus": "CREATE_COMPLETE", "PhysicalResourceId": name} for name in ("Instance", "DataVolume")]}],
                        "cloudformation__update_termination_protection": [{}], "cloudformation__delete_stack": [{}], "cloudformation__wait": [{}],
                        "ec2__describe_volumes": [{"Volumes": [KEPT]}], **changes})

    def test_it_needs_the_exact_phrase(self):
        for typed in ("", "yes\n", "destroy\n"):
            self.infra("destroy", code=1, answers=self.answers(), typed=typed)
            self.assertEqual(self.changes(), [])

    def test_the_archive_volume_is_kept(self):
        text = self.infra("destroy", answers=self.answers(), typed="destroy archival-mvp\n")
        self.assertRegex(text, r"KEEP +DataVolume")
        self.assertRegex(text, r"DELETE +Instance")
        self.assertIn(f"EXISTING_DATA_VOLUME_ID={VOLUME}", text)
        self.assertIn("cloudformation delete-stack", self.sandbox.names())
        self.assertNotIn("ec2 delete-volume", self.sandbox.names())

    def test_a_template_that_would_delete_the_archive_is_refused(self):
        unsafe = {"TemplateBody": TEMPLATE["TemplateBody"].replace("RetainExceptOnCreate", "Delete")}
        self.assertIn("Nothing was deleted", self.infra("destroy", code=1, answers=self.answers(cloudformation__get_template=[unsafe]), typed="destroy archival-mvp\n"))
        self.assertEqual(self.changes(), [])

    def test_deleting_the_archive_needs_two_phrases_and_a_free_volume(self):
        both = f"permanently delete {VOLUME}\nI have a copy or do not need the archive\n"
        free = self.answers(cloudformation__describe_stacks=[ABSENT], ec2__delete_volume=[{}])
        for typed in ("", both.splitlines()[0] + "\n"):
            self.infra("delete-archive-volume", VOLUME, code=1, answers=free, typed=typed)
            self.assertEqual(self.changes(), [])
        self.infra("delete-archive-volume", VOLUME, code=1, answers=self.answers(), typed=both)
        self.assertEqual(self.changes(), [])
        attached = {**free, "ec2 describe-volumes": [{"Volumes": [{**KEPT, "State": "in-use"}]}]}
        self.infra("delete-archive-volume", VOLUME, code=1, answers=attached, typed=both)
        self.assertEqual(self.changes(), [])
        self.infra("delete-archive-volume", VOLUME, answers=free, typed=both)
        self.assertEqual(self.changes(), ["ec2 delete-volume"])


if __name__ == "__main__":
    unittest.main()
