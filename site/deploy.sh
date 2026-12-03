#!/usr/bin/env bash
# Deploy the static site (site/index.html, site/assets, site/coins) to Vercel production.
# Token: private/vercel-token (mode 0600, never committed) or VERCEL_TOKEN.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export VERCEL_TOKEN="${VERCEL_TOKEN:-$(cat "$ROOT/private/vercel-token")}"
OUT="$(mktemp -d)"
trap 'rm -rf "$OUT"' EXIT
cp "$ROOT/site/index.html" "$OUT/"
cp -r "$ROOT/site/launch" "$OUT/"
cp -r "$ROOT/site/assets" "$OUT/"
[ -d "$ROOT/site/coins" ] && cp -r "$ROOT/site/coins" "$OUT/"
rm -rf "$OUT/assets/source"
cat > "$OUT/vercel.json" <<'JSON'
{
  "rewrites": [
    { "source": "/api/coins", "destination": "https://api.shotspad.com/api/coins" },
    { "source": "/api/burns", "destination": "https://api.shotspad.com/api/burns" },
    { "source": "/api/market", "destination": "https://api.shotspad.com/api/market" },
    { "source": "/coins/:mint/proof.json", "destination": "https://api.shotspad.com/api/coins/:mint/proof.json" },
    { "source": "/coins/:mint", "destination": "https://api.shotspad.com/api/coins/:mint" },
    { "source": "/coins/:mint/", "destination": "https://api.shotspad.com/api/coins/:mint" }
  ],
  "headers": [
    { "source": "/assets/fonts/(.*)", "headers": [{ "key": "Cache-Control", "value": "public, max-age=31536000, immutable" }] },
    { "source": "/(.*)", "headers": [
      { "key": "X-Content-Type-Options", "value": "nosniff" },
      { "key": "Referrer-Policy", "value": "strict-origin-when-cross-origin" },
      { "key": "Content-Security-Policy", "value": "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob: https://ipfs.io; font-src 'self'; connect-src 'self' https://api.shotspad.com; frame-ancestors 'none'" }
    ]}
  ]
}
JSON
mkdir -p "$OUT/.vercel"
if [ -f "$ROOT/private/vercel-project.json" ]; then cp "$ROOT/private/vercel-project.json" "$OUT/.vercel/project.json"; fi
cd "$OUT"
npx -y vercel@latest deploy --prod --yes ${VERCEL_SCOPE:+--scope "$VERCEL_SCOPE"} --name shotspad 2>&1 | tail -5
[ -f "$OUT/.vercel/project.json" ] && cp "$OUT/.vercel/project.json" "$ROOT/private/vercel-project.json"
