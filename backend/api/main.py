import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import base64
import argparse
import importlib.util
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel


PROJECT_ROOT = Path(__file__).resolve().parents[2]
RESULTS_DIR = PROJECT_ROOT / "day-trader-skill" / "trader"
FRONTEND_DIST = PROJECT_ROOT / "frontend" / "dist"
TIMEMACHINE_SCRIPT = PROJECT_ROOT / "day-trader-skill" / "trader-timemachine" / "timemachine.py"

RESULT_FILES = {
    "scanner": ("watchlist.json", r"python day-trader-skill\trader-scanner\scan.py daily"),
    "daystocks": ("daystocks.json", r"python day-trader-skill\trader-scanner\day_stocks.py"),
    "dayshorts": ("dayshorts.json", r"python day-trader-skill\trader-scanner\shorts.py day"),
    "swingshorts": ("swingshorts.json", r"python day-trader-skill\trader-scanner\shorts.py swing"),
    "daylongs": ("longstocks-day.json", r"python day-trader-skill\trader-scanner\LongStocks.py day"),
    "swinglongs": ("longstocks-swing.json", r"python day-trader-skill\trader-scanner\LongStocks.py swing"),
}
FO_SCANNERS = {"dayshorts", "swingshorts", "daylongs", "swinglongs"}
_SCAN_CACHE = {}
_TIMEMACHINE_MODULE = None


class TimeMachineRequest(BaseModel):
    symbol: str
    date: str
    entry: float
    stop: float
    target: float
    entry_time: str
    side: str = "buy"
    replays: int = 10000
    seed: int = 19


def _cache_seconds():
    try:
        return max(0, int(os.getenv("SCANNER_CACHE_SECONDS", "60")))
    except ValueError:
        return 60


def _github_document_url(filename: str) -> str:
    base_url = os.getenv("RESULTS_BASE_URL", "").strip().rstrip("/")
    if not base_url:
        return ""

    parsed = urllib.parse.urlsplit(base_url)
    encoded_filename = urllib.parse.quote(filename)
    if "api.github.com" in parsed.netloc:
        path = parsed.path.rstrip("/") + "/" + encoded_filename
        return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, parsed.query, parsed.fragment))
    return base_url + "/" + encoded_filename


def _fetch_github_document(filename: str):
    url = _github_document_url(filename)
    if not url:
        return None

    cache_key = url
    now = time.monotonic()
    cached = _SCAN_CACHE.get(cache_key)
    cache_seconds = _cache_seconds()
    if cached and cached[0] > now:
        return cached[1]

    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "StockMonitor",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = os.getenv("GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = "Bearer " + token

    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, json.JSONDecodeError, UnicodeDecodeError):
        return None

    if "api.github.com" in urllib.parse.urlsplit(url).netloc:
        if not isinstance(payload, dict) or not isinstance(payload.get("content"), str):
            return None
        try:
            payload = json.loads(base64.b64decode(payload["content"]).decode("utf-8"))
        except (ValueError, json.JSONDecodeError, UnicodeDecodeError):
            return None

    if isinstance(payload, dict) and isinstance(payload.get("hits"), list):
        if cache_seconds > 0:
            _SCAN_CACHE[cache_key] = (now + cache_seconds, payload)
        return payload
    return None


def _read_local_document(filename: str):
    result_path = RESULTS_DIR / filename
    try:
        return json.loads(result_path.read_text(encoding="utf-8")), None
    except FileNotFoundError:
        return None, "missing"
    except (OSError, json.JSONDecodeError):
        return None, "invalid"

app = FastAPI(title="StockMonitor API", version="1.0.0", telemetry={"logs": False})
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)


@app.get("/api/health")
def health():
    return {"status": "ok"}


@app.get("/api/scans/{scanner}")
def get_scan_results(scanner: str):
    result_spec = RESULT_FILES.get(scanner)
    if result_spec is None:
        raise HTTPException(status_code=404, detail="Unknown scanner.")

    filename, refresh_command = result_spec
    document = _fetch_github_document(filename)
    local_error = None
    if document is None:
        document, local_error = _read_local_document(filename)

    if document is None:
        if local_error == "invalid":
            raise HTTPException(status_code=500, detail="Could not read saved scanner results.")
        if os.getenv("RESULTS_BASE_URL", "").strip():
            raise HTTPException(
                status_code=404,
                detail=(
                    "No saved results are available from GitHub or the local fallback. "
                    "Generate them from the project root with: " + refresh_command
                ),
            )
        raise HTTPException(
            status_code=404,
            detail=(
                "No saved results are available yet. From the project root, run: "
                + refresh_command
            ),
        )

    if not isinstance(document, dict) or not isinstance(document.get("hits"), list):
        raise HTTPException(status_code=500, detail="Saved scanner results have an invalid format.")
    if scanner in FO_SCANNERS and document.get("universe_name") != "NSE F&O stock underlyings":
        raise HTTPException(
            status_code=409,
            detail=(
                "These F&O scan results use an old universe. Regenerate them with: "
                + refresh_command
            ),
        )
    return document


def _timemachine_module():
    global _TIMEMACHINE_MODULE
    if _TIMEMACHINE_MODULE is None:
        spec = importlib.util.spec_from_file_location("stockmonitor_timemachine", TIMEMACHINE_SCRIPT)
        if spec is None or spec.loader is None:
            raise HTTPException(status_code=500, detail="Could not load the Time Machine engine.")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _TIMEMACHINE_MODULE = module
    return _TIMEMACHINE_MODULE


@app.post("/api/timemachine")
def run_timemachine(request: TimeMachineRequest):
    engine = _timemachine_module()
    if request.replays < 1 or request.replays > 100000:
        raise HTTPException(status_code=422, detail="Replays must be between 1 and 100,000.")
    plan_symbol = request.symbol.strip().upper()
    if plan_symbol.endswith(".NS"):
        plan_symbol = plan_symbol[:-3]
    yahoo_symbol = plan_symbol + ".NS"
    args = argparse.Namespace(
        plan="trader/plan.json",
        symbol=plan_symbol,
        yahoo_symbol=yahoo_symbol,
        side=request.side,
        date=request.date,
        entry=request.entry,
        stop=request.stop,
        target=request.target,
        entry_time=request.entry_time,
        setup="orb",
        or_minutes=15,
        stop_rule="auto",
        replays=request.replays,
        seed=request.seed,
        window=2,
        until=None,
        offline=None,
        now=None,
    )
    try:
        return engine.compute(args)
    except engine.TMError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


if FRONTEND_DIST.is_dir():
    app.mount("/", StaticFiles(directory=str(FRONTEND_DIST), html=True), name="frontend")
