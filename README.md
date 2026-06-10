# Dealership Reel Generator (hosted web app)

Upload raw car-lot footage and get a polished **30-second, 9:16 vertical Reel**
with AI-driven clip selection, beat-synced text overlays, branding (logo / colors
/ font), optional crossfades, a closing CTA frame, and faded background music.

It runs as a normal web app: users **upload** their clips/music/closing/logo in
the browser, the server renders with FFmpeg, and they download the finished MP4.

---

## How it works

1. **Upload** source videos (named by content, e.g. `red-suv-front.mp4`), optional
   music, closing frame, logo, and font. Each request gets a job folder on the server.
2. **Preview Selection** (`/api/plan`) shows which clip the AI picked for each of
   the 6 beats — override any of them from a dropdown.
3. **Render** (`/api/render`) runs in a background thread (gated by a concurrency
   semaphore) and is polled via `/api/progress?job=<id>`.
4. **Download / preview** the result from `/api/output?job=<id>`.

The selection + FFmpeg engine lives in `ai_selector.py` and `reel_builder.py`:
filename match → shortest matching clip → GPT-4o vision fallback on long clips;
cover-crop to 1080×1920 (never stretched); auto-fit/wrapped text via Pillow
metrics; logo overlay; optional crossfades with exact 30s timing.

## File structure

```
app.py            Flask: uploads, plan, render job (multi-user), progress, output
ai_selector.py    3-step smart clip selection (filename → duration → vision)
reel_builder.py   FFmpeg: crop, overlays, branding, crossfade, closing, music
mediabin.py       Resolves ffmpeg/ffprobe (PATH or bundled static-ffmpeg)
templates/        index.html (upload UI)
static/           style.css, app.js (upload → plan → render flow)
Dockerfile        python:3.11-slim + ffmpeg + fonts
render.yaml       Render.com blueprint (web service + persistent disk)
requirements.txt
```

---

## Run locally

```bash
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt        # installs static-ffmpeg if no system ffmpeg
python app.py                          # http://127.0.0.1:5000
```

(`static-ffmpeg` auto-downloads the binaries on first render if FFmpeg isn't on
your PATH, so no manual install is needed.)

## Run with Docker

```bash
docker build -t reel-generator .
docker run -p 8000:8000 -v reel_data:/data reel-generator
# open http://localhost:8000
```

## Deploy (Render.com)

This app needs a **persistent server with FFmpeg** — it cannot run on serverless
platforms like Vercel (long renders, large binary, server-side file storage).
Render, Railway, and Fly.io all work; a one-click blueprint is included for Render:

1. Push this repo to GitHub.
2. Render → **New → Blueprint** → select the repo (it reads `render.yaml`).
3. It provisions a Docker web service + a 10 GB persistent disk mounted at `/data`.
4. Set `APP_PASSWORD` in the dashboard to gate access (renders use real CPU, so
   you don't want it fully open).
5. Deploy → open the service URL.

**Cost note:** FFmpeg renders need real CPU/RAM. Use a paid instance (Render
Standard or larger); free/sleepy tiers will be slow or time out on big clips.

## Configuration (environment variables)

| Var | Default | Purpose |
|---|---|---|
| `APP_PASSWORD` | _(empty)_ | If set, all `/api/*` calls require this password (sent as `X-App-Password`). Empty = open. |
| `RENDER_CONCURRENCY` | `1` | Max simultaneous renders. Raise only on bigger instances. |
| `MAX_UPLOAD_MB` | `1024` | Per-request upload size limit. |
| `JOB_TTL_SECONDS` | `21600` | Auto-delete job folders (uploads + output) after this age. |
| `DATA_DIR` | `./data` (`/data` in Docker) | Where job folders live. |
| `PORT` | `5000` / `8000` | Listen port. |

## Smart selection

Bring your own **OpenAI API key** (entered in the UI, sent only with the render
request, never stored) to enable semantic filename matching + vision scanning of
long clips. Without a key it falls back to filename keyword matching.

## Notes & limits

- Single rendered output per job (`reel_output.mp4`); poll `/api/progress?job=<id>`.
- For multi-instance scale, move job state to Redis + a queue (RQ/Celery) and
  outputs to S3/R2 — the current in-memory `JOBS` map + local disk suit one instance.
- Overrides let you swap **which** clip a beat uses, not trim *where* within it.
```
