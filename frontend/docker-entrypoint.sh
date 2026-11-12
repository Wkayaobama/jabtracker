#!/bin/sh
# docker-compose keeps node_modules in a volume, and a volume outlives image
# rebuilds: after a dependency change the rebuilt image has the new packages
# but the old volume still hides them. Reinstall whenever the lockfile no
# longer matches the one the volume was installed from.
set -e

if ! cmp -s package-lock.json node_modules/.package-lock.stamp; then
    echo "package-lock.json differs from the installed dependencies; running npm ci"
    npm ci
    cp package-lock.json node_modules/.package-lock.stamp
fi

exec "$@"
