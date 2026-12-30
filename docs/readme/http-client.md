# Outgoing HTTP

Every call to a third-party API goes through `HttpClient` (`src/core/http/client.py`). Never open an `aiohttp.ClientSession` of your own, and never one per call: a session per request pays a TLS handshake each time, which is most of a short call's latency.

## Building a provider client

The provider client takes an `HttpRequester` and knows only its own API. Its factory builds the `HttpClient` once per process - cache it, or every call opens a pool of its own (the process logs a warning at every 50th open client):

```python
@lru_cache
def get_payments_client() -> PaymentsClient:
    payments_config = config.payments
    return PaymentsClient(
        http=HttpClient(
            name="payments",
            base_url=payments_config.PAYMENTS_BASE_URL,
            user_agent=get_user_agent(),
            headers={"Authorization": f"Bearer {payments_config.PAYMENTS_TOKEN}"},
            timeout=HttpTimeout(total_seconds=payments_config.PAYMENTS_TIMEOUT_SECONDS),
            retry=RETRY_CONNECT_ONLY,
        )
    )
```

and calls it with an operation name, which is what logs and errors show:

```python
response = await self._http.request("POST", "/payments", operation="payments.create", json=body)
if is_permanent_failure(response.status): ...
```

- **`base_url`** is an `http(s)` origin with an optional path prefix, no `?` or `#`; anything else raises `ValueError` when the client is built. `path` starts with `/` and is appended to it. A `.` or `..` segment, percent-encoded, after a backslash or before a `;` too, raises `ValueError`: an id put into the path could otherwise leave the prefix. Quote such a value with `quote(value, safe="")`. That leaves `.` and `..` as they are, so an id that may be one of them is validated first, or the call raises.
- **`User-Agent`** is required and is set on the client only (`user_agent=`); one in `headers`, of the client or of a request, raises `ValueError`. `get_user_agent()` returns `HTTP_USER_AGENT`, or `<project-name>/<VERSION>` when that is blank. WAFs often refuse the library default.
- **Body.** `json=` sends JSON, `data=` a form (a mapping) or raw `bytes`/`str`; not both. `json=None` sends no body, so a JSON `null` body goes as `data=b"null"` with its `Content-Type`. Multipart and streamed uploads are not supported. `params=` takes a mapping or a list of pairs, the list for a repeated key (`[("id", 1), ("id", 2)]`); a value is a `str` or an `int`, never a `bool` (write `"true"` as the API spells it).
- **The body** is read before `request` returns and capped at `HttpLimits.max_response_bytes` of decoded bytes while it streams; the `Content-Length` header is not trusted either way. `response.text()` decodes with the declared charset, UTF-8 otherwise.
- **A status never raises.** The caller reads it: `response.ok`, `is_permanent_failure(status)`, `response.json_or_none()` for a body that may be an HTML error page.
- **Cookies are not kept.** A `Set-Cookie` of an answer is readable in `response.headers` and is never sent back by itself, because one session serves every user of the process. An API that needs a cookie gets it in `headers=`.
- **Redirects are not followed.** A 3xx comes back as a status: following it would re-send the body and any custom key header to the host the `Location` names.
- **`HttpTransportError` means no status came back.** `str(error)` is `<operation>: <exception class>` and never the URL, so a token in a path stays out of logs and Sentry; the answer to an API client names neither, as for every `InfrastructureException`. `request_sent` is False only when nothing was written to a connection - a refused connection, a DNS or TLS failure, a deadline spent waiting for a pooled connection - so repeating it cannot duplicate anything. `transient` is False for a TLS failure (a certificate, a broken handshake), a malformed URL or host name (`InvalidHost`), an address refused by `public_addresses_only` and an answer over the size cap; `is_transient(error)` is that classification for a caller that sorts aiohttp errors of its own.
- **Closing.** Every client opened in the process is closed by `close_http_clients()` at API and worker shutdown, so an integration has no shutdown hook of its own. A session belongs to the event loop that opened it: using the client from another running loop while that session is open raises `RuntimeError`; a session whose loop has already closed is dropped with a warning and a new one opened; a client used after the hook opens a new session. Closing works from anywhere a running loop can reach the owner: on the owner itself, through `run_coroutine_threadsafe` when the owner runs in another thread; a close while the owner sits idle raises `RuntimeError` and leaves the client open for its own loop to close.

## A URL a user supplies

A webhook address or an import link comes from a user, and may name this server, the Docker network or the cloud's metadata service. Build its client with `public_addresses_only=True`:

```python
url = URL(webhook.url)
client = HttpClient(
    name="webhooks",
    base_url=str(url.origin()),
    user_agent=get_user_agent(),
    public_addresses_only=True,
)
try:
    response = await client.request("POST", url.raw_path_qs, operation="webhook.send", json=event)
finally:
    await client.aclose()
```

- Each address is checked right before the connection to it: every DNS answer, an IP literal in any spelling, an IPv4 address inside an IPv6 one. The connection goes to the address that was checked, with the name kept in `Host` and in the TLS handshake, so a later DNS answer changes nothing. A name with public and internal answers is reached on the public ones only.
- A refusal is an `HttpTransportError` whose `reason` is `NonPublicAddress host=<host>`, with `transient=False`. It names the host and never the address.
- A redirect is not followed. To follow one, build a client for the new address the same way and send it no secret header.
- The server's own public address counts as public, so such a URL reaches whatever this server publishes, from its own address. A published service must not trust a caller for coming from there.
- `ValueError` means the URL has no `http(s)` scheme or host, a host name DNS cannot carry (an empty label, or one over 63 characters), or a `..` segment: check the URL when it is saved.
- Leave it off for the integrations you configure: a service on a private address is legitimate there.

This client is per URL, so it is closed after use. Everything else keeps one client per process.

## WebSocket streams

A provider that pushes events over a WebSocket is reached through the same client, so the stream carries the client's `base_url`, headers and `User-Agent` and shares its session:

```python
stream = await self._http.ws_connect(
    "/events", operation="telephony.events", params={"app": "calls"}
)
async for message in stream: ...
```

- **Timeouts.** The client's `HttpTimeout` bounds the handshake only. The open stream has no read deadline and is not ended by `total_seconds`, so a client whose requests are capped at a few seconds can hold a stream for hours. Liveness is the heartbeat: after `heartbeat_seconds` (20 by default) without incoming data a ping goes out, and no pong within half that closes the stream, so a silent dead peer is noticed within about 1.5 x `heartbeat_seconds`. Closing waits at most `WS_CLOSE_SECONDS` for the peer's close frame.
- **A failed handshake raises `HttpTransportError`**, a refused upgrade included, since there is no stream to hand back. A refusal reads `<operation>: WSServerHandshakeError status=<status>`, never the URL or the body; `transient` is True for a refused connection and for a status `RETRY_IDEMPOTENT` would repeat (408, 429, 500, 502, 503, 504), False otherwise, a 401 among them.
- **Redirects are not followed** here either: a 3xx to the upgrade raises `HttpTransportError` with `<operation>: Redirect status=<status>` and `transient=False`, and nothing is sent to the `Location` host.
- **Message size.** A message over `HttpLimits.max_response_bytes` closes the stream with code 1009 (`MESSAGE_TOO_BIG`); the caller's `receive()` gets a `WSMsgType.ERROR` message and the stream is closed.
- **No retry policy applies.** A caller that keeps a stream reconnects on its own schedule.
- **Closing.** The caller closes the stream when it is done; `close_http_clients()` closes the session and with it any stream still open. `FakeHttpClient` has no WebSocket side: test a stream against `aiohttp.test_utils.TestServer`.

## Choosing a retry policy

| Policy | Repeats | Use for |
|---|---|---|
| `None` (default) | nothing | calls whose caller retries (a taskiq task with `retry_on_error`, a batch loop) |
| `RETRY_CONNECT_ONLY` | exchanges that never reached the server | any method, POST included |
| `RETRY_IDEMPOTENT` | network errors and 408/429/500/502/503/504, honouring `Retry-After` | GET, PUT, DELETE |
| `replace(RETRY_IDEMPOTENT, allow_non_idempotent=True)` | the same, for POST | only an API that deduplicates by an idempotency key |

A policy that may repeat a sent request refuses a non-idempotent method with `ValueError` before anything is sent. Pass `retry=` per request to override the client's policy, and `retry=None` to switch it off.

Below any policy, aiohttp itself resends a request of an idempotent method once when its connection drops (`ServerDisconnectedError`, `ClientOSError`), the RFC 9112 allowance for a keep-alive connection the server closed. That resend is the library's, not the policy's: `None` does not switch it off, and it is never applied to POST or PATCH.

## Testing

`tests/fakes/http.py` has `FakeHttpClient`: hand it to the provider client, queue `fake_response(...)` answers or exceptions, and assert on `requests`. It refuses what the real client refuses - a relative path or a `..` segment, a `User-Agent` in `headers`, a repeating policy on a non-idempotent method, both `json` and `data`, a `bool` query value; build it with the factory's policy (`FakeHttpClient(retry=...)`) so that choice is checked too. The policy is validated, not executed: the fake answers each call once, and records the per-request `retry` and `timeout` it was given.

Unit tests close every client after each test (`tests/unit/conftest.py`), so a client cached across tests reopens in the next test's loop.
