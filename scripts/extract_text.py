"""
Extract text from every downloaded document, page by page.

WHY THIS MATTERS
----------------
46% of documents still display a raw filename like "tstudy4" because the title
simply is not in the filename. It IS printed on page 1 of the document. This
step reads it.

It also recovers ISBA codes for files named only by UN symbol number, and
publication dates printed inside documents (the CSV date is only when the file
was uploaded to WordPress, which can be years later).

SCANNED PAGES
-------------
A page is treated as scanned only when it yields no text AND contains an image.
Measured across a 397-page sample: 2.3% of pages. An earlier draft used "fewer
than 100 words", which would have flagged 30% — sweeping in title pages and
tables that are perfectly readable — and sent them all to paid OCR needlessly.

Runs in parallel across CPU cores. Purely local: no network, no load on ISA.

Usage:
    python scripts/extract_text.py                 # extract everything
    python scripts/extract_text.py --limit 200     # trial run
    python scripts/extract_text.py --workers 4     # fewer processes
    python scripts/extract_text.py --status        # progress report
    python scripts/extract_text.py --retry-failed  # re-attempt errored documents
"""

from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

from tqdm import tqdm

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "metadata.sqlite"

# ISA covers print the document symbol split around the organisation's name,
# and text extraction reads it in visual order:
#
#   "ISBA 国际海底管理局 /19/LTC/10 法律和技术委员会"
#   "ISBA International Seabed Authority /25/FC/2 Finance Committee"
#
# Requiring "ISBA" immediately before "/19/" missed the real symbol and matched
# a citation further down the page instead — 37.3% of extracted codes were
# wrong. Allowing the organisation name between the halves brought that to 0.8%
# and recovered codes for 7,325 documents that appeared to have none.
CODE_IN_TEXT = re.compile(
    r"\bISBA\b[^/\d]{0,60}/\s*(\d{1,2})\s*/\s*(A|C|LTC|FC)\s*/\s*"
    r"(?:(L|CRP|INF|WP)\s*\.?\s*)?(\d+)"
    r"(?:\s*/\s*(Add|Rev|Corr)\s*\.?\s*(\d+))?",
    re.IGNORECASE,
)

# A UN document prints its OWN symbol in the top-right of page 1, which lands in
# the first line or two of extracted text. Codes appearing later are almost
# always citations of other documents ("submitted pursuant to ISBA/25/A/16").
#
# Searching the whole page conflated the two: checked against filenames, 39.4%
# of extracted codes disagreed, and the filename was right nearly every time.
# Only the header is trusted now.
HEADER_CHARS = 400

# Dates as they appear on UN document covers.
DATE_PATTERNS = [
    re.compile(r"\b(\d{1,2})\s+(January|February|March|April|May|June|July|August|"
               r"September|October|November|December)\s+(\d{4})\b", re.IGNORECASE),
    re.compile(r"\b(January|February|March|April|May|June|July|August|September|"
               r"October|November|December)\s+(\d{1,2}),?\s+(\d{4})\b", re.IGNORECASE),
]

MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july",
     "august", "september", "october", "november", "december"], start=1)}

# Boilerplate above the real title on ISA covers. The letterhead appears in all
# six UN languages, and session descriptors ("Resumed third session") sit
# between the letterhead and the title — an earlier version returned those as
# titles, which was worse than the filename it replaced.
TITLE_NOISE = re.compile(
    r"^("
    r"international\s+seabed\s+authority|"
    r"autoridad\s+internacional\s+de\s+los\s+fondos\s+marinos|"
    r"autorit[ée]\s+internationale\s+des\s+fonds\s+marins|"
    r"международный\s+орган\s+по\s+морскому\s+дну|"
    r"السلطة\s+الدولية\s+لقاع\s+البحار|"
    r"国际海底管理局|"
    r"united\s+nations|nations\s+unies|naciones\s+unidas|"
    r"distr\.?|general|limited|restricted|original|"
    r"english|french|spanish|russian|arabic|chinese|"
    r"espa[ñn]ol|fran[çc]ais|русский|عربي|中文|"
    r"isba\s*/|"
    r"(resumed|first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth)"
    r"\s+(part\s+of\s+the\s+)?\w*\s*session|"
    r"\w+\s+part\s+of\s+the\s+\w+\s+session|"
    r"\d+(st|nd|rd|th)?\s+session|"
    # Session descriptors in the other UN languages, plus the meeting location
    r"(continuaci[óo]n\s+del\s+)?\w+\s+per[íi]odo\s+de\s+sesiones|"
    r"(reprise\s+de\s+la\s+)?\w+\s+session\s+de\s+l|"
    r"kingston\s*\(?jamaica\)?|"
    r"page\s+\d+|advance\s+copy|unedited|advance\s+unedited|"
    r"\d+\s*$"
    r")", re.IGNORECASE)

# A title starts a thought. Body text caught mid-flow, and the numbered
# paragraphs that open most ISA decisions ("1. Adopts the revised budget…"),
# do not.
MID_SENTENCE = re.compile(
    r"^[a-z]"                      # continues a sentence
    r"|^\W"                        # opens with punctuation
    r"|^\d+\s*[.)]"                # numbered paragraph
    r"|^\([a-z0-9]+\)"             # lettered sub-paragraph
    r"|\b(therefore|however|accordingly|thereafter|hereby)\b",
    re.IGNORECASE)

# The document symbol line — the real title normally follows it.
SYMBOL_LINE = re.compile(r"^\s*ISBA\s*/", re.IGNORECASE)


def normalise_date(match: re.Match) -> str | None:
    groups = [g for g in match.groups() if g]
    try:
        if groups[0].isdigit():
            day, month, year = groups[0], groups[1], groups[2]
        else:
            month, day, year = groups[0], groups[1], groups[2]
        number = MONTHS.get(month.lower())
        if not number:
            return None
        return f"{int(year):04d}-{number:02d}-{int(day):02d}"
    except (IndexError, ValueError):
        return None


def guess_title(pages: list[str]) -> str | None:
    """
    Find the document's real title in the first few pages.

    Reads page 1, then pages 2 and 3 if nothing convincing appears — many ISA
    documents have a cover sheet before the title page.

    LIMITS OF THIS APPROACH
    -----------------------
    Extracted PDF text carries no structure saying "this line is the title", so
    this is pattern-matching against layout conventions. It works well on
    conventional covers and poorly on unusual ones.

    Consequently this result is treated as a SUGGESTION only:

      - It never overwrites a title from the WordPress catalogue, which is
        verified data. Extraction fills gaps; it does not replace known-good
        metadata.
      - Where it is wrong or absent, Step 5b asks an LLM to read the same
        pages, which handles the irregular layouts this cannot.
    """
    for text in pages[:3]:
        lines = [line.strip() for line in (text or "").splitlines() if line.strip()]

        # On UN documents the title follows the document symbol. Starting there
        # skips the letterhead and session descriptors entirely.
        start = 0
        for index, line in enumerate(lines[:30]):
            if SYMBOL_LINE.match(line):
                start = index + 1

        candidates = []
        for line in lines[start:start + 40]:
            if TITLE_NOISE.match(line):
                continue
            if MID_SENTENCE.match(line):
                continue            # body text caught mid-flow, not a title
            if len(line) < 18 or len(line) > 220:
                continue
            letters = sum(character.isalpha() for character in line)
            if letters < len(line) * 0.6:
                continue
            candidates.append(line)

        if candidates:
            # Titles frequently wrap across lines; join a short opening
            # fragment with the next one.
            title = candidates[0]
            if len(title) < 60 and len(candidates) > 1 and not title.endswith("."):
                title = f"{title} {candidates[1]}"
            title = re.sub(r"\s+", " ", title).strip(" .,:;-")

            # Shouty covers are common; sentence case reads better in a list.
            if title.isupper() and len(title) > 25:
                title = title.title()
            return title
    return None


def real_format(file_path: Path, claimed: str) -> str:
    """
    What the file ACTUALLY is, read from its first bytes — not from its name.

    WHY
    ---
    ISA's media library serves files whose extension does not match their
    contents, and the extension was trusted absolutely. Two consequences, both
    found on 2026-08-24:

    * Six files named `.doc` are really `.docx` — `ltc-wp1rev1` in all six
      languages, the LTC's working paper on the draft exploitation regulations.
      36,426 words in the English version alone. Every one was rejected as an
      "unsupported extension" and never read, so they got no text, no code and
      no language, and sat in `Unsorted` — the same cascade that hid the
      Authority's founding documents behind unread scans.
    * Two files named `.pdf` are HTML: one the UN ODS landing page, one a
      literal "Http Status Code: 404" error page. The server returned HTTP 200
      with an error page in the body — a soft 404 — and a downloader that
      checks only the status code stored it as a document.

    A soft 404 is returned as `html`, which the caller records as an error.
    Storing an error page as a readable document is worse than storing nothing:
    it is indexable text that is not in any ISA document.
    """
    try:
        with open(file_path, "rb") as handle:
            head = handle.read(8)
    except OSError:
        return claimed

    if head.startswith(b"%PDF"):
        return "pdf"
    if head.startswith(b"{\\rtf"):
        return "rtf"
    if head[:1] == b"<" and head[:9].lower().startswith((b"<html", b"<!doctyp", b"<head")):
        return "html"
    if head.startswith(b"\xd0\xcf\x11\xe0"):
        # Genuine legacy OLE — a real .doc or .xls. Neither reader supports it,
        # but the claimed extension is at least honest, so leave it alone.
        return claimed
    if head.startswith(b"PK\x03\x04"):
        # An OOXML file of some kind. Which one is settled by what is inside
        # the zip, not by the extension that lied in the first place.
        import zipfile
        try:
            with zipfile.ZipFile(file_path) as archive:
                names = set(archive.namelist())
        except Exception:  # noqa: BLE001
            return claimed
        if "word/document.xml" in names:
            return "docx"
        if "xl/workbook.xml" in names:
            return "xlsx"
        if "ppt/presentation.xml" in names:
            return "pptx"
    return claimed


ARABIC_RANGE = ("\u0600", "\u06ff")


def looks_reversed(text: str) -> bool:
    """
    Is this right-to-left text stored backwards, character by character?

    WHY THIS CHECK EXISTS
    ---------------------
    pdfplumber emits Arabic in VISUAL order — the order the glyphs appear on the
    page, right to left — rather than logical order. Nothing errors; the text is
    simply reversed, and every downstream step accepts it. 867 Arabic documents
    were stored that way before this was found on 2026-08-24, and all of them
    embedded successfully into meaningless vectors.

    The test needs no reference copy. The definite article `al-` (alef+lam)
    begins a large share of Arabic words, so in reversed text it appears at the
    END of tokens as `lam+alef` instead. Measured on the corpus, that ratio is
    unambiguous: 129 word-initial against 5,337 word-final for a reversed
    document, and 905 against 12 for a correct one.

    Verified against three readers on the same files: pdfplumber reversed,
    pypdfium2 and python-docx both correct. On nine stored-reversed documents
    re-read with pypdfium2, nine came back in normal order.
    """
    arabic = sum(1 for character in text if ARABIC_RANGE[0] <= character <= ARABIC_RANGE[1])
    if arabic < 200:
        return False        # too little RTL text to judge; leave it alone
    tokens = re.findall(r"[\u0600-\u06ff]{3,}", text)
    if len(tokens) < 40:
        return False
    starts = sum(1 for token in tokens if token.startswith("\u0627\u0644"))
    ends = sum(1 for token in tokens if token.endswith("\u0644\u0627"))
    return ends > starts * 2


def read_pdf(file_path: Path) -> tuple[list[tuple], int]:
    """
    Read a PDF's pages, falling back to pypdfium2 when pdfplumber comes up empty.

    WHY THE FALLBACK EXISTS
    -----------------------
    pdfplumber does not raise on a PDF it cannot parse — it reports zero pages
    and returns quietly. `extracted` then stored page_count=0, scanned_pages=0,
    error=NULL, which is indistinguishable from a genuinely empty document. A
    file in that state falls out of every downstream step, and OCR never sees it
    either, because `ocr_scanned.py` selects on `scanned=1` and a file with no
    page rows carries no flags at all — invisible to both recovery paths at once.

    Found on 8 blobs of 20,054 during the 2026-08-24 audit. pypdfium2 — already
    a dependency, used by `ocr_scanned.py` — opened 6 of them, and pulled 22,210
    characters out of ISBA/15/LTC/4's Arabic version, which pdfplumber had
    written off as having no pages at all.

    pdfplumber stays the PRIMARY reader. Its layout handling is what the
    document-symbol extraction was tuned against, and swapping readers wholesale
    would re-open the 37.3%-wrong-codes problem. This runs only when pdfplumber
    yields nothing.
    """
    pages: list[tuple] = []
    scanned_pages = 0

    try:
        import pdfplumber
        with pdfplumber.open(file_path) as pdf:
            for index, page in enumerate(pdf.pages, start=1):
                text = page.extract_text() or ""
                words = len(text.split())
                # Scanned = nothing extractable but there IS an image.
                scanned = words == 0 and bool(page.images)
                if scanned:
                    scanned_pages += 1
                pages.append((index, text, words, int(scanned)))
    except Exception:  # noqa: BLE001
        pages = []      # a raised error and a silent zero get the same fallback
        scanned_pages = 0

    # Reversed right-to-left text is the SECOND way pdfplumber fails quietly:
    # it returns plenty of text, and the text is backwards. Checked on the
    # opening pages only — the fault is a property of the reader and the file,
    # not of one page — and the same fallback reader corrects it.
    if pages and looks_reversed("\n".join(text for _, text, _, _ in pages[:6])):
        pages = []
        scanned_pages = 0

    if pages:
        return pages, scanned_pages

    import pypdfium2

    # Image objects are type 3. Checked only when the page yielded no text, so
    # the common case never pays for it — and it keeps the ORIGINAL scanned
    # rule ("no text AND an image present") rather than flagging every empty
    # page, which is the mistake that would have sent 30% of the corpus to OCR.
    image_type = pypdfium2.raw.FPDF_PAGEOBJ_IMAGE
    document = pypdfium2.PdfDocument(file_path)
    try:
        for index in range(len(document)):
            page = document[index]
            text = page.get_textpage().get_text_range() or ""
            words = len(text.split())
            scanned = words == 0 and any(
                obj.type == image_type for obj in page.get_objects())
            if scanned:
                scanned_pages += 1
            pages.append((index + 1, text, words, int(scanned)))
    finally:
        document.close()

    return pages, scanned_pages


def extract_one(job: tuple[str, str, str]) -> dict:
    """Run in a worker process: read one document, return its text and metadata."""
    digest, ext, path = job
    file_path = ROOT / path
    ext = real_format(file_path, ext)
    result = {
        "sha256": digest, "pages": [], "page_count": 0, "word_count": 0,
        "scanned_pages": 0, "code": None, "internal_date": None,
        "title_guess": None, "error": None,
    }

    try:
        if ext == "pdf":
            pages, scanned_pages = read_pdf(file_path)
            result["pages"] = pages
            result["scanned_pages"] = scanned_pages
            result["word_count"] = sum(words for _, _, words, _ in pages)

        elif ext == "docx":
            import docx
            document = docx.Document(file_path)
            text = "\n".join(p.text for p in document.paragraphs)
            result["pages"].append((1, text, len(text.split()), 0))
            result["word_count"] = len(text.split())

        elif ext in ("xlsx", "xls"):
            import openpyxl
            workbook = openpyxl.load_workbook(file_path, read_only=True, data_only=True)
            chunks = []
            for sheet in workbook.worksheets:
                chunks.append(f"[{sheet.title}]")
                for row in sheet.iter_rows(values_only=True):
                    cells = [str(c) for c in row if c is not None]
                    if cells:
                        chunks.append(" | ".join(cells))
            text = "\n".join(chunks)
            result["pages"].append((1, text, len(text.split()), 0))
            result["word_count"] = len(text.split())

        elif ext == "pptx":
            from pptx import Presentation
            presentation = Presentation(file_path)
            for index, slide in enumerate(presentation.slides, start=1):
                parts = [shape.text for shape in slide.shapes if hasattr(shape, "text")]
                text = "\n".join(parts)
                result["pages"].append((index, text, len(text.split()), 0))
                result["word_count"] += len(text.split())

        elif ext == "txt":
            text = file_path.read_text(encoding="utf-8", errors="replace")
            result["pages"].append((1, text, len(text.split()), 0))
            result["word_count"] = len(text.split())

        elif ext == "html":
            # A soft 404 or a landing page saved under a document extension.
            # Never stored as text: it would put words into the search index
            # that appear in no ISA document.
            result["error"] = "not a document: HTML page served with a 200"
            return result

        else:
            result["error"] = f"unsupported format: {ext}"
            return result

        result["page_count"] = len(result["pages"])

        # A reader that returns NO PAGES AT ALL has failed, even though nothing
        # was raised. Storing that as a success (page_count=0, error=NULL) is
        # what made 8 unreadable files look like empty ones and hid them from
        # OCR as well. Record it as the failure it is, so it is countable and
        # retried, rather than quietly indistinguishable from a blank document.
        if result["page_count"] == 0 and not result["error"]:
            result["error"] = "no pages readable"

        # Mine the opening pages for identity.
        opening = [text for _, text, _, _ in result["pages"][:3]]
        joined = "\n".join(opening)

        # Only the header of page 1 — see HEADER_CHARS.
        header = (result["pages"][0][1] or "")[:HEADER_CHARS] if result["pages"] else ""
        code_match = CODE_IN_TEXT.search(header)
        if code_match:
            session, body, subtype, number = code_match.group(1, 2, 3, 4)
            code = f"ISBA/{int(session)}/{body.upper()}"
            code += f"/{subtype.upper()}.{int(number)}" if subtype else f"/{int(number)}"
            if code_match.group(5):
                code += f"/{code_match.group(5).title()}.{int(code_match.group(6))}"
            result["code"] = code

        for pattern in DATE_PATTERNS:
            date_match = pattern.search(joined)
            if date_match:
                result["internal_date"] = normalise_date(date_match)
                if result["internal_date"]:
                    break

        result["title_guess"] = guess_title(opening)

    except Exception as error:  # noqa: BLE001
        result["error"] = f"{type(error).__name__}: {str(error)[:180]}"

    return result


def init_db(connection: sqlite3.Connection) -> None:
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS extracted (
            sha256        TEXT PRIMARY KEY,
            page_count    INTEGER,
            word_count    INTEGER,
            scanned_pages INTEGER,
            code          TEXT,
            internal_date TEXT,
            title_guess   TEXT,
            error         TEXT,
            extracted_at  TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_ext_code ON extracted(code);

        CREATE TABLE IF NOT EXISTS pages (
            sha256   TEXT NOT NULL,
            page_no  INTEGER NOT NULL,
            text     TEXT,
            words    INTEGER,
            scanned  INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (sha256, page_no)
        );
    """)
    connection.commit()


def status(connection: sqlite3.Connection) -> None:
    total = connection.execute("SELECT COUNT(*) FROM blobs").fetchone()[0]
    done = connection.execute("SELECT COUNT(*) FROM extracted").fetchone()[0]
    failed = connection.execute(
        "SELECT COUNT(*) FROM extracted WHERE error IS NOT NULL").fetchone()[0]
    pages, words = connection.execute(
        "SELECT COALESCE(SUM(page_count),0), COALESCE(SUM(word_count),0) FROM extracted"
    ).fetchone()
    scanned = connection.execute(
        "SELECT COALESCE(SUM(scanned_pages),0) FROM extracted").fetchone()[0]
    codes = connection.execute(
        "SELECT COUNT(*) FROM extracted WHERE code IS NOT NULL").fetchone()[0]
    titles = connection.execute(
        "SELECT COUNT(*) FROM extracted WHERE title_guess IS NOT NULL").fetchone()[0]
    dates = connection.execute(
        "SELECT COUNT(*) FROM extracted WHERE internal_date IS NOT NULL").fetchone()[0]

    print(f"Documents extracted   {done:,} / {total:,}  ({100*done/max(total,1):.1f}%)")
    print(f"  failed              {failed:,}")
    print(f"Pages                 {pages:,}")
    print(f"Words                 {words:,}")
    print(f"Scanned pages         {scanned:,}  ({100*scanned/max(pages,1):.2f}% — these need OCR)")
    print()
    print(f"Recovered from inside the documents:")
    print(f"  ISBA codes          {codes:,}")
    print(f"  titles              {titles:,}")
    print(f"  publication dates   {dates:,}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Extract text from the corpus")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--retry-failed", action="store_true",
                        help="also re-attempt documents that previously errored")
    args = parser.parse_args()

    connection = sqlite3.connect(DB_PATH)
    init_db(connection)

    if args.status:
        status(connection)
        connection.close()
        return

    # The default resume rule skips any blob that has an `extracted` row at all,
    # error or not — so a failure is permanent until asked for explicitly. That
    # is deliberate (an "unsupported extension" will never succeed on a retry
    # and should not be re-attempted every run), but it does mean a fixed reader
    # never reaches the documents the old reader failed on. `--retry-failed`
    # is that path. Successful rows are never re-read either way.
    # `e.page_count = 0` is in the retry set as well as `e.error IS NOT NULL`,
    # because a zero-page row IS a failure whether or not it is labelled one.
    # Every row written before the reader fallback landed recorded exactly that
    # combination — no pages, no error — so retrying on the error column alone
    # would miss the very documents this was built to reach.
    condition = ("e.sha256 IS NULL OR e.error IS NOT NULL OR e.page_count = 0"
                 if args.retry_failed else "e.sha256 IS NULL")
    pending = connection.execute(f"""
        SELECT b.sha256, b.ext, b.local_path FROM blobs b
        LEFT JOIN extracted e ON e.sha256 = b.sha256
        WHERE {condition}
    """).fetchall()
    if args.limit:
        pending = pending[:args.limit]

    if not pending:
        print("Nothing to extract — all documents already processed.")
        status(connection)
        connection.close()
        return

    print(f"Extracting {len(pending):,} documents across {args.workers} processes")
    print("Local CPU work only — no network, no load on the ISA server.\n")

    done = failed = 0
    progress = tqdm(total=len(pending), unit="doc", ncols=86)

    try:
        with ProcessPoolExecutor(max_workers=args.workers) as pool:
            futures = [pool.submit(extract_one, job) for job in pending]
            for future in as_completed(futures):
                result = future.result()

                connection.execute("""
                    INSERT OR REPLACE INTO extracted
                    (sha256, page_count, word_count, scanned_pages, code,
                     internal_date, title_guess, error, extracted_at)
                    VALUES (?,?,?,?,?,?,?,?,datetime('now'))""",
                    (result["sha256"], result["page_count"], result["word_count"],
                     result["scanned_pages"], result["code"], result["internal_date"],
                     result["title_guess"], result["error"]))

                if result["pages"]:
                    connection.executemany(
                        "INSERT OR REPLACE INTO pages (sha256, page_no, text, words, scanned) "
                        "VALUES (?,?,?,?,?)",
                        [(result["sha256"], n, t, w, s) for n, t, w, s in result["pages"]])

                if result["error"]:
                    failed += 1
                else:
                    done += 1

                if (done + failed) % 50 == 0:
                    connection.commit()
                progress.update(1)
                progress.set_postfix(ok=done, fail=failed, refresh=False)
    except KeyboardInterrupt:
        print("\nInterrupted — progress saved. Re-run to resume.")
    finally:
        connection.commit()
        progress.close()

    print(f"\nExtracted {done:,}  |  failed {failed:,}\n")
    status(connection)
    connection.close()


if __name__ == "__main__":
    main()
