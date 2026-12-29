import unittest
from contextlib import redirect_stdout
from datetime import date
from decimal import Decimal
from io import StringIO
from pathlib import Path

from src.calendars import load_customers, load_holidays, load_rates
from src.engine import RemittanceEngine
from src.rules.charges import calculate_tcs


DATA = Path(__file__).resolve().parents[1] / "data"


class SampleBatchTests(unittest.TestCase):
    def setUp(self):
        self.engine = RemittanceEngine(
            load_customers(DATA / "customers.csv"),
            load_rates(DATA / "rates.csv"),
            load_holidays(DATA / "holidays.csv"),
        )

    def test_opening_balances_and_approval(self):
        customer = self.engine.customers["CUS-001"]
        self.assertEqual(customer.fy_lrs_usd, Decimal("230000.00"))
        self.assertEqual(customer.fy_tcs_inr, Decimal("19100000.00"))
        self.engine.handle_remit([
            "RQ-0005", "CUS-001", "USD", "FX", "20000.00", "S0001", "US",
            "0.00", "2026-03-11 11:20:00",
        ])
        self.assertEqual(self.engine.advices["RQ-0005"][0].status, "HOLD")
        self.assertEqual(customer.fy_lrs_usd, Decimal("230000.00"))
        self.engine.handle_approve(["RQ-0005", "2026-03-12 10:00:00"])
        self.assertEqual(self.engine.advices["RQ-0005"][0].status, "ACCEPTED")
        self.assertEqual(customer.fy_lrs_usd, Decimal("250000.00"))

    def test_supplied_batch(self):
        output = StringIO()
        with redirect_stdout(output):
            self.engine.process_command_file(DATA / "commands.txt")
        lines = output.getvalue().splitlines()
        diagnostics = [line for line in lines if "ERROR" in line.upper()
                       or line.startswith("CANCEL REJECTED")]
        self.assertEqual(diagnostics, [
            "CANCEL REJECTED (BR-09): RQ-0026 cannot be cancelled after value date 2026-03-30.",
            "CANCEL ERROR: Transaction RQ-9999 not found.",
        ])
        self.assertEqual(len(self.engine.advices), 40)
        advice = {key: entry[0] for key, entry in self.engine.advices.items()}
        self.assertEqual(advice["RQ-0006"].status, "REJECTED")
        self.assertIn("LRS", advice["RQ-0006"].reject_reason)
        self.assertEqual(advice["RQ-0008"].interbank_rate,
                         self.engine.rates[date(2026, 3, 13), "USD"])
        self.assertEqual(advice["RQ-0011"].tcs_amount, Decimal("0.00"))
        self.assertEqual(advice["RQ-0014"].tcs_amount, Decimal("8000.00"))
        self.assertEqual(advice["RQ-0015"].interbank_rate, Decimal("22.6433"))
        self.assertEqual(advice["RQ-0015"].value_date, date(2026, 3, 24))
        self.assertEqual(advice["RQ-0016"].tcs_amount, Decimal("6000.00"))
        self.assertEqual(advice["RQ-0027"].value_date, date(2026, 4, 1))
        self.assertEqual(advice["RQ-0027"].tcs_amount, Decimal("0.00"))
        self.assertEqual(advice["RQ-0029"].status, "ACCEPTED")
        self.assertEqual(advice["RQ-0037"].value_date, date(2026, 4, 16))

    def test_final_advice_reflects_lifecycle_events(self):
        output = StringIO()
        with redirect_stdout(output):
            self.engine.process_command_file(DATA / "commands.txt")
        advice = {key: entry[0] for key, entry in self.engine.advices.items()}
        # EC-07 distinguishes exactly 1% from a move strictly above 1%.
        self.assertEqual(advice["RQ-0017"].repricing_debit, Decimal("0.00"))
        self.assertEqual(advice["RQ-0019"].repricing_debit, Decimal("10251.60"))
        self.assertEqual(advice["RQ-0019"].total_debit_inr, Decimal("1228929.36"))
        printed = output.getvalue().split("Transaction ID    : RQ-0019", 1)[1].split("Transaction ID", 1)[0]
        self.assertRegex(printed, r"Repricing debit\s*: INR\s+10,251\.60")
        self.assertRegex(printed, r"TOTAL DEBIT AMOUNT: INR\s+1,228,929\.36")
        self.assertEqual(advice["RQ-0032"].status, "REJECTED")
        self.assertIn("expired", advice["RQ-0032"].reject_reason)
        self.assertEqual(advice["RQ-0026"].status, "ACCEPTED")
        self.assertEqual(advice["RQ-0034"].status, "CANCELLED")
        self.assertEqual(advice["RQ-0034"].cancellation_charge, Decimal("0.00"))
        self.assertEqual(advice["RQ-0035"].status, "CANCELLED")
        self.assertEqual(advice["RQ-0035"].cancellation_charge, Decimal("1872.05"))
        self.assertIn("Cancellation charge: INR 1,872.05", output.getvalue())

    def test_hold_can_be_approved_through_second_indian_business_day(self):
        # A Thursday booking before the Good Friday holiday and weekend.
        self.engine.handle_remit([
            "RQ-HOLD", "CUS-006", "USD", "FX", "60000.00", "S0001", "US",
            "0.00", "2026-04-02 11:00:00",
        ])
        self.engine.handle_approve(["RQ-HOLD", "2026-04-07 15:00:00"])
        self.assertEqual(self.engine.advices["RQ-HOLD"][0].status, "ACCEPTED")
        self.engine.expire_holds(date(2026, 4, 8))
        self.assertEqual(self.engine.advices["RQ-HOLD"][0].status, "ACCEPTED")

    def test_second_approval_cannot_exceed_annual_cap(self):
        customer = self.engine.customers["CUS-001"]  # USD 230,000 already used
        for key, amount in [("FIRST", "20000"), ("SECOND", "10000")]:
            self.engine.handle_remit([
                key, "CUS-001", "USD", "FX", amount, "S1301", "US", "0.00", "2026-03-11 11:20:00",
            ])
            self.assertEqual(self.engine.advices[key][0].status, "HOLD")
        self.engine.handle_approve(["FIRST", "2026-03-12 10:00:00"])
        self.assertEqual(customer.fy_lrs_usd, Decimal("250000.00"))
        before = (customer.fy_lrs_usd, customer.fy_tcs_inr)
        with redirect_stdout(StringIO()):
            self.engine.handle_approve(["SECOND", "2026-03-12 11:00:00"])
        self.assertEqual((customer.fy_lrs_usd, customer.fy_tcs_inr), before)
        self.assertEqual(self.engine.advices["SECOND"][0].status, "REJECTED")
        self.assertIn("LRS", self.engine.advices["SECOND"][0].reject_reason)
        self.assertNotIn("SECOND", self.engine.hold_deadlines)

    def test_approvals_use_current_aggregate_and_original_funding(self):
        customer = self.engine.customers["CUS-009"]
        for key, purpose, loan in [("GIFT", "S1301", "0.00"), ("EDU", "S0305", "600000.00")]:
            self.engine.handle_remit([
                key, "CUS-009", "USD", "INR", "4500000.00", purpose, "US", loan, "2026-03-20 11:00:00",
            ])
            self.assertEqual(self.engine.advices[key][0].status, "HOLD")
        self.assertEqual(customer.fy_tcs_inr, Decimal("400000.00"))
        self.engine.handle_approve(["GIFT", "2026-03-23 10:00:00"])
        self.engine.handle_approve(["EDU", "2026-03-23 11:00:00"])
        self.assertEqual(customer.fy_tcs_inr, Decimal("9400000.00"))
        self.assertEqual(self.engine.advices["GIFT"][0].tcs_amount, Decimal("780000.00"))
        # The gift exhausted the exemption. All 600,000 loan and 3,900,000 non-loan are taxable.
        self.assertEqual(self.engine.advices["EDU"][0].tcs_amount, Decimal("198000.00"))

    def test_recheck_after_value_date_preserves_debit(self):
        self.engine.handle_remit([
            "LATE", "CUS-008", "USD", "FX", "30000", "S0001", "US", "0.00", "2026-03-23 11:30:00",
        ])
        before = self.engine.advices["LATE"][0]
        self.assertEqual(before.value_date, date(2026, 3, 24))
        with redirect_stdout(StringIO()) as output:
            self.engine.handle_rate_recheck(["LATE", "2026-03-26"])
        self.assertIn("RATE_RECHECK ERROR", output.getvalue())
        self.assertEqual(self.engine.advices["LATE"][0], before)
        self.assertEqual(self.engine.transactions["LATE"]["charges"]["total_debit_inr"],
                         Decimal("3010839.35"))

    def test_inr_volume_discount_uses_rounded_standard_quote(self):
        # April 7 USD 84.2075. A standard quote of 84.6285 reaches USD 25,000 at INR 2,115,712.50.
        cases = [
            ("BELOW", "USD", "2115711.65", "84.6285", "24999.99", "24999.99"),
            ("EXACT", "USD", "2115712.50", "84.5443", "25024.90", "25024.90"),
            ("HIGH", "USD", "3000000.00", "84.5443", "35484.36", "35484.36"),
            # The discount depends on USD equivalent, not the AED quantity.
            ("AED-LOW", "AED", "1000000.00", "22.7894", "43880.05", "11787.05"),
            ("AED-HIGH", "AED", "3000000.00", "22.7668", "131770.82", "35396.25"),
        ]
        for key, currency, amount, rate, fx, usd in cases:
            with self.subTest(key=key):
                self.engine.handle_remit([
                    key, "CUS-008", currency, "INR", amount, "S0001", "US", "0.00", "2026-04-07 11:00:00",
                ])
                advice, req, _ = self.engine.advices[key]
                self.assertEqual(advice.customer_rate, Decimal(rate))
                self.assertEqual(advice.gross_inr, Decimal(amount))
                self.assertEqual(req.fx_amount, Decimal(fx))
                self.assertEqual(self.engine.transactions[key]["usd_equivalent"], Decimal(usd))

    def test_invalid_funding_cannot_generate_negative_tax(self):
        with self.assertRaises(ValueError):
            calculate_tcs(Decimal("100000"), Decimal("1000000"), "S0305", False, Decimal("1"))
        for funded in ("-0.01", "200000", "NaN", "Infinity"):
            with self.subTest(funded=funded), self.assertRaises(ValueError):
                calculate_tcs(Decimal("100000"), Decimal("1000000"), "S0305", True, Decimal(funded))

    def test_invalid_funding_rejected_even_below_exemption(self):
        customer = self.engine.customers["CUS-009"]
        before = (customer.fy_lrs_usd, customer.fy_tcs_inr)
        for key, purpose, loan in [("OVER", "S0305", "100000.01"), ("NEG", "S0305", "-1"),
                                   ("WRONG", "S1301", "500"), ("BAD", "S0305", "invalid")]:
            with self.subTest(key=key), redirect_stdout(StringIO()) as output:
                self.engine.handle_remit([
                    key, "CUS-009", "GBP", "INR", "100000", purpose, "GB", loan, "2026-03-20 12:00:00",
                ])
                self.assertIn("loan_funded_inr", output.getvalue())
                self.assertNotIn(key, self.engine.transactions)
                self.assertEqual((customer.fy_lrs_usd, customer.fy_tcs_inr), before)

    def test_missing_booking_rates_are_reported(self):
        for currency in ("AED", "USD"):
            with self.subTest(currency=currency):
                key = (date(2026, 3, 20), currency)
                saved = self.engine.rates.pop(key)
                output = StringIO()
                with redirect_stdout(output):
                    self.engine.handle_remit([
                        "RQ-0015", "CUS-007", "AED", "FX", "9000.00", "S1301",
                        "AE", "0.00", "2026-03-19 11:00:00",
                    ])
                self.engine.rates[key] = saved
                self.assertIn(f"Missing exchange rate for {currency} on 2026-03-20",
                              output.getvalue())
                self.assertNotIn("RQ-0015", self.engine.advices)
