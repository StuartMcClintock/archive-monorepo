# Credits, chargeable resources and, on request, the bill so far.
. "$(dirname "$0")/lib.sh"
[[ $# -eq 0 || ( $# -eq 1 && $1 == --billed ) ]] || usage_error "costs [--billed]"
load_settings
check_account read
say ""
say "PROMOTIONAL CREDITS"
if aws_raw freetier get-account-plan-state >"$WORK/plan" 2>"$WORK/plan.error"; then
    say "  plan $(core get accountPlanType --default unknown <"$WORK/plan") ($(core get accountPlanStatus --default unknown <"$WORK/plan")), $(core get accountPlanRemainingCredits.amount --default unknown <"$WORK/plan") USD left, plan ends $(core get accountPlanExpirationDate --default unknown <"$WORK/plan")"
else
    say "  not available: $(clean <"$WORK/plan.error" | tr '\n' ' ')"
    say "  Look at Billing and Cost Management > Credits in the AWS console"
fi

say ""
say "RESOURCES THAT CAN BE CHARGED, in $REGION (tagged by this project)"
tag=Name=tag:ManagedBy,Values=archive-monorepo-infrastructure
aws_call ec2 describe-instances --filters "$tag" >"$WORK/instances"
aws_call ec2 describe-volumes --filters "$tag" >"$WORK/volumes"
aws_call ec2 describe-snapshots --owner-ids self >"$WORK/snapshots"
aws_call ec2 describe-addresses >"$WORK/addresses"
python3 -I - "$WORK" "$PRICE_GP3_GIB_MONTH" <<'PYTHON' | clean
import json, sys
folder, price = sys.argv[1], float(sys.argv[2])
load = lambda name: json.load(open(f"{folder}/{name}"))
for reservation in load("instances").get("Reservations", []):
    for item in reservation["Instances"]:
        if item["State"]["Name"] != "terminated":
            print(f"  instance {item['InstanceId']}: {item['InstanceType']}, {item['State']['Name']}")
total = 0
for item in load("volumes").get("Volumes", []):
    total += item["Size"]
    print(f"  volume {item['VolumeId']}: {item['Size']} GiB, {item['State']}, about ${item['Size'] * price:.2f} per month")
print(f"  all volumes together: {total} GiB, about ${total * price:.2f} per month, running or not")
for item in load("snapshots").get("Snapshots", []):
    print(f"  snapshot {item['SnapshotId']} (whole account): {item['VolumeSize']} GiB. This project creates none")
for item in load("addresses").get("Addresses", []):
    print(f"  Elastic IP {item.get('PublicIp')} (whole account). This project creates none")
PYTHON
say ""
say "ESTIMATE"
core estimate "$DEFAULTS" "$LOCAL"

if [[ $# -eq 0 ]]; then
    say ""
    say "For the actual charges: ./infra costs --billed"
    exit 0
fi
say ""
say "The Cost Explorer API charges about \$0.01 for each request. This makes one."
confirm "one request"
start=$(date -u +%Y-%m-01)
end=$(python3 -I -c 'import datetime; print(datetime.datetime.now(datetime.timezone.utc).date() + datetime.timedelta(days=1))')
aws_call ce get-cost-and-usage --time-period "Start=$start,End=$end" --granularity MONTHLY --metrics UnblendedCost \
    --group-by Type=DIMENSION,Key=RECORD_TYPE Type=DIMENSION,Key=SERVICE >"$WORK/bill"
say "WHOLE ACCOUNT, since $start. This is often a day behind, and longer for a new account. Bills from model providers are not part of it."
core bill <"$WORK/bill"
