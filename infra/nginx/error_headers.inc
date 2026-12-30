default_type application/json;
include /etc/nginx/conf.d/security_headers.inc;
# Without the CORS headers a browser hides the body from a cross-origin front-end. Any
# origin is reflected: the bodies are fixed strings, and the allowlist stays in the app.
add_header Access-Control-Allow-Origin $http_origin always;
add_header Access-Control-Allow-Credentials true always;
add_header Vary Origin always;
add_header X-Request-ID $request_id always;
