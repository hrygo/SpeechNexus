#!/bin/sh
set -eu

refuse_public_listener() {
  printf '%s\n' 'Set GATEWAY_REALTIME_TLS_BIND_IP to an assigned, approved RFC 1918 IPv4 address on the compute host.' >&2
  exit 1
}

bind_ip=${GATEWAY_REALTIME_TLS_BIND_IP:-}
case "$bind_ip" in
  ''|*[!0-9.]*) refuse_public_listener ;;
esac
if ! awk -v ip="$bind_ip" 'BEGIN {
  if (split(ip, octets, ".") != 4) exit 1
  for (i = 1; i <= 4; i++) {
    if (octets[i] !~ /^(0|[1-9][0-9]?[0-9]?)$/ || octets[i] + 0 > 255) exit 1
  }
  exit !(octets[1] == 10 || (octets[1] == 172 && octets[2] >= 16 && octets[2] <= 31) ||
    (octets[1] == 192 && octets[2] == 168))
}'; then
  refuse_public_listener
fi

config=$(mktemp)
sed "s|@GATEWAY_REALTIME_TLS_BIND_IP@|$bind_ip|g" "${0%/*}/nginx.conf.template" > "$config"
exec nginx -c "$config" -g 'daemon off;'
