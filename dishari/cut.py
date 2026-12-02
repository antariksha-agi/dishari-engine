"""Deterministic section-aware cut: which parts of a document the compiler reads.

Shared by the compiler (what the model is shown) and the verifier (coverage is
judged on the same text). No model, no network.
"""

import re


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
