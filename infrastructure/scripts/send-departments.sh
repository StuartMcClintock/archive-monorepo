# Adds the departments of a local list to those on the instance. Starts no collection.
. "$(dirname "$0")/lib.sh"
[[ $# -eq 2 && $1 == police ]] || usage_error "send-departments police <file from: python3 -m registry sample>"
[[ -f $2 ]] || die "no such file: $2"
count=$(grep -c '^  - id: ' "$2") || die "no departments in $2"
load_settings
check_account change
need_online
gzip -9nc "$2" >"$WORK/departments.gz"
send_parts departments "$WORK/departments.gz" "$count departments"
archival 300 add-departments police --sha256 "$SHA256" --parts "$PARTS"
