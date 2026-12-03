// Launch page: Wallet Standard wallets (Phantom, Solflare, Backpack, ...) without any library.
// Flow: pin image -> pin metadata -> prepare (server builds the create) -> wallet signs -> submit -> poll.
"use strict";
(() => {
  const $ = (id) => document.getElementById(id);
  // Straight to the API host: its rate limits must see the visitor's address, not a proxy's.
  const API = location.hostname === "localhost" || location.hostname === "127.0.0.1" ? "/api" : "https://api.shotspad.com/api";
  const api = async (path, init) => {
    const res = await fetch(`${API}${path}`, init);
    const body = await res.json().catch(() => ({}));
    if (!res.ok) throw Object.assign(new Error(body.error || `Request failed (${res.status})`), { body, status: res.status });
    return body;
  };
  const b64ToBytes = (s) => Uint8Array.from(atob(s), (c) => c.charCodeAt(0));
  const bytesToB64 = (b) => { let s = ""; for (let i = 0; i < b.length; i += 0x8000) s += String.fromCharCode(...b.subarray(i, i + 0x8000)); return btoa(s); };
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  // ---- Wallet Standard discovery ----
  const wallets = [];
  const usable = (w) => w.features?.["standard:connect"] && w.features?.["solana:signTransaction"] && (w.chains || []).some((c) => c.startsWith("solana:"));
  function register(...found) {
    for (const w of found) if (!wallets.includes(w) && usable(w)) wallets.push(w);
    renderWallets();
    return () => {};
  }
  window.addEventListener("wallet-standard:register-wallet", (e) => { try { e.detail({ register }); } catch (_) { /* a broken wallet */ } });
  try { window.dispatchEvent(new CustomEvent("wallet-standard:app-ready", { detail: { register } })); } catch (_) { /* old browser */ }

  let status = null;
  let wallet = null;
  let account = null;

  function renderWallets() {
    const box = $("wallets");
    if (!box || account) return;
    box.innerHTML = "";
    if (!wallets.length) {
      box.innerHTML = '<span class="dim">No Solana wallet found in this browser. Install Phantom, Solflare or Backpack.</span>';
      return;
    }
    for (const w of wallets) {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "btn ghost wallet";
      if (w.icon) { const img = document.createElement("img"); img.src = w.icon; img.alt = ""; b.append(img); }
      b.append(document.createTextNode(w.name));
      b.onclick = () => connect(w).catch((e) => say(e.message || String(e), "err"));
      box.append(b);
    }
  }

  async function connect(w) {
    const { accounts } = await w.features["standard:connect"].connect();
    const acc = (accounts || w.accounts || []).find((a) => (a.chains || w.chains || []).some((c) => c.startsWith("solana:")));
    if (!acc) throw new Error("The wallet shared no Solana account");
    wallet = w;
    account = acc;
    $("wallets").innerHTML = `<span class="pill lime">${esc(w.name)}</span> <span class="mono">${esc(acc.address.slice(0, 4))}…${esc(acc.address.slice(-4))}</span>`;
    refresh();
  }

  function esc(s) { return String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]); }
  function say(text, kind = "") { const el = $("say"); el.className = `say ${kind}`; el.textContent = text; }

  function refresh() {
    const ready = status && status.open && !status.busy && account && $("name").value.trim() && $("symbol").value.trim() && $("image").files[0];
    $("go").disabled = !ready || busy;
  }

  async function loadStatus() {
    try {
      status = await api("/config");
      const pair = status.mainToken ? "the main token" : status.network === "devnet" ? "SOL (devnet test)" : "the main token (not live yet)";
      $("facts").innerHTML = [
        `<li><b>Mint</b> the next slice of the sealed quantum pool, ending in <span class="mono lime">shot</span></li>`,
        `<li><b>Pair</b> ${esc(pair)}</li>`,
        `<li><b>Fees</b> ${status.holderRewards ? "Holder Rewards: creator fees go to the coin's holders" : "devnet test: Holder Rewards is off on devnet"}</li>`,
        `<li><b>Cost</b> about 0.007 SOL from your wallet (rent + network fee)</li>`,
        `<li><b>Network</b> ${esc(status.network)}${status.network === "devnet" ? ' <span class="pill warn">test</span>' : ""}</li>`,
      ].join("");
      const devnetHint = "Devnet test: switch your wallet to devnet first (Phantom: Settings → Developer Settings → Testnet Mode → Solana Devnet), or its simulation fails.";
      if (!status.open) say(status.reason || "Launches are not open yet.", "warn");
      else if (status.busy) say("Another launch is in progress; this page retries by itself.", "warn");
      else if (!$("say").textContent || $("say").classList.contains("warn")) say(status.network === "devnet" ? devnetHint : "", status.network === "devnet" ? "warn" : "");
    } catch (e) {
      say("The launchpad API is not reachable right now.", "err");
    }
    refresh();
  }

  let busy = false;
  async function launch(ev) {
    ev.preventDefault();
    if (busy) return;
    busy = true;
    refresh();
    try {
      const file = $("image").files[0];
      if (file.size > 4 * 1024 * 1024) throw new Error("The image must be at most 4 MB");
      say("Uploading the image to IPFS…");
      const { imageUrl: image } = await api("/upload/image", { method: "POST", headers: { "Content-Type": file.type }, body: file });
      say("Uploading the metadata…");
      const fields = { name: $("name").value.trim(), symbol: $("symbol").value.trim(), description: $("description").value.trim(),
        twitter: $("twitter").value.trim(), telegram: $("telegram").value.trim(), website: $("website").value.trim(), image };
      const { uri } = await api("/upload/metadata", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(fields) });
      let prep;
      for (let attempt = 0; ; attempt += 1) {
        say("Reserving the next quantum mint…");
        try {
          prep = await api("/launch/prepare", { method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ name: fields.name, symbol: fields.symbol, uri, launcher: account.address }) });
          break;
        } catch (e) {
          if (e.status !== 429 || e.body?.code !== "busy" || attempt > 20) throw e;
          say("Another launch is in progress; waiting for it…", "warn");
          await sleep(5000);
        }
      }
      say(`Mint ${prep.mint} reserved. Approve the transaction in your wallet (within a minute)…`);
      const chain = status.network === "mainnet" ? "solana:mainnet" : "solana:devnet";
      const [{ signedTransaction }] = await wallet.features["solana:signTransaction"].signTransaction({ account, transaction: b64ToBytes(prep.transaction), chain });
      say("Sending…");
      let st = await api("/launch/submit", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ launchId: prep.launchId, transaction: bytesToB64(new Uint8Array(signedTransaction)) }) });
      while (st.status === "sending" || st.status === "confirmed") {
        say(st.status === "sending" ? "Waiting for the network…" : "Confirmed. Waiting for finality to publish the proof…", "ok");
        await sleep(3000);
        st = await api(`/launch/${prep.launchId}`);
      }
      if (st.status !== "launched") throw new Error(`Not launched: ${st.error || st.status}`);
      const pump = status.network === "mainnet" ? `https://pump.fun/coin/${st.mint}` : null;
      $("say").className = "say ok";
      $("say").innerHTML = `Launched <span class="mono">${esc(st.mint)}</span>. <a href="/coins/${esc(st.mint)}/">Proof page</a>`
        + (pump ? ` · <a href="${pump}" rel="noopener">pump.fun</a>` : "")
        + ` · <a href="https://solscan.io/tx/${esc(st.signature)}${status.network === "devnet" ? "?cluster=devnet" : ""}" rel="noopener">transaction</a>`;
      $("form").reset();
    } catch (e) {
      say(e.message || String(e), "err");
    } finally {
      busy = false;
      refresh();
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    $("form").addEventListener("submit", launch);
    for (const id of ["name", "symbol", "image"]) $(id).addEventListener("input", refresh);
    $("image").addEventListener("change", () => {
      const f = $("image").files[0];
      const prev = $("preview");
      prev.innerHTML = "";
      if (f) { const img = document.createElement("img"); img.src = URL.createObjectURL(f); img.alt = ""; prev.append(img); }
      refresh();
    });
    renderWallets();
    loadStatus();
    setInterval(() => { if (!busy) loadStatus(); }, 10_000);
  });
})();
