"""End-to-end checks with synthetic sites, including refused redirects and failed fetches."""
from __future__ import annotations

import hashlib
import json
from unittest.mock import patch

from police_archive.config import ConfigError
from police_archive.finder.models import FinderResults, Proposal
from police_archive.lookup.service import LookupCore
from police_archive.lookup.verify import main, verify_batches, verify_one
from police_archive.network.connector import HttpsUpstream
from police_archive.network.throttle import HostThrottle
from registry import findings
from tests.support.fakes import FakeUpstream, OfflineCase, Reply, html, no_sleep

SITE = "https://huronohio.gov/"
ITEM = Proposal(ori="OH0220100", url=SITE, evidence_url=SITE + "police", title="untrusted",
                basis="model", names_place=True, names_state=True)


class VerifierTests(OfflineCase):
    def setUp(self) -> None:
        super().setUp()
        self.net = FakeUpstream({SITE: html("<title>City of Huron</title><p>Huron, OH 44839</p>")})
        self.core = LookupCore(self.configuration.settings, {}, self.net,
                               HostThrottle(sleep=no_sleep))

    async def test_only_matching_homepages_and_public_redirects(self) -> None:
        for url in ("https://127.0.0.1/", "https://secret.internal/", SITE + "?x",
                    SITE + "police", "http://huronohio.gov/", "https://other.example/"):
            result = await verify_one(self.core, ITEM.model_copy(update={"url": url}))
            self.assertEqual(result["status"], "failed")
        self.assertFalse(self.net.requests)
        for url in ("https://127.0.0.1/", "https://169.254.169.254/", "https://router.lan/"):
            self.net.replies[SITE] = Reply(status=302, headers={"location": url})
            self.assertEqual((await verify_one(self.core, ITEM))["status"], "failed")
        self.assertEqual(self.net.urls(), [SITE] * 3)

    async def test_nonpublic_dns_and_robots_fail_closed(self) -> None:
        async def resolver(host: str) -> list[str]:
            return ["8.8.8.8", "192.168.1.1"]
        core = LookupCore(self.configuration.settings, {}, HttpsUpstream(resolver=resolver))
        self.assertEqual((await verify_one(core, ITEM))["status"], "failed")
        self.net.replies[SITE + "robots.txt"] = Reply(status=403)
        self.assertEqual((await verify_one(self.core, ITEM))["status"], "failed")
        self.assertFalse(self.net.urls())

    async def test_failures_have_a_reason_of_our_own(self) -> None:
        for reply, reason in [(Reply(status=404), "http_404"),
                              (Reply(headers={"content-type": "application/pdf"}), "not_html"),
                              (Reply(status=302, headers={"location": "https://127.0.0.1/"}),
                               "ip_literal")]:
            self.net.replies[SITE] = reply
            result = await verify_one(self.core, ITEM)
            self.assertEqual((result["status"], result["reason"]), ("failed", reason))
        self.net.replies[SITE + "robots.txt"] = Reply(status=403)
        self.assertEqual((await verify_one(self.core, ITEM))["reason"], "robots_disallowed")

    async def test_batch_round_trip_and_resume(self) -> None:
        source, output = self.tmp / "source", self.tmp / "output"
        source.mkdir()
        batch = FinderResults(run_id="20261224T000000Z-abcd1234", started_at="2026-12-24",
                              model="synthetic", proposals=[ITEM])
        path = source / (batch.run_id + ".json")
        path.write_text(batch.model_dump_json())
        await verify_batches(self.core, source, output, 2)
        await verify_batches(self.core, source, output, 2)
        self.assertEqual(self.net.urls(), [SITE])
        report = output / path.name
        doc = json.loads(report.read_bytes())
        self.assertEqual(doc["source_sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertEqual(doc["checks"][0]["state"], "OH")
        self.assertNotIn("44839", report.read_text())
        agencies = [{"ori": ITEM.ori, "state": "OH", "name": "Huron Police Department",
                     "type": "City", "match": "none"}]
        domains = [{"Domain name": "huronohio.gov", "State": "OH",
                    "Organization name": "City of Huron", "Domain type": "City"}]
        rows = []
        findings.add_proposals(findings.load_batch(path), rows, {ITEM.ori})
        findings.apply_checks(report, source, rows, agencies, domains)
        self.assertEqual(rows[0]["status"], "proposed")
        findings.apply_checks(report, source, rows, agencies, domains, approve_official=True)
        self.assertEqual(rows[0]["status"], "approved")
        path.write_text(batch.model_dump_json(indent=2))
        with self.assertRaises(ConfigError):
            await verify_batches(self.core, source, output, 2)

    async def test_requires_live_permission(self) -> None:
        with (patch("sys.argv", ["verify", "--live"]), patch.dict("os.environ", {}, clear=True),
              self.assertRaisesRegex(SystemExit, "disabled")):
            main()
