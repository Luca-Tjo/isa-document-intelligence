"""
Accept Cloudflare's model licence for Llama Vision.

Cloudflare gates Meta's Llama models behind a licence that is accepted by
sending the model the single word "agree" — there is no dashboard button for it.
Until that is done, every call returns:

    403  Model Agreement: Prior to using this model, you must submit the
         prompt 'agree'

Run this yourself: accepting a licence is the account owner's decision.

    python scripts/accept_llama_licence.py

Then set MODEL in scripts/ocr_scanned.py back to
"@cf/meta/llama-3.2-11b-vision-instruct" and run the OCR.
"""

import re
import subprocess
import sys
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
ACCOUNT_ID = "d1b286247e1aab2ef2317504e0b4fbb2"
MODEL = "@cf/meta/llama-3.2-11b-vision-instruct"

CONFIG_PATHS = [
    Path.home() / "AppData" / "Roaming" / "xdg.config" / ".wrangler" / "config" / "default.toml",
    Path.home() / ".wrangler" / "config" / "default.toml",
]

subprocess.run(["npx.cmd", "wrangler", "whoami"], cwd=ROOT,
               capture_output=True, timeout=120, check=False)

token = None
for path in CONFIG_PATHS:
    try:
        match = re.search(r'oauth_token\s*=\s*"([^"]+)"', path.read_text(encoding="utf-8"))
        if match:
            token = match.group(1)
            break
    except OSError:
        continue

if not token:
    sys.exit("No wrangler token found. Run: npx.cmd wrangler login")

print(f"Accepting Cloudflare's licence for {MODEL}\n")

response = requests.post(
    f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT_ID}/ai/run/{MODEL}",
    headers={"Authorization": f"Bearer {token}"},
    json={"prompt": "agree"},
    timeout=120,
)

print(f"HTTP {response.status_code}")
body = response.text[:400]
print(body)

if response.status_code == 200:
    print("\nLicence accepted. Next:")
    print('  1. In scripts/ocr_scanned.py set MODEL = "@cf/meta/llama-3.2-11b-vision-instruct"')
    print("  2. python scripts/ocr_scanned.py --limit 5")
    print("  3. Check the output is a TRANSCRIPTION, not a description of the page")
    print("  4. python scripts/ocr_scanned.py")
elif "agree" in body.lower():
    print("\nStill gated. The exact wording Cloudflare expects may have changed —")
    print("read the message above; it usually states what to submit.")
else:
    print("\nUnexpected response. Tesseract is the alternative: free, local, no licence.")
