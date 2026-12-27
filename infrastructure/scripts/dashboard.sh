# Opens the view-only dashboard of the police archive in your browser. The connection needs no open port, like ./infra connect.
. "$(dirname "$0")/lib.sh"
port=8700
if [[ $# -eq 2 && $1 == --port && $2 =~ ^[1-9][0-9]{3,4}$ ]]; then port=$2; elif [[ $# -ne 0 ]]; then usage_error "dashboard [--port <local port>]"; fi
command -v session-manager-plugin >/dev/null || die "the Session Manager plugin is not installed"
load_settings
check_account read
need_online
code=0
run_on_instance "look for the dashboard" 60 >/dev/null 2>"$WORK/dashboard.error" <<<"systemctl is-active archival-dashboard.socket" || code=$?
[[ $code != 20 ]] || die "the dashboard is not installed on the instance yet. Run ./infra bootstrap"
[[ $code == 0 ]] || { cat "$WORK/dashboard.error" >&2; exit "$code"; }   # AWS failed, which says nothing about the dashboard
say "Open this in your browser:  http://localhost:$port"
say "Keep this window open. Ctrl+C ends the connection, but nothing on the instance. After 20 quiet minutes AWS ends it too"
trap - EXIT
rm -rf "$WORK"
exec aws --profile "$PROFILE" --region "$REGION" ssm start-session --target "$InstanceId" --document-name AWS-StartPortForwardingSession \
    --parameters "portNumber=8700,localPortNumber=$port"
