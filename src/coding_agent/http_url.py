"""Provider root URLs and operator-safe HTTP redirect diagnostics."""

from urllib.parse import urljoin, urlsplit


def canonical_http_root(
    raw: str,
    subject: str,
    *,
    include_detail: bool = True,
    allow_http: bool = False,
    http_refusal_hint: str = "",
) -> str:
    """Normalize a provider root, keeping custom ports and path prefixes."""
    try:
        parts = urlsplit(raw)
    except ValueError as exc:
        if include_detail:
            raise ValueError(f"{subject} does not parse: {exc}") from exc
        raise ValueError(f"{subject} does not parse") from None

    scheme = parts.scheme
    if scheme != "https" and not (scheme == "http" and allow_http):
        hint = http_refusal_hint if scheme == "http" else ""
        raise ValueError(f"{subject} must use 'https'{hint}")
    if parts.username or parts.password:
        raise ValueError(f"{subject} must not include userinfo")
    host = parts.hostname
    if not host:
        raise ValueError(f"{subject} must include a host")
    try:
        port = parts.port
    except ValueError as exc:
        if include_detail:
            raise ValueError(f"{subject} has a bad port: {exc}") from None
        raise ValueError(f"{subject} has a bad port") from None
    if parts.query:
        raise ValueError(f"{subject} must not include a query")
    if parts.fragment:
        raise ValueError(f"{subject} must not include a fragment")

    host = f"[{host.lower()}]" if ":" in host else host.lower()
    authority = host if port is None else f"{host}:{port}"
    return f"{scheme}://{authority}{parts.path.rstrip('/')}"


def is_http_redirect(status: int, location: str) -> bool:
    return status in (301, 302, 303, 307, 308) or (
        300 <= status < 400 and status != 304 and bool(location)
    )


def redirect_destination(location: str, request_url: str) -> str:
    """Display only the destination scheme and host, including for relative URLs."""
    if location:
        try:
            target = urlsplit(urljoin(request_url, location))
            host = target.hostname
        except ValueError:
            pass
        else:
            if target.scheme and host:
                host = f"[{host}]" if ":" in host else host
                return f"{target.scheme}://{host}"
    return "an unspecified destination"
