"""python3 -m registry: list US law enforcement agencies and their official websites."""

import argparse
import json
import sys

from registry.build import Registry, build, check_websites, draft
from registry.sources import SourceError


def main(arguments=None):
    parser = argparse.ArgumentParser(prog="python3 -m registry", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    update = commands.add_parser("update", help="download missing source files and rebuild")
    update.add_argument("--refresh", action="store_true", help="download everything again")
    check = commands.add_parser(
        "check", help="open listed homepages once each, largest agencies first")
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
    entry = commands.add_parser("draft", help="print departments.yaml entries to review")
    entry.add_argument("ori", nargs="+")
    options = vars(parser.parse_args(arguments))
    command = options.pop("command")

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
            print(json.dumps({**agency, "websites": sites}, indent=1))
        elif command == "draft":
            print("\n\n".join(draft(*registry.get(ori)) for ori in options["ori"]))
    except SourceError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
