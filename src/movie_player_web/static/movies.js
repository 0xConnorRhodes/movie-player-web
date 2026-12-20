"use strict";
/* Movies web app: the web half of the Android Movie Player.
   State comes from /api/state: the video library scanned from disk
   (the phone's file sync folder) plus every media-playback_history
   doc, keyed by relpath, that Android Movie Player and mpv also write.
   Home: one search box over the whole library, then Continue Watching,
   Recents, and the library's top-level folders as rows. A folder page
   (hash #/folder/<rel>) lists that folder's subfolders and the videos
   directly in it, never the videos deeper down, with a breadcrumb
   (every ancestor up to Movies is a link) and a back arrow up one
   level.
   Player: resumes from the doc and plays, writes position/speed/
   finished every 5 s and on pause/seek/finish (snapshots on seek and
   pause), speed per file, Previous Positions from the doc snapshots,
   Up Next in folder order. Clip mode cuts server-side by stream copy
   into the source's Clips folder. Rename, delete and bulk delete act
   on the server files behind a confirmation that names them. */

const video = document.getElementById("video");
const appEl = document.getElementById("app");
const $ = (s, r) => (r || document).querySelector(s);
const $$ = (s, r) => Array.from((r || document).querySelectorAll(s));
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const enc = encodeURIComponent;

// Android PositionStore thresholds: below this a position is not a
// resume point; within this of the end the video counts as played out.
const RESUME_MIN_MS = 1000;
const ENDED_TOLERANCE_MS = 5000;
// Settled sync contract: while playing, write every 5 seconds.
const WRITE_INTERVAL_MS = 5000;
// Android PlayerConfig playback range (1x-2x) in quarter steps.
const SPEEDS = [1, 1.25, 1.5, 1.75, 2];
const KIND_LABEL = { seek: "Seek", pause: "Pause", stop: "Stop" };

function fmt(ms) {
  ms = Math.max(0, Math.round(ms || 0));
  const s = Math.floor(ms / 1000);
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), ss = s % 60;
  return (h ? h + ":" + String(m).padStart(2, "0") : m) + ":" + String(ss).padStart(2, "0");
}
function tsMs(iso) { const t = Date.parse(iso); return Number.isNaN(t) ? 0 : t; }
function relTime(iso) {
  const t = tsMs(iso); if (!t) return "";
  const d = Date.now() - t;
  if (d < 60e3) return "just now";
  if (d < 3600e3) return Math.floor(d / 60e3) + "m ago";
  if (d < 86400e3) return Math.floor(d / 3600e3) + "h ago";
  if (d < 30 * 86400e3) return Math.floor(d / 86400e3) + "d ago";
  return new Date(t).toLocaleDateString();
}
let toastTimer = null;
function toast(msg) {
  const t = $("#toast"); t.textContent = msg; t.classList.remove("hidden");
  clearTimeout(toastTimer); toastTimer = setTimeout(() => t.classList.add("hidden"), 3200);
}
async function post(path, body, keepalive) {
  const r = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}), keepalive: !!keepalive });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.error || path + " " + r.status);
  return data;
}

/* --- state ---------------------------------------------------------------- */

const S = { movies: [], byPath: new Map(), folders: [], history: {}, loaded: false, probing: 0, pending: 0, historyError: null };
const sel = new Set();        // checked relpaths (bulk actions)
// seekTarget: the time of the last seek this code requested (resume,
// preview, a clip handle). The seeked event that lands on it is ours and
// writes nothing; any other completed seek is the user's (native seek
// bar, Previous Positions) and is written. A boolean flag cannot tell
// them apart once a drag completes two seeks.
const P = { rel: null, timer: null, seekTimer: null, seekTarget: null, autoplay: false, suppress: false, clip: null };
let route = { name: "home", q: "" };
let pollTimer = null;
let dialogs = 0;
// The caret position to restore in the search box after a search typed
// on a folder or player page navigates home (see bindHeader).
let searchCaret = null;

function titleOf(m) { const i = m.file.lastIndexOf("."); return i > 0 ? m.file.slice(0, i) : m.file; }
function durationOf(m) { const h = S.history[m.relpath]; return m.durationMs || (h && h.durationMs) || 0; }
function isFinished(h, m) {
  if (!h) return false;
  if (h.finished) return true;
  const d = durationOf(m);
  return !!(d && h.positionMs >= d - ENDED_TOLERANCE_MS);
}
function isWatching(h, m) { return !!h && !isFinished(h, m) && h.positionMs > RESUME_MIN_MS; }
function progressPct(h, m) { const d = durationOf(m); return d ? Math.min(100, (h.positionMs / d) * 100) : 0; }
function byUpdated(a, b) { return tsMs((S.history[b.relpath] || {}).updatedAt) - tsMs((S.history[a.relpath] || {}).updatedAt); }

function findFolder(rel) {
  const walk = (f) => f.relpath === rel ? f : (f.subfolders || []).map(walk).find(Boolean) || null;
  return S.folders.map(walk).find(Boolean) || null;
}
/* AutoplayNext.resolveNext: the video after `rel` in its folder's
   displayed order; videos only, never across folders, no wrap. Only
   web-playable videos can follow here. */
function nextInFolder(rel) {
  const f = findFolder(rel.includes("/") ? rel.slice(0, rel.lastIndexOf("/")) : "");
  if (!f) return null;
  const i = f.files.indexOf(rel);
  if (i < 0) return null;
  for (const r of f.files.slice(i + 1)) { const m = S.byPath.get(r); if (m && m.playable) return m; }
  return null;
}

/* --- routing and header --------------------------------------------------- */

function parseRoute() {
  const h = location.hash.replace(/^#\/?/, "");
  const [path, qs] = h.split("?");
  const q = new URLSearchParams(qs || "").get("q") || "";
  if (path.startsWith("play/")) return { name: "play", rel: decodeURIComponent(path.slice(5)), q };
  if (path.startsWith("folder/")) return { name: "folder", rel: decodeURIComponent(path.slice(7)), q };
  return { name: "home", q };
}
// `back` is true on the player page (the browser history: the list the
// video was opened from) or the hash of the parent folder on a folder
// page (up one level, whatever the browser history holds).
function header(back) {
  const up = typeof back === "string" ? ` data-up="${esc(back)}"` : "";
  return `<div class="topbar">${back ? `<button class="icon-btn" id="back" aria-label="Back"${up}>&#8592;</button>` : ""}<h1>Movies</h1><input id="search" type="search" placeholder="Search all videos" value="${esc(route.q)}" autocomplete="off"></div>`;
}
function bindHeader() {
  $("#back")?.addEventListener("click", (ev) => {
    const up = ev.currentTarget.dataset.up;
    if (up) location.hash = up;
    else if (history.length > 1) history.back();
    else location.hash = "#/";
  });
  const s = $("#search");
  if (!s) return;
  s.addEventListener("input", () => {
    route.q = s.value;
    const hash = "#/" + (s.value ? "?q=" + enc(s.value) : "");
    if (route.name === "home") {
      history.replaceState(null, "", hash);
      const body = $("#home-body");
      if (body) renderHomeBody(body);
    } else {
      // The search is over the whole library, so from a folder or player
      // page it goes to the home results; the caret stays in the box.
      searchCaret = s.selectionStart;
      location.hash = hash;
    }
  });
  if (searchCaret != null) { s.focus(); s.setSelectionRange(searchCaret, searchCaret); searchCaret = null; }
}

function render() {
  route = parseRoute();
  if (!S.loaded) { appEl.innerHTML = header(false) + '<p class="empty">Loading</p>'; return; }
  if (route.name === "play") renderPlayer();
  else if (route.name === "folder") renderFolder();
  else renderHome();
}

/* --- lists ---------------------------------------------------------------- */

function sec(title, n) { return `<h2 class="sec">${esc(title)} <span class="cnt">${n}</span></h2>`; }

function rowSub(m, h) {
  const fin = isFinished(h, m), w = isWatching(h, m);
  let out = "";
  if (!m.playable) out += '<span class="badge np">Not playable on web</span>';
  if (fin) out += '<span class="badge fin">Finished</span>';
  if (w) out += `<div class="bar"><i style="width:${progressPct(h, m).toFixed(1)}%"></i></div><span>${fmt(h.positionMs)}</span>`;
  return out;
}

function thumbSrc(rel) { return "api/thumb?path=" + enc(rel); }

// Thumbnails are generated on demand (ffmpeg, two at a time); a 404 means
// "not ready yet", so the row retries for a while before giving up. The
// blank pixel keeps the browser's broken-image icon out of the row.
const BLANK_IMG = "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEKAAEALAAAAAABAAEAAAICTAEAOw==";
function thumbErr(img) {
  const n = parseInt(img.dataset.tries || "0", 10);
  const base = (img.dataset.src || img.getAttribute("src")).replace(/&r=\d+/, "");
  img.dataset.src = base;
  img.src = BLANK_IMG;
  if (n >= 40) { img.classList.add("noimg"); return; }
  img.dataset.tries = String(n + 1);
  setTimeout(() => { if (img.isConnected) img.src = base + "&r=" + Date.now(); }, 3000);
}
window.thumbErr = thumbErr;

function rowHtml(m) {
  const h = S.history[m.relpath];
  const fin = isFinished(h, m);
  const dur = durationOf(m);
  return `<div class="row${fin ? " dim" : ""}${m.playable ? "" : " np"}" data-rel="${esc(m.relpath)}">
    <input type="checkbox" class="sel" data-act="sel"${sel.has(m.relpath) ? " checked" : ""} aria-label="Select ${esc(titleOf(m))}">
    <img class="thumb" loading="lazy" src="${thumbSrc(m.relpath)}" onerror="thumbErr(this)" alt="">
    <div class="row-text" data-act="open"><div class="row-title">${esc(titleOf(m))}</div><div class="row-sub">${rowSub(m, h)}</div></div>
    <span class="dur">${dur ? fmt(dur) : ""}</span>
    <button class="icon-btn" data-act="menu" aria-label="Options">&#8942;</button>
  </div>`;
}

// A folder row names the folder and says what is in it: the video count
// is the whole subtree (the scan's count), subfolders are the direct
// ones. Videos sitting loose in the library root hang off a nameless
// folder entry listed last, shown as "Loose files" so they stay
// reachable without putting every one of them on the home page.
function countLabel(f) {
  const n = f.count || 0, subs = (f.subfolders || []).length;
  const out = [];
  if (n) out.push(n + " video" + (n === 1 ? "" : "s"));
  if (subs) out.push(subs + " subfolder" + (subs === 1 ? "" : "s"));
  return out.length ? out.join(", ") : "empty";
}
function folderName(f) { return f.name || "Loose files"; }
function folderHash(rel) { return "#/folder/" + enc(rel); }
function parentHash(f) {
  const i = f.relpath.lastIndexOf("/");
  return i < 0 ? "#/" : folderHash(f.relpath.slice(0, i));
}
function folderRow(f) {
  const empty = !f.count && !(f.subfolders || []).length;
  return `<a class="frow${empty ? " is-empty" : ""}" href="${folderHash(f.relpath)}"><span class="fi">&#128193;</span><span class="fn">${esc(folderName(f))}</span><span class="fc">${countLabel(f)}</span><span class="fc">&#8250;</span></a>`;
}
// Breadcrumb, e.g. Movies / Show / Season 1: every ancestor is a link
// back up to that folder (Movies is the home page's folder list), the
// current folder is plain text followed by its counts.
function crumbs(f) {
  let html = '<nav class="crumbs" aria-label="Breadcrumb"><a href="#/">Movies</a>';
  const parts = f.relpath.split("/");
  let rel = "";
  for (const part of parts.slice(0, -1)) {
    rel = rel ? rel + "/" + part : part;
    html += `<span class="sep">&#8250;</span><a href="${folderHash(rel)}">${esc(part)}</a>`;
  }
  html += `<span class="sep">&#8250;</span><span class="cur">${esc(folderName(f))}</span><span class="cnt">${countLabel(f)}</span></nav>`;
  return html;
}

function folderBody(f) {
  let html = "";
  for (const s of f.subfolders) html += folderRow(s);
  html += f.files.map((r) => S.byPath.get(r)).filter(Boolean).map(rowHtml).join("");
  if (!f.files.length && !f.subfolders.length) html += '<p class="empty">Empty folder</p>';
  return html;
}

function renderHome() {
  appEl.innerHTML = header(false) + '<div id="home-body"></div>';
  renderHomeBody($("#home-body"));
  bindHeader();
  updateBulk();
}

function renderHomeBody(body) {
  const q = route.q.trim().toLowerCase();
  if (q) {
    const list = S.movies.filter((m) => m.relpath.toLowerCase().includes(q));
    body.innerHTML = sec("Results", list.length) + (list.length
      ? list.map(rowHtml).join("")
      : `<p class="empty">No videos match "${esc(route.q.trim())}".</p>`);
  } else {
    const watching = S.movies.filter((m) => isWatching(S.history[m.relpath], m)).sort(byUpdated);
    const recents = S.movies.filter((m) => S.history[m.relpath] && !isFinished(S.history[m.relpath], m)).sort(byUpdated).slice(0, 12);
    let html = "";
    if (S.historyError) html += `<p class="note\">Playback history unavailable: ${esc(S.historyError)}</p>`;
    html += sec("Continue Watching", watching.length) + (watching.length ? watching.map(rowHtml).join("") : '<p class="empty">Nothing in progress.</p>');
    html += sec("Recents", recents.length) + (recents.length ? recents.map(rowHtml).join("") : '<p class="empty">Nothing watched yet.</p>');
    // The library's top-level folders only: each opens its own page.
    html += sec("Folders", S.folders.length) + (S.folders.length ? S.folders.map(folderRow).join("") : '<p class="empty">No folders in the library.</p>');
    if (S.probing > 0) html += `<p class="note">Probing durations: ${S.probing} left</p>`;
    body.innerHTML = html;
  }
  bindList(body);
}

function renderFolder() {
  const f = findFolder(route.rel);
  if (!f) { appEl.innerHTML = header("#/") + '<p class="empty">Folder not found.</p>'; bindHeader(); updateBulk(); return; }
  appEl.innerHTML = header(parentHash(f)) + crumbs(f) + folderBody(f);
  bindHeader(); bindList(appEl); updateBulk();
}

function bindList(root) {
  closeMenu();
  for (const row of $$(".row", root)) {
    const rel = row.dataset.rel, m = S.byPath.get(rel);
    if (!m) continue;
    row.querySelector('[data-act="sel"]').addEventListener("change", (e) => {
      if (e.target.checked) sel.add(rel); else sel.delete(rel);
      updateBulk();
    });
    row.querySelector('[data-act="open"]').addEventListener("click", () => openFromList(m));
    row.querySelector('[data-act="menu"]').addEventListener("click", (e) => { e.stopPropagation(); toggleMenu(row, m); });
  }
}

function openFromList(m) {
  if (!m.playable) { toast("Not playable on web"); return; }
  location.hash = "#/play/" + enc(m.relpath);
}

/* --- row menu ------------------------------------------------------------- */

let menuEl = null, menuDismiss = null;
function closeMenu() {
  if (!menuEl) return;
  menuEl.remove(); menuEl = null;
  document.removeEventListener("pointerdown", menuDismiss, true);
}
function toggleMenu(row, m) {
  if (menuEl && menuEl.parentElement === row) { closeMenu(); return; }
  closeMenu();
  menuEl = document.createElement("div");
  menuEl.className = "menu";
  menuEl.innerHTML = (m.playable ? '<button data-m="play">Play</button>' : '<button disabled>Not playable on web</button>')
    + '<button data-m="rename">Rename</button><button data-m="delete" class="danger">Delete</button>';
  row.append(menuEl);
  menuEl.querySelector('[data-m="play"]')?.addEventListener("click", () => { closeMenu(); openFromList(m); });
  menuEl.querySelector('[data-m="rename"]').addEventListener("click", () => { closeMenu(); openRenameDialog([m.relpath]); });
  menuEl.querySelector('[data-m="delete"]').addEventListener("click", () => { closeMenu(); openDeleteDialog([m.relpath]); });
  menuDismiss = (ev) => { if (menuEl && !menuEl.contains(ev.target)) closeMenu(); };
  setTimeout(() => document.addEventListener("pointerdown", menuDismiss, true), 0);
}

/* --- bulk selection bar ---------------------------------------------------- */

function updateBulk() {
  const n = sel.size;
  $("#bulk").classList.toggle("hidden", n === 0);
  $("#bulk-n").textContent = n === 1 ? "1 selected" : n + " selected";
  // Rename works on one file only.
  $("#bulk-rename").disabled = n !== 1;
}
$("#bulk-cancel").addEventListener("click", () => { sel.clear(); render(); });
$("#bulk-rename").addEventListener("click", () => { if (sel.size === 1) openRenameDialog(Array.from(sel)); });
$("#bulk-delete").addEventListener("click", () => { if (sel.size) openDeleteDialog(Array.from(sel)); });

/* --- dialogs -------------------------------------------------------------- */

function openDialog(html) {
  const ov = document.createElement("div");
  ov.className = "overlay";
  ov.innerHTML = `<div class="dialog">${html}</div>`;
  document.body.append(ov);
  dialogs++;
  const close = () => { ov.remove(); dialogs = Math.max(0, dialogs - 1); };
  ov.addEventListener("pointerdown", (ev) => { if (ev.target === ov) close(); });
  return { ov, close };
}

function openRenameDialog(rels) {
  const rel = rels[0], m = S.byPath.get(rel);
  if (!m) return;
  const dot = m.file.lastIndexOf(".");
  const base = dot > 0 ? m.file.slice(0, dot) : m.file;
  const ext = dot > 0 ? m.file.slice(dot) : "";
  const d = openDialog(`<h3>Rename</h3>
    <div class="name-row"><input type="text" id="rn-name" value="${esc(base)}" maxlength="200" spellcheck="false"><span class="ext">${esc(ext)}</span></div>
    <div class="err" id="rn-err"></div>
    <div class="dlg-actions"><button class="btn" id="rn-cancel">Cancel</button><button class="btn pri" id="rn-ok">Rename</button></div>`);
  const input = $("#rn-name", d.ov), err = $("#rn-err", d.ov), ok = $("#rn-ok", d.ov);
  input.focus(); input.select();
  const check = () => {
    const v = input.value.trim();
    let e = "";
    if (!v) e = "Name cannot be empty";
    else if (v.includes("/") || v.includes("\\")) e = "A name cannot contain '/'";
    else if (v.startsWith(".")) e = "Name cannot start with '.'";
    err.textContent = e; ok.disabled = !!e;
    return !e;
  };
  input.addEventListener("input", check);
  check();
  $("#rn-cancel", d.ov).addEventListener("click", d.close);
  const submit = async () => {
    if (!check()) return;
    ok.disabled = true;
    try {
      const r = await post("api/rename", { relpath: rel, name: input.value.trim() + ext });
      toast("Renamed to " + r.name);
      d.close(); sel.clear();
      await refresh(); render();
    } catch (e) { err.textContent = e.message; ok.disabled = false; }
  };
  ok.addEventListener("click", submit);
  input.addEventListener("keydown", (ev) => { if (ev.key === "Enter") submit(); });
}

function openDeleteDialog(rels) {
  const names = rels.map((r) => (S.byPath.get(r) || {}).file || r);
  const one = rels.length === 1;
  const d = openDialog(`<h3>${one ? "Delete this file?" : "Delete " + rels.length + " files?"}</h3>
    <div class="file-list">${names.map((n) => `<div>${esc(n)}</div>`).join("")}</div>
    <p class="warn">This permanently deletes ${one ? "the file" : "these files"} from the server and, through sync, from your phone.</p>
    <div class="err" id="del-err"></div>
    <div class="dlg-actions"><button class="btn" id="del-cancel">Cancel</button><button class="btn danger" id="del-ok">Delete</button></div>`);
  $("#del-cancel", d.ov).addEventListener("click", d.close);
  $("#del-ok", d.ov).addEventListener("click", async () => {
    $("#del-ok", d.ov).disabled = true;
    try {
      const r = await post("api/delete", { relpaths: rels });
      toast("Deleted " + r.deleted.length + (r.deleted.length === 1 ? " file" : " files"));
      d.close(); sel.clear();
      if (route.name === "folder" && !findFolder(route.rel)) location.hash = "#/";
      await refresh(); render();
    } catch (e) { $("#del-err", d.ov).textContent = e.message; $("#del-ok", d.ov).disabled = false; }
  });
}

/* --- playback ------------------------------------------------------------- */

function stopTimer() { clearInterval(P.timer); P.timer = null; }
function startTimer() {
  stopTimer();
  P.timer = setInterval(() => {
    if (P.rel && !video.paused && !video.ended && video.readyState >= 2 && !(P.clip && P.clip.previewing)) writeProgress();
  }, WRITE_INTERVAL_MS);
}

function validSpeed(s) { return typeof s === "number" && s >= 0.25 && s <= 4 ? s : 1; }

function writeProgress(kind) {
  if (!P.rel || P.suppress) return;
  const pos = Math.round(video.currentTime * 1000);
  const dur = Math.round((isFinite(video.duration) ? video.duration : 0) * 1000);
  const finished = !!video.ended;
  const rel = P.rel, rate = video.playbackRate;
  post("api/progress", { relpath: rel, positionMs: pos, speed: rate, durationMs: dur, finished, kind }, true).then((r) => {
    const h = Object.assign({}, S.history[rel]);
    h.positionMs = pos; h.speed = rate; h.finished = finished; h.updatedAt = r.updatedAt;
    if (dur) h.durationMs = dur;
    if (kind) h.snapshots = [{ positionMs: pos, kind, at: r.updatedAt, device: "movies-web" }].concat(h.snapshots || []).slice(0, 50);
    S.history[rel] = h;
  }).catch(() => {});
}

function leavePlayer() {
  stopTimer();
  clearTimeout(P.seekTimer);
  if (!P.rel) return;
  if (!video.paused && !video.ended) writeProgress("pause");
  P.rel = null; P.clip = null; P.seekTarget = null; P.suppress = false;
  video.pause();
  video.classList.remove("in-stage");
  video.removeAttribute("src");
  video.load();
}

async function openMovie(rel) {
  const m = S.byPath.get(rel);
  if (!m || !m.playable) {
    toast(m ? "Not playable on web" : "Video not found");
    if (route.name === "play") location.hash = "#/";
    return;
  }
  if (P.rel && P.rel !== rel) leavePlayer();
  stopTimer(); closeMenu();
  P.rel = rel; P.clip = null; P.seekTarget = null; P.suppress = false;
  clearTimeout(P.seekTimer);
  render();
  // Pre-play reconcile: a fresh pull of the doc, as the phone does at file open.
  let h = S.history[rel] || null;
  try {
    const r = await fetch("api/history?path=" + enc(rel), { cache: "no-store" });
    if (r.ok) { h = (await r.json()).history; if (h) S.history[rel] = h; }
  } catch (e) { /* stale state beats nothing */ }
  if (P.rel !== rel) return;
  const fin = isFinished(h, m);
  video.playbackRate = validSpeed(h && h.speed);
  video.addEventListener("loadedmetadata", function onMeta() {
    if (P.rel !== rel) return;
    const durMs = (isFinite(video.duration) ? video.duration : 0) * 1000;
    if (!fin && h && h.positionMs > RESUME_MIN_MS && h.positionMs < durMs - ENDED_TOLERANCE_MS) {
      P.seekTarget = h.positionMs / 1000;
      video.currentTime = P.seekTarget;
    } else if (fin && h) {
      // Starting over: the first progress write lifts the flag on the doc.
      S.history[rel] = Object.assign({}, h, { finished: false, positionMs: 0 });
    }
    video.play().catch(() => {});
    startTimer();
    if (route.name === "play" && P.rel === rel) render();
  }, { once: true });
  video.src = "api/video?path=" + enc(rel);
}

video.addEventListener("pause", () => {
  if (!P.rel || P.suppress) return;
  if (!video.ended && !(P.clip && P.clip.previewing)) writeProgress("pause");
});
video.addEventListener("seeked", () => {
  if (P.seekTarget != null && Math.abs(video.currentTime - P.seekTarget) < 0.05) { P.seekTarget = null; return; }
  if (!P.rel || P.suppress || (P.clip && P.clip.drag)) return;
  // A drag on the native seek bar completes several seeks on the way;
  // one write once the scrub settles, like the phone's seekedTo.
  clearTimeout(P.seekTimer);
  P.seekTimer = setTimeout(() => writeProgress("seek"), 400);
});
video.addEventListener("ended", () => {
  if (!P.rel) return;
  stopTimer();
  writeProgress("stop");
  const next = nextInFolder(P.rel);
  if (P.autoplay && next) { openMovie(next.relpath); return; }
  if (route.name === "play") render();
});
video.addEventListener("timeupdate", () => {
  const ph = $("#tl-ph");
  if (ph && isFinite(video.duration) && video.duration > 0) ph.style.left = (video.currentTime / video.duration) * 100 + "%";
  if (P.clip) checkPreview();
});

/* Space toggles play/pause on the player page except in text entry
   (music/pods pattern); preventDefault stops page scroll and a focused
   button from being re-triggered by the same keypress. */
document.addEventListener("keydown", (e) => {
  if (e.code !== "Space" && e.key !== " ") return;
  if (!P.rel) return;
  const t = e.target, tag = (t.tagName || "").toLowerCase();
  if (tag === "input" || tag === "textarea" || tag === "select" || t.isContentEditable) return;
  e.preventDefault();
  if (e.repeat) return;
  if (video.paused) video.play().catch(() => {}); else video.pause();
});

/* --- player page ---------------------------------------------------------- */

function speedOptions(cur) {
  const r = Math.round(cur * 100) / 100;
  const opts = SPEEDS.slice();
  if (!opts.includes(r)) { opts.push(r); opts.sort((a, b) => a - b); }
  return opts.map((s) => `<option value="${s}"${s === r ? " selected" : ""}>${s}&times;</option>`).join("");
}

function snapshotList(h) {
  // Newest first, one entry per distinct position: real docs cluster
  // several pauses seconds (or milliseconds) apart.
  const out = [];
  for (const s of (h && h.snapshots) || []) {
    if (!s || typeof s.positionMs !== "number") continue;
    if (out.some((k) => Math.abs(k.positionMs - s.positionMs) < 1000)) continue;
    out.push(s);
  }
  return out;
}
function snapHtml(s) {
  return `<div class="snap" data-pos="${s.positionMs}"><span class="badge">${KIND_LABEL[s.kind] || esc(s.kind)}</span><span class="t">${fmt(s.positionMs)}</span><span class="m">${esc(relTime(s.at))}${s.device ? " · " + esc(s.device) : ""}</span></div>`;
}

function upNextHtml(next) {
  if (!next) return '<div class="upnext none">End of folder: nothing up next</div>';
  return `<div class="upnext"><button class="go" id="upnext-go"><img loading="lazy" src="${thumbSrc(next.relpath)}" onerror="this.style.visibility='hidden'" alt=""><span class="t"><span class="k">Up Next</span><div class="n">${esc(titleOf(next))}</div></span><span class="dur">${next.durationMs ? fmt(next.durationMs) : ""}</span></button><button class="btn" id="autoplay" aria-pressed="${P.autoplay}">Autoplay: ${P.autoplay ? "on" : "off"}</button></div>`;
}

function renderPlayer() {
  const m = S.byPath.get(route.rel);
  if (!m) { appEl.innerHTML = header(true) + '<p class="empty">Video not found.</p>'; bindHeader(); updateBulk(); return; }
  if (P.rel !== route.rel) { openMovie(route.rel); return; }
  const h = S.history[route.rel] || {};
  const next = nextInFolder(route.rel);
  const snaps = snapshotList(h);
  const dur = durationOf(m);
  appEl.innerHTML = header(true) + `
    <div id="stage" class="stage"></div>
    <div class="ptitle">${esc(titleOf(m))}</div>
    <div class="psub">${esc(m.folder || "Loose files")} · ${esc(m.ext)}${dur ? " · " + fmt(dur) : ""}</div>
    <div class="prow">
      <label>Speed <select id="speed" class="btn">${speedOptions(video.playbackRate)}</select></label>
      <button class="btn" id="clip-btn">${P.clip ? "Close clip" : "Clip"}</button>
    </div>
    ${upNextHtml(next)}
    <div id="clip-panel"></div>
    <h2 class="sec">Previous Positions <span class="cnt">${snaps.length}</span></h2>
    <div id="snaps">${snaps.map(snapHtml).join("") || '<p class="empty">No saved positions yet. Seeks and pauses on any device show up here.</p>'}</div>`;
  $("#stage").append(video);
  video.classList.add("in-stage");
  bindHeader();
  $("#speed").addEventListener("change", (e) => { video.playbackRate = parseFloat(e.target.value); writeProgress(); });
  $("#clip-btn").addEventListener("click", () => { if (P.clip) closeClip(); else openClip(); });
  $("#upnext-go")?.addEventListener("click", () => openMovie(next.relpath));
  $("#autoplay")?.addEventListener("click", () => { P.autoplay = !P.autoplay; render(); });
  $$("#snaps .snap").forEach((el) => el.addEventListener("click", () => { video.currentTime = parseInt(el.dataset.pos, 10) / 1000; }));
  if (P.clip) renderClipPanel();
  updateBulk();
}

/* --- clip mode ------------------------------------------------------------ */

// Android TrimOverlay defaults: a 15 s window ending at the current position.
function openClip() {
  if (!P.rel || !isFinite(video.duration)) return;
  const dur = video.duration * 1000, pos = video.currentTime * 1000;
  const a = Math.max(0, pos - 15000), b = Math.min(dur, Math.max(pos, a + 15000));
  P.clip = { a: Math.round(a), b: Math.round(b), drag: null, previewing: false, prePos: 0 };
  render();
}
function closeClip() {
  const c = P.clip;
  if (c && c.previewing) { c.previewing = false; video.pause(); P.seekTarget = c.prePos / 1000; video.currentTime = P.seekTarget; }
  P.clip = null;
  render();
}
function clipDur() { return isFinite(video.duration) ? video.duration * 1000 : 0; }
function clipValid() { const c = P.clip; return !!c && c.b - c.a >= 300; }

function renderClipPanel() {
  const host = $("#clip-panel");
  if (!host || !P.clip) return;
  host.innerHTML = `<div class="clip">
    <h3>Clip <button class="icon-btn" id="clip-x" aria-label="Close clip mode">&#10005;</button></h3>
    <div class="tl" id="tl"><div class="range" id="tl-range"></div><div class="ph" id="tl-ph"></div><div class="h" id="tl-a" aria-label="Start handle"></div><div class="h" id="tl-b" aria-label="End handle"></div></div>
    <div class="readout"><div id="ro-a"><div class="k">Start</div><div class="v">0:00</div></div><div id="ro-b"><div class="k">End</div><div class="v">0:00</div></div><div id="ro-l"><div class="k">Length</div><div class="v">0:00</div></div></div>
    <div class="prow"><button class="btn" id="c-a">Set start here</button><button class="btn" id="c-b">Set end here</button><button class="btn" id="c-prev">Preview</button><button class="btn pri" id="c-save">Save clip</button></div>
  </div>`;
  const tl = $("#tl");
  const xToTime = (x) => { const r = tl.getBoundingClientRect(); return Math.min(1, Math.max(0, (x - r.left) / r.width)) * clipDur(); };
  tl.addEventListener("pointerdown", (ev) => {
    ev.preventDefault();
    const c = P.clip; if (!c) return;
    const r = tl.getBoundingClientRect();
    const dur = clipDur() || 1;
    const xa = r.left + (c.a / dur) * r.width, xb = r.left + (c.b / dur) * r.width;
    const da = Math.abs(ev.clientX - xa), db = Math.abs(ev.clientX - xb);
    // Handles sit 0.3 s apart at minimum, which on a long video is less
    // than their width: pick the handle whose centre is nearest the
    // press rather than whichever element is on top, or one of them
    // becomes ungrabbable.
    const HIT = 22;
    let which = da <= db ? "a" : "b";
    if (da > HIT && db > HIT) setClipEdge(which, xToTime(ev.clientX));  // a press on the track
    P.clip.drag = which;
    $("#tl-" + which).classList.add("drag");
    tl.setPointerCapture(ev.pointerId);
  });
  tl.addEventListener("pointermove", (ev) => { if (P.clip && P.clip.drag) setClipEdge(P.clip.drag, xToTime(ev.clientX)); });
  // Handle drags scrub the video only: the resume point in the history
  // doc stays where playback was (the periodic writer and pause/seek
  // snapshots are suppressed while scrubbing or previewing).
  const endDrag = () => {
    if (!P.clip || !P.clip.drag) return;
    $("#tl-" + P.clip.drag)?.classList.remove("drag");
    P.clip.drag = null;
  };
  tl.addEventListener("pointerup", endDrag);
  tl.addEventListener("pointercancel", endDrag);
  $("#clip-x").addEventListener("click", () => { $("#clip-btn").click(); });
  $("#c-a").addEventListener("click", () => setClipEdge("a", video.currentTime * 1000));
  $("#c-b").addEventListener("click", () => setClipEdge("b", video.currentTime * 1000));
  $("#c-prev").addEventListener("click", startPreview);
  $("#c-save").addEventListener("click", openClipSaveDialog);
  updateClipUI();
}

function setClipEdge(which, t) {
  const c = P.clip; if (!c) return;
  const dur = clipDur();
  t = Math.round(Math.min(dur, Math.max(0, t)));
  // The two handles push each other (0.3 s apart at minimum) instead of
  // clamping in place: dragging the end left past the start drags the
  // start along with it, so they can never collapse onto each other.
  if (which === "a") {
    c.a = Math.max(0, Math.min(t, dur - 300));
    c.b = Math.max(c.b, c.a + 300);
  } else {
    c.b = Math.min(dur, Math.max(t, 300));
    c.a = Math.min(c.a, c.b - 300);
  }
  // Pausing to scrub records the playback position first (the pause
  // write every other pause gets), then the seeks that follow never
  // touch the history doc: the async pause event is suppressed for a
  // tick, and each seek is flagged so its seeked event is ignored.
  if (!video.paused) {
    video.pause();
    writeProgress("pause");
    P.suppress = true;
    setTimeout(() => { P.suppress = false; }, 0);
  }
  P.seekTarget = t / 1000;
  video.currentTime = P.seekTarget;
  updateClipUI();
}

function updateClipUI() {
  const c = P.clip; if (!c || !$("#tl")) return;
  const dur = clipDur() || 1;
  const pa = (c.a / dur) * 100, pb = (c.b / dur) * 100;
  $("#tl-a").style.left = pa + "%";
  $("#tl-b").style.left = pb + "%";
  $("#tl-range").style.left = pa + "%";
  $("#tl-range").style.width = (pb - pa) + "%";
  $("#ro-a .v").textContent = fmt(c.a);
  $("#ro-b .v").textContent = fmt(c.b);
  $("#ro-l .v").textContent = fmt(c.b - c.a);
  for (const id of ["ro-a", "ro-b"]) $("#" + id).classList.toggle("on", c.drag === id.slice(-1));
  const ok = clipValid();
  $("#c-save").disabled = !ok;
  $("#c-prev").disabled = !ok || c.previewing;
  $("#c-prev").textContent = c.previewing ? "Previewing…" : "Preview";
}

function startPreview() {
  const c = P.clip; if (!clipValid() || c.previewing) return;
  c.previewing = true; c.prePos = video.currentTime * 1000;
  P.seekTarget = c.a / 1000;
  video.currentTime = P.seekTarget;
  video.play().catch(() => {});
  updateClipUI();
}
function checkPreview() {
  const c = P.clip;
  if (!c || !c.previewing) return;
  if (video.currentTime * 1000 >= c.b || video.ended) stopPreview();
}
function stopPreview() {
  const c = P.clip; if (!c || !c.previewing) return;
  c.previewing = false;
  // Neither the pause nor the restore seek reaches the history doc: the
  // watched position is still where the preview started.
  P.suppress = true;
  video.pause();
  P.seekTarget = c.prePos / 1000;
  video.currentTime = P.seekTarget;
  setTimeout(() => { P.suppress = false; }, 0);
  updateClipUI();
}

function stamp(ms) {
  const s = Math.floor(ms / 1000);
  return [Math.floor(s / 3600), Math.floor((s % 3600) / 60), s % 60].map((n) => String(n).padStart(2, "0")).join("-");
}
// Android ClipNaming.defaultName: <title without extension>_<A>_<B>.
function clipDefaultName(file, a, b) { return `${titleOf({ file })}_${stamp(a)}_${stamp(b)}`; }

function openClipSaveDialog() {
  const c = P.clip, m = S.byPath.get(P.rel);
  if (!clipValid() || !m) return;
  const def = clipDefaultName(m.file, c.a, c.b);
  const d = openDialog(`<h3>Save clip</h3>
    <input type="text" id="clip-name" placeholder="${esc(def)}" maxlength="120" spellcheck="false">
    <div class="folder-line">Saved to ${esc(m.folder ? m.folder + "/" : "")}Clips (syncs to your phone)</div>
    <div class="err" id="clip-err"></div>
    <div class="dlg-actions"><button class="btn" id="clip-cancel">Cancel</button><button class="btn pri" id="clip-ok">Save</button></div>`);
  const input = $("#clip-name", d.ov);
  input.focus();
  $("#clip-cancel", d.ov).addEventListener("click", d.close);
  const save = async () => {
    $("#clip-ok", d.ov).disabled = true;
    try {
      const r = await post("api/clip", { relpath: P.rel, startMs: c.a, endMs: c.b, name: input.value.trim() });
      d.close(); closeClip();
      toast("Clip saved: " + r.name + (r.durationMs ? " (" + fmt(r.durationMs) + ")" : ""));
      await refresh(); render();
    } catch (e) { $("#clip-err", d.ov).textContent = e.message; $("#clip-ok", d.ov).disabled = false; }
  };
  $("#clip-ok", d.ov).addEventListener("click", save);
  input.addEventListener("keydown", (ev) => { if (ev.key === "Enter") save(); });
}

/* --- boot ----------------------------------------------------------------- */

async function refresh() {
  try {
    const r = await fetch("api/state", { cache: "no-store" });
    const d = await r.json();
    S.movies = d.movies || []; S.byPath = new Map(S.movies.map((m) => [m.relpath, m]));
    S.folders = d.folders || []; S.history = d.history || {};
    S.probing = d.probing || 0; S.pending = d.pending || 0; S.historyError = d.historyError || null;
    S.loaded = true;
    for (const rel of Array.from(sel)) if (!S.byPath.has(rel)) sel.delete(rel);
    return true;
  } catch (e) { toast("Failed to load library"); return false; }
}

// Durations arrive from the background probe; poll while any are missing.
function schedulePoll() {
  clearTimeout(pollTimer);
  if (!(S.probing > 0)) return;
  pollTimer = setTimeout(async () => {
    if (await refresh()) {
      if (route.name !== "play" && dialogs === 0 && (document.activeElement || {}).id !== "search") render();
      else updateBulk();
    }
    schedulePoll();
  }, 6000);
}

window.addEventListener("hashchange", () => {
  const next = parseRoute();
  if (route.name === "play" && (next.name !== "play" || next.rel !== route.rel)) leavePlayer();
  closeMenu();
  render();
  window.scrollTo(0, 0);
});
window.addEventListener("pagehide", () => { if (P.rel && !video.paused) writeProgress(); });

async function boot() {
  render();
  await refresh();
  render();
  schedulePoll();
}
boot();
