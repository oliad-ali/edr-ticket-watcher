import os
import re
import time
import requests
from playwright.sync_api import sync_playwright

PORTAL_URL = "https://passenger.edrsc.com/"
BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]

SCREENSHOT_PATH = "debug_page.png"
CALENDAR_DEBUG_PATH = "calendar_debug.png"

# Cap how many non-grayed-out dates are searched per GitHub Actions run.
# Set MAX_DATES_PER_RUN=0 to scan all enabled dates without capping.
MAX_DATES_PER_RUN = int(os.environ.get("MAX_DATES_PER_RUN", "7"))
MAX_RUN_SECONDS = int(os.environ.get("MAX_RUN_SECONDS", "300"))

# Matches e.g. "12 seat available", "4 seats available", "1014 seats left"
SEAT_PATTERN = re.compile(r"(\d+)\s+seats?\s+(?:available|left)", re.IGNORECASE)

DATE_SELECTOR = (
    "[role='gridcell'] button, [role='gridcell'], "
    ".rdp-day:not(.rdp-day_outside), button[data-day], "
    "table button, .calendar button, .datepicker button"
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
        token in cls for token in ("disabled", "gray", "grey", "inactive", "past", "outside")
    )


def find_date_trigger(page):
    candidates = [
        page.locator("button:visible").filter(
            has_text=re.compile(r"depart|date|select\s*date", re.I)
        ),
        page.locator(
            "input[type='date']:visible, "
            "input[placeholder*='date' i]:visible, "
            "input[placeholder*='depart' i]:visible"
        ),
        page.locator(
            "[data-testid*='date' i]:visible, "
            "[aria-label*='date' i]:visible, "
            "[aria-label*='depart' i]:visible"
        ),
    ]
    for loc in candidates:
        count = loc.count()
        for i in range(count):
            el = loc.nth(i)
            if el.is_visible():
                return el

    visible_buttons = page.locator("button:visible")
    labels = []
    for i in range(min(visible_buttons.count(), 15)):
        txt = " ".join((visible_buttons.nth(i).inner_text() or "").split())
        if txt:
            labels.append(txt[:50])
    raise RuntimeError(
        "Could not find a visible date picker trigger. "
        f"Visible buttons sample: {labels}"
    )


def save_screenshot(page, path: str) -> None:
    try:
        page.screenshot(path=path, full_page=True, timeout=15000)
        print(f"Saved screenshot to {path}")
    except Exception as shot_err:
        print(f"Could not save screenshot ({path}): {shot_err}")


def log_form_controls(page) -> None:
    selects = page.locator("select:visible")
    print(f"Visible <select> count: {selects.count()}")
    for i in range(min(selects.count(), 5)):
        opts = [
            " ".join((o.inner_text() or "").split())
            for o in selects.nth(i).locator("option").all()[:8]
        ]
        print(f"  select[{i}] options sample: {opts}")


def select_one_way_form(page) -> None:
    page.goto(PORTAL_URL, wait_until="domcontentloaded", timeout=45000)
    page.wait_for_load_state("networkidle", timeout=20000)

    one_way = page.get_by_role("button", name=re.compile(r"^one\s*way$", re.I)).or_(
        page.get_by_text(re.compile(r"^one\s*way$", re.I)).first
    )
    if one_way.count() and one_way.first.is_visible():
        one_way.first.click()

    selects = page.locator("select:visible")
    if selects.count() >= 2:
        selects.nth(0).select_option(label=re.compile("adama", re.I))
        selects.nth(1).select_option(label=re.compile("dire dawa", re.I))

    nat_select = page.locator("select:visible", has_text=re.compile("ethiopian", re.I)).first
    if nat_select.count() and nat_select.is_visible():
        nat_select.select_option(label=re.compile("ethiopian", re.I))


def collect_enabled_dates(page) -> list[tuple[str, int]]:
    page.wait_for_timeout(800)
    raw_count = page.locator(DATE_SELECTOR).count()
    vis_locator = page.locator(f"{DATE_SELECTOR}:visible")
    vis_count = vis_locator.count()
    print(f"Calendar locator counts -> raw: {raw_count}, visible: {vis_count}")

    enabled_dates: list[tuple[str, int]] = []
    for idx in range(vis_count):
        btn = vis_locator.nth(idx)
        label = (btn.get_attribute("aria-label") or btn.inner_text() or "").strip()
        if label and re.fullmatch(r"\d{1,2}", label) and not is_date_disabled(btn):
            enabled_dates.append((label, idx))

    if not enabled_dates:
        for idx in range(vis_count):
            btn = vis_locator.nth(idx)
            label = (btn.get_attribute("aria-label") or btn.inner_text() or "").strip()
            if label and not is_date_disabled(btn):
                enabled_dates.append((label, idx))

    return enabled_dates


def scan_adama_diredawa_oneway() -> list[str]:
    findings: list[str] = []
    started_at = time.monotonic()

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1366, "height": 900})
        try:
            select_one_way_form(page)
            log_form_controls(page)

            trigger = find_date_trigger(page)
            trigger.scroll_into_view_if_needed()
            trigger.click(timeout=15000)

            enabled_dates = collect_enabled_dates(page)
            if not enabled_dates:
                save_screenshot(page, CALENDAR_DEBUG_PATH)
                return findings

            page.keyboard.press("Escape")

            total_enabled = len(enabled_dates)
            if MAX_DATES_PER_RUN > 0:
                enabled_dates = enabled_dates[:MAX_DATES_PER_RUN]
            print(
                f"Scanning {len(enabled_dates)} of {total_enabled} enabled dates "
                f"(MAX_DATES_PER_RUN={MAX_DATES_PER_RUN})."
            )

            for checked_count, (label, idx) in enumerate(enabled_dates, start=1):
                elapsed = time.monotonic() - started_at
                if elapsed >= MAX_RUN_SECONDS:
                    print(
                        f"Stopping early after {checked_count - 1} dates "
                        f"(elapsed {elapsed:.1f}s >= MAX_RUN_SECONDS={MAX_RUN_SECONDS}s)."
                    )
                    break

                trigger = find_date_trigger(page)
                trigger.scroll_into_view_if_needed()
                trigger.click(timeout=15000)
                page.wait_for_timeout(600)

                day_buttons = page.locator(f"{DATE_SELECTOR}:visible")
                if idx >= day_buttons.count():
                    continue
                day_buttons.nth(idx).click(timeout=15000)

                search_btn = page.get_by_role(
                    "button", name=re.compile(r"^search(\s+trains)?$", re.I)
                ).first
                search_btn.click(timeout=15000)
                page.wait_for_timeout(2500)

                body_text = page.inner_text("body")
                if re.search(r"fully\s*booked", body_text, re.IGNORECASE):
                    select_one_way_form(page)
                    continue

                matches = SEAT_PATTERN.findall(body_text)
                if matches:
                    findings.append(f"{label}: {', '.join(matches)}")

                select_one_way_form(page)
        except Exception:
            save_screenshot(page, SCREENSHOT_PATH)
            raise
        finally:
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
