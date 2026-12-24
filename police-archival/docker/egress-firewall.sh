#!/bin/sh
# Stops this project's containers from reaching private networks or the Docker host itself.
# Run as root on the Linux machine (or VM) that runs Docker, at every boot. Safe to repeat.
# It matches the fixed bridge names in compose.yaml and changes no other rule.
set -eu

# The host's own DNS servers stay reachable, because Docker forwards lookups to them.
dns() {
    for server in $(awk '$1 == "nameserver" && $2 ~ /^[0-9.]+$/ {print $2}' /etc/resolv.conf); do
        for protocol in udp tcp; do
            echo "-A $1 -i pa-out-+ -d $server -p $protocol --dport 53 -j $2"
        done
    done
}

{
    echo "*filter"
    echo ":POLICE-FORWARD - [0:0]"
    echo ":POLICE-INPUT - [0:0]"
    dns POLICE-FORWARD RETURN
    for net in 0.0.0.0/8 10.0.0.0/8 100.64.0.0/10 127.0.0.0/8 169.254.0.0/16 172.16.0.0/12 \
        192.0.0.0/24 192.168.0.0/16 198.18.0.0/15 224.0.0.0/4 240.0.0.0/4; do
        echo "-A POLICE-FORWARD -i pa-out-+ -d $net -j DROP"
    done
    dns POLICE-INPUT ACCEPT
    echo "-A POLICE-INPUT -i pa-+ -j DROP"
    echo "COMMIT"
} | iptables-restore --noflush

# These networks have no IPv6. Drop it anyway in case Docker is reconfigured.
{
    echo "*filter"
    echo ":POLICE-FORWARD - [0:0]"
    echo ":POLICE-INPUT - [0:0]"
    echo "-A POLICE-FORWARD -i pa-+ -j DROP"
    echo "-A POLICE-INPUT -i pa-+ -j DROP"
    echo "COMMIT"
} | ip6tables-restore --noflush

for command in iptables ip6tables; do
    $command -n -L DOCKER-USER >/dev/null 2>&1 || $command -N DOCKER-USER
    while $command -D DOCKER-USER -j POLICE-FORWARD 2>/dev/null; do :; done
    while $command -D INPUT -j POLICE-INPUT 2>/dev/null; do :; done
    $command -I DOCKER-USER 1 -j POLICE-FORWARD
    $command -I INPUT 1 -j POLICE-INPUT
done
echo "police-archive egress firewall is active"
