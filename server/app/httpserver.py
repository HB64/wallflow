"""
httpserver.py

Lichte HTTP-server die de wallpapers-map serveert, zodat andere apparaten
(zoals een Android TV screensaver) de afbeeldingen via HTTP kunnen ophalen
in plaats van via SMB. Beheert daarnaast de include/exclude-tags (via
tags_store.py), zodat je die kunt aanpassen zonder rebuild of herstart.

Endpoints:
- GET    /wallpapers        -> JSON lijst van bestandsnamen
- GET    /wallpapers-info   -> [{"name", "downloaded_at"}] uit de database,
  alleen voor /ui (markering "Nieuw"); /wallpapers zelf blijft ongewijzigd.
- GET    /wallpapers/<naam> -> de afbeelding zelf
- DELETE /wallpapers/<naam> -> verwijdert het bestand (bijv. vanuit de
  screensaver-app). WallFlow's eigen rotatiecyclus merkt vanzelf dat het
  bestand weg is en blokkeert dat ID voorgoed (zie main.py: check_rotation).
- POST   /wallpapers/<naam>/seen -> meldt dat deze wallpaper daadwerkelijk als
  achtergrond getoond is (bedoeld voor de Android-app, bij het echt tonen van
  een beeld - niet voor een bestandssysteem-read zoals een Windows-diavoor-
  stelling die toevallig het bestand opent). Bepaalt samen met max_retention_
  days of een wallpaper mag roteren (zie main.py: check_rotation).

- GET    /tags                    -> {"include": [...], "exclude": [...]}
- POST   /tags/include            -> body {"tag": "boats"}, voegt toe
- POST   /tags/exclude            -> body {"tag": "boats"}, voegt toe
- DELETE /tags/include/<tag>      -> verwijdert tag
- DELETE /tags/exclude/<tag>      -> verwijdert tag
  Wijzigingen zijn direct actief bij de eerstvolgende zoekopdracht, geen
  rebuild of herstart van de container nodig.

- GET    /settings  -> {"min_dwell_days": N, "max_retention_days": M,
  "require_trusted_source": bool, "min_favorites": F, "clip_min_score": S}
- POST   /settings  -> body met 1 of meer velden, werkt bij. Direct actief
  bij de eerstvolgende rotatiecyclus/zoekopdracht, geen herstart nodig.

- GET    /log?lines=N -> de laatste N regels van wallflow.log (tekst,
  standaard 200, maximaal 2000).

- POST   /restart -> sluit het programma na ~1 seconde af. De container
  start daarna vanzelf opnieuw, mits de stack een restart-policy heeft
  (restart: unless-stopped of always).

- GET    /ui  -> eenvoudige webpagina om tags te beheren en wallpapers te
  bekijken/verwijderen, rechtstreeks vanuit de browser (geen curl nodig).
- GET    /    -> landingspagina met een link naar /ui.

Let op: geen authenticatie - bedoeld voor gebruik binnen je eigen LAN.
"""

import json
import mimetypes
import os
import random
import sys
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

import db
import settings_store
import tags_store

# Verbindingen die een client voortijdig afbreekt (browser-tab gesloten,
# screensaver die al naar de volgende afbeelding is gewisseld, enz.) zijn
# normaal gedrag - geen bug. Zonder deze lijst logt Python hier een volledige
# traceback voor, wat het log onnodig vervuilt.
BENIGN_DISCONNECT_ERRORS = (ConnectionResetError, BrokenPipeError, ConnectionAbortedError)

ALLOWED_EXTENSIONS = {".jpg", ".jpeg", ".png"}

# Klein berglandschap-icoon (zelfde stijl als het Android app-icoon), als
# base64-svg zodat er geen los favicon-bestand of extra endpoint nodig is.
FAVICON_DATA_URI = (
    "data:image/svg+xml;base64,"
    "PHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciIHZpZXdCb3g9IjAgMCA2NCA2NCI+"
    "PHJlY3Qgd2lkdGg9IjY0IiBoZWlnaHQ9IjY0IiByeD0iMTIiIGZpbGw9IiMxYjFiMWYiLz48Y2lyY2xl"
    "IGN4PSI0NSIgY3k9IjE4IiByPSI3IiBmaWxsPSIjZjVjNTQyIi8+PHBhdGggZD0iTTIgNTIgTDIwIDI0"
    "IEwzMCAzNiBMNDIgMjAgTDYyIDUyIFoiIGZpbGw9IiM0YTkwZDkiLz48L3N2Zz4="
)

UI_HTML = """<!DOCTYPE html>
<html lang="nl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>WallFlow beheer</title>
<link rel="icon" type="image/svg+xml" href="__FAVICON__">
<style>
  * { box-sizing: border-box; }
  body { font-family: sans-serif; background:#1b1b1f; color:#eee; margin:0; padding:20px; }
  h1 { margin-top:0; font-size:22px; }
  h2 { border-bottom:1px solid #444; padding-bottom:6px; }
  .columns { display:flex; gap:30px; flex-wrap:wrap; }
  .column { flex:1 1 240px; min-width:0; }
  .chip-list { display:flex; flex-wrap:wrap; gap:6px; margin-bottom:10px; }
  .chip { background:#333; border-radius:14px; padding:4px 10px; display:flex; align-items:center; gap:6px; font-size:14px; max-width:100%; }
  .chip span { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .chip button { background:none; border:none; color:#f88; cursor:pointer; font-weight:bold; flex-shrink:0; }
  .add-row { display:flex; gap:6px; flex-wrap:wrap; }
  .add-row input { flex:1 1 140px; min-width:0; padding:8px; font-size:16px; border-radius:6px; border:1px solid #555; background:#222; color:#eee; }
  .add-row button { padding:8px 14px; font-size:15px; border-radius:6px; border:none; background:#4a90d9; color:#fff; cursor:pointer; white-space:nowrap; }
  .settings-row { display:flex; gap:20px; flex-wrap:wrap; align-items:flex-end; margin-bottom:20px; }
  .settings-field { display:flex; flex-direction:column; gap:4px; font-size:13px; color:#aaa; }
  .settings-field input { width:100px; padding:8px; font-size:16px; border-radius:6px; border:1px solid #555; background:#222; color:#eee; }
  .settings-checkbox { justify-content:flex-end; }
  .settings-checkbox label { flex-direction:row; align-items:center; gap:8px; font-size:14px; color:#ccc; cursor:pointer; }
  .settings-checkbox input { width:auto; }
  .gallery { display:grid; grid-template-columns: repeat(auto-fill, minmax(160px, 1fr)); gap:16px; margin-top:16px; }
  .tile { background:#25252b; border-radius:8px; overflow:hidden; position:relative; }
  .tile .badge { position:absolute; top:8px; left:8px; background:#2e8b57; color:#fff; font-size:12px; padding:2px 8px; border-radius:10px; }
  .tile .date { padding:0 8px 8px; font-size:11px; color:#888; }
  .tile img { width:100%; height:150px; object-fit:cover; display:block; }
  .tile .info { padding:8px; display:flex; justify-content:space-between; align-items:center; font-size:12px; gap:8px; }
  .tile .info span { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .tile button { background:#c0392b; border:none; color:#fff; padding:6px 8px; font-size:13px; border-radius:4px; cursor:pointer; flex-shrink:0; }
  #status { margin:10px 0; min-height:20px; color:#8f8; }
  .log-row { display:flex; gap:10px; align-items:center; flex-wrap:wrap; margin-bottom:10px; }
  .log-row select, .log-row button { padding:8px 14px; font-size:15px; border-radius:6px; border:1px solid #555; background:#222; color:#eee; cursor:pointer; }
  #log-box { background:#111; border:1px solid #333; border-radius:6px; padding:10px; margin:0; height:320px; overflow:auto; font-family:monospace; font-size:12px; white-space:pre-wrap; word-break:break-all; }

  @media (max-width: 480px) {
    body { padding:12px; }
    .columns { gap:20px; }
  }
</style>
</head>
<body>
<h1>WallFlow beheer</h1>
<div id="status"></div>

<h2>Tags</h2>
<div class="columns">
  <div class="column">
    <h3>Include</h3>
    <div class="chip-list" id="include-list"></div>
    <div class="add-row">
      <input type="text" id="include-input" placeholder="nieuwe include-tag">
      <button onclick="addTag('include')">Toevoegen</button>
    </div>
  </div>
  <div class="column">
    <h3>Exclude</h3>
    <div class="chip-list" id="exclude-list"></div>
    <div class="add-row">
      <input type="text" id="exclude-input" placeholder="nieuwe exclude-tag">
      <button onclick="addTag('exclude')">Toevoegen</button>
    </div>
  </div>
</div>

<h2>Rotatie</h2>
<div class="settings-row">
  <div class="settings-field">
    <label for="min-dwell-input">Min. bewaartijd (dagen)</label>
    <input type="number" id="min-dwell-input" min="1" max="90">
  </div>
  <div class="settings-field">
    <label for="max-retention-input">Max. bewaartijd (dagen)</label>
    <input type="number" id="max-retention-input" min="1" max="365">
  </div>
  <div class="settings-field">
    <label for="min-favorites-input">Min. favorieten (0 = uit)</label>
    <input type="number" id="min-favorites-input" min="0" max="10000">
  </div>
  <div class="settings-field">
    <label for="clip-min-score-input">AI-filter (tags), min. score % (0 = uit)</label>
    <input type="number" id="clip-min-score-input" min="0" max="100">
  </div>
  <div class="settings-field settings-checkbox">
    <label for="trusted-source-input">
      <input type="checkbox" id="trusted-source-input">
      Alleen vertrouwde fotografiebronnen (experimenteel)
    </label>
  </div>
  <button onclick="saveSettings()">Opslaan</button>
</div>

<h2>Log</h2>
<div class="log-row">
  <select id="log-lines" onchange="loadLog()">
    <option value="100">Laatste 100 regels</option>
    <option value="200" selected>Laatste 200 regels</option>
    <option value="500">Laatste 500 regels</option>
  </select>
  <button onclick="loadLog()">Vernieuwen</button>
  <button id="restart-btn" onclick="restartServer()" style="background:#c0392b;border-color:#c0392b;">Server herstarten</button>
</div>
<pre id="log-box"></pre>

<h2 id="gallery-title">Wallpapers</h2>
<div class="gallery" id="gallery"></div>

<script>
function showStatus(msg, isError) {
  var el = document.getElementById('status');
  el.textContent = msg;
  el.style.color = isError ? '#f88' : '#8f8';
  setTimeout(function() { el.textContent = ''; }, 4000);
}

function renderChips(kind, tags) {
  var container = document.getElementById(kind + '-list');
  container.innerHTML = '';
  tags.forEach(function(tag) {
    var chip = document.createElement('div');
    chip.className = 'chip';
    var span = document.createElement('span');
    span.textContent = tag;
    var btn = document.createElement('button');
    btn.textContent = 'x';
    btn.title = 'Verwijderen';
    btn.onclick = function() { removeTag(kind, tag); };
    chip.appendChild(span);
    chip.appendChild(btn);
    container.appendChild(chip);
  });
}

function loadTags() {
  fetch('/tags').then(function(r) { return r.json(); }).then(function(data) {
    renderChips('include', data.include);
    renderChips('exclude', data.exclude);
  });
}

function addTag(kind) {
  var input = document.getElementById(kind + '-input');
  var tag = input.value.trim();
  if (!tag) { return; }
  fetch('/tags/' + kind, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ tag: tag })
  }).then(function(r) {
    if (!r.ok) { throw new Error('Toevoegen mislukt (status ' + r.status + ')'); }
    return r.json();
  }).then(function(data) {
    renderChips('include', data.include);
    renderChips('exclude', data.exclude);
    input.value = '';
    showStatus('Tag toegevoegd: ' + tag, false);
  }).catch(function(e) { showStatus(e.message, true); });
}

function removeTag(kind, tag) {
  fetch('/tags/' + kind + '/' + encodeURIComponent(tag), { method: 'DELETE' })
    .then(function(r) {
      if (!r.ok) { throw new Error('Verwijderen mislukt (status ' + r.status + ')'); }
      return r.json();
    }).then(function(data) {
      renderChips('include', data.include);
      renderChips('exclude', data.exclude);
      showStatus('Tag verwijderd: ' + tag, false);
    }).catch(function(e) { showStatus(e.message, true); });
}

function loadSettings() {
  fetch('/settings').then(function(r) { return r.json(); }).then(function(data) {
    document.getElementById('min-dwell-input').value = data.min_dwell_days;
    document.getElementById('max-retention-input').value = data.max_retention_days;
    document.getElementById('min-favorites-input').value = data.min_favorites;
    document.getElementById('clip-min-score-input').value = data.clip_min_score;
    document.getElementById('trusted-source-input').checked = !!data.require_trusted_source;
  });
}

function saveSettings() {
  var payload = {
    min_dwell_days: parseInt(document.getElementById('min-dwell-input').value, 10),
    max_retention_days: parseInt(document.getElementById('max-retention-input').value, 10),
    min_favorites: parseInt(document.getElementById('min-favorites-input').value, 10),
    clip_min_score: parseInt(document.getElementById('clip-min-score-input').value, 10),
    require_trusted_source: document.getElementById('trusted-source-input').checked
  };
  fetch('/settings', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload)
  }).then(function(r) {
    if (!r.ok) { throw new Error('Opslaan mislukt (status ' + r.status + ')'); }
    return r.json();
  }).then(function(data) {
    document.getElementById('min-dwell-input').value = data.min_dwell_days;
    document.getElementById('max-retention-input').value = data.max_retention_days;
    document.getElementById('min-favorites-input').value = data.min_favorites;
    document.getElementById('clip-min-score-input').value = data.clip_min_score;
    document.getElementById('trusted-source-input').checked = !!data.require_trusted_source;
    showStatus('Instellingen opgeslagen', false);
  }).catch(function(e) { showStatus(e.message, true); });
}

function loadLog() {
  var n = document.getElementById('log-lines').value;
  fetch('/log?lines=' + encodeURIComponent(n)).then(function(r) {
    if (!r.ok) { throw new Error('Log laden mislukt (status ' + r.status + ')'); }
    return r.text();
  }).then(function(text) {
    var box = document.getElementById('log-box');
    box.textContent = text || '(log is leeg)';
    box.scrollTop = box.scrollHeight;
  }).catch(function(e) { showStatus(e.message, true); });
}

function restartServer() {
  if (!confirm('Server herstarten? Hij is een paar seconden niet bereikbaar.')) { return; }
  var btn = document.getElementById('restart-btn');
  btn.disabled = true;
  fetch('/restart', { method: 'POST' }).then(function(r) {
    if (!r.ok) { throw new Error('Herstarten mislukt (status ' + r.status + ')'); }
    showStatus('Herstarten... even wachten', false);
    waitForServer(0);
  }).catch(function(e) { btn.disabled = false; showStatus(e.message, true); });
}

function waitForServer(attempt) {
  var btn = document.getElementById('restart-btn');
  if (attempt > 30) {
    btn.disabled = false;
    showStatus('Server komt niet terug - controleer de container in Dockhand', true);
    return;
  }
  setTimeout(function() {
    fetch('/settings', { cache: 'no-store' }).then(function(r) {
      if (!r.ok) { throw new Error('nog niet klaar'); }
      btn.disabled = false;
      showStatus('Server is weer bereikbaar', false);
      loadLog();
    }).catch(function() { waitForServer(attempt + 1); });
  }, 2000);
}

var NEW_DAYS = 2;  // zo lang na het downloaden tonen we de markering "Nieuw"

function pad2(n) { return (n < 10 ? '0' : '') + n; }

function formatDate(d) {
  return pad2(d.getDate()) + '-' + pad2(d.getMonth() + 1) + '-' + d.getFullYear();
}

function loadGallery() {
  var listP = fetch('/wallpapers').then(function(r) { return r.json(); });
  // De downloaddatums zijn alleen een extra; zonder blijft de galerij werken.
  var infoP = fetch('/wallpapers-info').then(function(r) { return r.json(); }).catch(function() { return []; });
  Promise.all([listP, infoP]).then(function(results) {
    var data = results[0];
    var downloaded = {};
    results[1].forEach(function(item) { downloaded[item.name] = new Date(item.downloaded_at); });
    var newCount = 0;
    var gallery = document.getElementById('gallery');
    gallery.innerHTML = '';
    data.wallpapers.forEach(function(name) {
      var tile = document.createElement('div');
      tile.className = 'tile';

      var when = downloaded[name];
      var hasDate = when && !isNaN(when.getTime());
      if (hasDate && (Date.now() - when.getTime()) < NEW_DAYS * 86400000) {
        var badge = document.createElement('div');
        badge.className = 'badge';
        badge.textContent = 'Nieuw';
        tile.appendChild(badge);
        newCount++;
      }

      var img = document.createElement('img');
      img.src = '/wallpapers/' + encodeURIComponent(name);
      img.loading = 'lazy';
      img.alt = name;

      var info = document.createElement('div');
      info.className = 'info';

      var label = document.createElement('span');
      label.textContent = name;

      var delBtn = document.createElement('button');
      delBtn.textContent = 'Verwijderen';
      delBtn.onclick = function() { deleteWallpaper(name, tile); };

      info.appendChild(label);
      info.appendChild(delBtn);
      tile.appendChild(img);
      tile.appendChild(info);
      if (hasDate) {
        var dateEl = document.createElement('div');
        dateEl.className = 'date';
        dateEl.textContent = 'Gedownload ' + formatDate(when);
        tile.appendChild(dateEl);
      }
      gallery.appendChild(tile);
    });
    document.getElementById('gallery-title').textContent =
      'Wallpapers' + (newCount > 0 ? ' (' + newCount + ' nieuw)' : '');
  });
}

function deleteWallpaper(name, tile) {
  if (!confirm('Weet je zeker dat je "' + name + '" wilt verwijderen?')) { return; }
  fetch('/wallpapers/' + encodeURIComponent(name), { method: 'DELETE' })
    .then(function(r) {
      if (!r.ok && r.status !== 204) { throw new Error('Verwijderen mislukt (status ' + r.status + ')'); }
      tile.remove();
      showStatus('Verwijderd: ' + name, false);
    }).catch(function(e) { showStatus(e.message, true); });
}

loadTags();
loadSettings();
loadLog();
loadGallery();
</script>
</body>
</html>
"""

LANDING_HTML = """<!DOCTYPE html>
<html lang="nl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>WallFlow</title>
<link rel="icon" type="image/svg+xml" href="__FAVICON__">
<style>
  * { box-sizing: border-box; }
  body { font-family: sans-serif; background:#1b1b1f; color:#eee; padding:40px; margin:0; }
  a { color:#4a90d9; font-size:18px; }
  .preview { margin-top:24px; max-width:480px; }
  .preview img {
    max-width:100%;
    width:100%;
    border-radius:10px;
    box-shadow:0 4px 16px rgba(0,0,0,0.5);
    display:block;
  }
  .preview .caption { color:#888; font-size:12px; margin-top:6px; }

  @media (max-width: 480px) {
    body { padding:20px; }
  }
</style>
</head>
<body>
<h1>WallFlow</h1>
<p><a href="/ui">Tags en wallpapers beheren</a></p>
__PREVIEW_BLOCK__
</body>
</html>
"""


LOG_FILE = Path("/logs/wallflow.log")


def _log(message: str):
    """Schrijft naar hetzelfde logbestand en in hetzelfde formaat als main.log()."""
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {message}"
    print(line, flush=True)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def make_handler(wallpaper_dir: Path, rotation_defaults: dict):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass  # geen aparte requestlogs, wallflow.log blijft leidend

        def _send_json(self, status, payload):
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self):
            length = int(self.headers.get("Content-Length", 0) or 0)
            if length == 0:
                return {}
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))

        def _list_wallpapers(self):
            files = sorted(
                p.name for p in wallpaper_dir.iterdir()
                if p.is_file() and p.suffix.lower() in ALLOWED_EXTENSIONS
            )
            self._send_json(200, {"wallpapers": files})

        def _list_wallpaper_info(self):
            with db.get_connection() as conn:
                rows = db.get_active_wallpapers(conn)
            self._send_json(200, [
                {"name": row["filename"], "downloaded_at": row["downloaded_at"]}
                for row in rows
            ])

        def _resolve_safe_path(self, filename):
            """
            Retourneert het Path-object voor filename, of None als de naam
            ongeldig is (path traversal, verkeerd bestandstype). Stuurt in dat
            geval zelf al de foutrespons.
            """
            filename = unquote(filename)

            # Voorkom path traversal: alleen platte bestandsnamen zonder
            # sub-mappen, en alleen bestanden die echt in wallpaper_dir staan.
            if "/" in filename or "\\" in filename or filename in ("", ".", ".."):
                self.send_error(400, "Ongeldige bestandsnaam")
                return None

            file_path = wallpaper_dir / filename

            if file_path.suffix.lower() not in ALLOWED_EXTENSIONS:
                self.send_error(403, "Bestandstype niet toegestaan")
                return None

            if file_path.parent != wallpaper_dir:
                self.send_error(400, "Ongeldige bestandsnaam")
                return None

            return file_path

        def _serve_file(self, filename):
            file_path = self._resolve_safe_path(filename)

            if file_path is None:
                return

            if not file_path.is_file():
                self.send_error(404, "Niet gevonden")
                return

            content_type = mimetypes.guess_type(str(file_path))[0] or "application/octet-stream"
            data = file_path.read_bytes()

            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _delete_file(self, filename):
            file_path = self._resolve_safe_path(filename)

            if file_path is None:
                return

            if not file_path.is_file():
                self.send_error(404, "Niet gevonden")
                return

            file_path.unlink()
            self.send_response(204)
            self.end_headers()

        def _mark_seen(self, filename):
            filename = unquote(filename)

            if "/" in filename or "\\" in filename or filename in ("", ".", ".."):
                self.send_error(400, "Ongeldige bestandsnaam")
                return

            with db.get_connection() as conn:
                found = db.mark_shown(conn, filename)

            if not found:
                self.send_error(404, "Wallpaper niet gevonden in database")
                return

            _log(f"Gezien gemeld: {filename} (van {self.client_address[0]})")
            self._send_json(200, {"status": "ok"})

        def _serve_log(self, query):
            try:
                lines = int(parse_qs(query).get("lines", ["200"])[0])
            except ValueError:
                lines = 200
            lines = max(1, min(lines, 2000))

            try:
                with open(LOG_FILE, "rb") as f:
                    f.seek(0, 2)
                    size = f.tell()
                    # Alleen het eind van het bestand lezen; het log groeit onbegrensd.
                    f.seek(max(0, size - 512 * 1024))
                    data = f.read()
                text = data.decode("utf-8", errors="replace")
                tail = "\n".join(text.splitlines()[-lines:])
            except FileNotFoundError:
                tail = ""

            body = tail.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _restart(self):
            _log(f"Herstart aangevraagd via /ui (van {self.client_address[0]}).")
            self._send_json(200, {"status": "restarting"})
            # Even wachten zodat de respons de browser nog bereikt; daarna
            # stopt het hele proces en start Docker de container opnieuw.
            threading.Timer(1.0, lambda: os._exit(0)).start()

        def _get_tags(self):
            include_tags, exclude_tags = tags_store.get_tags()
            self._send_json(200, {"include": include_tags, "exclude": exclude_tags})

        def _add_tag(self, kind):
            try:
                payload = self._read_json_body()
            except (ValueError, UnicodeDecodeError):
                self.send_error(400, "Ongeldige JSON-body")
                return

            tag = str(payload.get("tag", "")).strip()
            if not tag:
                self.send_error(400, "Veld 'tag' ontbreekt of is leeg")
                return

            try:
                include_tags, exclude_tags = tags_store.add_tag(kind, tag)
            except ValueError as e:
                self.send_error(400, str(e))
                return

            self._send_json(200, {"include": include_tags, "exclude": exclude_tags})

        def _remove_tag(self, kind, tag):
            tag = unquote(tag)
            if not tag:
                self.send_error(400, "Ongeldige tag")
                return

            removed = tags_store.remove_tag(kind, tag)
            if not removed:
                self.send_error(404, "Tag niet gevonden")
                return

            include_tags, exclude_tags = tags_store.get_tags()
            self._send_json(200, {"include": include_tags, "exclude": exclude_tags})

        def _get_settings(self):
            data = settings_store.get_settings(rotation_defaults)
            self._send_json(200, data)

        def _update_settings(self):
            try:
                payload = self._read_json_body()
            except (ValueError, UnicodeDecodeError):
                self.send_error(400, "Ongeldige JSON-body")
                return

            try:
                data = settings_store.update_settings(payload, rotation_defaults)
            except ValueError as e:
                self.send_error(400, str(e))
                return

            self._send_json(200, data)

        def _serve_ui(self):
            html = UI_HTML.replace("__FAVICON__", FAVICON_DATA_URI)
            body = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _serve_landing(self):
            files = [
                p.name for p in wallpaper_dir.iterdir()
                if p.is_file() and p.suffix.lower() in ALLOWED_EXTENSIONS
            ]

            if files:
                preview_name = random.choice(files)
                preview_block = (
                    '<div class="preview">'
                    f'<img src="/wallpapers/{quote(preview_name)}" alt="{preview_name}">'
                    f'<p class="caption">{preview_name}</p>'
                    "</div>"
                )
            else:
                preview_block = "<p>Nog geen wallpapers beschikbaar.</p>"

            html = LANDING_HTML.replace("__FAVICON__", FAVICON_DATA_URI)
            html = html.replace("__PREVIEW_BLOCK__", preview_block)
            body = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            parsed = urlparse(self.path)
            path = parsed.path

            if path == "/log":
                self._serve_log(parsed.query)
                return

            if path == "/":
                self._serve_landing()
                return

            if path in ("/ui", "/ui/"):
                self._serve_ui()
                return

            if path in ("/wallpapers", "/wallpapers/"):
                self._list_wallpapers()
                return

            if path == "/wallpapers-info":
                self._list_wallpaper_info()
                return

            if path.startswith("/wallpapers/"):
                filename = path[len("/wallpapers/"):]
                self._serve_file(filename)
                return

            if path == "/tags":
                self._get_tags()
                return

            if path == "/settings":
                self._get_settings()
                return

            self.send_error(404, "Niet gevonden")

        def do_POST(self):
            path = urlparse(self.path).path

            if path in ("/tags/include", "/tags/exclude"):
                kind = path.rsplit("/", 1)[-1]
                self._add_tag(kind)
                return

            if path == "/settings":
                self._update_settings()
                return

            if path == "/restart":
                self._restart()
                return

            if path.startswith("/wallpapers/") and path.endswith("/seen"):
                filename = path[len("/wallpapers/"):-len("/seen")].rstrip("/")
                self._mark_seen(filename)
                return

            self.send_error(404, "Niet gevonden")

        def do_DELETE(self):
            path = urlparse(self.path).path

            if path.startswith("/wallpapers/"):
                filename = path[len("/wallpapers/"):]
                self._delete_file(filename)
                return

            if path.startswith("/tags/include/"):
                self._remove_tag("include", path[len("/tags/include/"):])
                return

            if path.startswith("/tags/exclude/"):
                self._remove_tag("exclude", path[len("/tags/exclude/"):])
                return

            self.send_error(404, "Niet gevonden")

    return Handler


class _QuietThreadingHTTPServer(ThreadingHTTPServer):
    """
    Als een client de verbinding voortijdig afbreekt tijdens het versturen
    van een respons, logt de standaard socketserver hiervoor een volledige
    traceback. Dat is geen bug (browser-tab dicht, screensaver al naar de
    volgende afbeelding), dus die specifieke gevallen onderdrukken we hier.
    """

    def handle_error(self, request, client_address):
        exc_value = sys.exc_info()[1]
        if isinstance(exc_value, BENIGN_DISCONNECT_ERRORS):
            return
        super().handle_error(request, client_address)


def start_server(wallpaper_dir: Path, port: int, rotation_defaults: dict) -> ThreadingHTTPServer:
    """
    Start de server in een achtergrond-thread (non-blocking).
    Retourneert het server-object (voor eventuele shutdown).
    """
    handler_cls = make_handler(wallpaper_dir, rotation_defaults)
    server = _QuietThreadingHTTPServer(("0.0.0.0", port), handler_cls)

    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    return server
