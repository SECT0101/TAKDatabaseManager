#!/bin/bash
# Builds dist/install-tdbm-<version>.sh: the installer with the app packed in.
set -euo pipefail
cd "$(dirname "$0")/.."
V=$(sed -n "s/^__version__ = '\(.*\)'/\1/p" tdbm/__init__.py)
mkdir -p dist
OUT=dist/install-tdbm-$V.sh
STAGE=$(mktemp -d)
cp -r Dockerfile docker-compose.yml requirements.txt LICENSE "$STAGE"/
mkdir "$STAGE/tdbm" && cp tdbm/*.py "$STAGE/tdbm/" && cp -r tdbm/static "$STAGE/tdbm/"
BUILD=$(date -u '+%Y-%m-%d %H:%M UTC')
sed -i "s/^__build__ = .*/__build__ = '$BUILD'/" "$STAGE/tdbm/__init__.py"
find "$STAGE" -name '__pycache__' -prune -exec rm -rf {} +
{ sed "s/^BUILD=.*/BUILD=\"$BUILD\"/" installer/install-head.sh; echo "__TDBM_PAYLOAD_BELOW__"; tar -C "$STAGE" --owner=0 --group=0 --sort=name -czf - . | base64 -w 76; } > "$OUT"
chmod 755 "$OUT"
rm -rf "$STAGE"
echo "$OUT $(wc -c < "$OUT") bytes, build $BUILD"
