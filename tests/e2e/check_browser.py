# /// script
# dependencies = ["playwright"]
# ///
"""Playwright browser E2E checks for fail-closed auth, OIDC login, live data, and RBAC.

Runs on the host against the Compose stack, using the installed Google Chrome.
"""

import json
import urllib.request

from playwright.sync_api import sync_playwright

APP_URL = "http://localhost:8501"
NOAUTH_URL = "http://localhost:8503"
MOCK_URL = "http://localhost:8080"


def set_oidc_user(email: str) -> None:
    req = urllib.request.Request(
        f"{MOCK_URL}/_mock/oidc-user",
        data=json.dumps({"email": email}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        assert resp.status == 200


with sync_playwright() as p:
    browser = p.chromium.launch(channel="chrome")
    try:
        # 1. Fail-closed when AUTH_* is not configured
        ctx = browser.new_context()
        page = ctx.new_page()
        page.goto(NOAUTH_URL)
        page.get_by_text("Authentication is not configured").wait_for(timeout=20000)
        assert page.get_by_text("267 km").count() == 0
        assert page.locator(".stException").count() == 0
        ctx.close()
        print("OK: fail-closed unconfigured auth")

        # 2. Uninvited user rejected by viewer gate
        set_oidc_user("stranger@example.com")
        ctx = browser.new_context()
        page = ctx.new_page()
        page.goto(APP_URL)
        page.get_by_role("button", name="Sign in").click()
        page.get_by_text("You are not authorized to view this dashboard.").wait_for(timeout=20000)
        page.get_by_text("Signed in as stranger@example.com").wait_for(timeout=5000)
        assert page.get_by_text("267 km").count() == 0
        ctx.close()
        print("OK: uninvited user blocked")

        # 3. Admin OIDC sign-in, live collector data, and invite write
        set_oidc_user("admin@example.com")
        ctx = browser.new_context()
        page = ctx.new_page()
        page.goto(APP_URL)
        page.get_by_role("button", name="Sign in").click()
        page.get_by_text("267 km").wait_for(timeout=20000)
        page.get_by_text("Parked", exact=True).wait_for(timeout=5000)
        assert page.locator(".stException").count() == 0
        page.get_by_role("tab", name="Users").click()
        page.get_by_placeholder("name@example.com").fill("viewer@example.com")
        page.get_by_role("button", name="Add user").click()
        page.get_by_text("Added viewer@example.com.").wait_for(timeout=10000)
        ctx.close()
        print("OK: admin login, live data, user invite")

        # 4. Invited viewer sees dashboard without admin Users tab
        set_oidc_user("viewer@example.com")
        ctx = browser.new_context()
        page = ctx.new_page()
        page.goto(APP_URL)
        page.get_by_role("button", name="Sign in").click()
        page.get_by_text("267 km").wait_for(timeout=20000)
        assert page.locator(".stException").count() == 0
        assert page.get_by_role("tab", name="Users").count() == 0
        ctx.close()
        print("OK: invited viewer RBAC")
    finally:
        browser.close()
