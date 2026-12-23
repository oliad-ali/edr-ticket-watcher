import os
import re
import requests
from playwright.sync_api import sync_playwright

PORTAL_URL = "https://passenger.edrsc.com/"
BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]

SEAT_PATTERN = re.compile(r"(\d+)\s+seats?\s+(?:available|left)", re.IGNORECASE)
DATE_SELECTOR = (
    "[role='gridcell'] button, .rdp-day:not(.rdp-day_outside), button[data-day]"
)


def notify_telegram(text: str) -> None:
    requests.post(
        f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
        json={"chat_id": CHAT_ID, "text": text, "disable_web_page_preview": True},
        timeout=20,
    ).raise_for_status()


def is_date_disabled(el) -> bool:
    aria_disabled = (el.get_attribute("aria-disabled") or "").lower()
    disabled_attr = el.get_attribute("disabled") is not None
    cls = (el.get_attribute("class") or "").lower()
    return aria_disabled == "true" or disabled_attr or any(
        token in cls for token in ("disabled", "gray", "grey", "inactive", "past")
    )


def select_one_way_form(page) -> None:
    page.goto(PORTAL_URL, wait_until="networkidle", timeout=45000)

    one_way = page.get_by_role("button", name=re.compile(r"^one\s*way$", re.I)).or_(
        page.get_by_text(re.compile(r"^one\s*way$", re.I)).first
    )
    if one_way.count():
        one_way.first.click()

    selects = page.locator("select")
    if selects.count() >= 2:
        selects.nth(0).select_option(label=re.compile("adama", re.I))
        selects.nth(1).select_option(label=re.compile("dire dawa", re.I))

    nat_select = page.locator("select", has_text=re.compile("ethiopian", re.I)).first
    if nat_select.count():
        nat_select.select_option(label=re.compile("ethiopian", re.I))


def scan_adama_diredawa_oneway() -> list[str]:
    findings: list[str] = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1366, "height": 900})
        select_one_way_form(page)

        date_trigger = page.locator(
            "input[type='date'], [data-testid*='date'], button:has-text('Date'), button:has-text('Departure')"
        ).first
        date_trigger.click()

        day_buttons = page.locator(DATE_SELECTOR)
        enabled_dates: list[tuple[str, int]] = []
        for idx in range(day_buttons.count()):
            btn = day_buttons.nth(idx)
            label = (btn.get_attribute("aria-label") or btn.inner_text() or "").strip()
            if label and not is_date_disabled(btn):
                enabled_dates.append((label, idx))

        page.keyboard.press("Escape")

        for label, idx in enabled_dates:
            page.locator(
                "input[type='date'], [data-testid*='date'], button:has-text('Date'), button:has-text('Departure')"
            ).first.click()

            day_buttons = page.locator(DATE_SELECTOR)
            if idx >= day_buttons.count():
                continue
            day_buttons.nth(idx).click()

            page.get_by_role("button", name=re.compile(r"^search(\s+trains)?$", re.I)).first.click()
            page.wait_for_timeout(2500)

            body_text = page.inner_text("body")
            if re.search(r"fully\s*booked", body_text, re.IGNORECASE):
                select_one_way_form(page)
                continue

            matches = SEAT_PATTERN.findall(body_text)
            if matches:
                findings.append(f"{label}: {', '.join(matches)}")

            select_one_way_form(page)

        browser.close()

    return findings


def main() -> None:
    findings = scan_adama_diredawa_oneway()
    if findings:
        msg = (
            "EDR One Way (Adama -> Dire Dawa, Ethiopian):\n"
            + "\n".join(f"• {item} seat(s) available" for item in findings)
            + f"\n{PORTAL_URL}"
        )
        notify_telegram(msg)
        print("Alert sent:", findings)
    else:
        print("No available seats found.")


if __name__ == "__main__":
    main()
