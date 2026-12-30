#!/usr/bin/env bash
# A provider file that adds itself to AllowUsers, or keys of its own for ops, must fail
# the run instead of leaving them admitted. A drop-in rewritten by the same run must not
# restart sshd either, since it would load the refused file. The runs come from 127.0.0.2,
# so that a Match block for the operator's address differs from one for 127.0.0.1.
set -euo pipefail

cd "$(dirname "$0")/../.."
export ANSIBLE_CONFIG="$PWD/ansible.cfg"

planted=/etc/ssh/sshd_config.d/10-provider.conf
second_file=/home/ops/.ssh/authorized_keys2
trap 'sudo rm -f "$planted" "$second_file"' EXIT
from_second_address="-o BindAddress=127.0.0.2 -o ControlPath=none"
echo | sudo tee -a /etc/ssh/sshd_config.d/00-hardening.conf >/dev/null
sshd_started() {
    sudo systemctl show --property=InactiveExitTimestampMonotonic --value ssh.service
}
before="$(sshd_started)"

become="${RUNNER_TEMP:?}/ansible-ci/become.ini"
printf '[app_servers:vars]\nansible_become=True\n' > "$become"

provision() {
    echo "== $1"
    printf '%b\n' "$1" | sudo tee "$planted" >/dev/null
    .venv/bin/ansible-playbook -i tests/ci/inventory playbooks/site.yml \
        -e "ansible_ssh_common_args='$from_second_address'" "${@:2}" 2>&1
}

ops_login() {
    # shellcheck disable=SC2086  # two options, not one
    ssh $from_second_address -p 22022 -i "${RUNNER_TEMP:?}/ansible-ci/ops" -o BatchMode=yes -o IdentitiesOnly=yes \
        ops@127.0.0.1 true
}

refuse() {
    if output="$(provision "$@")"; then
        printf '%s\n' "$output"
        echo "FAIL: the run accepted this provider drop-in" >&2
        exit 1
    fi
    printf '%s\n' "$output"
    grep -q "overrides or adds to it" <<<"$output" || {
        echo "FAIL: the run failed for another reason" >&2
        exit 1
    }
    [ "$(sshd_started)" = "$before" ] || {
        echo "FAIL: sshd restarted on the configuration the run refused" >&2
        exit 1
    }
}

refuse 'AllowUsers ubuntu'
refuse 'Match User ops\n    AuthorizedKeysFile .ssh/authorized_keys .ssh/authorized_keys2'
refuse 'Match User deploy\n    AuthorizedKeysFile /etc/ssh/provider_keys'
refuse 'Match Address 127.0.0.2\n    PasswordAuthentication yes'
refuse 'Match Address 127.0.0.2\n    PasswordAuthentication yes' -i "$become"
refuse 'Match LocalPort 22022\n    PasswordAuthentication yes'
refuse 'Match LocalAddress 127.0.0.1\n    PasswordAuthentication yes'

# This address reads authorized_keys2 alone, so the file must survive the refused run,
# and the login must work on the configuration that run left behind.
sudo cp -p /home/ops/.ssh/authorized_keys "$second_file"
refuse 'Match Address 127.0.0.2\n    AuthorizedKeysFile .ssh/authorized_keys2'
sudo systemctl restart ssh.socket ssh.service
ops_login || {
    echo "FAIL: the refused run locked ops out" >&2
    exit 1
}
# While the file is still there: sshd reads nothing else for this address.
sudo rm "$planted"
sudo systemctl restart ssh.socket ssh.service
sudo rm "$second_file"

provision 'Match Address 127.0.0.2 LocalPort 22022\n    PasswordAuthentication no' -i "$become" || {
    echo "FAIL: the run refused a block that changes nothing" >&2
    exit 1
}

echo "OK"
