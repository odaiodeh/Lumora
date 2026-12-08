#!/bin/sh
set -e

: "${VERSION:=4.0.0}"
: "${NGINX_PORT:=8080}"
: "${PLATFORM_IP:=lumora-platform-be}"
: "${PLATFORM_PORT:=8003}"
: "${IDENTITY_SVC_IP:=identity}"
: "${IDENTITY_SVC_PORT:=13456}"

cat <<EOF > /usr/share/nginx/html/config.json
{
  "version": "${VERSION}",
  "controlPlaneBaseUrl": ""
}
EOF

export DOLLAR='$'
export NGINX_PORT PLATFORM_IP PLATFORM_PORT IDENTITY_SVC_IP IDENTITY_SVC_PORT
envsubst < /etc/nginx/nginx.conf.template > /etc/nginx/nginx.conf

exec nginx -g 'daemon off;'
