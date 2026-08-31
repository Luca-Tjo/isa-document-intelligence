"""
Label EVERY document primary or secondary, not just the curated 1,892.

WHY
---
Luca, 2026-08-24, on his IT colleague's suggestion of an AI reranker:
"extending primary/secondary labelling makes sense so that it can work with the
reranker."

He is right, and the labelling is the safety half of that pairing. A reranker
judges RELEVANCE. It cannot judge AUTHORITY, and those come apart in exactly the
case this project has already been burnt by: the chatbot once cited
ISBA/23/C/12 for text written by the Netherlands, the Republic of Korea and
SJTU. A relevance ranker would score that passage HIGHER, not lower — it is
genuinely relevant. What stops it being quoted as the Authority's position is
the label, plus the instruction in the Worker's prompt to attribute rather than
assert.

So: ranking decides what surfaces, labelling decides how it may be used. Adding
the ranker without extending the labels would remove a guard rather than add one.

`chatbot_source` covered only the 1,892 documents tiered from Luca's curated URL
list. `content_classification` covers 19,898 of 20,054 (99.2%), which is what
makes corpus-wide labelling possible at all.

THE RULES, IN ORDER, AND WHY EACH EXISTS
----------------------------------------
1. **`relates_to` is set -> secondary.** The 2026-08-13 fix already identified
   these as comments ON another document; that is the definition of secondary.

2. **A recognised document code -> primary.** A document that prints an ISBA
   symbol in its own header IS the Authority's document. This is deliberately
   ABOVE the kind rules, because it is the more reliable signal — see (4).

3. **kind in {member_state_submission, stakeholder_comment,
   contractor_submission} -> secondary.** Unambiguously material sent TO the
   Authority by someone else.

4. **`origin` is NOT trusted on its own.** PROJECT_STATE records that
   `technical_study` is a catch-all whose origin is unreliable — 1,715 marked
   external for a category that is normally ISA's own, with ISA's own numbered
   Technical Study 32 among them. Acting on it mislabelled the Co-Facilitators'
   Mining Code negotiating texts (`ISBA/27/C/IWG/ENV/CRP.1` and family) as
   SECONDARY: outside comments on the Authority's own draft regulations. Origin
   is used only for `statement_or_speech` and `correspondence`, where "who sent
   it" is the whole question and the field is meaningful.

5. **Anything else -> primary**, including documents with no classification at
   all. Consistent with the rest of the project: an unclear case is kept in the
   stronger position rather than quietly demoted, and a demotion here is
   invisible to the reader.

The hand-curated `chatbot_source` tier is applied only where it says PRIMARY, or
where the kind rules agree with it. Where it says secondary and rule (2) says
primary, rule (2) wins — that disagreement is the mislabelling described in (4),
because the curated tiering read the same unreliable `origin` field.

Usage:
    python scripts/tier_whole_corpus.py            # report only
    python scripts/tier_whole_corpus.py --apply
"""

from __future__ import annotations

import argparse
import sqlite3
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "metadata.sqlite"

SENT_TO_THE_AUTHORITY = {
    "member_state_submission", "stakeholder_comment", "contractor_submission",
}
ORIGIN_DECIDES = {"statement_or_speech", "correspondence"}


def decide(kind, origin, code, relates_to, curated):
    if relates_to:
        return "secondary", "comments on another document"
    if code:
        return "primary", "prints its own ISBA code"
    if kind in SENT_TO_THE_AUTHORITY:
        return "secondary", f"kind: {kind}"
    if kind in ORIGIN_DECIDES and origin == "external":
        return "secondary", f"external {kind}"
    if curated == "secondary":
        return "secondary", "curated from ISA's pages"
    if curated == "primary":
        return "primary", "curated from ISA's pages"
    if kind:
        return "primary", f"kind: {kind}"
    return "primary", "no classification, defaults primary"


def init(connection: sqlite3.Connection) -> None:
    columns = [row[1] for row in connection.execute("PRAGMA table_info(classified)")]
    if "tier" not in columns:
        connection.execute("ALTER TABLE classified ADD COLUMN tier TEXT")
        connection.commit()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    connection = sqlite3.connect(DB_PATH, timeout=60)
    init(connection)

    rows = connection.execute("""
        SELECT cl.row_key, cc.kind, cc.origin, cl.canonical_code, cl.relates_to,
               cs.tier, cl.chatbot_eligible
        FROM classified cl
        LEFT JOIN downloads d ON d.row_key = cl.row_key
        LEFT JOIN content_classification cc
               ON cc.sha256 = d.sha256 AND cc.error IS NULL
        LEFT JOIN chatbot_source cs ON cs.row_key = cl.row_key
    """).fetchall()

    updates, tally, reasons, in_scope = [], Counter(), Counter(), Counter()
    for row_key, kind, origin, code, relates_to, curated, eligible in rows:
        tier, why = decide(kind, origin, code, relates_to, curated)
        updates.append((tier, row_key))
        tally[tier] += 1
        reasons[(tier, why)] += 1
        if eligible == 1:
            in_scope[tier] += 1

    print(f"rows labelled: {len(updates):,}")
    for tier, count in tally.most_common():
        print(f"  {tier:<10} {count:,}")
    print("\nof the chatbot-eligible rows:")
    for tier, count in in_scope.most_common():
        print(f"  {tier:<10} {count:,}")
    print("\nby reason:")
    for (tier, why), count in reasons.most_common(12):
        print(f"  {tier:<10} {why:<38} {count:,}")

    disagreements = connection.execute("""
        SELECT COUNT(*) FROM classified cl JOIN chatbot_source cs
          ON cs.row_key = cl.row_key
        WHERE cs.tier = 'secondary'
          AND cl.canonical_code IS NOT NULL AND cl.canonical_code != ''
          AND (cl.relates_to IS NULL OR cl.relates_to = '')""").fetchone()[0]
    print(f"\ncurated 'secondary' overridden to primary by the code rule: "
          f"{disagreements:,}")

    if not args.apply:
        print("\nReport only. Re-run with --apply.")
        connection.close()
        return

    connection.executemany(
        "UPDATE classified SET tier = ? WHERE row_key = ?", updates)
    connection.commit()
    print("\nApplied to classified.tier.")
    connection.close()


if __name__ == "__main__":
    main()
