"""Officer attestation of review reasons on an officer-authored revision.

The verifier runs unchanged. An officer may attest a review reason the text alone cannot settle, for
one leaf, with a verbatim passage of the source (evidence) and a justification. Only three kinds of
reason can be attested:

    boundary_unconfirmed  the leaf's sentence does not say whether the number itself qualifies
    field_unit            the leaf's sentence does not name the field
    number_grounding      the leaf's number is not in its own sentence

Every other reason (quote_in_source, direction, coverage, schema, structural_sanity, unit_mismatch,
respectively_*, unread_exclusion, needs_human_review, unsupported_value) is never attestable.

Each review reason is tied to the leaves it is about (leaf paths as in boundary and field_unit:
"rule.all[1].any[0]"). A reason is attested only if every one of its leaves has an attestation with
its reason_code. The revision is live only if every review reason is attested. Nothing is removed:
the verifier's checks and review_reasons are stored as they were, with verifier_status (the
verifier's own status) and attested_reasons (each reason, its leaves, and who attested it on what
evidence) beside them.

Attestations are stamped into the envelope (compiled_with.attestations), so they are part of the
stored rule and of its rule_hash.
"""

from copy import deepcopy

from .boundary import _leaves
from .verify_backup import UNSUPPORTED_VALUE, _boundary_flags, _collapse, _declared_conversions, _number_grounding

ATTESTABLE = ("boundary_unconfirmed", "field_unit", "number_grounding")
ATTESTATION_KEYS = frozenset({"leaf_path", "reason_code", "evidence", "justification"})
STORED_KEYS = ATTESTATION_KEYS | {"attested_by"}
MAX_TEXT = 4000


class AttestationError(ValueError):
    """An attestation the server refuses (422). The message names the attestation, never a key."""


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and len(value) <= MAX_TEXT and "\x00" not in value


def leaf_paths(rule: object) -> dict[str, dict]:
    """{path: leaf} for every field/op leaf, paths as boundary and field_unit write them."""
    found: list = []
    _leaves(rule, "rule", 0, found)
    return {path: leaf for path, leaf, _ in found}


def check_attestations(raw: object, rule: object, source_text: str, author: str) -> list[dict]:
    """Validate the request's attestations and stamp attested_by. Raises AttestationError (422).

    evidence must appear verbatim in the source text, checked exactly as quote_in_source checks a
    leaf's quote (whitespace collapsed on both sides)."""
    if not isinstance(raw, list):
        raise AttestationError("attestations must be a list.")
    paths = leaf_paths(rule)
    document = _collapse(source_text)
    stamped, seen = [], set()
    for index, item in enumerate(raw):
        name = f"attestations[{index}]"
        if not isinstance(item, dict) or item.keys() != ATTESTATION_KEYS:
            raise AttestationError(f"{name} must have exactly leaf_path, reason_code, evidence and justification.")
        if not all(_text(item[key]) for key in ATTESTATION_KEYS):
            raise AttestationError(f"{name}: every value must be non-empty text.")
        if item["reason_code"] not in ATTESTABLE:
            raise AttestationError(f"{name}: reason_code must be one of {', '.join(ATTESTABLE)}.")
        if item["leaf_path"] not in paths:
            raise AttestationError(f"{name}: leaf_path {item['leaf_path']!r} is not a condition of the rule.")
        if _collapse(item["evidence"]) not in document:
            raise AttestationError(f"{name}: evidence does not appear in the scheme's source text.")
        key = (item["leaf_path"], item["reason_code"])
        if key in seen:
            raise AttestationError(f"{name}: {item['reason_code']} on {item['leaf_path']} is attested twice.")
        seen.add(key)
        stamped.append({"leaf_path": item["leaf_path"], "reason_code": item["reason_code"],
                        "evidence": item["evidence"], "justification": item["justification"],
                        "attested_by": author})
    return stamped


def _reason_leaves(reason: str, paths: dict[str, dict], conversions: list) -> list[str]:
    """The leaves an attestable review reason is about; [] when it cannot be tied to a leaf."""
    code = reason.split(":", 1)[0]
    if code == "boundary_unconfirmed":
        return [path for path, leaf in paths.items() if reason in _boundary_flags([leaf], conversions)]
    if code == "field_unit":
        path = reason[len("field_unit: "):].split(":", 1)[0]
        return [path] if path in paths else []
    if reason == "number_grounding":
        failing = {path: _number_grounding([leaf], conversions) for path, leaf in paths.items()}
        failing = {path: check for path, check in failing.items() if not check["passed"]}
        if any(UNSUPPORTED_VALUE in check["detail"] for check in failing.values()):
            return []  # a value the check cannot read is never attestable
        return list(failing)
    return []


def apply_attestations(envelope: dict, verification: dict, attestations: list[dict]) -> dict:
    """The stored verification: the verifier's output, unchanged, plus verifier_status and
    attested_reasons; status is live only if every review reason is attested.

    Must run inside the registry context the verifier ran in. Raises AttestationError if an
    attestation matches no review reason."""
    paths = leaf_paths(envelope.get("rule"))
    conversions = _declared_conversions(envelope)
    used: set[tuple[str, str]] = set()
    records = []
    for reason in verification["review_reasons"]:
        code = reason.split(":", 1)[0]
        leaves = _reason_leaves(reason, paths, conversions) if code in ATTESTABLE else []
        matching = [item for item in attestations if item["reason_code"] == code and item["leaf_path"] in leaves]
        attested = bool(leaves) and {item["leaf_path"] for item in matching} == set(leaves)
        used.update((item["leaf_path"], item["reason_code"]) for item in matching)
        record = {"reason": reason, "reason_code": code, "leaf_paths": leaves,
                  "attestable": bool(leaves), "attested": attested}
        if matching:
            record["attestations"] = [
                {key: item[key] for key in ("leaf_path", "attested_by", "evidence", "justification")}
                for item in matching]
        records.append(record)
    unused = [item for item in attestations if (item["leaf_path"], item["reason_code"]) not in used]
    if unused:
        item = unused[0]
        raise AttestationError(f"Attestation of {item['reason_code']} on {item['leaf_path']} matches no review "
                               f"reason of the verifier.")
    result = deepcopy(verification)
    result["verifier_status"] = verification["status"]
    result["attested_reasons"] = records
    result["status"] = "live" if all(record["attested"] for record in records) else "quarantined"
    return result


def attested_live(envelope: object, verification: object) -> bool:
    """For the database: a live record whose verifier found review reasons is consistent only if each
    reason is listed as attested, by the revision's author, with a matching envelope attestation."""
    if not isinstance(envelope, dict) or not isinstance(verification, dict):
        return False
    compiled_with = envelope.get("compiled_with")
    if not isinstance(compiled_with, dict) or compiled_with.get("method") != "officer":
        return False
    stamped = compiled_with.get("attestations")
    records = verification.get("attested_reasons")
    reasons = verification.get("review_reasons")
    if (not isinstance(stamped, list) or not stamped or not isinstance(records, list)
            or not isinstance(reasons, list) or verification.get("verifier_status") != "quarantined"
            or [record.get("reason") if isinstance(record, dict) else None for record in records] != reasons):
        return False
    pairs = {(item.get("leaf_path"), item.get("reason_code")) for item in stamped if isinstance(item, dict)}
    for record in records:
        if record.get("attested") is not True or record.get("reason_code") not in ATTESTABLE:
            return False
        leaves = record.get("leaf_paths")
        if not isinstance(leaves, list) or not leaves:
            return False
        if any((leaf, record["reason_code"]) not in pairs for leaf in leaves):
            return False
    # A failed check is acceptable only as an attested number_grounding reason.
    checks = verification.get("checks")
    if not isinstance(checks, list):
        return False
    return all(check.get("passed") is True or (check.get("check") == "number_grounding"
                                               and "number_grounding" in reasons)
               for check in checks if isinstance(check, dict))


def valid_stamped(value: object, author: object) -> bool:
    """compiled_with.attestations as stored: a non-empty list of attestations by the author."""
    return (isinstance(value, list) and bool(value) and all(
        isinstance(item, dict) and item.keys() == STORED_KEYS and all(_text(item[key]) for key in STORED_KEYS)
        and item["reason_code"] in ATTESTABLE and item["attested_by"] == author for item in value))
