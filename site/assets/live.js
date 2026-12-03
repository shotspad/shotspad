// Live figures from the launchpad API: leaderboard, buyback + burn tracker, the main token line and a coin's live card.
"use strict";
(() => {
  const $ = (id) => document.getElementById(id);
  const e = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  const num = (x, d = 2) => Number(x).toLocaleString("en-US", { maximumFractionDigits: d, minimumFractionDigits: 0 });
  const sol = (lamports) => num(Number(lamports) / 1e9, 4);
  const shot = (raw) => num(Number(raw) / 1e6, 0); // SHOT and pump coins use 6 decimals
  // market cap in US dollars ($12.3k, $1.25M); SOL only if no SOL/USD price was available
  const mcap = (c) => c.marketCapUsd != null ? (c.marketCapUsd >= 1e6 ? `$${num(c.marketCapUsd / 1e6, 2)}M` : `$${num(c.marketCapUsd / 1e3, 1)}k`)
    : c.marketCapSol != null ? `${num(c.marketCapSol, 1)} SOL` : "?";
  const mintHtml = (m) => `${e(m.slice(0, -4))}<b>${e(m.slice(-4))}</b>`;
  const ago = (iso) => {
    const s = Math.max(0, (Date.now() - Date.parse(iso)) / 1000);
    return s < 90 ? `${Math.round(s)} s ago` : s < 5400 ? `${Math.round(s / 60)} min ago` : s < 129600 ? `${Math.round(s / 3600)} h ago` : `${Math.round(s / 86400)} d ago`;
  };
  const get = (path) => fetch(path).then((r) => (r.ok ? r.json() : null)).catch(() => null);
  const curve = (c) => (c.migrated ? '<span class="pill lime">migrated</span>' : c.progress === null ? "?" :
    `<span class="bar" title="${num(c.progress, 1)}% of the curve sold"><i style="width:${Math.min(100, c.progress).toFixed(1)}%"></i></span> ${num(c.progress, 1)}%`);

  function board(m) {
    const box = $("board");
    if (!box) return;
    if (!m || !m.coins || !m.coins.length) { box.innerHTML = '<div class="empty">No coins yet. Launch the first one.</div>'; return; }
    box.innerHTML = '<div class="board">' + m.coins.slice(0, 25).map((c, i) => {
      const fees = c.fees === "main-token" ? '<span class="pill lime">buyback + burn</span>'
        : c.holderRewards ? `${shot(c.holderRewards.paidOut)} SHOT <span class="dim">to holders</span>` : '<span class="dim">Holder Rewards</span>';
      return `<a class="lb" href="/coins/${e(c.mint)}/"><span class="rank">${i + 1}</span><span class="sym">${e(c.symbol || "?")}</span>`
        + `<span class="mc">${mcap(c)}</span><span class="cv">${curve(c)}</span><span class="fe">${fees}</span></a>`;
    }).join("") + `</div><p class="note">Updated ${e(ago(m.updatedAt))}. Market cap = price × supply, in US dollars.</p>`;
  }

  function mainLine(m) {
    const el = $("mt-live");
    if (!el || !m) return;
    const c = (m.coins || []).find((x) => x.mint === el.dataset.mint);
    if (!c) return;
    el.innerHTML = `market cap ${mcap(c)} · ${c.migrated ? "migrated" : "curve " + num(c.progress, 1) + "%"}`;
  }

  function coinCard(m, b) {
    const card = $("live-coin");
    if (!card) return;
    const c = m && (m.coins || []).find((x) => x.mint === card.dataset.mint);
    if ($("lc-mcap")) $("lc-mcap").textContent = c && (c.marketCapUsd != null || c.marketCapSol != null) ? mcap(c) : "not available";
    if ($("lc-curve")) $("lc-curve").innerHTML = c ? curve(c) : "not available";
    const hr = c && c.holderRewards;
    if ($("lc-paid")) $("lc-paid").textContent = hr ? `${shot(hr.paidOut)} SHOT` : "not available";
    if ($("lc-wait")) $("lc-wait").textContent = hr ? `${shot(hr.inVaults + hr.collected)} SHOT` : "not available";
    if ($("lc-burn") && b) $("lc-burn").innerHTML = `${shot(b.totals.tokensBurned)} burned · ${sol(b.totals.spentLamports)} SOL spent · <a href="/#burns">log</a>`;
  }

  function burns(b) {
    const stats = $("burn-stats");
    const list = $("burn-list");
    if (!stats || !list) return;
    if (!b) { list.innerHTML = '<div class="empty">The burn log is not reachable right now.</div>'; return; }
    const t = b.totals;
    const supply = 1e9; // every pump.fun coin starts with 1,000,000,000 tokens
    const burned = Number(t.tokensBurned) / 10 ** (t.decimals || 6);
    stats.innerHTML = [
      ["SHOT burned", num(burned, 0)],
      ["of the supply", `${num((100 * burned) / supply, 3)}%`],
      ["SOL spent on buybacks", sol(t.spentLamports)],
      ["fees collected", `${sol(t.collectedLamports)} SOL`],
    ].map(([k, v]) => `<div class="tile"><b>${e(v)}</b><span>${e(k)}</span></div>`).join("");
    const q = b.network === "mainnet" ? "" : `?cluster=${e(b.network)}`;
    const steps = b.steps || [];
    if (!steps.length) { list.innerHTML = '<div class="empty">First buyback pending. It runs every 5 minutes once fees reach 0.02 SOL.</div>'; return; }
    const what = (s) => (s.step === "burn" ? `🔥 burned ${shot(s.tokens)} SHOT` : s.step === "buy" ? `bought SHOT with ${sol(s.lamports)} SOL` : `collected ${sol(s.lamports)} SOL of fees`);
    list.innerHTML = '<div class="steps-log">' + steps.slice(0, 30).map((s) =>
      `<a href="https://solscan.io/tx/${e(s.signature)}${q}" rel="noopener"><span class="${s.step === "burn" ? "lime" : ""}">${what(s)}</span><span class="dim">${e(ago(s.at))}</span></a>`).join("") + "</div>";
  }

  async function tick() {
    const needMarket = $("board") || $("mt-live") || $("live-coin");
    const needBurns = $("burn-stats") || $("lc-burn");
    const [m, b] = await Promise.all([needMarket ? get("/api/market") : null, needBurns ? get("/api/burns") : null]);
    board(m); mainLine(m); coinCard(m, b); burns(b);
  }
  tick();
  setInterval(tick, 60_000);
})();
