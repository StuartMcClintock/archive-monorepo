from __future__ import annotations

import copy
import tempfile
import unittest
from pathlib import Path
from typing import Any

import yaml

from police_archive.config import (
    UNLIMITED,
    ConfigError,
    Configuration,
    Department,
    load_configuration,
    load_settings,
    without_work_limits,
)
from tests.support.fakes import ALPHAVILLE

ROOT = Path(__file__).parents[2]
SETTINGS: dict[str, Any] = {
    "schema_version": 1,
    "hard_limits": {"max_files": 200, "min_request_interval_seconds": 1.0},
}


class ConfigurationTests(unittest.TestCase):
    def load(self, settings: Any = None, **department: Any) -> Any:
        with tempfile.TemporaryDirectory() as directory:
            settings_path = Path(directory) / "settings.yaml"
            departments_path = Path(directory) / "departments.yaml"
            settings_path.write_text(yaml.safe_dump(settings or SETTINGS))
            item = copy.deepcopy(ALPHAVILLE) | department
            departments_path.write_text(
                yaml.safe_dump({"schema_version": 1, "departments": [item]})
            )
            return load_configuration(settings_path, departments_path)

    def refuses(self, message: str, settings: Any = None, **department: Any) -> None:
        with self.assertRaisesRegex(ConfigError, message):
            self.load(settings, **department)

    def test_shipped_examples_are_valid(self) -> None:
        configuration = load_configuration(
            ROOT / "config/collection.yaml", ROOT / "config/departments.example.yaml"
        )
        self.assertEqual(len(configuration.departments), 2)
        self.assertEqual(
            configuration.limits_for(configuration.departments[1]).min_request_interval_seconds, 5.0
        )

    def test_overrides_apply_within_hard_limits_only(self) -> None:
        configuration = self.load(limits={"max_files": 150})
        self.assertEqual(configuration.limits_for(configuration.departments[0]).max_files, 150)
        self.refuses("max_files=201 violates", limits={"max_files": 201})
        self.refuses("min_request_interval", limits={"min_request_interval_seconds": 0.5})

    def test_lifting_work_limits_keeps_the_others(self) -> None:
        self.assertFalse(self.load().settings.run.no_limits)
        before = self.load().settings.limits.model_dump()
        after = without_work_limits(self.load().settings.limits, None).model_dump()
        lifted = {name for name, value in after.items() if value == UNLIMITED}
        self.assertEqual(lifted, {
            "max_pages", "max_files", "max_revisits", "max_agent_steps", "token_budget",
            "agent_timeout_seconds",
        })
        self.assertEqual({k: v for k, v in before.items() if k not in lifted},
                         {k: v for k, v in after.items() if k not in lifted})
        self.assertEqual(self.load().settings.run.token_ceiling, 3_000_000)  # Also if not set.
        capped = without_work_limits(self.load().settings.limits, 5_000).model_dump()
        self.assertEqual(capped, after | {"token_budget": 5_000})

    def test_rejects_unsafe_sources(self) -> None:
        self.refuses("https", seed_urls=["http://police.alphaville.example/"])
        self.refuses("not in approved_hosts", seed_urls=["https://other.example/"])
        self.refuses("invalid_host", approved_hosts=["*.alphaville.example"])
        self.refuses("ip_literal", approved_hosts=["10.0.0.1"])
        self.refuses("dataset URL host", dataset_urls=["https://data.unlisted.example/x.csv"])
        self.refuses(
            "linked_from",
            third_party_hosts=[{"host": "x.example", "linked_from": "https://y.example/"}],
        )

    def test_rejects_bad_identity_and_unknown_fields(self) -> None:
        self.refuses("id", id="../escape")
        self.refuses("unknown US state", state="ZZ")
        self.refuses("Extra inputs", allow_everything=True)
        self.refuses("collect_from is after", collect_from="2023-01-01", collect_to="2020-01-01")

    def test_settings_validation(self) -> None:
        overlapping = SETTINGS | {
            "storage": {"archive_dir": "/data", "quarantine_dir": "/data/quarantine"}
        }
        self.refuses("must not overlap", overlapping)
        self.refuses("llm.effort", SETTINGS | {"llm": {"effort": "minimal"}})
        self.refuses("llm.api_key", SETTINGS | {"llm": {"api_key": "x"}})
        self.refuses("hard_limits", {k: v for k, v in SETTINGS.items() if k != "hard_limits"})

    def test_fingerprint_tracks_policy(self) -> None:
        base = self.load().policy_fingerprint()
        self.assertEqual(base, self.load(name="Renamed Department").policy_fingerprint())
        changed = self.load(approved_hosts=["police.alphaville.example", "new.example"])
        self.assertNotEqual(base, changed.policy_fingerprint())
        for policy in ({"robots_domains": ["websites.example"]}, {"own_subdomains": True},
                       {"meeting_services": ["meetings.example"]}):
            changed = self.load(SETTINGS | policy)
            self.assertNotEqual(base, changed.policy_fingerprint())

    def test_which_domains_are_a_departments_own(self) -> None:
        def own(*groups: list[str]) -> list[set[str]]:
            settings = self.load(SETTINGS | {"own_subdomains": True}).settings
            made = Configuration(settings=settings, departments=[
                Department(id=f"pd-{number}", name="PD", city="A", state="TX",
                           seed_urls=[f"https://{hosts[0]}/"], approved_hosts=hosts)
                for number, hosts in enumerate(groups)])
            return [set(rules.own_domains) for rules in made.site_rules().values()]

        self.assertEqual(own(["www.a.example", "a.example", "pd.b.example"]),
                         [{"a.example", "pd.b.example"}])
        # Others have their websites below this domain, so it is not that of one town.
        self.assertEqual(own(["www.many.example"], ["b.many.example"], ["x.c.many.example"]),
                         [set(), {"b.many.example"}, {"x.c.many.example"}])
        self.assertEqual(own(["a.example", "pd.a.example"], ["www.a.example"]),
                         [{"a.example", "pd.a.example"}, {"a.example"}])
        for state in ("www.in.gov", "tx.us", "www.state.tx.us"):
            self.assertEqual(own([state]), [set()], state)
        self.assertEqual(own(["ci.a.tx.us"], ["la.example"]), [{"ci.a.tx.us"}, {"la.example"}])
        self.assertEqual(self.load().site_rules()["alphaville-pd"].own_domains, frozenset())

    def test_the_shipped_settings(self) -> None:
        found = load_settings(ROOT / "config" / "collection.yaml")
        self.assertTrue(found.own_subdomains)
        self.assertIn("civicclerk.com", found.meeting_services)

    def test_the_domains_for_robots_files(self) -> None:
        found = self.load(SETTINGS | {"robots_domains": ["Websites.example"]}).settings
        self.assertEqual(found.robots_domains, ["websites.example"])
        self.assertEqual(self.load().settings.robots_domains, [])
        for wrong in ("com", "", "10.0.0.1", "*.websites.example", "https://websites.example"):
            with self.subTest(wrong):
                self.refuses("robots_domains", SETTINGS | {"robots_domains": [wrong]})


if __name__ == "__main__":
    unittest.main()
