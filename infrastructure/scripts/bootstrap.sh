# Installs updates and the current settings on the instance. Changes no AWS resource.
. "$(dirname "$0")/lib.sh"
[[ $# -eq 0 ]] || usage_error "bootstrap"
load_settings
check_account change
need_online
bootstrap_instance
