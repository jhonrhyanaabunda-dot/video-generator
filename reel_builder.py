"""
reel_builder.py
===============

All FFmpeg work: normalise each clip to a vertical 9:16 segment with text
overlays, build the 7th-beat closing frame, concatenate everything and mix in
faded background music -- producing an exactly 30-second Reel.

No stretching ever happens: clips are scaled to *cover* 1080x1920 and then
centre-cropped (force_original_aspect_ratio=increase + crop).
"""
import os
import glob
import random
import tempfile
import subprocess

import mediabin

try:
    from PIL import ImageFont
except Exception:           # Pillow optional -> fall back to width estimate
    ImageFont = None

W, H = 1080, 1920          # vertical 9:16 canvas
FPS = 30
TOTAL_DURATION = 30.0      # final Reel length (seconds)
CLOSING_DURATION = 4.0     # the 7th beat (CTA)
NUM_BEATS = 6

# Text auto-fit: keep overlays inside a safe margin and shrink/wrap to fit.
SAFE_MARGIN = 60           # px inset on left & right
GLYPH_RATIO = 0.56         # avg glyph advance / fontsize for a bold sans font
LINE_SPACING = 8           # px between wrapped lines (matches drawtext)

AUDIO_EXTS = ("*.mp3", "*.wav", "*.m4a", "*.aac", "*.ogg", "*.flac")

# Common macOS / cross-platform font locations, tried in order.
FONT_CANDIDATES = [
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
    "/Library/Fonts/Arial.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
]


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def ensure_tools():
    """Resolve ffmpeg/ffprobe (PATH or bundled static-ffmpeg) or raise clearly."""
    mediabin.ffmpeg_bin()
    mediabin.ffprobe_bin()


def find_font(override=None):
    """Use the user-chosen font if it exists, else the first available default."""
    if override and os.path.exists(override):
        return override
    for path in FONT_CANDIDATES:
        if os.path.exists(path):
            return path
    raise RuntimeError(
        "No usable .ttf font was found. Edit FONT_CANDIDATES in reel_builder.py "
        "to point at a font file on your system."
    )


def _run(cmd):
    """Run an ffmpeg command, raising with stderr tail on failure."""
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    except subprocess.TimeoutExpired:
        raise RuntimeError("FFmpeg timed out (over 10 minutes on one step).")
    if res.returncode != 0:
        tail = "\n".join(res.stderr.strip().splitlines()[-12:])
        raise RuntimeError("FFmpeg failed:\n%s" % tail)


def _ff_escape(value):
    """Escape a value (e.g. a path) for use inside an ffmpeg filtergraph."""
    return value.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")


def _drawtext(textfile, font, fontsize, y_expr, box_alpha, box_color="black"):
    return (
        "drawtext=fontfile='%s':textfile='%s':fontsize=%d:fontcolor=white:"
        "borderw=2:bordercolor=black@0.6:box=1:boxcolor=%s@%.2f:boxborderw=20:"
        "line_spacing=8:x=(w-text_w)/2:y=%s:"
        "shadowcolor=black@0.7:shadowx=3:shadowy=3"
        % (_ff_escape(font), _ff_escape(textfile), fontsize, box_color,
           box_alpha, y_expr)
    )


_COVER = ("scale=%d:%d:force_original_aspect_ratio=increase,"
          "crop=%d:%d,setsar=1,fps=%d" % (W, H, W, H, FPS))


_FONT_CACHE = {}


def _line_width(text, font_path, size):
    """Exact pixel width of a line via Pillow; estimate if Pillow unavailable."""
    if ImageFont is not None:
        key = (font_path, size)
        try:
            if key not in _FONT_CACHE:
                _FONT_CACHE[key] = ImageFont.truetype(font_path, size)
            return _FONT_CACHE[key].getlength(text)
        except Exception:
            pass
    return GLYPH_RATIO * size * len(text)


def _wrap_by_width(words, font_path, size, usable):
    """Greedily pack words into lines no wider than `usable` px."""
    lines, cur = [], ""
    for w in words:
        cand = w if not cur else "%s %s" % (cur, w)
        if _line_width(cand, font_path, size) <= usable or not cur:
            cur = cand
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def _wrap_fit(text, font_path, base_size, min_size, max_lines):
    """
    Word-wrap and shrink the font (using exact glyph metrics) until the text
    fits the usable width within max_lines.
    Returns (wrapped_text_with_newlines, fontsize, n_lines).
    """
    usable = W - 2 * SAFE_MARGIN
    words = text.split()
    size = base_size
    while size >= min_size:
        lines = _wrap_by_width(words, font_path, size, usable)
        if len(lines) <= max_lines:
            return "\n".join(lines), size, len(lines)
        size -= 4
    lines = _wrap_by_width(words, font_path, min_size, usable)[:max_lines]
    return "\n".join(lines), min_size, len(lines)


# --------------------------------------------------------------------------- #
# Beat segments (1..6)
# --------------------------------------------------------------------------- #
def _logo_overlay_filter(vf):
    """Apply the cover+text chain (input 0), then pin the logo (input 1) top-right."""
    return ("[0:v]%s[base];[1:v]scale=200:-1[lg];"
            "[base][lg]overlay=W-w-36:36:eof_action=repeat[v]" % vf)


def build_segment(spec, beat, font, out_path, workdir,
                  brand_color="black", logo=None):
    """Render one beat: 9:16 crop + auto-fitted overlays (+ optional logo)."""
    header = (beat.get("header") or "").strip()
    subtext = (beat.get("subtext") or "").strip()

    h_file = os.path.join(workdir, "h_%s.txt" % os.path.basename(out_path))
    s_file = os.path.join(workdir, "s_%s.txt" % os.path.basename(out_path))

    vf = _COVER
    header_y = int(H * 0.12)
    sub_y = header_y + 120          # default if there's no header

    if header:
        h_text, h_size, h_lines = _wrap_fit(header, font, 76, 48, max_lines=2)
        with open(h_file, "w") as fh:
            fh.write(h_text)
        vf += "," + _drawtext(h_file, font, h_size, str(header_y), 0.45, brand_color)
        sub_y = header_y + h_lines * (h_size + LINE_SPACING) + 40

    if subtext:
        s_text, s_size, _ = _wrap_fit(subtext, font, 46, 30, max_lines=2)
        with open(s_file, "w") as fh:
            fh.write(s_text)
        vf += "," + _drawtext(s_file, font, s_size, str(sub_y), 0.40, brand_color)

    cmd = [mediabin.ffmpeg_bin(), "-y"]
    if spec["loop"]:
        cmd += ["-stream_loop", "-1"]
    cmd += ["-ss", "%.3f" % spec["start"], "-i", spec["video"]]

    use_logo = logo and os.path.exists(logo)
    if use_logo:
        cmd += ["-i", logo, "-filter_complex", _logo_overlay_filter(vf),
                "-map", "[v]"]
    else:
        cmd += ["-vf", vf]

    # -t MUST come after all inputs so it caps the OUTPUT (not the logo input);
    # otherwise a looped clip (-stream_loop -1) would render forever.
    cmd += ["-t", "%.3f" % spec["duration"],
            "-an", "-c:v", "libx264", "-preset", "medium", "-pix_fmt", "yuv420p",
            "-r", str(FPS), out_path]
    _run(cmd)


# --------------------------------------------------------------------------- #
# The 7th beat -- closing frame
# --------------------------------------------------------------------------- #
def build_closing(closing_path, font, out_path, workdir,
                  brand_color="black", logo=None):
    """Render the CTA segment from a user file, or a generated placeholder."""
    duration = CLOSING_DURATION
    ff = mediabin.ffmpeg_bin()

    if closing_path and os.path.exists(closing_path):
        ext = os.path.splitext(closing_path)[1].lower()
        if ext in (".png", ".jpg", ".jpeg", ".webp", ".bmp"):
            cmd = [ff, "-y", "-loop", "1", "-i", closing_path,
                   "-t", "%.3f" % duration, "-vf", _COVER, "-an",
                   "-c:v", "libx264", "-preset", "medium", "-pix_fmt", "yuv420p",
                   "-r", str(FPS), out_path]
        else:  # treat as a video
            cmd = [ff, "-y", "-i", closing_path,
                   "-t", "%.3f" % duration, "-vf", _COVER, "-an",
                   "-c:v", "libx264", "-preset", "medium", "-pix_fmt", "yuv420p",
                   "-r", str(FPS), out_path]
        _run(cmd)
        return

    # --- Auto-generated placeholder slide ---
    placeholders = ["[Dealership Logo Here]", "[Dealership Name]",
                    "[Contact Info  •  Phone  •  Website]"]
    files = []
    for i, txt in enumerate(placeholders):
        p = os.path.join(workdir, "cta_%d.txt" % i)
        with open(p, "w") as fh:
            fh.write(txt)
        files.append(p)

    plate = brand_color if brand_color != "black" else "white"
    vf = (
        "fps=%d," % FPS +
        # a translucent "logo" plate (brand-tinted border if a colour was set)
        "drawbox=x=(w-560)/2:y=h*0.28:w=560:h=320:color=white@0.10:t=fill,"
        "drawbox=x=(w-560)/2:y=h*0.28:w=560:h=320:color=%s@0.6:t=6," % plate +
        _drawtext(files[0], font, 44, "h*0.28+135", 0.0) + "," +
        _drawtext(files[1], font, 72, "h*0.60", 0.0) + "," +
        _drawtext(files[2], font, 40, "h*0.60+120", 0.0)
    )
    cmd = [ff, "-y", "-f", "lavfi",
           "-i", "color=c=0x0f172a:s=%dx%d:d=%.3f" % (W, H, duration)]
    if logo and os.path.exists(logo):
        cmd += ["-i", logo, "-filter_complex", _logo_overlay_filter(vf),
                "-map", "[v]"]
    else:
        cmd += ["-vf", vf]
    cmd += ["-an", "-c:v", "libx264", "-preset", "medium", "-pix_fmt", "yuv420p",
            "-r", str(FPS), out_path]
    _run(cmd)


# --------------------------------------------------------------------------- #
# Concatenate + music
# --------------------------------------------------------------------------- #
def concat_segments(segment_paths, out_path, workdir):
    listfile = os.path.join(workdir, "concat.txt")
    with open(listfile, "w") as fh:
        for p in segment_paths:
            fh.write("file '%s'\n" % p.replace("'", "'\\''"))
    cmd = [mediabin.ffmpeg_bin(), "-y", "-f", "concat", "-safe", "0",
           "-i", listfile, "-c", "copy", out_path]
    _run(cmd)


def concat_with_xfade(segment_paths, lengths, out_path, trans):
    """
    Stitch segments with `trans`-second crossfades. Each segment (except the
    last) is rendered `trans` seconds longer so the overlaps consume that extra
    time and the final length still lands on TOTAL_DURATION.
    """
    cmd = [mediabin.ffmpeg_bin(), "-y"]
    for p in segment_paths:
        cmd += ["-i", p]

    n = len(segment_paths)
    filters = []
    prev = "[0:v]"
    acc = lengths[0]
    for k in range(1, n):
        offset = acc - trans
        label = "[vout]" if k == n - 1 else "[vx%d]" % k
        filters.append(
            "%s[%d:v]xfade=transition=fade:duration=%.3f:offset=%.3f%s"
            % (prev, k, trans, offset, label)
        )
        prev = label
        acc += lengths[k] - trans

    cmd += ["-filter_complex", ";".join(filters), "-map", "[vout]",
            "-c:v", "libx264", "-preset", "medium", "-pix_fmt", "yuv420p",
            "-r", str(FPS), out_path]
    _run(cmd)


def pick_music(music_folder):
    if not music_folder or not os.path.isdir(music_folder):
        return None
    tracks = []
    for pat in AUDIO_EXTS:
        tracks.extend(glob.glob(os.path.join(music_folder, pat)))
    return random.choice(tracks) if tracks else None


def add_music(video_path, music_path, out_path):
    """Trim/loop music to 30s with 1s in/out fades and mux onto the video."""
    if not music_path:
        # No music available -> just enforce the 30s length.
        cmd = [mediabin.ffmpeg_bin(), "-y", "-i", video_path,
               "-t", "%.3f" % TOTAL_DURATION, "-c", "copy", out_path]
        _run(cmd)
        return

    afilter = (
        "[1:a]atrim=0:%.3f,asetpts=PTS-STARTPTS,"
        "afade=t=in:st=0:d=1,afade=t=out:st=%.3f:d=1,volume=0.9[a]"
        % (TOTAL_DURATION, TOTAL_DURATION - 1)
    )
    cmd = [mediabin.ffmpeg_bin(), "-y",
           "-i", video_path,
           "-stream_loop", "-1", "-i", music_path,
           "-filter_complex", afilter,
           "-map", "0:v", "-map", "[a]",
           "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
           "-t", "%.3f" % TOTAL_DURATION, out_path]
    _run(cmd)


# --------------------------------------------------------------------------- #
# Top-level render
# --------------------------------------------------------------------------- #
def beat_durations():
    """6 equal content beats that fill the time left after the closing frame."""
    each = round((TOTAL_DURATION - CLOSING_DURATION) / NUM_BEATS, 3)
    durs = [each] * NUM_BEATS
    # absorb rounding error into the last beat so the sum is exact
    durs[-1] = round(TOTAL_DURATION - CLOSING_DURATION - each * (NUM_BEATS - 1), 3)
    return durs


TRANSITION_DURATION = 0.4   # crossfade length when transitions are enabled


def render_reel(specs, beats, closing_path, music_folder, out_path, progress,
                opts=None):
    """
    specs   : list of 6 segment specs from ai_selector.build_plan
    beats   : list of 6 {header, subtext}
    progress: callable(percent:int, message:str)
    opts    : optional dict {font_path, brand_color, logo_path, transitions}
    """
    opts = opts or {}
    ensure_tools()
    font = find_font(opts.get("font_path"))
    brand_color = opts.get("brand_color") or "black"
    logo = opts.get("logo_path") or None
    transitions = bool(opts.get("transitions"))
    trans = TRANSITION_DURATION if transitions else 0.0

    workdir = tempfile.mkdtemp(prefix="reel_")
    seg_paths = []
    lengths = []

    try:
        # Beats 1..6 (rendered `trans` longer so crossfades can eat the overlap)
        for i, (spec, beat) in enumerate(zip(specs, beats)):
            progress(35 + int(37 * i / NUM_BEATS),
                     "Rendering beat %d/6..." % (i + 1))
            seg = os.path.join(workdir, "seg_%02d.mp4" % i)
            seg_spec = dict(spec)
            seg_spec["duration"] = spec["duration"] + trans
            build_segment(seg_spec, beat, font, seg, workdir, brand_color, logo)
            seg_paths.append(seg)
            lengths.append(seg_spec["duration"])

        # Beat 7 -- closing frame (last segment, no extra overlap needed)
        progress(74, "Building closing frame...")
        closing = os.path.join(workdir, "seg_99_closing.mp4")
        build_closing(closing_path, font, closing, workdir, brand_color, logo)
        seg_paths.append(closing)
        lengths.append(CLOSING_DURATION)

        # Stitch (crossfade or hard-cut)
        stitched = os.path.join(workdir, "stitched.mp4")
        if transitions:
            progress(82, "Stitching segments with crossfades...")
            concat_with_xfade(seg_paths, lengths, stitched, trans)
        else:
            progress(82, "Stitching segments together...")
            concat_segments(seg_paths, stitched, workdir)

        # Music
        progress(90, "Adding background music...")
        music = pick_music(music_folder)
        add_music(stitched, music, out_path)

        progress(100, "Done! Saved to %s" % out_path)
        return {"output": out_path,
                "music": os.path.basename(music) if music else None}
    finally:
        # best-effort cleanup of intermediates
        for p in glob.glob(os.path.join(workdir, "*")):
            try:
                os.remove(p)
            except OSError:
                pass
        try:
            os.rmdir(workdir)
        except OSError:
            pass
