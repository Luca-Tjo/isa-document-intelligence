# ISA Document Intelligence Platform

An internal tool for International Seabed Authority colleagues, providing two things over
the Authority's public document corpus:

1. **A document browser** — navigate, search, filter and download ISA documents organised
   by session and producing body.
2. **A RAG chatbot** — ask a question in plain language and receive an answer with citations
   showing the document, page number and a verbatim excerpt.

Built entirely on Cloudflare. Roughly **24,458 documents** across all six UN languages.

This file describes *what the tool is*. `PROJECT_STATE.md` records *where the work got to,
what was decided and why, and what is still wrong* — read that one before picking the work up.

---

## Status

| Step | Description | State |
|---|---|---|
| 0 | Local toolchain (Node, Python, LibreOffice) | Complete |
| 1 | Cloudflare services + GitHub | Complete |
| 2 | WordPress metadata harvest | Complete |
| 3 | Classifier and folder structure | Complete; being refined against review |
| 4 | Download, dedupe, upload to R2 | Complete |
| 5 | Text extraction, OCR, AI titles, embedding | Complete |
| 6 | RAG query Worker | **Complete — live and answering** |
| 7 | Cron job and backfill | Not started |
| 8–9 | Document browser and chatbot UI | Not started |

**Live:** `https://isa-documents.ltjossem.workers.dev/ask?q=your+question`

There is no interface yet — steps 8–9 are the remaining build. Until then the chatbot is
reachable only as a raw JSON endpoint.

Authentication (Cloudflare Access) is deliberately deferred to the end. The corpus is
ISA's already-public document library, so serving it adds no new exposure. A **rate limit
is needed before launch**, however: queries cost money and the endpoint is open.

---

## The corpus in numbers

| | |
|---|---|
| Files downloaded | 24,457 (zero failures) |
| Unique files after deduplication | 19,920 (4,537 collapsed, 18.6%) |
| Stored in R2 | ~9.7 GB |
| Pages of text extracted | 171,667 |
| Words | 54 million, of which 1.67 million recovered by OCR |
| Passages embedded in Vectorize | 188,020 |
| Passages keyword-searchable in D1 | 90,046 (Sessions only — the chatbot's scope) |
| Completeness vs ISA's own catalogue | 2 documents missing, both absent from ISA's site too |

**Total spend to date: ~$3.50 one-time. Running cost ~$0.40/month.**

---

## Why the metadata harvest matters

The document inventory contains files named things like `2603309A` — a UN symbol number that
reveals nothing about which session, body or document it belongs to. **3,422 files are named
this way.**

WordPress's own media API is no help: sampled titles were byte-identical to the filenames.

However, isa.org.jm runs a genuine document catalogue behind the scenes — a `documents` post
type holding ~1,800 entries titled with canonical codes (`ISBA/31/A/CRP.4`), each linking to
all six language versions. The file URL is the join key:

```
catalogue : "ISBA/31/C/6 lives at .../2603309A.pdf"
inventory : ".../2603309A.pdf is file 2603309A"
           → 2603309A is ISBA/31/C/6
```

---

## Architecture

```
harvest → classify → download + dedupe → R2
                                          ↓
                      extract text → OCR → AI titles → chunk → embed
                                                                ↓
                                        Vectorize + D1  →  Worker  →  answer
```

| Component | Service | Purpose |
|---|---|---|
| File storage | Cloudflare R2 | Raw documents (~9.7 GB) |
| Catalogue | Cloudflare D1 | Chunk text and FTS5 keyword index |
| Embeddings | Cloudflare Vectorize | 1024-dim vectors for semantic search |
| Compute | Cloudflare Workers | API and routing |
| Embedding model | `@cf/baai/bge-m3` | **Multilingual** — an English question can retrieve a French document |
| Answer model | `@cf/meta/llama-3.1-8b-instruct-fp8` | Answers strictly from retrieved passages |
| Text extraction | pdfplumber (local) | Tier 1, free |
| OCR | `@cf/meta/llama-3.2-11b-vision-instruct` | Tier 2, scanned pages only |

**D1 currently holds only passage text.** The document catalogue — titles, folders, codes,
languages — still lives solely in the local SQLite file, which is why the browser cannot be
built until it is uploaded.

### How an answer is built

1. The question is embedded with bge-m3, the same model used on the corpus.
2. Two searches run in parallel: Vectorize finds passages by **meaning**, D1's FTS5 finds
   them by **keyword**. Keyword search catches what meaning misses — an exact document code,
   a contractor's name, a figure.
3. The two rankings merge by Reciprocal Rank Fusion, so a passage ranked well by both beats
   one ranked highly by either alone.
4. The top eight passages go to the LLM, instructed to answer only from what it is given.
5. Citations carry document label, code, page number and a verbatim excerpt, so an answer
   can be checked rather than trusted.

**The chatbot reads `Sessions/` only** — ISA's official record. A country's proposal should
not be quoted back as though it were the Authority's position. Everything outside Sessions
stays fully browsable and downloadable; it simply cannot be quoted as an answer. Enforced at
upload: nothing else is in D1.

### Two settings that cannot be changed later

- **Vectorize dimensions: 1024.** Measured empirically from `bge-m3`, not assumed. A
  Vectorize index's dimension count is permanent; changing it means re-embedding everything.
- **`LABEL_SEPARATOR`: U+2013 EN DASH.** Display labels render as
  `ISBA/27/C/4 – Title of Document` across the browser, chatbot citations and the D1
  registry. The health check asserts the codepoint so it cannot silently drift to a hyphen
  or em dash.

---

## Folder structure

Fifteen top-level folders. Sessions dominate and work well; the rest were restructured in
August 2026 and are still being refined against review.

```
Sessions/                              14,134   session first, then producing body
Member-and-Stakeholder-Submissions/     4,850   browse-only
Unsorted/                               2,638
Internal-and-Administrative/              723
Protection-of-the-Marine-Environment/     560   incl. REMPs by region
Membership-and-Elections/                 366
Mining-Code-and-Regulations/              309
Observer-Applications/                    264   grouped by year
Legal-and-Governing-Texts/                160
Capacity-Development-and-Training/        156
Technical-Studies-and-Publications/        87
Correspondence/                            80
Marine-Scientific-Research/                74
Contractor-Submissions/                    33   by mineral type
Workshops/                                 23
```

Within a session, documents are filed by the body that produced them:

```
Sessions/Session-27/Council/
Sessions/Session-27/Assembly/
Sessions/Session-27/LTC/
Sessions/Session-27/Finance-Committee/
Sessions/Session-27/General/     ← agendas, Indicative Plans of Work, sb-/fm- series
```

Language versions stay grouped beneath their document, so one document is one row with six
links rather than six rows.

**Folders and collections are different things.** A folder is where a file lives (one); a
collection is a way of finding it (many). Without the split, a file linked from both
`documents` and `mining_code` lost its Mining Code identity.

---

## Setup

Requires Node.js LTS, Python 3.12 and LibreOffice.

```bash
npm install
python -m venv .venv
.venv\Scripts\python.exe -m pip install requests pdfplumber python-docx openpyxl python-pptx pypdfium2 tqdm
npx.cmd wrangler login
```

Deploy and verify all services respond:

```bash
npx.cmd wrangler deploy
```

Then visit `/health` on the deployed Worker. It checks R2, D1, Vectorize and Workers AI.

---

## Scripts

The pipeline, in the order it runs. **Order matters and has caused a silent data loss once**
— `classify.py` drops and rebuilds its table, destroying anything written to it earlier.
`PROJECT_STATE.md` gives the full explanation.

```bash
python scripts/harvest_metadata.py       # WordPress catalogue -> metadata.sqlite
python scripts/download_corpus.py        # fetch + dedupe by SHA-256
python scripts/upload_to_r2.py           # push files to R2
python scripts/extract_text.py           # pdfplumber, page by page
python scripts/ocr_scanned.py            # scanned pages via Llama Vision
python scripts/recheck_codes.py --apply  # header-only document symbol extraction
python scripts/ai_enrich.py              # English titles via Workers AI
python scripts/classify.py               # REBUILDS folders, threads, collections
python scripts/apply_enrichment.py       # merge enrichment, re-route into sessions
python scripts/detect_language.py --apply  # MUST run after classify.py
python scripts/build_chunks.py           # passages for search
python scripts/embed_chunks.py           # bge-m3 -> Vectorize
python scripts/upload_chunks_to_d1.py    # passage text + FTS5 -> D1
python scripts/generate_review.py        # rebuild the local review browser
```

Supporting tools:

| Script | Purpose |
|---|---|
| `measure-embedding-dims.mjs` | Measures a model's true output dimensions. Run before creating a Vectorize index. |
| `verify_r2.py`, `verify_vectorize.py` | Prove storage and retrieval actually work, not merely that uploads reported success |
| `reclassify_other.py` | Re-sorts the miscellaneous pile using AI-recovered titles |
| `recover_sessions.py` | Recovers session numbers from document text |
| `find_sequence_gaps.py`, `project_coverage.py` | Detect silent data loss during harvesting |
| `diagnose_quality.py` | Extraction quality checks |
| `test_completion_guard.py` | Guards against the harvester marking incomplete work as done |
| `accept_llama_licence.py` | Accepts Meta's model licence. **Account owner only.** |

Most scripts are resumable and take `--status` or `--limit`.

---

## Notes on the corpus

Findings from investigating the actual data, several of which contradicted initial
assumptions. The fuller list, including the bugs they caused, is in `PROJECT_STATE.md`.

- **2.78% of pages were scanned images, and they mattered.** An early sample found no scanned
  PDFs at all, and the figure was dismissed as negligible. It was not: scanned pages cluster
  in the *oldest* documents, and because they yield no text they got no language, no document
  code and the wrong folder. The English version of a Session 1 founding document was
  invisible until OCR was run. **Do not treat small percentages in this corpus as negligible.**
- **ISA covers print the document symbol split around the organisation's name** —
  `ISBA International Seabed Authority /25/FC/2`. Missing this meant ~1,000 documents were
  assigned another document's code, which would have produced confidently wrong citations.
- **Language is encoded at least six different ways** — `-es`, ` - AR`, `_F`, `2204755S`,
  `-r`, `_ English`. Only 6,522 of 24,458 titles carry any marker at all, so language is now
  detected from the text itself.
- **`sb-` and `fm-` are the same series in two languages** — *seabed* (English) and
  *fonds marins* (French). Without this, 119 French documents would have been indexed as
  English and been unfindable in French searches.
- **Language versions contain identical content**, so for search only the English version is
  needed. 949 document groups have four or more language versions.
- One `status=private` row was a WordPress database export left in the public uploads
  directory, containing an admin email. It is excluded from the corpus and was flagged to IT.

**isa.org.jm is a live production site.** Every scraper here is strictly sequential with
adaptive backoff and stands down entirely if the site struggles.

---

## Cost

| Item | Estimate |
|---|---|
| R2 storage (~9.7 GB) | ~$0.14/month |
| Vectorize | ~$0.17/month |
| D1 + Workers | within the paid plan already in place |
| One-time embedding | ~$1.50 |
| One-time OCR | ~$0.70 |

Cloudflare Workers Paid plan required (already in place).
