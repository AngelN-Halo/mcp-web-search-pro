"""Run only in an isolated container with a temporary settings volume."""

import os
import secrets

from playwright.sync_api import sync_playwright

assert os.getenv("ADMIN_SMOKE") == "isolated"
with sync_playwright() as engine:
    browser = engine.chromium.launch(chromium_sandbox=True)
    page = browser.new_page(viewport={"width": 390, "height": 844})
    errors = []
    page.on("pageerror", lambda error: errors.append(error.name))
    page.goto("http://127.0.0.1:8083/admin")
    page.fill("#token", os.environ["ADMIN_TOKEN"])
    page.click("#login button")
    page.wait_for_selector("#panel")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    for provider in ("exa", "tavily"):
        page.fill("#" + provider, secrets.token_hex(20))
        with page.expect_response("**/admin/api") as event:
            page.click("#" + provider + "-save")
        assert event.value.ok
        page.wait_for_selector("#" + provider + "-save:enabled")
        page.wait_for_selector("#" + provider + '-source:has-text("Saved")')
        assert not page.input_value("#" + provider)
    page.select_option("#general", "balanced")
    page.select_option("#default", "tavily")
    page.fill("#limit", "10")
    page.uncheck("#allow")
    page.click("#prefs button")
    page.wait_for_selector("#prefs button:enabled")
    page.click("#lock")
    page.wait_for_selector("#login")
    page.fill("#token", os.environ["ADMIN_TOKEN"])
    page.click("#login button")
    page.wait_for_selector("#panel")
    assert page.input_value("#general") == "balanced"
    assert page.input_value("#default") == "tavily"
    assert page.input_value("#limit") == "10"
    assert not page.is_checked("#allow")
    page.on("dialog", lambda dialog: dialog.accept())
    for provider in ("exa", "tavily"):
        page.click("#" + provider + "-clear")
        page.wait_for_selector("#" + provider + '-source:has-text("Not configured")')
    assert not errors
    browser.close()
    print(
        "Admin: unlock, mobile layout, masked saves, preferences, lock and clear passed."
    )
