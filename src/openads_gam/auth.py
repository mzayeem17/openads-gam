"""OAuth 2.0 access tokens for a Google service account (two-legged JWT bearer flow).

The JWT is signed with Google's ``google-auth`` library and exchanged at the key file's
``token_uri`` with httpx. Tokens are cached per scope set and refreshed 5 minutes early.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
from openads_core.connectors.base import ConnectorError

# Ad Manager REST (reports need the full scope: running a report saves a report definition).
SCOPE_ADMANAGER = "https://www.googleapis.com/auth/admanager"
# Ad Manager SOAP (ForecastService).
SCOPE_SOAP = "https://www.googleapis.com/auth/dfp"
DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"


class ServiceAccountTokens:
    """Callable ``tokens(scopes) -> access token`` for one service-account key file."""

    def __init__(
        self,
        key_file: str | Path | None = None,
        key_info: dict[str, Any] | None = None,
        client: httpx.Client | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if key_info is None:
            if not key_file:
                raise ConnectorError("GAM needs GAM_SERVICE_ACCOUNT_KEY (path to the JSON key)")
            path = Path(key_file).expanduser()
            if not path.is_file():
                raise ConnectorError(f"GAM service account key not found: {path}")
            key_info = json.loads(path.read_text(encoding="utf-8"))
        for field in ("client_email", "private_key"):
            if not key_info.get(field):
                raise ConnectorError(f"service account key is missing {field!r}")
        self.email = str(key_info["client_email"])
        self._info = key_info
        self._http = client or httpx.Client(timeout=30.0)
        self._clock = clock
        self._tokens: dict[tuple[str, ...], tuple[str, float]] = {}
        self._lock = threading.Lock()

    def _assertion(self, scopes: tuple[str, ...], token_uri: str) -> str:
        from google.auth import crypt, jwt

        signer = crypt.RSASigner.from_service_account_info(self._info)  # type: ignore[no-untyped-call]
        now = int(self._clock())
        payload = {
            "iss": self.email,
            "scope": " ".join(scopes),
            "aud": token_uri,
            "iat": now,
            "exp": now + 3600,
        }
        token = jwt.encode(signer, payload)  # type: ignore[no-untyped-call]
        return token.decode() if isinstance(token, bytes) else str(token)

    def __call__(self, scopes: tuple[str, ...] = (SCOPE_ADMANAGER,)) -> str:
        key = tuple(sorted(scopes))
        with self._lock:
            hit = self._tokens.get(key)
            if hit and self._clock() < hit[1] - 300:
                return hit[0]
            token_uri = str(self._info.get("token_uri") or DEFAULT_TOKEN_URI)
            resp = self._http.post(
                token_uri,
                data={
                    "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                    "assertion": self._assertion(key, token_uri),
                },
            )
            if resp.status_code != 200:
                raise ConnectorError(
                    f"Google OAuth token request failed (HTTP {resp.status_code}): "
                    f"{resp.text[:200]}"
                )
            body = resp.json()
            token = str(body["access_token"])
            self._tokens[key] = (token, self._clock() + float(body.get("expires_in", 3600)))
            return token
