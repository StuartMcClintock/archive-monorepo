# PERMANENTLY deletes a kept archive volume. Nothing else in this repository deletes archive data.
. "$(dirname "$0")/lib.sh"
[[ $# -eq 1 && $1 =~ ^vol-[0-9a-f]{8,17}$ ]] || usage_error "delete-archive-volume <volume id>. The ID must be typed; it is never looked up for you"
volume=$1
load_settings
check_account change
load_stack
if [[ $STACK_STATE == ready ]]; then
    load_outputs
    [[ $DataVolumeId != "$volume" ]] || die "$volume belongs to the stack $STACK_NAME. Run ./infra destroy first. Nothing was deleted"
fi
aws_call ec2 describe-volumes --volume-ids "$volume" >"$WORK/volume.json"
core check-volume <"$WORK/volume.json" >/dev/null   # tagged by this project, and not attached to anything
say "THIS CANNOT BE UNDONE. $volume, $(core get Volumes.0.Size <"$WORK/volume.json") GiB, created $(core get Volumes.0.CreateTime <"$WORK/volume.json"), holds every document that was archived on it."
say "This repository has made no backup or snapshot of it."
confirm "permanently delete $volume"
confirm "I have a copy or do not need the archive"
aws_call ec2 delete-volume --volume-id "$volume" >/dev/null
say "$volume is being deleted"
