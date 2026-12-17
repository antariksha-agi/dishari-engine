import hashlib
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

import pytest

from dishari import db
from dishari.evaluate import evaluate


DATE = "2026-11-29"
COMPILED = "2026-11-28T08:30:00+05:30"
CREATED = "2026-11-29T08:30:00+05:30"
TEST_SALT = "one-time-fictional-test-salt"
SOURCE = "Synthetic engineering text.\nNo government provenance.  "
SOURCE_HASH = "sha256:" + hashlib.sha256(SOURCE.encode()).hexdigest()
SCHEME = "synthetic-engineering-only"
INCOME = "annual_family_income"
CHECK_NAMES = ("schema", "number_grounding", "direction", "coverage", "structural_sanity")
INCOME_RULE = {"field": INCOME, "op": "lte", "value": 250000, "source": "Synthetic income limit."}
FACTS = {INCOME: 219731}


def url(path):
    return f"sqlite:///{quote(path.as_posix(), safe='/:')}"


def scheme_record(scheme_id=SCHEME, version=1, *, status="live", rule=None):
    return {
        "scheme_id": scheme_id, "name": "Fictional engineering scheme", "version": version,
        "source_text": SOURCE, "source_hash": SOURCE_HASH,
        "envelope": {
            "scheme_id": scheme_id, "version": version, "source_hash": SOURCE_HASH,
            "fact_schema_version": "3", "compiled_with": {"model": "synthetic", "prompt_version": "p3"},
            "reference_date": None, "valid_from": None, "valid_to": None, "conversions": [],
            "rule": deepcopy(INCOME_RULE if rule is None else rule),
        },
        "verification": {
            "status": status, "checks": [
                {"check": name, "passed": status == "live" or name != "direction", "detail": ""}
                for name in CHECK_NAMES
            ],
            "review_reasons": [] if status == "live" else ["direction"],
        },
        "status": status, "channel": "synthetic", "compiled_at": COMPILED,
    }


def store(database, record):
    # This attestation is synthetic and used only with temporary test databases.
    return database.save_scheme(**record, source_use="compile_now")


def approve(database, scheme_id=SCHEME, version=1):
    return database.decide(scheme_id, version, reviewer="Synthetic Officer", decision="approved")


@pytest.fixture
def database(tmp_path):
    database = db.Database(url(tmp_path / "dishari.sqlite3"), facts_salt=TEST_SALT)
    database.init_db()
    return database


@pytest.fixture
def live(database):
    stored = store(database, scheme_record())
    approve(database)
    return stored


def test_explicit_initialization_and_schema_constraints(tmp_path, monkeypatch):
    path = tmp_path / "test # private % folder"
    path.mkdir()
    file = path / "dishari.sqlite3"
    monkeypatch.setenv("DATABASE_URL", url(file))
    instance = db.Database()
    assert not file.exists()
    with pytest.raises(db.DatabaseOperationError):
        instance.list_schemes()
    assert not file.exists()
    instance.init_db()
    assert file.is_file()
    with instance._connection() as connection:
        schema = connection.execute("SELECT type, name FROM sqlite_master").fetchall()
        assert {tuple(row) for row in schema} >= {
            ("table", "schemes"), ("table", "evaluations"),
            ("index", "evaluations_scheme_version_idx"),
        }
        assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert {row["name"] for row in connection.execute("PRAGMA table_info(evaluations)")} == {
            "id", "scheme_id", "version", "evaluation_date", "facts_hash",
            "verdict", "decided_by", "missing", "created_at", "bank_as_of",
        }
        assert {(row["from"], row["to"]) for row in connection.execute("PRAGMA foreign_key_list(evaluations)")} == {
            ("scheme_id", "scheme_id"), ("version", "version"),
        }
    with pytest.raises(sqlite3.ProgrammingError):
        connection.execute("SELECT 1")


def test_idempotent_initialization_preserves_schemes_and_evaluations(database, live):
    result = evaluate(FACTS, live["envelope"], DATE)
    evaluation_id = database.save_evaluation(SCHEME, 1, DATE, FACTS, result)
    database.init_db()
    assert database.get_scheme(SCHEME) == live
    assert database.get_evaluation(evaluation_id)["verdict"] == "eligible"


@pytest.mark.parametrize(
    "bad_url",
    ["", "dishari.db", "sqlite:///relative.db", "sqlite:///:memory:", "postgresql://example/db",
     "sqlite:///C:/temp/file.db?mode=rw", "sqlite:///C:/temp/file.db#fragment", "sqlite:///C:\\file.db"],
)
def test_invalid_database_urls_are_controlled(bad_url, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(db.DatabaseConfigurationError, match="absolute SQLite file"):
        db.Database(bad_url)


def test_missing_database_url_and_explicit_database_precedence(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(db.DatabaseConfigurationError):
        db.Database()
    monkeypatch.setenv("DATABASE_URL", "postgresql://should-not-be-used")
    explicit = db.Database(url(tmp_path / "explicit.db"))
    explicit.init_db()
    assert explicit.list_schemes() == []


def test_file_open_failure_hides_internal_path(tmp_path):
    file = tmp_path / "private-missing-directory" / "test.db"
    with pytest.raises(db.DatabaseInitializationError) as error:
        db.Database(url(file)).init_db()
    assert str(error.value) == "SQLite initialization failed."
    assert not file.exists()


def test_incompatible_schema_is_preserved(tmp_path):
    file = tmp_path / "legacy.sqlite"
    with closing(sqlite3.connect(file)) as connection, connection:
        connection.execute("CREATE TABLE evaluations (legacy TEXT)")
        connection.execute("INSERT INTO evaluations VALUES (?)", ("synthetic legacy data",))
    with pytest.raises(db.DatabaseInitializationError, match="incompatible"):
        db.Database(url(file)).init_db()
    with closing(sqlite3.connect(file)) as connection:
        assert connection.execute("SELECT legacy FROM evaluations").fetchall() == [("synthetic legacy data",)]
        assert connection.execute("SELECT name FROM sqlite_master WHERE name='schemes'").fetchone() is None


def test_scheme_versions_round_trip_and_listing_order(database):
    first, second = scheme_record(), scheme_record(version=2, status="quarantined")
    independent = scheme_record("another-synthetic")
    assert store(database, first) == first
    assert store(database, second) == second
    assert store(database, independent) == independent
    assert database.get_scheme(SCHEME, 1) == first
    assert database.get_scheme(SCHEME, 2) == second
    assert database.get_scheme(SCHEME) == second
    assert database.get_latest_version(SCHEME) == 2
    assert database.list_schemes() == [independent, second, first]
    assert database.get_scheme("missing-scheme") is None
    assert database.get_latest_version("missing-scheme") is None
    assert database.get_scheme(SCHEME, 3) is None
    obtained = database.get_scheme(SCHEME, 1)
    obtained["envelope"]["rule"]["value"] = 1
    obtained["verification"]["checks"].clear()
    assert database.get_scheme(SCHEME, 1) == first
    with pytest.raises(db.DuplicateSchemeVersionError, match="already exists"):
        store(database, {**first, "name": "Overwrite attempt"})
    assert database.get_scheme(SCHEME, 1) == first


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("scheme_id", ""), ("name", " "), ("source_text", None), ("source_hash", "invalid"),
        ("version", 0), ("version", True), ("version", 2**63), ("channel", ""),
        ("compiled_at", DATE), ("compiled_at", f"{DATE}T08:00:00"),
        ("status", "draft"), ("verification", []), ("envelope", []),
    ],
)
def test_invalid_scheme_metadata(database, key, value):
    with pytest.raises(db.InvalidSchemeRecordError):
        store(database, {**scheme_record(), key: value})
    assert database.list_schemes() == []


@pytest.mark.parametrize(
    ("key", "value"),
    [("scheme_id", "other"), ("version", 2), ("version", True),
     ("source_hash", "sha256:other"), ("fact_schema_version", "1")],
)
def test_record_must_match_envelope_identity(database, key, value):
    record = scheme_record()
    record["envelope"][key] = value
    with pytest.raises(db.InvalidSchemeRecordError, match="does not match"):
        store(database, record)


@pytest.mark.parametrize("source_use", [None, "hold", "expired", "draft"])
def test_live_requires_explicit_eligible_source(database, source_use):
    with pytest.raises(db.InvalidSchemeRecordError, match="eligible source"):
        database.save_scheme(**scheme_record(), source_use=source_use)
    assert database.list_schemes() == []


@pytest.mark.parametrize("change", ["failed_check", "wrong_type", "missing_check", "review", "duplicate", "status", "unverified"])
def test_live_requires_agreed_passes_and_consistent_status(database, change):
    record = scheme_record()
    result = record["verification"]
    if change == "failed_check":
        result["checks"][0]["passed"] = False
    elif change == "wrong_type":
        result["checks"][0]["passed"] = 1
    elif change == "missing_check":
        result["checks"].pop()
    elif change == "review":
        result["review_reasons"] = ["direction"]
    elif change == "duplicate":
        result["checks"][-1] = result["checks"][0]
    elif change == "status":
        result["status"] = "quarantined"
    else:
        result.clear()
        result["status"] = "live"
    with pytest.raises(db.InvalidSchemeRecordError):
        store(database, record)
    assert database.list_schemes() == []


def test_human_review_is_quarantinable_but_never_live(database):
    review = {"needs_human_review": "Synthetic ambiguous clause", "source": "Synthetic source"}
    rule = {"any": [INCOME_RULE, {"not": {"all": [INCOME_RULE, review]}}]}
    with pytest.raises(db.InvalidSchemeRecordError, match="human-review"):
        store(database, scheme_record(rule=rule))
    record = scheme_record(status="quarantined", rule=rule)
    assert database.save_scheme(**record) == record
    with pytest.raises(db.DuplicateSchemeVersionError):
        store(database, scheme_record())
    assert database.get_scheme(SCHEME)["status"] == "quarantined"


def test_quarantined_envelope_round_trips_schema_failures(database):
    record = scheme_record(status="quarantined")
    record["envelope"]["rule"] = {"unrecognized": []}
    record["verification"]["checks"][0]["passed"] = False
    record["verification"]["review_reasons"].append("schema")
    assert database.save_scheme(**record) == record
    assert database.get_scheme(SCHEME) == record


@pytest.mark.parametrize(
    ("target", "value"), [("verification", object()), ("envelope", float("inf"))],
)
def test_scheme_json_rejects_nonserializable_or_nonfinite_values(database, target, value):
    record = scheme_record()
    record[target]["extra"] = value
    with pytest.raises(db.InvalidSchemeRecordError):
        store(database, record)


def test_live_executable_rule_validation(database):
    rule = {**INCOME_RULE, "value": True}
    with pytest.raises(db.InvalidSchemeRecordError, match="invalid evaluation rule"):
        store(database, scheme_record(rule=rule))
    record = scheme_record()
    record["source_hash"] = record["envelope"]["source_hash"] = "sha256:<synthetic placeholder>"
    with pytest.raises(db.InvalidSchemeRecordError, match="passing verifier checks"):
        store(database, record)


def test_hash_known_vectors_order_salt_and_numeric_representation():
    facts = {"b": "\u00e9", "a": 1}
    original = deepcopy(facts)
    expected = "69848311baabf7977b64294373b1bb22890151e63386c3008d1ef27f8ce821b2"
    assert db.hash_facts(facts, "abc") == db.hash_facts({"a": 1, "b": "\u00e9"}, "abc") == expected
    assert db.hash_facts(facts, "different") != expected
    assert db.hash_facts({**facts, "a": 2}, "abc") != expected
    assert db.hash_facts({**facts, "a": 1.0}, "abc") != expected
    assert db.hash_facts({"b": "\u00e9", "a": [True, None, {"z": 1.0}]}, "abc") == (
        "3828981078fad4d6338e70fcd18f5c1014dc79c32b670f9e8e902fda5a2468ad"
    )
    assert db.hash_facts({"nested": {"b": 2, "a": 1}}, "abc") == db.hash_facts(
        {"nested": {"a": 1, "b": 2}}, "abc",
    )
    assert facts == original


@pytest.mark.parametrize("salt", [None, "", " ", False])
def test_missing_or_invalid_fact_salt(salt, monkeypatch, tmp_path):
    monkeypatch.delenv("FACTS_SALT", raising=False)
    with pytest.raises(db.DatabaseConfigurationError, match="nonempty secret"):
        db.hash_facts({}, salt)
    database = db.Database(url(tmp_path / "test.sqlite"), facts_salt=salt)
    database.init_db()
    live = store(database, scheme_record())
    with pytest.raises(db.DatabaseConfigurationError, match="nonempty secret"):
        database.save_evaluation(SCHEME, 1, DATE, FACTS, evaluate(FACTS, live["envelope"], DATE))
    assert database.list_evaluations() == []


def test_environment_salt_is_used_without_trimming(monkeypatch):
    monkeypatch.setenv("FACTS_SALT", " runtime synthetic salt ")
    assert db.hash_facts({}) == db.hash_facts({}, " runtime synthetic salt ")
    assert db.hash_facts({}) != db.hash_facts({}, "runtime synthetic salt")


@pytest.mark.parametrize(
    "bad_facts", [[], {1: "x"}, {"nested": {1: True}}, {"item": object()}, {"n": float("nan")},
                  {"n": float("inf")}, {"n": -float("inf")}, {"sequence": (1, 2)}, {"str": "\ud800"}],
)
def test_hash_rejects_invalid_json_facts(bad_facts):
    with pytest.raises(db.InvalidEvaluationRecordError, match="JSON"):
        db.hash_facts(bad_facts, TEST_SALT)


@pytest.mark.parametrize(
    ("facts", "verdict", "missing"),
    [(FACTS, "eligible", []), ({INCOME: 262371}, "not_eligible", []), ({}, "insufficient_data", [INCOME])],
)
def test_evaluation_round_trip_for_each_verdict(database, live, facts, verdict, missing):
    result = evaluate(facts, live["envelope"], DATE)
    number = database.save_evaluation(SCHEME, 1, DATE, facts, result, created_at=CREATED)
    record = database.get_evaluation(number)
    assert record == {
        "id": number, "scheme_id": SCHEME, "version": 1, "evaluation_date": DATE,
        "facts_hash": db.hash_facts(facts, TEST_SALT), "verdict": verdict,
        "decided_by": [] if missing else [INCOME_RULE], "missing": missing, "created_at": CREATED,
        "bank_as_of": None,
    }
    assert database.list_evaluations(SCHEME, 1) == [record]
    assert database.get_evaluation(number + 1) is None
    record["missing"].append("not stored")
    assert database.get_evaluation(number)["missing"] == missing


def test_evaluations_stay_with_exact_revision_when_latest_is_quarantined(database, live):
    result = evaluate(FACTS, live["envelope"], DATE)
    first = database.save_evaluation(SCHEME, 1, DATE, FACTS, result)
    store(database, scheme_record(version=2, status="quarantined"))
    with pytest.raises(db.InvalidEvaluationRecordError, match="only be stored for live"):
        database.save_evaluation(SCHEME, 2, DATE, FACTS, result)
    for scheme_id, version in [(SCHEME, 3), ("unknown", 1)]:
        with pytest.raises(db.SchemeNotFoundError):
            database.save_evaluation(scheme_id, version, DATE, FACTS, result)
    assert database.get_evaluation(first)["version"] == 1
    assert datetime.fromisoformat(database.get_evaluation(first)["created_at"]).utcoffset() is not None
    assert database.get_scheme(SCHEME)["version"] == 2
    assert database.list_evaluations(SCHEME, 2) == []
    newest = store(database, scheme_record(version=3))
    newest_result = evaluate(FACTS, newest["envelope"], DATE)
    with pytest.raises(db.SchemeNotApprovedError) as refused:
        database.save_evaluation(SCHEME, 3, DATE, FACTS, newest_result)
    assert refused.value.review_state == "awaiting_approval"
    approve(database, version=3)
    second = database.save_evaluation(SCHEME, 3, DATE, FACTS, newest_result)
    assert [row["id"] for row in database.list_evaluations(SCHEME)] == [first, second]
    assert [row["id"] for row in database.list_evaluations()] == [first, second]


@pytest.mark.parametrize("day", ["2026-02-30", "2026-2-01", f"{DATE}T00:00:00Z", None])
def test_invalid_evaluation_date(database, live, day):
    with pytest.raises(db.InvalidEvaluationRecordError):
        database.save_evaluation(SCHEME, 1, day, FACTS, evaluate(FACTS, live["envelope"], DATE))
    assert database.list_evaluations() == []


@pytest.mark.parametrize(
    "mutations",
    [{"verdict": "invented"}, {"verdict": []}, {"info": {"nested": "private marker"}},
     {"decided_by": []}, {"missing": [INCOME]}, {"unexpected": "private marker"}],
)
def test_invalid_evaluation_result_shapes_do_not_write(database, live, mutations):
    result = {**evaluate(FACTS, live["envelope"], DATE), **mutations}
    with pytest.raises(db.InvalidEvaluationRecordError) as error:
        database.save_evaluation(SCHEME, 1, DATE, FACTS, result)
    assert "private marker" not in str(error.value)
    assert database.list_evaluations() == []


@pytest.mark.parametrize("missing", [["private marker"], ["age"], [INCOME, INCOME], [{"nested": "private marker"}]])
def test_missing_fields_must_be_registered_unique_applicant_fields(database, live, missing):
    result = {**evaluate({}, live["envelope"], DATE), "missing": missing}
    with pytest.raises(db.InvalidEvaluationRecordError, match="invalid missing field names"):
        database.save_evaluation(SCHEME, 1, DATE, {}, result)


def test_missing_field_cannot_be_present_and_timestamp_must_have_timezone(database, live):
    result = evaluate({}, live["envelope"], DATE)
    with pytest.raises(db.InvalidEvaluationRecordError, match="missing field"):
        database.save_evaluation(SCHEME, 1, DATE, FACTS, result)
    with pytest.raises(db.InvalidEvaluationRecordError, match="timestamp"):
        database.save_evaluation(SCHEME, 1, DATE, {}, result, created_at=f"{DATE}T12:00:00")


def test_only_checked_missing_names_reach_sql(database, live, monkeypatch):
    result = evaluate({}, live["envelope"], DATE)
    sanitize = db._sanitize_evidence

    def mutate_caller_result(*args):
        result["missing"].append("private marker")
        return sanitize(*args)

    monkeypatch.setattr(db, "_sanitize_evidence", mutate_caller_result)
    identifier = database.save_evaluation(SCHEME, 1, DATE, {}, result)
    assert database.get_evaluation(identifier)["missing"] == [INCOME]


@pytest.mark.parametrize(
    "change",
    [{"operand": {"fact": "private marker"}}, {"value": {"fact": "private marker"}},
     {"fact": {"hidden": "private marker"}}, {"source": "private marker"}, {"field": "private marker"},
     {"value": 219731}, {"op": "unknown"}, {"source": " ..."}],
)
def test_evidence_rejects_untrusted_values_and_nested_properties(database, live, change, caplog):
    result = evaluate(FACTS, live["envelope"], DATE)
    result["decided_by"][0].update(change)
    with pytest.raises(db.InvalidEvaluationRecordError, match="does not match") as error:
        database.save_evaluation(SCHEME, 1, DATE, FACTS, result)
    assert "private marker" not in str(error.value) + caplog.text
    assert database.list_evaluations() == []


def test_closed_scheme_evidence_is_rebuilt_from_trusted_window(database):
    record = scheme_record()
    record["envelope"]["valid_to"] = "2026-11-28"
    store(database, record)
    approve(database)
    result = evaluate({}, record["envelope"], DATE)
    identifier = database.save_evaluation(SCHEME, 1, DATE, {}, result)
    assert database.get_evaluation(identifier)["decided_by"] == result["decided_by"]
    result["decided_by"][0]["valid_from"] = "private marker"
    with pytest.raises(db.InvalidEvaluationRecordError, match="does not match"):
        database.save_evaluation(SCHEME, 1, DATE, {}, result)
    assert len(database.list_evaluations()) == 1


def test_scholarship_evidence_keeps_the_full_stored_source(database):
    path = Path(__file__).resolve().parents[1] / "contracts" / "examples"
    example = json.loads((path / "wb-post-matric-sc.envelope.json").read_text(encoding="utf-8"))
    facts = json.loads((path / "wb-post-matric-sc.facts.json").read_text(encoding="utf-8"))
    record = scheme_record(example["scheme_id"])
    record["envelope"] = {**example, "source_hash": SOURCE_HASH}
    store(database, record)
    approve(database, example["scheme_id"])
    result = evaluate(facts, record["envelope"], DATE)
    full_leaf = example["rule"]["all"][2]["any"][1]
    assert result["decided_by"][0]["source"] == full_leaf["source"]
    identifier = database.save_evaluation(example["scheme_id"], 1, DATE, facts, result)
    assert database.get_evaluation(identifier)["decided_by"] == [full_leaf]


def test_privacy_round_trip_and_on_disk_inspection(tmp_path, caplog):
    path = tmp_path / "privacy.db"
    database = db.Database(url(path), facts_salt=TEST_SALT)
    database.init_db()
    leaves = [
        {"field": "dob", "op": "not_in", "value": ["1990-01-01"], "source": "Synthetic birthdate condition."},
        {"field": "age", "op": "between", "value": [18, 35], "source": "Synthetic age range."},
        INCOME_RULE,
        {"field": "social_category", "op": "not_in", "value": ["OBC"], "source": "Synthetic category exclusion."},
        {"field": "issued_on.income_certificate", "op": "issued_within", "value": 6, "source": "Synthetic issuance."},
        {"field": "prior_govt_subsidy", "op": "is_true", "source": "Synthetic subsidy condition."},
    ]
    live = store(database, scheme_record(rule={"all": [*leaves[:-1], {"not": leaves[-1]}]}))
    approve(database)
    facts = {
        "dob": "2003-06-17", INCOME: 219731, "social_category": "ST",
        "issued_on.income_certificate": "2026-06-17", "prior_govt_subsidy": False,
    }
    result = evaluate(facts, live["envelope"], DATE)
    result["info"].append("private informational sentinel")
    original = deepcopy((facts, result))
    identifier = database.save_evaluation(SCHEME, 1, DATE, facts, result)
    assert (facts, result) == original
    reopened = db.Database(url(path))
    record = reopened.get_evaluation(identifier)
    assert record["decided_by"] == leaves
    assert [leaf["fact"] for leaf in result["decided_by"]] == ["2003-06-17", 23, 219731, "ST", "2026-06-17", False]
    for sentinel in ('2003-06-17', '219731', '2026-06-17', '"ST"', '"fact":', 'private informational sentinel', TEST_SALT):
        assert sentinel not in json.dumps(record) + caplog.text
        for artifact in tmp_path.glob("privacy.db*"):
            assert sentinel.encode() not in artifact.read_bytes()
    assert record["facts_hash"] == db.hash_facts(facts, TEST_SALT)


def test_duplicate_concurrent_writers_leave_one_revision(database):
    def insert():
        try:
            store(database, scheme_record())
        except db.DuplicateSchemeVersionError:
            return "duplicate"
        return "inserted"

    with ThreadPoolExecutor(max_workers=4) as workers:
        assert sorted(workers.map(lambda _: insert(), range(4))) == ["duplicate"] * 3 + ["inserted"]
    assert len(database.list_schemes()) == 1


def test_failed_post_insert_step_rolls_back_transaction(database, monkeypatch):
    def fail(*args):
        raise db.DatabaseOperationError("Synthetic post-insert failure.")

    with monkeypatch.context() as patch:
        patch.setattr(db, "_decode_row", fail)
        with pytest.raises(db.DatabaseOperationError, match="post-insert"):
            store(database, scheme_record())
    assert database.list_schemes() == []
    assert store(database, scheme_record())["version"] == 1


def test_foreign_key_constraint_rejects_nonexistent_revision(database, live):
    with pytest.raises(db.DatabaseOperationError):
        with database._connection(write=True) as connection:
            connection.execute(
                """INSERT INTO evaluations (scheme_id, version, evaluation_date, facts_hash, verdict,
                                            decided_by, missing, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (SCHEME, 2, DATE, "0" * 64, "eligible", "[]", "[]", CREATED),
            )
    assert database.list_evaluations() == []


def test_sqlite_constraint_rejects_contradictory_stored_status(database, live):
    with pytest.raises(db.DatabaseOperationError):
        with database._connection(write=True) as connection:
            connection.execute("UPDATE schemes SET status = ? WHERE scheme_id = ?", ("quarantined", SCHEME))
    assert database.get_scheme(SCHEME) == live


def test_search_id_is_bound_as_an_ordinary_string(database, live):
    suspicious_id = "fictional ID with a ' quote and SQL punctuation;"
    assert database.get_scheme(suspicious_id) is None
    assert store(database, scheme_record(suspicious_id))["scheme_id"] == suspicious_id
    assert database.get_scheme(suspicious_id)["scheme_id"] == suspicious_id
    assert database.get_scheme(SCHEME) == live
