/**
 * Measure the true output dimensions of a Workers AI embedding model.
 *
 * Why this exists: a Vectorize index's dimension count is fixed permanently at
 * creation. Cloudflare does not document bge-m3's output size, so we measure it
 * empirically rather than assuming 1024. Getting it wrong means rebuilding the
 * index and re-embedding the entire corpus.
 *
 * Reads the OAuth token from the local wrangler config. The token is never
 * printed or written anywhere.
 *
 * Usage: node scripts/measure-embedding-dims.mjs [model-id]
 */

import { readFileSync } from "node:fs";
import { join } from "node:path";
import { homedir } from "node:os";

const MODEL = process.argv[2] ?? "@cf/baai/bge-m3";

const CONFIG_PATHS = [
  join(homedir(), "AppData", "Roaming", "xdg.config", ".wrangler", "config", "default.toml"),
  join(homedir(), ".wrangler", "config", "default.toml"),
  join(homedir(), ".config", ".wrangler", "config", "default.toml"),
];

function readWranglerToken() {
  for (const path of CONFIG_PATHS) {
    try {
      const text = readFileSync(path, "utf8");
      const match = text.match(/oauth_token\s*=\s*"([^"]+)"/);
      if (match) return match[1];
    } catch {
      // try the next candidate path
    }
  }
  throw new Error("Could not find a wrangler OAuth token. Run: npx.cmd wrangler login");
}

async function main() {
  const accountId = process.env.CF_ACCOUNT_ID;
  if (!accountId) throw new Error("Set CF_ACCOUNT_ID before running.");

  const token = readWranglerToken();
  const url = `https://api.cloudflare.com/client/v4/accounts/${accountId}/ai/run/${MODEL}`;

  const response = await fetch(url, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${token}`,
      "Content-Type": "application/json",
    },
    // A short, deliberately multilingual probe.
    body: JSON.stringify({ text: ["International Seabed Authority"] }),
  });

  const payload = await response.json();

  if (!response.ok || payload.success === false) {
    console.error(`HTTP ${response.status}`);
    console.error(JSON.stringify(payload.errors ?? payload, null, 2));
    process.exit(1);
  }

  // Workers AI returns { result: { shape: [rows, dims], data: [[...]] } }
  const result = payload.result ?? {};
  const vector = result.data?.[0];

  if (!Array.isArray(vector)) {
    console.error("Unexpected response shape:");
    console.error(JSON.stringify(result, null, 2).slice(0, 800));
    process.exit(1);
  }

  const measured = vector.length;
  const declaredShape = Array.isArray(result.shape) ? result.shape.join(" x ") : "not reported";

  console.log(`model            : ${MODEL}`);
  console.log(`reported shape   : ${declaredShape}`);
  console.log(`MEASURED DIMS    : ${measured}`);
  console.log(`sample values    : ${vector.slice(0, 4).map((n) => n.toFixed(5)).join(", ")} ...`);
  console.log("");
  console.log(`Create the index with:`);
  console.log(`  npx.cmd wrangler vectorize create isa-documents --dimensions=${measured} --metric=cosine`);
}

main().catch((error) => {
  console.error(error.message);
  process.exit(1);
});
