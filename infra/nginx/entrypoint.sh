#!/bin/sh
# Writes the servers of the app upstream (main.conf), then runs the image's own entrypoint.
#
# While deploy.sh rolls the app it pins the upstream to single containers and records each
# pin in app_upstream.applied. nginx starting mid-roll keeps that pin: the `app` name also
# resolves to a container still booting or already retired. A record is stale when its
# container no longer resolves or its port is not APP_BACKEND_PORT.
set -eu

state=/etc/nginx/upstream
upstream="$state/app_upstream.inc"
applied="$state/app_upstream.applied"

mkdir -p "$state"

pin_is_live() {
  [ -s "$applied" ] || return 1
  sed -n 's/^server \([^: ]*\):\([0-9]*\) .*/\1 \2/p' "$applied" | while read -r host port; do
    [ "$port" = "$APP_BACKEND_PORT" ] || exit 1
    getent hosts "$host" >/dev/null || exit 1
  done
}

if pin_is_live; then
  cp "$applied" "$upstream"
else
  printf 'server app:%s resolve;\n' "$APP_BACKEND_PORT" >"$upstream"
  cp "$upstream" "$applied"
fi

exec /docker-entrypoint.sh "$@"
