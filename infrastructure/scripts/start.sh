# Starts the stopped instance. Starts no application.
. "$(dirname "$0")/lib.sh"
[[ $# -eq 0 ]] || usage_error "start"
load_settings
check_account change
need_stack
state=$(instance_state)
case $state in
    running|pending) say "the instance is already $state" ;;
    stopped)
        aws_call ec2 start-instances --instance-ids "$InstanceId" >/dev/null
        say "starting $InstanceId. Charges for the instance and its address begin now"
        ;;
    stopping) die "the instance is still stopping. Try again in a minute" ;;
    *) die "the instance is $state and cannot be started" ;;
esac
aws_call ec2 wait instance-running --instance-ids "$InstanceId" >/dev/null
wait_for_ssm 60 || die "running, but not connected to Systems Manager. The automatic stop cannot be confirmed. If this does not change: ./infra stop"
code=0
run_on_instance "runtime" 60 <<'SCRIPT' || code=$?
if [ -x /usr/local/sbin/archival ]; then exec /usr/local/sbin/archival runtime; fi
systemctl is-active --quiet archival-autostop.timer || { echo "the automatic stop is NOT active: ./infra stop" >&2; exit 1; }
echo "the automatic stop is active, but the setup is not completed: ./infra bootstrap"
SCRIPT
if [[ $code != 0 ]]; then
    note "The instance is running and is being charged, but its automatic stop was not confirmed. Check with ./infra runtime, or end it with ./infra stop"
    exit "$code"
fi
