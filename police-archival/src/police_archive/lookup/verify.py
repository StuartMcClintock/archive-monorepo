"""Recheck finder homepages on the isolated EC2 network. No model, keys or registry."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import sys
from html.parser import HTMLParser
from pathlib import Path

from pydantic import ValidationError

from police_archive.config import ConfigError, load_settings
from police_archive.finder.models import FinderResults, Proposal
from police_archive.finder.places import names_state
from police_archive.lookup.service import LookupCore, LookupFailure
from police_archive.network.connector import HttpsUpstream
from police_archive.network.url_policy import PolicyError, host_of, normalize_url
from police_archive.security.preflight import (
    SecurityConfigurationError,
    attestation_problems,
    container_problems,
    forbidden_credentials,
    require_live_opt_in,
)
from police_archive.util import atomic_write_json, iso, read_regular

LIMIT = 64 * 1024 * 1024
RUN = re.compile(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}")


class PageText(HTMLParser):
    """Only extract text. Do not load resources or return HTML to the Mac."""

    def __init__(self) -> None:
        super().__init__()
        self.title: list[str] = []
        self.text: list[str] = []
        self.tag = ""

    def handle_starttag(self, tag: str, attrs: object) -> None:
        self.tag = tag

    def handle_endtag(self, tag: str) -> None:
        self.tag = ""

    def handle_data(self, data: str) -> None:
        if self.tag == "title":
            self.title.append(data)
        if self.tag not in ("script", "style"):
            self.text.append(data)


async def verify_one(core: LookupCore, item: Proposal) -> dict[str, object]:
    """A failure has a reason: one of our own codes, never text from the website."""
    result: dict[str, object] = {"ori": item.ori, "url": item.url, "status": "failed"}
    try:
        url = normalize_url(item.url)
        if (item.url != f"https://{host_of(url)}/"
                or host_of(normalize_url(item.evidence_url)) != host_of(url)
                or not re.fullmatch("[A-Z0-9]{7,9}", item.ori)):
            return {**result, "reason": "not_eligible"}
        async with asyncio.timeout(90):
            meta, body = await core.fetch_page(url)
        mime = str(meta["content_type"]).partition(";")[0].strip().lower()
        if mime not in ("text/html", "application/xhtml+xml"):
            return {**result, "reason": "not_html"}
        page = PageText()
        page.feed(body[:512_000].decode("utf-8", "replace"))
        page.close()
        state = item.ori[:2]
        result.update(
            status="ok", title=" ".join(" ".join(page.title).split())[:200],
            state=state if names_state(" ".join(page.text), state) else None,
            final_url=str(meta["final_url"]).split("?")[0], redirected=bool(meta["redirects"]),
        )
    # No exception text or page body enters a report.
    except LookupFailure as exc:
        result["reason"] = f"http_{exc.status}" if exc.status else exc.code
    except PolicyError as exc:
        result["reason"] = exc.code
    except TimeoutError:
        result["reason"] = "timeout"
    except (ValueError, AssertionError):  # Malformed HTML.
        result["reason"] = "unreadable"
    return result


async def verify_batches(core: LookupCore, source: Path, output: Path, workers: int) -> None:
    paths = sorted(source.glob("*.json"))
    if not paths:
        raise ConfigError("no finder results")
    print(f"Verifying {len(paths)} runs, websites at the same time: {workers}", flush=True)
    for path in paths:
        if not RUN.fullmatch(path.stem):
            raise ConfigError("unexpected filename in results")
        raw = read_regular(path, LIMIT)
        digest = hashlib.sha256(raw).hexdigest()
        target = output / path.name
        if target.exists():
            previous = json.loads(read_regular(target, LIMIT))
            if previous.get("source_sha256") != digest:
                raise ConfigError(f"{path.name} changed since verification")
            continue
        batch = FinderResults.model_validate_json(raw, strict=True)
        if batch.run_id != path.stem or len(batch.proposals) > 5000:
            raise ConfigError("invalid finder batch")
        checks = []
        for i in range(0, len(batch.proposals), workers):
            checks.extend(await asyncio.gather(*(
                verify_one(core, item) for item in batch.proposals[i:i + workers]
            )))
        atomic_write_json(target, {
            "schema_version": 1, "run_id": batch.run_id, "source_sha256": digest,
            "checked_at": iso(), "checks": checks,
        })
        print(f"{path.name}: {len(checks)} checks saved", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    try:
        require_live_opt_in(os.environ)
        problems = container_problems() + forbidden_credentials(os.environ)
        problems += attestation_problems(Path("/config/deployment-attestation.yaml"))
        if problems:
            raise SecurityConfigurationError(problems)
        settings = load_settings(Path("/config/collection.yaml"))
        if not 1 <= args.workers <= min(settings.run.max_workers, 8):
            raise ConfigError("invalid worker count")
        core = LookupCore(settings, {}, HttpsUpstream())
        asyncio.run(verify_batches(core, Path("/data/results"), Path("/data/checks"), args.workers))
        print("verification complete", flush=True)
    except (ConfigError, SecurityConfigurationError) as exc:
        sys.exit(f"verification refused: {exc}")
    except (ValidationError, OSError, ValueError):
        sys.exit("verification failed: check result files and output directory")


if __name__ == "__main__":
    main()
