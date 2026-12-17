# Officer console: design plan

Status: stage 1 is built (shell, keys, Rule and Book steps). Circular, Sign-off and Report are placeholders.

The officer console replaces `frontend/`. It stays on React 18 + Vite 5 and uses only the dependencies
`frontend/package.json` already has (`react`, `react-dom`, `@vitejs/plugin-react`, `vite`). There is no
router, no state library and no UI kit, so navigation is the five steps below held in React state. The
old welfare and mock screens (`CheckEligibility`, `FactForm`, `VerdictCard`, `src/mock/`, `MOCK_MODE`)
were deleted in stage 1.

Base URL: `import.meta.env.VITE_API_BASE`, with trailing slashes trimmed. The current client reads
`VITE_API_URL`, so it is renamed. There is no mock mode: if `VITE_API_BASE` is unset, the console shows
one line, "Set VITE_API_BASE to the Dishari API address and rebuild", and makes no requests. The API's
`ALLOWED_ORIGINS` must list the console's origin. CORS allows only `GET`/`POST` and the
`Content-Type` and `X-Admin-Key` headers, which is all the console needs.

Everything below was read from `dishari/api.py` (production app, `create_app()`), plus the modules
named where a response shape is decided elsewhere.

---

## 1. API audit

### Conventions that apply to every route

- **Error body.** Always `{"error": "<message>"}`. The exceptions are noted per route: `/batch` mapping
  422 adds `errors`, and the DMN 409 and 422 add `review_state` or `reasons`. Messages never echo
  submitted values. The console shows the server message under its own direction line (section 2). It
  never shows a bare code.
- **Auth header.** `X-Admin-Key`. Two levels exist:
  - **key**: `require_admin_key`. Either the admin key or any officer's key. 401 "Admin key is missing
    or invalid."; 503 "Admin actions are disabled." when no key at all is configured.
  - **officer**: `require_officer`. An officer's own key only. 401 as above. 403 "The admin key cannot
    author, approve or reject. Use an officer key." 503 "Officer review is disabled." when
    `DISHARI_OFFICER_KEYS` is unset or invalid.
  - The officer's name always comes from the key. An `author`, `reviewer` or `created_by` sent in the
    body must be the same person, or the request gets 422 "The name in the request does not match the
    officer key." The console never sends these fields.
- **Body cap.** 1 MiB on every route except `/batch`, which allows 5 MiB. Over the cap is 413.
- **Always possible.** 422 "Request body must be a valid JSON object." or a field message; 500 "An
  unexpected server error occurred."; 503 "Database is unavailable." (the database failed at startup);
  404 "Route not found."
- **`Cache-Control: no-store`** is set on `/batch`, `/readiness`, `/mappings*`, `/compare*`,
  `/evaluate`, `/path-to-eligible` and `/evaluations/*`. The console adds no caching of its own.

### Routes the console uses

| # | Method, path | Auth | Request | Success response | Error codes |
|---|---|---|---|---|---|
| R1 | `GET /health` | none | n/a | `{"ok": true}` | none (liveness only, not readiness) |
| R2 | `GET /registry` | none | n/a | The effective registry: `version` (`"3"` or `"<base>.<n>"`), `base_version` when extended, and `fields{name: {type, classification, label, format, unit?, ...}}` | 500 registry file invalid · 503 · 500 database |
| R3 | `POST /compile` | **key** | `{name, source_text, scheme_id?}`; `scheme_id` is derived from `name` when omitted | `{envelope, verification}` | 401 · 409 "Source is not approved for compilation." / "Submitted source does not match the approved source." / "Scheme revision already exists. Retry compilation." · 422 · 502 compiler, verifier or source adapter failed, or "Compiled scheme failed persistence validation." · 503 "Compilation dependencies are unavailable." / admin disabled / registry · 504 "Scheme compilation timed out." (60 s) |
| R4 | `GET /schemes` | none | n/a | `[{scheme_id, name, version, status, review_state}]`: every revision, newest version first within each scheme. No envelope, no source text. | 503 · 500 |
| R5 | `GET /schemes/{id}` | none | n/a | **Latest revision only**: `{envelope, verification, source_text, version, review_state, method, author, based_on_version, advisories, attestations?, attested_reasons?, verifier_status?}` | 404 · 422 invalid id · 503 |
| R5b | `GET /schemes/{id}/{v}` | none | n/a | That exact revision: as R5, plus `leaf_quotes {leaf_path: [[start, end], ...]}` (section 3) | 404 · 422 · 503 |
| R6 | `POST /schemes/{id}/revisions` | **officer** | `{envelope, based_on_version?, attestations?: [{leaf_path, reason_code, evidence, justification}]}` | `{envelope, verification}` | 401 · 403 · 404 · 409 "Stored source no longer matches the approved source." / source not approved / duplicate · 422 envelope invalid, attestation refused, or "Officer revision passed verification but cannot be evaluated: <reason>" · 502 · 503 · 504 |
| R7 | `GET /review/queue` | none | n/a | `[{scheme_id, name, version, status, review_state, method, author, based_on_version, advisories, attestations?, attested_reasons?, verifier_status?}]` | 503 · 500 |
| R8 | `POST /schemes/{id}/{v}/approve` | **officer** | `{}` | `{scheme_id, version, reviewer, author, decision: "approved", reason: null, decided_at}` | 401 · 403 · 404 · 409 "Quarantined revisions cannot be approved or rejected." / "Scheme revision already has an officer decision." / "The author of a revision cannot approve it." · 422 · 503 |
| R9 | `POST /schemes/{id}/{v}/reject` | **officer** | `{reason}` | as R8, with `decision: "rejected"` | as R8 (the author-may-not-approve rule is the database's, so the console treats a 409 from it the same way) |
| R10 | `POST /mappings/suggest?role=primary` | none | `text/csv`; only the header and first 20 rows are read | Up to three ranked fields per column, each with reasons and a status (`confident`/`ambiguous`/`unmapped`), plus a draft template (or a draft file for a non-primary role). Never echoes a cell. | 413 (1 MiB) · 415 · 422 bad role or CSV · 503 registry/keywords |
| R11 | `POST /mappings` | **key** | `{template, confirmed_columns: {role: [col, ...]}}` | 201 `{name, source_system, version, created_by, created_at}` | 401 · 409 "A mapping template with this name already exists." · 422 unconfirmed/ambiguous column, missing date format · 503 |
| R12 | `GET /mappings` | none | n/a | `[template summaries]` | 503 |
| R13 | `GET /mappings/{name}` | none | n/a | `{name, source_system, version, created_by, created_at, template}` | 404 · 422 |
| R14 | `GET /mappings/{name}/readiness` | none | n/a | Which approved schemes the template's fields can run, and what the rest need (`dishari/readiness.py`) | 404 · 422 · 503 |
| R15 | `POST /readiness` | none | `text/csv`, header line only | as R14, for a canonical header | 413 · 415 · 422 data rows sent, or a bad header · 503 |
| R16 | `POST /batch?scheme_a&version_a&evaluation_date[&scheme_b&version_b][&format=json\|csv][&mapping]` | none | `text/csv` canonical book; or JSON `{book, bank_profile?}`; or, with `mapping`, `text/csv` export or JSON `{files: {role: csv}, bank_profile?}` | JSON `{summary, rows, errors, provenance_notes, scheme_a, scheme_b?, rule_diff?, mapping?, bank_profile?, bank_profile_notes?, warnings?}`, or CSV with `X-Dishari-Bank-Profile` / `X-Dishari-Warnings` headers. **Nothing is stored.** | 404 scheme or mapping · 409 "…is quarantined by the verifier." / "Mapping template no longer fits the fact registry." / registry recompile · 413 (5 MiB) · 415 · 422 book error `"Row n, column c: …"`, mapping `{error, errors}`, `scheme_b` without `version_b` · 500 "Stored scheme rule is unsupported." · 503 |
| R17 | `GET /schemes/{id}/{v}/dmn` | none | n/a | `application/xml` attachment | 404 · 409 `{error, review_state}` not approved or needs recompile · 422 `{error, reasons}` · 503 |

The `/batch` row shape (`dishari/batch.py:report_rows`) is
`{account_id, verdict_a, verdict_b, changed, decided_by_a, decided_by_b, missing, bank_profile_missing?}`.
Each `decided_by` item is one of the following (`dishari/evaluate.py:_evaluate`, `_evaluate_leaf`):

- **A rule leaf.** A copy of the leaf `{field, op, value?, source}` plus `fact` (the account's value),
  plus `negated: true` under an odd number of `not`s, plus `threshold` (exact decimal text) for a
  `mul` threshold.
- **The validity window.** `{reason: "Scheme is not open on the evaluation date.", evaluation_date,
  valid_from, valid_to}`.

### Routes the console does not use (and why)

- `POST /evaluate`, `POST /path-to-eligible`, `POST /evaluations/{id}/replay`: decisions about one
  applicant. These belong to the welfare flow being removed.
- `POST /compare`, `POST /compare/cross-issuer`: revision or issuer comparison. They could be a later
  "what changes" panel on the Rule screen. They are not part of the five steps.
- `/registry/proposals*`: proposing a new field. The Rule screen tells the officer when a field is
  missing from the registry. Proposing one stays outside the console for now.
- `GET /proof/verify`, `GET /proof/head`: the proof log covers only `/evaluate` decisions. `/batch`
  writes nothing, so the report has no proof entry to cite (see section 2, Report).
- `GET /`: service identity only.

---

## 2. Screens, in order

**Circular → Rule → Sign-off → Book → Report.** A step is reachable only once the previous one has
produced what it needs. The header shows all five, with the current one marked and later ones dimmed
until reachable. The scheme and revision chosen in an earlier step carry forward in memory.

Error and empty copy is written as an instruction. The server's own message, which is already
sanitized, appears beneath it in smaller type, so the officer can quote it to the operator.

### Step 1: Circular

Purpose: paste the circular's text, compile it, and see what the verifier said.

- **Routes:** R4 `GET /schemes` to pick an existing scheme or start a new one; R5 to prefill its
  stored `source_text`; R3 `POST /compile`.
- **Key:** key level (admin key or any officer's key).
- **Layout:** scheme name and `scheme_id` fields, then a large text area set in **Literata**. That is
  the only Literata surface besides the circular panes on Rule and Report. The result panel follows:
  `status`, `review_state`, the five checks, `review_reasons`, advisories.
- **Empty:** "Paste the circular exactly as it was approved in the source index. Even a changed line
  break makes it a different text."
- **Direction per outcome:**
  - 401: "Paste a key to compile. Any officer's key or the admin key will do."
  - 409 not approved: "This circular is not cleared for compilation. Ask the source-index owner to
    mark it compile_now."
  - 409 mismatch: "The pasted text differs from the approved copy. Paste it again from the original,
    without edits."
  - 409 duplicate: "Another compile of this scheme finished first. Compile again to get the next
    revision."
  - 502: "The compiler or verifier gave no usable answer. Compile again; if it repeats, give the
    operator the line below."
  - 503 compilation unavailable: "Compilation is off on this server. Ask the operator to start it with
    the compiler."
  - 504: "Compilation ran past 60 seconds. Compile again."
  - Quarantined result: "The verifier held this rule back. Open it on the Rule step and revise the
    points listed." `review_reasons` are listed verbatim. For `not_executable: …`, where
    `verifier_status` is `live`, add: "The verifier accepted it, but the engine cannot run it."
  - Awaiting approval: "Every check passed. A second officer must sign it off." This leads to Rule,
    then Sign-off.

### Step 2: Rule

Purpose: read the latest revision leaf by leaf against the circular, and revise it if needed.

- **Routes:** R5 `GET /schemes/{id}` (the latest revision, which is what `/evaluate` uses; there is no
  fallback); R2 `GET /registry` for field labels and units; R6 to store a revision.
- **Key:** officer key for R6. Reading needs no key.
- **Layout:** two panes. Left: the rule tree, where each leaf shows its field label, operator, value
  (rupees in Indian format) and source quote. Right: the circular in Literata. Clicking a leaf draws
  the trace line to its quote (section 3, section 4). Below the tree: checks, `review_reasons`,
  advisories, `attested_reasons`.
- **Editing:** the officer edits the envelope fetched from R5 and posts it back with
  `based_on_version`. Attestations are offered only for the three attestable codes
  (`boundary_unconfirmed`, `field_unit`, `number_grounding`). Each takes a `leaf_path` from the tree,
  evidence the officer selects in the circular pane, and a justification.
- **Empty:** "Compile a circular first. Its rule appears here."
- **Direction:**
  - Quarantined: "Revise the rule below. It can be signed off only once every check passes or every
    reason is attested."
  - 401: "Paste your officer key to save a revision."
  - 403: "That is the admin key. Paste your own officer key to author a revision."
  - 422 not executable: "The engine cannot run this rule as written. Change the condition named below."
  - 422 attestation: "Fix the attestation named below. Evidence must be copied from the circular."
  - 409 source changed: "The approved circular has changed since this scheme was stored. Compile the
    new text on the Circular step."
  - Field not in R2: "This field is not in the registry. Propose it to the registry owner before using
    it."

### Step 3: Sign-off

Purpose: a second officer approves or rejects the exact revision.

- **Routes:** R7 `GET /review/queue`; R8 approve; R9 reject. R5 is used to show the revision being
  decided.
- **Key:** officer key, and it must not be the author's. The console shows `author` from R7. When the
  key in memory belongs to the author (known only after a 409), it says so and clears the key.
- **Layout:** a queue list with name, version, author and method, then the selected revision's rule
  and circular (the same panes as Rule, read-only). Below them, "Approve" in Passbook green and
  "Reject" in Stamp maroon. Reject needs a reason.
- **Confirmation copy:** "Approval is final. This exact revision becomes the rule the engine uses."
  Rejection is also final: "To try again, compile or revise to make a new revision."
- **Empty:** "Nothing awaits sign-off. Revisions arrive here once they pass every check."
- **Direction:**
  - 401: "Paste an officer key to sign."
  - 403: "That is the admin key. Signing needs an officer's own key."
  - 409 author: "You wrote this revision. Hand over to a second officer and have them paste their
    key."
  - 409 decided: "Another officer has already decided this revision. Refresh the queue."
  - 409 quarantined: "This revision was held back by the verifier. Revise it on the Rule step."
  - 503 review disabled: "Officer sign-off is off on this server. Ask the operator to configure
    officer keys."

### Step 4: Book

Purpose: screen the bank's exported loan book against an approved revision.

- **Routes:** R4, filtered to `review_state == "approved"` and to the pack's schemes (`rbi-11`,
  `rbi-12-a1`), to choose a version of each; `GET /schemes/{id}/{version}` for each chosen revision
  (its `source_hash` and, for the trace, its rule and text); R16 `POST /batch` (JSON
  `{book, bank_profile?}`), once per rule.
- **Key:** none.
- **Scope:** `/batch` also accepts revisions that are awaiting approval or rejected (only quarantined
  ones are refused). The console offers **approved revisions only**, because the report is an
  exception report against a signed-off rule.
- **Inputs:** evaluation date (required); the file is read in the browser and sent only to
  `VITE_API_BASE`; an optional bank profile (`{as_of, source, facts}`), needed when a rule has a
  `mul` threshold. The 5 MiB limit is checked before sending.
- **Mapping flow: out of v1.** The officer uploads the canonical CSV directly. R10-R15 are not used.
- **Output:** verdict counts per rule; the `warnings` array verbatim; one merged flagged table
  (account, rule, verdict as word and colour, clause). Each row opens the Rule step's trace for that
  rule, version and `leaf_path` (or `unknown_paths_a` / `info_a`, see section 3).
- **No proof hash.** `/batch` stores nothing. Each rule shows its revision, `source_hash` and the
  evaluation date instead.
- **Empty:** "Choose a signed-off rule, then drop the bank's export (CSV, up to 5 MB). The file stays
  in this tab and goes only to the Dishari API."
- **Direction:**
  - No approved revisions: "No rule is signed off yet. Finish the Sign-off step first."
  - 413: "This book is over 5 MB. Split it by branch and screen each part. Totals across the whole
    book will then be understated, and the report will say so."
  - 415: "Send the book as CSV."
  - 422 book: "Fix the cell named below in the export and drop it again." The row and column come from
    the message; cell values are never shown.
  - 409 recompile: "This rule was built on an older registry. Compile it again on the Circular step."
  - 500 rule unsupported: "The engine cannot run this stored rule. Tell the operator. Nothing was
    screened."

### Step 5: Report

Page title, exactly: **Exception report - KCC & Agri pack (draft)**

Purpose: a printable list of every flagged account, each traceable to its rule leaf and circular
sentence.

- **Routes:** none of its own for the view. It renders the R16 JSON held in memory. "Download CSV"
  calls R16 again with the same inputs and `format=csv`, so the file is the server's CSV rather than a
  client rebuild. "Download DMN" (optional) is R17 for the same `scheme_id` and `version`.
- **Key:** none.
- **Contents, top to bottom:**
  1. Title; under it, "Analysis, not a decision. Nothing was stored."
  2. Rule: `scheme_id`, version, `review_state`, `source_hash`; evaluation date.
  3. Summary counts from `summary`.
  4. `warnings` (partial-book totals) and `bank_profile_notes`.
  5. Flagged accounts, one row each: account, verdict, clause, missing fields.
  6. Row errors.
  7. Provenance notes.

  Each flagged row expands to show its trace (section 3).
- **Wording rule:** never "certificate", "certified", "compliant" or "compliance" anywhere in the
  console. A build-time check (a `grep -riE 'certif|complian' frontend/src` step in the frontend
  build script, with no new dependency) fails the build if one appears.
- **No proof entry:** `/batch` writes nothing to the proof log, so the report cannot be verified later
  against the server. The footer says: "Draft. To reproduce, screen the same book against <scheme_id>
  v<n> on <evaluation_date>."
- **Empty:** "Screen a book on the Book step. The report appears here."
- **Zero flagged:** "No account was flagged under this rule on this date. The counts above show what
  was screened." This deliberately does not say the book "passes".
- **Print:** `@media print` keeps the title, rule block and table. The trace expands inline as text,
  without the line.

---

## 3. The trace: flagged account → rule leaf → circular sentence

Decided: the API carries the trace. The console does not match leaves by value or search the text
for quotes.

### What the API gives

```
GET /schemes/{id}/{version} = {envelope, verification, source_text, version, review_state, ...,
                               leaf_quotes: {leaf_path: [[start, end], ...]}}
/batch row                  = {account_id, verdict_a, decided_by_a[], missing[], bank_profile_missing?,
                               unknown_paths_a?, info_a?}
/batch leaf item            = {field, op, value?, source, fact, negated?, threshold?, leaf_path}
```

- **The exact revision.** `GET /schemes/{id}/{version}` returns that revision's rule and text, so a
  trace never depends on the revision being the latest.
- **Which leaf decided.** Each `decided_by_a` leaf item carries `leaf_path` in the server's format
  (`"rule.all[1].any[0]"`, as in `dishari/attestation.py:leaf_paths`). Duplicate leaves are no longer
  ambiguous.
- **Unknown and discretion rows.** `insufficient_data` rows carry `unknown_paths_a` (the leaves that
  could not be decided) and `info_a` (the evaluator's notes, including "decided by the issuing
  authority" for a discretion node). A discretion path is shown as "An officer decides" with its quote.
- **Where in the circular.** `leaf_quotes[leaf_path]` lists every `[start, end)` occurrence of that
  leaf's quote in `source_text`. Offsets count code points (Python string indices); the console converts
  them to UTF-16 indices before slicing. All spans are lit; with more than one, the pane says "This
  wording appears N times in the circular." The line is drawn to the first.
- **Validity-window rows** still link to the envelope's `valid_from`/`valid_to`, not to a sentence. The
  console shows the dates and draws no line.
- **The quote is not the sentence.** The console lights exactly the span given and does not widen it.

### Fallbacks

None. If a revision comes without `leaf_quotes`, the circular pane says so and lights nothing. If a
leaf item comes without `leaf_path`, the trace panel says it cannot be traced.

### Arithmetic

A leaf item with `threshold` (a `mul` limit) is shown in rupees, built from the leaf's `value`, the
bank profile sent with the book, `threshold` and `fact`: "15% of bank's capital funds Rs 1,00,00,000 =
Rs 15,00,000 limit; total sanctioned to this borrower group Rs 16,80,000". `threshold` is grouped as
text and never parsed to a float.

---

## 4. Design tokens

```css
:root {
  --slip-white:    #F5F6F3; /* page background */
  --ledger-ink:    #1D2330; /* text, input borders, focus ring base */
  --carbon-blue:   #2F3E9E; /* primary action, links, the trace line, selected leaf */
  --stamp-maroon:  #8A2846; /* not_eligible, reject, direction lines for refusals */
  --passbook-green:#3F6B4E; /* eligible, approve, "every check passed" */
  --rule-grey:     #C9CDD2; /* dividers and table rules only */

  --font-circular: "Literata", Georgia, "Times New Roman", serif;          /* circular text only */
  --font-ui:       "Public Sans", system-ui, "Segoe UI", Roboto, sans-serif;
}
body { font-family: var(--font-ui); font-variant-numeric: tabular-nums; }
.circular { font-family: var(--font-circular); font-variant-numeric: normal; }
```

- **Contrast on Slip white** (computed with WCAG 2 relative luminance): Ledger ink 14.5:1, Carbon blue
  8.4:1, Stamp maroon 7.8:1, Passbook green 5.7:1. All four pass AA for body text. **Rule grey is
  1.5:1.** It is never used for text or for any boundary the officer must see (input edges, the
  focus ring, the selected state). Those use Ledger ink or Carbon blue. Grey is decoration only.
- **Colour is never the only signal.** Verdicts carry their word ("not eligible", "insufficient data")
  as well as their colour.
- **Fonts:** Literata and Public Sans are OFL-licensed. They are self-hosted as `woff2` under
  `frontend/public/fonts/` with `@font-face` and `font-display: swap`. That is a static asset, not an
  npm dependency, and no font CDN is called at runtime. Getting the files is a separate step; until
  then the fallback stacks above apply.
- **Literata appears only** in the Circular text area and the circular pane on Rule, Sign-off and the
  Report trace. Rule leaves, tables, buttons and figures use Public Sans with tabular figures.
- **Rupees:** Indian grouping (₹1,20,000; ₹12,34,56,789) for fields whose registry `unit` is `rupees`
  or `rupees_per_year`, and for `threshold`. `threshold` is exact decimal text
  ("never rounded"), so it is grouped **as a string**: split on `.`, group the integer part
  3-then-2s, and keep the fraction as given. It is never parsed into a float.
  `Intl.NumberFormat("en-IN")` is used only for integer facts, which are exact. Rupee figures are
  right-aligned in tables.
- **Motion:** exactly one animation. On a click on a rule leaf (or a trace row in the report), an SVG
  path from the leaf to its highlighted quote draws in via `stroke-dashoffset`, about 300 ms. There is
  nothing on hover, on load, or on step change. Under `@media (prefers-reduced-motion: reduce)` the line
  appears drawn, with no transition. The highlight itself never animates.

---

## 5. Keys

- **Typed, never configured.** A password-type input in the header ("Officer key"), with a "Clear"
  button. There is no `VITE_*` variable for any key, so a key cannot end up in the build.
- **Memory only.** The key is held in a single closure in the API module (`setKey`/`clearKey`), not in
  React state that devtools or serializers could dump. It is never written to `localStorage`,
  `sessionStorage`, `IndexedDB`, cookies, the URL or the history state. A reload forgets it.
- **Sent only as** the `X-Admin-Key` header, only on R3, R6, R8, R9 and R11, and only to
  `VITE_API_BASE`.
- **Never logged.** No `console.*` call receives request headers or options. Error objects carry status
  and server message only. The build check from section 2 also fails on `localStorage`/
  `sessionStorage` in `frontend/src`.
- **Cleared** on "Clear", on a 401 ("That key was not accepted. Paste it again."), and on a Sign-off
  409 that names the author. It is also cleared when the tab is hidden for more than 15 minutes, so a
  shared desk does not keep a signing key in memory.
- **Who is signed in.** The server reports the key's name only in responses (`author`, `reviewer`,
  `created_by`). The console shows that name after the first keyed response; it never asks for a name.

---

## Open items

Decided:

1. The trace fields in section 3 are the API contract the console is built on.
2. The pack is a fixed list in the console: `rbi-11` and `rbi-12-a1`, labelled "KCC & Agri pack
   (draft)". It is the console's choice, not a product from the source index.
3. The mapping flow (R10-R15) is out of v1. Book takes the canonical CSV.
4. No proof hash anywhere: `/batch` stores nothing. Revision, `source_hash` and evaluation date stand
   in its place.

Still open:

1. Getting the Literata and Public Sans `woff2` files into `frontend/public/fonts/`
   (`Literata-Regular`, `Literata-Italic`, `PublicSans-Regular`, `PublicSans-SemiBold`). Until then the
   fallback stacks apply.
