# Known limits

Limits we know about and have not fixed yet. Each entry says what happens, why, what it costs, and
what a fix would need. Nothing here is a bug in a rule: it is how the engine reads a document.

## The eligibility cut can read a definition and miss the rule (RBI-12)

**What happens.** For a document over 15,000 characters, `dishari/cut.py` (`find_eligibility`)
sends the compiler only the chunks that look like eligibility. For RBI-12 (SFB Concentration Risk
Management Directions, 2025; `sources/text/RBI-12.txt`) it sends exactly one chunk: para 4(3), the
definition of "Capital Funds for exposure norms". It does not send Chapter IV §A.1, which holds the
actual limits (para 10: single obligor at most 10 per cent, group obligor at most 15 per cent of
capital funds).

**Why.** Chunks are scored by keyword counts. The definition scores 2, the minimum to be sent: one
"eligib" (from "would not be eligible to be reckoned for determining the exposure ceiling") and one
"year" (from "as on March 31 of the previous year"). Para 10 scores 0. It has no "eligib", "age",
"income", "Rs", "not exceeding", "minimum" or "maximum", and "shall not be higher than 10 per cent
... of its capital funds" is not in the keyword list. "Eligible" in the definition is about which
capital counts, not about who qualifies. The cut cannot tell the difference.

**What it costs.**
- A real `/compile` of RBI-12 would not see para 10, so it would not produce the exposure rule.
- `verify` of a para-10 rule against the whole RBI-12 text is quarantined for document reasons:
  coverage asks for a citation of the definition's "would not be eligible" sentence, and
  `unread_exclusion` flags four exclusion sentences outside the chunk that was read. Para 10 itself
  is grounded, directed and correctly paired ("respectively").
- Prudential directions (exposure, concentration, capital) are written as limits on the bank, not
  eligibility of an applicant, so other regulator documents are likely to hit the same miss.

**Workaround in use.** `RBI-12-A1` in `sources/index.csv` is Chapter IV §A.1 copied verbatim
(lines 312-321 of `RBI-12.txt`; a test checks it is a substring). It is short enough to go to the
compiler whole, and the para-10 rule verifies live against it. The P8 loan-book test uses it.

**What a fix would need** (not done). Any of: limit wording ("shall not be higher than",
"per cent of its capital funds", "exposure ... shall not exceed") in `ELIGIBILITY_PATTERNS`; not
counting "eligib" inside "eligible to be reckoned" or inside a definition ("... shall comprise");
or letting an index row name the sections to read. Each of these changes the cut for every long
document, so it needs a re-run of the readings and held-out evaluations before it goes in.
