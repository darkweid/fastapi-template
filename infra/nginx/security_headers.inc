# nginx drops these in a location with an add_header of its own, so the error pages include
# this file again. The app sets the same four for a run without nginx, and proxy.inc hides
# its copies: a header added here is hidden there as well.
# No Strict-Transport-Security: the app sends it, and a second one could contradict it.
add_header X-Content-Type-Options "nosniff" always;
add_header X-Frame-Options "DENY" always;
add_header Referrer-Policy "strict-origin-when-cross-origin" always;
add_header Permissions-Policy "camera=(), microphone=(), geolocation=()" always;
