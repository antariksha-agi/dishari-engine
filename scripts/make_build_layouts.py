"""Write the two BUILD synthetic layouts (cbs_style, coop_excel) and their truth, used for tuning.

Deterministic (seeded):

    python scripts/make_build_layouts.py [out_dir]
"""
import csv
import json
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Default: the fixtures folder. Pass another folder to regenerate elsewhere and compare.
OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "tests" / "fixtures" / "layouts"
rng = random.Random(4242)
FIRST = ["Anil", "Bina", "Chandan", "Durga", "Gopal", "Jaya", "Kiran", "Mina", "Nitai", "Puja", "Rabi", "Sima"]
LAST = ["Sarkar", "Pal", "Biswas", "Majhi", "Hembram", "Kar", "Jena", "Mishra"]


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


def cbs_style():
    header = ["ACCT_NO", "CUST_ID", "CUST_NAME", "DOB", "GENDER_CD", "CAT", "STATE_CD", "AREA_FLG",
              "ANN_INC_AMT", "SANC_LMT", "DP", "OS_AMT", "BPL_FLG", "BR_CODE", "LAND_ACRES"]
    rows = []
    for i in range(20):
        limit = rng.choice([60000, 90000, 120000, 150000, 250000])
        rows.append([
            f"{rng.randint(1, 9999999):012d}", f"C{rng.randint(100000, 999999)}",
            f"{rng.choice(FIRST)} {rng.choice(LAST)}",
            f"{rng.randint(1, 28):02d}-{rng.randint(1, 12):02d}-{rng.randint(1950, 2003)}",
            rng.choice("MF"), rng.choice(["SC", "ST", "OBC", "GEN", "EWS"]), rng.choice(["WB", "JH"]),
            rng.choice("RU"), indian(rng.randint(30, 400) * 1000), indian(limit),
            indian(rng.randint(limit // 2, limit)), indian(rng.randint(0, limit)), rng.choice("YN"),
            f"{rng.randint(1000, 9999)}", f"{rng.randint(1, 60) / 10:.2f}",
        ])
    truth = {"ACCT_NO": "account_id", "CUST_ID": "person_key", "CUST_NAME": None, "DOB": "dob",
             "GENDER_CD": "gender", "CAT": "social_category", "STATE_CD": "state_of_residence",
             "AREA_FLG": "area_type", "ANN_INC_AMT": "annual_family_income", "SANC_LMT": "sanctioned_limit_inr",
             "DP": "drawing_power_inr", "OS_AMT": "outstanding_inr", "BPL_FLG": "bpl", "BR_CODE": None,
             "LAND_ACRES": "land_holding_acres"}
    write("cbs_style", header, rows, truth)


def coop_excel():
    header = ["Account No.", "Member Name", "Date of Birth", "Gender", "Caste Category", "Village",
              "Annual Family Income (Rs)", "Loan Limit", "Outstanding Balance", "Farmer ID", "Survey No",
              "Land (Acres)", "Below Poverty Line", "Occupation", "Sanction Date"]
    rows = []
    for i in range(20):
        limit = rng.choice([25000, 50000, 75000, 100000])
        rows.append([
            f"{rng.randint(1, 99999):06d}", f"{rng.choice(FIRST)} {rng.choice(LAST)}",
            f"{rng.randint(1, 28):02d}/{rng.randint(1, 12):02d}/{rng.randint(1950, 2003)}",
            rng.choice(["Male", "Female"]), rng.choice(["SC", "ST", "OBC", "General"]),
            rng.choice(["Kalna", "Purbasthali", "Memari", "Katwa", "Bhatar"]),
            indian(rng.randint(20, 200) * 1000), indian(limit), indian(rng.randint(0, limit)),
            f"F-{rng.randint(1000, 9999)}", f"{rng.randint(1, 700)}/{rng.randint(1, 9)}",
            f"{rng.randint(1, 50) / 10:.1f}", rng.choice(["Yes", "No"]),
            rng.choice(["Agriculture", "Labour", "Other"]),
            f"{rng.randint(1, 28):02d}/{rng.randint(1, 12):02d}/{rng.randint(2015, 2025)}",
        ])
    truth = {"Account No.": "account_id", "Member Name": None, "Date of Birth": "dob", "Gender": "gender",
             "Caste Category": "social_category", "Village": None,
             "Annual Family Income (Rs)": "annual_family_income", "Loan Limit": "sanctioned_limit_inr",
             "Outstanding Balance": "outstanding_inr", "Farmer ID": "person_key", "Survey No": "land_parcel_id",
             "Land (Acres)": "land_holding_acres", "Below Poverty Line": "bpl", "Occupation": "occupation",
             "Sanction Date": None}
    write("coop_excel", header, rows, truth)


cbs_style()
coop_excel()
