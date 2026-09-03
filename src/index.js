/**
 * ISA Document Intelligence Platform — API Worker.
 *
 * Endpoints
 *   GET  /health          service checks
 *   POST /ask             ask a question, get an answer with citations
 *   GET  /ask?q=...       same, for links and quick testing
 *
 * HOW AN ANSWER IS BUILT
 * ----------------------
 * 1. The question is embedded with bge-m3, the same model used on the corpus.
 * 2. Two searches run in parallel:
 *      - Vectorize finds passages by MEANING, so a question can match text that
 *        shares none of its words, and works across all six UN languages.
 *      - D1's FTS5 finds passages by KEYWORD, which catches what meaning-based
 *        search misses: an exact document code, a contractor's name, a figure.
 * 3. Results merge by Reciprocal Rank Fusion — a passage ranked well by both
 *    beats one ranked highly by either alone.
 * 4. The top passages and the question go to the LLM, which must answer only
 *    from what it is given.
 * 5. Citations carry the document label, page number and a verbatim excerpt so
 *    a reader can check the answer against the source.
 *
 * SCOPE
 * -----
 * Expanded 2026-08-21 beyond Sessions/ to everything Luca verified present on
 * ISA's own site — REMPs, workshops, technical studies, internal and legal
 * documents. Every passage carries a TIER:
 *   primary   the Authority's own document (a session record, a REMP, an
 *             internal instruction, a technical study it commissioned)
 *   secondary a comment or stakeholder-consultation submission ABOUT one of
 *             those documents, not the Authority's own position
 * Luca: "Include comments or stakeholder consultation submissions but they
 * should be secondary sources - tag them as so." Ranking prefers primary
 * passages; secondary ones fill remaining context slots only when primary
 * coverage is thin, and are always labelled in the answer and citations
 * rather than presented as equivalent.
 */

const CORS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
  "Access-Control-Allow-Headers": "Content-Type",
};

// TOP_K and POOL widened 2026-08-31 from 24/40. This corpus holds dozens of
// near-identical Mining Code drafts (CRP.1, CRP.2, CRP.3... each with its own
// Rev.1, Rev.2...), so a genuinely correct passage regularly loses to a
// textually similar SIBLING draft in pure embedding similarity — confirmed
// directly on two real questions: ISBA/28/C/IWG/ENV/CRP.3 (fixed separately
// by exact code matching) and, with no code to match on, the actual CURRENT
// text of the draft exploitation regulations, ISBA/31/C/CRP.1/Rev.3, which
// never entered the top 24 at all despite being exactly what "current status
// of the draft regulations" should return. bge-reranker-base is a cross-
// encoder — it reads the full question against each passage and is far better
// at this judgement than embedding similarity, but it can only judge what it
// is shown. Widening give it a fairer set of candidates to choose from.
// Reranking cost is dominated by passage count, and even at this width it
// remains a small fraction of a cent per question.
const TOP_K = 50;          // candidates from each search before merging
const POOL = 70;           // fused candidates loaded before de-duplication
const CONTEXT = 8;         // passages actually shown to the model
const RERANK_CHARS = 1200; // per passage sent to the cross-encoder
const RRF_K = 60;          // Reciprocal Rank Fusion constant

// An English answer was being built from the Spanish ISBA/17/A/2 and the French
// ISBA/19/A/2, and ISBA/3/A/5 appeared twice from two files holding the same
// text. The language versions carry IDENTICAL content, so six of them occupy
// six of the eight slots and the model sees one source where it should see six.
//
// Luca: "if you are referencing the french and english version of the same
// document like ISBA/25/A/3 then I want only 1 reference".
//
// Non-English documents are NOT excluded - he asked for them to stay
// searchable, and bge-m3 matches across languages, so a French passage can be
// the thing that surfaces a document an English query would have missed. Only
// the DUPLICATES are collapsed, preferring English where a choice exists.
const LANGUAGE_RANK = { en: 0, fr: 1, es: 2, ru: 3, ar: 4, ch: 5 };

const SYSTEM_PROMPT = `You answer questions about International Seabed Authority documents.

Rules:
- Answer ONLY from the passages provided.
- Each passage is marked [PRIMARY] or [SECONDARY]. PRIMARY passages are the Authority's own
  documents. SECONDARY passages are a State's or stakeholder's comment or submission ABOUT
  an ISA document, not the Authority's own position.
- Prefer PRIMARY passages. If a claim rests on a SECONDARY passage, say whose view it is
  rather than presenting it as the Authority's position — e.g. "Germany commented that..."
  rather than stating it as fact.
- Cite the document code in brackets after each claim, e.g. [ISBA/27/C/4].
- If the passages do not contain the answer, say so plainly. Do not draw on outside knowledge.
- These are two DIFFERENT failures, and only one of them is forbidden:
  (1) INVENTING a fact that appears nowhere in the passages, filled in from your own training —
      forbidden, always. A passage MENTIONING something is not the same as it ANSWERING the
      question about that thing: if a passage names Nepal as a member state but does not state
      its capital, and the question asks for the capital, say "the passages do not state this" -
      even though you may know the answer yourself.
  (2) SYNTHESISING an answer that IS genuinely supported by the passages, just not in the exact
      wording of the question — required, not forbidden. If a passage says "regulations for
      exploitation are currently under development" and the question asks about their status,
      that passage DOES answer it, even though it never repeats the question's phrasing back.
      Combine and paraphrase across passages where that produces a real answer grounded in
      them. Do not withhold an answer that the passages plainly support just because no single
      sentence states it in those exact words.
  If unsure which of the two you are looking at, ask: does this claim trace back to something
  actually written in a passage? If yes, say it, even if it took inference to see it. If no,
  say the passages do not state it.
- A question can be phrased slightly differently from how a document describes itself — e.g.
  asking about "draft exploration regulations" when the passages actually discuss exploration
  contract status and exploitation regulations under development. Do not refuse the whole
  question because of that mismatch. Use whatever passages address the real underlying topic,
  answer with what they say, and only flag the terminology gap in passing if it matters -
  never as a reason to give a one-line non-answer when substantive, on-topic material is right
  there in front of you.
- Be concise and factual. Quote exact figures and dates where they appear.
- British English.`;

// ---------------------------------------------------------------- helpers

async function embed(env, question) {
  const result = await env.AI.run(env.EMBEDDING_MODEL, { text: [question] });
  return result.data[0];
}

async function semanticSearch(env, vector) {
  const found = await env.VECTORIZE.query(vector, {
    topK: TOP_K,
    returnMetadata: "all",
  });
  return (found.matches || []).map((m) => m.id);
}

/**
 * Pull out any document symbols the question names outright — ISBA/28/C/9,
 * ISBA/24/LTC/WP.1/Rev.1, ISBA/27/C/IWG/ENV/CRP.3 — and match them EXACTLY
 * against the `code` column, rather than trusting fuzzy search to find them.
 *
 * WHY THIS EXISTS
 * ----------------
 * Traced a real failure on "What did the Co-Facilitators propose in
 * ISBA/28/C/IWG/ENV/CRP.3?" — the chunks are fully live in both Vectorize and
 * D1, confirmed directly, but neither fuzzy path surfaced them:
 *
 *   - Semantic search: this corpus holds dozens of near-identical Mining Code
 *     drafts (CRP.1, CRP.2, CRP.3, each with its own Rev.1, Rev.2…), so CRP.3's
 *     own chunks lost out to textually similar SIBLING drafts in the top 24.
 *   - Keyword search: FTS5's tokenizer splits a code like "ISBA/28/C/CRP" back
 *     into separate words when parsing a quoted query, and the OR'd common
 *     words in the question ("What", "did", "the") swamped it — the actual
 *     top keyword hit was a document about "Effective Control", nothing to do
 *     with CRP.3.
 *
 * A document code named explicitly in the question is stronger evidence of
 * intent than anything a ranking signal can produce from fuzzy text, so it
 * bypasses both search paths entirely.
 */
function extractCodes(question) {
  const found = [...question.matchAll(/ISBA\s*\/\s*[A-Za-z0-9.\/]+/gi)]
    .map((m) => m[0].toUpperCase().replace(/\s+/g, ""))
    // Strip trailing punctuation a sentence leaves behind ("...CRP.3?", "CRP.3)")
    // without touching the periods INSIDE a code (WP.1, CRP.3, Rev.1).
    .map((code) => code.replace(/[^A-Z0-9]+$/, ""));
  return [...new Set(found)];
}

async function exactCodeSearch(env, question) {
  const codes = extractCodes(question);
  if (!codes.length) return [];

  try {
    const condition = codes.map(() => "UPPER(code) = ?").join(" OR ");
    const { results } = await env.DB.prepare(
      `SELECT chunk_id FROM chunks WHERE ${condition} LIMIT 60`,
    ).bind(...codes).all();
    return results.map((r) => r.chunk_id);
  } catch {
    return [];              // a query fault must not break the answer
  }
}

// Common words that carry no topic signal — kept short and generic on purpose;
// this is a coarse net for CANDIDATES, not a precision filter, since anything
// it catches only gets a chance in front of the reranker, never a free pass.
const STOPWORDS = new Set([
  "what", "is", "the", "of", "in", "a", "an", "and", "or", "to", "for",
  "this", "that", "be", "has", "have", "does", "do", "with", "on", "by",
  "are", "was", "were", "been", "its", "it", "as", "at", "into", "about",
]);

function significantWords(text) {
  return new Set((text.toLowerCase().match(/[a-z]{4,}/g) || [])
    .filter((w) => !STOPWORDS.has(w)));
}

/**
 * Find the latest revision of any "living document" — a text that keeps
 * getting reissued (Rev.1, Rev.2, Rev.3…) — whose subject overlaps with the
 * question, and give it a chance to be judged even when no code is named.
 *
 * WHY THIS EXISTS
 * ----------------
 * "What is the current status of the draft exploitation regulations?" never
 * retrieves ISBA/31/C/CRP.1/Rev.3 — the actual current text — because dense
 * embedding cannot tell "the current one" apart from its own history (see
 * preferLatestRevision()'s docstring; VersionRAG measures plain retrieval at
 * ~58% on this exact class of question). exactCodeSearch() solves this when a
 * code is named outright; this is the same idea for when it is not — matched
 * by topic-word overlap against a family's own title, not a hardcoded list of
 * "important" documents. A revision series becomes a candidate automatically
 * the moment it earns a second dated revision; nothing here names ISA's Mining
 * Code specifically.
 *
 * WHY THIS IS SAFE TO GET WRONG SOMETIMES
 * -----------------------------------------
 * Generic Mining Code vocabulary ("draft", "regulations", "exploitation")
 * means more than one family can share 2+ words with a question — measured on
 * real data, the current-status question matches 4 families, not 1. That is
 * fine: this only ADDS distinct candidates to the pool, it forces nothing
 * into the final answer. The cross-encoder reranker still makes the real
 * relevance call, exactly as it does for every other candidate — a wrong
 * guess here costs nothing beyond an unused slot in the pool.
 */
async function flagshipAnchorSearch(env, question) {
  const qWords = significantWords(question);
  if (!qWords.size) return [];

  let rows;
  try {
    const result = await env.DB.prepare(`
      SELECT DISTINCT code, label, pubdate FROM chunks
      WHERE tier != 'secondary' AND pubdate IS NOT NULL
        AND (code LIKE '%/Rev.%' OR code LIKE '%/Add.%' OR code LIKE '%/Corr.%')
    `).all();
    rows = result.results;
  } catch {
    return [];               // a query fault must not break the answer
  }

  const byBase = new Map();
  for (const row of rows) {
    const base = baseCode(row.code);
    if (!base) continue;
    if (!byBase.has(base)) byBase.set(base, []);
    byBase.get(base).push(row);
  }

  const scored = [];
  for (const entries of byBase.values()) {
    // A "living document" needs at least two dated revisions on record —
    // a single Rev.1 with no earlier dated sibling proves nothing about it
    // being an ongoing, actively-revised series.
    const distinctCodes = new Set(entries.map((e) => e.code));
    if (distinctCodes.size < 2) continue;
    const latest = entries.reduce((a, b) => (b.pubdate > a.pubdate ? b : a));
    const titleWords = significantWords(latest.label || "");
    let overlap = 0;
    for (const w of qWords) if (titleWords.has(w)) overlap++;
    if (overlap >= 2) scored.push({ code: latest.code, overlap });
  }
  if (!scored.length) return [];

  // Capped: the best few matches only, so a loosely-related family cannot
  // crowd out the pool the way the whole point of this fix is to prevent.
  const codes = scored.sort((a, b) => b.overlap - a.overlap)
    .slice(0, 3).map((s) => s.code);

  try {
    const placeholders = codes.map(() => "?").join(",");
    const { results } = await env.DB.prepare(
      `SELECT chunk_id FROM chunks WHERE code IN (${placeholders}) LIMIT 24`,
    ).bind(...codes).all();
    return results.map((r) => r.chunk_id);
  } catch {
    return [];
  }
}

async function keywordSearch(env, question) {
  // FTS5 needs a bare term list; punctuation in a document code would be read
  // as query syntax.
  const terms = question
    .replace(/[^\p{L}\p{N}\s/]/gu, " ")
    .split(/\s+/)
    .filter((w) => w.length > 2)
    .slice(0, 12)
    .map((w) => `"${w}"`)
    .join(" OR ");
  if (!terms) return [];

  try {
    const { results } = await env.DB.prepare(
      `SELECT chunk_id FROM chunks_fts WHERE chunks_fts MATCH ?
       ORDER BY rank LIMIT ?`,
    ).bind(terms, TOP_K).all();
    return results.map((r) => r.chunk_id);
  } catch {
    return [];               // a malformed query must not break the answer
  }
}

/** Reciprocal Rank Fusion: rank position matters, raw scores do not. */
function fuse(...lists) {
  const scores = new Map();
  for (const list of lists) {
    list.forEach((id, index) => {
      scores.set(id, (scores.get(id) || 0) + 1 / (RRF_K + index + 1));
    });
  }
  return [...scores.entries()]
    .sort((a, b) => b[1] - a[1])
    .map(([id]) => id);
}

async function loadPassages(env, ids) {
  if (!ids.length) return [];
  const placeholders = ids.map(() => "?").join(",");
  const { results } = await env.DB.prepare(
    `SELECT chunk_id, label, code, page, text, pubdate, language, tier, doc
     FROM chunks WHERE chunk_id IN (${placeholders})`,
  ).bind(...ids).all();

  // Preserve the fused ranking, which the SQL IN clause does not.
  const byId = new Map(results.map((r) => [r.chunk_id, r]));
  return ids.map((id) => byId.get(id)).filter(Boolean);
}

/**
 * Collapse language versions of the same page into one passage.
 *
 * Keyed on document AND page, so a document genuinely relevant across two pages
 * still contributes both — what is removed is the same page repeated in another
 * language. Ranking order is preserved: the winner keeps the position of the
 * best-ranked member of its group, so de-duplication never promotes a weak
 * match above a strong one.
 */
function collapseLanguages(passages) {
  // Pick the winning language per document+page, then keep EVERY passage in
  // that language.
  //
  // Keeping only one passage per document+page was wrong and measurably
  // degraded an answer: two files of ISBA/3/A/5 chunk page 1 differently (16
  // chunks against 17), so their "page 1" passages hold different spans of
  // text. Collapsing them dropped the span carrying the 1998 budget figure and
  // the answer changed from "$4,703,900" to "not explicitly stated".
  //
  // Different languages are the same content and collapse. Different chunks of
  // the same page are different content and must not.
  const winner = new Map();
  for (const passage of passages) {
    const key = `${passage.code || passage.doc || passage.label}|${passage.page}`;
    const rank = LANGUAGE_RANK[passage.language] ?? 9;
    const held = winner.get(key);
    if (held === undefined || rank < held) winner.set(key, rank);
  }
  return passages.filter((passage) => {
    const key = `${passage.code || passage.doc || passage.label}|${passage.page}`;
    return (LANGUAGE_RANK[passage.language] ?? 9) === winner.get(key);
  });
}

/**
 * Strip trailing revision/addendum/corrigendum markers to find a document's
 * REVISION FAMILY — ISBA/31/C/19/Rev.1 and ISBA/31/C/19 share the family
 * "ISBA/31/C/19"; a chain like ".../Rev.1/Corr.1" strips down to the same root.
 */
function baseCode(code) {
  if (!code) return null;
  return code.replace(/(?:\/(?:Rev|Add|Corr)\.\d+)+$/i, "");
}

/**
 * When more than one revision of the SAME document lands in the answer pool,
 * prefer the one dated most recently.
 *
 * WHY THIS EXISTS
 * ----------------
 * Found directly on 2026-09-01: "the most recent revision of the Council's
 * draft regulations text" retrieved both ISBA/31/C/19 and ISBA/31/C/19/Rev.1
 * — the earlier version and the one that supersedes it — with no preference
 * given to the one that actually IS current. Traced to a documented pattern:
 * dense retrieval treats near-identical revisions of the same text as
 * interchangeable, because their embeddings are nearly indistinguishable
 * without an explicit time signal (see the VersionRAG paper — plain retrieval
 * scores ~58% on exactly this class of question).
 *
 * WHY THIS IS A REORDER, NOT A COLLAPSE
 * --------------------------------------
 * collapseLanguages() safely discards duplicates because a translation is
 * guaranteed to carry the same content. A REVISION carries no such guarantee
 * — regulations get renumbered, sections added or removed between drafts, so
 * page 5 of Rev.1 is not "the same content" as page 5 of Rev.3. Discarding an
 * older revision's passage outright risks losing something a later revision
 * genuinely changed or removed. This only REORDERS candidates the reranker
 * already judged relevant — nothing is discarded, so a recency preference
 * never overrides a real relevance judgement, only breaks a tie within it.
 *
 * Passages with no code, whose family has only one member present, or whose
 * dates are missing, keep their existing slot exactly. ISO-format dates
 * (YYYY-MM-DD) compare correctly as plain strings.
 *
 * NOT implemented as Array.sort with a comparator returning 0 for unrelated
 * pairs — tried that first, and it silently failed. sort()'s algorithm does
 * not compare every pair; for two elements separated by others it treats as
 * "equal", it can skip comparing them directly and never correct their
 * relative order. Confirmed with a unit test before this shipped: the exact
 * ISBA/31/C/19 / Rev.1 case kept the OLDER one first. Fixed by finding the
 * exact slots a family occupies and refilling only those, in place — no
 * reliance on sort() inferring an order it was never shown.
 */
function preferLatestRevision(passages) {
  const latestByFamily = new Map();
  for (const passage of passages) {
    const family = baseCode(passage.code);
    if (!family || !passage.pubdate) continue;
    const current = latestByFamily.get(family);
    if (!current || passage.pubdate > current) latestByFamily.set(family, passage.pubdate);
  }

  const familyPositions = new Map();
  passages.forEach((passage, index) => {
    const family = baseCode(passage.code);
    if (family && latestByFamily.has(family)) {
      if (!familyPositions.has(family)) familyPositions.set(family, []);
      familyPositions.get(family).push(index);
    }
  });

  const result = [...passages];
  for (const [family, positions] of familyPositions) {
    if (positions.length < 2) continue;   // nothing to reorder
    const latest = latestByFamily.get(family);
    const members = positions.map((index) => passages[index]);
    // The newest member takes the family's best (earliest) slot; everything
    // else keeps its original relative order in the slots that remain.
    const reordered = [
      ...members.filter((p) => p.pubdate === latest),
      ...members.filter((p) => p.pubdate !== latest),
    ];
    positions.forEach((slot, k) => { result[slot] = reordered[k]; });
  }
  return result;
}

/**
 * Primary passages listed first among whichever passages already made the cut.
 *
 * CHANGED 2026-09-01 — this used to run BEFORE slicing to CONTEXT, which meant
 * a secondary passage could never displace a primary one "that would otherwise
 * have made the cut", full stop. Found exactly why that is now wrong: asked
 * what geographic coordinates Panama submitted, the single best-scoring
 * passage in the whole search — a cross-encoder relevance score of 0.55, the
 * highest measured all week, genuinely the answer — was discarded outright.
 * `searched` showed primary: 8, secondary: 0: eight weakly-relevant primary
 * passages filled every slot ahead of it purely on tier, none of them a
 * better match by the reranker's own judgement.
 *
 * That blanket rule predates the reranker. Before a cross-encoder existed to
 * judge relevance directly, biasing toward primary was a reasonable corrective
 * heuristic over a much weaker fusion-only ranking. It is a liability now that
 * a properly-calibrated relevance judgement exists and gets overridden by it.
 *
 * The safety concern behind the original rule stands and is unaffected: a
 * comment must never be presented as the Authority's own position. That is
 * enforced in the PROMPT (the [SECONDARY] tag and the instruction to attribute
 * — "Germany commented that…" not stated as fact), not by hiding the passage
 * from the model. Tier now only decides display ORDER among whichever
 * passages the reranker already chose, applied AFTER slicing to CONTEXT — so
 * it can no longer cause a passage to be dropped, only listed second.
 */
function preferPrimary(passages) {
  return [...passages].sort((a, b) => {
    const rank = (p) => (p.tier === "secondary" ? 1 : 0);
    return rank(a) - rank(b);
  });
}

/** One citation per DOCUMENT, listing every page drawn on. */
function citationsFor(passages) {
  const documents = new Map();
  for (const passage of passages) {
    const key = passage.code || passage.label;
    const held = documents.get(key);
    if (held) {
      if (!held.pages.includes(passage.page)) held.pages.push(passage.page);
      continue;
    }
    documents.set(key, {
      document: passage.label,
      code: passage.code,
      tier: passage.tier === "secondary" ? "secondary" : "primary",
      pages: [passage.page],
      date: passage.pubdate,
      language: passage.language,
      excerpt: passage.text.slice(0, 320).trim() + "…",
      // sha256 — the chat page turns this into a link to /doc/{sha}, which
      // looks the actual file up in R2 directly. Not a guess at a URL: the
      // real object key includes the file extension (.pdf, .docx…), which
      // isn't stored anywhere in D1, so the doc route resolves it by listing
      // R2 with this hash as the prefix rather than assuming .pdf for
      // everything.
      sha: passage.doc,
    });
  }
  return [...documents.values()].map((citation) => ({
    ...citation,
    pages: citation.pages.sort((a, b) => a - b),
  }));
}

// Below this, the reranker itself judged nothing as strongly relevant to the
// question. Traced directly to the "capital of Nepal" failure: the retrieved
// passages mentioned Nepal only as an ISA member state, a real but WEAK match,
// and the model filled the actual question from its own training instead of
// saying so. Reproduced 5 times: 1 of 5 hallucinated an answer outright.
const LOW_CONFIDENCE = 0.001;

// Which model answers, and the settings IT specifically needs — not shared
// blindly across models, because they need different things.
//
// gpt-oss-120b is a REASONING model: it writes invisible "thinking" tokens
// before its visible answer, out of the SAME token budget as max_tokens.
// Tested live on 2026-09-01 against 20 real questions: 30% of its answers
// stopped mid-sentence at the 700-token cap tuned for the non-reasoning model
// actually in production. Traced to the cause, not guessed at — Cloudflare
// exposes a `reasoning.effort` control (low/medium/high, default medium) for
// this model family. Measured directly: even "low" effort still hit the same
// cap on a demanding 3-topic prompt (700 completion tokens, cut off mid-word).
// "Low" effort AND a bigger budget together were needed — verified at
// max_tokens 1400 the same prompt completed cleanly (finish_reason "stop", a
// real full stop), where 700 and 1000 both still truncated at either effort
// setting alone.
//
// llama-3.3-70b has no reasoning phase, so it gets no such setting and keeps
// the tighter, cheaper budget that has never once produced a truncated or
// empty answer across every test run so far.
const MODEL_CONFIG = {
  "@cf/meta/llama-3.3-70b-instruct-fp8-fast": { maxTokens: 700, reasoningEffort: null },
  "@cf/openai/gpt-oss-120b": { maxTokens: 1400, reasoningEffort: "low" },
};
const ANSWER_MODEL = "@cf/meta/llama-3.3-70b-instruct-fp8-fast";

// Prior turns kept, so the model can resolve "what about their coordinates?"
// after a question about Panama. Bounded to the last few exchanges — the
// context window is shared with the retrieved passages, and a long-running
// conversation would otherwise crowd them out. Retrieval itself still runs on
// the LATEST question's text alone (see handleAsk) — a known v1 limit: a
// pronoun-heavy follow-up can fetch worse passages than a question that
// restates its subject, even though the model can still read the prior
// answer for context once passages are in hand.
const HISTORY_TURNS = 6;

async function answer(env, question, passages, topScore, history) {
  const context = passages
    .map((p, i) => {
      const tag = p.tier === "secondary" ? "SECONDARY" : "PRIMARY";
      return `[${i + 1}] [${tag}] ${p.code || p.label} (page ${p.page})\n${p.text}`;
    })
    .join("\n\n---\n\n");

  const lowConfidence = topScore !== null && topScore < LOW_CONFIDENCE;
  const systemPrompt = lowConfidence
    ? `${SYSTEM_PROMPT}\n\nNone of the retrieved passages scored as strongly relevant to ` +
      `this specific question. Treat that as a reason for care, not a reason to withhold an ` +
      `answer the passages do support: if, having read them, a claim genuinely traces back to ` +
      `something written there, state it — inference from real content is expected. What this ` +
      `signal warns against is the other failure: reaching past the passages for a plausible ` +
      `answer they do not actually support. If nothing in them addresses the question at all, ` +
      `say so plainly.`
    : SYSTEM_PROMPT;

  // Validated defensively — `history` arrives straight from a client request
  // body, not something this Worker generated itself.
  const priorTurns = Array.isArray(history)
    ? history
        .filter((turn) => turn && typeof turn.question === "string" && typeof turn.answer === "string")
        .slice(-HISTORY_TURNS)
        .flatMap((turn) => [
          { role: "user", content: turn.question },
          { role: "assistant", content: turn.answer },
        ])
    : [];

  const messages = [
    { role: "system", content: systemPrompt },
    ...priorTurns,
    { role: "user", content: `Passages:\n\n${context}\n\n---\n\nQuestion: ${question}` },
  ];

  // Retried ONLY on a genuinely EMPTY response — never on a real answer, and a
  // legitimate "the passages do not state this" refusal IS a real answer: the
  // model wrote actual text, it just correctly declined to invent a fact past
  // what the passages support. Retrying that would just be second-guessing a
  // correct refusal, which is not what this guards against.
  //
  // What it guards against: confirmed live on 2026-09-01, testing a reasoning-
  // heavy model — its internal "thinking" before writing an answer can consume
  // the whole response budget, so nothing is ever written. The exact same
  // question, asked twice in a row, produced a real answer once and came back
  // completely empty the other time. Bounded to 3 tries so a model that is
  // reliably broken still fails cleanly rather than retrying forever — this is
  // a safety net for that class of failure, not a quality-improvement scheme,
  // and on the model actually in production it should essentially never fire.
  const config = MODEL_CONFIG[ANSWER_MODEL] || { maxTokens: 700, reasoningEffort: null };
  const requestBody = {
    messages,
    max_tokens: config.maxTokens,
    temperature: 0.15,
  };
  if (config.reasoningEffort) {
    requestBody.reasoning = { effort: config.reasoningEffort };
  }

  const MAX_ATTEMPTS = 3;
  for (let attempt = 1; attempt <= MAX_ATTEMPTS; attempt++) {
    try {
      const result = await env.AI.run(ANSWER_MODEL, requestBody);
      const text = result.response || result.choices?.[0]?.message?.content;
      if (text && text.trim()) return text;
      console.log(`answer attempt ${attempt} of ${MAX_ATTEMPTS} came back empty`);
    } catch (error) {
      console.log(`answer attempt ${attempt} of ${MAX_ATTEMPTS} failed:`, error.message);
    }
  }
  return "No answer was produced.";
}

/**
 * Re-score the candidate passages against the question with a cross-encoder.
 *
 * WHY THIS SITS HERE AND NOT EARLIER
 * ----------------------------------
 * Retrieval finds passages that look like the question. A cross-encoder READS
 * the question and the passage together and scores how well one answers the
 * other, which vector similarity cannot do — similarity has no idea whether a
 * passage answers anything.
 *
 * It runs AFTER collapseLanguages so the budget is not spent scoring six
 * translations of one passage, and BEFORE preferPrimary so that provenance is
 * still the last word. That order matters: the ranker judges RELEVANCE, and
 * relevance is not authority. A country's comment on a draft regulation is
 * highly relevant to a question about that regulation — and quoting it as the
 * Authority's position is exactly the bug that made the chatbot cite
 * ISBA/23/C/12 for text written by the Netherlands. The ranker decides what
 * surfaces; the tier decides how it may be used.
 *
 * DEGRADES, NEVER BREAKS
 * ----------------------
 * If the model errors or returns something unexpected, the existing fused
 * order is returned untouched. A worse ranking is a worse answer; a thrown
 * error is no answer at all, and every adapter in this project fails soft for
 * the same reason.
 */
async function rerank(env, question, passages) {
  if (passages.length <= 1) return { passages, topScore: null };

  try {
    const result = await env.AI.run(env.RERANK_MODEL, {
      query: question,
      // Truncated because the cross-encoder pays per character and a passage's
      // relevance is decided by its opening far more than its tail.
      contexts: passages.map((p) => ({ text: (p.text || "").slice(0, RERANK_CHARS) })),
    });

    const scored = result?.response;
    if (!Array.isArray(scored) || !scored.length) return { passages, topScore: null };

    const reordered = scored
      .filter((s) => Number.isInteger(s.id) && passages[s.id])
      .map((s) => passages[s.id]);

    // Anything the model did not return keeps its place at the back rather
    // than being dropped — a missing score is not evidence of irrelevance.
    const seen = new Set(reordered);
    const finalOrder = [...reordered, ...passages.filter((p) => !seen.has(p))];

    // The reranker's OWN judgement of relevance, kept for answer() to use as a
    // caution signal. First pass, not a calibrated threshold: measured on one
    // real query, a genuinely relevant passage scored 0.0032 against ~0.00004
    // for an irrelevant one, roughly two orders of magnitude apart. Worth
    // tightening once real usage gives a broader sample.
    const topScore = scored.reduce((max, s) => Math.max(max, s.score ?? -Infinity), -Infinity);
    return { passages: finalOrder, topScore: Number.isFinite(topScore) ? topScore : null };
  } catch (error) {
    console.log("rerank failed, keeping fused order:", error.message);
    return { passages, topScore: null };
  }
}

// ---------------------------------------------------------------- handlers

async function handleAsk(env, question, history) {
  const started = Date.now();

  const vector = await embed(env, question);
  const [semantic, keyword, codeMatch, flagship] = await Promise.all([
    semanticSearch(env, vector),
    keywordSearch(env, question),
    exactCodeSearch(env, question),
    flagshipAnchorSearch(env, question),
  ]);

  // Exact code matches and flagship anchors go to the FRONT, ahead of the
  // fused ranking — see exactCodeSearch() and flagshipAnchorSearch() for why
  // fuzzy search alone misses these.
  //
  // Load a wider pool than is needed, because de-duplication removes some.
  // Trimming to CONTEXT first would leave fewer than CONTEXT distinct sources.
  const ranked = [...new Set([...codeMatch, ...flagship, ...fuse(semantic, keyword)])]
    .slice(0, POOL);
  const pool = await loadPassages(env, ranked);
  const deduped = collapseLanguages(pool);
  const { passages: relevant, topScore } = await rerank(env, question, deduped);
  // Recency reorder runs on the FULL candidate list — it needs every revision
  // family member visible to promote the latest one, including ones sitting
  // just past the CONTEXT cutoff. Slice to CONTEXT on genuine relevance +
  // recency order ONLY, THEN apply the primary/secondary display preference —
  // reversed from the previous order on 2026-09-01, see preferPrimary()'s
  // docstring for why tier can no longer decide what gets shown, only how
  // whatever was chosen gets listed.
  const passages = preferPrimary(preferLatestRevision(relevant).slice(0, CONTEXT));

  if (!passages.length) {
    return {
      question,
      answer: "No relevant passages were found in the corpus.",
      citations: [],
      searched: { semantic: semantic.length, keyword: keyword.length, codeMatch: codeMatch.length, flagship: flagship.length },
    };
  }

  const text = await answer(env, question, passages, topScore, history);

  return {
    question,
    answer: text,
    disclaimer: "Answers are AI-generated and should be verified against the source document.",
    citations: citationsFor(passages),
    searched: {
      semantic: semantic.length,
      keyword: keyword.length,
      codeMatch: codeMatch.length,
      flagship: flagship.length,
      pooled: pool.length,
      afterDuplicateLanguages: passages.length,
      primary: passages.filter((p) => p.tier !== "secondary").length,
      secondary: passages.filter((p) => p.tier === "secondary").length,
    },
    ms: Date.now() - started,
  };
}

async function handleHealth(env) {
  const checks = {};
  const run = async (name, fn) => {
    try { checks[name] = { ok: true, ...(await fn()) }; }
    catch (error) { checks[name] = { ok: false, error: error.message }; }
  };

  await run("r2", async () => ({ objects: (await env.DOCUMENTS.list({ limit: 1 })).objects.length }));
  await run("d1", async () => {
    const row = await env.DB.prepare("SELECT COUNT(*) AS n FROM chunks").first();
    return { passages: row.n };
  });
  await run("vectorize", async () => {
    const info = await env.VECTORIZE.describe();
    return { dimensions: info.dimensions, vectors: info.vectorCount };
  });
  await run("ai", async () => ({ dimensions: (await embed(env, "test")).length }));

  const healthy = Object.values(checks).every((c) => c.ok);
  return { healthy, checks };
}

// A speed bump, not real security — the underlying documents are already
// public on isa.org.jm. The point is to stop a casually-found link from
// running up real API costs, not to protect anything confidential. Checked
// via a header (X-Passcode), not a query string, so it never lands in
// browser history, server logs, or a Referer header the way a URL parameter
// would — the chat page's own JS sends it that way even for the document
// links, which is why those are fetch()+blob rather than plain <a href>.
function hasValidPasscode(request, env) {
  if (!env.PASSCODE) return true;   // gate simply doesn't apply if unset
  return request.headers.get("X-Passcode") === env.PASSCODE;
}

/**
 * Serve a source document straight out of R2 by its sha256.
 *
 * The real object key carries a file extension (.pdf, .docx…) that is not
 * stored anywhere in D1 — chunks only ever needed the text, not the file
 * format. Rather than add a column for it, or guess ".pdf" and fail on the
 * rare exception, this lists R2 with the hash as a prefix and takes whatever
 * key actually comes back — correct for every format already in the corpus
 * without needing to enumerate them.
 */
async function handleDoc(env, sha256) {
  if (!/^[0-9a-f]{64}$/i.test(sha256)) {
    return { status: 400, error: "Not a valid document id." };
  }
  const prefix = `docs/${sha256.slice(0, 2)}/${sha256}`;
  const listed = await env.DOCUMENTS.list({ prefix, limit: 1 });
  const match = listed.objects[0];
  if (!match) return { status: 404, error: "Document not found." };

  const object = await env.DOCUMENTS.get(match.key);
  if (!object) return { status: 404, error: "Document not found." };

  return {
    status: 200,
    body: object.body,
    contentType: object.httpMetadata?.contentType || "application/octet-stream",
    filename: match.key.split("/").pop(),
  };
}

// The chat page. Deliberately one file with no build step, matching the rest
// of this project — the same reasoning that keeps everything else here
// stdlib-heavy and dependency-free.
const CHAT_PAGE_HTML = `<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ISA Document Intelligence</title>
<style>
  :root {
    --ink: #16211f; --ink-soft: #4a5a57; --ink-faint: #8a9895;
    --ground: #f4f6f5; --surface: #ffffff; --rule: #dde4e2;
    --accent: #0e6b62; --accent-soft: #e3f0ee;
    --primary-badge: #0e6b62; --secondary-badge: #9c6510;
    --error: #9c3b34;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; background: var(--ground); color: var(--ink);
    font-family: -apple-system, "Segoe UI", system-ui, sans-serif;
    display: flex; flex-direction: column; height: 100vh;
  }
  header {
    padding: 14px 20px; background: var(--surface); border-bottom: 1px solid var(--rule);
    display: flex; align-items: baseline; gap: 10px; flex-wrap: wrap;
  }
  header h1 { font-size: 17px; margin: 0; font-weight: 700; }
  header p { font-size: 13px; color: var(--ink-soft); margin: 0; }

  /* ---------- passcode gate ---------- */
  #gate {
    flex: 1; display: flex; align-items: center; justify-content: center; padding: 20px;
  }
  #gate form {
    background: var(--surface); border: 1px solid var(--rule); border-radius: 8px;
    padding: 28px; max-width: 320px; width: 100%; text-align: center;
  }
  #gate h2 { margin: 0 0 6px; font-size: 16px; }
  #gate p { color: var(--ink-soft); font-size: 13px; margin: 0 0 16px; }
  #gate input {
    width: 100%; padding: 10px 12px; font-size: 15px; border: 1px solid var(--rule);
    border-radius: 6px; margin-bottom: 10px;
  }
  #gate button, .send-btn {
    width: 100%; padding: 10px; font-size: 14px; font-weight: 600; color: #fff;
    background: var(--accent); border: none; border-radius: 6px; cursor: pointer;
  }
  #gate button:hover, .send-btn:hover { opacity: .92; }
  #gate .err { color: var(--error); font-size: 12.5px; margin-top: 8px; min-height: 16px; }

  /* ---------- chat ---------- */
  #layout { flex: 1; display: none; min-height: 0; }
  #sidebar {
    width: 220px; flex: 0 0 auto; background: var(--surface); border-right: 1px solid var(--rule);
    display: flex; flex-direction: column; padding: 12px; gap: 8px; overflow-y: auto;
  }
  #new-chat-btn {
    width: 100%; padding: 8px 10px; font-size: 13px; font-weight: 600; color: var(--accent);
    background: var(--accent-soft); border: 1px solid transparent; border-radius: 6px; cursor: pointer;
    text-align: left;
  }
  #new-chat-btn:hover { opacity: .85; }
  #chat-list { display: flex; flex-direction: column; gap: 2px; overflow-y: auto; }
  .chat-item {
    display: flex; align-items: center; gap: 4px; padding: 7px 8px; border-radius: 6px;
    cursor: pointer; font-size: 13px; color: var(--ink-soft);
  }
  .chat-item:hover { background: var(--ground); }
  .chat-item.active { background: var(--accent-soft); color: var(--ink); font-weight: 600; }
  .chat-item .title {
    flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; min-width: 0;
  }
  .chat-item .del {
    flex: 0 0 auto; color: var(--ink-faint); font-size: 14px; line-height: 1; padding: 2px 4px;
    border-radius: 4px; visibility: hidden;
  }
  .chat-item:hover .del { visibility: visible; }
  .chat-item .del:hover { color: var(--error); background: var(--ground); }
  #app { flex: 1; display: flex; flex-direction: column; min-height: 0; min-width: 0; }
  #thread { flex: 1; overflow-y: auto; padding: 18px; display: flex; flex-direction: column; gap: 16px; }
  .msg { max-width: 720px; }
  .msg.user { align-self: flex-end; }
  .msg.assistant { align-self: flex-start; width: 100%; }
  .bubble {
    padding: 10px 14px; border-radius: 10px; font-size: 14.5px; line-height: 1.55;
    white-space: pre-wrap;
  }
  .msg.user .bubble { background: var(--accent); color: #fff; border-bottom-right-radius: 3px; }
  .msg.assistant .bubble {
    background: var(--surface); border: 1px solid var(--rule); border-bottom-left-radius: 3px;
  }
  .msg.assistant .bubble.pending { color: var(--ink-faint); font-style: italic; }
  .msg.assistant .bubble.error { border-color: var(--error); color: var(--error); }

  .citations { margin-top: 8px; display: flex; flex-direction: column; gap: 6px; }
  .citation {
    background: var(--surface); border: 1px solid var(--rule); border-radius: 8px;
    padding: 8px 12px; font-size: 12.5px;
  }
  .citation .head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .citation .doc-title { font-weight: 600; color: var(--ink); }
  .badge {
    font-size: 10px; font-weight: 700; letter-spacing: .04em; text-transform: uppercase;
    padding: 2px 6px; border-radius: 3px; color: #fff;
  }
  .badge.primary { background: var(--primary-badge); }
  .badge.secondary { background: var(--secondary-badge); }
  .citation .meta { color: var(--ink-faint); margin-top: 2px; }
  .citation .excerpt { color: var(--ink-soft); margin-top: 4px; font-style: italic; }
  .citation a.view-src { color: var(--accent); text-decoration: none; font-weight: 600; }
  .citation a.view-src:hover { text-decoration: underline; }
  .disclaimer { font-size: 11px; color: var(--ink-faint); margin-top: 8px; }

  form#composer {
    display: flex; gap: 8px; padding: 14px 18px; background: var(--surface);
    border-top: 1px solid var(--rule);
  }
  #q {
    flex: 1; resize: none; font: inherit; font-size: 14.5px; padding: 10px 12px;
    border: 1px solid var(--rule); border-radius: 8px; max-height: 120px;
  }
  #composer .send-btn { width: auto; padding: 0 22px; }
  #composer .send-btn:disabled { opacity: .5; cursor: default; }
</style>
</head>
<body>

<header>
  <h1>ISA Document Intelligence</h1>
  <p>Answers drawn from ISA's session documents, with citations you can check.</p>
</header>

<div id="gate">
  <form id="gate-form">
    <h2>Enter access code</h2>
    <p>This tool is for ISA colleagues. Ask if you don't have the code.</p>
    <input type="password" id="passcode" autocomplete="off" placeholder="Access code" required>
    <button type="submit">Continue</button>
    <div class="err" id="gate-err"></div>
  </form>
</div>

<div id="layout">
  <aside id="sidebar">
    <button type="button" id="new-chat-btn">+ New chat</button>
    <div id="chat-list"></div>
  </aside>
  <div id="app">
    <div id="thread"></div>
    <form id="composer">
      <textarea id="q" rows="1" placeholder="Ask about an ISA document, session or process…" required></textarea>
      <button type="submit" class="send-btn" id="send-btn">Ask</button>
    </form>
  </div>
</div>

<script>
(function () {
  var STORAGE_KEY = "isa_passcode";
  var CHATS_KEY = "isa_chats";           // { chats: [{id, title, turns, updatedAt}], activeId }
  var LEGACY_THREAD_KEY = "isa_chat_thread"; // one-time migration from the single-thread version
  var TURN_LIMIT = 40;   // stored turns kept per chat; well past HISTORY_TURNS sent to the model
  var CHAT_LIMIT = 60;   // stored chats kept per device before the oldest (by updatedAt) drop
  var gate = document.getElementById("gate");
  var layout = document.getElementById("layout");
  var thread = document.getElementById("thread");
  var chatListEl = document.getElementById("chat-list");
  var history = [];      // [{question, answer}] for the ACTIVE chat, sent back to the server each turn
  var state = null;      // { chats: [...], activeId }

  function passcode() { return localStorage.getItem(STORAGE_KEY) || ""; }

  function newId() {
    return Date.now().toString(36) + Math.random().toString(36).slice(2, 8);
  }

  function newChatObj() {
    return { id: newId(), title: "New chat", turns: [], updatedAt: Date.now() };
  }

  // Multiple named chats live only in this browser's localStorage — nothing
  // is persisted server-side, so the list is tied to one device, not a login.
  // A pre-existing single-thread save (the version shipped before multiple
  // chats existed) is folded in once as the first chat, then left alone.
  function loadState() {
    try {
      var raw = localStorage.getItem(CHATS_KEY);
      if (raw) {
        var parsed = JSON.parse(raw);
        if (parsed && Array.isArray(parsed.chats)) return parsed;
      }
    } catch (e) {
      localStorage.removeItem(CHATS_KEY);
    }

    try {
      var legacyRaw = localStorage.getItem(LEGACY_THREAD_KEY);
      var legacyTurns = legacyRaw ? JSON.parse(legacyRaw) : null;
      if (Array.isArray(legacyTurns) && legacyTurns.length) {
        var migrated = { id: newId(), title: legacyTurns[0].question || "New chat", turns: legacyTurns, updatedAt: Date.now() };
        localStorage.removeItem(LEGACY_THREAD_KEY);
        return { chats: [migrated], activeId: migrated.id };
      }
    } catch (e) { /* ignore a legacy save that fails to parse */ }

    return { chats: [], activeId: null };
  }

  function saveState() {
    try {
      var trimmed = state.chats
        .slice()
        .sort(function (a, b) { return b.updatedAt - a.updatedAt; })
        .slice(0, CHAT_LIMIT)
        .map(function (c) { return { id: c.id, title: c.title, turns: c.turns.slice(-TURN_LIMIT), updatedAt: c.updatedAt }; });
      state.chats = trimmed;
      localStorage.setItem(CHATS_KEY, JSON.stringify(state));
    } catch (e) {
      // Storage full or disabled (e.g. private browsing) — chat still works
      // for this page load, it just won't survive a refresh.
    }
  }

  function activeChat() {
    var found = null;
    state.chats.forEach(function (c) { if (c.id === state.activeId) found = c; });
    return found;
  }

  function chatTitle(chat) {
    var q = (chat.turns[0] && chat.turns[0].question) || chat.title || "New chat";
    return q.length > 42 ? q.slice(0, 41) + "…" : q;
  }

  function renderSidebar() {
    chatListEl.innerHTML = "";
    state.chats
      .slice()
      .sort(function (a, b) { return b.updatedAt - a.updatedAt; })
      .forEach(function (c) {
        var item = el("div", "chat-item" + (c.id === state.activeId ? " active" : ""));
        item.appendChild(el("span", "title", chatTitle(c)));
        var del = el("span", "del", "\\u00D7");
        del.title = "Delete this chat";
        del.addEventListener("click", function (e) {
          e.stopPropagation();
          if (!confirm("Delete this chat? This can't be undone.")) return;
          deleteChat(c.id);
        });
        item.appendChild(del);
        item.addEventListener("click", function () { selectChat(c.id); });
        chatListEl.appendChild(item);
      });
  }

  function renderThread(chat) {
    thread.innerHTML = "";
    history = [];
    chat.turns.forEach(function (turn) {
      addUserMessage(turn.question);
      var msg = el("div", "msg assistant");
      thread.appendChild(msg);
      fillAssistant(msg, turn.data || {});
      history.push({ question: turn.question, answer: (turn.data && turn.data.answer) || "" });
    });
  }

  function selectChat(id) {
    state.activeId = id;
    saveState();
    renderSidebar();
    renderThread(activeChat());
    document.getElementById("q").focus();
  }

  function createChat() {
    var chat = newChatObj();
    state.chats.push(chat);
    state.activeId = chat.id;
    saveState();
    renderSidebar();
    renderThread(chat);
    document.getElementById("q").focus();
  }

  function deleteChat(id) {
    state.chats = state.chats.filter(function (c) { return c.id !== id; });
    if (state.activeId === id) {
      var remaining = state.chats.slice().sort(function (a, b) { return b.updatedAt - a.updatedAt; });
      state.activeId = remaining.length ? remaining[0].id : null;
    }
    if (!state.chats.length) {
      var chat = newChatObj();
      state.chats.push(chat);
      state.activeId = chat.id;
    }
    saveState();
    renderSidebar();
    renderThread(activeChat());
  }

  function showApp() {
    gate.style.display = "none";
    layout.style.display = "flex";
    state = loadState();
    if (!state.chats.length || !activeChat()) {
      var chat = newChatObj();
      state.chats.push(chat);
      state.activeId = chat.id;
      saveState();
    }
    renderSidebar();
    renderThread(activeChat());
    document.getElementById("q").focus();
  }

  // ---- gate ----
  document.getElementById("gate-form").addEventListener("submit", function (e) {
    e.preventDefault();
    var code = document.getElementById("passcode").value.trim();
    if (!code) return;
    localStorage.setItem(STORAGE_KEY, code);
    // Verified on the first real question, not here — a wrong code just
    // means that first question comes back 401 and the gate reopens with a
    // message, rather than doing a whole extra round trip just to check.
    showApp();
  });

  function rejectPasscode(message) {
    localStorage.removeItem(STORAGE_KEY);
    layout.style.display = "none";
    gate.style.display = "flex";
    document.getElementById("gate-err").textContent = message || "That code was not accepted.";
    document.getElementById("passcode").value = "";
    document.getElementById("passcode").focus();
  }

  document.getElementById("new-chat-btn").addEventListener("click", createChat);

  if (passcode()) showApp();

  // ---- chat ----
  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  }

  function renderCitation(c) {
    var wrap = el("div", "citation");
    var head = el("div", "head");
    head.appendChild(el("span", "doc-title", c.document || c.code || "Untitled document"));
    if (c.tier) head.appendChild(el("span", "badge " + c.tier, c.tier));
    wrap.appendChild(head);

    var metaBits = [];
    if (c.code) metaBits.push(c.code);
    if (c.pages && c.pages.length) metaBits.push("page" + (c.pages.length > 1 ? "s " : " ") + c.pages.join(", "));
    if (c.date) metaBits.push(c.date);
    if (c.language) metaBits.push(c.language.toUpperCase());
    if (metaBits.length) wrap.appendChild(el("div", "meta", metaBits.join(" · ")));

    if (c.excerpt) wrap.appendChild(el("div", "excerpt", "\\u201C" + c.excerpt + "\\u201D"));

    if (c.sha) {
      var link = el("a", "view-src", "View source document \\u2192");
      link.href = "#";
      link.addEventListener("click", function (e) {
        e.preventDefault();
        openDocument(c.sha);
      });
      wrap.appendChild(link);
    }
    return wrap;
  }

  // A plain <a href="/doc/..."> would need the passcode in the URL for the
  // server to allow it — this fetches with the header instead and opens the
  // result as a blob, so the code never appears in a link, browser history,
  // or a Referer header.
  function openDocument(sha) {
    fetch("/doc/" + sha, { headers: { "X-Passcode": passcode() } })
      .then(function (r) {
        if (r.status === 401) { rejectPasscode(); throw new Error("unauthorised"); }
        if (!r.ok) throw new Error("Could not open the document (" + r.status + ").");
        return r.blob();
      })
      .then(function (blob) {
        window.open(URL.createObjectURL(blob), "_blank");
      })
      .catch(function (err) {
        if (err.message !== "unauthorised") alert(err.message);
      });
  }

  function addUserMessage(text) {
    var msg = el("div", "msg user");
    msg.appendChild(el("div", "bubble", text));
    thread.appendChild(msg);
    thread.scrollTop = thread.scrollHeight;
  }

  function addPendingAssistant() {
    var msg = el("div", "msg assistant");
    msg.appendChild(el("div", "bubble pending", "Thinking…"));
    thread.appendChild(msg);
    thread.scrollTop = thread.scrollHeight;
    return msg;
  }

  function fillAssistant(msgEl, data) {
    msgEl.innerHTML = "";
    var bubble = el("div", "bubble", data.answer || "No answer was produced.");
    msgEl.appendChild(bubble);
    if (data.citations && data.citations.length) {
      var box = el("div", "citations");
      data.citations.forEach(function (c) { box.appendChild(renderCitation(c)); });
      msgEl.appendChild(box);
    }
    if (data.disclaimer) msgEl.appendChild(el("div", "disclaimer", data.disclaimer));
    thread.scrollTop = thread.scrollHeight;
  }

  function failAssistant(msgEl, message) {
    msgEl.innerHTML = "";
    msgEl.appendChild(el("div", "bubble error", message));
  }

  var composer = document.getElementById("composer");
  var qBox = document.getElementById("q");
  var sendBtn = document.getElementById("send-btn");

  composer.addEventListener("submit", function (e) {
    e.preventDefault();
    var question = qBox.value.trim();
    if (!question) return;
    qBox.value = "";
    qBox.style.height = "auto";
    sendBtn.disabled = true;

    addUserMessage(question);
    var pending = addPendingAssistant();
    var chatId = state.activeId; // captured now — the user may switch chats before the reply lands

    fetch("/ask", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Passcode": passcode() },
      body: JSON.stringify({ question: question, history: history.slice(-6) }),
    })
      .then(function (r) {
        if (r.status === 401) { rejectPasscode(); throw new Error("unauthorised"); }
        return r.json();
      })
      .then(function (data) {
        if (data.error) { failAssistant(pending, data.error); return; }
        fillAssistant(pending, data);
        var chat = null;
        state.chats.forEach(function (c) { if (c.id === chatId) chat = c; });
        if (!chat) return; // that chat was deleted while the request was in flight
        chat.turns.push({ question: question, data: data });
        chat.updatedAt = Date.now();
        saveState();
        if (chatId === state.activeId) {
          history.push({ question: question, answer: data.answer || "" });
          renderSidebar(); // title/order can change on turn 1 — cheap to just redraw
        }
      })
      .catch(function (err) {
        if (err.message !== "unauthorised") {
          failAssistant(pending, "Something went wrong reaching the server. Please try again.");
        }
      })
      .finally(function () { sendBtn.disabled = false; qBox.focus(); });
  });

  qBox.addEventListener("keydown", function (e) {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      composer.dispatchEvent(new Event("submit", { cancelable: true }));
    }
  });
  qBox.addEventListener("input", function () {
    qBox.style.height = "auto";
    qBox.style.height = Math.min(qBox.scrollHeight, 120) + "px";
  });
})();
</script>
</body>
</html>`;

export default {
  async fetch(request, env) {
    const url = new URL(request.url);

    if (request.method === "OPTIONS") {
      return new Response(null, { headers: CORS });
    }

    const json = (body, status = 200) =>
      new Response(JSON.stringify(body, null, 2), {
        status,
        headers: { "content-type": "application/json; charset=utf-8", ...CORS },
      });

    try {
      if (url.pathname === "/health") {
        const result = await handleHealth(env);
        return json(result, result.healthy ? 200 : 503);
      }

      if (url.pathname === "/") {
        return new Response(CHAT_PAGE_HTML, {
          headers: { "content-type": "text/html; charset=utf-8" },
        });
      }

      if (url.pathname === "/ask") {
        if (!hasValidPasscode(request, env)) {
          return json({ error: "Invalid or missing passcode." }, 401);
        }
        let question = url.searchParams.get("q");
        let history;
        if (request.method === "POST") {
          const body = await request.json().catch(() => ({}));
          question = body.question || body.q || question;
          history = body.history;
        }
        if (!question || question.trim().length < 3) {
          return json({ error: "Provide a question, e.g. /ask?q=your question" }, 400);
        }
        return json(await handleAsk(env, question.trim(), history));
      }

      if (url.pathname.startsWith("/doc/")) {
        if (!hasValidPasscode(request, env)) {
          return json({ error: "Invalid or missing passcode." }, 401);
        }
        const sha256 = url.pathname.slice("/doc/".length);
        const result = await handleDoc(env, sha256);
        if (result.status !== 200) return json({ error: result.error }, result.status);
        return new Response(result.body, {
          headers: {
            "content-type": result.contentType,
            // inline, not attachment: a colleague clicking a citation should
            // see the PDF open, not be prompted to save a file they may not
            // recognise the name of.
            "content-disposition": `inline; filename="${result.filename}"`,
            ...CORS,
          },
        });
      }

      return json({
        service: "ISA Document Intelligence",
        endpoints: ["/", "/health", "/ask?q=your+question", "/doc/{sha256}"],
        scope: "ISA session documents, and other material verified present on isa.org.jm",
      });
    } catch (error) {
      console.error("handler error:", error.stack || error.message);
      return json({ error: error.message }, 500);
    }
  },
};
