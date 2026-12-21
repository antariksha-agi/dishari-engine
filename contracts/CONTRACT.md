# Dishari shared contract — sections 4 and 5

Copied from the team briefs (shared contract, identical in all four). Changes need all four in the group chat.
`registry.json` and `rule.schema.json` are owned by Aanya (with Arav for the schema). Until they exist, this file is the source of truth.

## 4. Rule envelope — what the compiler produces

Every compiled scheme is one JSON object in this shape. The `rule` field is a tree of nodes.

```json
{
  "scheme_id": "wb-post-matric-sc",
  "version": 1,
  "source_hash": "sha256:<hash of the normalised source text>",
  "fact_schema_version": "1",
  "compiled_with": {"model": "<model name>", "prompt_version": "p3"},
  "reference_date": null,
  "valid_from": null, "valid_to": null,
  "conversions": [],
  "rule": {
    "all": [
      {"field": "state_of_residence", "op": "eq", "value": "WB",
       "source": "Applicant must be a permanent resident of West Bengal"},
      {"field": "social_category", "op": "in", "value": ["SC", "ST"],
       "source": "belonging to SC/ST category"},
      {"any": [
        {"field": "annual_family_income", "op": "lte", "value": 250000,
         "source": "annual family income not exceeding Rs. 2,50,000"},
        {"field": "parent_occupation", "op": "eq", "value": "agriculture",
         "source": "Students whose parents are engaged in agriculture may be considered irrespective of the income limit"}
      ]}
    ]
  }
}
```

- `reference_date`: the date for age calculations if the text gives one.
- `conversions`: records unit changes, e.g. `{"from": 10000, "to": 120000, "kind": "monthly_to_annual"}`.
- Metadata (`scheme_id`, `valid_from`, `valid_to`, `source_hash`, `compiled_with`) is filled by code, never by the model. `source_hash` is the sha256 of the normalised source text, not the PDF hash in `sources/index.csv`.
- `compiled_with` is `{"model", "prompt_version"}` for a compiled rule, or `{"author": "<officer>", "method": "officer"}` (optionally with `"based_on_version": <n>`, the revision the officer started from) for an officer-authored revision (`POST /schemes/{id}/revisions`). The author of a revision cannot approve it. An officer revision may also carry `"attestations"`: `[{"leaf_path", "reason_code", "evidence", "justification", "attested_by"}, ...]`, the verifier review reasons its author attested (`boundary_unconfirmed`, `field_unit` or `number_grounding` only, with evidence quoted verbatim from the source). They are stamped by the server from the request and the officer key, so they are part of the stored rule and its hash.

### Node types

There is **no `"type"` key**. A node's kind is given by which key it has. `source` is always a **plain string**: the exact sentence from the text.

| Node | Shape | Meaning |
|---|---|---|
| Combinators | `{"all": [..]}` `{"any": [..]}` `{"not": node}` | AND, OR, NOT; nest freely. `not` takes a single node, not a list |
| Leaf | `{"field", "op", "value", "source"}` | One condition. `source` is the exact sentence it came from — always required |
| Numeric ops | `lt, lte, gt, gte, between` | `between` takes `[low, high]`, both inclusive. "below" is `lt`; "not exceeding" is `lte` |
| Threshold | `{"mul": [coef, bank_field]}` as the `value` of `lt, lte, gt, gte` only | The one arithmetic form: a limit written as a share of a bank figure ("not more than 15 per cent of its capital funds" is `{"mul": [0.15, "capital_funds_inr"]}`). `0 < coef <= 1`, at most 4 decimal places; `bank_field` has `"scope": "bank"` and the leaf field's unit. Computed with exact decimals, never rounded |
| Set ops | `in, not_in, eq` | Values must be allowed values of the field in the registry |
| Flag op | `is_true` | No `value` key. For booleans such as `bpl` |
| Time op | `issued_within` | Field `issued_on.<document>`; value is months, counted back from `evaluation_date` |
| Non-gating | `{"preference": text, "source"}` | Shown as information. Never affects the verdict |
| Authority | `{"discretion": text, "source"}` | Always evaluates to unknown: "decided by the issuing authority" |
| Escape | `{"needs_human_review": reason, "source"}` | The rule can never go live while this node exists |

- An exclusion ("income-tax payers are not eligible") is a `not` node around the condition. Never a comment, never a made-up field.
- A concept with no registry field compiles to `needs_human_review`.
- A threshold needs the bank fact from an inline `bank_profile` (below). Without one, or with one older than the field's `max_age_days`, the leaf is **unknown** and the result lists the field in `bank_profile_missing`, never in `missing`. Evidence for a decided threshold carries `"threshold"`: coef x the bank fact as exact decimal text (`"1500000"`). DMN export refuses a rule with a threshold.

## 5. Fact registry — the only field names anyone may use

The compiler may only write these names; the form only asks for these names; `evaluate()` only reads these names. A missing field in a facts object means **unknown**, never zero or false.

| Field | Type and unit | Class |
|---|---|---|
| `dob` | date, YYYY-MM-DD | immutable |
| `age` | integer, years — **derived** from `dob` at `reference_date` (or `evaluation_date`); never supplied in facts | immutable |
| `gender` | enum: male, female, transgender | immutable |
| `social_category` | enum: GEN, EWS, OBC, SC, ST | immutable |
| `disability_percent` | integer 0–100 | immutable |
| `state_of_residence` | two-letter state code, e.g. WB | not_suggestible |
| `area_type` | enum: rural, urban | not_suggestible |
| `annual_family_income` | integer, rupees per year | not_suggestible |
| `annual_individual_income` | integer, rupees per year | not_suggestible |
| `bpl` | boolean | not_suggestible |
| `education_level` | ordered enum: below_8, class_8, class_10, class_12, diploma, ug, pg, phd | not_suggestible |
| `marks_percent` | decimal, percent in latest qualifying exam | not_suggestible |
| `occupation`, `parent_occupation` | enum (start: agriculture, labour, self_employed, salaried, student, unemployed, other) | not_suggestible |
| `land_holding_acres` | decimal, acres | not_suggestible |
| `enterprise_status` | enum: new, existing — credit schemes | not_suggestible |
| `project_cost` | integer, rupees — credit schemes | not_suggestible |
| `sector` | enum: manufacturing, service, trading, agri_allied — credit schemes | not_suggestible |
| `prior_govt_subsidy` | boolean: already availed a government subsidy — credit schemes | not_suggestible |
| `family_member_benefited` | boolean: someone in the family already benefited — credit schemes | not_suggestible |
| `loan_amount_requested` | integer, rupees — credit schemes | not_suggestible |
| `indian_citizen` | boolean — **v2, proposed 29 Nov** (APY, PMJJBY, PMSBY) | immutable |
| `income_tax_payer_ever` | boolean: is or has been an income-tax payer — **v2, proposed** | not_suggestible |
| `has_savings_bank_account` | boolean: a bank or Post Office savings account counts — **v2, proposed** | actionable |
| `borrower_type` | enum: individual, joint, shg, jlg, fpo, cooperative, company, other (customer master) | not_suggestible |
| `land_tenure` | enum: owner, tenant, oral_lessee, sharecropper, none (loan application) | not_suggestible |
| `livelihood_activity` | enum: crop, animal_husbandry, dairy, fisheries, beekeeping, other (activity code on the loan account) | not_suggestible |
| `same_scheme_loan_availed` | boolean: an earlier or current loan under the same scheme, at this bank only | not_suggestible |
| `same_scheme_tranches_repaid` | integer, count: loans or tranches under the same scheme fully repaid | not_suggestible |
| `has_npa_or_written_off_account` | boolean: any loan account here is an NPA or written off | not_suggestible |
| `holds.<document>` | boolean | actionable |
| `issued_on.<document>` | date, YYYY-MM-DD | actionable |

The six fields from `borrower_type` on were added without a version bump: registry version stays `"3"`, so rules already stored keep working.

`value_words.json` lists the phrases that name each yes/no field and the synonyms of each category value. The verifier's `value_mismatch` check reads it; add wording there, not in `field_keywords.json`, which column mapping also uses.

### Bank profile facts

A field with `"scope": "bank"` is a fact about the bank, not an applicant or an account. It is never a leaf's `field`, a fact in `facts`, provenance, or a book column; it appears only inside a threshold. Registry version stays `"3"`.

| Field | Type and unit | Max age |
|---|---|---|
| `capital_funds_inr` | integer, rupees: Tier I plus Tier II capital at the latest balance sheet date | 456 days |

Callers send it per request (`/evaluate`, `/path-to-eligible`, `/compare`, `/compare/cross-issuer`, and `/batch` as a JSON body `{"book": "<csv>", "bank_profile": ...}` or, with a mapping, `{"files": ..., "bank_profile": ...}`):

```json
{"as_of": "2026-03-31", "source": "Audited balance sheet 2025-26", "facts": {"capital_funds_inr": 10000000}}
```

`as_of` is not after the evaluation date; `source` is free text (at most 200 characters). The profile is echoed in every result and batch report (`X-Dishari-Bank-Profile` header for CSV). Stored evaluations hash it with the facts (prefix `dishari-facts-with-bank-profile-v1`) and keep `bank_as_of`; a replay needs the same profile. A batch whose rule compares a book-level total with a bank share also reports a partial-book warning: totals cover the upload only.

Documents for v1: `income_certificate`, `caste_certificate`, `domicile_certificate`, `disability_certificate`, `ration_card`.
