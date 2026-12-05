#!/bin/sh
set -eu

refuse_public_listener() {
  printf '%s\n' 'Runtime delivery TLS requires a private host-network Pod IP.' >&2
  exit 1
}

pod_ip=${CONTROLLER_TLS_POD_IP:-}
case "$pod_ip" in
  ''|*[!0-9a-fA-F:.]*) refuse_public_listener ;;
esac
case "$pod_ip" in
  [fF][cCdD][0-9a-fA-F][0-9a-fA-F]:*) listen="[$pod_ip]" ;;
  *[!0-9.]*) refuse_public_listener ;;
  10.*|172.1[6-9].*|172.2[0-9].*|172.3[01].*|192.168.*) listen=$pod_ip ;;
  *) refuse_public_listener ;;
esac

sed "s|@CONTROLLER_TLS_LISTEN@|$listen|g" \
  /etc/speechnexus-tls-proxy/nginx.conf.template > /tmp/controller-runtime-delivery.conf
exec nginx -c /tmp/controller-runtime-delivery.conf -g 'daemon off;'
