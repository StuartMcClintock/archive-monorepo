"""Operator command line. Live collection is opt-in and refuses to start on any failed check."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from collections import Counter
from datetime import timedelta
from pathlib import Path
from typing import Any, get_args

from police_archive.config import (
    ConfigError,
    Configuration,
    Department,
    Mode,
    SearchProvider,
    Settings,
    load_configuration,
    load_settings,
)
from police_archive.documents.period import clean_clues, show
from police_archive.documents.scanner import ClamdScanner, ScannerError
from police_archive.fetch.client import FetchError, GatewayClient
from police_archive.finder.client import LookupClient
from police_archive.finder.models import Proposal
from police_archive.finder.runner import load_agencies, run_finder, tried_before
from police_archive.llm.base import LlmError
from police_archive.llm.client import BrokerClient
from police_archive.llm.contract import (
    LlmConfig,
    LlmConfigError,
    add_llm_arguments,
    billing_warnings,
    llm_arguments,
    resolve_llm,
)
from police_archive.llm.roles import AgentName
from police_archive.llm.session import RunModel
from police_archive.models import Category, Certainty, DepartmentSources
from police_archive.orchestration.compare import parse_settings, run_comparison
from police_archive.orchestration.experiment import Experiment, parse_setting
from police_archive.orchestration.experiment_report import write_report
from police_archive.orchestration.job import Dependencies
from police_archive.orchestration.periods import redo_periods
from police_archive.orchestration.runner import RunLockedError, run_collection
from police_archive.orchestration.unfinished import LATEST, earlier_run
from police_archive.privacy.review import (
    call_logs,
    in_turn,
    overview,
    review,
    summary,
    write_sample,
)
from police_archive.privacy.verdicts import read_records, verdict_of, writer
from police_archive.processing.client import ProcessorError, SpoolExtractor
from police_archive.scout.models import DepartmentMap
from police_archive.scout.runner import MAPS, run_scout
from police_archive.security.preflight import (
    SecurityConfigurationError,
    collector_problems,
    require_live_opt_in,
)

DEFAULT_SETTINGS = "config/collection.yaml"
DEFAULT_DEPARTMENTS = "config/departments.yaml"
DEFAULT_ATTESTATION = "config/deployment-attestation.yaml"


def _add_workers(command: argparse.ArgumentParser, what: str) -> None:
    command.add_argument(
        "--workers",
        type=int,
        help=f"How many {what} to work on at the same time, each with its own model requests. "
        "The default is run.workers in the settings file, taking turns at the model.",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="police-archive", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    def add(name: str, help_text: str, departments: bool = True) -> argparse.ArgumentParser:
        command = commands.add_parser(name, help=help_text)
        command.add_argument("--settings", type=Path, default=Path(DEFAULT_SETTINGS))
        if departments:
            command.add_argument("--config", type=Path, default=Path(DEFAULT_DEPARTMENTS))
        return command

    collect = add("collect", "Collect records from the configured departments (live).")
    collect.add_argument("--mode", type=Mode, choices=list(Mode), help="Not with --continue.")
    _add_workers(collect, "departments")
    which = collect.add_mutually_exclusive_group()
    which.add_argument("--department", action="append", help="Limit to one id; repeatable.")
    which.add_argument(
        "--continue",
        dest="continued",
        nargs="?",
        const=LATEST,
        metavar="RUN",
        help="Go on with what the latest run, or the named one, did not finish. Its mode, "
        "workers, categories and work limits apply again, unless given.",
    )
    collect.add_argument(
        "--category",
        action="append",
        type=Category,
        choices=list(Category),
        help="Collect only this category; repeatable. The default is run.categories in the "
        "settings file.",
    )
    collect.add_argument("--live", action="store_true", help="Required opt-in for real requests.")
    collect.add_argument(
        "--limits",
        action=argparse.BooleanOptionalAction,
        help="Keep or lift the limits on pages, files, revisits, turns, tokens and time per "
        "department. The default is run.no_limits in the settings file.",
    )
    collect.add_argument("--attestation", type=Path, default=Path(DEFAULT_ATTESTATION))
    collect.add_argument(
        "--compare",
        action="append",
        metavar="MODEL:EFFORT",
        help="Repeat it to collect the named departments once with each setting, each time into "
        "an empty archive of its own, and compare. The real archive stays as it is.",
    )
    collect.add_argument(
        "--no-experiment", action="store_true",
        help="Give every department the same model, whatever run.model_experiment says.",
    )
    add_llm_arguments(collect)

    report = add(
        "model-report", "Compare the settings of run.model_experiment. Offline.",
        departments=False)
    report.add_argument("--baseline", metavar="MODEL:EFFORT", help="Compare with this setting.")
    report.add_argument(
        "--sample", type=int, default=50,
        help="Records per setting to list for judging by eye, each of another department.")

    scout = add("scout", "Map where departments publish records (live). Files are read, not kept.")
    scout.add_argument("--department", action="append", help="Limit to one id; repeatable.")
    scout.add_argument("--limit", type=int, help="Stop after this many departments.")
    _add_workers(scout, "departments")
    scout.add_argument("--again", action="store_true", help="Include departments with a map.")
    scout.add_argument("--live", action="store_true", help="Required opt-in for real requests.")
    scout.add_argument("--attestation", type=Path, default=Path(DEFAULT_ATTESTATION))
    add_llm_arguments(scout)

    find = add(
        "find-websites", "Search for the websites of the agencies in agencies.json (live).",
        departments=False,
    )
    find.add_argument("--limit", type=int, help="Stop after this many agencies.")
    _add_workers(find, "agencies")
    find.add_argument(
        "--search",
        choices=["auto", "free", *get_args(SearchProvider)],
        help="The web search to use. The default is finder.search in the settings file.",
    )
    find.add_argument("--again", action="store_true", help="Include agencies tried before.")
    find.add_argument("--live", action="store_true", help="Required opt-in for real requests.")
    find.add_argument("--attestation", type=Path, default=Path(DEFAULT_ATTESTATION))
    add_llm_arguments(find)

    judge = add(
        "review-call-logs", "Judge which saved call logs hold private details (live). Without "
        "--live, show what is known.", departments=False)
    judge.add_argument("--department", action="append", help="Limit to one id; repeatable.")
    judge.add_argument("--limit", type=int, help="Stop after this many logs.")
    judge.add_argument("--again", action="store_true", help="Include logs with a verdict.")
    judge.add_argument(
        "--sample", type=int, metavar="N",
        help="List up to N logs of each verdict for judging by eye. Needs no model.")
    _add_workers(judge, "logs")
    judge.add_argument("--live", action="store_true", help="Required opt-in to ask the model.")
    judge.add_argument("--attestation", type=Path, default=Path(DEFAULT_ATTESTATION))
    add_llm_arguments(judge)

    preflight = add("preflight", "Run every live-mode check without collecting anything.")
    preflight.add_argument("--attestation", type=Path, default=Path(DEFAULT_ATTESTATION))
    add_llm_arguments(preflight)

    add("validate-config", "Check configuration files offline.")
    status = add("status", "Show the summary of a run.", departments=False)
    status.add_argument("--run-id", required=True)
    periods = add("periods", "Work out the periods of files that are already archived. Offline.")
    periods.add_argument("--dry-run", action="store_true", help="Show the result, change nothing.")
    add("list-pending-sources", "List external domains awaiting manual approval.")
    return parser


class LiveServices:
    """Connections to the four isolated services that the collector and the scout depend on."""

    def __init__(
        self, configuration: Configuration, llm: LlmConfig, agent: AgentName = "collector"
    ) -> None:
        self._agent = agent
        settings = configuration.settings
        services = settings.services
        self._configuration = configuration
        self.gateway = GatewayClient.connect(services.gateway_url)
        self.broker = BrokerClient.connect(services.llm_broker_url, llm, agent)
        self.authentication: str | None = None
        self.scanner = ClamdScanner(
            services.clamd_socket, timedelta(hours=services.max_definition_age_hours)
        )
        self.extractor = SpoolExtractor(
            settings.storage.quarantine_dir,
            settings.storage.staging_dir,
            services.processor_timeout_seconds,
        )

    async def problems(self) -> list[str]:
        problems = []
        try:
            if await self.gateway.policy_fingerprint() != self._configuration.policy_fingerprint():
                problems.append("gateway enforces a different configuration; restart it")
        except FetchError as exc:
            problems.append(f"gateway check failed: {exc.code}")
        try:
            self.authentication = await self.broker.check()
        except LlmError as exc:
            problems.append(f"LLM broker check failed: {exc}")
        try:
            await self.scanner.check_ready()
        except ScannerError as exc:
            problems.append(f"malware scanner check failed: {exc}")
        try:
            self.extractor.check_ready()
        except ProcessorError as exc:
            problems.append(f"document processor check failed: {exc}")
        return problems

    async def aclose(self) -> None:
        await self.gateway.aclose()
        await self.broker.aclose()


def _parallel(args: argparse.Namespace, settings: Settings) -> tuple[int, LlmConfig]:
    """How many jobs run at once, and the model selection. --workers also allows as many model
    requests at once, unless --llm-max-concurrency or its variable says otherwise."""
    workers = settings.run.workers if args.workers is None else args.workers
    if not 1 <= workers <= settings.run.max_workers:
        raise ConfigError(f"--workers must be between 1 and {settings.run.max_workers}")
    file = settings.llm
    if args.workers is not None:
        file = file.model_copy(update={"max_concurrency": workers})
    return workers, resolve_llm(llm_arguments(args), os.environ, file)


def _show_llm(llm: LlmConfig) -> None:
    print("LLM configuration for this run:")
    print(f"  provider: {llm.provider}")
    print(f"  backend: {llm.backend}")
    print(f"  model: {llm.model}")
    print(f"  effort: {llm.effort or 'provider default'}")
    print(f"  timeout: {llm.timeout_seconds} seconds")
    print(f"  retries: {llm.max_retries}")
    print(f"  concurrent requests: {llm.max_concurrency}")
    for warning in billing_warnings(llm):
        print(f"  billing warning: {warning}")


def _check_environment(attestation: Path, llm: LlmConfig) -> None:
    require_live_opt_in(os.environ)
    _show_llm(llm)
    problems = collector_problems(attestation, cli_backend=llm.backend == "cli")
    if problems:
        # Do not contact any service from an environment that already failed.
        raise SecurityConfigurationError(problems)


async def _preflight(
    configuration: Configuration,
    attestation: Path,
    llm: LlmConfig,
    agent: AgentName = "collector",
) -> LiveServices:
    """Return connected services, or raise with every problem found."""
    _check_environment(attestation, llm)
    services = LiveServices(configuration, llm, agent)
    problems = await services.problems()
    if problems:
        await services.aclose()
        raise SecurityConfigurationError(problems)
    print(f"  authentication: {services.authentication}")
    return services


def _experiment(settings: Settings, llm: LlmConfig, off: bool) -> Experiment | None:
    wanted = settings.run.model_experiment
    if wanted is None or off:
        return None
    if llm.setting != wanted.baseline:
        print(f"model experiment: off, because this run does not use {wanted.baseline}")
        return None
    try:
        others = tuple((parse_setting(text, llm), share) for text, share in wanted.shares.items())
    except LlmConfigError as exc:
        raise ConfigError(f"run.model_experiment: {exc}") from exc
    print("model experiment: of the departments that are new, " + ", ".join(
        f"{share:.0%} get {other.setting}" for other, share in others))
    return Experiment(llm, others)


async def _check_settings(broker: BrokerClient, experiment: Experiment | None) -> None:
    """All of them now, not hours later."""
    for other, _ in experiment.others if experiment else ():
        try:
            await broker.check(other)
        except LlmError as exc:
            raise SecurityConfigurationError([
                f"model experiment, {other.setting}: {exc}. To go on without it: --no-experiment"
            ]) from exc


def _selected(configuration: Configuration, wanted: list[str] | None) -> list[Department]:
    departments = configuration.departments
    if not wanted:
        return departments
    unknown = set(wanted) - {department.id for department in departments}
    if unknown:
        raise ConfigError(f"unknown department id: {', '.join(sorted(unknown))}")
    return [item for item in departments if item.id in wanted]


def _unfinished(args: argparse.Namespace, configuration: Configuration) -> list[Department]:
    """What the earlier run left. Its settings are filled in where `args` has none."""
    settings = configuration.settings
    earlier = earlier_run(settings.storage.archive_dir, args.continued)
    known = {department.id: department for department in configuration.departments}
    print(f"going on with run {earlier.run_id}: {len(earlier.unfinished)} of "
          f"{len(earlier.requested)} departments are not finished")
    if earlier.stuck:
        print(f"left out, because two runs in a row made no progress: {', '.join(earlier.stuck)}. "
              "To try them again, name them with --department")
    if gone := [item for item in earlier.unfinished if item not in known]:
        print(f"left out, because they are not configured any more: {', '.join(gone)}")
    args.mode = args.mode or earlier.mode
    if args.workers is None and earlier.workers != settings.run.workers:
        args.workers = min(earlier.workers, settings.run.max_workers)
    args.category = args.category or earlier.categories
    args.limits = not earlier.no_limits if args.limits is None else args.limits
    return [known[item] for item in earlier.unfinished if item in known]


async def _collect(args: argparse.Namespace) -> int:
    if not args.live:
        raise SecurityConfigurationError(["live collection requires the --live flag"])
    require_live_opt_in(os.environ)
    configuration = load_configuration(args.settings, args.config)
    if args.continued:
        departments = _unfinished(args, configuration)
        if not departments:
            print("nothing is left to continue")
            return 0
    elif args.mode is None:
        raise ConfigError("--mode is required, except with --continue")
    else:
        departments = _selected(configuration, args.department)
    workers, llm = _parallel(args, configuration.settings)
    experiment = _experiment(configuration.settings, llm, args.no_experiment)
    services = await _preflight(configuration, args.attestation, llm)
    try:
        await _check_settings(services.broker, experiment)
    except SecurityConfigurationError:
        await services.aclose()
        raise
    print(f"  departments at the same time: {workers}", flush=True)
    no_limits = configuration.settings.run.no_limits if args.limits is None else not args.limits
    ceiling = configuration.settings.run.token_ceiling
    tokens = f"at most {ceiling:,} tokens" if ceiling else "no token ceiling"
    print(f"work limits: {f'OFF, {tokens} per department' if no_limits else 'on'}")
    wanted = args.category or configuration.settings.run.categories
    print(f"categories: {', '.join(category.value for category in wanted)}")
    model = RunModel(
        services.broker,
        llm,
        authentication=services.authentication,
        max_retry_after=configuration.settings.limits.max_retry_after_seconds,
        max_pause=60 * configuration.settings.run.max_pause_minutes,
        say=lambda text: print(text, flush=True),
    )
    try:
        summary = await run_collection(
            configuration,
            departments,
            args.mode,
            Dependencies(services.gateway, model, services.scanner, services.extractor),
            workers,
            no_limits=no_limits,
            categories=args.category,
            experiment=experiment,
        )
    finally:
        await services.aclose()
    print(f"run {summary['run_id']} finished")
    print(json.dumps(summary["totals"], indent=2))
    for reason, advice in (
        ("department_storage_limit", "go on with --continue, or raise limits.max_department_bytes"),
        ("time_limit", "go on with --continue, or raise run.exploring_minutes"),
        ("archive_storage_limit", "raise storage.max_total_bytes, and the disk if it is full"),
    ):
        ids = [k for k, d in summary["departments"].items() if d["stop_reason"] == reason]
        if ids:
            print(f"stopped by a limit: {', '.join(ids)}; {advice}", file=sys.stderr)
    if halted := summary["llm"]["halted_by"]:
        print(f"model access stopped the run early: {halted}", file=sys.stderr)
        print("archived files are kept; fix the cause and go on with --continue", file=sys.stderr)
        return 4
    return 1 if any(d["status"] == "failed" for d in summary["departments"].values()) else 0


async def _compare(args: argparse.Namespace) -> int:
    if not args.live:
        raise SecurityConfigurationError(["a live comparison requires the --live flag"])
    require_live_opt_in(os.environ)
    if not args.department:
        raise ConfigError("--compare needs each department named with --department")
    configuration = load_configuration(args.settings, args.config)
    departments = _selected(configuration, args.department)
    run = configuration.settings.run
    workers, base = _parallel(args, configuration.settings)
    settings = parse_settings(args.compare, base)
    services = await _preflight(configuration, args.attestation, settings[0])
    brokers = [
        BrokerClient.connect(configuration.settings.services.llm_broker_url, llm)
        for llm in settings
    ]
    try:
        for llm, broker in zip(settings, brokers, strict=True):
            try:  # All of them now, not hours later.
                await broker.check()
            except LlmError as exc:
                raise SecurityConfigurationError([f"{llm.model}, {llm.effort}: {exc}"]) from exc
        print(f"  departments at the same time: {workers}", flush=True)
        models = [
            RunModel(
                broker,
                llm,
                authentication=services.authentication,
                max_retry_after=configuration.settings.limits.max_retry_after_seconds,
                max_pause=60 * run.max_pause_minutes,
                say=lambda text: print(text, flush=True),
            )
            for llm, broker in zip(settings, brokers, strict=True)
        ]
        folder, halted = await run_comparison(
            configuration,
            departments,
            args.mode or Mode.BACKFILL,
            [
                (llm, Dependencies(services.gateway, model, services.scanner, services.extractor))
                for llm, model in zip(settings, models, strict=True)
            ],
            workers,
            no_limits=run.no_limits if args.limits is None else not args.limits,
            categories=args.category,
            say=lambda text: print(text, flush=True),
        )
    finally:
        for broker in brokers:
            await broker.aclose()
        await services.aclose()
    print((folder / "report.md").read_text(encoding="utf-8"))
    print(f"the report and the differences are in {folder}")
    if halted:
        print(f"model access stopped the comparison early: {halted}", file=sys.stderr)
        return 4
    return 0


async def _scout(args: argparse.Namespace) -> int:
    if not args.live:
        raise SecurityConfigurationError(["a live survey requires the --live flag"])
    require_live_opt_in(os.environ)
    configuration = load_configuration(args.settings, args.config)
    departments = _selected(configuration, args.department)
    workers, llm = _parallel(args, configuration.settings)
    services = await _preflight(configuration, args.attestation, llm, "scout")
    print(f"  departments at the same time: {workers}", flush=True)
    model = RunModel(
        services.broker,
        llm,
        authentication=services.authentication,
        max_retry_after=configuration.settings.limits.max_retry_after_seconds,
    )

    def report(found: DepartmentMap) -> None:
        kinds = ", ".join(sorted({item.kind for item in found.documents})) or "no records seen"
        print(f"{found.department_id}: {found.status} ({found.stop_reason}); {kinds}", flush=True)

    try:
        maps = await run_scout(
            configuration, departments,
            Dependencies(services.gateway, model, services.scanner, services.extractor),
            workers=workers, again=args.again, limit=args.limit, report=report,
        )
    finally:
        await services.aclose()
    archive = configuration.settings.storage.archive_dir
    tokens = sum(found.tokens for found in maps)
    print(f"{len(maps)} of {len(departments)} department(s) surveyed, {tokens} tokens")
    print(f"maps are in {archive / MAPS}. Review them with the registry: registry/README.md")
    return _halted(model)


async def _find_websites(args: argparse.Namespace) -> int:
    if not args.live:
        raise SecurityConfigurationError(["a live search requires the --live flag"])
    require_live_opt_in(os.environ)
    settings = load_settings(args.settings)
    folder = settings.finder.folder
    agencies = load_agencies(folder / "agencies.json")
    settled = set() if args.again else tried_before(folder / "results")
    agencies = [agency for agency in agencies if agency.ori not in settled][: args.limit]
    if not agencies:
        print("every agency in the list was tried before; use --again to repeat")
        return 0
    workers, llm = _parallel(args, settings)
    _check_environment(args.attestation, llm)
    broker = BrokerClient.connect(settings.services.llm_broker_url, llm, "finder")
    lookup = LookupClient.connect(settings.services.lookup_url)
    problems = []
    try:
        try:
            authentication = await broker.check()
        except LlmError as exc:
            problems.append(f"LLM broker check failed: {exc}")
        try:
            providers = await lookup.check(
                args.search or settings.finder.search, settings.finder.free_searches
            )
        except FetchError as exc:
            problems.append(f"lookup service check failed: {exc}")
        if problems:
            raise SecurityConfigurationError(problems)
        model = RunModel(
            broker,
            llm,
            authentication=authentication,
            max_retry_after=settings.limits.max_retry_after_seconds,
        )
        print(f"  agencies at the same time: {workers}", flush=True)
        print(f"web search: {', then '.join(providers)}", flush=True)
        lookup.on_switch = lambda old, why, new: print(
            f"web search: {old} stopped ({why}), going on with {new}", flush=True
        )
        path, results = await run_finder(
            settings, agencies, lookup, model, folder / "results", workers=workers,
            report=lambda item: print(
                f"{item.ori}: {item.url if isinstance(item, Proposal) else 'not found'}", flush=True
            ),
        )
    finally:
        await broker.aclose()
        await lookup.aclose()
    print(f"{len(results.proposals)} proposed, {len(results.not_found)} not found")
    used = ", ".join(f"{count} with {name}" for name, count in results.searches.items())
    print(f"searches: {used or 'none'}. Model tokens: {results.tokens}")
    print(f"results are in {path}. Import them offline with registry add-proposals")
    if results.stopped_by:
        print(f"stopped early: {results.stopped_by}", file=sys.stderr)
        return 4
    return 0


async def _review(args: argparse.Namespace) -> int:
    settings = load_settings(args.settings)
    folder = settings.storage.reviews_dir
    if any(value is not None and value < 1 for value in (args.limit, args.sample)):
        raise ConfigError("--limit and --sample must be at least 1")
    logs = [log for log in call_logs(settings.storage.archive_dir)
            if not args.department or log.department in args.department]
    records = read_records(folder)
    if not args.live:
        print("\n".join(overview(logs, records)))
        if args.sample:
            target = write_sample(folder, logs, records, args.sample)
            print(f"written to {target}. Judge sample.csv before you open sample-key.csv"
                  if target else "there is no verdict yet, so there is no sample")
        print("nothing was reviewed. Add --live to review")
        return 0
    if args.sample:
        raise ConfigError("--sample goes without --live")
    todo = in_turn(log for log in logs
                   if args.again or verdict_of(records.get(log.sha256)) is None)[: args.limit]
    if not todo:
        print("\n".join([*overview(logs, records), "review complete: nothing is left"]))
        return 0
    workers, llm = _parallel(args, settings)
    _check_environment(args.attestation, llm)
    broker = BrokerClient.connect(settings.services.llm_broker_url, llm, "reviewer")
    try:
        try:
            authentication = await broker.check()
        except LlmError as exc:
            raise SecurityConfigurationError([f"LLM broker check failed: {exc}"]) from exc
        model = RunModel(
            broker, llm, authentication=authentication,
            max_retry_after=settings.limits.max_retry_after_seconds,
            max_pause=60 * settings.run.max_pause_minutes,
            say=lambda text: print(text, flush=True),
        )
        with writer(folder) as add:
            print(f"reviewing {len(todo)} call logs, at the same time: {workers}", flush=True)
            counts = await review(
                settings.storage.archive_dir, todo, model, add, workers=workers,
                say=lambda text: print(text, flush=True))
    finally:
        await broker.aclose()
    used = model.report()["usage"]
    print(f"this review: {summary(counts)}. Model tokens: "
          + ", ".join(f"{used[name]['reported_total'] or 0:,} {name.split('_')[0]}"
                      for name in ("input_tokens", "output_tokens")))
    print("\n".join(overview(logs, read_records(folder))))
    left = len(todo) - counts.total() + counts["failed"]
    print(f"{left} of these have no verdict. Run it again to go on" if left else "review complete")
    return _halted(model) or (1 if left else 0)


def _halted(model: RunModel) -> int:
    if model.halted is None:
        return 0
    print(f"model access stopped the run early: {model.halted.label}", file=sys.stderr)
    return 4


async def _check(args: argparse.Namespace) -> int:
    configuration = load_configuration(args.settings, args.config)
    llm = resolve_llm(llm_arguments(args), os.environ, configuration.settings.llm)
    services = await _preflight(configuration, args.attestation, llm)
    await services.aclose()
    print("all preflight checks passed")
    return 0


def _validate(args: argparse.Namespace) -> int:
    configuration = load_configuration(args.settings, args.config)
    print(f"valid: {len(configuration.departments)} department(s)")
    try:
        llm = resolve_llm({}, os.environ, configuration.settings.llm)
        print(f"LLM: {llm.provider}, {llm.backend}, {llm.model}, effort {llm.effort or 'default'}")
    except LlmConfigError as exc:
        print(f"note: collect needs LLM flags as things stand. {exc}")
    return 0


def _status(args: argparse.Namespace) -> int:
    if not re.fullmatch(r"[A-Za-z0-9-]{1,64}", args.run_id):
        raise ConfigError("invalid run id")
    archive = load_settings(args.settings).storage.archive_dir
    path = archive / "runs" / args.run_id / "summary.json"
    try:
        summary: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConfigError(f"no readable summary for run {args.run_id}") from exc
    if summary["status"] == "running":
        print("This run has not finished. If no collector is running, it was interrupted;")
        print("go on with: collect --live --continue. Files it finalized are kept.")
    print(json.dumps(summary, indent=2, ensure_ascii=True))
    return 0


def _pending(args: argparse.Namespace) -> int:
    configuration = load_configuration(args.settings, args.config)
    archive = configuration.settings.storage.archive_dir
    rows, rules = 0, configuration.site_rules()
    for path in sorted(archive.glob("US/*/*/sources.json")):
        sources = DepartmentSources.model_validate_json(path.read_text(encoding="utf-8"))
        known = rules.get(sources.department_id)
        for pending in sources.pending_domains.values():
            if not (known and known.opens(pending.host, pending.found_on)):
                rows += 1
                print(f"{sources.department_id}\t{pending.host}")
                print(f"  example:  {pending.example_url}")
                print(f"  found on: {pending.found_on}")
                print(f"  reason:   {pending.reason}")
    print(f"{rows} domain(s) awaiting review. Approve by editing the departments file.")
    return 0


def _model_report(args: argparse.Namespace) -> int:
    settings = load_settings(args.settings)
    wanted = settings.run.model_experiment
    baseline = args.baseline or (wanted.baseline if wanted else None)
    if baseline is None:
        raise ConfigError("run.model_experiment is off, so name the setting to compare with: "
                          "--baseline MODEL:EFFORT")
    if args.sample < 0:
        raise ConfigError("--sample must be at least 0")
    folder, text = write_report(settings.storage.archive_dir, baseline, args.sample)
    print(text)
    print(f"written to {folder}. Judge sample.csv before you open sample-key.csv")
    return 0


def _periods(args: argparse.Namespace) -> int:
    configuration = load_configuration(args.settings, args.config)
    counts: Counter[str] = Counter()
    for item in redo_periods(configuration, dry_run=args.dry_run):
        counts[item.period.certainty.value] += 1
        span = show(item.period.span) if item.period.span else "-"
        # Labels come from websites, so nothing but printable ASCII reaches the terminal.
        print(f"{item.period.certainty.value:<9}  {span:<24}  {ascii(item.entry.link_label)}")
        for clue in clean_clues(item.period):
            print(f"             {ascii(clue)[1:-1]}")
    print(", ".join(f"{counts[level]} {level}" for level in Certainty))
    print("nothing was changed" if args.dry_run else "the records are updated; no file was moved")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        match args.command:
            case "scout":
                return asyncio.run(_scout(args))
            case "find-websites":
                return asyncio.run(_find_websites(args))
            case "review-call-logs":
                return asyncio.run(_review(args))
            case "collect":
                return asyncio.run(_compare(args) if args.compare else _collect(args))
            case "preflight":
                return asyncio.run(_check(args))
            case "validate-config":
                return _validate(args)
            case "model-report":
                return _model_report(args)
            case "periods":
                return _periods(args)
            case "status":
                return _status(args)
            case _:
                return _pending(args)
    except SecurityConfigurationError as exc:
        print("refused to start:", file=sys.stderr)
        for problem in exc.problems:
            print(f"  - {problem}", file=sys.stderr)
        return 3
    except (ConfigError, RunLockedError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
