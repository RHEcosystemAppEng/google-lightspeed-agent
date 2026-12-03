#!/usr/bin/env python3
"""Automate the standalone UI token flow against a deployed Lightspeed UI.

Performs a fresh Create Order → DCR → Red Hat SSO auth-code login → token
exchange every run (no credential reuse). Steps 1–2 use the UI nginx proxies;
SSO login is driven by Playwright.

------------------------------------------------------------------------
Usage
------------------------------------------------------------------------

    pip install playwright
    playwright install chromium

    export UI_URL="https://lightspeed-agent-ui-lightspeed-agent-dev.apps..."
    export RH_SSO_USERNAME="..."
    export RH_SSO_PASSWORD="..."

    python scripts/get_ui_token.py
    python scripts/get_ui_token.py --headed --test-agent
    python scripts/get_ui_token.py --output-file /tmp/token.txt

Environment:
    UI_URL, RH_SSO_USERNAME, RH_SSO_PASSWORD
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import ssl
import sys
import time
import uuid
from dataclasses import dataclass
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

_SSL_CTX = ssl.create_default_context()
if ca_bundle := os.getenv("REQUESTS_CA_BUNDLE"):
    _SSL_CTX.load_verify_locations(cafile=ca_bundle)
    _SSL_CTX.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN

_DEFAULT_REDIRECT = "https://vertexaisearch.cloud.google.com/oauth-redirect"
_DEFAULT_SSO = "https://sso.stage.redhat.com/auth/realms/redhat-external"
_SCOPE = "api.console api.ocm"


@dataclass
class UIConfig:
    agent_url: str
    sso_issuer_url: str
    redirect_uris: list[str]


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------


def http_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout: float = 60,
) -> tuple[int, bytes]:
    req = Request(url, data=body, headers=headers or {}, method=method)
    try:
        with urlopen(req, timeout=timeout, context=_SSL_CTX) as resp:
            return resp.status, resp.read()
    except HTTPError as e:
        return e.code, e.read()


def http_json(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    payload: dict[str, Any] | None = None,
    timeout: float = 60,
) -> Any:
    hdrs = {"Accept": "application/json", **(headers or {})}
    body = None
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    status, raw = http_request(url, method=method, headers=hdrs, body=body, timeout=timeout)
    text = raw.decode("utf-8", errors="replace")
    if status < 200 or status >= 300:
        raise RuntimeError(f"HTTP {status} for {method} {url}")
    if not text.strip():
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        raise RuntimeError(f"Non-JSON response from {url}") from None


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


def _js_string_prop(source: str, name: str) -> str | None:
    """Extract a string property value from a simple window.CONFIG object literal."""
    match = re.search(
        rf'{re.escape(name)}\s*:\s*"((?:\\.|[^"\\])*)"',
        source,
    )
    if not match:
        return None
    return bytes(match.group(1), "utf-8").decode("unicode_escape")


def parse_config_js(source: str) -> UIConfig:
    """Parse window.CONFIG = {...}; from the UI's config.js."""
    if "window.CONFIG" not in source:
        raise RuntimeError("Could not parse window.CONFIG from config.js")
    agent_url = _js_string_prop(source, "agentUrl") or ""
    sso_issuer = _js_string_prop(source, "ssoIssuerUrl") or _DEFAULT_SSO
    redirect = _js_string_prop(source, "redirectUris") or _DEFAULT_REDIRECT
    redirect_uris = [u.strip() for u in redirect.split(",") if u.strip()]
    return UIConfig(
        agent_url=agent_url.rstrip("/"),
        sso_issuer_url=sso_issuer.rstrip("/"),
        redirect_uris=redirect_uris or [_DEFAULT_REDIRECT],
    )


def fetch_ui_config(ui_url: str) -> UIConfig:
    url = ui_url.rstrip("/") + "/config.js"
    status, raw = http_request(url)
    if status != 200:
        raise RuntimeError(f"Failed to fetch {url}: HTTP {status}")
    return parse_config_js(raw.decode("utf-8", errors="replace"))


# ---------------------------------------------------------------------------
# Order + DCR (mirrors standalone-ui/app.js)
# ---------------------------------------------------------------------------


def send_pubsub_event(ui_url: str, event_type: str, order_id: str, account_id: str) -> Any:
    data = {
        "eventType": event_type,
        "entitlement": {"id": order_id, "newPlan": "standalone"},
        "account": {"id": account_id},
    }
    data_b64 = base64.b64encode(json.dumps(data).encode("utf-8")).decode("ascii")
    payload = {
        "message": {
            "messageId": f"standalone-{uuid.uuid4()}",
            "data": data_b64,
        }
    }
    return http_json(
        ui_url.rstrip("/") + "/api/handler/pubsub",
        method="POST",
        payload=payload,
    )


def create_order(ui_url: str) -> tuple[str, str]:
    order_id = str(uuid.uuid4())
    account_id = str(uuid.uuid4())
    print(f"Creating order {order_id} (account {account_id}) ...", file=sys.stderr)
    send_pubsub_event(ui_url, "ENTITLEMENT_CREATION_REQUESTED", order_id, account_id)
    send_pubsub_event(ui_url, "ENTITLEMENT_ACTIVE", order_id, account_id)
    print("Order created and activated.", file=sys.stderr)
    return order_id, account_id


def build_software_statement(
    audience: str,
    account_id: str,
    order_id: str,
    redirect_uris: list[str],
) -> str:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = int(time.time())
    payload = {
        "iss": "standalone-ui@localhost",
        "iat": now,
        "exp": now + 3600,
        "aud": audience.rstrip("/"),
        "sub": account_id,
        "auth_app_redirect_uris": redirect_uris,
        "google": {"order": order_id},
    }
    return jwt.encode(
        payload,
        private_key,
        algorithm="RS256",
        headers={"kid": "standalone-ui-key", "typ": "JWT"},
    )


def register_client(
    ui_url: str,
    agent_url: str,
    account_id: str,
    order_id: str,
    redirect_uris: list[str],
) -> tuple[str, str]:
    print("Registering OAuth client via DCR ...", file=sys.stderr)
    software_statement = build_software_statement(
        agent_url, account_id, order_id, redirect_uris
    )
    data = http_json(
        ui_url.rstrip("/") + "/api/handler/dcr",
        method="POST",
        payload={"software_statement": software_statement},
    )
    client_id = data.get("client_id")
    client_secret = data.get("client_secret")
    if not client_id or not client_secret:
        raise RuntimeError("DCR response missing client credentials")
    print(f"DCR client_id={client_id}", file=sys.stderr)
    return client_id, client_secret


# ---------------------------------------------------------------------------
# Auth URL + token exchange
# ---------------------------------------------------------------------------


def build_auth_url(sso_issuer: str, client_id: str) -> str:
    base = sso_issuer.rstrip("/") + "/protocol/openid-connect/auth"
    return (
        base
        + "?"
        + urlencode(
            {
                "client_id": client_id,
                "response_type": "code",
                "scope": _SCOPE,
            }
        )
    )


def exchange_code(
    sso_issuer: str,
    client_id: str,
    client_secret: str,
    code: str,
) -> dict[str, Any]:
    token_url = sso_issuer.rstrip("/") + "/protocol/openid-connect/token"
    body = urlencode(
        {
            "grant_type": "authorization_code",
            "client_id": client_id,
            "client_secret": client_secret,
            "code": code,
        }
    ).encode("ascii")
    status, raw = http_request(
        token_url,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        body=body,
    )
    text = raw.decode("utf-8", errors="replace")
    if status < 200 or status >= 300:
        raise RuntimeError(f"Token exchange failed HTTP {status}")
    data = json.loads(text)
    if "access_token" not in data:
        raise RuntimeError("Token response missing access_token")
    return data


# ---------------------------------------------------------------------------
# Playwright SSO login
# ---------------------------------------------------------------------------


def _looks_like_mfa(page) -> bool:
    text = (page.content() or "").lower()
    needles = (
        "two-factor",
        "two factor",
        "authenticator",
        "one-time password",
        "otp",
        "verification code",
        "passkey",
        "security key",
        "push notification",
        "confirm your identity",
    )
    return any(n in text for n in needles)


def _extract_code_from_url(url: str) -> str | None:
    qs = parse_qs(urlparse(url).query)
    codes = qs.get("code")
    if codes and codes[0]:
        return codes[0]
    return None


def login_and_get_auth_code(
    auth_url: str,
    username: str,
    password: str,
    *,
    headed: bool = False,
    timeout_ms: int = 120_000,
) -> str:
    """Open SSO auth URL, log in with username/password, return authorization code."""
    try:
        from playwright.sync_api import TimeoutError as PlaywrightTimeout
        from playwright.sync_api import sync_playwright
    except ImportError as e:
        raise RuntimeError(
            "playwright is required. Install with: pip install playwright && playwright install chromium"
        ) from e

    print(f"Opening SSO auth URL (headed={headed}) ...", file=sys.stderr)
    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=not headed,
            args=["--no-sandbox", "--disable-setuid-sandbox"],
        )
        context = browser.new_context()
        page = context.new_page()

        try:
            page.goto(auth_url, wait_until="domcontentloaded", timeout=timeout_ms)

            # Red Hat stage IDP: username → Next → password → submit.
            # Prefer the visible step-1 field (#username-verification).
            user_selectors = [
                "#username-verification",
                "#username",
                'input[name="username"]',
                'input[type="email"]',
                'input[name="email"]',
            ]
            user_filled = False
            for sel in user_selectors:
                loc = page.locator(sel).first
                try:
                    if loc.count() and loc.is_visible(timeout=5000):
                        loc.fill(username)
                        user_filled = True
                        print(f"Filled username via {sel}", file=sys.stderr)
                        break
                except Exception:
                    continue
            if not user_filled:
                raise RuntimeError(
                    "Could not find username field on SSO login page. "
                    f"URL={page.url}"
                )

            # Advance from username step if password is not yet visible.
            pwd = page.locator("#password, input[name='password'], input[type='password']").first
            password_visible = False
            try:
                password_visible = pwd.count() > 0 and pwd.is_visible(timeout=500)
            except Exception:
                password_visible = False

            if not password_visible:
                next_clicked = False
                for btn_sel in (
                    "#login-show-step2",
                    'button:has-text("Next")',
                    'button:has-text("Continue")',
                    'button[type="submit"]',
                ):
                    loc = page.locator(btn_sel).first
                    try:
                        if loc.count() and loc.is_visible(timeout=2000):
                            loc.click()
                            next_clicked = True
                            print(f"Clicked continue via {btn_sel}", file=sys.stderr)
                            break
                    except Exception:
                        continue
                if not next_clicked:
                    page.locator("#username-verification, #username, input[name='username']").first.press(
                        "Enter"
                    )

            # Password step
            pwd_selectors = ["#password", 'input[name="password"]', 'input[type="password"]']
            pwd_filled = False
            for sel in pwd_selectors:
                loc = page.locator(sel).first
                try:
                    loc.wait_for(state="visible", timeout=30_000)
                    loc.fill(password)
                    pwd_filled = True
                    print(f"Filled password via {sel}", file=sys.stderr)
                    break
                except Exception:
                    continue
            if not pwd_filled:
                if _looks_like_mfa(page):
                    raise RuntimeError(
                        "SSO appears to require MFA/2FA — this script only supports "
                        f"username/password. URL={page.url}"
                    )
                raise RuntimeError(f"Could not find password field. URL={page.url}")

            # Submit login
            submitted = False
            for btn_sel in (
                "#rh-password-verification-submit-button",
                "#kc-login",
                'button:has-text("Log in")',
                'button:has-text("Sign in")',
                'button[type="submit"]',
                'input[type="submit"]',
            ):
                loc = page.locator(btn_sel).first
                try:
                    if loc.count() and loc.is_visible(timeout=2000):
                        loc.click()
                        submitted = True
                        print(f"Submitted login via {btn_sel}", file=sys.stderr)
                        break
                except Exception:
                    continue
            if not submitted:
                page.locator("#password, input[type='password']").first.press("Enter")

            # Wait for redirect carrying ?code=
            try:
                page.wait_for_url(re.compile(r"[?&]code="), timeout=timeout_ms)
            except PlaywrightTimeout:
                if _looks_like_mfa(page):
                    raise RuntimeError(
                        "SSO login stalled on what looks like an MFA challenge. "
                        f"URL={page.url}"
                    ) from None
                raise RuntimeError("Timed out waiting for authorization code redirect") from None

            code = _extract_code_from_url(page.url)
            if not code:
                raise RuntimeError("Redirect URL had no code parameter")
            print("Authorization code captured.", file=sys.stderr)
            return code
        finally:
            browser.close()


# ---------------------------------------------------------------------------
# Optional agent smoke test
# ---------------------------------------------------------------------------


def test_agent(agent_url: str, access_token: str, message: str = "ping") -> None:
    url = agent_url.rstrip("/") + "/"
    payload = {
        "jsonrpc": "2.0",
        "id": str(uuid.uuid4()),
        "method": "message/send",
        "params": {
            "message": {
                "role": "user",
                "parts": [{"kind": "text", "text": message}],
                "messageId": str(uuid.uuid4()),
            }
        },
    }
    print(f"Testing agent at {url} ...", file=sys.stderr)
    status, raw = http_request(
        url,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {access_token}",
        },
        body=json.dumps(payload).encode("utf-8"),
        timeout=120,
    )
    text = raw.decode("utf-8", errors="replace")
    print(f"Agent HTTP {status}:", file=sys.stderr)
    try:
        print(json.dumps(json.loads(text), indent=2), file=sys.stderr)
    except json.JSONDecodeError:
        print(text[:2000], file=sys.stderr)
    if status < 200 or status >= 300:
        raise RuntimeError(f"Agent smoke test failed with HTTP {status}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Automate Lightspeed UI order → DCR → SSO → access token"
    )
    p.add_argument(
        "--ui-url",
        default=os.environ.get("UI_URL", ""),
        help="Standalone UI base URL (or UI_URL env)",
    )
    p.add_argument(
        "--username",
        default=os.environ.get("RH_SSO_USERNAME", ""),
        help="Red Hat SSO username (or RH_SSO_USERNAME)",
    )
    p.add_argument(
        "--password",
        default=os.environ.get("RH_SSO_PASSWORD", ""),
        help="Red Hat SSO password (or RH_SSO_PASSWORD)",
    )
    p.add_argument(
        "--headed",
        action="store_true",
        help="Run Playwright with a visible browser (debug)",
    )
    p.add_argument(
        "--test-agent",
        action="store_true",
        help="After obtaining a token, POST a trivial message/send to the agent",
    )
    p.add_argument(
        "--test-message",
        default="ping",
        help="Message body for --test-agent (default: ping)",
    )
    p.add_argument(
        "--output-file",
        default="",
        help="Write the access token to this file instead of stdout",
    )
    p.add_argument(
        "--agent-url",
        default="",
        help="Override agent URL from config.js",
    )
    p.add_argument(
        "--sso-issuer-url",
        default="",
        help="Override SSO issuer URL from config.js",
    )
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if not args.ui_url:
        print("ERROR: --ui-url or UI_URL is required", file=sys.stderr)
        return 1
    if not args.username or not args.password:
        print(
            "ERROR: --username/--password or RH_SSO_USERNAME/RH_SSO_PASSWORD required",
            file=sys.stderr,
        )
        return 1

    ui_url = args.ui_url.rstrip("/")
    print(f"Fetching UI config from {ui_url}/config.js ...", file=sys.stderr)
    config = fetch_ui_config(ui_url)
    agent_url = (args.agent_url or config.agent_url).rstrip("/")
    sso_issuer = (args.sso_issuer_url or config.sso_issuer_url).rstrip("/")
    redirect_uris = config.redirect_uris
    print(f"  agentUrl={agent_url}", file=sys.stderr)
    print(f"  ssoIssuerUrl={sso_issuer}", file=sys.stderr)
    print(f"  redirectUris={redirect_uris}", file=sys.stderr)

    order_id, account_id = create_order(ui_url)
    client_id, client_secret = register_client(
        ui_url, agent_url, account_id, order_id, redirect_uris
    )

    auth_url = build_auth_url(sso_issuer, client_id)

    code = login_and_get_auth_code(
        auth_url,
        args.username,
        args.password,
        headed=args.headed,
    )

    print("Exchanging authorization code for access token ...", file=sys.stderr)
    token_data = exchange_code(sso_issuer, client_id, client_secret, code)
    access_token = token_data["access_token"]
    expires_in = token_data.get("expires_in")
    if expires_in is not None:
        print(f"Token expires_in={expires_in}s", file=sys.stderr)

    if args.output_file:
        with open(args.output_file, "w", encoding="utf-8") as f:
            f.write(access_token)
        print(f"Wrote token to {args.output_file}", file=sys.stderr)

    else:
        print(access_token)

    if args.test_agent:
        test_agent(agent_url, access_token, message=args.test_message)

    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        raise SystemExit(130)
    except Exception as e:
        print(f"ERROR: {e}", file=sys.stderr)
        raise SystemExit(1)
