"""
app.py -- Flask backend for the Dealership Reel Generator (hosted web version).

Unlike the original local build (which picked folders on your Mac), this version
works for anyone in a browser:

  * Users UPLOAD their source clips / music / closing frame / logo / font.
  * Each request gets a job directory under DATA_DIR.
  * Renders run in a background thread, gated by a concurrency semaphore, with
    per-job progress kept in memory (JOBS) and polled by the client.
  * The finished MP4 is streamed back from the job directory.

The heavy lifting (clip selection + FFmpeg) is reused unchanged from
ai_selector.py and reel_builder.py -- they already operate on folders, so a job
directory is just "the folder of files this user uploaded".

Run locally:  python app.py        (http://127.0.0.1:5000)
In Docker:    gunicorn -w 2 -k gthread --threads 8 -t 0 app:app
"""
import os
import uuid
import time
import shutil
import threading

from flask import Flask, request, jsonify, render_template, send_file, abort
from werkzeug.utils import secure_filename

import ai_selector
import reel_builder

app = Flask(__name__)

# --- Configuration (overridable via environment) ------------------------------
DATA_DIR = os.environ.get("DATA_DIR", os.path.join(os.path.dirname(__file__), "data"))
MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", "1024"))           # 1 GB
RENDER_CONCURRENCY = int(os.environ.get("RENDER_CONCURRENCY", "1"))
JOB_TTL_SECONDS = int(os.environ.get("JOB_TTL_SECONDS", str(6 * 3600)))  # 6h
APP_PASSWORD = os.environ.get("APP_PASSWORD", "").strip()             # "" = open

app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_MB * 1024 * 1024

VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm"}
AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac"}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
FONT_EXTS = {".ttf", ".otf", ".ttc"}

os.makedirs(DATA_DIR, exist_ok=True)

# In-memory job registry: job_id -> state dict
JOBS = {}
JOBS_LOCK = threading.Lock()
RENDER_SEM = threading.BoundedSemaphore(max(1, RENDER_CONCURRENCY))


# --------------------------------------------------------------------------- #
# Auth gate (optional) + job helpers
# --------------------------------------------------------------------------- #
@app.before_request
def _gate():
    if not APP_PASSWORD:
        return
    if request.path == "/" or request.path.startswith("/static"):
        return
    if request.path.startswith("/api"):
        token = request.headers.get("X-App-Password", "")
        if token != APP_PASSWORD:
            return jsonify({"ok": False, "error": "Unauthorized (bad password)."}), 401


def _job_dir(job_id):
    return os.path.join(DATA_DIR, secure_filename(job_id))


def _valid_job(job_id):
    return job_id and os.path.isdir(_job_dir(job_id))


def _set(job_id, **kw):
    with JOBS_LOCK:
        JOBS.setdefault(job_id, {}).update(kw)


def _log(job_id, msg):
    with JOBS_LOCK:
        st = JOBS.setdefault(job_id, {"log": []})
        st.setdefault("log", []).append(msg)
        st["message"] = msg


def _cleanup_old_jobs():
    """Remove job directories older than the TTL (best effort)."""
    now = time.time()
    try:
        for name in os.listdir(DATA_DIR):
            p = os.path.join(DATA_DIR, name)
            if os.path.isdir(p) and now - os.path.getmtime(p) > JOB_TTL_SECONDS:
                shutil.rmtree(p, ignore_errors=True)
                with JOBS_LOCK:
                    JOBS.pop(name, None)
    except FileNotFoundError:
        pass


# --------------------------------------------------------------------------- #
# Uploads -- create a job directory from the user's files
# --------------------------------------------------------------------------- #
def _save(file_storage, dest_dir, allowed):
    name = secure_filename(file_storage.filename or "")
    if not name:
        return None
    if os.path.splitext(name)[1].lower() not in allowed:
        return None
    os.makedirs(dest_dir, exist_ok=True)
    path = os.path.join(dest_dir, name)
    file_storage.save(path)
    return name


@app.route("/api/uploads", methods=["POST"])
def uploads():
    _cleanup_old_jobs()
    job_id = uuid.uuid4().hex
    jd = _job_dir(job_id)
    os.makedirs(jd, exist_ok=True)

    sources = [n for f in request.files.getlist("source")
               if (n := _save(f, os.path.join(jd, "source"), VIDEO_EXTS))]
    music = [n for f in request.files.getlist("music")
             if (n := _save(f, os.path.join(jd, "music"), AUDIO_EXTS))]

    closing = logo = font = None
    if "closing" in request.files:
        closing = _save(request.files["closing"], jd, VIDEO_EXTS | IMAGE_EXTS)
    if "logo" in request.files:
        logo = _save(request.files["logo"], jd, IMAGE_EXTS)
    if "font" in request.files:
        font = _save(request.files["font"], jd, FONT_EXTS)

    if not sources:
        shutil.rmtree(jd, ignore_errors=True)
        return jsonify({"ok": False,
                        "error": "Upload at least one source video."}), 400

    _set(job_id, files={"closing": closing, "logo": logo, "font": font})
    return jsonify({"ok": True, "job_id": job_id,
                    "sources": sorted(sources), "music": sorted(music),
                    "closing": closing, "logo": logo, "font": font})


# --------------------------------------------------------------------------- #
# Validation / config helpers
# --------------------------------------------------------------------------- #
def _check_beats(beats):
    if len(beats) != 6:
        return "Exactly 6 script beats are required."
    for i, b in enumerate(beats):
        if not (b.get("header", "").strip() or b.get("subtext", "").strip()):
            return "Beat %d is blank (needs a header or subtext)." % (i + 1)
    return None


def _normalize_color(c):
    c = (c or "").strip()
    if not c:
        return "black"
    return "0x" + c[1:] if c.startswith("#") else c


def _branding_opts(cfg, jd, files):
    logo = files.get("logo")
    font = files.get("font")
    return {
        "font_path": os.path.join(jd, font) if font else None,
        "logo_path": os.path.join(jd, logo) if logo else None,
        "brand_color": _normalize_color(cfg.get("brand_color", "")),
        "transitions": bool(cfg.get("transitions")),
    }


def _valid_videos(src):
    out = {}
    for v in ai_selector.get_video_files(src):
        if ai_selector.probe_duration(v) > 0:
            out[os.path.basename(v)] = v
    return out


def _specs_from_plan(plan, src, durs):
    videos = _valid_videos(src)
    specs = []
    for i, entry in enumerate(plan):
        fname = entry.get("file", "")
        path = videos.get(fname)
        if not path:
            raise ValueError("Selected clip not found: %s" % fname)
        dur = ai_selector.probe_duration(path)
        d = durs[i]
        loop = dur < d
        if entry.get("overridden") or "start" not in entry:
            start = 0.0 if loop else max(0.0, (dur - d) / 2.0)
        else:
            start = float(entry.get("start", 0) or 0)
            if not loop:
                start = min(start, max(0.0, dur - d))
        specs.append({"video": path, "start": start, "duration": d, "loop": loop,
                      "method": entry.get("method")
                                or ("manual override" if entry.get("overridden")
                                    else "from preview")})
    return specs


# --------------------------------------------------------------------------- #
# Plan (preview selection) -- no rendering
# --------------------------------------------------------------------------- #
@app.route("/api/plan", methods=["POST"])
def plan_route():
    cfg = request.get_json(force=True)
    job_id = cfg.get("job_id", "")
    if not _valid_job(job_id):
        return jsonify({"ok": False, "error": "Upload your files first."}), 400
    err = _check_beats(cfg.get("beats", []))
    if err:
        return jsonify({"ok": False, "error": err}), 400

    src = os.path.join(_job_dir(job_id), "source")
    try:
        durs = reel_builder.beat_durations()
        msgs = []
        plan = ai_selector.build_plan(cfg["beats"], src,
                                      cfg.get("api_key", "").strip(),
                                      beat_duration=durs[0], progress=msgs.append)
        sources = sorted(_valid_videos(src).keys())
        out = [{"beat": i + 1, "file": os.path.basename(s["video"]),
                "method": s["method"], "start": round(s["start"], 2),
                "loop": s["loop"]} for i, s in enumerate(plan)]
        return jsonify({"ok": True, "plan": out, "sources": sources, "log": msgs})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


# --------------------------------------------------------------------------- #
# Render
# --------------------------------------------------------------------------- #
def _run_job(job_id, cfg):
    acquired = False
    try:
        _set(job_id, percent=2, message="Queued...", error=None, result=None)
        RENDER_SEM.acquire()
        acquired = True

        jd = _job_dir(job_id)
        src = os.path.join(jd, "source")
        music = os.path.join(jd, "music")
        with JOBS_LOCK:
            files = JOBS.get(job_id, {}).get("files", {}) or {}
        closing = os.path.join(jd, files["closing"]) if files.get("closing") else ""

        _set(job_id, percent=5, message="Planning clip selection...")
        beats = cfg["beats"]
        durs = reel_builder.beat_durations()

        if cfg.get("plan"):
            _log(job_id, "Using your confirmed clip selection.")
            specs = _specs_from_plan(cfg["plan"], src, durs)
        else:
            api_key = cfg.get("api_key", "").strip()
            if not api_key:
                _log(job_id, "No API key -- using offline keyword matching.")
            plan = ai_selector.build_plan(beats, src, api_key,
                                          beat_duration=durs[0],
                                          progress=lambda m: _log(job_id, m))
            specs = []
            for spec, d in zip(plan, durs):
                spec["duration"] = d
                specs.append(spec)

        out_dir = os.path.join(jd, "output")
        os.makedirs(out_dir, exist_ok=True)
        out_path = os.path.join(out_dir, "reel_output.mp4")

        def prog(pct, msg):
            _set(job_id, percent=pct)
            _log(job_id, msg)

        result = reel_builder.render_reel(
            specs, beats, closing, music, out_path, prog,
            opts=_branding_opts(cfg, jd, files))

        _set(job_id, running=False, percent=100, result=result, message="Complete")
    except Exception as exc:
        _set(job_id, running=False, error=str(exc), message="Error: %s" % exc)
        _log(job_id, "ERROR: %s" % exc)
    finally:
        if acquired:
            RENDER_SEM.release()


@app.route("/api/render", methods=["POST"])
def render():
    cfg = request.get_json(force=True)
    job_id = cfg.get("job_id", "")
    if not _valid_job(job_id):
        return jsonify({"ok": False, "error": "Upload your files first."}), 400
    err = _check_beats(cfg.get("beats", []))
    if err:
        return jsonify({"ok": False, "error": err}), 400

    with JOBS_LOCK:
        if JOBS.get(job_id, {}).get("running"):
            return jsonify({"ok": False, "error": "This job is already rendering."}), 409
        JOBS.setdefault(job_id, {})
        JOBS[job_id].update(running=True, percent=0, message="Starting...",
                            log=[], error=None, result=None)

    threading.Thread(target=_run_job, args=(job_id, cfg), daemon=True).start()
    return jsonify({"ok": True, "job_id": job_id})


@app.route("/api/progress")
def progress():
    job_id = request.args.get("job", "")
    with JOBS_LOCK:
        st = dict(JOBS.get(job_id, {}))
    if not st:
        return jsonify({"running": False, "percent": 0, "message": "Idle",
                        "log": [], "error": None, "result": None})
    st.setdefault("log", [])
    return jsonify(st)


@app.route("/api/output")
def output_file():
    job_id = request.args.get("job", "")
    path = os.path.join(_job_dir(job_id), "output", "reel_output.mp4")
    if not _valid_job(job_id) or not os.path.exists(path):
        abort(404)
    return send_file(path, mimetype="video/mp4", conditional=True,
                     download_name="reel_output.mp4")


@app.route("/api/health")
def health():
    return jsonify({"ok": True})


@app.route("/")
def index():
    return render_template("index.html", needs_password=bool(APP_PASSWORD))


if __name__ == "__main__":
    print("Reel Generator (hosted mode) at http://127.0.0.1:5000")
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", "5000")),
            debug=False, threaded=True)
