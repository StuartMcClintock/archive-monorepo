"""Live mode refuses to start when anything mandatory is missing, and keys stay in the broker."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import tempfile
import unittest
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest import mock

import yaml

from police_archive import cli
from police_archive.config import ConfigError
from police_archive.documents.scanner import ClamdScanner, ScannerError
from police_archive.eventlog import EventLog, redact
from police_archive.lookup.providers import PROVIDERS, secret_name
from police_archive.lookup.service import load_keys
from police_archive.processing.client import ProcessorError, SpoolExtractor
from police_archive.security import preflight

KEY = "sk-synthetic-not-a-real-key-000000"
LLM_FLAGS = (
    "--llm-provider", "openai", "--llm-backend", "api", "--llm-model", "fixture-model",
)
HARDENED_STATUS = (
    "Uid:\t10001\t10001\t10001\t10001\nCapPrm:\t0000000000000000\nCapEff:\t0000000000000000\n"
    "CapBnd:\t0000000000000000\nNoNewPrivs:\t1\nSeccomp:\t2\n"
)
INTERNAL_ROUTE = (
    "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT\n"
    "eth0\t0000FEA9\t00000000\t0001\t0\t0\t0\t0000FFFF\t0\t0\t0\n"
)
DEFAULT_ROUTE = "eth0\t00000000\t010011AC\t0003\t0\t0\t0\t00000000\t0\t0\t0\n"


class PreflightTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "proc/self").mkdir(parents=True)
        (self.root / "proc/net").mkdir()
        self.write("proc/self/status", HARDENED_STATUS)
        self.write("proc/self/mounts", "overlay / overlay ro,relatime 0 0\n")
        self.write("proc/net/route", INTERNAL_ROUTE)
        self.attestation = self.root / "attestation.yaml"
        self.attest()

    def write(self, name: str, text: str) -> None:
        (self.root / name).write_text(text)

    def attest(self, **changes: object) -> None:
        names = list(preflight.DeploymentAttestation.model_fields)[3:]
        value = {"schema_version": 1, "verified_on": date.today(), "verified_by": "Test Operator"}
        self.attestation.write_text(yaml.safe_dump(value | dict.fromkeys(names, True) | changes))

    def problems(self, environment: dict[str, str] | None = None) -> str:
        return "; ".join(
            preflight.collector_problems(self.attestation, environment or {}, self.root, "linux")
        )

    def test_a_hardened_environment_passes(self) -> None:
        self.assertEqual(self.problems(), "")

    def test_each_missing_control_is_reported(self) -> None:
        cases = [
            ("proc/self/status", HARDENED_STATUS.replace("10001", "0"), "runs as root"),
            ("proc/self/status", HARDENED_STATUS.replace("Privs:\t1", "Privs:\t0"), "no-new"),
            ("proc/self/status", HARDENED_STATUS.replace("Seccomp:\t2", "Seccomp:\t0"), "seccomp"),
            ("proc/self/status", HARDENED_STATUS.replace("CapBnd:\t0", "CapBnd:\t1"), "CapBnd"),
            ("proc/self/mounts", "overlay / overlay rw,relatime 0 0\n", "writable"),
            ("proc/net/route", INTERNAL_ROUTE + DEFAULT_ROUTE, "IPv4 default route"),
        ]
        for name, text, expected in cases:
            with self.subTest(expected):
                original = (self.root / name).read_text()
                self.write(name, text)
                self.assertIn(expected, self.problems())
                self.write(name, original)

    def test_docker_socket_and_other_platforms(self) -> None:
        (self.root / "var/run").mkdir(parents=True)
        self.write("var/run/docker.sock", "")
        self.assertIn("docker.sock", self.problems())
        self.assertTrue(preflight.container_problems(self.root, "darwin"))

    def test_credentials_in_the_environment_are_named_but_not_shown(self) -> None:
        found = self.problems({"AWS_SECRET_ACCESS_KEY": "hunter2", "ANTHROPIC_API_KEY": KEY})
        self.assertIn("AWS_SECRET_ACCESS_KEY", found)
        self.assertIn("ANTHROPIC_API_KEY", found)
        self.assertNotIn("hunter2", found)
        self.assertNotIn(KEY, found)

    def test_attestation(self) -> None:
        self.attest(processor_has_no_network=False)
        self.assertIn("not confirmed: processor_has_no_network", self.problems())
        self.attest(verified_on=date.today() - timedelta(days=200))
        self.assertIn("expired", self.problems())
        self.attestation.unlink()
        self.assertIn("missing or invalid", self.problems())

    def test_a_closed_directory_is_not_an_error(self) -> None:
        # In the real image, /root is closed to the collector's user.
        closed = self.root / "root"
        (closed / ".ssh").mkdir(parents=True)
        self.assertIn("/root/.ssh", self.problems())
        closed.chmod(0o000)
        self.addCleanup(closed.chmod, 0o700)
        self.assertEqual(self.problems(), "")

    def test_cli_backends_need_their_own_attestation(self) -> None:
        def problems() -> list[str]:
            return preflight.collector_problems(
                self.attestation, {}, self.root, "linux", cli_backend=True
            )

        self.assertEqual(problems(), [])
        self.attest(llm_cli_broker_is_isolated=None)
        self.assertEqual(self.problems(), "")
        self.assertIn("llm_cli_broker_is_isolated", "; ".join(problems()))


class CommandLineTests(unittest.TestCase):
    def run_cli(self, *arguments: str, live: bool = False) -> tuple[int, str]:
        environment = {preflight.LIVE_VARIABLE: preflight.LIVE_VALUE} if live else {}
        output = io.StringIO()
        with (
            mock.patch.dict("os.environ", environment, clear=True),
            mock.patch.object(cli, "LiveServices", side_effect=AssertionError("must not connect")),
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(output),
        ):
            code = cli.main([*arguments, "--settings", "config/collection.yaml"])
        return code, output.getvalue()

    def test_collect_needs_every_opt_in(self) -> None:
        base = ("collect", "--mode", "backfill", "--config", "config/departments.example.yaml")
        code, text = self.run_cli(*base, live=True)
        self.assertEqual((code, "--live" in text), (3, True))
        code, text = self.run_cli(*base, "--live")
        self.assertEqual((code, preflight.LIVE_VARIABLE in text), (3, True))
        code, text = self.run_cli(*base, "--live", live=True)
        self.assertEqual((code, "nothing is assumed" in text), (2, True))
        flags = ("--live", *LLM_FLAGS, "--attestation", "/nonexistent")
        code, text = self.run_cli(*base, *flags, live=True)
        self.assertEqual(code, 3)
        self.assertIn("attestation is missing", text)

    def test_the_scout_and_the_finder_need_every_opt_in(self) -> None:
        agencies = Path(self.enterContext(tempfile.TemporaryDirectory())) / "agencies.json"
        agencies.write_text(json.dumps({"schema_version": 1, "agencies": [
            {"ori": "TX0000001", "name": "A", "type": "City", "place": "A", "state": "TX"}]}))
        settings = cli.load_settings(Path("config/collection.yaml"))
        settings.finder.folder = agencies.parent
        self.enterContext(mock.patch.object(cli, "load_settings", return_value=settings))
        refuse = mock.Mock(side_effect=AssertionError("must not connect"))
        self.enterContext(mock.patch.object(cli.BrokerClient, "connect", refuse))
        self.enterContext(mock.patch.object(cli.LookupClient, "connect", refuse))
        for base in (("scout", "--config", "config/departments.example.yaml"),
                     ("find-websites",)):
            with self.subTest(base[0]):
                code, text = self.run_cli(*base, live=True)
                self.assertEqual((code, "--live" in text), (3, True))
                code, text = self.run_cli(*base, "--live")
                self.assertEqual((code, preflight.LIVE_VARIABLE in text), (3, True))
                flags = ("--live", *LLM_FLAGS, "--attestation", "/nonexistent")
                code, text = self.run_cli(*base, *flags, live=True)
                self.assertEqual((code, "attestation is missing" in text), (3, True))

    def test_the_search_key(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        brave, tavily = folder / "brave_api_key", folder / "tavily_api_key"
        for name in PROVIDERS:
            (folder / secret_name(name)).touch()
        brave.unlink()
        for text in (None, "", "short", "two words here", "k\u00e9y-that-is-long"):
            if text is not None:
                brave.write_text(text)
            with self.assertRaises(ConfigError) as caught:
                load_keys(folder)
            self.assertNotIn(text or "none", str(caught.exception))
        brave.write_text(f"{KEY}\n")
        self.assertEqual(load_keys(folder), {"brave": KEY})
        tavily.write_text("another-key")
        self.assertEqual(load_keys(folder), {"brave": KEY, "tavily": "another-key"})
        brave.write_text("")
        self.assertEqual(load_keys(folder), {"tavily": "another-key"})

    def test_offline_commands(self) -> None:
        code, text = self.run_cli("validate-config", "--config", "config/departments.example.yaml")
        self.assertEqual(code, 0)
        self.assertIn("2 department(s)", text)
        self.assertIn("collect needs LLM flags", text)
        self.assertEqual(self.run_cli("status", "--run-id", "../../etc/passwd")[0], 2)

    def test_services_refuse_to_start_unhardened(self) -> None:
        from police_archive.gateway import app
        from police_archive.llm import broker
        from police_archive.lookup import service as lookup
        from police_archive.network import egress_proxy
        from police_archive.processing import service

        chosen = ["--llm-provider", "openai"]
        for module, arguments in (
            (app, []), (service, []), (lookup, []), (egress_proxy, [chosen]),
            (broker, [[*chosen, "--llm-backend", "api"]]),
            (broker, [[*chosen, "--llm-backend", "cli"]]),
        ):
            with (
                self.subTest(module.__name__),
                mock.patch.dict("os.environ", {}, clear=True),
                # The tests may themselves run in a hardened container, where nothing is wrong.
                mock.patch.object(module, "container_problems", return_value=["synthetic"]),
                self.assertRaises(SystemExit) as caught,
            ):
                module.main(*arguments)
            self.assertIn("refused to start", str(caught.exception))


class ScannerProtocolTests(unittest.IsolatedAsyncioTestCase):
    """The clamd client against a scripted server on a local Unix socket."""

    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory(dir="/tmp")  # Unix socket paths must be short.
        self.addCleanup(directory.cleanup)
        self.dir = Path(directory.name)
        self.built = datetime.now(UTC)
        self.verdict = b"stream: OK\0"
        self.received = b""
        server = await asyncio.start_unix_server(self.serve, str(self.dir / "clamd.sock"))
        self.addAsyncCleanup(server.wait_closed)
        self.addCleanup(server.close)
        self.scanner = ClamdScanner(self.dir / "clamd.sock", timedelta(hours=72))
        self.sample = self.dir / "sample.bin"
        self.sample.write_bytes(b"synthetic")

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        command = await reader.readuntil(b"\0")
        if command == b"zVERSION\0":
            stamp = self.built.strftime("%a %b %d %H:%M:%S %Y")
            writer.write(f"ClamAV 1.0.0/27000/{stamp}\0".encode())
        else:
            self.received = b""
            while size := int.from_bytes(await reader.readexactly(4), "big"):
                self.received += await reader.readexactly(size)
            writer.write(self.verdict)
        await writer.drain()
        writer.close()

    async def test_verdicts(self) -> None:
        self.assertEqual((await self.scanner.scan(self.sample)).status, "clean")
        self.assertEqual(self.received, b"synthetic")
        self.verdict = b"stream: Synthetic.Test FOUND\0"
        record = await self.scanner.scan(self.sample)
        self.assertEqual((record.status, record.signature), ("infected", "Synthetic.Test"))

    async def test_everything_else_is_an_error(self) -> None:
        for reply in (b"", b"INSTREAM size limit exceeded. ERROR\0", b"stream: OK maybe\0"):
            self.verdict = reply
            with self.subTest(reply), self.assertRaises(ScannerError):
                await self.scanner.scan(self.sample)
        self.verdict = b"stream: OK\0"
        self.built = datetime.now(UTC) - timedelta(days=30)
        with self.assertRaisesRegex(ScannerError, "stale"):
            await self.scanner.scan(self.sample)
        with self.assertRaises(ScannerError):
            await ClamdScanner(self.dir / "absent.sock", timedelta(hours=1)).check_ready()

    def test_processor_heartbeat(self) -> None:
        extractor = SpoolExtractor(self.dir / "q", self.dir / "s", 1)
        with self.assertRaises(ProcessorError):
            extractor.check_ready()
        (self.dir / "s/results").mkdir(parents=True)
        beat = self.dir / "s/results/heartbeat.json"
        beat.write_text('{"at": "2020-01-01T00:00:00Z", "network_interfaces": []}')
        with self.assertRaisesRegex(ProcessorError, "old"):
            extractor.check_ready()


class LoggingTests(unittest.TestCase):
    def test_redaction_and_closed_fields(self) -> None:
        for secret in (KEY, "AKIAABCDEFGHIJKLMNOP", "Bearer abc.def", "https://x.test/?token=abc"):
            self.assertIn("[redacted]", redact(secret))
        with tempfile.TemporaryDirectory() as directory:
            log = EventLog(Path(directory) / "x.jsonl")
            log.write("resource", url="https://pd.example/?api_key=abc123")
            self.assertNotIn("abc123", (Path(directory) / "x.jsonl").read_text())
            with self.assertRaises(ValueError):
                log.write("page", excerpt="caller name")


if __name__ == "__main__":
    unittest.main()
