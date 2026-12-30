# The API server's body, shared by app.conf and tls.conf.example.

include /etc/nginx/conf.d/error_pages.inc;

# Refused before it costs an upstream connection.
if ($request_method !~ ^(GET|HEAD|POST|PUT|PATCH|DELETE|OPTIONS)$) {
    return 405;
}

proxy_set_header Host $host;
proxy_set_header X-Real-IP $remote_addr;
proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
proxy_set_header X-Forwarded-Proto $scheme;
proxy_set_header X-Request-ID $request_id;
proxy_http_version 1.1;
proxy_set_header Upgrade $http_upgrade;
proxy_set_header Connection $connection_upgrade;

# nginx adds these four itself (security_headers.inc). HSTS and the CSP come from the app.
proxy_hide_header X-Content-Type-Options;
proxy_hide_header X-Frame-Options;
proxy_hide_header Referrer-Policy;
proxy_hide_header Permissions-Policy;

# Retried on the next server of the upstream. Never `non_idempotent`: a POST that reached
# the app is not sent twice. The app is on the same bridge network, so 5s means it is gone.
proxy_next_upstream error timeout;
proxy_connect_timeout 5s;

# The flood limits sit in the locations, so /ready/ and /health/ stay out of them.
location / {
    limit_req zone=api_requests burst=400 nodelay;
    limit_conn api_connections 200;
    proxy_pass http://app_service_upstream;
}

# A budget of its own: a monitor behind a busy client's address still gets its answer.
location = /live/ {
    limit_req zone=liveness_requests burst=20 nodelay;
    proxy_pass http://app_service_upstream;
}

# Each call costs a Postgres query and a Redis ping, so private networks only. The gateways
# of app-network (infra/docker-compose.yml) are denied first: connections from the internet
# that Docker proxies come from them. On the box itself:
# `docker compose exec app wget -qO- http://127.0.0.1:8001/ready/`.
location ~ ^/(health|ready)/$ {
    allow 127.0.0.1;
    allow ::1;
    deny 172.30.0.1;
    deny fd2b:584c:9394::1;
    allow 10.0.0.0/8;
    allow 172.16.0.0/12;
    allow 192.168.0.0/16;
    allow fc00::/7;
    deny all;
    proxy_pass http://app_service_upstream;
}
