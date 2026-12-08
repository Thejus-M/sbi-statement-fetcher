"""Reads the credit card: the bill summary and the card's transactions.

Both SBI card pages are read the same way, because the figures move but the
words beside them do not:

  * YONO's card page (home/landingPage/creditCards/...), which is where the
    fetch normally lands. It prints the card as

        Linked Cards / RuPay / XXXX XXXX XXXX 7002 / ₹ 3,940.25
        Current Outstanding as on / 05 NOV 2026
        Statement Details - / Generated on / 03 NOV 2026
        Account Overview / Due Date / 21 NOV 2026
        Minimum Amount Due / ₹ 640.00 / Total Amount Due / ₹ 640.00

    and its Transactions page is a real table, the same component the
    savings statement uses: <td>s, a `negative` class on the amount cell,
    select#rowsPerPage and .pagination button.nav.
  * sbicard.com, when the fallback login is used.

So a figure is found by the words printed with it, looking on the label's
own line, then the next, then the one before (YONO prints "₹ 3,940.25" above
"Current Outstanding as on"). Transactions come from the table when there is
one, with the sign taken from the amount cell's class, and from the shape of
a statement line when there is not.

Money out is negative, as everywhere else in the database.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import datetime

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page

from . import config
from .guard import dump

# A figure is money only when it carries a currency mark or two decimals.
# Without that rule the "2026" of "05 NOV 2026" reads as ₹2,026.
_MONEY_TOKEN = (r"(?:[-+]\s*)?(?:₹|Rs\.?|INR)\s*(?:[-+]\s*)?[\d,]+(?:\.\d{1,2})?"
                r"|(?:[-+]\s*)?[\d,]+\.\d{2}")
_MONEY_RE = re.compile(_MONEY_TOKEN, re.I)
_DIGITS_RE = re.compile(r"[\d,]+(?:\.\d{1,2})?")
_DATE_TEXT = r"\d{1,2}[\s/.-](?:\d{1,2}|[A-Za-z]{3,9})[,\s/.-]+\d{2,4}|\d{4}-\d{2}-\d{2}"
_DATE_RE = re.compile(_DATE_TEXT)
_DATE_FORMATS = ("%d %b %Y", "%d %B %Y", "%d %b %y", "%d/%m/%Y", "%d/%m/%y", "%d-%m-%Y", "%d-%m-%y",
                 "%d.%m.%Y", "%Y-%m-%d", "%d-%b-%Y", "%d-%b-%y")
# "05 Nov 25  AMAZON PAY INDIA  - ₹ 1,234.00" / "... 1,234.00 D"
_ROW_RE = re.compile(
    rf"^(?P<date>{_DATE_TEXT})\s+(?P<desc>.+?)\s+(?P<money>{_MONEY_TOKEN})"
    r"\s*(?P<drcr>C\.?R\.?|D\.?R\.?|C|D)?\.?$", re.I)
_NOT_A_ROW = re.compile(r"^(total|opening|closing|statement|minimum|amount due|previous balance)\b", re.I)


@dataclass
class CardTxn:
    date: str            # as the page prints it
    iso: str             # YYYY-MM-DD
    description: str
    amount: float        # negative = money out
    raw_amount: str
    dr_cr: str = ""
    unbilled: bool = False
    # "class" (the amount cell said so), "sign" (- or + printed),
    # "marker" (a Dr/Cr letter), "text" (the description said so) or
    # "assumed". Only assumed rows are second-guessed; see _resolve_signs.
    sign_source: str = "assumed"


@dataclass
class Card:
    last4: str = ""
    name: str = ""
    network: str = ""
    overview: dict = field(default_factory=dict)
    billed: list = field(default_factory=list)
    unbilled: list = field(default_factory=list)
    unbilled_seen: bool = False


def _clean(text: str) -> str:
    return " ".join((text or "").replace("\xa0", " ").split())


def _lines(text: str) -> list[str]:
    return [line for line in (_clean(x) for x in (text or "").splitlines()) if line]


def parse_date(text: str) -> str | None:
    cleaned = re.sub(r"\bSept\b", "Sep", _clean(text), flags=re.I).replace(",", " ")
    cleaned = " ".join(cleaned.split())
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(cleaned, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def money_value(text: str) -> float | None:
    """The number in a money string, unsigned. None when there is none."""
    match = _DIGITS_RE.search(_clean(text).replace("₹", " "))
    if not match:
        return None
    try:
        return abs(float(match.group().replace(",", "")))
    except ValueError:
        return None


def parse_amount(amount_text: str, dr_cr: str = "", description: str = "") -> tuple[float, str]:
    """Signed amount, and where the sign came from. Money out is negative."""
    value = money_value(amount_text)
    if value is None:
        raise ValueError(f"No amount in {amount_text!r}")
    text = _clean(amount_text)
    # A sign anywhere before the first digit, whichever side of the rupee
    # mark it sits on: YONO prints "- ₹ 74.50", other pages "₹ -74.50".
    first_digit = re.search(r"\d", text)
    head = text[: first_digit.start()] if first_digit else text
    if "-" in head:
        return -value, "sign"
    if "+" in head:
        return value, "sign"
    marker = _clean(dr_cr).upper().replace(".", "")
    if marker in ("D", "DR", "DEBIT"):
        return -value, "marker"
    if marker in ("C", "CR", "CREDIT"):
        return value, "marker"
    if re.search(r"\b(payment received|payment thank|refund|reversal|cashback|credit received)\b",
                 description, re.I):
        return value, "text"
    return -value, "assumed"


def _resolve_signs(rows: list[CardTxn]) -> None:
    """A page that prints a sign on any row prints one on every row it means
    to; an amount left bare on such a page is money in. Without this rule a
    payment into the card, printed plainly while every charge carries "-",
    would be saved as another charge."""
    printed = [r for r in rows if r.sign_source in ("sign", "class", "marker")]
    if not printed:
        return
    for row in rows:
        if row.sign_source == "assumed":
            row.amount = abs(row.amount)
            row.sign_source = "unsigned-on-a-signed-page"
            print(f"{row.iso} {row.description[:40]}: no sign printed on a page that signs its rows; "
                  "read as money in.", flush=True)


# --- transactions, from the table ------------------------------------------

TABLE_ROWS = "table tbody tr"
ROWS_PER_PAGE = "select#rowsPerPage"
PAGINATION_NEXT = ".pagination button.nav:has-text('Next')"
ACTIVE_PAGE = ".pagination button.active-page"
MAX_PAGES = 200
# The card face's own "View More" opens the card, it does not lengthen the
# list, so it is never clicked as a pager.
MORE_BUTTONS = ("Load More", "Show More", "View all transactions")


def _cells(page: Page) -> list[list[list[str]]]:
    """[[text, class], ...] per cell, per row."""
    try:
        return page.locator(TABLE_ROWS).evaluate_all(
            "rows => rows.map(r => [...r.querySelectorAll('td')]"
            ".map(c => [c.innerText || '', c.className || '']))")
    except PlaywrightError:
        return []


def _row_from_cells(cells: list[list[str]]) -> CardTxn | None:
    """One table row: the first cell that is a date, the last that is money,
    and the text between them. The amount cell's own class carries the sign
    on YONO ("negative"), which beats reading it off the text."""
    if len(cells) < 2:
        return None
    texts = [_clean(c[0]) for c in cells]
    classes = [(c[1] or "").lower() for c in cells]
    date_at = next((i for i, t in enumerate(texts) if _DATE_RE.fullmatch(t) and parse_date(t)), None)
    money_at = next((i for i in range(len(texts) - 1, -1, -1) if _MONEY_RE.fullmatch(texts[i])), None)
    if date_at is None or money_at is None or money_at == date_at:
        return None
    description = " ".join(t for i, t in enumerate(texts)
                           if i not in (date_at, money_at) and t and not _MONEY_RE.fullmatch(t))
    if not description:
        return None
    amount, source = parse_amount(texts[money_at], "", description)
    if "negative" in classes[money_at]:
        amount, source = -abs(amount), "class"
    elif "positive" in classes[money_at]:
        amount, source = abs(amount), "class"
    return CardTxn(date=texts[date_at], iso=parse_date(texts[date_at]), description=description,
                   amount=amount, raw_amount=texts[money_at], sign_source=source)


def _rows_on_page(page: Page) -> list[CardTxn]:
    return [row for row in (_row_from_cells(cells) for cells in _cells(page)) if row]


def _show_max_rows(page: Page) -> None:
    """20 rows a page instead of 10, when the card page offers the choice."""
    select = page.locator(ROWS_PER_PAGE)
    if not select.count():
        return
    try:
        values = select.first.locator("option").evaluate_all("os => os.map(o => o.value)")
        biggest = max((v for v in values if v.strip().isdigit()), key=lambda v: int(v), default=None)
        if biggest:
            select.first.select_option(biggest)
            page.wait_for_timeout(1500)
    except PlaywrightError as exc:
        print(f"Couldn't change the card's rows per page ({type(exc).__name__}).", flush=True)


def _next_page(page: Page) -> bool:
    """Click Next, and say whether a next page was there to click."""
    button = page.locator(PAGINATION_NEXT)
    if not button.count():
        return False
    first = button.first
    try:
        classes = first.get_attribute("class") or ""
        if "disabled" in classes or not first.is_enabled():
            return False
        before = page.locator(TABLE_ROWS).first.inner_text()
        first.click(timeout=10000)
        page.wait_for_function(
            "([sel, before]) => { const r = document.querySelector(sel); return r && r.innerText !== before; }",
            arg=[TABLE_ROWS, before], timeout=15000)
        return True
    except PlaywrightError:
        return False


def _read_table(page: Page) -> list[CardTxn]:
    if not page.locator(TABLE_ROWS).count():
        return []
    _show_max_rows(page)
    rows: list[CardTxn] = []
    for _ in range(MAX_PAGES):
        rows.extend(_rows_on_page(page))
        if not _next_page(page):
            break
    return rows


# --- transactions, from anything else ---------------------------------------

ROW_SELECTORS = ("[class*='transaction'] [class*='row']", "[class*='txn'] [class*='row']",
                 "[class*='transaction-list'] li", ".accordion-body li, .card-body li")


def _parse_line(line: str) -> CardTxn | None:
    text = _clean(line)
    if not text or _NOT_A_ROW.match(text):
        return None
    match = _ROW_RE.match(text)
    if not match:
        return None
    iso = parse_date(match.group("date"))
    description = _clean(match.group("desc")).rstrip("-+").strip()
    if not iso or not description:
        return None
    amount, source = parse_amount(match.group("money"), match.group("drcr") or "", description)
    return CardTxn(date=_clean(match.group("date")), iso=iso, description=description, amount=amount,
                   raw_amount=_clean(f"{match.group('money')} {match.group('drcr') or ''}"),
                   dr_cr=_clean(match.group("drcr") or ""), sign_source=source)


def _rows_from_dom(page: Page) -> list[CardTxn]:
    for selector in ROW_SELECTORS:
        try:
            texts = page.locator(selector).evaluate_all("els => els.map(e => e.innerText || '')")
        except PlaywrightError:
            continue
        rows = [t for t in (_parse_line(x.replace("\t", "  ").replace("\n", "  ")) for x in texts) if t]
        if rows:
            return rows
    return []


def _rows_from_text(page: Page) -> list[CardTxn]:
    try:
        return [t for t in (_parse_line(line) for line in page.locator("body").inner_text().splitlines()) if t]
    except PlaywrightError:
        return []


def _expand(page: Page) -> None:
    for _ in range(20):
        for label in MORE_BUTTONS:
            loc = page.locator(f"a:has-text('{label}'), button:has-text('{label}')")
            try:
                if loc.count() and loc.first.is_visible():
                    loc.first.click(timeout=5000)
                    page.wait_for_timeout(1500)
                    break
            except PlaywrightError:
                continue
        else:
            return


def _dedupe(rows: list[CardTxn]) -> list[CardTxn]:
    seen, out = set(), []
    for row in rows:
        key = (row.iso, row.description, round(row.amount, 2))
        if key not in seen:
            seen.add(key)
            out.append(row)
    return out


def read_rows(page: Page) -> list[CardTxn]:
    """Every transaction the page holds, paging through it."""
    rows = _read_table(page)
    if not rows:
        _expand(page)
        rows = _rows_from_dom(page) or _rows_from_text(page)
    rows = _dedupe(rows)
    _resolve_signs(rows)
    return rows


# --- the bill summary -------------------------------------------------------

# label -> the wordings that introduce it, most specific first.
FIGURES = (
    ("total_outstanding", (r"current outstanding(?: as on)?", r"total outstanding(?: amount)?",
                           r"total amount due")),
    ("upcoming_payment_due", (r"total amount due", r"amount due", r"current outstanding(?: as on)?")),
    ("last_statement_amount", (r"total amount due", r"last statement(?: amount)?", r"statement amount")),
    ("minimum_due", (r"min(?:imum)? amount due", r"min(?:imum)? due")),
    ("unbilled_amount", (r"unbilled (?:transactions|amount|spends)", r"unbilled")),
    ("available_limit", (r"available credit limit", r"available limit")),
    ("credit_limit_total", (r"total credit limit", r"credit limit")),
    ("last_payment_amount", (r"last payment(?: amount)?", r"payment received")),
)
DUE_DATE_LABELS = (r"(?:payment )?due date", r"due by", r"pay by")
STATEMENT_DATE_LABELS = (r"statement date", r"bill date", r"generated on", r"statement generated on")
LAST4_RE = (re.compile(r"(?:[Xx*•]\s*){4,}\s*(\d{4})"),
            re.compile(r"ending (?:with |in )?(\d{4})", re.I),
            re.compile(r"\b\d{4}\s+[Xx*•]{4}\s+[Xx*•]{4}\s+(\d{4})\b"))
NETWORK_RE = re.compile(r"\b(rupay|visa|mastercard|master card|amex|american express|diners)\b", re.I)
PRODUCT_RE = re.compile(r"SimplyCLICK|SimplySAVE|Cashback|PRIME|ELITE|IRCTC|BPCL|Pulse|Tata Neu|Air India|"
                        r"Club Vistara|Miles|Reliance|Shaurya|Aurum|Apollo|Unnati|Ola |Yatra|Etihad|Paytm|"
                        r"Delhi Metro|Fabindia|Titan|Krishi|Doctor|Advantage|Platinum|Gold|Silver", re.I)
GENERIC_NAMES = {"sbi card", "my sbi card", "credit card", "my credit card", "linked cards"}


def _labelled(lines: list[str], patterns, wanted) -> str:
    """The value printed with a label: on the label's own line, then the next
    two lines, then the line before it — YONO prints the outstanding amount
    above "Current Outstanding as on", and the amounts due below their
    labels.

    The label has to open its line or follow a separator, which is what
    keeps the "credit limit" of "Looking for a higher credit limit?" from
    counting as one while "Statement Details - Generated on 03 NOV 2026"
    still does."""
    for pattern in patterns:
        for i, line in enumerate(lines):
            match = re.search(rf"(?:^|[-–—:|·•]\s*){pattern}\b\s*[:\-]?\s*", line, re.I)
            if not match:
                continue
            for candidate in (line[match.end():], *lines[i + 1:i + 3], lines[i - 1] if i else ""):
                found = wanted.search(candidate)
                if found:
                    return _clean(found.group(0))
    return ""


def _card_name(lines: list[str], network: str) -> str:
    for line in lines:
        if len(line) <= 60 and PRODUCT_RE.search(line) and re.search(r"\bcard\b", line, re.I):
            return line
    for line in lines:
        if len(line) <= 60 and re.search(r"\bSBI Card\b", line, re.I) and line.lower() not in GENERIC_NAMES:
            return line
    # No product name printed, which is what YONO gives for this card: no
    # name at all. "RuPay Credit Card" was worse than nothing — the widget
    # shows the network as a mark and the row already sits under BILLS, so
    # the words only crowded out the one thing that identifies the card,
    # its last four digits. The network is saved on the account instead.
    return ""


def _ordinal(day: int) -> str:
    return "th" if 11 <= day % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")


# How the page says a bill is settled. NOT confirmed against a real paid page yet (no capture of
# one exists: see `save_summary_text`); the zero / blank due check in summary_from_text is the
# other way a paid bill shows. "Pay Now", "Schedule Payments" and "payment history" are not paid.
PAID_WORDING = re.compile(
    r"\b(?:bill paid|fully paid|paid in full|no (?:dues?|payment due|amount due)|"
    r"payment (?:successful|received)|paid)\b", re.I)     # "Nil" is not here: a nil due reads as no money, so NO DUES
_NOT_PAID_WORDING = re.compile(r"pay now|schedule|payment history|pay bill|make a payment|how to pay", re.I)
_DUE_LABEL = re.compile(r"(?:total|minimum|min)\.?\s*amount due|amount due|min(?:imum)? due", re.I)


def paid_wording(lines: list[str]) -> str:
    """The paid wording printed beside the bill's due lines (within two lines either side), or ''."""
    for i, line in enumerate(lines):
        if not _DUE_LABEL.search(line):
            continue
        for near in lines[max(0, i - 2): i + 4]:
            if _NOT_PAID_WORDING.search(near):
                continue
            m = PAID_WORDING.search(near)
            if m:
                return m.group(0)
    return ""


def summary_from_text(text: str) -> dict:
    """The bill, in the shape txdb's set_card_cycle takes — the same one the
    HDFC and ICICI cards are saved in."""
    lines = _lines(text)
    out = {name: _labelled(lines, patterns, _MONEY_RE) for name, patterns in FIGURES}

    due_date = _labelled(lines, DUE_DATE_LABELS, _DATE_RE)
    statement_date = _labelled(lines, STATEMENT_DATE_LABELS, _DATE_RE)
    if parse_date(due_date):
        # txdb reads the due date out of HDFC's wording; hand it that wording.
        out["due_text"] = f"Due on {datetime.fromisoformat(parse_date(due_date)):%d %b %Y}"
    if parse_date(statement_date):
        day = datetime.fromisoformat(parse_date(statement_date)).day
        out["billing_cycle"] = f"{day}{_ordinal(day)} of every month"
        # which bill the page shows: YONO still showed the 1-Nov bill on 8-Dec, and "paid" was about that one
        out["billed_on"] = parse_date(statement_date)

    # What is outstanding beyond the bill already raised is this cycle's
    # spend — next month's bill. SBI prints the two totals but not the
    # difference, and the widget needs it to work out what to pay now.
    outstanding, billed = money_value(out["total_outstanding"]), money_value(out["last_statement_amount"])
    if not out["unbilled_amount"] and outstanding is not None and billed is not None:
        unbilled = round(max(outstanding - billed, 0.0), 2)
        out["unbilled_amount"] = out["unbilled_purchases"] = f"₹ {unbilled:,.2f}"

    due = out.get("upcoming_payment_due") or out.get("total_outstanding")
    if paid_wording(lines):
        # The page says the bill is settled. SBI's "Current Outstanding" already has the payment taken
        # off, so everything still outstanding is this cycle's spend (next bill), and nothing is due now.
        out["payment_status"] = "PAID"
        out["upcoming_payment_due"] = out["minimum_due"] = "₹ 0.00"
        if outstanding is not None:
            out["unbilled_amount"] = out["unbilled_purchases"] = f"₹ {outstanding:,.2f}"
    else:
        out["payment_status"] = "NO DUES" if not money_value(due or "") else "AMOUNT DUE"
    network = NETWORK_RE.search(text)
    out["network"] = _clean(network.group(1)).upper().replace(" ", "") if network else ""
    out["name"] = _card_name(lines, out["network"])
    out["last4"] = next((m.group(1) for m in (p.search(text) for p in LAST4_RE) if m), "")
    return out


def read_summary(page: Page) -> dict:
    text = page.locator("body").inner_text()
    save_summary_text(text)
    return summary_from_text(text)


def save_summary_text(text: str, keep: int = 5) -> None:
    """Keep the text of the card summary page, newest `keep`, so what the page says about a paid bill
    can be read from a real capture (pages are otherwise dumped only when a step fails). Private file."""
    folder = config.OUTPUT_DIR / "debug"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{datetime.now():%Y%m%d-%H%M%S}-card-summary.txt"
        path.write_text(text, encoding="utf-8")
        os.chmod(path, 0o600)
        for old in sorted(folder.glob("*-card-summary.txt"), key=lambda p: p.stat().st_mtime, reverse=True)[keep:]:
            old.unlink()
    except OSError:
        pass                                    # a capture is a convenience, never a reason to fail


def last_payment(rows: list) -> tuple[str, str]:
    """(amount, date) of the newest payment received among the card's rows, as the widget shows them
    ("₹ 639.82", "06 Nov 2026"); ("", "") when there is none. A payment is money in whose text says so."""
    pays = [r for r in rows if r.amount > 0 and re.search(r"payment|received|thank", r.description, re.I)]
    if not pays:
        return "", ""
    newest = max(pays, key=lambda r: r.iso)
    return f"₹ {newest.amount:,.2f}", f"{datetime.fromisoformat(newest.iso):%d %b %Y}"


# --- getting to the transactions --------------------------------------------

TRANSACTIONS_LINK = re.compile(r"^view transactions$|^transactions$|^transaction history$|"
                               r"^view all transactions$", re.I)


def _click_text(page: Page, pattern: re.Pattern) -> bool:
    for selector in ("a", "button", "span[tabindex]", "[role='tab']", "li"):
        loc = page.locator(selector)
        for i in range(min(loc.count(), 60)):
            item = loc.nth(i)
            try:
                if not item.is_visible():
                    continue
                label = _clean(item.inner_text(timeout=1000))
            except PlaywrightError:
                continue
            if label and len(label) < 60 and pattern.search(label):
                try:
                    item.click(timeout=8000)
                    page.wait_for_load_state("domcontentloaded", timeout=20000)
                    page.wait_for_timeout(2500)
                    return True
                except PlaywrightError:
                    continue
    return False


def open_transactions(page: Page) -> bool:
    return _click_text(page, TRANSACTIONS_LINK)


def read_card(page: Page, on_status=None) -> Card:
    """The summary off the card page, then its transactions."""
    summary = read_summary(page)
    card = Card(last4=summary.pop("last4", ""), name=summary.get("name", ""),
                network=summary.pop("network", ""), overview=summary)

    if on_status:
        on_status("reading-transactions", "Reading the credit card's transactions…")
    open_transactions(page)
    if not card.last4:
        card.last4 = summary_from_text(page.locator("body").inner_text()).get("last4", "")

    if _click_text(page, re.compile(r"^unbilled", re.I)):
        card.unbilled_seen = True
        card.unbilled = read_rows(page)
        for row in card.unbilled:
            row.unbilled = True
    if _click_text(page, re.compile(r"^billed$|^billed transactions$", re.I)):
        card.billed = read_rows(page)
    if not card.billed and not card.unbilled:
        card.billed = read_rows(page)
    if not card.billed and not card.unbilled:
        print("No card transactions could be read; page saved to "
              f"output/{dump(page, config.OUTPUT_DIR, 'card-transactions')}", flush=True)
    # The site prints no last payment on the summary page; it is the newest payment row.
    if not card.overview.get("last_payment_amount"):
        amount, day = last_payment(card.billed + card.unbilled)
        if amount:
            card.overview["last_payment_amount"], card.overview["last_payment_date"] = amount, day
    return card


def print_table(rows: list[CardTxn]) -> None:
    if not rows:
        print("No new card transactions.")
        return
    width = min(max(len(r.description) for r in rows), 60)
    header = f"{'Date':<12}  {'Description':<{width}}  {'Amount':>13}  Sign"
    print(header)
    print("-" * len(header))
    for r in rows:
        description = r.description if len(r.description) <= width else r.description[: width - 1] + "…"
        print(f"{r.iso:<12}  {description:<{width}}  {r.amount:>13,.2f}  {r.sign_source}")
