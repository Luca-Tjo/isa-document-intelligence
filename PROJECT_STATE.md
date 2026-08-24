# ISA Document Intelligence Platform â€” project state

Last updated 2026-08-24. Read this first when picking the project up.

Companion to `README.md` (what the tool is) â€” this file records **where the work
got to, what was decided and why, and what is still wrong**.

> **Keep this current.** Update it with every push: move steps between the status
> table, add bugs to the bug section once fixed, and add or clear entries under
> known problems. It is the only place the reasoning behind decisions is written
> down, and it is what makes the project resumable by someone starting cold.

---

## Where the build is

| Step | State |
|---|---|
| 0 Â· Local toolchain | Done |
| 1 Â· Cloudflare + GitHub | Done |
| 2 Â· WordPress metadata harvest | Done |
| 3 · Classifier | Done; restructured to Option B, still being refined |
| 4 · Download, dedupe, upload to R2 | Done |
| 5 · Text extraction, AI titles, embedding | Done |
| 6 · RAG query Worker | **Done — live and answering** |
| **7 · Cron job and backfill** | **Not started — next** |
| **8–9 · Document browser and chatbot UI** | **Not started** (only the local review page exists) |

**Live:** `https://isa-documents.ltjossem.workers.dev/ask?q=your+question`
Hybrid retrieval — Vectorize semantic plus D1 FTS5 keyword, merged by Reciprocal
Rank Fusion — over 90,046 passages of ISA session documents, citing document
code, page number and a verbatim excerpt.

**Spent so far: ~$3.50 one-time.** Running cost ~$0.40/month.

### Corpus figures, 2026-08-12

| | |
|---|---|
| Files | 24,457, deduplicated to 19,920 blobs, all in R2 |
| Pages extracted | 171,667 (54M words, plus 1.67M recovered by OCR) |
| Passages built | 188,020 |
| Passages embedded in Vectorize | 188,020 (100%) |
| Passages searchable in D1 (Sessions only) | 90,046 |
| Documents after grouping language versions | ~9,800 |
| Top-level folders | 15 |
| Unsorted | 2,638 files / 2,246 blobs / 1,959 documents |
| Completeness vs ISA catalogue | 2 missing, both absent from ISA's site too |

**Unsorted is three different numbers and it matters which is quoted.** 2,638 rows
in `classified` (one per file, so six language versions count six times); 2,246
unique blobs after deduplication; 1,959 document groups, which is what the review
page displays and what a reader actually sees. An earlier version of this table
said 2,797, which matches none of them — the lineage of the real figure is 4,107
before the Option B rules, 2,916 after them, 2,638 once observer applications and
stakeholder submissions were subfoldered.

Detail behind those figures: 24,457 files downloaded with zero failures,
deduplicated to 19,920 unique blobs (4,537 collapsed, 18.6%), all verified
byte-identical in R2 on sample. 4,770 pages (2.78%) were scanned and have been
OCRed.

---

## Architecture decisions worth not re-litigating

**Storage is keyed by content hash, not folder path.** R2 objects are named
`docs/{sha256[:2]}/{sha256}.{ext}`. Folder structure lives in D1. This means
reorganising folders is a database UPDATE, not thousands of object copies â€” which
matters because the structure has already been reorganised three times. Identical
content is stored once automatically.

**Embedding model is `@cf/baai/bge-m3`, 1024 dimensions.** The dimension count was
*measured*, not assumed, because a Vectorize index's dimensions are permanent.
Chosen over Cloudflare's default `bge-base-en-v1.5` because that model is
English-only and 26% of the corpus is not English. Verified working: an English
query returned a French passage as its top match at 0.753.

**Display labels use U+2013 EN DASH**, not a hyphen or em dash:
`ISBA/27/C/4 â€“ Title of Document`. Pinned in `wrangler.toml` as
`LABEL_SEPARATOR` and asserted by the Worker health check.

**Folders vs collections.** A folder is where a file lives (one); a collection is
a way of finding it (many). Without the split, a file linked from both
`documents` and `mining_code` lost its Mining Code identity â€” that collection
showed 1 document instead of 523.

**Threads, not submitters.** Draft-regulation submissions are filed under the
regulation they discuss (`Draft-Regulations/DR-33/`), not the country that sent
them. 2,926 submissions across 156 regulations.

---

## Things learned about the corpus that are written down nowhere else

- **Language versions contain identical content.** For search, only the English
  version is needed; the other five are redundant. 949 document groups have four
  or more language versions.
- **`sb-` and `fm-` are the same series in two languages** â€” *seabed* (English)
  and *fonds marins* (French). Confirmed by matched numbering (`sb-20-3` /
  `fm-20-3`). Without this, 119 French documents would be indexed as English.
- **`IPW`** = Indicative Plan of Work. **`CFP`** = Call for Proposals (kept in the
  corpus).
- **ISA covers print the document symbol split around the organisation's name**:
  `ISBA International Seabed Authority /25/FC/2`. See the bug section below.
- **The WordPress `media` API is useless for titles** â€” 30/30 sampled titles were
  byte-identical to the filename slug. The real catalogue is the `documents` post
  type (1,800 entries with canonical codes).
- **3,422 files are named only by UN symbol number** (`2603309A`), which encodes
  nothing about session or body.
- **Six ISA publication pages return HTTP 500** but still render their content
  before crashing â€” the file links are in the markup. Reported to IT; list in the
  commit history.
- One `status=private` row was a **WordPress database export left in the public
  uploads directory**, containing an admin email. Excluded by ID `4647` and
  flagged to IT.

---

## Bugs found and fixed â€” worth knowing so they are not reintroduced

**Document symbols read from the wrong place (37.3% wrong â†’ 0.8%).**
UN documents cite other documents on page 1. The extractor took the first ISBA
code it found, often a citation. Restricting to the header helped; the real fix
was realising the symbol is printed split around the organisation name, so the
pattern never matched the actual symbol. ~1,000 documents had been assigned
another document's code, which would have produced confidently wrong citations.

**68 rows silently lost on CSV load.** The CSV's `id` column was used as the
primary key, but 247 rows have a blank id; SQLite auto-assigned values that later
collided with real ids, and `INSERT OR REPLACE` overwrote them. Now uses a
synthetic key and asserts `stored == parsed`.

**Harvester marked incomplete work as done.** A failed request was
indistinguishable from reaching the end of a result set, so one network blip could
silently truncate a post type forever. Now verifies against the API's own
`X-WP-Total`. Covered by `scripts/test_completion_guard.py`.

**Chunks of 1.7 million characters.** `(cid:0)(cid:0)â€¦` is what pdfplumber emits
for broken font encodings. Because the run has no spaces it counted as one
"word", so word-based limits never fired. Chunks are now capped by characters and
unmappable pages are discarded.

**Scanned-page test was wrong.** The plan said "fewer than 100 words = scanned",
which flags 30% of pages â€” title pages, tables. The correct test (no text AND an
image present) gives 2.3%. That is the difference between OCR costing ~Â£70 and
~Â£0.70.

**Embedding batches sized by count, not content — and then by a guessed budget.**
25 passages is 19,000 tokens of English but 75,000 of Chinese. Batches moved to a
character budget of 40,000, assuming the worst case was one token per character.

That assumption was wrong and the bug survived it, leaving 50 passages unembedded
until 2026-08-12. Measured on real Chinese text, 36,258 characters produced
**60,575 tokens — 1.67 tokens per character**, against a 60,000-token limit.

The lesson is not "40,000 was the wrong number". It is that **a guessed budget is
not a guarantee**. The budget is now 30,000 as a first approximation, but the
actual guarantee is that a batch rejected for length is **split in half and
retried** until it fits, which holds for any script. Note `oversized()` splits
only on a context-length rejection — halving a batch that failed authentication
would just fail twice.

The split is done by recursion inside the worker, deliberately *not* by pushing
halves back onto the list being iterated over. That is the mistake that produced
41,621 spurious failures in the D1 uploader.

**glm-4.7-flash returned nothing.** It is a reasoning model: it spent its whole
token budget deliberating and produced no answer, costing $0.04 across 200
documents before this was noticed. Cloudflare's catalogue does not mention this.
`llama-3.1-8b-instruct` answers directly and parsed 199/200.

**Document series sorted as text, not numbers.** ISBA/2/C/10 appeared before
ISBA/2/C/3, because "1" precedes "3" character by character. The review page now
splits the code into parts and compares the numbers as numbers, with sub-types
ordered after the plain series (…/9, then /L.1, then /CRP.1) as ISA lists them.

---

## Known problems, unresolved

0. **OCR IS NEEDED — this is now the highest priority.** 4,770 scanned pages
   (2.78%) were dismissed as negligible. They are not: they cluster in the OLDEST
   documents, and because they yield no text they get no language, no document
   code, and land in the wrong folder.

   Worked example — `ISBA_A_L1_REV1.pdf` is the English version of a Session 1
   document. It is in the corpus, 6 pages, all scanned, 0 words extracted. It was
   therefore filed under `Publications` with no code and no language, and Session 1
   appeared to have no English documents at all. Luca spotted this by checking the
   ISA website directly.

   **Everything derived from text fails silently for these documents.**

   **STATUS 2026-08-24: 4,770 of 4,821 scanned pages now carry OCRed text.**
   The 51 outstanding are the 33-page `1971 UN Report` plus 18 pages across 5
   documents that only became visible once the reader fixes below gave them
   page rows at all. See "Readers that fail quietly".

   **SOLVED 2026-08-07 — OCR running.** `scripts/ocr_scanned.py` renders pages
   with pypdfium2 and sends them to `@cf/meta/llama-3.2-11b-vision-instruct`.
   Verified as genuine transcription before the full run: output contains real
   document numbers and wording (`Note No. ISA/EOSG/2020/184`, `Government of
   Tuvalu … MFAT: 149/19`).

   **The licence gate is not in the dashboard.** Cloudflare gates Meta's models
   behind an agreement accepted by sending the model the single word `agree` —
   there is no UI control, which is why it could not be found. See
   `scripts/accept_llama_licence.py`. Only the account owner should run it.

   **When OCR finishes, re-run the downstream steps** so these documents gain
   what the readable ones already have:
   `recheck_codes --apply`, `detect_language --apply`, `classify`,
   `apply_enrichment`, `build_chunks`, `embed_chunks`, `generate_review`.

   Models tried and rejected on the way:

   | Model | Outcome |
   |---|---|
   | `@cf/meta/llama-3.2-11b-vision-instruct` | HTTP 403 — requires accepting a model licence, which is the account owner's decision |
   | `@cf/moondream/moondream3.1-9B-A2B` | HTTP 400 — rejects the image payload format |
   | `@cf/llava-hf/llava-1.5-7b-hf` | Runs, but **describes** images rather than transcribing them |

   The llava result is the trap: it returns fluent prose such as *"The
   International Seabed Authority is an organization that regulates… The document
   is written in English and is addressed to…"*. That is a caption, not the page
   text. Storing it would fill the search index with plausible-sounding content
   that is not in the documents. Three test pages were written and reverted.

   The response field name `description` rather than `response` is the tell that
   a model is captioning rather than transcribing.

   **Options, in order of preference:**
   1. **Tesseract** — free, local, purpose-built for OCR, no licence and no API.
      Needs installing but avoids every problem above.
   2. **Accept the Llama Vision licence** in the Cloudflare dashboard, then set
      `MODEL` back in `ocr_scanned.py`. One click, already-paid account.
   3. **Gemini Flash Vision** — needs a Google API key; roughly £0.70 for the
      corpus.

   Whichever is chosen, **verify the output is a transcription, not a summary**,
   before running it across 4,770 pages.

1. ~~`Other/` holds 2,801 files (11.5%).~~ **Reduced to 1,538 (6.3%) on
   2026-08-07.** Once documents had AI-recovered titles, they could be
   classified by what they *are* rather than by filename — `PEW_1` sorted by
   "Application for textual proposal to amend Regulation 97" rather than by four
   meaningless letters. See `scripts/reclassify_other.py`.

   Rule ordering matters: what a document IS beats what it is ABOUT. "Statement
   by the Secretary-General on Environmental Management" belongs in Statements,
   not Environmental — the subject remains findable through collections.

   The 1,538 remaining are genuinely miscellaneous — "Definitions of Key Terms",
   "CenSeam Project: Assessing Biodiversity Patterns on Seamounts", "Status of
   the Endowment Fund". Forcing them into invented categories would be worse
   than leaving them; all have real titles and are findable by search. 127 have
   no title at all and are the only ones worth revisiting.
2. ~~4,932 files have no detected language.~~ **Fixed 2026-08-07** — detected from
   document text rather than filenames. Script identifies Russian, Arabic and
   Chinese outright; function-word frequency separates English, French and
   Spanish. Agreed with the existing filename-derived language on 18,085
   documents, filled 4,067 gaps and corrected 269 wrong guesses. Coverage
   79.8% → 96.5%. The remaining 865 are scanned or garbled pages with too little
   text to judge. See `scripts/detect_language.py`.
3. **~4,000 passages are garbled Russian** â€” legacy PDFs with broken character
   encoding. Since language versions duplicate content, the fix is to exclude
   non-English from chatbot results rather than repair the text.
4. **662 documents still show a raw filename** as their label.
5. **Duplicate-language results** â€” the chatbot will return the same passage in six
   languages unless filtered. Filter at query time by joining chunk â†’ language in
   D1; no re-embedding needed.
6. **The `isba` document group has 69 files** wrongly merged â€” documents named just
   `isba` with no distinguishing code.
7. ~~D1 has no data in it yet.~~ **Done 2026-08-12.** 90,046 Sessions passages
   uploaded with FTS5 enabled, after six faults in succession — see the commit
   history for 11–12 August. **D1 still holds no document catalogue**: only
   `chunks` and the FTS index. The browser (steps 8–9) needs `classified`
   uploaded before it can list anything.
8. **Duplicate rows in the browser.** Two causes, both visible on `ISBA/31/A/L.1`:
   the same content appears under several CSV rows so one file shows three times;
   and the same document appears as two entries because one row grouped by
   canonical code and another by filename. Fix: group by canonical code where one
   exists, and collapse files sharing a SHA-256. Note `2606740E` and `2607488E`
   are genuinely different issues of the same document — do not merge those.
9. ~~Completeness has not been verified against isa.org.jm.~~ **Verified
   2026-08-07.** Every code in ISA's own `documents` catalogue was compared
   against ours:

   | | |
   |---|---|
   | Codes ISA catalogues | 1,488 |
   | Codes we hold | 1,637 |
   | Missing, predating our CSV cutoff | **2** |

   The two — `ISBA/16/LTC/7` and `ISBA/26/LTC/7` — have no file attached on ISA's
   own pages, so they are absent from ISA's site rather than from our copy. A
   further 29 postdate the CSV and are the cron job's responsibility.

   We hold *more* codes than ISA catalogues because filenames yield codes for
   documents the catalogue never listed.

   The audit found a real bug: ISA punctuates joint documents inconsistently
   (`ISBA/12/A/7- ISBA/12/C/9`, no space before the hyphen), and splitting titles
   on `" - "` dropped the second code. Seven documents looked absent when all six
   of their language versions were present. Codes are now found by scanning the
   whole title, recovering 525 secondary codes.

10. ~~50 passages never embedded.~~ **Fixed 2026-08-12. Vectorize now holds
    188,020 of 188,020 — verified against the live `/health` endpoint, which
    initially still read 187,970 because the index count lags a few minutes
    behind an upsert.** The diagnosis is kept below because the reasoning matters
    more than the fix.

    All 50 embedded **one at a time**. Batched as the script built them, both
    batches failed:

        HTTP 400: Max context reached 60,575 tokens but model supports only 60,000

    36,258 characters produced 60,575 tokens — **1.67 tokens per character**.
    `CHAR_BUDGET` is 40,000, which is comfortable for English and roughly 67,000
    tokens of Chinese. This is the *same* bug already recorded as fixed under
    "embedding batches sized by count, not content": moving to a character budget
    fixed the general case, but 40,000 characters is still over the limit for the
    densest script in the corpus. 48 of the 50 are Chinese.

    **Nothing searchable is missing.** The affected documents are ISBA/3/A/4 and
    ISBA/3/A/5 (Chinese), a Chinese document in `Unsorted`, and two English
    passages in browse-only `Membership-and-Elections`. Every other language
    version of both ISBA documents is fully embedded — English 28/28 and 16/16 —
    so the content is retrievable, and bge-m3 is multilingual, so a Chinese
    question still reaches the English text.

    **The fix applied:** split the batch in half and retry on a context-length
    400, as `upload_chunks_to_d1.py` already does for `SQLITE_TOOBIG` — robust for
    any script rather than tuned for one, and no slower for English. `CHAR_BUDGET`
    also dropped to 30,000 so the common case does not need the retry. Verified
    offline against a stub before running: an oversized batch recovered all 25
    rows in 7 calls, a batch that fits was not split, and a single passage too
    long to split failed once rather than recursing forever. The real run then
    embedded all 50 with zero failures.

    Side observation worth checking during the browser work: the Chinese versions
    produce far more passages than the English (50 vs 28, 33 vs 16), and one page
    yielded eleven overlapping fragments each one word shorter than the last
    (`idx 9`–`19` on page 13 of ISBA/3/A/5). The chunker's sliding window looks
    wrong for Chinese, which inflates the index with near-duplicates.

11. ~~Document codes are worn by files that only CITE them.~~ **FIXED
    2026-08-13. 767 files demoted, 8,884 passages removed from D1 (90,046 →
    81,162). Verified: the contractors question now cites ISBA/16/LTC/3,
    ISBA/11/A/4, ISBA/28/C/3 and ISBA/21/A/2 — genuine Secretary-General reports
    — where it previously cited ISBA/23/C/12 for text belonging to the
    Netherlands, the Republic of Korea and SJTU.** See
    `scripts/fix_citation_codes.py`; the full list is in
    `data/citation-code-review.html`. Diagnosis kept below.

    **The rule took four guards, and every one came from a spot-check rather
    than from reasoning ahead.** The first version demoted 1,137 files. Reading
    a random 30 showed roughly a quarter were genuine documents:
    `ISBA_29_FC_2` IS ISBA/29/FC/2, `ISBA_A_3 - CH` is the Chinese version of
    ISBA/1/A/3, `sba24c7-s` is ISBA/24/C/7 mistyped — the filename parser simply
    recognises a narrower set of spellings than ISA uses. A second sample caught
    `2519506E` and `2519506F`: ISA names its OWN published documents by UN symbol
    number with a language letter, and no stakeholder submission is ever named
    that way. Guards 2 and 3 saved 242 and 128 files respectively.

    **Do not "simplify" this to one test.** Each guard protects documents the
    others do not.

    `ISBA/25/C/WP.1` is currently the canonical code of **181 distinct files**.
    Two are the draft regulations; the rest are comments on them from IUCN,
    Italy, NORI, OceanCare, Portugal and the United States. `ISBA/30/C/CRP.1`
    has 179, all Pew comments on individual draft regulations. 97 codes are held
    by more than eight distinct files.

    **Confirmed reaching answers.** Asked which contractors hold nodule
    contracts, the chatbot cited `ISBA/23/C/12` page 3. The passages on that page
    come from files named `Netherlands`, `ROK` and `SJTUEn` — a country's
    submission quoted as the Authority's official document. This is the failure
    the document-symbol fix was meant to prevent, reached by a different route.

    **Cause.** The code is read from document text. A real ISA document prints
    its symbol at the top; a comment letter has none, so the first ISBA code
    anywhere in it wins — and in a comment that is always the document being
    commented on. The Netherlands file reads "Further to the invitation by the
    Secretariat (ISBA/23/C/12)" in paragraph 1. Restricting extraction to the
    header fixed this for documents that HAVE a header symbol; it cannot help
    where there is none.

    Not ISA's doing: Luca confirmed their site lists comments separately from the
    document. The genuine catalogue post for ISBA/25/C/WP.1 links exactly six
    files, one per language.

    **The discriminator, and why not a blanket rule.** A text-derived code that a
    `catalogue`- or `filename_code`-sourced file ALREADY claims is a citation.
    Measured: 1,137 files demoted, 133 kept. The 133 are `ISBA/1/A/1`,
    `ISBA/1/A/5`, `ISBA/1/A/L.1/Rev.1/Corr.1` and the rest of the Session 1 and 2
    founding documents recovered by OCR — the very documents whose absence Luca
    caught by checking isa.org.jm. **Distrusting text-derived codes wholesale
    would delete exactly those.**

    **Preserve, do not clear.** The extracted code moves to a `relates_to`
    column. It is wrong as an identity and correct as a relationship, and it is
    the link needed for the folder structure requested on 2026-08-13.

    **Cost, as applied.** 767 files across 636 blobs, 8,884 passages — 9.9% of
    the 90,046 then in D1. Those documents stay fully browsable and
    downloadable; they stop being quotable as the Authority's words. Which is
    what Luca asked for: "the documents that should be used are just the
    official documents not the comments on them."

    **Still outstanding after this fix:**
    - The 767 keep their `Sessions/` folder path. They are no longer
      chatbot-eligible, but they sit in the wrong place until the restructure
      files them under the document they comment on.
    - `--purge-d1` must read the affected rows from `relates_to`, not by
      recomputing the rule. `--apply` clears `canonical_code`, so recomputing
      afterwards matches nothing and the purge silently does no work. It did
      exactly that once before this was corrected.
    - Answers can still cite a document with **no code at all** — two of the
      eight citations in the verification run showed `(none)`, labelled only by
      title. Worth deciding whether an uncoded document should be quotable.
    - Language duplicates remain unfiltered: that same run quoted ISBA/17/A/2 in
      Spanish and ISBA/19/A/2 in French to answer an English question. Known
      problem 5.

12. **The `isa_dr_document` harvest linked unrelated files.** Post 56282, titled
    "Draft regulations on exploitation of mineral resources in the Area
    (ISBA/25/C/WP.1)", links three files: `Finance-Committee_Opening-Remarks_MSG_JULY-2026.pdf`,
    `MSG_Assembly_OpeningRemarks_27072026.pdf` and
    `Closing-Remarks-MSG-Assembly-31072026.pdf` — 2026 opening remarks attached
    to a 2019 draft-regulations post. Found in passing on 2026-08-13; the scale
    across the other 140 `isa_dr_document` posts is unmeasured.

---

## How ISA organises its OWN site — align to this

Harvested from their API. Their post types are their top-level categories and
their taxonomies show how they subdivide. Worth matching rather than inventing
our own vocabulary.

| ISA post type | Count | Ours |
|---|---|---|
| `documents` | 1,800 | Sessions ✓ |
| `statements_speeches` | 230 | inside Submissions |
| `isa_dr_document` | 141 | Mining-Code ✓ |
| `publications` | 129 | Technical-Studies ✓ |
| `stakeholder_response` | 95 | Submissions ✓ |
| **`maps`** | **42** | **no Maps folder — add one** |
| `contractor` | 32 | Contractor-Submissions ✓ |
| `briefing_papers` | 30 | scattered |
| `mining_code` | 18 | Mining-Code ✓ |
| `brochures` | 14 | scattered |

Three things their taxonomies settle:

- **`contractor-category` is Polymetallic Nodules / Polymetallic Sulphides /
  Cobalt-Rich Ferromanganese** — exactly the mineral split Luca asked for, so our
  choice matches ISA's own scheme rather than being an invention.
- **ISA organises statements and workshops BY YEAR** (`statements_speeches_year`,
  25 terms; `workshop_year`, 17 terms). That is their answer to the time
  hierarchy question — use years, not sessions, for those two.
- **`publications_category` subdivides publications** into Technical Studies,
  Workshop Reports, Selected Decisions, Discussion Papers, Special Publications,
  General. "Selected Decisions" explains the "Selection of Decisions and
  Documents of the Nth Session" files — ISA treats them as a publication, not a
  session document.

Still to align: add `Maps/` (with ISA's `map_category`: Exploration Area,
Reserved Area, and mineral/region combinations), and subdivide
Technical-Studies-and-Publications using `publications_category`.

## FULL RESTRUCTURE REQUESTED — read this before touching folders

2026-08-11. Luca: "other than the sessions it is a mess and extremely hard to
navigate." The subject-based folders were built from filename and title patterns
rather than from what documents actually contain, and it shows.

**Target structure he asked for:**

```
Sessions/                                  (works today, leave it)
Workshops/                                 + subfolders per workshop
Protection-of-the-Marine-Environment/
    REMPs/                                 + subfolder per region
    Environmental-Impact-Assessments/
    Environmental-Thresholds/
Marine-Scientific-Research/
Capacity-Development-and-Training/         + subfolders
Technical-Studies/
Internal-Documents/
Legal-Documents/
Contractor-Submissions/                    + subfolder per contractor
```

Constraints: **not too many top-level folders**, and grouping must come from
reading document CONTENT, not filename patterns. Present options before building.

**DECIDED 2026-08-11 — the chatbot reads Sessions/ ONLY.**

Luca, after reviewing the submission folders: "for the chatbot for now only use
the documents which are in the sessions as inputs."

    chatbot inputs   14,134 files   123,365 passages (66%)
    browse-only      10,324 files

`chatbot_eligible` is set accordingly on `classified`. Everything outside
`Sessions/` remains fully browsable and downloadable; it simply cannot be quoted
back as an answer.

This is a good boundary regardless of the tidying still outstanding: session
documents are ISA's official record, so an answer drawn from them carries the
Authority's own words rather than one delegation's proposal. Revisit once the
submission folders are settled — some material outside Sessions (technical
studies, REMPs, the Mining Code) is authoritative and worth including later.

**Two-tier corpus for the chatbot.** Luca: "only certain documents should be used
as input, not all the random submissions." Authoritative material (decisions,
regulations, standards, technical studies, REMPs) should answer questions;
individual country and NGO submissions should be browsable but excluded from
chatbot retrieval, or at least ranked below. This is a `chatbot_eligible` flag on
`classified`, applied as a Vectorize metadata filter at query time. No
re-embedding needed.

**DECIDED 2026-08-11 — Option B. Build this:**

```
Sessions/                                 ~14,000  (works today, leave alone)
Member-and-Stakeholder-Submissions/       by country / organisation
Protection-of-the-Marine-Environment/
    REMPs/{region}/                       a subfolder per region even when small
    Environmental-Impact-Assessments/
    Environmental-Thresholds/
Mining-Code-and-Regulations/
Contractor-Submissions/{mineral}/         BY MINERAL TYPE, not per contractor
Workshops/{workshop}/
Capacity-Development-and-Training/
Marine-Scientific-Research/
Technical-Studies-and-Publications/
Legal-and-Governing-Texts/
Internal-and-Administrative/
```

Eleven top level. `Member-and-Stakeholder-Submissions/` deliberately separates
comments, statements and proposals from authoritative texts — which makes the
chatbot split structural rather than a hidden flag. Everything in that folder is
browse-only; everything outside it is chatbot-eligible.

Luca's answers to the two open questions:

- **REMP regions get their own subfolders even when small.** Extract the region
  from document content: Clarion-Clipperton Zone, Mid-Atlantic Ridge, Northwest
  Pacific, Indian Ocean.
- **Contractors group by MINERAL TYPE**, not one folder per contractor:
  polymetallic nodules, polymetallic sulphides, cobalt-rich ferromanganese
  crusts. Avoids ~20 folders holding one document each.

Grouping must be driven by reading document CONTENT. The current subject folders
were built from filename and title patterns, which is why they are a mess. The
full text of every document is already extracted and in `pages`.

**REQUESTED 2026-08-13 — file comments WITH the document they comment on.**

Luca: "it would be good to have the file structure like this. Document and
comments on that specific document in the folder."

    Sessions/Session-23/Council/ISBA-23-C-12/
        ISBA/23/C/12                        the document itself, six languages
        comments/
            Netherlands, Republic of Korea, SJTU, ...

This converges with the document-code contamination fix below, and the two
should be built together. The wrongly-extracted code is exactly the link this
structure needs: a file titled `Netherlands` carrying `ISBA/23/C/12` is wrong as
an IDENTITY but correct as a RELATIONSHIP. So the fix must **preserve the
extracted code in a `relates_to` column rather than discard it** — clearing it
outright would destroy the information required to build what he has asked for.

Note the ordering constraint: a comment filed inside the document's folder is
still browse-only and must NOT become chatbot-eligible by virtue of sitting
under `Sessions/`. Eligibility has to follow `relates_to` being empty, not the
folder path, once this lands.

**Feedback from the second review round, still to action:**

- DELETE the `Decisions` folder and `Session-Documents-Undated`
- 11 documents marked REMOVE (mostly draft decisions on marine environment policy
  and Panel decisions) — see `isa-feedback (1).txt`
- "Selection of Decisions and Documents of the Nth Session" appears once per
  language and should consolidate into one entry per session, in a general
  folder for that session
- `ISBA_A_2 - CH` is the Chinese version of ISBA/1/A/2 and belongs in Session 1
- Group comments on Regulations and on Standards and Guidelines **by country**
- `Draft-Regulations/DR-4-alt` holds three copies of the same document
- Rules of procedure documents want their own folder
- Jamaica headquarters agreement belongs in admin/legal
- Belgium's national legislative framework needs a home

## Draft-Regulations needs restructuring — next job

Luca reviewed it on 2026-08-11 and could not follow the order or the logic. Five
distinct problems, in priority order.

**1. `DR-2` means nothing to a reader.** It is the second regulation of the draft
exploitation regulations, but the number alone conveys no subject. ISA's own
`draft_regulation` taxonomy is no better — it just says "Draft regulation 2".

The subjects ARE in the corpus: **ISBA/25/C/WP.1** is the draft regulations text,
and each regulation carries a heading such as "Regulation 2 — Scope of
application". Its full text is already extracted, so parse the headings out and
name folders properly:

    Draft-Regulations/Regulation-02-Scope-of-application/

Check ISBA/25/C/WP.1, and the later revisions, for the most current wording.

**2. No time dimension.** Submissions span several years and sessions with no way
to see when. Luca asked for a year hierarchy. Options: `DR-2/2023/`, or keep the
folder flat and sort by date within it. The second is probably better — a
regulation's discussion reads as one thread, and splitting by year would scatter
it.

**3. 348 files sit loose at the top of `Draft-Regulations/`** because their
filename carried no DR number. They should go to `Draft-Regulations/General/`
rather than floating above the numbered folders.

**4. Labels are inconsistent within a folder.** Some read
"DR-2 – Micronesia – Template for Submission…", others just "Application for
textual proposals during the 30th session". The prefix is only added when the AI
title is generic, so distinctive titles keep their own shape and the folder reads
as a jumble. Give every document in a DR folder the same shape.

**5. Submitter names are mangled** — "Ger" for Germany, "Iucn Intervention On"
for IUCN. ISA's API gave us **46 official submitter names** in the `dr_submitter`
taxonomy, already harvested into `cms_terms`. Match extracted names against that
list instead of taking whatever sits beside the DR number in the filename.

---

## Cross-reference against the session pages — the best ground truth available

Luca's suggestion, 2026-08-13: "go to isa.org.jm sessions and cross reference the
documents from each of the tabs."

Each session page carries tabs — Assembly, Council, Finance Committee, **Legal &
Technical Commission**, Statements, Intersessional Work — and each lists document
codes with their titles and a link per language. `ISBA/26/LTC/L.1` appears with
AR, CH, EN, ES, FR and RU. That is exactly the mapping this project has spent
weeks reconstructing from filenames.

    https://isa.org.jm/sessions/26th-session-2020/#technical

**Do not use WebFetch to read these tabs.** It reported twice that no
`ISBA/26/LTC/` codes were present. They are — Luca sent a screenshot. The tab
content sits behind a URL fragment and the summarising step did not surface it.
Use a real browser, or fetch the fragment URL directly and parse the markup.
Our own harvested catalogue settles it independently: **239 LTC-coded entries**
in `cms_posts`, including `ISBA/26/LTC/3`.

The page layout is also a good model for the browser in steps 8-9: the code as
the heading, the title beneath it, and a row of language links.

**HARVESTED 2026-08-13** — `scripts/harvest_session_pages.py`, all 31 sessions,
strictly sequential with a 2-second pause, no failures. 9,490 file links, 1,717
codes. Tab ids are `overview`, `assembly`, `council`, `finance`, `technical`
(= LTC), `statements`, `intersessional`.

**What the cross-reference proved:**

| | |
|---|---|
| Our codes AGREEING with ISA | **8,300** |
| Disagreeing | 1,531 |
| We had no code, ISA supplies one | 22 |

The 1,531 disagreements are mostly **cosmetic, and several favour us**:
`ISBA/21/C/19` against ISA's `ISBA/21/C/19*` (a footnote marker),
`ISBA/20/A/INF.1` against `ISBA/20/A/INF/1` (punctuation), `ISBA/26/C/L.2`
against `ISBA/26/C/L.2 Markup`, and joint documents where ISA prints both codes
(`ISBA/4/C/6 – ISBA/4/A/10`). Ours resolves sessionless codes ISA leaves bare —
we say `ISBA/1/A/6` where the page says `ISBA/A/6`. **Do not blindly overwrite
our codes with ISA's**; treat differences case by case.

**It found 7 more wrongly-demoted files** — `isba-17c` and its variants, listed
by ISA as session documents. Restored. 21 files restored in total today
(14 by the filename guard, 7 by the session pages); 746 remain correctly demoted.

**STILL TO DO: the Statements tab uses different markup.** The document tabs use
`views-row` blocks; Statements uses a Bootstrap **accordion** grouped by agenda
item, with a `<ul>` of links inside each `accordion-body`, and an `<h3>` naming
the organ. Luca asked for a Statements folder per session, so this needs its own
parser. `General` and `Intersessional` likewise remain uncaptured.

**Luca's per-session folders**, confirmed 2026-08-13: General, Assembly, Council,
Finance Committee, Legal and Technical Commission, Statements.

**Statements harvested**: 1,058 files across the 9 sessions that have them, each
with a real identity — "Item 8 – Ireland", "General Statements – Cyprus". 972 of
the 1,017 distinct files were already held, most sitting in `Unsorted` or the
submissions folder with no useful label.

**The other 45 are DEAD LINKS ON ISA'S OWN SITE, not gaps in our corpus.** All
45 return HTTP 404, verified with a browser user-agent, and the URLs we hold are
byte-identical to the hrefs on the live page. 17 on session 22, 9 on session 26,
19 on session 27. List written to `data/isa-broken-links.txt` and given to Luca
for IT — the same route taken for the six publication pages returning HTTP 500.

**This exposed a limit of the completeness check.** "Only 2 documents missing"
was verified against ISA's `documents` post type, which lists coded session
documents. Statements have no code and are absent from that catalogue, so the
check was blind to them entirely. Any future completeness claim should say what
it covered.

**A 404 is not a struggling server.** `download_missing_statements.py` first
counted 404s toward its stand-down rule and stopped after three files. Only 5xx
and network errors indicate the site is in trouble; a 404 is a permanent fact
about one file and the run should record it and carry on.

## Content classification — complete 2026-08-14

19,877 of 19,920 documents read and classified (99.8%). The 43 remaining are 40
with no extractable text and 3 malformed replies.

| kind | total | internal | external |
|---|---|---|---|
| official_document | 10,077 | 10,073 | 4 |
| member_state_submission | 3,743 | 0 | 3,743 |
| technical_study | 2,966 | 1,251 | 1,715 |
| statement_or_speech | 1,475 | 216 | 1,259 |
| stakeholder_comment | 981 | 0 | 981 |
| workshop_report | 209 | 14 | 195 |
| correspondence | 205 | 31 | 174 |

Relationships: 13,074 `none`, 2,282 `proposes_amendment_to`, 1,972
`mentions_only`, 1,788 `comments_on`, 413 `supersedes`, 348 `responds_to`.

**1,972 `mentions_only` vindicates Luca's correction** — that many documents cite
a code without being about it. Filing on the citation alone would have put all of
them in the wrong folder. **1,984 have a genuine relationship AND a named code**,
and those are the ones that belong beside the document they discuss.

**Cost: about $5.68 against $5.51 approved** — roughly 3% over, because
per-document tokens ran slightly above the 1,702 in / 66 out measured on the
50-document sample.

**KNOWN QUALITY PROBLEM: `technical_study` is being used as a catch-all**, and
its origin is unreliable. 1,715 are marked external, which is implausible for a
category that is normally ISA's own. Spot-checking shows why: `ISA-Technical-Study-32`
— plainly ISA's own numbered Technical Study — is marked **external**, and a
"Job description for Associate Marine Technology Officer" and a vendor document
about "compliance and security in critical infrastructure" are both filed as
technical studies. Do not build the Technical-Studies folder from this field
without a second pass. The numbered series (Technical Study 1–33) should be
matched by title against ISA's publications list instead.

## Decisions from 2026-08-13

**Chatbot scope: coded session documents only, FOR NOW.** Luca: "some documents
should be able to be quoted that have no code but these documents are ones that
I will add later, for now it is just the session document the ones with codes."
**To add later: workshop documents, REMPs, environmental thresholds.** These are
authoritative and belong in scope; they are excluded only until the folder work
settles.

**UNCLOS full text should be added to the chatbot corpus.** Luca, noted for
later: "you could also pull the entire text of UNCLOS for the Chatbot to use as
well which I think will be useful for people if they want to ask questions."
Not an ISA document, so it sits outside the corpus pipeline — it needs its own
source, and citations must make clear it is the Convention rather than an ISA
document.

**Languages: keep all of them searchable, collapse duplicates in ANSWERS only.**
Luca: "the chatbot should include answers from other languages", and then "if
you are referencing the french and english version of the same document like
ISBA/25/A/3 then I want only 1 reference."

Implemented in `src/index.js`: the fused pool widens to 40, language versions of
the same document+page collapse preferring English, and citations list one entry
per DOCUMENT with the pages drawn on.

**The collapse key cost an answer before it was right.** Keying on
document+page alone dropped genuinely different content: two files of ISBA/3/A/5
chunk page 1 differently, 16 chunks against 17, so their "page 1" passages hold
different spans. Collapsing them lost the span carrying the 1998 budget and the
answer changed from "$4,703,900" to "not explicitly stated". The rule is now:
pick the winning language per document+page, then keep EVERY passage in that
language. Different languages are the same content; different chunks are not.

**In the BROWSER, show every language.** Luca: "for the actual folders and stuff
I would want you to present all the langues for people to use of an indivudal
document." One row per document, one pill per language. The de-duplication above
applies only to what the chatbot quotes.

## Folder structure — built from ISA's own site, 2026-08-13

Luca asked for the tree to follow isa.org.jm. Their live navigation is **About
the Authority / Our Work / Documents and Resources / Media Centre / Sessions**,
which is NOT the same as their database post types — the post types say how
their CMS is organised, the navigation says how a person is expected to find
things. Build to the navigation.

Confirmed on the site: `Protection of the marine environment` subdivides into
Environmental Impact Assessments, Regional Environmental Management Plans and
Environmental Thresholds — exactly the three Luca named. `Publications`
subdivides into General, Technical Studies, Studies and Reports, Workshop
Reports, Policy Briefs, Discussion Papers, Brochures, Selected Decisions.
**Technical Studies run 1 to 33**, as he said.

## First-review feedback acted on, 2026-08-17 to 2026-08-20

Luca reviewed the proposal page and sent `isa-folder-proposal-feedback.txt`,
30+ items. Rather than patch each one, they were traced to root causes — several
items turned out to be the same bug wearing different titles.

**1. The real duplicate problem is bigger than one hash check.** ISBA/1/A/1
through /A/6 each had two byte-identical uploads at different URLs (an old
harvest and a 2024 re-harvest). Only one URL matched ISA's live session page,
so the pipeline proposed a different folder for each — the same document in
two places, which is what Luca flagged as "already in Assembly - why in both
folders." Root cause and fix: `build_folders.py` used to call `decide()` once
per **row**; it now groups rows into one **identity** first — by (code, ST
code, or byte-identical content) — and decides once per identity, applying the
result to every row in the group. Split-folder blobs: **1,971 → 161**, and the
161 remaining are genuine joint documents that legitimately belong under two
codes (a joint Assembly/Council report), plus 3 from a separate residual below.

**2. Luca corrected the method, not just an example.** Four rows titled
"Environmental DNA Studies..." had **three different sha256 values** — a hash
match alone said they were unrelated. Luca: "for the duplicates you need to
check the actual document content, not only the titles." Checked properly: word
overlap 96.6%, the difference being punctuation and PDF column-reflow order, not
content — a re-exported file, not a different document. `scripts/dedupe_content.py`
generalises this: candidates are documents that already share a (code, language)
or an identical title with more than one distinct sha256 — bounded to ~1,300
groups rather than an all-pairs scan — and a merge requires ≥0.85 word overlap,
verified per pair, not assumed from the title alone. Found **1,133 further
content-duplicate files** corpus-wide, confirming Luca's "this probably happens
for many other cases."

**3. Internal documents have their own code scheme ISA never told the parser
about.** `classify.py`'s `CODE_PATTERN` requires a session number right after
"ISBA"; `ISBA/ST/AI/2020/6` has `ST` there instead, so it never matched.
Confirmed against ISA's own internal-documents page: three series, each
YEAR+NUMBER — `ISBA/ST/SGB` (Secretary-General's Bulletins), `ISBA/ST/AI`
(Administrative Instructions), `ISBA/ST/IC` (Information Circulars).
`scripts/recognize_st_codes.py` found **287 documents** carrying one of these
codes in the text with no code recognised at all, and set it without re-running
`classify.py` — which drops and rebuilds `classified` from scratch and would
have invalidated today's row-keyed work (`folder_proposal`, `content_duplicate`).
Routed to `Internal-and-Administrative/{series}/{year}`. **The regex fix
belongs in `classify.py` eventually; this is the safe interim path.**

**4. One flagged item was NOT a bug — recorded so it is not "fixed" again.**
Luca: "ISBA/7/A/6 should be nested under ISBA/1/A/6 as the french version."
Checked the actual text: ISBA/7/A/6 is a 2001 credentials decision for the 7th
session; ISBA/1/A/6 is the 1994 Rules of Procedure. Different documents, correct
codes, correct labels. Likely a quick misread while scanning a long list.

**5. Submitter name variants merged, verified case by case rather than by
blind substring matching.** 100 submitter folders → 88. African Group (3
variants), BGR, Friends of the President, JOGMEC, USA, WODA, Spain, Brazil and
India (the last confirmed via "DOD (later MOES) India" being the historical name
of the same department also appearing as "Government of India"). **Two
near-matches deliberately NOT merged**: `Japan` stays separate from `JOGMEC`
(a state-owned company, not the country) and `UK` stays separate from
`UK Seabed Resources Ltd` (a contractor) — a naive substring scan flagged both
as candidates and both would have been wrong. Aliasing needed two mechanisms:
an exact-match dict for fixed variants, and a prefix-match list for names
carrying a variable suffix in real submitter text ("BGR Hannover, Germany",
"Friends of the President (United Kingdom)", "Japan Oil, Gas and Metals
National Corporation (JOGMEC)").

**Known residual: `match_technical_studies.py` re-decides its bucket per row,
without the identity-grouping fix.** 3 blobs split as a result (of 24,457) —
same root cause as (1), not yet applied to that script. Small enough to leave
as a documented follow-up rather than block this batch on it.

**Not yet started, from the same feedback round:**
- Member-and-Stakeholder-Submissions grouped by UN region, contractors and
  others separated from states
- Internal-and-Administrative subfolders matching isa.org.jm/internal-documents/
  (now unblocked: ST codes are recognised, so the series/year structure exists)
- Specific documents flagged for deletion ("Administration – the Secretariat",
  the Lodge status report)
- Data-quality notes: bad AI titles ("Halbach" should read "Development of
  Geological Models for the Clarion-Clipperton Zone Polymetallic Nodule
  Deposits"), missing dates on some technical/scientific documents

## Chatbot corpus expanded beyond Sessions, 2026-08-20

Luca defined the standard precisely: "I want the chat bot to use only session
documents and relevant documents that are on the ISA web pages... this should
be from the ISA website" — not our own folder/kind classification. He then
listed ~60 ISA pages by hand for the corpus to be checked against, plus a
local file to verify, plus an explicit ruling: "Include comments or
stakeholder consultation submissions but they should be secondary sources -
tag them as so."

**Verified his local file first, not assumed.** Further-Revised-Consolidated-
Text-Rev.3 (ISBA/31/C/CRP.1/Rev.3) was already in the corpus. The two
versions' endings matched word for word; the 66% word-overlap figure that
looked alarming was docx XML markup noise inflating the raw character count,
not real content difference.

**scripts/harvest_curated_pages.py** and **scripts/harvest_luca_pages.py**
crawl the ISA pages directly (raw HTML fetch, not WebFetch — see the earlier
lesson about tab-pane content). 58 pages, 1,603 file links. Two bugs caught by
checking rather than trusting a zero:
- `equitablesharing.isa.org.jm` links documents with RELATIVE paths
  (`./Documents/...`), which the absolute-URL pattern used everywhere else
  missed entirely.
- "Every single workshop document including all the ones by year" could not
  be scraped from the front page — the WordPress REST API for the `events`
  post type returns the complete archive: 150 events, 733 file links.

Session 31 spot-checked directly against a page Luca named
(`session-31-council-part-1-march-2026`): all 46 files, including the current
draft regulation text, already held. Good evidence the existing session
harvest is thorough.

1,476 of 1,496 distinct curated files were already in the corpus. 20 missing;
14 downloaded, 6 confirmed dead (external 404s/403, plus one more ISA-side
dead link for the IT report alongside the 45 found earlier).

**scripts/tier_chatbot_sources.py** — the "tag as secondary" mechanism.
`chatbot_source` tiers 1,490 documents: 390 **primary** (origin=internal, or
on Internal-Documents/Legal-Documents, which ARE the Authority's own record
regardless of what `origin` guessed — that field has been wrong before),
1,075 **secondary** (comments and stakeholder submissions — kept, per Luca's
instruction, but labelled rather than presented as equivalent to the
Authority's own text). 25 have no content_classification yet; left unset
rather than guessed. Cost to close that gap: under a cent, not yet approved.

**IMPORTANT — this 390/1,075 figure is from the curated-URL-list tiering
only and does NOT include the ~13,431 genuine session documents, which
default to primary as ISA's own official record.** The real primary total
Luca was shown once this was clarified: 13,821 = 13,431 sessions + 390
curated. This script's own output was also silently undercounting because of
the bug described in the 2026-08-24 audit section below — see there for the
corrected, current tier figures.

**"Tag for ease of access" applied via `document_collections`** — the
existing folder-vs-collection distinction, not new structure. 723 documents
now findable under a "Mining Code" collection tag.

**PUSHED TO D1, 2026-08-21 — and a genuine data-integrity bug found and fixed
along the way.**

Luca restated the rule precisely after reviewing what D1 held: "The documents
that the chat bot should use are the ones that I designated that are
documents linked in the URLs I sent you and all the session documents in the
folder that we have as well as the draft regulation rev 3." Checking D1
against that rule directly (not against local bookkeeping) found the
`chatbot_eligible` flag on `classified` was already exactly right — 14,713
documents, matching the target with zero drift — but D1's actual content did
not match the flag.

**A wrong number was reported to Luca before the mistake was caught.** A
first check joined `chatbot_eligible=0` against the LOCAL `d1_sent` tracking
table and reported 27,009 "contaminated" passages still live. That was
wrong: `d1_sent` is cumulative and had never been decremented when the
citation-code fix purged 8,884 rows earlier in the session, so it still
listed chunk_ids for content that was already gone. Spot-checking one
specific example ("REMP Template Proposal", relates_to=ISBA/27/C/37)
directly against D1 showed it was not actually present — the alarming figure
was measuring stale bookkeeping, not reality. Corrected to Luca directly
rather than left standing.

**The trustworthy method: pull every chunk_id live in D1 right now (paginated
query, not local state) and compare that against the document-level target.**
This found the real, smaller gap: 2,025 chunks that should exist and did not
- these had been uploaded once, then evidently purged by an earlier pass,
with `d1_sent` never corrected to reflect it. `scripts/force_upload_missing.py`
inserted exactly those, bypassing the normal upload script's resume check
(which trusts `d1_sent` and would have seen nothing to do).

**Verified, not assumed, that D1 now matches exactly:** re-pulled every live
chunk_id from D1 after the fix and compared against the target set by
content (sha256 → any chatbot_eligible row). 115,641 live, 115,641 target,
zero wrongly present, zero missing.

**Still outstanding:** D1's `folder` column reflects the OLD pre-restructure
layout (`Unsorted`, `Sessions/Session-N/Council`, etc.), not the
`folder_proposal` tree Luca has been reviewing - citations currently show a
stale path. The tier column (primary/secondary) is built into `src/index.js`
but not yet added to D1 or deployed. Both await Luca's go-ahead.

## Thorough completeness audit — 2026-08-24 — COMPLETE, D1 verified exact

Luca, after being told 20 documents were found missing during the 2026-08-21
push: "if you missed 20 documents you might need to double check all the
URLs and make sure that the documents linked there match the documents you
have that are marker chatbot eligible - and the titles and content match
exactly. I dont want this to be messed up and need you to do a thourough
check including the session documents and also for duplicates." Mid-audit,
he also confirmed: "Also the documents from session 31 will be included in
the cron thing we create" — future Session 31 updates are Step 7's job, not
this audit's.

Built `scripts/audit_chatbot_corpus.py`, three independent checks, each
re-derived from a live source rather than trusted from an earlier pass:
`--pages` re-fetches every one of Luca's ~60 pages fresh right now and
checks every file link against `downloads`/`classified`; `--sessions`
cross-references the full `session_page_documents` ground truth (all 31
sessions); `--duplicates` finds chatbot-eligible content sharing a sha256
across rows with conflicting codes.

**Found the real bug behind the missing documents — not a harvesting gap, a
tiering gap.** `scripts/tier_chatbot_sources.py`'s `build()` used `LIMIT 1`
when mapping a file's sha256 back to a `classified` row_key. A single
physical file commonly has more than one classified row (duplicate uploads,
re-issues under a different title), and `LIMIT 1` tagged only one of them —
the others silently stayed untagged and therefore ineligible, even though
they were the same genuine document linked from one of Luca's pages.
Confirmed on `MIT_Financial_Model.pdf`, which has three classified rows;
only one had ever been tagged. Fixed to tag every matching row_key, not
just the first (see the docstring in that file for the full before/after).
This one bug affected far more than the 20 documents that surfaced it — see
figures below.

**Pages audit: gap closed to zero.** Before the fix, 47 links were showing
missing-or-ineligible; after the `tier_chatbot_sources.py` fix and a
re-tag, that fell to 0 real gaps. 2 genuinely new documents were found and
downloaded (China JTRC annexes, via `scripts/download_missing_session_docs.py`-
style ad hoc download, folder `Capacity-Development-and-Training`). The
remaining handful the script flags are confirmed dead links on ISA's own
site (consistent with the existing pattern of 404s already reported to IT),
not gaps in the corpus.

**Sessions audit: 111 documents backfilled.** Cross-referencing all 31
sessions' `session_page_documents` against `classified`/`chatbot_eligible`
found 111 session documents genuinely absent from the corpus entirely.
Downloaded via `scripts/download_missing_session_docs.py`, which pulls
code/session/organ/title straight from `session_page_documents` so each
file lands correctly foldered (`Sessions/Session-N/{organ}`) rather than in
`Unsorted`. 2 legitimate Council presentations were added this way. The
script also confirmed **970 Statements entries are correctly excluded** —
those are tab entries with no attached file (a name and agenda item only),
not missing downloads.

**Duplicates audit: 198 conflicting-code cases, all confirmed legitimate.**
198 chatbot-eligible blobs are shared by more than one row with different
codes. Every one checked is a genuine joint document (e.g. a report issued
jointly to the Assembly and Council under two symbols) — not the
citation-code contamination pattern from the 2026-08-13 fix. No further
action needed; recorded here so this list is not re-investigated from
scratch next time.

**D1 re-synced and verified exact, by the same ground-truth method used on
2026-08-21 (pull every live chunk_id from D1 by paginated query, compare
against the sha256→any-eligible-row target — never trust local `d1_sent`,
proven stale twice now).** After `rebuild_proposal.py` re-ran to pick up the
newly-eligible documents: target 116,509, D1 live 115,641, 868 missing, 0 to
purge. Force-uploaded the 868 via `scripts/force_upload_missing.py` (bypasses
the normal script's stale-`d1_sent` resume check). Re-verified from scratch
afterward: **D1 live = 116,509, target = 116,509, exact match, 0 missing, 0
to purge.**

**Corrected tier figures, current as of this fix** (see
`scripts/tier_chatbot_sources.py` for the mechanism): `chatbot_source` now
holds 1,892 rows — 604 primary, 1,282 secondary, 6 still unclassified (no
`content_classification` row yet; left unset rather than guessed, per the
script's existing rule). `chatbot_eligible` total is 15,100 documents. Note
this 1,892 is still only the curated-URL-list layer of tiering — the
~13,000+ session documents that default to primary are a separate rule in
the Worker's citation logic (`ALWAYS_PRIMARY_PAGES`-style default), not rows
in `chatbot_source`.

**Committed and pushed 2026-08-24** as `529129e`, covering
`scripts/audit_chatbot_corpus.py` (new), `scripts/tier_chatbot_sources.py`
(LIMIT 1 fix), `scripts/download_missing_session_docs.py` (new) and
`data/audit_page_gaps.txt`. `scripts/force_upload_missing.py` was already
committed with `6a39982`. The database state lives in
`data/metadata.sqlite`, which is gitignored by design (10 GB class), and the
D1 push is already live.

## The 6 untiered documents: approved, then found not worth spending — 2026-08-24

Luca approved the ~$0.002 to classify them. **It was not spent, because
checking first showed it would buy nothing**, and the reason is a bug worth
more than the six documents.

`classify_by_content.py` never calls the API when a document has no text —
`if not text: return ... "no extracted text"` short-circuits before `ask()`.
All 6 already carried exactly that error. Running it would have re-recorded
the same failure at a cost of $0.00 and changed nothing. **Approval is not a
reason to spend; the spend has to actually buy something.**

**The real cause: pdfplumber silently reports 0 pages on PDFs it cannot
parse, with no error raised.** `extracted` then stores `page_count=0,
scanned_pages=0, error=NULL`, which reads as a successfully-extracted empty
document. Such a file falls out of *every* downstream step — no text, no
language, no code, no chunks — and critically **OCR never sees it either**,
because `ocr_scanned.py` selects on `scanned=1` and a file with no page rows
has no flags at all. It is invisible to both recovery paths at once.

Scope, measured: **8 blobs of 20,054** carry this signature, 6 of them
chatbot-eligible. Small, but per the standing instruction small subsets have
twice hidden something significant, so each was opened by hand:

| Blob | pypdfium2 says | Actually |
|---|---|---|
| ISBA/15/LTC/4 (ar) | 10 pages, **22,210 chars** | pdfplumber bug — text is right there |
| GEOGRAPHICAL-COORDINATES | 4 pages, 0 chars | genuinely scanned → OCR |
| NV_491-List_of_geographical_coordinates | 8 pages, 0 chars | genuinely scanned → OCR |
| Submit Panamanian Mining Laws | 1 page, 0 chars | genuinely scanned → OCR |
| ISBA/10/A/6 (ru) | `PdfiumError` | file genuinely corrupt |
| ISBA/10/A/10 (ru) | `PdfiumError` | file genuinely corrupt |
| Costa Rica/Chile/France/Panama submission | 4 pages, 0 chars | scanned, browse-only |
| Panama periodic-review amendments | 1 page, 0 chars | scanned, browse-only |

**Nothing is missing from the chatbot's reach.** All three coded documents
were checked language by language, and the English version of each is fully
extracted and chunked — ISBA/15/LTC/4 en 8pp/12 chunks, ISBA/10/A/6 en
7pp/6 chunks, ISBA/10/A/10 en 2pp/3 chunks. Only one language version of
each is lost (Arabic, Russian, Russian). Same reasoning as the 50 unembedded
Chinese passages: check whether the *content* is reachable before treating a
failed file as a gap.

**Fixes worth making, none of them urgent:**
1. `extract_text.py` should treat "0 pages and no error" as a failure to
   record, not a success — and fall back to pypdfium2, which opened 6 of the
   8. That single fallback recovers ISBA/15/LTC/4's Arabic text outright.
2. The 5 scanned ones belong to known problem 0 (OCR), and should be given
   page rows flagged `scanned=1` so the OCR pass can find them at all.
3. The 2 corrupt files should be re-downloaded from ISA and, if still
   broken, added to the dead-link list already given to IT.

## Readers that fail quietly — three fixes and two more bugs found, 2026-08-24

Luca: "do these fixes. Are there any other fixes that we need to do?" The three
were done, and looking for others in the same family found two more — one of
which had been hiding a significant ISA document in six languages.

**The family:** a reader that returns *nothing* without saying so. Every bug
below is the same shape — a step reports success, produces no text, and the
document then falls out of every later stage without ever appearing in a
failure count. The corpus has been bitten by this repeatedly (37% wrong codes,
68 rows lost on CSV load, 50 unembedded passages), and it keeps recurring
because a silent zero looks exactly like a legitimately empty result.

### Fix 1 — pdfplumber's silent zero, and a fallback reader

`read_pdf()` in `extract_text.py` now falls back to **pypdfium2** when
pdfplumber yields no pages, and `extract_one()` records `"no pages readable"`
when both come up empty, so the failure is countable instead of stored as a
successful empty document.

pdfplumber stays the primary reader deliberately — its layout handling is what
the document-symbol extraction was tuned against, and swapping readers
wholesale would risk re-opening the 37.3%-wrong-codes problem. Verified on 12
already-working PDFs before running: page, word and scanned counts identical,
and `real_format` agreed with the stored extension on all **20,034** working
files. The fallback only ever runs where the old path produced nothing.

**Recovered: ISBA/15/LTC/4's Arabic version, 10 pages / 3,241 words**, which
pdfplumber had reported as having no pages at all.

### Fix 2 — the scanned files OCR could not see

Those same files now get page rows flagged `scanned=1` (18 pages across 5
documents), which is what `ocr_scanned.py` selects on. This was not a separate
piece of work: a file with *no page rows* carries no flags, so fixing the
reader is what made them visible. **Zero silent zero-page rows remain**, from 8.

### Fix 3 — the "corrupt" files are ISA's, not ours

`ISBA/10/A/6` and `ISBA/10/A/10`, both Russian, are each **exactly 131,072
bytes — 128 KB precisely — with no PDF end-of-file marker**. Re-downloading
returned byte-identical content and ISA's own `Content-Length` header reports
131072, so the truncation is in the file stored on their server. Not ours to
fix; appended to `data/isa-broken-links.txt` for IT, alongside the 45 dead
links and 6 HTTP-500 pages already reported.

A round power-of-two size is the tell. Checked corpus-wide: these are the only
two of 20,054.

### Bug 4 (new) — HTML error pages stored as PDFs

Two files named `.pdf` are HTML: one the UN ODS landing page, one a literal
`Http Status Code: 404` error page. **The server answered HTTP 200 with an
error page in the body** — a soft 404 — and the downloader checks only the
status code.

This matters more than two files: an error page stored as a document is
*indexable text that appears in no ISA document*. `real_format()` now returns
`html` for them and extraction records `"not a document: HTML page served with
a 200"` rather than storing the words.

### Bug 5 (new) — six major documents lost to a wrong file extension

Seven files named `.doc` are not `.doc`. Six are really **`.docx`**, one is
RTF. The extractor dispatched on the extension, rejected all seven as
"unsupported extension", and they got no text, no code, no language, and sat in
`Unsorted` — the exact cascade that hid the Authority's founding documents
behind unread scans.

The six are **`ltc-wp1rev1` in all six languages — ISBA/24/LTC/WP.1, the LTC's
draft regulations on exploitation of mineral resources in the Area, Part II.**
36,426 words in the English version, ~180,000 across the set. Now read: the
code was recovered automatically from the text on the first pass.

`real_format()` reads the first bytes and, for an OOXML zip, looks inside for
`word/document.xml` / `xl/workbook.xml` / `ppt/presentation.xml` rather than
trusting the name. **Do not "simplify" this to an extension check.**

`--retry-failed` was added to `extract_text.py` at the same time, because the
resume rule skips any blob with an `extracted` row at all — so a fixed reader
could never reach the documents the old reader failed on. It retries rows with
an error **or `page_count = 0`**, since every row written before this fix
recorded no pages and no error, and retrying on the error column alone would
have missed exactly the documents it was built for.

### What remains unreadable, and why that is now honest

14 of 20,054, each with an accurate reason: 9 genuine legacy `.xls`, 2 HTML
error pages, 2 truncated-by-ISA PDFs, 1 RTF with no reader. Previously 8 of
these looked like successes.

**Nothing checked was missing from the chatbot's reach.** Every affected coded
document was checked language by language: `ISBA/15/LTC/4`, `ISBA/10/A/6`,
`ISBA/10/A/10`, `ISBA/6/C/13` and `ISBA/21/C/16` all have a complete, chunked
English version, and `ISBA/21/C/16` has all six languages — its broken row is a
stray seventh file with no language, not a missing translation.

### Deliberately NOT changed: the scanned-page threshold

4 chatbot-eligible briefing papers (`bp1`–`bp4`) are page images carrying 6–19
stray words. The scanned test is `words == 0 AND an image is present`, so a
handful of stray words exempts them, and OCR never looks.

The obvious fix — raise the word threshold — is the trap **already recorded in
this file**: "fewer than 100 words" would flag 30% of pages. Measured again
here, a `<= 10 words` page rule would sweep in **4,573 pages**, roughly
doubling the OCR bill, mostly for section dividers and blank versos.

The safe rule is **document-level, not page-level**: a document where *every*
page yields almost nothing is a scan; a sparse page inside a readable document
is not. That matches exactly **16 blobs** — the 4 briefing papers, a 42-page
ISA financial statement with zero words, and 11 stakeholder submissions.
Not applied: it changes what OCR is asked to process, which is a cost, and
costs are Luca's call.

### Outstanding, all of it awaiting approval because it costs

- **51 scanned pages still hold no text** — the 18 newly flagged plus the
  33-page `1971 UN Report`. The original OCR backlog is otherwise *done*:
  4,770 of 4,821 scanned pages already carry OCRed text.
- **The recovered text is not searchable yet.** ISBA/15/LTC/4 (Arabic) and the
  six ISBA/24/LTC/WP.1 files have text but no chunks, so no embeddings and
  nothing in D1. Chunking is free and local; embedding and the D1 write are not.
- **Whether ISBA/24/LTC/WP.1 should be chatbot-eligible is Luca's decision.**
  It is currently `chatbot_eligible=0` in `Unsorted`, and it was only ever
  there because it could not be read. It is not on his curated URL list and not
  on a session page, so the current strict rule leaves it browse-only — but it
  is the LTC's draft exploitation regulations, which is the kind of
  authoritative text he said should come into scope later.
- **Do NOT re-run `classify.py` to re-route these out of `Unsorted`.** It drops
  and rebuilds `classified`, destroying the row-keyed work (`folder_proposal`,
  `content_duplicate`, `chatbot_source`). Same interim path as
  `recognize_st_codes.py`: set what is needed directly.

## The approved work, and a correction — 2026-08-24 (later the same day)

Luca approved three spends and said to make ISBA/24/LTC/WP.1 quotable. Two of
the spends were done; the third and the eligibility change were **not**, because
checking first showed the document was already in the corpus. Details below.

### Done: OCR, 180 pages, zero failures

Verified as transcription before the full run, per the standing rule — the
first three pages returned a Panamanian note verbale citing `ISA/OLA/20247061`
and a named 1980 Panama–Costa Rica maritime treaty, which is document text, not
a caption. `4,867 of 4,906` scanned pages now carry text.

Recovered outright:

| Document | Before | After |
|---|---|---|
| ISA Briefing Papers 01–04/2015 | 6–19 words | 1,511–3,300 words each |
| ISA financial statement 2020 | 0 words, 42 blank pages | 14,571 words |
| 1971 UN Seabed Committee report | 0 words, 33 pages | 14,901 words |

The four Briefing Papers were already chatbot-eligible and contributing
**nothing**. They are now quotable in substance rather than in name.

`scripts/flag_empty_documents_scanned.py` implements the document-level rule
described above (85 pages across 16 documents), deliberately not the page-level
word threshold that would have swept in 4,573 pages.

### Done: 741 passages embedded, D1 verified exact

783 chunks were built, 589 of them dropped before embedding (see the correction
below), 741 embedded with zero failures at a cost that rounds to $0.00, and the
104 that are chatbot-eligible pushed to D1.

**D1 re-verified from scratch: 116,613 live against 116,613 target, zero
missing, zero surplus.** `scripts/verify_d1_matches_target.py` now does this
check, which had been performed ad hoc three times and got the wrong answer
twice when it leaned on the local `d1_sent` table. **Never trust local
bookkeeping about a remote database** — the script's docstring carries the
reasoning.

### CORRECTION — the six recovered files were already in the corpus

**Luca was told ISBA/24/LTC/WP.1 had been "hiding, never read", and approved
making it chatbot-eligible on that basis.** The files were unread; the DOCUMENT
was not missing. Acting on the approval literally would have put a second copy
of the draft exploitation regulations into the chatbot — exactly what the
de-duplication work exists to prevent. Caught before anything was applied, and
corrected to him directly.

What the check found, in the order it should have been done:

1. The code extracted from the text, `ISBA/24/LTC/WP.1`, is a **citation, not
   an identity**. The document's own words: "The text boxes in the present
   document indicate key changes compared with the text in ISBA/24/LTC/WP.1."
   It is the revision, `ISBA/24/LTC/WP.1/Rev.1` — which the filename
   (`ltc-wp1rev1`) said all along.

   This is the 2026-08-13 citation-contamination bug arriving by a new route.
   `HEADER_CHARS = 400` restricts extraction to a cover page — but **a `.docx`
   has no pages**, so the whole document is stored as "page 1" and the first 400
   characters are running text rather than a cover. The header rule silently
   means something different for Word files than for PDFs. Worth fixing in
   `extract_text.py`; not yet done.

2. ISA's own catalogue lists all three of `ISBA/24/LTC/WP.1`, `/WP.1/Add.1`
   and `/WP.1/Rev.1`.

3. **We already hold WP.1 and Rev.1, each in all six languages, fully extracted,
   chunked and `chatbot_eligible = 1`** — Rev.1's English version is 113 pages,
   47,788 words, 152 chunks. Nothing was missing from the chatbot.

4. Verified by content, per Luca's standing correction ("check the actual
   document content, not only the titles"): the recovered English `.doc` has
   **1.000 word overlap** with the Rev.1 English PDF, against 0.864 for plain
   WP.1 — consistent with Rev.1 being a revision of WP.1.

**So the six stay `chatbot_eligible = 0`,** are recorded in `content_duplicate`,
and their 589 chunks were deleted before embedding rather than paid for.

The reader fix was still worth making — a file that cannot be read is invisible
to every future pass, and the same bug could as easily have hidden something
genuinely absent. But the gain here was a duplicate identified, not a document
recovered.

**The lesson is not new: check whether the CONTENT is reachable before calling a
broken file a gap.** The same check, on the same day, correctly found nothing
missing for ISBA/15/LTC/4, ISBA/10/A/6 and ISBA/10/A/10. It was not run on the
`.doc` files because they carried no code — and carrying no code is exactly the
state an unread file is in, so that is precisely when it matters most.

ISBA/15/LTC/4's recovered Arabic text is a genuine gain by contrast: it is the
only Arabic copy of that document, and language versions are kept searchable by
policy, with duplicate collapsing applied to ANSWERS only.

## NEW KNOWN PROBLEM — pdfplumber stores Arabic BACKWARDS

Found while verifying the duplicate above: the Arabic `.doc` and the Arabic PDF
of the same document scored **0.010 word overlap**, which no pair of real
duplicates could produce.

Diagnosis, by elimination rather than assumption. Both texts are standard Arabic
(U+0600–U+06FF), so it is not a presentation-forms encoding difference. Then:
**reversing the PDF's tokens raised the overlap from 0.010 to 0.557**, a 55×
jump. pdfplumber emits right-to-left text in visual order, character-reversed.

Confirmed against a direction test that needs no reference document — the
definite article `ال` begins a large share of Arabic words, so in reversed text
it appears at the END of tokens instead:

| Reader | Result |
|---|---|
| pdfplumber | `al-` at start 129, at end 5,337 — **REVERSED** |
| pypdfium2 | at start 905, at end 12 — normal |
| python-docx | at start 9,273, at end 91 — normal |

**Scale: 222 of 314 Arabic documents sampled are stored reversed** (4 normal,
88 inconclusive because too short to judge). There are **11,362 Arabic passages
currently chatbot-eligible and live in D1**, so on that ratio roughly 8,000 hold
unreadable text.

**Why this is a quality problem rather than an emergency.** Reversed text
embeds to a meaningless vector, so those passages rarely rank for a real
question, and `src/index.js` already collapses language versions preferring
English. The harm is a citation that quotes gibberish, not a wrong answer drawn
from it. This is the same class as known problem 3 (garbled Russian, ~4,000
passages) but roughly three times larger and previously unrecorded.

**The fix is known and bounded, and costs money, so it waits for Luca:**
re-extract Arabic PDFs with pypdfium2 — already wired in as the fallback reader,
it simply never runs on files pdfplumber can read — then re-chunk, re-embed and
re-push those documents. Note that this needs a reader choice per language, not
a global switch: pdfplumber stays correct and better for everything else.

## Standing instruction from Luca

**ASK BEFORE SPENDING ANYTHING. Every time.** 2026-08-13, stated twice: "if
something costs something you need to let me know and get my approval" and
"every single time something costs you need to tell me so I can approve."

This covers every billable call, not merely large ones: Workers AI inference,
embeddings, OCR, D1 row writes. State what it will cost and what it buys,
**before** running it, and wait. A run being cheap is not a reason to skip
asking — the judgement is his, not ours.

Estimate honestly and say when an estimate is uncertain. Where the figure is not
known, offer to measure it on a deliberately tiny run and extrapolate, rather
than guessing at scale.

**Do not treat any subset of documents as negligible.** Small percentages have
twice turned out to be significant: 2.78% scanned pages hid the English versions
of the Authority's founding documents, and a "handful" of code disagreements was
really a systematic parsing failure affecting 37% of the corpus.

Where documents appear to be missing, **cross-check against isa.org.jm** rather
than concluding from our own data. Ask Luca to spot-check when unsure.

---

## Working agreement with Luca

- **He has no coding background.** Explain in plain terms *as the work happens*,
  not just before it. Prefer analogies over precise terminology.
- **When data looks wrong, show him the raw data and ask** â€” do not infer a
  precedence rule from a handful of examples. He caught the document-symbol bug by
  sending a screenshot of a cover page.
- **Show before acting**: he reviews classification through the generated HTML page
  and spot-checks documents in folders.
- **Titles in English** with a language suffix (`_fr`, `_ar`), never in the source
  language.
- **Be careful with isa.org.jm** â€” live production site. All scrapers are strictly
  sequential with adaptive backoff and stand down entirely if it struggles.
- Auth is deliberately deferred to the end; the documents are already public. But
  a rate limit on the chatbot is worth having before launch, since queries cost
  money and the endpoint will be public.

---

## Local layout

```
C:\isa-docs\
  data\metadata.sqlite            everything: registry, pages, chunks, enrichment
  data\downloads\{xx}\{sha}.pdf   19,920 unique files, 9.7 GB
  data\classification-review.html the review browser
  scripts\                        the pipeline, in run order below
  .dev.vars                       R2 credentials (gitignored)
```

**Pipeline order:**

```bash
python scripts/harvest_metadata.py     # WordPress catalogue -> metadata.sqlite
python scripts/classify.py             # folders, threads, collections, labels
python scripts/download_corpus.py      # fetch + dedupe by SHA-256
python scripts/upload_to_r2.py         # push blobs to R2
python scripts/extract_text.py         # pdfplumber, page by page
python scripts/recheck_codes.py --apply  # header-only symbol extraction
python scripts/ai_enrich.py            # English titles via Workers AI
python scripts/apply_enrichment.py     # merge into the registry, re-route folders
python scripts/build_chunks.py         # passages for search
python scripts/embed_chunks.py         # bge-m3 -> Vectorize
python scripts/generate_review.py      # rebuild the review browser
```

**Order matters, and it has already caused a silent loss once.**

`classify.py` DROPS and rebuilds the `classified` table. Anything written
directly to that table by an earlier step is destroyed. `detect_language.py`
writes there, so running it before `classify.py` silently discards its work —
language coverage fell from 98.5% back to a handful of rows before this was
spotted.

Correct order:

```
recheck_codes.py --apply     # -> extracted
ai_enrich.py                 # -> ai_enrichment
classify.py                  # REBUILDS classified from scratch
apply_enrichment.py          # -> classified, from extracted + ai_enrichment
detect_language.py --apply   # -> classified  (MUST be after classify)
build_chunks.py
embed_chunks.py
generate_review.py
```

`apply_enrichment.py` also re-routes documents into the session hierarchy, since
that is the first point at which their code is known.

**Cloudflare resources** (account `d1b286247e1aab2ef2317504e0b4fbb2`):
R2 bucket `isa-documents`, D1 `isa-documents`, Vectorize `isa-documents`
(1024 dims, cosine), Worker at `isa-documents.ltjossem.workers.dev` serving
`/health`.

---

## Next step

**Immediate, before anything else:**
1. Report the 2026-08-24 audit results back to Luca in plain terms (see the
   section above) — this had not yet been said to him when context ran out.
2. ~~Ask approval for the ~$0.002 to classify the 6 remaining unclassified
   documents.~~ **Done — approved, then not spent.** Checking first showed
   the run makes no API call at all for a document with no text, so it
   would have bought nothing. See the section on it above: the underlying
   cause is a pdfplumber silent-failure class, and no chatbot content is
   actually missing.
3. Commit this phase's work to git: `scripts/audit_chatbot_corpus.py`,
   the `tier_chatbot_sources.py` LIMIT 1 fix, `scripts/download_missing_session_docs.py`,
   `scripts/force_upload_missing.py`, and the database/D1 state changes they
   produced. Follow this project's commit style — explain *why*, not just
   *what* (see any commit in the history for the pattern).

**Done later on 2026-08-24, all approved by Luca first:** OCR of 180 pages
(zero failures), the document-level scanned rule applied to 16 blobs, 741
passages embedded, and D1 re-verified exact at 116,613. The
ISBA/24/LTC/WP.1 eligibility change was NOT applied — the document was
already in the corpus; see the correction section above.

**Next, and it costs, so it needs Luca's approval:**
- **Re-extract Arabic PDFs with pypdfium2.** pdfplumber stores Arabic
  character-reversed; roughly 8,000 live passages are affected. The fallback
  reader already added reads it correctly. Needs re-chunk, re-embed, re-push.
- **Fix `HEADER_CHARS` for Word files** in `extract_text.py` — a `.docx` has
  no pages, so "the first 400 characters of page 1" is running text, not a
  cover page, and a citation in the opening paragraph wins the code.

**Then, awaiting Luca's go-ahead (already built, not yet actioned):**
- Fix D1's stale `folder` column in citations — currently shows the OLD
  pre-restructure paths (`Unsorted`, `Sessions/Session-N/Council`) instead
  of the `folder_proposal` tree.
- Add the `tier` column to D1 (`scripts/add_tier_to_d1.py`, written, not run)
  and deploy the primary/secondary ranking logic already written into
  `src/index.js` (not yet deployed to the live Worker).

**Steps 8–9 — the document browser and chat UI.** Nothing exists yet; colleagues
currently query a raw JSON endpoint. `scripts/generate_review.py` (468 lines,
two-pane tree, collapses language versions into one row per document) is the
prototype to copy.

**The first job is not the interface — it is getting the catalogue into D1.**
D1 currently holds only `chunks` and the FTS index. The 24,458 rows of
`classified` (titles, folders, codes, languages, labels) exist *only* in the
local SQLite file, so the browser has nothing to list. This is a prerequisite
whatever the interface looks like, and it is not wasted by the folder tidying
still outstanding: folder is a column, so re-tidying is an UPDATE, per the
storage decision above.

Then, in order:

1. Upload `classified` to D1 as a document registry
2. Browser API endpoints: folder tree, document listing, search, download via R2
3. The two-pane browser UI on Cloudflare Pages
4. The chat UI over the existing `/ask` endpoint
5. A rate limit before it goes public — queries cost money and the endpoint is open

Still outstanding on the chatbot itself: **non-English duplicates are not yet
filtered at query time** (known problem 5). The Worker retrieves across all six
languages, so the same passage can occupy several of the eight context slots.

**Step 7 — the cron job** is the least urgent thing on the list. The corpus is
verified complete to the CSV cutoff; the backfill window simply grows by a day
each day. It is self-contained and has no dependency on anything else, so it is a
good candidate to run while a review is in progress.
