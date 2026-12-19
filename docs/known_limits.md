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

## Obligor exposure counts loans only, not "credit and investment exposure" (RBI-12 para 10)

**What happens.** The para-10 check compares `farmer_total_sanctioned_inr` (single obligor) and
`group_total_sanctioned_inr` (group obligor) with 10 and 15 per cent of capital funds. Both are
computed by the book pre-pass as the sum of `sanctioned_limit_inr` over the obligor's or group's
rows in the uploaded loan book.

**What the direction says.** Para 10 limits "credit and investment exposure", and para 3(4) (lines
82-86 of `RBI-12.txt`) defines exposure as credit exposure (funded and non-funded credit limits)
plus investment exposure (including underwriting and similar commitments). A loan book has no
non-funded limits (guarantees, letters of credit), no investments in the obligor's bonds or
debentures, and no underwriting commitments.

**What it costs.** Every part left out is a non-negative addition to exposure, so the check can
under-count an obligor's exposure but never over-count it:
- a flag is real: the loans alone already exceed the limit;
- "no flag" is not "within the limit": an obligor whose loans sit under the limit may still breach
  it once guarantees and investments are added.
The check also sees only the uploaded book: loans to the same obligor in another book or system
are missing, which under-counts in the same direction. The batch report's partial-book warning
names the computed fields this applies to.

**What a fix would need** (not done). Registry fields for non-funded limits and investment exposure
per obligor, summed into the totals, and a source for them (the loan book has none).

## Exposure uses sanctioned limits, not "sanctioned limits or outstandings, whichever are higher"

**What happens.** The totals sum `sanctioned_limit_inr` only. `outstanding_inr` is in the book, but
the pre-pass does not use it for exposure.

**What the direction says.** Para 3(4): "The sanctioned limits or outstandings, whichever are
higher, shall be reckoned for arriving at the exposure limit. However, in the case of fully drawn
term loans, where there is no scope for re-drawal of any portion of the sanctioned limit, banks may
reckon the outstanding as the exposure."

**What it costs.**
- Under-count: an account drawn above its limit (overdrawn, or interest and charges debited above
  the limit) counts at its sanctioned limit, not its higher outstanding. This is in the same
  direction as the entry above.
- Over-count is possible here: for a fully drawn term loan that has been partly repaid, the bank
  may reckon the lower outstanding, but the check counts the full sanctioned limit. Such an
  obligor can be flagged when the bank's own reckoning would not flag it. A flag on an obligor
  with term loans therefore needs the officer to check which basis the bank uses.

**What a fix would need** (not done). A computed per-account exposure, max(sanctioned_limit_inr,
outstanding_inr), with outstanding allowed instead only for an account marked as a fully drawn
term loan with no re-drawal (the book has no such field today), and the totals summed over that.

## The verifier finds an omitted rupee limit, not every omitted condition

**What happens.** On 19 December 2026, 4 of 6 live compiles of RBI-11 returned only the Aadhaar e-KYC
condition, and every check passed: the checks read what a draft says, not what it leaves out.
`dishari/omitted_limit.py` now holds back a model draft when the text it read states a rupee limit
("limit of", "up to", "not exceeding") that no condition or officer note uses. All four of those
drafts are now held back, naming the Rs 3 lakh and Rs 2 lakh limits.

**What it still misses.** An omitted condition that is not a rupee limit: an age, a percentage, the
one-parcel rule, a yes/no requirement. An amount used on the wrong condition also counts as used.

**What it costs.** It cannot tell an eligibility cap from a benefit cap ("maximum of Rs 10,000 per
day"). On the saved two-model readings it fires on 15 of 41 main-model drafts, all already held back
for other reasons, so the count stays 39 of 41. On the second model it holds back one more draft
(RBI-07). On an officer's revision the finding is shown but never blocks.
