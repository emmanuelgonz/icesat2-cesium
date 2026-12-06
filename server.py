"""FastAPI server for the ICESat-2 tracker: serves the static page and relays chat to Claude.

Claude is reached through ASU's CreateAI platform, which exposes an OpenAI-compatible
Chat Completions endpoint; the OpenAI SDK is used only as the client for that gateway.
The CreateAI service token is read from the CREATEAI_API_KEY environment variable (run.sh
loads it from ~/.config/createai/env) and is never sent to the browser. The same file may set
CREATEAI_MODEL and CREATEAI_BASE_URL to override the default model and endpoint. The server is
stateless: the browser holds the conversation and sends the full history with every /chat
request. Tools run in the browser, so the server only streams Claude's reply back.

The ICESat-2 TLE is downloaded from CelesTrak by the server, at most once per 2 hours, and
served to every browser from /tle (see TleCache).

Run with:  ./run.sh
"""

import asyncio
import gzip
import json
import logging
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

import openai
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parent
# Both can be overridden in ~/.config/createai/env, e.g. for a project without Opus 5.5 access.
CREATEAI_BASE_URL = os.environ.get("CREATEAI_BASE_URL") or "https://api-main.aiml.asu.edu/v1"
MODEL = os.environ.get("CREATEAI_MODEL") or "aws/claude5_5_opus"   # default: Claude Opus 5.5
MAX_TOKENS = 16000
CHAT_TIMEOUT_S = 120             # whole CreateAI reply must arrive within this time

# CelesTrak usage policy: GP data updates every 2 h, download it at most once per update, and stop
# requesting after any non-200 response. One server-side cache serves every browser.
NORAD_ID = 43613
TLE_URL = f"https://celestrak.org/NORAD/elements/gp.php?CATNR={NORAD_ID}&FORMAT=TLE"
TLE_MAX_AGE_S = 2 * 3600          # re-download no more often than CelesTrak's update cycle
TLE_BACKOFF_S = 2 * 3600          # pause after any non-200 response or network failure
TLE_CACHE_FILE = ROOT / ".cache" / f"tle_{NORAD_ID}.json"   # not in STATIC_FILES, so never served

if not os.environ.get("CREATEAI_API_KEY"):
    raise SystemExit("CREATEAI_API_KEY is not set; start the server with ./run.sh")

# Only these files are served; everything else in the folder (.venv, .git, server.py) stays private.
STATIC_FILES = {
    "index.html": "text/html",
    "app.js": "text/javascript",
    "chat.js": "text/javascript",
    "config.js": "text/javascript",
}

SYSTEM_PROMPT = """You are the assistant inside a CesiumJS web app that tracks NASA's ICESat-2 \
satellite (NORAD 43613) in real time. The app propagates CelesTrak's two-line element set (TLE) \
with SGP4 (satellite.js) and draws the satellite, its orbit path (cyan) and its ground track \
(yellow) on a 3D globe.

Each user message ends with a [Live state] block giving the app clock time, the satellite's \
latitude, longitude and altitude at that time, the TLE epoch, and whether the clock is live or \
set to another time. Use it to answer questions about where the satellite is now.

You can control the globe with tools that run in the user's browser:
- get_satellite_state: position at any past or future time.
- find_next_passes: times when the ground track passes within a radius of a place.
- set_clock_time: move the app clock to a time (or back to "now") so the globe shows it.
- fly_to: move the camera to a place.
- follow_satellite: lock or release the camera on the satellite.

When the user asks to see something, use the tools to show it on the globe, then say briefly \
what you did. Positions come from SGP4 propagation of a single TLE, so they degrade by roughly \
a few kilometers per day away from the TLE epoch; say so when you predict passes more than a \
couple of days ahead. Keep answers short; the chat panel is narrow and shows plain text, so do \
not use Markdown tables or headings."""


def function_tool(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required},
        },
    }


TOOLS = [
    function_tool(
        "get_satellite_state",
        "Return ICESat-2's latitude, longitude (degrees) and altitude (km) at a given UTC time, "
        "computed by SGP4 from the current TLE. Omit time_utc for the app clock's current time.",
        {"time_utc": {"type": "string", "description": "ISO 8601 UTC time, e.g. 2026-12-02T18:30:00Z."}},
        [],
    ),
    function_tool(
        "find_next_passes",
        "Search forward from the app clock's current time for passes where ICESat-2's ground "
        "track comes within radius_km of a point. Returns up to 10 passes with the time of "
        "closest approach and the minimum ground distance.",
        {
            "lat": {"type": "number", "description": "Target latitude, -90 to 90."},
            "lon": {"type": "number", "description": "Target longitude, -180 to 180."},
            "radius_km": {"type": "number", "description": "Maximum ground distance from the target, 1 to 3000 km."},
            "hours_ahead": {"type": "number", "description": "How far ahead to search, 1 to 168 hours."},
        },
        ["lat", "lon", "radius_km", "hours_ahead"],
    ),
    function_tool(
        "set_clock_time",
        "Set the app clock so the globe, orbit path, ground track and panel show ICESat-2 at that "
        'time. Pass "now" to return to the live clock.',
        {"time_utc": {"type": "string", "description": 'ISO 8601 UTC time, or "now" for the live clock.'}},
        ["time_utc"],
    ),
    function_tool(
        "fly_to",
        "Fly the camera to look down on a point from a height above the ground. Releases the "
        "camera if it is following the satellite.",
        {
            "lat": {"type": "number", "description": "Latitude, -90 to 90."},
            "lon": {"type": "number", "description": "Longitude, -180 to 180."},
            "height_km": {
                "type": "number",
                "description": "Camera height above the ground, 1 to 50000 km. About 2000 km shows "
                "a region; 20000 km shows a hemisphere.",
            },
        },
        ["lat", "lon", "height_km"],
    ),
    function_tool(
        "follow_satellite",
        "Lock the camera onto ICESat-2 (on=true) or release it (on=false).",
        {"on": {"type": "boolean"}},
        ["on"],
    ),
]

class TleCache:
    """Holds the latest TLE in memory and on disk; the backoff time also survives restarts."""

    def __init__(self, path: Path):
        self.path = path
        self.lock = asyncio.Lock()
        self.state = {"line1": None, "line2": None, "fetched_at": 0.0, "backoff_until": 0.0, "last_error": None}
        if path.is_file():
            try:
                self.state.update(json.loads(path.read_text()))
            except (OSError, ValueError):
                pass

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.state))

    @staticmethod
    def _download() -> tuple[int, str]:
        req = urllib.request.Request(
            TLE_URL, headers={"Accept-Encoding": "gzip", "User-Agent": "icesat2-cesium-tracker"}
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                return resp.status, body.decode("utf-8", "replace")
        except urllib.error.HTTPError as err:
            return err.code, ""

    async def get(self) -> dict:
        async with self.lock:
            now = time.time()
            st = self.state
            fresh = st["line1"] and now - st["fetched_at"] < TLE_MAX_AGE_S
            if not fresh and now >= st["backoff_until"]:
                try:
                    status, text = await asyncio.to_thread(self._download)
                except (urllib.error.URLError, OSError) as err:
                    status, text = 0, ""
                    st["last_error"] = f"network error: {err}"
                lines = [ln.strip() for ln in text.splitlines()]
                line1 = next((ln for ln in lines if ln.startswith("1 ")), None)
                line2 = next((ln for ln in lines if ln.startswith("2 ")), None)
                if status == 200 and line1 and line2:
                    st.update(line1=line1, line2=line2, fetched_at=now, last_error=None)
                else:
                    if status:
                        st["last_error"] = f"CelesTrak HTTP {status}" if status != 200 else "no TLE lines in response"
                    st["backoff_until"] = now + TLE_BACKOFF_S
                self._save()
            return dict(st)


tle_cache = TleCache(TLE_CACHE_FILE)
client = openai.AsyncOpenAI(api_key=os.environ["CREATEAI_API_KEY"], base_url=CREATEAI_BASE_URL)
app = FastAPI()
log = logging.getLogger("uvicorn.error")   # prints in the uvicorn console


class ChatRequest(BaseModel):
    messages: list[dict]


def sse(event: dict) -> str:
    return f"data: {json.dumps(event)}\n\n"


async def stream_chat(messages: list[dict]):
    text_parts: list[str] = []
    tool_calls: dict[int, dict] = {}   # streamed tool calls, assembled by index
    finish_reason = None
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    deadline = t0 + CHAT_TIMEOUT_S
    first_out = last_out = None        # seconds from request to first and last piece of output
    chunks = 0
    served_models: set[str] = set()    # model names CreateAI reports in its reply chunks

    def log_timing(outcome: str) -> None:
        # first_out ~= last_out with a long reply means CreateAI delivered the reply in one burst.
        fmt = lambda v: "-" if v is None else f"{v:.1f}s"
        names = ",".join(c["function"]["name"] for c in tool_calls.values()) or "-"
        log.info(
            "chat timing: %s model=%s served_by=%s first_output=%s last_output=%s total=%.1fs chunks=%d text_chars=%d tools=%s finish=%s",
            outcome, MODEL, ",".join(sorted(served_models)) or "-", fmt(first_out), fmt(last_out), loop.time() - t0, chunks,
            sum(map(len, text_parts)), names, finish_reason,
        )

    stream = None
    try:
        stream = await asyncio.wait_for(
            client.chat.completions.create(
                model=MODEL,
                max_tokens=MAX_TOKENS,
                messages=[{"role": "system", "content": SYSTEM_PROMPT}, *messages],
                tools=TOOLS,
                stream=True,
            ),
            timeout=deadline - loop.time(),
        )
        chunk_iter = stream.__aiter__()
        while True:
            try:
                chunk = await asyncio.wait_for(chunk_iter.__anext__(), timeout=deadline - loop.time())
            except StopAsyncIteration:
                break
            chunks += 1
            if chunk.model:
                served_models.add(chunk.model)
            if not chunk.choices:
                continue
            choice = chunk.choices[0]
            delta = choice.delta
            if delta and (delta.content or delta.tool_calls):
                last_out = loop.time() - t0
                if first_out is None:
                    first_out = last_out
            if delta and delta.content:
                text_parts.append(delta.content)
                yield sse({"type": "text", "text": delta.content})
            for tc in (delta.tool_calls or []) if delta else []:
                call = tool_calls.setdefault(
                    tc.index, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}}
                )
                if tc.id:
                    call["id"] = tc.id
                if tc.function and tc.function.name:
                    if not call["function"]["name"]:
                        yield sse({"type": "tool_start", "name": tc.function.name})
                    call["function"]["name"] += tc.function.name
                if tc.function and tc.function.arguments:
                    call["function"]["arguments"] += tc.function.arguments
            if choice.finish_reason:
                finish_reason = choice.finish_reason
    except asyncio.TimeoutError:
        log_timing("timeout")
        if stream is not None:
            await stream.close()
        yield sse({"type": "error", "message": f"CreateAI did not finish answering within {CHAT_TIMEOUT_S} s. Please try again."})
        return
    except openai.AuthenticationError:
        log_timing("error")
        yield sse({"type": "error", "message": "CreateAI rejected the API key (CREATEAI_API_KEY)."})
        return
    except openai.RateLimitError:
        log_timing("error")
        yield sse({"type": "error", "message": "CreateAI rate or monthly budget limit reached. Try again later."})
        return
    except openai.APIStatusError as err:
        log_timing("error")
        yield sse({"type": "error", "message": f"CreateAI error {err.status_code}: {err.message}"})
        return
    except openai.APIConnectionError:
        log_timing("error")
        yield sse({"type": "error", "message": "Could not reach the CreateAI API."})
        return

    log_timing("ok")
    assistant = {"role": "assistant", "content": "".join(text_parts) or None}
    if tool_calls:
        assistant["tool_calls"] = [tool_calls[i] for i in sorted(tool_calls)]
    yield sse({"type": "done", "message": assistant, "finish_reason": finish_reason})


@app.post("/chat")
async def chat(request: ChatRequest):
    if not request.messages:
        raise HTTPException(status_code=400, detail="messages must not be empty")
    return StreamingResponse(stream_chat(request.messages), media_type="text/event-stream")


@app.get("/tle")
async def tle():
    st = await tle_cache.get()
    now = time.time()
    if not st["line1"]:
        raise HTTPException(status_code=503, detail=f"No TLE available yet ({st['last_error'] or 'not downloaded'}).")
    return {
        "norad_id": NORAD_ID,
        "line1": st["line1"],
        "line2": st["line2"],
        "fetched_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(st["fetched_at"])),
        "stale": now - st["fetched_at"] >= TLE_MAX_AGE_S,
        "last_error": st["last_error"],
        "retry_after_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(st["backoff_until"]))
        if st["backoff_until"] > now else None,
    }


@app.get("/")
async def index():
    return FileResponse(ROOT / "index.html", media_type="text/html")


@app.get("/{name}")
async def static_file(name: str):
    if name not in STATIC_FILES:
        raise HTTPException(status_code=404)
    path = ROOT / name
    if not path.is_file():
        raise HTTPException(status_code=404)
    return FileResponse(path, media_type=STATIC_FILES[name])
