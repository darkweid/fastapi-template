#!/usr/bin/env bash
# Replacing the operators' keys. A list without the key this machine logs in with must
# fail the run and leave that key working; a key leaves only after a login that a
# listed key alone let through.
set -euo pipefail

cd "$(dirname "$0")/../.."
export ANSIBLE_CONFIG="$PWD/ansible.cfg"
keys="${RUNNER_TEMP:?}/ansible-ci"

fail() {
    echo "FAIL: $*" >&2
    exit 1
}

provision_with() {
    local login="$1" listed="$2"
    shift 2
    .venv/bin/ansible-playbook -i tests/ci/inventory playbooks/site.yml "$@" \
        -e "ansible_ssh_private_key_file=$keys/$login" \
        -e "{\"users_ops_authorized_keys\": [\"$(cat "$keys/$listed.pub")\"]}"
}

ops_login() {
    ssh -p 22022 -i "$keys/$1" -o BatchMode=yes -o IdentitiesOnly=yes ops@127.0.0.1 true
}

echo "== a list without the operator's own key"
if output="$(provision_with ops ops2 2>&1)"; then
    printf '%s\n' "$output"
    fail "the run accepted a key list its own operator is not on"
fi
printf '%s\n' "$output"
grep -q "none was removed" <<<"$output" || fail "the run failed for another reason"
ops_login ops || fail "ops can no longer log in with the key it had"

echo "== the same list, from an operator who is on it"
provision_with ops2 ops2
ops_login ops2 || fail "ops cannot log in with the listed key"
if ops_login ops; then fail "a key that left the list still logs in"; fi

echo "== and back to both keys"
.venv/bin/ansible-playbook -i tests/ci/inventory playbooks/site.yml \
    -e "ansible_ssh_private_key_file=$keys/ops2"
ops_login ops || fail "ops cannot log in with a key added back"
ops_login ops2 || fail "ops lost a key that is still listed"

echo "OK"
