"""Evaluate three sample applicants against the Atal Pension Yojana rule (rules/FIN-04.json)."""

import json
from pathlib import Path

from dishari.evaluate import evaluate


RULE_PATH = Path(__file__).resolve().parent / "rules" / "FIN-04.json"
EVALUATION_DATE = "2026-12-02"

APPLICANTS = {
    "A": {
        "dob": "1996-04-12",
        "indian_citizen": True,
        "has_savings_bank_account": True,
        "income_tax_payer_ever": False,
    },
    "B": {
        "dob": "2001-01-15",
        "indian_citizen": True,
        "has_savings_bank_account": True,
        "income_tax_payer_ever": True,
    },
    "C": {
        "dob": "1990-08-01",
        "indian_citizen": True,
        "income_tax_payer_ever": False,
    },
}


def main() -> None:
    envelope = json.loads(RULE_PATH.read_text(encoding="utf-8"))
    for name, facts in APPLICANTS.items():
        result = evaluate(facts, envelope, EVALUATION_DATE)
        print(f"Applicant {name}: {result['verdict']}")
        print(json.dumps(result, indent=2))
        print()

    first = evaluate(APPLICANTS["B"], envelope, EVALUATION_DATE)
    second = evaluate(APPLICANTS["B"], envelope, EVALUATION_DATE)
    identical = json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)
    print(f"Replay identical: {identical}")
    print(envelope["source_hash"])
    print(envelope["compiled_with"])


if __name__ == "__main__":
    main()
