# Read-only overview. The states are listed separately, because one does not imply the next.
. "$(dirname "$0")/lib.sh"
[[ $# -eq 0 ]] || usage_error "status"
load_settings
check_account read
load_stack
say "stack $STACK_NAME: $STACK_STATUS"
if [[ $STACK_STATE != ready ]]; then
    [[ $STACK_STATE != broken ]] || { show_stack_failures "$STACK_NAME"; exit 1; }
    exit 0
fi
load_outputs
state=$(instance_state)
instance=Reservations.0.Instances.0
say "instance $InstanceId: $state, $(core get $instance.InstanceType <"$WORK/instance.json"), launched or last started $(core get $instance.LaunchTime <"$WORK/instance.json")"
answer=$(aws_call ec2 describe-volumes --volume-ids "$DataVolumeId")
say "archive volume $DataVolumeId: $(core get Volumes.0.State <<<"$answer"), $(core get Volumes.0.Size <<<"$answer") GiB, encrypted: $(core get Volumes.0.Encrypted <<<"$answer")"
if [[ $state != running ]]; then
    say "The instance is not running. Storage is still charged."
    exit 0
fi
answer=$(aws_call ec2 describe-instance-status --instance-ids "$InstanceId")
say "EC2 status checks: instance $(core get InstanceStatuses.0.InstanceStatus.Status --default unknown <<<"$answer"), system $(core get InstanceStatuses.0.SystemStatus.Status --default unknown <<<"$answer")"
connected=$(ssm_status)
say "Systems Manager: $connected"
[[ $connected == Online ]] || die "nothing more can be seen without Systems Manager. The automatic stop cannot be confirmed; use ./infra stop if in doubt"
say ""
run_on_instance "status" 120 <<'SCRIPT'
if [ -x /usr/local/sbin/archival ]; then exec /usr/local/sbin/archival status; fi
echo "bootstrap: not completed. Repeat it with ./infra bootstrap"
cat /var/lib/archival/state/bootstrap.json 2>/dev/null
systemctl is-active --quiet archival-autostop.timer && echo "automatic stop: active" || echo "automatic stop: NOT ACTIVE. Run ./infra stop"
SCRIPT
