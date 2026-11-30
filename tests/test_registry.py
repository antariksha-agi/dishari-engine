import json
from copy import deepcopy
from pathlib import Path

import pytest

from dishari import registry


REGISTRY_PATH = Path(__file__).resolve().parents[1] / "contracts" / "registry.json"
SOURCE = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
DOCUMENT_LABELS = {
    "income_certificate": "income certificate",
    "caste_certificate": "caste certificate",
    "domicile_certificate": "domicile certificate",
    "disability_certificate": "disability certificate",
    "ration_card": "ration card",
}
OCCUPATIONS = ["agriculture", "labour", "self_employed", "salaried", "student", "unemployed", "other"]


def test_load_returns_the_entire_source_independently_of_cwd(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    data = registry.load()
    assert data == SOURCE
    assert data["version"] == "2"
    assert len(data["fields"]) == 24
    assert registry.documents() == list(DOCUMENT_LABELS)
    dynamic_fields = {
        f"{prefix}.{document}" for prefix in data["document_fields"] for document in registry.documents()
    }
    assert len(set(data["fields"]) | dynamic_fields) == 34


def test_each_call_returns_independent_data():
    snapshot = registry.load()
    snapshot["fields"]["age"]["derived_from"] = "other_field"
    snapshot["documents"].clear()
    registry.allowed_values("gender").clear()
    registry.documents().clear()
    assert registry.load() == SOURCE
    assert registry.allowed_values("gender") == ["male", "female", "transgender"]
    assert registry.documents() == list(DOCUMENT_LABELS)


@pytest.mark.parametrize("name", list(SOURCE["fields"]))
def test_base_field_metadata_matches_source(name):
    metadata = SOURCE["fields"][name]
    assert registry.is_registered(name)
    assert registry.field_type(name) == metadata["type"]
    assert registry.class_of(name) == metadata["classification"]
    assert registry.label(name) == metadata["label"]
    assert registry.allowed_values(name) == metadata.get("allowed_values")


@pytest.mark.parametrize(("document", "display"), DOCUMENT_LABELS.items())
@pytest.mark.parametrize(
    ("namespace", "expected_type", "expected_label"),
    [
        ("holds", "boolean", "Holds {}"),
        ("issued_on", "date", "Date {} was issued"),
    ],
)
def test_dynamic_fields_resolve_from_registered_documents(
    document, display, namespace, expected_type, expected_label
):
    name = f"{namespace}.{document}"
    assert registry.is_registered(name)
    assert registry.field_type(name) == expected_type
    assert registry.class_of(name) == "actionable"
    assert registry.label(name) == expected_label.format(display)
    assert registry.allowed_values(name) is None


@pytest.mark.parametrize(
    ("field", "values"),
    [
        ("gender", ["male", "female", "transgender"]),
        ("social_category", ["GEN", "EWS", "OBC", "SC", "ST"]),
        ("area_type", ["rural", "urban"]),
        ("occupation", OCCUPATIONS),
        ("parent_occupation", OCCUPATIONS),
        ("enterprise_status", ["new", "existing"]),
        ("sector", ["manufacturing", "service", "trading", "agri_allied"]),
        ("education_level", ["below_8", "class_8", "class_10", "class_12", "diploma", "ug", "pg", "phd"]),
    ],
)
def test_enum_lists_follow_v1_contract_including_order(field, values):
    assert registry.allowed_values(field) == values


def test_age_remains_registered_with_derived_metadata():
    assert registry.is_registered("age")
    assert registry.field_type("age") == "integer"
    assert registry.class_of("age") == "immutable"
    age = registry.load()["fields"]["age"]
    assert age["derived_from"] == "dob"
    assert age["applicant_supplied"] is False
    assert age["reference_date_priority"] == ["reference_date", "evaluation_date"]


@pytest.mark.parametrize(
    ("name", "classification", "label"),
    [
        ("indian_citizen", "immutable", "Indian citizen"),
        ("income_tax_payer_ever", "not_suggestible", "Is or has been an income-tax payer"),
        ("has_savings_bank_account", "actionable", "Has a savings bank or Post Office account"),
    ],
)
def test_v2_boolean_fields_are_registered(name, classification, label):
    assert registry.is_registered(name)
    assert registry.field_type(name) == "boolean"
    assert registry.class_of(name) == classification
    assert registry.label(name) == label
    assert registry.allowed_values(name) is None


@pytest.mark.parametrize(
    "name",
    [
        "unknown_field",
        "Annual_Family_Income",
        "annual_family_income ",
        "",
        "holds.unknown_certificate",
        "issued_on.passport",
        "holds.",
        "issued_on.",
        "holds.income_certificate.extra",
        "holds..income_certificate",
        "document.income_certificate",
        "Holds.income_certificate",
        "holds.Income_Certificate",
        "holds.income_certificate\n",
        ".income_certificate",
        None,
        123,
        ["age"],
    ],
)
def test_unknown_and_non_string_fields(name):
    assert registry.is_registered(name) is False
    for lookup in (registry.field_type, registry.allowed_values, registry.class_of, registry.label):
        with pytest.raises(KeyError) as error:
            lookup(name)
        assert error.value.args == (name,)


@pytest.mark.parametrize(
    "contents",
    [
        b'{"version":',
        b'{"version":"1","version":"2"}',
        b"\xff",
        b"[]",
        b"{}",
        b'{"version":"","fields":{},"document_fields":{},"documents":[]}',
        b'{"version":"1","fields":[],"document_fields":{},"documents":[]}',
        b'{"version":"1","fields":{"sample":null},"document_fields":{},"documents":[]}',
        b'{"version":"1","fields":{"sample":{"type":"date","label":"Sample"}},"document_fields":{},"documents":[]}',
        b'{"version":"1","fields":{"sample":{"type":"enum","label":"Sample","classification":"immutable","allowed_values":"one"}},"document_fields":{},"documents":[]}',
        b'{"version":"1","fields":{},"document_fields":[],"documents":[]}',
        b'{"version":"1","fields":{},"document_fields":{"holds":{"type":"boolean","label":"Holds","classification":"actionable"}},"documents":["new_document"]}',
        b'{"version":"1","fields":{},"document_fields":{},"documents":["same","same"]}',
        b'{"version":"1","fields":{},"document_fields":{},"documents":["scheme.extra"]}',
        b'{"version":"1","fields":{},"document_fields":{},"documents":[{}]}',
        b'{"version":"1","fields":{},"document_fields":{},"documents":[],"extra":NaN}',
        b'{"version":"1","fields":{},"document_fields":{},"documents":[],"extra":1e1000}',
    ],
)
def test_invalid_registry_data_raises_controlled_error(monkeypatch, tmp_path, contents):
    path = tmp_path / "registry.json"
    path.write_bytes(contents)
    monkeypatch.setattr(registry, "_REGISTRY_PATH", path)
    with pytest.raises(registry.RegistryLoadError, match=r"^Fact registry file is invalid[.]$"):
        registry.load()


def test_missing_registry_error_is_not_treated_as_an_unknown_field(monkeypatch, tmp_path):
    monkeypatch.setattr(registry, "_REGISTRY_PATH", tmp_path / "missing.json")
    for lookup in (registry.load, lambda: registry.is_registered("age")):
        with pytest.raises(registry.RegistryLoadError, match=r"^Fact registry file is missing[.]$"):
            lookup()


def test_unreadable_registry_error_does_not_expose_path(monkeypatch, tmp_path):
    monkeypatch.setattr(registry, "_REGISTRY_PATH", tmp_path)
    with pytest.raises(registry.RegistryLoadError, match=r"^Fact registry file could not be read[.]$"):
        registry.load()


def test_lookups_follow_an_isolated_registry_and_observe_updates(monkeypatch, tmp_path):
    path = tmp_path / "registry.json"
    monkeypatch.setattr(registry, "_REGISTRY_PATH", path)
    data = deepcopy(SOURCE)
    data["fields"]["alternate_field"] = {
        "type": "enum", "classification": "actionable", "label": "Alternate field",
        "allowed_values": ["zeta", "alpha"],
    }
    data["fields"].pop("dob")
    data["fields"]["age"]["derived_from"] = "alternate_field"
    data["documents"] = ["alternate_document"]
    data["document_fields"]["holds"]["label"] = "Possesses {document}"
    path.write_text(json.dumps(data), encoding="utf-8")

    assert registry.load() == data
    assert registry.is_registered("alternate_field")
    assert not registry.is_registered("dob")
    assert registry.field_type("alternate_field") == "enum"
    assert registry.class_of("alternate_field") == "actionable"
    assert registry.label("alternate_field") == "Alternate field"
    assert registry.allowed_values("alternate_field") == ["zeta", "alpha"]
    assert registry.documents() == ["alternate_document"]
    assert registry.label("holds.alternate_document") == "Possesses alternate document"
    assert not registry.is_registered("holds.income_certificate")

    data["fields"]["alternate_field"]["label"] = "Updated label"
    path.write_text(json.dumps(data), encoding="utf-8")
    assert registry.label("alternate_field") == "Updated label"
