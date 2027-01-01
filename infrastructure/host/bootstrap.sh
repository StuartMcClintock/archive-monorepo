#!/bin/bash
# Prepares the EC2 host. Runs on the instance as root, started by ./infra bootstrap or ./infra provision. Safe to repeat: it installs
# updates, applies the current settings, and never formats a volume that holds anything. It deploys and starts no application.
set -Eeuo pipefail
umask 022
export PATH=/usr/sbin:/usr/bin:/sbin:/bin DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a LC_ALL=C.UTF-8

here=$(cd "$(dirname "$0")" && pwd)
state=/var/lib/archival/state
log=/var/log/archival/bootstrap.log
[[ $EUID -eq 0 ]] || { echo "run as root" >&2; exit 1; }
install -d -m 0755 /etc/archival /opt/archival /usr/local/lib/archival
install -d -m 0700 /var/lib/archival "$state" /var/lib/archival/incoming /var/log/archival
exec 9>/var/lib/archival/bootstrap.lock
flock -n 9 || { echo "another bootstrap is running" >&2; exit 1; }

# Details go to the log, and one line per step to the operator.
exec 3>&1 >>"$log" 2>&1
current=start
record() { printf '{"status": "%s", "step": "%s", "at": "%s"}\n' "$1" "$current" "$(date -u +%FT%TZ)" >"$state/bootstrap.json.new" && mv "$state/bootstrap.json.new" "$state/bootstrap.json"; }
step() { current=$1; record running; echo "=== $(date -u +%FT%TZ) $1"; echo "- $1" >&3; }
fail() { echo "error: $1"; echo "error: $1" >&3; return 1; }
finish() {
    code=$?
    if [[ $code -ne 0 ]]; then
        record failed
        { echo "bootstrap FAILED in step \"$current\". The end of $log:"; tail -n 25 "$log"; } >&3
    fi
}
trap finish EXIT

declare -A option=()
for argument in "$@"; do option[${argument%%=*}]=${argument#*=}; done
number() { [[ ${option[$1]:-} =~ ^[0-9]{1,6}$ ]] || fail "the setting $1 is missing or not a number"; echo "$1=${option[$1]}"; }

step "check the system"
. /etc/os-release
[[ $ID == ubuntu && $VERSION_ID == 24.04 && $(uname -m) == x86_64 ]] || fail "this needs Ubuntu 24.04 on x86_64, not $ID $VERSION_ID on $(uname -m)"
[[ ${option[VOLUME_ID]:-} =~ ^vol-[0-9a-f]{8,17}$ ]] || fail "VOLUME_ID is missing"
if systemctl is-active --quiet docker.service && [[ -n $(docker ps --quiet) ]]; then
    fail "containers are running, and updates could restart Docker. End them with ./infra down, then repeat"
fi
cloud-init status --wait || echo "cloud-init reported a problem; see /var/log/cloud-init.log"

step "check the automatic stop"
for unit in archival-autostop.timer archival-hardstop.timer; do
    systemctl is-enabled --quiet "$unit" && systemctl is-active --quiet "$unit" || fail "$unit is not running, so this instance might never stop. Run ./infra stop"
done
{ number MAX_RUNTIME_MINUTES; number MAX_EXTENDED_RUNTIME_MINUTES; number STOP_GRACE_MINUTES; } >/etc/archival/autostop.conf.new
mv /etc/archival/autostop.conf.new /etc/archival/autostop.conf
install -d /etc/systemd/system/archival-hardstop.timer.d
printf '[Timer]\nOnBootSec=\nOnBootSec=%smin 30min\n' "${option[MAX_EXTENDED_RUNTIME_MINUTES]}" >/etc/systemd/system/archival-hardstop.timer.d/limit.conf
systemctl daemon-reload
systemctl restart archival-hardstop.timer
{ cat /etc/archival/autostop.conf; number MIN_FREE_DISK_MIB; number CONTAINER_MEMORY_PERCENT; echo "VOLUME_ID=${option[VOLUME_ID]}"; } >/etc/archival/host.env

step "turn off SSH"
systemctl disable --now ssh.socket ssh.service || true
systemctl mask ssh.socket ssh.service

step "install operating system updates"
wait_for_apt=(-o DPkg::Lock::Timeout=600)
# The timeout above may not cover the lock on package lists, which Ubuntu's own update can hold after a first boot.
for attempt in {1..10}; do
    if apt-get "${wait_for_apt[@]}" update; then break; fi
    [[ $attempt -lt 10 ]] || fail "the package lists could not be updated"
    sleep 30
done
apt-get "${wait_for_apt[@]}" -y -o Dpkg::Options::=--force-confold upgrade
apt-get "${wait_for_apt[@]}" -y install nftables unattended-upgrades python3 e2fsprogs util-linux

step "check Systems Manager"
systemctl is-active --quiet snap.amazon-ssm-agent.amazon-ssm-agent.service || systemctl is-active --quiet amazon-ssm-agent.service || fail "the Systems Manager agent is not running"

step "mount the archive volume"
/usr/bin/python3 -I "$here/data_volume.py" --volume-id "${option[VOLUME_ID]}" --may-initialize "${option[MAY_INITIALIZE]:-no}" >&3

step "set up the firewall"
# The real DNS server, instead of the local stub 127.0.0.53. Both this firewall and police-archival/docker/egress-firewall.sh allow
# exactly the servers listed, and containers cannot use the stub.
ln -sfn /run/systemd/resolve/resolv.conf /etc/resolv.conf
install -m 0755 "$here/firewall.sh" /usr/local/lib/archival/firewall.sh
install -m 0644 "$here"/systemd/*.service "$here"/systemd/*.timer "$here"/systemd/*.socket /etc/systemd/system/
sed "s/@MEMORY_PERCENT@/${option[CONTAINER_MEMORY_PERCENT]}/" "$here/systemd/archival.slice" >/etc/systemd/system/archival.slice
systemctl daemon-reload
systemctl enable archival-firewall.service
systemctl restart archival-firewall.service

step "install Docker"
# From Ubuntu's own signed repository, so no other publisher has to be trusted. The settings are in place before the first start.
install -d /etc/docker /etc/systemd/system/docker.service.d
if ! cmp -s "$here/daemon.json" /etc/docker/daemon.json; then docker_changed=yes; fi
install -m 0644 "$here/daemon.json" /etc/docker/daemon.json
install -m 0644 "$here/systemd/docker-needs-firewall-and-volume.conf" /etc/systemd/system/docker.service.d/archival.conf
# A Docker update restarts Docker and would end a running job, so it happens here and not in the background.
cat >/etc/apt/apt.conf.d/60archival <<'CONF'
Unattended-Upgrade::Package-Blacklist { "docker.io$"; "containerd"; "runc"; };
Unattended-Upgrade::Automatic-Reboot "false";
CONF
systemctl daemon-reload
apt-get "${wait_for_apt[@]}" -y install docker.io docker-compose-v2 docker-buildx
systemctl enable docker.service
if [[ ${docker_changed:-no} == yes ]]; then
    systemctl restart docker.service
fi
# Docker needs the firewall, so restarting that above restarts Docker too, in the background. This waits until it is ready.
systemctl start docker.service || fail "Docker does not start: journalctl -u docker.service"
systemctl is-active --quiet docker.service || fail "Docker is not running"
# Before version 26, containers on internal networks could still send name lookups to the internet.
engine=$(docker version --format '{{.Server.Version}}')
compose=$(docker compose version --short)
echo "Docker $engine, Compose $compose"
[[ ${engine%%.*} -ge 26 ]] || fail "Docker $engine is too old: version 26 or later is needed for network isolation"
[[ $(printf '%s\n' 2.24.4 "${compose#v}" | sort -V | head -n 1) == 2.24.4 ]] || fail "Docker Compose $compose is too old: 2.24.4 or later is needed"

step "create folders"
curriculum_id=10100   # owns the curriculum archive and is the agent container's user
getent passwd archival-curriculum >/dev/null || useradd --uid $curriculum_id --user-group --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin archival-curriculum
data=/srv/archival
chmod 0700 $data
install -d -m 0750 -o $curriculum_id -g $curriculum_id $data/curriculum $data/curriculum/evaluation $data/curriculum/data $data/curriculum/data/{archive,quarantine,state,raw,curated,reports,reports/collection}
install -d -m 0755 -o root -g root $data/curriculum/config $data/police $data/police/config
install -d -m 0755 -o 10001 -g 10001 $data/police/archive $data/police/quarantine   # the collector's user
install -d -m 0755 -o root -g root $data/police/finder   # holds agencies.json, which only you edit
install -d -m 0755 -o 10010 -g 10010 $data/police/finder/results   # the finder's user
install -d -m 0700 -o 10011 -g 10011 $data/police/verifications
install -d -m 0755 -o 10005 -g 10005 $data/police/wayback   # what was submitted to the Wayback Machine
install -d -m 0755 -o 10012 -g 10012 $data/police/reviews   # which call logs hold private details
install -d -m 0755 $data/police/previous   # what "archival data" sets aside
install -d -m 0755 /opt/archival/releases /opt/archival/current
for project in curriculum police; do
    install -d -m 0700 /etc/archival/$project /etc/archival/$project/secrets
    [[ -e /etc/archival/$project/compose.env ]] || install -m 0600 "$here/templates/$project.env" /etc/archival/$project/compose.env
done
[[ -e /etc/archival/police/models.conf ]] || install -m 0600 "$here/templates/police-models.conf" /etc/archival/police/models.conf
[[ -e $data/curriculum/config/local.toml ]] || install -m 0644 "$here/templates/curriculum.local.toml" $data/curriculum/config/local.toml
# Compose needs the files to exist. They are empty until ./infra connect and "archival set-secret".
secret() { [[ -e $1 ]] || install -m 0400 -o "$2" -g "$2" /dev/null "$1"; }
for name in anthropic_api_key openai_api_key brave_api_key; do secret /etc/archival/curriculum/secrets/$name $curriculum_id; done
for name in anthropic_api_key openai_api_key brave_api_key tavily_api_key exa_api_key youcom_api_key serper_api_key internet_archive_key; do secret /etc/archival/police/secrets/$name 10005; done

step "install the archival command"
rm -f /run/archival/then-stop   # a stop that is still planned must not cut this off
install -m 0644 "$here/host_core.py" "$here/archive_data.py" "$here/dashboard.py" /usr/local/lib/archival/
install -m 0755 "$here/archival" /usr/local/sbin/archival
systemctl enable --now archival-disk-guard.timer archival-then-stop.timer archival-definitions.timer
systemctl enable archival-police-firewall.service
systemctl stop archival-dashboard.service   # the next visit starts the new version
systemctl enable archival-dashboard.socket
systemctl restart archival-dashboard.socket

step "final checks"
nft list table inet archival_guard >/dev/null || fail "the firewall is not loaded"
systemctl is-active --quiet srv-archival.mount || fail "the archive volume is not mounted"
systemctl is-active --quiet archival-autostop.timer || fail "the automatic stop is not running"
/usr/local/sbin/archival runtime >&3
if [[ -e /var/run/reboot-required ]]; then echo "note: an update takes effect at the next start" >&3; fi

current=done
record succeeded
echo "bootstrap succeeded" >&3
