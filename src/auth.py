"""Who may call what.

- `/wrap` is called by the messaging platform, which cannot sign a Google token, so it sends a
  shared secret in the `X-Link-Secret` header. No secret configured means the endpoint refuses.
- `/sync` is called by Cloud Scheduler with a Google-signed OIDC token. The service is public
  (people tap its links), so Cloud Run does not check that token; this module does: the
  signature, the audience (the service's own address) and the calling account.
- `/c/<token>` and `/health` need nothing.
"""
from __future__ import annotations

import hmac

from google.auth.transport import requests as google_requests
from google.oauth2 import id_token

_request = google_requests.Request()


def secret_ok(expected: str, given: str) -> bool:
    return bool(expected) and hmac.compare_digest(expected.encode("utf-8"), (given or "").encode("utf-8"))


def oidc_caller(auth_header: str, audience: str, verify=id_token.verify_oauth2_token) -> str | None:
    """The verified email of the caller, or None when the token is missing, bad or for another audience."""
    if not audience or not auth_header or not auth_header.startswith("Bearer "):
        return None
    try:
        claims = verify(auth_header[len("Bearer "):], _request, audience=audience)
    except Exception:
        return None
    if claims.get("email_verified") is not True:
        return None
    return claims.get("email")
