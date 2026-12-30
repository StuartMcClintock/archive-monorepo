"""Checks that must pass before anything runs live.

They detect missing or weakened configuration from inside a container. They cannot prove that
host-level isolation works; docs/deployment.md covers what an operator must test.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Collection, Mapping
from datetime import date, timedelta
from pathlib import Path

import yaml
from pydantic import Field, ValidationError

from police_archive.models import Strict

LIVE_VARIABLE = "POLICE_ARCHIVE_LIVE"
LIVE_VALUE = "I-AM-AUTHORIZED-TO-COLLECT"
ATTESTATION_MAX_AGE = timedelta(days=90)
_CREDENTIAL_PREFIXES = (
    "AWS_", "ANTHROPIC_", "OPENAI_", "AZURE_", "GOOGLE_", "GCP_", "CODEX_", "CLAUDE_CODE_",
)
_CREDENTIAL_NAMES = frozenset({"SSH_AUTH_SOCK", "GITHUB_TOKEN"})
_FORBIDDEN_PATHS = (
    "/var/run/docker.sock", "/run/docker.sock",
    "/run/secrets/openai_api_key", "/run/secrets/anthropic_api_key",
    "/run/secrets/brave_api_key", "/run/secrets/tavily_api_key", "/run/secrets/exa_api_key",
    "/run/secrets/youcom_api_key", "/run/secrets/serper_api_key",
    "/run/secrets/internet_archive_key", "/auth",
    "/root/.ssh", "/root/.aws", "/home/app/.ssh", "/home/app/.aws",
)


class SecurityConfigurationError(Exception):
    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


class DeploymentAttestation(Strict):
    """Signed off by a person after following the verification procedure."""

    schema_version: int = Field(ge=1, le=1)
    verified_on: date
    verified_by: str = Field(min_length=2, max_length=100)
    collector_has_no_direct_egress: bool
    gateway_cannot_reach_private_networks: bool
    processor_has_no_network: bool
    no_ports_published: bool
    malware_test_file_was_quarantined: bool
    llm_cli_broker_is_isolated: bool | None = None  # Needed only for --llm-backend cli.


def require_live_opt_in(environment: Mapping[str, str]) -> None:
    if environment.get(LIVE_VARIABLE) != LIVE_VALUE:
        raise SecurityConfigurationError(
            [f"live operation is disabled; {LIVE_VARIABLE} is not set to the documented value"]
        )


def forbidden_credentials(
    environment: Mapping[str, str], allowed: Collection[str] = ()
) -> list[str]:
    """Names only; values are never reported."""
    return [
        f"credential variable present: {name}"
        for name in sorted(environment)
        if (name.startswith(_CREDENTIAL_PREFIXES) or name in _CREDENTIAL_NAMES)
        and name not in allowed
    ]


def _visible(path: Path) -> bool:
    try:
        return path.exists()
    except PermissionError:  # Inside a directory closed to this user, so it exposes nothing.
        return False


def container_problems(root: Path = Path("/"), platform: str = sys.platform) -> list[str]:
    """Inspect the kernel's view of this process for the hardening Compose should apply."""
    if platform != "linux":
        return ["live services must run inside the provided Linux containers"]
    try:
        text = (root / "proc/self/status").read_text(encoding="ascii", errors="replace")
        mounts = (root / "proc/self/mounts").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ["cannot read /proc to verify container hardening"]
    status = {
        key.strip(): value.strip()
        for key, _, value in (line.partition(":") for line in text.splitlines())
    }
    problems = []
    if (status.get("Uid", "0").split() or ["0"])[0] == "0":
        problems.append("process runs as root")
    if status.get("NoNewPrivs") != "1":
        problems.append("no-new-privileges is not set")
    if status.get("Seccomp") != "2":
        problems.append("no seccomp filter is active")
    for name in ("CapEff", "CapPrm", "CapBnd"):
        try:
            if int(status.get(name, "f"), 16) != 0:
                problems.append(f"capabilities are not fully dropped: {name}")
        except ValueError:
            problems.append(f"cannot read capability set: {name}")
    root_options = [
        fields[3].split(",") for line in mounts.splitlines() if (fields := line.split())[1] == "/"
    ]
    if not root_options or "ro" not in root_options[-1]:
        problems.append("root filesystem is writable")
    problems += [
        f"forbidden path is present: {path}"
        for path in _FORBIDDEN_PATHS[:2]
        if _visible(root / path.lstrip("/"))
    ]
    return problems


def direct_route_problems(root: Path = Path("/")) -> list[str]:
    """An internal-only container has no default route. Reads /proc; sends no traffic."""
    problems = []
    try:
        for line in (root / "proc/net/route").read_text(encoding="ascii").splitlines()[1:]:
            fields = line.split()
            if len(fields) > 7 and fields[1] == "00000000" and fields[7] == "00000000":
                problems.append("an IPv4 default route allows traffic to bypass the gateway")
    except OSError:
        problems.append("cannot read the IPv4 routing table")
    ipv6 = root / "proc/net/ipv6_route"
    if ipv6.exists():  # Absent when IPv6 is disabled.
        for line in ipv6.read_text(encoding="ascii").splitlines():
            fields = line.split()
            if (
                len(fields) >= 10
                and fields[0] == "0" * 32
                and fields[1] == "00"
                and fields[9] != "lo"
            ):
                problems.append("an IPv6 default route allows traffic to bypass the gateway")
    return sorted(set(problems))


def attestation_problems(
    path: Path, today: date | None = None, cli_backend: bool = False
) -> list[str]:
    try:
        attestation = DeploymentAttestation.model_validate(
            yaml.safe_load(path.read_text(encoding="utf-8"))
        )
    except (OSError, yaml.YAMLError, ValidationError):
        return [f"deployment attestation is missing or invalid: {path}"]
    problems = [
        f"deployment attestation is not confirmed: {name}"
        for name, value in attestation
        if value is False
    ]
    if cli_backend and attestation.llm_cli_broker_is_isolated is None:
        problems.append("deployment attestation is not confirmed: llm_cli_broker_is_isolated")
    age = (today or date.today()) - attestation.verified_on
    if age > ATTESTATION_MAX_AGE or age < timedelta(0):
        problems.append("deployment attestation is expired or dated in the future")
    return problems


def collector_problems(
    attestation: Path,
    environment: Mapping[str, str] | None = None,
    root: Path = Path("/"),
    platform: str = sys.platform,
    cli_backend: bool = False,
) -> list[str]:
    """Every static check for the collector container, reported together."""
    variables = os.environ if environment is None else environment
    problems = container_problems(root, platform) + forbidden_credentials(variables)
    if platform == "linux":
        problems += direct_route_problems(root)
    problems += [
        f"forbidden path is present: {path}"
        for path in _FORBIDDEN_PATHS[2:]
        if _visible(root / path.lstrip("/"))
    ]
    return problems + attestation_problems(attestation, cli_backend=cli_backend)
