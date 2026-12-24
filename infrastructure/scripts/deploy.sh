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
ref=${ref:-$DEPLOY_REF}
[[ $ref =~ ^[A-Za-z0-9][A-Za-z0-9._/-]*$ ]] || die "invalid commit: $ref"
case $target in
    curriculum|police) projects=$target ;;
    all) projects=${PROJECTS//,/ } ;;
    *) usage_error "$usage_text" ;;
esac
# The digests come from the commit, like the code, so that deploying an older commit also brings back its images.
commit=$(git -C "$REPOSITORY" rev-parse --verify --quiet "$ref^{commit}") || die "$ref is not a commit in this repository"
git -C "$REPOSITORY" show "$commit:images/pins.conf" >"$WORK/pins.conf" 2>/dev/null || die "the commit ${commit:0:12} has no images/pins.conf"
python3 -I "$REPOSITORY/images/pins.py" check --platform amd64 --file "$WORK/pins.conf" >/dev/null \
    || die "the commit ${commit:0:12} does not pin every image. Nothing was sent. Correct images/pins.conf and commit it"
check_account change
need_online
for project in $projects; do
    send_artifact "$project" "$commit"
    archival 300 install-release "$project" --commit "$COMMIT" --sha256 "$SHA256" --parts "$PARTS"
    if [[ $build == yes ]]; then
        say "building the images of $project on the instance. This can take a long time, above all for curriculum"
        archival 7200 build "$project"
        say "next: ./infra test $project"
    fi
done
