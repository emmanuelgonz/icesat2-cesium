// Chat panel: sends the conversation to /chat, streams Claude's reply, and runs Claude's
// tool calls against the globe through window.icesat (defined in app.js).

const MAX_TOOL_ROUNDS = 10;          // tool-call round trips allowed per user message
const PASS_STEP_S = 30;              // coarse search step for find_next_passes
const EARTH_RADIUS_KM = 6371.0;

const chatLog = document.getElementById("chatLog");
const chatForm = document.getElementById("chatForm");
const chatInput = document.getElementById("chatInput");
const chatSend = document.getElementById("chatSend");
const chatClear = document.getElementById("chatClear");

let messages = [];                   // full history in Messages API shape; sent with every request
let busy = false;

// ---------- live state snapshot (attached to every user message) ----------

function liveStateText() {
  const ic = window.icesat;
  const date = ic.clockDate();
  const state = ic.propagate(date);
  const lines = [
    "[Live state]",
    `App clock (UTC): ${date.toISOString().slice(0, 19)}Z (${ic.isClockLive() ? "live" : "set by user or tool, not live"})`,
  ];
  if (state) {
    lines.push(`Latitude: ${state.lat.toFixed(3)} deg`);
    lines.push(`Longitude: ${state.lon.toFixed(3)} deg`);
    lines.push(`Altitude: ${state.altKm.toFixed(1)} km`);
  } else {
    lines.push("Position: unavailable (TLE not loaded yet)");
  }
  lines.push(`TLE epoch (UTC): ${ic.tleEpoch() || "not loaded"}`);
  lines.push(`Camera following satellite: ${ic.isFollowing() ? "yes" : "no"}`);
  return lines.join("\n");
}

// ---------- tools ----------

function toolError(message) {
  return { error: message };
}

function num(value, min, max, name) {
  if (typeof value !== "number" || !Number.isFinite(value) || value < min || value > max) {
    throw new Error(`${name} must be a number from ${min} to ${max}`);
  }
  return value;
}

function parseUtc(text, name) {
  if (typeof text !== "string") throw new Error(`${name} must be an ISO 8601 string`);
  const date = new Date(text);
  if (Number.isNaN(date.getTime())) throw new Error(`${name} is not a valid ISO 8601 time: ${text}`);
  return date;
}

function stateAt(date) {
  const state = window.icesat.propagate(date);
  if (!state) throw new Error("TLE not loaded yet, or propagation failed at that time");
  return {
    time_utc: date.toISOString().slice(0, 19) + "Z",
    lat: Number(state.lat.toFixed(4)),
    lon: Number(state.lon.toFixed(4)),
    alt_km: Number(state.altKm.toFixed(2)),
  };
}

// Great-circle ground distance in km.
function groundDistanceKm(lat1, lon1, lat2, lon2) {
  const toRad = Math.PI / 180;
  const dLat = (lat2 - lat1) * toRad;
  const dLon = (lon2 - lon1) * toRad;
  const a = Math.sin(dLat / 2) ** 2 + Math.cos(lat1 * toRad) * Math.cos(lat2 * toRad) * Math.sin(dLon / 2) ** 2;
  return 2 * EARTH_RADIUS_KM * Math.asin(Math.min(1, Math.sqrt(a)));
}

function distanceAt(ms, lat, lon) {
  const s = window.icesat.propagate(new Date(ms));
  return s ? groundDistanceKm(lat, lon, s.lat, s.lon) : Infinity;
}

// Coarse 30 s scan for local minima of ground distance, refined at 1 s around each minimum.
function findNextPasses({ lat, lon, radius_km, hours_ahead }) {
  num(lat, -90, 90, "lat");
  num(lon, -180, 180, "lon");
  num(radius_km, 1, 3000, "radius_km");
  num(hours_ahead, 1, 168, "hours_ahead");
  const start = window.icesat.clockDate().getTime();
  const end = start + hours_ahead * 3600 * 1000;
  const stepMs = PASS_STEP_S * 1000;
  const passes = [];
  let prev2 = distanceAt(start - stepMs, lat, lon);
  let prev1 = distanceAt(start, lat, lon);
  for (let t = start + stepMs; t <= end && passes.length < 10; t += stepMs) {
    const d = distanceAt(t, lat, lon);
    if (prev1 <= prev2 && prev1 < d && prev1 <= radius_km + 250) {
      let bestT = t - stepMs;
      let bestD = prev1;
      for (let r = t - 2 * stepMs; r <= t; r += 1000) {
        const dr = distanceAt(r, lat, lon);
        if (dr < bestD) { bestD = dr; bestT = r; }
      }
      if (bestD <= radius_km && bestT >= start) {
        const s = stateAt(new Date(bestT));
        passes.push({ time_utc: s.time_utc, min_distance_km: Number(bestD.toFixed(1)), sat_lat: s.lat, sat_lon: s.lon });
      }
    }
    prev2 = prev1;
    prev1 = d;
  }
  return { searched_from_utc: new Date(start).toISOString().slice(0, 19) + "Z", hours_ahead, passes };
}

const TOOL_HANDLERS = {
  get_satellite_state(input) {
    const date = input.time_utc ? parseUtc(input.time_utc, "time_utc") : window.icesat.clockDate();
    return stateAt(date);
  },
  find_next_passes: findNextPasses,
  set_clock_time(input) {
    if (input.time_utc === "now") {
      window.icesat.setClockLive();
      return { clock: "live", ...stateAt(window.icesat.clockDate()) };
    }
    const date = parseUtc(input.time_utc, "time_utc");
    window.icesat.setClockTime(date);
    return { clock: "set", ...stateAt(date) };
  },
  fly_to(input) {
    num(input.lat, -90, 90, "lat");
    num(input.lon, -180, 180, "lon");
    num(input.height_km, 1, 50000, "height_km");
    window.icesat.setFollow(false);
    window.icesat.viewer.camera.flyTo({
      destination: Cesium.Cartesian3.fromDegrees(input.lon, input.lat, input.height_km * 1000),
      duration: 2.5,
    });
    return { ok: true, lat: input.lat, lon: input.lon, height_km: input.height_km };
  },
  follow_satellite(input) {
    if (typeof input.on !== "boolean") throw new Error("on must be true or false");
    window.icesat.setFollow(input.on);
    return { ok: true, following: input.on };
  },
};

// Runs one OpenAI-format tool call; arguments arrive as a JSON string and are validated here.
function runTool(call) {
  const name = call.function?.name;
  const handler = TOOL_HANDLERS[name];
  let result;
  try {
    if (!handler) throw new Error(`Unknown tool: ${name}`);
    let input;
    try {
      input = JSON.parse(call.function.arguments || "{}");
    } catch {
      throw new Error("Tool arguments were not valid JSON");
    }
    if (!input || typeof input !== "object" || Array.isArray(input)) throw new Error("Tool arguments must be a JSON object");
    result = handler(input);
  } catch (err) {
    result = toolError(err.message);
  }
  return { role: "tool", tool_call_id: call.id, content: JSON.stringify(result) };
}

// ---------- rendering ----------

function addBubble(role, text = "") {
  const div = document.createElement("div");
  div.className = `msg ${role}`;
  div.textContent = text;
  chatLog.appendChild(div);
  chatLog.scrollTop = chatLog.scrollHeight;
  return div;
}

// One status line at a time: what the panel is waiting on. Removed when Claude's text arrives
// or the turn ends, so finished steps do not leave stale "running" lines behind.
const TOOL_STATUS = {
  get_satellite_state: "Reading the satellite position...",
  find_next_passes: "Searching for passes...",
  set_clock_time: "Setting the clock...",
  fly_to: "Moving the camera...",
  follow_satellite: "Updating camera follow...",
};
let statusBubble = null;
let statusTimer = null;

function setStatus(text, showElapsed = false) {
  clearStatus();
  statusBubble = addBubble("status", text);
  if (showElapsed) {
    const started = Date.now();
    statusTimer = setInterval(() => {
      statusBubble.textContent = `${text} ${Math.round((Date.now() - started) / 1000)} s`;
    }, 1000);
  }
}

function clearStatus() {
  clearInterval(statusTimer);
  statusTimer = null;
  statusBubble?.remove();
  statusBubble = null;
}

// Lets the browser draw the status line before a synchronous tool blocks the page.
const nextPaint = () => new Promise((resolve) => requestAnimationFrame(() => setTimeout(resolve, 0)));

function setBusy(value) {
  busy = value;
  chatSend.disabled = value;
  chatInput.disabled = value;
  if (!value) chatInput.focus();
}

// ---------- request / stream ----------

// POST the history to /chat and read the server-sent events; returns the "done" or "error" event.
async function requestTurn(bubble) {
  setStatus("Waiting for Claude...", true);
  const response = await fetch("/chat", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ messages }),
  });
  if (!response.ok) return { type: "error", message: `Server error ${response.status}` };

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let last = { type: "error", message: "Stream ended without a reply." };
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let sep;
    while ((sep = buffer.indexOf("\n\n")) !== -1) {
      const chunk = buffer.slice(0, sep);
      buffer = buffer.slice(sep + 2);
      if (!chunk.startsWith("data: ")) continue;
      const event = JSON.parse(chunk.slice(6));
      if (event.type === "text") {
        if (statusBubble) clearStatus();
        bubble.textContent += event.text;
        chatLog.scrollTop = chatLog.scrollHeight;
      } else if (event.type === "done" || event.type === "error") {
        last = event;
      }
    }
  }
  return last;
}

async function converse() {
  for (let round = 0; round <= MAX_TOOL_ROUNDS; round++) {
    const bubble = addBubble("assistant");
    let event;
    try {
      event = await requestTurn(bubble);
    } catch (err) {
      event = { type: "error", message: `Network error: ${err.message}` };
    }
    clearStatus();
    if (!bubble.textContent) bubble.remove();

    if (event.type === "error") {
      addBubble("error", event.message);
      return;
    }
    const toolCalls = event.message.tool_calls || [];
    if (event.finish_reason === "length") {
      // A cut-off tool call has incomplete arguments; keep only the text in the history.
      messages.push({ role: "assistant", content: event.message.content || "" });
      addBubble("error", toolCalls.length ? "Reply was cut off before a tool call finished." : "Reply was cut off at the length limit.");
      return;
    }
    messages.push(event.message);
    if (event.finish_reason === "content_filter") {
      addBubble("error", "The reply was stopped by a content filter.");
      return;
    }
    if (!toolCalls.length) return;

    // One tool message per call, in order, directly after the assistant message.
    for (const call of toolCalls) {
      setStatus(TOOL_STATUS[call.function?.name] || `Running ${call.function?.name}...`);
      await nextPaint();
      messages.push(runTool(call));
    }
  }
  addBubble("error", `Stopped after ${MAX_TOOL_ROUNDS} tool rounds.`);
}

chatForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const text = chatInput.value.trim();
  if (!text || busy) return;
  chatInput.value = "";
  addBubble("user", text);
  messages.push({ role: "user", content: `${text}\n\n${liveStateText()}` });
  setBusy(true);
  try {
    await converse();
  } finally {
    clearStatus();
    setBusy(false);
  }
});

chatInput.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey) {
    event.preventDefault();
    chatForm.requestSubmit();
  }
});

chatClear.addEventListener("click", () => {
  if (busy) return;
  messages = [];
  chatLog.replaceChildren();
});
