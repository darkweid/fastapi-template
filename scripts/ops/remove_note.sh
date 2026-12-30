#!/usr/bin/env bash
# Deletes the sample module src/note and everything that names it. Run once, after
# the first real module is copied from it; then `make migration m="drop notes"`.
# CI runs this file, so the list below is a list that works.
set -euo pipefail
cd "$(dirname "$0")/../.."

if [ ! -d src/note ]; then
  echo "src/note is already gone" >&2
  exit 1
fi

# A fork may have deleted a part of it by hand; stopping here would leave the rest wired.
rm -rf src/note tests/unit/src/note tests/integration/src/note
rm -f tests/factories/note_factory.py

# perl, not sed: `sed -i` takes different arguments on macOS and Linux.
perl -ni -e 'print unless /\bnote_routers\b/' src/main/presentation.py
perl -ni -e 'print unless /^from src\.note\./' models/__init__.py
perl -0pi -e 's/^from src\.note\..*\n//m; s/    \@property\n    def notes\(.*\n.*\n\n//' \
  src/core/database/uow/application.py
perl -ni -e 'print unless /^    NOTE = /' src/event_log/enums.py
perl -ni -e 'print unless /_NOTES = /' src/user/auth/permissions/enum.py

if grep -rnE --include='*.py' 'src\.note\b|note_factory|uow\.notes\b|ObjectType\.NOTE|_NOTES\b' \
  src models scripts taskiq_worker tests; then
  echo "These lines still name the removed module: point them at your own" >&2
  exit 1
fi
echo 'Removed src/note. Next: make migration m="drop notes"'
