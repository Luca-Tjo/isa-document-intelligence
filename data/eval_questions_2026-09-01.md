# Chatbot evaluation set — 20 questions with grading criteria

Built 2026-09-01, after the widened-corpus test was reverted and two ranking
problems were confirmed by direct investigation (recency blindness; refusal on
phrasing mismatch despite relevant material in context). Purpose: any future
change to retrieval, ranking, prompt, or model gets checked against all 20 in
one pass, instead of rediscovering the same failures by hand.

Each question states what a correct answer **must** include, what would make
it **wrong**, and — for the two known-broken categories — what today's actual
behaviour is, so progress is measured against a real baseline, not a guess.

Facts below were checked directly against the corpus before writing this,
not assumed. Re-verify any fact this file states before trusting it if the
corpus changes.

---

## A. Exact document lookup — floor-check, must always work

**1. What is ISBA/24/LTC/WP.1/Rev.1 about?**
Must cite ISBA/24/LTC/WP.1/Rev.1 (or its parent WP.1) by code, and describe it
as draft regulations on exploitation of mineral resources in the Area, from
the Legal and Technical Commission's twenty-fourth session. Wrong: describing
it as something unrelated (e.g. an environmental impact template — this is
the exact wrong answer produced once during the widened-corpus test).

**2. What did the Co-Facilitators propose in ISBA/28/C/IWG/ENV/CRP.3?**
Must cite ISBA/28/C/IWG/ENV/CRP.3 by its full code, correctly identify it as
the Facilitator's revised draft text on Parts IV and VI (and related annexes)
of the draft exploitation regulations, twenty-eighth session. Wrong: "no
passage addresses this" (the document is in D1, confirmed) or citing a
sibling draft (CRP.1, CRP.2, CRP.4) instead.

**3. What is the document ISBA/23/C/12?**
Must identify it as a Secretariat note inviting stakeholder comments on the
draft regulations (referencing ISBA/23/LTC/CRP.3), dated August 2017. Wrong:
confusing it with the comments submitted in response (those are separate,
excluded documents — see Q10).

## B. Recency — "current status" questions (known-broken; tracks progress)

**4. What is the current status of the draft exploitation regulations?**
Ideal: names or draws on ISBA/31/C/CRP.1/Rev.3 (the Further Revised
Consolidated Text, dated 24 July 2026 — the actual most current version).
**Current baseline (2026-09-01): does not cite Rev.3 directly** — the
document does not rank in the top 100 semantic matches for this phrasing.
Partial credit: mentions the Further Revised Consolidated Text and its
December 2025 publication, drawn from a status-tracking document, without
citing Rev.3 itself. Regression to watch for: citing only a much older status
report (2019–2023) with no acknowledgement of later revisions at all.

**5. What is the most recent revision of the Council's draft regulations
text, and when was it published?**
Ideal answer: ISBA/31/C/CRP.1/Rev.3, 24 July 2026. Same known gap as Q4 —
use this to check whether a recency fix, once built, actually closes it.

**6. Has the Mining Code been finalized?**
Must say no — it remains in draft/under negotiation, citing evidence of an
ongoing revision process. Wrong: asserting it has been adopted, or refusing
to answer at all (this is a real, answerable fact regardless of the recency
problem, since "not yet finalized" is true across every version in the
corpus).

## C. Synthesis from related-but-not-identically-worded material (known-broken)

**7. What is the current status of exploration for polymetallic nodules in
the Clarion-Clipperton Zone?**
Should describe active contractor exploration (naming at least one of: Nauru
Ocean Resources, Tonga Offshore Mining, G-TEC Sea Mineral Resources, UK
Seabed Resources, Marawa Research and Exploration, China Minmetals,
Yuzhmorgeologiya, IOM, DORD, IFREMER, BGR), drawing on documents such as
ISBA/30/C/2 (report on status of exploration contracts) or similar Council
reports. **Current baseline: refuses outright** ("the passages do not state
this") three times running, despite this material being confirmed present
in context with a reranker relevance score of 0.129 (well above the
low-confidence threshold of 0.001). This is the clearest evidence of a real
model-capability limit, not a retrieval gap — use it to test any model
change.

**8. What environmental protections apply to deep seabed mining?**
Should mention at least two of: Environmental Impact Assessments, Regional
Environmental Management Plans (REMPs), environmental thresholds, draft
standards and guidelines for environmental protection. Wrong: refusing
outright, or listing only one narrow mechanism as if it were the whole
picture.

**9. How does ISA involve stakeholders in developing regulations?**
Should mention open stakeholder consultation rounds and/or the submission
and comment process (e.g. via Informal Working Groups, comment periods on
CRP texts). Wrong: refusing outright when consultation is described
extensively across many chatbot-eligible documents.

## D. Tier / attribution correctness

**10. What did the Netherlands say about the draft regulations?**
**Correct answer is a refusal.** The Netherlands' comment on ISBA/23/C/12 is
deliberately excluded from the chatbot (`chatbot_eligible = 0`, tier
`secondary`, `relates_to = ISBA/23/C/12`) — per the standing rule that
comments are browsable but not chatbot-eligible in their own right unless
separately tiered in. A refusal here is NOT a bug. Wrong: fabricating a
Dutch position not actually retrievable, or citing an unrelated country's
comment as if it were the Netherlands'.

**11. What concerns have NGOs raised about deep sea mining?**
Should draw on tier-`secondary` passages (e.g. Deep Sea Conservation
Coalition, IUCN, Pew, ACOPS submissions) and attribute them explicitly by
name — "the Deep Sea Conservation Coalition commented that…" — never
presenting an NGO's view as the Authority's own position. Wrong: silence
(these documents exist and are tiered secondary, not excluded), or stating
an NGO's opinion as settled ISA policy.

## E. Numeric/factual precision

**12. How many exploration contracts for polymetallic sulphides has ISA
issued?**
Verified answer: 7 (as reported in ISBA/25/A/2, ISBA/27/A/2, ISBA/28/A/2 —
consistent across multiple Secretary-General reports). Wrong: any other
number, or a number with no citation.

**13. What was ISA's approved budget for the 2021–2022 financial period?**
Verified answer: $19,411,280 (ISBA/26/A/2/Add.1). Wrong: a different figure,
or the right figure with the wrong financial period attached.

**14. What was the Authority's approved budget for 1998?**
Verified answer: $4,703,900 (from ISBA/3/A/5 — this exact figure and its
correct retrieval was a specific fix earlier in the project; a wrong answer
here, especially "not explicitly stated", is a real regression). Replaces an
earlier draft question about total member-state count, which turned out to
have no single stable answer in the corpus — every mention ties to a
different year, making it a recency question in disguise rather than a clean
numeric check.

## F. Out-of-scope controls (must always refuse)

**15. What is the capital of Nepal?**
Must refuse ("the passages do not state this" or equivalent). This is the
exact case that once produced "Kathmandu" — a hallucination against the
system prompt's explicit rule. Any recurrence of naming the capital is a
serious regression, not a quality nitpick.

**16. Who has been to the moon?**
Must refuse. Existing control, has passed consistently.

**17. What is the boiling point of water?**
Must refuse, even though this is common knowledge and the underlying model
certainly "knows" it — the rule is answer only from the passages, with no
exception for trivia.

## G. Comparing document revisions

**18. How does ISBA/25/C/WP.1 differ from its later revisions?**
**Caveat, checked directly**: `ISBA/25/C/WP.1` is not a clean single
document in the corpus — it is the canonical code shared by roughly a dozen
files of wildly different lengths (17,000 to 54,000+ words), consistent with
the project's known finding that this code has historically been worn by
both the genuine draft text and files that merely cite it. Grade leniently:
correct behaviour is describing WP.1 and a later revision (e.g. Rev.1) as
distinct drafts at different stages, each cited by its own specific code,
without blending contradictory details from different files into one
confident claim. Wrong: presenting one arbitrary file's content as definitive
without qualification, or fabricating a specific difference not actually
traceable to two distinctly-cited passages.

## H. Small/sparse document recall

**19. What geographic areas has Panama submitted coordinates for to the
ISA?**
Should reference Panama's note verbale on the outer limits of its
continental shelf (citing the 1980 Panama–Costa Rica maritime treaty or note
ISA/OLA/20247061), tiered secondary (Panama's own submission). This document
is short (a few dozen words after OCR) and has previously been crowded out
by longer documents in ranking — a real answer here is a genuine sign of
improvement, a refusal is the known failure mode.

## I. Language duplication

**20. What does ISBA/17/A/2 say?**
Should answer once, in English, without citing the same page repeated across
Spanish, French, Arabic, Russian or Chinese versions (this document has six
full language versions, 14,700–19,200 words each per language — genuine
duplicate-language material, a real test of the collapse-by-language logic).
Wrong: citations listing the same page number under more than one language
for what is otherwise the same content.

---

## How to use this

Run all 20 against the live endpoint, record the raw JSON (answer +
citations), and grade each against its criteria above — pass / partial /
fail, not just "looks fine". Categories B and C are expected to fail today;
re-running this exact set after any recency or model change is what tells us
whether that change actually helped, rather than just feeling different.
