# DMN parity checklist (manual)

Checks by hand that the exported DMN table for APY gives the same verdicts as Dishari. For the
automated version against Camunda 7 in Docker, see "DMN export" in the README
(`scripts/dmn_parity.py`).
`dmn.env` sets `enforceHistoryTimeToLive=false` (via `SPRING_APPLICATION_JSON`) so the throwaway test engine accepts the exported DMN, which declares no history time to live.

## Registry used

The live registry (v3) gives `income_tax_payer_ever` provenance rules (`min_source: bank_record`,
`max_age_days: 365`). DMN cannot express those, so exporting APY against the live registry is
refused with 422. `scripts/dmn_parity.py` therefore uses the fixed registry
`tests/fixtures/registry_dmn.json` (the live registry without provenance rules) for both the DMN
table and Dishari's verdicts, as `tests/test_dmn.py` and `tests/test_dmn_parity.py` do. Use the
same fixture for the steps below.

## Steps

1. Start the production API, compile `fin-04` and approve version 1 (see README).
2. Export it offline against the fixture registry (`GET /schemes/fin-04/1/dmn` uses the live
   registry and returns 422 naming the `income_tax_payer_ever` provenance rules):

   `python -c "import json; from dishari.dmn import to_dmn; print(to_dmn(json.load(open('rules/FIN-04.json', encoding='utf-8')), json.load(open('tests/fixtures/registry_dmn.json', encoding='utf-8'))), end='')" > apy-v1.dmn`
3. Open `apy-v1.dmn` in Camunda Modeler. Check:
   - [ ] the decision table opens, with hit policy **F** (First);
   - [ ] the inputs are `income_tax_payer_ever`, `indian_citizen`, `has_savings_bank_account` and `age`;
   - [ ] row 1 is the exclusion (`income_tax_payer_ever` = `true` → `"not_eligible"`);
   - [ ] row 2 is eligible, with `age` = `[18..40]`;
   - [ ] row 3 is `"insufficient_data"`, with each cell also accepting `null` (e.g. `[18..40], null`);
   - [ ] the last row is the catch-all `"not_eligible"`;
   - [ ] every row's annotation shows its source clause.
4. In the Modeler's DMN simulator (or the Camunda Platform evaluate endpoint), run the four
   applicants below. **age is an input, not dob**: compute it yourself in whole years at the
   evaluation date (2026-12-02), as Dishari does.
5. Run the same facts through Dishari. `POST /evaluate` uses the live registry, so send
   `income_tax_payer_ever` with provenance from a `bank_record` dated within 365 days; without it
   the fact is not trusted and the verdict is `insufficient_data`:

   ```powershell
   curl.exe -s -X POST http://127.0.0.1:8000/evaluate -H "Content-Type: application/json" `
     -d '{\"scheme_id\":\"fin-04\",\"evaluation_date\":\"2026-12-02\",\"facts\":{\"dob\":\"1996-04-12\",\"indian_citizen\":true,\"has_savings_bank_account\":true,\"income_tax_payer_ever\":false},\"provenance\":{\"income_tax_payer_ever\":{\"source\":\"bank_record\",\"as_of\":\"2026-11-01\"}}}'
   ```

6. Fill in the table. Every row should match.

## Applicants (evaluation date 2026-12-02)

| # | Case | dob (Dishari) | age (DMN) | indian_citizen | has_savings_bank_account | income_tax_payer_ever | Expected |
|---|------|---------------|-----------|----------------|--------------------------|-----------------------|----------|
| 1 | Eligible | 1996-04-12 | 30 | true | true | false | eligible |
| 2 | Too old | 1985-12-01 | 41 | true | true | false | not_eligible |
| 3 | Income-tax payer | 2001-01-15 | 25 | true | true | true | not_eligible |
| 4 | Account fact missing | 1996-04-12 | 30 | true | *(missing / null)* | false | insufficient_data |

## Results

Tester: ______________  Date: ______________  Modeler version: ______________  Rule version: ______

| # | Case | DMN simulator verdict | DMN row that fired | POST /evaluate verdict | Match? | Notes |
|---|------|-----------------------|--------------------|------------------------|--------|-------|
| 1 | Eligible | | | | | |
| 2 | Too old | | | | | |
| 3 | Income-tax payer | | | | | |
| 4 | Account fact missing | | | | | |

## Missing facts

The table is three-valued like Dishari. Pass a missing fact as null (leave the input empty in
the simulator). A false fact still decides (too old with the account fact missing is
`not_eligible`). Otherwise the table answers `insufficient_data`, the same verdict
`POST /evaluate` gives (applicant 4).

Rules DMN cannot express faithfully return 422 with the list of reasons: computed (book
pre-pass) fields, fields with provenance rules, `needs_human_review` nodes, discretion and
preference notes, `issued_within`, and validity windows.
