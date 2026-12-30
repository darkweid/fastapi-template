from urllib.parse import urlencode


def build_public_url(base_url: str, path: str, **query: str) -> str:
    """The caller names the base URL: no request header may reach a mailed link."""
    url = f"{base_url.rstrip('/')}/{path.lstrip('/')}"
    if query:
        url = f"{url}?{urlencode(query)}"
    return url
