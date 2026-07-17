#!/usr/bin/env python3
"""One-shot interactive Microsoft Graph device-code login.

Run this by hand, once, to populate the MSAL token cache that
`GraphMailCollector`/`GraphMailSender` read afterward via silent (non-
interactive) token acquisition. Device-code flow prints a URL and a short
code, then blocks polling Microsoft's token endpoint until you approve the
sign-in in a browser — that blocking wait has no place in an unattended
daemon, hence a separate script.

Usage:
    uv run python scripts/auth_graph.py --client-id ID --tenant-id ID

The Azure app registration must be a "public client" (mobile/desktop flow
enabled) with the delegated `Mail.Read` (and `Mail.Send` if outbound mail is
in use) permission granted. The resulting token cache is written to
~/.quietdesk/graph_token_cache.json — exactly what
GraphMailCollector(token_cache_path=...) / GraphMailSender(...) expect.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from quietdesk.collectors.mail_graph import SCOPES, build_msal_app

DEFAULT_TOKEN_CACHE_PATH = Path.home() / ".quietdesk" / "graph_token_cache.json"


def main(client_id: str, tenant_id: str, token_cache_path: Path, scopes: list[str]) -> None:
    token_cache_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    app, cache = build_msal_app(client_id, tenant_id, token_cache_path)

    accounts = app.get_accounts()
    if accounts:
        result = app.acquire_token_silent(scopes, account=accounts[0])
        if result and "access_token" in result:
            print(f"Already logged in as {accounts[0].get('username')}. Nothing to do.")
            return

    flow = app.initiate_device_flow(scopes=scopes)
    if "user_code" not in flow:
        raise RuntimeError(f"Failed to create device flow: {flow}")

    print(flow["message"])  # "To sign in, use a web browser to open ... and enter the code ... to authenticate."
    result = app.acquire_token_by_device_flow(flow)  # blocks until the user completes sign-in (or times out)

    if "access_token" not in result:
        raise RuntimeError(
            f"Device-code login failed: {result.get('error')}: {result.get('error_description')}"
        )

    if cache.has_state_changed:
        token_cache_path.write_text(cache.serialize())

    print(f"Logged in. Token cache saved to {token_cache_path}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--client-id", required=True, help="Azure app (public client) application ID")
    parser.add_argument("--tenant-id", required=True, help="Azure AD tenant ID (or 'common'/'organizations')")
    parser.add_argument("--token-cache-path", type=Path, default=DEFAULT_TOKEN_CACHE_PATH)
    parser.add_argument("--scopes", nargs="+", default=SCOPES)
    args = parser.parse_args()

    main(args.client_id, args.tenant_id, args.token_cache_path, args.scopes)
