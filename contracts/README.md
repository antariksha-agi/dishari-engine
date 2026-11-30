# Dishari Phase 1 contracts

This is the v1 implementation proposed for team review against sections 4–6 of the Dishari shared contract draft v0. The local checkout had no commits, tracked files, configured remote, or approval record. Confirm the status of the shared contract with all four team members before freezing it.

## Registry and rule use

- The registry maps the 21 base field names to type, classification, form label, and applicable constraints or units. The education tokens are ordered from lowest to highest attainment.
- Document fields use a namespace, a dot, and a name from the five-document list. `holds.<document>` is a boolean and `issued_on.<document>` is a date. Both are actionable. For form labels, substitute the human-readable document name for `{document}`.
- Missing applicant facts mean UNKNOWN. Registry metadata marks `age` as rule-addressable and derived exclusively from `dob`, using the rule's `reference_date` when present or the `evaluation_date` otherwise. The future applicant validator must reject explicitly supplied `age` and unregistered names.
- Use a Draft 2020-12 validator with date format checking enabled. The rule schema validates recursive node structure, required metadata, field membership, operator-to-field compatibility, and operand shape. The tests check the schema's field list and operand constraints against the registry.
- `preference` contributes information only. `discretion` contributes the authority note and evaluates to UNKNOWN. `needs_human_review` is structurally valid at any depth. The future verifier must quarantine an envelope containing it, and the future evaluator must raise if it encounters it.
- The scholarship example preserves the draft's literal source hash and model placeholders. Before production use, verification must check the digest against the normalised source text and confirm that each rule source is grounded in the official document. Checks for lower/upper bound order, chronological validity windows, and conversion correctness belong to later verification.
- The facts fixture and three output fixtures reproduce section 6, including the shortened source sentence in the eligible output. Phase 1 tests compare those fixtures with the draft. Later evaluator tests must check the outputs with their corresponding applicant inputs and confirm how source excerpts are handled. The four handwritten envelopes and their applicant cases were absent from this checkout.

## Decisions awaiting approval

| Topic | Current proposal | Review |
|---|---|---|
| Registry representation | Key base fields by their exact names. Store a document list, two namespace definitions, and explicit derived-age and missing-fact metadata. | All four. Debalina should confirm the labels, units, namespace label templates, and enum ordering for forms. |
| Occupation values | Use the seven starting values from the draft for both occupation fields. | All four to confirm the specification meeting outcome. |
| Proposed v2 fields | Keep `indian_citizen`, `income_tax_payer_ever`, and `has_savings_bank_account` out of v1. | All four to confirm whether a v2 bump was approved. |
| Empty combinators | Reject empty `all` and `any` until their semantics are agreed. | Arav and Antariksha to align verifier and compiler behavior. |
| Ordered education comparisons | Use the registry's tokens for `lt`, `lte`, `gt`, `gte`, and both `between` bounds. Interpret order by registry position at evaluation time. | Arav and Antariksha to confirm token encoding and bound handling. |
| Operator compatibility | Use numeric thresholds for the numeric fields, including fractional thresholds against integer facts. Allow equality and membership on all fields with registry-compatible operands, including bools and dates. Allow empty and duplicate membership lists structurally pending agreement. Use nonnegative integer months for `issued_within`. | Arav and Antariksha to confirm the compatibility rules and membership constraints. |
| State codes | Require two uppercase ASCII letters. | Confirm casing and whether a canonical state/UT code list is required. |
| Envelope constraints | Require all listed metadata, with nullable dates. Close envelope, node, compiler metadata, and conversion objects to undeclared keys. Require nonempty text where specified, a nonempty `sha256:` payload, and numeric conversion operands. Conversion kind names remain open. The schema targets fact schema version `"1"`. | Arav and Antariksha to confirm shape, versioning, and production digest requirements. |
| Repository and fixtures | This checkout contains the Phase 1 proposal. | Antariksha to identify the integration branch and share the handwritten fixtures with Arav and Aanya. |

## Run the contract tests

```powershell
python -m pip install -r requirements-dev.txt
python -m pytest
```
