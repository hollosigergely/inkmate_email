#!/bin/sh
# Egress firewall for a container (run as root with NET_ADMIN, before dropping privileges).
#   FW_ALLOW="host:port host:port ..."   the ONLY outbound TCP destinations; everything else is refused (TCP reset /
#                                        ICMP reject, so a blocked connection fails at once instead of hanging).
#   FW_ALLOW_CMD="cmd"                  optional command printing further host:port entries (re-run at every refresh)
#   firewall.sh start   apply the rules now, then keep re-resolving the names every 2 s for the first 30 s, then every 20 s in the background
#   firewall.sh once    apply the rules once (used by the loop)
# Names are resolved to IPv4 addresses (CDN addresses change, hence the refresh); the filter table is
# replaced atomically with iptables-restore each time. Docker's embedded DNS (127.0.0.11, loopback) is
# the only resolver reachable. IPv6 is blocked completely. $CACHE/<host>.ips lists the allowed addresses of a
# host, newest first: Inkmate connects only to those (INKMATE_FW_CACHE), since a CDN name such as
# outlook.office365.com resolves to a different handful of a large pool at each query.
set -eu
CACHE=/tmp/fw; mkdir -p "$CACHE"

apply() {
  rules="$CACHE/rules"; : > "$CACHE/missing"
  # FW_ALLOW_CMD prints more host:port entries, re-evaluated at every refresh (accounts added later are picked up)
  dyn=$(eval "${FW_ALLOW_CMD:-true}" 2>/dev/null || true)
  {
    echo "*filter"; echo ":INPUT ACCEPT [0:0]"; echo ":FORWARD DROP [0:0]"; echo ":OUTPUT DROP [0:0]"
    echo "-A OUTPUT -o lo -j ACCEPT"
    echo "-A OUTPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT"
    for e in $FW_ALLOW $dyn; do
      host=${e%:*}; port=${e##*:}
      # CDNs hand out different addresses per query: resolve a few times and remember what we saw (newest 40)
      new=$( (for _ in 1 2 3; do getent ahostsv4 "$host" 2>/dev/null | awk '{print $1}'; done) | sort -u || true)
      ips=$( (echo "$new"; cat "$CACHE/$host.ips" 2>/dev/null) | awk 'NF && !s[$0]++' | head -n 40)  # newest first
      echo "$ips" > "$CACHE/$host.ips.tmp" && mv "$CACHE/$host.ips.tmp" "$CACHE/$host.ips"
      [ -z "$ips" ] || echo "$host" >> "$CACHE/missing"   # file = hosts that DO resolve
      for ip in $ips; do echo "-A OUTPUT -p tcp -d $ip --dport $port -j ACCEPT"; done
    done
    echo "-A OUTPUT -p tcp -j REJECT --reject-with tcp-reset"
    echo "-A OUTPUT -j REJECT"
    echo "COMMIT"
  } > "$rules"
  iptables-restore < "$rules"
}

case "${1:-start}" in
  once) apply ;;
  start)
    # Right after container start Docker's DNS may not answer yet: an empty first rule set would block everything
    # until the next refresh (this was the observed one-off "api.anthropic.com blocked"). Retry until at least one name resolves (some names, e.g. `claude`, may legitimately not exist yet).
    for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do apply; [ -s "$CACHE/missing" ] && break; sleep 2; done
    ip6tables -P OUTPUT DROP 2>/dev/null && ip6tables -A OUTPUT -o lo -j ACCEPT 2>/dev/null || true
    ( i=0; while :; do i=$((i + 1)); [ $i -le 15 ] && sleep 2 || sleep 20; apply || true; done ) &   # fast at first: peers may start later
    ;;
esac
