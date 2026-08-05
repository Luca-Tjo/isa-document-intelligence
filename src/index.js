/**
 * ISA Document Intelligence Platform — Worker entry point.
 *
 * For now this is a health check: it asks each connected Cloudflare service
 * whether it is reachable and reports what it found. The real document browser
 * and chatbot endpoints are added in later steps.
 *
 * Visit /health to run the checks.
 */

async function checkR2(env) {
  const listing = await env.DOCUMENTS.list({ limit: 1 });
  return { ok: true, objects_found: listing.objects.length };
}

async function checkD1(env) {
  // D1 blocks sqlite_version(), so probe with a plain query plus a look at the
  // schema — which also tells us whether the tables have been created yet.
  const probe = await env.DB.prepare("SELECT 1 AS ok").first();
  const tables = await env.DB.prepare(
    "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name",
  ).all();
  return {
    ok: probe.ok === 1,
    tables: tables.results.map((row) => row.name),
  };
}

async function checkVectorize(env) {
  const info = await env.VECTORIZE.describe();
  return {
    ok: true,
    dimensions: info.dimensions,
    metric: info.metric,
    vectors_stored: info.vectorCount ?? 0,
  };
}

async function checkAI(env) {
  const result = await env.AI.run(env.EMBEDDING_MODEL, {
    text: ["International Seabed Authority"],
  });
  const dimensions = result.data?.[0]?.length ?? 0;
  return { ok: true, model: env.EMBEDDING_MODEL, dimensions };
}

const CHECKS = {
  r2: checkR2,
  d1: checkD1,
  vectorize: checkVectorize,
  workers_ai: checkAI,
};

export default {
  async fetch(request, env) {
    const url = new URL(request.url);

    if (url.pathname !== "/health") {
      return new Response(
        "ISA Document Intelligence Platform. Try /health",
        { headers: { "content-type": "text/plain; charset=utf-8" } },
      );
    }

    const results = {};
    let allHealthy = true;

    for (const [name, check] of Object.entries(CHECKS)) {
      try {
        results[name] = await check(env);
      } catch (error) {
        allHealthy = false;
        results[name] = { ok: false, error: error.message };
      }
    }

    // Confirm the label separator survived encoding intact — it must be U+2013.
    const separator = env.LABEL_SEPARATOR ?? "";
    results.label_separator = {
      ok: separator.codePointAt(0) === 0x2013,
      codepoint: `U+${separator.codePointAt(0)?.toString(16).toUpperCase()}`,
      example: `ISBA/27/C/4 ${separator} Title of Document`,
    };
    if (!results.label_separator.ok) allHealthy = false;

    return new Response(
      JSON.stringify({ healthy: allHealthy, checks: results }, null, 2),
      {
        status: allHealthy ? 200 : 503,
        headers: { "content-type": "application/json; charset=utf-8" },
      },
    );
  },
};
