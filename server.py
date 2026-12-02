"""Personal Garmin Connect MCP server (runs locally, talks only to Garmin).

Claude desktop starts this script itself (see README). It uses saved sign-in
tokens; the password is only ever typed into the local sign-in page that
garmin_login opens (weblogin.py) or into login.py, never into the chat.
"""

import datetime as dt
import hashlib
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
import zipfile
from pathlib import Path
from typing import Any, Literal

from garminconnect import Garmin
from garminconnect import workout as w
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

import fitmerge
import intervals
import launcher
import weather
import weblogin

TOKEN_DIR = Path(os.getenv("GARMINTOKENS", Path.home() / ".garminconnect"))
FIT_DIR = Path(os.getenv("GARMIN_FIT_DIR", Path.home() / "Documents" / "Garmin FIT"))
DASHBOARD_PORT = int(os.getenv("GARMIN_DASHBOARD_PORT", "8765"))
MAX_LIST = 40  # long time series get cut so answers stay readable

mcp = MCPServer(
    "garmin",
    instructions=(
        "Personal Garmin Connect data for training coaching. If a tool says the "
        "user isn't signed in, call garmin_login: it opens a sign-in page in the "
        "user's browser. Never ask for the Garmin password in the chat. If the user "
        "seems new, says hi, or asks what this can do, call getting_started and give a "
        "short welcome. If the user asks to update the Garmin extension, call update_extension. "
        "open_dashboard opens the user's training dashboard in the browser. Dates are "
        "YYYY-MM-DD. Use daily_overview for recovery (sleep, HRV, readiness, "
        "Body Battery), list_activities / activity_details for training done, "
        "training_status for load and VO2max, weather_forecast to plan around the weather, "
        "scheduled_workouts for everything already planned, and create_run/bike/swim_workout to put "
        "planned sessions on the user's Garmin calendar. Workout tools: run, bike "
        "and swim; steps end after 'minutes'/'seconds' or 'meters' (neither = lap button); "
        "wrap repeats as {\"repeat\": n, \"steps\": [...]}; give 'date' to put "
        "the workout on the Garmin calendar so it syncs to the watch. "
        "If the user rides indoors on a Wahoo KICKR / the Wahoo app, plan bike workouts "
        "with create_intervals_bike_workout instead (intervals.icu sends them to Wahoo; "
        "connect first with intervals_login, never ask for the API key in the chat). "
        "To join activities that were split by accident, use combine_activities; "
        "it never deletes anything. delete_activity is permanent: always ask the "
        "user and wait for an explicit yes before calling it."
    ),
)

# Tool kinds, so Claude desktop can group permissions: read-only tools can be allowed in one go,
# while tools that change or delete things on Garmin keep asking.
READ = ToolAnnotations(read_only_hint=True, open_world_hint=True)
WRITES = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True)
DELETES = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=True)

_api: Garmin | None = None


NOT_SIGNED_IN = ("Not signed in to Garmin. Call the garmin_login tool: it opens a "
                 "sign-in page in the user's browser (never ask for the password in the chat).")


def api() -> Garmin:
    """Log in lazily from saved tokens (no password)."""
    global _api
    if _api is None:
        if not TOKEN_DIR.exists():
            raise RuntimeError(NOT_SIGNED_IN)
        try:
            g = Garmin()
            g.login(str(TOKEN_DIR))
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(f"{NOT_SIGNED_IN} (Details: {type(e).__name__}: {e})") from e
        _api = g
    return _api


def slim(x: Any) -> Any:
    """Drop empty values and shorten long lists (Garmin JSON is huge)."""
    if isinstance(x, dict):
        out = {k: slim(v) for k, v in x.items() if v not in (None, "", [], {})}
        return {k: v for k, v in out.items() if v not in (None, "", [], {})}
    if isinstance(x, list):
        if len(x) > MAX_LIST:
            return {"note": f"{len(x)} items, showing first {MAX_LIST}", "items": [slim(i) for i in x[:MAX_LIST]]}
        return [slim(i) for i in x]
    return x


def safe(fn, *args, **kwargs) -> Any:
    """Call Garmin; return an error note instead of failing the whole tool."""
    try:
        return slim(fn(*args, **kwargs))
    except Exception as e:  # noqa: BLE001
        return {"error": f"{type(e).__name__}: {e}"}


def today() -> str:
    return dt.date.today().isoformat()


# ------------------------------------------------------- sign-in and dashboard

WELCOME = {
    "what_you_can_do": [
        "Recovery: sleep, HRV, Body Battery, training readiness",
        "Training: recent activities, laps, heart rate zones, training load, VO2max, race predictions",
        "Plan workouts (run, bike, pool swim) that go on the Garmin calendar and sync to the watch",
        "Plan bike workouts for a Wahoo KICKR (through a free intervals.icu account)",
        "Open a training dashboard with charts in the browser",
        "Join activities that were split by accident",
    ],
    "try_asking": [
        "How did I sleep this week, and am I recovered enough for a hard session today?",
        "Summarize my training of the last 4 weeks.",
        "Plan 6x800 m intervals for Thursday and put them on my watch.",
        "Open my training dashboard.",
    ],
    "for_claude": "Give the user a SHORT welcome: one sentence, the list of what they can do "
                  "(one line each), and 2-3 of the example questions. No more than that.",
}

_login_page: weblogin.LoginPage | None = None


# --------------------------------------------------------------------- updates

REPO = "LukasEgkher22/Garmin_MCP"
RELEASE_ASSET = "garmin-mcp.mcpb"  # the release workflow always uploads it under this name
_update: dict | None = None  # checked once per session, in the background


def _version() -> str:
    try:
        return json.loads(Path(__file__).with_name("manifest.json").read_text(encoding="utf-8"))["version"]
    except Exception:  # noqa: BLE001
        return "0.0.0"


def _vtuple(v: str) -> tuple[int, ...]:
    return launcher.version_key(v)  # a test version (1.4.0-beta.1) counts as older than 1.4.0


def _check_update() -> dict:
    """Compare this version with the latest GitHub release (no personal data is sent)."""
    global _update
    if _update is None:
        try:
            req = urllib.request.Request(f"https://api.github.com/repos/{REPO}/releases/latest",
                                         headers={"User-Agent": "garmin-mcp", "Accept": "application/vnd.github+json"})
            with urllib.request.urlopen(req, timeout=8) as r:
                rel = json.load(r)
            latest = rel.get("tag_name", "").lstrip("v")
            asset = next((a for a in rel.get("assets", []) if a.get("name") == RELEASE_ASSET), None)
            _update = {"current": _version(), "latest": latest,
                       "update_available": bool(asset) and _vtuple(latest) > _vtuple(_version()),
                       "download_url": asset and asset["browser_download_url"],
                       "digest": asset and asset.get("digest"),  # "sha256:...", set by GitHub
                       "release_notes": (rel.get("body") or "")[:1500]}
        except Exception as e:  # noqa: BLE001
            return {"current": _version(), "error": f"Couldn't check for updates: {type(e).__name__}: {e}"}
    return _update


if not os.getenv("GARMIN_MCP_CHECK"):  # not during the update tool's import check
    threading.Thread(target=_check_update, daemon=True).start()


def _update_note() -> dict:
    u = _update or {}
    if _installed:
        return {"update": f"Version {_installed} is installed and starts after the user quits Claude "
                          "completely and opens it again. Remind them briefly."}
    if u.get("update_available"):
        return {"update": f"Version {u['latest']} of the Garmin extension is available (installed: "
                          f"{u['current']}). Mention it briefly and ask if they want it; if they say yes, call update_extension."}
    return {}


def _show_file(path: Path) -> bool:
    """Show the file selected in Explorer / Finder. (Opening the .mcpb directly isn't
    reliable: Claude doesn't always register itself for the file type.)"""
    try:
        if sys.platform == "win32":
            subprocess.Popen(["explorer", "/select,", str(path)])  # noqa: S603, S607
        else:
            subprocess.run(["open", "-R", str(path)], check=True, timeout=20)  # noqa: S603, S607
        return True
    except Exception:  # noqa: BLE001
        return False


# Self-update: when Claude started us through launcher.py (the installed extension), a new
# release's code is unpacked into launcher.VERSIONS_DIR and used from the next start on. The
# installed extension itself stays the same, so the user never reinstalls and their tool
# approvals stay. Without the launcher (manual setup, older installs) the .mcpb is downloaded.
LAUNCHED = os.getenv("GARMIN_MCP_LAUNCHER")
CODE_FILES = re.compile(r"[\w.-]+\.(py|html|json|lock|toml)|\.python-version")
_installed: str | None = None  # version unpacked in this session, waiting for a restart


def _download(u: dict) -> bytes:
    req = urllib.request.Request(u["download_url"], headers={"User-Agent": "garmin-mcp"})
    with urllib.request.urlopen(req, timeout=60) as r:
        data = r.read()
    if data[:2] != b"PK":
        raise ValueError("the downloaded file isn't a valid extension")
    if u.get("digest", "").startswith("sha256:") and hashlib.sha256(data).hexdigest() != u["digest"][7:]:
        raise ValueError("the download is damaged (checksum mismatch)")
    return data


def _install_code(data: bytes, version: str) -> None:
    """Unpack the release's code next to the other versions, check it, then switch to it."""
    import launcher
    folder = launcher.VERSIONS_DIR / version
    tmp = launcher.VERSIONS_DIR / f".{version}.partial"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for name in z.namelist():
            if CODE_FILES.fullmatch(name):  # top-level code files only: no folders, no "..", nothing else
                (tmp / name).write_bytes(z.read(name))
    got = json.loads((tmp / "manifest.json").read_text(encoding="utf-8")).get("version")
    if got != version:
        raise ValueError(f"the release contains version {got}, not {version}")
    # Must import with the Python and packages Claude runs us with; a release that needs new
    # packages fails here and is left for a manual install.
    check = subprocess.run(  # noqa: S603
        [sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); import server, dashboard", str(tmp)],
        cwd=tmp, capture_output=True, text=True, timeout=180, stdin=subprocess.DEVNULL,
        env={**os.environ, "GARMIN_MCP_CHECK": "1"})
    if check.returncode:
        shutil.rmtree(tmp, ignore_errors=True)
        raise RuntimeError("NEEDS_REINSTALL " + (check.stderr.strip().splitlines() or ["?"])[-1][:300])
    shutil.rmtree(folder, ignore_errors=True)
    tmp.rename(folder)
    keep = {version, _version()}  # the new one, and the one running now as a fallback
    cur = launcher.CURRENT_FILE.with_suffix(".tmp")
    cur.write_text(json.dumps({"version": version}), encoding="utf-8")
    cur.replace(launcher.CURRENT_FILE)
    for old in launcher.VERSIONS_DIR.iterdir():
        if old.is_dir() and old.name not in keep:
            shutil.rmtree(old, ignore_errors=True)


def _file_update(u: dict, why: str | None = None) -> dict:
    """The old way: put the .mcpb in Downloads; the user installs it in Claude's settings."""
    try:
        folder = Path.home() / "Downloads"
        folder.mkdir(exist_ok=True)
        path = folder / f"garmin-mcp-{u['latest']}.mcpb"
        path.write_bytes(_download(u))
    except Exception as e:  # noqa: BLE001
        return {"error": f"Download failed: {type(e).__name__}: {e}"}
    return {
        "downloaded": str(path), "from_version": u["current"], "to_version": u["latest"],
        "release_notes": u["release_notes"], "folder_shown": _show_file(path), **({"why_manual": why} if why else {}),
        "next": f"Tell the user, in short steps: the file {path.name} is in their Downloads folder (a window "
                "showing it just opened). In Claude, open Settings → Desktop app → Extensions (Manage) - in older "
                "versions Settings → Extensions - drag the file into that window and click Install. Then start "
                "a new chat. They stay signed in. After this install, future updates install themselves.",
    }


@mcp.tool(annotations=WRITES)
def update_extension() -> dict:
    """Update this Garmin extension to the newest version from GitHub. Call it ONLY after the
    user said yes to updating (or asked for it). It installs the new version itself; the user
    then quits Claude completely and opens it again."""
    global _update, _installed
    _update = None  # always ask GitHub again
    u = _check_update()
    if "error" in u:
        return u
    if not u["update_available"]:
        return {"up_to_date": True, "version": u["current"]}
    if _installed == u["latest"]:
        return {"installed": _installed, "next": "Already installed: the user only needs to quit Claude "
                                                 "completely and open it again."}
    if (Path(__file__).parent / ".git").exists():
        return {"update_available": u["latest"], "next": "This runs from a git checkout (manual setup): "
                                                          "the user updates with 'git pull' and restarts Claude."}
    if not LAUNCHED:
        return _file_update(u)
    try:
        _install_code(_download(u), u["latest"])
    except RuntimeError as e:
        if str(e).startswith("NEEDS_REINSTALL"):
            return _file_update(u, "This version needs new libraries, so it has to be installed once by hand.")
        return {"error": f"Update failed, nothing was changed: {e}"}
    except Exception as e:  # noqa: BLE001
        return {"error": f"Update failed, nothing was changed: {type(e).__name__}: {e}"}
    _installed = u["latest"]
    return {
        "installed": u["latest"], "from_version": u["current"], "release_notes": u["release_notes"],
        "next": "Tell the user: the update is installed. To start it, quit Claude completely (on Windows "
                "right-click the Claude icon by the clock → Quit; on Mac Claude menu → Quit) and open it "
                "again. They stay signed in and nothing else needs doing.",
    }


@mcp.prompt(title="Get started with Garmin",
            description="Sign in to Garmin and see what you can do with this connection")
def get_started() -> str:
    return ("I just installed the Garmin connection. Sign me in to Garmin if I'm not signed in "
            "yet, then tell me very briefly what I can do with it and give me a few example "
            "questions I could ask.")


@mcp.tool(annotations=READ)
def getting_started() -> dict:
    """What this Garmin connection can do, with example questions. Use it when the
    user is new, asks what they can do, or asks for help with Garmin."""
    try:
        name = api().get_full_name()
        status = {"signed_in": True, "name": name}
    except Exception:  # noqa: BLE001
        status = {"signed_in": False, "next": "Offer to sign them in with garmin_login first."}
    return {**status, **WELCOME, **_update_note()}


@mcp.tool(annotations=WRITES)
def garmin_login(switch_account: bool = False) -> dict:
    """Sign the user in to Garmin Connect. Opens a sign-in page in the user's web
    browser where THEY type their Garmin email, password and (if Garmin asks) a
    security code. Never ask for the password in the chat. Waits up to ~50 s for
    them to finish; if it's not finished yet, ask the user to complete it and then
    call this again. switch_account=True signs in again even if already signed in."""
    global _api, _login_page
    if not switch_account and (_login_page is None or not _login_page.active):
        try:
            return {"signed_in": True, "name": api().get_full_name(), **_update_note()}
        except Exception:  # noqa: BLE001
            pass  # no or expired tokens: open the page
    opened = False
    if _login_page is None or not _login_page.active:
        _login_page = weblogin.LoginPage(TOKEN_DIR)
        opened = webbrowser.open(_login_page.url)
    if _login_page.done.wait(50):
        _api = None  # use the new tokens from now on
        return {"signed_in": True, "name": _login_page.name, "just_signed_in": True, **WELCOME, **_update_note()}
    return {
        "signed_in": False,
        "sign_in_page": _login_page.url,
        "browser_opened": opened,
        "next": "Tell the user a Garmin sign-in page is open in their browser (if they "
                "can't see it, give them the link). When they say they're done, call "
                "garmin_login again. Never ask for their password here.",
    }


def _port_open(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


_dashboard_started = False


@mcp.tool(annotations=READ)
def open_dashboard() -> dict:
    """Open the user's training dashboard (training load, activities, sleep, HRV,
    swim intervals, calendar) in their web browser. It runs on this computer while
    the Claude app is open. The first load can take a few minutes while it reads
    the history from Garmin."""
    global _dashboard_started
    url = f"http://127.0.0.1:{DASHBOARD_PORT}"
    try:
        api()
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)}
    if not _dashboard_started and not _port_open(DASHBOARD_PORT):
        try:
            import uvicorn
            sys.modules.setdefault("server", sys.modules[__name__])  # dashboard shares this login
            import dashboard
            srv = uvicorn.Server(uvicorn.Config(
                dashboard.app, host="127.0.0.1", port=DASHBOARD_PORT,
                log_level="warning", access_log=False))  # stdout belongs to MCP
            threading.Thread(target=srv.run, daemon=True).start()
            for _ in range(50):
                if srv.started:
                    break
                time.sleep(0.2)
            else:
                return {"error": f"The dashboard didn't start (is port {DASHBOARD_PORT} in use?)."}
        except Exception as e:  # noqa: BLE001
            return {"error": f"{type(e).__name__}: {e}"}
    _dashboard_started = True
    opened = webbrowser.open(url)
    return {"url": url, "browser_opened": opened,
            "note": "Runs while the Claude app is open. If the browser didn't open, give the user the link."}


# ---------------------------------------------------------------- read tools

@mcp.tool(annotations=READ)
def daily_overview(date: str | None = None) -> dict:
    """Recovery snapshot for one day: sleep, HRV, training readiness,
    Body Battery, resting HR, stress and steps. date = YYYY-MM-DD (default today)."""
    d = date or today()
    g = api()
    sleep = safe(g.get_sleep_data, d)
    if isinstance(sleep, dict):  # keep the summary, drop minute-by-minute data
        sleep = {k: v for k, v in sleep.items() if k in ("dailySleepDTO", "avgOvernightHrv", "hrvStatus", "restingHeartRate", "avgSleepStress", "bodyBatteryChange")}
    summary = safe(g.get_user_summary, d)
    if isinstance(summary, dict):
        keep = ("restingHeartRate", "averageStressLevel", "totalSteps", "activeKilocalories",
                "bodyBatteryHighestValue", "bodyBatteryLowestValue", "bodyBatteryMostRecentValue",
                "moderateIntensityMinutes", "vigorousIntensityMinutes")
        summary = {k: v for k, v in summary.items() if k in keep}
    hrv = safe(g.get_hrv_data, d)
    if isinstance(hrv, dict):
        hrv = hrv.get("hrvSummary", hrv)
    return {
        "date": d,
        "sleep": sleep,
        "hrv": hrv,
        "training_readiness": safe(g.get_training_readiness, d),
        "day_summary": summary,
    }


@mcp.tool(annotations=READ)
def list_activities(start_date: str, end_date: str | None = None) -> list | dict:
    """Activities between two dates (YYYY-MM-DD), with the key numbers:
    type, distance, duration, pace/speed, HR, training effect, load."""
    acts = api().get_activities_by_date(start_date, end_date or today())
    keep = ("activityId", "activityName", "startTimeLocal", "distance", "duration",
            "averageSpeed", "averageHR", "maxHR", "calories", "elevationGain",
            "aerobicTrainingEffect", "anaerobicTrainingEffect", "activityTrainingLoad",
            "trainingEffectLabel", "avgPower", "normPower", "averageRunningCadenceInStepsPerMinute")
    out = []
    for a in acts:
        row = {k: a.get(k) for k in keep if a.get(k) is not None}
        row["type"] = (a.get("activityType") or {}).get("typeKey")
        out.append(row)
    return slim(out)


@mcp.tool(annotations=READ)
def activity_details(activity_id: str) -> dict:
    """One activity in depth: summary, laps/splits and time in HR zones."""
    g = api()
    return {
        "summary": safe(lambda: g.get_activity(activity_id).get("summaryDTO")),
        "splits": safe(lambda: (g.get_activity_splits(activity_id) or {}).get("lapDTOs")),
        "hr_zones": safe(g.get_activity_hr_in_timezones, activity_id),
    }


@mcp.tool(annotations=READ)
def training_status(date: str | None = None) -> dict:
    """Training status, load balance, VO2max and race predictions."""
    d = date or today()
    g = api()
    return {
        "date": d,
        "training_status": safe(g.get_training_status, d),
        "race_predictions": safe(g.get_race_predictions),
    }


@mcp.tool(annotations=READ)
def scheduled_workouts(year: int, month: int) -> dict:
    """Everything planned for a month: the Garmin Connect calendar, plus the intervals.icu
    calendar (workouts sent to the Wahoo app) if intervals.icu is connected."""
    out = {"garmin": safe(api().get_scheduled_workouts, year, month)}
    try:
        _intervals.load()
    except intervals.IntervalsError:
        return out  # not connected: Garmin only
    first = dt.date(year, month, 1)
    last = (first + dt.timedelta(days=32)).replace(day=1) - dt.timedelta(days=1)
    out["intervals_icu"] = _icu(_icu_events, first.isoformat(), last.isoformat())
    return out


def _weather_place() -> dict:
    """Where the user trains: the start of their latest outdoor activity on Garmin."""
    for a in api().get_activities(0, 40) or []:
        lat, lon = a.get("startLatitude"), a.get("startLongitude")
        if lat is not None and lon is not None and (lat, lon) != (0, 0):
            return {"lat": round(lat, 1), "lon": round(lon, 1),
                    "name": a.get("locationName") or "your latest outdoor activity"}
    raise RuntimeError("No outdoor activity with GPS found on Garmin. Ask the user for a place name "
                       "and call weather_forecast with place=...")


@mcp.tool(annotations=READ)
def weather_forecast(days: int = 7, place: str | None = None) -> dict:
    """Daily weather forecast for planning training (outdoor vs. indoor, long ride on the best
    day). Combines up to 7 weather models (ECMWF, NOAA GFS, DWD ICON, Météo-France, UK Met
    Office, MET Norway, GEM): values are the models' median, rain_chance is the share of models
    with ≥1 mm rain, confidence says how much they agree. Default place: where the user last
    trained outdoors; or give a place name (e.g. a race or camp location). Up to 16 days."""
    try:
        where = weather.find_place(place) if place else _weather_place()
        if where is None:
            return {"error": f"Couldn't find a place called {place!r}. Ask the user to be more specific."}
        rows = weather.forecast(where["lat"], where["lon"], days)
    except Exception as e:  # noqa: BLE001
        return {"error": f"{type(e).__name__}: {e}"}
    return {"place": where["name"], "units": "°C, mm, km/h, wind direction in degrees it comes from",
            "sources": list(weather.MODELS.values()), "days": rows,
            "note": "WMO weather codes: 0 clear, 1-3 partly cloudy to overcast, 45/48 fog, 51-57 drizzle, "
                    "61-67 rain, 71-77 snow, 80-82 showers, 95-99 thunderstorm. Later days rest on fewer models."}


# --------------------------------------------------------------- write tools
#
# One step model for all sports. A step ends after `minutes`, after `meters`,
# or (if neither is given) when you press the lap button.

STEP_TYPES = {  # Garmin step type id, key
    "warmup": (1, "warmup"),
    "cooldown": (2, "cooldown"),
    "work": (3, "interval"),
    "recovery": (4, "recovery"),
    "rest": (5, "rest"),
}

# Fallback only; normally the ids come live from Garmin (see _stroke_types).
FALLBACK_STROKES = {"any": 1, "back": 2, "breast": 3, "drill": 4, "fly": 5, "free": 6, "im": 7, "mixed": 8}
STROKE_ALIASES = {"any": "any_stroke", "back": "backstroke", "breast": "breaststroke",
                  "fly": "fly", "free": "free", "drill": "drill", "im": "individual_medley", "mixed": "mixed"}

SPORTS = {
    "running": {"sportTypeId": 1, "sportTypeKey": "running", "displayOrder": 1},
    "cycling": {"sportTypeId": 2, "sportTypeKey": "cycling", "displayOrder": 2},
    "swimming": {"sportTypeId": 4, "sportTypeKey": "swimming", "displayOrder": 3},
}


class Step(BaseModel):
    kind: Literal["warmup", "work", "run", "recovery", "rest", "cooldown"] = Field(
        description="Step type ('run' = 'work')")
    minutes: float | None = Field(None, gt=0, description="End after this many minutes")
    seconds: float | None = Field(None, gt=0, description="End after this many seconds (can add to minutes)")
    meters: float | None = Field(None, gt=0, description="End after this distance (swim lengths, run/bike distance)")
    note: str | None = Field(None, description="Short text shown on the watch for this step")
    # --- targets (use one primary target per step)
    hr_zone: int | None = Field(None, ge=1, le=5, description="Heart-rate zone 1-5")
    pace_fast: str | None = Field(None, description="Run: fastest pace 'm:ss' per km")
    pace_slow: str | None = Field(None, description="Run: slowest pace 'm:ss' per km")
    ftp_low: float | None = Field(None, gt=0, description="Bike: lower power bound in % of FTP, e.g. 88")
    ftp_high: float | None = Field(None, gt=0, description="Bike: upper power bound in % of FTP, e.g. 94")
    power_zone: int | None = Field(None, ge=1, le=7, description="Bike: Garmin power zone 1-7")
    speed_low: float | None = Field(None, gt=0, description="Bike: lower speed in km/h")
    speed_high: float | None = Field(None, gt=0, description="Bike: upper speed in km/h")
    cadence_low: int | None = Field(None, gt=0, description="Bike/run: lower cadence (rpm/spm), secondary target")
    cadence_high: int | None = Field(None, gt=0, description="Bike/run: upper cadence, secondary target")
    swim_pace_fast: str | None = Field(None, description="Swim: fastest pace 'm:ss' per 100 m")
    swim_pace_slow: str | None = Field(None, description="Swim: slowest pace 'm:ss' per 100 m")
    stroke: Literal["free", "back", "breast", "fly", "im", "drill", "mixed", "any"] | None = Field(
        None, description="Swim: stroke for this step")


class Repeat(BaseModel):
    repeat: int = Field(ge=2, description="How many times to repeat")
    steps: list[Step]


def _secs(p: str) -> int:
    m, s = p.strip().split(":")
    return int(m) * 60 + int(s)


def _range_target(type_id: int, key: str, low: float, high: float, unit: dict | None = None) -> dict:
    low, high = sorted((low, high))
    d = {"targetType": {"workoutTargetTypeId": type_id, "workoutTargetTypeKey": key, "displayOrder": 1},
         "targetValueOne": low, "targetValueTwo": high}
    if unit:
        d["targetValueUnit"] = unit
    return d


def _primary_target(st: Step) -> dict:
    if st.ftp_low and st.ftp_high:  # native "% FTP": Garmin converts with your current FTP
        return _range_target(2, "power.zone", st.ftp_low, st.ftp_high, {"unitKey": "percent"})
    if st.power_zone:
        return {"targetType": {"workoutTargetTypeId": 2, "workoutTargetTypeKey": "power.zone", "displayOrder": 1},
                "zoneNumber": st.power_zone}
    if st.speed_low and st.speed_high:
        return _range_target(5, "speed.zone", st.speed_low / 3.6, st.speed_high / 3.6)
    if st.pace_fast and st.pace_slow:
        return _range_target(6, "pace.zone", 1000 / _secs(st.pace_slow), 1000 / _secs(st.pace_fast))
    if st.swim_pace_fast and st.swim_pace_slow:
        return _range_target(6, "pace.zone", 100 / _secs(st.swim_pace_slow), 100 / _secs(st.swim_pace_fast))
    if st.hr_zone:
        return {"targetType": {"workoutTargetTypeId": 4, "workoutTargetTypeKey": "heart.rate.zone", "displayOrder": 1},
                "zoneNumber": st.hr_zone}
    return {"targetType": {"workoutTargetTypeId": 1, "workoutTargetTypeKey": "no.target", "displayOrder": 1}}


_stroke_cache: dict[str, int] | None = None


def _stroke_types() -> dict[str, int]:
    """strokeTypeKey -> id, read from Garmin's own workout type list."""
    global _stroke_cache
    if _stroke_cache is None:
        found: dict[str, int] = {}

        def walk(x: Any) -> None:
            if isinstance(x, dict):
                if "strokeTypeKey" in x and "strokeTypeId" in x:
                    found[x["strokeTypeKey"]] = x["strokeTypeId"]
                for v in x.values():
                    walk(v)
            elif isinstance(x, list):
                for v in x:
                    walk(v)

        try:
            walk(api().get_workout_types())
        except Exception:  # noqa: BLE001
            pass
        _stroke_cache = found
    return _stroke_cache


def _stroke(name: str) -> dict:
    key = STROKE_ALIASES[name]
    live = _stroke_types()
    if key in live:
        return {"strokeTypeId": live[key], "strokeTypeKey": key, "displayOrder": live[key]}
    sid = FALLBACK_STROKES[name]
    return {"strokeTypeId": sid, "strokeTypeKey": key, "displayOrder": sid}


def _build_step(st: Step, order: int, sport: str) -> w.ExecutableStep:
    tid, tkey = STEP_TYPES["work" if st.kind == "run" else st.kind]
    if st.minutes or st.seconds:
        end = {"conditionTypeId": 2, "conditionTypeKey": "time", "displayOrder": 2, "displayable": True}
        val = (st.minutes or 0) * 60 + (st.seconds or 0)
    elif st.meters:
        end, val = {"conditionTypeId": 3, "conditionTypeKey": "distance", "displayOrder": 3, "displayable": True}, st.meters
    else:
        end, val = {"conditionTypeId": 1, "conditionTypeKey": "lap.button", "displayOrder": 1, "displayable": True}, None
    data: dict[str, Any] = {
        "stepOrder": order,
        "stepType": {"stepTypeId": tid, "stepTypeKey": tkey, "displayOrder": tid},
        "endCondition": end,
        "endConditionValue": val,
        "description": st.note,
        **_primary_target(st),
    }
    if st.cadence_low and st.cadence_high:
        lo, hi = sorted((st.cadence_low, st.cadence_high))
        data |= {"secondaryTargetType": {"workoutTargetTypeId": 3, "workoutTargetTypeKey": "cadence", "displayOrder": 2},
                 "secondaryTargetValueOne": lo, "secondaryTargetValueTwo": hi}
    if sport == "swimming":
        data["strokeType"] = _stroke(st.stroke or "free")
        data["equipmentType"] = {"equipmentTypeId": 0, "displayOrder": 0}
    return w.ExecutableStep(**data)


def _estimate_secs(st: Step, sport: str) -> float:
    if st.minutes or st.seconds:
        return (st.minutes or 0) * 60 + (st.seconds or 0)
    if st.meters:
        if sport == "swimming":
            per100 = _secs(st.swim_pace_slow) if st.swim_pace_slow else 120
            return st.meters / 100 * per100
        if sport == "running":
            return st.meters / 1000 * (_secs(st.pace_slow) if st.pace_slow else 330)
        return st.meters / 1000 * (3600 / (st.speed_low or 28))
    return 0


def _create(sport: str, name: str, steps: list[Step | Repeat], date: str | None,
            description: str | None, extra: dict | None = None) -> dict:
    order, total, built = 0, 0.0, []
    for item in steps:
        order += 1
        if isinstance(item, Repeat):
            group_order, inner = order, []
            for st in item.steps:
                order += 1
                inner.append(_build_step(st, order, sport))
                total += _estimate_secs(st, sport) * item.repeat
            built.append(w.create_repeat_group(item.repeat, inner, group_order))
        else:
            built.append(_build_step(item, order, sport))
            total += _estimate_secs(item, sport)

    workout = w.BaseWorkout(
        workoutName=name,
        sportType=SPORTS[sport],
        description=description,
        estimatedDurationInSecs=int(total),
        workoutSegments=[w.WorkoutSegment(segmentOrder=1, sportType=SPORTS[sport], workoutSteps=built)],
        **(extra or {}),
    )
    g = api()
    created = g.upload_workout(workout.to_dict())
    wid = created.get("workoutId")
    result = {"workoutId": wid, "name": name, "sport": sport, "estimated_minutes": round(total / 60)}
    if date and wid:
        result["scheduled"] = safe(g.schedule_workout, wid, date)
    return result




@mcp.tool(annotations=WRITES)
def create_run_workout(name: str, steps: list[Step | Repeat], date: str | None = None,
                       description: str | None = None) -> dict:
    """Create a structured RUN workout. Targets: pace_fast/pace_slow ('m:ss' per km),
    hr_zone, or cadence. Example: [{"kind":"warmup","minutes":15},
    {"repeat":5,"steps":[{"kind":"work","minutes":4,"pace_fast":"4:10","pace_slow":"4:20"},
    {"kind":"recovery","minutes":2}]},{"kind":"cooldown","minutes":10}]"""
    return _create("running", name, steps, date, description)


@mcp.tool(annotations=WRITES)
def create_bike_workout(name: str, steps: list[Step | Repeat], date: str | None = None,
                        description: str | None = None) -> dict:
    """Create a structured BIKE workout. Targets: ftp_low/ftp_high (% of FTP; the watch
    shows the matching watts from the user's current FTP), power_zone 1-7,
    speed_low/speed_high (km/h), hr_zone; optional cadence_low/high.
    Example sweet spot: [{"kind":"warmup","minutes":15,"ftp_low":50,"ftp_high":65},
    {"repeat":3,"steps":[{"kind":"work","minutes":12,"ftp_low":88,"ftp_high":94},
    {"kind":"recovery","minutes":5,"ftp_low":45,"ftp_high":55}]},
    {"kind":"cooldown","minutes":10,"ftp_low":40,"ftp_high":55}]"""
    return _create("cycling", name, steps, date, description)


@mcp.tool(annotations=WRITES)
def create_swim_workout(name: str, steps: list[Step | Repeat], pool_length_m: float = 25,
                        date: str | None = None, description: str | None = None) -> dict:
    """Create a structured POOL SWIM workout. Use 'meters' for swim steps and 'rest'
    steps with 'seconds' (e.g. 20) between reps. Per step: stroke
    (free/back/breast/fly/im/drill/mixed/any), optional swim_pace_fast/slow
    ('m:ss' per 100 m), note. Example: [{"kind":"warmup","meters":300,"stroke":"free"},
    {"repeat":8,"steps":[{"kind":"work","meters":100,"stroke":"free","swim_pace_fast":"1:45","swim_pace_slow":"1:50"},
    {"kind":"rest","seconds":20}]},{"kind":"cooldown","meters":200,"stroke":"any"}]"""
    extra = {"poolLength": float(pool_length_m),
             "poolLengthUnit": {"unitId": 1, "unitKey": "meter", "factor": 100.0}}
    return _create("swimming", name, steps, date, description, extra)


@mcp.tool(annotations=DELETES)
def delete_workout(workout_id: str) -> dict:
    """Delete a workout (and its calendar entries) from Garmin Connect."""
    return safe(api().delete_workout, workout_id)


@mcp.tool(annotations=READ)
def cycling_ftp() -> dict:
    """The user's current cycling FTP from Garmin (watts)."""
    return safe(api().get_cycling_ftp)


# ------------------------------------------------- intervals.icu (Wahoo trainers)
#
# For people who ride on a Wahoo KICKR with the Wahoo app instead of a Garmin/Tacx
# setup: workouts go on the intervals.icu calendar, intervals.icu sends them to Wahoo.

_intervals = intervals.Account(TOKEN_DIR)
_key_page: intervals.KeyPage | None = None
WAHOO_SETUP = ("For the Wahoo app: on intervals.icu, Settings → connect Wahoo and allow it to "
               "send planned workouts. Planned rides then show up in the Wahoo app.")


def _icu(fn, *args, **kwargs) -> Any:
    try:
        return fn(*args, **kwargs)
    except intervals.IntervalsError as e:
        return {"error": str(e)}
    except Exception as e:  # noqa: BLE001
        return {"error": f"{type(e).__name__}: {e}"}


@mcp.tool(annotations=WRITES)
def intervals_login(switch_account: bool = False) -> dict:
    """Connect intervals.icu (needed to plan bike workouts for a Wahoo KICKR / Wahoo app).
    Opens a page in the user's browser where THEY paste their intervals.icu API key;
    never ask for the key in the chat. Waits up to ~50 s; if not finished, ask the user
    to complete it and call this again. switch_account=True asks for a new key."""
    global _key_page
    if not switch_account and (_key_page is None or not _key_page.active or _key_page.done.is_set()):
        try:
            d = _intervals.load()
            return {"connected": True, **intervals.check_key(d["api_key"]), "wahoo": WAHOO_SETUP}
        except Exception:  # noqa: BLE001
            pass  # no key yet, or it stopped working: open the page
    opened = False
    if _key_page is None or not _key_page.active:
        _key_page = intervals.KeyPage(_intervals)
        opened = webbrowser.open(_key_page.url)
    if _key_page.done.wait(50):
        return {"connected": True, "name": _key_page.name, "just_connected": True,
                "next": "Tell the user it's connected and give them this one remaining step: " + WAHOO_SETUP}
    return {
        "connected": False,
        "page": _key_page.url,
        "browser_opened": opened,
        "next": "Tell the user a page is open in their browser where they paste their intervals.icu "
                "API key (if they can't see it, give them the link). When they say they're done, "
                "call intervals_login again. Never ask for the key here.",
    }


@mcp.tool(annotations=WRITES)
def create_intervals_bike_workout(name: str, date: str, steps: list[Step | Repeat],
                                  description: str | None = None) -> dict:
    """Plan a structured BIKE workout on the intervals.icu calendar, which sends it to the
    Wahoo app so it runs on a Wahoo KICKR in ERG mode. Use this instead of
    create_bike_workout when the user rides on Wahoo (or asks for intervals.icu).
    Same steps as create_bike_workout, but EVERY step needs 'minutes'/'seconds' (or
    'meters') AND a target: ftp_low/ftp_high (% FTP), power_zone or hr_zone;
    optional cadence_low/high and a short word 'note'. date = YYYY-MM-DD.
    Example: [{"kind":"warmup","minutes":10,"ftp_low":50,"ftp_high":65},
    {"repeat":4,"steps":[{"kind":"work","minutes":5,"ftp_low":105,"ftp_high":110},
    {"kind":"recovery","minutes":3,"ftp_low":50,"ftp_high":55}]},
    {"kind":"cooldown","minutes":10,"ftp_low":45,"ftp_high":55}]"""
    try:
        dt.date.fromisoformat(date)
        text = intervals.workout_text(steps, description)
    except ValueError as e:
        return {"error": str(e)}

    def go() -> dict:
        ev = _intervals.call("POST", "/athlete/{athlete}/events", query={"upsertOnUid": "false"}, body={
            "category": "WORKOUT", "type": "Ride", "name": name,
            "start_date_local": f"{date}T00:00:00", "description": text})
        understood = intervals.count_steps(ev.get("workout_doc"))
        result = {"event_id": ev.get("id"), "name": name, "date": date, "steps_understood": understood,
                  "minutes": round((ev.get("moving_time") or 0) / 60) or None,
                  "training_load": ev.get("icu_training_load")}
        d = _intervals.load()
        try:
            result["intervals_ftp_watts"] = intervals.ride_ftp(d["api_key"], d["athlete_id"])
        except Exception:  # noqa: BLE001
            pass
        result["note"] = ("intervals.icu turns % FTP into watts with ITS OWN FTP (intervals_ftp_watts). "
                          "If it differs a lot from Garmin's (cycling_ftp), tell the user to update it "
                          "on intervals.icu (Settings → Cycling). " + WAHOO_SETUP)
        if not understood:
            result["warning"] = ("intervals.icu saved the workout but didn't read any steps from it, "
                                 "so it won't control the trainer. Tell the user and show them the text.")
            result["text_sent"] = text
        return result

    return _icu(go)


def _icu_events(start_date: str, end_date: str) -> list:
    evs = _intervals.call("GET", "/athlete/{athlete}/events", query={
        "oldest": start_date, "newest": end_date, "category": "WORKOUT"}) or []
    return [slim({"event_id": e.get("id"), "date": (e.get("start_date_local") or "")[:10],
                  "name": e.get("name"), "type": e.get("type"),
                  "minutes": round((e.get("moving_time") or 0) / 60) or None,
                  "training_load": e.get("icu_training_load"),
                  "steps_understood": intervals.count_steps(e.get("workout_doc"))}) for e in evs]


@mcp.tool(annotations=READ)
def intervals_workouts(start_date: str, end_date: str | None = None) -> list | dict:
    """Planned workouts on the intervals.icu calendar (the ones that go to the Wahoo app)."""
    return _icu(_icu_events, start_date, end_date or start_date)


@mcp.tool(annotations=DELETES)
def delete_intervals_workout(event_id: str) -> dict:
    """Remove a planned workout from the intervals.icu calendar (and so from the Wahoo app)."""
    def go() -> dict:
        _intervals.call("DELETE", f"/athlete/{{athlete}}/events/{int(event_id)}")
        return {"deleted": event_id}
    return _icu(go)


# ------------------------------------------------------------- FIT file tools
#
# Files live in FIT_DIR on this computer (default Documents/Garmin FIT) and never
# leave it except to go to Garmin.

def _fit_path(p: str) -> Path:
    """Relative names are inside FIT_DIR; '.fit' is added if missing."""
    path = Path(p)
    if not path.is_absolute():
        path = FIT_DIR / path
    return path if path.suffix.lower() == ".fit" else path.with_suffix(".fit")


def _download_fit(activity_id: str) -> Path:
    data = api().download_activity(activity_id, dl_fmt=Garmin.ActivityDownloadFormat.ORIGINAL)
    FIT_DIR.mkdir(parents=True, exist_ok=True)
    out = FIT_DIR / f"{activity_id}_ACTIVITY.fit"
    if data[:2] == b"PK":  # Garmin sends the original as a zip
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            fits = [n for n in z.namelist() if n.lower().endswith(".fit")]
            if not fits:
                raise RuntimeError(f"Activity {activity_id} has no original .fit file "
                                   "(it was probably uploaded as GPX/TCX or entered manually)")
            data = z.read(fits[0])
    out.write_bytes(data)
    return out


def _start_utc(path: Path) -> dt.datetime:
    f = fitmerge.read_fit(path)
    s = f.of(fitmerge.SESSION)
    ts = s[0].get(2) if s else None
    if ts is None:
        ts = next(m.get(fitmerge.TIMESTAMP) for m in f.messages if m.num == fitmerge.RECORD)
    return dt.datetime.fromtimestamp(ts + fitmerge.FIT_EPOCH, dt.timezone.utc)


def _upload(path: Path, exclude: set[str] = frozenset()) -> dict:
    """Upload a .fit and find the new activity id (Garmin may process it async)."""
    g = api()
    resp = g.upload_activity(str(path))
    body = resp.json() if hasattr(resp, "json") else resp
    result = (body or {}).get("detailedImportResult", body) or {}
    failures = result.get("failures") or []
    if failures:
        msgs = [m.get("content") for f in failures for m in (f.get("messages") or [])]
        return {"uploaded": False, "error": "; ".join(filter(None, msgs)) or str(failures)}
    ids = [str(s["internalId"]) for s in result.get("successes") or [] if s.get("internalId")]
    if not ids:  # not processed yet: look it up by start time
        start = _start_utc(path)
        day = start.date()
        for _ in range(10):
            time.sleep(3)
            acts = g.get_activities_by_date((day - dt.timedelta(days=1)).isoformat(),
                                            (day + dt.timedelta(days=1)).isoformat())
            for a in acts:
                gmt = a.get("startTimeGMT")
                if gmt and str(a.get("activityId")) not in exclude:
                    t = dt.datetime.fromisoformat(gmt).replace(tzinfo=dt.timezone.utc)
                    if abs((t - start).total_seconds()) < 5:
                        ids.append(str(a["activityId"]))
            if ids:
                break
    out = {"uploaded": True, "activity_id": ids[0] if ids else None}
    if not ids:
        out["note"] = "Garmin accepted the file but is still processing it; check list_activities in a minute."
    return out


@mcp.tool(annotations=WRITES)
def download_fit(activity_id: str) -> dict:
    """Save an activity's original .fit file to the local FIT folder on this computer.
    Returns the file path (use it with merge_fit / upload_fit)."""
    try:
        p = _download_fit(activity_id)
        return {"path": str(p), "kb": round(p.stat().st_size / 1024)}
    except Exception as e:  # noqa: BLE001
        return {"error": f"{type(e).__name__}: {e}"}


@mcp.tool(annotations=WRITES)
def merge_fit(paths: list[str], out_path: str | None = None) -> dict:
    """Merge 2+ local .fit activity files (same sport, not overlapping in time) into
    one activity. The time between them becomes a pause; all laps, GPS and sensor
    data are kept and the totals are recalculated. Relative paths are in the FIT
    folder. Does not upload anything."""
    try:
        return _merge([_fit_path(p) for p in paths], _fit_path(out_path) if out_path else None)
    except Exception as e:  # noqa: BLE001
        return {"error": f"{type(e).__name__}: {e}"}


def _merge(files: list[Path], out: Path | None = None) -> dict:
    out = out or FIT_DIR / ("merged_" + "_".join(f.stem.replace("_ACTIVITY", "") for f in files) + ".fit")
    out.parent.mkdir(parents=True, exist_ok=True)
    return fitmerge.merge_fit_files(files, out)


def _rename(activity_id: str, name: str) -> bool:
    try:
        api().set_activity_name(activity_id, name)
        return True
    except Exception:  # noqa: BLE001
        return False


@mcp.tool(annotations=WRITES)
def upload_fit(path: str, name: str | None = None) -> dict:
    """Upload a local .fit file to Garmin Connect as a new activity (it then syncs to
    Strava etc. like a watch upload). Optional name sets the activity title."""
    try:
        res = _upload(_fit_path(path))
        if name and res.get("activity_id"):
            res["renamed"] = _rename(res["activity_id"], name)
        return res
    except Exception as e:  # noqa: BLE001
        return {"error": f"{type(e).__name__}: {e}"}


@mcp.tool(annotations=DELETES)
def delete_activity(activity_id: str) -> dict:
    """PERMANENTLY delete an activity from Garmin Connect. Only call this after the
    user has explicitly said yes to deleting this specific activity in the chat.
    A backup of the original .fit is saved to the FIT folder first; if the backup
    fails, nothing is deleted. Does not delete it on Strava."""
    try:
        backup = FIT_DIR / f"{activity_id}_ACTIVITY.fit"
        if not backup.exists():
            backup = _download_fit(activity_id)
    except Exception as e:  # noqa: BLE001
        return {"deleted": False, "error": f"Backup failed, nothing deleted: {type(e).__name__}: {e}"}
    res = safe(api().delete_activity, activity_id)
    if isinstance(res, dict) and "error" in res:
        return {"deleted": False, "backup": str(backup), **res}
    return {"deleted": True, "activity_id": activity_id, "backup": str(backup)}


@mcp.tool(annotations=WRITES)
def combine_activities(activity_ids: list[str], name: str | None = None) -> dict:
    """Join 2+ Garmin activities that were split by accident into one: downloads the
    originals, merges them (gaps become pauses, laps kept) and uploads the result.
    The originals are NOT deleted: afterwards, ask the user whether to delete them
    with delete_activity. name = title for the new activity (default: the first
    original's title)."""
    try:
        g = api()
        paths = [_download_fit(a) for a in activity_ids]
        merged = _merge(paths)
        if name is None:
            starts = sorted(zip((_start_utc(p) for p in paths), activity_ids))
            name = (safe(g.get_activity, starts[0][1]) or {}).get("activityName")
        up = _upload(Path(merged["out_path"]), exclude=set(map(str, activity_ids)))
        if name and up.get("activity_id"):
            up["renamed"] = _rename(up["activity_id"], name)
        return {
            "merged": merged,
            "upload": up,
            "name": name,
            "originals_still_in_garmin": activity_ids,
            "next": "Ask the user before deleting the originals with delete_activity. "
                    "On Strava the originals must be deleted by hand (Strava's API can't delete).",
        }
    except Exception as e:  # noqa: BLE001
        return {"error": f"{type(e).__name__}: {e}"}


if __name__ == "__main__":
    mcp.run()  # stdio, which is what Claude desktop expects
