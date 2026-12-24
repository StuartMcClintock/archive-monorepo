"""Command line: python -m archiver <command>. Meant to run in the agent container."""
import argparse
import json
import os
import signal
import sys
from pathlib import Path

from . import logs, manifest, reports
from .archive import write_text
from .config import load
from .llm import contract


USES_MODEL = ("collect", "check")


def _identifiers(args):
    found = list(args.schools)
    if args.file:
        text = Path(args.file).read_text(encoding="utf-8")
        if text.lstrip().startswith("{"):  # an answers file made by the sample command
            found += [s["institution_id"] for s in json.loads(text)["schools"]]
        else:
            found += [line.split("#")[0].strip() for line in text.splitlines()]
    found = [f for f in dict.fromkeys(found) if f]
    if not found:
        sys.exit("name at least one school, or use --file")
    return found


def collect(settings, args):
    from . import runner
    from .llm.client import connect, describe
    identifiers = _identifiers(args)
    model, access = connect(settings)
    print(describe(settings.llm, access) + "\n", flush=True)
    services = runner.build_services(settings, model)
    batch_id, results = runner.collect(settings, services, identifiers)
    folder = reports.build(services.state, services.archive, settings.paths.reports, batch_id, [r for r in results if r["run_id"] is None])
    for r in results:
        print(f"{r['status']:<22} {len(r.get('documents', [])):>3} documents  {r['name']}" + (f"  ({r['reason']})" if r["reason"] else ""))
    print(f"\nReport: {folder}/index.html")
    if model.halted:
        again = [r["institution_id"] for r in results if r["status"] == "failed"]
        print(f"\nStopped early. {model.halted}\nEverything archived so far is kept. Once this is fixed, collect these again:\n  {' '.join(again)}")
    return int(model.halted is not None or any(r["status"] == "failed" for r in results))


def reprocess(settings, args):
    from . import runner
    results = runner.reprocess(settings, runner.build_services(settings), args.school)
    for r in results:
        print(f"{r['extraction']:<12} {r['document']}")
    return int(any(r["extraction"] == "failed" for r in results))


def report(settings, args):
    state, archive = _stores(settings)
    print(reports.build(state, archive, settings.paths.reports, args.batch) / "index.html")
    return 0


def show(settings, args):
    state, archive = _stores(settings)
    run = state.row("SELECT run_id FROM run WHERE (institution_id = ? OR run_id = ?) AND status != 'running' ORDER BY started_at DESC, run_id DESC LIMIT 1", args.school, args.school)
    found = manifest.load(state, archive, run["run_id"]) if run else None
    if not found:
        sys.exit(f"nothing has been collected for {args.school}")
    print(json.dumps(found, indent=2, ensure_ascii=True))  # ASCII only, so archived text cannot send codes to the terminal
    return 0


def check(settings, args):
    from . import check as checks
    failed = 0
    for name, passed, detail in checks.run(settings):
        print(f"{'SKIP' if passed is None else 'PASS' if passed else 'FAIL'}  {name}: {detail}")
        failed += passed is False
    return int(failed > 0)


def sample(settings, args):
    from registry.query import Registry

    from . import evaluate as evaluation
    if os.path.exists(args.output):
        sys.exit(f"{args.output} already exists, and may hold someone's review")
    with Registry(str(settings.paths.registry)) as registry:
        answers = evaluation.sample(registry, args.per_group, args.seed)
    write_text(Path(args.output), answers.model_dump_json(indent=2) + "\n")
    print(f"{len(answers.schools)} schools written to {args.output}")
    return 0


def evaluate(settings, args):
    from . import evaluate as evaluation
    state, archive = _stores(settings)
    answers = evaluation.Answers.model_validate_json(Path(args.answers).read_text(encoding="utf-8"))
    print(json.dumps(evaluation.evaluate(state, archive, answers), indent=2))
    return 0


def _stores(settings):
    from .archive import Archive
    from .state import State
    state = State(settings.paths.state)
    return state, Archive(settings.paths.archive, state)


def main():
    parser = argparse.ArgumentParser(prog="python -m archiver", description=__doc__)
    parser.add_argument("--config", default=os.environ.get("ARCHIVER_CONFIG"), help="override file, such as config/local.toml")
    commands = parser.add_subparsers(dest="command", required=True)
    p = commands.add_parser("collect", help="collect curriculum for one or more schools")
    p.add_argument("schools", nargs="*", help="registry ids or NCES ids")
    p.add_argument("--file", help="a file with one id per line, or an answers file")
    p.add_argument("--concurrency", type=int, help="schools at the same time")
    contract.add_arguments(p)
    p = commands.add_parser("reprocess", help="extract text again from archived originals, without downloading")
    p.add_argument("school")
    p = commands.add_parser("report", help="build a batch's report again")
    p.add_argument("batch")
    p = commands.add_parser("show", help="print the latest manifest of a school, or of a run id")
    p.add_argument("school")
    p = commands.add_parser("check", help="check the services, the network restrictions and, if one is configured, access to the model")
    contract.add_arguments(p)
    p = commands.add_parser("sample", help="choose schools for an evaluation")
    p.add_argument("output")
    p.add_argument("--per-group", type=int, default=5)
    p.add_argument("--seed", type=int, default=1)
    p = commands.add_parser("evaluate", help="score collected schools against prepared answers")
    p.add_argument("answers")
    args = parser.parse_args()
    os.umask(0o027)
    signal.signal(signal.SIGTERM, signal.default_int_handler)  # `docker stop` ends a batch as Ctrl-C does
    try:
        settings = load(args.config or None, contract.flags(args) if args.command in USES_MODEL else None, getattr(args, "concurrency", None))
        logs.setup(settings.paths.state)
        return globals()[args.command](settings, args)
    except contract.LLMError as error:
        print(f"The model cannot be used, so nothing was collected. {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
