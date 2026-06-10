"""
mediabin.py -- locate the ffmpeg / ffprobe binaries.

Resolution order:
  1. Whatever is already on PATH (`shutil.which`).
  2. The binaries bundled by the `static-ffmpeg` package (downloaded on first
     use), so the app works on a fresh machine with no system FFmpeg install.

All other modules call ffmpeg_bin() / ffprobe_bin() instead of hard-coding the
string "ffmpeg", which previously only worked because of a manual symlink.
"""
import shutil

_BINS = {}


def _resolve():
    if _BINS:
        return
    ff = shutil.which("ffmpeg")
    fp = shutil.which("ffprobe")
    if not (ff and fp):
        try:
            import static_ffmpeg.run as _r
            s_ff, s_fp = _r.get_or_fetch_platform_executables_else_raise()
            ff = ff or s_ff
            fp = fp or s_fp
        except Exception as exc:   # static-ffmpeg missing or download failed
            print("[mediabin] static-ffmpeg unavailable: %s" % exc)
    _BINS["ffmpeg"] = ff
    _BINS["ffprobe"] = fp


def ffmpeg_bin():
    _resolve()
    if not _BINS.get("ffmpeg"):
        raise RuntimeError(
            "FFmpeg not found. Install it (e.g. `brew install ffmpeg`) or run "
            "`pip install static-ffmpeg` so the app can fetch it automatically."
        )
    return _BINS["ffmpeg"]


def ffprobe_bin():
    _resolve()
    if not _BINS.get("ffprobe"):
        raise RuntimeError(
            "ffprobe not found. Install FFmpeg or `pip install static-ffmpeg`."
        )
    return _BINS["ffprobe"]
