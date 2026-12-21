# Dishari Engine

Dishari Engine evaluates eligibility for government schemes. The [team source corpus](sources/README.md) documents the official scheme materials. The backend uses a shared fact registry and JSON rule envelopes to represent eligibility conditions and evaluate applicant facts.

Phase 1 provides the registry, rule schema, and examples. The shared contract awaits team approval. Phases 2–4 provide the FastAPI skeleton, development fixture evaluation, and Python registry access. Phases 5–6 complete eligibility evaluation. Phase 7 adds SQLite persistence. Phase 8 connects the API to persistence and defines the compiler, verifier, and source-index integration interfaces.

## Local setup

From the repository root in Windows PowerShell, using Python 3.12:

```powershell
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python -m pip install -r requirements-dev.txt
```

Start the backend from the repository root. The production factory wires the real compiler (Groq), verifier and source-index adapters, so `POST /compile` is enabled.

```powershell
python -m uvicorn dishari.api:create_production_app --factory --host 127.0.0.1 --port 8000
```

For local development with automatic reload:

```powershell
python -m uvicorn dishari.api:create_production_app --factory --reload
```

**Admin actions need a key.** `POST /compile` and the other admin routes (saving mappings, proposing a registry field) accept the `X-Admin-Key` header equal to `DISHARI_ADMIN_KEY` or to any officer key; with neither configured they return 503 (`Admin actions are disabled.`). Their recorded name (`proposed_by` on a registry proposal, `created_by` on a mapping) comes from the key: the officer's name, or `admin` for the admin key. A body name that names someone else returns 422 (so no officer may be named `admin`: that makes `DISHARI_OFFICER_KEYS` invalid). The proposer of a registry field cannot approve it (409). **Review routes need an officer's own key.** `POST /schemes/{id}/revisions`, `POST /schemes/{id}/{version}/approve` and `/reject`, and `POST /registry/proposals/{seq}/approve` and `/reject` take the officer's name from the key that matched in `DISHARI_OFFICER_KEYS` (a JSON object `{"<officer name>": "<key>", ...}`, compared in constant time against every key), never from the body: a body `author` or `reviewer` that names someone else returns 422. The admin key cannot author, approve or reject (403). If `DISHARI_OFFICER_KEYS` is unset or invalid (not a JSON object, empty, a blank name or key, one key under two names, or a key equal to the admin key), review routes return 503 (`Officer review is disabled.`). The author of a revision cannot approve it (409), whichever of their keys they use: names that differ only in case or spacing are one officer. A wrong or missing key returns 401 with one message for every case. Keys are never logged or echoed. Every other route, including `/evaluate`, `/compare`, `/batch`, `/path-to-eligible`, `/review/queue` and `/proof/*`, needs no key. In Swagger, use **Authorize** to send the key. Every accepted compile spends Groq tokens. `dishari.api:app` (no `--factory`) is the same API with compilation disabled: `/compile` returns 503.

Request bodies over 1 MiB (1,048,576 bytes) are refused with 413 before they are read whole. `/batch` keeps its own 5 MiB cap.

| Resource | Local URL |
| --- | --- |
| Backend address | http://127.0.0.1:8000 |
| Health | http://127.0.0.1:8000/health |
| Registry | http://127.0.0.1:8000/registry |
| Swagger UI | http://127.0.0.1:8000/docs |
| OpenAPI JSON | http://127.0.0.1:8000/openapi.json |

## Endpoints

| Endpoint | Current behavior |
| --- | --- |
| `GET /health` | Returns HTTP 200 with `{"ok":true}` for process liveness. Dependency readiness is reported by the affected routes. |
| `GET /registry` | Returns the entire Phase 1 registry as HTTP 200 JSON. |
| `POST /compile` | Validates `name`, `source_text`, and optional `scheme_id`. `scheme_id` must be a lowercase `source_id` from `sources/index.csv` (for example `fin-04`) whose `use` is `compile_now`, and `source_text` must be exactly `sources/text/<ID>.txt`; otherwise 409. Compiles, verifies, and stores the revision before returning `envelope` and `verification`. `create_production_app` enables it; the plain `dishari.api:app` returns 503. |
| `GET /schemes` | With SQLite configured, lists all revisions as `scheme_id`, `name`, `version`, and `status`. An empty catalog returns `[]`. |
| `GET /schemes/{scheme_id}` | Returns `envelope`, `verification`, and `source_text` for the latest stored revision, with `method` (`model` or `officer`), `author` and `based_on_version`. An absent scheme returns 404. |
| `POST /schemes/{scheme_id}/revisions` | Admin key. Body: `envelope` (the rule, optionally an envelope fetched from `GET /schemes/{id}` and edited), `author`, optional `based_on_version`. Stores the next revision of an existing scheme with `compiled_with = {"author", "method": "officer"}` (plus `based_on_version`), verified against the scheme's stored, still-approved source by the same verifier as `/compile`; any failed check, `quote_in_source` or `field_unit` finding quarantines it. A `value_mismatch` finding (a yes/no or category value its own sentence contradicts or never mentions) quarantines a compiled draft, but on an officer revision it is only shown in `advisories`. The author cannot approve it (409); another officer must. 404 for an unknown scheme or base revision, 422 for an invalid envelope. Optional `attestations`: see "Officer attestation" below. |
| `POST /evaluate` | Uses the latest stored live revision, validates registered facts, calls the pure evaluator, and stores the privacy-safe result before returning `verdict`, `decided_by`, `missing`, and `info`. The latest quarantined revision returns 409. |
| `GET /schemes/{scheme_id}/{version}/dmn` | Exports an officer-approved revision as a DMN 1.3 decision table (`application/xml`, downloaded as `<scheme_id>-v<version>.dmn`). Any other review state returns 409 with `review_state`. A rule DMN cannot express faithfully returns 422 with `reasons`. See "DMN export". |

**Officer attestation.** Some review reasons are things the text alone cannot settle. For those, an officer revision can carry `"attestations": [{"leaf_path", "reason_code", "evidence", "justification"}, ...]`. `leaf_path` names one condition of the rule, as the verifier writes it (`rule.all[1].any[0]`). `reason_code` is `boundary_unconfirmed`, `field_unit` or `number_grounding`; any other code returns 422. `evidence` must appear verbatim in the scheme's source text, by the same check as `quote_in_source`, or the request returns 422. An attestation that matches no review reason also returns 422. The verifier runs unchanged. A reason counts as attested only when every condition it concerns is attested with its code. The revision is `live` only if every review reason is attested. Nothing is removed: the stored verification keeps the verifier's `checks` and `review_reasons`, and adds `verifier_status` and `attested_reasons`, which give each reason with its conditions and who attested it, on what evidence and why. The attestations are stamped into `compiled_with.attestations`, with `attested_by` set to the author from the key, so they are part of the stored rule and its `rule_hash`. Like any officer revision, an attested revision needs a different officer to approve it. For a revision with attestations, `GET /schemes/{id}` and `/review/queue` show `attestations`, `attested_reasons` and `verifier_status`. Other revisions are shown as before.

**Bank profile.** A rule may set a limit as a share of a bank figure: `{"mul": [0.15, "capital_funds_inr"]}` as the value of `lt`, `lte`, `gt` or `gte` (15% of capital funds). The bank figure is sent with the request as `bank_profile` (`{"as_of", "source", "facts"}`), never as an applicant fact or a book column. `/batch` takes it in a JSON body `{"book": "<csv>", "bank_profile": {...}}`. Without a profile, or with one older than 456 days, such a limit is `insufficient_data` and the field is listed in `bank_profile_missing`. See [contracts/CONTRACT.md](contracts/CONTRACT.md#bank-profile-facts).

Errors contain one plain-English `error` string. Validation errors can name a field and omit its supplied value. The API validates applicant facts against the registry and keeps raw facts in request memory.

## Development evaluation

**Use fictional applicants.** The bundled `wb-post-matric-sc` envelope is an unverified example. Start the explicit development factory on loopback to try it locally, independently of the production catalog.

```powershell
python -m uvicorn dishari.api:create_development_app --factory --host 127.0.0.1 --port 8000
```

FastAPI loads the bundled envelope by its package-relative path and matches the requested scheme ID. It loads the registry and builds a pure evaluator before evaluating the request. Applicant facts are held in request memory and omitted from logs.

The development route uses the complete evaluator. Its verdicts are `eligible`, `not_eligible`, and `insufficient_data`. Supply the evaluation date explicitly as a calendar date.

Open Swagger at [http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs) and select a named example for `POST /evaluate`, or paste one of the following request bodies.

**Eligible**

```json
{"scheme_id":"wb-post-matric-sc","facts":{"state_of_residence":"WB","social_category":"SC","annual_family_income":200000},"evaluation_date":"2026-11-29"}
```

**Not eligible**

```json
{"scheme_id":"wb-post-matric-sc","facts":{"state_of_residence":"WB","social_category":"OBC"},"evaluation_date":"2026-11-29"}
```

**Insufficient data**

```json
{"scheme_id":"wb-post-matric-sc","facts":{"state_of_residence":"WB","social_category":"SC"},"evaluation_date":"2026-11-29"}
```

Valid fixture requests return HTTP 200 for all three verdicts. The development route returns HTTP 404 for an unknown scheme, 422 for invalid input, and 500 for a missing, malformed, or unsupported rule fixture.

## Phase 4 registry utility

`contracts/registry.json` stores the field and document definitions. Import `dishari.registry` to query them. The loader resolves the file relative to the package and reads a fresh copy on each call. It raises `RegistryLoadError` for a missing, unreadable, or invalid registry.

| Function | Purpose and return value | Usage example |
| --- | --- | --- |
| `load() -> dict` | Returns the complete registry, including units, constraints, and derived-field metadata. | `registry.load()["version"]` gives `"1"`. |
| `is_registered(name: object) -> bool` | Checks exact base and dynamic field names. Unknown and non-string names return `False`. | `registry.is_registered("age")` gives `True`. |
| `field_type(name: str) -> str` | Returns the field's registered type. | `registry.field_type("dob")` gives `"date"`. |
| `allowed_values(name: str) -> list[str] \| None` | Returns the stored finite list in registry order, or `None` when the field has no finite list. | `registry.allowed_values("gender")` gives `["male", "female", "transgender"]`. |
| `class_of(name: str) -> str` | Returns the stored classification. | `registry.class_of("dob")` gives `"immutable"`. |
| `label(name: str) -> str` | Returns the stored base label or the rendered document template. | `registry.label("annual_family_income")` gives `"Annual family income"`. |
| `documents() -> list[str]` | Returns the document identifiers in registry order. | `"ration_card" in registry.documents()` gives `True`. |

The four metadata lookups raise `KeyError` for unknown or non-string names. `None` from `allowed_values()` means the field has no finite list. Other constraints can still apply and are available in `load()`. These return conventions are proposed for team review.

The utility resolves `holds.<document>` and `issued_on.<document>` by looking up the exact namespace and complete document identifier. For example, `holds.income_certificate` is a boolean labelled “Holds income certificate”, and `issued_on.income_certificate` is a date labelled “Date income certificate was issued”. `holds.unknown_certificate` is unregistered. The proposed label convention substitutes the document identifier with underscores replaced by spaces.

Antariksha can use `load()` for compiler prompts and `is_registered()` to check generated field names. Arav can use the metadata lookups in verifier checks. Debalina can keep fetching the original JSON shape from `GET /registry`.

Registry lookups describe fields, including derived fields. For example, `age` is registered and `load()["fields"]["age"]["applicant_supplied"]` is `False`. The evaluator derives age from DOB using the applicable date.

Run the registry and regression tests from the repository root after local setup.

```powershell
python -m pytest tests/test_registry.py -v
python -m pytest -q
```

## Phase 6 complete eligibility evaluator

Arav can import the evaluator directly for verifier checks. The module loads and validates the v1 registry once at import and binds an immutable snapshot to the three-argument function. Registry read failures surface as `RegistryLoadError` when the default evaluator is called. Restart the importing process to refresh its snapshot, or call `build_evaluator(registry.load())` to create an independent evaluator for a specific registry snapshot. FastAPI creates its snapshot outside the evaluator for each evaluation request. The Python evaluator can run independently of the server and database.

```python
from dishari.evaluate import evaluate

result = evaluate(
    facts=applicant_facts,
    envelope=rule_envelope,
    evaluation_date="2026-11-29",
)
```

Compiled envelopes carry the registry version in `fact_schema_version`. `version` is the integer revision of the scheme. Use the shared schema for compiled envelopes before verification. In-memory tests may use a rule-only dictionary, which uses the bound registry's version.

| Operators | Compatible fields | Behavior |
| --- | --- | --- |
| `eq`, `in`, `not_in` | Integer, decimal, enum, boolean, state code, date | Exact equality or membership. Date operands are parsed as calendar dates. Membership takes a list. |
| `lt`, `lte`, `gt`, `gte` | Integer, decimal, ordered enum | Numeric order or registry enum order. `lte` and `gte` include equality. Derived age is an integer. |
| `between` | Integer, decimal, ordered enum | Inclusive pair of bounds in increasing or equal order. Numeric bounds must be finite and respect any applicable registry limits. |
| `is_true` | Boolean, including all five `holds.<document>` fields | Requires a boolean fact and takes no rule value. |
| `issued_within` | Registered `issued_on.<document>` dates | Inclusive issuance window, measured in whole calendar months before `evaluation_date`. |

Facts are validated against the snapshot before rule evaluation. Integer applicant fields require integers, numeric values must be finite, `null` is invalid, and derived `age` cannot be provided directly. Dates must be valid calendar dates in `YYYY-MM-DD` format. The shared schema permits numeric thresholds for integer fields and integral numeric operands for integer equality and membership. Date fields support only the operations in the table.

### Dates and derived age

- **Age** uses completed years on `reference_date` when supplied, or on `evaluation_date` otherwise. A birthday on that date counts. A 29 February birthday advances on 1 March in years without a leap day. Missing DOB is reported as `dob`. A DOB after the evaluation date is invalid. If the applicant was born after the reference date but by the evaluation date, the age condition is UNKNOWN and carries a note. Decisive age evidence contains the calculated age and the original rule source.
- **Certificate validity** subtracts the specified number of calendar months from the evaluation date and clamps the cutoff to the last day of the target month when needed. The cutoff and evaluation date are included. For example, a one-month window ending on 31 March 2024 starts on 29 February. A zero-month window accepts same-day issuance only. Future issuance fails this condition. A month operand must be nonnegative and whole, including JSON numbers such as `6.0`. A window extending before year 1 starts at `0001-01-01`. Possession and issuance date are evaluated independently, including when the applicant says they lack a certificate and supplies its issuance date.
- **Scheme validity** checks inclusive `valid_from` and `valid_to` dates. A null endpoint is open-ended. A reversed range is invalid. The evaluator validates the whole rule tree even when the scheme is closed. For a closed scheme it returns `not_eligible` with the reason, evaluation date, and bounds in `decided_by`. The date item does not use an applicant field. Rule notes are still collected.

### Logic and explanations

Each leaf or group returns true (T), false (F), or unknown (U).

| Left | Right | AND | OR |
| --- | --- | --- | --- |
| T | T | T | T |
| T | F | F | T |
| T | U | U | T |
| F | T | F | T |
| F | F | F | F |
| F | U | F | U |
| U | T | U | T |
| U | F | F | U |
| U | U | U | U |

| Child | NOT |
| --- | --- |
| T | F |
| F | T |
| U | U |

The evaluator walks every branch and rejects malformed rules and human-review nodes even after a decisive result is found. Only unresolved branches contribute missing fields. Duplicate field names are removed in rule order. Preference nodes add their text and any distinct original source as a `Source: …` info entry. They are skipped by AND, OR, and NOT, including groups composed entirely of preferences. A rule with only preferences returns `insufficient_data` with no missing fields. Discretion contributes UNKNOWN and adds `decided by the issuing authority` without inventing a missing fact. Notes from preference and discretion are collected in rule traversal order even when another branch determines the result.

A failed AND uses the first failing child and a successful OR uses the first passing child. A successful AND surfaces winning OR evidence when present, following the scholarship example. Other successful ANDs and failed ORs combine child evidence in rule order. The successful agriculture example keeps the excerpt in the PDF fixture. For NOT, evidence preserves the leaf and its source, and `info` identifies evidence items under effective negation.

The leap-day and month-end conventions, post-reference DOB handling, independent treatment of contradictory certificate facts, preference-only rules, closed-scheme evidence shape, and composite explanations are proposed for team review. The four handwritten team envelopes and their two applicant cases each were unavailable in this checkout. Synthetic engineering fixtures cover the new semantics. SQLite-backed scheme lookup and evaluation are implemented. Production compilation and source verification await the team adapters.

### Group limits (book pre-pass)

Some limits apply to a group of accounts, not to one applicant: KCC Rs 3 lakh per farmer, one benefit per land parcel, borrower-group exposure. These are ordinary registry fields with extra metadata, and rules use a normal leaf on them:

```json
"farmer_total_sanctioned_inr": {"type": "integer", "classification": "mutable", "label": "...",
  "computed_by": "book_prepass", "group_by": "person_key", "reduce": "sum", "of": "sanctioned_limit_inr"}
```

`dishari.prepass.book_prepass(rows, registry)` groups a batch of rows by `group_by` and writes the result into every row. Supported `reduce` kinds are `sum` (numeric field), `count` and `count_distinct` (integer field), and `is_max` (boolean field, numeric `of`). With `is_max`, if more than one row shares the top value, no row in that group gets the field, so each is `insufficient_data` and an officer decides. `group_by` and `of` must be registered base fields that are not computed themselves. Unknown is never zero: if any row in a group lacks a usable `of` value, no row in that group gets the field, so its verdict is `insufficient_data` with the field in `missing`. A row with no `group_by` value gets no value. Any value already in a row is discarded first.

`POST /compare` runs the pre-pass over the submitted rows. `POST /evaluate` sees one applicant, so computed fields are always missing there, and a rule that needs one returns `insufficient_data`. Both routes reject a client-supplied computed field with 422, because a borrower could otherwise send their own total to get past the cap.

`POST /compare/cross-issuer` takes the same body as `/compare` but compares two *different* schemes of one standard product (e.g. `ins-03` and `ins-07`, both Arogya Sanjeevani by the `scheme_key` in `sources/index.csv`). Both revisions must be approved (409 otherwise) and on a supported registry (the same 409 recompile). Different products, or two revisions of one scheme, are refused with 422. Fields that only one rule reads are reported in `fields`, not refused. `clauses` diffs the rules clause by clause against each side's stored source text, with the same classes as `scripts/cross_issuer.py` (`dishari/clauses.py`), and is null with a `clauses_note` when the product has no clause catalog. `latest_version` flags a superseded revision. Nothing is stored.

Use the existing virtual environment to run the core tests and development server.

```powershell
.\.venv\Scripts\Activate.ps1
python -m pytest tests/test_evaluate.py -v
python -m pytest -q
python -m uvicorn dishari.api:create_development_app --factory --host 127.0.0.1 --port 8000
```

## Phase 7 database and applicant privacy

`dishari.db.Database` uses Python's built-in SQLite driver and a local file, as specified in the brief. Initialize it explicitly with `Database().init_db()`. Importing the module and running either existing FastAPI app require no database file or credentials.

| Table | Contents and keys |
| --- | --- |
| `schemes` | Original source and source hash, scheme name, revision, compiled envelope, verification result, status, channel, and compilation timestamp. The primary key is `(scheme_id, version)`. |
| `evaluations` | Explicit evaluation date, salted facts hash, verdict, sanitized decisive evidence, registered missing fields, and creation timestamp. The integer row ID is the primary key. A composite foreign key and index on `(scheme_id, version)` preserve and efficiently retrieve the exact evaluated revision. |

SQLite stores JSON as validated TEXT and reads it back as independent Python objects. Writes use bound parameters and `BEGIN IMMEDIATE`, commit on success, and roll back on failure. Each operation closes its connection and enables foreign keys. SQLite allows one writer at a time with a five-second timeout. The module uses SQLite's default journal configuration and does not enable WAL. Initialization checks the expected table and index definitions, preserves compatible records, and requires an explicit migration for incompatible definitions.

Use an absolute local file URL of the form `sqlite:///C:/path/to/dishari.sqlite3` on Windows or `sqlite:////path/to/dishari.sqlite3` on POSIX. The parent directory must exist. Use forward slashes and percent-encode URL-reserved path characters, such as `%23` for a literal `#` and `%25` for a literal percent sign. The module rejects relative paths, nonlocal paths, query options, fragments, and in-memory databases. Only initialization may create the file. Tests can pass the database URL and facts salt directly.

```powershell
.\.venv\Scripts\Activate.ps1
# Choose an existing private local folder and set DATABASE_URL before initialization.
python -c "from dishari.db import Database; Database().init_db()"
python -m pytest tests/test_db.py -v
python -m pytest -q
```

### Scheme revisions and publication

Call `save_scheme(...)` with a positive integer revision and timezone-qualified ISO 8601 compilation timestamp. Scheme ID, revision, source hash, and fact schema version must agree with the stored envelope and active registry. Revisions are immutable and duplicate writes raise `DuplicateSchemeVersionError`. `get_scheme(id, version)` retrieves a specific revision and `get_scheme(id)` retrieves the latest stored revision. `get_latest_version(id)` returns its version number. These return `None` for a missing record. `list_schemes()` lists all revisions by ID then descending version.

The persistence layer accepts `live` and `quarantined`, with status matching the verification object. Live insertion requires all five named checks to pass in the brief's verifier format, an empty review-reason list, an executable rule without human-review nodes, and explicit `source_use="compile_now"` from a trusted source-index caller. The database does not read the source index or establish provenance. The latest stored revision can be quarantined. Selection policy and channel values still need team agreement. The database stores a nonblank channel as supplied.

### Evaluation records

The production API loads the exact live revision, evaluates the facts in memory, and passes the trusted result to `save_evaluation(id, version, evaluation_date, facts, result)`. The function returns a row ID and uses a UTC creation timestamp unless one is supplied explicitly. `get_evaluation(row_id)` and `list_evaluations(scheme_id=None, version=None)` return privacy-safe records. Lists are ordered by row ID. An absent lookup returns `None`. A missing referenced revision or attempted quarantined evaluation raises a controlled exception. Evaluation history is available only through these internal Python operations.

With the proposed hash convention, `hash_facts()` computes lowercase hex SHA-256 over compact, recursively key-sorted JSON encoded in UTF-8, immediately followed by the UTF-8 bytes of `FACTS_SALT`. JSON retains Unicode, list order, and distinctions such as `1` versus `1.0`. Empty salts, invalid JSON, NaN, and infinities are rejected. Use a strong secret supplied by the process or a secret manager. Salt rotation breaks hash comparability across the rotation. These hashes are pseudonymous and low-entropy facts remain vulnerable if the salt is compromised.

Stored leaf evidence is reconstructed from matching leaves in the saved envelope. It retains the rule field, operator, operand where applicable, and stored source. Closed-window evidence is rebuilt from scheme dates. The raw `fact` property and `info` are omitted. Nested or unrecognized evidence properties are rejected. Missing names must be registered and absent from applicant inputs. SQLite receives only the digest and validated evaluation metadata. Application errors omit facts, secrets, SQL, and internal file paths.

### Isolated manual demonstration

Run this from the repository root with the existing environment. The Python process creates its own temporary file and random salt, and cleans up the temporary directory after connections close. The source and verifier records below are synthetic engineering fixtures.

```powershell
@'
import hashlib
import json
import secrets
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote

from dishari.db import Database
from dishari.evaluate import evaluate

source = "Synthetic engineering rule. Income must not exceed Rs. 2,50,000."
source_hash = "sha256:" + hashlib.sha256(source.encode("utf-8")).hexdigest()
scheme_id = "synthetic-db-demo"
timestamp = "2026-11-29T08:00:00+00:00"
checks = ("schema", "number_grounding", "direction", "coverage", "structural_sanity")
rule = {"field": "annual_family_income", "op": "lte", "value": 250000, "source": source}
envelope = {
    "scheme_id": scheme_id, "version": 1, "source_hash": source_hash,
    "fact_schema_version": "1", "compiled_with": {"model": "synthetic", "prompt_version": "demo"},
    "reference_date": None, "valid_from": None, "valid_to": None, "conversions": [], "rule": rule,
}
with TemporaryDirectory(prefix="dishari-demo-") as directory:
    path = quote((Path(directory) / "demo.sqlite3").as_posix(), safe="/:")
    database = Database(f"sqlite:///{path}", facts_salt=secrets.token_hex(32))
    database.init_db()
    database.save_scheme(
        scheme_id=scheme_id, name="Synthetic DB demo", version=1, source_text=source,
        source_hash=source_hash, envelope=envelope, verification={
            "status": "live",
            "checks": [{"check": name, "passed": True, "detail": "Synthetic demonstration."} for name in checks],
            "review_reasons": [],
        }, status="live", channel="synthetic", compiled_at=timestamp, source_use="compile_now",
    )
    scheme = database.get_scheme(scheme_id, 1)
    facts = {"state_of_residence": "WB", "social_category": "SC", "annual_family_income": 200000}
    result = evaluate(facts, scheme["envelope"], "2026-11-29")
    row_id = database.save_evaluation(scheme_id, 1, "2026-11-29", facts, result)
    print(json.dumps(database.get_evaluation(row_id), indent=2))
'@ | python -
```

## Phase 8 production API integration

The production app initializes SQLite during FastAPI startup. With no valid `DATABASE_URL`, health, registry, and Swagger still work, and database-backed routes return 503. SQLite creates no file during module import. Configure a strong `FACTS_SALT` before evaluating a stored scheme. If storage fails, `POST /evaluate` returns an error and withholds the verdict. All evaluation responses carry `Cache-Control: no-store`. Applicant facts stay in request memory, are never sent to the compiler or verifier, and are omitted from application logs and error bodies. The API returns the caller's evidence as the shared contract specifies. SQLite receives only the hash and privacy-safe record.

### Team adapters and source approval

The team corpus and `sources/index.csv` are checked in. Production compilation still needs Antariksha's compiler, Arav's verifier, and an adapter for the source index. To enable compilation, the deployment factory must pass all three adapters through `dishari.api.create_app(compilation=CompilationAdapters(compiler, verifier, lookup_source))`. Import `CompilationAdapters` from `dishari.compilation`. The intended signatures from the brief are `compile(source_text, scheme_id) -> dict` and `verify(envelope, source_text) -> dict`. Sync and async adapters are supported. Tests use synthetic adapters and isolated SQLite databases.

`lookup_source(scheme_id)` returns `ApprovedSource(scheme_id, use, channel, text_sha256, normalized_sha256)` or `None`. Its deployment adapter must resolve these values from `sources/index.csv` and trusted source artifacts. The API expects lowercase SHA-256 hex digests for the exact submitted UTF-8 text and its normalized text. The normalized digest must match the compiler's `sha256:` envelope digest. The corpus index records a source-file hash. The team needs to agree how that hash maps to the adapter's two text digests before enabling publication. The API checks the submitted text before calling the compiler. Only `compile_now` is accepted. Unknown, held, draft, expired, or altered sources receive 409.

When the request omits the scheme ID, the proposed convention is a lowercase slug derived from the name. Names with no ASCII slug use `scheme-` followed by a 16-character SHA-256 prefix. Either form still requires an approved source lookup. The API proposes the next revision as the latest stored revision plus one, starting at 1. It accepts the compiler's revision 1 placeholder or the proposed revision, then stamps the chosen revision before calling the verifier. A competing insert of the same verified revision returns 409. It never modifies a verified envelope to win a retry. `/schemes` lists all revisions, and detail and evaluation use the latest stored revision. An evaluation in flight is tied to the exact revision selected when it began.

The verifier must report all five checks from the brief in the agreed list format. A completed failed verification stores its quarantined result. A crashed verifier or contradictory live result returns 502 with no row. SQLite also refuses to store a live rule containing a human-review node or a rule the evaluator cannot execute. The API and database enforce these gates without performing the verifier's source-grounding checks themselves.

The 60-second budget covers source lookup, revision lookup, compilation, verification, and the start of database commit. Blocking providers run in a worker thread. A provider can finish after the HTTP request times out, so adapter code must be side-effect-free with respect to SQLite and should set its own network timeouts. Preparation tasks hold no write capability. Before committing, SQLite checks the remaining deadline and rolls back if it has elapsed. Once an atomic commit starts, the API waits for its outcome so it does not return 504 for an already committed revision. An in-progress disk commit can extend response time past the deadline.

### Frontend requests and responses

Use `VITE_API_URL` for the deployment base URL. For a local session the base is `http://127.0.0.1:8000`. Fetch `GET /registry` for exact field definitions and enum order. Use `GET /schemes` for revision summaries and `GET /schemes/{scheme_id}` to inspect the latest rule and verification. Keep quarantined details visible and handle evaluation HTTP 409 for those schemes.

A compilation request has the following shape. Submit official text through the approved administrative path.

```json
{"name":"Example Scheme","source_text":"Exact approved text from the source index.","scheme_id":"example-scheme"}
```

An evaluation request may omit unknown facts. Do not send `null`, a derived age, or an asserted verdict.

```json
{"scheme_id":"example-scheme","facts":{"state_of_residence":"WB","social_category":"SC"},"evaluation_date":"2026-11-29"}
```

```json
{"verdict":"insufficient_data","decided_by":[],"missing":["annual_family_income","parent_occupation"],"info":[]}
```

| HTTP status | Meaning |
| --- | --- |
| 200 | Success, including all three verdicts and compilation with a completed quarantined verification. |
| 401 | `X-Admin-Key` is missing or wrong on `/compile`, `/approve` or `/reject`. |
| 404 | Unknown scheme. |
| 409 | Latest revision is quarantined, compilation source is unapproved or mismatched, or the revision conflicts. |
| 413 | Request body over 1 MiB (over 5 MiB for `/batch`). |
| 422 | Invalid request or applicant facts. For example, `{"error":"Invalid applicant fact: annual_family_income."}`. |
| 500 | Unexpected, persistence, or stored-rule failure. |
| 502 | Compiler, verifier, or source adapter failure or invalid upstream result. |
| 503 | Required service or configuration unavailable, including admin actions when no key is configured and review routes when `DISHARI_OFFICER_KEYS` is unset or invalid. |
| 504 | Compilation timed out. |

### Deployment handoff

Use Python 3.12 and the pinned runtime requirements. Put the SQLite file on a private, writable persistent local disk and set `DATABASE_URL` to that absolute file URL. Inject `FACTS_SALT` and the compiler's `GROQ_API_KEY` using the deployment secret manager. Set `ALLOWED_ORIGINS` to Debalina's exact deployed origins. The backend reads the process environment. The compiler adapter also loads `GROQ_API_KEY` from a repository-root `.env` when one exists; process environment values take precedence.

```powershell
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt -r requirements-dev.txt
# Set DATABASE_URL to the selected persistent local file URL before initialization.
python -c "from dishari.db import Database; Database().init_db()"
python -m uvicorn dishari.api:create_production_app --factory --host 127.0.0.1 --port 8000
```

Open [Swagger](http://127.0.0.1:8000/docs). The production factory enables database-backed routes once configured and wires the real adapters. Set `DISHARI_ADMIN_KEY` and `DISHARI_OFFICER_KEYS` before exposing the server, or compile and officer decisions stay disabled (503). CORS only controls browser origins. Shared-contract approval remains a deployment blocker.

### Deploy on Render

`render.yaml` is a Render blueprint for a Python web service in Singapore on the Starter plan. It has a 1 GB persistent disk at `/var/data`, and `DATABASE_URL=sqlite:////var/data/dishari.db`. Render health-checks `GET /health`. On every start, the app runs `init_db`, which creates the tables on a fresh disk and keeps the existing rows on later starts.

1. In the Render dashboard, choose **New → Blueprint** and select this repository and branch.
2. Render asks for the variables marked `sync: false`. Set them there, never in the file or the repository:
   - `FACTS_SALT`: a long random secret. Keep it stable, because changing it breaks replay of stored decisions.
   - `GROQ_API_KEY`: the compiler's key.
   - `DISHARI_ADMIN_KEY`: a long random secret for compile and other non-review admin actions, for example the output of `python -c "import secrets; print(secrets.token_urlsafe(32))"`.
   - `DISHARI_OFFICER_KEYS`: `{"<officer name>": "<key>", ...}` with one long random key per officer (generated the same way). Officers approve and reject with their own key.
   - `ALLOWED_ORIGINS`: the frontend's exact origins.
3. After the deploy, check that `GET https://<service>.onrender.com/health` returns `{"ok":true}`.

**Restart test.** Run this once after the first deploy, to prove that approved rules survive a restart on the disk:

```bash
BASE=https://<service>.onrender.com
KEY='<DISHARI_ADMIN_KEY>'   # paste from the dashboard; do not commit it
OFFICER_KEY='<one officer key from DISHARI_OFFICER_KEYS>'   # approvals need an officer's own key
python -c "import json; print(json.dumps({'name': 'Atal Pension Yojana', 'scheme_id': 'fin-04', 'source_text': open('sources/text/FIN-04.txt', encoding='utf-8').read()}))" > compile.json
curl -s -X POST "$BASE/compile" -H "X-Admin-Key: $KEY" -H "Content-Type: application/json" --data @compile.json
curl -s "$BASE/review/queue"            # note the version of fin-04 awaiting approval
curl -s -X POST "$BASE/schemes/fin-04/<version>/approve" -H "X-Admin-Key: $OFFICER_KEY" \
     -H "Content-Type: application/json" -d '{}'   # the reviewer is the officer the key belongs to
# Dashboard: the service's Manual Deploy menu → Restart service. Wait for /health.
curl -s "$BASE/schemes/fin-04"          # review_state must still be "approved", same version
```

If `review_state` is missing or the scheme is gone after the restart, the database is not on the disk. Check `DATABASE_URL` and the disk mount path. Without the key, `/compile` and `/approve` must return 401. Try it once to confirm.

Run the isolated integration demonstration with the current virtual environment. It uses a temporary file and synthetic test adapters.

```powershell
python -m pytest tests/test_api_integration.py::test_full_workflow_lists_details_and_persists_the_three_verdicts -v
python -m pytest -q
```

## Run the demo locally

`scripts/demo_flow.py` runs the loan-book demo end to end over HTTP against a local server:

1. Officer A proposes the `ekyc_completed` registry field and officer B approves it.
2. Officer A authors officer revisions of RBI-11 (MISS) and RBI-12-A1 (para 10). For RBI-11, officer A also attests the three things its sentences cannot settle, each with verbatim evidence from the circular (see "Officer attestation"):
   - the ₹3 lakh cap is inclusive (Illustration III);
   - the 7% is the lending rate charged to farmers, and inclusive (the lending-rate sentence and its table row);
   - "involved only in" allied activities means a single KCC product (2(iii)).

   The script prints the verifier status, each review reason with whether it was attested, and the revision status. It stops, listing the reasons, if either revision is still quarantined.
3. Officer A's attempt to approve their own revision returns 409. Officer B approves.
4. The script screens `data/loan_book/kcc_book.csv` with the bank profile through `POST /batch`.
5. It compares the result with `data/loan_book/expected_flags.csv` and ends with `N of 19 planted rows correct, M false flags on clean rows`.

The officer-revision route only takes a scheme that is already stored. On a fresh database the script therefore runs `POST /compile` once per scheme first. That is the real compiler, so it spends Groq tokens. Each `/batch` call screens the book against one revision, so there is one call per scheme, and an account's verdict is the worse of the two.

**1. Put the keys in `.env`** (gitignored; never commit it). Use one line per variable, with no quotes around the values. Each officer gets their own long random key, for example from `python -c "import secrets; print(secrets.token_urlsafe(32))"`:

```text
GROQ_API_KEY=<compiler key>
FACTS_SALT=<long random secret>
DISHARI_OFFICER_KEYS={"Officer A (demo)": "<key A>", "Officer B (demo)": "<key B>"}
DEMO_OFFICER_A_KEY=<key A>
DEMO_OFFICER_B_KEY=<key B>
```

`DISHARI_ADMIN_KEY` is optional here: `/compile` uses it when it is set, and officer A's key otherwise.

**2. Start the server** in its own PowerShell window. It uses the production factory and a temporary database. The loader copies `.env` into the process environment without printing it:

```powershell
.\.venv\Scripts\Activate.ps1
Get-Content .env | Where-Object { $_ -match '^\s*[A-Za-z_][A-Za-z0-9_]*=' } | ForEach-Object {
    $name, $value = $_ -split '=', 2
    Set-Item -Path "Env:$($name.Trim())" -Value $value.Trim()
}
$db = Join-Path $env:TEMP "dishari-demo-$(Get-Random).sqlite3"
$env:DATABASE_URL = "sqlite:///" + ($db -replace '\\', '/')
python -m uvicorn dishari.api:create_production_app --factory --host 127.0.0.1 --port 8000
```

**3. Run the script** in a second window, after loading `.env` the same way (the `Get-Content .env` lines above):

```powershell
python scripts/demo_flow.py                    # or --base http://127.0.0.1:8001
```

It exits 0 only when all 19 planted rows are correct and no clean row is flagged. Run it again on the same database and it skips the registry field and the compile, then authors and approves new revisions. For a clean run, stop the server and start it again with a new temporary database.

## Environment configuration

Supply variables in the process environment before starting Uvicorn. The names are listed in `.env.example`. Local `.env` files are ignored by Git and are read only if separately loaded into the environment.

| Variable | Use |
| --- | --- |
| `ALLOWED_ORIGINS` | Optional comma-separated list of exact frontend origins, including scheme and port. Whitespace is trimmed. An empty setting allows no cross-origin browser access. Wildcard entries are ignored. |
| `DATABASE_URL` | Absolute SQLite file URL for the persistence utility. |
| `DISHARI_ADMIN_KEY` | Secret that callers send as `X-Admin-Key` for `/compile` and other non-review admin routes. It cannot author, approve or reject revisions. |
| `DISHARI_OFFICER_KEYS` | JSON object `{"<officer name>": "<key>", ...}`: each officer's own `X-Admin-Key` for authoring, approving and rejecting revisions and for approving and rejecting registry fields (and for non-review admin routes). Unset or invalid: review routes return 503. |
| `FACTS_SALT` | Secret used by the persistence utility for applicant facts hashing. |
| `GROQ_API_KEY` | Reserved for compiler integration. |

For a local frontend served at `http://localhost:5173`, set the origin before running the start command.

```powershell
$env:ALLOWED_ORIGINS = "http://localhost:5173"
```

## DMN export

`dishari/dmn.py` turns an approved rule into a standard DMN 1.3 decision table that a bank's own rule engine can run. It uses only the standard library. The table has one decision, hit policy FIRST, one input per field (typed from the registry), an output `verdict` (`eligible`, `not_eligible` or `insufficient_data`) and a `source` annotation column on every row. Exclusion rows come first. Then comes one eligible row per way of satisfying the rule: `all` gives one row, `any` gives one row per branch, and `not` is pushed down to the cells. Then come the `insufficient_data` rows, then a catch-all `not_eligible`. The input `age` is computed by the caller from `dob`, in whole years at the scheme's reference date or the evaluation date, as Dishari does it. Document fields such as `holds.income_certificate` become FEEL variables named `holds__income_certificate`.

The table is three-valued like Dishari. Pass a missing fact as null. A false fact still decides an `all`, and a true branch still decides an `any`. Only when nothing decides does a missing fact give `insufficient_data`, so the verdict always equals `evaluate()`. This is why the `insufficient_data` rows come after the eligible rows. Each one matches a way of qualifying where every test is either true or null. The export refuses, listing every reason, anything it cannot express faithfully: computed (book pre-pass) fields, fields with provenance rules, `needs_human_review` nodes, discretion and preference notes, `issued_within`, and `valid_from`/`valid_to` windows. Today, of the stored rules, only FIN-04 (APY) and WEL-06 export.

Manual check in Camunda Modeler: [docs/dmn_parity.md](docs/dmn_parity.md).

Automated check against Camunda 7 in Docker. The script talks only to `http://localhost:8080`:

```powershell
docker run -d --name camunda7 -p 8080:8080 camunda/camunda-bpm-platform:run-latest
# wait until http://localhost:8080/engine-rest/engine answers, then:
python scripts/dmn_parity.py
# or as a test:
$env:RUN_DMN_PARITY = "1"; python -m pytest -q tests/test_dmn_parity.py; Remove-Item Env:RUN_DMN_PARITY
docker rm -f camunda7
```

It deploys the APY table and evaluates the 3 demo applicants. It also runs the `dishari/boundary.py` probes (value-1, value and value+1 on each numeric bound, plus each exclusion on and off), and compares each verdict with `evaluate()`. It writes `results/dmn_parity.csv` and prints the match count. Every verdict must match exactly, including `insufficient_data` for demo C, whose savings-account fact is missing and is sent as null. Any difference is a mismatch, and the script exits with status 1.

## Testing

```powershell
python -m pytest -q
```

The live DMN parity test is skipped unless `RUN_DMN_PARITY=1` is set (see "DMN export").

## Team handover

Antariksha can install `requirements.txt`, retain `contracts/registry.json` alongside the app package, set the frontend origin, and use the Uvicorn entry point above with the deployment platform's bind address and port. Use `GET /health` for a liveness probe and `GET /registry` to check the contract file is readable. AWS deployment remains with Antariksha.

Debalina can fetch `GET /registry` directly for form fields, units, enum ordering, and derived-field metadata. Configure the backend base URL through the frontend's `VITE_API_URL` and include the frontend's exact origin in `ALLOWED_ORIGINS`. Swagger UI documents the shared payloads and status responses.
