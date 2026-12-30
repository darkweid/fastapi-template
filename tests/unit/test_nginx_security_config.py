from ipaddress import ip_address, ip_network
from pathlib import Path
import re

import yaml

from src.core.errors.codes import ErrorCode
from src.core.middleware import BASE_SECURITY_HEADERS

PROJECT_ROOT = Path(__file__).resolve().parents[2]
NGINX_DIR = PROJECT_ROOT / "infra/nginx"
SERVER_CONFIGS = ("app.conf", "tls.conf.example")


def _read(name: str) -> str:
    return (NGINX_DIR / name).read_text(encoding="utf-8")


SECURITY_HEADERS_INCLUDE = "include /etc/nginx/conf.d/security_headers.inc;"


def test_nginx_app_config_includes_security_headers_and_body_limit() -> None:
    app_conf = _read("app.conf")
    headers = _read("security_headers.inc")

    assert "server_tokens off;" in app_conf
    assert "client_max_body_size 20m;" in app_conf
    assert 'add_header X-Content-Type-Options "nosniff" always;' in headers
    assert 'add_header X-Frame-Options "DENY" always;' in headers
    assert "add_header Content-Security-Policy" not in headers
    assert (
        'add_header Referrer-Policy "strict-origin-when-cross-origin" always;'
    ) in headers
    assert (
        "add_header Permissions-Policy "
        '"camera=(), microphone=(), geolocation=()" always;'
    ) in headers


def test_every_server_block_includes_the_security_headers() -> None:
    """The headers live in one file so no server can drift from the others;
    a server that stops including it answers without them."""
    for name in SERVER_CONFIGS:
        conf = _read(name)
        assert "add_header" not in conf, name
        for block in _server_blocks(conf):
            assert SECURITY_HEADERS_INCLUDE in block, (name, block)


def test_every_server_logs_without_the_query_string() -> None:
    """A server that names no log inherits the image's, which prints the whole
    request line and the Referer: one-time tokens travel in both."""
    log_format = re.search(r"^log_format app ([^;]+);", _read("access_log.conf"), re.M)

    assert log_format is not None
    # nginx loads the files by name and refuses a format declared after its use.
    assert min(path.name for path in NGINX_DIR.glob("*.conf")) == "access_log.conf"
    variables = set(re.findall(r"\$(\w+)", log_format[1]))
    assert {"request_id", "request_method", "uri"} <= variables
    assert not variables & {"request", "request_uri", "args", "http_referer"}
    for name in SERVER_CONFIGS:
        for block in _server_blocks(_read(name)):
            assert "access_log /var/log/nginx/access.log app;" in block, (name, block)


def test_every_error_location_includes_the_security_headers() -> None:
    """A location declaring add_header of its own drops every add_header of
    the server around it, and each error page adds CORS headers - so without
    the include here the JSON error answers carry no security headers."""
    locations = _location_blocks(_read("error_pages.inc"))

    assert locations
    for location in locations:
        assert "add_header" in location
        assert SECURITY_HEADERS_INCLUDE in location, location


def test_no_nginx_config_sets_strict_transport_security() -> None:
    """
    HSTS has exactly one source, the application middleware. A second header with a
    different max-age or preload flag contradicts the first, and the browser resolves
    that by whichever arrived first - so how long clients stay pinned to HTTPS would
    come down to header ordering.
    """
    assert "Strict-Transport-Security" in BASE_SECURITY_HEADERS

    for conf in NGINX_DIR.iterdir():
        assert "add_header Strict-Transport-Security" not in conf.read_text(
            encoding="utf-8"
        ), f"{conf.name} sets HSTS, which the application already sends"


def test_proxied_responses_carry_each_nginx_security_header_once() -> None:
    """nginx adds these headers to every answer and the app sets them as well,
    so a header nginx adds without hiding the upstream copy reaches the client
    twice. HSTS and the per-path CSP come from the app alone and must pass."""
    added = set(re.findall(r"^add_header (\S+) ", _read("security_headers.inc"), re.M))
    proxy_inc = _read("proxy.inc")
    hidden = set(re.findall(r"^proxy_hide_header (\S+);$", proxy_inc, re.M))

    assert added
    assert added <= set(BASE_SECURITY_HEADERS)
    assert hidden == added
    # A location declaring its own proxy_hide_header or add_header drops the
    # server-level ones it would otherwise inherit.
    for location in _location_blocks(proxy_inc):
        assert "proxy_hide_header" not in location, location
        assert "add_header" not in location, location


def test_the_plain_http_and_tls_servers_share_one_proxy_body() -> None:
    """
    The proxy body lives in proxy.inc so the two servers cannot drift apart; a
    location block copied into either file is the drift this guards against.
    """
    include_line = "include /etc/nginx/conf.d/proxy.inc;"

    for name in ("app.conf", "tls.conf.example"):
        conf = _read(name)
        assert include_line in conf
        assert "location /" not in conf.replace(
            "location /.well-known/acme-challenge/", ""
        ).replace("location / {\n        return 301", "").replace(
            "location / {\n        return 444", ""
        )

    proxy_inc = _read("proxy.inc")
    assert "proxy_set_header X-Forwarded-Proto $scheme;" in proxy_inc
    assert "proxy_set_header Connection $connection_upgrade;" in proxy_inc
    assert re.search(r"^    ''\s+'';$", _read("main.conf"), re.M)


def _server_blocks(conf: str) -> list[str]:
    """Top-level `server { ... }` bodies, found by brace depth."""
    return _blocks(conf, r"^server \{")


def _location_blocks(conf: str) -> list[str]:
    """Top-level `location ... { ... }` bodies, found by brace depth."""
    return _blocks(conf, r"^location [^{]*\{")


def _blocks(conf: str, opening: str) -> list[str]:
    blocks = []
    for match in re.finditer(opening, conf, flags=re.MULTILINE):
        depth, index = 0, match.end() - 1
        while True:
            if conf[index] == "{":
                depth += 1
            elif conf[index] == "}":
                depth -= 1
                if depth == 0:
                    break
            index += 1
        blocks.append(conf[match.end() : index])
    return blocks


def test_every_nginx_error_code_is_a_registered_error_code() -> None:
    """The frontend localizes by `code`, and ErrorCode is the registry it is
    built from; a code only nginx emits must still be listed there."""
    codes = set(re.findall(r'"code":"([a-z_]+)"', _read("error_pages.inc")))

    assert codes
    assert codes <= {member.value for member in ErrorCode}


def test_errors_raised_while_parsing_the_request_line_use_uri_error_pages() -> None:
    """A malformed request line (`/%00`) or an overlong URI is refused before
    the request has a URI, and nginx cannot jump to a named location from
    there: it answers its own HTML 500 instead of the JSON page."""
    error_pages = _read("error_pages.inc")

    for status in ("400", "414"):
        directive = re.search(rf"^error_page {status}\b.*;$", error_pages, re.M)
        assert directive is not None, status
        assert "@" not in directive.group(0), directive.group(0)


def test_unknown_hosts_are_dropped_by_a_default_server() -> None:
    """The app answers only for configured names: a forged Host never reaches
    it, and nothing nginx builds (a redirect, a page) reflects that Host."""
    for name in SERVER_CONFIGS:
        blocks = _server_blocks(_read(name))
        defaults = [block for block in blocks if "default_server" in block]
        http_default = next(block for block in defaults if "listen 80 " in block)

        assert "return 444;" in http_default, name
        assert "include /etc/nginx/conf.d/error_pages.inc;" in http_default, name
        for block in blocks:
            if "default_server" not in block:
                assert "server_name _;" not in block, name
                assert "$host" not in block.replace("proxy_set_header Host $host", "")

    tls_default = next(
        block
        for block in _server_blocks(_read("tls.conf.example"))
        if "listen 443 ssl default_server" in block
    )
    assert "ssl_reject_handshake on;" in tls_default


def test_the_api_vhost_refuses_methods_outside_the_api_set() -> None:
    proxy_inc = _read("proxy.inc")

    assert "include /etc/nginx/conf.d/error_pages.inc;" in proxy_inc
    assert (
        "if ($request_method !~ ^(GET|HEAD|POST|PUT|PATCH|DELETE|OPTIONS)$)"
        in proxy_inc
    )


def test_every_file_the_configs_include_is_in_the_mounted_directory() -> None:
    """infra/nginx is mounted as /etc/nginx/conf.d, so an include path outside
    it names a file the container does not have."""
    for name in ("app.conf", "tls.conf.example", "proxy.inc", "error_pages.inc"):
        for included in re.findall(r"include /etc/nginx/conf\.d/(\S+);", _read(name)):
            assert (NGINX_DIR / included).is_file(), included


def _probe_location() -> str:
    proxy_inc = _read("proxy.inc")
    match = re.search(r"^location ~ \^/\(health\|ready\)/\$ \{", proxy_inc, re.M)
    assert match is not None
    return _blocks(proxy_inc[match.start() :], r"^location [^{]*\{")[0]


def _access_rules(location: str) -> list[str]:
    return re.findall(r"^\s*((?:allow|deny) \S+);$", location, re.M)


def test_only_the_liveness_probe_is_public() -> None:
    """/ready/ and /health/ each run a Postgres query and a Redis ping and log
    a warning per call in an outage; open to the internet they are an
    unthrottled way to load both and flood the log."""
    rules = _access_rules(_probe_location())

    assert rules[-1] == "deny all"
    assert {"allow 127.0.0.1", "allow ::1", "allow 10.0.0.0/8"} <= set(rules)
    assert "live" not in _probe_location()


PRIVATE_IPV4_RANGES = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")


def test_probe_rules_deny_the_app_network_gateway_before_private_ranges() -> None:
    """Docker forwards published-port connections it proxies, every IPv6
    client included, from the app-network gateway - a private address that the
    private-range allow covering it would otherwise let in, internet clients
    and all. Whichever range a fork's subnet sits in, the deny comes first."""
    compose = yaml.safe_load(
        (PROJECT_ROOT / "infra/docker-compose.yml").read_text(encoding="utf-8")
    )
    gateway = compose["networks"]["app-network"]["ipam"]["config"][0]["gateway"]
    covering = next(
        network
        for network in PRIVATE_IPV4_RANGES
        if ip_address(gateway) in ip_network(network)
    )
    rules = _access_rules(_probe_location())

    assert rules.index(f"deny {gateway}") < rules.index(f"allow {covering}")


def test_a_denied_probe_answers_the_json_404_of_a_missing_route() -> None:
    error_pages = _read("error_pages.inc")

    assert "error_page 403 = @error_not_found;" in error_pages
    not_found = next(
        location
        for location in _location_blocks(error_pages)
        if "return 404" in location
    )
    assert '{"code":"not_found","message":"Not Found"}' in not_found
