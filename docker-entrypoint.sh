#!/bin/sh
# Container entrypoint.
#
# Pterodactyl (and similar panels) pass the egg's startup line in $STARTUP,
# with variables written as {{NAME}}, and mount the server's files at
# /home/container. Everywhere else the image's CMD runs as given.
set -e

if [ -n "${STARTUP:-}" ]; then
    if [ -d /home/container ] && [ -w /home/container ]; then
        cd /home/container
        export HOME=/home/container
    fi
    # {{NAME}} -> ${NAME}, then let the shell expand it
    cmd=$(printf '%s' "$STARTUP" | sed -e 's/{{/${/g' -e 's/}}/}/g')
    printf '[pm5-web] %s\n' "$cmd"
    eval "exec $cmd"
fi

# Containers started with an arbitrary uid may have no writable home.
if [ ! -w "${HOME:-/nonexistent}" ]; then
    export HOME=/tmp
fi

exec "$@"
