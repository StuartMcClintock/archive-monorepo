# Deletes the stack, but never the archive volume. Deleting that is a separate command.
. "$(dirname "$0")/lib.sh"
[[ $# -eq 0 ]] || usage_error "destroy"
load_settings
check_account change
load_stack
[[ $STACK_STATE != absent ]] || die "there is no stack named $STACK_NAME"
[[ $STACK_STATE != busy ]] || die "CloudFormation is still working on this stack ($STACK_STATUS)"

aws_call cloudformation get-template --stack-name "$STACK_NAME" --template-stage Original >"$WORK/template.json"
[[ $STACK_STATE == empty ]] || core keeps-data <"$WORK/template.json"
aws_call cloudformation list-stack-resources --stack-name "$STACK_NAME" >"$WORK/resources.json"
say "The stack $STACK_NAME ($STACK_STATUS) contains:"
python3 -I - "$WORK/resources.json" <<'PYTHON' | clean
import json, sys
for item in json.load(open(sys.argv[1])).get("StackResourceSummaries", []):
    if item["ResourceStatus"] != "DELETE_COMPLETE":
        fate = "KEEP  " if item["LogicalResourceId"] == "DataVolume" else "DELETE"
        print(f"  {fate}  {item['LogicalResourceId']:<22} {item['ResourceType']:<40} {item.get('PhysicalResourceId', '')}")
PYTHON
InstanceId= DataVolumeId=
if core outputs <"$WORK/stack.json" >/dev/null 2>&1; then   # a stack that failed early has none
    load_outputs
    say ""
    say "KEPT: the archive volume $DataVolumeId. It is charged until you delete it yourself."
fi
say ""
say "LOST with the system disk: provider keys and CLI sign-ins stored on the instance, the attestation, images, malware definitions, and"
say "files that police-archival was still processing. Anything not in the archive volume is gone."
confirm "destroy $STACK_NAME"

if [[ -n $InstanceId ]]; then
    state=$(instance_state)
    if [[ $state == running ]]; then
        # Ends jobs and unmounts the archive volume cleanly before it is detached.
        /bin/bash "$SCRIPTS/stop.sh" || die "the instance could not be stopped. Nothing was deleted"
    fi
fi
aws_call cloudformation update-termination-protection --no-enable-termination-protection --stack-name "$STACK_NAME" >/dev/null
aws_call cloudformation delete-stack --stack-name "$STACK_NAME" >/dev/null
say "deleting. This takes a few minutes"
stack_id=$(core get Stacks.0.StackId <"$WORK/stack.json")
if ! aws_call cloudformation wait stack-delete-complete --stack-name "$stack_id" >/dev/null; then
    show_stack_failures "$stack_id" >&2
    die "the stack was not deleted completely. See ./infra status"
fi
say "the stack is deleted"
if [[ -n $DataVolumeId ]]; then
    answer=$(aws_call ec2 describe-volumes --volume-ids "$DataVolumeId")
    size=$(core get Volumes.0.Size <<<"$answer")
    say "The archive volume $DataVolumeId is kept: $size GiB, $(core get Volumes.0.State <<<"$answer"), about \$$(python3 -I -c 'import sys; print(f"{float(sys.argv[1]) * float(sys.argv[2]):.2f}")' "$size" "$PRICE_GP3_GIB_MONTH") per month."
    say "To use it with a new instance, put this in infrastructure/config/local.env, then provision:"
    say "    EXISTING_DATA_VOLUME_ID=$DataVolumeId"
fi
