"""Generate the synthetic KCC and exposure loan book, its planted cases and the bank profile.

Run from the repository root:

    python scripts/make_loan_book.py                 # seed 2026, writes data/loan_book/
    python scripts/make_loan_book.py --seed 7 --out /tmp/book

Writes three files:

    kcc_book.csv        ~1,000 KCC accounts in the /batch format (account_id first, registry v3 columns)
    expected_flags.csv  every planted account with the verdict Dishari should give and why
    bank_profile.json   the bank's capital funds and the evaluation date the book is built for

The book has one column that is not in contracts/registry.json: ekyc_completed. It is added to the
registry live, as an officer-approved extension (EKYC_PROPOSAL below is that proposal), so the
book only parses against the effective registry once the proposal is approved.

Everything is synthetic. person_key is a random hex token from the seeded generator, never anything
that looks like an Aadhaar number or a name. The same seed gives byte-identical files every time.

How it is built: the planted cases are written first, with fixed account ids; then a clean
population is generated that cannot trip any of the limits below; then the two are merged and
sorted by account_id. A clean account never shares a farmer, a land parcel or a borrower group
with a planted one, so each planted case is caught for its own reason only.
"""

import argparse
import csv
import io
import json
import random
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = ROOT / "data" / "loan_book"
DEFAULT_SEED = 2026

# --- Limits the planted cases are built around -------------------------------------------------
# From the Modified Interest Subvention Scheme (MISS) for KCC loans. Antariksha confirms the
# clause wording; if a number changes, change it here only and regenerate.
PER_FARMER_CAP_INR = 300_000         # short-term KCC loans eligible for subvention, per farmer
ALLIED_ONLY_CAP_INR = 200_000        # farmers with only animal husbandry / fisheries KCC
MISS_RATE_PA = 7.0                   # rate the bank may charge the farmer on eligible loans

# --- The bank (fictional). The exposure rule reads these from bank_profile.json. ---------------
BANK_PROFILE = {
    "bank": "Synthetic Small Finance Bank (fictional)",
    "capital_funds_inr": 10_000_000,
    "capital_funds_as_of": "2026-03-31",
    "group_exposure_limit_percent": 15,
    "evaluation_date": "2026-03-31",
    "note": "Synthetic. Exposure limit for a borrower group = capital_funds_inr x "
            "group_exposure_limit_percent / 100.",
    # The same figure in the shape /evaluate, /batch and /compare take as bank_profile.
    "bank_profile": {
        "as_of": "2026-03-31",
        "source": "Synthetic balance sheet as at 2026-03-31 (fictional bank)",
        "facts": {"capital_funds_inr": 10_000_000},
    },
}
GROUP_CAP_INR = BANK_PROFILE["capital_funds_inr"] * BANK_PROFILE["group_exposure_limit_percent"] // 100
EVALUATION_DATE = date.fromisoformat(BANK_PROFILE["evaluation_date"])

# Clean accounts stay clearly inside every limit, so a boundary is only ever touched on purpose (P7).
CLEAN_FARMER_MAX_INR = 290_000
CLEAN_ALLIED_MAX_INR = 190_000
CLEAN_ACCOUNTS = 975
BRANCHES = [f"BR-{n:02d}" for n in range(1, 13)]
SANCTION_FROM, SANCTION_TO = date(2025, 4, 1), date(2026, 3, 31)  # one financial year

COLUMNS = (
    "account_id", "person_key", "land_parcel_id", "branch_id", "product", "sanction_date",
    "sanctioned_limit_inr", "drawing_power_inr", "outstanding_inr", "interest_rate_charged_pa",
    "prompt_repayment", "borrower_group_id", "related_party", "land_holding_acres",
    "income_tax_payer_ever", "income_tax_payer_ever__source", "income_tax_payer_ever__as_of",
    "ekyc_completed",
)

# The registry-extension proposal that makes ekyc_completed a field. Not in registry.json on purpose.
# No proposed_by: the API takes the proposer from the officer key sent, and a different officer approves.
EKYC_FIELD = "ekyc_completed"
EKYC_PROPOSAL = {
    "name": EKYC_FIELD, "type": "boolean", "unit": None, "classification": "not_suggestible",
    "label": "Aadhaar e-KYC completed",
    "definition": "The borrower's Aadhaar is seeded to the account and e-KYC authentication is complete.",
    "source_sentence": "Aadhaar seeding and authentication are mandatory for availing benefits under the scheme.",
    "doc_id": "RBI-11",
}
FLAG_COLUMNS = ("case_id", "account_id", "expected_verdict", "problem", "expected_clause")


class Book:
    """Seeded source of every random value, plus the ids already handed out."""

    def __init__(self, seed: int):
        self.rng = random.Random(seed)
        self.used_keys: set[str] = set()
        self.parcel_seq = 0
        self.group_seq = 0
        self.rows: list[dict] = []

    def person_key(self) -> str:
        while True:
            key = f"pk_{self.rng.getrandbits(64):016x}"
            if key not in self.used_keys:
                self.used_keys.add(key)
                return key

    def parcel(self) -> str:
        self.parcel_seq += 1
        return f"LP-{self.parcel_seq:06d}"

    def group(self, kind: str = "IND") -> str:
        self.group_seq += 1
        return f"BG-{kind}-{self.group_seq:05d}"

    def sanction_date(self) -> str:
        span = (SANCTION_TO - SANCTION_FROM).days
        return (SANCTION_FROM + timedelta(days=self.rng.randint(0, span))).isoformat()

    def account(self, *, person: str, parcel: str, group: str, product: str, limit: int,
                rate: float = MISS_RATE_PA, branch: str | None = None, **overrides) -> dict:
        """One account row with realistic drawing power, balance and a trusted tax-status fact."""
        rng = self.rng
        drawing = limit * rng.randint(60, 100) // 100
        row = {
            "person_key": person,
            "land_parcel_id": parcel,
            "branch_id": branch or rng.choice(BRANCHES),
            "product": product,
            "sanction_date": self.sanction_date(),
            "sanctioned_limit_inr": limit,
            "drawing_power_inr": drawing,
            "outstanding_inr": drawing * rng.randint(0, 100) // 100,
            "interest_rate_charged_pa": rate,
            "prompt_repayment": rng.random() < 0.8,
            "borrower_group_id": group,
            "related_party": False,
            "land_holding_acres": round(rng.uniform(0.5, 10.0), 2),
            "income_tax_payer_ever": False,
            "income_tax_payer_ever__source": "bank_record",
            "income_tax_payer_ever__as_of": (EVALUATION_DATE - timedelta(days=rng.randint(10, 300))).isoformat(),
            "ekyc_completed": True,
        }
        row.update(overrides)
        return row


def _amount(rng: random.Random, low: int, high: int) -> int:
    """A sanction amount in whole thousands of five, as banks sanction them."""
    return rng.randint(low // 5_000, high // 5_000) * 5_000


# --- Expected clauses (the circular each planted case is decided under) ----------------------
GROUP_LIMIT_CLAUSE = ("RBI-12 para 10: group exposure at most 15% of capital funds "
                      f"(Rs {GROUP_CAP_INR} at capital Rs {BANK_PROFILE['capital_funds_inr']})")
PER_FARMER_CLAUSE = (f"subvention claim capped at Rs {PER_FARMER_CAP_INR} per farmer across accounts "
                     "(RBI-11 3(ii))")

# --- Planted cases --------------------------------------------------------------------------
# Each returns [(account_id, row, expected_verdict, problem, expected_clause)]. An account expected
# to pass has a blank expected_clause: no clause fails it.

def planted_cases(book: Book) -> list[tuple]:
    cases = []

    def add(case, account_id, row, verdict, problem, clause):
        cases.append((case, account_id, row, verdict, problem, clause))

    # P1: one farmer, 3 crop accounts in 2 branches, total 4.2 lakh, over the 3 lakh per-farmer cap.
    farmer = book.person_key()
    for account_id, limit, branch in (("KCC-104217", 150_000, "BR-03"), ("KCC-104218", 150_000, "BR-03"),
                                      ("KCC-209331", 120_000, "BR-07")):
        add("P1", account_id, book.account(person=farmer, parcel=book.parcel(), group=book.group(),
                                           product="KCC_CROP", limit=limit, branch=branch),
            "not_eligible", "One farmer, 3 accounts in 2 branches, total Rs 4,20,000", PER_FARMER_CLAUSE)
    # The three accounts are one farmer, so they share one borrower group too.
    group = cases[-1][2]["borrower_group_id"]
    for case in cases:
        case[2]["borrower_group_id"] = group

    # P2: allied-only farmer (dairy), 2.4 lakh: under the 3 lakh cap, over the 2 lakh allied sub-limit.
    add("P2", "KCC-311502", book.account(person=book.person_key(), parcel=book.parcel(), group=book.group(),
                                         product="KCC_ALLIED", limit=240_000),
        "not_eligible", "Allied-only farmer, total Rs 2,40,000",
        "RBI-11 2(iii)")

    # P3: one farmer, two accounts on the same land parcel. Only the higher sanction gets the benefit.
    farmer, parcel, group = book.person_key(), book.parcel(), book.group()
    add("P3", "KCC-402288", book.account(person=farmer, parcel=parcel, group=group,
                                         product="KCC_CROP", limit=150_000),
        "eligible", "Two accounts on one land parcel; this is the higher sanction", "")
    add("P3", "KCC-402289", book.account(person=farmer, parcel=parcel, group=group,
                                         product="KCC_CROP", limit=100_000),
        "not_eligible", "Two accounts on one land parcel; this is the lower sanction",
        "RBI-11 3(ii)")

    # P4: one land parcel under two different person_keys: a possible duplicate identity.
    # Equal sanctions on purpose: is_max then has no winner, so nothing decides it but an officer.
    parcel = book.parcel()
    for account_id in ("KCC-517740", "KCC-603915"):
        add("P4", account_id, book.account(person=book.person_key(), parcel=parcel, group=book.group(),
                                           product="KCC_CROP", limit=120_000),
            "insufficient_data", "One land parcel under two different person_keys",
            "RBI-11 3(ii) covers one farmer with several accounts; circular is silent on different "
            "farmers on one parcel — officer decides")

    # P5: interest charged above the MISS rate.
    add("P5", "KCC-625004", book.account(person=book.person_key(), parcel=book.parcel(), group=book.group(),
                                         product="KCC_CROP", limit=180_000, rate=9.5),
        "not_eligible", f"Interest charged 9.5% against {MISS_RATE_PA}%",
        "RBI-11 2(i) table")

    # P6: Aadhaar e-KYC not completed; the only account in the book with ekyc_completed false.
    add("P6", "KCC-718346", book.account(
        person=book.person_key(), parcel=book.parcel(), group=book.group(), product="KCC_CROP", limit=160_000,
        ekyc_completed=False),
        "not_eligible", "Aadhaar e-KYC not completed",
        'RBI-11 3(i) "Aadhaar seeding and authentication are mandatory for availing benefits under the scheme."')

    # P7: farmer totals of exactly 3,00,000 (passes) and 3,00,001 (flagged).
    add("P7", "KCC-803001", book.account(person=book.person_key(), parcel=book.parcel(), group=book.group(),
                                         product="KCC_CROP", limit=300_000),
        "eligible", "Farmer total exactly Rs 3,00,000", "")
    farmer, group = book.person_key(), book.group()
    for account_id, limit in (("KCC-803002", 200_000), ("KCC-803003", 100_001)):
        add("P7", account_id, book.account(person=farmer, parcel=book.parcel(), group=group,
                                           product="KCC_CROP", limit=limit),
            "not_eligible", "Farmer total Rs 3,00,001", PER_FARMER_CLAUSE)

    # P8: a borrower group (JLG) whose total exposure is over the bank's group limit.
    # Six farmers at 2.8 lakh each: every farmer is under their own cap, the group is at 16.8 lakh.
    group = book.group("JLG")
    for n in range(6):
        add("P8", f"KCC-9100{n + 1:02d}", book.account(person=book.person_key(), parcel=book.parcel(), group=group,
                                                      product="KCC_CROP", limit=280_000),
            "not_eligible", "Borrower group total Rs 16,80,000", GROUP_LIMIT_CLAUSE)
    return cases


# --- Clean population -------------------------------------------------------------------------

def clean_accounts(book: Book, count: int) -> list[dict]:
    """Accounts that pass every limit: farmer totals <= 2.9 lakh (allied-only <= 1.9 lakh),
    unique parcels, rates at or below the MISS rate, JLG totals far under the group limit."""
    rng, rows = book.rng, []
    rate = lambda: MISS_RATE_PA if rng.random() < 0.9 else rng.choice((6.5, 6.75))  # noqa: E731

    while len(rows) < count:
        kind = rng.random()
        if kind < 0.10 and count - len(rows) >= 6:
            # A joint liability group of 4-6 small crop loans.
            group = book.group("JLG")
            for _ in range(rng.randint(4, 6)):
                rows.append(book.account(person=book.person_key(), parcel=book.parcel(), group=group,
                                         product="KCC_CROP", limit=_amount(rng, 25_000, 150_000), rate=rate()))
        elif kind < 0.25 and count - len(rows) >= 2:
            # One farmer with a crop and an allied account, the total under the cap.
            person, group = book.person_key(), book.group()
            crop = _amount(rng, 50_000, 200_000)
            allied = _amount(rng, 25_000, CLEAN_FARMER_MAX_INR - crop)
            for product, limit in (("KCC_CROP", crop), ("KCC_ALLIED", allied)):
                rows.append(book.account(person=person, parcel=book.parcel(), group=group,
                                         product=product, limit=limit, rate=rate()))
        elif kind < 0.35:
            rows.append(book.account(person=book.person_key(), parcel=book.parcel(), group=book.group(),
                                     product="KCC_ALLIED", limit=_amount(rng, 25_000, CLEAN_ALLIED_MAX_INR),
                                     rate=rate()))
        else:
            rows.append(book.account(person=book.person_key(), parcel=book.parcel(), group=book.group(),
                                     product="KCC_CROP", limit=_amount(rng, 25_000, CLEAN_FARMER_MAX_INR),
                                     rate=rate()))
    return rows


# --- Output -----------------------------------------------------------------------------------

def _cell(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return "" if value is None else str(value)


def _csv(header: tuple, rows: list[dict]) -> str:
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(header)
    for row in rows:
        writer.writerow([_cell(row.get(column)) for column in header])
    return buffer.getvalue()


def build(seed: int = DEFAULT_SEED) -> dict[str, str]:
    """Return {file name: file text} for one seed. Pure: same seed, same text."""
    book = Book(seed)
    planted = planted_cases(book)
    clean = clean_accounts(book, CLEAN_ACCOUNTS)

    planted_ids = {account_id for _, account_id, *_ in planted}
    accounts = [{"account_id": account_id, **row} for _, account_id, row, *_ in planted]
    clean_ids = (f"KCC-{n:06d}" for n in range(100_001, 1_000_000)
                 if f"KCC-{n:06d}" not in planted_ids)
    # Spread clean ids over the id space so planted accounts do not sit together at the top.
    stride = 7
    for row, account_id in zip(clean, (i for n, i in enumerate(clean_ids) if n % stride == 0)):
        accounts.append({"account_id": account_id, **row})
    accounts.sort(key=lambda row: row["account_id"])

    flags = [{"case_id": case, "account_id": account_id, "expected_verdict": verdict,
              "problem": problem, "expected_clause": clause}
             for case, account_id, _, verdict, problem, clause in planted]
    flags.sort(key=lambda row: (row["case_id"], row["account_id"]))

    return {
        "kcc_book.csv": _csv(COLUMNS, accounts),
        "expected_flags.csv": _csv(FLAG_COLUMNS, flags),
        "bank_profile.json": json.dumps({**BANK_PROFILE, "seed": seed}, indent=2) + "\n",
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    for name, text in build(args.seed).items():
        (args.out / name).write_text(text, encoding="utf-8", newline="")
        print(f"wrote {args.out / name}")


if __name__ == "__main__":
    main()
