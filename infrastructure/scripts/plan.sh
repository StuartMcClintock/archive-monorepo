# Shows what provisioning would do. Without options it does not contact AWS.
. "$(dirname "$0")/lib.sh"
. "$SCRIPTS/changes.sh"
[[ $# -eq 0 || ( $# -eq 1 && $1 == --change-set ) ]] || usage_error "plan [--change-set]"
load_settings
show_plan
if [[ $# -eq 0 ]]; then
    say ""
    say "This was calculated on this Mac. AWS was not contacted, and nothing was checked against your account."
    exit 0
fi

say ""
say "NOT read-only: this creates a change set in CloudFormation and deletes it afterwards. For a new stack, CloudFormation also keeps an"
say "empty stack entry for a moment. No resource is created, and there is no charge."
confirm "create change set"
check_account change
load_stack
case $STACK_STATE in
    absent|empty) make_change_set CREATE ;;
    ready) load_outputs; make_change_set UPDATE ;;
    *) die "the stack is in the state $STACK_STATUS" ;;
esac
discard_change_set
say "The change set was deleted. Nothing else was changed."
