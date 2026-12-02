# Planted-error rules

Each file is a copy of [`rules/FIN-04.json`](../../rules/FIN-04.json) (APY) with exactly one deliberate error. Everything else is unchanged. A working verifier should flag each file, using the check listed for it.

| File | Planted error | Check that should catch it |
|---|---|---|
| `C1_threshold.json` | Age `between` value changed from `[18, 40]` to `[18, 45]`. The number 45 does not appear in the source sentence. | Number grounding |
| `C2_direction.json` | Age `between [18, 40]` split into `age gte 18` and `age lt 40`. The minimum is kept correctly, but the source says "maximum age is 40 years", which means `lte 40`, not `lt 40`. | Direction |
| `C3_coverage.json` | The whole `not` node for `income_tax_payer_ever` is deleted, so no node covers the income-tax-payer exclusion sentence. | Coverage |
| `C4_schema.json` | Field `income_tax_payer_ever` renamed to `itr_filed`, which is not defined in `contracts/registry.json`. | Schema |
| `C5_sanity.json` | Added `age lt 18` (with the same age source sentence) to the `all` list. Together with `age between [18, 40]`, no one can pass. | Sanity (unsatisfiable rule) |
| `C6_inverted.json` | The `not` wrapper around `income_tax_payer_ever is_true` is removed, so the rule now requires applicants to be income-tax payers. The leaf still cites the exclusion sentence, but with the wrong polarity. | Coverage (wrong polarity) |
