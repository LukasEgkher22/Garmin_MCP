"""intervals.icu connection: planned bike workouts for Wahoo trainers.

intervals.icu (free) sends planned workouts on to Wahoo, so they show up in the
Wahoo app and run on a KICKR in ERG mode. This module:
- signs in with the user's personal intervals.icu API key, pasted into a local
  page (KeyPage) so it never goes through the chat; saved in TOKEN_DIR,
- turns the server's Step / Repeat lists into intervals.icu workout text
  (the `description` field: intervals.icu parses it into a structured workout;
  forum reports say text-built workouts export to devices more reliably than
  `workout_doc` JSON),
- creates, lists and deletes planned workouts on the intervals.icu calendar.
"""

import base64
import html
import json
import re
import secrets
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import weblogin

BASE = "https://intervals.icu/api/v1"
KEY_FILE_NAME = "intervals_icu.json"
TIMEOUT = 15 * 60  # seconds the key page stays open

NOT_CONNECTED = ("Not connected to intervals.icu. Call the intervals_login tool: it opens a page "
                 "in the user's browser where they paste their intervals.icu API key "
                 "(never ask for the key in the chat).")


class IntervalsError(RuntimeError):
    pass


# ------------------------------------------------------------------ API calls

def request(key: str, method: str, path: str, body: Any = None, query: dict | None = None) -> Any:
    """Call the intervals.icu API with the personal API key (HTTP Basic, user 'API_KEY')."""
    url = BASE + path + ("?" + urllib.parse.urlencode(query) if query else "")
    auth = base64.b64encode(f"API_KEY:{key}".encode()).decode()
    headers = {"Authorization": f"Basic {auth}", "Accept": "application/json", "User-Agent": "garmin-mcp"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        if e.code in (401, 403):
            raise IntervalsError("intervals.icu didn't accept the API key. Call intervals_login with "
                                 "switch_account=True so the user can paste a new one.") from e
        raise IntervalsError(f"intervals.icu error {e.code}: {detail}") from e
    except urllib.error.URLError as e:
        raise IntervalsError(f"Couldn't reach intervals.icu: {e.reason}") from e
    return json.loads(raw) if raw.strip() else None


def check_key(key: str) -> dict:
    """Returns {'athlete_id', 'name'} if the key works, raises otherwise."""
    a = request(key, "GET", "/athlete/0")
    return {"athlete_id": str(a.get("id") or "0"), "name": a.get("name")}


def ride_ftp(key: str, athlete_id: str) -> int | None:
    """FTP that intervals.icu uses for rides (it turns % FTP into watts with it)."""
    a = request(key, "GET", f"/athlete/{athlete_id}")
    for s in a.get("sportSettings") or []:
        if "Ride" in (s.get("types") or []):
            return s.get("indoor_ftp") or s.get("ftp")
    return None


# -------------------------------------------------------------- saved key

class Account:
    """The saved API key in TOKEN_DIR/intervals_icu.json."""

    def __init__(self, token_dir: Path):
        self.file = token_dir / KEY_FILE_NAME

    def load(self) -> dict:
        try:
            d = json.loads(self.file.read_text(encoding="utf-8"))
            if d.get("api_key"):
                return d
        except (OSError, ValueError):
            pass
        raise IntervalsError(NOT_CONNECTED)

    def save(self, api_key: str, athlete: dict) -> None:
        self.file.parent.mkdir(parents=True, exist_ok=True)
        self.file.write_text(json.dumps({"api_key": api_key, **athlete}), encoding="utf-8")

    def call(self, method: str, path: str, body: Any = None, query: dict | None = None) -> Any:
        """path may contain {athlete}, which is filled in from the saved account."""
        d = self.load()
        return request(d["api_key"], method, path.format(athlete=d["athlete_id"]), body, query)


# -------------------------------------------------- Step / Repeat -> workout text
#
# intervals.icu syntax: "- [cue] 10m 88-94% 90-100rpm", repeat blocks start with a
# line "3x" and are separated by blank lines. Wahoo rejects steps without a target.

LABELS = {"warmup": "Warmup", "cooldown": "Cooldown", "recovery": "Recovery", "rest": "Rest"}


def _duration(secs: float) -> str:
    secs = round(secs)
    h, rest = divmod(secs, 3600)
    m, s = divmod(rest, 60)
    return "".join(f"{v}{u}" for v, u in ((h, "h"), (m, "m"), (s, "s")) if v) or "1s"


def _cue(text: str) -> str:
    # The cue goes before the duration, so it must not contain anything the parser
    # could read as a duration, target or repeat (digits, %, ranges).
    text = re.sub(r"\d+\s*x\b|[^\w\s,.!?&'/]|\d|_", " ", text, flags=re.I)  # "2x" would read as a repeat
    return re.sub(r"\s+", " ", text).strip()


def step_line(st: Any) -> str:
    if st.minutes or st.seconds:
        length = _duration((st.minutes or 0) * 60 + (st.seconds or 0))
    elif st.meters:
        length = f"{st.meters / 1000:g}km"
    else:
        raise ValueError("Every step needs 'minutes'/'seconds' or 'meters' "
                         "(intervals.icu and Wahoo have no lap-button steps).")
    lo, hi = st.ftp_low or st.ftp_high, st.ftp_high or st.ftp_low
    if lo:
        lo, hi = sorted((lo, hi))
        target = f"{lo:g}%" if lo == hi else f"{lo:g}-{hi:g}%"
    elif st.power_zone:
        target = f"Z{st.power_zone}"
    elif st.hr_zone:
        target = f"Z{st.hr_zone} HR"
    else:
        raise ValueError("Every step needs a target: ftp_low/ftp_high, power_zone or hr_zone "
                         "(Wahoo rejects steps without one; speed and pace aren't supported here).")
    cadence = ""
    if st.cadence_low or st.cadence_high:
        clo, chi = sorted((st.cadence_low or st.cadence_high, st.cadence_high or st.cadence_low))
        cadence = f" {clo}rpm" if clo == chi else f" {clo}-{chi}rpm"
    cue = _cue(" ".join(filter(None, (LABELS.get(st.kind), st.note))))
    return " ".join(filter(None, ("-", cue, length, target))) + cadence


def _free_text(text: str) -> str:
    # Keep the user's description from being parsed as steps or repeats.
    lines = []
    for line in text.splitlines():
        line = re.sub(r"\s*\d+\s*x\s*$", "", line.strip().lstrip("-*• ").strip())
        lines.append(line)
    return "\n".join(lines).strip()


def workout_text(items: list, description: str | None = None) -> str:
    """Step / Repeat list (server.py's models) -> intervals.icu workout text."""
    blocks: list[list[str]] = []
    plain: list[str] = []
    for item in items:
        if hasattr(item, "repeat"):
            if plain:
                blocks.append(plain)
                plain = []
            blocks.append([f"{item.repeat}x"] + [step_line(st) for st in item.steps])
        else:
            plain.append(step_line(item))
    if plain:
        blocks.append(plain)
    text = "\n\n".join("\n".join(b) for b in blocks)
    intro = _free_text(description or "")
    return f"{intro}\n\n{text}" if intro else text


def count_steps(doc: Any) -> int:
    """Steps intervals.icu understood (repeats counted once per inner step)."""
    if not isinstance(doc, dict):
        return 0
    n = 0
    for s in doc.get("steps") or []:
        n += count_steps(s) if s.get("steps") else 1
    return n


# ------------------------------------------------------------- API key page

class KeyPage:
    """Local page where the user pastes their intervals.icu API key.
    Same safety rules as weblogin.LoginPage: 127.0.0.1, random port, secret path,
    Host check, closes after success or 15 minutes."""

    def __init__(self, account: Account):
        self.account = account
        self.secret = secrets.token_urlsafe(18)
        self.done = threading.Event()
        self.closed = threading.Event()
        self.name: str | None = None
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(self))
        self.port = self.httpd.server_port
        self.url = f"http://127.0.0.1:{self.port}/{self.secret}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        t = threading.Timer(TIMEOUT, self.close)
        t.daemon = True
        t.start()

    @property
    def active(self) -> bool:
        return not self.closed.is_set()

    def close(self) -> None:
        if not self.closed.is_set():
            self.closed.set()
            threading.Thread(target=self.httpd.shutdown, daemon=True).start()

    def submit(self, key: str) -> None:
        athlete = check_key(key)
        self.account.save(key, athlete)
        self.name = athlete.get("name")
        self.done.set()
        t = threading.Timer(3, self.close)
        t.daemon = True
        t.start()


TITLE = "intervals.icu connection"


def _key_form(secret: str, error: str = "") -> bytes:
    err = f'<p class="error">{html.escape(error)}</p>' if error else ""
    return weblogin._page(f"""<h1>Connect Claude to intervals.icu</h1>
<p>intervals.icu sends the bike workouts Claude plans to the Wahoo app, which runs them
on your KICKR. No account yet? Sign up for free at
<a href="https://intervals.icu" target="_blank" rel="noopener">intervals.icu</a>.</p>
<p><b>Your API key:</b> on intervals.icu open <b>Settings</b>, scroll down to
<b>Developer Settings</b> and copy the <b>API key</b> (generate one if there is none).</p>{err}
<form method="post" action="/{secret}/key">
<label for="key">API key</label>
<input id="key" name="key" autocomplete="off" spellcheck="false" required autofocus>
<button type="submit">Connect</button></form>
<small>The key is only saved on this computer and Claude never sees it.
It is used to put planned workouts on your intervals.icu calendar.</small>""", TITLE)


def _done_page(name: str | None) -> bytes:
    who = f" as {html.escape(name)}" if name else ""
    return weblogin._page(f"""<h1 class="ok">Connected{who}</h1>
<p>Close this tab and go back to Claude.</p>
<p><b>One more step for Wahoo:</b> on intervals.icu open <b>Settings</b>, connect
<b>Wahoo</b> and allow it to send planned workouts. Then planned rides show up in the
Wahoo app, ready to start on your KICKR.</p>""", TITLE)


def _closed_page() -> bytes:
    return weblogin._page("""<h1>This page has expired</h1>
<p>Go back to Claude and ask it to connect intervals.icu again.</p>""", TITLE)


def _make_handler(page: KeyPage):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # never write to stdout/stderr (MCP uses stdio)
            pass

        def _send(self, body: bytes, status: int = 200) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _ok_request(self) -> bool:
            if self.headers.get("Host") not in (f"127.0.0.1:{page.port}", f"localhost:{page.port}"):
                self._send(b"Forbidden", 403)
                return False
            if not self.path.startswith(f"/{page.secret}"):
                self._send(b"Not found", 404)
                return False
            return True

        def _current(self) -> bytes:
            if page.done.is_set():
                return _done_page(page.name)
            if page.closed.is_set():
                return _closed_page()
            return _key_form(page.secret)

        def do_GET(self):
            if self._ok_request():
                self._send(self._current())

        def do_POST(self):
            if not self._ok_request():
                return
            if page.done.is_set() or page.closed.is_set() or self.path != f"/{page.secret}/key":
                return self._send(self._current())
            size = min(int(self.headers.get("Content-Length") or 0), 10_000)
            raw = self.rfile.read(size).decode("utf-8", "replace")
            form = {k: v[0] for k, v in urllib.parse.parse_qs(raw).items()}
            key = form.get("key", "").strip()
            try:
                page.submit(key)
            except IntervalsError as e:
                msg = ("intervals.icu didn't accept that key. Please copy it again."
                       if "accept" in str(e) else str(e))
                return self._send(_key_form(page.secret, msg))
            except Exception as e:  # noqa: BLE001
                return self._send(_key_form(page.secret, f"That didn't work: {str(e)[:200]}"))
            self._send(_done_page(page.name))

    return Handler
