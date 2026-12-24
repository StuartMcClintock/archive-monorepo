"""Command line: python3 -m registry <command>"""
import argparse
import json
import os
import sqlite3
import sys

from . import build, fetch, validate
from .query import KINDS, Registry
from .readers import SourceFormatError


def show(rows, as_json):
    if as_json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        return
    for r in rows:
        place = ", ".join(filter(None, [r["city"], r["location_state"]]))
        grades = f"{r['lowest_grade']}-{r['highest_grade']}" if r["lowest_grade"] else "grades unknown"
        state = {1: "", 0: f" [{r['status']}]", None: " [status unknown]"}[r["is_operating"]]
        print(f"{r['institution_id']:<24} {r['name']} ({place}; {grades}){state}  {r['website'] or ''}")
    print(f"{len(rows)} shown", file=sys.stderr)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python3 -m registry", description="Local registry of U.S. schools and education agencies.")
    parser.add_argument("--db", default=build.DATABASE, help="database file (default: data/registry.sqlite)")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("update", help="download and import any release in sources.json that is not in the database yet")
    commands.add_parser("rebuild", help="build a fresh database from sources.json and replace the current one")
    commands.add_parser("check-updates", help="ask NCES whether newer files exist")
    commands.add_parser("validate", help="check the database against its sources and write data/reports/")
    commands.add_parser("stats", help="counts by kind")
    find = commands.add_parser("search", help="find institutions by name or city")
    find.add_argument("text", nargs="?")
    find.add_argument("--state")
    find.add_argument("--kind", choices=KINDS)
    find.add_argument("--offers", metavar="GRADE", help="PK, KG or 1 to 13")
    find.add_argument("--include-closed", action="store_true")
    find.add_argument("--limit", type=int, default=50)
    get = commands.add_parser("show", help="everything known about one institution")
    get.add_argument("id", help="registry, NCES or state ID")
    get.add_argument("--source", action="store_true", help="show the original source values instead")
    get.add_argument("--history", action="store_true", help="show one description per release")
    of = commands.add_parser("schools", help="schools of an agency")
    of.add_argument("id")
    of.add_argument("--include-closed", action="store_true")
    run = commands.add_parser("sql", help="run a read-only SQL query and print JSON")
    run.add_argument("query")
    for sub in (find, of):
        sub.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    if args.command in ("update", "rebuild"):
        added = getattr(build, args.command)(args.db)
        print(f"{len(added)} releases imported" + ("" if added else "; the database already has everything in sources.json"))
    elif args.command == "check-updates":
        year, new = fetch.check_updates([s["url"] for s in build.manifest()["releases"]])
        print(f"NCES's newest public school year is {year}.")
        print("New files to add to registry/sources.json:\n" + "\n".join(new) if new else "sources.json is up to date.")
        print("Private school survey releases must be checked by hand: https://nces.ed.gov/surveys/pss/pssdata.asp")
    elif args.command == "validate":
        if not os.path.exists(args.db):
            raise FileNotFoundError(f"{args.db} does not exist. Build it with: python3 -m registry update")
        db = sqlite3.connect(args.db)
        report = validate.validate(db)
        path = validate.write(report, db, os.path.join(os.path.dirname(os.path.abspath(args.db)), "reports"))
        for check in report.checks:
            print(f"{check['result']:<5}{check['check']}: {check['detail']}")
        print(f"Report: {path}")
        return int(report.failed)
    else:
        with Registry(args.db) as registry:
            if args.command == "stats":
                print(json.dumps(registry.sql("SELECT kind, count(*) AS records, sum(is_operating) AS operating, max(school_year) AS "
                                              "school_year FROM institutions GROUP BY kind"), indent=2))
            elif args.command == "search":
                show(registry.search(args.text, args.state, args.kind, None if args.include_closed else True, args.offers, args.limit), args.json)
            elif args.command == "schools":
                show(registry.schools_of(args.id, None if args.include_closed else True), args.json)
            elif args.command == "sql":
                print(json.dumps(registry.sql(args.query), indent=2, ensure_ascii=False))
            else:
                result = registry.source(args.id) if args.source else registry.history(args.id) if args.history else registry.get(args.id)
                print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (LookupError, ValueError, OSError, RuntimeError, sqlite3.Error, SourceFormatError) as error:
        sys.exit(f"error: {error}")
