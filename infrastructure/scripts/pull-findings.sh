# Use a single Session Manager stream. Run Command's output is too short for even one large result.
. "$(dirname "$0")/lib.sh"
[[ $# -eq 1 && $1 == police ]] || usage_error "pull-findings police"
command -v session-manager-plugin >/dev/null || die "the Session Manager plugin is not installed"
load_settings
check_account read
need_online

say "Downloading police finder results through Session Manager"
parameters=$(python3 -I "$SCRIPTS/pull_findings.py" parameters)
aws --profile "$PROFILE" --region "$REGION" ssm start-session --target "$InstanceId" \
    --document-name AWS-StartInteractiveCommand --parameters "$parameters" >"$WORK/results" || die "the finder download failed"
python3 -I "$SCRIPTS/pull_findings.py" verify "$REPOSITORY/police-archival/data/finder/results" <"$WORK/results"
