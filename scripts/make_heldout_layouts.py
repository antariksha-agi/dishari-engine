"""Write the two HELD-OUT synthetic layouts (heldout_rrb_legacy, heldout_nbfc_portal) and their truth.

Written before dishari/mapping.py and never read while tuning it. Deterministic (seeded):

    python scripts/make_heldout_layouts.py [out_dir]
"""
import csv
import json
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Default: the fixtures folder. Pass another folder to regenerate elsewhere and compare.
OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "tests" / "fixtures" / "layouts"
OUT.mkdir(parents=True, exist_ok=True)
rng = random.Random(9001)
FIRST = ["Asha", "Bimal", "Chitra", "Dipak", "Esha", "Farid", "Gita", "Hari", "Ila", "Jatin", "Kamala", "Lokesh"]
LAST = ["Mondal", "Das", "Roy", "Sahu", "Patra", "Ghosh", "Nayak", "Behera"]


def indian(n):
    s = str(n)
    if len(s) <= 3:
        return s
    head, tail = s[:-3], s[-3:]
    parts = []
    while len(head) > 2:
        parts.insert(0, head[-2:])
        head = head[:-2]
    if head:
        parts.insert(0, head)
    return ",".join(parts + [tail])


def write(name, header, rows, truth):
    with open(OUT / f"{name}.csv", "w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)
    (OUT / f"{name}.truth.json").write_text(json.dumps(truth, indent=2) + "\n", encoding="utf-8")


def rrb_legacy():
    header = ["ACNO", "BORROWER_NM", "BIRTH_DT", "SEX", "CASTE", "STATE", "RURAL_URBAN", "FAMILY_INCOME",
              "LIMIT_AMT", "BAL_OS", "CUSTOMER_NO", "BPL", "KHATA_NO", "LAND_AREA_AC", "BRANCH_CODE", "DISB_DT"]
    rows = []
    for i in range(20):
        limit = rng.choice([50000, 80000, 120000, 150000, 200000])
        rows.append([
            f"{rng.randint(1, 99999999):010d}", f"{rng.choice(FIRST)} {rng.choice(LAST)}",
            f"{rng.randint(1, 28):02d}/{rng.randint(1, 12):02d}/{rng.randint(1955, 2000)}",
            rng.choice("MF"), rng.choice(["SC", "ST", "OBC", "GEN"]), rng.choice(["WB", "OD"]),
            rng.choice("RU"), indian(rng.randint(40, 300) * 1000), indian(limit),
            indian(rng.randint(0, limit)), f"C{rng.randint(1000, 9999)}", rng.choice("YN"),
            f"{rng.randint(1, 900)}/{rng.randint(1, 40)}", f"{rng.randint(1, 80) / 10:.1f}",
            f"{rng.randint(100, 999)}",
            f"{rng.randint(1, 28):02d}/{rng.randint(1, 12):02d}/{rng.randint(2018, 2025)}",
        ])
    truth = {"ACNO": "account_id", "BORROWER_NM": None, "BIRTH_DT": "dob", "SEX": "gender",
             "CASTE": "social_category", "STATE": "state_of_residence", "RURAL_URBAN": "area_type",
             "FAMILY_INCOME": "annual_family_income", "LIMIT_AMT": "sanctioned_limit_inr",
             "BAL_OS": "outstanding_inr", "CUSTOMER_NO": "person_key", "BPL": "bpl",
             "KHATA_NO": "land_parcel_id", "LAND_AREA_AC": "land_holding_acres", "BRANCH_CODE": None,
             "DISB_DT": None}
    write("heldout_rrb_legacy", header, rows, truth)


def nbfc_portal():
    header = ["loanAccountNumber", "applicantName", "dateOfBirth", "gender", "category", "residenceState",
              "annualIncome", "sanctionedAmount", "drawingPower", "principalOutstanding", "panNumber",
              "mobileNumber", "disbursalDate", "occupationType", "customerId", "isTaxPayer"]
    rows = []
    for i in range(20):
        limit = rng.choice([100000, 250000, 400000, 500000])
        rows.append([
            f"LN{rng.randint(100000, 999999)}", f"{rng.choice(FIRST)} {rng.choice(LAST)}",
            f"{rng.randint(1960, 2002)}-{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d}",
            rng.choice(["Male", "Female"]), rng.choice(["GEN", "OBC", "SC", "ST", "EWS"]),
            rng.choice(["WB", "JH", "OD", "BR"]), str(rng.randint(100, 900) * 1000), str(limit),
            str(rng.randint(limit // 2, limit)), str(rng.randint(0, limit)),
            "".join(rng.choice("ABCDEFGHJK") for _ in range(5)) + f"{rng.randint(1000, 9999)}" + rng.choice("PQRS"),
            f"9{rng.randint(100000000, 999999999)}",
            f"{rng.randint(2019, 2025)}-{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d}",
            rng.choice(["Salaried", "Self Employed", "Agriculture"]), f"CU-{rng.randint(10000, 99999)}",
            rng.choice(["true", "false"]),
        ])
    truth = {"loanAccountNumber": "account_id", "applicantName": None, "dateOfBirth": "dob", "gender": "gender",
             "category": "social_category", "residenceState": "state_of_residence",
             "annualIncome": "annual_individual_income", "sanctionedAmount": "sanctioned_limit_inr",
             "drawingPower": "drawing_power_inr", "principalOutstanding": "outstanding_inr", "panNumber": None,
             "mobileNumber": None, "disbursalDate": None, "occupationType": "occupation",
             "customerId": "person_key", "isTaxPayer": "income_tax_payer_ever"}
    write("heldout_nbfc_portal", header, rows, truth)


rrb_legacy()
nbfc_portal()
