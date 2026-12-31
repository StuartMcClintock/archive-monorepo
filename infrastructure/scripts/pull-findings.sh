# Use a single Session Manager stream. Run Command's output is too short for even one large result.
. "$(dirname "$0")/lib.sh"
[[ ${1:-} == police ]] || usage_error "pull-findings police [--checks|--maps|--submissions]"
shift
folder=finder/results
if [[ $# -eq 1 && $1 == --checks ]]; then
    folder=verifications
elif [[ $# -eq 1 && $1 == --maps ]]; then
    folder=maps
elif [[ $# -eq 1 && ( $1 == --submissions || $1 == --addresses ) ]]; then
    folder=wayback
elif [[ $# -ne 0 ]]; then
    usage_error "pull-findings police [--checks|--maps|--submissions]"
fi
command -v session-manager-plugin >/dev/null || die "the Session Manager plugin is not installed"
load_settings
check_account read
need_online

say "Downloading police $folder through Session Manager"
parameters=$(python3 -I "$SCRIPTS/pull_findings.py" parameters "$@")
aws --profile "$PROFILE" --region "$REGION" ssm start-session --target "$InstanceId" \
    --document-name AWS-StartInteractiveCommand --parameters "$parameters" >"$WORK/results" || die "the finder download failed"
python3 -I "$SCRIPTS/pull_findings.py" verify "$REPOSITORY/police-archival/data/$folder" "$@" <"$WORK/results"
