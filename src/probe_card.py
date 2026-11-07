"""One-off probe for the credit card: logs in to YONO, opens the card the way
the fetch does, and prints exactly what src/card.py makes of each page.

    SBI_HEADED=1 uv run python -m src.probe_card

It reports the card number, the bill figures and the transactions it can read,
then waits: walk around in the browser and press Enter to save and re-read the
current page, or type q and Enter to finish. Pages are saved to
output/card_page_<n>.html with their URL, and hold your card details, so they
stay in output/ (git-ignored).

With SBICARD_USERNAME / SBICARD_PASSWORD set in .env it probes that login
instead, the same way the fetch would.
"""
from playwright.sync_api import Page, sync_playwright

from . import browser, card, card_login, card_yono, config, login
from .guard import install_page_guards


def _report(page: Page, n: int) -> None:
    path = config.OUTPUT_DIR / f"card_page_{n}.html"
    path.write_text(f"<!-- URL: {page.url} -->\n{page.content()}", encoding="utf-8")
    print(f"\nSaved {path.relative_to(config.ROOT)}  ({page.url})", flush=True)
    summary = card.read_summary(page)
    print(f"  card    : {summary.get('name')}  ••{summary.get('last4') or '????'}")
    for key, value in summary.items():
        if key not in ("name", "last4") and value:
            print(f"  {key:<22}: {value}")
    rows = card.read_rows(page)
    print(f"  rows read: {len(rows)}")
    card.print_table(rows[:15])


def run() -> None:
    config.OUTPUT_DIR.mkdir(exist_ok=True)
    with sync_playwright() as p:
        b = browser.launch(p)
        context, page = browser.new_page(b)
        install_page_guards(context, page)
        if config.CARD_OWN_LOGIN:
            card_login.open_login_page(page)
            card_login.login(page)
            card_page = page
        else:
            login.open_login_page(page)
            login.login(page)
            page.locator(login.DASHBOARD_READY).wait_for(state="visible", timeout=45000)
            card_page = card_yono.open_card(context, page, print_status)

        n = 1
        _report(card_page, n)
        print("\nWalk around in the browser. Press Enter to save and re-read the current "
              "page, or type q and Enter to finish.", flush=True)
        while input("> ").strip().lower() != "q":
            n += 1
            _report(card_page, n)

        context.close()
        b.close()


def print_status(stage: str, message: str = "", digits: int | None = None) -> None:
    print(f"[{stage}] {message}", flush=True)


if __name__ == "__main__":
    run()
