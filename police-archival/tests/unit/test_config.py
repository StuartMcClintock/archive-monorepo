from __future__ import annotations

import copy
import tempfile
import unittest
from pathlib import Path
from typing import Any

import yaml

from police_archive.config import ConfigError, load_configuration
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


if __name__ == "__main__":
    unittest.main()
