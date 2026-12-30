#!/usr/bin/env bash
# A provider file that adds itself to AllowUsers, or keys of its own for ops, must fail
# the run instead of leaving them admitted. A drop-in rewritten by the same run must not
# restart sshd either, since it would load the refused file.
set -euo pipefail

cd "$(dirname "$0")/../.."
export ANSIBLE_CONFIG="$PWD/ansible.cfg"

planted=/etc/ssh/sshd_config.d/10-provider.conf
trap 'sudo rm -f "$planted"' EXIT
echo | sudo tee -a /etc/ssh/sshd_config.d/00-hardening.conf >/dev/null
sshd_started() {
    sudo systemctl show --property=InactiveExitTimestampMonotonic --value ssh.service
}
before="$(sshd_started)"

refuse() {
    echo "== $1"
    printf '%b\n' "$1" | sudo tee "$planted" >/dev/null
    if output="$(.venv/bin/ansible-playbook -i tests/ci/inventory playbooks/site.yml 2>&1)"; then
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
