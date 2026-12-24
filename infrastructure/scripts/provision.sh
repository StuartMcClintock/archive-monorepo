# Creates the stack and prepares the instance. Creates nothing if the stack exists: then it only continues an unfinished setup.
. "$(dirname "$0")/lib.sh"
. "$SCRIPTS/changes.sh"
update=no new_volume=no
for argument in "$@"; do
    case $argument in
        --update) update=yes ;;
        --new-data-volume) new_volume=yes ;;
        *) usage_error "provision [--update] [--new-data-volume]" ;;
    esac
done
load_settings
check_account change
load_stack

execute() {   # <create|update>
    local done_word=$1
    aws_call cloudformation execute-change-set --stack-name "$STACK_NAME" --change-set-name "$CHANGE_SET" >/dev/null
    say "working. This takes a few minutes. If you interrupt it here, AWS goes on; look at ./infra status"
    if ! aws_call cloudformation wait "stack-$done_word-complete" --stack-name "$STACK_NAME" >/dev/null; then
        note "The stack was not ${done_word}d. Reasons that CloudFormation gives:"
        show_stack_failures "$STACK_NAME" >&2
        die "see infrastructure/docs/troubleshooting.md. A failed new stack is rolled back; ./infra destroy removes what is left of it"
    fi
}

refuse_duplicates() {
    local answer other
    answer=$(aws_call ec2 describe-instances --filters "Name=tag:ManagedBy,Values=archive-monorepo-infrastructure" Name=instance-state-name,Values=pending,running,stopping,stopped)
    other=$(core get Reservations.0.Instances.0.InstanceId --default "" <<<"$answer")
    [[ -z $other ]] || die "$other already belongs to this project, in another stack. Check STACK_NAME. Nothing was created"
    [[ -z $EXISTING_DATA_VOLUME_ID ]] || return 0
    answer=$(aws_call ec2 describe-volumes --filters "Name=tag:ManagedBy,Values=archive-monorepo-infrastructure" Name=tag:Purpose,Values=archive-data)
    other=$(core get Volumes.0.VolumeId --default "" <<<"$answer")
    [[ -z $other || $new_volume == yes ]] ||
        die "the archive volume $other exists. Set EXISTING_DATA_VOLUME_ID to use it, or add --new-data-volume to create and pay for another. Nothing was created"
}

case $STACK_STATE in
    absent|empty)
        [[ $update == no ]] || die "there is no stack to update"
        refuse_duplicates
        show_plan
        say ""
        say "First, CloudFormation calculates the changes. That creates a change set, but no resource and no charge."
        confirm "create change set"
        make_change_set CREATE
        say ""
        say "From here on, charges begin. Credits may cover them."
        confirm_change_set
        execute create
        # Protects against deleting the stack by mistake, for example in the console. ./infra destroy turns it off again.
        aws_call cloudformation update-termination-protection --enable-termination-protection --stack-name "$STACK_NAME" >/dev/null ||
            note "warning: termination protection could not be turned on"
        ;;
    ready)
        if [[ $update == yes ]]; then
            say "Only INSTANCE_TYPE and DATA_VOLUME_GIB are applied. A new instance type stops and starts the instance. A volume can only grow."
            core estimate "$DEFAULTS" "$LOCAL"
            confirm "create change set"
            make_change_set UPDATE
            confirm_change_set
            execute update
        else
            say "The stack $STACK_NAME exists ($STACK_STATUS). Nothing is created again. Continuing with the setup of its instance."
        fi
        ;;
    busy) die "CloudFormation is still working on this stack ($STACK_STATUS). Try again later" ;;
    *) die "the stack is in the state $STACK_STATUS and cannot be used. Remove it with ./infra destroy, which keeps a data volume, then provision again" ;;
esac

need_stack
state=$(instance_state)
[[ $state == pending || $state == running ]] || die "the instance is $state. Start it with ./infra start, then repeat"
aws_call ec2 wait instance-running --instance-ids "$InstanceId" >/dev/null
say "[1/4] the instance $InstanceId is running"
aws_call ec2 wait instance-status-ok --instance-ids "$InstanceId" >/dev/null
say "[2/4] EC2 status checks passed"
if ! wait_for_ssm 60; then
    # Without Systems Manager, nobody can tell whether the automatic stop works. Do not leave it running.
    aws_call ec2 stop-instances --instance-ids "$InstanceId" >/dev/null
    die "the instance did not connect to Systems Manager, so it was stopped to avoid charges. See infrastructure/docs/troubleshooting.md"
fi
say "[3/4] Systems Manager is connected"
# A separate process, so that an error in any step of it is noticed.
/bin/bash "$SCRIPTS/bootstrap.sh" || die "the setup failed. The instance keeps running until its automatic stop, so that you can look at it: ./infra connect. To repeat: ./infra bootstrap"
say "[4/4] setup completed. No application is deployed yet: ./infra deploy <project>"
