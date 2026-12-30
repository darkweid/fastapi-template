# Included by every server. nginx answers these errors itself, and its HTML pages would break
# the {"code","message"} contract. 494: oversized headers. 421: a Host other than the TLS
# name of the connection.

# 400 and 414 are raised while the request line is parsed, when nginx cannot jump to a named
# location and would answer its own HTML 500. Their locations are not `internal`, which
# would answer a direct request with an HTML 404.
error_page 400 494 /__nginx_error/bad_request;
error_page 403 = @error_not_found;
error_page 405 = @error_method_not_allowed;
error_page 413 = @error_payload_too_large;
error_page 414 /__nginx_error/uri_too_long;
error_page 421 = @error_misdirected_request;
error_page 429 = @error_rate_limited;
error_page 502 = @error_bad_gateway;
error_page 504 = @error_gateway_timeout;

location = /__nginx_error/bad_request {
    include /etc/nginx/conf.d/error_headers.inc;
    return 400 '{"code":"bad_request","message":"The request is malformed"}';
}

# 403 comes only from the access rules of the probes (proxy.inc), whose existence stays
# hidden behind the app's own 404.
location @error_not_found {
    include /etc/nginx/conf.d/error_headers.inc;
    return 404 '{"code":"not_found","message":"Not Found"}';
}

location @error_method_not_allowed {
    include /etc/nginx/conf.d/error_headers.inc;
    add_header Allow "GET, HEAD, POST, PUT, PATCH, DELETE, OPTIONS" always;
    return 405 '{"code":"method_not_allowed","message":"Method not allowed"}';
}

location @error_payload_too_large {
    include /etc/nginx/conf.d/error_headers.inc;
    return 413 '{"code":"payload_too_large","message":"Request body exceeds the maximum allowed size"}';
}

location = /__nginx_error/uri_too_long {
    include /etc/nginx/conf.d/error_headers.inc;
    return 414 '{"code":"uri_too_long","message":"Request URI is too long"}';
}

location @error_misdirected_request {
    include /etc/nginx/conf.d/error_headers.inc;
    return 421 '{"code":"misdirected_request","message":"The request was sent to the wrong host"}';
}

# One second gives a client back 100 requests (limit_req_zone in main.conf).
location @error_rate_limited {
    include /etc/nginx/conf.d/error_headers.inc;
    add_header Access-Control-Expose-Headers "Retry-After, X-Request-ID" always;
    add_header Retry-After 1 always;
    return 429 '{"code":"rate_limited","message":"Too many requests","retry_after":1}';
}

location @error_bad_gateway {
    include /etc/nginx/conf.d/error_headers.inc;
    return 502 '{"code":"bad_gateway","message":"The service is temporarily unreachable"}';
}

location @error_gateway_timeout {
    include /etc/nginx/conf.d/error_headers.inc;
    return 504 '{"code":"gateway_timeout","message":"The service took too long to respond"}';
}
