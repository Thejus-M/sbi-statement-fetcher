"""What the SBI Card reader makes of the statement lines and bill wordings
the site prints. No browser and no network: every test is a string in and a
row or a figure out.

    .venv/bin/python -m unittest discover -s tests
"""
import unittest

from src import card
from src.card import CardTxn
from src.record_card import to_rows


class DatesAndAmounts(unittest.TestCase):
    def test_the_date_formats_the_card_prints(self):
        for text, expected in (("05 Nov 25", "2025-11-05"), ("05 Nov 2025", "2025-11-05"),
                               ("5 November 2025", "2025-11-05"), ("05/11/2025", "2025-11-05"),
                               ("05-11-2025", "2025-11-05"), ("05-Nov-2025", "2025-11-05"),
                               ("05 Nov, 2025", "2025-11-05"), ("2025-11-05", "2025-11-05")):
            self.assertEqual(card.parse_date(text), expected, text)

    def test_an_unreadable_date_is_none(self):
        self.assertIsNone(card.parse_date("Statement period"))

    def test_d_is_money_out_and_c_is_money_in(self):
        self.assertEqual(card.parse_amount("1,234.00", "D"), (-1234.0, "marker"))
        self.assertEqual(card.parse_amount("1,234.00", "C"), (1234.0, "marker"))
        self.assertEqual(card.parse_amount("1,234.00", "Dr"), (-1234.0, "marker"))
        self.assertEqual(card.parse_amount("₹1,234.00", "C.R."), (1234.0, "marker"))

    def test_a_printed_sign_wins_and_is_read_before_the_currency_mark(self):
        # YONO prints "- ₹ 74.50": the minus comes before the rupee sign.
        self.assertEqual(card.parse_amount("- ₹ 74.50"), (-74.50, "sign"))
        self.assertEqual(card.parse_amount("+ ₹ 500.00"), (500.0, "sign"))

    def test_an_unmarked_amount_is_a_spend(self):
        self.assertEqual(card.parse_amount("99.50", ""), (-99.5, "assumed"))

    def test_a_payment_received_is_money_in_without_a_marker(self):
        self.assertEqual(card.parse_amount("5,000.00", "", "PAYMENT RECEIVED - THANK YOU"), (5000.0, "text"))

    def test_a_date_is_not_money(self):
        self.assertIsNone(card._MONEY_RE.fullmatch("05 NOV 2026"))
        self.assertIsNone(card._MONEY_RE.fullmatch("2026"))
        self.assertTrue(card._MONEY_RE.fullmatch("₹ 3,940.25"))
        self.assertTrue(card._MONEY_RE.fullmatch("- ₹ 74.50"))


class StatementLines(unittest.TestCase):
    def test_a_statement_line(self):
        row = card._parse_line("05 Nov 25   AMAZON PAY INDIA PVT LTD   1,234.00  D")
        self.assertEqual((row.iso, row.description, row.amount), ("2025-11-05", "AMAZON PAY INDIA PVT LTD", -1234.0))

    def test_a_credit_line(self):
        row = card._parse_line("02 Nov 25  PAYMENT RECEIVED - THANK YOU  5,000.00 C")
        self.assertEqual((row.iso, row.amount), ("2025-11-02", 5000.0))

    def test_a_rupee_sign_and_tab_separated_cells(self):
        row = card._parse_line("12/10/2025\tSWIGGY BANGALORE\t₹ 345.60\tD".replace("\t", "  "))
        self.assertEqual((row.iso, row.description, row.amount), ("2025-10-12", "SWIGGY BANGALORE", -345.6))

    def test_totals_and_headers_are_not_rows(self):
        for line in ("Total Amount Due 2,000.00", "Statement Date 02 Nov 2025", "Date Description Amount",
                     "", "   "):
            self.assertIsNone(card._parse_line(line), line)

    def test_rows_are_deduped_on_date_description_and_amount(self):
        rows = [card._parse_line("05 Nov 25  SWIGGY  100.00 D")] * 2
        self.assertEqual(len(card._dedupe(rows)), 1)


DASHBOARD = """
My SBI Card
SimplySAVE SBI Card
XXXX XXXX XXXX 4821
Total Outstanding
₹ 12,345.67
Total Amount Due
₹ 2,000.00
Minimum Amount Due
₹ 300.00
Payment Due Date
05 Nov 2025
Statement Date
14 Oct 2025
Unbilled Transactions
₹ 1,200.00
Available Credit Limit
₹ 1,87,654.33
Total Credit Limit
₹ 2,00,000.00
"""


class Summary(unittest.TestCase):
    def setUp(self):
        self.summary = card.summary_from_text(DASHBOARD)

    def test_the_card_is_identified(self):
        self.assertEqual(self.summary["last4"], "4821")
        self.assertIn("SimplySAVE", self.summary["name"])  # a named card keeps its name

    def test_the_figures_keep_the_wording_the_page_printed(self):
        self.assertEqual(self.summary["total_outstanding"], "₹ 12,345.67")
        self.assertEqual(self.summary["upcoming_payment_due"], "₹ 2,000.00")
        self.assertEqual(self.summary["unbilled_amount"], "₹ 1,200.00")
        self.assertEqual(self.summary["available_limit"], "₹ 1,87,654.33")
        self.assertEqual(self.summary["credit_limit_total"], "₹ 2,00,000.00")

    def test_the_available_limit_is_not_read_as_the_total(self):
        self.assertNotEqual(self.summary["credit_limit_total"], self.summary["available_limit"])

    def test_the_due_date_is_handed_over_in_the_wording_txdb_parses(self):
        self.assertEqual(self.summary["due_text"], "Due on 05 Nov 2025")
        self.assertEqual(self.summary["billing_cycle"], "14th of every month")
        self.assertEqual(self.summary["payment_status"], "AMOUNT DUE")

    def test_a_paid_card_says_no_dues(self):
        summary = card.summary_from_text("Total Amount Due\n₹ 0.00\nTotal Outstanding\n₹ 0.00")
        self.assertEqual(summary["payment_status"], "NO DUES")


class Rows(unittest.TestCase):
    def test_two_identical_spends_on_one_day_both_survive(self):
        txn = CardTxn(date="05 Nov 25", iso="2025-11-05", description="SWIGGY", amount=-100.0,
                      raw_amount="100.00 D", dr_cr="D")
        rows = to_rows([txn, txn], "4821", "SimplySAVE", "settled")
        self.assertNotEqual(rows[0]["id"], rows[1]["id"])

    def test_the_same_row_keeps_its_id_between_fetches(self):
        txn = CardTxn(date="05 Nov 25", iso="2025-11-05", description="SWIGGY", amount=-100.0,
                      raw_amount="100.00 D", dr_cr="D")
        self.assertEqual(to_rows([txn], "4821", "x", "settled")[0]["id"],
                         to_rows([txn], "4821", "x", "settled")[0]["id"])

    def test_the_row_carries_the_card_account_and_sbis_own_fields(self):
        txn = CardTxn(date="05 Nov 25", iso="2025-11-05", description="SWIGGY", amount=-100.0,
                      raw_amount="100.00 D", dr_cr="D")
        row = to_rows([txn], "4821", "SimplySAVE", "unsettled")[0]
        self.assertEqual((row["bank"], row["accountType"], row["last4"], row["status"]),
                         ("SBI", "credit", "4821", "unsettled"))
        self.assertEqual(row["raw"]["card_name"], "SimplySAVE")


if __name__ == "__main__":
    unittest.main()


class SavedIntoTheDatabase(unittest.TestCase):
    """The card's rows land on their own account, in the shared tables the
    widget reads and in SBI's own raw table. Runs against a temporary
    database, never the real one."""

    def setUp(self):
        import tempfile
        from pathlib import Path

        from src import store
        self.store = store
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = store.db.connect(Path(self.tmp.name) / "t.db")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _txn(self, description="SWIGGY", amount=-100.0, iso="2025-11-05"):
        return CardTxn(date="05 Nov 25", iso=iso, description=description, amount=amount,
                       raw_amount=f"{abs(amount):.2f} D", dr_cr="D")

    def test_a_card_row_is_saved_with_sbis_own_fields_and_shows_in_sbi_view(self):
        aid = self.store.ingest.ensure_account(self.conn, "SBI", "credit", "4821")
        added = self.store.ingest.upsert_rows(self.conn, aid, to_rows([self._txn()], "4821", "SimplySAVE", "settled"))
        self.assertEqual(added, 1)
        raw = self.conn.execute("SELECT description, dr_cr_text, card_name FROM sbi_card_transactions").fetchone()
        self.assertEqual(tuple(raw), ("SWIGGY", "D", "SimplySAVE"))
        view = self.conn.execute("SELECT merchant, amount_paise, dr_cr_text FROM sbi_view").fetchone()
        self.assertEqual(tuple(view), ("SWIGGY", -10000, "D"))

    def test_the_savings_account_still_reads_through_sbi_view(self):
        aid = self.store.ingest.ensure_account(self.conn, "SBI", "checking", "7001")
        self.store.ingest.upsert_rows(self.conn, aid, [{
            "id": "sbi-1", "date": "2025-11-05", "merchant": "UPI- TRANSFER TO 123", "amount": -50.0,
            "currency": "INR", "balance": 100.0, "rawStatementRowId": "50.00",
            "raw": {"date_text": "05/11/2025", "description": "UPI- TRANSFER TO 123", "amount_text": "50.00",
                    "balance_text": "100.00", "sign_source": "icon", "upi_ref": None}}])
        row = self.conn.execute("SELECT merchant, balance_text FROM sbi_view WHERE id = 'sbi-1'").fetchone()
        self.assertEqual(tuple(row), ("UPI- TRANSFER TO 123", "100.00"))

    def test_the_bill_summary_becomes_a_card_cycles_row(self):
        aid = self.store.ingest.ensure_account(self.conn, "SBI", "credit", "4821")
        summary = card.summary_from_text(DASHBOARD)
        summary.pop("last4")
        self.store.ingest.set_card_cycle(self.conn, aid, summary)
        row = self.conn.execute("SELECT name, total_outstanding_paise, upcoming_due_paise, credit_limit_paise, "
                                "available_limit_paise, due_date, statement_day FROM card_cycles").fetchone()
        self.assertEqual(tuple(row), ("SimplySAVE SBI Card", 1234567, 200000, 20000000, 18765433,
                                      "2025-11-05", 14))

    def test_an_unbilled_spend_is_replaced_not_duplicated_when_it_is_billed(self):
        aid = self.store.ingest.ensure_account(self.conn, "SBI", "credit", "4821")
        txn = self._txn()
        self.store.ingest.replace_unsettled(self.conn, aid, to_rows([txn], "4821", "x", "unsettled"))
        self.store.ingest.upsert_rows(self.conn, aid, to_rows([txn], "4821", "x", "settled"))
        self.store.ingest.replace_unsettled(self.conn, aid, [])
        rows = self.conn.execute("SELECT status FROM transactions").fetchall()
        self.assertEqual([r[0] for r in rows], ["settled"])


# Exactly what the browser's innerText gives for YONO's card page, copied
# from a real fetch (output/card_page_1.html). The amount above its label,
# the label sharing a line with another, and the dates that must not be read
# as money are all real traits of that page, not invented ones.
YONO_CARD = """Credit Cards
My Credit Card
Linked Cards
RuPay
XXXX XXXX XXXX 7002
₹ 3,940.25
Current Outstanding as on 05 NOV 2026
Statement Details - Generated on 03 NOV 2026
Account Overview
Due Date
21 NOV 2026
Minimum Amount Due
₹ 640.00
Total Amount Due
₹ 640.00
Pay Now
Schedule Payments
View Transactions
Looking for a higher credit limit?
Click here to check your eligibility
"""


class YonoCardPage(unittest.TestCase):
    def setUp(self):
        self.summary = card.summary_from_text(YONO_CARD)

    def test_the_card_is_identified(self):
        self.assertEqual(self.summary["last4"], "7002")
        self.assertEqual(self.summary["network"], "RUPAY")

    def test_a_card_the_bank_does_not_name_gets_no_name(self):
        # The widget draws the network as a mark and knows it is a card;
        # "Rupay Credit Card" only pushed the ••7002 out of sight.
        self.assertEqual(self.summary["name"], "")

    def test_the_outstanding_is_read_from_the_line_above_its_label(self):
        self.assertEqual(self.summary["total_outstanding"], "₹ 3,940.25")

    def test_the_amounts_due_are_read_from_the_line_below_theirs(self):
        self.assertEqual(self.summary["upcoming_payment_due"], "₹ 640.00")
        self.assertEqual(self.summary["minimum_due"], "₹ 640.00")
        self.assertEqual(self.summary["last_statement_amount"], "₹ 640.00")

    def test_this_cycles_spend_is_worked_out_from_the_two_totals(self):
        # ₹3,940.25 outstanding less the ₹640.00 already billed. SBI prints
        # both totals but never the difference, and the widget needs it to
        # land on "pay ₹640.00 now".
        self.assertEqual(self.summary["unbilled_amount"], "₹ 3,300.25")
        self.assertEqual(self.summary["unbilled_purchases"], "₹ 3,300.25")

    def test_the_dates_become_the_wordings_txdb_parses(self):
        self.assertEqual(self.summary["due_text"], "Due on 21 Nov 2026")
        self.assertEqual(self.summary["billing_cycle"], "3rd of every month")

    def test_an_advert_for_a_bigger_limit_is_not_a_credit_limit(self):
        self.assertEqual(self.summary["credit_limit_total"], "")
        self.assertEqual(self.summary["available_limit"], "")

    def test_a_date_on_the_page_is_never_read_as_an_amount(self):
        for key, value in self.summary.items():
            if key != "billed_on":          # a date by design: which statement the page shows
                self.assertNotIn("2026", str(value).replace("Due on 21 Nov 2026", ""))
        self.assertEqual(self.summary["billed_on"], "2026-11-03")


# SYNTHETIC: the YONO page with the paid wording the plan expects. No capture of a real paid
# page exists yet (the fetcher now saves one to output/debug/*-card-summary.txt on every run);
# replace these with the real text when it is on file.
PAID_CARD = YONO_CARD.replace("Pay Now\nSchedule Payments", "Payment Successful\nSchedule Payments") \
    .replace("₹ 3,940.25\nCurrent Outstanding", "₹ 3301.00\nCurrent Outstanding")


class PaidBill(unittest.TestCase):
    def test_the_unpaid_page_stays_unpaid_whatever_its_buttons_say(self):
        summary = card.summary_from_text(YONO_CARD)
        self.assertEqual(summary["payment_status"], "AMOUNT DUE")
        self.assertEqual(card.paid_wording(card._lines(YONO_CARD)), "")      # "Pay Now", "Schedule Payments"

    def test_paid_wording_beside_the_due_lines_makes_the_bill_paid(self):
        summary = card.summary_from_text(PAID_CARD)
        self.assertEqual(summary["payment_status"], "PAID")
        self.assertEqual(summary["upcoming_payment_due"], "₹ 0.00")
        self.assertEqual(summary["minimum_due"], "₹ 0.00")

    def test_after_a_payment_everything_still_outstanding_is_the_next_bill(self):
        summary = card.summary_from_text(PAID_CARD)
        self.assertEqual(summary["total_outstanding"], "₹ 3301.00")
        self.assertEqual(summary["unbilled_purchases"], "₹ 3,301.00")       # not outstanding minus the 640.00 statement
        self.assertEqual(summary["last_statement_amount"], "₹ 640.00")      # the statement figure is kept

    def test_a_nil_or_zero_due_is_no_dues(self):
        for text in ("Total Amount Due\nNil\nTotal Outstanding\n₹ 0.00", "Total Amount Due\n₹ 0.00"):
            self.assertEqual(card.summary_from_text(text)["payment_status"], "NO DUES", text)

    def test_words_far_from_the_due_lines_do_not_count(self):
        far = YONO_CARD + "\n" * 5 + "\n".join(["x"] * 8) + "\nPaid your friends back with SBI Pay"
        self.assertEqual(card.summary_from_text(far)["payment_status"], "AMOUNT DUE")


class LastPayment(unittest.TestCase):
    def txn(self, iso, desc, amount):
        return CardTxn(date=iso, iso=iso, description=desc, amount=amount, raw_amount=str(abs(amount)))

    def test_it_is_the_newest_payment_received(self):
        rows = [self.txn("2026-11-02", "AVITTOM STORE", -40.0),
                self.txn("2026-10-06", "PAYMENT RECEIVED 000AX1", 4000.0),
                self.txn("2026-11-06", "PAYMENT RECEIVED 000AX123456A11bb22cc3dd", 639.82)]
        self.assertEqual(card.last_payment(rows), ("₹ 639.82", "06 Nov 2026"))

    def test_spends_and_unrelated_credits_are_not_payments(self):
        rows = [self.txn("2026-11-02", "AVITTOM STORE", -40.0), self.txn("2026-11-03", "FLIPKART REFUND", 10.0)]
        self.assertEqual(card.last_payment(rows), ("", ""))
        self.assertEqual(card.last_payment([]), ("", ""))


class YonoCardTable(unittest.TestCase):
    """The transactions table: <td>s, with the sign on the amount cell's
    class rather than in its text."""

    def _row(self, date, description, amount, css=""):
        return card._row_from_cells([[date, ""], [description, ""], [amount, css]])

    def test_a_charge_is_money_out_on_the_cells_own_class(self):
        row = self._row(" 01 Nov 2026 ", " IGST INCLUDING CESSES DR (KER) ", " - ₹ 74.50", "negative")
        self.assertEqual((row.iso, row.description, row.amount, row.sign_source),
                         ("2026-11-01", "IGST INCLUDING CESSES DR (KER)", -74.50, "class"))

    def test_a_positive_cell_is_money_in_even_against_its_text(self):
        row = self._row("01 Nov 2026", "PAYMENT RECEIVED", "₹ 5,000.00", "positive")
        self.assertEqual((row.amount, row.sign_source), (5000.0, "class"))

    def test_a_header_row_is_not_a_transaction(self):
        self.assertIsNone(card._row_from_cells([["Date", ""], ["Description", ""], ["Amount (Rs.)", ""]]))

    def test_an_unsigned_row_on_a_signed_page_is_money_in(self):
        rows = [self._row("01 Nov 2026", "ANNUAL FEE", "- ₹ 499.00", "negative"),
                self._row("02 Nov 2026", "SOMETHING", "₹ 1,000.00")]
        card._resolve_signs(rows)
        self.assertEqual(rows[1].amount, 1000.0)

    def test_an_unsigned_row_on_an_unsigned_page_stays_a_spend(self):
        rows = [self._row("01 Nov 2026", "SWIGGY", "₹ 100.00"),
                self._row("02 Nov 2026", "ZOMATO", "₹ 200.00")]
        card._resolve_signs(rows)
        self.assertEqual([r.amount for r in rows], [-100.0, -200.0])
