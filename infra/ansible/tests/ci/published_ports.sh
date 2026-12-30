#!/usr/bin/env bash
# The internet reaches a published port by its host port: a container listening on 80
# inside answers through 443 and not through 5050. The client sits in a network
# namespace of its own, since the host's own requests never cross FORWARD.
set -euo pipefail

name=ci-published
client4=198.51.100.2
client6=2001:db8:5050::2
host4=198.51.100.1
host6=2001:db8:5050::1

fail() {
    echo "FAIL: $*" >&2
    exit 1
}

cleanup() {
    sudo docker rm -f -v "$name" >/dev/null 2>&1 || true
    sudo docker network rm "$name" >/dev/null 2>&1 || true
    sudo ip netns pids "$name" 2>/dev/null | xargs -r sudo kill || true
    sudo ip netns del "$name" 2>/dev/null || true
}
trap cleanup EXIT

from_client() {
    sudo ip netns exec "$name" curl -s -o /dev/null --max-time 5 "$1"
}

sudo ip netns add "$name"
sudo ip link add ci-client0 type veth peer name eth0 netns "$name"
sudo ip addr add "$host4/24" dev ci-client0
sudo ip addr add "$host6/64" dev ci-client0 nodad
sudo ip link set ci-client0 up
sudo ip -n "$name" addr add "$client4/24" dev eth0
sudo ip -n "$name" addr add "$client6/64" dev eth0 nodad
sudo ip -n "$name" link set eth0 up

sudo docker network create --ipv6 --subnet 10.250.50.0/24 --subnet fd00:5050::/64 "$name" >/dev/null
sudo docker run -d --name "$name" --network "$name" -p 5050:80 -p 443:80 \
    busybox:1.37 httpd -f -p 80 >/dev/null
sudo ip netns exec "$name" python3 -m http.server 8080 --bind :: >/dev/null 2>&1 &
for _ in $(seq 1 20); do
    curl -s -o /dev/null "http://127.0.0.1:5050/" && curl -s -o /dev/null "http://$client4:8080/" && break
    sleep 0.5
done
curl -s -o /dev/null "http://127.0.0.1:5050/" || fail "the container does not serve on 5050 at all"

for address in "$host4" "[$host6]"; do
    from_client "http://$address:443/" || fail "$address:443 is public and does not answer"
    if from_client "http://$address:5050/"; then
        fail "$address:5050 is not public and answers"
    fi
done
for address in "$client4" "[$client6]"; do
    sudo docker exec "$name" wget -q -T 5 -O /dev/null "http://$address:8080/" \
        || fail "the container cannot reach $address"
done

echo "OK"
