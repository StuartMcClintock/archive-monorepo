# Sends one commit of a project to the instance and builds its images. Starts neither services nor a collection.
. "$(dirname "$0")/lib.sh"
usage_text="deploy <curriculum|police|all> [--ref <commit>] [--no-build]"
[[ $# -ge 1 ]] || usage_error "$usage_text"
target=$1 ref= build=yes
shift
while [[ $# -gt 0 ]]; do
    case $1 in
        --ref) [[ $# -ge 2 ]] || usage_error "$usage_text"; ref=$2; shift 2 ;;
        --no-build) build=no; shift ;;
        *) usage_error "$usage_text" ;;
    esac
done
load_settings
case $target in
    curriculum|police) projects=$target ;;
    all) projects=${PROJECTS//,/ } ;;
    *) usage_error "$usage_text" ;;
esac
check_release "${ref:-$DEPLOY_REF}"
check_account change
need_online
for project in $projects; do
    install_release "$project"
    if [[ $build == yes ]]; then
        build_release "$project"
        say "next: ./infra test $project"
    fi
done
