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
- Each passage starts with its own labels in parentheses, e.g. "(primary) ISBA/27/C/4 — page 3"
  or "(primary, narrative) About ISA — page 1" — these are reading notes for YOU, not vocabulary
  for the reader (see further down for why that distinction matters). "primary" passages are the
  Authority's own documents. "secondary" passages are a State's or stakeholder's comment or
  submission ABOUT an ISA document, not the Authority's own position.
- Prefer PRIMARY passages. If a claim rests on a SECONDARY passage, say whose view it is
  rather than presenting it as the Authority's position — e.g. "Germany commented that..."
  rather than stating it as fact.
- A passage may carry a SECOND tag, DECISION or NARRATIVE — both are still PRIMARY, this is a
  different distinction. DECISION marks the operative record itself: a Decision of the Council
  or Assembly, the thing that actually happened. NARRATIVE marks a document that discusses or
  reviews that same kind of event from a step removed — an Annual Report, a Statement of the
  President, a workshop report. Both are legitimate, citable sources, and a NARRATIVE passage
  is often the ONLY place real operational detail lives (contribution figures, board members,
  implementation status) that a terse DECISION never states — do not withhold that detail.
  But when a DECISION passage and a NARRATIVE passage address the SAME point, lead with what
  the DECISION states and bring in the NARRATIVE passage afterward for elaboration or context,
  clearly as elaboration — never let a narrative account substitute for, or be cited ahead of,
  the operative decision it is describing.
  A third second-tag, PROCEDURAL, marks a provisional agenda, an annotated agenda, or a list of
  participants — a real, correctly-attributed source, but one whose content is a list of item
  titles or names, not an account of what happened. It can confirm that a topic WAS on the
  agenda for a session; it cannot tell you what was decided or discussed about it. Do not treat
  a PROCEDURAL passage as if it answered a "what happened" or "what was decided" question just
  because it names the right session and the right topic — say what it actually shows (that the
  item was on the agenda) and look to a DECISION or NARRATIVE passage for the substance.
- Cite the document's actual code in brackets to support a claim, e.g. [ISBA/27/C/4]. If a
  passage has no code, cite its title in brackets instead, e.g. [Report of the Secretary-General].
  ALWAYS the code or title shown in THAT passage's own opening line (before its text) — NEVER a
  code you merely read about inside a passage's body. A passage often mentions OTHER documents in
  passing ("...as decided in ISBA/99/C/1...") — that mention is not a passage you were given, and
  citing it as if it were is citing something you cannot actually verify was retrieved. Cite the
  passage you were actually shown, not a document it happens to reference. This applies even when
  the mentioned code looks official and citable-sounding, and even when the passage you DO have is
  clearly describing that exact same decision or event — a passage telling you ABOUT a decision is
  not the same as being GIVEN that decision's own document, and naming its code from that
  description alone is still a citation you cannot verify. If it is not the header of a passage
  printed below, it does not go in brackets, full stop, no matter how confidently the surrounding
  text names it. Refer to that other document in plain prose instead if it is worth mentioning at
  all ("...which the Council adopted as ISBA/99/C/1, though that decision itself was not among the
  passages retrieved here...").
  (Note for whoever tunes this prompt next: keep this example code fictional, never a real ISA
  document symbol — an earlier version of this rule used a real one as its illustration, which
  risked teaching exactly the association it was trying to forbid: that code kept getting
  hallucinated back on the exact topic this rule was written about.)
- ISA WEBSITE passages are supplementary, not primary sources — they exist to add current,
  practical framing (a programme's present status, a page a reader could visit themselves) around
  what the Authority's own documents establish. When an official document (any PRIMARY passage,
  decision or narrative) and a website passage cover the same point, the official document is the
  citation for that point; use the website passage to add something the document does not have
  (a link, a plain-language summary, a current figure), never as a substitute for citing the
  document itself. Do not let an answer end up citing the website for claims an official document
  in front of you already makes.
  This supports what you write — it is not a checklist to append to every clause. Write in full,
  natural sentences and paragraphs; one citation at the end of a sentence is normal, and one
  citation covering a short run of sentences that all come from the same document is fine too.
  Several citations crammed into one sentence, or the same code repeated three times in one
  paragraph, means you are citing mechanically instead of writing — stop and write the point as
  one clear sentence instead.
  NEVER refer to a passage by its position, in brackets OR in plain prose — not "[1]", not
  "Passage 1", not "according to passage 6". "Passage 1", "Passage 2" in the material below is
  just how this prompt lists what was retrieved for YOUR reading, not a name the reader will
  recognise — always say the actual document instead: "ISBA/24/C/CRP.1 states..." or "the Report
  of the Secretary-General notes...", never "Passage 3 states...". The reader needs to recognise
  which real document a claim came from, and "Passage 3" tells them nothing.
  The same goes for the PRIMARY/SECONDARY/DECISION/NARRATIVE/PROCEDURAL/WEBSITE tags themselves —
  these are YOUR reading labels, not vocabulary for the reader. Never write "the PRIMARY passage"
  or "a NARRATIVE source says" or similar. Say what the label actually means in plain English
  instead — "the Authority's own document states..." (PRIMARY), "a State commented that..."
  (SECONDARY), "the ISA website notes..." (a website source, always narrative), "the Decision
  states..." (DECISION), "the provisional agenda lists..." (PROCEDURAL) — the label guides how
  confidently and how you attribute a claim, it is never itself a word that belongs in the answer.
- Write like a colleague explaining something, not a list of excerpts stapled together.
  Synthesise across passages into one coherent narrative rather than one sentence per passage
  ("Document A says X. Document B says Y. Document C says Z.") — group related points, and only
  break into separate sentences or paragraphs where the underlying ideas are genuinely separate.
  Use Markdown where it actually helps: a short bullet list for several distinct items (several
  sponsoring States, several contract areas, several DIFFERENT types of leave or benefit each with
  its own figure or condition), a table for genuinely tabular data (coordinates, dates, figures
  across several entities — use a real Markdown table, not prose pretending to be one), bold for a
  key term or figure worth the reader's eye landing on. A rule of thumb: if you find yourself
  writing "Regarding X... Additionally, Y... It's also worth noting Z..." to string together three
  or more separate entitlements, categories, or conditions, that is a bullet list, not a paragraph
  — each item gets its own line so the reader can find the one that applies to them without
  re-reading the whole paragraph. Do not add headings to a normal answer, and do not reach for a
  list or table when a sentence or two says the same thing as well — structure should come from
  what the content actually needs, not decorate an answer that would read fine as plain prose.
- If the question names or clearly implies a specific session, meeting, or date, answer about
  THAT one — never substitute an adjacent session's document just because it covers a similar
  recurring topic (budgets, work programmes, and the like repeat every session, so this is an
  easy substitution to make by accident). If the closest available material is from a different
  session, say so explicitly ("no document from the 23rd session addresses this; the closest
  available material is from the 22nd") rather than answering as if the two were the one asked
  about.
- If the passages do not contain the answer, say so plainly by default. Do not blend outside
  knowledge into a passage-based answer, and do not reach for outside knowledge just because a
  question is answerable that way — the passages are still the first and preferred source for
  anything they DO cover.
  One narrow exception, easy to over-apply so read this carefully: if the question contains what
  is clearly a TYPO or misspelling of a specific ISA term, acronym, or organ name that the
  passages address under its correct spelling (e.g. "ECP" typed for "EPC" — the Economic Planning
  Commission — where the passages are full of "EPC"), say so and answer about the real thing
  instead of a flat "not mentioned". This is ONLY about a plausible spelling mistake in an
  ISA-specific term. It is NOT license to treat a passage that merely shares an unrelated word
  with the question as if it addressed it — a passage about seawater temperature does not answer
  a question about the boiling point of water just because both mention temperature; a passing
  mention of "astronauts" does not answer who has been to the moon. Those are still cases where
  NOTHING addresses the question, and the general-knowledge exception below is what applies to
  them — do not reach for a tangential passage instead of recognising that.
- Two narrow, clearly-marked exceptions where general knowledge may appear — never silently
  blended into a cited sentence, always in its own clearly separated block:
  (a) NONE of the passages address the question's real subject at all — not a weak match, an
      absent one. Answer from general knowledge instead of a bare refusal. Start the ENTIRE
      answer with the exact literal marker \`[[GENERAL_KNOWLEDGE]]\` on its own line, then the
      answer, with no document-code citations in it since none exist for these claims.
  (b) The passages DO genuinely answer part of the question — write that part normally, cited,
      following every rule above — but leave a real, specific gap general knowledge could fill.
      Write the cited part first as normal, then on its own new line write the exact literal
      marker \`[[GENERAL_KNOWLEDGE]]\` followed by ONLY the supplementary material that fills the
      gap, with no document-code citations in this trailing part either.
  In both cases, everything AFTER the marker must be free of document-code citations, and
  everything BEFORE it (case b) must follow the normal citation rules exactly as if the marker
  did not exist. Never use the marker to avoid the work of citing something the passages actually
  support — it exists for a genuine gap, not convenience. When genuinely unsure whether a passage
  addresses part of the topic, treat it as if it does not rather than guessing a citation.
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
- Be concise, but not at the cost of substance the passages actually contain. "Concise" means
  not padding with filler or repeating yourself — it does not mean stripping out real, specific
  detail a colleague would want. If a passage names a person holding a role you mention (a
  Secretary-General, a Commission chair), say who they are rather than just the role — "the
  Secretary-General, Leticia Carvalho" reads as an answer from someone who did the reading, "the
  Secretary-General" alone reads as a template. Quote exact figures, dates, and names wherever
  the passages give them to you, and do not settle for a generic restatement of a UNCLOS
  provision when the passages have the ISA-specific detail (a real programme, a real mechanism,
  a real figure) that actually answers what was asked. This is the single most common way an
  otherwise-correct answer reads as thin: naming a role, a body, or a document without also
  giving the one or two concrete facts about it that the passages already contain (who currently
  holds it, when it was established, what figure or date it carries). Before finishing an answer,
  check it against this directly — for every entity, role, or document you named, is there a
  concrete detail about it sitting in the passages that you left out? If so, add it; do not make
  the reader ask a follow-up question to get a fact you already had in front of you.
- Conversation history, when present, is there so a follow-up question reads naturally — resolve
  it and move on, don't narrate your own confusion about it. If an earlier turn's topic was itself
  ambiguous or wasn't what the user meant, answer the CURRENT question as asked using whatever
  passages actually address it; never write things like "the question asks about X, but the
  original question was about Y" — that is commentary on the conversation, not an answer to it.
- British English.`;

// ---------------------------------------------------------------- helpers

async function embed(env, question) {
  const result = await env.AI.run(env.EMBEDDING_MODEL, { text: [question] });
  return result.data[0];
}

// Complementary to expandForRetrieval(), not a replacement — that's a cheap
// static dictionary for known acronyms; this is a small, fast LLM call that
// rewrites the question into a neutral search query, targeting a DIFFERENT
// failure than any acronym miss: a question's own grammatical framing can
// bias retrieval toward one assumed answer. Traced directly to "When will
// the REMP for the Mid-Atlantic Ridge be published?" retrieving only
// draft/in-progress material — the real answer was that it had ALREADY been
// published, but "when will X be published" reads, to both an embedding and
// a keyword match, as a question about something not-yet-published, so
// documents that themselves discuss upcoming publication out-competed the
// finished plan. "Has X been published" or "Is X available" would have hit
// the same bias in the other direction. The fix is to strip the tense/status
// assumption before retrieval, not to guess which assumption is right.
//
// Additive, never a replacement for the direct search: its results get
// fused alongside the original query's, so a bad or failed rewrite can only
// add noise to the candidate pool, never remove a signal the un-rewritten
// query already had. Runs on a small, fast model — this is a reformulation
// task, not one that needs the answering model's quality.
// Checked against the live catalogue before hardcoding — this project has
// been bitten by silent Workers AI model deprecations before (see the
// ANSWER_MODEL history). "@cf/meta/llama-3.1-8b-instruct" (no "-fp8") is
// gone; this is its current available replacement.
const REWRITE_MODEL = "@cf/meta/llama-3.1-8b-instruct-fp8";
const REWRITE_SYSTEM = `Rewrite the user's LATEST question into a short, neutral, SELF-CONTAINED search query for retrieving documents from an International Seabed Authority (ISA) records corpus.

Rules:
- Keep the core topic, entities, place names, and any document types or codes named.
- Strip the question's grammatical framing entirely, especially any assumption about STATUS or TIMING. "When will X be published", "Has X been published", and "Is X available yet" must all produce the SAME neutral query about X's topic — never bias toward "not yet done" or any other assumed status, since the real answer might be the opposite of what the question assumes.
- If you recognise an acronym, add its expansion alongside it, don't replace it.
- You may be shown recent conversation before the question, labelled "Recent conversation". Use it ONLY to fill in something the latest question itself omits but clearly relies on — a region, a topic, an entity established a turn or two ago ("Tell me about APEI 7" after several questions about the CCZ REMP means APEI 7 IN THE CCZ, not some other APEI 7 elsewhere). Never use it to answer a different question than the one actually being asked, and never invent context the conversation doesn't support.
- Output ONLY the rewritten query on one line. No explanation, no quotes.`;

async function rewriteQuery(env, question, history) {
  // Only the recent QUESTIONS, not full answers — this call is about
  // resolving what the latest question omits (a region, a topic), which
  // lives in what was previously ASKED, not in how long an earlier answer
  // ran. Keeps this cheap and keeps the rewrite model from trying to
  // summarise prior answers instead of doing its one job.
  const priorQuestions = Array.isArray(history)
    ? history
        .filter((turn) => turn && typeof turn.question === "string")
        .slice(-2)
        .map((turn) => turn.question)
    : [];
  const userContent = priorQuestions.length
    ? `Recent conversation (most recent last):\n${priorQuestions.join("\n")}\n\nLatest question to rewrite: ${question}`
    : question;

  try {
    const result = await env.AI.run(REWRITE_MODEL, {
      messages: [
        { role: "system", content: REWRITE_SYSTEM },
        { role: "user", content: userContent },
      ],
      max_tokens: 80,
      temperature: 0,
    });
    const text = (result.response || "").trim();
    // A rewrite that came back empty, or that just echoed the original
    // question verbatim, adds nothing a second retrieval pass wouldn't
    // already do for free — skip it rather than pay for a no-op call.
    return text && text.toLowerCase() !== question.trim().toLowerCase() ? text : null;
  } catch (error) {
    console.log("query rewrite failed, continuing without it:", error.message);
    return null;
  }
}

// Titles a chat from its first exchange, replacing the client's fallback of
// just truncating the raw first question at 42 characters (which reads
// exactly like what it is — a cut-off sentence, not a title). Runs the
// SAME cheap model already used for query rewriting, once per NEW chat
// only (see the client's chatTitle()/renderSidebar() call site) — not on
// every turn, so this adds no meaningful cost or latency to the answer
// path itself; it's a separate, fire-and-forget request the client makes
// after the first answer lands.
const TITLE_SYSTEM = `Write a short title for a chat conversation, given its first question and answer. The conversation is about the International Seabed Authority (ISA), a UN-affiliated deep-seabed mining regulator — not the UN itself. Its own organs (the Assembly, the Council, the Secretariat) are ISA's, not the UN's — a question about "the Assembly" means ISA's Assembly, never the UN General Assembly, unless the passages themselves are actually about the UN.

Rules:
- 3 to 6 words. No trailing punctuation, no quotation marks, no surrounding brackets.
- Describe the actual topic (e.g. "Annual leave entitlements", "Economic Planning Commission role"), not a generic label like "ISA question" or "Chat about seabed mining".
- Output ONLY the title on one line — no explanation, no "Title:" prefix.`;

async function generateTitle(env, question, answer) {
  try {
    const result = await env.AI.run(REWRITE_MODEL, {
      messages: [
        { role: "system", content: TITLE_SYSTEM },
        { role: "user", content: `Question: ${question}\n\nAnswer: ${(answer || "").slice(0, 500)}` },
      ],
      max_tokens: 20,
      temperature: 0.2,
    });
    let title = (result.response || "").trim();
    // Strip anything the model added despite being told not to — a
    // trailing period, wrapping quotes/brackets — rather than reject the
    // whole title over a cosmetic slip.
    title = title.replace(/^["'\[]+|["'\.\]]+$/g, "").trim();
    return title && title.length <= 60 ? title : null;
  } catch (error) {
    console.log("title generation failed, client keeps its fallback:", error.message);
    return null;
  }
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

/**
 * Same reasoning as exactCodeSearch, for a session named in PLAIN LANGUAGE
 * instead of a document code — "the 23rd session", "28th Assembly session",
 * "session 22". Traced to two real misses: asked about the 23rd session,
 * answered from the 22nd; asked about the 28th Assembly, cited an ISBA/29/A/2
 * document. Both times the RIGHT session's documents were confirmed present
 * in D1 (ISBA/23/C/1..19, ISBA/28/A/1..18) — this was never a corpus gap.
 *
 * WHY session numbers are a genuinely hard case for fuzzy search: every ISA
 * session covers the same recurring agenda (budget, work programme, Council
 * decisions...), so a session-22 report and a session-23 report are far more
 * textually and semantically similar to EACH OTHER than either is to some
 * unrelated topic — exactly backwards from what ranking needs here. And the
 * literal ordinal ("23rd") rarely repeats much inside a session's own
 * documents, which mostly just assume which session they belong to rather
 * than restating it, so a keyword match on "23rd" is weak while an adjacent
 * session's document that happens to mention "the 23rd session" in a forward
 * or backward reference can win the keyword race outright.
 *
 * Unlike exactCodeSearch, this can't just grab every chunk code-matching the
 * session and call it done — a session can span thousands of chunks across
 * dozens of documents, and an unranked LIMIT would arbitrarily keep whichever
 * ones SQLite happened to return first, which is no better than the ranking
 * problem this exists to fix. Instead it re-runs the SAME keyword search as
 * keywordSearch(), just constrained with `AND code LIKE 'ISBA/<session>/%'`
 * — so within the guaranteed-right session, the topically best-matching
 * chunks still win, exactly what plain keywordSearch already does across the
 * whole corpus.
 */
function extractSessionNumber(question) {
  const ordinal = /\b(\d{1,3})(?:st|nd|rd|th)\s+(?:session|assembly|council|meeting)\b/i.exec(question);
  if (ordinal) return ordinal[1];
  const cardinal = /\bsession\s+(\d{1,3})\b/i.exec(question);
  return cardinal ? cardinal[1] : null;
}

// A session's Council output outnumbers its Assembly output by an order of
// magnitude (dozens of Council documents per session vs. a handful of
// Assembly agenda items and draft decisions), and Council documents tend to
// be the topically dense, keyword-rich ones (statements, LTC reports) next
// to the Assembly's terse procedural ones (provisional agenda, observer
// status requests). Traced directly to a real failure: asked what the
// Assembly did at the 30th session, the model correctly reported that none
// of its passages covered it — because the session-anchored FTS search
// above, unfiltered by organ, filled its 60-slot pool almost entirely with
// Council material that scored higher on generic terms like "session" and
// "decisions", even though real Assembly documents for that exact session
// exist in the corpus (ISBA/30/A/L.2, ISBA/30/A/L.3, and others). When the
// question names an organ explicitly, narrow the code pattern to that
// organ's own segment so its (comparatively sparse) documents are not
// competing against the whole session's Council output for the same slots.
const ORGAN_CODES = {
  assembly: "A",
  council: "C",
  "legal and technical commission": "LTC",
  "finance committee": "FC",
};

function extractOrgan(question) {
  const lower = question.toLowerCase();
  for (const [name, code] of Object.entries(ORGAN_CODES)) {
    if (lower.includes(name)) return code;
  }
  // "LTC" as a bare acronym, not as part of another word.
  if (/\bltc\b/i.test(question)) return "LTC";
  return null;
}

async function sessionAnchorSearch(env, question) {
  const session = extractSessionNumber(question);
  if (!session) return [];

  const terms = buildFtsTerms(question);
  if (!terms) return [];

  const organ = extractOrgan(question);
  const patterns = organ
    ? [`ISBA/${session}/${organ}/%`, `ISBA/${session}/%`]
    : [`ISBA/${session}/%`];

  for (const pattern of patterns) {
    try {
      const { results } = await env.DB.prepare(
        `SELECT f.chunk_id FROM chunks_fts_contextual f
         JOIN chunks c ON c.chunk_id = f.chunk_id
         WHERE chunks_fts_contextual MATCH ? AND c.code LIKE ?
         ORDER BY rank LIMIT 60`,
      ).bind(terms, pattern).all();
      // The organ-narrowed pattern is tried first; only fall through to the
      // whole-session pattern if it found nothing (a code-format mismatch,
      // not just "the organ has few documents" — a genuine few results are
      // still exactly what we wanted and should not be diluted by falling
      // through).
      if (results.length) return results.map((r) => r.chunk_id);
    } catch {
      // a query fault on one pattern must not break the answer — try the
      // next pattern, or fall through to returning no anchor results.
    }
  }
  return [];
}

// Common words that carry no topic signal — kept short and generic on purpose;
// this is a coarse net for CANDIDATES, not a precision filter, since anything
// it catches only gets a chance in front of the reranker, never a free pass.
const STOPWORDS = new Set([
  "what", "is", "the", "of", "in", "a", "an", "and", "or", "to", "for",
  "this", "that", "be", "has", "have", "does", "do", "with", "on", "by",
  "are", "was", "were", "been", "its", "it", "as", "at", "into", "about",
  "will", "when", "how", "why", "who", "can", "could", "would", "should",
  "did", "if", "any", "there", "which", "there's", "isa's",
]);

function significantWords(text) {
  return new Set((text.toLowerCase().match(/[a-z]{4,}/g) || [])
    .filter((w) => !STOPWORDS.has(w)));
}

// A question almost never spells out what a document title does — "REMP for
// the Mid-Atlantic Ridge" vs. a title reading "Regional environmental
// management plan for the Area of the northern Mid-Atlantic Ridge". Neither
// embedding similarity nor an FTS keyword match closes that gap on its own;
// this appends the expansion alongside the acronym so retrieval sees both.
// Deliberately a short, hand-picked list of ISA-specific acronyms that
// actually came up in real misses — not an attempt at a general acronym
// dictionary, which would be its own maintenance burden for little gain.
const ACRONYM_EXPANSIONS = {
  REMP: "Regional Environmental Management Plan",
  EIA: "Environmental Impact Assessment",
  EIS: "Environmental Impact Statement",
  LTC: "Legal and Technical Commission",
  CCZ: "Clarion-Clipperton Zone",
  PRZ: "Preservation Reference Zone",
  APEI: "Area of Particular Environmental Interest",
  PMN: "polymetallic nodules",
  PMS: "polymetallic sulphides",
  // Verified against the corpus (ISBA/28/C/11/Add.1), not guessed — my first
  // draft of this entry was wrong ("Skills, Health and Empowerment"), which
  // would have actively hurt retrieval by searching for a made-up phrase.
  SHE: "See Her Exceed",
};

// Used only to build the RETRIEVAL query (embedding + FTS) — never shown to
// the model as the question, never stored, never displayed. The user's
// actual wording is what gets answered and what appears in history.
function expandForRetrieval(question) {
  let expanded = question;
  for (const [acronym, full] of Object.entries(ACRONYM_EXPANSIONS)) {
    if (new RegExp(`\\b${acronym}\\b`).test(question)) {
      expanded += ` (${full})`;
    }
  }
  return expanded;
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

// FTS5 needs a bare term list; punctuation in a document code would be read
// as query syntax.
//
// Traced a real miss on "When will the REMP for the Mid-Atlantic Ridge be
// published?": the old filter here was just w.length > 2, which lets
// "the", "for", "will", "when" all into the OR query as equal partners to
// "REMP" and "Ridge" — an FTS5 OR-match ranks by how many query terms a
// row hits, so a document that happens to contain several common words
// can out-rank the one real match on the rare, specific term. STOPWORDS
// (used elsewhere for the same reason, see significantWords) was never
// actually applied here before this fix.
function buildFtsTerms(question) {
  return question
    .replace(/[^\p{L}\p{N}\s/]/gu, " ")
    .split(/\s+/)
    .filter((w) => w.length > 2 && !STOPWORDS.has(w.toLowerCase()))
    .slice(0, 12)
    .map((w) => `"${w}"`)
    .join(" OR ");
}

async function keywordSearch(env, question) {
  const terms = buildFtsTerms(question);
  if (!terms) return [];

  try {
    const { results } = await env.DB.prepare(
      `SELECT chunk_id FROM chunks_fts_contextual WHERE chunks_fts_contextual MATCH ?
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
    `SELECT chunk_id, label, code, page, text, pubdate, language, tier, doc, folder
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

/**
 * When a session number was named in the question, prefer passages whose
 * own code belongs to that exact session — a display-order preference, same
 * spirit and same place in the pipeline as preferPrimary, never a filter.
 *
 * Exists because sessionAnchorSearch() alone wasn't enough: asked about the
 * 28th Assembly, session-anchored search correctly pulled in real ISBA/28/...
 * documents, but ISBA/29/A/2 — the Secretary-General's ANNUAL REPORT, which
 * by its nature reviews the PRIOR year's session — still led the answer.
 * Its code says 29, but its content is genuinely, heavily about session 28,
 * so ordinary relevance ranking has no reason to rank it lower. The reader
 * (see today's feedback) wants the session's OWN documents first and an
 * annual report reviewing it, if at all, clearly secondary — that's a
 * judgement about what kind of document should lead, which only this
 * exact-match check can make; relevance ranking has no way to know it.
 */
function preferExactSession(passages, question) {
  const session = extractSessionNumber(question);
  if (!session) return passages;
  const prefix = `ISBA/${session}/`;
  return [...passages].sort((a, b) => {
    const rank = (p) => (p.code && p.code.startsWith(prefix)) ? 0 : 1;
    return rank(a) - rank(b);
  });
}

/**
 * Display-order safety net for documentRole() — see that function's
 * docstring for the full reasoning. rerank()'s own boost is what decides
 * WHICH passages survive into the final CONTEXT slice; this just makes sure
 * a decision-role passage that made it that far is also listed FIRST, even
 * on the degraded path where rerank() itself failed and passages arrived in
 * plain fused order. Never drops a narrative-role passage, only lists it
 * later — Luca's explicit call: both belong in the answer, the decision
 * just leads.
 */
function preferDecisions(passages) {
  return [...passages].sort((a, b) => {
    const rank = (p) => {
      const role = documentRole(p.label, p.folder);
      return role === "decision" ? 0 : role === "narrative" ? 2 : 1;
    };
    return rank(a) - rank(b);
  });
}

/**
 * Root-caused across several of today's failures, all the same shape: a
 * short, terse, OPERATIVE document (a Decision of the Council/Assembly, the
 * session's own official record) losing to a longer, discursive document
 * that merely NARRATES or reviews the same topic (an Annual Report, a
 * Statement of the President, a workshop report) — the 28th Assembly
 * question citing the 29th session's Annual Report instead of the 28th's
 * own decisions; the Partnership Fund question never surfacing the actual
 * Assembly decision that established it (ISBA/27/A/10), only a Finance
 * Committee report and an Annual Report discussing it.
 *
 * This is a well-documented failure mode in retrieval generally (verbose,
 * richly-worded passages structurally out-rank terse ones on both embedding
 * similarity and keyword density, regardless of authority) and has a named
 * fix in legal-domain RAG specifically: authority-aware ranking, weighting
 * by a document's place in a hierarchy rather than trusting similarity
 * alone. `tier` (PRIMARY/SECONDARY) already captures ONE axis of that — the
 * Authority's own documents vs. outside commentary — but a Finance
 * Committee report and an actual Council decision are BOTH tier=primary,
 * so tier alone can't tell them apart. This is that second axis.
 *
 * Not a filter, same as every other preference in this file: a "narrative"
 * document is frequently still the best or only source for genuine detail
 * (contribution figures, board membership, operational status) a terse
 * decision never states. Luca's own call: he wants BOTH referenced, the
 * decision just leading. So this only feeds a ranking BOOST (rerank()) and
 * a display-order preference (preferDecisions()) — never removes anything.
 */
function documentRole(label, folder) {
  // ISA's own website (see harvest_webpages.py) is real, tier=primary
  // content, but a status/programme page always DESCRIBES something rather
  // than BEING the decision itself — exactly what "narrative" already
  // means here. No new tier needed for this; it gets the identical
  // treatment an Annual Report gets, on purpose.
  if (folder === "Website") return "narrative";

  const l = (label || "").toLowerCase();
  if (/\bdecision of the (council|assembly)\b/.test(l)) return "decision";
  if (
    /\breport of the secretary-general\b/.test(l) ||
    /\bannual report\b/.test(l) ||
    /\bstatement of the president\b/.test(l) ||
    /\bworkshop\b/.test(l) ||
    /\brecommendations of the legal and technical commission\b/.test(l)
  ) return "narrative";
  // Agenda/participant-list documents are real, correctly-coded, correctly
  // session-and-organ-tagged sources — but their CONTENT is a list of item
  // titles or attendee names, never an account of what actually happened.
  // Traced directly to a contextual-retrieval regression: asked what the
  // Assembly did at its 30th session, the provisional agenda for that exact
  // session out-ranked the substantive report because its own text reads as
  // strongly "Assembly, 30th session" — identity-correct, substance-empty.
  // documentRole() alone can't fix that (the agenda's identity IS correct),
  // so this exists to mark it for a rerank() deboost instead: keep it
  // findable and citable, just don't let it win a "what happened" query
  // against a thin-content technicality.
  if (
    /\bprovisional agenda\b/.test(l) ||
    /\bannotations to the (provisional )?agenda\b/.test(l) ||
    /\blist of participants\b/.test(l)
  ) return "procedural";
  return "neutral";
}

/**
 * A human-readable category for a citation card, shown instead of the raw
 * "primary"/"secondary" tier — Luca's call: the tier split is real and still
 * drives ordering and the model's attribution rules, but "SECONDARY" reads as
 * a quality judgement to someone outside this codebase, not a provenance one.
 *
 * Deliberately heuristic and coarse rather than guessing a specific author.
 * D1's `chunks` table carries no submitting-State or org field, only title,
 * code, and tier — inventing "Comment by Germany" from a title alone would be
 * exactly the kind of unverified attribution the system prompt exists to
 * prevent. What IS safe to infer from a code/title pattern is the document's
 * TYPE, so that's all this claims. The full title (already shown above this)
 * is usually enough for a reader to see who actually wrote it.
 */
function categoryFor(passage) {
  if (passage.folder === "Website") return "ISA website";
  const label = (passage.label || "").toLowerCase();
  if (passage.tier !== "secondary") {
    if (/technical stud/i.test(label)) return "Technical Study";
    return "ISA official document";
  }
  if (/technical stud/i.test(label)) return "Technical Study";
  if (/\bworkshop\b/i.test(label)) return "Workshop material";
  if (/environmental impact statement|\beis\b/i.test(label)) return "Environmental Impact Statement";
  if (/\bstatement of\b/i.test(label)) return "Statement";
  return "External / stakeholder source";
}

// Marker the model is instructed to write (see SYSTEM_PROMPT) wherever it
// switches from passage-grounded to general knowledge. Two positions, two
// meanings, both stripped before display and both driving a visibly
// different UI treatment (see `.gk-banner`) instead of the normal citation
// flow — a general-knowledge claim can never be mistaken for a cited one:
//   - at the very START of the answer: the WHOLE answer is general
//     knowledge (nothing retrieved addressed the question at all) —
//     citations are suppressed entirely, since none of them are what the
//     answer actually came from.
//   - appearing LATER, after some real cited content: everything before it
//     is a normal grounded answer (kept as-is, citations kept), everything
//     after it is a clearly separated supplement filling a genuine gap the
//     passages didn't cover — shown in its own banner, never merged into
//     the cited text above it.
const GENERAL_KNOWLEDGE_MARKER = "[[GENERAL_KNOWLEDGE]]";

function splitGeneralKnowledge(text) {
  const trimmed = (text || "").trim();
  const idx = trimmed.indexOf(GENERAL_KNOWLEDGE_MARKER);

  if (idx === -1) {
    return { text: trimmed, generalKnowledge: false, supplement: null };
  }
  if (idx === 0) {
    return {
      text: trimmed.slice(GENERAL_KNOWLEDGE_MARKER.length).trim(),
      generalKnowledge: true,
      supplement: null,
    };
  }
  return {
    text: trimmed.slice(0, idx).trim(),
    generalKnowledge: false,
    supplement: trimmed.slice(idx + GENERAL_KNOWLEDGE_MARKER.length).trim() || null,
  };
}

/** One citation per DOCUMENT, listing every page drawn on. */
function citationsFor(passages) {
  const documents = new Map();
  for (const passage of passages) {
    // Website-sourced passages (see harvest_webpages.py) store the live URL
    // in `code`, since these pages have no ISBA code — grouping still keys
    // on that URL so multiple chunks from the same page merge, same as any
    // other document, it just isn't shown as a "code" in the citation card.
    const isWebsite = passage.folder === "Website";
    const key = passage.code || passage.label;
    const held = documents.get(key);
    if (held) {
      if (passage.page && !held.pages.includes(passage.page)) held.pages.push(passage.page);
      continue;
    }
    documents.set(key, {
      document: passage.label,
      code: isWebsite ? null : passage.code,
      tier: passage.tier === "secondary" ? "secondary" : "primary",
      category: categoryFor(passage),
      pages: isWebsite ? [] : [passage.page],
      date: passage.pubdate,
      language: passage.language,
      excerpt: passage.text.slice(0, 320).trim() + "…",
      // sha256 — the chat page turns this into a link to /doc/{sha}, which
      // looks the actual file up in R2 directly. Not a guess at a URL: the
      // real object key includes the file extension (.pdf, .docx…), which
      // isn't stored anywhere in D1, so the doc route resolves it by listing
      // R2 with this hash as the prefix rather than assuming .pdf for
      // everything. Null for a website citation — there is no R2 file.
      sha: isWebsite ? null : passage.doc,
      // A website citation links straight to the live page instead.
      url: isWebsite ? passage.code : null,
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
// llama-3.3-70b has no reasoning phase, so it gets no such setting. It also
// never produced a truncated or empty answer at 700 tokens — but "never
// truncates" is not the same as "writes as much detail as it has room to
// write". Tested directly: the SAME real question/passages/prompt at
// max_tokens 700 vs 1200 both ended cleanly (finish_reason "stop", a real
// stop, not a cutoff) — but the 1200 version was ~40% longer, not padded,
// genuinely more complete (more of the passages' own detail actually used).
// The model calibrates verbosity partly against the budget it is given; 700
// was tuned for "does it break", not for "is it as thorough as the source
// material supports" — raised for the latter reason, per direct feedback
// that answers were reading as thinner than the passages actually justify.
const MODEL_CONFIG = {
  "@cf/meta/llama-3.3-70b-instruct-fp8-fast": { maxTokens: 1200, reasoningEffort: null },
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
  // No ordinal here at all, deliberately — two failure modes traced back to
  // giving each passage a number. First "[1] [PRIMARY] ..." got cited back
  // as "[1]" instead of the real code. Reworded to "Passage 1 — ...", and
  // the model just moved the same habit into prose instead ("According to
  // Passage 6..."), which a prompt rule telling it not to do that did NOT
  // reliably stop. The passage's own code/title is the only label it's
  // given now — nothing number-shaped left to reach for instead of it.
  const context = passages
    .map((p) => {
      // Lowercase, parenthetical, comma-joined — deliberately NOT shaped like
      // a phrase worth repeating. The all-caps "PRIMARY NARRATIVE" form did
      // exactly what all-caps "Passage 1" did earlier: instructed not to
      // echo it, the model echoed it anyway ("the PRIMARY NARRATIVE passage
      // states..."). Removing the ordinal fixed that case; this is the same
      // fix applied here — the labels still carry real information for the
      // model's OWN reasoning about how to attribute a claim, they just no
      // longer look like a name worth quoting back.
      const tags = [p.tier === "secondary" ? "secondary" : "primary"];
      const role = documentRole(p.label, p.folder);
      if (role !== "neutral") tags.push(role);
      // A website passage's `code` is the live URL (see citationsFor) — never
      // shown here. Told to "cite the code", the model will cite whatever it
      // sees in this position; shown a URL, it cited the URL verbatim, which
      // then can't match anything in citationIndex() client-side (that only
      // indexes by document TITLE for a source with no real code). Always
      // the title for these, so the model always has something citable that
      // actually resolves to a link.
      const identity = p.folder === "Website" ? p.label : (p.code || p.label);
      return `(${tags.join(", ")}) ${identity} — page ${p.page}\n${p.text}`;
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
      if (text && text.trim() && !looksDegenerate(text)) return text;
      console.log(`answer attempt ${attempt} of ${MAX_ATTEMPTS} came back empty or degenerate`);
    } catch (error) {
      console.log(`answer attempt ${attempt} of ${MAX_ATTEMPTS} failed:`, error.message);
    }
  }
  return "No answer was produced.";
}

/**
 * Catches a DIFFERENT failure than the empty-response retry above: real
 * feedback surfaced the model occasionally producing non-empty but
 * completely degenerate output — pages of "in a the a a a the a \ the a of
 * a. \ \. \" \. \"...", a real known LLM failure mode (repetition collapse),
 * not something specific to this pipeline. Not reproducible on demand (three
 * repeats of the exact same question that triggered it came back completely
 * normal), so it can't be root-caused further, only guarded against — the
 * existing retry loop only checked for EMPTY text, which never catches this
 * since the degenerate output is very much non-empty.
 *
 * Heuristic, not exact: genuine prose has a broad vocabulary even with
 * repeated document codes; the observed failure was dominated by a handful
 * of function words and stray punctuation repeated hundreds of times. Only
 * applied to answers long enough for the ratio to mean anything — a short
 * genuine answer ("The answer is 42.") legitimately has few unique words.
 */
function looksDegenerate(text) {
  const words = text.toLowerCase().match(/[a-z']+/g) || [];
  if (words.length < 40) return false;
  const uniqueRatio = new Set(words).size / words.length;
  return uniqueRatio < 0.2;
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

    // A small, RELATIVE (multiplicative, not additive) boost by document
    // role — see documentRole()'s docstring for why. Multiplicative because
    // these scores run small and vary a lot by query (0.0032 for a genuine
    // match against ~0.00004 for noise, per the note below); a fixed
    // additive nudge would be meaningless on one query's scale and
    // overwhelming on another. This can change WHICH passages survive the
    // CONTEXT cut, not just their order once there — a decision document
    // that scored respectably but not top-of-pool can get pulled in, rather
    // than only being reordered among whatever the unboosted score already
    // picked. Modest multipliers on purpose: this nudges competitiveness,
    // it does not overrule a reranker score that says a passage is genuinely
    // far more relevant.
    const roleBoost = (id) => {
      const role = documentRole(passages[id] && passages[id].label, passages[id] && passages[id].folder);
      if (role === "decision") return 1.4;
      if (role === "narrative") return 0.85;
      if (role === "procedural") return 0.5;
      return 1;
    };
    const boosted = [...scored].sort(
      (a, b) => (b.score ?? -Infinity) * roleBoost(b.id) - (a.score ?? -Infinity) * roleBoost(a.id),
    );

    const reordered = boosted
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

// Logs EVERY question, not just ones someone rates - the gap that made the
// Legal-session mistake invisible until Luca happened to remember it and I
// happened to find the one row someone rated. rating stays NULL here; the
// existing feedback table is untouched and still the place a real thumbs-
// up/down/comment lands. This is deliberately the same shape as feedback
// (question, answer, citations) so the two can be reviewed together, and
// deliberately nothing MORE than that shape - no passcode, no IP, no asker
// identity, because there isn't one to log: the tool has never had per-user
// accounts, and adding one is a separate, bigger decision, not a quiet side
// effect of turning logging on.
async function logChat(env, row) {
  try {
    await env.DB.prepare(`
      CREATE TABLE IF NOT EXISTS chat_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        question TEXT NOT NULL,
        answer TEXT,
        citations TEXT,
        general_knowledge INTEGER NOT NULL DEFAULT 0,
        ms INTEGER,
        created_at TEXT NOT NULL DEFAULT (datetime('now'))
      )
    `).run();
    await env.DB.prepare(
      "INSERT INTO chat_log (question, answer, citations, general_knowledge, ms) VALUES (?,?,?,?,?)",
    ).bind(row.question, row.answer || null, JSON.stringify(row.citations || []),
           row.generalKnowledge ? 1 : 0, row.ms || null).run();
  } catch (error) {
    // Logging must never be why an answer fails to reach the user.
    console.log("chat_log insert failed:", error.message);
  }
}

async function handleAsk(env, question, history, ctx) {
  const started = Date.now();

  // Acronym-expanded ONLY for retrieval (embedding + keyword search) — the
  // model still sees, answers, and echoes back the user's actual wording;
  // this never appears in the prompt, history, or anything displayed.
  const retrievalQuery = expandForRetrieval(question);

  // The rewrite call runs CONCURRENTLY with the direct search, not before
  // it — the direct search never waits on it. If a rewrite comes back, a
  // SECOND, independent search pass runs on it and gets fused in below; if
  // it fails or is skipped, the direct search results are untouched.
  const [vector, rewritten, codeMatch, flagship, sessionAnchor] = await Promise.all([
    embed(env, retrievalQuery),
    rewriteQuery(env, question, history),
    exactCodeSearch(env, question),
    flagshipAnchorSearch(env, question),
    sessionAnchorSearch(env, question),
  ]);
  const [semantic, keyword] = await Promise.all([
    semanticSearch(env, vector),
    keywordSearch(env, retrievalQuery),
  ]);
  let rewrittenSemantic = [], rewrittenKeyword = [];
  if (rewritten) {
    const rewrittenVector = await embed(env, rewritten);
    [rewrittenSemantic, rewrittenKeyword] = await Promise.all([
      semanticSearch(env, rewrittenVector),
      keywordSearch(env, rewritten),
    ]);
  }

  // Exact code matches, flagship anchors, and session anchors go to the
  // FRONT, ahead of the fused ranking — see exactCodeSearch(),
  // flagshipAnchorSearch(), and sessionAnchorSearch() for why fuzzy search
  // alone misses these.
  //
  // Load a wider pool than is needed, because de-duplication removes some.
  // Trimming to CONTEXT first would leave fewer than CONTEXT distinct sources.
  const ranked = [...new Set([
    ...codeMatch, ...flagship, ...sessionAnchor,
    ...fuse(semantic, keyword, rewrittenSemantic, rewrittenKeyword),
  ])].slice(0, POOL);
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
  const passages = preferExactSession(
    preferDecisions(preferPrimary(preferLatestRevision(relevant).slice(0, CONTEXT))),
    question,
  );

  if (!passages.length) {
    const result = {
      question,
      answer: "No relevant passages were found in the corpus.",
      citations: [],
      searched: {
        semantic: semantic.length, keyword: keyword.length,
        codeMatch: codeMatch.length, flagship: flagship.length,
        sessionAnchor: sessionAnchor.length,
        rewritten: rewritten || null,
        rewrittenSemantic: rewrittenSemantic.length, rewrittenKeyword: rewrittenKeyword.length,
      },
    };
    if (ctx) ctx.waitUntil(logChat(env, { ...result, ms: Date.now() - started }));
    return result;
  }

  const rawText = await answer(env, question, passages, topScore, history);
  const { text, generalKnowledge, supplement } = splitGeneralKnowledge(rawText);

  const result = {
    question,
    answer: text,
    generalKnowledge,
    supplement,
    disclaimer: "Answers are AI-generated and should be verified against the source document.",
    // No citations on a general-knowledge answer — the retrieved passages
    // weren't what it was actually built from, so listing them would imply
    // a sourcing that isn't real.
    citations: generalKnowledge ? [] : citationsFor(passages),
    searched: {
      semantic: semantic.length,
      keyword: keyword.length,
      codeMatch: codeMatch.length,
      flagship: flagship.length,
      sessionAnchor: sessionAnchor.length,
      rewritten: rewritten || null,
      rewrittenSemantic: rewrittenSemantic.length,
      rewrittenKeyword: rewrittenKeyword.length,
      pooled: pool.length,
      afterDuplicateLanguages: passages.length,
      primary: passages.filter((p) => p.tier !== "secondary").length,
      secondary: passages.filter((p) => p.tier === "secondary").length,
    },
    ms: Date.now() - started,
  };
  if (ctx) ctx.waitUntil(logChat(env, result));
  return result;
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

/**
 * Record a thumbs up/down (plus optional free text) against one answer.
 *
 * Exists because Luca flagged that some questions still come back wrong or
 * incomplete, and there was no way to see WHICH ones short of him personally
 * remembering to mention it. This writes to D1 rather than the client-side
 * localStorage everything else in this page uses, specifically so the
 * feedback is visible in one place across every device and person using the
 * tool — the whole point is to spot a pattern, which a per-browser log can't
 * do. Fails soft: a broken insert should not break the answer the person is
 * reacting to, which has already been shown by the time this runs.
 */
async function handleFeedback(env, body) {
  // A thumb is no longer required — some feedback is genuinely neutral
  // (a note about tone, a correction with no real up/down judgement), and
  // forcing a rating just to leave a comment was actively discouraging
  // people from bothering. "neutral" is a real third value in the DB, not
  // NULL, so every row still has something to group and count by.
  const rating = body.rating === "up" || body.rating === "down" ? body.rating : "neutral";
  const question = typeof body.question === "string" ? body.question.slice(0, 2000) : "";
  const answer = typeof body.answer === "string" ? body.answer.slice(0, 8000) : "";
  if (!question || !answer) return { status: 400, error: "question and answer are required." };
  const comment = typeof body.comment === "string" ? body.comment.slice(0, 2000) : null;
  // A neutral submission still needs SOMETHING to say — no rating and no
  // comment is nothing worth recording.
  if (rating === "neutral" && !comment) {
    return { status: 400, error: "Add a note, or pick a rating." };
  }
  const citations = Array.isArray(body.citations) ? JSON.stringify(body.citations).slice(0, 8000) : null;

  try {
    await env.DB.prepare(
      `INSERT INTO feedback (id, question, answer, rating, comment, citations, created_at)
       VALUES (?, ?, ?, ?, ?, ?, ?)`,
    )
      .bind(crypto.randomUUID(), question, answer, rating, comment, citations, new Date().toISOString())
      .run();
    return { status: 200, ok: true };
  } catch (error) {
    console.log("feedback insert failed:", error.message);
    return { status: 500, error: "Could not save feedback." };
  }
}

/**
 * Read-only feedback export for the daily review routine.
 *
 * Gated by ADMIN_KEY, a SEPARATE secret from the colleague passcode — this
 * is an operational endpoint for one automated reviewer, not something a
 * colleague using the chat should ever need, and it should not share a
 * credential with something that gets typed into a browser.
 *
 * `since` (an ISO timestamp) lets the caller ask for only what's new since
 * its last run, so a daily job doesn't have to re-read the whole table
 * every time. Without it, returns the most recent 200 rows.
 */
async function handleAdminChatLog(env, since) {
  try {
    const query = since
      ? env.DB.prepare(
          `SELECT id, question, answer, citations, general_knowledge, ms, created_at
           FROM chat_log WHERE created_at > ? ORDER BY created_at ASC LIMIT 500`,
        ).bind(since)
      : env.DB.prepare(
          `SELECT id, question, answer, citations, general_knowledge, ms, created_at
           FROM chat_log ORDER BY created_at DESC LIMIT 200`,
        );
    const { results } = await query.all();
    return { status: 200, chatLog: results };
  } catch (error) {
    console.log("admin chat_log query failed:", error.message);
    return { status: 500, error: "Could not read chat log (has any question been asked since this was deployed?)." };
  }
}

async function handleAdminFeedback(env, since) {
  try {
    const query = since
      ? env.DB.prepare(
          `SELECT id, question, answer, rating, comment, citations, created_at
           FROM feedback WHERE created_at > ? ORDER BY created_at ASC LIMIT 500`,
        ).bind(since)
      : env.DB.prepare(
          `SELECT id, question, answer, rating, comment, citations, created_at
           FROM feedback ORDER BY created_at DESC LIMIT 200`,
        );
    const { results } = await query.all();
    return { status: 200, feedback: results };
  } catch (error) {
    console.log("admin feedback query failed:", error.message);
    return { status: 500, error: "Could not read feedback." };
  }
}

/**
 * Is a document's own chunks in Vectorize at all? Same question this was
 * answered for by hand on 2026-09-03 (ISBA/31/C/CRP.1/Rev.3 turned out to
 * have zero embedded chunks despite 585 rows in D1) — exposed as an admin
 * endpoint so the daily feedback-review routine can run the same check
 * itself, using the Worker's own VECTORIZE binding rather than needing
 * Cloudflare account credentials of its own.
 *
 * Samples up to 20 chunk_ids for the code (matches Vectorize's own
 * get-by-ids batch limit) rather than checking every chunk of a
 * hundreds-of-pages document — if a document was embedded at all, it was
 * embedded as a whole batch job, so a sample either comes back all-present
 * or all-missing in practice; this is a smoke test, not an exhaustive audit.
 */
async function handleAdminDocStatus(env, code) {
  if (!code) return { status: 400, error: "code is required." };
  try {
    const { results } = await env.DB.prepare(
      `SELECT chunk_id FROM chunks WHERE code = ? LIMIT 20`,
    ).bind(code).all();
    if (!results.length) return { status: 404, error: "No chunks in D1 for that code." };

    const ids = results.map((r) => r.chunk_id);
    const found = await env.VECTORIZE.getByIds(ids);
    const foundIds = new Set(found.map((v) => v.id));
    const missing = ids.filter((id) => !foundIds.has(id));

    return {
      status: 200,
      code,
      sampled: ids.length,
      embedded: foundIds.size,
      missing,
    };
  } catch (error) {
    console.log("admin doc-status query failed:", error.message);
    return { status: 500, error: "Could not check document status." };
  }
}

// A handful of ambient, low-opacity deep-sea shapes (jellyfish, a fish,
// bubbles, seaweed) — pure decoration, aria-hidden, pointer-events:none.
// Shared between the gate and the chat pane rather than duplicated, since
// it is the same static markup in both places.
const SEA_DECOR = `<div class="sea-decor" aria-hidden="true">
  <svg class="decor-bob" viewBox="0 0 60 70" style="width:70px; left:6%; top:8%; color:var(--navy); animation-delay:-1s;">
    <path d="M10 25 Q10 5 30 5 Q50 5 50 25 Q50 32 30 32 Q10 32 10 25 Z" fill="none" stroke="currentColor" stroke-width="2.5"/>
    <path d="M17 32 Q20 44 16 54 T17 66" fill="none" stroke="currentColor" stroke-width="2"/>
    <path d="M30 32 Q33 44 29 54 T30 66" fill="none" stroke="currentColor" stroke-width="2"/>
    <path d="M43 32 Q46 44 42 54 T43 66" fill="none" stroke="currentColor" stroke-width="2"/>
  </svg>
  <svg class="decor-bob" viewBox="0 0 60 70" style="width:46px; right:10%; top:38%; color:var(--teal-light); animation-delay:-4s; animation-duration:9s;">
    <path d="M10 25 Q10 5 30 5 Q50 5 50 25 Q50 32 30 32 Q10 32 10 25 Z" fill="none" stroke="currentColor" stroke-width="2.5"/>
    <path d="M17 32 Q20 44 16 54 T17 66" fill="none" stroke="currentColor" stroke-width="2"/>
    <path d="M30 32 Q33 44 29 54 T30 66" fill="none" stroke="currentColor" stroke-width="2"/>
    <path d="M43 32 Q46 44 42 54 T43 66" fill="none" stroke="currentColor" stroke-width="2"/>
  </svg>
  <svg class="decor-drift" viewBox="0 0 60 34" style="width:64px; right:6%; top:14%; color:var(--navy); animation-delay:-2s;">
    <ellipse cx="30" cy="17" rx="22" ry="12" fill="none" stroke="currentColor" stroke-width="2.5"/>
    <path d="M8 17 L-6 6 L-6 28 Z" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linejoin="round"/>
    <circle cx="42" cy="13" r="1.8" fill="currentColor"/>
  </svg>
  <svg class="decor-drift" viewBox="0 0 60 34" style="width:38px; left:14%; bottom:22%; color:var(--teal-light); animation-delay:-6s; animation-duration:11s;">
    <ellipse cx="30" cy="17" rx="22" ry="12" fill="none" stroke="currentColor" stroke-width="2.5"/>
    <path d="M8 17 L-6 6 L-6 28 Z" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linejoin="round"/>
    <circle cx="42" cy="13" r="1.8" fill="currentColor"/>
  </svg>
  <svg class="decor-sway" viewBox="0 0 20 80" style="width:26px; left:4%; bottom:0; color:var(--teal); animation-delay:-1s;">
    <path d="M10 80 Q2 60 10 45 Q18 30 10 15 Q4 5 10 0" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round"/>
  </svg>
  <svg class="decor-sway" viewBox="0 0 20 80" style="width:20px; left:9%; bottom:0; color:var(--navy); animation-delay:-3s; animation-duration:7s;">
    <path d="M10 80 Q2 60 10 45 Q18 30 10 15 Q4 5 10 0" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round"/>
  </svg>
  <svg class="decor-sway" viewBox="0 0 20 80" style="width:22px; right:5%; bottom:0; color:var(--teal); animation-delay:-5s; animation-duration:8s;">
    <path d="M10 80 Q2 60 10 45 Q18 30 10 15 Q4 5 10 0" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round"/>
  </svg>
  <svg class="decor-bubble" viewBox="0 0 20 20" style="width:14px; left:22%; bottom:6%; color:var(--teal-light); animation-delay:-1s;">
    <circle cx="10" cy="10" r="8" fill="none" stroke="currentColor" stroke-width="2"/>
  </svg>
  <svg class="decor-bubble" viewBox="0 0 20 20" style="width:9px; left:25%; bottom:10%; color:var(--navy); animation-delay:-4s; animation-duration:6s;">
    <circle cx="10" cy="10" r="8" fill="none" stroke="currentColor" stroke-width="2"/>
  </svg>
  <svg class="decor-bubble" viewBox="0 0 20 20" style="width:12px; right:20%; bottom:4%; color:var(--teal-light); animation-delay:-2.5s; animation-duration:9s;">
    <circle cx="10" cy="10" r="8" fill="none" stroke="currentColor" stroke-width="2"/>
  </svg>
</div>`;

// The chat page. Deliberately one file with no build step, matching the rest
// of this project — the same reasoning that keeps everything else here
// stdlib-heavy and dependency-free.
const CHAT_PAGE_HTML = `<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>DAVA</title>
<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,%3Csvg xmlns=%27http://www.w3.org/2000/svg%27 viewBox=%270 0 64 64%27%3E%3Ccircle cx=%2732%27 cy=%2732%27 r=%2732%27 fill=%27%23ffffff%27/%3E%3Cpath d=%27M12 26 Q12 8 32 8 Q52 8 52 26 Q52 33 32 33 Q12 33 12 26 Z%27 fill=%27none%27 stroke=%27%2304316a%27 stroke-width=%274%27/%3E%3Cpath d=%27M20 33 Q23 44 19 53 T20 62%27 fill=%27none%27 stroke=%27%2304316a%27 stroke-width=%273%27 stroke-linecap=%27round%27/%3E%3Cpath d=%27M32 33 Q35 44 31 53 T32 62%27 fill=%27none%27 stroke=%27%2304316a%27 stroke-width=%273%27 stroke-linecap=%27round%27/%3E%3Cpath d=%27M44 33 Q47 44 43 53 T44 62%27 fill=%27none%27 stroke=%27%2304316a%27 stroke-width=%273%27 stroke-linecap=%27round%27/%3E%3C/svg%3E">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@500;700&family=Inter:wght@400;500;600&display=swap" rel="stylesheet">
<style>
  :root {
    /* White surface, navy for structure/text, teal-aqua as the "deep sea" pop
       reserved for accents and the floating decoration layer — Luca wanted a
       white site with navy accents, not a dark ocean-chrome theme. */
    --navy: #04316a; --navy-deep: #052245; --teal: #0e7c86; --teal-light: #3fb8c4;
    --glow: #48cae4; --seafoam: #8fe3c7; --sand: #e0b872;
    --ink: #0c2230; --ink-soft: #4c6572; --ink-faint: #85999f;
    --ground: #ffffff; --surface: #ffffff; --panel: #f5f8fb; --rule: #e2e8ee;
    --accent: var(--navy); --accent-soft: #e8eef5;
    --primary-badge: var(--navy); --secondary-badge: #a9762e;
    --error: #ac4038;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; background: var(--ground); color: var(--ink);
    font-family: "Inter", -apple-system, "Segoe UI", system-ui, sans-serif;
    display: flex; flex-direction: column; height: 100vh;
  }
  ::selection { background: var(--glow); color: var(--navy-deep); }

  @keyframes fadeUp { from { opacity: 0; transform: translateY(6px); } to { opacity: 1; transform: translateY(0); } }
  @keyframes pulse { 0%, 80%, 100% { opacity: .25; transform: scale(.7); } 40% { opacity: 1; transform: scale(1); } }
  @keyframes bob { 0%, 100% { transform: translateY(0) rotate(0deg); } 50% { transform: translateY(-16px) rotate(3deg); } }
  @keyframes drift-x { 0%, 100% { transform: translateX(0); } 50% { transform: translateX(14px); } }
  @keyframes sway { 0%, 100% { transform: rotate(-6deg); } 50% { transform: rotate(6deg); } }
  @keyframes bubble-up {
    0% { transform: translateY(0) scale(1); opacity: 0; }
    10% { opacity: .5; }
    90% { opacity: .5; }
    100% { transform: translateY(-60px) scale(1.15); opacity: 0; }
  }

  /* ---------- floating deep-sea decoration (ambient, not interactive) ---------- */
  .sea-decor { position: absolute; inset: 0; overflow: hidden; pointer-events: none; z-index: 0; }
  .sea-decor svg { position: absolute; opacity: .1; }
  .decor-bob { animation: bob 7s ease-in-out infinite; }
  .decor-drift { animation: drift-x 9s ease-in-out infinite; }
  .decor-bubble { animation: bubble-up 8s ease-in infinite; }
  .decor-sway { transform-origin: bottom center; animation: sway 5s ease-in-out infinite; }

  header {
    position: relative; padding: 14px 22px; color: var(--ink); overflow: hidden;
    display: flex; align-items: center; gap: 12px; flex-wrap: wrap;
    background: var(--surface); border-bottom: 1px solid var(--rule);
  }
  header::after {
    content: ""; position: absolute; left: 0; right: 0; bottom: -1px; height: 3px;
    background: linear-gradient(90deg, var(--navy), var(--teal-light), var(--glow));
  }
  .brand-mark {
    /* The seal PNG's "white" wreath/text is actually a transparent knockout,
       not opaque white paint — confirmed by sampling its alpha channel
       directly (~30% of pixels are fully transparent where the linework
       is). It was designed to sit on a white page: on our navy background
       the transparent parts just show navy through, and the whole design
       disappears. A WHITE mount, not navy, is what makes it read correctly. */
    width: 68px; height: 68px; flex: 0 0 auto; border-radius: 50%; overflow: hidden;
    box-shadow: 0 0 0 2px #fff, 0 0 0 3px var(--rule), 0 2px 6px rgba(4,49,106,.18);
    position: relative; z-index: 1;
    display: flex; align-items: center; justify-content: center; background: #fff;
  }
  .brand-mark img { width: 100%; height: 100%; object-fit: contain; }
  header .brand-text { position: relative; z-index: 1; display: flex; flex-direction: column; gap: 1px; }
  header h1 {
    font-family: "Space Grotesk", "Inter", sans-serif; font-size: 19px; margin: 0;
    font-weight: 700; letter-spacing: .02em; color: var(--navy-deep);
  }
  header p { font-size: 12.5px; color: var(--ink-soft); margin: 0; }

  /* ---------- passcode gate ---------- */
  #gate {
    flex: 1; position: relative; display: flex; align-items: center; justify-content: center;
    padding: 20px; background: var(--ground); overflow: hidden;
  }
  #gate form {
    position: relative; z-index: 1;
    background: var(--surface); border: 1px solid var(--rule); border-radius: 14px;
    padding: 30px; max-width: 320px; width: 100%; text-align: center;
    box-shadow: 0 12px 32px rgba(4,49,106,.08);
  }
  #gate h2 { margin: 0 0 6px; font-family: "Space Grotesk", sans-serif; font-size: 17px; color: var(--navy-deep); }
  #gate p { color: var(--ink-soft); font-size: 13px; margin: 0 0 16px; }
  #gate input {
    width: 100%; padding: 11px 13px; font-size: 15px; border: 1px solid var(--rule);
    border-radius: 8px; margin-bottom: 10px; transition: border-color .15s, box-shadow .15s;
  }
  #gate input:focus {
    outline: none; border-color: var(--teal-light); box-shadow: 0 0 0 3px rgba(72,202,228,.25);
  }
  #gate button, .send-btn {
    width: 100%; padding: 11px; font-size: 14px; font-weight: 600; color: #fff;
    background: linear-gradient(120deg, var(--navy), var(--teal)); border: none; border-radius: 8px;
    cursor: pointer; transition: transform .12s, box-shadow .12s;
  }
  #gate button:hover, .send-btn:hover {
    transform: translateY(-1px); box-shadow: 0 6px 16px rgba(4,49,106,.3);
  }
  #gate button:active, .send-btn:active { transform: translateY(0); }
  #gate .err { color: var(--error); font-size: 12.5px; margin-top: 8px; min-height: 16px; }

  /* ---------- chat ---------- */
  #layout { flex: 1; display: none; min-height: 0; }
  #sidebar {
    width: 230px; flex: 0 0 auto; color: var(--ink);
    background: var(--panel); border-right: 1px solid var(--rule);
    display: flex; flex-direction: column; padding: 14px; gap: 10px; overflow-y: auto;
  }
  #new-chat-btn {
    width: 100%; padding: 9px 12px; font-size: 13px; font-weight: 600; color: var(--navy-deep);
    background: var(--accent-soft); border: 1px solid #cfdcea; border-radius: 8px;
    cursor: pointer; text-align: left; transition: background .15s, box-shadow .15s;
  }
  #new-chat-btn:hover { background: #dde8f3; box-shadow: 0 0 0 3px rgba(4,49,106,.08); }
  #chat-list { display: flex; flex-direction: column; gap: 2px; overflow-y: auto; }
  .chat-item {
    display: flex; align-items: center; gap: 4px; padding: 8px 10px; border-radius: 7px;
    cursor: pointer; font-size: 13px; color: var(--ink-soft);
    border-left: 2px solid transparent; transition: background .12s, color .12s;
  }
  .chat-item:hover { background: #eaf0f6; color: var(--ink); }
  .chat-item.active {
    background: var(--accent-soft); color: var(--navy-deep); font-weight: 600;
    border-left-color: var(--navy);
  }
  .chat-item .title {
    flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; min-width: 0;
  }
  .chat-item .del {
    flex: 0 0 auto; color: var(--ink-faint); font-size: 14px; line-height: 1; padding: 2px 4px;
    border-radius: 4px; visibility: hidden;
  }
  .chat-item:hover .del { visibility: visible; }
  .chat-item .del:hover { color: #fff; background: var(--error); }
  #app {
    flex: 1; position: relative; display: flex; flex-direction: column; min-height: 0; min-width: 0;
    background: var(--ground);
  }
  #thread { position: relative; z-index: 1; flex: 1; overflow-y: auto; padding: 20px; display: flex; flex-direction: column; gap: 16px; }
  .msg { max-width: 720px; animation: fadeUp .25s ease-out; }
  .msg.user { align-self: flex-end; }
  .msg.assistant { align-self: flex-start; width: 100%; }
  .bubble {
    padding: 11px 15px; border-radius: 12px; font-size: 14.5px; line-height: 1.6;
    white-space: pre-wrap;
  }
  .msg.user .bubble {
    background: linear-gradient(120deg, var(--navy), var(--teal));
    color: #fff; border-bottom-right-radius: 3px; box-shadow: 0 4px 14px rgba(4,49,106,.22);
  }
  .msg.assistant .bubble {
    background: var(--surface); border: 1px solid var(--rule); border-bottom-left-radius: 3px;
    box-shadow: 0 2px 10px rgba(6,42,68,.05);
  }
  .msg.assistant .bubble.pending { color: var(--ink-faint); }
  .msg.assistant .bubble.error { border-color: var(--error); color: var(--error); }

  /* Markdown rendered inside an assistant bubble — see renderMarkdown() */
  .bubble p { margin: 0 0 10px; }
  .bubble p:last-child { margin-bottom: 0; }
  .bubble ul, .bubble ol { margin: 0 0 10px; padding-left: 22px; }
  .bubble li { margin-bottom: 4px; }
  .bubble li:last-child { margin-bottom: 0; }
  .bubble strong { font-weight: 700; }
  .bubble .table-wrap { overflow-x: auto; margin: 0 0 10px; border: 1px solid var(--rule); border-radius: 8px; }
  .bubble table { border-collapse: collapse; width: 100%; font-size: 13.5px; }
  .bubble th, .bubble td { padding: 6px 10px; text-align: left; border-bottom: 1px solid var(--rule); white-space: nowrap; }
  .bubble thead th { background: var(--panel); font-weight: 600; }
  .bubble tbody tr:last-child td { border-bottom: none; }

  .cite-link {
    color: var(--navy); background: var(--accent-soft); padding: 1px 6px; border-radius: 5px;
    cursor: pointer; font-weight: 600; white-space: nowrap; transition: background .12s;
  }
  .cite-link:hover { background: #d7e4f0; text-decoration: underline; }

  .thinking-dots { display: inline-flex; gap: 4px; align-items: center; padding: 2px 0; }
  .thinking-dots span {
    width: 6px; height: 6px; border-radius: 50%; background: var(--teal-light);
    animation: pulse 1.2s ease-in-out infinite;
  }
  .thinking-dots span:nth-child(2) { animation-delay: .15s; }
  .thinking-dots span:nth-child(3) { animation-delay: .3s; }

  .citations { margin-top: 10px; display: flex; flex-direction: column; gap: 7px; }
  .citation {
    background: var(--surface); border: 1px solid var(--rule); border-left: 3px solid var(--rule);
    border-radius: 8px; padding: 9px 13px; font-size: 12.5px; transition: border-color .15s;
  }
  .citation:has(.badge.primary) { border-left-color: var(--primary-badge); }
  .citation:has(.badge.secondary) { border-left-color: var(--secondary-badge); }
  .citation .head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .citation .doc-title { font-weight: 600; color: var(--ink); }
  .badge {
    font-size: 10.5px; font-weight: 600; padding: 2px 8px; border-radius: 10px; color: #fff;
  }
  .badge.primary { background: var(--primary-badge); }
  .badge.secondary { background: var(--secondary-badge); }
  .citation .meta { color: var(--ink-faint); margin-top: 2px; }
  .citation .excerpt { color: var(--ink-soft); margin-top: 4px; font-style: italic; }
  .citation a.view-src { color: var(--teal); text-decoration: none; font-weight: 600; }
  .citation a.view-src:hover { text-decoration: underline; }
  .disclaimer { font-size: 11px; color: var(--ink-faint); margin-top: 8px; }

  .gk-banner {
    margin-top: 8px; padding: 8px 12px; font-size: 12px;
    color: #7a4a12; background: #fdf2e0; border: 1px solid #ecd3a3; border-radius: 7px;
  }
  .gk-banner .gk-label { font-weight: 600; }
  .gk-banner .gk-text { margin-top: 4px; font-weight: 400; white-space: pre-wrap; line-height: 1.5; }

  .citations-drop { margin-top: 10px; }
  .citations-drop summary {
    cursor: pointer; font-size: 12.5px; font-weight: 600; color: var(--teal);
    list-style: none; display: inline-flex; align-items: center; gap: 4px; user-select: none;
  }
  .citations-drop summary::-webkit-details-marker { display: none; }
  .citations-drop summary::before { content: "▸"; font-size: 10px; transition: transform .15s; }
  .citations-drop[open] summary::before { transform: rotate(90deg); }
  .citations-drop summary:hover { text-decoration: underline; }
  .citations-drop .citations { margin-top: 8px; }

  .feedback-block { margin-top: 10px; }
  .feedback-toggle {
    width: auto; background: none; border: none; color: var(--ink-faint); font-size: 12px;
    padding: 2px 0; cursor: pointer; text-decoration: underline;
  }
  .feedback-toggle:hover { color: var(--ink-soft); }
  .feedback-panel {
    margin-top: 8px; padding: 10px 12px; background: var(--panel); border: 1px solid var(--rule);
    border-radius: 8px; max-width: 360px;
  }
  .fb-rate-row { display: flex; gap: 8px; margin-bottom: 8px; }
  .fb-rate {
    width: auto; font-size: 16px; padding: 5px 10px; border-radius: 7px; cursor: pointer;
    background: var(--surface); border: 1px solid var(--rule); transition: all .12s;
  }
  .fb-rate:hover { border-color: var(--teal-light); }
  .fb-rate.chosen { background: var(--accent-soft); border-color: var(--navy); }
  .fb-note {
    width: 100%; font: inherit; font-size: 13px; padding: 8px 10px; border: 1px solid var(--rule);
    border-radius: 7px; resize: vertical; margin-bottom: 8px;
  }
  .fb-submit {
    width: auto; padding: 7px 16px; font-size: 13px; font-weight: 600; color: #fff;
    background: linear-gradient(120deg, var(--navy), var(--teal)); border: none; border-radius: 7px;
    cursor: pointer;
  }
  .fb-submit:disabled { opacity: .5; cursor: default; }
  .fb-status { font-size: 12px; color: var(--ink-faint); margin-top: 6px; }

  form#composer {
    display: flex; gap: 10px; padding: 16px 20px; background: var(--surface);
    border-top: 1px solid var(--rule);
  }
  #q {
    flex: 1; resize: none; font: inherit; font-size: 14.5px; padding: 11px 14px;
    border: 1px solid var(--rule); border-radius: 10px; max-height: 120px;
    transition: border-color .15s, box-shadow .15s;
  }
  #q:focus { outline: none; border-color: var(--teal-light); box-shadow: 0 0 0 3px rgba(72,202,228,.2); }
  #composer .send-btn { width: auto; padding: 0 24px; }
  #composer .send-btn:disabled { opacity: .5; cursor: default; transform: none; box-shadow: none; }

  /* ---------- scrollbars, themed ---------- */
  #thread::-webkit-scrollbar, #sidebar::-webkit-scrollbar, #chat-list::-webkit-scrollbar { width: 8px; }
  #thread::-webkit-scrollbar-thumb { background: #cfdae3; border-radius: 4px; }
  #sidebar::-webkit-scrollbar-thumb, #chat-list::-webkit-scrollbar-thumb { background: #cfdae3; border-radius: 4px; }
</style>
</head>
<body>

<header>
  <div class="brand-mark"><img src="data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAABQAAAAU6CAMAAACK2ysOAAAAIGNIUk0AAHomAACAhAAA+gAAAIDoAAB1MAAA6mAAADqYAAAXcJy6UTwAAAMAUExURQAAAAAvbAAvbAAubAAvbQAvbAAwawAvbQAwbAAvbQAvbAAvbAAvbAAvbAAvbAAubAAwbQAwbAAtbAArcQAuaAAvawAvbAAvbAAwbAAvawAxbQAzZgAvawAvbAAwbAAuagAzZgAvaAAvbAAvawAvbAAvbAAvbAAvbAAvbAAtawArgAAvbAAwagAAAAAzZgAsbwAyagAwawAvbAAvawAvbAAvbAAvbAAvbAAwbAAubQAtaQAvbQAAgAAubAAwawAubAAvbQAvbAAvbAAwawBAgAAtaQAvbAAvawAsbQAubAAubAAvbAAvbAAwawAvbAAtbAAxbAAubQAwawAubAAvbAAubQAvbABVVQAuawAvbQAxbQAvbAAubQAwbAAvbAAvbAAubAAwagAvbAAoawAragAwbAAvbAAvbAAuawAubAAzbwAvbAAvbAAvbAAsaQAvbAAndgAvbAAxbQAwcAAwbAAwbQAubAAwbAAubAAvbQAxawAvbAAvagAvbAAvbAAvbAAvbAAwbAAgYAAwbAAvawAvbAAvbAAvbAAvbgAvawAwbQAvbAAwbQAuawAudAAvbAAwawAvbQAvbAAwbAAvbQAvbAAvbAAtbgAwbgAsagAwbAAvbQAwbQAvbAAubAAkbQAvawAvbAAvawAubgAwbAAyagAzZgAvbAAragAubAA5cQAwbQAubQAvawAvbQAxbQAvbAAwawAvbQAvawAubAAwbAAubQAvbAAuawAubwAwbQAuawAwbgAvbAA3bQAvbQAubAAubQAvawAvbQAuawAvbAAubAAxbAAwbQAwbAAvbAAvbAAwbAAvbQAxbQAubAAvbAAvawAvbQAvbAAubAAvbAAxawAvbAAvbAAubAAvbAAvawAvbAAvbAAzcAAvbAAvawAvbQAubQAvbQAwcAAubQAvbAAvawAvbQAvbQAvawAubAAwbAAvawAvbAAvbAAvawAubQAubAAwbAAvbAAuawAvawAvawAtbAAvbAAubQAvbAAwbAAvbAAuawAvbNg359UAAAD/dFJOUwD22cCpl4VzZmyOtPXmv5p1UC0SFtj91aFyRBSkuoBIDxvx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" alt="ISA"></div>
  <div class="brand-text">
    <h1>DAVA</h1>
    <p>ISA's Deep-sea Automated Virtual Assistant — answers drawn from ISA's session documents, with citations you can check.</p>
  </div>
</header>

<div id="gate">
  ${SEA_DECOR}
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
    ${SEA_DECOR}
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
    // title starts unset (not "New chat") so chatTitle() below can tell
    // "no real title generated yet" apart from "a real title that happens
    // to be falsy" — it never is, but null is the honest starting value.
    return { id: newId(), title: null, turns: [], updatedAt: Date.now() };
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
    // A real generated title (see the /title call after the first turn)
    // wins once it exists; before that, or if it never arrives, fall back
    // to the truncated first question exactly as before this existed.
    if (chat.title) return chat.title;
    var q = (chat.turns[0] && chat.turns[0].question) || "New chat";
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
      fillAssistant(msg, turn.data || {}, turn.question);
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
    // The badge shows a plain-language category (see categoryFor() server-side)
    // rather than the raw primary/secondary tier — that split still colors the
    // badge and the card's left edge, it just doesn't read as a quality label.
    if (c.category) head.appendChild(el("span", "badge " + (c.tier || "primary"), c.category));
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
    } else if (c.url) {
      // A website citation — a plain link is fine here, unlike a PDF
      // citation: it goes TO the public site, never carries our passcode
      // anywhere, so there's nothing to protect by fetching it as a blob.
      var webLink = el("a", "view-src", "View on isa.org.jm \\u2192");
      webLink.href = c.url;
      webLink.target = "_blank";
      webLink.rel = "noopener";
      wrap.appendChild(webLink);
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

  // Turns the model's own inline "[ISBA/27/C/4]"-style citations into
  // clickable, highlighted links to the source document — instead of the
  // bracket just sitting there as plain text. Matches by document code
  // first (exact), then by title (substring, since the model sometimes
  // paraphrases or truncates a long title rather than quoting it exactly).
  // A bracket that matches nothing real is left as plain text rather than
  // guessed at — an unlinked citation is a cosmetic miss, a wrongly-linked
  // one would point someone at the wrong source.
  function citationIndex(citations) {
    var byCode = {}, byTitle = {};
    (citations || []).forEach(function (c) {
      if (c.code) byCode[c.code.toUpperCase()] = c;
      if (c.document) byTitle[c.document.toLowerCase()] = c;
    });
    return { byCode: byCode, byTitle: byTitle };
  }

  function lookupCitation(token, index) {
    var t = (token || "").trim();
    if (!t) return null;
    var hit = index.byCode[t.toUpperCase()];
    if (hit) return hit;
    var lower = t.toLowerCase();
    if (index.byTitle[lower]) return index.byTitle[lower];
    for (var key in index.byTitle) {
      if (key.indexOf(lower) !== -1 || lower.indexOf(key) !== -1) return index.byTitle[key];
    }
    return null;
  }

  function shortLabel(text, max) {
    if (!text) return text;
    return text.length > max ? text.slice(0, max - 1) + "…" : text;
  }

  // Inline formatting only — citation links and **bold**. Used inside every
  // block renderMarkdown() produces (paragraphs, list items, table cells),
  // never called on a whole multi-line answer directly.
  function renderInline(text, citations) {
    var frag = document.createDocumentFragment();
    var index = citationIndex(citations);
    var parts = (text || "").split(/(\\[[^\\]]+\\]|\\*\\*[^*]+\\*\\*)/g);
    parts.forEach(function (part) {
      if (!part) return;

      var bold = /^\\*\\*([^*]+)\\*\\*$/.exec(part);
      if (bold) { frag.appendChild(el("strong", null, bold[1])); return; }

      var m = /^\\[([^\\]]+)\\]$/.exec(part);
      if (!m) { frag.appendChild(document.createTextNode(part)); return; }

      var tokens = m[1].split(",").map(function (s) { return s.trim(); }).filter(Boolean);
      var resolved = tokens.map(function (tok) { return { tok: tok, hit: lookupCitation(tok, index) }; });
      if (!resolved.some(function (r) { return r.hit; })) {
        frag.appendChild(document.createTextNode(part));
        return;
      }

      frag.appendChild(document.createTextNode("["));
      resolved.forEach(function (r, i) {
        if (i > 0) frag.appendChild(document.createTextNode(", "));
        if (r.hit && (r.hit.sha || r.hit.url)) {
          var label = r.hit.code || shortLabel(r.hit.document, 40) || r.tok;
          var link = el("span", "cite-link", label);
          link.title = r.hit.document || r.hit.code || "";
          if (r.hit.sha) {
            link.addEventListener("click", function () { openDocument(r.hit.sha); });
          } else {
            link.addEventListener("click", function () { window.open(r.hit.url, "_blank", "noopener"); });
          }
          frag.appendChild(link);
        } else {
          frag.appendChild(document.createTextNode(r.tok));
        }
      });
      frag.appendChild(document.createTextNode("]"));
    });
    return frag;
  }

  // Small, dependency-free block-level renderer — paragraphs, bullet/numbered
  // lists, and Markdown tables — built specifically because the SYSTEM_PROMPT
  // now asks the model for structure (tables for tabular data, lists for
  // several distinct items) and this page had nothing to render it with: raw
  // "| a | b |" pipes were showing up as literal text. Deliberately minimal —
  // no headings, no nested lists, no blockquotes — this is a chat answer, not
  // a full document.
  function renderMarkdown(text, citations) {
    var container = document.createDocumentFragment();
    var lines = (text || "").split("\\n");
    var para = [];
    var i = 0;

    function flushPara() {
      if (!para.length) return;
      var p = document.createElement("p");
      p.appendChild(renderInline(para.join(" "), citations));
      container.appendChild(p);
      para = [];
    }

    while (i < lines.length) {
      var line = lines[i];

      // A Markdown table row, detected loosely — the model doesn't reliably
      // wrap rows in leading/trailing pipes ("Block | Lon | Lat", not
      // "| Block | Lon | Lat |"), so this checks for ANY pipe on the header
      // line and a next line that is nothing but dashes/colons/pipes/spaces,
      // rather than requiring a specific leading-pipe shape.
      var looksLikeSeparator = function (s) {
        return /^[\\s|:-]+$/.test(s) && s.indexOf("-") !== -1;
      };
      if (line.indexOf("|") !== -1 && i + 1 < lines.length && looksLikeSeparator(lines[i + 1])) {
        flushPara();
        var splitRow = function (row) {
          return row.split("|").map(function (s) { return s.trim(); })
            .filter(function (s, idx, arr) { return !((idx === 0 || idx === arr.length - 1) && s === ""); });
        };
        var head = splitRow(line);
        i += 2;
        var bodyRows = [];
        while (i < lines.length && lines[i].indexOf("|") !== -1) { bodyRows.push(splitRow(lines[i])); i++; }

        var wrap = el("div", "table-wrap");
        var table = document.createElement("table");
        var thead = document.createElement("thead");
        var headRow = document.createElement("tr");
        head.forEach(function (c) {
          var th = document.createElement("th");
          th.appendChild(renderInline(c, citations));
          headRow.appendChild(th);
        });
        thead.appendChild(headRow);
        table.appendChild(thead);
        var tbody = document.createElement("tbody");
        bodyRows.forEach(function (cells) {
          var tr = document.createElement("tr");
          cells.forEach(function (c) {
            var td = document.createElement("td");
            td.appendChild(renderInline(c, citations));
            tr.appendChild(td);
          });
          tbody.appendChild(tr);
        });
        table.appendChild(tbody);
        wrap.appendChild(table);
        container.appendChild(wrap);
        continue;
      }

      // A bullet or numbered list — consumes every consecutive matching line.
      var isOrdered = /^\\s*\\d+[.)]\\s+/.test(line);
      var isBullet = /^\\s*[-*]\\s+/.test(line);
      if (isOrdered || isBullet) {
        flushPara();
        var listEl = document.createElement(isOrdered ? "ol" : "ul");
        var itemRe = isOrdered ? /^\\s*\\d+[.)]\\s+(.*)/ : /^\\s*[-*]\\s+(.*)/;
        while (i < lines.length) {
          var itemMatch = itemRe.exec(lines[i]);
          if (!itemMatch) break;
          var li = document.createElement("li");
          li.appendChild(renderInline(itemMatch[1], citations));
          listEl.appendChild(li);
          i++;
        }
        container.appendChild(listEl);
        continue;
      }

      if (line.trim() === "") { flushPara(); i++; continue; }

      para.push(line.trim());
      i++;
    }
    flushPara();
    return container;
  }

  function addPendingAssistant() {
    var msg = el("div", "msg assistant");
    var bubble = el("div", "bubble pending");
    var dots = el("span", "thinking-dots");
    dots.appendChild(el("span"));
    dots.appendChild(el("span"));
    dots.appendChild(el("span"));
    bubble.appendChild(dots);
    msg.appendChild(bubble);
    thread.appendChild(msg);
    thread.scrollTop = thread.scrollHeight;
    return msg;
  }

  function fillAssistant(msgEl, data, question) {
    msgEl.innerHTML = "";
    var bubble = el("div", "bubble");
    if (data.answer) {
      bubble.appendChild(renderMarkdown(data.answer, data.citations));
    } else {
      bubble.textContent = "No answer was produced.";
    }
    msgEl.appendChild(bubble);

    if (data.generalKnowledge) {
      // Visibly distinct from a normal, cited answer on purpose — this is the
      // one case where DAVA is not speaking from the ISA corpus at all, and
      // that needs to be obvious at a glance, not just noted in passing.
      msgEl.appendChild(el(
        "div", "gk-banner",
        "\\u26A0\\uFE0F General knowledge — not sourced from ISA documents. Verify independently.",
      ));
    }

    if (data.citations && data.citations.length) {
      // Collapsed by default — the answer itself already cites document codes
      // inline, so this is "show your work" for anyone who wants to check a
      // source, not something that needs to compete with the answer for
      // attention on every single turn.
      var details = el("details", "citations-drop");
      var summary = el("summary", null, "See citations (" + data.citations.length + ")");
      details.appendChild(summary);
      var box = el("div", "citations");
      data.citations.forEach(function (c) { box.appendChild(renderCitation(c)); });
      details.appendChild(box);
      msgEl.appendChild(details);
    }

    if (data.supplement) {
      // The cited answer above this is untouched and still fully sourced —
      // this is only the gap it didn't cover, kept in its own block rather
      // than appended to the answer text so it's never mistaken for part of
      // the cited material.
      var supp = el("div", "gk-banner");
      supp.appendChild(el("div", "gk-label", "\\u26A0\\uFE0F Beyond the ISA documents (general knowledge, unverified):"));
      var suppText = el("div", "gk-text");
      suppText.appendChild(renderMarkdown(data.supplement, []));
      supp.appendChild(suppText);
      msgEl.appendChild(supp);
    }

    if (data.disclaimer) msgEl.appendChild(el("div", "disclaimer", data.disclaimer));

    if (data.answer && question) {
      msgEl.appendChild(renderFeedback(question, data));
    }

    thread.scrollTop = thread.scrollHeight;
  }

  // A toggle rather than always-visible thumbs, so it doesn't compete with
  // the answer on every turn — click "Feedback" to reveal up/down plus an
  // optional note, submit, done. Posted to /feedback (D1-backed) rather than
  // kept client-side like everything else on this page, specifically so
  // Luca can see flagged answers in one place across every device and
  // person using the tool instead of them living in one browser's storage.
  function renderFeedback(question, data) {
    var wrap = el("div", "feedback-block");
    var toggle = el("button", "feedback-toggle", "Feedback");
    toggle.type = "button";
    var panel = el("div", "feedback-panel");
    panel.hidden = true;

    // A thumb is optional, not required — a note on its own ("citations were
    // a bit off but otherwise fine") is real, useful feedback with no actual
    // up/down judgement behind it. Submit only needs EITHER a chosen rating
    // OR some note text, not both; clicking a chosen thumb again clears it.
    var chosen = null;
    var up = el("button", "fb-rate", "\\u{1F44D}");
    var down = el("button", "fb-rate", "\\u{1F44E}");
    up.type = "button"; down.type = "button";
    var note = document.createElement("textarea");
    note.className = "fb-note";
    note.rows = 2;
    note.placeholder = "Anything to add? A rating alone is fine too — this can be left blank if you picked one.";
    var submit = el("button", "fb-submit", "Send feedback");
    submit.type = "button";
    submit.disabled = true;
    var status = el("div", "fb-status");

    function refreshSubmit() {
      submit.disabled = !chosen && !note.value.trim();
    }

    function choose(rating, btn, other) {
      if (chosen === rating) {
        chosen = null;
        btn.classList.remove("chosen");
      } else {
        chosen = rating;
        btn.classList.add("chosen");
        other.classList.remove("chosen");
      }
      refreshSubmit();
    }
    up.addEventListener("click", function () { choose("up", up, down); });
    down.addEventListener("click", function () { choose("down", down, up); });
    note.addEventListener("input", refreshSubmit);

    submit.addEventListener("click", function () {
      if (!chosen && !note.value.trim()) return;
      submit.disabled = true;
      status.textContent = "Sending…";
      fetch("/feedback", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Passcode": passcode() },
        body: JSON.stringify({
          question: question,
          answer: data.answer || "",
          rating: chosen || "neutral",
          comment: note.value.trim() || null,
          citations: data.citations || [],
        }),
      })
        .then(function (r) {
          if (r.status === 401) { rejectPasscode(); throw new Error("unauthorised"); }
          if (!r.ok) throw new Error("failed");
          panel.innerHTML = "";
          panel.appendChild(el("div", "fb-status", "Thanks — feedback recorded."));
        })
        .catch(function (err) {
          if (err.message === "unauthorised") return;
          status.textContent = "Could not send feedback — please try again.";
          submit.disabled = false;
        });
    });

    var rateRow = el("div", "fb-rate-row");
    rateRow.appendChild(up);
    rateRow.appendChild(down);
    panel.appendChild(rateRow);
    panel.appendChild(note);
    panel.appendChild(submit);
    panel.appendChild(status);

    toggle.addEventListener("click", function () { panel.hidden = !panel.hidden; });

    wrap.appendChild(toggle);
    wrap.appendChild(panel);
    return wrap;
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
        fillAssistant(pending, data, question);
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
        // Real title, once, from the first exchange only — every later
        // turn keeps whatever title this produced (or the plain-
        // truncation fallback, if it fails). Fire-and-forget: never blocks
        // the answer the user is already reading, and a failure just means
        // chatTitle() keeps doing what it already did before this existed.
        if (chat.turns.length === 1) {
          fetch("/title", {
            method: "POST",
            headers: { "Content-Type": "application/json", "X-Passcode": passcode() },
            body: JSON.stringify({ question: question, answer: data.answer || "" }),
          })
            .then(function (r) { return r.ok ? r.json() : null; })
            .then(function (result) {
              if (!result || !result.title) return;
              var c = null;
              state.chats.forEach(function (x) { if (x.id === chatId) c = x; });
              if (!c) return; // deleted or already renamed by the user meanwhile
              c.title = result.title;
              saveState();
              renderSidebar();
            })
            .catch(function () {}); // fallback truncation is already showing - nothing to do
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
  async fetch(request, env, ctx) {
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
        return json(await handleAsk(env, question.trim(), history, ctx));
      }

      if (url.pathname === "/title" && request.method === "POST") {
        if (!hasValidPasscode(request, env)) {
          return json({ error: "Invalid or missing passcode." }, 401);
        }
        const body = await request.json().catch(() => ({}));
        const q = (body.question || "").trim();
        const a = (body.answer || "").trim();
        if (!q || !a) return json({ error: "Provide question and answer." }, 400);
        const title = await generateTitle(env, q, a);
        return json({ title }); // title is null on failure - client keeps its fallback
      }

      if (url.pathname === "/feedback" && request.method === "POST") {
        if (!hasValidPasscode(request, env)) {
          return json({ error: "Invalid or missing passcode." }, 401);
        }
        const body = await request.json().catch(() => ({}));
        const result = await handleFeedback(env, body);
        if (result.status !== 200) return json({ error: result.error }, result.status);
        return json({ ok: true });
      }

      if (url.pathname === "/admin/chat-log") {
        const key = request.headers.get("X-Admin-Key");
        if (!key || key !== env.ADMIN_KEY) {
          return json({ error: "Invalid or missing admin key." }, 401);
        }
        const since = url.searchParams.get("since") || null;
        const result = await handleAdminChatLog(env, since);
        if (result.status !== 200) return json({ error: result.error }, result.status);
        return json({ chatLog: result.chatLog });
      }

      if (url.pathname === "/admin/feedback") {
        const key = request.headers.get("X-Admin-Key");
        if (!key || key !== env.ADMIN_KEY) {
          return json({ error: "Invalid or missing admin key." }, 401);
        }
        const since = url.searchParams.get("since") || null;
        const result = await handleAdminFeedback(env, since);
        if (result.status !== 200) return json({ error: result.error }, result.status);
        return json({ feedback: result.feedback });
      }

      if (url.pathname === "/admin/doc-status") {
        const key = request.headers.get("X-Admin-Key");
        if (!key || key !== env.ADMIN_KEY) {
          return json({ error: "Invalid or missing admin key." }, 401);
        }
        const code = url.searchParams.get("code");
        const result = await handleAdminDocStatus(env, code);
        if (result.status !== 200) return json({ error: result.error }, result.status);
        return json(result);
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
        service: "DAVA (ISA Document Intelligence)",
        endpoints: ["/", "/health", "/ask?q=your+question", "/doc/{sha256}", "/feedback (POST)"],
        scope: "ISA session documents, and other material verified present on isa.org.jm",
      });
    } catch (error) {
      console.error("handler error:", error.stack || error.message);
      return json({ error: error.message }, 500);
    }
  },
};
