"""Snapshot: after the data is saved, save page dumps that later readers can be
built from. Never raises (except Cancelled), never changes what the run read
or saved; each function returns a short note for the done message.

- card(page): the YONO card pages. How many cards the "Select Card" carousel
  holds, and for each card its landing/statement page and its billed and
  unbilled lists.
- yono(page): Deposits > Manage Deposits and each deposit's detail page, then
  the savings account's Statements tab with its date picker open, to learn how
  far back history goes.

Dumps go to output/snapshot/debug (private, like the other dumps), so they
never push the run's own failure dumps out of output/debug.

SBI_SNAPSHOT=0 turns the step off.
"""
import os
import re
import time
from contextlib import suppress

from playwright.sync_api import Page

from . import config, transactions
from .guard import dump

ENABLED = os.environ.get("SBI_SNAPSHOT", "1") != "0"
SNAP_DIR = config.OUTPUT_DIR / "snapshot"
KEEP = 80                      # dumps kept (each is an .html and a .png)
BUDGET_S = 240                 # stop starting new steps after this long

# Seen in saved pages (output/card_page_3.html, output/debug/*cards-menu.html).
CARD_TILES = ".carousel .cc-card"
CARD_NUMBER = ".cardNumber"
CARD_PREV = "button[aria-label='Goto Previous']"
CARD_NEXT = "button[aria-label='Goto Next']"            # guessed from 'Goto Previous'
DEPOSITS_MENU = "a.menu-header-text[aria-label='Deposits']"
MANAGE_DEPOSITS = "a.dropdown-item[aria-label='Manage Deposits']"

# Text only: not in any saved page yet.
UNBILLED = re.compile(r"^unbilled", re.I)
BILLED = re.compile(r"^billed$|^billed transactions$", re.I)
STATEMENT = re.compile(r"^(view )?statements?$|^statement details|^e-?statements?$", re.I)
DEPOSIT_DETAIL = re.compile(r"^(view )?details?$|^view more$|^more details$", re.I)
DATE_TOGGLE = "mat-datepicker-toggle button, button[aria-label*='calendar' i], input[placeholder*='date' i]"


class _Snap:
    def __init__(self, page: Page, name: str):
        self.page, self.name = page, name
        self.start = time.monotonic()
        self.saved = 0
        self.errors: list[str] = []

    def over_budget(self) -> bool:
        return time.monotonic() - self.start > BUDGET_S

    def dump(self, step: str) -> None:
        try:
            dump(self.page, SNAP_DIR, f"snap-{self.name}-{step}", keep=KEEP)
            self.saved += 1
        except Exception as exc:
            self.errors.append(f"{step}: {type(exc).__name__}")

    def click(self, what: str, locator, wait_ms: int = 3000) -> bool:
        """One wrapped click: False (and a note) instead of an error."""
        try:
            if not locator.count():
                return False
            locator.first.click(timeout=8000)
            with suppress(Exception):
                self.page.wait_for_load_state("domcontentloaded", timeout=15000)
            self.page.wait_for_timeout(wait_ms)
            return True
        except Exception as exc:
            self.errors.append(f"{what}: {type(exc).__name__}")
            return False

    def click_text(self, what: str, pattern: re.Pattern, scope: str = "a, button, [role='tab'], span[tabindex], li") -> bool:
        return self.click(what, self.page.locator(scope).filter(has_text=pattern).filter(visible=True))

    def note(self, extra: str = "") -> str:
        tail = f", {len(self.errors)} steps skipped" if self.errors else ""
        for err in self.errors:
            print(f"Snapshot ({self.name}) step failed: {err}", flush=True)
        return f"Snapshot {self.name}: {self.saved} pages{extra}{tail}."


def _guarded(name: str, page: Page, body) -> str:
    if not ENABLED or page is None:
        return ""
    snap = _Snap(page, name)
    try:
        extra = body(snap) or ""
    except Exception as exc:                          # never costs the run
        print(f"Snapshot ({name}) stopped: {type(exc).__name__}", flush=True)
        snap.errors.append(f"stopped: {type(exc).__name__}")
        extra = ""
    try:
        return snap.note(extra)
    except Exception:
        return ""


# --- card ---------------------------------------------------------------------

def _card_pages(snap: _Snap, label: str) -> None:
    snap.dump(f"card{label}-landing")
    if snap.click_text("statement", STATEMENT):
        snap.dump(f"card{label}-statement")
    if snap.click_text("unbilled", UNBILLED):
        snap.dump(f"card{label}-unbilled")
    if snap.click_text("billed", BILLED):
        snap.dump(f"card{label}-billed")


def _card_body(snap: _Snap) -> str:
    page = snap.page
    snap.dump("card-list")
    tiles = page.locator(CARD_TILES).count()
    numbers = []
    with suppress(Exception):
        numbers = [t[-4:] for t in page.locator(CARD_NUMBER).all_inner_texts() if t.strip()]
    print(f"Snapshot card: {tiles} card tile(s) in the carousel, numbers ending {numbers or '?'}.", flush=True)

    _card_pages(snap, "1")
    # More cards: step the carousel with its Next arrow, one dump set per card.
    for n in range(2, min(tiles, 6) + 1):
        if snap.over_budget():
            break
        # Back to the page with the carousel, then step n-1 times.
        with suppress(Exception):
            page.go_back(timeout=15000)
            page.wait_for_timeout(2500)
        stepped = all(snap.click("next card", page.locator(CARD_NEXT), wait_ms=1500) for _ in range(n - 1))
        if not stepped:
            break
        _card_pages(snap, str(n))
    return f" ({tiles} card tile(s))" if tiles else ""


def card(page: Page) -> str:
    return _guarded("card", page, _card_body)


# --- YONO: deposits and the statement date picker ------------------------------

def _deposits(snap: _Snap) -> int:
    page = snap.page
    if not (snap.click("deposits menu", page.locator(DEPOSITS_MENU), wait_ms=800)
            and snap.click("manage deposits", page.locator(MANAGE_DEPOSITS), wait_ms=5000)):
        return 0
    snap.dump("deposits")
    details = page.locator("a, button, span[tabindex]").filter(has_text=DEPOSIT_DETAIL).filter(visible=True)
    count = 0
    with suppress(Exception):
        count = details.count()
    for i in range(min(count, 10)):
        if snap.over_budget():
            break
        if snap.click(f"deposit {i + 1}", details.nth(i), wait_ms=4000):
            snap.dump(f"deposit-{i + 1}")
            with suppress(Exception):
                page.go_back(timeout=15000)
                page.wait_for_timeout(3000)
    return count


def _statement_picker(snap: _Snap) -> None:
    page = snap.page
    if snap.over_budget():
        return
    if not snap.click("accounts menu", page.locator(transactions.ACCOUNTS_NAV), wait_ms=4000):
        return
    if not snap.click("statements tab", page.locator(transactions.STATEMENTS_TAB), wait_ms=4000):
        snap.dump("accounts-no-statements-tab")
        return
    snap.dump("statements-tab")
    if snap.click("date picker", page.locator(DATE_TOGGLE).filter(visible=True), wait_ms=1500):
        snap.dump("statements-datepicker")
        # Step the calendar back to the earliest allowed month/year, if it lets us.
        if snap.click("calendar period", page.locator(".mat-calendar-period-button"), wait_ms=1000):
            snap.dump("statements-datepicker-years")
        with suppress(Exception):
            page.keyboard.press("Escape")


def _yono_body(snap: _Snap) -> str:
    count = _deposits(snap)
    _statement_picker(snap)
    return f" ({count} deposit link(s))" if count else ""


def yono(page: Page) -> str:
    return _guarded("yono", page, _yono_body)
