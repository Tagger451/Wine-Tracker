#!/bin/sh
# Make sure the data folder (often created by Docker as root on the host) is
# writable, then run the server as the unprivileged "wine" user.
set -e
mkdir -p "$DATA_DIR"
if [ "$(id -u)" = "0" ]; then
  chown -R wine:wine "$DATA_DIR"
  exec setpriv --reuid=wine --regid=wine --init-groups "$@"
fi
exec "$@"
