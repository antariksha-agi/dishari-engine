import csv
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path

import groq
from dotenv import load_dotenv
from groq import Groq

MODEL = "openai/gpt-oss-120b"
# p1 = pipe-separated lines, p2 = JSON rule tree, p3 = p2 + "only for: <title>" line,
# p4 = same instructions, but all fixed text moved into the system message (prompt caching)
PROMPT_VERSION = "p4"

# Everything that never changes lives here, so the prefix is byte-for-byte identical
# on every call and Groq can cache it. No dates, scheme names or counters in this string.
# Node types, operators and registry are copied by hand from contracts/CONTRACT.md
# (sections 4 and 5). Load the registry from registry.json once Aanya's file exists.
SYSTEM_PROMPT = """You extract eligibility rules from Indian government scheme documents and return them as JSON.

Rules:
1. Use only what the text says. Never add conditions from your own knowledge of the scheme.
2. For every condition, copy the exact sentence it comes from, word for word, into "source". Do not fix spelling, grammar or numbers.
3. Keep numbers in "source" exactly as written (e.g. "Rs. 2,50,000", "18 years"). In "value", write plain numbers (e.g. 250000, 18).
4. Ignore website menus, headers, footers, cookie notices and tables of contents.
5. A rule that excludes people (e.g. "income-tax payers are not eligible") is a "not" node around the condition. Never a comment, never a made-up field.
6. Use only field names from the registry. If a condition has no registry field, or is unclear, or depends on something not in the text, use a needs_human_review node. Do not guess.
7. Only eligibility conditions: who can join or receive the benefit. Skip benefit amounts, procedures and documents required.
8. The user message names one scheme. Extract rules only for that scheme, even if the text covers several.

Return every eligibility condition in the user's text as one JSON object:

{"reference_date": null, "conversions": [], "rule": <node>}

NODE TYPES (there is no "type" key; a node's kind is given by which key it has):
- {"all": [node, ...]}  every child must hold (AND)
- {"any": [node, ...]}  at least one child must hold (OR)
- {"not": node}         the child must NOT hold; takes ONE node, not a list
- {"field": "...", "op": "...", "value": ..., "source": "exact sentence"}  one condition
- {"needs_human_review": "reason", "source": "exact sentence"}  condition you cannot express with the registry

OPERATORS:
- Numeric: lt, lte, gt, gte, between. "between" takes [low, high], both inclusive.
  "below" is lt; "not exceeding" is lte. A minimum and maximum of the same field is ONE "between" leaf.
- Set: eq, in, not_in. Values must be allowed values of the field.
- Flag: is_true. For booleans. Do NOT include a "value" key.

REGISTRY (the only field names you may use):
- age: integer, years
- gender: male, female, transgender
- social_category: GEN, EWS, OBC, SC, ST
- disability_percent: integer 0-100
- state_of_residence: two-letter state code, e.g. WB
- area_type: rural, urban
- annual_family_income: integer, rupees per year
- annual_individual_income: integer, rupees per year
- bpl: boolean
- education_level: below_8, class_8, class_10, class_12, diploma, ug, pg, phd (ordered)
- marks_percent: decimal, percent in latest qualifying exam
- occupation: agriculture, labour, self_employed, salaried, student, unemployed, other
- parent_occupation: agriculture, labour, self_employed, salaried, student, unemployed, other
- land_holding_acres: decimal, acres
- enterprise_status: new, existing
- project_cost: integer, rupees
- sector: manufacturing, service, trading, agri_allied
- prior_govt_subsidy: boolean, already availed a government subsidy
- family_member_benefited: boolean, someone in the family already benefited
- loan_amount_requested: integer, rupees
- indian_citizen: boolean
- income_tax_payer_ever: boolean, is or has been an income-tax payer
- has_savings_bank_account: boolean, a bank or Post Office savings account counts
- holds.<document>: boolean
Documents: income_certificate, caste_certificate, domicile_certificate, disability_certificate, ration_card

"reference_date": the date for age calculations if the text gives one, else null.
"conversions": unit changes you made, e.g. {"from": 10000, "to": 120000, "kind": "monthly_to_annual"}; else []."""

# Only the parts that change per document. Always last, after the cached prefix.
USER_PROMPT = """Extract eligibility rules only for: {title}

TEXT:
<<<
{chunk}
>>>"""


REPO_ROOT = Path(__file__).resolve().parent.parent
TEXT_DIR = REPO_ROOT / "sources" / "text"
INDEX_CSV = REPO_ROOT / "sources" / "index.csv"
RULES_DIR = REPO_ROOT / "rules"


def load_text(source_id):
    """Return the text of sources/text/<source_id>.txt."""
    path = TEXT_DIR / f"{source_id}.txt"
    return path.read_text(encoding="utf-8")


def load_index_row(source_id):
    """Return the row of sources/index.csv for this source_id, as a dict."""
    with open(INDEX_CSV, encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            if row["source_id"] == source_id:
                return row
    raise KeyError(f"{source_id} not found in {INDEX_CSV}")


def collapse_ws(text):
    """Collapse every run of spaces, tabs and newlines into one space.

    Kept separate so it can be swapped for Arav's version in normalise.py.
    """
    return " ".join(text.split())


def source_hash(text):
    """sha256 of the normalised full source text, as 'sha256:<hex>'."""
    return "sha256:" + hashlib.sha256(collapse_ws(text).encode("utf-8")).hexdigest()


WHOLE_DOC_LIMIT = 15_000  # docs shorter than this go to the LLM whole
CHUNK_BUDGET = 12_000  # max characters of selected chunks for longer docs
HEADING_BONUS = 10
SECTION_LENGTH = 1_500  # chars after an eligibility heading that also get the bonus
KEYWORD_CAP = 3  # each keyword counts at most this many times per chunk
MIN_SCORE = 2  # chunks scoring 1 or less are never sent

# Counted on a lowercased copy of the chunk, each capped at KEYWORD_CAP.
# \b word boundaries stop "age" matching "page"/"manage" and "rs" matching "years".
# "shall" is deliberately absent: legal text uses it in nearly every sentence.
ELIGIBILITY_PATTERNS = [
    r"eligib",
    r"\bage\b",
    r"\byears?\b",
    r"\bincome",
    r"\brs\b",
    r"not exceeding",
    r"\bminimum\b",
    r"\bmaximum\b",
    r"entry age",
    r"\bcitizen",
]

# A heading-like line: short, and either numbered ("12. Eligibility", "3.2.3 Training",
# "E.2 Eligible ...", "D.1 ELIGIBILITY NORMS") or all capitals ("ELIGIBILITY").
# List items like "(2) Tenant farmers" or "(i) An artisan" are NOT headings.
HEADING_MAX_LEN = 60
NUMBERED_HEADING = re.compile(r"^(\d+(\.\d+)*\.?|[A-Z]\.\d+(\.\d+)*\.?)(\([ivxlc]+\))?\s+\S")
# An eligibility heading has at most this many words and no comma, so a wrapped
# sentence line in a narrow-column PDF ("(c) To ensure that eligible beneficiaries in the")
# doesn't count as one.
ELIG_HEADING_MAX_WORDS = 6

# Table-of-contents lines: dot leaders ("Eligibility ........ 12")
# or a line ending in a lone page number after a wide gap ("Eligibility      12").
TOC_LINE = re.compile(r"(\.\s?){4,}\s*\d*\s*$|\s{2,}\d{1,3}\s*$")


def split_chunks(text):
    """Split text on blank lines and drop table-of-contents lines.

    Returns a list of chunk strings in original order (empty chunks removed).
    """
    chunks = []
    for block in re.split(r"\n[ \t\f]*\n", text):
        lines = [line for line in block.split("\n") if not TOC_LINE.search(line)]
        chunk = "\n".join(lines)
        if chunk.strip() and not is_garbled(chunk):
            chunks.append(chunk)
    return chunks


def is_garbled(chunk):
    """True if over 10% of the chunk is control characters (a broken PDF font)."""
    bad = sum(1 for c in chunk if not c.isprintable() and not c.isspace())
    return bad > 0.1 * len(chunk)


def first_line(chunk):
    """The chunk's first non-empty line, stripped."""
    return chunk.strip().split("\n")[0].strip()


def is_heading_like(line):
    """Short line that is numbered or all capitals."""
    if not line or len(line) > HEADING_MAX_LEN:
        return False
    return bool(NUMBERED_HEADING.match(line)) or (line.isupper() and any(c.isalpha() for c in line))


def opens_eligibility_section(chunk):
    """True if the chunk starts with a short heading containing 'eligib'."""
    line = first_line(chunk)
    return (
        len(line) <= HEADING_MAX_LEN
        and len(line.split()) <= ELIG_HEADING_MAX_WORDS
        and "," not in line
        and "eligib" in line.lower()
    )


def keyword_score(chunk):
    """Count eligibility keywords, each capped at KEYWORD_CAP."""
    lower = chunk.lower()
    return sum(min(len(re.findall(p, lower)), KEYWORD_CAP) for p in ELIGIBILITY_PATTERNS)


def score_chunks(chunks):
    """Return [(index, score, chunk), ...] for every chunk.

    Score = capped keyword count, + HEADING_BONUS for a chunk that opens with an
    'eligib' heading and for the chunks after it, until the next heading-like line
    or SECTION_LENGTH characters, whichever comes first.
    """
    bonus = [0] * len(chunks)
    for i, chunk in enumerate(chunks):
        if not opens_eligibility_section(chunk):
            continue
        bonus[i] = HEADING_BONUS
        covered = 0
        for j in range(i + 1, len(chunks)):
            if covered >= SECTION_LENGTH or is_heading_like(first_line(chunks[j])):
                break
            bonus[j] = HEADING_BONUS
            covered += len(chunks[j])
    return [(i, keyword_score(c) + bonus[i], c) for i, c in enumerate(chunks)]


def select_chunks(text):
    """Return (picked, scored): picked = [(index, score, chunk), ...] in original order.

    Chunks scoring below MIN_SCORE are skipped. Highest scores first until
    CHUNK_BUDGET is full; chunks that don't fit are skipped.
    """
    scored = score_chunks(split_chunks(text))
    ranked = sorted((s for s in scored if s[1] >= MIN_SCORE), key=lambda s: s[1], reverse=True)

    picked, used = [], 0
    for item in ranked:
        if used + len(item[2]) <= CHUNK_BUDGET:
            picked.append(item)
            used += len(item[2])
    return sorted(picked), scored  # picked back in original order


def find_eligibility(text):
    """Return the part of the text to send to the LLM.

    Short docs go whole. Longer ones are cut to the highest-scoring chunks.
    Chunks are original text (minus TOC lines), so source sentences stay exact.
    Returns None if nothing in a long doc looks like eligibility.
    """
    if len(text) < WHOLE_DOC_LIMIT:
        return text
    picked, _ = select_chunks(text)
    if not picked:
        return None
    return "\n\n".join(chunk for _, _, chunk in picked)


class CompileError(Exception):
    """One document failed to compile. The message says why; .usage has tokens spent so far."""

    def __init__(self, message, usage=None):
        super().__init__(message)
        self.usage = usage or new_usage()


MAX_RETRIES = 3  # extra attempts after a 429 (rate limit)
DEFAULT_WAIT = 20  # seconds, if Groq doesn't send a retry-after header
JSON_RETRIES = 2  # extra attempts when the reply isn't valid JSON, with the error fed back
MAX_COMPLETION_TOKENS = 16_384  # gpt-oss counts reasoning tokens here too; FIN-07 ran out
REASONING_EFFORT = "low"


def new_usage():
    """Empty token tally for one document."""
    return {"calls": 0, "prompt": 0, "cached": 0, "completion": 0}


def add_usage(total, response):
    """Add one response's token counts to total and print them."""
    u = response.usage
    details = getattr(u, "prompt_tokens_details", None)
    cached = (getattr(details, "cached_tokens", None) or 0) if details else 0
    total["calls"] += 1
    total["prompt"] += u.prompt_tokens
    total["cached"] += cached
    total["completion"] += u.completion_tokens
    print(f"  usage: prompt {u.prompt_tokens} (cached {cached}), completion {u.completion_tokens}")


def rate_limit_wait(error, attempt):
    """Seconds to wait after a 429: Groq's retry-after header if present, else back off."""
    try:
        return float(error.response.headers["retry-after"]) + 1
    except (AttributeError, KeyError, TypeError, ValueError):
        return DEFAULT_WAIT * attempt


def call_groq(client, messages, usage):
    """One chat call. On a 429 waits and retries up to MAX_RETRIES times."""
    for attempt in range(1, MAX_RETRIES + 2):
        try:
            response = client.chat.completions.create(
                model=MODEL,
                temperature=0,
                reasoning_effort=REASONING_EFFORT,
                max_completion_tokens=MAX_COMPLETION_TOKENS,
                response_format={"type": "json_object"},
                messages=messages,
            )
            add_usage(usage, response)
            return response
        except groq.RateLimitError as e:
            if attempt > MAX_RETRIES:
                raise CompileError(f"rate limited, gave up after {MAX_RETRIES} retries: {e}", usage)
            wait = rate_limit_wait(e, attempt)
            print(f"  429 rate limit, waiting {wait:.0f}s (retry {attempt}/{MAX_RETRIES})")
            time.sleep(wait)


def failed_generation(error):
    """The partial output Groq returns with a json_validate_failed 400, if any."""
    try:
        return error.body["error"].get("failed_generation") or ""
    except (AttributeError, KeyError, TypeError):
        return ""


def ask_llm(chunk, title):
    """Send the chunk to the LLM and return (parsed reply dict, usage).

    title: the index.csv row's title. Several rows share one document (WEL-06 to 09),
    so the model is always told which scheme to extract.
    If the reply isn't valid JSON, retries up to JSON_RETRIES times with the error
    fed back. Raises CompileError on failure.
    """
    load_dotenv(REPO_ROOT / ".env")
    api_key = os.getenv("GROQ_API_KEY")
    if not api_key:
        raise CompileError("GROQ_API_KEY not found. Add it to .env in the repo root.")

    client = Groq(api_key=api_key)
    usage = new_usage()

    # .replace, not .format: the chunk may contain { }
    user_message = USER_PROMPT.replace("{title}", title).replace("{chunk}", chunk)
    # System message first and unchanged -> cacheable prefix. Retries only append at the end.
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_message},
    ]

    for attempt in range(JSON_RETRIES + 1):
        try:
            response = call_groq(client, messages, usage)
            reply = response.choices[0].message.content
            return parse_reply(reply), usage
        except groq.BadRequestError as e:
            if "json_validate_failed" not in str(e):
                raise CompileError(f"LLM call failed: {e}", usage)
            reply, error = failed_generation(e), "Groq could not validate the JSON (json_validate_failed)"
        except CompileError as e:
            if e.args[0].startswith("rate limited"):
                raise
            error = str(e)  # parse_reply failed; reply is set
        except Exception as e:
            raise CompileError(f"LLM call failed: {e}", usage)

        if attempt == JSON_RETRIES:
            raise CompileError(f"invalid JSON after {JSON_RETRIES} retries: {error}", usage)
        print(f"  invalid JSON ({error}); retry {attempt + 1}/{JSON_RETRIES}")
        print(f"  reply started: {(reply or '')[:200]!r}")
        messages = messages + [
            {"role": "assistant", "content": reply or "(empty)"},
            {
                "role": "user",
                "content": f"That reply was not valid: {error}. "
                "Return the complete JSON object again, as valid JSON only.",
            },
        ]


def parse_reply(reply):
    """Turn the model's reply into a dict. Raises CompileError if it isn't valid JSON with a rule."""
    try:
        parsed = json.loads(reply)
    except (json.JSONDecodeError, TypeError) as e:
        raise CompileError(f"reply is not valid JSON: {e}")
    if not isinstance(parsed, dict) or not isinstance(parsed.get("rule"), dict):
        raise CompileError("reply has no 'rule' object")
    return parsed


def build_envelope(row, text, parsed):
    """Wrap the model's output in the contract's envelope.

    Metadata comes from code (the index.csv row and the full source text), never the model.
    """
    return {
        "scheme_id": row["scheme_key"],
        "version": 1,
        "source_hash": source_hash(text),
        "fact_schema_version": "2",  # prompt uses registry v2 fields (indian_citizen etc.)
        "compiled_with": {"model": MODEL, "prompt_version": PROMPT_VERSION},
        "reference_date": parsed.get("reference_date"),
        "valid_from": row["doc_valid_from"] or None,  # blank in the CSV -> null
        "valid_to": row["doc_valid_to"] or None,
        "conversions": parsed.get("conversions", []),
        "rule": parsed.get("rule"),
    }


def save_rule(envelope, path):
    """Save the envelope as JSON at path (creating folders as needed)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(envelope, f, indent=2, ensure_ascii=False)
    return path


def load_index_rows():
    """All rows of sources/index.csv."""
    with open(INDEX_CSV, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def text_id(row):
    """Which text file a row reads: the stem of its file_name (WEL-07 -> WEL-06), else its source_id."""
    return Path(row["file_name"]).stem if row.get("file_name") else row["source_id"]


def output_path(row):
    """rules/<source_id>.json: one file per document, so versions of one scheme
    from different issuers (KCC, Arogya Sanjeevani, ...) never overwrite each other."""
    return RULES_DIR / f"{row['source_id']}.json"


def compile_row(row):
    """Compile one index row. Returns (envelope, usage). Raises CompileError on failure."""
    text = load_text(text_id(row))
    chunk = find_eligibility(text)
    if chunk is None:
        raise CompileError("no eligibility section found")
    parsed, usage = ask_llm(chunk, row["title"])
    return build_envelope(row, text, parsed), usage


def compile_source(source_id):
    """Compile one source document by id; returns the envelope. Raises CompileError on failure."""
    envelope, _ = compile_row(load_index_row(source_id))
    return envelope


def count_nodes(node):
    """Return (conditions, needs_human_review) counts in a rule tree."""
    if isinstance(node, list):
        totals = [count_nodes(n) for n in node]
        return sum(t[0] for t in totals), sum(t[1] for t in totals)
    if not isinstance(node, dict):
        return 0, 0
    if "needs_human_review" in node:
        return 0, 1
    if "field" in node:
        return 1, 0
    for key in ("all", "any", "not"):
        if key in node:
            return count_nodes(node[key])
    return 0, 0  # preference / discretion: shown, but not a condition


def compile_all(force=False, only=None):
    """Compile every compile_now row, or just the ids in `only` (any use value).

    Skips existing outputs unless force. Prints a summary with token usage.
    """
    all_rows = load_index_rows()
    if only:
        by_id = {r["source_id"]: r for r in all_rows}
        unknown = [sid for sid in only if sid not in by_id]
        if unknown:
            print(f"Unknown source_id(s): {', '.join(unknown)}")
        rows = [by_id[sid] for sid in only if sid in by_id]
    else:
        rows = [r for r in all_rows if r["use"] == "compile_now"]

    results = []  # (source_id, status, usage or None)
    for n, row in enumerate(rows, 1):
        sid = row["source_id"]
        path = output_path(row)
        rel = path.relative_to(REPO_ROOT).as_posix()
        if path.exists() and not force:
            results.append((sid, "SKIP     exists", None))
            continue
        print(f"[{n}/{len(rows)}] {sid} -> {rel}  ({row['title'][:60]})")
        try:
            envelope, usage = compile_row(row)
        except CompileError as e:
            print(f"  ERROR {e}")
            results.append((sid, f"FAILED   {str(e)[:60]}", e.usage))
            continue
        save_rule(envelope, path)
        conditions, review = count_nodes(envelope["rule"])
        results.append((sid, f"JSON OK  {conditions:>2} cond  {review:>2} review", usage))

    print("\n=== Summary")
    print(f"{'doc':<8} {'result':<32} {'calls':>5} {'prompt':>7} {'cached':>7} {'compl':>7}")
    totals = new_usage()
    for sid, status, usage in results:
        if usage:
            for k in totals:
                totals[k] += usage[k]
            nums = f"{usage['calls']:>5} {usage['prompt']:>7} {usage['cached']:>7} {usage['completion']:>7}"
        else:
            nums = ""
        print(f"{sid:<8} {status:<32} {nums}")
    print(
        f"{'TOTAL':<8} {'':<32} {totals['calls']:>5} {totals['prompt']:>7} "
        f"{totals['cached']:>7} {totals['completion']:>7}"
    )


def show_chunks(source_id):
    """Print which chunks find_eligibility would send for this source (no LLM call)."""
    text = load_text(source_id)
    print(f"=== {source_id}: {len(text):,} chars", end="")
    if len(text) < WHOLE_DOC_LIMIT:
        print(" -> sent whole")
        return
    picked, scored = select_chunks(text)
    total = sum(len(c) for _, _, c in picked)
    print(f" -> {len(picked)} chunks, {total:,} chars")
    for i, score, chunk in picked:
        preview = " ".join(chunk.split())[:110]
        print(f"  #{i:<4} score {score:>3}  {len(chunk):>5} chars  {preview}")

    picked_ids = {i for i, _, _ in picked}
    dropped = [s for s in scored if s[0] not in picked_ids and "eligib" in s[2].lower()]
    if dropped:
        print(f"  DROPPED but mention 'eligib' ({len(dropped)}):")
        for i, score, chunk in dropped:
            preview = " ".join(chunk.split())[:110]
            print(f"  #{i:<4} score {score:>3}  {len(chunk):>5} chars  {preview}")


def show_plan():
    """Print where each compile_now row would be saved, its text file and title. No LLM call."""
    rows = [r for r in load_index_rows() if r["use"] == "compile_now"]
    for row in rows:
        rel = output_path(row).relative_to(REPO_ROOT).as_posix()
        print(f"{row['source_id']:<8} {rel:<22} text={text_id(row):<8} {row['scheme_key']:<20} {row['title'][:60]}")


if __name__ == "__main__":
    # python dishari/compiler.py JS-11                       compile one doc, save, print it (default FIN-04)
    # python dishari/compiler.py --all [--force]             compile every compile_now row
    # python dishari/compiler.py --only ID [ID ...] [--force] compile just these ids (skips existing unless --force)
    # python dishari/compiler.py --plan                      show output paths for --all, no LLM call
    # python dishari/compiler.py --chunks JS-11 ...          show chunk selection only, no LLM call
    args = sys.argv[1:]
    force = "--force" in args
    if args and args[0] == "--chunks":
        for sid in args[1:]:
            show_chunks(sid)
    elif args and args[0] == "--plan":
        show_plan()
    elif "--only" in args:
        ids = [a for a in args[args.index("--only") + 1 :] if not a.startswith("--")]
        if not ids:
            print("--only needs at least one source_id, e.g. --only FIN-04 WEL-07")
        else:
            compile_all(force=force, only=ids)
    elif args and args[0] == "--all":
        compile_all(force=force)
    else:
        row = load_index_row(args[0] if args else "FIN-04")
        path = output_path(row)
        try:
            envelope, _ = compile_row(row)
        except CompileError as e:
            print(f"Error: {e}")
        else:
            save_rule(envelope, path)
            print(json.dumps(envelope, indent=2, ensure_ascii=False))
            print(f"\nSaved to {path}")
