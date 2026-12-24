import os
import re
import time
from datetime import datetime, timedelta, timezone
import requests
from playwright.sync_api import sync_playwright

PORTAL_URL = "https://passenger.edrsc.com/"
BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]

CHAT_IDS = [
    cid.strip()
    for cid in re.split(r"[\s,;]+", os.environ["TELEGRAM_CHAT_ID"].strip())
    if cid.strip()
]
CHAT_ID = CHAT_IDS[0] if CHAT_IDS else ""

EAT = timezone(timedelta(hours=3))

SCREENSHOT_PATH = "debug_page.png"
CALENDAR_DEBUG_PATH = "calendar_debug.png"
STATION_DEBUG_PATH = "station_debug.png"

# 0 = scan ALL available enabled dates from today onward.
MAX_DATES_PER_RUN = int(os.environ.get("MAX_DATES_PER_RUN", "0"))
MAX_RUN_SECONDS = int(os.environ.get("MAX_RUN_SECONDS", "300"))

# Per-leg parity filters ("all" | "odd" | "even")
ADM_DIR_PARITY = os.environ.get("ADM_DIR_PARITY", "odd").strip().lower()
DIR_ADM_PARITY = os.environ.get("DIR_ADM_PARITY", "even").strip().lower()

# Send a Telegram report on every run (even when all checked dates are fully booked).
SEND_EVERY_RUN = os.environ.get("SEND_EVERY_RUN", "true").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)

LEGS = [
    ("Adama", "ADM", "Dire Dawa", "DIR", ADM_DIR_PARITY),
    ("Dire Dawa", "DIR", "Adama", "ADM", DIR_ADM_PARITY),
]

CLASS_LEFT_PATTERN = re.compile(
    r"(Regular Seat|Economy Bed|VIP Bed)\s+(\d+)\s+left", re.IGNORECASE
)
FALLBACK_SEAT_PATTERN = re.compile(
    r"(\d+)\s+seats?\s+(?:available|left)", re.IGNORECASE
)
FULLY_BOOKED_DATE_PATTERN = re.compile(
    r"fully\s+booked\s+on\s+([A-Za-z]+\s+\d{1,2},\s+\d{4})", re.IGNORECASE
)
FULLY_BOOKED_PATTERNS = [
    re.compile(r"\bfully\s+booked\b", re.IGNORECASE),
    re.compile(r"\bno\s+trains?\s+(?:available|found)\b", re.IGNORECASE),
    re.compile(r"\bsold\s+out\b", re.IGNORECASE),
    re.compile(r"\bno\s+seats?\s+available\b", re.IGNORECASE),
]

DATE_SELECTOR = (
    "button.aspect-square, "
    "[role='gridcell'] button, [role='gridcell'], "
    ".rdp-day:not(.rdp-day_outside), button[data-day]"
)
BACKDROP_SELECTOR = "div.fixed.inset-0"


def send_telegram_message(bot_token: str, text: str, parse_mode: str = "Markdown") -> None:
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    for chat_id in CHAT_IDS:
        try:
            r = requests.post(
                url,
                json={
                    "chat_id": chat_id,
                    "text": text,
                    "parse_mode": parse_mode,
                    "disable_web_page_preview": True,
                },
                timeout=20,
            )
            if r.status_code >= 300:
                print(f"[tg] failed {chat_id}: {r.status_code} {r.text}")
        except Exception as e:
            print(f"[tg] error {chat_id}: {e}")


def notify_telegram(text: str) -> None:
    send_telegram_message(BOT_TOKEN, text, parse_mode="Markdown")



def is_date_disabled(el) -> bool:
    disabled_attr = el.get_attribute("disabled") is not None
    aria_disabled = (el.get_attribute("aria-disabled") or "").lower() == "true"
    cls = (el.get_attribute("class") or "").lower()
    return disabled_attr or aria_disabled or "cursor-not-allowed" in cls


def matches_parity(day_label: str, parity_filter: str) -> bool:
    if parity_filter == "all":
        return True
    if not re.fullmatch(r"\d{1,2}", day_label.strip()):
        return True
    day_num = int(day_label.strip())
    if parity_filter == "odd":
        return day_num % 2 == 1
    if parity_filter == "even":
        return day_num % 2 == 0
    return True


def close_calendar_if_open(page) -> None:
    backdrop = page.locator(BACKDROP_SELECTOR).first
    if not backdrop.count() or not backdrop.is_visible():
        return

    for label in (r"^(close|done|cancel|apply|ok)$",):
        btn = page.locator("button:visible").filter(has_text=re.compile(label, re.I)).first
        if btn.count():
            try:
                btn.click(timeout=3000)
                page.wait_for_timeout(300)
                break
            except Exception:
                pass

    if backdrop.is_visible():
        try:
            page.keyboard.press("Escape")
            page.wait_for_timeout(400)
        except Exception:
            pass

    if backdrop.is_visible():
        try:
            backdrop.click(position={"x": 10, "y": 10}, force=True, timeout=3000)
            page.wait_for_timeout(300)
        except Exception:
            pass

    try:
        backdrop.wait_for(state="detached", timeout=4000)
    except Exception:
        pass


def find_date_trigger(page):
    close_calendar_if_open(page)
    desktop = page.locator("div.hidden.md\\:block").first
    scope = desktop if desktop.count() and desktop.is_visible() else page

    candidates = [
        scope.locator("button:visible").filter(
            has_text=re.compile(
                r"depart|date|select\s*date|\b[A-Z][a-z]{2}\s+\d{1,2}\b", re.I
            )
        ),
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
        for i in range(loc.count()):
            el = loc.nth(i)
            if el.is_visible() and not el.is_disabled():
                return el

    visible_buttons = page.locator("button:visible")
    labels = [
        " ".join((visible_buttons.nth(i).inner_text() or "").split())[:50]
        for i in range(min(visible_buttons.count(), 15))
    ]
    raise RuntimeError(
        f"Could not find an enabled visible date picker trigger. Visible buttons sample: {labels}"
    )


def save_screenshot(page, path: str) -> None:
    try:
        page.screenshot(path=path, full_page=True, timeout=15000)
        print(f"Saved screenshot to {path}")
    except Exception as shot_err:
        print(f"Could not save screenshot ({path}): {shot_err}")


def fill_station_input(
    page, placeholder_regex: str, station_name: str, station_code: str
) -> None:
    inputs = page.locator("input[placeholder]:visible")
    target = None
    for i in range(inputs.count()):
        ph = (inputs.nth(i).get_attribute("placeholder") or "").strip()
        if re.search(placeholder_regex, ph, re.I):
            target = inputs.nth(i)
            break

    if target is None:
        print(f"Station input matching /{placeholder_regex}/ not found.")
        return

    target.scroll_into_view_if_needed()
    target.click(timeout=8000)
    target.fill("")
    target.type(station_name, delay=80)
    page.wait_for_timeout(700)

    name_regex = re.compile(rf"^\s*{re.escape(station_name)}\s*$", re.I)
    code_regex = re.compile(rf"^\s*{re.escape(station_code)}\s*$", re.I)

    dropdown_btns = page.locator("button:visible").filter(
        has=page.locator("span", has_text=name_regex)
    )
    if dropdown_btns.count() == 0:
        dropdown_btns = page.locator("button:visible").filter(
            has=page.locator("span", has_text=code_regex)
        )
    if dropdown_btns.count() == 0:
        dropdown_btns = page.locator("button:visible").filter(
            has_text=re.compile(
                rf"\b({re.escape(station_name)}|{re.escape(station_code)})\b", re.I
            )
        )

    clicked = False
    for i in range(dropdown_btns.count()):
        cand = dropdown_btns.nth(i)
        txt = " ".join((cand.inner_text() or "").split())
        if len(txt) <= 60 and not re.search(
            r"search|depart|destination|passenger|one way|round trip", txt, re.I
        ):
            try:
                cand.click(timeout=4000)
                page.wait_for_timeout(350)
                clicked = True
                print(f"Selected station '{station_name}' ({station_code}) via button: {txt}")
                break
            except Exception:
                continue

    if not clicked:
        page.keyboard.press("ArrowDown")
        page.wait_for_timeout(150)
        page.keyboard.press("Enter")
        page.wait_for_timeout(300)
        val = (target.input_value() or "").strip()
        print(f"Fallback station '{station_name}' -> input_value='{val}'")
        if station_name.lower() not in val.lower() and station_code.lower() not in val.lower():
            save_screenshot(page, STATION_DEBUG_PATH)


def select_ethiopian_nationality(page) -> None:
    pax_btn = (
        page.locator("button:visible")
        .filter(has_text=re.compile(r"passenger|nationality", re.I))
        .first
    )
    if not pax_btn.count():
        return

    pax_btn.click(timeout=6000)
    page.wait_for_timeout(400)

    nat_select = page.locator("select:visible").first
    if nat_select.count():
        try:
            nat_select.select_option(label=re.compile("ethiopian", re.I))
            print("Selected Ethiopian in passenger select.")
        except Exception:
            pass
    else:
        eth_option = (
            page.locator("button:visible, [role='option']:visible, label:visible")
            .filter(has_text=re.compile(r"\bethiopian\b", re.I))
            .first
        )
        if eth_option.count():
            eth_option.click(timeout=4000)
            print("Selected Ethiopian option.")

    for done_label in (r"^(done|apply|confirm|save|ok)$",):
        done_btn = (
            page.locator("button:visible")
            .filter(has_text=re.compile(done_label, re.I))
            .first
        )
        if done_btn.count():
            try:
                done_btn.click(timeout=3000)
                page.wait_for_timeout(250)
                break
            except Exception:
                pass


def select_one_way_form(
    page,
    origin_name: str,
    origin_code: str,
    dest_name: str,
    dest_code: str,
    reload_page: bool = True,
) -> None:
    if reload_page:
        page.goto(PORTAL_URL, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_load_state("networkidle", timeout=20000)

    one_way = (
        page.locator("button:visible")
        .filter(has_text=re.compile(r"^one\s*way$", re.I))
        .first
    )
    if one_way.count():
        one_way.click(timeout=6000)

    fill_station_input(page, r"departure\s*station|from", origin_name, origin_code)
    fill_station_input(page, r"destination\s*station|to", dest_name, dest_code)
    select_ethiopian_nationality(page)


def is_fully_booked_card_visible(page) -> tuple[bool, str]:
    body_text = " ".join((page.inner_text("body") or "").split())
    if any(pat.search(body_text) for pat in FULLY_BOOKED_PATTERNS):
        m = FULLY_BOOKED_DATE_PATTERN.search(body_text)
        return True, (m.group(1) if m else "")
    return False, ""


def click_change_date_if_present(page) -> bool:
    change_btn = (
        page.locator("div.card button:visible, button.btn-primary:visible")
        .filter(has_text=re.compile(r"change\s+date", re.I))
        .first
    )
    if change_btn.count():
        change_btn.scroll_into_view_if_needed()
        change_btn.click(timeout=10000)
        page.wait_for_timeout(600)
        return True
    return False


def extract_result_cards(page, fallback_day_label: str) -> list[str]:
    cards = page.locator("div.card:visible")
    results: list[str] = []

    for i in range(cards.count()):
        card_text = " ".join((cards.nth(i).inner_text() or "").split())
        if not card_text or any(pat.search(card_text) for pat in FULLY_BOOKED_PATTERNS):
            continue

        train_match = re.search(r"\b(EDR-\d+)\b", card_text, re.IGNORECASE)
        train_code = train_match.group(1).upper() if train_match else "Train"

        price_match = re.search(r"(ETB\s*[\d,]+(?:\.\d+)?)", card_text, re.IGNORECASE)
        price = price_match.group(1) if price_match else ""

        route_date_match = re.search(
            r"([A-Za-z]{3}\s+\d{1,2}\s*·\s*(?:Morning|Afternoon|Evening|Night))",
            card_text,
            re.IGNORECASE,
        )
        slot_label = (
            route_date_match.group(1)
            if route_date_match
            else f"Day {fallback_day_label}"
        )

        class_matches = CLASS_LEFT_PATTERN.findall(card_text)
        if class_matches:
            non_zero = [
                (cls_name, int(num))
                for cls_name, num in class_matches
                if int(num) > 0
            ]
            if non_zero:
                counts_str = ", ".join(
                    f"{cls_name}: {num} left" for cls_name, num in non_zero
                )
                price_part = f" | {price}" if price else ""
                results.append(
                    f"{slot_label} ({train_code}{price_part}) -> {counts_str}"
                )
        else:
            fallback_nums = FALLBACK_SEAT_PATTERN.findall(card_text)
            if fallback_nums:
                results.append(
                    f"{slot_label} ({train_code}) -> {', '.join(fallback_nums)} seat(s) available"
                )

    return results


def collect_enabled_dates(page) -> list[str]:
    try:
        page.locator(f"{DATE_SELECTOR}:visible").first.wait_for(
            state="visible", timeout=5000
        )
    except Exception:
        page.wait_for_timeout(800)

    vis_locator = page.locator(f"{DATE_SELECTOR}:visible")
    vis_count = vis_locator.count()
    print(f"Calendar locator visible count: {vis_count}")

    today_day = datetime.now(EAT).day
    enabled_dates: list[str] = []
    disabled_count = 0
    seen_labels: set[str] = set()

    for idx in range(vis_count):
        btn = vis_locator.nth(idx)
        label = (btn.inner_text() or btn.get_attribute("aria-label") or "").strip()
        if not re.fullmatch(r"\d{1,2}", label):
            continue
        if is_date_disabled(btn):
            disabled_count += 1
            continue
        day_num = int(label)
        if day_num < today_day and len(enabled_dates) == 0 and day_num > 20:
            continue
        if label not in seen_labels:
            seen_labels.add(label)
            enabled_dates.append(label)

    print(
        f"Calendar day summary -> enabled: {len(enabled_dates)}, disabled/unreleased: {disabled_count}"
    )
    return enabled_dates


def click_search_button(page) -> None:
    search_btn = (
        page.locator(
            "button[type='submit']:visible, button.btn-primary:visible, button:visible"
        )
        .filter(has_text=re.compile(r"^search(\s+trains)?$", re.I))
        .first
    )
    search_btn.scroll_into_view_if_needed()
    search_btn.click(timeout=15000)


def open_calendar_and_find_day(page, label: str):
    trigger = find_date_trigger(page)
    trigger.scroll_into_view_if_needed()
    trigger.click(timeout=15000)
    try:
        page.locator(f"{DATE_SELECTOR}:visible").first.wait_for(
            state="visible", timeout=5000
        )
    except Exception:
        page.wait_for_timeout(800)

    day_buttons = page.locator(f"{DATE_SELECTOR}:visible")
    for i in range(day_buttons.count()):
        cand = day_buttons.nth(i)
        txt = (cand.inner_text() or cand.get_attribute("aria-label") or "").strip()
        if txt == label and not is_date_disabled(cand):
            return cand
    return None


def scan_leg(
    page,
    origin_name: str,
    origin_code: str,
    dest_name: str,
    dest_code: str,
    parity_filter: str,
    started_at: float,
) -> list[str]:
    findings: list[str] = []
    route_tag = f"{origin_code}_{dest_code}".lower()
    print(f"\n=== Scanning {origin_name} -> {dest_name} (parity={parity_filter}) ===")

    select_one_way_form(
        page, origin_name, origin_code, dest_name, dest_code, reload_page=True
    )

    trigger = find_date_trigger(page)
    trigger.scroll_into_view_if_needed()
    trigger.click(timeout=15000)

    enabled_dates = collect_enabled_dates(page)
    if not enabled_dates:
        save_screenshot(page, f"calendar_{route_tag}.png")
        findings.append("Calendar: no enabled dates found")
        return findings

    close_calendar_if_open(page)

    if parity_filter in ("odd", "even"):
        before_parity = len(enabled_dates)
        enabled_dates = [
            lbl for lbl in enabled_dates if matches_parity(lbl, parity_filter)
        ]
        print(
            f"Parity filter ({parity_filter}): kept {len(enabled_dates)} of {before_parity} enabled dates."
        )

    total_enabled = len(enabled_dates)
    if MAX_DATES_PER_RUN > 0:
        enabled_dates = enabled_dates[:MAX_DATES_PER_RUN]
    print(
        f"Scanning {len(enabled_dates)} of {total_enabled} candidate dates "
        f"(MAX_DATES_PER_RUN={MAX_DATES_PER_RUN}, parity={parity_filter})."
    )

    if not enabled_dates:
        findings.append(f"Calendar: 0 dates matched parity ({parity_filter})")
        return findings

    for checked_count, label in enumerate(enabled_dates, start=1):
        elapsed = time.monotonic() - started_at
        if elapsed >= MAX_RUN_SECONDS:
            reason = (
                f"Stopped after {checked_count - 1} dates "
                f"(elapsed {elapsed:.1f}s >= MAX_RUN_SECONDS={MAX_RUN_SECONDS}s)"
            )
            print(reason)
            findings.append(reason)
            break

        target_btn = open_calendar_and_find_day(page, label)
        if target_btn is None:
            reason = f"Day {label}: skipped (no longer enabled or not in calendar)"
            print(reason)
            findings.append(reason)
            close_calendar_if_open(page)
            continue

        target_btn.click(timeout=15000)
        close_calendar_if_open(page)

        click_search_button(page)
        page.wait_for_timeout(3000)

        fully_booked, booked_date = is_fully_booked_card_visible(page)
        if fully_booked:
            status = (
                f"Day {label}"
                + (f" ({booked_date})" if booked_date else "")
                + ": fully booked"
            )
            print(status)
            findings.append(status)
            if not click_change_date_if_present(page):
                select_one_way_form(
                    page, origin_name, origin_code, dest_name, dest_code, reload_page=True
                )
            continue

        card_findings = extract_result_cards(page, label)
        if card_findings:
            findings.extend(card_findings)
        else:
            card_count = page.locator("div.card:visible").count()
            snippet = " ".join((page.inner_text("body") or "").split())[:140]
            status = (
                f"Day {label}: no seat cards / 0 left (cards={card_count}) — {snippet}"
            )
            print(status)
            findings.append(status)
            save_screenshot(page, f"result_day_{route_tag}_{label}.png")

        if not click_change_date_if_present(page):
            select_one_way_form(
                page, origin_name, origin_code, dest_name, dest_code, reload_page=True
            )

    return findings


def _has_positive_seats(item: str) -> bool:
    lower = item.lower()
    if "no seat cards" in lower or "0 left" in lower or "fully booked" in lower:
        return False
    if "->" not in item:
        return False
    return bool(
        re.search(
            r"(?::\s*([1-9]\d*)\s+left|\b([1-9]\d*)\s+seat\(s\)\s+available)",
            item,
            re.IGNORECASE,
        )
    )


def main() -> None:
    started_at = time.monotonic()
    sections: list[str] = []
    any_available = False

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1366, "height": 900})
        try:
            for origin_name, origin_code, dest_name, dest_code, parity in LEGS:
                leg_label = f"{origin_name} -> {dest_name} ({parity})"
                try:
                    findings = scan_leg(
                        page,
                        origin_name,
                        origin_code,
                        dest_name,
                        dest_code,
                        parity,
                        started_at,
                    )
                except Exception as leg_err:
                    save_screenshot(
                        page, f"debug_{origin_code.lower()}_{dest_code.lower()}.png"
                    )
                    findings = [f"Error scanning leg: {leg_err}"]
                    print(f"Leg failed ({leg_label}): {leg_err}")

                available = [item for item in findings if _has_positive_seats(item)]
                other = [item for item in findings if item not in available]
                if available:
                    any_available = True
                    lines = [f"• {item}" for item in available]
                    if other:
                        lines.append("Other dates:")
                        lines.extend(f"• {item}" for item in other)
                    sections.append(f"[{leg_label}] SEATS AVAILABLE:\n" + "\n".join(lines))
                else:
                    lines = other if other else ["No enabled/matching dates or no cards returned."]
                    sections.append(
                        f"[{leg_label}]:\n" + "\n".join(f"• {item}" for item in lines)
                    )
        finally:
            browser.close()

    header = (
        "EDR Both Directions (made by Oliad Ali) — SEATS AVAILABLE:"
        if any_available
        else "EDR Both Directions (made by Oliad Ali) — REPORT:"
    )
    msg = f"{header}\n\n" + "\n\n".join(sections) + f"\n\n{PORTAL_URL}"

    if any_available:
        notify_telegram(msg)
        print("Combined alert sent.")
    elif SEND_EVERY_RUN:
        notify_telegram(msg)
        print("Combined status report sent.")
    else:
        print(msg)


if __name__ == "__main__":
    main()
