# Checks the files in infrastructure/ on this Mac. Uses no AWS, no Docker and no network, and runs none of the scripts it checks.
. "$(dirname "$0")/lib.sh"
[[ $# -eq 0 ]] || usage_error "validate"

load_settings
say "PASS  settings"
for file in "$REPOSITORY/infra" "$SCRIPTS"/*.sh "$INFRASTRUCTURE/host/bootstrap.sh"; do /bin/bash -n "$file"; done
/bin/sh -n "$INFRASTRUCTURE/host/firewall.sh"
say "PASS  shell syntax"
cd "$REPOSITORY"
if ! python3 -m unittest -q infrastructure.tests.test_core infrastructure.tests.test_files infrastructure.tests.test_images infrastructure.tests.test_archive_data infrastructure.tests.test_host_commands infrastructure.tests.test_dashboard infrastructure.tests.test_pull_findings; then die "the offline tests failed"; fi
python3 -I "$REPOSITORY/images/pins.py" check || die "not every image is pinned, so neither project can be built or deployed"
say "PASS  offline tests. The simulated runs of ./infra are separate: python3 -m unittest infrastructure.tests.test_commands"
