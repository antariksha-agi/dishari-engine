# sources/

The list of every official document Dishari compiles from. Built from
`Dishari-Primary-Source-Corpus-v1.4.xlsx` (29 Nov 2026). Put this folder at the repo root.

**`index.csv` is the only place to edit.** Everything else here is derived from it or read-only.

## Files

| File | What it is | Who edits |
|---|---|---|
| `index.csv` | One row per document (80 rows, 53 schemes). | Arav |
| `sets.json` | The three demo sets — Gujarat (12), finance (18), welfare (15 active, 3 dropped). Points to `source_id`s. | Nobody without a team decision |
| `pdf/` | The downloaded rule documents, named `<source_id>.pdf`. The NSAP file `WEL-06.pdf` also serves WEL-07, WEL-08 and WEL-09 (same file, same hash). | Arav |
| `text/` | Text extracted from each PDF with `pdftotext -layout`, named `<source_id>.txt`. The compiler reads this; the PDF stays the source of truth. Regenerate, never hand-edit. | Generated |
| `pdf/pointers/`, `pdf/index_pages/` + `snapshots.csv` | Saved scheme pages that are **not** the rule text (myScheme pages, news, district pages, index pages). Evidence of where to look only. Never compiler input, never a label. | Read-only |
| `insurance_consistency.csv` | Arogya Sanjeevani across 10 insurers. Group A = compare; B = version change only. | Read-only |
| `crosscheck/rule_notes.csv` | Hand-written paraphrases of some rules. **Never compiler input. Never a label.** Use only after labels are locked. | Read-only |
| `proposed_fields.csv` | Field ideas for finance and insurance. **Not part of registry v1.** Decide at the spec sitting. | Read-only |

## `index.csv` columns

| Column | Values | Meaning |
|---|---|---|
| `source_id` | `JS-18`, `GJ-10` … | Unique, never reused. Also the file name. |
| `scheme_key` | `standup_india`, `kcc_2026` … | Groups documents that belong to one scheme. Becomes `scheme_id`. |
| `level` | central · state · regulator · lender · insurer | Who issued it. |
| `state_code` | blank · GJ · WB | Blank = applies everywhere. |
| `domain` | credit · subsidy · housing_subsidy · education_loan · pension · insurance · savings · welfare · regulation | |
| `legal_status` | current · future_effective · draft · historical · superseded · unclear | Goes into the rule envelope. Only `current` and `future_effective` can ever be live. |
| `doc_valid_from` / `doc_valid_to` | ISO date or blank | The document's validity window, from the source register. Blank = not stated. Confirm against the PDF before using as `valid_from` / `valid_to`. |
| `use` | see below | What to do with this document. |
| `test_role` | expired_rule · consistency_kcc · consistency_insurance_a · version_change · amendment_demo · superseded_rule · conflicting_sources · date_effective_rule · competitor_reference | Why it is in the corpus besides normal compiling. |
| `sets` | gujarat · finance · welfare, `|`-separated | Which demo sets use it. |
| `label_pool` | yes · no | Can be one of the 30 blind-labelled schemes **today** (see rule below). |
| `expected_language` | en · gu · bn | Gujarat orders are usually in Gujarati. |
| `url` / `url_kind` | official_pdf · official_page · official_index · gov_hosted_copy · mirror · pointer_secondary | `pointer_secondary` means the link only tells you where to look — the rule text must come from the official order. |
| `file_name` | `<source_id>.pdf` | Save web pages with the browser's "Save as PDF". |
| `sha256`, `downloaded_on`, `downloaded_by` | blank now | Fill when the file is saved. `sha256` becomes `source_hash` in the envelope. |
| `*_text`, `*_note` | free text | Copied word for word from the workbook so nothing is lost. |

### `use` values

| Value | Count | Meaning |
|---|---|---|
| `compile_now` | 41 | Saved and ready. **The live registry is compiled from `text/<ID>.txt` of these rows only.** |
| `download_first` | 15 | Located but not saved yet (mostly Gujarat orders). Nothing to compile. |
| `hold` | 9 | Expired, legacy, incomplete, or no rule source. Keep for tests, never publish. |
| `draft_partition` | 2 | Drafts. Compile into a separate draft set for the amendment demo only. |
| `crosscheck_only` | 2 | Read to check interpretations. Do not compile. |
| `version_compare` | 3 | Older versions (2 insurance wordings, old ACABC compendium). Compile only to show version changes. |
| `context_only` | 5 | Background. Do not compile. |
| `drop` | 3 | West Bengal — out of scope for the Gujarat event. |

Rows move from `download_first` to `compile_now` once their file is saved and hashed (see `use_note`).

### `label_pool` rule

`yes` only when all are true: `use = compile_now`; `legal_status` is current or future_effective;
`url_kind` is official_pdf, official_page or gov_hosted_copy; the document is not a listing, index, FAQ or
amendment; and it is not loan-level regulation (PSL). 25 rows qualify today. Rows join the pool when their
file is downloaded and they meet the same rule. The four KCC rows are one scheme — label only one of them.

## Download procedure (Arav)

1. Open `url`. For `pointer_secondary` and every Gujarat row, find the official order instead and note its number and date in `verification_note`.
2. Save as `pdf/<source_id>.pdf`.
3. Fill `sha256`, `downloaded_on` (YYYY-MM-DD) and `downloaded_by`.
4. If the document turns out to be expired or different from the row, change `legal_status` and `use`, and say why in `verification_note`. Never delete a row.

## Check before every commit — `tools/check_sources.py` (write it yourself)

It should fail loudly if any of these break:

- `source_id` values are unique, and every id in `sets.json` exists in `index.csv`.
- Every enum column holds only the values listed above; dates are `YYYY-MM-DD`; `doc_valid_from` ≤ `doc_valid_to`.
- Every `draft` row has `use = draft_partition`; no `compile_now` row is draft, historical or superseded.
- Every row with `sha256` filled has its file in `pdf/`, and the file's hash matches.
- Every file in `pdf/` has a row.

Hints: `csv.DictReader` reads the index; `hashlib.sha256` reads the file in chunks; collect all errors in a list
and exit non-zero at the end instead of stopping at the first one — you want the full list in one run.
