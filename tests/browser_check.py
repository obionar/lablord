"""Optional end-to-end browser acceptance for the merged LabLord app.

Prerequisites:
  .venv/bin/pip install playwright
  ./bin/lablord --data-dir demo seed --force
  .venv/bin/python bin/lablord --data-dir demo serve &
  CHROME=/path/to/chromium .venv/bin/python tests/browser_check.py

The script mutates the demo DB (it creates, edits, and deletes records), so
always start from a freshly seeded demo directory. Screenshots go to
demo/shots/ (gitignored) unless SHOTS is set.
"""
import os
import re
import shutil
import sys
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

BASE = os.environ.get("LABLORD_URL", "http://127.0.0.1:8000")
CHROME = os.environ.get("CHROME") or shutil.which("chromium") or shutil.which("google-chrome")
SHOTS = Path(os.environ.get("SHOTS", "demo/shots"))


def rows(page):
    return page.locator("#parts-results tbody tr")


def no_console_errors(page, errors):
    def console(message):
        if message.type == "error" and "Failed to load resource" not in message.text:
            errors.append(f"console {message.type}: {message.text}")

    page.on("console", console)
    page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
    page.on("response", lambda r: errors.append(f"HTTP {r.status} {r.url}")
            if r.status >= 400 and not r.url.endswith("/parts/999999") else None)


def check_white(page):
    scheme = page.evaluate("getComputedStyle(document.documentElement).colorScheme")
    assert "light" in scheme, scheme
    bg = page.evaluate("getComputedStyle(document.body).backgroundColor")
    assert bg in ("rgb(255, 255, 255)", "rgba(0, 0, 0, 0)"), bg


def main():
    if not CHROME:
        sys.exit("set CHROME=/path/to/chromium (or install chromium on PATH)")
    SHOTS.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=CHROME, headless=True, args=["--no-sandbox"])
        errors = []
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        no_console_errors(page, errors)

        # Dashboard: stats, whole-panel links, white only.
        page.goto(BASE + "/")
        expect(page).to_have_title(re.compile("Dashboard — LabLord"))
        expect(page.locator(".ms-panel--link")).to_have_count(4)
        expect(page.locator("article", has_text="Pending repairs").locator(".ms-numeric")).to_have_text("2")
        expect(page.locator("article", has_text="Pending payments").locator(".ms-numeric")).to_have_text("1")
        expect(page.locator("article", has_text="Repair rate").locator(".ms-numeric")).to_have_text("50%")
        expect(page.locator("article", has_text="Out of stock").locator(".ms-numeric")).to_have_text("3")
        check_white(page)
        page.screenshot(path=str(SHOTS / "dashboard.png"), full_page=True)
        page.get_by_role("link", name="View parts").click()
        expect(page).to_have_url(re.compile(r"/parts/\?stock=out$"))
        expect(rows(page)).to_have_count(3)
        expect(page.locator("#parts-results")).to_contain_text("1 MΩ resistor")

        # Parts: list, live search, filters, stock adjustment.
        page.goto(BASE + "/parts/")
        expect(page).to_have_title(re.compile("Parts — LabLord"))
        expect(rows(page)).to_have_count(28)
        assert page.locator("table caption").inner_text() == "Parts"
        assert page.locator("th[scope=col]").count() == 5
        assert page.locator("input:not([type=hidden])").evaluate_all(
            "els => els.every(e => e.id && document.querySelector(`label[for='${e.id}']`))"
        )
        page.screenshot(path=str(SHOTS / "parts.png"), full_page=True)

        # Keyboard: skip link is first, "/" focuses search.
        page.keyboard.press("Tab")
        assert page.evaluate("document.activeElement.className").find("ms-skip") >= 0
        page.keyboard.press("Enter")
        assert page.evaluate("location.hash") == "#main"
        page.locator("body").click(position={"x": 4, "y": 4})
        page.keyboard.press("/")
        assert page.evaluate("document.activeElement.id") == "q"

        page.fill("#q", "100 nf")
        expect(rows(page)).to_have_count(1)
        expect(page.locator("#parts-results")).to_contain_text("100 nF ceramic capacitor")
        expect(page.locator("#parts-status")).to_have_text("Parts shown: 1.")
        expect(page).to_have_url(re.compile(r"q=100"))
        page.get_by_role("link", name="Clear").click()
        expect(rows(page)).to_have_count(28)
        expect(page.locator("#parts-status")).to_have_text("Parts shown: 28.")

        page.select_option("#category", label="Resistors")
        expect(rows(page)).to_have_count(5)
        page.select_option("#stock", label="Out of stock")
        expect(rows(page)).to_have_count(1)
        expect(page.locator("#parts-results")).to_contain_text("1 MΩ resistor")
        page.get_by_role("link", name="Clear").click()
        expect(rows(page)).to_have_count(28)

        page.locator("#part-1 button[value='1']").click()
        expect(page.locator("#part-1 .ms-qty")).to_have_text("241")
        expect(page.locator("#notice")).to_contain_text("Stock updated.")
        page.locator("#part-1 button[value='-1']").click()
        expect(page.locator("#part-1 .ms-qty")).to_have_text("240")

        # Part detail: adjust, edit, datasheet.
        page.locator("#part-1 a").first.click()
        expect(page).to_have_url(re.compile(r"/parts/1$"))
        expect(page.locator(".ms-qty").first).to_have_text("240")
        expect(page.get_by_role("link", name="Datasheet")).to_have_count(0)
        page.fill("#delta", "-2")
        page.get_by_role("button", name="Apply").click()
        expect(page.locator(".ms-notice")).to_contain_text("Stock updated.")
        expect(page.locator(".ms-qty").first).to_have_text("238")

        page.fill("#name", "10 kΩ resistor (browser)")
        page.get_by_role("button", name="Save").click()
        expect(page.locator(".ms-notice")).to_contain_text("Part saved.")
        expect(page.locator("#name")).to_have_value("10 kΩ resistor (browser)")
        page.fill("#datasheet_url", "https://example.com/datasheet.pdf")
        page.get_by_role("button", name="Save").click()
        expect(page.locator(".ms-notice")).to_contain_text("Part saved.")
        link = page.get_by_role("link", name="Datasheet")
        expect(link).to_have_attribute("href", "https://example.com/datasheet.pdf")
        expect(link).to_have_attribute("rel", "noopener noreferrer")

        # Create, adjust, then delete a part entirely through the UI.
        page.get_by_role("link", name="Back to parts").click()
        page.get_by_role("link", name="New part").click()
        page.fill("#name", "Browser test part")
        page.select_option("#category", label="Resistors")
        page.select_option("#location", label="Drawer A1")
        page.fill("#quantity", "7")
        page.fill("#value", "42 Ω")
        page.get_by_role("button", name="Save").click()
        expect(page).to_have_url(re.compile(r"/parts/\d+\?notice=part-created"))
        expect(page.locator(".ms-notice")).to_contain_text("Part created.")
        expect(page.locator("#name")).to_have_value("Browser test part")
        page.fill("#delta", "1")
        page.get_by_role("button", name="Apply").click()
        expect(page.locator(".ms-qty").first).to_have_text("8")
        page.get_by_text("Delete part…").click()
        page.get_by_role("button", name="Delete part", exact=True).click()
        expect(page).to_have_url(re.compile(r"/parts/\?notice=part-deleted$"))
        expect(page.locator(".ms-notice")).to_contain_text("Part deleted.")
        expect(rows(page)).to_have_count(28)

        # Tickets: badges, totals, filters, live search.
        page.get_by_role("link", name="Tickets").first.click()
        expect(page).to_have_title(re.compile("Tickets — LabLord"))
        expect(page.locator("#tickets-results tbody tr")).to_have_count(6)
        expect(page.locator("#tickets-results .ms-badge")).not_to_have_count(0)
        expect(page.locator("#tickets-results tbody tr", has_text="P2")).to_contain_text("105.00")
        expect(page.locator("#tickets-status")).to_have_text("Tickets shown: 6.")
        page.select_option("#status", label="Closed")
        expect(page.locator("#tickets-results tbody tr")).to_have_count(4)
        page.select_option("#status", label="Any status")
        page.select_option("#picked", label="Picked up")
        expect(page.locator("#tickets-results tbody tr")).to_have_count(1)
        page.get_by_role("link", name="Clear").click()
        expect(page.locator("#tickets-results tbody tr")).to_have_count(6)
        page.fill("#q", "P2")
        expect(page.locator("#tickets-results tbody tr")).to_have_count(1)
        expect(page.locator("#tickets-status")).to_have_text("Tickets shown: 1.")
        page.get_by_role("link", name="Clear").click()
        expect(page.locator("#tickets-results tbody tr")).to_have_count(6)

        # Ticket 1: parts-used window consumes and restores stock.
        page.locator("#tickets-results tbody tr", has_text="X1").get_by_role("link").first.click()
        expect(page).to_have_url(re.compile(r"/tickets/1$"))
        expect(page.locator(".ms-subbar")).to_contain_text("Created ")
        expect(page.locator(".ms-subbar")).to_contain_text("Updated ")
        parts_panel = page.locator("section", has=page.locator("h2", has_text="Parts used"))
        expect(parts_panel.locator("tbody tr")).to_have_count(2)
        page.select_option("#part_id", value="6")
        page.get_by_role("button", name="Add part").click()
        expect(page.locator("#notice")).to_contain_text("Part added.")
        expect(parts_panel.locator("tbody tr")).to_have_count(3)
        page.goto(BASE + "/parts/6")
        expect(page.locator(".ms-qty").first).to_have_text("139")
        page.goto(BASE + "/tickets/1")
        page.locator("tr", has_text="100 nF ceramic capacitor").get_by_role("button", name="Remove").click()
        expect(page.locator("#notice")).to_contain_text("Part removed; stock returned.")
        expect(parts_panel.locator("tbody tr")).to_have_count(2)
        page.goto(BASE + "/parts/6")
        expect(page.locator(".ms-qty").first).to_have_text("140")

        # New repair: create, close, repair, delete.
        page.goto(BASE + "/tickets/new")
        page.select_option("#customer", value="1")
        page.fill("#device_type", "laptop")
        page.fill("#brand", "Browser")
        page.fill("#model", "Check")
        page.fill("#reported_issue", "acceptance run")
        page.get_by_role("button", name="Create repair").click()
        expect(page).to_have_url(re.compile(r"/tickets/\d+(\?.*)?$"))
        tid = int(page.url.split("?")[0].rsplit("/", 1)[1])
        expect(page.locator("h2").first).to_have_text(f"Ticket {tid}")
        page.select_option("#status", label="closed")
        page.get_by_role("button", name="Apply state").click()
        expect(page.locator("#notice")).to_contain_text("State updated.")
        expect(page.locator("#picked_up")).to_be_enabled()
        page.select_option("#repaired", label="yes")
        page.get_by_role("button", name="Apply state").click()
        expect(page.locator("#notice")).to_contain_text("State updated.")
        page.get_by_text("Delete ticket…").click()
        page.get_by_role("button", name="Confirm delete").click()
        expect(page).to_have_url(re.compile(r"/tickets/$"))
        expect(page.locator("#tickets-results tbody tr")).to_have_count(6)

        # Print: chrome and action controls disappear.
        page.goto(BASE + "/tickets/1")
        page.emulate_media(media="print")
        assert page.locator(".ms-no-print").first.is_hidden()
        assert page.locator(".ms-header").is_hidden()
        page.emulate_media(media="screen")

        # Customers: list, live search, detail, create/delete.
        page.get_by_role("link", name="Customers").first.click()
        expect(page.locator("#customers-results tbody tr")).to_have_count(4)
        page.fill("#q", "Ada")
        expect(page.locator("#customers-results tbody tr")).to_have_count(1)
        expect(page.locator("#customers-status")).to_have_text("Customers shown: 1.")
        page.get_by_role("link", name="Ada Lovelace").click()
        expect(page.locator("h2").first).to_have_text("Ada Lovelace")
        expect(page.locator("tbody tr")).to_have_count(2)
        page.get_by_role("link", name="Customers").first.click()
        page.get_by_role("link", name="New customer").click()
        page.fill("#name", "Browser customer")
        page.get_by_role("button", name="Save").click()
        expect(page.locator(".ms-notice")).to_contain_text("Saved.")
        page.get_by_text("Delete customer…").click()
        page.get_by_role("button", name="Confirm delete").click()
        expect(page).to_have_url(re.compile(r"/customers/$"))
        expect(page.locator("#customers-results tbody tr")).to_have_count(4)

        # Categories: create, rename, delete.
        page.get_by_role("link", name="Categories").first.click()
        expect(page.locator("tbody tr")).to_have_count(7)
        page.get_by_role("link", name="New category").click()
        page.fill("#name", "Browser category")
        page.fill("#notes", "Created in a browser test.")
        page.get_by_role("button", name="Save").click()
        expect(page.locator(".ms-notice")).to_contain_text("Category created.")
        page.fill("#name", "Browser category renamed")
        page.get_by_role("button", name="Save").click()
        expect(page.locator(".ms-notice")).to_contain_text("Category saved.")
        page.get_by_text("Delete category…").click()
        page.get_by_role("button", name="Delete category", exact=True).click()
        expect(page).to_have_url(re.compile(r"/categories/\?notice=category-deleted$"))
        expect(page.locator("tbody tr")).to_have_count(7)

        # Locations: create, rename, delete.
        page.get_by_role("link", name="Locations").first.click()
        expect(page.locator("tbody tr")).to_have_count(6)
        page.get_by_role("link", name="New location").click()
        page.fill("#name", "Browser shelf")
        page.get_by_role("button", name="Save").click()
        expect(page.locator(".ms-notice")).to_contain_text("Location created.")
        page.fill("#name", "Browser shelf renamed")
        page.get_by_role("button", name="Save").click()
        expect(page.locator(".ms-notice")).to_contain_text("Location saved.")
        page.get_by_text("Delete location…").click()
        page.get_by_role("button", name="Delete location", exact=True).click()
        expect(page).to_have_url(re.compile(r"/locations/\?notice=location-deleted$"))
        expect(page.locator("tbody tr")).to_have_count(6)

        # 404 page.
        page.goto(f"{BASE}/parts/999999")
        expect(page.locator("h2")).to_have_text("Not found")

        # Mobile: no page-level horizontal scroll, six-section nav available.
        page.set_viewport_size({"width": 320, "height": 700})
        page.goto(BASE + "/")
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        assert page.locator("summary.ms-nav-toggle").is_visible()
        page.locator("summary.ms-nav-toggle").click()
        expect(page.locator(".ms-nav--mobile")).to_be_visible()
        expect(page.locator(".ms-nav--mobile a")).to_have_count(6)
        page.screenshot(path=str(SHOTS / "mobile.png"), full_page=True)

        # 200% zoom equivalent: 640px layout width at desktop height.
        page.set_viewport_size({"width": 640, "height": 450})
        page.goto(BASE + "/")
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

        # No-JS: search, adjust, and ticket parts all work as plain forms.
        ctx = browser.new_context(java_script_enabled=False, viewport={"width": 1280, "height": 900})
        plain = ctx.new_page()
        no_console_errors(plain, errors)
        plain.goto(BASE + "/parts/")
        expect(rows(plain)).to_have_count(28)
        plain.fill("#q", "1n4148")
        plain.press("#q", "Enter")
        expect(plain).to_have_url(re.compile(r"q=1n4148"))
        expect(rows(plain)).to_have_count(1)
        plain.locator("#part-15 button[value='1']").click()
        expect(plain.locator(".ms-notice")).to_contain_text("Stock updated.")
        expect(plain.locator("#part-15 .ms-qty")).to_have_text("186")
        plain.locator("#part-15 button[value='-1']").click()
        expect(plain.locator("#part-15 .ms-qty")).to_have_text("185")
        plain.goto(BASE + "/tickets/1")
        plain.select_option("#part_id", value="4")
        plain.get_by_role("button", name="Add part").click()
        expect(plain.locator("#notice")).to_contain_text("Only 0 in stock")
        expect(plain.locator("tr", has_text="1 MΩ resistor")).to_have_count(0)
        plain.select_option("#part_id", value="6")
        plain.get_by_role("button", name="Add part").click()
        expect(plain.locator("#notice")).to_contain_text("Saved.")
        expect(plain.locator("tr", has_text="100 nF ceramic capacitor")).to_have_count(1)
        plain.locator("tr", has_text="100 nF ceramic capacitor").get_by_role("button", name="Remove").click()
        expect(plain.locator("tr", has_text="100 nF ceramic capacitor")).to_have_count(0)
        ctx.close()

        browser.close()
        assert not errors, errors
        print("browser acceptance: OK")


if __name__ == "__main__":
    main()
