"""
ai_selector.py
==============

Implements the 3-step "smart clip selection" hierarchy described in the spec:

  Step 1  Filename matching (primary) -- an LLM semantically maps each of the 6
          script beats to the most relevant source-video filename.
  Step 2  Prioritise shorter clips    -- ffprobe durations are read and the
          shortest acceptable match wins.
  Step 3  Visual AI scanning (fallback)-- if only long clips match, frames are
          sampled at 1 fps and sent to a Vision model which returns the exact
          second whose visual content matches the beat; that segment is cut.

Everything degrades gracefully: with no API key it falls back to local keyword
scoring so the app still produces a video offline.

The public entry point is ``build_plan`` which returns one "segment spec" per
beat that reel_builder.py knows how to render.
"""
import os
import re
import json
import base64
import shutil
import tempfile
import subprocess

import requests

import mediabin

VIDEO_EXTS = (".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm")

# A clip at or under this many seconds is considered "short" and can be used
# directly without a vision scan.
SHORT_THRESHOLD = 8.0

# Among the matching filenames for a beat, how many of the top-ranked ones we
# consider when applying the "prefer shorter clip" rule.
RELEVANT_K = 3

OPENAI_CHAT_URL = "https://api.openai.com/v1/chat/completions"
TEXT_MODEL = "gpt-4o-mini"     # cheap, good enough for filename matching
VISION_MODEL = "gpt-4o"        # multimodal for frame scanning


# --------------------------------------------------------------------------- #
# Low-level media helpers
# --------------------------------------------------------------------------- #
def get_video_files(folder):
    out = []
    for name in sorted(os.listdir(folder)):
        if name.lower().endswith(VIDEO_EXTS):
            out.append(os.path.join(folder, name))
    return out


def probe_duration(path):
    """Return clip duration in seconds (float). 0.0 if it cannot be read."""
    try:
        res = subprocess.run(
            [mediabin.ffprobe_bin(), "-v", "error", "-show_entries",
             "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", path],
            capture_output=True, text=True, timeout=30,
        )
        return float(res.stdout.strip())
    except Exception:
        return 0.0


# --------------------------------------------------------------------------- #
# Step 1 -- filename matching
# --------------------------------------------------------------------------- #
STOPWORDS = {
    "the", "a", "an", "is", "are", "to", "for", "of", "in", "on", "and", "you",
    "your", "we", "our", "with", "at", "it", "this", "that", "new", "here",
}


def _keyword_rank(beat, names):
    """
    Offline fallback: rank filenames by word-overlap with the beat text.
    Returns ONLY filenames that actually share a meaningful word with the beat
    (positive overlap) so that the shortest-clip preference downstream is applied
    among genuine matches, not arbitrary clips.
    """
    text = ("%s %s" % (beat.get("header", ""), beat.get("subtext", ""))).lower()
    beat_words = set(re.findall(r"[a-z0-9]+", text)) - STOPWORDS

    scored = []
    for n in names:
        file_words = set(re.findall(r"[a-z0-9]+", n.lower())) - STOPWORDS
        score = len(beat_words & file_words)
        if score > 0:
            scored.append((score, n))
    scored.sort(key=lambda t: -t[0])
    return [n for _, n in scored]


def rank_filenames_llm(beats, names, api_key):
    """
    Ask the LLM to rank, for every beat, the source filenames by relevance.
    Returns a list (len == len(beats)) of ordered filename lists.
    Falls back to keyword ranking on any error.
    """
    beat_lines = "\n".join(
        "Beat %d -> HEADER: %s | SUBTEXT: %s"
        % (i + 1, b.get("header", ""), b.get("subtext", ""))
        for i, b in enumerate(beats)
    )
    file_lines = "\n".join("- %s" % n for n in names)

    system = (
        "You are a video editor's assistant for car-dealership social Reels. "
        "Source clips are named after their visual content. For each script "
        "beat, rank the filenames from most to least visually relevant."
    )
    user = (
        "SCRIPT BEATS:\n%s\n\nAVAILABLE FILENAMES:\n%s\n\n"
        "Return ONLY JSON of the form:\n"
        '{"beats": [{"beat": 1, "ranked": ["best.mp4", "second.mp4"]}, ...]}\n'
        "Include every beat (1..%d). Use only filenames from the list above."
        % (beat_lines, file_lines, len(beats))
    )

    try:
        resp = requests.post(
            OPENAI_CHAT_URL,
            headers={"Authorization": "Bearer %s" % api_key},
            json={
                "model": TEXT_MODEL,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                "response_format": {"type": "json_object"},
                "temperature": 0.2,
            },
            timeout=60,
        )
        resp.raise_for_status()
        content = resp.json()["choices"][0]["message"]["content"]
        data = json.loads(content)

        ranking = [None] * len(beats)
        valid = set(names)
        for entry in data.get("beats", []):
            idx = int(entry.get("beat", 0)) - 1
            if 0 <= idx < len(beats):
                ranked = [n for n in entry.get("ranked", []) if n in valid]
                ranking[idx] = ranked
        # fill any gaps with keyword ranking
        for i, b in enumerate(beats):
            if not ranking[i]:
                ranking[i] = _keyword_rank(b, names)
        return ranking
    except Exception as exc:
        print("[ai_selector] LLM ranking failed (%s) -> keyword fallback" % exc)
        return [_keyword_rank(b, names) for b in beats]


# --------------------------------------------------------------------------- #
# Step 3 -- vision scanning of long clips
# --------------------------------------------------------------------------- #
def _extract_frames(video, max_frames):
    """Sample 1 frame/sec (scaled down) into a temp dir. Returns (dir, [paths])."""
    tmp = tempfile.mkdtemp(prefix="frames_")
    subprocess.run(
        [mediabin.ffmpeg_bin(), "-y", "-i", video,
         "-vf", "fps=1,scale=512:-1",
         "-frames:v", str(max_frames),
         os.path.join(tmp, "f_%03d.jpg")],
        capture_output=True, timeout=120,
    )
    frames = sorted(
        os.path.join(tmp, f) for f in os.listdir(tmp) if f.endswith(".jpg")
    )
    return tmp, frames


def vision_scan(video, beat, api_key, beat_duration):
    """
    Sample frames at 1 fps and ask the Vision model which second best matches the
    beat. Returns a start time (seconds) clamped so the cut stays inside the clip.
    """
    duration = probe_duration(video)
    max_frames = int(min(30, max(1, duration)))
    tmp, frames = _extract_frames(video, max_frames)

    try:
        if not frames:
            return 0.0

        content = [{
            "type": "text",
            "text": (
                "These frames are sampled at 1 frame per second (frame 0 = second 0, "
                "frame 1 = second 1, ...). Which frame best matches this Reel beat?\n"
                "HEADER: %s\nSUBTEXT: %s\n"
                'Respond ONLY as JSON: {"second": <integer index>}'
                % (beat.get("header", ""), beat.get("subtext", ""))
            ),
        }]
        for fp in frames:
            with open(fp, "rb") as fh:
                b64 = base64.b64encode(fh.read()).decode("ascii")
            content.append({
                "type": "image_url",
                "image_url": {"url": "data:image/jpeg;base64,%s" % b64,
                              "detail": "low"},
            })

        resp = requests.post(
            OPENAI_CHAT_URL,
            headers={"Authorization": "Bearer %s" % api_key},
            json={
                "model": VISION_MODEL,
                "messages": [{"role": "user", "content": content}],
                "response_format": {"type": "json_object"},
                "temperature": 0.0,
            },
            timeout=120,
        )
        resp.raise_for_status()
        data = json.loads(resp.json()["choices"][0]["message"]["content"])
        second = float(data.get("second", 0))
    except Exception as exc:
        print("[ai_selector] vision scan failed (%s) -> start at 0" % exc)
        second = 0.0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # keep the whole beat_duration inside the clip
    return max(0.0, min(second, max(0.0, duration - beat_duration)))


# --------------------------------------------------------------------------- #
# Orchestration -- produce one segment spec per beat
# --------------------------------------------------------------------------- #
def build_plan(beats, source_folder, api_key, beat_duration, progress=None):
    """
    Return a list of segment specs (one per beat). Each spec:
        {
          "video": <abs path>,
          "start": <float seconds>,
          "duration": <float seconds>,   # always == beat_duration
          "loop": <bool>,                # loop a too-short clip to fill
          "method": <str>,               # how it was chosen (for the UI log)
        }
    """
    def note(msg):
        if progress:
            progress(msg)

    all_videos = get_video_files(source_folder)
    if not all_videos:
        raise ValueError("No video files found in the Source Videos folder.")

    # Skip clips ffprobe can't read (corrupt / zero-duration) and warn.
    durations = {v: probe_duration(v) for v in all_videos}
    videos = [v for v in all_videos if durations[v] > 0]
    skipped = [os.path.basename(v) for v in all_videos if durations[v] <= 0]
    for name in skipped:
        note("Skipped unreadable clip: %s" % name)
    if not videos:
        raise ValueError(
            "None of the source videos are readable. Check that they are valid "
            "video files."
        )

    names = [os.path.basename(v) for v in videos]
    by_name = {os.path.basename(v): v for v in videos}

    note("Asking the AI to match clips to your script...")
    ranking = (rank_filenames_llm(beats, names, api_key)
               if api_key else [_keyword_rank(b, names) for b in beats])

    specs = []
    used = set()

    for i, beat in enumerate(beats):
        # Candidates = the clips that genuinely MATCH this beat, best first.
        # (Keyword mode already returns positive-overlap only; for the LLM we
        # trust its top-ranked few.) Only if nothing matches do we widen to all.
        ranked_names = ranking[i] or []
        relevant = [by_name[n] for n in ranked_names[:RELEVANT_K] if n in by_name]
        if not relevant:
            relevant = list(videos)   # safety net: no match at all -> consider all

        # Step 2: among the matching clips, prefer the shortest (and unused).
        short = sorted(
            [v for v in relevant if 0 < durations[v] <= SHORT_THRESHOLD],
            key=lambda v: (v in used, durations[v]),
        )

        if short:
            pick = short[0]
            dur = durations[pick]
            loop = dur < beat_duration
            start = 0.0 if loop else max(0.0, (dur - beat_duration) / 2.0)
            method = "filename match (short clip %.1fs)" % dur
        else:
            # Step 3: only long clips match -> vision-scan the best one.
            # Prefer an unused clip so beats don't all reuse the same footage.
            pick = next((v for v in relevant if v not in used), relevant[0])
            dur = durations[pick]
            loop = dur < beat_duration
            if api_key and dur >= beat_duration:
                note("Vision-scanning '%s' for beat %d..."
                     % (os.path.basename(pick), i + 1))
                start = vision_scan(pick, beat, api_key, beat_duration)
                method = "vision scan @ %.0fs (long clip %.1fs)" % (start, dur)
            else:
                start = max(0.0, (dur - beat_duration) / 2.0) if dur else 0.0
                method = "filename match (long clip %.1fs)" % dur

        used.add(pick)
        specs.append({
            "video": pick,
            "start": start,
            "duration": beat_duration,
            "loop": loop,
            "method": method,
        })
        note("Beat %d -> %s [%s]"
             % (i + 1, os.path.basename(pick), specs[-1]["method"]))

    return specs
