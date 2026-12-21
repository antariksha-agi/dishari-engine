import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator


CONTRACTS = Path(__file__).resolve().parents[1] / "contracts"
EXAMPLES = CONTRACTS / "examples"
SCHEME = "wb-post-matric-sc"


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


REGISTRY = read_json(CONTRACTS / "registry.json")
SCHEMA = read_json(CONTRACTS / "rule.schema.json")
VALIDATOR = Draft202012Validator(
    SCHEMA, format_checker=Draft202012Validator.FORMAT_CHECKER
)
ENVELOPE = read_json(EXAMPLES / f"{SCHEME}.envelope.json")
DOCUMENTS = {
    "income_certificate", "caste_certificate", "domicile_certificate",
    "disability_certificate", "ration_card",
}
PROPOSED_V2 = {"indian_citizen", "income_tax_payer_ever", "has_savings_bank_account"}
DOCUMENT_FIELDS = {
    f"{namespace}.{document}": metadata
    for namespace, metadata in REGISTRY["document_fields"].items()
    for document in REGISTRY["documents"]
}
FIELDS = {**REGISTRY["fields"], **DOCUMENT_FIELDS}
# Facts about the bank (scope bank): never a leaf's field, only inside a {"mul": [coef, field]} threshold.
BANK_FIELDS = {name for name, metadata in FIELDS.items() if metadata.get("scope") == "bank"}
LEAF_FIELDS = {name: metadata for name, metadata in FIELDS.items() if name not in BANK_FIELDS}
# Field classes come from the live registry, so a new registry version needs no hand-copied lists.
CLASSIFICATIONS = ("immutable", "not_suggestible", "actionable")
IMMUTABLE, NOT_SUGGESTIBLE, ACTIONABLE = (
    {name for name, metadata in REGISTRY["fields"].items() if metadata["classification"] == classification}
    for classification in CLASSIFICATIONS
)
ENUMS = {name: metadata["allowed_values"] for name, metadata in FIELDS.items() if metadata["type"] == "enum"}
UNITS = {"years", "percent", "rupees_per_year", "rupees", "acres", "count"}
# Which rule.schema.json field groups may hold a field of each registry type.
SCHEMA_GROUPS_BY_TYPE = {
    "integer": {"integerField", "disabilityField"},
    "decimal": {"decimalField"},
    "boolean": {"booleanField"},
    "date": {"birthDateField", "issuanceField", "dateField"},
    "string": {"stateField", "idField"},
    "enum": {"genderField", "socialCategoryField", "areaTypeField", "educationField", "occupationField",
             "enterpriseStatusField", "sectorField", "productField", "borrowerTypeField", "landTenureField",
             "livelihoodActivityField"},
}
VALUES_BY_TYPE = {
    "date": ("2026-07-02", "2026-02-30"),
    "integer": (1, 1.5),
    "decimal": (1.5, "1.5"),
    "boolean": (False, 0),
    "string": ("WB", "West Bengal"),
}


def leaf(field, op, **properties):
    return {"field": field, "op": op, "source": "Example source sentence", **properties}


def validate_rule(rule):
    VALIDATOR.validate({**ENVELOPE, "rule": rule})


def rule_is_valid(rule):
    return VALIDATOR.is_valid({**ENVELOPE, "rule": rule})


def test_registry_version_classifications_and_no_defaults():
    assert REGISTRY["version"] == SCHEMA["properties"]["fact_schema_version"]["const"] == "3"
    assert REGISTRY["missing_fact_behavior"] == "unknown"
    assert IMMUTABLE and NOT_SUGGESTIBLE and ACTIONABLE
    assert set(REGISTRY["fields"]) == IMMUTABLE | NOT_SUGGESTIBLE | ACTIONABLE
    assert PROPOSED_V2 <= set(REGISTRY["fields"])
    for name in PROPOSED_V2:
        assert REGISTRY["fields"][name]["type"] == "boolean"
    for name, metadata in FIELDS.items():
        assert metadata["label"].strip()
        assert "default" not in metadata
        assert metadata["classification"] in CLASSIFICATIONS, name
        if metadata.get("applicant_supplied") is False:
            # Derived or computed by the engine: never something to advise the applicant to change.
            assert metadata["classification"] != "actionable", name


def test_registry_types_units_and_bounds():
    definitions = SCHEMA["$defs"]
    group_of = {
        name: group["$ref"].split("/")[-1]
        for group in definitions["field"]["anyOf"]
        for name in definitions[group["$ref"].split("/")[-1]]["enum"]
    }
    for name, metadata in LEAF_FIELDS.items():
        # The schema validates each field's values as its registry type says.
        assert group_of[name] in SCHEMA_GROUPS_BY_TYPE[metadata["type"]], name
    assert BANK_FIELDS == {"capital_funds_inr"} == set(definitions["bankField"]["enum"])
    assert not BANK_FIELDS & set(group_of)
    assert {item["unit"] for item in FIELDS.values() if "unit" in item} <= UNITS
    for name, metadata in FIELDS.items():
        if metadata["type"] in ("integer", "decimal"):
            assert "unit" in metadata, name
    assert FIELDS["dob"]["format"] == "date"
    disability = FIELDS["disability_percent"]
    assert (disability["minimum"], disability["maximum"]) == (0, 100)


def test_registry_enums_including_education_order():
    assert {
        field: metadata["allowed_values"]
        for field, metadata in FIELDS.items()
        if metadata["type"] == "enum"
    } == ENUMS
    for name, values in ENUMS.items():
        assert values and len(values) == len(set(values)), name
    assert ENUMS["occupation"] == ENUMS["parent_occupation"]
    assert FIELDS["education_level"]["ordered"] is True


def test_age_is_derived_and_available_to_rules():
    age = FIELDS["age"]
    assert age["derived_from"] == "dob"
    assert age["applicant_supplied"] is False
    assert age["reference_date_priority"] == ["reference_date", "evaluation_date"]
    validate_rule(leaf("age", "gte", value=18))


def test_registry_document_namespaces():
    assert len(REGISTRY["documents"]) == len(DOCUMENTS) == 5
    assert set(REGISTRY["documents"]) == DOCUMENTS
    assert set(REGISTRY["document_fields"]) == {"holds", "issued_on"}
    assert REGISTRY["document_fields"]["holds"]["type"] == "boolean"
    assert REGISTRY["document_fields"]["issued_on"]["type"] == "date"
    assert REGISTRY["document_fields"]["issued_on"]["format"] == "date"
    assert len(DOCUMENT_FIELDS) == 10
    for document in DOCUMENTS:
        validate_rule(leaf(f"holds.{document}", "is_true"))
        validate_rule(leaf(f"issued_on.{document}", "issued_within", value=1))


def test_rule_schema_is_valid_draft_2020_12():
    assert SCHEMA["$schema"] == Draft202012Validator.META_SCHEMA["$id"]
    Draft202012Validator.check_schema(SCHEMA)


def test_schema_recognizes_exactly_the_registered_fields():
    definitions = SCHEMA["$defs"]
    names = [
        name
        for group in definitions["field"]["anyOf"]
        for name in definitions[group["$ref"].split("/")[-1]]["enum"]
    ]
    assert len(names) == len(LEAF_FIELDS)
    assert set(names) == set(LEAF_FIELDS)


def test_scholarship_envelope_matches_brief():
    VALIDATOR.validate(ENVELOPE)
    assert ENVELOPE == {
        "scheme_id": SCHEME,
        "version": 1,
        "source_hash": "sha256:<hash of the normalised source text>",
        "fact_schema_version": "3",
        "compiled_with": {"model": "<model name>", "prompt_version": "p3"},
        "reference_date": None,
        "valid_from": None,
        "valid_to": None,
        "conversions": [],
        "rule": {"all": [
            leaf("state_of_residence", "eq", value="WB",
                 source="Applicant must be a permanent resident of West Bengal"),
            leaf("social_category", "in", value=["SC", "ST"],
                 source="belonging to SC/ST category"),
            {"any": [
                leaf("annual_family_income", "lte", value=250000,
                     source="annual family income not exceeding Rs. 2,50,000"),
                leaf("parent_occupation", "eq", value="agriculture",
                     source="Students whose parents are engaged in agriculture "
                            "may be considered irrespective of the income limit"),
            ]},
        ]},
    }


def test_applicant_example_matches_brief():
    facts = read_json(EXAMPLES / f"{SCHEME}.facts.json")
    assert facts == {
        "dob": "2006-03-14", "state_of_residence": "WB", "social_category": "SC",
        "annual_family_income": 310000, "parent_occupation": "agriculture",
        "issued_on.income_certificate": "2026-07-02",
    }
    for field, value in facts.items():
        validate_rule(leaf(field, "eq", value=value))


@pytest.mark.parametrize(
    ("verdict", "missing", "decided_by"),
    [
        ("eligible", [], [
            {
                "field": "parent_occupation", "op": "eq", "value": "agriculture",
                "fact": "agriculture",
                "source": "Students whose parents are engaged in agriculture "
                          "may be considered irrespective of the income limit",
            },
        ]),
        ("not_eligible", [], [
            {
                "field": "social_category", "op": "in", "value": ["SC", "ST"],
                "fact": "OBC", "source": "belonging to SC/ST category",
            },
        ]),
        ("insufficient_data", ["annual_family_income", "parent_occupation"], []),
    ],
)
def test_verdict_example_matches_brief(verdict, missing, decided_by):
    assert read_json(EXAMPLES / f"{SCHEME}.{verdict}.json") == {
        "verdict": verdict, "missing": missing, "decided_by": decided_by, "info": [],
    }


def test_recursive_combinators():
    validate_rule({"all": [{"any": [{"not": {"all": [leaf("bpl", "is_true")]}}]}]})


@pytest.mark.parametrize(
    "rule",
    [
        leaf("age", "lt", value=18),
        leaf("annual_family_income", "lte", value=250000),
        leaf("land_holding_acres", "gt", value=0.5),
        leaf("marks_percent", "gte", value=65.5),
        leaf("age", "between", value=[18, 25]),
        leaf("social_category", "in", value=["SC", "ST"]),
        leaf("gender", "not_in", value=["male"]),
        leaf("state_of_residence", "eq", value="WB"),
        leaf("bpl", "is_true"),
        leaf("issued_on.income_certificate", "issued_within", value=6),
        leaf("education_level", "gte", value="class_10"),
        leaf("education_level", "between", value=["class_8", "class_12"]),
        {"preference": "Preference may be given to rural applicants", "source": "Text"},
        {"discretion": "Subject to approval by the authority", "source": "Text"},
        {"any": [{"needs_human_review": "Criterion needs review", "source": "Text"}]},
    ],
)
def test_valid_rule_shapes(rule):
    validate_rule(rule)


@pytest.mark.parametrize(
    "rule",
    [
        {},
        {"field": "age", "op": "gte", "value": 18},
        {"field": "bpl", "op": "is_true"},
        leaf("age", "gte", value=18, source=""),
        leaf("age", "ne", value=18),
        leaf("age", "lt", value="18"),
        leaf("age", "between", value=[18]),
        leaf("age", "between", value=[18, 25, 30]),
        leaf("age", "between", value=[18, "25"]),
        leaf("education_level", "gte", value=3),
        leaf("education_level", "between", value=["class_8", "unknown"]),
        leaf("area_type", "lt", value="urban"),
        leaf("bpl", "is_true", value=True),
        leaf("bpl", "eq", value=1),
        leaf("age", "is_true"),
        leaf("age", "in", value=18),
        leaf("age", "eq", value=[18]),
        leaf("disability_percent", "eq", value=101),
        leaf("state_of_residence", "eq", value="WB\n"),
        leaf("state_of_residence", "eq", value="wb"),
        leaf("issued_on.income_certificate", "issued_within", value=1.5),
        leaf("issued_on.income_certificate", "issued_within", value=-1),
        leaf("dob", "issued_within", value=1),
        leaf("holds.income_certificate", "issued_within", value=1),
        {"not": [leaf("bpl", "is_true")]},
        {"not": None},
        {"none": [leaf("bpl", "is_true")]},
        {"all": [leaf("bpl", "is_true")], "any": [leaf("bpl", "is_true")]},
        {"not": leaf("bpl", "is_true"), **leaf("bpl", "is_true")},
        {"preference": "Preference", "discretion": "Discretion", "source": "Text"},
        {"discretion": "Text"},
        {"needs_human_review": "Text"},
        {"all": []},
        {"any": []},
    ],
)
def test_invalid_rule_shapes(rule):
    assert not rule_is_valid(rule)


@pytest.mark.parametrize("field", sorted(LEAF_FIELDS))
def test_registered_field_values_follow_registry(field):
    metadata = FIELDS[field]
    if metadata["type"] == "enum":
        values = metadata["allowed_values"]
        invalid = "not_a_registered_value"
    elif metadata["type"] == "string" and "pattern" not in metadata:
        values, invalid = ["B-01"], ""  # free-text keys: any nonempty text
    else:
        valid, invalid = VALUES_BY_TYPE[metadata["type"]]
        values = [valid]
    for valid in values:
        validate_rule(leaf(field, "eq", value=valid))
    for op in ("in", "not_in"):
        validate_rule(leaf(field, op, value=values))
        assert not rule_is_valid(leaf(field, op, value=[*values, invalid]))
    assert not rule_is_valid(leaf(field, "eq", value=invalid))


@pytest.mark.parametrize(
    "field",
    sorted({"monthly_income", "holds.unknown", "issued_on.unknown"}),
)
def test_unknown_fields_rejected(field):
    assert field not in FIELDS
    assert not rule_is_valid(leaf(field, "eq", value=1))
    assert not rule_is_valid(leaf(field, "is_true"))
    assert not rule_is_valid(leaf(field, "issued_within", value=1))


@pytest.mark.parametrize("field", ("reference_date", "valid_from", "valid_to"))
@pytest.mark.parametrize("date", ("2026-2-03", "2026-02-30", "2026-02-03T00:00:00Z"))
def test_envelope_date_format_is_checked(field, date):
    assert not VALIDATOR.is_valid({**ENVELOPE, field: date})


def test_envelope_accepts_dates_and_conversion_without_kind_allowlist():
    conversion = {"from": 10000, "to": 120000, "kind": "monthly_to_annual"}
    dated = {
        **ENVELOPE, "reference_date": "2026-07-01", "valid_from": "2026-01-01",
        "valid_to": "2026-12-31", "conversions": [conversion],
    }
    VALIDATOR.validate(dated)
    VALIDATOR.validate({**dated, "conversions": [{**conversion, "kind": "example_kind"}]})


@pytest.mark.parametrize("field", tuple(ENVELOPE))
def test_documented_envelope_metadata_is_required(field):
    incomplete = {key: value for key, value in ENVELOPE.items() if key != field}
    assert not VALIDATOR.is_valid(incomplete)


def test_envelope_rejects_wrong_fact_schema_version_and_unknown_metadata():
    assert not VALIDATOR.is_valid({**ENVELOPE, "fact_schema_version": "1"})
    assert not VALIDATOR.is_valid({**ENVELOPE, "fact_schema_version": "2"})
    assert not VALIDATOR.is_valid({**ENVELOPE, "fact_schema_version": 3})
    assert not VALIDATOR.is_valid({**ENVELOPE, "extra": True})
    assert not VALIDATOR.is_valid({**ENVELOPE, "compiled_with": {"model": "<model name>"}})
    assert not VALIDATOR.is_valid({**ENVELOPE, "source_hash": "unprefixed"})
