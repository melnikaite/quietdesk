"""Microsoft identity platform device-code flow helpers (SPEC.md §8: "a
per-source OAuth/device-code connect flow ... designed but not yet built").

Used by `web/app.py`'s `POST /api/sources/oauth/start` and `.../oauth/poll`
to let a Graph-based collector (`mail_graph`, `teams`) be added from the
Settings UI without ever running `scripts/auth_graph.py` by hand.

Exact request/response shapes below were verified against
https://learn.microsoft.com/en-us/entra/identity-platform/v2-oauth2-device-code
(fetched 2026-07-17), not guessed:

- `POST https://login.microsoftonline.com/{tenant}/oauth2/v2.0/devicecode`,
  form-encoded `client_id`, `scope` -> JSON `device_code`, `user_code`,
  `verification_uri`, `expires_in`, `interval`, `message`.
- `POST https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token`,
  form-encoded `grant_type=urn:ietf:params:oauth:grant-type:device_code`,
  `client_id`, `device_code` -> either a success body (`access_token`,
  `refresh_token`, `id_token`, `scope`, `expires_in`, `token_type`) or an
  error body (`error` one of `authorization_pending`, `authorization_declined`,
  `bad_verification_code`, `expired_token`).
- `id_token` is only issued if the requested `scope` included `openid`;
  `refresh_token` only if it included `offline_access` -- both are added to
  every request here (`_OIDC_SCOPES`) even though the collectors' own
  `SCOPES` lists don't mention them, because both are needed for
  `populate_msal_cache` below to produce a cache `GraphMailCollector`'s
  `acquire_token_silent` can actually use later (a home_account_id can only
  be derived from `id_token` claims, and silent *refresh* obviously needs a
  refresh token).

MSAL cache interop
------------------
`populate_msal_cache` builds the exact same "token obtaining event" shape
`msal.application.ClientApplication` feeds to `TokenCache.add()` internally
on a successful device-code exchange (see `msal/oauth2cli/oauth2.py`
`Client._obtain_token`: `{"client_id", "scope", "token_endpoint",
"grant_type", "response", "params", "data"}`, plus `environment` added by
`msal/application.py`). Constructing a real `msal.PublicClientApplication`
to do this ourselves would require a live OIDC-discovery network call for
every add (`msal.authority.Authority.__init__` always calls
`tenant_discovery`, even for a real tenant) — which the device-code
flow itself is precisely trying to avoid needing more than once per login.
Calling `TokenCache.add()` (a public MSAL API, not a private one) directly
with the same event shape MSAL's own success path would have used avoids
that network round trip entirely and produces a byte-for-byte equivalent
cache entry. `environment` is hardcoded to `login.microsoftonline.com`
(the public-cloud instance host) since that's what
`Authority.instance` resolves to for every non-sovereign-cloud tenant, which
is the only cloud this project targets.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import httpx
import msal

DEVICE_CODE_URL_TMPL = "https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/devicecode"
TOKEN_URL_TMPL = "https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token"
DEVICE_CODE_GRANT_TYPE = "urn:ietf:params:oauth:grant-type:device_code"
GRAPH_AUTHORITY_ENVIRONMENT = "login.microsoftonline.com"

# Always requested in addition to a kind's own collector scopes -- see the
# module docstring for why both are required for `populate_msal_cache` to
# produce a usable cache. Order doesn't matter to Microsoft; de-duplicated
# against the caller's own scopes in `start_device_flow`.
_OIDC_SCOPES = ["openid", "profile", "offline_access"]

# Errors the /token endpoint returns while the user hasn't finished
# authenticating yet -- polling should continue, not fail (SPEC.md-cited
# docs table: "Expected errors"). Every other `error` value (including ones
# not in this project's docs snapshot) is treated as terminal.
_PENDING_ERRORS = {"authorization_pending", "slow_down"}


class OAuthDeviceError(RuntimeError):
    """A hard failure talking to Microsoft's endpoints — a transport error or
    a non-JSON/unexpected response shape. Expected protocol-level polling
    states (pending/declined/expired) are returned as data from
    `poll_device_token`, never raised, since they're a normal part of the
    flow, not a bug."""


async def start_device_flow(
    http_client: httpx.AsyncClient,
    client_id: str,
    tenant_id: str,
    scopes: list[str],
) -> dict[str, Any]:
    """`POST .../devicecode`. Returns the parsed JSON response
    (`device_code`, `user_code`, `verification_uri`, `expires_in`,
    `interval`, `message`) verbatim -- callers decide what to persist vs.
    hand back to the frontend."""
    url = DEVICE_CODE_URL_TMPL.format(tenant_id=tenant_id)
    full_scope = " ".join(dict.fromkeys([*scopes, *_OIDC_SCOPES]))
    resp = await http_client.post(
        url,
        data={"client_id": client_id, "scope": full_scope},
    )
    try:
        data = resp.json()
    except ValueError as exc:
        raise OAuthDeviceError(f"non-JSON response from {url}: {resp.text[:200]!r}") from exc
    if resp.status_code != 200 or "device_code" not in data:
        detail = data.get("error_description") or data.get("error") or data
        raise OAuthDeviceError(f"device-code request failed ({resp.status_code}): {detail}")
    return data


async def poll_device_token(
    http_client: httpx.AsyncClient,
    client_id: str,
    tenant_id: str,
    device_code: str,
) -> dict[str, Any]:
    """One non-blocking `POST .../token` check (never loops/sleeps itself --
    the caller's own poll endpoint is called repeatedly by the frontend on
    its own interval, per SPEC.md's "never a silent/blocking wait" pattern
    used elsewhere in this codebase). Returns the raw JSON body whether it's
    a success or an `error` response; only a transport-level failure raises.
    """
    url = TOKEN_URL_TMPL.format(tenant_id=tenant_id)
    resp = await http_client.post(
        url,
        data={
            "grant_type": DEVICE_CODE_GRANT_TYPE,
            "client_id": client_id,
            "device_code": device_code,
        },
    )
    try:
        return resp.json()
    except ValueError as exc:
        raise OAuthDeviceError(f"non-JSON response from {url}: {resp.text[:200]!r}") from exc


def classify_poll_response(data: dict[str, Any]) -> str:
    """Maps a raw `/token` response to one of `"success"` / `"pending"` /
    `"error"` for the HTTP layer to act on."""
    if "access_token" in data:
        return "success"
    if data.get("error") in _PENDING_ERRORS:
        return "pending"
    return "error"


def populate_msal_cache(
    token_cache_path: Path,
    client_id: str,
    tenant_id: str,
    device_code: str,
    token_response: dict[str, Any],
) -> None:
    """Writes/updates the MSAL `SerializableTokenCache` file at
    `token_cache_path` from a raw device-code token response, in-place
    (merges with whatever's already there, same as
    `quietdesk.collectors.mail_graph.build_msal_app` does when loading it)
    so `quietdesk.collectors.mail_graph.acquire_token_silent` (real
    `msal.PublicClientApplication` + `get_accounts()`/
    `acquire_token_silent()`, zero special-casing) can read it back
    afterward. See the module docstring for why this calls the public
    `TokenCache.add()` API with a hand-built event instead of constructing a
    real `PublicClientApplication` to do it (that would need a live network
    round trip for tenant discovery on every call)."""
    scope_list = token_response["scope"].split() if token_response.get("scope") else None
    cache = msal.SerializableTokenCache()
    if token_cache_path.exists():
        cache.deserialize(token_cache_path.read_text())
    cache.add(
        {
            "client_id": client_id,
            "scope": scope_list,
            "token_endpoint": TOKEN_URL_TMPL.format(tenant_id=tenant_id),
            "grant_type": DEVICE_CODE_GRANT_TYPE,
            "response": token_response,
            "params": None,
            "data": {
                "grant_type": DEVICE_CODE_GRANT_TYPE,
                "client_id": client_id,
                "device_code": device_code,
            },
            "environment": GRAPH_AUTHORITY_ENVIRONMENT,
        },
        now=int(time.time()),
    )
    token_cache_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    token_cache_path.write_text(cache.serialize())
