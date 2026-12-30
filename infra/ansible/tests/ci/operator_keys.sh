#!/usr/bin/env bash
# Replacing the operators' keys. A list this machine's key is not on, or is on with
# options or a type that the server refuses, must fail the run and change nothing; the
# keys change only after a login that a listed key alone let through.
set -euo pipefail

cd "$(dirname "$0")/../.."
export ANSIBLE_CONFIG="$PWD/ansible.cfg"
keys="${RUNNER_TEMP:?}/ansible-ci"
planted=/etc/ssh/sshd_config.d/10-planted.conf
second_path=/etc/ssh/keys.d
listed_keys=/home/ops/.ssh/ops-listed-keys
trap 'sudo rm -rf "$planted" "$second_path"' EXIT
ssh-keygen -q -t rsa -b 3072 -N '' -C ci-rsa -f "$keys/rsa"

fail() {
    echo "FAIL: $*" >&2
    exit 1
}

# The run comes from 127.0.0.2, which only a check of the operator's own address sees.
# Without ControlPath=none it would reuse the last run's connection from 127.0.0.1.
from_second_address="-o BindAddress=127.0.0.2 -o ControlPath=none"

provision_with() {
    local login="$1" listed="$2" options="${3:-}"
    .venv/bin/ansible-playbook -i tests/ci/inventory playbooks/site.yml \
        -e "ansible_ssh_private_key_file=$keys/$login" \
        -e "ansible_ssh_extra_args='-i $keys/rsa'" \
        -e "ansible_ssh_common_args='${common_args:-}'" \
        ${extra_var:+-e "$extra_var"} \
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
    if sudo test -e "$listed_keys" || sudo test -L "$listed_keys"; then fail "the refused run left $listed_keys behind"; fi
}

ops_login() {
    ssh -p "${port:-22022}" -i "$keys/$1" -o BatchMode=yes -o IdentitiesOnly=yes ops@127.0.0.1 true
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
echo "== the same setting in a Match block for the operator's address and this server's own"
printf 'Match Address 127.0.0.2 LocalAddress 127.0.0.1 LocalPort 22022\n    PubkeyAcceptedAlgorithms ssh-ed25519\n' |
    sudo tee "$planted" >/dev/null
common_args="$from_second_address" refuse ops rsa

echo "== a server whose sshd settings cannot be read"
echo "NoSuchKeyword yes" | sudo tee "$planted" >/dev/null
refused_with="Bad configuration option" refuse ops ops2
sudo rm -f "$planted"

echo "== authorized_keys is a link to a file of another account"
ssh_dir=/home/ops/.ssh
sudo install -m 0644 "$keys/ops.pub" "$ssh_dir/authorized_keys2"
sudo mv "$ssh_dir/authorized_keys" "$ssh_dir/authorized_keys.ci"
sudo ln -s authorized_keys2 "$ssh_dir/authorized_keys"
refused_with="is a symbolic link" refuse ops ops
sudo mv -T "$ssh_dir/authorized_keys.ci" "$ssh_dir/authorized_keys"
sudo rm "$ssh_dir/authorized_keys2"

for account in ops deploy; do
    echo "== the .ssh of $account is a link"
    sudo mv "/home/$account/.ssh" "/home/$account/.ssh.ci"
    sudo ln -s .ssh.ci "/home/$account/.ssh"
    refused_with="~$account/.ssh is a symbolic link" refuse ops ops
    sudo rm "/home/$account/.ssh"
    sudo mv "/home/$account/.ssh.ci" "/home/$account/.ssh"
done

# A move logs in on the old port until sshd listens on the new one, so a listed key that
# either port refuses can leave no way in.
moving="sshd_port=22023 bootstrap_port=22022"
for port_with_block in 22023 22022; do
    echo "== a port move, with a listed key that $port_with_block does not accept"
    printf 'Match LocalPort %s\n    PubkeyAcceptedAlgorithms ssh-ed25519\n' "$port_with_block" | sudo tee "$planted" >/dev/null
    extra_var="$moving" refuse ops rsa
done
sudo rm "$planted"

echo "== a list with the operator on it, in a port move, and a % in the ssh arguments"
extra_var="$moving" common_args="-o ControlPath=$keys/cm-%C" provision_with ops2 ops2
port=22023 ops_login ops2 || fail "ops cannot log in on the new port"
extra_var="sshd_port=22022 bootstrap_port=22023" provision_with ops2 ops2
ops_login ops2 || fail "ops cannot log in with the listed key"
if ops_login ops; then fail "a key that left the list still logs in"; fi

# Extra vars beat every task, so sudo hides the address there. No check may be skipped,
# not even for a list that changes nothing.
echo "== ansible_become as an extra var"
extra_var="ansible_become=true" refused_with="address this run comes from is unknown" refuse ops2 ops2

echo "== the operator's own key in authorized_keys2 alone, on a server that still reads it"
sudo sed -i '/^AuthorizedKeysFile/d' /etc/ssh/sshd_config.d/00-hardening.conf
sudo systemctl restart ssh.socket ssh.service
sudo install -o ops -g ops -m 0600 "$keys/rsa.pub" /home/ops/.ssh/authorized_keys2
refuse rsa ops2

# sshd ignores every file under a home that others can write to, so the key works from
# the second path only, which the run closes. The planted link leads the test login to
# that path as well, unless the run removes it first.
echo "== a listed key in a second path, and a home directory open to everyone"
echo 'AuthorizedKeysFile .ssh/authorized_keys /etc/ssh/keys.d/%u' | sudo tee "$planted" >/dev/null
sudo install -D -m 0644 "$keys/ops2.pub" "$second_path/ops"
home_mode="$(stat -c %a /home/ops)"
sudo chmod 0777 /home/ops
sudo systemctl restart ssh.socket ssh.service
ops_login ops2 || fail "sshd does not read the second path"
sudo ln -s "$second_path/ops" "$listed_keys"
refuse ops2 ops2
sudo chmod "$home_mode" /home/ops

# The list names the keys the file already holds, so only the file itself is wrong.
echo "== an authorized_keys that cannot be replaced, and a listed key in the second path"
sudo chattr +i "$ssh_dir/authorized_keys"
refused_with="Operation not permitted" refuse ops2 ops2
sudo chattr -i "$ssh_dir/authorized_keys"

for state in "root 600" "ops 666"; do
    echo "== an authorized_keys that sshd ignores ($state), and a listed key in the second path"
    for account in ops deploy; do
        sudo chown "${state% *}:" "/home/$account/.ssh/authorized_keys"
        sudo chmod "${state#* }" "/home/$account/.ssh/authorized_keys"
    done
    sudo sed -i '/^AuthorizedKeysFile/d' /etc/ssh/sshd_config.d/00-hardening.conf
    sudo systemctl restart ssh.socket ssh.service
    provision_with ops2 ops2
    ops_login ops2 || fail "sshd refuses the authorized_keys the run left"
    for account in ops deploy; do
        [ "$(sudo stat -c '%U %a' "/home/$account/.ssh/authorized_keys")" = "$account 600" ] ||
            fail "sshd still ignores the authorized_keys of $account"
    done
done
sudo rm -r "$planted" "$second_path"
sudo systemctl restart ssh.socket ssh.service

echo "== and back to both keys, with this machine's key in ansible_ssh_extra_args alone"
.venv/bin/ansible-playbook -i tests/ci/inventory playbooks/site.yml \
    -e ansible_ssh_private_key_file= -e "ansible_ssh_extra_args='-i $keys/ops2'"
ops_login ops || fail "ops cannot log in with a key added back"
ops_login ops2 || fail "ops lost a key that is still listed"
if ops_login rsa; then fail "sshd still reads authorized_keys2"; fi

# A shared connection would keep the old home directory, so every task opens its own.
echo "== a change of the list, with home directories outside /home"
for account in ops deploy; do
    sudo mv "/home/$account" "/srv/$account"
    sudo sed -i "s#:/home/$account:#:/srv/$account:#" /etc/passwd
done
common_args="-o ControlPath=none" provision_with ops ops
ops_login ops || fail "ops cannot log in with the listed key"
for account in ops deploy; do
    if sudo test -e "/home/$account"; then fail "the run created /home/$account"; fi
    sudo mv "/srv/$account" "/home/$account"
    sudo sed -i "s#:/srv/$account:#:/home/$account:#" /etc/passwd
done

# The inventory names this machine's key through a template, and may set become itself.
echo "== a change of the list with the key the inventory names"
printf '[app_servers:vars]\nansible_become=True\n' > "$keys/become.ini"
.venv/bin/ansible-playbook -i tests/ci/inventory -i "$keys/become.ini" playbooks/site.yml
ops_login ops2 || fail "the listed key was not added back"

echo "== no key for deploy, on a server where deploy never had one"
sudo rm /home/deploy/.ssh/authorized_keys
.venv/bin/ansible-playbook -i tests/ci/inventory playbooks/site.yml -e '{"users_deploy_authorized_keys": []}'
.venv/bin/ansible-playbook -i tests/ci/inventory playbooks/site.yml

echo "== an authorized_keys2 that sshd no longer reads changes nothing"
sudo test -e /home/ops/.ssh/authorized_keys2 || fail "the run deleted authorized_keys2"
tests/ci/idempotence.sh
sudo rm /home/ops/.ssh/authorized_keys2

echo "OK"
