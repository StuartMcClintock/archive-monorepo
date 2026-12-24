"""Both projects must pin every external image in the same way, locally and on AWS. Reads files, and runs only images/pins.py.

A missing digest does not fail these tests, because it is a fact about pins.conf and not a mistake in the rules. `./infra validate`,
`./infra deploy` and Docker Compose fail on it.
"""
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from .support import CAN_READ_YAML, INFRASTRUCTURE, REPOSITORY, _fill, load_yaml, merged_compose, synthetic_pins

import host_core
import pins

FOLDERS = ("curriculum-archival", "police-archival")
VARIABLE = r"\$\{%s_%s:\?[^}]+\}"
REFERENCE = VARIABLE % (r"([A-Z]+)", "IMAGE") + "@sha256:" + VARIABLE % (r"\1", "SHA256")


def run_pins(*arguments, text=None):
    with tempfile.TemporaryDirectory() as folder:
        extra = []
        if text is not None:
            path = Path(folder) / "pins.conf"
            path.write_text(text)
            extra = ["--file", str(path)]
        return subprocess.run([sys.executable, "-I", str(REPOSITORY / "images/pins.py"), *arguments, *extra], capture_output=True, text=True)


def build_files(pattern):
    """Matching files, without what Git ignores by convention (data, secrets, vendor, virtual environments)."""
    skipped = {"data", "secrets", "vendor", ".venv", "venv", ".git", "node_modules"}
    return sorted(path for path in REPOSITORY.rglob(pattern) if not skipped & set(path.relative_to(REPOSITORY).parts))


class PinsTests(unittest.TestCase):
    def test_the_real_file_is_well_formed(self):
        self.assertEqual(set(pins.read_pins(pins.PINS.read_text())), set(pins.ALLOWED))

    def test_mistakes_are_refused(self):
        good = synthetic_pins()
        digest = "sha256:" + "ab" * 32
        for change, message in (
            (("python:3.12.16-", "python:3.13.1-"), "supported version"), (("python:3.12.16-slim", "python:3.12-slim"), "supported version"),
            (("clamav/clamav:1.5.5_base", "clamav/clamav:stable_base"), "supported version"), (("=node:", "=someone/node:"), "supported version"),
            (("\nDEBIAN=", "\n# DEBIAN="), "lacks DEBIAN"), (("\nDEBIAN=", "\nUBUNTU="), "is not one of"), (("\nDEBIAN=", "\nPYTHON="), "set twice"),
        ):
            with self.subTest(change), self.assertRaisesRegex(pins.Problem, message):
                self.assertIn(change[0], good)
                pins.read_pins(good.replace(*change))
        for value in ("", "sha256:", "sha256:" + "a" * 63, "sha256:" + "A" * 64, "sha512:" + "a" * 64, "latest", digest + " # note"):
            with self.subTest(value), self.assertRaisesRegex(pins.Problem, "64 lowercase hex digits"):
                pins.read_pins(synthetic_pins(PYTHON=value))
        with self.assertRaisesRegex(pins.Problem, "same digest"):
            pins.read_pins(synthetic_pins(CLAMAV_AMD64=digest, CLAMAV_ARM64=digest))

    def test_a_missing_digest_stops_everything(self):
        for name in pins.ALLOWED:
            text = synthetic_pins(**{name: "MISSING"})
            done = run_pins("check", text=text)
            self.assertEqual(done.returncode, 1, name)
            self.assertIn(f"{name}: docker buildx imagetools inspect ", done.stderr)
            platforms = {"CLAMAV_AMD64": ["amd64"], "CLAMAV_ARM64": ["arm64"]}.get(name, ["amd64", "arm64"])
            for platform in ("amd64", "arm64"):
                self.assertEqual(run_pins("env", "--platform", platform, text=text).returncode, int(platform in platforms), (name, platform))

    def test_each_platform_gets_its_own_scanner(self):
        for platform, repository in (("amd64", "clamav/clamav:"), ("arm64", "clamav/clamav-debian:")):
            values = pins.variables(pins.read_pins(synthetic_pins()), platform)
            self.assertTrue(values["CLAMAV_IMAGE"].startswith(repository))
            self.assertEqual(list(values), pins.VARIABLES)

    def test_the_shell_variables(self):
        script = 'eval "$("$0" -I "$1" env --shell --platform arm64 --file "$2")"; echo "$? ${PYTHON_IMAGE-unset} ${PYTHON_SHA256-unset}"'
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "pins.conf"
            for text, expected in ((synthetic_pins(), f"0 python:3.12.16-slim-bookworm {1:064x}"), (synthetic_pins(NODE="MISSING"), "1 unset unset")):
                path.write_text(text)
                done = subprocess.run(["/bin/sh", "-c", script, sys.executable, str(REPOSITORY / "images/pins.py"), str(path)], capture_output=True, text=True,
                                      env={"PATH": os.environ["PATH"], "PYTHON_IMAGE": "older", "PYTHON_SHA256": "older"})
                self.assertEqual(done.stdout.strip(), expected, "after a failure, older values must be gone")


class DockerfileTests(unittest.TestCase):
    def test_every_external_image_comes_from_a_pinned_argument(self):
        files = build_files("*Dockerfile*")
        self.assertGreaterEqual(len(files), 10)
        for path in files:
            with self.subTest(str(path.relative_to(REPOSITORY))):
                text, stages = path.read_text(), set()
                for source, stage in re.findall(r"(?im)^\s*FROM\s+(?:--\S+\s+)*(\S+)(?:\s+AS\s+(\S+))?", text):
                    if source not in stages:
                        name = re.fullmatch(r"\$\{(PYTHON|DEBIAN|NODE)_IMAGE\}", source)
                        self.assertTrue(name, f"FROM {source}")
                        self.assertRegex(text, rf"(?m)^ARG {name.group(1)}_IMAGE$", "a default would allow an image without a digest")
                    stages.add(stage)
                self.assertTrue(stages)
                for source in re.findall(r"(?i)(?:--from=|[,\s]from=)([^\s,]+)", text):
                    self.assertIn(source, stages)
                self.assertNotRegex(text, r"(?i)#\s*syntax\s*=", "this would fetch another image, for the build itself")


@unittest.skipUnless(CAN_READ_YAML, "needs PyYAML or Ruby to read YAML")
class ComposeTests(unittest.TestCase):
    def files(self):
        found = [path for pattern in ("*compose*.y*ml", "compose/*.yaml") for path in build_files(pattern)]
        self.assertEqual({str(path.relative_to(REPOSITORY)) for path in found}, {f"{folder}/compose.yaml" for folder in FOLDERS} | {
            "infrastructure/compose/curriculum.yaml", "infrastructure/compose/police.yaml"}, "a new Compose file needs the same rules")
        return [(path, load_yaml(path)["services"]) for path in found]

    def test_both_projects_write_the_digest_into_the_reference(self):
        """So plain `docker compose` cannot use an image without one either, whatever is in .env."""
        for path, services in self.files():
            for name, service in services.items():
                with self.subTest(f"{path.parent.name}/{path.name} {name}"):
                    arguments = (service.get("build") or {}).get("args") or {}
                    images = {key: value for key, value in arguments.items() if key.endswith("_IMAGE")}
                    if service.get("build"):
                        self.assertEqual(len(images), 1)
                        self.assertRegex(service.get("image", "x:local"), r":local$")
                    elif service.get("image"):
                        images = {"CLAMAV_IMAGE": service["image"]}
                    else:
                        self.assertIn(path.parent.name, "compose", "only an override may leave out both")
                    for key, value in images.items():
                        match = re.fullmatch(REFERENCE, value)
                        self.assertTrue(match, value)
                        self.assertEqual(f"{match.group(1)}_IMAGE", key)

    def test_compose_stops_without_a_digest(self):
        values = pins.variables(pins.read_pins(synthetic_pins()), "arm64")
        for folder in FOLDERS:
            config = load_yaml(REPOSITORY / folder / "compose.yaml")
            _fill(config, values)
            used = {name for name in re.findall(r"\$\{([A-Z0-9_]+):\?", (REPOSITORY / folder / "compose.yaml").read_text())}
            self.assertGreaterEqual(used, {"PYTHON_SHA256", "CLAMAV_SHA256"})
            self.assertLessEqual(used, set(pins.VARIABLES))
            for name in used:
                with self.subTest(folder, missing=name), self.assertRaises(KeyError):
                    _fill(config, {**values, name: ""})

    def test_the_instance_refuses_an_unpinned_image(self):
        values = pins.variables(pins.read_pins(synthetic_pins()), "amd64")
        for project, service in (("curriculum", "converter"), ("curriculum", "inference-openai"), ("police", "processor"), ("police", "test")):
            config, release = merged_compose(project, host_core.PROJECTS[project]["folder"], values)
            self.assertEqual(host_core.compose_problems(project, config, release, 2), [])
            for bad in ("python:3.12.16-slim-bookworm", "python@sha256:" + "0" * 64, "python:3.12@sha256:0", ""):
                arguments = config["services"][service]["build"]["args"]
                (key,) = [name for name in arguments if name.endswith("_IMAGE")]
                arguments[key] = bad
                self.assertIn(f"{service}: uses an image that is not pinned", "\n".join(host_core.compose_problems(project, config, release, 2)))
            config["services"]["clamd"]["image"] = "clamav/clamav:stable_base"
            self.assertIn("clamd: uses an image that is not pinned", "\n".join(host_core.compose_problems(project, config, release, 2)))

    def test_malware_definitions_stay_separate_from_the_image(self):
        """Pinning the scanner must not freeze what it recognizes."""
        for name in ("CLAMAV_AMD64", "CLAMAV_ARM64"):
            self.assertTrue(pins.read_pins(pins.PINS.read_text())[name][0].endswith("_base"), "other images contain definitions")
        for folder, volume in (("curriculum-archival", "clamav-db"), ("police-archival", "clamav_definitions")):
            services = load_yaml(REPOSITORY / folder / "compose.yaml")["services"]
            self.assertEqual(services["clamav-update"]["entrypoint"][0], "freshclam")
            self.assertIn(f"{volume}:/var/lib/clamav", services["clamav-update"]["volumes"])
            self.assertIn(f"{volume}:/var/lib/clamav:ro", services["clamd"]["volumes"])
            self.assertEqual(services["clamav-update"]["image"], services["clamd"]["image"])


class OneSourceTests(unittest.TestCase):
    def test_no_other_file_sets_an_image(self):
        for path in ("police-archival/.env.example", "curriculum-archival/.env.example", "infrastructure/config/defaults.env", "infrastructure/config/local.env.example",
                     "infrastructure/host/templates/police.env", "infrastructure/host/templates/curriculum.env"):
            self.assertNotRegex((REPOSITORY / path).read_text(), r"(?m)^#?\s*(PYTHON|DEBIAN|NODE|CLAMAV)_\w*=", path)

    def test_aws_uses_the_pins_of_the_deployed_commit(self):
        shared, host = (INFRASTRUCTURE / "scripts/lib.sh").read_text(), (INFRASTRUCTURE / "host/archival").read_text()
        for name in ("deploy", "update"):
            script = (INFRASTRUCTURE / f"scripts/{name}.sh").read_text()
            self.assertLess(0, script.index("check_release "), name)
            self.assertLess(script.index("check_release "), script.index("install_release "), name)
            self.assertNotIn("send_artifact", script)
        self.assertIn('send_artifact "$1" "$RELEASE"', shared)
        self.assertIn('show "$RELEASE:images/pins.conf"', shared)
        self.assertIn('check --platform amd64 --file "$WORK/pins.conf"', shared)
        self.assertIn('str(unpacked / "images/pins.py"), "env", "--platform", "amd64"', host)
        # Beside the release that it belongs to, so that a failed deployment cannot change the pins of the one in use.
        self.assertIn('(unpacked / "images.env").write_text(pins)', host)
        self.assertIn('"--env-file", str(release / "images.env")', host)


if __name__ == "__main__":
    unittest.main()
