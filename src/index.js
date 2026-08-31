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

const TOP_K = 24;          // candidates from each search before merging
const POOL = 40;           // fused candidates loaded before de-duplication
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
- A passage MENTIONING something is not the same as it ANSWERING the question about that
  thing. If a passage names Nepal as a member state but does not state its capital, and the
  question asks for the capital, the correct answer is "the passages do not state this" -
  even though you may know the answer yourself. Filling a gap from your own knowledge is
  the one failure mode this tool cannot afford, because every answer is presented as drawn
  from the Authority's own documents.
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
    `SELECT chunk_id, label, code, page, text, pubdate, language, tier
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
 * Primary passages first, secondary ones filling only the remaining slots.
 *
 * A STABLE sort: within each tier, the existing relevance order (from Reciprocal
 * Rank Fusion, already applied before this runs) is untouched. Secondary passages
 * are not discarded — Luca asked for comments and consultation submissions to stay
 * searchable — but a secondary result never displaces a primary one that would
 * otherwise have made the cut.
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

async function answer(env, question, passages, topScore) {
  const context = passages
    .map((p, i) => {
      const tag = p.tier === "secondary" ? "SECONDARY" : "PRIMARY";
      return `[${i + 1}] [${tag}] ${p.code || p.label} (page ${p.page})\n${p.text}`;
    })
    .join("\n\n---\n\n");

  const lowConfidence = topScore !== null && topScore < LOW_CONFIDENCE;
  const systemPrompt = lowConfidence
    ? `${SYSTEM_PROMPT}\n\nNone of the retrieved passages scored as strongly relevant to ` +
      `this specific question. Treat that as a signal, not a formality: check twice before ` +
      `stating anything, and if the exact fact asked is not written in a passage, say so ` +
      `plainly rather than reasoning your way to a plausible-sounding answer.`
    : SYSTEM_PROMPT;

  const result = await env.AI.run("@cf/meta/llama-3.1-8b-instruct-fp8", {
    messages: [
      { role: "system", content: systemPrompt },
      { role: "user", content: `Passages:\n\n${context}\n\n---\n\nQuestion: ${question}` },
    ],
    max_tokens: 700,
    temperature: 0.15,
  });

  return result.response
      || result.choices?.[0]?.message?.content
      || "No answer was produced.";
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

async function handleAsk(env, question) {
  const started = Date.now();

  const vector = await embed(env, question);
  const [semantic, keyword, codeMatch] = await Promise.all([
    semanticSearch(env, vector),
    keywordSearch(env, question),
    exactCodeSearch(env, question),
  ]);

  // An exact code match goes to the FRONT, ahead of the fused ranking — see
  // exactCodeSearch() for why fuzzy search alone misses these.
  //
  // Load a wider pool than is needed, because de-duplication removes some.
  // Trimming to CONTEXT first would leave fewer than CONTEXT distinct sources.
  const ranked = [...new Set([...codeMatch, ...fuse(semantic, keyword)])].slice(0, POOL);
  const pool = await loadPassages(env, ranked);
  const deduped = collapseLanguages(pool);
  const { passages: relevant, topScore } = await rerank(env, question, deduped);
  const passages = preferPrimary(relevant).slice(0, CONTEXT);

  if (!passages.length) {
    return {
      question,
      answer: "No relevant passages were found in the corpus.",
      citations: [],
      searched: { semantic: semantic.length, keyword: keyword.length, codeMatch: codeMatch.length },
    };
  }

  const text = await answer(env, question, passages, topScore);

  return {
    question,
    answer: text,
    disclaimer: "Answers are AI-generated and should be verified against the source document.",
    citations: citationsFor(passages),
    searched: {
      semantic: semantic.length,
      keyword: keyword.length,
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

      if (url.pathname === "/ask") {
        let question = url.searchParams.get("q");
        if (request.method === "POST") {
          const body = await request.json().catch(() => ({}));
          question = body.question || body.q || question;
        }
        if (!question || question.trim().length < 3) {
          return json({ error: "Provide a question, e.g. /ask?q=your question" }, 400);
        }
        return json(await handleAsk(env, question.trim()));
      }

      return json({
        service: "ISA Document Intelligence",
        endpoints: ["/health", "/ask?q=your+question"],
        scope: "ISA session documents, and other material verified present on isa.org.jm",
      });
    } catch (error) {
      console.error("handler error:", error.stack || error.message);
      return json({ error: error.message }, 500);
    }
  },
};
