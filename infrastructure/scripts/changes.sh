# Change sets, shared by plan.sh and provision.sh. Needs lib.sh.
CHANGE_SET=archival-$(date -u +%Y%m%d%H%M%S)-$$

show_plan() {
    cat <<TEXT
Stack $STACK_NAME in $REGION, account ${ACCOUNT_ID:-NOT SET}
  * can be charged
  * EC2 instance       $INSTANCE_TYPE, Ubuntu 24.04, no key pair, off after $MAX_RUNTIME_MINUTES minutes
  * public IPv4        assigned while the instance runs. No Elastic IP
  * system volume      $ROOT_VOLUME_GIB GiB gp3, encrypted, deleted with the instance
  * data volume        $(if [[ -n $EXISTING_DATA_VOLUME_ID ]]; then say "existing: $EXISTING_DATA_VOLUME_ID"; else say "$DATA_VOLUME_GIB GiB gp3, encrypted, KEPT when the stack is deleted"; fi)
    network            $(if [[ $NETWORK_MODE == dedicated ]]; then say "new VPC $VPC_CIDR with one public subnet, internet gateway and route table"; else say "existing: $EXISTING_VPC_ID, $EXISTING_SUBNET_ID"; fi)
    security group     nothing in, ports 80 and 443 out
    IAM role, profile  Systems Manager agent only
    Not created: NAT gateway, load balancer, VPC endpoint, Elastic IP, S3 bucket, database, CloudWatch logs or alarms, snapshots

$(core estimate "$DEFAULTS" "$LOCAL")
TEXT
}

find_zone() {   # sets ZONE. The data volume and the subnet decide it, if they exist already.
    local answer subnet_zone=
    ZONE=$AVAILABILITY_ZONE
    if [[ $NETWORK_MODE == existing ]]; then
        answer=$(aws_call ec2 describe-subnets --subnet-ids "$EXISTING_SUBNET_ID")
        [[ $(core get Subnets.0.VpcId <<<"$answer") == "$EXISTING_VPC_ID" ]] || die "$EXISTING_SUBNET_ID is not in $EXISTING_VPC_ID"
        subnet_zone=$(core get Subnets.0.AvailabilityZone <<<"$answer")
        [[ -z $ZONE || $ZONE == "$subnet_zone" ]] || die "AVAILABILITY_ZONE is $ZONE, but the subnet is in $subnet_zone"
        ZONE=$subnet_zone
    fi
    if [[ -n $EXISTING_DATA_VOLUME_ID ]]; then
        answer=$(aws_call ec2 describe-volumes --volume-ids "$EXISTING_DATA_VOLUME_ID")
        answer=$(core check-volume <<<"$answer")
        [[ -z $ZONE || $ZONE == "$answer" ]] || die "$EXISTING_DATA_VOLUME_ID is in $answer, but the instance would be in $ZONE"
        ZONE=$answer
    fi
    if [[ -z $ZONE ]]; then
        answer=$(aws_call ec2 describe-instance-type-offerings --location-type availability-zone --filters "Name=instance-type,Values=$INSTANCE_TYPE")
        ZONE=$(core get InstanceTypeOfferings.0.Location --default "" <<<"$answer")
        [[ -n $ZONE ]] || die "$INSTANCE_TYPE is not offered in $REGION"
    fi
}

make_change_set() {   # <CREATE|UPDATE>. Shows the changes, and ends the script if they must not be executed.
    local answer image=- device=- checked status attempt
    ZONE=-
    if [[ $1 == CREATE ]]; then
        find_zone
        answer=$(aws_call ssm get-parameters --names "$IMAGE_PARAMETER")
        image=$(core get Parameters.0.Value <<<"$answer")
        [[ $image =~ ^ami-[0-9a-f]+$ ]] || die "AWS returned no image for $IMAGE_PARAMETER"
        answer=$(aws_call ec2 describe-images --image-ids "$image")
        checked=$(core check-image "$DEFAULTS" "$LOCAL" <<<"$answer")
        device=${checked%% *}
        say "image $image (${checked#* }), zone $ZONE"
    fi
    core change-set "$DEFAULTS" "$LOCAL" "$CHANGE_SET" "$1" "$TEMPLATE" "$image" "$device" "$ZONE" >"$WORK/request.json"
    aws_call cloudformation create-change-set --cli-input-json "file://$WORK/request.json" >/dev/null
    for ((attempt = 0; attempt < 60; attempt++)); do
        aws_call cloudformation describe-change-set --stack-name "$STACK_NAME" --change-set-name "$CHANGE_SET" >"$WORK/changes.json"
        status=$(core get Status <"$WORK/changes.json")
        case $status in CREATE_PENDING|CREATE_IN_PROGRESS) sleep "$POLL" ;; *) break ;; esac
    done
    if [[ $status != CREATE_COMPLETE ]]; then
        note "CloudFormation could not calculate the changes: $(core get StatusReason --default "$status" <"$WORK/changes.json" | clean)"
        discard_change_set
        exit 1
    fi
    say "CloudFormation would do this:"
    if ! core review "$1" <"$WORK/changes.json"; then
        discard_change_set
        exit 1
    fi
}

confirm_change_set() {   # Leaves nothing behind if the answer is no.
    if ! typed "$STACK_NAME"; then
        discard_change_set
        die "not confirmed. The change set was deleted, and no resource was changed"
    fi
}

discard_change_set() {
    aws_call cloudformation delete-change-set --stack-name "$STACK_NAME" --change-set-name "$CHANGE_SET" >/dev/null || true
    load_stack
    # The empty entry that a first change set leaves. It has no resources.
    [[ $STACK_STATE != empty ]] || aws_call cloudformation delete-stack --stack-name "$STACK_NAME" >/dev/null
}
