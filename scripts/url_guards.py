"""URL predicates shared by listing parsers, detail fetches and the ledger."""

from __future__ import annotations

import re
from urllib.parse import urlsplit


def is_login_url(url: object) -> bool:
    """True for an SSO/CAS login endpoint, which never identifies a notice."""
    if not isinstance(url, str) or not url.strip():
        return False
    try:
        parsed = urlsplit(url.strip())
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    path = parsed.path.lower()
    if host == "sso" or host.startswith("sso."):
        return True
    return re.search(r"/cas/login(?:[/;]|$)", path) is not None
