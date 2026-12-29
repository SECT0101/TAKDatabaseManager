#!/bin/bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Builds the infra-TAK Marketplace edition's download from the committed code (HEAD), into dist/:
#   install-tdbm-infratak-<version>.sh   the module, its page, its logo and infratak_hooks.py in one file
#   TDBM-<version>-infra-TAK.zip          the same with its README.TXT
# build.sh makes the edition with its own installer, and this doesn't touch that one.
set -euo pipefail
cd "$(dirname "$0")/.."
TRIED='10.5.1-alpha and 10.5.2-alpha'      # the infra-TAK versions this was tried on

version_at() { git show "$1:tdbm/__init__.py" | sed -n "s/^__version__ = '\(.*\)'$/\1/p"; }
VERSION=$(version_at HEAD)
MOD=$(git show HEAD:deploy/infra-tak/modules/tdbm.py)
TAG=$(sed -nE "s/^TAG = '([^']+)'.*/\1/p" <<<"$MOD")
SHA=$(sed -nE "s/^SHA = '([0-9a-f]{40})'.*/\1/p" <<<"$MOD")
[ -n "$VERSION" ] && [ "$TAG" = "v$VERSION" ] || { echo "the module's TAG is '$TAG', not v$VERSION" >&2; exit 1; }
[ "$(version_at "$SHA")" = "$VERSION" ] || { echo "commit $SHA isn't version $VERSION" >&2; exit 1; }

rm -rf dist/work-infratak
mkdir -p dist/work-infratak/payload
WORK=dist/work-infratak
for f in deploy/infra-tak/modules/tdbm.py deploy/infra-tak/templates/tdbm.html \
         deploy/infra-tak/static/logos/tdbm-logo.png installer/infratak_hooks.py; do
  git show "HEAD:$f" > "$WORK/payload/$(basename "$f")"
done
NAME="install-tdbm-infratak-$VERSION.sh"
git show HEAD:installer/install-infratak-head.sh \
  | sed -e "s/@VERSION@/$VERSION/g" -e "s/@TRIED@/$TRIED/g" > "$WORK/$NAME"
bash -n "$WORK/$NAME"
tar -C "$WORK/payload" -czf - --owner=0 --group=0 --mtime=@0 --sort=name . | base64 -w 76 >> "$WORK/$NAME"
chmod 755 "$WORK/$NAME"
git show HEAD:docs/README-infra-TAK.TXT | sed -e 's/\r$//' -e 's/$/\r/' > "$WORK/README.TXT"
python3 - "$WORK" "$NAME" "dist/TDBM-$VERSION-infra-TAK.zip" <<'PYEOF'
import os, sys, zipfile
work, name, out = sys.argv[1:]
with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED) as z:
    for f, mode in ((name, 0o755), ('README.TXT', 0o644)):
        info = zipfile.ZipInfo(f, date_time=(2026, 1, 1, 0, 0, 0))
        info.compress_type, info.external_attr = zipfile.ZIP_DEFLATED, mode << 16
        with open(os.path.join(work, f), 'rb') as fh:
            z.writestr(info, fh.read())
PYEOF
mv "$WORK/$NAME" dist/
rm -rf dist/work-infratak
ls -l dist/*infra*
