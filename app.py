#!/usr/bin/env python3
"""
Blood test slot watcher - website (runs locally or on a host such as Railway).

Checks https://www.swiftqueue.co.uk/bromley.php about once a minute, shows a
live dashboard, and sends phone alerts (via ntfy) when a slot moves earlier.

Local:   python app.py            -> http://localhost:8765
Hosted:  set these environment variables on the host:
           DASHBOARD_PASSWORD  (required when hosted) - password for the dashboard
           NTFY_TOPIC          (optional) - ntfy topic for phone alerts
           WATCH_CLINICS       (optional) - comma-separated clinic names, e.g. "Beckenham Beacon,Orpington Hospital"
           ALERT_BEFORE        (optional) - only alert for slots on/before this date, YYYY-MM-DD
         The host supplies PORT automatically.
Needs Python 3.8+ only (no extra packages).
"""

import base64
import hmac
import json
import os
import random
import re
import sys
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SOURCE_URL = "https://www.swiftqueue.co.uk/bromley.php"
CHECK_EVERY_SECONDS = 60

HOSTED = "PORT" in os.environ
PORT = int(os.environ.get("PORT", "8765"))
PASSWORD = os.environ.get("DASHBOARD_PASSWORD", "")
SETTINGS_FILE = Path(os.environ.get("SETTINGS_FILE", "settings.json"))

STATE = {"clinics": [], "checked": None, "ok": None, "error": None,
         "changes": [], "seq": 0, "interval": CHECK_EVERY_SECONDS, "source": SOURCE_URL}
LOCK = threading.Lock()


def log(msg):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


# ---------------- settings (shared by the page and phone alerts) ----------------
def load_settings():
    s = {"watched": [x.strip() for x in os.environ.get("WATCH_CLINICS", "").split(",") if x.strip()],
         "before": os.environ.get("ALERT_BEFORE", ""),
         "ntfy": os.environ.get("NTFY_TOPIC", "")}
    try:
        s.update(json.loads(SETTINGS_FILE.read_text()))
    except Exception:
        pass
    return s


SETTINGS = load_settings()


def clean_settings(raw):
    s = {}
    watched = raw.get("watched", [])
    if not isinstance(watched, list):
        raise ValueError("watched must be a list")
    s["watched"] = [str(w).strip()[:200] for w in watched if str(w).strip()][:60]
    before = str(raw.get("before", "")).strip()
    if before and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", before):
        raise ValueError("before must be YYYY-MM-DD")
    s["before"] = before
    ntfy = str(raw.get("ntfy", "")).strip()
    if ntfy and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", ntfy):
        raise ValueError("ntfy topic can only use letters, numbers, - and _")
    s["ntfy"] = ntfy
    return s


def is_watched(name, settings):
    w = settings["watched"]
    return not w or any(x.lower() in name.lower() for x in w)


def before_ok(iso, settings):
    return not settings["before"] or iso[:10] <= settings["before"]


# ---------------- reading the Swiftqueue page ----------------
class _Tokens(HTMLParser):
    """Flattens the page into (text, link-or-None) pieces, in reading order."""
    SKIP = {"script", "style", "noscript"}

    def __init__(self):
        super().__init__()
        self.tokens, self._href, self._skip = [], None, 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self._skip += 1
        if tag == "a":
            self._href = dict(attrs).get("href")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self._skip:
            self._skip -= 1
        if tag == "a":
            self._href = None

    def handle_data(self, data):
        text = " ".join(data.split())
        if text and not self._skip:
            self.tokens.append((text, self._href))


def parse(html):
    p = _Tokens()
    p.feed(html)
    toks = p.tokens
    texts = [t for t, _ in toks]
    clinics = []
    for i, text in enumerate(texts):
        if not text.lower().startswith("next available time"):
            continue
        m = re.search(r"(\d{1,2}:\d{2})\D+(\d{2}-\d{2}-\d{4})", " ".join(texts[i:i + 4]))
        if not m:
            continue
        when = datetime.strptime(f"{m[2]} {m[1]}", "%d-%m-%Y %H:%M")

        j = i  # clinic name sits just before the nearest "Visit Website"
        while j > 0 and texts[j].lower() != "visit website":
            j -= 1
        name = texts[j - 1] if j > 0 else "Unknown clinic"
        address = texts[j + 1] if 0 < j and j + 1 < i else ""

        book = None
        for k in range(i, min(i + 8, len(toks))):
            if toks[k][0].lower() == "book an appointment" and toks[k][1]:
                book = urllib.parse.urljoin(SOURCE_URL, toks[k][1])
                break
        clinics.append({"name": name, "address": address,
                        "next": when.isoformat(timespec="minutes"), "book": book})
    return clinics


def fetch():
    req = urllib.request.Request(SOURCE_URL, headers={
        "User-Agent": "Mozilla/5.0 (personal slot watcher; checks once a minute)"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode(r.headers.get_content_charset() or "utf-8", "replace")


# ---------------- phone alerts ----------------
def push(topic, title, message, click=None):
    if not topic:
        return False
    headers = {"Title": title, "Priority": "urgent", "Tags": "drop_of_blood"}
    if click:
        headers["Click"] = click
    try:
        req = urllib.request.Request(f"https://ntfy.sh/{topic}", data=message.encode(), headers=headers)
        urllib.request.urlopen(req, timeout=10)
        return True
    except Exception as e:
        log(f"ntfy push failed: {e}")
        return False


def fmt(iso):
    return datetime.fromisoformat(iso).strftime("%a %d %b, %H:%M")


# ---------------- the watcher ----------------
def check_once():
    now = datetime.now().isoformat(timespec="seconds")
    try:
        clinics = parse(fetch())
        if not clinics:
            raise ValueError("No appointment times found on the Swiftqueue page. Its layout may have changed.")
    except Exception as e:
        with LOCK:
            STATE["checked"], STATE["error"] = now, str(e)
        log(f"check failed: {e}")
        return

    new_changes = []
    with LOCK:
        first = STATE["ok"] is None
        prev = {c["name"]: c["next"] for c in STATE["clinics"]}
        for c in clinics:
            old = prev.get(c["name"])
            if not first and old != c["next"] and (old is None or c["next"] < old):
                STATE["seq"] += 1
                ch = {"id": STATE["seq"], "at": now, "clinic": c["name"],
                      "old": old, "new": c["next"], "book": c["book"]}
                STATE["changes"].insert(0, ch)
                new_changes.append(ch)
                log(f"EARLIER: {c['name']} {old} -> {c['next']}")
        del STATE["changes"][50:]
        STATE.update(clinics=clinics, checked=now, ok=now, error=None)
        settings = dict(SETTINGS)
    log(f"checked {len(clinics)} clinics")

    wanted = [c for c in new_changes if is_watched(c["clinic"], settings) and before_ok(c["new"], settings)]
    if wanted:
        title = "Earlier blood test slot" if len(wanted) == 1 else f"{len(wanted)} earlier blood test slots"
        body = "\n".join(f"{c['clinic']}: {fmt(c['new'])}" for c in wanted)
        push(settings["ntfy"], title, body, wanted[0]["book"] or SOURCE_URL)


def watch_loop():
    while True:
        try:
            check_once()
        except Exception as e:
            log(f"unexpected error: {e}")
        time.sleep(CHECK_EVERY_SECONDS + random.uniform(-5, 5))


# ---------------- web server ----------------
class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype, extra=None):
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _authorised(self):
        if not PASSWORD:
            return True
        header = self.headers.get("Authorization", "")
        if header.startswith("Basic "):
            try:
                _, _, pw = base64.b64decode(header[6:]).decode().partition(":")
                if hmac.compare_digest(pw.encode(), PASSWORD.encode()):
                    return True
            except Exception:
                pass
        self._send(401, "Password required", "text/plain",
                   {"WWW-Authenticate": 'Basic realm="Blood test slots", charset="UTF-8"'})
        return False

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj), "application/json")

    def do_GET(self):
        if self.path == "/health":
            return self._send(200, "ok", "text/plain")
        if not self._authorised():
            return
        if self.path in ("/", "/index.html"):
            self._send(200, PAGE, "text/html; charset=utf-8")
        elif self.path == "/api/status":
            with LOCK:
                body = dict(STATE, settings=SETTINGS)
            self._json(body)
        else:
            self._send(404, "Not found", "text/plain")

    def do_POST(self):
        if not self._authorised():
            return
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length > 20000:
            return self._json({"error": "Too large"}, 413)
        raw = self.rfile.read(length) if length else b"{}"

        if self.path == "/api/settings":
            global SETTINGS
            try:
                new = clean_settings(json.loads(raw))
            except Exception as e:
                return self._json({"error": str(e)}, 400)
            with LOCK:
                SETTINGS = new
            try:
                SETTINGS_FILE.write_text(json.dumps(new))
            except Exception as e:
                log(f"couldn't save settings: {e}")
            self._json(new)
        elif self.path == "/api/test-push":
            with LOCK:
                topic = SETTINGS["ntfy"]
            if not topic:
                return self._json({"error": "Add your ntfy topic first."}, 400)
            ok = push(topic, "Test from your slot watcher", "Phone alerts are working.")
            self._json({"sent": ok} if ok else {"error": "Couldn't reach ntfy.sh."}, 200 if ok else 502)
        else:
            self._send(404, "Not found", "text/plain")

    def log_message(self, *args):
        pass


PAGE = r"""<!doctype html>
<html lang="en-GB">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Blood test slots</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Atkinson+Hyperlegible:wght@400;700&display=swap" rel="stylesheet">
<style>
:root{
  color-scheme: light;
  --bg:#EDF1F4; --surface:#FFFFFF; --ink:#16232F; --muted:#5E6E7C; --line:#D5DDE3;
  --calm:#22685F; --calm-soft:#DDEEEA; --alert:#A8231B; --alert-soft:#FBE7E5;
}
@media (prefers-color-scheme: dark){
  :root{
    color-scheme: dark;
    --bg:#121A21; --surface:#1A242D; --ink:#E6EDF2; --muted:#93A3B0; --line:#2C3A45;
    --calm:#6CC3B5; --calm-soft:#1C3532; --alert:#FF8A80; --alert-soft:#3A1F1D;
  }
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
  font-family:"Atkinson Hyperlegible",system-ui,-apple-system,"Segoe UI",sans-serif;
  font-size:17px;line-height:1.5}
main{max-width:760px;margin:0 auto;padding:28px 20px 64px}
header{display:flex;justify-content:space-between;align-items:baseline;gap:16px;flex-wrap:wrap}
h1{font-size:1.15rem;margin:0;font-weight:700}
.status{color:var(--muted);font-size:.9rem;display:flex;align-items:center;gap:8px}
.dot{width:9px;height:9px;border-radius:50%;background:var(--calm);flex:none}
.dot.bad{background:var(--alert)}
.dot.pulse{animation:pulse 1.2s ease-out 1}
@keyframes pulse{0%{box-shadow:0 0 0 0 var(--calm)}100%{box-shadow:0 0 0 10px transparent}}
@media (prefers-reduced-motion: reduce){.dot.pulse{animation:none}}

.hero{margin:36px 0 32px}
.hero .lead{color:var(--muted);margin:0 0 4px}
.hero .when{font-size:clamp(2.4rem,9vw,4.4rem);line-height:1.05;font-weight:700;letter-spacing:-.02em;margin:0}
.hero .where{font-size:1.15rem;margin:10px 0 18px}
.hero .where span{color:var(--muted)}
.btn{display:inline-block;font:inherit;font-weight:700;padding:10px 18px;border-radius:999px;
  border:2px solid var(--ink);background:var(--ink);color:var(--bg);text-decoration:none;cursor:pointer}
.btn.quiet{background:transparent;color:var(--ink)}
.btn:focus-visible,input:focus-visible,a:focus-visible{outline:3px solid var(--calm);outline-offset:2px}

.error{background:var(--alert-soft);color:var(--alert);padding:12px 16px;border-radius:10px;margin:20px 0}
.flash{background:var(--alert-soft);border-left:5px solid var(--alert);padding:14px 16px;border-radius:6px;margin:20px 0}
.flash strong{color:var(--alert)}

section{margin-top:40px}
h2{font-size:1rem;margin:0 0 12px}
.settings{background:var(--surface);border:1px solid var(--line);border-radius:14px;padding:18px;display:grid;gap:18px}
.settings label{display:block;font-weight:700;margin-bottom:4px}
.settings p{margin:4px 0 0;color:var(--muted);font-size:.9rem}
.row{display:flex;gap:10px;flex-wrap:wrap;align-items:center}
input[type=date],input[type=text]{font:inherit;padding:8px 10px;border:1px solid var(--line);border-radius:8px;
  background:var(--bg);color:var(--ink);min-width:0}
input[type=text]{flex:1 1 220px}
.note{font-size:.9rem;color:var(--muted)}
.note.good{color:var(--calm)}
.note.bad{color:var(--alert)}

ul.clinics{list-style:none;margin:0;padding:0;border-top:1px solid var(--line)}
.clinic{display:grid;grid-template-columns:auto 1fr auto;gap:4px 14px;align-items:center;
  padding:14px 4px;border-bottom:1px solid var(--line)}
.clinic input{width:20px;height:20px;accent-color:var(--calm)}
.clinic .name{font-weight:700}
.clinic .addr{color:var(--muted);font-size:.88rem}
.clinic .time{text-align:right;white-space:nowrap}
.clinic .time small{display:block;color:var(--muted);font-size:.85rem}
.clinic .time a{color:var(--calm);font-weight:700;font-size:.9rem}
.clinic.off .name,.clinic.off .time{opacity:.55}
.badge{display:inline-block;background:var(--alert-soft);color:var(--alert);font-size:.78rem;font-weight:700;
  padding:1px 8px;border-radius:999px;margin-left:6px;vertical-align:2px}
.hint{color:var(--muted);font-size:.9rem;margin:0 0 10px}

ol.log{list-style:none;margin:0;padding:0}
ol.log li{padding:8px 0;border-bottom:1px solid var(--line);font-size:.95rem}
ol.log time{color:var(--muted);margin-right:8px}
.empty{color:var(--muted)}
@media (max-width:520px){
  .clinic{grid-template-columns:auto 1fr}
  .clinic .time{grid-column:2;text-align:left}
}
</style>
</head>
<body>
<main>
  <header>
    <h1>Blood test slots in Bromley</h1>
    <div class="status"><span class="dot" id="dot"></span><span id="status">Starting…</span></div>
  </header>

  <div id="error" class="error" hidden></div>
  <div id="flash" class="flash" hidden></div>

  <div class="hero">
    <p class="lead" id="heroLead">Waiting for the first check…</p>
    <p class="when" id="heroWhen"></p>
    <p class="where" id="heroWhere"></p>
    <a class="btn" id="heroBook" target="_blank" rel="noopener" hidden>Book on Swiftqueue</a>
  </div>

  <section>
    <h2>Alerts</h2>
    <div class="settings">
      <div>
        <label for="topic">Phone alerts</label>
        <div class="row"><input type="text" id="topic" placeholder="Your ntfy topic, e.g. bromley-bloods-x7k2q" autocomplete="off"><button class="btn quiet" id="testPush">Send test</button></div>
        <p>Install the free ntfy app, subscribe to a hard-to-guess topic name, and enter the same name here. These alerts keep coming when this page is closed.</p>
        <p class="note" id="pushNote"></p>
      </div>
      <div>
        <label for="before">Only alert for slots on or before</label>
        <div class="row"><input type="date" id="before"><button class="btn quiet" id="clearBefore">Clear date</button></div>
        <p>Leave empty to hear about any earlier slot.</p>
      </div>
      <div>
        <div class="row">
          <button class="btn quiet" id="enable">Turn on alerts in this browser</button>
          <span id="alertState" class="note"></span>
        </div>
        <p>Adds a sound and a desktop notification while this page is open.</p>
      </div>
    </div>
  </section>

  <section>
    <h2>Clinics</h2>
    <p class="hint">Tick the clinics you could get to. With none ticked, all of them are watched.</p>
    <ul class="clinics" id="clinics"></ul>
  </section>

  <section>
    <h2>Earlier slots spotted</h2>
    <ol class="log" id="log"><li class="empty">Nothing yet. Slots that move earlier will be listed here.</li></ol>
  </section>
</main>

<script>
(() => {
  const $ = id => document.getElementById(id);
  let data = null, settings = { watched: [], before: "", ntfy: "" }, lastSeq = null, audio = null, editing = false;

  const fmtDay = d => d.toLocaleDateString("en-GB", { weekday: "short", day: "numeric", month: "short" });
  const fmtTime = d => d.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" });
  const daysAway = d => {
    const a = new Date(); a.setHours(0,0,0,0);
    const b = new Date(d); b.setHours(0,0,0,0);
    const n = Math.round((b - a) / 86400000);
    return n <= 0 ? "today" : n === 1 ? "tomorrow" : `in ${n} days`;
  };
  const ago = iso => {
    if (!iso) return "never";
    const s = Math.max(0, Math.round((Date.now() - new Date(iso)) / 1000));
    return s < 60 ? `${s}s ago` : `${Math.round(s / 60)} min ago`;
  };
  const isWatched = name => !settings.watched.length ||
    settings.watched.some(w => name.toLowerCase().includes(w.toLowerCase()));
  const isTicked = name => settings.watched.includes(name);
  const beforeOk = iso => !settings.before || iso.slice(0, 10) <= settings.before;

  function note(text, kind){ const n = $("pushNote"); n.textContent = text; n.className = "note " + (kind || ""); }

  // ---- saving settings on the server ----
  async function save(patch){
    const next = { ...settings, ...patch };
    try {
      const r = await fetch("/api/settings", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(next) });
      const j = await r.json();
      if (!r.ok) throw new Error(j.error || "Couldn’t save");
      settings = j;
    } catch (e) { note(String(e.message || e), "bad"); }
    syncInputs(); render();
  }
  function syncInputs(){
    if (!editing) $("topic").value = settings.ntfy || "";
    $("before").value = settings.before || "";
    if (settings.ntfy && !$("pushNote").classList.contains("bad")) note("Phone alerts are on.", "good");
    if (!settings.ntfy) note("Phone alerts are off.", "");
  }
  $("topic").addEventListener("focus", () => editing = true);
  $("topic").addEventListener("change", e => { editing = false; save({ ntfy: e.target.value.trim() }); });
  $("before").addEventListener("change", e => save({ before: e.target.value }));
  $("clearBefore").addEventListener("click", () => save({ before: "" }));
  $("testPush").addEventListener("click", async () => {
    try {
      const r = await fetch("/api/test-push", { method: "POST" });
      const j = await r.json();
      note(r.ok ? "Test sent. Check your phone." : (j.error || "Couldn’t send the test."), r.ok ? "good" : "bad");
    } catch { note("Couldn’t send the test.", "bad"); }
  });

  // ---- browser alerts ----
  function updateAlertState(){
    const p = "Notification" in window ? Notification.permission : "unsupported";
    $("alertState").textContent =
      p === "granted" ? "On in this browser." :
      p === "denied" ? "Notifications are blocked in your browser settings. You’ll still hear a sound." :
      p === "unsupported" ? "This browser can’t show notifications. You’ll still hear a sound." : "";
  }
  $("enable").addEventListener("click", async () => {
    try { audio = audio || new (window.AudioContext || window.webkitAudioContext)(); await audio.resume(); } catch {}
    if ("Notification" in window && Notification.permission === "default") {
      try { await Notification.requestPermission(); } catch {}
    }
    updateAlertState(); beep();
  });
  function beep(){
    if (!audio) return;
    const t = audio.currentTime;
    [0, 0.25, 0.5].forEach(o => {
      const osc = audio.createOscillator(), g = audio.createGain();
      osc.frequency.value = 880; osc.connect(g); g.connect(audio.destination);
      g.gain.setValueAtTime(0.0001, t + o);
      g.gain.exponentialRampToValueAtTime(0.3, t + o + 0.02);
      g.gain.exponentialRampToValueAtTime(0.0001, t + o + 0.2);
      osc.start(t + o); osc.stop(t + o + 0.22);
    });
  }
  function alertFor(changes){
    const lines = changes.map(c => `${c.clinic}: ${fmtDay(new Date(c.new))}, ${fmtTime(new Date(c.new))}`);
    const title = changes.length === 1 ? "Earlier blood test slot" : `${changes.length} earlier blood test slots`;
    beep();
    if ("Notification" in window && Notification.permission === "granted") {
      try { new Notification(title, { body: lines.join("\n"), requireInteraction: true }); } catch {}
    }
    const f = $("flash");
    f.replaceChildren();
    const s = document.createElement("strong"); s.textContent = title + ": ";
    f.append(s, document.createTextNode(lines.join("; ")));
    f.hidden = false;
    document.title = "● " + title;
  }
  window.addEventListener("focus", () => { document.title = "Blood test slots"; });

  // ---- rendering ----
  function render(){
    if (!data) return;
    const err = $("error");
    err.hidden = !data.error;
    err.textContent = data.error ? `Last check failed: ${data.error} Retrying every minute.` : "";

    const clinics = [...data.clinics].sort((a, b) => a.next.localeCompare(b.next));
    const best = clinics.find(c => isWatched(c.name) && beforeOk(c.next));
    if (best) {
      const d = new Date(best.next);
      $("heroLead").textContent = settings.watched.length ? "Earliest slot at your clinics" : "Earliest slot at any clinic";
      $("heroWhen").textContent = `${fmtDay(d)}, ${fmtTime(d)}`;
      $("heroWhere").replaceChildren(document.createTextNode(best.name + " "));
      const sp = document.createElement("span"); sp.textContent = daysAway(d);
      $("heroWhere").append(sp);
      $("heroBook").href = (best.book && best.book.startsWith("https://")) ? best.book : data.source;
      $("heroBook").hidden = false;
    } else if (clinics.length) {
      $("heroLead").textContent = "No slots at your clinics before your date yet.";
      $("heroWhen").textContent = ""; $("heroWhere").textContent = "";
      $("heroBook").hidden = true;
    }

    const recent = new Set(data.changes.filter(c => Date.now() - new Date(c.at) < 30 * 60000).map(c => c.clinic));
    const ul = $("clinics");
    ul.replaceChildren();
    clinics.forEach((c, i) => {
      const d = new Date(c.next);
      const li = document.createElement("li");
      li.className = "clinic" + (isWatched(c.name) ? "" : " off");
      const box = document.createElement("input");
      box.type = "checkbox"; box.id = "c" + i; box.checked = isTicked(c.name);
      box.addEventListener("change", () => {
        const w = settings.watched.filter(x => x !== c.name);
        if (box.checked) w.push(c.name);
        save({ watched: w });
      });
      const info = document.createElement("label"); info.htmlFor = box.id;
      const nm = document.createElement("div"); nm.className = "name"; nm.textContent = c.name;
      if (recent.has(c.name)) { const b = document.createElement("span"); b.className = "badge"; b.textContent = "Earlier"; nm.append(b); }
      const ad = document.createElement("div"); ad.className = "addr"; ad.textContent = c.address;
      info.append(nm, ad);
      const tm = document.createElement("div"); tm.className = "time";
      tm.append(document.createTextNode(`${fmtDay(d)}, ${fmtTime(d)}`));
      const sm = document.createElement("small"); sm.textContent = daysAway(d); tm.append(sm);
      const bk = document.createElement("a");
      bk.href = (c.book && c.book.startsWith("https://")) ? c.book : data.source;
      bk.target = "_blank"; bk.rel = "noopener"; bk.textContent = "Book";
      tm.append(bk);
      li.append(box, info, tm);
      ul.append(li);
    });

    if (data.changes.length) {
      const log = $("log");
      log.replaceChildren();
      data.changes.forEach(c => {
        const li = document.createElement("li");
        const t = document.createElement("time"); t.textContent = fmtTime(new Date(c.at));
        const nd = new Date(c.new);
        let txt = `${c.clinic} now has ${fmtDay(nd)}, ${fmtTime(nd)}`;
        if (c.old) { const od = new Date(c.old); txt += ` (was ${fmtDay(od)}, ${fmtTime(od)})`; }
        li.append(t, document.createTextNode(txt));
        log.append(li);
      });
    }
  }

  function renderStatus(){
    if (!data) return;
    $("dot").classList.toggle("bad", !!data.error);
    $("status").textContent = data.ok
      ? `Checked ${ago(data.checked)}, every ${Math.round(data.interval / 60)} min`
      : "Waiting for the first check…";
  }

  async function poll(){
    try {
      const r = await fetch("/api/status", { cache: "no-store" });
      const next = await r.json();
      const fresh = !data || next.checked !== data.checked;
      data = next; settings = next.settings;
      if (lastSeq === null) lastSeq = data.seq;  // don't alert for history on page load
      const newOnes = data.changes.filter(c => c.id > lastSeq && isWatched(c.clinic) && beforeOk(c.new));
      lastSeq = data.seq;
      if (newOnes.length) alertFor(newOnes);
      syncInputs(); render(); renderStatus();
      if (fresh) { const d = $("dot"); d.classList.remove("pulse"); void d.offsetWidth; d.classList.add("pulse"); }
    } catch {
      $("dot").classList.add("bad");
      $("status").textContent = "Lost contact with the watcher. Is it still running?";
    }
  }

  updateAlertState();
  poll();
  setInterval(poll, 10000);
  setInterval(renderStatus, 1000);
})();
</script>
</body>
</html>
"""


def main():
    if HOSTED and not PASSWORD:
        sys.exit("Set the DASHBOARD_PASSWORD environment variable before hosting this online.")
    threading.Thread(target=watch_loop, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0" if HOSTED else "127.0.0.1", PORT), Handler)
    url = f"http://localhost:{PORT}"
    log(f"Slot watcher running on port {PORT}" + ("" if HOSTED else f" - open {url}"))
    if not HOSTED:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
