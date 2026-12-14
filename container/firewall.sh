#!/bin/sh
# Egress firewall for a container (run as root with NET_ADMIN, before dropping privileges).
#   FW_ALLOW="host:port host:port ..."   the ONLY outbound TCP destinations; everything else is dropped.
#   firewall.sh start   apply the rules now, then keep re-resolving the names every 60 s in the background
#   firewall.sh once    apply the rules once (used by the loop)
# Names are resolved to IPv4 addresses (CDN addresses change, hence the refresh); the filter table is
# replaced atomically with iptables-restore each time. Docker's embedded DNS (127.0.0.11, loopback) is
# the only resolver reachable. IPv6 is blocked completely.
set -eu
CACHE=/tmp/fw; mkdir -p "$CACHE"

apply() {
  rules="$CACHE/rules"
  {
    echo "*filter"; echo ":INPUT ACCEPT [0:0]"; echo ":FORWARD DROP [0:0]"; echo ":OUTPUT DROP [0:0]"
    echo "-A OUTPUT -o lo -j ACCEPT"
    echo "-A OUTPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT"
    for e in $FW_ALLOW; do
      host=${e%:*}; port=${e##*:}
      # CDNs hand out different addresses per query: resolve a few times and remember what we saw (last 40)
      new=$( (for _ in 1 2 3; do getent ahostsv4 "$host" 2>/dev/null | awk '{print $1}'; done) | sort -u || true)
      ips=$( (cat "$CACHE/$host.ips" 2>/dev/null; echo "$new") | awk 'NF && !s[$0]++' | tail -n 40)
      echo "$ips" > "$CACHE/$host.ips"
      for ip in $ips; do echo "-A OUTPUT -p tcp -d $ip --dport $port -j ACCEPT"; done
    done
    echo "COMMIT"
  } > "$rules"
  iptables-restore < "$rules"
}

case "${1:-start}" in
  once) apply ;;
  start)
    apply
    ip6tables -P OUTPUT DROP 2>/dev/null && ip6tables -A OUTPUT -o lo -j ACCEPT 2>/dev/null || true
    ( while sleep 60; do apply || true; done ) &
    ;;
esac
