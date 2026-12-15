"""Optional end-to-end browser acceptance for LabLord.

Prerequisites: project dev dependencies and Chromium.
  sh bin/setup-venv --dev
  scratch=$(mktemp -d)
  ./bin/lablord --data-dir "$scratch" seed
  ./bin/lablord --data-dir "$scratch" auth setup
  ./bin/lablord --data-dir "$scratch" serve &
  LABLORD_URL=http://127.0.0.1:18743 SHOTS="$scratch/shots" CHROME=/path/to/chromium .venv/bin/python tests/browser_check.py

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

        # Dashboard: verify the balances the operator actually sees.
        for label, value in (("Pending repairs", "2"), ("Pending payments", "1"),
                             ("Repair rate", "50%"), ("Out of stock", "3")):
            expect(page.locator("article", has_text=label).locator(".ms-numeric")).to_have_text(value)
        check_white(page)
        page.screenshot(path=str(SHOTS / "dashboard.png"), full_page=True)
        primary = page.get_by_role("navigation", name="Primary")
        sidebar = page.locator(".ms-header")
        wide = sidebar.bounding_box()["width"]
        page.get_by_role("button", name="Collapse sidebar").press("Enter")
        assert sidebar.bounding_box()["width"] < wide
        expect(primary.locator("svg")).to_have_count(3)
        primary.get_by_role("link", name="Inventory").click()
        expect(page.get_by_role("button", name="Expand sidebar")).to_have_attribute("aria-expanded", "false")
        inventory = page.get_by_role("navigation", name="Inventory")
        inventory.get_by_role("link", name="Categories").click()
        expect(inventory.locator("[aria-current]")).to_have_accessible_name("Categories")
        page.get_by_role("button", name="Expand sidebar").click()
        assert sidebar.bounding_box()["width"] == wide
        page.locator(".ms-brand").click()
        page.get_by_role("link", name="View parts").click()
        expect(page).to_have_url(re.compile(r"/parts/\?stock=out$"))
        expect(rows(page)).to_have_count(3)
        expect(page.locator("#parts-results")).to_contain_text("1 MΩ resistor")

        # Parts: list, live search, filters, stock adjustment.
        page.goto(BASE + "/parts/")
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
        expect(page.locator("#parts-results h2")).to_have_text("Parts (1)")
        expect(page).to_have_url(re.compile(r"q=100"))
        page.get_by_role("link", name="Clear").click()
        expect(rows(page)).to_have_count(28)
        expect(page.locator("#parts-status")).to_have_text("Parts shown: 28.")

        older_filter = re.compile(r"/parts/\?.*[?&]category=&.*[&]stock=out")
        delayed = []
        page.route(older_filter, delayed.append)
        with page.expect_request(older_filter):
            page.select_option("#stock", label="Out of stock")
        before_abort = len(errors)
        with page.expect_event("requestfailed", predicate=lambda request: older_filter.search(request.url)):
            page.select_option("#category", label="Resistors")
        # htmx 2.0.4 logs both events for the deliberate hx-sync cancellation above.
        if errors[before_abort:] == ["console error: htmx:afterRequest", "console error: htmx:sendAbort"]:
            del errors[before_abort:]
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

        save = page.get_by_role("button", name="Save", exact=True)
        expect(save).to_be_disabled()
        original_category = page.locator("#category").input_value()
        page.select_option("#category", value="")
        expect(save).to_be_enabled()
        page.select_option("#category", value=original_category)
        expect(save).to_be_disabled()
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

        # Tickets: payment status, filters, live search.
        page.get_by_role("navigation", name="Primary").get_by_text("Repairs").click()
        expect(page.locator("#tickets-results tbody tr")).to_have_count(6)
        expect(page.locator("#tickets-results th")).to_have_text(["ID", "Device", "Customer", "Status"])
        expect(page.locator(".repair-device", has_text="X1")).to_contain_text("Acme X1")
        expect(page.locator("#tickets-results tbody tr", has_text="P2").locator(".ticket-status")).to_have_text("Payment due")
        expect(page.locator("#tickets-status")).to_have_text("Repairs shown: 6.")
        page.select_option("#status", label="Closed")
        expect(page.locator("#tickets-results tbody tr")).to_have_count(4)
        page.select_option("#status", label="Any status")
        expect(page.locator("#tickets-results tbody tr")).to_have_count(6)
        page.select_option("#picked", label="Picked up")
        expect(page.locator("#tickets-results tbody tr")).to_have_count(1)
        page.get_by_role("link", name="Clear").click()
        expect(page.locator("#tickets-results tbody tr")).to_have_count(6)
        page.fill("#q", "P2")
        expect(page.locator("#tickets-results tbody tr")).to_have_count(1)
        expect(page.locator("#tickets-status")).to_have_text("Repairs shown: 1.")
        expect(page.locator("#tickets-results h2")).to_have_text("Repairs (1)")
        expect(page.locator("#q")).to_be_focused()
        page.get_by_role("link", name="Clear").click()
        expect(page.locator("#tickets-results tbody tr")).to_have_count(6)

        # Ticket 1: parts-used window consumes and restores stock.
        page.locator("#tickets-results tbody tr", has_text="X1").get_by_role("link").first.click()
        expect(page).to_have_url(re.compile(r"/tickets/1(?:\?.*)?$"))
        expect(page.locator("#repair-title")).to_contain_text("#1 · Acme X1")
        for button in ("#save-repair-details", "#save-repair-report", "#save-repair-status", "#save-prices"):
            expect(page.locator(button)).to_be_disabled()
        page.fill("#diagnosis_report", "Internal cost breakdown")
        page.fill("#repair_report", "Unsaved report draft")
        expect(page.locator("#save-repair-report")).to_be_enabled()
        expect(page.locator("#save-repair-details")).to_be_disabled()
        page.fill("#brand", "Acme draft")
        page.fill("#parts", "45.50")
        page.get_by_role("button", name="Save repair details").click()
        expect(page.locator("#notice")).to_contain_text("Repair details saved.")
        expect(page.locator("#repair-details .ms-notice")).to_be_visible()
        expect(page.locator("#save-repair-details")).to_be_disabled()
        expect(page.locator("#save-prices")).to_be_enabled()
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
        expect(page.locator("#diagnosis_report")).to_have_value("Internal cost breakdown")
        page.emulate_media(media="print")
        expect(page.locator("#diagnosis_report")).to_be_hidden()
        expect(page.locator("#repair-print")).to_be_visible()
        expect(page.locator("#repair-print")).to_contain_text("Unsaved report draft")
        expect(page.locator("#repair-print")).not_to_contain_text("Internal cost breakdown")
        page.emulate_media(media="screen")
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
        page.fill("#repair_report", "Pending report")
        page.select_option("#repair-state", label="Closed · repaired")
        expect(page.locator("#save-repair-status")).to_be_enabled()
        page.select_option("#repair-state", label="Open")
        expect(page.locator("#save-repair-status")).to_be_disabled()
        expect(page.locator("#price-preview")).to_be_hidden()
        page.fill("#parts", "9.50")
        expect(page.locator("#total")).to_have_text("9.50")
        page.fill("#diagnosis", "20.00")
        expect(page.locator("#total")).to_have_text("29.50")
        page.fill("#diagnosis", "0.00")
        expect(page.locator("#saved-total")).to_have_text("0.00")
        page.get_by_role("button", name="Save prices").click()
        expect(page.locator("#saved-total")).to_have_text("9.50")
        expect(page.locator("#save-prices")).to_be_disabled()
        expect(page.locator("#price-preview")).to_be_hidden()
        page.get_by_role("link", name="Add photos").click()
        page.locator("#photo-upload [name=caption]").fill("Intake draft")
        page.select_option("#repair-state", label="Closed · repaired")
        page.select_option("#repair-pickup", label="Picked up")
        page.select_option("#repair-payment", label="Paid")
        page.get_by_role("button", name="Save status").click()
        expect(page.locator("#notice")).to_contain_text("Status saved.")
        expect(page.locator("#repair-title")).to_contain_text("Closed")
        expect(page.locator("#save-repair-status")).to_be_disabled()
        expect(page.locator("#save-repair-report")).to_be_enabled()
        page.fill("#repair_report", "")
        expect(page.locator("#save-repair-report")).to_be_disabled()
        expect(page.locator("#photo-upload [name=caption]")).to_have_value("Intake draft")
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
        expect(page.locator("#customers-results h2")).to_have_text("Customers (1)")
        expect(page.locator("#customers-status")).to_have_text("Customers shown: 1.")
        page.get_by_role("link", name="Ada Lovelace").click()
        expect(page.locator("h1").first).to_have_text("Ada Lovelace")
        expect(save).to_be_disabled()
        page.fill("#name", "Ada")
        expect(save).to_be_enabled()
        page.fill("#name", "Ada Lovelace")
        expect(save).to_be_disabled()
        expect(page.locator("tbody tr")).to_have_count(2)
        contact, repairs = page.locator("section.ms-panel").all()
        assert contact.evaluate("el => el.getBoundingClientRect().bottom") < repairs.bounding_box()["y"]
        header = repairs.locator(".ms-panel__header")
        assert header.bounding_box()["height"] == contact.locator(".ms-panel__header").bounding_box()["height"]
        header.get_by_role("link", name="New repair").click()
        expect(page.locator("#customer")).to_have_value("1")
        page.get_by_role("link", name="Customers").first.click()
        page.get_by_role("link", name="New customer").click()
        page.fill("#name", "Browser customer")
        page.get_by_role("button", name="Save").click()
        expect(page.locator(".ms-notice")).to_contain_text("Saved.")
        page.get_by_text("Delete customer…").click()
        page.get_by_role("button", name="Confirm delete").click()
        expect(page).to_have_url(re.compile(r"/customers/$"))
        expect(page.locator("#customers-results tbody tr")).to_have_count(4)

        # Create, rename and delete both kinds of inventory labels.
        page.get_by_role("link", name="Inventory").click()
        for area, noun, count in (("Categories", "category", 7), ("Locations", "location", 6)):
            inventory.get_by_text(area).click()
            page.get_by_role("link", name=f"New {noun}").click()
            for name, action in ((f"Browser {noun}", "created"), (f"Renamed {noun}", "saved")):
                page.fill("#name", name)
                page.get_by_role("button", name="Save").click()
                expect(page.locator(".ms-notice")).to_contain_text(f"{noun.capitalize()} {action}.")
                expect(page.locator("#name")).to_have_value(name)
            page.get_by_text(f"Delete {noun}…").click()
            page.get_by_role("button", name=f"Delete {noun}", exact=True).click()
            expect(page).to_have_url(f"{BASE}/{area.lower()}/?notice={noun}-deleted")
            expect(page.locator("tbody tr")).to_have_count(count)

        # 404 page.
        page.goto(f"{BASE}/parts/999999")
        expect(page.locator("h2")).to_have_text("Not found")

        # Mobile: same links, keyboard disclosure and outside dismissal.
        page.set_viewport_size({"width": 320, "height": 700})
        page.goto(BASE + "/")
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        expect(primary).to_be_hidden()
        page.get_by_role("button", name="Open menu").click()
        expect(primary.get_by_role("link")).to_have_text(["Customers", "Repairs", "Inventory"])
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
        page.get_by_role("button", name="Open menu").click()
        inventory.get_by_text("Locations").click()
        page.get_by_role("button", name="Open menu").click()
        expect(inventory.locator("[aria-current]")).to_have_text("Locations")
        page.go_back()
        if not inventory.is_visible():
            page.get_by_role("button", name="Open menu").click()
        expect(inventory.locator("[aria-current]")).to_have_text("Parts")
        page.keyboard.press("Escape")
        expect(page.get_by_role("button", name="Open menu")).to_be_focused()
        page.locator(".ms-brand").click()
        expect(page).to_have_url(BASE + "/")
        page.screenshot(path=str(SHOTS / "mobile.png"), full_page=True)
        # Mobile and 200% zoom equivalent.
        for width, height in ((320, 700), (640, 450), (1000, 700)):
            page.set_viewport_size({"width": width, "height": height})
            for path in ("/", "/tickets/1", "/tickets/new", "/tickets/", "/customers/", "/parts/"):
                page.goto(BASE + path)
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), (width, path)
                if path == "/tickets/":
                    assert page.locator("#tickets-results .ms-table-wrap").evaluate(
                        "el => el.scrollWidth <= el.clientWidth"
                    ), width
                    assert page.locator(".ticket-filters select").evaluate_all("""selects => selects.every(el => {
                        const width = el.offsetWidth;
                        el.style.width = "max-content";
                        const needed = el.offsetWidth;
                        el.style.width = "";
                        return width >= needed;
                    })"""), width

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
        expect(banner).to_contain_text("Repair updated elsewhere.")
        expect(page.locator("#repair_report")).to_have_value("Keep this local draft")

        page.once("dialog", lambda dialog: dialog.dismiss())
        banner.get_by_role("button", name="Reload repair").click()
        expect(page.locator("#repair_report")).to_have_value("Keep this local draft")
        page.once("dialog", lambda dialog: dialog.accept())
        banner.get_by_role("button", name="Reload repair").click()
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
