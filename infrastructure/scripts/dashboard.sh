# Opens the view-only dashboard of the police archive in your browser. The connection needs no open port, like ./infra connect.
. "$(dirname "$0")/lib.sh"
port=8700
if [[ $# -eq 2 && $1 == --port && $2 =~ ^[1-9][0-9]{3,4}$ && $2 -le 65535 ]]; then port=$2; elif [[ $# -ne 0 ]]; then usage_error "dashboard [--port <local port>]"; fi
command -v session-manager-plugin >/dev/null || die "the Session Manager plugin is not installed"
load_settings
check_account read
data=$REPOSITORY/police-archival/data
need_stack
state=$(instance_state)
if [[ $state != running && -s $data/wayback/submissions.jsonl ]]; then   # The job on this Mac goes on without the instance.
    say "The instance is $state, so only the job on this Mac shows. Open this in your browser:  http://localhost:$port/status"
    say "Ctrl+C ends the page, but not the job"
    trap - EXIT
    rm -rf "$WORK"
    exec python3 -I "$SCRIPTS/dashboard_local.py" "$data" "$port" off "$state"
fi
need_online
echo 'systemctl is-active --quiet archival-dashboard.socket || exit 1' >"$WORK/check"
if [[ -s $data/wayback/submissions.jsonl ]]; then
    # Only the size and digest go into Systems Manager history, never the submission record.
    cat >>"$WORK/check" <<'CHECK'
python3 -I - <<'PY'
import hashlib, os, stat
try:
    fd = os.open("/srv/archival/police/wayback/submissions.jsonl", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as record:
        info = os.fstat(fd)
        if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= 64 * 1024 * 1024:
            print(info.st_size, hashlib.sha256(record.read(info.st_size)).hexdigest())
except FileNotFoundError:
    print(0, hashlib.sha256(b"").hexdigest())
except OSError:
    pass
PY
CHECK
fi
code=0
fingerprint=$(run_on_instance "look for the dashboard" 60 <"$WORK/check" 2>"$WORK/dashboard.error") || code=$?
[[ $code != 20 ]] || die "the dashboard is not installed on the instance yet. Run ./infra bootstrap"
[[ $code == 0 ]] || { cat "$WORK/dashboard.error" >&2; exit "$code"; }   # AWS failed, which says nothing about the dashboard
say "Open this in your browser:  http://localhost:$port    What is running:  http://localhost:$port/status"
say "Keep this window open. Ctrl+C ends the connection, but nothing on the instance. After 20 quiet minutes AWS ends it too"
trap - EXIT
rm -rf "$WORK"
session=(aws --profile "$PROFILE" --region "$REGION" ssm start-session --target "$InstanceId" --document-name AWS-StartPortForwardingSession --parameters)
if [[ -s $data/wayback/submissions.jsonl ]]; then
    exec python3 -I "$SCRIPTS/dashboard_local.py" "$data" "$port" "$fingerprint" "${session[@]}"
fi
exec "${session[@]}" "portNumber=8700,localPortNumber=$port"
