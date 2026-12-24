# Opens a terminal on the instance. It needs no open port and no key.
. "$(dirname "$0")/lib.sh"
[[ $# -eq 0 ]] || usage_error "connect"
command -v session-manager-plugin >/dev/null || die "the Session Manager plugin is not installed"
load_settings
check_account read
need_online
say "You will be on the EC2 instance. Commands there start with: sudo archival. Leave with: exit"
say "Text from websites and documents can contain terminal codes. Look at such files with: less (not cat)"
trap - EXIT
rm -rf "$WORK"
exec aws --profile "$PROFILE" --region "$REGION" ssm start-session --target "$InstanceId"
