# Commands that run "archival" on the instance. Collections are deliberately not among them.
. "$(dirname "$0")/lib.sh"
command=$1
shift
project=
case $command in
    up|down|test|verify|logs)
        [[ $# -ge 1 && ( $1 == curriculum || $1 == police ) ]] || usage_error "$command <curriculum|police>"
        project=$1
        shift
        ;;
esac
limit=300
case $command in
    up)
        limit=2400
        [[ $# -eq 0 || ( $# -eq 2 && $1 == --profile && $2 =~ ^[a-z-]+$ ) ]] || usage_error "up <project> [--profile <name>]" ;;
    down) limit=1800; [[ $# -eq 0 ]] || usage_error "down <project>" ;;
    test|verify) limit=1800; [[ $# -eq 0 ]] || usage_error "$command <project>" ;;
    logs)
        for ((i = 1; i <= $#; i++)); do
            case ${!i} in
                --services|--wayback) ;;
                --lines) i=$((i + 1)); [[ $i -le $# && ${!i} =~ ^[0-9]{1,4}$ ]] || usage_error "logs <project> [--lines <n>] [--services | --wayback]" ;;
                *) usage_error "logs <project> [--lines <n>] [--services | --wayback]" ;;
            esac
        done ;;
    extend) [[ $# -eq 1 && $1 =~ ^([0-9]+d)?([0-9]+h)?([0-9]+m)?$ && -n $1 ]] || usage_error "extend <duration, such as 6d, 2h or 90m>" ;;
    jobs|disk-usage|runtime) [[ $# -eq 0 ]] || usage_error "$command" ;;
esac
load_settings
case $command in
    up|down|test|verify|extend) check_account change ;;
    *) check_account read ;;
esac
need_online
[[ $command != disk-usage ]] || command=disk
archival "$limit" "$command" ${project:+"$project"} "$@"
