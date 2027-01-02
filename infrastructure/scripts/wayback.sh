# Submits to the Wayback Machine from this Mac, so that no server has to be on for it. See police-archival/docs/wayback.md.
. "$(dirname "$0")/lib.sh"
usage="wayback list | key | count | run [--limit <n>] [--category <name>] [--kind <name>] [--privacy-level 1|2|3] | show | fingerprint | migrate | export | snapshot | backup --github OWNER/REPO | restore [--github OWNER/REPO]"
folder=$REPOSITORY/police-archival/data/wayback
python=$REPOSITORY/police-archival/.venv/bin/python
task=${1:-}
[[ $# -eq 0 ]] || shift

submit() {
    [[ -x $python ]] || die "Python for this is missing. Once: cd police-archival && python3.12 -m venv .venv && .venv/bin/pip install -r requirements/dev.in"
    [[ -f $folder/addresses.json ]] || die "there is no list yet: ./infra wayback list"
    PYTHONPATH="$REPOSITORY/police-archival/src" "$@"
}

case $task in
    migrate|export|backup|restore|snapshot)
        [[ -x $python ]] || die "Python for this is missing. See police-archival/docs/wayback.md"
        PYTHONPATH="$REPOSITORY/police-archival/src" "$python" -m police_archive.wayback.backup "$task" "$folder" "$@" ;;
    list)
        [[ $# -eq 0 ]] || usage_error "$usage"
        # The record first: what the instance has submitted must not be submitted again.
        /bin/bash "$SCRIPTS/pull-findings.sh" police --submissions
        /bin/bash "$SCRIPTS/pull-findings.sh" police --addresses
        say "The instance is not needed for this any more. To stop it: ./infra stop" ;;
    key)
        [[ $# -eq 0 ]] || usage_error "$usage"
        say "Enter both keys of https://archive.org/account/s3.php as accesskey:secret, twice. Nothing is shown. They go to your Keychain"
        /usr/bin/security add-generic-password -U -a archival -s archival-internet-archive-key -w ;;
    count)
        submit "$python" -m police_archive.wayback.submit --on-mac "$folder" "$@" ;;
    run)
        say "Keep this Mac plugged in and its lid open. It does not fall asleep by itself while this runs. Ctrl+C stops it, and the next run goes on"
        trap : INT   # The job ends itself cleanly. Then the fingerprint is still to be published.
        code=0
        [[ ! -x /usr/bin/caffeinate ]] || /usr/bin/caffeinate -i -w $$ &   # Until this script ends.
        publisher=
        if [[ -x $python && -f $folder/addresses.json ]]; then
            PYTHONPATH="$REPOSITORY/police-archival/src" "$python" -m police_archive.wayback.publish daily "$folder" &
            publisher=$!
        fi
        submit "$python" -m police_archive.wayback.submit --on-mac "$folder" --live "$@" || code=$?
        [[ -z $publisher ]] || { kill "$publisher" && wait "$publisher"; } 2>/dev/null || true
        [[ ! -s $folder/submissions.jsonl ]] || submit "$python" -m police_archive.wayback.publish now "$folder" || true
        exit "$code" ;;
    fingerprint)
        [[ $# -eq 0 ]] || usage_error "$usage"
        [[ -x $python ]] || die "Python for this is missing. See police-archival/docs/wayback.md"
        PYTHONPATH="$REPOSITORY/police-archival/src" "$python" -m police_archive.wayback.publish now "$folder" ;;
    show)
        [[ $# -eq 0 ]] || usage_error "$usage"
        trap - EXIT
        rm -rf "$WORK"
        exec python3 "$SCRIPTS/show_wayback.py" "$REPOSITORY/police-archival/data" 8701 ;;
    *) usage_error "$usage" ;;
esac
