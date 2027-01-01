# Shared by the scripts in this folder, which are run through ./infra. Works with the Bash 3.2 that comes with macOS.
# Exit codes: 1 error, 2 usage, 10 sign-in expired or too old, 11 permission missing, 12 other AWS error, 20 command failed on the instance.
set -euo pipefail
umask 077

SCRIPTS=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
INFRASTRUCTURE=$(dirname "$SCRIPTS")
REPOSITORY=$(dirname "$INFRASTRUCTURE")
TEMPLATE=$INFRASTRUCTURE/cloudformation/main.yaml
DEFAULTS=$INFRASTRUCTURE/config/defaults.env
LOCAL=${INFRA_LOCAL_CONFIG:-$INFRASTRUCTURE/config/local.env}
POLL=${INFRA_POLL_SECONDS:-5}
# Only the profile from the settings may decide which account is used.
unset AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN AWS_PROFILE AWS_DEFAULT_PROFILE AWS_REGION AWS_DEFAULT_REGION

WORK=$(mktemp -d "${TMPDIR:-/tmp}/archival-infra.XXXXXX")
trap 'rm -rf "$WORK" || true' EXIT   # A failed cleanup must not replace the exit code.

say() { printf '%s\n' "$*"; }
note() { printf '%s\n' "$*" >&2; }
die() { note "error: $*"; exit 1; }
usage_error() { note "usage: ./infra $*"; exit 2; }
core() { python3 -I "$SCRIPTS/infra_core.py" "$@"; }
# Text from the instance can quote websites. Control characters could take over this terminal.
clean() { LC_ALL=C tr -d '\000-\010\013-\037\177'; }

load_settings() {
    local text key value
    text=$(core settings "$DEFAULTS" "$LOCAL")
    while IFS='=' read -r key value; do
        printf -v "$key" '%s' "$value"   # core checked the name and the value
    done <<<"$text"
}

# ---------------------------------------------------------------- AWS
explain_failure() {   # <file with the error> <what was tried>
    clean <"$1" | sed '/^[[:space:]]*$/d' >&2
    if grep -qiE 'expired|unable to locate credentials|refresh failed|no credentials|InvalidClientTokenId|UnrecognizedClient|reauthenticate|aws login' "$1"; then
        note "The AWS sign-in is missing or has expired. Nothing more was done. Sign in, then repeat the command:"
        note "    aws login --profile $PROFILE"
        return 10
    elif grep -qiE 'AccessDenied|UnauthorizedOperation|not authorized|explicit deny|OptInRequired' "$1"; then
        note "The account or your user does not permit \"$2\". See \"Permissions\" in infrastructure/docs/deployment.md. There is no workaround in these scripts."
        return 11
    fi
    note "AWS CLI failed: $2"
    return 12
}

aws_raw() { aws --profile "$PROFILE" --region "$REGION" --output json --no-cli-pager --no-cli-auto-prompt "$@" </dev/null; }

aws_call() {   # prints the JSON answer
    local errors=$WORK/error.$RANDOM
    if aws_raw "$@" 2>"$errors"; then return 0; fi
    explain_failure "$errors" "aws $1 $2"
}

check_account() {   # <change|read>
    local identity actual arn
    identity=$(aws_call sts get-caller-identity)
    actual=$(core get Account <<<"$identity")
    arn=$(core get Arn <<<"$identity")
    if [[ -z $ACCOUNT_ID ]]; then
        [[ $1 == read ]] || die "set ACCOUNT_ID in infrastructure/config/local.env first. You are signed in to account $actual; check that it is the right one"
        note "note: ACCOUNT_ID is not set, so the account cannot be checked. You are signed in to $actual"
    elif [[ $actual != "$ACCOUNT_ID" ]]; then
        die "you are signed in to account $actual, but ACCOUNT_ID is $ACCOUNT_ID. Nothing was done"
    fi
    say "account $actual, region $REGION, as ${arn##*:}"
}

typed() {   # <phrase>. There is deliberately no option to skip this.
    local answer=
    printf 'Type "%s" to continue: ' "$1"
    IFS= read -r answer || true
    [[ $answer == "$1" ]]
}

confirm() { typed "$1" || die "not confirmed. Nothing was changed"; }

# ---------------------------------------------------------------- the stack
load_stack() {   # sets STACK_STATUS and STACK_STATE
    local errors=$WORK/stack.error code=0
    if aws_raw cloudformation describe-stacks --stack-name "$STACK_NAME" >"$WORK/stack.json" 2>"$errors"; then
        STACK_STATUS=$(core get Stacks.0.StackStatus <"$WORK/stack.json")
    elif grep -q 'does not exist' "$errors"; then
        STACK_STATUS=ABSENT
    else
        explain_failure "$errors" "aws cloudformation describe-stacks" || code=$?
        exit "$code"
    fi
    STACK_STATE=$(core stack-state "$STACK_STATUS")
}

load_outputs() {   # sets InstanceId, DataVolumeId and the other outputs
    local text key value
    text=$(core outputs <"$WORK/stack.json")
    while IFS='=' read -r key value; do printf -v "$key" '%s' "$value"; done <<<"$text"
}

need_stack() {
    load_stack
    case $STACK_STATE in
        ready) load_outputs ;;
        absent|empty) die "there is no stack named $STACK_NAME. Create it with ./infra provision" ;;
        *) die "the stack $STACK_NAME is in the state $STACK_STATUS. See infrastructure/docs/troubleshooting.md" ;;
    esac
}

show_stack_failures() {
    aws_call cloudformation describe-stack-events --stack-name "$1" >"$WORK/events.json" || return 0
    python3 -I - "$WORK/events.json" <<'PYTHON' | clean
import json, sys
for event in reversed(json.load(open(sys.argv[1])).get("StackEvents", [])):
    if event.get("ResourceStatus", "").endswith("FAILED"):
        print(f"  {event['LogicalResourceId']}: {event.get('ResourceStatusReason', 'no reason given')}")
PYTHON
}

# ---------------------------------------------------------------- the instance
instance_state() { aws_call ec2 describe-instances --instance-ids "$InstanceId" >"$WORK/instance.json" && core get Reservations.0.Instances.0.State.Name <"$WORK/instance.json"; }

ssm_status() {   # Online, ConnectionLost, Inactive or absent
    local answer
    answer=$(aws_call ssm describe-instance-information --filters "Key=InstanceIds,Values=$InstanceId") || return
    core get InstanceInformationList.0.PingStatus --default absent <<<"$answer"
}

wait_for_ssm() {   # <attempts>
    local attempt status
    for ((attempt = 0; attempt < $1; attempt++)); do
        status=$(ssm_status) || exit $?
        [[ $status != Online ]] || return 0
        sleep "$POLL"
    done
    return 1
}

need_online() {
    local state status
    need_stack
    state=$(instance_state)
    [[ $state == running ]] || die "the instance is $state. Start it with ./infra start"
    status=$(ssm_status)
    [[ $status == Online ]] || die "the instance is running, but Systems Manager reports it as $status. See infrastructure/docs/troubleshooting.md"
}

# Every step has its own "|| return", because Bash ignores errors inside a function that is called as "function || something".
run_on_instance() {   # <description> <time limit in seconds>, with the script on standard input. Prints its output.
    local answer id
    core command "$InstanceId" "archival: $1" "$2" >"$WORK/command.json" || return
    answer=$(aws_call ssm send-command --cli-input-json "file://$WORK/command.json") || return
    id=$(core get Command.CommandId <<<"$answer") || return
    wait_for_command "$id" "$1" "$2"
}

show_output() {   # <field of the invocation>. Prints nothing, not even an empty line, if the command printed nothing.
    local text
    text=$(core get "$1" <"$WORK/invocation.json" | clean) || return
    [[ -z $text ]] || say "$text"
}

wait_for_command() {   # <command id> <description> <time limit>
    local deadline=$((SECONDS + $3 + 180)) errors=$WORK/invocation.error status details code
    while :; do
        if aws_raw ssm get-command-invocation --command-id "$1" --instance-id "$InstanceId" >"$WORK/invocation.json" 2>"$errors"; then
            status=$(core get Status <"$WORK/invocation.json") || return
        elif grep -q InvocationDoesNotExist "$errors"; then
            status=Pending
        else
            code=0
            explain_failure "$errors" "aws ssm get-command-invocation" || code=$?
            note "The command ($2) may still be running on the instance. ./infra status shows its result later."
            return "$code"
        fi
        case $status in
            Pending|InProgress|Delayed) ;;
            *) break ;;
        esac
        [[ $SECONDS -lt $deadline ]] || die "no result from the instance in time ($2). Look at ./infra status"
        sleep "$POLL"
    done
    show_output StandardOutputContent
    show_output StandardErrorContent >&2
    [[ $status != Success ]] || return 0
    details=$(core get StatusDetails --default "$status" <"$WORK/invocation.json" | clean) || return
    if [[ ${details// /} == AccessDenied ]]; then
        # AWS accepts the request and refuses it afterwards. Seen exactly 12 hours after a sign-in, while all other requests still worked.
        note "error: AWS refused to deliver \"$2\" to the instance (AccessDenied). This command did not run"
        note "The usual cause is a sign-in that is more than 12 hours old, even if other commands still work. Sign out of the AWS console in your"
        note "browser, so that the old session is not used again. Then sign in and repeat the command:"
        note "    aws logout --profile $PROFILE"
        note "    aws login --profile $PROFILE"
        note "If a new sign-in does not help, see \"Permissions\" in infrastructure/docs/deployment.md"
        return 10
    fi
    [[ $details == "$status" ]] || status="$status ($details)"
    note "error: \"$2\" ended with $status on the instance"
    return 20
}

archival() {   # <time limit> <command> [arguments]: run /usr/local/sbin/archival on the instance
    local limit=$1 word line=/usr/local/sbin/archival
    shift
    for word in "$@"; do
        [[ $word =~ ^[A-Za-z0-9._:/=@,-]+$ ]] || die "invalid character in: $word"
        line="$line $word"
    done
    run_on_instance "$1" "$limit" <<<"$line"
}

# ---------------------------------------------------------------- releases
send_parts() {   # <name> <file>. Sends a file in many short commands. The instance checks it with the checksum. Sets SHA256 and PARTS.
    local file result sent=0 code
    [[ $POLL == 0 ]] || local POLL=1
    mkdir -p "$WORK/$1"
    result=$(core artifact "$InstanceId" "$2" "$WORK/$1")
    read -r SHA256 PARTS <<<"$result"
    say "sending $1: ${3:+$3, }SHA-256 $SHA256, $PARTS parts"
    for file in "$WORK/$1"/part-*.json; do
        result=$(aws_call ssm send-command --cli-input-json "file://$file")
        wait_for_command "$(core get Command.CommandId <<<"$result")" "send $1" 60 >/dev/null || { code=$?; [[ ! -t 1 ]] || say ""; return "$code"; }
        sent=$((sent + 1))
        [[ ! -t 1 ]] || printf '\r  %s of %s parts sent' "$sent" "$PARTS"   # One line that counts, only in a terminal.
    done
    [[ ! -t 1 ]] || say ""
}

send_artifact() {   # <curriculum|police|host> <commit or branch>. Sets COMMIT, SHA256 and PARTS.
    local project=$1 files paths
    COMMIT=$(git -C "$REPOSITORY" rev-parse --verify --quiet "$2^{commit}") || die "$2 is not a commit in this repository"
    case $project in
        curriculum) paths=(curriculum-archival images infrastructure/compose) ;;
        police) paths=(police-archival images infrastructure/compose) ;;
        host) paths=(infrastructure/host) ;;
        *) die "unknown project: $project" ;;
    esac
    # Only files that are tracked in this commit. Local files such as .env, secrets/ and data/ cannot be part of it.
    git -C "$REPOSITORY" ls-tree -r -z "$COMMIT" -- "${paths[@]}" >"$WORK/tree"
    files=$(core check-tree "$project" <"$WORK/tree")
    git -C "$REPOSITORY" archive --format=tar "$COMMIT" -- "${paths[@]}" | gzip -9n >"$WORK/$project.tar.gz"
    if [[ -n $(git -C "$REPOSITORY" status --porcelain -- "${paths[@]}") ]]; then
        note "note: uncommitted changes in ${paths[*]} are not included"
    fi
    send_parts "$project" "$WORK/$project.tar.gz" "commit ${COMMIT:0:12}, $files files"
}

check_release() {   # <commit or branch>. Sets RELEASE.
    [[ $1 =~ ^[A-Za-z0-9][A-Za-z0-9._/-]*$ ]] || die "invalid commit: $1"
    # The digests come from the commit, like the code, so that deploying an older commit also brings back its images.
    RELEASE=$(git -C "$REPOSITORY" rev-parse --verify --quiet "$1^{commit}") || die "$1 is not a commit in this repository"
    git -C "$REPOSITORY" show "$RELEASE:images/pins.conf" >"$WORK/pins.conf" 2>/dev/null || die "the commit ${RELEASE:0:12} has no images/pins.conf"
    python3 -I "$REPOSITORY/images/pins.py" check --platform amd64 --file "$WORK/pins.conf" >/dev/null \
        || die "the commit ${RELEASE:0:12} does not pin every image. Nothing was sent. Correct images/pins.conf and commit it"
}

install_release() {   # <project>. Needs RELEASE.
    send_artifact "$1" "$RELEASE"
    archival 300 install-release "$1" --commit "$COMMIT" --sha256 "$SHA256" --parts "$PARTS"
}

build_release() {   # <project>
    say "building the images of $1 on the instance. This can take a long time, above all for curriculum"
    archival 7200 build "$1"
}

bootstrap_instance() {
    local folder may_initialize=no
    # Only a volume that this stack created may be formatted, and the instance formats it only if it is blank.
    [[ $DataVolumeCreatedByStack != yes ]] || may_initialize=yes
    send_artifact host "$DEPLOY_REF"
    folder=/var/lib/archival/incoming/$SHA256
    say "preparing the instance. The first time takes longest"
    run_on_instance "bootstrap" 3600 <<SCRIPT
set -eu
umask 022
[ "\$(ls $folder | grep -c '[.]part\$')" = "$PARTS" ]
cat $folder/*.part | base64 -d > $folder/host.tar.gz
echo "$SHA256  $folder/host.tar.gz" | sha256sum --check --strict --quiet -
rm -rf /opt/archival/host.new
mkdir -p /opt/archival/host.new
tar -xzf $folder/host.tar.gz --no-same-owner -C /opt/archival/host.new
rm -rf /opt/archival/host $folder
mv /opt/archival/host.new /opt/archival/host
echo $COMMIT > /opt/archival/host/COMMIT
exec bash /opt/archival/host/infrastructure/host/bootstrap.sh VOLUME_ID=$DataVolumeId MAY_INITIALIZE=$may_initialize MAX_RUNTIME_MINUTES=$MAX_RUNTIME_MINUTES MAX_EXTENDED_RUNTIME_MINUTES=$MAX_EXTENDED_RUNTIME_MINUTES STOP_GRACE_MINUTES=$STOP_GRACE_MINUTES MIN_FREE_DISK_MIB=$MIN_FREE_DISK_MIB CONTAINER_MEMORY_PERCENT=$CONTAINER_MEMORY_PERCENT
SCRIPT
}
