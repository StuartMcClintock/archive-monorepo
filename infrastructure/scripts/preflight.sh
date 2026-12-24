# Read-only checks before provisioning.
. "$(dirname "$0")/lib.sh"
[[ $# -eq 0 ]] || usage_error "preflight"
load_settings

failures=0
pass() { say "PASS  $*"; }
warn() { say "WARN  $*"; }
fail() { say "FAIL  $*"; failures=$((failures + 1)); }
# Run one read-only request. On failure, report it with the given function and go on.
ask() {   # <warn|fail> <what> <file> <aws arguments>
    local how=$1 what=$2 file=$3
    shift 3
    if aws_raw "$@" >"$file" 2>"$WORK/ask.error"; then return 0; fi
    "$how" "$what: $(clean <"$WORK/ask.error" | tr '\n' ' ')"
    return 1
}

say "Settings: profile $PROFILE, region $REGION, stack $STACK_NAME, $INSTANCE_TYPE"
command -v aws >/dev/null || die "AWS CLI is not installed"
version=$(aws --version 2>&1)
[[ $version == aws-cli/2.* ]] && pass "AWS CLI: ${version%% *}" || fail "AWS CLI version 2 is needed, not: $version"
if command -v session-manager-plugin >/dev/null; then
    pass "Session Manager plugin $(session-manager-plugin --version 2>/dev/null | clean)"
else
    fail "the Session Manager plugin is not installed, so ./infra connect cannot work"
fi
for tool in git tar gzip python3; do command -v "$tool" >/dev/null && pass "$tool" || fail "$tool is not installed"; done

check_account read   # ends here if the sign-in has expired or the account is wrong
identity=$(aws_call sts get-caller-identity)
[[ $(core get Arn <<<"$identity") != *:root ]] || warn "you are signed in as the root user. A user or role with fewer permissions is safer"
[[ -n $ACCOUNT_ID ]] && pass "expected account" || fail "ACCOUNT_ID is not set in infrastructure/config/local.env, which provisioning requires"

ask fail "region $REGION" "$WORK/zones" ec2 describe-availability-zones && pass "region $REGION answers"
if ask fail "instance type" "$WORK/types" ec2 describe-instance-types --instance-types "$INSTANCE_TYPE"; then
    pass "$INSTANCE_TYPE: $(core get InstanceTypes.0.VCpuInfo.DefaultVCpus <"$WORK/types") vCPUs, $(core get InstanceTypes.0.MemoryInfo.SizeInMiB <"$WORK/types") MiB"
    [[ $(core get InstanceTypes.0.FreeTierEligible --default False <"$WORK/types") == True ]] && pass "$INSTANCE_TYPE is listed as Free Tier eligible (it still uses credits)" ||
        warn "$INSTANCE_TYPE is not listed as Free Tier eligible. A free plan may refuse it"
fi
ask fail "zones for $INSTANCE_TYPE" "$WORK/offers" ec2 describe-instance-type-offerings --location-type availability-zone --filters "Name=instance-type,Values=$INSTANCE_TYPE" &&
    if zone=$(core get InstanceTypeOfferings.0.Location <"$WORK/offers" 2>/dev/null); then pass "$INSTANCE_TYPE is offered in $zone"; else fail "$INSTANCE_TYPE is not offered in $REGION"; fi
if ask fail "Ubuntu image" "$WORK/parameter" ssm get-parameters --names "$IMAGE_PARAMETER"; then
    image=$(core get Parameters.0.Value --default none <"$WORK/parameter")
    if ask fail "Ubuntu image $image" "$WORK/image" ec2 describe-images --image-ids "$image"; then
        if name=$(core check-image "$DEFAULTS" "$LOCAL" <"$WORK/image"); then pass "image $image: ${name#* }"; else fail "image $image"; fi
    fi
fi
ask warn "vCPU quota" "$WORK/quota" service-quotas get-service-quota --service-code ec2 --quota-code L-1216C47A &&
    pass "quota for running standard instances: $(core get Quota.Value <"$WORK/quota") vCPUs"
ask warn "account plan" "$WORK/plan" freetier get-account-plan-state &&
    pass "account plan $(core get accountPlanType --default unknown <"$WORK/plan"), $(core get accountPlanRemainingCredits.amount --default unknown <"$WORK/plan") USD of credits left, plan ends $(core get accountPlanExpirationDate --default unknown <"$WORK/plan")"
ask fail "Systems Manager" "$WORK/ssm" ssm describe-instance-information && pass "Systems Manager answers"
if ask fail "CloudFormation" "$WORK/stacks" cloudformation list-stacks; then
    pass "CloudFormation answers"
    load_stack
    say "INFO  stack $STACK_NAME: $STACK_STATUS"
fi
if ask warn "existing resources" "$WORK/volumes" ec2 describe-volumes --filters "Name=tag:ManagedBy,Values=archive-monorepo-infrastructure" Name=status,Values=available; then
    kept=$(core get Volumes.0.VolumeId --default none <"$WORK/volumes")
    [[ $kept == none ]] || warn "an archive volume without an instance exists: $kept. To use it again, set EXISTING_DATA_VOLUME_ID"
fi
[[ $NETWORK_MODE == dedicated ]] || warn "NETWORK_MODE=existing: check yourself that $EXISTING_SUBNET_ID has a route to an internet gateway"

say ""
say "NOT CHECKED  Whether you may create resources. Reading is no proof of that. Creating the IAM role and passing it to EC2 are the"
say "             likeliest to be restricted. If one is refused, CloudFormation names it, and removes what it had created."
[[ $failures -eq 0 ]] || die "$failures checks failed"
