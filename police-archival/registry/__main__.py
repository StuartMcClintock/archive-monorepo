"""python3 -m registry: list US law enforcement agencies and their official websites."""

import argparse
import csv
import json
import sys
import tempfile
from collections import Counter
from pathlib import Path

from registry import findings, sources
from registry.build import DATA, FINDINGS, MAPS, Registry, build, check_websites, draft, sample
from registry.sources import SourceError


def ascii_only(text):
    """Text from websites must not control the terminal."""
    return str(text or "").encode("ascii", "backslashreplace").decode("ascii")


def _import_finder(registry, paths, *, checks=False, approve_official=False):
    """Use cached federal sources only, and publish decisions after a successful rebuild."""
    rows = findings.read(FINDINGS)
    agencies = registry.rows("SELECT * FROM agency")
    known = {a["ori"] for a in agencies}
    cache = DATA / "finder"
    cache.mkdir(exist_ok=True)
    counts = Counter()
    with tempfile.TemporaryDirectory(dir=cache) as staging:
        if checks:
            domains = sources.read_domains(DATA / "raw")
            for path in paths:
                counts.update(findings.apply_checks(
                    path, cache, rows, agencies, domains, approve_official))
        else:
            for path in paths:
                batch = findings.load_batch(path)
                name = batch["run_id"] + ".json"
                target, staged = cache / name, Path(staging) / name
                if target.is_symlink():
                    raise SourceError(f"unsafe cached result: {name}")
                if target.exists() or staged.exists():
                    old = target if target.exists() else staged
                    if old.read_bytes() != path.read_bytes():
                        raise SourceError(f"conflicting finder results: {name}")
                else:
                    staged.write_bytes(path.read_bytes())
                counts.update(findings.add_proposals(batch, rows, known))
        new = []
        try:
            for path in Path(staging).glob("*.json"):
                target = cache / path.name
                path.replace(target)
                new.append(target)
            with tempfile.TemporaryDirectory(dir=FINDINGS.parent) as folder:
                proposed = Path(folder) / FINDINGS.name
                findings.write(proposed, rows)
                build(DATA, proposed, offline=True, log=lambda _: None)
                proposed.replace(FINDINGS)
        except Exception:
            for path in new:
                path.unlink(missing_ok=True)
            raise
    print(", ".join(f"{count} {name}" for name, count in counts.items()))
    print("Review pending websites with python3 -m registry review")


def _add_maps(registry, paths, ori):
    if ori and len(paths) > 1:
        raise SourceError("--ori goes with one map")
    rows = findings.read(FINDINGS)
    known = {row["ori"] for row in registry.rows("SELECT ori FROM agency")}
    for path in paths:
        name, new = findings.add_map(path, rows, known, MAPS, ori)
        print(f"{name}: map saved, {new} new proposal(s)")
    findings.write(FINDINGS, rows)
    build(offline=True, log=lambda _: None)


def _result(word):
    """The word for the command line. In the file, "unchecked" is an empty field."""
    return "" if word == "unchecked" else word


def _tally(rows):
    counts = Counter(row["result"] for row in rows)
    return ", ".join(f"{counts[result]} {result or 'unchecked'}"
                     for result in findings.RESULTS if counts[result]) or "none"


def _review(registry, state, result):
    rows = registry.findings(status="proposed", state=state, result=_result(result))
    for group, meaning in findings.RESULTS.items():
        members, last = [row for row in rows if row["result"] == group], None
        if members:
            print(f"\n== {group or 'unchecked'}: {meaning} ({len(members)})")
        for row in members:
            if row["ori"] != last:
                last = row["ori"]
                print(f"\n{last}  {row['state']}  {row['name']}")
            print(f"  {row['use']:<13} {ascii_only(row['url'])}")
            if row["evidence_url"] != row["url"]:
                print(f"      seen on {ascii_only(row['evidence_url'])}")
            print(f"      {ascii_only(row['note'])}")
    print(f"\n{len(rows)} proposal(s): {_tally(rows)}")
    print("Review in isolation, then approve ORI [URL ...] or reject ORI [URL ...]. "
          "approve --all takes everything")


def _approve_all(registry, state, result):
    rows = findings.read(FINDINGS)
    oris = {row["ori"] for row in registry.rows(
        "SELECT ori FROM agency WHERE ?1 IS NULL OR state = ?1", [state])}
    chosen, outside = findings.approve_all(rows, oris, _result(result))
    findings.write(FINDINGS, rows)
    build(offline=True, log=lambda _: None)
    print(f"approved {len(chosen)} proposal(s): {_tally(chosen)}")
    if outside:
        print(f"{outside} outside host(s) left: approve these by name, with approve ORI URL")


def _maps(registry, state, kind, as_csv):
    names = {row["ori"]: row for row in registry.rows("SELECT ori, name, state FROM agency")}
    maps = [(ori, found) for ori, found in findings.read_maps(MAPS).items()
            if ori in names and state in (None, names[ori]["state"])]
    # Records that disappear from the website come first.
    maps.sort(key=lambda item: not any(d["keeps_only_recent"] for d in item[1]["documents"]))
    if as_csv:
        writer = csv.DictWriter(sys.stdout, findings.SERIES, lineterminator="\n")
        writer.writeheader()
        for ori, found in maps:
            writer.writerows(row for row in findings.series(ori, names[ori], found)
                             if kind in (None, row["kind"]))
        return
    for ori, found in maps:
        lines = findings.summarize(found, kind)
        if lines or not kind:
            print(f"\n{ori}  {names[ori]['state']}  {names[ori]['name']}: {found['status']}, "
                  f"{found['scouted_at'][:10]}")
            print("".join(f"    {ascii_only(line)}\n" for line in "\n".join(lines).splitlines()),
                  end="")


def _sample(registry, count, include, seed):
    """A complete departments.yaml. Agencies with a map are left out, so the next sample is new."""
    chosen = sample(registry, count, include, findings.read_maps(MAPS), seed)
    print("# From `registry sample`, for the scout. Nobody reviewed these websites one by one.\n"
          "# Never run `collect` with this file without --department.\n"
          "schema_version: 1\ndepartments:")
    states = Counter()
    for ori in chosen:
        agency, sites = registry.get(ori)
        states[agency["state"]] += 1
        entry = draft(agency, sites, registry.findings(ori))
        print("\n".join(line for line in entry.splitlines() if not line.startswith("  #")))
    print(f"{len(chosen)} departments in {len(states)} states", file=sys.stderr)


def main(arguments=None):
    parser = argparse.ArgumentParser(prog="python3 -m registry", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    update = commands.add_parser("update", help="download missing source files and rebuild")
    update.add_argument("--refresh", action="store_true", help="download everything again")
    check = commands.add_parser(
        "check", help="contact listed websites from this computer, largest agencies first")
    check.add_argument("--state", type=str.upper)
    check.add_argument("--limit", type=int, default=200, help="number of websites (default 200)")
    check.add_argument("--again", action="store_true", help="include websites checked before")
    commands.add_parser("coverage", help="count agencies and known websites by type")
    search = commands.add_parser("search", help="find agencies, largest population first")
    search.add_argument("text", nargs="?", default="")
    search.add_argument("--state")
    search.add_argument("--type", dest="type_", help='such as "City" or "County"')
    has = search.add_mutually_exclusive_group()
    has.add_argument("--website", action="store_true", default=None, dest="has_website")
    has.add_argument("--no-website", action="store_false", default=None, dest="has_website")
    search.add_argument("--limit", type=int, default=50)
    search.add_argument("--json", action="store_true")
    show = commands.add_parser("show", help="everything known about one agency")
    show.add_argument("ori")
    missing = commands.add_parser(
        "missing", help="print agencies.json for the finder: agencies without a website")
    missing.add_argument("--state", type=str.upper)
    missing.add_argument("--limit", type=int, default=50)
    proposals = commands.add_parser(
        "add-proposals", help="save finder proposals offline, without approving them")
    proposals.add_argument("paths", type=Path, nargs="+")
    reports = commands.add_parser("add-verifications", help="apply EC2 checks offline")
    reports.add_argument("paths", type=Path, nargs="+")
    reports.add_argument("--approve-official", action="store_true",
                         help="approve only confirmed, registered .gov homepages")
    maps = commands.add_parser("add-maps", help="add maps from the scout")
    maps.add_argument("paths", type=Path, nargs="+")
    maps.add_argument("--ori", type=str.upper, help="if the department ID does not end in it")
    review = commands.add_parser("review", help="show what waits for a decision, with evidence")
    review.add_argument("--state", type=str.upper)
    results = [result or "unchecked" for result in findings.RESULTS]
    review.add_argument("--result", choices=results, help="only what the EC2 check rated so")
    for word in ("approve", "reject"):
        decision = commands.add_parser(
            word, help=f"{word} an agency's proposals: the named ones, or all")
        decision.add_argument("ori", type=str.upper, nargs="?" if word == "approve" else None)
        decision.add_argument("urls", nargs="*")
        if word == "approve":
            decision.add_argument("--all", action="store_true",
                                  help="approve every proposal of every agency, without review")
            decision.add_argument("--state", type=str.upper, help="with --all: only this state")
            decision.add_argument("--result", choices=results,
                                  help="with --all: only what the EC2 check rated so")
    seen = commands.add_parser("maps", help="which records the scout saw, and where")
    seen.add_argument("--state", type=str.upper)
    seen.add_argument("--kind", help="calls_for_service or other")
    seen.add_argument("--csv", action="store_true", dest="as_csv",
                      help="one row for each series of records, to sort them into types")
    entry = commands.add_parser("draft", help="print departments.yaml entries to review")
    entry.add_argument("ori", nargs="+")
    some = commands.add_parser(
        "sample", help="print a departments.yaml with varied agencies for the scout")
    some.add_argument("--count", type=int, default=400)
    some.add_argument("--include", type=str.upper, action="append", default=[], metavar="ORI",
                      help="put this agency first; repeatable")
    some.add_argument("--seed", type=int, default=1, help="another number gives another sample")
    options = vars(parser.parse_args(arguments))
    command = options.pop("command")
    everything = options.pop("all", False)
    if command == "approve":
        filtered = options["state"] or options["result"]
        if everything == bool(options["ori"]) or (filtered and not everything):
            parser.error("approve needs an ORI, or --all with an optional --state and --result")

    try:
        if command == "update":
            build(refresh=options["refresh"])
        elif command == "check":
            check_websites(**options)
        registry = Registry()
        if command in ("update", "check", "coverage"):
            print(f"{'type':<24}{'agencies':>9}{'website':>9}{'well matched':>14}{'confirmed':>11}"
                  f"{'ambiguous':>11}")
            for row in registry.coverage():
                print(f"{row['type']:<24}{row['agencies']:>9}{row['with_website']:>9}"
                      f"{row['well_matched'] or 0:>14}{row['confirmed'] or 0:>11}"
                      f"{row['ambiguous']:>11}")
        elif command == "search":
            as_json = options.pop("json")
            found = registry.search(**options)
            if as_json:
                print(json.dumps(found, indent=1))
            else:
                for row in found:
                    print(f"{row['ori']}  {row['state']}  {row['name']}  "
                          f"{row['website'] or '-'}  "
                          f"{row['website_certainty'] or row['match']}, "
                          f"{row['website_check'] or 'no website'}")
        elif command == "show":
            agency, sites = registry.get(options["ori"])
            extra = {"websites": sites, "findings": registry.findings(agency["ori"]),
                     "map": findings.read_maps(MAPS).get(agency["ori"])}
            print(json.dumps({**agency, **extra}, indent=1))
        elif command == "draft":
            print("\n\n".join(
                draft(*registry.get(ori), registry.findings(ori.upper()))
                for ori in options["ori"]))
        elif command == "sample":
            _sample(registry, **options)
        elif command == "missing":
            print(json.dumps(registry.missing(**options), indent=1))
        elif command == "add-proposals":
            _import_finder(registry, **options)
        elif command == "add-verifications":
            _import_finder(registry, checks=True, **options)
        elif command == "add-maps":
            _add_maps(registry, **options)
        elif command == "review":
            _review(registry, **options)
        elif command == "maps":
            _maps(registry, **options)
        elif everything:
            _approve_all(registry, options["state"], options["result"])
        elif command in ("approve", "reject"):
            rows = findings.read(FINDINGS)
            status = {"approve": "approved", "reject": "rejected"}[command]
            for row in findings.decide(rows, options["ori"], options["urls"], status):
                print(f"{status}: {row['use']} {ascii_only(row['url'])}")
            findings.write(FINDINGS, rows)
            build(offline=True, log=lambda _: None)
    except SourceError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
