from dataclasses import replace
from datetime import datetime, date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from src.models import Customer, RemittanceRequest, DebitAdvice
from src.rules.validation import validate_remittance
from src.rules.rates import get_spread, compute_customer_rate, check_rate_recheck
from src.rules.charges import calculate_all_charges
from src.rules.value_date import CUTOFF_TIME, add_business_days, compute_booking_date, compute_value_date
from src.output import print_debit_advice, print_fy_summary

PAISA = Decimal('0.01')


def financial_year(day: date) -> str:
    start = day.year if day.month >= 4 else day.year - 1
    return f"{start}-{(start + 1) % 100:02d}"


class RemittanceEngine:
    def __init__(self, customers: dict[str, Customer], rates: dict[tuple[date, str], Decimal], holidays: dict[str, set[date]]):
        self.customers = customers
        self.year_balances = {}
        self.rates = rates
        self.holidays = holidays
        self.ind_holidays = holidays.get('IN', holidays.get('IND', set()))
        self.hold_deadlines = {}
        self.txn_counter = 1
        # In-memory store: request_id/txn_id -> dict
        self.transactions = {}
        # Stores debit advice objects: request_id/txn_id -> (DebitAdvice, RemittanceRequest, Customer)
        self.advices = {}

    def customer_for_year(self, cust_id: str, fy: str) -> Customer:
        opening = self.customers[cust_id]
        if not opening.fy_opening or opening.fy_opening == fy:
            return opening
        key = (cust_id, fy)
        if key not in self.year_balances:
            self.year_balances[key] = replace(
                opening, fy_opening=fy, fy_lrs_usd=Decimal("0"), fy_tcs_inr=Decimal("0")
            )
        return self.year_balances[key]

    def expire_holds(self, event_day: date):
        # A hold remains approvable through the end of the second banking day.
        for txn_id, deadline in list(self.hold_deadlines.items()):
            if event_day > deadline:
                self.transactions[txn_id]["status"] = "REJECTED"
                advice, req, customer = self.advices[txn_id]
                self.advices[txn_id] = (
                    replace(advice, status="REJECTED",
                            reject_reason="Compliance hold expired after two Indian business days"),
                    req, customer,
                )
                del self.hold_deadlines[txn_id]

    def process_command_file(self, command_filepath: str):
        with open(command_filepath, 'r', encoding='utf-8') as f:
            for raw_line in f:
                line = raw_line.strip()
                if not line or line.startswith('#'):
                    continue
                
                # Split using pipe delimiter '|'
                parts = [p.strip() for p in line.split('|')]
                cmd = parts[0].upper()

                if cmd == 'REMIT':
                    self.handle_remit(parts[1:])
                elif cmd == 'APPROVE':
                    self.handle_approve(parts[1:])
                elif cmd == 'CANCEL':
                    self.handle_cancel(parts[1:])
                elif cmd == 'RATE_RECHECK':
                    self.handle_rate_recheck(parts[1:])
                elif cmd == 'PRINT_ADVICE':
                    self.handle_print_advice(parts[1:])
                elif cmd == 'PRINT_FY_STATEMENT':
                    self.handle_print_fy_statement(parts[1:])
                elif cmd in ('LOAD_CUSTOMERS', 'LOAD_RATES', 'LOAD_HOLIDAYS'):
                    # Data already loaded in main.py, skip safely
                    continue
                else:
                    print(f"Unknown command: {cmd}")

        print_fy_summary({cid: self.customer_for_year(cid, "2026-27") for cid in self.customers})

    def handle_remit(self, args: list[str]):
        # The optional short form predates per-request education funding.
        if len(args) == 9:
            req_id, cust_id, currency, amt_type, amt_str, purpose_code, beneficiary_country, loan, date_str = args
            try:
                loan_funded_inr = Decimal(loan)
            except InvalidOperation:
                print(f"REMIT ERROR: {req_id} has invalid loan_funded_inr.")
                return
        elif len(args) == 6:
            cust_id, currency, amt_str, purpose_code, beneficiary_country, date_str = args
            loan_funded_inr = None
            req_id = f"RQ-{self.txn_counter:04d}"
            amt_type = "FX"
        else:
            print(f"REMIT: unexpected arguments count {len(args)}: {args}")
            return

        amount = Decimal(amt_str)
        try:
            req_dt = datetime.fromisoformat(date_str)
        except ValueError:
            req_dt = datetime.strptime(date_str, '%Y-%m-%d')

        self.expire_holds(req_dt.date())
        txn_id = req_id
        self.txn_counter += 1

        if cust_id not in self.customers:
            print(f"Error: Customer {cust_id} not found.")
            return

        ind_hols = self.ind_holidays
        dest_hols = self.holidays.get(beneficiary_country, set())
        booking_date = compute_booking_date(req_dt, ind_hols)
        for code in (currency, 'USD'):
            if not self.rates.get((booking_date, code)):
                print(f"Error: Missing exchange rate for {code} on {booking_date}.")
                return
        interbank_rate = self.rates[booking_date, currency]
        usd_rate = self.rates[booking_date, 'USD']

        # Resolve FX vs INR amount
        if amt_type.upper() == 'INR':
            gross_inr = amount.quantize(PAISA, rounding=ROUND_HALF_UP)
            # Test eligibility at the standard quote before applying a volume discount.
            standard_rate = compute_customer_rate(interbank_rate, get_spread(currency, Decimal('0')))
            standard_fx = (gross_inr / standard_rate).quantize(PAISA, rounding=ROUND_HALF_UP)
            standard_usd = (standard_fx * interbank_rate / usd_rate).quantize(PAISA, rounding=ROUND_HALF_UP)
            cust_rate = compute_customer_rate(interbank_rate, get_spread(currency, standard_usd))
            fx_amount = (gross_inr / cust_rate).quantize(PAISA, rounding=ROUND_HALF_UP)
        else:
            fx_amount = amount
            spread = get_spread(currency, fx_amount if currency == 'USD' else (fx_amount * interbank_rate) / usd_rate)
            cust_rate = compute_customer_rate(interbank_rate, spread)
            gross_inr = (fx_amount * cust_rate).quantize(PAISA, rounding=ROUND_HALF_UP)

        if currency == 'USD':
            usd_equivalent = fx_amount
        else:
            usd_equivalent = (fx_amount * interbank_rate / usd_rate).quantize(PAISA, rounding=ROUND_HALF_UP)

        val_date, vd_rules = compute_value_date(req_dt, currency, usd_equivalent, ind_hols, dest_hols)
        customer = self.customer_for_year(cust_id, financial_year(val_date))

        req = RemittanceRequest(
            txn_id=txn_id,
            cust_id=cust_id,
            currency=currency,
            fx_amount=fx_amount,
            purpose_code=purpose_code,
            beneficiary_country=beneficiary_country,
            timestamp=req_dt,
            inr_amount=gross_inr
        )

        status, applied_rules, reason = validate_remittance(customer, req, usd_equivalent)

        if status == 'REJECTED':
            advice = DebitAdvice(
                txn_id=txn_id,
                cust_id=cust_id,
                status=status,
                rule_ids=applied_rules,
                reject_reason=reason
            )
            self.advices[txn_id] = (advice, req, customer)
            return

        applied_rules.append("BR-03")
        applied_rules.extend(["BR-04", "BR-05"])
        try:
            charges = calculate_all_charges(
                gross_inr, customer.fy_tcs_inr, purpose_code, customer.edu_loan_flag, loan_funded_inr
            )
        except ValueError as error:
            print(f"REMIT ERROR: {txn_id} {error}.")
            return

        applied_rules.extend(vd_rules)

        txn_record = {
            "booking_date": booking_date,
            "loan_funded_inr": loan_funded_inr,
            "req": req,
            "customer": customer,
            "status": status,
            "interbank_rate": interbank_rate,
            "customer_rate": cust_rate,
            "gross_inr": gross_inr,
            "charges": charges,
            "value_date": val_date,
            "usd_equivalent": usd_equivalent,
            "applied_rules": applied_rules
        }
        self.transactions[txn_id] = txn_record

        if status == 'HOLD':
            self.hold_deadlines[txn_id] = add_business_days(booking_date, 2, ind_hols)
            advice = DebitAdvice(
                txn_id=txn_id,
                cust_id=cust_id,
                status="HOLD",
                rule_ids=applied_rules,
                reject_reason=reason
            )
            self.advices[txn_id] = (advice, req, customer)
            return

        self._accept(txn_record)

    def handle_approve(self, args: list[str]):
        if len(args) > 1:
            self.expire_holds(datetime.fromisoformat(args[1]).date())
        txn_id = args[0]
        txn = self.transactions.get(txn_id)
        if not txn or txn["status"] != "HOLD":
            print(f"APPROVE ERROR: Transaction {txn_id} not found on HOLD.")
            return

        customer = txn["customer"]
        req = txn["req"]
        # APPROVE clears compliance review, but never overrides the annual cap.
        status, rules, reason = validate_remittance(customer, req, txn["usd_equivalent"])
        if status == "REJECTED":
            del self.hold_deadlines[txn_id]
            txn["status"] = status
            advice = DebitAdvice(txn_id, customer.cust_id, status, rules, reject_reason=reason)
            self.advices[txn_id] = (advice, req, customer)
            print(f"APPROVE ERROR: {txn_id} rejected. {reason}.")
            return

        # Other transactions may have consumed part or all of the TCS exemption.
        txn["charges"] = calculate_all_charges(
            txn["gross_inr"], customer.fy_tcs_inr, req.purpose_code,
            customer.edu_loan_flag, txn["loan_funded_inr"],
        )
        del self.hold_deadlines[txn_id]
        self._accept(txn)

    def _accept(self, txn):
        txn_id = txn["req"].txn_id
        customer = txn["customer"]
        txn["status"] = "ACCEPTED"
        customer.fy_lrs_usd += txn["usd_equivalent"]
        customer.fy_tcs_inr = txn["charges"]["updated_fy_inr"]

        advice = DebitAdvice(
            txn_id=txn_id,
            cust_id=customer.cust_id,
            status="ACCEPTED",
            rule_ids=txn["applied_rules"],
            interbank_rate=txn["interbank_rate"],
            customer_rate=txn["customer_rate"],
            gross_inr=txn["gross_inr"],
            flat_charge=txn["charges"]["flat_charge"],
            gst_flat_charge=txn["charges"]["gst_flat_charge"],
            gst_conversion=txn["charges"]["gst_conversion"],
            tcs_amount=txn["charges"]["tcs_amount"],
            total_debit_inr=txn["charges"]["total_debit_inr"],
            value_date=txn["value_date"]
        )
        self.advices[txn_id] = (advice, txn["req"], customer)

    def handle_cancel(self, args: list[str]):
        txn_id, cancel_ts_str = args[0], args[1]
        try:
            cancel_dt = datetime.fromisoformat(cancel_ts_str)
        except ValueError:
            cancel_dt = datetime.strptime(cancel_ts_str, '%Y-%m-%d')

        self.expire_holds(cancel_dt.date())
        txn = self.transactions.get(txn_id)
        if not txn:
            print(f"CANCEL ERROR: Transaction {txn_id} not found.")
            return

        if txn["status"] != "ACCEPTED":
            print(f"CANCEL ERROR: Transaction {txn_id} is not active.")
            return

        if cancel_dt.date() > txn["value_date"]:
            print(f"CANCEL REJECTED (BR-09): {txn_id} cannot be cancelled after value date {txn['value_date']}.")
            return

        txn["status"] = "CANCELLED"
        txn["customer"].fy_lrs_usd -= txn["usd_equivalent"]
        advice, req, customer = self.advices[txn_id]
        customer.fy_tcs_inr -= advice.gross_inr
        charge = Decimal("0.00")
        if cancel_dt.date() == txn["booking_date"] and cancel_dt.time() >= CUTOFF_TIME:
            charge = (advice.gross_inr * Decimal("0.01")).quantize(PAISA, rounding=ROUND_HALF_UP)
        self.advices[txn_id] = (
            replace(advice, status="CANCELLED", cancellation_charge=charge,
                    total_debit_inr=charge, rule_ids=advice.rule_ids + ["BR-09"]),
            req, customer,
        )

    def handle_rate_recheck(self, args: list[str]):
        txn_id, check_date_str = args[0], args[1]
        check_date = datetime.strptime(check_date_str, '%Y-%m-%d').date()
        self.expire_holds(check_date)
        txn = self.transactions.get(txn_id)

        if not txn or txn["status"] != "ACCEPTED":
            print(f"RATE_RECHECK ERROR: {txn_id} is not an active accepted transaction.")
            return

        # EC-07 explicitly rechecks on the value date.
        if not txn["booking_date"] <= check_date <= txn["value_date"]:
            print(f"RATE_RECHECK ERROR: {txn_id} date outside booking through value date.")
            return

        currency = txn["req"].currency
        current_rate = self.rates.get((check_date, currency))
        if not current_rate:
            print(f"RATE_RECHECK: Missing rate for {currency} on {check_date}")
            return

        booking_rate = txn["interbank_rate"]
        triggered, diff = check_rate_recheck(booking_rate, current_rate)

        if triggered:
            spread = get_spread(currency, txn["usd_equivalent"])
            new_cust_rate = compute_customer_rate(current_rate, spread)
            new_gross = (txn["req"].fx_amount * new_cust_rate).quantize(PAISA, rounding=ROUND_HALF_UP)
            diff_debit = new_gross - txn["gross_inr"]
            txn["gross_inr"] = new_gross
            txn["charges"]["total_debit_inr"] += diff_debit
            advice, req, customer = self.advices[txn_id]
            # Keep booking figures and show the extra debit separately.
            self.advices[txn_id] = (
                replace(advice, repricing_debit=new_gross - advice.gross_inr,
                        total_debit_inr=txn["charges"]["total_debit_inr"],
                        rule_ids=txn["applied_rules"] + ["BR-10"]),
                req, customer,
            )

    def handle_print_advice(self, args: list[str]):
        req_id = args[0]
        advice_tuple = self.advices.get(req_id)
        if advice_tuple:
            advice, req, customer = advice_tuple
            print_debit_advice(advice, req, customer)
        else:
            print(f"ADVICE ERROR: No advice found for {req_id}")

    def handle_print_fy_statement(self, args: list[str]):
        cust_id = args[0]
        fy = args[1] if len(args) > 1 else "2026-27"
        if cust_id in self.customers:
            customer = self.customer_for_year(cust_id, fy)
            print("=" * 70)
            print(f"           ANNUAL STATEMENT FOR {cust_id} (FY {fy})           ")
            print("=" * 70)
            print(f"Customer Name : {customer.name}")
            print(f"PAN           : {customer.pan}")
            print(f"LRS Utilised  : USD {customer.fy_lrs_usd:>10,.2f}")
            print(f"Cumulative INR: INR {customer.fy_tcs_inr:>10,.2f}")
            print("=" * 70 + "\n")
