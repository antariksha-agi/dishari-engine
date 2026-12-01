"""Generate the frontend's mock-mode results by running the real evaluator.

Run from the repository root:

    python scripts/make_mock_results.py

It copies the rule envelopes the demo uses into frontend/src/mock/ and writes
frontend/src/mock/results.json with each sample applicant's facts and the
exact output of dishari.evaluate.evaluate(). Verdicts are never hand-written.
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from demo_apy import APPLICANTS as APY_APPLICANTS  # noqa: E402
from dishari.evaluate import evaluate  # noqa: E402

EVALUATION_DATE = "2026-12-02"
MOCK_DIR = ROOT / "frontend" / "src" / "mock"

SCHEMES = [
    {
        "scheme_id": "apy",
        "name": "Atal Pension Yojana",
        "rule_file": "FIN-04.json",
        "samples": [
            ("apy-a", "Applicant A: citizen with an account, never paid tax", APY_APPLICANTS["A"]),
            ("apy-b", "Applicant B: has paid income tax", APY_APPLICANTS["B"]),
            ("apy-c", "Applicant C: bank account not stated", APY_APPLICANTS["C"]),
        ],
    },
    {
        "scheme_id": "standup_india",
        "name": "Stand-Up India",
        "rule_file": "JS-18.json",
        "samples": [
            (
                "sui-woman",
                "Woman, 30, new manufacturing enterprise",
                {"dob": "1996-04-12", "gender": "female", "sector": "manufacturing", "enterprise_status": "new"},
            ),
            (
                "sui-man",
                "Man, general category, 30",
                {"dob": "1996-04-12", "gender": "male", "social_category": "GEN", "sector": "manufacturing"},
            ),
            (
                "sui-no-sector",
                "Woman, 30, sector not stated",
                {"dob": "1996-04-12", "gender": "female", "enterprise_status": "new"},
            ),
        ],
    },
]


def main() -> None:
    output = {"evaluation_date": EVALUATION_DATE, "schemes": []}
    for scheme in SCHEMES:
        rule_text = (ROOT / "rules" / scheme["rule_file"]).read_text(encoding="utf-8")
        envelope = json.loads(rule_text)
        (MOCK_DIR / scheme["rule_file"]).write_text(rule_text, encoding="utf-8")

        samples = []
        for sample_id, label, facts in scheme["samples"]:
            result = evaluate(dict(facts), envelope, EVALUATION_DATE)
            samples.append({"id": sample_id, "label": label, "facts": facts, "result": result})
            print(f"{scheme['scheme_id']:>14} {sample_id:<14} {result['verdict']}")

        output["schemes"].append({
            "scheme_id": scheme["scheme_id"],
            "name": scheme["name"],
            "rule_file": scheme["rule_file"],
            "samples": samples,
        })

    path = MOCK_DIR / "results.json"
    path.write_text(json.dumps(output, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {path.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
