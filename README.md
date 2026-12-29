# Forex Outward Remittance Engine (PS-016)

Team T011's Python command-line application processes a batch of outward remittances. It checks Liberalised Remittance Scheme (LRS) limits, calculates exchange rates, TCS and GST, and prints debit advice and financial-year statements.

## Install

1. Install Python 3.9 or newer and Git. The engine and tests use only the Python standard library. No pip packages or services are required.
2. Clone the repository and enter its root directory. If you already have a checkout, open a terminal in the directory containing `main.py`.

```sh
git clone https://github.com/Chinmayee3096/T011-PS-016.git
cd T011-PS-016
python --version
```

Use `python3` or `py -3` in place of `python` if that is how your system starts Python 3.

## Run the sample

From the repository root, run

```sh
python main.py
```

The program reads `data/customers.csv`, `data/rates.csv` and `data/holidays.csv`, then processes `data/commands.txt` in order. The supplied batch prints 40 debit advices, 20 financial-year statements and a final LRS and TCS summary to the console. It does not write CSV exports or update the historical `output_run.txt`.

The [sample scenarios](data/README.md#planted-scenarios) deliberately exercise two invalid cancellations. RQ-0026 is past its value date and RQ-9999 does not exist. Both messages are expected. The advice output also shows rejected remittances, including RQ-0006 over the annual cap and RQ-0032 after its compliance hold expires.

If a booking-day rate is missing, check `data/rates.csv` for both the transaction currency and USD on the Indian booking date. The engine reports the missing rate and skips that request. A later `PRINT_ADVICE` for it will report missing advice. For example, March 19, 2026 is an Indian holiday, so RQ-0015 uses the March 20 rates.

## Run the tests

From the same directory, run

```sh
python -m unittest discover -s tests -v
```

The command discovers [rule tests](tests/test_rules.py) and [batch regression tests](tests/test_batch.py). A successful run ends with `OK`. The missing-rate test removes entries only from an in-memory copy of the rates.

## Submission materials

- [Design document (PDF)](docs/T011-PS-016-Design.pdf) and [Markdown version](docs/DESIGN.md)
- [Engineering decisions](DECISIONS.md) and [edge-case decision log](docs/DECISION_LOG.md)
- [Watch the PS-016 demo on Google Drive (3:59)](https://drive.google.com/file/d/1120fTWVdyjV67-q6bYq0kujw4tXpH7pY/view?usp=drivesdk)

## Key Features
- **LRS Cap Verification (BR-01 & BR-02):** Validates eligibility, KYC level, and enforces the USD 250,000 annual limit.
- **Dynamic Margins & Pricing (BR-03):** Computes customer exchange rates with tier-based spreads.
- **Taxation & Charges (BR-04 & BR-05):** Applies flat processing fees, statutory 18% GST tiers, and progressive TCS rates under Section 206C(1G).
- **Holiday & Value Date Calculation (BR-06 & BR-07):** Evaluates multi-country banking holidays and cutoff times.
- **Lifecycle Management (BR-08, BR-09, BR-10):** Compliance holds and approvals, cancellation checks, and rate rechecks.

## Project Structure
```text
├── data/              # CSV profiles, rate matrices, holidays, commands
├── docs/              # Architectural design document
├── src/               # Core business logic, engine, and models
├── tests/             # Unit test suite
└── main.py            # Entry point for batch processing
```
