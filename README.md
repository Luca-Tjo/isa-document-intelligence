# ISA Document Intelligence Platform

An internal tool for International Seabed Authority colleagues, providing two things over
the Authority's public document corpus:

1. **A document browser** — navigate, search, filter and download ISA documents organised
   by session and producing body.
2. **A RAG chatbot** — ask a question in plain language and receive an answer with citations
   showing the document, page number and a verbatim excerpt.

Built entirely on Cloudflare. Roughly **24,458 documents** across all six UN languages.

---

## Status

| Step | Description | State |
|---|---|---|
| 0 | Local toolchain (Node, Python, LibreOffice) | Complete |
| 1 | Cloudflare services + GitHub | Complete |
| 2 | WordPress metadata harvest | In progress |
| 3 | Classifier and `Other/` triage | Pending |
| 4 | Download, dedupe, upload to R2 | Pending |
| 5 | Text extraction and embedding | Pending |
| 6 | RAG query Worker | Pending |
| 7 | Cron job and backfill | Pending |
| 8–9 | Document browser and chatbot UI | Pending |

Authentication (Cloudflare Access) is deliberately deferred to the end. The corpus is
ISA's already-public document library, so serving it adds no new exposure.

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

Measured coverage during planning: ~10,440 of 24,458 rows, including essentially all
UN-symbol-named files.

---

## Architecture

| Component | Service | Purpose |
|---|---|---|
| File storage | Cloudflare R2 | Raw documents (~10.85 GB) |
| Catalogue | Cloudflare D1 | Registry, chunk text, FTS5 keyword index |
| Embeddings | Cloudflare Vectorize | 1024-dim vectors for semantic search |
| Compute | Cloudflare Workers | API and routing |
| Embedding model | `@cf/baai/bge-m3` | **Multilingual** — an English question can retrieve a French document |
| Text extraction | PDFPlumber (local) | Tier 1, free |
| OCR | Gemini Flash Vision | Tier 2, scanned pages only — expected near-zero use |

### Two settings that cannot be changed later

- **Vectorize dimensions: 1024.** Measured empirically from `bge-m3`, not assumed. A
  Vectorize index's dimension count is permanent; changing it means re-embedding everything.
- **`LABEL_SEPARATOR`: U+2013 EN DASH.** Display labels render as
  `ISBA/27/C/4 – Title of Document` across the browser, chatbot citations and the D1
  registry. The health check asserts the codepoint so it cannot silently drift to a hyphen
  or em dash.

---

## Folder structure

Session first, then producing body:

```
Session-{N}/Council/
Session-{N}/Assembly/
Session-{N}/LTC/
Session-{N}/Finance-Committee/
Session-{N}/General/        ← agendas, Indicative Plans of Work, sb-/fm- series
```

Language versions stay grouped beneath their document:

```
Session-27/Council/isba-27-c-4/{en,fr,es,ru,ar,ch}
```

Documents with no session number sit at the top level — `Publications/`,
`Draft-Regulations/`, `Statements-and-Interventions/`, `Secretariat/`,
`Member-State-Submissions/`, and others.

---

## Setup

Requires Node.js LTS, Python 3.12 and LibreOffice.

```bash
npm install
python -m venv .venv
.venv\Scripts\python.exe -m pip install requests pdfplumber python-docx openpyxl python-pptx tqdm
npx.cmd wrangler login
```

Verify all services respond:

```bash
npx.cmd wrangler deploy
```

Then visit `/health` on the deployed Worker. It checks R2, D1, Vectorize, Workers AI and the
label separator codepoint.

---

## Scripts

| Script | Purpose |
|---|---|
| `scripts/measure-embedding-dims.mjs` | Measures an embedding model's true output dimensions. Run before creating a Vectorize index. |
| `scripts/harvest_metadata.py` | Harvests the WordPress document catalogue and joins it to the CSV inventory. Resumable and rate-limited. |

```bash
python scripts/harvest_metadata.py                # harvest (resumable)
python scripts/harvest_metadata.py --report-only  # re-print the coverage report
```

---

## Notes on the corpus

Findings from investigating the actual data, several of which contradicted initial assumptions:

- **Zero scanned PDFs** in a 30-document sample, including one from the year 2000. OCR cost
  is therefore expected to be negligible rather than the feared $100+.
- **Language is encoded at least six different ways** — `-es`, ` - AR`, `_F`, `2204755S`,
  `-r`, `_ English`. Only 6,522 of 24,458 titles carry any marker at all.
- **`sb-` and `fm-` are the same series in two languages** — *seabed* (English) and
  *fonds marins* (French). Without this, 119 French documents would have been indexed as
  English and been unfindable in French searches.
- **~5,000 rows are likely duplicates**, deduplicated by SHA-256 at download.
- One `status=private` row was a WordPress database export left in the public uploads
  directory. It is excluded from the corpus and has been flagged to IT.

---

## Cost

| Item | Estimate |
|---|---|
| R2 storage (~9 GB) | ~$0.14/month |
| Vectorize | ~$0.17/month |
| One-time embedding | ~$1.50 |
| OCR | ~$0 |

Cloudflare Workers Paid plan required (already in place).
