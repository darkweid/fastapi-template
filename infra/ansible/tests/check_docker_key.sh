#!/usr/bin/env bash
# Pins the shipped Docker APT key to the fingerprint Docker publishes. apt trusts every key
# in the file, so a second one fails too.
set -euo pipefail

cd "$(dirname "$0")/.."
expected=9DC858229FC7DD38854AE2D88D81803C0EBFCD88
actual="$(gpg --show-keys --with-colons roles/docker/files/docker.asc | awk -F: '$1 == "pub" { primary = 1 } $1 == "fpr" && primary { print $10; primary = 0 }')"
if [ "$actual" != "$expected" ]; then
    echo "docker.asc holds ${actual:-no key}, expected $expected alone" >&2
    exit 1
fi
echo "docker.asc: $actual"
