"""Optional end-to-end browser acceptance for the merged LabLord app.

Prerequisites: a separate test environment with Playwright and Chromium.
  scratch=$(mktemp -d)
  ./bin/lablord --data-dir "$scratch" seed
  ./bin/lablord --data-dir "$scratch" auth setup
  ./bin/lablord --data-dir "$scratch" serve &
  LABLORD_URL=http://127.0.0.1:18743 SHOTS="$scratch/shots" CHROME=/path/to/chromium python3 tests/browser_check.py

Use a new scratch directory every run. Forced reseeding does not reset IDs,
and this script uses fixture IDs and mutates records. Stop the server after testing.
"""
import getpass
import os
import re
import shutil
import sys
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

BASE = os.environ["LABLORD_URL"]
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

    username = input("Disposable operator username: ")
    password = getpass.getpass("Disposable password: ")

    def login(tab):
        tab.goto(BASE + "/login")
        tab.fill('[name="username"]', username)
        tab.fill('[name="password"]', password)
        tab.get_by_role("button", name="Sign in").click()
        tab.wait_for_url(BASE + "/")

    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=CHROME, headless=True, args=["--no-sandbox"])
        errors = []
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        login(page)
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
        assert page.locator("#parts-results").evaluate(
            "(panel) => panel.getBoundingClientRect().top > panel.previousElementSibling.getBoundingClientRect().bottom"
        )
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

        older_filter = re.compile(r"/parts/\?.*[?&]category=&.*[&]stock=out")
        delayed = []
        page.route(older_filter, delayed.append)
        with page.expect_request(older_filter):
            page.select_option("#stock", label="Out of stock")
        with page.expect_event("requestfailed", predicate=lambda request: older_filter.search(request.url)):
            page.select_option("#category", label="Resistors")
        page.unroute(older_filter)
        expect(rows(page)).to_have_count(1)
        expect(page.locator("#parts-status")).to_have_text("Parts shown: 1.")
        expect(page).to_have_url(re.compile(r"[?&]category=\d+.*[&]stock=out"))
        page.get_by_role("link", name="Clear").click()
        expect(rows(page)).to_have_count(28)

        page.select_option("#category", label="Resistors")
        expect(rows(page)).to_have_count(5)
        page.select_option("#stock", label="Out of stock")
        expect(rows(page)).to_have_count(1)
        expect(page.locator("#parts-results")).to_contain_text("1 MΩ resistor")
        page.locator("#part-4 button[value='1']").click()
        expect(rows(page)).to_have_count(0)
        expect(page.locator("#part-4")).to_have_count(0)
        page.goto(BASE + "/parts/4")
        page.fill("#delta", "-1")
        page.get_by_role("button", name="Apply").click()
        page.goto(BASE + "/parts/")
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
        page.get_by_role("navigation", name="Primary").get_by_text("Repairs").click()
        expect(page).to_have_title(re.compile("Tickets — LabLord"))
        expect(page.locator("#tickets-results th")).to_have_text(
            ["ID", "Brand", "Model", "Device type", "Customer", "Status"]
        )
        assert page.locator("#tickets-results").evaluate(
            "(panel) => panel.getBoundingClientRect().top > panel.previousElementSibling.getBoundingClientRect().bottom"
        )
        expect(page.locator("#tickets-results tbody tr")).to_have_count(6)
        expect(page.locator("#tickets-results .ms-badge")).not_to_have_count(0)
        expect(page.locator("#tickets-results tbody tr", has_text="P2").locator(".ticket-status")).to_have_text("Payment due")
        expect(page.locator("#tickets-status")).to_have_text("Tickets shown: 6.")
        positions = page.locator(".ticket-filters").evaluate(
            "(form) => [...form.querySelectorAll('input[type=search], select')].map(e => e.getBoundingClientRect().top)"
        )
        assert max(positions) - min(positions) < 3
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
        expect(page).to_have_url(re.compile(r"/tickets/1(?:\?.*)?$"))
        expect(page.locator("#repair-work > section").first.get_by_role("heading")).to_have_text("Repair #1 · Acme X1")
        expect(page.locator("#repair-work > section").nth(1).get_by_role("heading")).to_have_text("Status and payments")
        expect(page.locator("#repair-work > section").nth(2).locator(".ms-panel__header")).to_have_text("Repair report and parts used")
        expect(page.locator("#repair-details #repair_report")).to_have_count(0)
        expect(page.locator("#repair-meta")).to_contain_text("Updated")
        page.fill("#repair_report", "Unsaved report draft")
        page.fill("#brand", "Acme draft")
        page.fill("#parts", "45.50")
        page.get_by_role("button", name="Save repair details").click()
        expect(page.locator("#notice")).to_contain_text("Repair details saved.")
        expect(page.locator("#repair-details .ms-notice")).to_be_visible()
        expect(page.locator("#repair_report")).to_have_value("Unsaved report draft")
        expect(page.locator("#parts")).to_have_value("45.50")
        parts_panel = page.locator("#repair-parts")
        expect(parts_panel.locator("tbody tr")).to_have_count(2)
        page.fill("#part-search", "100 nf 0603")
        expect(page.locator("#part_id option[value='1']")).to_have_attribute("hidden", "")
        page.select_option("#part_id", value="6")
        qty = page.locator("#qty")
        qty.fill("")
        qty.press_sequentially("1e")
        page.get_by_role("button", name="Add part").click()
        expect(page.locator("#notice")).to_contain_text("Quantity must be a whole number.")
        expect(parts_panel.locator("tbody tr")).to_have_count(2)
        qty.fill("1")
        page.get_by_role("button", name="Add part").click()
        expect(page.locator("#notice")).to_contain_text("Part added.")
        expect(parts_panel.locator("tbody tr")).to_have_count(3)
        expect(page.locator("#repair_report")).to_have_value("Unsaved report draft")
        page.get_by_role("button", name="Save report").click()
        expect(page.locator("#notice")).to_contain_text("Repair report saved.")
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
        expect(page.locator("#ticket-form > .ms-panel > .ms-panel__header")).to_have_text("New repair")
        page.fill("#customer-search", "5550101")
        expect(page.locator("#customer option[value='2']")).to_have_attribute("hidden", "")
        page.select_option("#customer", value="1")
        page.fill("#device_type", "laptop")
        page.fill("#brand", "Browser")
        page.fill("#model", "Check")
        page.fill("#reported_issue", "acceptance run")
        page.get_by_role("button", name="Create repair").click()
        expect(page).to_have_url(re.compile(r"/tickets/\d+(\?.*)?$"))
        tid = int(page.url.split("?")[0].rsplit("/", 1)[1])
        expect(page.locator("#repair-title")).to_contain_text(f"#{tid} · Browser Check")
        page.select_option("#repair-state", label="Closed · repaired")
        page.select_option("#repair-pickup", label="Picked up")
        page.select_option("#repair-payment", label="Paid")
        page.get_by_role("button", name="Save status").click()
        expect(page.locator("#notice")).to_contain_text("Status saved.")
        expect(page.locator("#parts")).to_have_attribute("readonly", "")
        page.get_by_text("Delete repair…").click()
        page.get_by_role("button", name="Confirm delete").click()
        expect(page).to_have_url(re.compile(r"/tickets/$"))
        expect(page.locator("#tickets-results tbody tr")).to_have_count(6)

        # Print: chrome and action controls disappear.
        page.goto(BASE + "/tickets/1")
        page.emulate_media(media="print")
        assert page.locator(".repair-screen").is_hidden()
        expect(page.locator(".repair-print")).to_be_visible()
        expect(page.locator(".repair-print")).to_contain_text("Ada Lovelace")
        assert page.locator(".ms-header").is_hidden()
        page.emulate_media(media="screen")

        # Customers: list, live search, detail, create/delete.
        page.get_by_role("link", name="Customers").first.click()
        expect(page.locator("#customers-results tbody tr")).to_have_count(4)
        page.fill("#q", "Ada")
        expect(page.locator("#customers-results tbody tr")).to_have_count(1)
        expect(page.locator("#customers-status")).to_have_text("Customers shown: 1.")
        page.get_by_role("link", name="Ada Lovelace").click()
        expect(page.locator("h1").first).to_have_text("Ada Lovelace")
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
        page.get_by_role("link", name="Inventory").click()
        inventory = page.get_by_role("navigation", name="Inventory")
        expect(inventory.get_by_role("link")).to_have_text(["Parts", "Categories", "Locations"])
        inventory.get_by_text("Categories").click()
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
        inventory.get_by_text("Locations").click()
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

        # Mobile: same links, keyboard disclosure and outside dismissal.
        page.set_viewport_size({"width": 320, "height": 700})
        page.goto(BASE + "/")
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        primary = page.get_by_role("navigation", name="Primary")
        expect(primary.get_by_role("link")).to_have_text(["Customers", "Repairs", "Inventory"])
        expect(page.get_by_role("button", name="Settings (unavailable)")).to_be_disabled()
        menu = page.locator("#account summary")
        profile = page.get_by_role("link", name="View Profile")
        menu.press("Enter")
        page.keyboard.press("Tab")
        expect(profile).to_be_focused()
        page.keyboard.press("Escape")
        expect(menu).to_be_focused()
        expect(profile).to_be_hidden()
        menu.click()
        page.locator("body").click(position={"x": 4, "y": 4})
        expect(profile).to_be_hidden()
        primary.get_by_text("Inventory").click()
        inventory.get_by_text("Locations").click()
        expect(inventory.locator("[aria-current]")).to_have_text("Locations")
        page.go_back()
        expect(inventory.locator("[aria-current]")).to_have_text("Parts")
        page.locator(".ms-brand").click()
        expect(page).to_have_url(BASE + "/")
        page.screenshot(path=str(SHOTS / "mobile.png"), full_page=True)
        page.goto(BASE + "/tickets/1")
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        page.goto(BASE + "/tickets/new")
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        page.goto(BASE + "/tickets/")
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

        # 200% zoom equivalent: 640px layout width at desktop height.
        page.set_viewport_size({"width": 640, "height": 450})
        page.goto(BASE + "/")
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        page.goto(BASE + "/tickets/1")
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

        # No-JS: search, adjust, and ticket parts all work as plain forms.
        ctx = browser.new_context(java_script_enabled=False, viewport={"width": 1280, "height": 900})
        plain = ctx.new_page()
        login(plain)
        no_console_errors(plain, errors)
        plain.goto(BASE + "/parts/")
        expect(rows(plain)).to_have_count(28)
        plain.locator("#account summary").click()
        expect(plain.locator('form[action="/logout"][method="post"] button')).to_be_visible()
        plain.get_by_role("link", name="View Profile").click()
        expect(plain).to_have_url(BASE + "/profile")
        plain.get_by_role("link", name="Inventory").click()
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
        plain.fill("#repair_report", "No-JavaScript draft")
        plain.fill("#parts", "25.50")
        plain.get_by_role("button", name="Save repair details").click()
        expect(plain.locator("#repair_report")).to_have_value("No-JavaScript draft")
        expect(plain.locator("#parts")).to_have_value("25.50")
        plain.fill("#parts", "0.00")
        plain.select_option("#part_id", value="4")
        plain.get_by_role("button", name="Add part").click()
        expect(plain.locator("#notice")).to_contain_text("Only 0 in stock")
        expect(plain.locator("tr", has_text="1 MΩ resistor")).to_have_count(0)
        plain.select_option("#part_id", value="6")
        plain.get_by_role("button", name="Add part").click()
        expect(plain.locator("#notice")).to_contain_text("Part added.")
        expect(plain.locator("#repair_report")).to_have_value("No-JavaScript draft")
        expect(plain.locator("tr", has_text="100 nF ceramic capacitor")).to_have_count(1)
        plain.locator("tr", has_text="100 nF ceramic capacitor").get_by_role("button", name="Remove").click()
        expect(plain.locator("tr", has_text="100 nF ceramic capacitor")).to_have_count(0)
        ctx.close()

        # A second tab's save warns without overwriting the first tab's draft.
        page.bring_to_front()
        with page.expect_response(re.compile(r"/tickets/1/version$")):
            page.goto(BASE + "/tickets/1?back=%2Ftickets%2F%3Fstatus%3Dopen")
        banner = page.locator("#ticket-update")
        expect(banner).to_be_hidden()
        page.fill("#brand", "Local details save")
        with page.expect_response(re.compile(r"/tickets/1/version$"), timeout=12000):
            page.get_by_role("button", name="Save repair details").click()
        expect(page.locator("#notice")).to_contain_text("Repair details saved.")
        expect(banner).to_be_hidden()

        page.fill("#repair_report", "Keep this local draft")
        other = browser.new_page()
        login(other)
        other.goto(BASE + "/tickets/1")
        other.fill("#repair_report", "Report saved in another tab")
        other.get_by_role("button", name="Save report").click()
        expect(other.locator("#notice")).to_contain_text("Repair report saved.")
        other.close()
        page.bring_to_front()
        expect(banner).to_be_visible(timeout=12000)
        expect(banner).to_contain_text("Ticket updated elsewhere.")
        expect(page.locator("#repair_report")).to_have_value("Keep this local draft")

        page.once("dialog", lambda dialog: dialog.dismiss())
        banner.get_by_role("button", name="Reload ticket").click()
        expect(page.locator("#repair_report")).to_have_value("Keep this local draft")
        page.once("dialog", lambda dialog: dialog.accept())
        banner.get_by_role("button", name="Reload ticket").click()
        expect(page.locator("#repair_report")).to_have_value("Report saved in another tab")
        expect(page.get_by_role("link", name="Back to repairs")).to_have_attribute("href", "/tickets/?status=open")
        expect(banner).to_be_hidden()

        # A stalled request must not suppress all later checks.
        stalled = browser.new_page()
        login(stalled)
        stalled.add_init_script("""(() => {
          const fetchVersion = window.fetch.bind(window);
          let first = true;
          window.fetch = (url, options) => {
            if (!first || !url.endsWith('/version')) return fetchVersion(url, options);
            first = false;
            return new Promise((resolve, reject) => {
              options.signal?.addEventListener('abort', () => reject(options.signal.reason));
            });
          };
        })();""")
        stalled.bring_to_front()
        with stalled.expect_response(re.compile(r"/tickets/1/version$"), timeout=14000):
            stalled.goto(BASE + "/tickets/1")
        stalled.close()

        browser.close()
        assert not errors, errors
        print("browser acceptance: OK")


if __name__ == "__main__":
    main()
