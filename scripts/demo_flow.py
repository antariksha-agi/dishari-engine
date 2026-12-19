"""Run the full loan-book demo against a LOCAL Dishari server.

Start the server separately (production app factory, temporary database), then run from the
repository root:

    python scripts/demo_flow.py                    # server at http://127.0.0.1:8000
    python scripts/demo_flow.py --base-url http://127.0.0.1:8001   # --base is the same option

Keys come from environment variables only and are never printed:

    DEMO_OFFICER_A_KEY   officer A's own key (one of the keys in the server's DISHARI_OFFICER_KEYS)
    DEMO_OFFICER_B_KEY   officer B's own key (a different officer in DISHARI_OFFICER_KEYS)
    DISHARI_ADMIN_KEY    optional: used for /compile; officer A's key is used when it is unset

Steps:

0. The officer-revision route only takes a scheme that is already stored, so rbi-11 and rbi-12-a1
   are compiled once first (POST /compile, the real compiler: spends Groq tokens). Skipped for a
   scheme the database already has.
1. Officer A proposes the ekyc_completed registry field (EKYC_PROPOSAL); officer B approves it.
2. Officer A authors officer revisions for RBI-11 (MISS) and RBI-12-A1 (para 10). Every condition
   quotes its exact source sentence. For RBI-11, officer A attests the three things its sentences
   cannot settle (ATTESTATIONS below), each with verbatim evidence from the circular. The verifier
   status of each is printed, with every review reason and whether it was attested; if either
   revision is still quarantined the demo stops there, with the reasons.
3. Officer A tries to approve their own revision (409, shown); officer B approves.
4. POST /batch with data/loan_book/kcc_book.csv and the bank profile, once per scheme.
5. The flags are compared with data/loan_book/expected_flags.csv.

Standard library only. Nothing is written to disk.
"""

import argparse
import csv
import importlib.util
import io
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BOOK_DIR = ROOT / "data" / "loan_book"
TEXT_DIR = ROOT / "sources" / "text"
DEFAULT_BASE = "http://127.0.0.1:8000"
TIMEOUT = 120  # seconds; /compile alone may take up to the server's 60 s deadline

_spec = importlib.util.spec_from_file_location("make_loan_book", ROOT / "scripts" / "make_loan_book.py")
make_loan_book = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(make_loan_book)
EKYC_PROPOSAL = make_loan_book.EKYC_PROPOSAL

SCHEMES = {
    "rbi-11": ("RBI-11", "Modified Interest Subvention Scheme (MISS) for KCC loans, FY 2025-26"),
    "rbi-12-a1": ("RBI-12-A1", "SFB Concentration Risk Management Directions 2025, Chapter IV A.1"),
}

# ---- the officer's rules: every condition quotes its exact source sentence ---------------------

# RBI-11 (RBI/2025-26/193), sentences copied verbatim from sources/text/RBI-11.txt.
FARMER_CAP = ("A farmer shall be eligible to receive MISS benefit through multiple KCC subject to an overall "
              "limit of \u20b93 lakh per farmer across all such accounts.")                              # 3(ii)
ALLIED_CAP = ("Interest subvention and prompt repayment incentive benefits on short term crop loans and short "
              "term loans for allied activities will be available on an overall limit of \u20b93 lakh per annum "
              "subject to a maximum sub-limit of \u20b92 lakh per farmer in respect of those farmers involved only "
              "in activities related to animal husbandry, dairy, fisheries, bee keeping etc.")             # 2(iii)
ONE_PARCEL = ("However, he/she shall be eligible to receive MISS benefits for a specific land parcel through "
              "only one Kisan Credit Card (KCC) account.")                                                 # 3(ii)
TOP_SANCTION = ("In cases where a farmer maintains multiple KCC accounts linked to the same land parcel, MISS "
                "benefit shall be extended only to the account with the highest sanctioned loan amount, subject "
                "to the overall limit.")                                                                   # 3(ii)
LENDING_RATE = "2025-26 | 7% | 1.50%"                                                                       # 2(i) table
EKYC = "Aadhaar seeding and authentication are mandatory for availing benefits under the scheme."          # 3(i)

# RBI-12-A1 (RBI/DOR/2025-26/189), para 10 (the apostrophe is U+2019, as in the PDF).
GROUP_CAP = ("A bank\u2019s credit and investment exposure to a single and group obligor shall not be higher "
             "than 10 per cent and 15 per cent of its capital funds, respectively.")


def leaf(field, op, value=None, source=""):
    node = {"field": field, "op": op, "source": source}
    if value is not None:
        node["value"] = value
    return node


RBI_11_RULE = {"all": [
    # P1, P7: at most Rs 3 lakh per farmer across all accounts.
    leaf("farmer_total_sanctioned_inr", "lte", 300000, FARMER_CAP),
    # P2: a farmer whose only KCC product is allied activities: at most Rs 2 lakh.
    {"any": [
        {"not": {"all": [leaf("product", "eq", "KCC_ALLIED", ALLIED_CAP),
                         leaf("farmer_product_count", "eq", 1, ALLIED_CAP)]}},
        leaf("farmer_total_sanctioned_inr", "lte", 200000, ALLIED_CAP),
    ]},
    # P3: one farmer, several accounts on one parcel: only the highest sanction.
    # P4: more than one borrower on one parcel: the circular is silent, an officer decides.
    {"any": [
        {"all": [leaf("parcel_borrower_count", "eq", 1, ONE_PARCEL),
                 leaf("parcel_top_sanction", "is_true", source=TOP_SANCTION)]},
        {"all": [{"not": leaf("parcel_borrower_count", "eq", 1, ONE_PARCEL)},
                 {"discretion": "The circular covers one farmer with several accounts on a land parcel; it is "
                                "silent on different farmers on one parcel. An officer decides.",
                  "source": TOP_SANCTION}]},
    ]},
    # P5: lending rate to farmers at most 7% per annum.
    leaf("interest_rate_charged_pa", "lte", 7, LENDING_RATE),
    # P6: Aadhaar e-KYC completed (the registry extension approved in step 1).
    leaf("ekyc_completed", "is_true", source=EKYC),
]}

RBI_12_A1_RULE = {"all": [
    # P8: borrower group exposure at most 15 per cent of capital funds.
    leaf("group_total_sanctioned_inr", "lte", {"mul": [0.15, "capital_funds_inr"]}, GROUP_CAP),
]}

RULES = {"rbi-11": RBI_11_RULE, "rbi-12-a1": RBI_12_A1_RULE}

# ---- officer A's attestations on RBI-11: what the verifier cannot settle from the sentences alone ----
# Evidence is quoted verbatim from sources/text/RBI-11.txt (whitespace collapsed, as quote_in_source).
ILLUSTRATION_III = (
    "Illustration III Overall KCC limit - \u20b94 lakh Limit under Crop loan - \u20b91.75 lakh Sub-limit under "
    "Animal Husbandry and/or Dairy and/or Bee keeping and/or Fisheries\u2013 \u20b92.25 lakh IS and PRI benefit "
    "will be available on overall \u20b93 lakh i.e. - \u20b91.75 lakh -Crop loan + \u20b91.25 lakh - Animal "
    "Husbandry and/or Dairy and/or Bee keeping and/or Fisheries")
LENDING_RATE_TABLE = (
    "The applicable lending rate to farmers and the rate of interest subvention for the financial year "
    "2025-26 will be as follows: Financial Year | Lending rate to farmers | Rate of Interest Subvention to "
    "Lending Institutions 2025-26 | 7% | 1.50%")
FARMER_CAP_LEAF = "rule.all[0]"                        # farmer_total_sanctioned_inr lte 300000
ALLIED_ONLY_LEAF = "rule.all[1].any[0].not.all[1]"     # farmer_product_count eq 1
RATE_LEAF = "rule.all[3]"                              # interest_rate_charged_pa lte 7


def attestation(leaf_path, reason_code, evidence, justification):
    return {"leaf_path": leaf_path, "reason_code": reason_code, "evidence": evidence,
            "justification": justification}


ATTESTATIONS = {"rbi-11": [
    attestation(FARMER_CAP_LEAF, "boundary_unconfirmed", ILLUSTRATION_III,
                "Illustration III gives the benefit on exactly Rs 3 lakh of a Rs 4 lakh limit, so a farmer whose "
                "total sanction is exactly Rs 3 lakh still qualifies. The cap includes Rs 3 lakh itself."),
    attestation(RATE_LEAF, "boundary_unconfirmed", LENDING_RATE_TABLE,
                "The table sets the lending rate to farmers at 7%. A loan charged at exactly 7% is at the scheme "
                "rate and qualifies, so the ceiling includes 7% itself."),
    attestation(RATE_LEAF, "field_unit", LENDING_RATE_TABLE,
                "The 7% sits in the 'Lending rate to farmers' column: the yearly interest rate the bank charges "
                "the farmer. That is the rate this condition checks, in per cent a year."),
    attestation(ALLIED_ONLY_LEAF, "number_grounding", ALLIED_CAP,
                "Farmers involved only in animal husbandry, dairy, fisheries or bee keeping hold allied loans "
                "only, which means exactly one kind of KCC product. The condition checks that the farmer holds "
                "just one."),
    attestation(ALLIED_ONLY_LEAF, "field_unit", ALLIED_CAP,
                "Being involved only in allied activities is a statement about how many kinds of KCC product "
                "the farmer holds, and that is what this condition counts."),
]}


class DemoStop(Exception):
    """A step did not give the result the demo needs; the message says which and why."""


# ---- HTTP (stdlib) ---------------------------------------------------------------------------------

class Client:
    def __init__(self, base: str):
        self.base = base.rstrip("/")

    def call(self, method: str, path: str, body=None, key: str | None = None, params: dict | None = None):
        """(status, parsed JSON or text). The key goes in X-Admin-Key and nowhere else."""
        url = self.base + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(url, data=data, method=method)
        if data is not None:
            request.add_header("Content-Type", "application/json")
        if key:
            request.add_header("X-Admin-Key", key)
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
                status, raw = response.status, response.read()
        except urllib.error.HTTPError as exc:
            status, raw = exc.code, exc.read()
        except urllib.error.URLError as exc:
            raise DemoStop(f"cannot reach {self.base}: {exc.reason}. Is the server running?") from None
        text = raw.decode("utf-8", errors="replace")
        try:
            return status, json.loads(text)
        except ValueError:
            return status, text


def error_text(body) -> str:
    return body.get("error", json.dumps(body)) if isinstance(body, dict) else str(body)[:300]


def expect(status: int, body, wanted: int, step: str):
    if status != wanted:
        raise DemoStop(f"{step}: expected HTTP {wanted}, got {status}: {error_text(body)}")
    return body


# ---- steps -----------------------------------------------------------------------------------------

def register_ekyc(client: Client, key_a: str, key_b: str) -> None:
    print("\n== 1. Registry extension: ekyc_completed ==")
    status, proposals = client.call("GET", "/registry/proposals")
    expect(status, proposals, 200, "list registry proposals")
    done = [p for p in proposals if p.get("name") == EKYC_PROPOSAL["name"] and p.get("status") == "approved"]
    if done:
        print(f"Already approved (proposal {done[0].get('seq')}, by {done[0].get('decided_by')}); skipping.")
        return
    proposal = {key: value for key, value in EKYC_PROPOSAL.items() if key != "proposed_by"}
    created = expect(*client.call("POST", "/registry/proposals", proposal, key=key_a), 201,
                     "officer A proposes ekyc_completed")
    seq = created["seq"]
    print(f"Officer A ({created.get('proposed_by')}) proposed ekyc_completed: proposal {seq}.")
    decided = expect(*client.call("POST", f"/registry/proposals/{seq}/approve", {}, key=key_b), 200,
                     "officer B approves ekyc_completed")
    print(f"Officer B ({decided.get('decided_by')}) approved it. Effective registry now includes ekyc_completed.")


def ensure_scheme(client: Client, compile_key: str, scheme_id: str) -> int:
    """The latest stored version of scheme_id, compiling it first if the database has none."""
    status, body = client.call("GET", f"/schemes/{scheme_id}")
    if status == 200:
        version = body["envelope"]["version"]
        print(f"{scheme_id}: already stored (latest version {version}).")
        return version
    if status != 404:
        raise DemoStop(f"GET /schemes/{scheme_id}: HTTP {status}: {error_text(body)}")
    source_id, name = SCHEMES[scheme_id]
    text = (TEXT_DIR / f"{source_id}.txt").read_text(encoding="utf-8")
    body = expect(*client.call("POST", "/compile", {"name": name, "source_text": text, "scheme_id": scheme_id},
                               key=compile_key), 200, f"compile {scheme_id} (needed before an officer revision)")
    version = body["envelope"]["version"]
    print(f"{scheme_id}: compiled as version {version} (model draft, verifier: {body['verification']['status']}).")
    return version


def check_quotes(scheme_id: str, rule: dict, attestations: list) -> None:
    """Fail fast, before any request, if a quoted sentence or an attestation's evidence is not in the
    source text (the server checks both the same way and would refuse it)."""
    source = " ".join((TEXT_DIR / f"{SCHEMES[scheme_id][0]}.txt").read_text(encoding="utf-8").split())
    for item in attestations:
        if " ".join(item["evidence"].split()) not in source:
            raise DemoStop(f"{scheme_id}: evidence for {item['reason_code']} on {item['leaf_path']} is not verbatim "
                           f"in the source: {item['evidence'][:80]}...")
    stack = [rule]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if "source" in node and " ".join(node["source"].split()) not in source:
                raise DemoStop(f"{scheme_id}: quoted sentence not found in the source: {node['source'][:80]}...")
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)


def author_revisions(client: Client, key_a: str, compile_key: str) -> dict[str, int]:
    print("\n== 2. Officer A authors officer revisions ==")
    authored, quarantined = {}, []
    for scheme_id, rule in RULES.items():
        attestations = ATTESTATIONS.get(scheme_id, [])
        check_quotes(scheme_id, rule, attestations)
        base = ensure_scheme(client, compile_key, scheme_id)
        envelope = {"rule": rule, "reference_date": None, "valid_from": None, "valid_to": None, "conversions": []}
        request = {"envelope": envelope, "based_on_version": base}
        if attestations:
            request["attestations"] = attestations
        body = expect(*client.call("POST", f"/schemes/{scheme_id}/revisions", request, key=key_a), 200,
                      f"officer A authors {scheme_id}")
        version, verification = body["envelope"]["version"], body["verification"]
        author = body["envelope"]["compiled_with"].get("author")
        verifier = verification.get("verifier_status", verification["status"])
        print(f"{scheme_id} version {version} by {author}: verifier status {verifier}, "
              f"revision status {verification['status']}")
        for record in verification.get("attested_reasons", []):
            by = sorted({item["attested_by"] for item in record.get("attestations", [])})
            mark = f"attested by {', '.join(by)}" if record["attested"] else (
                "NOT attested" if record["attestable"] else "not attestable")
            print(f"  [{mark}] {shorten(record['reason'], 120)}")
        if verification["status"] != "live":
            records = verification.get("attested_reasons")
            if records is not None:
                reasons = [f"{'' if r['attestable'] else '(not attestable) '}{r['reason']}"
                           for r in records if not r["attested"]]
            else:
                reasons = list(verification.get("review_reasons") or [])
            reasons += [f"{c['check']} failed: {c.get('detail')}" for c in verification.get("checks", [])
                        if isinstance(c, dict) and not c.get("passed")]
            quarantined.append((scheme_id, version, reasons))
        authored[scheme_id] = version
    if quarantined:
        lines = []
        for scheme_id, version, reasons in quarantined:
            lines.append(f"{scheme_id} version {version} is quarantined by the verifier. Reasons:")
            lines += [f"  - {reason}" for reason in reasons]
        raise DemoStop("\n".join(lines))
    return authored


def approve(client: Client, key_a: str, key_b: str, authored: dict[str, int]) -> None:
    print("\n== 3. Maker-checker approval ==")
    for scheme_id, version in authored.items():
        status, body = client.call("POST", f"/schemes/{scheme_id}/{version}/approve", {}, key=key_a)
        if status != 409:
            raise DemoStop(f"officer A approving own {scheme_id} version {version}: expected 409, got {status}")
        print(f"Officer A approves own {scheme_id} v{version}: HTTP 409 {error_text(body)}")
        body = expect(*client.call("POST", f"/schemes/{scheme_id}/{version}/approve", {}, key=key_b), 200,
                      f"officer B approves {scheme_id} version {version}")
        print(f"Officer B ({body.get('reviewer')}) approves {scheme_id} v{version}: {body.get('decision')}")


def run_batch(client: Client, authored: dict[str, int]) -> dict[str, dict]:
    print("\n== 4. POST /batch: kcc_book.csv with the bank profile ==")
    book = (BOOK_DIR / "kcc_book.csv").read_text(encoding="utf-8")
    profile_file = json.loads((BOOK_DIR / "bank_profile.json").read_text(encoding="utf-8"))
    flagged = {}
    for scheme_id, version in authored.items():
        params = {"scheme_a": scheme_id, "version_a": version, "evaluation_date": profile_file["evaluation_date"]}
        body = expect(*client.call("POST", "/batch", {"book": book, "bank_profile": profile_file["bank_profile"]},
                                   params=params), 200, f"batch against {scheme_id} version {version}")
        print(f"{scheme_id} v{version}: {body['summary']['total']} accounts, verdicts {body['summary']['verdicts']}, "
              f"{len(body['errors'])} row errors")
        for warning in body.get("warnings", []):
            print(f"  warning: {warning}")
        flagged[scheme_id] = {row["account_id"]: row for row in body["rows"]}
    return flagged


# ---- comparison ------------------------------------------------------------------------------------

SEVERITY = {"eligible": 0, "insufficient_data": 1, "not_eligible": 2}


def clause(row: dict) -> str:
    sentences = []
    for item in row.get("decided_by_a") or []:
        sentence = item.get("source") or item.get("reason")
        if sentence and sentence not in sentences:
            sentences.append(sentence)
    if not sentences and row.get("verdict_a") == "insufficient_data":
        # Nothing decided it: a fact is unknown, or a discretion note leaves it to an officer.
        unknown = row.get("missing", []) + [f"bank_profile.{name}" for name in row.get("bank_profile_missing", [])]
        return f"unknown: {', '.join(unknown)}" if unknown else "discretion: an officer decides"
    return " | ".join(sentences)


def combined(account: str, flagged: dict[str, dict]) -> tuple[str, str]:
    """(verdict, clause) over every scheme: the worst verdict, and the clauses of the schemes giving it.
    An account no scheme flagged is eligible under all of them."""
    hits = [(scheme_id, rows[account]) for scheme_id, rows in flagged.items() if account in rows]
    if not hits:
        return "eligible", ""
    verdict = max((row["verdict_a"] for _, row in hits), key=SEVERITY.__getitem__)
    clauses = [f"{scheme_id}: {clause(row)}" for scheme_id, row in hits if row["verdict_a"] == verdict]
    return verdict, " || ".join(clauses)


def shorten(text: str, width: int) -> str:
    return text if len(text) <= width else text[:width - 3] + "..."


def compare(flagged: dict[str, dict]) -> tuple[int, int, int]:
    """Print the table; return (planted rows correct, planted rows, false flags on clean rows)."""
    print("\n== 5. Compared with expected_flags.csv ==")
    expected = list(csv.DictReader(io.StringIO((BOOK_DIR / "expected_flags.csv").read_text(encoding="utf-8"))))
    header = f"{'case':<5} {'account':<11} {'expected':<18} {'got':<18} {'':<2} clause"
    print(header)
    print("-" * len(header))
    correct = 0
    for row in expected:
        verdict, why = combined(row["account_id"], flagged)
        ok = verdict == row["expected_verdict"]
        correct += ok
        print(f"{row['case_id']:<5} {row['account_id']:<11} {row['expected_verdict']:<18} {verdict:<18} "
              f"{'ok' if ok else 'XX':<2} {shorten(why, 110)}")
    planted = {row["account_id"] for row in expected}
    false_flags = sorted({account for rows in flagged.values() for account in rows} - planted)
    for account in false_flags:
        verdict, why = combined(account, flagged)
        print(f"{'-':<5} {account:<11} {'eligible':<18} {verdict:<18} {'XX':<2} {shorten(why, 110)}")
    return correct, len(expected), len(false_flags)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--base-url", "--base", dest="base", default=DEFAULT_BASE,
                        help=f"server URL used for every request (default {DEFAULT_BASE})")
    parser.add_argument("--leave-for-signoff", action="store_true",
                        help="stop after officer A writes the revisions, so a second officer signs them "
                             "in the console's Sign-off step (steps 3 to 5 are skipped)")
    args = parser.parse_args(argv)
    if sys.stdout.encoding and sys.stdout.encoding.lower() not in ("utf-8", "utf8"):
        sys.stdout.reconfigure(errors="replace")
    print(f"Base URL: {args.base.rstrip('/')}")

    key_a, key_b = os.environ.get("DEMO_OFFICER_A_KEY"), os.environ.get("DEMO_OFFICER_B_KEY")
    missing = [name for name, value in (("DEMO_OFFICER_A_KEY", key_a), ("DEMO_OFFICER_B_KEY", key_b)) if not value]
    if missing:
        print(f"Set {' and '.join(missing)} in the environment (see README, 'Run the demo locally').")
        return 2
    if key_a == key_b:
        print("DEMO_OFFICER_A_KEY and DEMO_OFFICER_B_KEY must be two different officers' keys.")
        return 2
    compile_key = os.environ.get("DISHARI_ADMIN_KEY") or key_a

    client = Client(args.base)
    try:
        expect(*client.call("GET", "/health"), 200, "health check")
        register_ekyc(client, key_a, key_b)
        authored = author_revisions(client, key_a, compile_key)
        if args.leave_for_signoff:
            waiting = ", ".join(f"{scheme} v{version}" for scheme, version in authored.items())
            print(f"\nLeft for sign-off in the console: {waiting}. Approve each with officer B's key.")
            return 0
        approve(client, key_a, key_b, authored)
        flagged = run_batch(client, authored)
    except DemoStop as stop:
        print(f"\nSTOPPED: {stop}")
        return 1
    correct, planted, false_flags = compare(flagged)
    print(f"\n{correct} of {planted} planted rows correct, {false_flags} false flags on clean rows")
    return 0 if correct == planted and false_flags == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
