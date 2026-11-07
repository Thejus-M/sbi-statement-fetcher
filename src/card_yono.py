"""Opens the credit card from inside the YONO session, so the card needs no
site, no user id and no password of its own.

YONO's top menu has Cards > Quick Links > "Manage Credit Card" (confirmed in
output/debug_page_1.html:

    <a class="dropdown-item" aria-label="Manage Credit Card">Manage Credit Card</a>

no href — Angular handles the click). Clicking it hands the already
authenticated session over to the card site, usually in a tab of its own,
sometimes behind a "you are leaving SBI" confirmation. This module gets to
the card page and hands it back; src/card.py reads whatever is there, which
is why it reads by the words beside each figure rather than by one site's
selectors.

Nothing here types a credential. If YONO ever stops carrying the session
over, set SBICARD_USERNAME / SBICARD_PASSWORD in .env and the fetch logs in
to sbicard.com directly instead (src/card_login.py).
"""
from __future__ import annotations

import re
import time

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page

from . import config, popups
from .guard import ActionNeeded, FetchError, dump, install_dialog_guard, keep_new_pages

CARDS_MENU = "a.menu-header-text[aria-label='Cards']"
MANAGE_CREDIT_CARD = "a.dropdown-item[aria-label='Manage Credit Card']"
CREDIT_CARD_FALLBACKS = (
    "a.dropdown-item[aria-label*='Credit Card' i]",
    "a:has-text('Manage Credit Card')",
    "a:has-text('Credit Card')",
)
# "You are being redirected to SBI Card" / "Continue to SBI Card".
LEAVING_SITE = re.compile(r"^(continue|proceed|ok|yes|i agree|agree)$", re.I)
# The card is open: either sbicard.com, or a YONO page actually showing a
# card. The words have to be ones a card page prints — "credit card" alone is
# in the top menu of every YONO page, and matching it accepted the empty
# landing page as the card.
CARD_HOST = re.compile(r"sbicard\.com|sbicards?\.", re.I)
CARD_WORDS = re.compile(r"total (amount )?(due|outstanding)|available (credit )?limit|unbilled|"
                        r"(payment|statement) due date|minimum amount due", re.I)
# YONO's card page when no card is linked to the profile: an empty
# app-cc-landing-page under a "Do you have a SBI Credit Card ? Link Now" bar.
NOT_LINKED_LINK = "a#linknow"
NOT_LINKED_TEXT = re.compile(r"do you have a SBI credit card|link now", re.I)
OPEN_TIMEOUT_S = 90


def _open_cards_menu(page: Page) -> bool:
    menu = page.locator(CARDS_MENU)
    if not menu.count():
        return False
    try:
        menu.first.click(timeout=10000)
        page.wait_for_timeout(800)
        return True
    except PlaywrightError:
        return False


def _click_manage(page: Page) -> bool:
    for selector in (MANAGE_CREDIT_CARD, *CREDIT_CARD_FALLBACKS):
        item = page.locator(selector)
        for i in range(min(item.count(), 5)):
            candidate = item.nth(i)
            try:
                if not candidate.is_visible():
                    continue
                candidate.click(timeout=10000)
                return True
            except PlaywrightError:
                continue
    return False


def _confirm_leaving(page: Page) -> None:
    """Click the Continue of a "you are leaving SBI" box, if there is one.
    popups.dismiss() deliberately never clicks Continue or Proceed, so this
    is done here, on this one expected box."""
    for selector in ("dialog[open] button", ".modal.show button", "[role=dialog] button"):
        buttons = page.locator(selector)
        for i in range(min(buttons.count(), 10)):
            button = buttons.nth(i)
            try:
                if not button.is_visible():
                    continue
                label = " ".join((button.inner_text(timeout=1000) or "").split())
            except PlaywrightError:
                continue
            if LEAVING_SITE.match(label):
                try:
                    button.click(timeout=5000)
                except PlaywrightError:
                    continue
                page.wait_for_timeout(2000)
                return


def _page_text(page: Page) -> str:
    try:
        return page.locator("body").inner_text(timeout=5000)
    except PlaywrightError:
        return ""


def _looks_like_the_card(page: Page) -> bool:
    if CARD_HOST.search(page.url):
        return True
    return bool(CARD_WORDS.search(_page_text(page)))


def _no_card_linked(page: Page) -> bool:
    """YONO opened its card page and it holds no card."""
    if CARD_HOST.search(page.url) or CARD_WORDS.search(_page_text(page)):
        return False
    if page.locator(NOT_LINKED_LINK).count():
        return True
    return bool(NOT_LINKED_TEXT.search(_page_text(page)))


NOT_LINKED_MESSAGE = (
    "No SBI credit card is linked to your YONO profile, so YONO's card page is empty. "
    "Link it once in YONO (Cards > Manage Credit Card > \"Link Now\"), or put "
    "SBICARD_USERNAME and SBICARD_PASSWORD in .env to read the card from sbicard.com instead."
)


CARD_COMPONENT = "app-cc-landing-page, app-credit-cards"


def _settle_card_list(page: Page) -> None:
    """The figures showed; wait for the component under them to stop growing,
    so the transactions are read once the list is whole rather than mid-fill."""
    previous = -1
    for _ in range(12):
        try:
            count = page.locator(f"{CARD_COMPONENT} *").count()
        except PlaywrightError:
            return
        if count and count == previous:
            return
        previous = count
        page.wait_for_timeout(1000)


def _settle(page: Page) -> None:
    try:
        page.wait_for_load_state("domcontentloaded", timeout=30000)
    except PlaywrightError:
        pass
    page.wait_for_timeout(2500)


def open_card(context, page: Page, on_status=None) -> Page:
    """Click through to the card and return the page it is on — the same one,
    or the tab YONO opened for it. Raises when the link isn't there."""
    popups.dismiss(page)
    if on_status:
        on_status("reading-transactions", "Opening the SBI credit card…")
    before = set(context.pages)
    with keep_new_pages(context):
        if not _open_cards_menu(page):
            raise FetchError("YONO's Cards menu wasn't there, so the credit card couldn't be opened "
                             f"(page saved to output/{dump(page, config.OUTPUT_DIR, 'cards-menu')}).")
        if not _click_manage(page):
            raise FetchError("YONO's Cards menu has no \"Manage Credit Card\" link, so the card couldn't be "
                             f"opened (page saved to output/{dump(page, config.OUTPUT_DIR, 'manage-credit-card')}).")

        deadline = time.monotonic() + OPEN_TIMEOUT_S
        card_page = page
        while time.monotonic() < deadline:
            opened = [p for p in context.pages if p not in before and not p.is_closed()]
            if opened:
                if card_page is page:   # first time we see it
                    card_page = opened[-1]
                    install_dialog_guard(card_page)
                    card_page.set_default_timeout(20000)
                    card_page.set_default_navigation_timeout(60000)
                    print(f"The card opened in its own tab: {card_page.url}", flush=True)
                else:
                    card_page = opened[-1]
                _settle(card_page)
            else:
                _settle(card_page)
            _confirm_leaving(card_page)
            if _looks_like_the_card(card_page):
                _settle_card_list(card_page)
                return card_page
            if card_page is page:
                popups.dismiss(page)
            time.sleep(1)

    # Only now, after the full wait, is an empty card page really empty: the
    # "Link Now" bar sits on that page whether or not a card is linked, and
    # the card itself arrives from a later request. Deciding this inside the
    # loop called a card that was still loading "not linked".
    if _no_card_linked(card_page):
        dump(card_page, config.OUTPUT_DIR, "card-not-linked")
        raise ActionNeeded(NOT_LINKED_MESSAGE)
    raise FetchError(f"The credit card page didn't finish loading in {OPEN_TIMEOUT_S} seconds "
                     f"(page saved to output/{dump(card_page, config.OUTPUT_DIR, 'card-from-yono')}).")
