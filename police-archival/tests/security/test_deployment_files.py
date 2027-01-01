"""Static checks that the shipped deployment keeps its isolation properties.

These read files only. They show what the configuration asks for, not what a host enforces.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Any, get_args

import yaml

from police_archive.config import SearchProvider, ServiceSettings
from police_archive.gateway.app import SITE_PROXY_HOST, SITE_PROXY_PORT
from police_archive.llm.contract import OPTIONS
from police_archive.lookup.providers import PROVIDERS, secret_name
from police_archive.security.preflight import _FORBIDDEN_PATHS

ROOT = Path(__file__).parents[2]
COMPOSE: dict[str, Any] = yaml.safe_load((ROOT / "compose.yaml").read_text())
SERVICES: dict[str, dict[str, Any]] = COMPOSE["services"]


class ComposeTests(unittest.TestCase):
    def test_every_service_is_hardened(self) -> None:
        for name, service in SERVICES.items():
            with self.subTest(name):
                self.assertTrue(service["read_only"])
                self.assertEqual(service["cap_drop"], ["ALL"])
                profile = ["seccomp:./docker/seccomp-chromium.json"] if name == "browser" else []
                self.assertEqual(service["security_opt"], ["no-new-privileges:true", *profile])
                self.assertNotIn(str(service["user"]).split(":")[0], ("0", "root"))
                for limit in ("pids_limit", "cpus", "mem_limit", "memswap_limit"):
                    self.assertTrue(service[limit])
                forbidden = {"privileged", "cap_add", "ports", "devices", "pid", "extra_hosts"}
                self.assertFalse(forbidden & set(service))
                self.assertNotEqual(service.get("network_mode"), "host")

    def test_mounts_are_project_specific(self) -> None:
        for name, service in SERVICES.items():
            for mount in service.get("volumes", []):
                with self.subTest(name, mount=mount):
                    self.assertNotRegex(mount, r"docker\.sock|\.ssh|\.aws|\.git|^~|^/")
                    source = mount.split(":/")[0]
                    named = source in COMPOSE["volumes"]
                    allowed = (r"^\./(config|docker)/[\w.-]+$|^\$\{(ARCHIVE_DIR:-\./data/archive"
                               r"|FINDER_DIR:-\./data/finder)\}$")
                    if name == "verifier":
                        allowed += (r"|^\$\{FINDER_DIR:-\./data/finder\}/results$"
                                    r"|^\./data/verifications$")
                    if name == "wayback":
                        allowed += r"|^\./data/(wayback|reviews)$"
                    if name == "reviewer":
                        allowed += r"|^\./data/reviews$"
                    self.assertTrue(named or re.match(allowed, source))

    def test_network_topology(self) -> None:
        internal = {name for name, net in COMPOSE["networks"].items() if net.get("internal")}
        self.assertLessEqual(set(SERVICES["collector"]["networks"]), internal)
        for name in ("processor", "clamd"):
            self.assertEqual(SERVICES[name]["network_mode"], "none")
            self.assertNotIn("networks", SERVICES[name])
        # Chromium's only way out is the gateway, on a network that nothing else joins.
        self.assertEqual(SERVICES["browser"]["networks"], ["browse_internal"])
        self.assertIn("browse_internal", internal)
        members = {name for name, item in SERVICES.items()
                   if "browse_internal" in item.get("networks", [])}
        self.assertEqual(members, {"browser", "gateway"})
        self.assertFalse({"volumes", "secrets"} & set(SERVICES["browser"]))
        gateway = SERVICES["gateway"]["networks"]
        self.assertEqual([name for name in gateway if gateway[name]], ["browse_internal"])
        self.assertEqual(gateway["browse_internal"], {"aliases": [SITE_PROXY_HOST]})
        self.assertEqual(
            SERVICES["browser"]["environment"],
            {"SITE_PROXY": f"http://{SITE_PROXY_HOST}:{SITE_PROXY_PORT}",
             "BROWSER_TABS": "${BROWSER_TABS:-4}"},
        )
        # The gateway shares no network with any LLM service, so neither can relay for the other.
        llm = {name: set(item["networks"]) for name, item in SERVICES.items() if "llm-" in name}
        self.assertEqual(len(llm), 6)
        for name, networks in llm.items():
            self.assertFalse(networks & set(SERVICES["gateway"]["networks"]), name)
        # A CLI has no route out except through the proxy for its own provider.
        for provider, other in (("openai", "anthropic"), ("anthropic", "openai")):
            private = f"{provider}_cli_internal"
            self.assertEqual(
                llm[f"llm-{provider}-cli"],
                {"llm_internal", "finder_llm_internal", "review_llm_internal", private}
            )
            self.assertLessEqual(llm[f"llm-{provider}-cli"], internal)
            self.assertEqual(llm[f"llm-{provider}-egress"], {private, "llm_egress"})
            self.assertNotIn(private, llm[f"llm-{other}-egress"])

    def test_the_finder_is_apart_from_everything_that_collects(self) -> None:
        internal = {name for name, net in COMPOSE["networks"].items() if net.get("internal")}
        networks = {name: set(item.get("networks", [])) for name, item in SERVICES.items()}
        self.assertEqual(networks["finder"], {"finder_llm_internal", "lookup_internal"})
        self.assertLessEqual(networks["finder"], internal)
        self.assertEqual(networks["lookup"], {"lookup_internal", "lookup_egress"})
        for name, joined in networks.items():
            shared = joined & (networks["finder"] | networks["lookup"])
            if name.startswith("llm-") and not name.endswith("-egress"):
                self.assertEqual(shared, {"finder_llm_internal"})  # Never with the lookup service.
            elif name not in ("finder", "lookup"):
                self.assertFalse(shared, name)
        # It can read neither the archive nor the approved websites, so it can change neither.
        targets = {mount.split(":/")[-1] for mount in SERVICES["finder"]["volumes"]}
        self.assertEqual(targets, {"config/collection.yaml:ro", "data/finder",
                                   "config/deployment-attestation.yaml:ro"})
        self.assertEqual(SERVICES["lookup"]["volumes"],
                         ["./config/collection.yaml:/config/collection.yaml:ro"])
        host, port = ServiceSettings().lookup_url.removeprefix("http://").split(":")
        self.assertIn(host, SERVICES)
        code = (ROOT / "src/police_archive/lookup/service.py").read_text()
        self.assertIn(f"port={port}", code)

    def test_the_reviewer_reaches_the_model_only(self) -> None:
        """It reads the texts of call logs, so it can neither send them anywhere nor change them."""
        service = SERVICES["reviewer"]
        self.assertEqual(service["networks"], ["review_llm_internal"])
        self.assertTrue(COMPOSE["networks"]["review_llm_internal"]["internal"])
        members = {n for n, s in SERVICES.items()
                   if "review_llm_internal" in s.get("networks", [])}
        self.assertEqual(members, {"reviewer", "llm-openai-api", "llm-anthropic-api",
                                   "llm-openai-cli", "llm-anthropic-cli"})
        self.assertNotIn("secrets", service)
        self.assertEqual({m.split(":/")[-1] for m in service["volumes"]},
                         {"config/collection.yaml:ro", "config/deployment-attestation.yaml:ro",
                          "data/archive:ro", "data/reviews"})

    def test_verifier_has_only_results_and_its_own_network(self) -> None:
        service = SERVICES["verifier"]
        self.assertEqual(service["networks"], ["verify_egress"])
        self.assertFalse(any("verify_egress" in s.get("networks", [])
                             for n, s in SERVICES.items() if n != "verifier"))
        self.assertNotIn("secrets", service)
        self.assertEqual({m.split(":/")[-1] for m in service["volumes"]},
                         {"config/collection.yaml:ro", "config/deployment-attestation.yaml:ro",
                          "data/results:ro", "data/checks"})

    def test_the_wayback_job_reads_the_archive_and_has_its_own_network(self) -> None:
        service = SERVICES["wayback"]
        self.assertEqual(service["networks"], ["wayback_egress"])
        self.assertFalse(any("wayback_egress" in s.get("networks", [])
                             for n, s in SERVICES.items() if n != "wayback"))
        self.assertEqual({m.split(":/")[-1] for m in service["volumes"]},
                         {"config/collection.yaml:ro", "config/deployment-attestation.yaml:ro",
                          "data/archive:ro", "data/reviews:ro", "data/wayback"})
        self.assertIn("/run/secrets/internet_archive_key", _FORBIDDEN_PATHS)

    def test_the_firewall_script_covers_every_network(self) -> None:
        script = (ROOT / "docker/egress-firewall.sh").read_text()
        for name, network in COMPOSE["networks"].items():
            bridge = network["driver_opts"]["com.docker.network.bridge.name"]
            self.assertLessEqual(len(bridge), 15, name)  # The kernel's limit.
            self.assertTrue(bridge.startswith("pa-in-" if network.get("internal") else "pa-out-"))
        for rule in ("-A POLICE-INPUT -i pa-+ -j DROP", "-i pa-out-+ -d $net -j DROP"):
            self.assertIn(rule, script)

    def test_each_credential_reaches_only_its_own_broker(self) -> None:
        holders = {name: s["secrets"] for name, s in SERVICES.items() if s.get("secrets")}
        self.assertEqual(
            holders,
            {
                "llm-openai-api": ["openai_api_key"],
                "llm-anthropic-api": ["anthropic_api_key"],
                "lookup": [secret_name(name) for name in PROVIDERS],
                "wayback": ["internet_archive_key"],
            },
        )
        logins = {
            name: mount
            for name, service in SERVICES.items()
            for mount in service.get("volumes", [])
            if "login" in mount or "/auth" in mount
        }
        self.assertEqual(
            logins,
            {
                "llm-openai-cli": "openai_cli_login:/auth",
                "llm-anthropic-cli": "anthropic_cli_login:/auth",
            },
        )

    def test_every_search_provider_is_wired(self) -> None:
        self.assertEqual(set(PROVIDERS), set(get_args(SearchProvider)))
        for name in map(secret_name, PROVIDERS):
            self.assertEqual(COMPOSE["secrets"][name], {"file": f"./secrets/{name}"})
            self.assertIn(f"/run/secrets/{name}", _FORBIDDEN_PATHS)

    def test_brokers_match_the_url_template_and_start_only_when_chosen(self) -> None:
        template = ServiceSettings().llm_broker_url
        for provider in ("openai", "anthropic"):
            for backend in ("api", "cli"):
                name = f"llm-{provider}-{backend}"
                url = template.replace("{provider}", provider).replace("{backend}", backend)
                self.assertEqual(url, f"http://{name}:8081")
                self.assertEqual(SERVICES[name]["profiles"], [f"{provider}-{backend}"])
                self.assertEqual(
                    SERVICES[name]["command"],
                    ["police_archive.llm.broker", "--llm-provider", provider,
                     "--llm-backend", backend],
                )

    def test_variables_never_carry_credentials(self) -> None:
        for name, service in SERVICES.items():
            for variable in service.get("environment", {}):
                self.assertNotRegex(variable, r"^(AWS|ANTHROPIC|OPENAI)_|_KEY$|TOKEN|SECRET", name)

    def test_untrusted_inputs_are_read_only_to_the_parser(self) -> None:
        mounts = SERVICES["processor"]["volumes"]
        self.assertIn("quarantine:/data/quarantine:ro", mounts)
        self.assertFalse(any("archive" in mount.split(":")[0].lower() for mount in mounts))
        self.assertIn("staging_results:/data/staging/results:ro", SERVICES["collector"]["volumes"])

    def test_live_mode_is_off_by_default(self) -> None:
        for name in (
            "gateway", "llm-openai-api", "llm-anthropic-cli", "collector", "finder", "lookup",
            "verifier", "wayback", "reviewer",
        ):
            value = SERVICES[name]["environment"]["POLICE_ARCHIVE_LIVE"]
            self.assertEqual(value, "${POLICE_ARCHIVE_LIVE:-}")
        self.assertIn("\nPOLICE_ARCHIVE_LIVE=\n", (ROOT / ".env.example").read_text())
        attestation = yaml.safe_load(
            (ROOT / "config/deployment-attestation.example.yaml").read_text()
        )
        self.assertFalse(any(value is True for value in attestation.values()))


class ImageTests(unittest.TestCase):
    def test_dockerfiles(self) -> None:
        for path in (ROOT / "docker").glob("*.Dockerfile"):
            text = path.read_text()
            with self.subTest(path.name):
                self.assertIn("FROM ${PYTHON_IMAGE}", text)
                self.assertIn("--require-hashes", text)
                self.assertGreater(int(re.findall(r"^USER (\d+)", text, re.M)[-1]), 0)
                self.assertNotRegex(text, r"curl|wget|ADD ")

    def test_chromium_keeps_its_sandbox(self) -> None:
        files = [*(ROOT / "src").rglob("*.py"), *(ROOT / "docker").iterdir(), ROOT / "compose.yaml"]
        for path in files:
            self.assertNotRegex(path.read_text(),
                                r"no-sandbox|disable-setuid|disable-web-security", str(path))
        profile = json.loads((ROOT / "docker/seccomp-chromium.json").read_text())
        self.assertEqual(profile["defaultAction"], "SCMP_ACT_ERRNO")

    def test_the_cli_image_verifies_an_operator_supplied_binary(self) -> None:
        text = (ROOT / "docker/llm-cli.Dockerfile").read_text()
        self.assertIn('test -n "${CLI_SHA256}"', text)
        self.assertIn("sha256sum --check --strict", text)
        self.assertNotRegex(text, r"npm|https?://")
        self.assertIn("/vendor/", (ROOT / ".gitignore").read_text())

    def test_contract_variables_are_passed_through(self) -> None:
        environment = SERVICES["collector"]["environment"]
        self.assertEqual(SERVICES["finder"]["environment"], environment)
        self.assertEqual(SERVICES["reviewer"]["environment"], environment)
        template = (ROOT / ".env.example").read_text()
        for option in OPTIONS:
            self.assertEqual(environment[option.variable], f"${{{option.variable}:-}}")
            self.assertIn(f"\n{option.variable}=\n", template)

    def test_volume_ownership_setup_matches(self) -> None:
        blocks = [
            re.search(r"RUN mkdir.*?results\n", (ROOT / f"docker/{n}.Dockerfile").read_text(), re.S)
            for n in ("collector", "processor")
        ]
        self.assertEqual(*(block and block.group() for block in blocks))

    def test_each_image_installs_only_what_its_entry_point_imports(self) -> None:
        """Import each entry point with every package absent from its lock file blocked."""
        modules = {
            "beautifulsoup4": "bs4", "httpcore": "httpcore", "httpx": "httpx",
            "openpyxl": "openpyxl", "pypdf": "pypdf", "starlette": "starlette",
            "uvicorn": "uvicorn", "pyyaml": "yaml", "pydantic": "pydantic",
        }
        entry_points = {
            "gateway": "police_archive.gateway.app, police_archive.llm.broker, "
            "police_archive.network.egress_proxy, police_archive.browser.service, "
            "police_archive.lookup.service, police_archive.lookup.verify, "
            "police_archive.wayback.submit",
            "collector": "police_archive.cli",
            "processor": "police_archive.processing.service, police_archive.processing.worker",
        }
        for image, entry in entry_points.items():
            lock = (ROOT / f"requirements/{image}.txt").read_text()
            locked = set(re.findall(r"^([a-z0-9-]+)==", lock, re.M))
            blocked = [module for package, module in modules.items() if package not in locked]
            code = f"import sys; sys.modules.update(dict.fromkeys({blocked!r})); import {entry}"
            with self.subTest(image, blocked=blocked):
                done = subprocess.run(
                    [sys.executable, "-c", code],
                    env={"PYTHONPATH": str(ROOT / "src"), "PYTHONDONTWRITEBYTECODE": "1"},
                    capture_output=True, text=True, timeout=60,
                )
                self.assertEqual(done.returncode, 0, done.stderr)


if __name__ == "__main__":
    unittest.main()
