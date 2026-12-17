"""Path to eligible: what would honestly change a verdict, and what else the applicant qualifies for.

Advice, not a decision. Pure: no database, no proof log, no clock. It runs the same provenance
filter and evaluator as /evaluate, then explains the result:

- insufficient_data: a "provide" item per missing fact, saying which stronger or fresher source
  is needed when provenance removed the fact.
- not_eligible: the blocking rule leaves, each tagged by the registry classification:
    actionable       -> kind "fix", with advice (and the passing boundary for numbers)
    immutable        -> kind "cannot_change", no advice
    not_suggestible  -> kind "requirement_not_met": the requirement and its clause only. Dishari
                        never suggests changing, or misstating, such a fact.
  Any other classification is treated like not_suggestible: advice only for "actionable".

other_schemes: every other rule passed in is evaluated on the same trusted facts and explained the
same way, then ranked (see _rank). A rule that cannot be checked, such as one compiled against a
registry the current one cannot rebuild, is listed under "skipped", never guessed at.
"""

import copy

from .arithmetic import MUL, decimal_text, exact, is_mul, percent
from .bank_profile import check_bank_profile, echo
from .evaluate import FactSchemaVersionUnavailable, UnsupportedRuleError, build_evaluator, recompile_message
from .provenance import apply_provenance, fact_fields

KIND_BY_CLASS = {"actionable": "fix", "immutable": "cannot_change"}
_NOTE_KEYS = ({"preference", "source"}, {"discretion", "source"})
_LEAF_KEYS = ({"field", "op", "value", "source"}, {"field", "op", "source"})


def _text(value) -> str:
    if value is True:
        return "yes"
    if value is False:
        return "no"
    if isinstance(value, list):
        return ", ".join(_text(item) for item in value)
    return str(value)


def _condition(op: str, value) -> str:
    """The rule's condition in words, e.g. "between 18 and 40"."""
    if op == "between":
        return f"between {_text(value[0])} and {_text(value[1])}"
    if op == "issued_within":
        return f"issued within {_text(value)} months of the evaluation date"
    words = {"gte": "at least", "gt": "more than", "lte": "at most", "lt": "less than",
             "eq": "equal to", "in": "one of", "not_in": "not one of"}
    return f"{words[op]} {_text(value)}"


def _threshold_condition(op: str, leaf: dict, label_of) -> str:
    """"at most 1500000 (15% of Bank's capital funds)" for a mul threshold the evaluator computed."""
    words = {"gte": "at least", "gt": "more than", "lte": "at most", "lt": "less than"}
    coef, bank_name = leaf["value"][MUL]
    return f"{words[op]} {leaf['threshold']} ({decimal_text(percent(exact(coef)))}% of {label_of(bank_name)})"


def _boundary(op: str, value, fact) -> str | None:
    """The nearest passing boundary for a failing numeric leaf, relative to the applicant's fact."""
    if op in ("gte", "gt", "lte", "lt"):
        return _condition(op, value)
    if op == "between" and isinstance(fact, (int, float)):
        return f"at least {_text(value[0])}" if fact < value[0] else f"at most {_text(value[1])}"
    return None


def _run(evaluate, facts: dict, envelope: dict, evaluation_date: str, bank: dict | None) -> dict:
    """evaluate with the bank facts; a plain three-argument evaluator still works without a profile."""
    return evaluate(facts, envelope, evaluation_date) if bank is None else evaluate(facts, envelope, evaluation_date, bank)


class _Explainer:
    def __init__(self, registry: dict, evaluate, trusted: dict, envelope: dict, evaluation_date: str,
                 bank: dict | None = None):
        self.fields = fact_fields(registry)
        self.evaluate = evaluate
        self.trusted = trusted
        self.date = evaluation_date
        self.bank = bank
        self.bank_missing: list[str] = []  # bank fields any sub-evaluation needed and did not get
        # Sub-rules are evaluated in the compact envelope form with the scheme's reference date,
        # so derived age is computed exactly as in the full evaluation.
        self.context = {key: envelope[key] for key in ("fact_schema_version", "reference_date") if key in envelope}

    def label(self, name: str) -> str:
        metadata = self.fields.get(name, {})
        text = metadata.get("label", name)
        if "{document}" in text:
            text = text.replace("{document}", name.partition(".")[2].replace("_", " "))
        return text

    def classification(self, name: str) -> str:
        return self.fields.get(name, {}).get("classification", "unknown")

    def run(self, node) -> dict:
        result = _run(self.evaluate, self.trusted, {**self.context, "rule": node}, self.date, self.bank)
        for name in result.get("bank_profile_missing", []):
            if name not in self.bank_missing:
                self.bank_missing.append(name)
        return result

    # ---- blockers ----------------------------------------------------------------------------

    def blocker(self, leaf: dict, negated: bool) -> dict:
        name, op = leaf["field"], leaf["op"]
        classification = self.classification(name)
        label, fact = self.label(name), leaf["fact"]
        item = {"field": name, "op": op}
        if "value" in leaf:
            item["value"] = copy.deepcopy(leaf["value"])
        item.update(fact=fact, source=leaf["source"], classification=classification)
        threshold = "threshold" in leaf and is_mul(leaf.get("value"))
        if threshold:
            condition = _threshold_condition(op, leaf, self.label)
        else:
            condition = _condition(op, leaf.get("value")) if op != "is_true" else None
        if negated:
            # The applicant matches an exclusion. Never advise un-matching it.
            item["negated"] = True
            item["kind"] = "cannot_change" if classification == "immutable" else "requirement_not_met"
            item["requirement"] = (
                f"This exclusion applies to you: {label}." if op == "is_true"
                else f"This exclusion applies to you: {label} is {condition} (you have {_text(fact)}).")
            return item

        item["kind"] = KIND_BY_CLASS.get(classification, "requirement_not_met")
        item["requirement"] = (
            f"{label}: required; you have {_text(fact)}." if op == "is_true"
            else f"{label} must be {condition}; you have {_text(fact)}.")
        if threshold:
            item["threshold"] = leaf["threshold"]
        if item["kind"] == "fix":
            boundary = condition if threshold else _boundary(op, leaf.get("value"), fact)
            if boundary is not None:
                item["boundary"] = boundary
                item["advice"] = f"{label} must be {boundary}; you have {_text(fact)}."
            elif op == "is_true":
                item["advice"] = f"Arrange this, then provide it again: {label}."
            elif op == "issued_within":
                item["advice"] = f"Get a newer document: {label} must be {condition}."
            else:
                item["advice"] = f"{label} must be {condition}."
        return item

    def explain_false(self, node) -> tuple[list[dict], list[str]]:
        """Blockers and still-missing facts for a node that evaluates to not_eligible."""
        if node.keys() in _LEAF_KEYS:
            return [self.blocker(self.run(node)["decided_by"][0], negated=False)], []
        if node.keys() == {"not"}:
            # The child holds: each leaf that made it hold is an exclusion that applies.
            evidence = self.run(node["not"])["decided_by"]
            return [self.blocker(leaf, negated=not leaf.get("negated", False)) for leaf in evidence], []
        group = "all" if "all" in node else "any"
        branches = []
        for child in node[group]:
            if not isinstance(child, dict) or child.keys() in _NOTE_KEYS:
                continue
            result = self.run(child)
            if result["verdict"] == "not_eligible":
                branches.append(self.explain_false(child))
            elif group == "all" and result["verdict"] == "insufficient_data":
                branches.append(([], list(result["missing"])))
        if group == "all":
            return ([item for blockers, _ in branches for item in blockers],
                    [name for _, missing in branches for name in missing])
        # any: one branch is enough. A branch the applicant can fully fix comes first, then the
        # fewest blockers, then rule order.
        chosen = min(
            range(len(branches)),
            key=lambda index: (not all(item["kind"] == "fix" for item in branches[index][0]),
                               len(branches[index][0]), index),
        )
        return branches[chosen]

    # ---- provide -------------------------------------------------------------------------------

    def provide(self, names: list[str], removed: dict[str, str]) -> list[dict]:
        items = []
        for name in dict.fromkeys(names):
            label = self.label(name)
            item = {"field": name, "label": label, "classification": self.classification(name)}
            if name in removed:
                metadata = self.fields.get(name, {})
                needs = []
                if "min_source" in metadata:
                    needs.append(f"from a {metadata['min_source']} or stronger source")
                if "max_age_days" in metadata:
                    needs.append(f"dated within {metadata['max_age_days']} days of the evaluation date")
                item["message"] = f"Provide {label} again, {' and '.join(needs)}."
                item["provenance_note"] = removed[name]
            else:
                item["message"] = f"Provide {label}."
            items.append(item)
        return items

    def bank_items(self, names: list[str], bank_notes: list[str]) -> list[dict]:
        """What the bank's profile must carry. Never advice to the applicant, never a blocker."""
        items = []
        for name in dict.fromkeys(names):
            metadata = self.fields.get(name, {})
            message = f"Send {self.label(name)} in bank_profile.facts"
            if "max_age_days" in metadata:
                message += f", with bank_profile.as_of within {metadata['max_age_days']} days of the evaluation date"
            item = {"field": name, "label": self.label(name), "message": message + "."}
            stale = [note for note in bank_notes if note.startswith(f"{name}:")]
            if stale:
                item["bank_profile_note"] = stale[0]
            items.append(item)
        return items


def path_to_eligible(
    facts: dict, envelope: dict, evaluation_date: str, registry: dict,
    *, provenance: dict | None = None, other_rules=(), evaluator=None, bank_profile: dict | None = None,
) -> dict:
    """Explain what would honestly change the verdict. Never mutates its arguments.

    other_rules: (scheme_id, version, envelope) triples evaluated on the same trusted facts.
    Raises InvalidApplicantInput / InvalidProvenance / UnsupportedRuleError for the main rule,
    exactly as evaluation would. evaluator: optional, e.g. one that pins each rule to its own
    registry snapshot; by default every rule is evaluated against registry.
    """
    evaluate = build_evaluator(registry) if evaluator is None else evaluator
    trusted, notes = apply_provenance(facts, provenance, registry, evaluation_date)
    bank, bank_notes = check_bank_profile(bank_profile, registry, evaluation_date)
    result = _run(evaluate, trusted, envelope, evaluation_date, bank)
    echoed = {} if bank_profile is None else {"bank_profile": echo(bank_profile)}
    if result["verdict"] == "eligible":
        return {"eligible": True, **echoed}

    # apply_provenance writes one note per removed fact, in facts order.
    removed = dict(zip([name for name in facts if name not in trusted], notes))
    explainer = _Explainer(registry, evaluate, trusted, envelope, evaluation_date, bank)
    answer = {"eligible": False, "verdict": result["verdict"], "blockers": [], "provide": []}
    missing = list(result["missing"])
    closed = [item for item in result["decided_by"] if "reason" in item]
    if closed:
        answer["scheme_not_open"] = dict(closed[0])
    elif result["verdict"] == "not_eligible":
        answer["blockers"], extra = explainer.explain_false(envelope["rule"])
        missing += extra
    answer["provide"] = explainer.provide(missing, removed)
    bank_missing = list(dict.fromkeys(result.get("bank_profile_missing", []) + explainer.bank_missing))
    if bank_missing:
        answer["bank_profile_missing"] = explainer.bank_items(bank_missing, bank_notes)
    info = notes + bank_notes + list(result["info"])

    ranked, skipped = [], []
    for scheme_id, version, other in other_rules:
        try:
            ranked.append(_other_scheme(scheme_id, version, other, registry, evaluate, trusted, removed,
                                        evaluation_date, bank, bank_notes))
        except FactSchemaVersionUnavailable as exc:
            skipped.append({"scheme_id": scheme_id, "version": version, "reason": "recompile",
                            "message": recompile_message(scheme_id, exc.rule_version, exc.registry_version)})
        except UnsupportedRuleError:
            skipped.append({"scheme_id": scheme_id, "version": version, "reason": "unsupported",
                            "message": f"Scheme {scheme_id} version {version} could not be checked."})
    ranked.sort(key=_rank)
    skipped.sort(key=lambda item: (item["scheme_id"], item["version"]))
    answer["other_schemes"] = {"ranked": ranked, "skipped": skipped}
    answer["info"] = info
    answer.update(echoed)
    return answer


def _other_scheme(scheme_id: str, version, envelope: dict, registry: dict, evaluate, trusted: dict,
                  removed: dict[str, str], evaluation_date: str, bank: dict | None = None,
                  bank_notes: list[str] = ()) -> dict:
    """One other scheme, explained exactly as it would be if it were the main scheme.

    Raises UnsupportedRuleError (or FactSchemaVersionUnavailable) when the rule cannot be checked.
    """
    result = _run(evaluate, trusted, envelope, evaluation_date, bank)
    explainer = _Explainer(registry, evaluate, trusted, envelope, evaluation_date, bank)
    entry = {"scheme_id": scheme_id, "version": version, "verdict": result["verdict"], "blockers": []}
    missing = list(result["missing"])
    closed = [item for item in result["decided_by"] if "reason" in item]
    if closed:
        entry["scheme_not_open"] = dict(closed[0])
    elif result["verdict"] == "not_eligible":
        entry["blockers"], extra = explainer.explain_false(envelope["rule"])
        missing += extra
    entry["provide"] = explainer.provide(missing, removed)
    bank_missing = list(dict.fromkeys(result.get("bank_profile_missing", []) + explainer.bank_missing))
    if bank_missing:
        entry["bank_profile_missing"] = explainer.bank_items(bank_missing, list(bank_notes))
    return entry


_TIER = {"eligible": 0, "insufficient_data": 1, "not_eligible": 2}


def _rank(entry: dict) -> tuple:
    """Eligible, then insufficient_data, then not_eligible; a scheme not open yet comes last.

    Within a tier, as in explain_false: every blocker a fix first, then fewest blockers; then
    fewest facts to provide, then scheme id and version.
    """
    blockers = entry["blockers"]
    tier = 3 if "scheme_not_open" in entry else _TIER[entry["verdict"]]
    return (tier, not all(item["kind"] == "fix" for item in blockers), len(blockers), len(entry["provide"]),
            entry["scheme_id"], entry["version"])
