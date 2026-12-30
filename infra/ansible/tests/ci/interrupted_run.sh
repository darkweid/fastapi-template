#!/usr/bin/env bash
# A run that stops between writing a configuration file and restarting its daemon leaves
# files the next run finds unchanged. That next run must restart the daemon all the
# same: sshd would otherwise go on admitting what the file already forbids. The times
# say nothing about a unit that started while the clock was ahead, so a run that writes
# a file restarts its daemon whatever they say.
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
remember_starts() {
    local unit
    for unit in "${!files[@]}"; do before[$unit]="$(started "$unit")"; done
}
require_restarts() {
    local unit
    for unit in "${!files[@]}"; do
        [ "$(started "$unit")" -gt "${before[$unit]}" ] || fail "$unit still runs with what it read before ${files[$unit]} was written"
    done
}

echo "== files newer than their daemons"
remember_starts
sudo touch "${files[@]}"
.venv/bin/ansible-playbook -i tests/ci/inventory playbooks/site.yml
require_restarts

echo "== files to rewrite, and daemons that started while the clock was ahead"
remember_starts
for file in "${files[@]}"; do echo | sudo tee -a "$file" >/dev/null; done
systemctl_stub=/usr/local/sbin/systemctl
trap 'sudo rm -f "$systemctl_stub"' EXIT
sudo tee "$systemctl_stub" >/dev/null <<'STUB'
#!/bin/sh
case "$*" in
    *"--property=InactiveExitTimestamp --value"*) echo "2100-01-01 00:00:00 UTC" ;;
    *) exec /usr/bin/systemctl "$@" ;;
esac
STUB
sudo chmod 0755 "$systemctl_stub"
.venv/bin/ansible-playbook -i tests/ci/inventory playbooks/site.yml
sudo rm -f "$systemctl_stub"
require_restarts

echo "== the run after it restarts nothing"
tests/ci/idempotence.sh
echo "OK"
