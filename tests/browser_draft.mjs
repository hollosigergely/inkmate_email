// Browser test of the draft editor with headless Chrome over the DevTools protocol (node >= 22, google-chrome).
//   BASE=http://localhost:8046 DRAFT=e2e-edit.eml CLAUDE_CMD='...{TEXT}...' node tests/browser_draft.mjs
// COOKIE: the session cookie, name=value (tests/setup_and_login.py prints one), the viewer needs a session.
// The draft must exist (made by `inkmate draft`, body text "Claude v1") and files/ should hold at least one file.
// CLAUDE_CMD simulates Claude: a shell command that runs `inkmate draft --update drafts/$DRAFT --text {TEXT}`
// wherever Claude runs ({TEXT} is replaced by the shell-quoted new text). The test never presses a real send:
// the only Send click is on a draft that changed (the server refuses it with 409 before anything is sent).
import { execSync, spawn } from "node:child_process";
import { mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const BASE = process.env.BASE, DRAFT = process.env.DRAFT || "e2e-edit.eml", CMD = process.env.CLAUDE_CMD;
const SHOTS = process.env.SHOTS || "";  // folder for screenshots (optional)
if (!BASE || !CMD) { console.error("BASE and CLAUDE_CMD are required"); process.exit(2); }
const sleep = ms => new Promise(r => setTimeout(r, ms));
let fails = 0;
const ok = (c, m) => { console.log(`  ${c ? "ok  " : "FAIL"}  ${m}`); if (!c) fails++; };
const claude = text => execSync(CMD.replace("{TEXT}", "'" + text.replace(/'/g, "'\\''") + "'"), { stdio: ["ignore", "pipe", "pipe"], shell: "/bin/bash" });

const port = 9300 + Math.floor(Math.random() * 500);
const prof = mkdtempSync(join(tmpdir(), "chrome-draft-"));
const chrome = spawn("google-chrome", ["--headless=new", "--no-sandbox", "--disable-gpu", `--remote-debugging-port=${port}`,
  `--user-data-dir=${prof}`, "--window-size=1500,950", "about:blank"], { stdio: "ignore" });
let ws, id = 0; const pending = new Map(); let dialogs = [];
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
    if (m.method === "Page.javascriptDialogOpening") {
      dialogs.push(m.params.message); send("Page.handleJavaScriptDialog", { accept: true });
    }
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
const type = async (sel, text) => {  // real input events, like typing
  await ev(`(() => { const e = document.querySelector(${JSON.stringify(sel)}); e.focus(); e.setSelectionRange(e.value.length, e.value.length); })()`);
  await send("Input.insertText", { text });
};
const val = sel => ev(`document.querySelector(${JSON.stringify(sel)}).value`);
const disk = async () => ev(`fetch("/api/msg?a=&f=Drafts&k=${DRAFT}").then(r => r.json())`);
const shot = async name => { if (SHOTS) { const r = await send("Page.captureScreenshot", { format: "png" }); writeFileSync(join(SHOTS, name), Buffer.from(r.result.data, "base64")); } };
const state = () => ev(`document.getElementById("dstate")?.textContent`);
const sendDisabled = () => ev(`document.querySelector("button.send")?.disabled`);

try {
  await connect();
  await send("Page.enable"); await send("Runtime.enable");
  await send("Emulation.setEmulatedMedia", { features: [{ name: "prefers-color-scheme", value: "light" }] });
  const [cookie, ...value] = (process.env.COOKIE || "").split("=");
  if (cookie) await send("Network.setCookie", { name: cookie, value: value.join("="), url: BASE, httpOnly: true, sameSite: "Strict" });
  await send("Page.navigate", { url: BASE + "/" });
  await until(`document.querySelectorAll("#folders a").length > 0`, "page loaded");
  await ev(`localStorage.setItem("bg","off"); document.body.classList.add("still"); [...document.querySelectorAll("#folders a")].find(a => a.textContent.startsWith("Drafts")).click()`);
  await until(`document.querySelector('.row[data-key="${DRAFT}"]')`, "draft in the list");
  await ev(`document.querySelector('.row[data-key="${DRAFT}"]').click()`);
  await until(`document.getElementById("d-text")?.value`, "editor shown");
  console.log("== layout and loading");
  ok((await val("#d-text")) === "Claude v1", "body field holds the draft's own text");
  ok(!!(await val("#d-to")) && !!(await val("#d-subject")), "To and Subject fields filled");
  ok(await ev(`!!document.querySelector(".apbar .big") && /Sending account/.test(document.querySelector(".apbar .big").textContent)`), "approval bar shows the sending account");
  ok(await ev(`(() => { const r = document.getElementById("reader").getBoundingClientRect(), b = document.querySelector(".apbar").getBoundingClientRect(); return Math.abs(b.bottom - (r.bottom - 10)) < 3; })()`), "approval bar sits at the bottom of the reader");
  ok(await ev(`!document.querySelector(".apbar details").open && /SHA-256/.test(document.querySelector(".apbar details").textContent)`), "hashes folded into Details");
  ok(!(await sendDisabled()), "Approve & send enabled for a saved draft");
  await shot("draft-light-wide.png");
  await send("Emulation.setEmulatedMedia", { features: [{ name: "prefers-color-scheme", value: "dark" }] });
  await sleep(300); await shot("draft-dark-wide.png");
  await send("Emulation.setDeviceMetricsOverride", { width: 1000, height: 800, deviceScaleFactor: 1, mobile: false });
  await sleep(300); await shot("draft-dark-narrow.png");
  await send("Emulation.setEmulatedMedia", { features: [{ name: "prefers-color-scheme", value: "light" }] });
  await sleep(300); await shot("draft-light-narrow.png");
  await send("Emulation.clearDeviceMetricsOverride");

  console.log("== sending account (From)");
  const acct0 = (await disk()).check.account;
  ok((await val("#d-from")) === acct0 && !(await ev(`document.getElementById("d-from").disabled`)), "From selector shows the draft's account");
  const other = await ev(`[...document.getElementById("d-from").options].map(o => o.value).find(v => v && v !== ${JSON.stringify(acct0)}) || ""`);
  if (other) {  // only with two or more accounts
    await ev(`(() => { const s = document.getElementById("d-from"); s.value = ${JSON.stringify(other)}; s.dispatchEvent(new Event("change")); })()`);
    await until(`document.getElementById("dstate").textContent === "Saved" && document.querySelector(".apbar .big").textContent.includes(${JSON.stringify(other)})`, "account switch saved");
    let m = await disk(); ok(m.check.account === other && m.edit.account === other, `switched to ${other}: draft and approval bar`);
    ok((await val("#d-text")) === "Claude v1", "body text kept");
    await ev(`(() => { const s = document.getElementById("d-from"); s.value = ${JSON.stringify(acct0)}; s.dispatchEvent(new Event("change")); })()`);
    await until(`document.getElementById("dstate").textContent === "Saved" && document.querySelector(".apbar .big").textContent.includes(${JSON.stringify(acct0)})`, "switch back saved");
    m = await disk(); ok(m.check.account === acct0, "switched back");
    await shot("draft-from.png");
  } else console.log("  (one account: switching not tested)");

  console.log("== autosave");
  await type("#d-text", " plus **my** typing\n- a\n- b");
  ok((await state()) === "Not saved" && (await sendDisabled()), "right after typing: 'Not saved' and send disabled");
  await until(`document.getElementById("dstate").textContent === "Saved"`, "autosave");
  ok(!(await sendDisabled()), "send enabled again after the save");
  let m = await disk();
  ok(m.edit.text === "Claude v1 plus **my** typing\n- a\n- b", "draft file holds the typed text");
  ok(await ev(`fetch(document.querySelector(".dprev iframe").src).then(r => r.text()).then(t => t.includes("<strong>my</strong>") && t.includes("<li"))`), "preview iframe shows the rendered result (bold, list)");
  ok(await ev(`document.activeElement.id === "d-text"`), "focus stayed in the body field during autosave");
  // typing continues while a save is in flight: nothing is lost and the cursor does not jump
  await ev(`SAVE_DELAY = 200`);
  await type("#d-text", " X");
  await sleep(230);
  await send("Input.insertText", { text: "Y" });  // typed while the save request is (probably) in flight
  await until(`document.getElementById("dstate").textContent === "Saved"`, "second autosave");
  ok((await val("#d-text")).endsWith(" XY"), "typing during a save is kept");
  m = await disk(); ok(m.edit.text.endsWith(" XY"), "and also saved in the end");
  ok(await ev(`document.activeElement.id === "d-text" && document.activeElement.selectionStart === document.activeElement.value.length`), "cursor still at the end");
  await ev(`SAVE_DELAY = 1000`);
  await type("#d-subject", " (edited)");
  await until(`document.getElementById("dstate").textContent === "Saved"`, "subject autosave");
  m = await disk(); ok(m.edit.subject.endsWith("(edited)") && m.check.subject.endsWith("(edited)"), "subject saved and shown in the approval bar");
  ok(await ev(`document.querySelector(".apbar .info").textContent.includes("(edited)")`), "approval bar updated after the save");
  await ev(`document.getElementById("add-cc").click()`);  // the Cc line is hidden until asked for
  await type("#d-cc", "cc.person@example.org");
  await until(`document.getElementById("dstate").textContent === "Saved"`, "cc autosave");
  m = await disk(); ok(m.check.cc.includes("cc.person@example.org"), "Cc saved");
  await ev(`document.getElementById("d-to").value = "not an address"; document.getElementById("d-to").dispatchEvent(new Event("input"))`);
  await until(`/Not saved: /.test(document.getElementById("dstate").textContent)`, "error shown for a bad address");
  ok(await sendDisabled(), "send stays disabled while the draft is not saved");
  await ev(`document.getElementById("d-to").value = "bob@example.org"; document.getElementById("d-to").dispatchEvent(new Event("input"))`);
  await until(`document.getElementById("dstate").textContent === "Saved"`, "recovered");

  console.log("== attachments");
  const nFiles = await ev(`document.querySelectorAll(".achips select option").length`);
  ok(nFiles >= 2, "file picker lists files/");
  await ev(`(() => { const s = document.querySelector(".achips select"); s.value = s.options[1].value; s.dispatchEvent(new Event("change")); })()`);
  await until(`document.getElementById("dstate").textContent === "Saved"`, "attachment saved");
  m = await disk(); ok(m.check.attachments.length === 1, "attachment added from files/ and in the draft");
  ok(await ev(`document.querySelectorAll(".achip").length === 1`), "chip shown");
  await ev(`document.querySelector(".achip button").click()`);
  await until(`document.getElementById("dstate").textContent === "Saved"`, "attachment removal saved");
  m = await disk(); ok(m.check.attachments.length === 0, "attachment removed again");
  ok(await ev(`!!document.querySelector(".achips .attbtn")`), "'Attach file…' button shown");
  await ev(`attachToDraft([new File(["temp file body"], "temp note.txt", { type: "text/plain" })])`);
  await until(`document.querySelectorAll(".achip").length === 1 && document.getElementById("dstate").textContent === "Saved"`, "temporary attachment saved");
  m = await disk(); ok(m.check.attachments.length === 1 && m.check.attachments[0].name === "temp note.txt", "file from the computer attached to the draft");
  ok(m.edit.attach[0].path.startsWith("drafts/"), "stored with the draft, not in files/");
  ok(!(await ev(`S.state.files.some(f => f.name === "temp note.txt")`)), "files/ does not list it");
  await ev(`document.querySelector(".achip button").click()`);
  await until(`document.getElementById("dstate").textContent === "Saved"`, "temporary attachment removal saved");
  m = await disk(); ok(m.check.attachments.length === 0, "temporary attachment removed again");

  console.log("== Claude changes the draft, no unsaved typing here");
  claude("Claude v2");
  ok(await until(`document.getElementById("d-text").value === "Claude v2"`, "new version shown", 15000), "page shows Claude's new version by itself");
  ok(!(await ev(`!!document.querySelector(".banner.conflict")`)), "no question asked");

  console.log("== Claude changes the draft while I have unsaved typing");
  await ev(`SAVE_DELAY = 600000`);
  await type("#d-text", " MINE");
  claude("Claude v3");
  ok(await until(`!!document.querySelector(".banner.conflict")`, "conflict banner", 15000), "'Claude changed this draft' question appears");
  ok(/Use Claude's version, or keep yours/.test(await ev(`document.querySelector(".banner.conflict").textContent`)), "text of the question");
  ok((await val("#d-text")) === "Claude v2 MINE", "my typing is still there (not overwritten)");
  ok(await sendDisabled(), "send disabled during the conflict");
  await shot("draft-conflict.png");
  await ev(`[...document.querySelectorAll(".banner.conflict button")].find(b => /Claude/.test(b.textContent)).click()`);
  await until(`document.getElementById("d-text").value === "Claude v3"`, "Claude's version loaded");
  ok(!(await ev(`!!document.querySelector(".banner.conflict")`)) && !(await sendDisabled()), "use Claude's: local edit discarded, send enabled");

  console.log("== keep mine");
  await type("#d-text", " MINE2");
  claude("Claude v4");
  await until(`!!document.querySelector(".banner.conflict")`, "conflict banner again", 15000);
  await ev(`SAVE_DELAY = 1000`);
  await ev(`[...document.querySelectorAll(".banner.conflict button")].find(b => /mine/i.test(b.textContent)).click()`);
  await until(`document.getElementById("dstate").textContent === "Saved" && !document.querySelector(".banner.conflict")`, "kept mine and saved");
  m = await disk(); ok(m.edit.text === "Claude v3 MINE2", "keep mine: my text overwrote Claude's v4 on disk");

  console.log("== a save refused with 409 (the page has not noticed Claude's change yet)");
  await ev(`SAVE_DELAY = 600000`);
  claude("Claude v5");
  await type("#d-text", " late");
  await ev(`save()`);
  await until(`!!document.querySelector(".banner.conflict")`, "conflict banner after 409", 15000);
  ok(true, "409 on save leads to the question");
  m = await disk(); ok(m.edit.text === "Claude v5", "Claude's file untouched by the refused save");
  await ev(`[...document.querySelectorAll(".banner.conflict button")].find(b => /Claude/.test(b.textContent)).click()`);
  await until(`document.getElementById("d-text").value === "Claude v5"`, "claude's version");
  await ev(`SAVE_DELAY = 1000`);

  console.log("== send dialog snapshot still guards a stale draft (no send happens)");
  await ev(`document.querySelector("button.send").click()`);
  await until(`document.getElementById("dlg").open`, "send dialog");
  claude("Claude v6");
  ok(await until(`!!document.querySelector(".banner.stale")`, "stale banner", 15000), "dialog open + changed on disk: marked stale");
  ok(await ev(`document.getElementById("dlg").open`), "dialog keeps its snapshot");
  await ev(`document.getElementById("gosend").click()`);
  await until(`!document.getElementById("dlg").open`, "dialog closed");
  await sleep(500);
  ok(dialogs.some(d => /Not sent/.test(d)), "server refused the stale send (409)");
  ok((await disk()).edit.text === "Claude v6", "draft still there and unsent");

  console.log("== leaving a draft with unsaved typing saves it first");
  await ev(`document.querySelector('.row[data-key="${DRAFT}"]').click()`);
  await until(`document.getElementById("d-text")?.value === "Claude v6"`, "reloaded");
  await type("#d-text", " bye");
  await ev(`[...document.querySelectorAll("#folders a")].find(a => a.textContent.startsWith("Uploaded")).click()`);
  await sleep(1200);
  ok((await ev(`fetch("/api/msg?a=&f=Drafts&k=${DRAFT}").then(r => r.json())`)).edit.text === "Claude v6 bye", "typing saved when switching folder");
} catch (e) {
  console.log("  FAIL  exception: " + e.message); fails++;
} finally {
  try { ws.close(); } catch { /* ignore */ }
  chrome.kill();
}
console.log(fails ? `BROWSER TEST FAILED (${fails})` : "BROWSER TEST PASSED");
process.exit(fails ? 1 : 0);
