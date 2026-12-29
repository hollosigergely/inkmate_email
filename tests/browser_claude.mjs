// Browser test of Claude steering the viewer (inkmate ui / propose) with headless Chrome over the DevTools protocol
// (node >= 22, google-chrome). It opens the Claude terminal pane only to check its colours.
//   BASE=http://localhost:8061 COOKIE=$(tests/setup_and_login.py ...) CLAUDE='inkmate' node tests/browser_claude.mjs
// CLAUDE: the command that runs inkmate where Claude runs (e.g. `docker compose exec -T -u 10001 claude inkmate`).
// Needs an account whose INBOX holds at least 4 mails, at least one of them unread. The test moves ONE of them to
// the Trash (through an approved proposal) and writes the draft drafts/browser-claude.eml.
import { execSync, spawn } from "node:child_process";
import { mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const BASE = process.env.BASE, CL = process.env.CLAUDE, SHOTS = process.env.SHOTS || "";
if (!BASE || !CL) { console.error("BASE and CLAUDE are required"); process.exit(2); }
const sleep = ms => new Promise(r => setTimeout(r, ms));
let fails = 0;
const ok = (c, m) => { console.log(`  ${c ? "ok  " : "FAIL"}  ${m}`); if (!c) fails++; };
const q = s => "'" + String(s).replace(/'/g, "'\\''") + "'";
const claude = (...args) => execSync(`${CL} ${args.map(q).join(" ")}`, { stdio: ["ignore", "pipe", "pipe"], shell: "/bin/bash" }).toString();

const port = 9300 + Math.floor(Math.random() * 500);
const prof = mkdtempSync(join(tmpdir(), "chrome-claude-"));
const chrome = spawn("google-chrome", ["--headless=new", "--no-sandbox", "--disable-gpu", `--remote-debugging-port=${port}`,
  `--user-data-dir=${prof}`, "--window-size=1500,950", "about:blank"], { stdio: "ignore" });
let ws, id = 0; const pending = new Map(); const dialogs = [];
async function connect() {
  for (let i = 0; i < 50; i++) {
    try {
      const list = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json();
      const t = list.find(x => x.type === "page"); if (t) { ws = new WebSocket(t.webSocketDebuggerUrl); break; }
    } catch { /* chrome is starting */ }
    await sleep(200);
  }
  await new Promise(r => ws.addEventListener("open", r));
  ws.addEventListener("message", ev => {
    const m = JSON.parse(ev.data);
    if (m.id && pending.has(m.id)) { pending.get(m.id)(m); pending.delete(m.id); }
    if (m.method === "Page.javascriptDialogOpening") { dialogs.push(m.params.message); send("Page.handleJavaScriptDialog", { accept: true }); }
  });
}
const send = (method, params = {}) => new Promise(res => { const i = ++id; pending.set(i, res); ws.send(JSON.stringify({ id: i, method, params })); });
async function ev(expr) {
  const r = await send("Runtime.evaluate", { expression: expr, awaitPromise: true, returnByValue: true });
  if (r.result.exceptionDetails) throw new Error(JSON.stringify(r.result.exceptionDetails.exception?.description || r.result.exceptionDetails));
  return r.result.result.value;
}
async function until(expr, what, ms = 12000) {
  const t0 = Date.now();
  while (Date.now() - t0 < ms) { try { if (await ev(expr)) return true; } catch { /* page busy */ } await sleep(100); }
  ok(false, "timeout waiting for " + what); return false;
}
const shot = async name => { if (SHOTS) { const r = await send("Page.captureScreenshot", { format: "png" }); writeFileSync(join(SHOTS, name), Buffer.from(r.result.data, "base64")); } };
const get = path => ev(`fetch(${JSON.stringify(path)}).then(r => r.json())`);

try {
  await connect();
  await send("Page.enable"); await send("Runtime.enable");
  await send("Emulation.setEmulatedMedia", { features: [{ name: "prefers-color-scheme", value: "light" }] });
  const [cookie, ...value] = (process.env.COOKIE || "").split("=");
  if (cookie) await send("Network.setCookie", { name: cookie, value: value.join("="), url: BASE, httpOnly: true, sameSite: "Strict" });
  await send("Page.navigate", { url: BASE + "/" });
  await until(`document.querySelectorAll("#folders a").length > 0`, "page loaded");
  await ev(`document.body.classList.add("still")`);
  const st = await get("/api/state");
  const acct = st.accounts.find(a => a.folders.includes("INBOX")).id;
  let list = await get(`/api/list?a=${encodeURIComponent(acct)}&f=INBOX`);
  const unread = list.find(m => m.unread);
  if (list.length < 4 || !unread) throw new Error(`${acct} INBOX needs at least 4 mails, one unread`);
  const ref = m => `${acct} INBOX #${m.num}`;

  console.log("== Claude shows a mail: it stays unread");
  claude("ui", "open", ref(unread));
  await until(`document.querySelector("#reader h2")?.textContent === ${JSON.stringify(unread.subject || "(no subject)")}`, "the mail opens");
  ok(await ev(`!!document.querySelector(".banner.claude")`), "banner: opened by Claude, still unread");
  await sleep(1500);
  list = await get(`/api/list?a=${encodeURIComponent(acct)}&f=INBOX`);
  ok(list.find(m => m.key === unread.key).unread, "still unread on the server side");
  ok(await ev(`!!document.querySelector('.row.on.unread')`), "its row is still marked unread");
  await shot("claude-open.png");
  await ev(`document.querySelector(".banner.claude button").click()`);
  await until(`fetch("/api/list?a=${encodeURIComponent(acct)}&f=INBOX").then(r => r.json()).then(l => !l.find(m => m.key === ${JSON.stringify(unread.key)}).unread)`, "Mark read marks it read");

  console.log("== what is open, as Claude's hook reports it");
  const openNow = () => claude("current").trim();
  ok(openNow().startsWith(`Open in the Inkmate viewer now: mail "${acct} INBOX #`), "the open mail is named");
  await ev(`openFolder("", "Drafts")`);
  await sleep(800);
  ok(openNow().endsWith("no mail or draft"), "cleared after switching folder");
  await ev(`openFolder(${JSON.stringify(acct)}, "INBOX")`);

  console.log("== Claude shows the mails it picked");
  const [a, b] = list.slice(0, 2);
  claude("ui", "show", ref(a), ref(b), "--title", "Two picked by Claude");
  await until(`document.querySelector(".selhead b")?.textContent === "Two picked by Claude"`, "the selection is shown");
  ok(await ev(`document.querySelectorAll("#vspace .row").length === 2`), "exactly the two mails");
  ok(await ev(`[...document.querySelectorAll("#folders .acct")].some(e => e.textContent === "Claude")`), "listed under Claude in the left list");
  await shot("claude-selection.png");

  console.log("== a proposal: untick one, approve the other");
  claude("propose", "delete", ref(a), ref(b), "--reason", "Both are old notifications");
  await until(`!!document.querySelector(".propbar")`, "the approval bar");
  ok(await ev(`/Both are old notifications/.test(document.querySelector(".selhead .why").textContent)`), "Claude's reason shown");
  ok(await ev(`document.querySelector(".propbar .what").firstChild.textContent === "Move to the Trash 2 mails"`), "bar: 2 mails");
  ok((await get(`/api/list?a=${encodeURIComponent(acct)}&f=INBOX`)).length === list.length, "nothing deleted before approval");
  await ev(`document.querySelector(".row .tick").click()`);
  await until(`document.querySelector(".propbar .what")?.firstChild.textContent === "Move to the Trash 1 mail"`, "bar: 1 mail after untick");
  await shot("claude-proposal.png");
  await ev(`[...document.querySelectorAll(".propbar button")].find(x => /Approve/.test(x.textContent)).click()`);
  await until(`document.getElementById("dlg").open`, "confirmation dialog");
  ok(await ev(`/Move to the Trash 1 mail\\?/.test(document.querySelector("#dlg h3").textContent)`), "dialog names the count");
  await shot("claude-approve-dialog.png");
  await ev(`document.querySelector("#dlg button.go").click()`);
  await until(`/Approved/.test(document.querySelector(".selhead .st")?.textContent || "")`, "status: approved");
  const after = await get(`/api/list?a=${encodeURIComponent(acct)}&f=INBOX`);
  ok(after.some(m => m.key === a.key) && !after.some(m => m.key === b.key), "only the ticked mail is gone");
  ok(!(await ev(`!!document.querySelector(".propbar")`)), "no approval bar after the decision");
  ok(/approved/.test(claude("propose", "list")), "Claude sees the outcome (propose list)");

  console.log("== while you type, Claude's request waits for a click");
  await ev(`document.getElementById("search").focus()`);
  claude("ui", "folder", "Drafts");
  await until(`!!document.querySelector(".toast.act")`, "a Show toast instead of a jump");
  ok(await ev(`S.folder !== "Drafts"`), "the folder did not change under the cursor");
  await ev(`document.querySelector(".toast.act button").click()`);
  await until(`S.folder === "Drafts"`, "Show opens it");

  console.log("== a draft Claude writes opens in the editor");
  await ev(`document.getElementById("search").blur()`);
  await ev(`(async () => { await openFolder("*", "INBOX"); })()`);
  claude("draft", "--to", "someone@example.org", "--subject", "From Claude", "--text", "Hello from Claude", "--account", acct, "--name", "browser-claude", "--force");
  await until(`document.getElementById("d-text")?.value === "Hello from Claude"`, "the draft editor shows it");
  ok(await ev(`S.folder === "Drafts" && S.sel === "browser-claude.eml"`), "Drafts, with the new draft selected");
  await shot("claude-draft.png");

  console.log("== sorting the list (the menu left of Starred)");
  ok(await ev(`[...document.querySelectorAll("#sort option")].map(o => o.value).join() === "newest,oldest,name"`), "Drafts: only date and name");
  ok(await ev(`document.querySelector('#sort option[value="name"]').textContent === "To A–Z"`), "Drafts: To A–Z");
  await ev(`(async () => { await openFolder(${JSON.stringify(acct)}, "INBOX"); })()`);
  await until(`S.list.length > 1 && !!document.getElementById("sort")`, "the INBOX list with the sort menu");
  ok(await ev(`document.getElementById("sort").value === "newest"`), "Newest first by default");
  const pick = how => ev(`(() => { const s = document.getElementById("sort"); s.value = ${JSON.stringify(how)}; s.dispatchEvent(new Event("change")); })()`);
  const inOrder = test => ev(`S.list.every((m, i) => i === 0 || (${test})(S.list[i - 1], m))
    && document.querySelector("#vspace .row")?.dataset.key === S.list[0].key`);
  const checks = { newest: "(a, b) => a.ts >= b.ts", oldest: "(a, b) => a.ts <= b.ts",
    unread: "(a, b) => isUnread(a) || !isUnread(b)", starred: "(a, b) => a.starred || !b.starred",
    name: "(a, b) => !b.from.trim() || COLL.compare(a.from.trim(), b.from.trim()) <= 0" };
  for (const [how, test] of Object.entries(checks)) {
    await pick(how);
    ok(await inOrder(test), `${how}: rows in order, the first row drawn first`);
  }
  ok(await ev(`document.querySelector('#sort option[value="name"]').textContent === "From A–Z"`), "INBOX: From A–Z");
  await pick("starred");
  const target = await ev(`S.list.findLast(m => !m.starred)?.key || ""`);
  if (target) {
    const at = await ev(`S.list.findIndex(m => m.key === ${JSON.stringify(target)})`);
    await ev(`toggleStar(S.list.find(m => m.key === ${JSON.stringify(target)}))`);
    await until(`fetch("/api/list?a=${encodeURIComponent(acct)}&f=INBOX").then(r => r.json()).then(l => l.find(m => m.key === ${JSON.stringify(target)})?.starred)`, "starred on the server side");
    await ev(`loadList()`);
    ok(await ev(`S.list.findIndex(m => m.key === ${JSON.stringify(target)}) === ${at}`), "Starred first: a mail starred here keeps its place after a reload");
    await ev(`toggleStar(S.list.find(m => m.key === ${JSON.stringify(target)}))`);  // leave it as it was
    await until(`fetch("/api/list?a=${encodeURIComponent(acct)}&f=INBOX").then(r => r.json()).then(l => !l.find(m => m.key === ${JSON.stringify(target)})?.starred)`, "star removed again");
  }
  await send("Page.navigate", { url: BASE + "/" });
  await until(`document.querySelectorAll("#folders a").length > 0 && !!document.getElementById("sort")`, "page reloaded");
  ok(await ev(`document.getElementById("sort").value === "starred" && localStorage.getItem("sort") === "starred"`), "the choice survives a reload");
  await pick("newest");
  await shot("sort-menu.png");

  console.log("== the Claude terminal follows the palette and light/dark mode");
  const pal = (p, t) => ev(`(() => { localStorage.setItem("theme", ${JSON.stringify(t)}); applyTheme();
    $("palette").value = ${JSON.stringify(p)}; $("palette").dispatchEvent(new Event("change")); })()`);
  const stored = (base, accent) => `fetch("/api/term-theme").then(r => r.json()).then(t => t.base === "${base}" && t.overrides.claude === "${accent}")`;
  await pal("h", "light");
  await until(stored("light", "#9d2463"), "Claude Code's theme: light, the Plum accent");
  await pal("h", "dark");
  await until(stored("dark", "#ff8cc6"), "Claude Code's theme: dark, the Plum accent");
  ok(true, "the theme file follows palette and light/dark");
  // every palette, both modes: text and the fixed ANSI colours readable on the terminal background
  const worst = await ev(`(() => {
    const lum = h => [1, 3, 5].map(i => parseInt(h.slice(i, i + 2), 16) / 255).map(v => v <= .04045 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4)
      .reduce((s, v, i) => s + v * [.2126, .7152, .0722][i], 0);
    const cr = (a, b) => { const x = lum(a), y = lum(b); return (Math.max(x, y) + .05) / (Math.min(x, y) + .05); };
    const out = [], keep = [localStorage.getItem("theme"), localStorage.getItem("palette")];
    for (const p of [...document.querySelectorAll("#palette option")].map(o => o.value)) for (const t of ["light", "dark"]) {
      localStorage.setItem("theme", t); applyTheme(); localStorage.setItem("palette", p); applyPalette();
      const x = xtermTheme(termColors());
      out.push([p + "/" + t + " text", cr(x.foreground, x.background)]);
      for (const k of ["red", "green", "yellow", "magenta", "cyan"]) out.push([p + "/" + t + " " + k, cr(x[k], x.background)]);
    }
    localStorage.setItem("theme", keep[0] || "auto"); applyTheme(); localStorage.setItem("palette", keep[1] || "a"); applyPalette();
    return out.sort((a, b) => a[1] - b[1]).slice(0, 3);
  })()`);
  ok(worst[0][1] >= 3, `terminal colours readable in every palette (lowest contrast ${worst.map(([k, v]) => k + " " + v.toFixed(1)).join(", ")})`);
  // the open terminal changes colour at once (ttyd's window.term in the same-origin iframe), and keeps it on reconnect
  await ev(`setTerm(true)`);
  const tw = `document.querySelector("#term iframe")?.contentWindow`;
  await until(`!!${tw}?.term?.options`, "the terminal (ttyd) is loaded", 20000);
  const live = `${tw}.term.options.theme.background === termColors().bg && ${tw}.term.options.theme.blue === termColors().accent`;
  await pal("g", "dark");
  await until(live, "terminal: Terminal palette, dark");
  ok(await ev(`new URLSearchParams(${tw}.location.search).get("theme").includes(termColors().bg)`), "its URL carries the colours (for a reconnect)");
  await sleep(800); await shot("term-terminal-dark.png");
  await pal("h", "light");
  await until(live, "terminal: Plum palette, light");
  await sleep(800); await shot("term-plum-light.png");
  await ev(`setTerm(false)`);
} catch (e) {
  console.log("  FAIL  exception: " + e.message); fails++;
} finally {
  try { ws.close(); } catch { /* ignore */ }
  chrome.kill();
}
console.log(fails ? `BROWSER TEST FAILED (${fails})` : "BROWSER TEST PASSED");
process.exit(fails ? 1 : 0);
