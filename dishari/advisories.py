"""Verifier v4: the five core checks, plus advisories the officer reads before approving.

verify(envelope, source_text) returns verify_backup.verify's object unchanged, with
one added key:

    "advisories": [{"check": "boundary" | "field_unit" | "value_mismatch", "passed": bool, "detail": [...]}, ...]

Boundary advisories never change status, checks or review_reasons: db.decide() lets
an officer decide only a live revision, so a finding that quarantined the rule would
leave the officer unable to approve it even after checking it; instead the finding
is shown beside the rule (GET /review/queue, GET /schemes/{id}).

A failed field_unit item is the exception: a number on the wrong field (or in the
wrong unit) is promoted to a review reason "field_unit: <leaf>: <message>" and the
rule is quarantined. The checks list is unchanged. A false positive therefore blocks
approval until the rule is recompiled, like any other review reason. A field_unit
layer that could not run ("error") stays advisory only.

A failed value_mismatch item (dishari/value_match.py: a yes/no or category value its own
sentence contradicts or never mentions) is promoted the same way, as "value_mismatch: <path>:
<message>", but only on a model's draft. On an officer's revision it is shown and never
promoted: the officer has read the sentence, and another officer still has to approve.

Every detail item has "status" ("failed", "undetermined" or "error") and a plain
"message", e.g. "an applicant aged exactly 40 is refused; the sentence says up to 40".
"""

from decimal import Decimal

from . import registry
from .boundary import _leaves, check_boundary
from .field_unit import check_field_unit
from .value_match import check_value_match
from .verify_backup import verify as verify_core

ADVISORY_CHECKS = ("boundary", "field_unit", "value_mismatch")
_WORDING = {"lte": "up to", "lt": "below", "gte": "at least", "gt": "more than"}
_INSIDE = {"lt": lambda v, b: v < b, "lte": lambda v, b: v <= b,
           "gt": lambda v, b: v > b, "gte": lambda v, b: v >= b}
_OUTCOME = {"eligible": "accepted", "not_eligible": "refused"}


def _leaf_paths(envelope: dict) -> dict:
    found = []
    _leaves(envelope.get("rule"), "rule", 0, found)
    return {path: leaf for path, leaf, _ in found}


def _number(value):
    return int(value) if isinstance(value, Decimal) and value == value.to_integral() else value


def _who(field: str, probe, exact: bool) -> str:
    exactly = "exactly " if exact else ""
    if field == "age":
        return f"aged {exactly}{probe}"
    try:
        name = registry.label(field).lower()
    except (KeyError, registry.RegistryLoadError):
        name = field
    return f"with {name} of {exactly}{probe}"


def _bound_message(item: dict, leaf: dict | None) -> str:
    probe, wording = item["probe"], item.get("wording")
    outcome = _OUTCOME.get(item["actual"], item["actual"])
    if leaf is None or wording not in _WORDING:
        return f"an applicant at {probe} is {outcome}; expected {item['expected']}"
    value = leaf["value"]
    ends = value if isinstance(value, list) else [value]
    bound = min(ends, key=lambda end: abs(end - probe))
    exclusion = _INSIDE[wording](probe, bound) == (item["expected"] == "not_eligible")
    says = "excludes" if exclusion else "says"
    return (f"an applicant {_who(leaf['field'], probe, probe == bound)} is {outcome}; "
            f"the sentence {says} {_WORDING[wording]} {_number(bound)}")


def _boundary_advisory(envelope: dict, source_text: str) -> dict:
    result = check_boundary(envelope, source_text)
    leaves = _leaf_paths(envelope)
    detail = []
    for item in result["detail"]:
        path = item["leaf"].split(":", 1)[0]
        if item["kind"] == "bound":
            message = _bound_message(item, leaves.get(path))
        elif item["kind"] == "exclusion":
            who = "who meets" if item["probe"] == "trigger" else "who does not meet"
            outcome = _OUTCOME.get(item["actual"], item["actual"])
            message = (f"an applicant {who} the excluded condition ({item['leaf']}) is {outcome}; "
                       f"expected {_OUTCOME.get(item['expected'], item['expected'])}")
        elif item["kind"] == "unsupported_value":
            message = item["reason"]
        else:  # polarity
            message = f"{item['leaf']} is applied as a requirement, but {item['reason']}: it should exclude"
        detail.append({**item, "status": "failed", "message": message})
    for item in result["undetermined"]:
        detail.append({**item, "status": "undetermined", "message": f"not checked: {item['leaf']}: {item['reason']}"})
    return {"check": "boundary", "passed": result["passed"], "detail": detail}


_LAYERS = (("boundary", _boundary_advisory), ("field_unit", check_field_unit),
           ("value_mismatch", check_value_match))


def advisories(envelope: dict, source_text: str) -> list[dict]:
    """One advisory per layer. A layer that cannot run reports an error; it never blocks compilation."""
    out = []
    for name, layer in _LAYERS:
        try:
            out.append(layer(envelope, source_text))
        except Exception as exc:  # an advisory must not turn a verifiable rule into a 502
            out.append({"check": name, "passed": False, "detail": [{
                "status": "error", "message": f"{name} advisory could not run ({type(exc).__name__})"}]})
    return out


def field_unit_reasons(advisory_list: list) -> list[str]:
    """One review reason per failed field_unit item: "field_unit: <leaf>: <message>"."""
    return [f"field_unit: {item.get('leaf', '?')}: {item['message']}"
            for advisory in advisory_list if advisory.get("check") == "field_unit"
            for item in advisory.get("detail", []) if item.get("status") == "failed"]


def value_mismatch_reasons(advisory_list: list) -> list[str]:
    """One review reason per failed value_mismatch item: "value_mismatch: <path>: <message>"."""
    return [f"value_mismatch: {item.get('path', '?')}: {item['message']}"
            for advisory in advisory_list if advisory.get("check") == "value_mismatch"
            for item in advisory.get("detail", []) if item.get("status") == "failed"]


def _by_officer(envelope: object) -> bool:
    """compiled_with is stamped by the server, so a posted envelope cannot claim this."""
    compiled_with = envelope.get("compiled_with") if isinstance(envelope, dict) else None
    return isinstance(compiled_with, dict) and compiled_with.get("method") == "officer"


def verify(envelope: dict, source_text: str) -> dict:
    """The five core checks and review reasons decide status; a failed field_unit item quarantines too,
    and so does a failed value_mismatch item on a model's draft.

    Advisories are added beside them.
    """
    result = verify_core(envelope, source_text)
    result["advisories"] = advisories(envelope, source_text)
    promoted = field_unit_reasons(result["advisories"])
    if not _by_officer(envelope):
        promoted += value_mismatch_reasons(result["advisories"])
    if promoted:
        result["review_reasons"] = result["review_reasons"] + promoted
        result["status"] = "quarantined"
    return result


def stored_advisories(verification: object) -> list:
    """Advisories of a stored verification; [] for one saved before advisories existed."""
    value = verification.get("advisories") if isinstance(verification, dict) else None
    return value if isinstance(value, list) else []
