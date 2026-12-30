#!/usr/bin/env bash
# Replacing the operators' keys. A list this machine's key is not on, or is on with
# options or a type that the server refuses, must fail the run and change nothing; the
# keys change only after a login that a listed key alone let through.
set -euo pipefail

cd "$(dirname "$0")/../.."
export ANSIBLE_CONFIG="$PWD/ansible.cfg"
keys="${RUNNER_TEMP:?}/ansible-ci"
planted=/etc/ssh/sshd_config.d/10-planted.conf
trap 'sudo rm -f "$planted"' EXIT
ssh-keygen -q -t rsa -b 3072 -N '' -C ci-rsa -f "$keys/rsa"

fail() {
    echo "FAIL: $*" >&2
    exit 1
}

provision_with() {
    local login="$1" listed="$2" options="${3:-}"
    .venv/bin/ansible-playbook -i tests/ci/inventory playbooks/site.yml \
        -e "ansible_ssh_private_key_file=$keys/$login" \
        -e "ansible_ssh_extra_args='-i $keys/rsa'" \
        -e "{\"users_ops_authorized_keys\": [\"$options$(cat "$keys/$listed.pub")\"]}"
}

refuse() {
    local before output
    before="$(sudo cat /home/ops/.ssh/authorized_keys)"
    if output="$(provision_with "$@" 2>&1)"; then
        printf '%s\n' "$output"
        fail "the run accepted a key list its own operator cannot log in with"
    fi
    printf '%s\n' "$output"
    ops_login "$1" || fail "ops can no longer log in with the key it had"
    grep -q "${refused_with:-were not changed.*Permission denied}" <<<"$(tr -s ' \n' ' ' <<<"$output")" || fail "the run failed for another reason"
    [ "$(sudo cat /home/ops/.ssh/authorized_keys)" = "$before" ] || fail "the refused list changed authorized_keys"
}

ops_login() {
    ssh -p 22022 -i "$keys/$1" -o BatchMode=yes -o IdentitiesOnly=yes ops@127.0.0.1 true
}

echo "== a list without the operator's own key"
refuse ops ops2

echo "== the operator's own key, restricted to another address"
refuse ops ops 'from=\"192.0.2.1\" '

# A Match block beats -o options, so the proof must not run on the server's configuration.
echo "== a list without the operator's own key, on a server with a Match block"
printf 'Match User ops\n    AuthorizedKeysFile .ssh/authorized_keys\n' | sudo tee "$planted" >/dev/null
refuse ops ops2

# The run offers both keys, so only the server's own setting can refuse the listed one.
echo "== a list with a key of a type the server does not accept"
echo "PubkeyAcceptedAlgorithms ssh-ed25519" | sudo tee "$planted" >/dev/null
refuse ops rsa
echo "== the same setting in a Match block for the operator's address"
printf 'Match Address 127.0.0.1\n    PubkeyAcceptedAlgorithms ssh-ed25519\n' | sudo tee "$planted" >/dev/null
refuse ops rsa

echo "== a server whose sshd settings cannot be read"
echo "NoSuchKeyword yes" | sudo tee "$planted" >/dev/null
refused_with="Bad configuration option" refuse ops ops2
sudo rm -f "$planted"

echo "== a list with the operator on it"
provision_with ops2 ops2
ops_login ops2 || fail "ops cannot log in with the listed key"
if ops_login ops; then fail "a key that left the list still logs in"; fi

echo "== the operator's own key in authorized_keys2 alone, on a server that still reads it"
sudo sed -i '/^AuthorizedKeysFile/d' /etc/ssh/sshd_config.d/00-hardening.conf
sudo systemctl restart ssh.socket ssh.service
sudo install -o ops -g ops -m 0600 "$keys/rsa.pub" /home/ops/.ssh/authorized_keys2
refuse rsa ops2

echo "== and back to both keys"
.venv/bin/ansible-playbook -i tests/ci/inventory playbooks/site.yml \
    -e "ansible_ssh_private_key_file=$keys/ops2"
ops_login ops || fail "ops cannot log in with a key added back"
ops_login ops2 || fail "ops lost a key that is still listed"
if sudo test -e /home/ops/.ssh/authorized_keys2; then fail "keys outside the list are still on the server"; fi
sudo install -o ops -g ops -m 0600 "$keys/rsa.pub" /home/ops/.ssh/authorized_keys2
if ops_login rsa; then fail "sshd still reads authorized_keys2"; fi
sudo rm /home/ops/.ssh/authorized_keys2

echo "OK"
