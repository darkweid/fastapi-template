#!/usr/bin/env bash
# Filters traffic Docker forwards to published container ports, which ufw never sees.
# Installed by infra/ansible/roles/firewall; settings in /etc/default/docker-user-firewall.
#
# No external interface is named: iptables accepts a name that does not exist, so after a
# rename such a rule would match nothing and leave every published port open.
set -euo pipefail

PUBLIC_TCP_PORTS="${PUBLIC_TCP_PORTS:-80,443}"
TRUSTED_INTERFACES="${TRUSTED_INTERFACES:-}"

rules() {
    local interface port
    echo "*filter"
    # Declaring the chain flushes it within the same restore, so the rule sets swap atomically.
    echo ":DOCKER-USER - [0:0]"
    # Replies to connections the containers opened.
    echo "-A DOCKER-USER -m conntrack --ctstate RELATED,ESTABLISHED -j RETURN"
    # Traffic from containers: the default bridge and every compose network.
    echo "-A DOCKER-USER -i docker0 -j RETURN"
    echo "-A DOCKER-USER -i br-+ -j RETURN"
    for interface in ${TRUSTED_INTERFACES//,/ }; do
        echo "-A DOCKER-USER -i ${interface} -j RETURN"
    done
    # Docker has already rewritten the destination, so only conntrack knows the host port.
    for port in ${PUBLIC_TCP_PORTS//,/ }; do
        echo "-A DOCKER-USER -p tcp -m conntrack --ctstate DNAT --ctorigdstport ${port} --ctdir ORIGINAL -j RETURN"
    done
    echo "-A DOCKER-USER -j DROP"
    # Never reached. dockerd appends `-j RETURN` at every start to a chain that has none;
    # declared here, the chain stays the same.
    echo "-A DOCKER-USER -j RETURN"
    echo "COMMIT"
}

rules | iptables-restore --noflush
rules | ip6tables-restore --noflush
