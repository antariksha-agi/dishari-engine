"""The synthetic KCC loan book: deterministic, in the /batch format, and planted exactly where
expected_flags.csv says, with nothing else in the book breaking a limit.

ekyc_completed is not in contracts/registry.json: it is registered the way it will be live, as a
registry-extension proposal an officer approves, and the book is read with that effective registry.
"""

import csv
import importlib.util
import io
import json
from pathlib import Path
from urllib.parse import quote

import pytest

from dishari import db, registry
from dishari.batch import BookError, parse_book
from dishari.prepass import book_prepass
from dishari.provenance import apply_provenance

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("make_loan_book", ROOT / "scripts" / "make_loan_book.py")
make_loan_book = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(make_loan_book)

CAP = make_loan_book.PER_FARMER_CAP_INR
ALLIED_CAP = make_loan_book.ALLIED_ONLY_CAP_INR
RATE = make_loan_book.MISS_RATE_PA
GROUP_CAP = make_loan_book.GROUP_CAP_INR
EVALUATION_DATE = make_loan_book.BANK_PROFILE["evaluation_date"]


@pytest.fixture(scope="module")
def files():
    return make_loan_book.build()


EKYC = make_loan_book.EKYC_FIELD
PROPOSER, CHECKER = "Officer P. Rao (synthetic)", "Officer K. Iyer (synthetic)"
P6_CLAUSE = ('RBI-11 3(i) "Aadhaar seeding and authentication are mandatory for availing benefits '
             'under the scheme."')


@pytest.fixture(scope="module")
def reg(tmp_path_factory):
    """registry.json plus ekyc_completed, proposed by one officer and approved by another (maker-checker)."""
    path = (tmp_path_factory.mktemp("loan_book") / "registry.sqlite3").as_posix()
    database = db.Database(f"sqlite:///{quote(path, safe='/:')}", facts_salt="fictional-loan-book-salt")
    database.init_db()
    proposed = database.propose_extension({**make_loan_book.EKYC_PROPOSAL, "proposed_by": PROPOSER})
    with pytest.raises(db.SelfApprovalError):
        database.decide_extension(proposed["seq"], reviewer=PROPOSER, decision="approved")
    decided = database.decide_extension(proposed["seq"], reviewer=CHECKER, decision="approved")
    assert (decided["proposed_by"], decided["decided_by"]) == (PROPOSER, CHECKER)
    return database.effective_registry()


def test_ekyc_is_not_a_base_field_and_the_book_needs_the_extension(files, reg):
    base = registry.load_base()
    assert EKYC not in base["fields"]
    assert reg["fields"][EKYC]["extension_seq"] == 1
    assert reg["version"] == f"{base['version']}.1"
    with pytest.raises(BookError, match=EKYC):
        parse_book(files["kcc_book.csv"], base)


@pytest.fixture(scope="module")
def rows(files, reg):
    """Every account after the book pre-pass and the provenance check, keyed by account id."""
    computed = book_prepass(parse_book(files["kcc_book.csv"], reg), reg)
    trusted = {}
    for row in computed:
        facts, notes = apply_provenance(row["facts"], row.get("provenance"), reg, EVALUATION_DATE)
        trusted[row["id"]] = {"facts": facts, "notes": notes}
    return trusted


@pytest.fixture(scope="module")
def flags(files):
    return list(csv.DictReader(io.StringIO(files["expected_flags.csv"])))


def test_same_seed_gives_identical_files_and_another_seed_does_not():
    assert make_loan_book.build(2026) == make_loan_book.build(2026)
    assert make_loan_book.build(7)["kcc_book.csv"] != make_loan_book.build(2026)["kcc_book.csv"]


def test_committed_files_match_the_generator(files):
    for name, text in files.items():
        assert (ROOT / "data" / "loan_book" / name).read_text(encoding="utf-8") == text, name


def test_book_is_about_a_thousand_accounts_in_batch_format(files, reg):
    header = files["kcc_book.csv"].splitlines()[0].split(",")
    assert header[0] == "account_id"
    parsed = parse_book(files["kcc_book.csv"], reg)
    assert 950 <= len(parsed) <= 1050
    assert [row["id"] for row in parsed] == sorted(row["id"] for row in parsed)


def test_every_column_is_a_registered_field_and_no_total_is_supplied(files, reg):
    header = files["kcc_book.csv"].splitlines()[0].split(",")
    computed = registry.computed_fields(reg["fields"])
    for name in header[1:]:
        base = name.removesuffix("__source").removesuffix("__as_of")
        assert base in reg["fields"], name
        assert base not in computed, name


def test_numbers_are_plain_and_person_keys_are_tokens(files):
    book = list(csv.DictReader(io.StringIO(files["kcc_book.csv"])))
    for row in book:
        assert row["sanctioned_limit_inr"].isdigit()
        assert row["person_key"].startswith("pk_") and len(row["person_key"]) == 19
        int(row["person_key"][3:], 16)


def test_every_planted_account_exists_and_has_a_known_verdict(flags, rows):
    assert {flag["case_id"] for flag in flags} == {f"P{n}" for n in range(1, 9)}
    for flag in flags:
        assert flag["account_id"] in rows
        assert flag["expected_verdict"] in ("eligible", "not_eligible", "insufficient_data")


def _facts(rows, account_id):
    return rows[account_id]["facts"]


def test_p1_farmer_over_cap_across_two_branches(files, flags, rows):
    ids = [f["account_id"] for f in flags if f["case_id"] == "P1"]
    assert len(ids) == 3
    assert {_facts(rows, i)["farmer_total_sanctioned_inr"] for i in ids} == {420_000}
    assert len({_facts(rows, i)["branch_id"] for i in ids}) == 2


def test_p2_allied_only_farmer_over_sub_limit(flags, rows):
    (account,) = [f["account_id"] for f in flags if f["case_id"] == "P2"]
    facts = _facts(rows, account)
    assert facts["product"] == "KCC_ALLIED" and facts["farmer_product_count"] == 1
    assert ALLIED_CAP < facts["farmer_total_sanctioned_inr"] <= CAP


def test_p3_only_the_higher_sanction_on_a_parcel_is_top(flags, rows):
    top = {f["account_id"]: _facts(rows, f["account_id"])["parcel_top_sanction"]
           for f in flags if f["case_id"] == "P3"}
    expected = {f["account_id"]: f["expected_verdict"] == "eligible" for f in flags if f["case_id"] == "P3"}
    assert top == expected
    assert {_facts(rows, a)["parcel_borrower_count"] for a in top} == {1}


def test_p4_parcel_under_two_people_has_no_top_and_two_borrowers(flags, rows):
    p4 = [f for f in flags if f["case_id"] == "P4"]
    assert {f["expected_verdict"] for f in p4} == {"insufficient_data"}
    assert len({_facts(rows, f["account_id"])["person_key"] for f in p4}) == 2
    for account in (f["account_id"] for f in p4):
        facts = _facts(rows, account)
        assert facts["parcel_borrower_count"] == 2
        assert "parcel_top_sanction" not in facts  # a tie: unknown, an officer decides


def test_p5_rate_above_miss_rate(flags, rows):
    (account,) = [f["account_id"] for f in flags if f["case_id"] == "P5"]
    assert _facts(rows, account)["interest_rate_charged_pa"] > RATE


def test_p6_ekyc_not_completed_is_the_only_false_in_the_book(flags, rows):
    (flag,) = [f for f in flags if f["case_id"] == "P6"]
    assert flag["expected_verdict"] == "not_eligible" and flag["expected_clause"] == P6_CLAUSE
    not_done = [account for account, row in rows.items() if row["facts"][EKYC] is not True]
    assert not_done == [flag["account_id"]]
    assert _facts(rows, flag["account_id"])[EKYC] is False


def test_p7_boundary_totals(flags, rows):
    totals = {f["account_id"]: (_facts(rows, f["account_id"])["farmer_total_sanctioned_inr"], f["expected_verdict"])
              for f in flags if f["case_id"] == "P7"}
    assert sorted(set(totals.values())) == [(CAP, "eligible"), (CAP + 1, "not_eligible")]


def test_p8_group_over_exposure_limit_with_every_farmer_under_cap(flags, rows):
    ids = [f["account_id"] for f in flags if f["case_id"] == "P8"]
    assert {_facts(rows, i)["group_total_sanctioned_inr"] for i in ids} == {1_680_000}
    assert all(_facts(rows, i)["farmer_total_sanctioned_inr"] <= CAP for i in ids)
    assert 1_680_000 > GROUP_CAP


def test_no_account_outside_the_planted_cases_breaks_a_limit(flags, rows):
    planted = {f["account_id"] for f in flags}
    for account, row in rows.items():
        if account in planted:
            continue
        facts = row["facts"]
        assert facts["farmer_total_sanctioned_inr"] < CAP, account
        if facts["farmer_product_count"] == 1 and facts["product"] == "KCC_ALLIED":
            assert facts["farmer_total_sanctioned_inr"] <= ALLIED_CAP, account
        assert facts["parcel_top_sanction"] is True and facts["parcel_borrower_count"] == 1, account
        assert facts["interest_rate_charged_pa"] <= RATE, account
        assert facts["group_total_sanctioned_inr"] <= GROUP_CAP, account
        assert facts["income_tax_payer_ever"] is False and row["notes"] == [], account
        assert facts[EKYC] is True, account
        assert facts["drawing_power_inr"] <= facts["sanctioned_limit_inr"], account
        assert facts["outstanding_inr"] <= facts["drawing_power_inr"], account


def test_bank_profile(files):
    profile = json.loads(files["bank_profile.json"])
    assert profile["capital_funds_inr"] * profile["group_exposure_limit_percent"] // 100 == GROUP_CAP
    assert profile["evaluation_date"] == EVALUATION_DATE == "2026-03-31"
    assert profile["bank"] == "Synthetic Small Finance Bank (fictional)"
    inline = profile["bank_profile"]
    assert inline["facts"] == {"capital_funds_inr": profile["capital_funds_inr"]}
    assert inline["as_of"] == profile["capital_funds_as_of"]


def test_sanction_dates_fall_in_fy_2025_26(files):
    dates = {row["sanction_date"] for row in csv.DictReader(io.StringIO(files["kcc_book.csv"]))}
    assert "2025-04-01" <= min(dates) and max(dates) <= "2026-03-31" == EVALUATION_DATE


def test_expected_clauses(flags):
    per_farmer = "subvention claim capped at Rs 300000 per farmer across accounts (RBI-11 3(ii))"
    expected = {
        "P1": per_farmer, "P2": "RBI-11 2(iii)", "P3": "RBI-11 3(ii)",
        "P4": "RBI-11 3(ii) covers one farmer with several accounts; circular is silent on different "
              "farmers on one parcel — officer decides",
        "P5": "RBI-11 2(i) table", "P6": P6_CLAUSE, "P7": per_farmer,
        "P8": "RBI-12 para 10: group exposure at most 15% of capital funds (Rs 1500000 at capital Rs 10000000)",
    }
    assert {(f["case_id"], f["expected_clause"]) for f in flags
            if f["expected_verdict"] != "eligible"} == set(expected.items())
    passing = {f["account_id"]: f["expected_clause"] for f in flags if f["expected_verdict"] == "eligible"}
    assert passing == {"KCC-402288": "", "KCC-803001": ""}


def _clean_shape(facts):
    """The facts a clean account must have, whatever its amounts."""
    return (facts["farmer_total_sanctioned_inr"] < CAP
            and not (facts["farmer_product_count"] == 1 and facts["product"] == "KCC_ALLIED"
                     and facts["farmer_total_sanctioned_inr"] > ALLIED_CAP)
            and facts.get("parcel_top_sanction") is True and facts["parcel_borrower_count"] == 1
            and facts["interest_rate_charged_pa"] <= RATE
            and facts["group_total_sanctioned_inr"] <= GROUP_CAP
            and facts.get("income_tax_payer_ever") is False and facts[EKYC] is True)


def test_only_planted_rows_differ_from_clean(flags, rows):
    """No unplanted account leaves the clean shape; every planted case does."""
    planted = {f["account_id"] for f in flags}
    breaking = {account for account, row in rows.items() if not _clean_shape(row["facts"])}
    assert breaking <= planted
    assert {f["case_id"] for f in flags if f["account_id"] in breaking} == {f"P{n}" for n in range(1, 9)}
    # The one planted account that looks clean on its own is P3's higher sanction: what makes it
    # planted is the second account on its parcel, which is in breaking.
    (p3_top,) = [f["account_id"] for f in flags if f["case_id"] == "P3" and f["expected_verdict"] == "eligible"]
    assert planted - breaking == {p3_top}
