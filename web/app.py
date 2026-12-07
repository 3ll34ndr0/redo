from flask import Flask, abort, g, jsonify, make_response, redirect, render_template, request, send_file, url_for
from flask_limiter import Limiter
from contextlib import closing
import sqlite3
import re
import subprocess
import tempfile
import threading
import time
import os
import functools
import hashlib
import urllib.parse

import observability as obs
import access
import fixes
import footer
import guestbook
import stt
import youtube
from reports import DECISIONS, OLD_PROBLEMS, PROBLEMS, ReportStore
from search import Index
from song_requests import SongRequests, clean, song_key

app = Flask(__name__)

# Config
DB_PATH = os.getenv("DB_PATH", "redondos.db")
MUSIC_DIR = os.getenv("LIBRARY_PATH")
# Vocal stems (<song>.mp3, Demucs, same timeline as the songs) for the timing editor; a song
# without one falls back to the song itself. Default: vocals/ next to the songs' folder.
VOCALS_DIR = os.getenv("VOCALS_PATH") or os.path.join(os.path.dirname(os.path.abspath(MUSIC_DIR or ".")), "vocals")
# Band stems (<song>.mp3, Demucs no_vocals, same timeline) for Resaltada: voice + band MIX_BAND_DB
# lower, the band coming in MIX_LEAD_MS before the voice. Default: band/ next to the songs' folder.
BAND_DIR = os.getenv("BAND_PATH") or os.path.join(os.path.dirname(os.path.abspath(MUSIC_DIR or ".")), "band")
MIX_BAND_DB = -3
MIX_LEAD_MS = 1000                    # the band's fade-in, ending where the voice starts
MIX_BITRATE = "128k"
ORIGINAL_LEAD_MS = 300                # Original (/original/): the song fades in this long before the phrase
# /mix/ and /original/ start a phrase this much before the aligner's start (CTC places it a little
# late), never before the previous word's end; starts set by a correction (fixes) don't move.
CTC_START_EARLIER_MS = 100
SNIPPET_DIR = os.getenv("SNIPPET_CACHE_DIR") or os.path.join(app.static_folder, "snippets")
MAX_RESULTS = 10
MAX_CLIP_S = 60
MAX_VOICE_S = MAX_CLIP_S + 10         # the editor's window: the clip plus 5 s on each side
VOICE_RATE = 16000                    # Hz: plenty to see and hear a voice, 32 kB per second
CACHE_MB = int(os.getenv("SNIPPET_CACHE_MB", "300"))   # oldest clips deleted above this
REPORTS_DB = os.getenv("REPORTS_DB", "reports.db")     # clip reports (writable; see reports.py)
REPORTS_RECHECK_S = float(os.getenv("REPORTS_RECHECK_S", "10"))   # how often reviews reach the index
# Timing reports applied at once (provisional fixes, see reports.py). AUTO_APPLY_REPORTS=0 turns it
# off: new reports wait for a review and the provisional ones already stored stop being applied.
AUTO_APPLY = os.getenv("AUTO_APPLY_REPORTS", "1") != "0"
AUTO_APPLY_MAX_SHIFT_MS = 5000        # an edge moved more than this waits for a review (the editor shows ±5 s)
# Each card can show the stanza before, the hit's stanza and the one after,
# and from there the whole song, the clip highlighted.
STANZA_CONTEXT = os.getenv("STANZA_CONTEXT", "0") == "1"
AUTO_APPLY_PER_DAY = int(os.getenv("AUTO_APPLY_PER_DAY", "5"))    # provisional fixes per visitor per day
CLIP_MAX_AGE = 86400                  # seconds clips may be cached (browser, Cloudflare)
MAX_FFMPEG = 2                        # clips cut at the same time; more requests wait
# The site's public address, for the link preview tags (og:url, og:image must be absolute). Behind
# Cloudflare → Traefik the request arrives over http, so it's set in k8s/; locally the request's own.
SITE_URL = os.getenv("SITE_URL", "").rstrip("/")
# The mic button (stt.py): a few seconds of speech, Opus/AAC at the browser's bitrate, is ~100 kB.
MAX_RECORDING_BYTES = 1024 * 1024
# The guestbook (guestbook.py): voice messages up to a minute (the page stops there), ~250 kB in Opus
MAX_MESSAGE_S = 60
MAX_MESSAGE_BYTES = 2 * 1024 * 1024

footer_phrases = footer.Phrases()


def client_ip():
    """The visitor's address. Behind Cloudflare + Traefik the connection comes from the
    proxy, so use the header Cloudflare sets (CF-Connecting-IP), then X-Forwarded-For."""
    forwarded = request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
    return request.headers.get("CF-Connecting-IP") or forwarded or request.remote_addr


# Limits are per visitor, kept in memory: run ONE gunicorn worker (threads are fine).
# Clips: a search page fetches up to 10 at once (Compartir pre-downloads them). The
# application-wide clip limit holds even if someone fakes the IP headers.
limiter = Limiter(client_ip, app=app, storage_uri="memory://")
ffmpeg_slots = threading.BoundedSemaphore(MAX_FFMPEG)

if not os.path.exists(SNIPPET_DIR):
    os.makedirs(SNIPPET_DIR)

obs.init(app, SNIPPET_DIR)      # metrics port, JSON logs, traces (see observability.py)

# Search index over every sung word of every song (a few thousand rows), loaded once
# and rebuilt when the database file changes or when the provisional timing fixes from
# visitors' reports change (checked every REPORTS_RECHECK_S, and right after a report).
_index = {"mtime": None, "rows": None, "baked": set(), "stanzas": {}, "starts_fixed": set(), "fixes": None,
          "checked": 0.0, "index": None, "earlier": {}}
_index_lock = threading.Lock()


def load_base():
    """The search database: its rows, the reports already baked into it (fixes table), the
    stanza of each line ({song: {line: stanza}}) and the words whose start a fix set {(song, tok)}."""
    with obs.tracer.start_as_current_span("index.load"):
        # read-only: on the server the database sits on a read-only mount
        with closing(sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)) as conn:
            try:
                rows = conn.execute("SELECT song, w, start, end, line, tok, orig FROM words ORDER BY song, i").fetchall()
            except sqlite3.OperationalError:     # index built before line numbers: no lines shown
                rows = conn.execute("SELECT song, w, start, end, NULL, i, w FROM words ORDER BY song, i").fetchall()
            try:
                baked = {r for (r,) in conn.execute("SELECT report FROM fixes")}
            except sqlite3.OperationalError:     # built before the fixes table
                baked = set()
            stanzas = {}
            try:
                for song, line, stanza in conn.execute("SELECT DISTINCT song, line, stanza FROM words"
                                                       " WHERE stanza IS NOT NULL"):
                    stanzas.setdefault(song, {})[line] = stanza
            except sqlite3.OperationalError:     # built before stanza numbers: no stanzas shown
                pass
            try:
                starts_fixed = set(conn.execute("SELECT DISTINCT song, tok FROM words WHERE start_fixed"))
            except sqlite3.OperationalError:     # built before start_fixed: every start counts as the aligner's
                starts_fixed = set()
    return rows, baked, stanzas, starts_fixed


def with_fixes(rows, reports_rows):
    """rows with the reports' adjustments applied (web/fixes.py). Returns (rows, applied, problems,
    starts set {(song, tok)}: the first word of each phrase they gave a start)."""
    if not reports_rows:
        return rows, [], [], set()
    words = {}
    for song, _, start, end, _, tok, orig in rows:
        words.setdefault(song, {})[tok] = (orig, start, end)
    times, deleted, applied, problems = fixes.apply(words, [fixes.from_report(r) for r in reports_rows])
    out = [(song, w, round(times[song][tok][0], 3), round(times[song][tok][1], 3), line, tok, orig)
           for song, w, _, _, line, tok, orig in rows if (song, tok) not in deleted]
    starts = set()
    for f in applied:
        toks = [t for t in range(f["first"], f["last"] + 1) if t in times[f["song"]] and (f["song"], t) not in deleted]
        if "start" in f and toks:
            starts.add((f["song"], toks[0]))
    return out, applied, problems, starts


def earlier_starts(rows, starts_fixed):
    """{song: {start_ms: ms}}: how much earlier /mix/ and /original/ start a phrase that begins at a
    word's start (clip_url's ms): CTC_START_EARLIER_MS, cut at the previous word's end; 0 for a
    start a fix set. Other start times (a visitor's own edges) aren't in it: they don't move."""
    out, last = {}, (None, None, 0.0)          # previous (song, tok, end)
    for song, _, start, end, _, tok, _ in rows:
        prev_song, prev_tok, prev_end = last
        if song != prev_song:
            prev_end = 0.0
        elif tok == prev_tok:                 # a token split in several words ("to-to-todo"): same timing
            continue
        ms = int(start * 1000)
        shift = 0 if (song, tok) in starts_fixed else max(0, min(CTC_START_EARLIER_MS, ms - int(prev_end * 1000)))
        song_out = out.setdefault(song, {})
        song_out[ms] = min(shift, song_out.get(ms, shift))
        last = (song, tok, end)
    return out


def get_index():
    now = time.monotonic()
    mtime = os.path.getmtime(DB_PATH)
    if _index["mtime"] == mtime and now - _index["checked"] < REPORTS_RECHECK_S:
        return _index["index"]
    with _index_lock:
        t0 = time.perf_counter()
        base_changed = _index["mtime"] != mtime
        if base_changed:
            _index["rows"], _index["baked"], _index["stanzas"], _index["starts_fixed"] = load_base()
        reports_rows = [r for r in reports.applied() if fixes.report_key(r) not in _index["baked"]
                        and (AUTO_APPLY or r["status"] in ("accepted", "deleted"))] if reports else []
        _index["checked"] = now
        if base_changed or reports_rows != _index["fixes"]:
            rows, applied, problems, starts = with_fixes(_index["rows"], reports_rows)
            ix = Index(rows, _index["stanzas"])
            _index.update(mtime=mtime, fixes=reports_rows, index=ix,
                          earlier=earlier_starts(rows, _index["starts_fixed"] | starts))
            obs.INDEX_SONGS.set(len(ix.songs))
            obs.INDEX_WORDS.set(len(rows))
            obs.INDEX_LOADED.set_to_current_time()
            obs.log("index_loaded", songs=len(ix.songs), words=len(rows), provisional_fixes=len(applied),
                    fix_problems=problems or None, duration_ms=round((time.perf_counter() - t0) * 1000))
    return _index["index"]


def title(song):
    return song.replace('_', ' ').title()


def clock(seconds):
    return f"{int(seconds) // 60}:{int(seconds) % 60:02d}"


def file_name(song, tokens):
    """'La Bestia Pop - A brillar mi amor.mp3': song + the highlighted words, safe for any OS."""
    words = re.sub(r"[^\w\s'-]", "", " ".join(w for w, marked, _ in tokens if marked))
    words = " ".join(words.split())[:60].strip()
    return f"{title(song)} - {words}.mp3" if words else f"{title(song)}.mp3"


def has_mix(song):
    """Both stems on the server: Resaltada can be made."""
    return all(os.path.exists(os.path.join(d, f"{song}.mp3")) for d in (VOCALS_DIR, BAND_DIR))


def clip_url(song, start, end):
    return url_for('clip', song=song, start_ms=int(start * 1000), end_ms=int(end * 1000))


# Clip reports need a writable place; without one the site still works, /report answers 503.
try:
    reports = ReportStore(REPORTS_DB)
except sqlite3.Error as e:
    reports = None
    obs.log("reports_unavailable", level="error", path=REPORTS_DB, error=repr(e))


# Songs visitors ask for: same file, own table. Without it the page doesn't offer the form.
try:
    song_requests = SongRequests(REPORTS_DB)
except sqlite3.Error as e:
    song_requests = None
    obs.log("song_requests_unavailable", level="error", path=REPORTS_DB, error=repr(e))


# The guestbook: same file, own tables. Without it the page doesn't show the section.
try:
    guestbook_store = guestbook.Guestbook(REPORTS_DB)
except sqlite3.Error as e:
    guestbook_store = None
    obs.log("guestbook_unavailable", level="error", path=REPORTS_DB, error=repr(e))


# Load the search index now, while the pod starts (the startup probe waits for it), so
# /healthz and the first search don't pay for it: ~1 s with the pod's CPU limit.
try:
    get_index()
except Exception as e:      # /healthz will report it (500) and the probes keep the pod out
    obs.log("index_load_failed", level="error", error=repr(e))


@functools.cache
def _static_version(filename):
    with open(os.path.join(app.static_folder, filename), 'rb') as f:
        return hashlib.sha256(f.read()).hexdigest()[:12]


@app.template_global()
def static_url(filename):
    """A page's script with its content's hash in the URL (?v=): a new version is a new URL, so
    neither browsers nor Cloudflare serve an old copy (or a 404 cached before a deploy)."""
    return url_for('static', filename=filename, v=_static_version(filename))


@app.context_processor
def site_url():
    return {'site_url': SITE_URL or request.url_root.rstrip("/"), 'voice_search': stt.enabled(),
            'footer_phrase': footer_phrases.pick(),
            'guestbook_voice': guestbook_store is not None and stt.enabled(guestbook.key_env())}


MONTHS = "ene feb mar abr may jun jul ago sep oct nov dic".split()


@app.template_global()
def guestbook_messages():
    """The approved guestbook messages, oldest first, with a short date ('26 nov'); None: no guestbook."""
    if guestbook_store is None:
        return None
    try:
        rows = guestbook_store.shown()
    except sqlite3.Error as e:
        obs.log("guestbook_unavailable", level="error", error=repr(e))
        return []
    for r in rows:
        r['date'] = f"{int(r['created_at'][8:10])} {MONTHS[int(r['created_at'][5:7]) - 1]}"
    return rows


@app.route('/')
def index():
    return render_template('index.html')


@app.route('/healthz')
def healthz():
    """For the Kubernetes probes: the search database can be loaded. Not logged or traced."""
    get_index()
    return "ok"


@app.errorhandler(429)
def too_many_requests(e):
    return "Demasiadas búsquedas seguidas. Esperá un minuto y probá de nuevo.", 429


@app.route('/search', methods=['GET', 'POST'])
@limiter.limit("30/minute;300/hour")
def search():
    user_query = request.values.get('lyric', '').strip()
    ix = get_index()
    t0 = time.perf_counter()
    with obs.tracer.start_as_current_span("search") as span:
        hits = ix.search(user_query, MAX_RESULTS)
        span.set_attribute("search.results", len(hits))
    seconds = time.perf_counter() - t0
    results = []
    for hit in hits:
        if not os.path.exists(os.path.join(MUSIC_DIR, f"{hit.song}.mp3")):
            continue
        tokens = ix.line_tokens(hit)
        results.append({
            'song': title(hit.song),
            'kind': hit.kind,
            'tokens': tokens,
            'stanzas': ix.stanzas_around(hit) if STANZA_CONTEXT else [],
            'filename': file_name(hit.song, tokens),
            'time': clock(hit.start),
            'clip': clip_url(hit.song, hit.start, hit.end),
            'mix': has_mix(hit.song),          # Resaltada | Original, Resaltada first
            'others': [{'time': clock(o.start), 'clip': clip_url(o.song, o.start, o.end)} for o in hit.others],
        })
    exact = any(r['kind'] != 'approx' for r in results)     # 'partial' = what was typed, completed
    # outcome = the best result's kind: exact > partial (completed) > approx (typos/closest line) > none
    kinds = {r['kind'] for r in results}
    outcome = next((k for k in ('exact', 'partial', 'approx') if k in kinds), 'none')
    obs.SEARCHES.labels(outcome).inc()
    obs.SEARCH_SECONDS.observe(seconds)
    obs.log("search", query=user_query[:200], results=len(results), outcome=outcome,
            top_song=hits[0].song if hits else None, duration_ms=round(seconds * 1000, 1))
    return render_template('index.html', query=user_query, results=results, exact=exact, searched=True,
                           can_request=bool(user_query) and not exact and song_requests is not None)


@app.route('/suggest')
@limiter.limit("120/minute")
def suggest():
    return jsonify([{'text': text, 'song': title(song)} for text, song in get_index().suggest(request.args.get('q', ''))])


@app.route('/transcribe', methods=['POST'])
@limiter.limit("6/minute;60/day")
# Every transcription is a paid API call: a cap for the whole site too (holds with faked IP headers)
@limiter.shared_limit("500/day", scope="all-transcriptions", key_func=lambda: "all")
def transcribe():
    """The mic button: a recording (multipart field "audio") → {"text": what was said}."""
    if not stt.configured():
        abort(404)
    if not stt.enabled():
        return jsonify(error="no_credit"), 503
    audio, data = recording(MAX_RECORDING_BYTES)
    t0 = time.perf_counter()
    try:
        with obs.tracer.start_as_current_span("stt"):
            text = stt.transcribe(data, audio.filename or 'grabacion', audio.mimetype)
    except stt.Unavailable as e:
        no_credit = isinstance(e, stt.NoCredit)
        outcome = 'no_credit' if no_credit else 'failed'
        obs.TRANSCRIPTIONS.labels(outcome).inc()
        obs.log("transcribe", level="error", outcome=outcome, error=str(e), bytes=len(data))
        # 503: the page hides the mic button (the server hides it too, for stt.NO_CREDIT_PAUSE_S)
        return (jsonify(error="no_credit"), 503) if no_credit else (jsonify(error="unavailable"), 502)
    outcome = 'text' if text else 'empty'
    obs.TRANSCRIPTIONS.labels(outcome).inc()
    obs.log("transcribe", outcome=outcome, text=text[:200], bytes=len(data),
            duration_ms=round((time.perf_counter() - t0) * 1000))
    return jsonify(text=text[:200])


def recording(max_bytes):
    """The uploaded recording (multipart field "audio"): (FileStorage, bytes), or abort 400/413."""
    if (request.content_length or 0) > max_bytes + 4096:     # before reading it
        abort(413)
    audio = request.files.get('audio')
    if audio is None or not (audio.mimetype or '').startswith('audio/'):
        abort(400, "audio file expected")
    data = audio.read(max_bytes + 1)
    if not data or len(data) > max_bytes:
        abort(413 if data else 400)
    return audio, data


def from_our_page():
    """A form post (multipart) from our own page: when the browser says where it comes from, this
    host (another site's form can post multipart without asking, unlike JSON: see same_origin)."""
    origin = request.headers.get('Origin')
    if origin and urllib.parse.urlsplit(origin).netloc != request.host:
        return False
    return request.headers.get('Sec-Fetch-Site', 'same-origin') in ('same-origin', 'none')


@app.route('/guestbook', methods=['POST'])
@limiter.limit("3/minute;10/day")
# each message is a paid transcription and a recording on the reports' small volume (holds with faked IP headers)
@limiter.shared_limit("100/day", scope="all-guestbook", key_func=lambda: "all")
def guestbook_message():
    """A voice message for the guestbook (multipart "audio", optional "seconds"): transcribed and stored
    pending → 201 {"id", "text"}; nothing heard → 200 {"text": ""}, not stored."""
    if guestbook_store is None or not stt.configured(guestbook.key_env()):
        abort(404)
    if not from_our_page():
        abort(403)
    if not stt.enabled(guestbook.key_env()):
        return jsonify(error="no_credit"), 503
    audio, data = recording(MAX_MESSAGE_BYTES)
    try:
        seconds = round(min(max(float(request.form.get('seconds', '')), 0), MAX_MESSAGE_S + 5), 1)
    except ValueError:
        seconds = None
    t0 = time.perf_counter()
    try:
        with obs.tracer.start_as_current_span("stt"):
            text = stt.transcribe(data, audio.filename or 'mensaje', audio.mimetype, key_env=guestbook.key_env())
    except stt.Unavailable as e:
        outcome = 'no_credit' if isinstance(e, stt.NoCredit) else 'failed'
        obs.GUESTBOOK_MESSAGES.labels(outcome).inc()
        obs.log("guestbook_message", level="error", outcome=outcome, error=str(e), bytes=len(data))
        return (jsonify(error="no_credit"), 503) if outcome == 'no_credit' else (jsonify(error="unavailable"), 502)
    text = guestbook.clean(text, guestbook.MAX_TEXT)
    duration_ms = round((time.perf_counter() - t0) * 1000)
    if not text:
        obs.GUESTBOOK_MESSAGES.labels('empty').inc()
        obs.log("guestbook_message", outcome='empty', bytes=len(data), seconds=seconds, duration_ms=duration_ms)
        return jsonify(text="")
    message_id = guestbook_store.add(text, seconds, data, audio.mimetype)
    obs.GUESTBOOK_MESSAGES.labels('stored').inc()
    obs.log("guestbook_message", outcome='stored', id=message_id, text=text[:200], bytes=len(data), seconds=seconds,
            duration_ms=duration_ms)
    return jsonify(id=message_id, text=text), 201


@app.route('/guestbook/text', methods=['POST'])
@limiter.limit("2/minute;5/day")
# written text costs nothing to send, so fewer than voice; it all waits in quarantine for a person
@limiter.shared_limit("50/day", scope="all-guestbook-text", key_func=lambda: "all")
def guestbook_text():
    """The fallback when the voice can't be used: a written message, JSON {"text", "website"}.
    Untrusted: kept exactly as typed in QUARANTINE (guestbook.quarantine), never shown on the page until
    an admin publishes it from /admin/messages → 202 {"status": "quarantined"}. "website" is a field
    people never see: a bot that fills it gets the same answer and nothing is kept."""
    if guestbook_store is None:
        abort(404)
    if (request.content_length or 0) > 8192:
        abort(413)
    if not same_origin():               # JSON only: another site's form can't send it
        abort(403)
    data = request.get_json(silent=True)
    raw = data.get('text') if isinstance(data, dict) else None
    if not isinstance(raw, str) or not raw.strip():
        abort(400, "text expected")
    if len(raw) > guestbook.MAX_WRITTEN:
        abort(413)
    if data.get('website'):
        obs.GUESTBOOK_WRITTEN.labels('trap').inc()
        obs.log("guestbook_written", outcome='trap', chars=len(raw))
        return jsonify(status="quarantined"), 202
    kept = guestbook_store.quarantine(raw)
    if kept is None:
        obs.GUESTBOOK_WRITTEN.labels('full').inc()
        obs.log("guestbook_written", level="warning", outcome='full', chars=len(raw))
        return jsonify(error="full"), 503
    row_id, repeated = kept
    outcome = 'repeated' if repeated else 'quarantined'
    obs.GUESTBOOK_WRITTEN.labels(outcome).inc()
    # never the text itself in the logs: whatever it holds stays in the quarantine
    obs.log("guestbook_written", outcome=outcome, id=row_id, chars=len(raw),
            flags=guestbook_store.quarantined_one(row_id)['flags'] or None)
    return jsonify(status="quarantined"), 202


def prune_cache():
    """Delete the oldest clips while the cache is over CACHE_MB (to 80% of it)."""
    files = []
    for entry in os.scandir(SNIPPET_DIR):
        if entry.is_file():
            st = entry.stat()
            files.append((st.st_mtime, st.st_size, entry.path))
    total = sum(size for _, size, _ in files)
    if total <= CACHE_MB * 2**20:
        return
    for _, size, path in sorted(files):
        if total <= CACHE_MB * 2**20 * 0.8:
            break
        try:
            os.remove(path)
            total -= size
        except OSError:
            pass


_cuts = {"n": 0}


def cut(ffmpeg_args, output_path, song, start_ms, end_ms):
    """Runs ffmpeg into a temporary file, then moves it to output_path: concurrent requests
    never see a half-written file. At most MAX_FFMPEG at once. Returns (result, ffmpeg_ms)."""
    obs.FFMPEG_ACTIVE.inc()
    try:
        with ffmpeg_slots, obs.tracer.start_as_current_span("clip.ffmpeg") as span:
            span.set_attribute("clip.song", song)
            t0 = time.perf_counter()
            fd, tmp_path = tempfile.mkstemp(suffix=os.path.splitext(output_path)[1], dir=SNIPPET_DIR)
            os.close(fd)
            error = None
            try:
                run = subprocess.run(['ffmpeg', '-v', 'error', '-y', *ffmpeg_args, tmp_path],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=30)
                if run.returncode != 0:
                    error = f"exit {run.returncode}: {run.stderr.decode(errors='replace')[-500:]}"
            except subprocess.TimeoutExpired:
                error = "timeout after 30 s"
            if error is None:
                os.replace(tmp_path, output_path)
            else:
                os.remove(tmp_path)
                span.set_status(obs.trace.Status(obs.trace.StatusCode.ERROR, error))
            seconds = time.perf_counter() - t0
    finally:
        obs.FFMPEG_ACTIVE.dec()
    obs.FFMPEG_SECONDS.observe(seconds)
    if error:
        obs.log("clip_failed", level="error", song=song, start_ms=start_ms, end_ms=end_ms, error=error)
    _cuts["n"] += 1
    if _cuts["n"] % 50 == 0:
        prune_cache()
    return ('cut' if error is None else 'failed'), round(seconds * 1000)


@app.route('/clip/<song>/<int:start_ms>-<int:end_ms>.mp3')
@limiter.limit("60/minute;600/hour")
@limiter.shared_limit("600/minute", scope="all-clips", key_func=lambda: "all")
def clip(song, start_ms, end_ms):
    """The sung phrase from start to end (ms), exactly (no padding: visitors' timing fixes make the
    edges right), cut on first request and cached.

    ?name=<file name> sends it as a download with that name (Descargar button).
    """
    kind = 'download' if request.args.get('name') else 'play'
    if song not in get_index().songs or not 0 <= start_ms < end_ms <= start_ms + MAX_CLIP_S * 1000:
        abort(404)
    start, end = start_ms / 1000, end_ms / 1000
    # File name includes the exact timing (ms), so a rebuilt index never serves stale clips
    output_path = os.path.join(SNIPPET_DIR, f"{song.replace(' ', '_')}_{start_ms}_{end_ms}.mp3")
    input_path = os.path.join(MUSIC_DIR, f"{song}.mp3")
    result, ffmpeg_ms = 'cached', None
    if not os.path.exists(output_path):
        if not os.path.exists(input_path):
            abort(404)
        # Fast clip: copies the mp3 frames, no re-encoding
        result, ffmpeg_ms = cut(['-ss', str(start), '-to', str(end),
                                 '-i', input_path, '-c', 'copy'], output_path, song, start_ms, end_ms)
    obs.CLIPS.labels(result, kind).inc()
    obs.log("clip", song=song, start_ms=start_ms, end_ms=end_ms, result=result, kind=kind, ffmpeg_ms=ffmpeg_ms)
    if not os.path.exists(output_path):
        abort(500)
    # The URL holds the exact timing, so a clip never changes: browsers and Cloudflare may keep it
    name = os.path.basename(request.args.get('name', ''))
    if name:
        return send_file(output_path, mimetype='audio/mpeg', as_attachment=True, download_name=name, max_age=CLIP_MAX_AGE)
    return send_file(output_path, mimetype='audio/mpeg', max_age=CLIP_MAX_AGE)


def send_mixed(song, start_ms, end_ms, kind, inputs, ffmpeg_args):
    """A version of the phrase start..end (ms) re-encoded by ffmpeg, from the files `inputs` (404 if
    one is missing); cut on first request and cached under kind. The phrase starts earlier when
    start_ms is the aligner's start of a word (earlier_starts): ffmpeg_args(start) gives the
    arguments (without the output) for the start used. ?name=<file name>: a download with that name."""
    if song not in get_index().songs or not 0 <= start_ms < end_ms <= start_ms + MAX_CLIP_S * 1000:
        abort(404)
    start_ms -= _index["earlier"].get(song, {}).get(start_ms, 0)
    name = os.path.basename(request.args.get('name', ''))
    output_path = os.path.join(SNIPPET_DIR, f"{kind}_{song.replace(' ', '_')}_{start_ms}_{end_ms}.mp3")
    kind += '_download' if name else '_play'
    result, ffmpeg_ms = 'cached', None
    if not os.path.exists(output_path):
        if not all(os.path.exists(path) for path in inputs):
            abort(404)
        result, ffmpeg_ms = cut(ffmpeg_args(start_ms), output_path, song, start_ms, end_ms)
    obs.CLIPS.labels(result, kind).inc()
    obs.log("clip", song=song, start_ms=start_ms, end_ms=end_ms, result=result, kind=kind, ffmpeg_ms=ffmpeg_ms)
    if not os.path.exists(output_path):
        abort(500)
    if name:
        return send_file(output_path, mimetype='audio/mpeg', as_attachment=True, download_name=name, max_age=CLIP_MAX_AGE)
    return send_file(output_path, mimetype='audio/mpeg', max_age=CLIP_MAX_AGE)


@app.route('/mix/<song>/<int:start_ms>-<int:end_ms>.mp3')
@limiter.limit("60/minute;600/hour")
@limiter.shared_limit("600/minute", scope="all-clips", key_func=lambda: "all")
def mix(song, start_ms, end_ms):
    """Resaltada: the phrase start..end (ms) from the vocal stem, over the band stem MIX_BAND_DB
    lower. The band starts MIX_LEAD_MS earlier with a fade-in of that length, so it's at its full
    level when the voice comes in; both stop at end. The file is MIX_LEAD_MS longer than the clip
    (less near the song's start). MIX_BITRATE stereo. 404 without both stems."""
    voice_path, band_path = (os.path.join(d, f"{song}.mp3") for d in (VOCALS_DIR, BAND_DIR))

    def args(start):
        lead = min(MIX_LEAD_MS, start)
        band = f"[0:a]volume={MIX_BAND_DB}dB" + (f",afade=t=in:st=0:d={lead / 1000}" if lead else "") + "[b]"
        # the voice copies are mono: on both sides at their own level (aformat's upmix is 3 dB lower)
        voice = f"[1:a]aformat=channel_layouts=mono,pan=stereo|c0=c0|c1=c0,adelay={lead}:all=1[v]"
        # -ss before -i while re-encoding is exact; amix without normalize keeps both levels as they are
        return ['-ss', str((start - lead) / 1000), '-t', str((end_ms - start + lead) / 1000), '-i', band_path,
                '-ss', str(start / 1000), '-t', str((end_ms - start) / 1000), '-i', voice_path,
                '-filter_complex', f"{band};{voice};[b][v]amix=inputs=2:duration=first:normalize=0[out]",
                '-map', '[out]', '-map_metadata', '-1', '-c:a', 'libmp3lame', '-b:a', MIX_BITRATE, '-f', 'mp3']
    return send_mixed(song, start_ms, end_ms, 'mix', [voice_path, band_path], args)


@app.route('/original/<song>/<int:start_ms>-<int:end_ms>.mp3')
@limiter.limit("60/minute;600/hour")
@limiter.shared_limit("600/minute", scope="all-clips", key_func=lambda: "all")
def original(song, start_ms, end_ms):
    """Original as visitors get it: the song from ORIGINAL_LEAD_MS before the phrase (less near the
    song's start), fading in over that lead, to its end. The phrase's start as in send_mixed. MIX_BITRATE stereo. /clip/ stays the exact
    phrase (the admin's review plays it)."""
    music_path = os.path.join(MUSIC_DIR, f"{song}.mp3")

    def args(start):
        lead = min(ORIGINAL_LEAD_MS, start)
        fade = ['-af', f"afade=t=in:st=0:d={lead / 1000}"] if lead else []
        return ['-ss', str((start - lead) / 1000), '-t', str((end_ms - start + lead) / 1000), '-i', music_path,
                *fade, '-map', '0:a', '-map_metadata', '-1', '-c:a', 'libmp3lame', '-b:a', MIX_BITRATE, '-f', 'mp3']
    return send_mixed(song, start_ms, end_ms, 'original', [music_path], args)


@app.route('/voice/<song>/<int:start_ms>-<int:end_ms>.wav')
@limiter.limit("30/minute;300/hour")
@limiter.shared_limit("600/minute", scope="all-clips", key_func=lambda: "all")
def voice(song, start_ms, end_ms):
    """The singer alone from start to end (ms), no padding, for the timing editor of
    ¿No coincide?: mono 16-bit WAV (no codec delay: sample 0 is exactly start_ms), from
    the vocal stem, or from the song if there is none (header X-Voice-Source says which)."""
    if song not in get_index().songs or not 0 <= start_ms < end_ms <= start_ms + MAX_VOICE_S * 1000:
        abort(404)
    source, input_path = 'vocals', os.path.join(VOCALS_DIR, f"{song}.mp3")
    if not os.path.exists(input_path):
        source, input_path = 'song', os.path.join(MUSIC_DIR, f"{song}.mp3")
    output_path = os.path.join(SNIPPET_DIR, f"voice_{source}_{song.replace(' ', '_')}_{start_ms}_{end_ms}.wav")
    result, ffmpeg_ms = 'cached', None
    if not os.path.exists(output_path):
        if not os.path.exists(input_path):
            abort(404)
        # -ss before -i while re-encoding is exact; bitexact keeps the header a plain 44 bytes
        result, ffmpeg_ms = cut(['-ss', str(start_ms / 1000), '-t', str((end_ms - start_ms) / 1000), '-i', input_path,
                                 '-map', '0:a', '-map_metadata', '-1', '-ac', '1', '-ar', str(VOICE_RATE),
                                 '-c:a', 'pcm_s16le', '-fflags', '+bitexact', '-f', 'wav'],
                                output_path, song, start_ms, end_ms)
    obs.CLIPS.labels(result, 'voice').inc()
    obs.log("clip", song=song, start_ms=start_ms, end_ms=end_ms, result=result, kind='voice', source=source,
            ffmpeg_ms=ffmpeg_ms)
    if not os.path.exists(output_path):
        abort(500)
    response = send_file(output_path, mimetype='audio/wav', max_age=CLIP_MAX_AGE)
    response.headers['X-Voice-Source'] = source
    return response


SHARE_RESULTS = {'shared', 'cancelled', 'failed'}


@app.route('/event', methods=['POST'])
@limiter.limit("30/minute")
def event():
    """What happened after Compartir (only the page knows): {"type": "share", "result": ...}."""
    data = request.get_json(silent=True, force=True) or {}
    if data.get('type') != 'share' or data.get('result') not in SHARE_RESULTS:
        abort(400)
    obs.SHARES.labels(data['result']).inc()
    obs.log("share", result=data['result'], song=str(data.get('song', ''))[:100] or None)
    return '', 204


def _ms(value, name):
    """A time in ms from the request: an int ≥ 0 (or abort 400)."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        abort(400, f"{name}: integer milliseconds expected")
    return value


def _clip_range(start_ms, end_ms, name):
    if not start_ms < end_ms <= start_ms + MAX_CLIP_S * 1000:
        abort(400, f"{name}: start must be before end, at most {MAX_CLIP_S} s apart")


@app.route('/report', methods=['POST'])
@limiter.limit("10/minute;50/day")
def report():
    """A visitor says a clip doesn't match (the ¿No coincide? panel of a card).

    {"song", "start_ms", "end_ms": the clip as served; "problem": one of reports.PROBLEMS;
     "fixed_start_ms", "fixed_end_ms": optional adjustment; "query", "line": context}
    """
    if reports is None:
        abort(503)
    data = request.get_json(silent=True, force=True)
    if not isinstance(data, dict):
        abort(400, "JSON object expected")
    song = data.get('song')
    if song not in get_index().songs:
        abort(400, "unknown song")
    if data.get('problem') not in PROBLEMS:
        abort(400, "unknown problem")
    start_ms, end_ms = _ms(data.get('start_ms'), "start_ms"), _ms(data.get('end_ms'), "end_ms")
    _clip_range(start_ms, end_ms, "clip")
    fixed_start, fixed_end = data.get('fixed_start_ms'), data.get('fixed_end_ms')
    if (fixed_start is None) != (fixed_end is None):
        abort(400, "fixed_start_ms and fixed_end_ms go together")
    if fixed_start is not None:
        fixed_start, fixed_end = _ms(fixed_start, "fixed_start_ms"), _ms(fixed_end, "fixed_end_ms")
        _clip_range(fixed_start, fixed_end, "fixed")
    text = lambda key: str(data.get(key) or '')[:200] or None
    row = {'song': song, 'start_ms': start_ms, 'end_ms': end_ms, 'problem': data['problem'],
           'fixed_start_ms': fixed_start, 'fixed_end_ms': fixed_end, 'query': text('query'), 'line': text('line'),
           'db_version': time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(_index["mtime"])) if _index["mtime"] else None}
    words = phrase_words(song, start_ms, end_ms)
    if words:
        row.update(first_tok=words[0].tok, last_tok=words[-1].tok, first_word=words[0].orig, last_word=words[-1].orig)
    # A timing correction is applied at once (provisional) until someone reviews it
    auto_apply = auto_apply_decision(row, words)
    provisional = auto_apply == 'applied'
    if provisional:
        row['status'] = 'provisional'
    report_id = reports.add(row)
    if provisional:
        _index["checked"] = 0.0     # the next search (the visitor's own, maybe) already has it
    obs.CLIP_REPORTS.labels(row['problem']).inc()
    obs.log("clip_report", id=report_id, song=song, problem=row['problem'], start_ms=start_ms, end_ms=end_ms,
            shift_start_ms=None if fixed_start is None else fixed_start - start_ms,
            shift_end_ms=None if fixed_end is None else fixed_end - end_ms, auto_apply=auto_apply)
    return jsonify(id=report_id, provisional=provisional), 201


@app.route('/request-song', methods=['POST'])
@limiter.limit("5/minute;20/day")
# Whole site (holds with faked IP headers): the requests live on the reports' small volume
@limiter.shared_limit("300/day", scope="all-song-requests", key_func=lambda: "all")
def request_song():
    """A visitor asks for a song the search didn't find: {"title", "artist" (optional), "query"}.
    The request is stored at once; the answer has the YouTube videos that may be it, to confirm one
    (none without a key, or when YouTube doesn't answer)."""
    if song_requests is None:
        abort(503)
    if not same_origin():
        abort(403)
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        abort(400, "JSON object expected")
    title_, artist = clean(data.get('title'), 120), clean(data.get('artist'), 120)
    if not song_key(title_, artist):
        abort(400, "title expected")
    query = clean(data.get('query'), 200) or None
    request_id, new = song_requests.add(title_, artist, query)
    obs.SONG_REQUESTS.labels('new' if new else 'repeated').inc()
    obs.log("song_request", id=request_id, title=title_, artist=artist or None, query=query, new=new)
    return jsonify(id=request_id, videos=request_videos(request_id, title_, artist)), 201


def request_videos(request_id, title_, artist):
    videos = song_requests.videos(request_id)
    if videos or not youtube.configured():
        return videos
    try:
        videos = youtube.search(f"{title_} {artist}".strip())
    except youtube.Unavailable as e:
        obs.YOUTUBE_SEARCHES.labels('failed').inc()
        obs.log("youtube_search", level="error", id=request_id, error=str(e))
        return []
    song_requests.set_videos(request_id, videos)
    obs.YOUTUBE_SEARCHES.labels('found' if videos else 'none').inc()
    obs.log("youtube_search", id=request_id, results=len(videos))
    return videos


@app.route('/request-song/<int:request_id>/video', methods=['POST'])
@limiter.limit("10/minute;40/day")
def confirm_request_video(request_id):
    """The visitor says which of the offered videos is the song: {"video_id"}."""
    if song_requests is None:
        abort(503)
    if not same_origin():
        abort(403)
    data = request.get_json(silent=True)
    video_id = data.get('video_id') if isinstance(data, dict) else None
    if not isinstance(video_id, str) or not youtube.VIDEO_ID.fullmatch(video_id):
        abort(400, "video_id expected")
    if not song_requests.confirm(request_id, video_id):
        abort(404)
    obs.log("song_request_video", id=request_id, video_id=video_id)
    return '', 204


# Provisional fixes made per visitor today: {(visitor, day): n}, in memory like the rate limits
_auto_applied = {}
_auto_applied_lock = threading.Lock()


def auto_apply_decision(row, words):
    """Whether a report becomes a provisional fix: 'applied', or why not (logged)."""
    if row['problem'] != 'timing' or row['fixed_start_ms'] is None:
        return 'not_timing'
    if (row['fixed_start_ms'], row['fixed_end_ms']) == (row['start_ms'], row['end_ms']):
        return 'unchanged'
    if not words:
        return 'words_not_found'
    if not AUTO_APPLY:
        return 'off'
    if max(abs(row['fixed_start_ms'] - row['start_ms']), abs(row['fixed_end_ms'] - row['end_ms'])) > AUTO_APPLY_MAX_SHIFT_MS:
        return 'too_far'
    day = time.strftime("%Y-%m-%d", time.gmtime())
    key = (client_ip(), day)
    with _auto_applied_lock:
        for k in [k for k in _auto_applied if k[1] != day]:
            del _auto_applied[k]
        if _auto_applied.get(key, 0) >= AUTO_APPLY_PER_DAY:
            return 'visitor_limit'
        _auto_applied[key] = _auto_applied.get(key, 0) + 1
    return 'applied'


def phrase_words(song, start_ms, end_ms):
    """The words a served clip was made of ([search.Word], first to last), or None.

    Clip URLs hold int(start * 1000) of the phrase's first word and int(end * 1000) of its
    last (clip_url), so the served times identify them while the index hasn't changed
    (±1 ms: float rounding). None for a page from before a database or fix change.
    """
    words = get_index().songs[song]
    for i, w in enumerate(words):
        if abs(int(w.start * 1000) - start_ms) <= 1:
            for j in range(i, len(words)):
                if abs(int(words[j].end * 1000) - end_ms) <= 1:
                    return words[i:j + 1]
    return None


# ------------------------------------------------------------------ admin (behind Cloudflare Access)

admin_access = access.Verifier()

PROBLEM_LABELS = {'timing': 'Está mal cortado', 'wrong_phrase': 'No es esta frase',
                  'unsure': 'Quisió... (No sabe, no responde)',
                  'starts_late': 'Empieza tarde', 'starts_early': 'Empieza antes',
                  'ends_early': 'Termina antes', 'ends_late': 'Termina tarde'}
assert set(PROBLEM_LABELS) == set(PROBLEMS) | set(OLD_PROBLEMS)
STATUS_LABELS = {None: 'Sin revisar', 'provisional': 'Aplicado provisoriamente',
                 'accepted': 'Ajuste aplicado', 'deleted': 'Palabras borradas', 'revoked': 'Revisado'}
# The admin's choices (reports.DECISIONS), in the order the page shows them
DECISION_LABELS = {'apply': 'Aplicar el ajuste', 'delete': 'Borrar las palabras', 'lyrics': 'Corregí la letra',
                   'chorus': 'Agregué el coro', 'leave': 'Algo corrido, dejarlo', 'other': 'Otro arreglo',
                   'nothing': 'Está bien así'}
assert set(DECISION_LABELS) == set(DECISIONS)
PENDING = (None, 'provisional')       # what still needs a review


def admin_only(view):
    """Only with a valid Cloudflare Access token (access.py); anyone else gets 404, as if the
    page didn't exist. The admin's email is in g.admin. Never cached, never indexed."""
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        g.admin = admin_access.admin(request.headers)
        if g.admin is None:
            abort(404)
        response = make_response(view(*args, **kwargs))
        response.headers['Cache-Control'] = 'no-store'
        response.headers['X-Robots-Tag'] = 'noindex, nofollow'
        return response
    return wrapped


def clock_ms(ms):
    """93500 → '1:33.5'"""
    return f"{ms // 60000}:{ms % 60000 / 1000:04.1f}"


def admin_report(r):
    """A stored report as the admin list shows it."""
    words = r['first_tok'] is not None
    adjusted = r['fixed_start_ms'] is not None and (r['fixed_start_ms'], r['fixed_end_ms']) != (r['start_ms'], r['end_ms'])
    # apply and delete need the words (apply also an adjustment: the visitor's, or one set on the
    # page's editor, see admin_decide); the rest are always possible
    choices = [(k, v) for k, v in DECISION_LABELS.items() if k not in ('apply', 'delete') or words]
    # the editor starts from the adjustment (the admin's when there is one, else the visitor's)
    start, end = fixes.adjusted_ms(r)
    item = dict(r, title=title(r['song']), problem_label=PROBLEM_LABELS.get(r['problem'], r['problem']),
                status_label=STATUS_LABELS.get(r['status'], r['status']), pending=r['status'] in PENDING,
                decision_label=DECISION_LABELS.get(r['decision']), choices=choices,
                words=f"{r['first_word']} … {r['last_word']}" if words and r['first_tok'] != r['last_tok']
                      else r['first_word'] if words else None,
                served=f"{clock_ms(r['start_ms'])} – {clock_ms(r['end_ms'])}",
                served_url=url_for('clip', song=r['song'], start_ms=r['start_ms'], end_ms=r['end_ms']),
                visitor_adjusted=adjusted, edit_start=r['start_ms'] if start is None else start,
                edit_end=r['end_ms'] if end is None else end)
    if r['review_start_ms'] is not None:
        item.update(reviewed_times=f"{clock_ms(r['review_start_ms'])} – {clock_ms(r['review_end_ms'])}",
                    reviewed_url=url_for('clip', song=r['song'], start_ms=r['review_start_ms'], end_ms=r['review_end_ms']))
    if r['fixed_start_ms'] is not None:
        shift = lambda ms: f"{ms / 1000:+.1f} s".replace('-', '−') if ms else None
        item.update(adjusted=f"{clock_ms(r['fixed_start_ms'])} – {clock_ms(r['fixed_end_ms'])}",
                    shift_start=shift(r['fixed_start_ms'] - r['start_ms']), shift_end=shift(r['fixed_end_ms'] - r['end_ms']),
                    adjusted_url=url_for('clip', song=r['song'], start_ms=r['fixed_start_ms'], end_ms=r['fixed_end_ms']))
    return item


@app.route('/admin')
@admin_only
def admin_home():
    return redirect(url_for('admin_reports'))


@app.route('/admin/reports')
@admin_only
def admin_reports():
    """Visitors' reports, newest first: the ones still to review (default) or all; ?song= one song."""
    if reports is None:
        abort(503)
    show = 'all' if request.args.get('show') == 'all' else 'pending'
    song = request.args.get('song') or None
    rows = [r for r in reversed(reports.all()) if song is None or r['song'] == song]
    counts = {'pending': sum(r['status'] in PENDING for r in rows), 'all': len(rows)}
    if show == 'pending':
        rows = [r for r in rows if r['status'] in PENDING]
    return render_template('admin_reports.html', reports=[admin_report(r) for r in rows], show=show,
                           song=song, song_title=title(song) if song else None, counts=counts, admin=g.admin)


GUESTBOOK_STATUS_LABELS = {'pending': 'Por revisar', 'approved': 'Publicado', 'hidden': 'Oculto'}
QUARANTINE_STATUS_LABELS = {'pending': 'En cuarentena', 'published': 'Publicado', 'discarded': 'Descartado'}
QUARANTINE_FLAG_LABELS = {'enlace': 'Tiene un enlace', 'contacto': 'Mail o teléfono', 'html': 'HTML',
                          'código': 'Código', 'sql': 'Parece SQL', 'repetido': 'Repetido', 'invisible': 'Caracteres invisibles'}


@app.route('/admin/messages')
@admin_only
def admin_messages():
    """Guestbook messages, newest first: the ones still to review (default) or all."""
    if guestbook_store is None:
        abort(503)
    show = request.args.get('show') if request.args.get('show') in ('all', 'quarantine') else 'pending'
    rows = guestbook_store.all()
    written = guestbook_store.quarantined()
    counts = {'pending': sum(r['status'] == 'pending' for r in rows), 'all': len(rows),
              'quarantine': sum(r['status'] == 'pending' for r in written)}
    if show == 'quarantine':
        for r in written:
            r['status_label'] = QUARANTINE_STATUS_LABELS[r['status']]
            r['visible'] = guestbook.visible(r['raw'])          # invisible characters written as U+…
            r['flags'] = r['flags'].split()
            r['published_text'] = guestbook.clean(r['raw'], guestbook.MAX_TEXT)
        return render_template('admin_messages.html', written=written, show=show, counts=counts, admin=g.admin,
                               flag_labels=QUARANTINE_FLAG_LABELS)
    if show == 'pending':
        rows = [r for r in rows if r['status'] == 'pending']
    for r in rows:
        r['status_label'] = GUESTBOOK_STATUS_LABELS[r['status']]
    return render_template('admin_messages.html', messages=rows, show=show, counts=counts, admin=g.admin,
                           audio_days=guestbook.AUDIO_KEPT_DAYS)


@app.route('/admin/messages/<int:message_id>/audio')
@admin_only
def admin_message_audio(message_id):
    """The visitor's recording (only here: never public)."""
    found = guestbook_store.audio(message_id) if guestbook_store else None
    if found is None:
        abort(404)
    media_type, data = found
    return app.response_class(data, mimetype=media_type)


@app.route('/admin/messages/<int:message_id>/decision', methods=['POST'])
@admin_only
def admin_message_decide(message_id):
    """{"decision": "approve" (shown on the page) | "hide"}"""
    if guestbook_store is None:
        abort(503)
    if not same_origin():
        abort(403)
    data = request.get_json(silent=True)
    decision = data.get('decision') if isinstance(data, dict) else None
    if decision not in guestbook.DECISIONS:
        abort(400, "decision expected: approve or hide")
    if not guestbook_store.decide(message_id, decision, g.admin):
        abort(404)
    obs.GUESTBOOK_REVIEWS.labels(decision).inc()
    obs.log("guestbook_review", id=message_id, decision=decision)
    status = guestbook.DECISIONS[decision]
    return jsonify(status=status, status_label=GUESTBOOK_STATUS_LABELS[status])


@app.route('/admin/messages/written/<int:row_id>/decision', methods=['POST'])
@admin_only
def admin_written_decide(row_id):
    """A written message in quarantine: {"decision": "publish" (a cleaned copy shown on the page) | "discard"}"""
    if guestbook_store is None:
        abort(503)
    if not same_origin():
        abort(403)
    data = request.get_json(silent=True)
    decision = data.get('decision') if isinstance(data, dict) else None
    if decision not in guestbook.QUARANTINE_DECISIONS:
        abort(400, "decision expected: publish or discard")
    status = guestbook_store.release(row_id, decision, g.admin)
    if status is None:
        abort(404)
    obs.GUESTBOOK_REVIEWS.labels(decision).inc()
    obs.log("guestbook_review", written_id=row_id, decision=decision)
    return jsonify(status=status, status_label=QUARANTINE_STATUS_LABELS[status])


def same_origin():
    """A change from our own page: JSON (a form on another site can't send it without asking first,
    and we never allow that: no CORS) and, when the browser says where from, this host."""
    if not request.is_json:
        return False
    origin = request.headers.get('Origin')
    if origin and urllib.parse.urlsplit(origin).netloc != request.host:
        return False
    return request.headers.get('Sec-Fetch-Site', 'same-origin') in ('same-origin', 'none')


@app.route('/admin/reports/<int:report_id>/decision', methods=['POST'])
@admin_only
def admin_decide(report_id):
    """Record a review: {"decision": one of reports.DECISIONS, "note": optional; for "apply" also
    "start_ms", "end_ms": optional, the times set on the page's editor (else the visitor's
    adjustment)}. "apply" and "delete" change the search at once (also in production, where
    visitors' reports wait for a review)."""
    if reports is None:
        abort(503)
    if not same_origin():
        abort(403)
    data = request.get_json(silent=True)
    report = reports.get(report_id)
    if report is None:
        abort(404)
    decision = data.get('decision') if isinstance(data, dict) else None
    if decision not in dict(admin_report(report)['choices']):
        abort(400, "decision not possible for this report")
    note = str(data.get('note') or '')[:500] or None
    times = (None, None)                    # the admin's own times: only for apply, when not the visitor's
    if decision == 'apply':
        start, end = data.get('start_ms'), data.get('end_ms')
        if (start is None) != (end is None):
            abort(400, "start_ms and end_ms go together")
        if start is not None:
            start, end = _ms(start, "start_ms"), _ms(end, "end_ms")
            _clip_range(start, end, "adjustment")
        else:
            start, end = report['fixed_start_ms'], report['fixed_end_ms']
        if start is None or (start, end) == (report['start_ms'], report['end_ms']):
            abort(400, "nothing to apply: the edges are where the clip was served")
        if (start, end) != (report['fixed_start_ms'], report['fixed_end_ms']):
            times = (start, end)
    reports.decide(report_id, decision, note, g.admin, times)
    _index["checked"] = 0.0                 # the next search already has it
    obs.REPORT_REVIEWS.labels(decision).inc()
    obs.log("report_review", id=report_id, song=report['song'], decision=decision, status=DECISIONS[decision],
            own_times=times != (None, None) or None)
    item = admin_report(reports.get(report_id))
    return jsonify(status=item['status'], status_label=item['status_label'], decision_label=item['decision_label'])


if __name__ == "__main__":
    # Local development only (the container runs gunicorn). FLASK_DEBUG=1 turns on the
    # debugger, which lets anyone who can reach the page run code: never on a public server.
    app.run(host='0.0.0.0', port=5000, debug=os.getenv("FLASK_DEBUG") == "1")
