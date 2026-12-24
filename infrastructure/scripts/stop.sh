# Ends collection jobs cleanly, then stops the instance. All data is kept.
. "$(dirname "$0")/lib.sh"
[[ $# -eq 0 ]] || usage_error "stop"
load_settings
check_account change
need_stack
state=$(instance_state)
case $state in
    stopped) say "the instance is already stopped"; exit 0 ;;
    stopping) say "the instance is already stopping" ;;
    pending|running)
        if [[ $(ssm_status) == Online ]]; then
            say "ending jobs, for up to $STOP_GRACE_MINUTES minutes"
            run_on_instance "stop jobs" $((STOP_GRACE_MINUTES * 60 + 120)) <<SCRIPT || note "warning: jobs could not be ended cleanly. Stopping anyway; archived files are safe, and the next run continues"
if [ -x /usr/local/sbin/archival ]; then exec /usr/local/sbin/archival stop-jobs --all --grace-seconds $((STOP_GRACE_MINUTES * 60)); fi
SCRIPT
        else
            note "warning: Systems Manager is not connected, so jobs cannot be ended first. Stopping anyway"
        fi
        aws_call ec2 stop-instances --instance-ids "$InstanceId" >/dev/null
        ;;
    *) die "the instance is $state" ;;
esac
aws_call ec2 wait instance-stopped --instance-ids "$InstanceId" >/dev/null
say "stopped. Storage is still charged"
