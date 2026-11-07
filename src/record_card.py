"""Saves the SBI credit card into the shared transactions database (see
src/store.py and omarchy-transactions/txdb).

It writes the same two things every other card in the database has, so the
widget shows an SBI card beside the HDFC and ICICI ones with no special case:

  * a `card_cycles` row — what is outstanding, what is due and when, the
    limit — through ingest.set_card_cycle, and
  * the card's transactions on an `SBI|credit|<last4>` account: billed ones
    with upsert_rows, unbilled ones with replace_unsettled, which is a
    snapshot replaced on every fetch and moves a tracked flag onto the
    settled row once a spend is billed.

The savings account's rows keep going through src/record.py; only the raw
table differs (`sbi_card_transactions`, registered in txdb/ingest.py).
"""
from __future__ import annotations

import hashlib
from collections import Counter

from . import store
from .card import Card, CardTxn


def _row_id(t: CardTxn, last4: str, occurrence: int) -> str:
    """Stable id for a card row. The card prints no running balance, so two
    identical spends on one day would otherwise collapse into one row; the
    occurrence number inside that one group keeps both."""
    key = f"{t.iso}|{t.description}|{t.amount:.2f}|{t.dr_cr}|{last4}"
    if occurrence:
        key += f"|{occurrence}"
    return "sbicard-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def to_rows(txns: list[CardTxn], last4: str, card_name: str, status: str) -> list[dict]:
    """The widget's row shape, with SBI Card's own fields kept beside it."""
    seen: Counter = Counter()
    rows = []
    for t in txns:
        key = (t.iso, t.description, round(t.amount, 2), t.dr_cr)
        occurrence = seen[key]
        seen[key] += 1
        rows.append({
            "id": _row_id(t, last4, occurrence),
            "date": t.iso,
            "merchant": t.description,
            "amount": t.amount,
            "currency": "INR",
            "bank": "SBI",
            "accountType": "credit",
            "last4": last4,
            "source": "bank-scrape",
            "rawStatementRowId": t.raw_amount,
            "tracked": False,
            "status": status,
            "raw": {"date_text": t.date, "description": t.description, "amount_text": t.raw_amount,
                    "dr_cr_text": t.dr_cr, "status": status, "card_name": card_name},
        })
    return rows


def account(last4: str, network: str = "") -> str:
    return store.ingest.ensure_account(store.conn(), "SBI", "credit", last4, network=network or None)


def save(card: Card) -> tuple[int, int]:
    """Writes the card and returns (new transactions, transactions saved for
    this card)."""
    if not card.last4:
        raise ValueError("the card's last four digits are missing; nothing was saved")
    conn = store.conn()
    aid = account(card.last4, card.network)
    if card.name:
        with store.db.write(conn):
            conn.execute("UPDATE accounts SET display_name = ? WHERE id = ? AND display_name IS NULL",
                         (card.name, aid))

    added = 0
    if card.billed:
        added += store.ingest.upsert_rows(conn, aid, to_rows(card.billed, card.last4, card.name, "settled"))
    if card.unbilled_seen:
        unbilled = to_rows(card.unbilled, card.last4, card.name, "unsettled")
        known = store.ingest.known_ids(conn, aid)
        added += sum(1 for row in unbilled if row["id"] not in known)
        store.ingest.replace_unsettled(conn, aid, unbilled)
    if card.overview:
        store.ingest.set_card_cycle(conn, aid, card.overview)
    total = conn.execute("SELECT COUNT(*) FROM transactions WHERE account_id = ?", (aid,)).fetchone()[0]
    return added, total
