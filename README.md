# icesat2-cesium

A CesiumJS web application that shows the current position of ICESat-2 (NORAD 43613) in real time. The page downloads ICESat-2's two-line element set (TLE) from CelesTrak and propagates it in the browser with satellite.js (SGP4), updating the satellite entity every frame. It also draws the orbit path one period behind and one ahead, the ground track, and a panel with live latitude, longitude, altitude, and TLE epoch.

A chat panel on the right connects to Claude Opus 5.5 (by default) through a FastAPI server and ASU's CreateAI platform (model `aws/claude5_5_opus` on CreateAI's OpenAI-compatible endpoint, `https://api-main.aiml.asu.edu/v1`). Each message carries a snapshot of the live satellite state, and Claude can control the globe through five tools that run in the browser: `get_satellite_state`, `find_next_passes`, `set_clock_time`, `fly_to`, and `follow_satellite`.

## Requirements

- A free Cesium ion access token (https://ion.cesium.com/tokens) for imagery and terrain
- A CreateAI project service token (CreateAI project, Profile, API Keys, Request API Key); usage counts against the project's monthly budget
- Python 3.10 or later, with the `venv` module (`sudo apt install python3.10-venv` on Ubuntu 22.04)

CesiumJS 1.146.0 and satellite.js 5.0.0 load from the jsDelivr CDN, so there is no build step.

## Setup

1. Copy the configuration template and add your Cesium ion token:

   ```
   cp config.example.js config.js
   ```

   Edit `config.js` and set `window.CESIUM_ION_TOKEN`. Git ignores `config.js`, so the token is never committed.

2. Store the CreateAI token in a private file outside the project folder:

   ```
   mkdir -p ~/.config/createai
   echo 'CREATEAI_API_KEY="<your CreateAI token>"' > ~/.config/createai/env
   chmod 600 ~/.config/createai/env
   ```

   The model defaults to Claude Opus 5.5 (`aws/claude5_5_opus`) and the endpoint to `https://api-main.aiml.asu.edu/v1`. If your CreateAI project uses a different model or endpoint, add either line to the same file:

   ```
   CREATEAI_MODEL="<model name from your CreateAI project>"
   CREATEAI_BASE_URL="<CreateAI endpoint>"
   ```

   Claude models in the CreateAI catalog as of December 2026, any of which can be set as `CREATEAI_MODEL`:

   | Family | Model names |
   |---|---|
   | Opus | `aws/claude5_5_opus` (default), `aws/claude5_opus`, `aws/claude4_8_opus`, `aws/claude4_7_opus`, `aws/claude4_6_opus`, `aws/claude4_5_opus`, `aws/claude4_1_opus` |
   | Sonnet | `aws/claude5_5_sonnet`, `aws/claude5_sonnet`, `aws/claude4_6_sonnet`, `aws/claude4_5_sonnet` |
   | Haiku | `aws/claude5_5_haiku`, `aws/claude4_5_haiku` |
   | Fable | `aws/claude5_1_fable`, `aws/claude5_fable` |

   Sonnet and Haiku answer faster and cost less than Opus. The catalog differs between CreateAI projects and changes over time; list the models your token can use with:

   ```
   set -a; . ~/.config/createai/env; set +a
   curl -s -H "Authorization: Bearer $CREATEAI_API_KEY" https://api-main.aiml.asu.edu/v1/models | python3 -m json.tool | grep '"id"'
   ```

   Restart `./run.sh` after changing the model. The server logs one `chat timing:` line per Claude request (time to first and last output, total time), which helps compare models. In that line, `model=` is the model the server asked for and `served_by=` is the model CreateAI reports in its reply, so matching values confirm the setting took effect.

   `run.sh` loads this file and passes the token only to the server process, so it never sits in a file the browser can download or in a cloud-synced folder. Do not store it as `ANTHROPIC_API_KEY`: Anthropic tools, Claude Code included, read that variable and would fail to sign in with a CreateAI token.

3. Create the virtual environment and install the dependencies:

   ```
   python3 -m venv .venv
   .venv/bin/pip install -r requirements.txt
   ```

4. Start the server:

   ```
   ./run.sh
   ```

   The first start can take a minute or two when the project sits in a OneDrive folder under WSL, because Python reads its packages across the Windows file system. If `pip install` fails there with an `AssertionError` about `.pyc` files, add `--no-compile`.

5. Open http://localhost:8765/ in a browser.

The server sends only `index.html`, `app.js`, `chat.js`, and `config.js` to the browser; every other file in the folder stays private.

## Usage

- **Follow ICESat-2** locks the camera onto the satellite. Click again to release it.
- The orbit path is cyan and the ground track is yellow. Both are rebuilt every 60 s.
- The server downloads the TLE from CelesTrak at most once every 2 h, CelesTrak's update cycle, and serves it to every browser from `/tle`; pages ask for it every 6 h. After any CelesTrak error the server stops downloading for 2 h and keeps serving the last good TLE, as CelesTrak's usage policy (https://celestrak.org/usage-policy.php) requires. The cache is in `.cache/`, which git ignores.
- Ask the chat panel questions such as "Where is it now?" or "When does it next pass within 200 km of Summit Station, Greenland? Show me." **Clear** starts a new conversation.

These intervals are constants at the top of `server.py`, `app.js`, and `chat.js`.
