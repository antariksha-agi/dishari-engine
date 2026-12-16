"""Readiness: which approved rules a bank can run with its data, and what it must add for the rest.

Works on field names only, never on a data value. The available names come from a mapping template
(every mapped field across all its files, including the boolean a membership list sets) or from
a canonical CSV header. Pure: no database, network or clock.

A scheme counts only when its latest revision is officer-approved, as for /evaluate: there is no
fallback to an older approved revision, and a quarantined, awaiting or rejected latest revision
leaves the scheme out entirely.
"""

import csv
import io

ID_COLUMN = "account_id"

# A registry key on a field -> the provenance column it requires. apply_provenance removes a fact
# that lacks the provenance its field asks for, so a missing column blocks the rule like a missing
# field does.
PROVENANCE_COLUMNS = (("min_source", "__source"), ("max_age_days", "__as_of"))

BANK_RECORD = "bank record"
SEPARATE_SOURCE = "separate register or document"
NOT_REGISTERED = "not in the fact registry"

# Where a bank usually finds a field. This is a guide, not a guarantee: core banking systems
# differ, and a field listed here may still be missing or unreliable in a particular bank's
# export. A field not listed here (and every document field) is "separate register or document":
# income, land_parcel_id, land_holding_acres and related_party deliberately among them.
BANK_RECORD_FIELDS = frozenset({
    "account_id",
    "person_key",
    "dob",
    "gender",
    "social_category",
    "state_of_residence",
    "area_type",
    "occupation",
    "has_savings_bank_account",
    "sanctioned_limit_inr",
    "drawing_power_inr",
    "outstanding_inr",
    "loan_amount_requested",
    "project_cost",
    "sector",
})


class HeaderError(ValueError):
    """The CSV header text is empty, has a blank column name, or carries data rows."""


def fields_from_template(template: dict) -> set[str]:
    """Every name a template provides: each file's mapped columns (provenance columns included) and
    the boolean field of each membership join. The shape is the one mapping.validate_template
    checks; anything else in it is ignored."""
    found = set()
    for spec in template.get("files", []):
        if isinstance(spec, dict) and isinstance(spec.get("columns"), dict):
            found.update(field for field in spec["columns"].values() if isinstance(field, str))
    for join in template.get("joins", []):
        if isinstance(join, dict) and join.get("kind") == "membership" and isinstance(join.get("field"), str):
            found.add(join["field"])
    return found


def fields_from_header(text: str) -> set[str]:
    """The column names of a CSV header line. Raise HeaderError for data rows or blank names."""
    records = [record for record in csv.reader(io.StringIO(text)) if any(cell.strip() for cell in record)]
    if not records:
        raise HeaderError("The body must be a CSV header line.")
    if len(records) > 1:
        raise HeaderError("Send only the header line, without data rows.")
    names = [name.strip() for name in records[0]]
    if not all(names):
        raise HeaderError("A column name in the header is blank.")
    return set(names)


def latest_approved(schemes: list[dict]) -> list[tuple[str, int, object]]:
    """[(scheme_id, version, rule)] for each scheme whose latest revision is approved, by scheme_id."""
    latest = {}
    for scheme in schemes:
        current = latest.get(scheme["scheme_id"])
        if current is None or scheme["version"] > current["version"]:
            latest[scheme["scheme_id"]] = scheme
    return [
        (scheme_id, scheme["version"], scheme["envelope"].get("rule"))
        for scheme_id, scheme in sorted(latest.items())
        if scheme.get("review_state") == "approved"
    ]


def rule_fields(rule: object) -> tuple[set[str], bool]:
    """(fields named by the rule's leaves, whether any node needs human review)."""
    fields, needs_review, nodes = set(), False, [rule]
    while nodes:
        node = nodes.pop()
        if not isinstance(node, dict):
            continue
        if "needs_human_review" in node:
            needs_review = True
        elif "field" in node and "op" in node:
            if isinstance(node["field"], str):
                fields.add(node["field"])
        elif "not" in node:
            nodes.append(node["not"])
        else:
            for key in ("all", "any"):
                if isinstance(node.get(key), list):
                    nodes.extend(node[key])
    return fields, needs_review


def _fact_fields(registry: dict) -> dict[str, dict]:
    fields = dict(registry["fields"])
    for namespace, metadata in registry.get("document_fields", {}).items():
        for document in registry.get("documents", []):
            fields[f"{namespace}.{document}"] = {
                **metadata, "label": metadata["label"].replace("{document}", document.replace("_", " ")),
                "document": True,
            }
    return fields


def _sources(name: str, fields: dict[str, dict]) -> set[str]:
    """The supplied fields a rule field rests on: computed -> group_by and of; derived -> its source."""
    metadata = fields.get(name)
    if metadata is None:
        return {name}
    if "computed_by" in metadata:
        return {metadata["group_by"], metadata["of"]}
    if isinstance(metadata.get("derived_from"), str):
        return _sources(metadata["derived_from"], fields)
    return {name}


def _suggested_source(name: str, fields: dict[str, dict]) -> str:
    if name not in fields:
        return NOT_REGISTERED
    if name in BANK_RECORD_FIELDS and not fields[name].get("document"):
        return BANK_RECORD
    return SEPARATE_SOURCE


def readiness(available_fields: set[str] | list[str], schemes: list[dict], registry: dict) -> dict:
    """Which approved schemes can run on the available field names, and what the rest need.

    schemes are stored revisions with scheme_id, version, review_state and envelope (as
    Database.list_schemes(with_review=True) returns them). Output is sorted and deterministic.
    """
    available = set(available_fields)
    fields = _fact_fields(registry)
    results, missing = [], {}
    for scheme_id, version, rule in latest_approved(schemes):
        leaves, needs_review = rule_fields(rule)
        if needs_review:
            results.append({"scheme_id": scheme_id, "version": version, "status": "needs_human_review"})
            continue
        needed = set().union(*(_sources(name, fields) for name in leaves)) if leaves else set()
        blocked = []
        for name in sorted(needed):
            metadata = fields.get(name, {})
            provenance = [name + suffix for key, suffix in PROVENANCE_COLUMNS if key in metadata]
            provide = ([] if name in available else [name]) + [column for column in provenance
                                                                 if column not in available]
            if not provide:
                continue
            blocked.append(name)
            entry = missing.setdefault(name, {
                "field": name,
                "label": metadata.get("label", name),
                "classification": metadata.get("classification", "unregistered"),
                "suggested_source": _suggested_source(name, fields),
                "provide": provide,
                "needed_by": [],
            })
            missing_provenance = [column for column in provenance if column not in available]
            if missing_provenance:
                entry["note"] = f"needs {' and '.join(missing_provenance)} columns"
            entry["needed_by"].append(scheme_id)  # schemes come sorted, so needed_by is sorted
        if blocked:
            results.append({"scheme_id": scheme_id, "version": version, "status": "blocked", "blocked_by": blocked})
        else:
            results.append({"scheme_id": scheme_id, "version": version, "status": "ready"})

    provenance_names = {name + suffix for name in fields for _, suffix in PROVENANCE_COLUMNS}
    unrecognized = sorted(available - set(fields) - provenance_names - {ID_COLUMN})
    statuses = [result["status"] for result in results]
    return {
        "registry_version": registry.get("version"),
        "summary": {status: statuses.count(status) for status in ("ready", "blocked", "needs_human_review")},
        "schemes": results,
        "missing_fields": [missing[name] for name in sorted(missing)],
        "unrecognized_columns": unrecognized,
    }
