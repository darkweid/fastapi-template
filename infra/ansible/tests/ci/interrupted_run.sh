#!/usr/bin/env bash
# A run that stops between writing a configuration file and restarting its daemon leaves
# files the next run finds unchanged. That next run must restart the daemon all the
# same: sshd would otherwise go on admitting what the file already forbids.
set -euo pipefail

cd "$(dirname "$0")/../.."
export ANSIBLE_CONFIG="$PWD/ansible.cfg"

fail() {
    echo "FAIL: $*" >&2
    exit 1
}

started() {
    sudo systemctl show --property=InactiveExitTimestampMonotonic --value "$1"
}

declare -A files=(
    [ssh.socket]=/etc/ssh/sshd_config.d/00-hardening.conf
    [ssh.service]=/etc/ssh/sshd_config.d/00-hardening.conf
    [docker.service]=/etc/docker/daemon.json
    [docker-user-firewall.service]=/etc/default/docker-user-firewall
    [systemd-journald.service]=/etc/systemd/journald.conf.d/60-size.conf
)
[ ! -x /usr/sbin/rsyslogd ] || files[rsyslog.service]=/etc/rsyslog.d/10-docker-containers.conf

declare -A before
for unit in "${!files[@]}"; do
    before[$unit]="$(started "$unit")"
    sudo touch "${files[$unit]}"
done

.venv/bin/ansible-playbook -i tests/ci/inventory playbooks/site.yml

for unit in "${!files[@]}"; do
    [ "$(started "$unit")" -gt "${before[$unit]}" ] || fail "$unit still runs with what it read before ${files[$unit]} was written"
done

echo "== the run after it restarts nothing"
tests/ci/idempotence.sh
echo "OK"
