#!/bin/sh
# Host firewall for all containers of both projects. Runs before Docker at every boot (archival-firewall.service) and can be repeated.
#
# It has its own nftables table. A packet dropped here stays dropped whatever Docker's own rules say, and Docker never rewrites this
# table. It is a second wall behind the proxies and gateways of the applications, not a replacement: it cannot tell websites apart.
# The ranges must match host/daemon.json.
set -eu

containers="172.29.0.0/24, 172.30.0.0/16"

# Docker passes name lookups to the resolver that DHCP gave the host.
resolvers=$(awk '$1 == "nameserver" && $2 ~ /^[0-9.]+$/ && $2 !~ /^127\./ && $2 != "169.254.169.254" {print $2}' \
    /run/systemd/resolve/resolv.conf | sort -u | paste -s -d , -)
if [ -z "$resolvers" ]; then
    echo "no DNS server found, so the firewall cannot be set up and Docker will not start" >&2
    exit 1
fi

nft -f - <<RULES
table inet archival_guard
delete table inet archival_guard
table inet archival_guard {
    set not_public {
        type ipv4_addr
        flags interval
        elements = { 0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16, 172.16.0.0/12, 192.0.0.0/24, 192.0.2.0/24,
                     192.88.99.0/24, 192.168.0.0/16, 198.18.0.0/15, 198.51.100.0/24, 203.0.113.0/24, 224.0.0.0/4, 240.0.0.0/4 }
    }

    # Everything that this host forwards comes from a container or goes to one.
    chain forward {
        type filter hook forward priority -10; policy drop;
        meta nfproto ipv6 counter drop
        ct state established,related accept
        ip saddr != { $containers } counter drop comment "nothing outside may open a connection to a container"
        ip daddr { $containers } accept comment "between containers: Docker keeps the networks apart"
        ip daddr { $resolvers } meta l4proto { tcp, udp } th dport 53 accept
        ip daddr @not_public counter drop comment "metadata service, private and special addresses"
        tcp dport { 80, 443 } accept
        counter drop
    }

    # No connection to the host itself, from containers or from the network. Systems Manager works over outgoing connections.
    chain input {
        type filter hook input priority -10; policy drop;
        iif lo accept
        ct state established,related accept
        udp sport 67 udp dport 68 accept
        counter drop
    }

    # On the host, only root may ask the metadata service, which hands out the credentials of the instance's role.
    chain output {
        type filter hook output priority -10; policy accept;
        ip daddr 169.254.169.254 meta skuid != 0 counter reject
    }
}
RULES
echo "archival_guard is active. DNS servers: $resolvers"
