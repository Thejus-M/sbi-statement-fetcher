"""Entry point: .venv/bin/python -m src.main   (or uv run python -m src.main)

One login, one OTP, both SBI accounts — the same shape as the other banks'
fetchers:

1. Log in to YONO (yonoretail.sbi.bank.in) with SBI_USERNAME / SBI_PASSWORD:
   password, CAPTCHA, then the OTP.
2. The savings account: open its Transactions tab, read the table page by
   page (newest first), check every row against the running balance, save it.
3. The credit card: open it from the same session through the top menu's
   Cards > "Manage Credit Card" (src/card_yono.py), and save the bill summary
   and the card's transactions, billed and unbilled.

SBI_SKIP_CARD=1 reads the savings account only, SBI_CARD_ONLY=1 the card
only. Both halves share the one login either way.

If YONO ever stops carrying the session over to the card site, setting
SBICARD_USERNAME / SBICARD_PASSWORD in .env switches the card step to its own
login on sbicard.com (src/card_login.py) instead.

A failure on the card never throws away the savings half: what was read first
is saved first, and the card's error is reported on the end of the done
message. The status file always ends as done, error or cancelled (see
guard.run_main).
"""
import sys
from contextlib import suppress
from datetime import date

from playwright.sync_api import sync_playwright

from . import browser, card, card_login, card_yono, config, login, record, record_card, snapshot, store, transactions
from .guard import ActionNeeded, Cancelled, FetchError, first_line, install_page_guards, run_main

LOGOUT_BUTTON = "button.logout"


def read_savings(page) -> tuple[str, int, int]:
    """The savings account, on the logged-in YONO page."""
    record.write_status("reading-transactions", "Reading SBI transactions…")
    transactions.open_transactions(page)
    last4 = transactions.account_last4(page)
    saved = record.known_ids(last4)
    transactions.wait_for_rows(page, expect_rows=bool(saved))
    transactions.show_max_rows(page)
    transactions.wait_for_rows(page, expect_rows=bool(saved))   # again: the rows reload after the page-size switch

    known = set() if config.FULL_HISTORY else saved
    if config.FULL_HISTORY:
        print("FULL HISTORY: reading every row YONO still shows.", flush=True)
    rows = transactions.collect_all(
        page, is_known=lambda t: record.to_widget_row(t, last4)["id"] in known)
    transactions.reconcile(rows)
    # Newest first, so the top row carries the current balance.
    record.write_balance(last4, rows[0].balance if rows else None)
    added, total = record.write_transactions([record.to_widget_row(t, last4) for t in rows], rows, last4)
    if sys.stdout.isatty():  # the widget log gets counts only
        transactions.print_table([t for t in rows if record.to_widget_row(t, last4)["id"] not in saved])
    if config.FULL_HISTORY:
        # After the rows are saved, so a probe can never cost data: where the list
        # ended, and which date controls YONO offers on its Transactions and Statements tabs.
        transactions.probe_history(page, rows)
    return f"SBI: {added} new transactions, {total} saved.{_mark_full('checking', last4, 'savings')}", added, total


def _mark_full(account_type: str, last4: str, name: str) -> str:
    """After a full-history read is saved: the account holds every row SBI shows."""
    if not config.FULL_HISTORY or not last4:
        return ""
    conn = store.conn()
    first = store.ingest.mark_full_history(conn, store.ingest.account_id("SBI", account_type, last4))
    return f" Full history ({name}) from {date.fromisoformat(first):%d %b %Y}." if first else ""


def _save_card(read) -> tuple[str, int, int]:
    if not read.last4:
        raise FetchError("Couldn't read the card number; nothing was saved for the card.")
    record.write_status("reading-transactions", "Saving the SBI credit card…")
    added, total = record_card.save(read)
    if sys.stdout.isatty():
        card.print_table(read.billed + read.unbilled)
    due = read.overview.get("upcoming_payment_due") or read.overview.get("total_outstanding") or ""
    paid = read.overview.get("payment_status") == "PAID"
    tail = ", bill paid." if paid else (f", {due} due." if due else ".")
    return f"Card ••{read.last4}: {added} new, {total} saved" + tail + _mark_full("credit", read.last4, "card"), added, total


def read_card_from_yono(context, page, notes: list[str] | None = None) -> tuple[str, int, int]:
    """The card, out of the session the savings half is already using."""
    card_page = card_yono.open_card(context, page, record.write_status)
    try:
        result = _save_card(card.read_card(card_page, record.write_status))
        # After the save, so the snapshot can never cost the card's data.
        if notes is not None:
            notes.append(snapshot.card(card_page))
        return result
    finally:
        # Close the tab YONO opened, so the logout click lands on YONO.
        if card_page is not page:
            with suppress(Exception):
                card_page.close()


def read_card_with_own_login(b) -> tuple[str, int, int]:
    """The fallback: sbicard.com, with SBICARD_USERNAME / SBICARD_PASSWORD."""
    context, page = browser.new_page(b)
    install_page_guards(context, page)
    logged_in = False
    try:
        record.write_status("logging-in", "Logging in to SBI Card…")
        card_login.open_login_page(page)
        card_login.login(page)
        logged_in = True
        return _save_card(card.read_card(page, record.write_status))
    finally:
        if logged_in:
            with suppress(Exception):
                card_login.logout(page)
        with suppress(Exception):
            context.close()


def run() -> tuple[str, int, int]:
    if not config.SBI_USERNAME or not config.SBI_PASSWORD:
        raise ActionNeeded("Set SBI_USERNAME and SBI_PASSWORD in the project's .env file.")
    config.SESSION_FILE.unlink(missing_ok=True)  # left over from older versions
    record.write_status("starting", "Opening SBI…")
    messages: list[str] = []
    failures: list[BaseException] = []
    snap_notes: list[str] = []
    added = total = 0

    def half(name, step) -> None:
        """Run one half of the fetch. One half failing never costs the
        other: the error is remembered, reported on the done message, and
        only raised if nothing at all was read."""
        nonlocal added, total
        try:
            message, half_added, half_total = step()
        except Cancelled:
            raise
        except Exception as exc:
            detail = exc.message if isinstance(exc, FetchError) else first_line(exc, 100)
            print(f"ERROR ({name}): {detail}", file=sys.stderr)
            messages.append(f"{name.capitalize()} failed: {detail}")
            failures.append(exc)
            return
        messages.append(message)
        added, total = added + half_added, total + half_total

    with sync_playwright() as p:
        b = browser.launch(p, record.write_status)
        try:
            context, page = browser.new_page(b)
            install_page_guards(context, page)
            logged_in = False
            try:
                login.open_login_page(page)
                record.write_status("logging-in", "Logging in to SBI…")
                login.login(page)
                logged_in = True
                page.locator(login.DASHBOARD_READY).wait_for(state="visible", timeout=45000)

                if not config.CARD_ONLY:
                    half("savings", lambda: read_savings(page))
                if not config.SKIP_CARD and not config.CARD_OWN_LOGIN:
                    half("card", lambda: read_card_from_yono(context, page, snap_notes))
                if not config.CARD_ONLY:
                    # Deposits and the statement date picker, after both halves are saved.
                    snap_notes.append(snapshot.yono(page))
            finally:
                if logged_in:
                    with suppress(Exception):
                        page.locator(LOGOUT_BUTTON).first.click(timeout=5000)
                with suppress(Exception):
                    context.close()

            if not config.SKIP_CARD and config.CARD_OWN_LOGIN:
                half("card", lambda: read_card_with_own_login(b))
        finally:
            with suppress(Exception):
                b.close()

    if failures and len(failures) == len(messages):   # every half failed
        raise failures[0]
    messages += [n for n in snap_notes if n]
    if failures:
        # One half failed and the other saved: the run must not end "done".
        # What was saved stays saved; the message says which half is missing.
        raise FetchError("  ·  ".join(messages))
    return "  ·  ".join(messages), added, total


if __name__ == "__main__":
    run_main(run, record.write_status, "SBI", config.OUTPUT_DIR)
