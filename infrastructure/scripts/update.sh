# Everything between a commit and the point where you can authorize a collection. Safe to repeat after an error.
. "$(dirname "$0")/lib.sh"
usage_text="update <curriculum|police> [--profile <name>] [--ref <commit>] [--end-jobs]"
[[ $# -ge 1 && ( $1 == curriculum || $1 == police ) ]] || usage_error "$usage_text"
project=$1 ref= end_jobs=no profile=()
shift
while [[ $# -gt 0 ]]; do
    case $1 in
        --ref) [[ $# -ge 2 ]] || usage_error "$usage_text"; ref=$2; shift 2 ;;
        --profile) [[ $# -ge 2 && $2 =~ ^[a-z-]+$ ]] || usage_error "$usage_text"; profile=(--profile "$2"); shift 2 ;;
        --end-jobs) end_jobs=yes; shift ;;
        *) usage_error "$usage_text" ;;
    esac
done
load_settings
ref=${ref:-$DEPLOY_REF}
check_release "$ref"
check_account change
need_online

run_on_instance "look at what is installed" 60 >"$WORK/installed" <<'SCRIPT'
cat /opt/archival/host/COMMIT 2>/dev/null || echo none
grep -q succeeded /var/lib/archival/state/bootstrap.json 2>/dev/null && echo complete || echo incomplete
/usr/local/sbin/archival jobs
SCRIPT
{ read -r installed && read -r bootstrap && jobs=$(cat); } <"$WORK/installed" || die "the instance gave no usable answer. Try ./infra bootstrap"
if [[ $jobs != "no collection job is running" && $end_jobs == no ]]; then
    die "a collection may be running, and an update would end it. Nothing was changed. Wait, or add --end-jobs:
$jobs"
fi

say "1/6  stopping $project"
archival 1800 down "$project"
if [[ $bootstrap == complete && $installed =~ ^[0-9a-f]{40}$ ]] \
    && git -C "$REPOSITORY" diff --quiet "$installed" "$RELEASE" -- infrastructure/host 2>/dev/null; then
    say "2/6  the host tools are current"
else
    say "2/6  updating the host tools"
    DEPLOY_REF=$RELEASE
    bootstrap_instance
fi
say "3/6  sending and building ${RELEASE:0:12}"
install_release "$project"
build_release "$project"
say "4/6  running the synthetic tests"
archival 1800 test "$project"
say "5/6  starting the services"
archival 2400 up "$project" ${profile[@]+"${profile[@]}"}
say "6/6  checking the isolation"
archival 1800 verify "$project"
say "$project ${RELEASE:0:12} is ready. No collection was started. What is left for you in ./infra connect: \"authorize\" this version, then \"collect\""
