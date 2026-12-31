#!/usr/bin/env python3
"""
Media Tool
  * Download : YouTube (video / playlist / audio) and any other site supported by yt-dlp
               with optional equal-part splitting for large videos
  * Convert  : convert local video files, compress them, or split them losslessly (ffmpeg)
               supports CPU (Software) and GPU (Intel QSV) for H.264 / H.265
  * Interface: UI Mode (progress shown in this window) or CMD Mode (real console window)
  * Update   : one-click update of yt-dlp

yt-dlp and ffmpeg/ffprobe are searched first in the same folder as this script,
then in the current folder, then in the system PATH.
"""
import json
import os
import queue
import re
import shlex
import shutil
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

APP_DIR = os.path.dirname(os.path.abspath(sys.argv[0]))
IS_WIN = os.name == "nt"
EXE = ".exe" if IS_WIN else ""
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
NEW_CONSOLE = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
DOWNLOAD_THREADS = "2"    # default parallel fragments per download (yt-dlp -N)
THREAD_CHOICES = [2, 4, 8, 10, 16]
VIDEO_TYPES = [
    ("Video / audio files",
     "*.mp4 *.mkv *.avi *.mov *.webm *.flv *.wmv *.m4v *.ts *.mpg *.mpeg *.3gp *.mp3 *.m4a *.wav *.flac"),
    ("All files", "*.*"),
]


# ----------------------------------------------------------------- helpers
def find_tool(name):
    for folder in (APP_DIR, os.getcwd()):
        path = os.path.join(folder, name + EXE)
        if os.path.isfile(path):
            return path
    return shutil.which(name)


def ytdlp_cmd():
    path = find_tool("yt-dlp")
    if path:
        return [path]
    try:
        import yt_dlp  # noqa: F401
        return [sys.executable, "-m", "yt_dlp"]
    except ImportError:
        return None


def detect_qsv_encoders():
    """Return which Intel QSV video encoders FFmpeg reports as available."""
    support = {"h264": False, "h265": False}
    ffmpeg = find_tool("ffmpeg")
    if not ffmpeg:
        return support
    try:
        res = subprocess.run(
            [ffmpeg, "-hide_banner", "-encoders"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            creationflags=NO_WINDOW, timeout=5,
        )
        out = res.stdout or ""
        support["h264"] = bool(re.search(r"\bh264_qsv\b", out))
        support["h265"] = bool(re.search(r"\bhevc_qsv\b", out))
    except Exception:
        pass
    return support


def probe(path):
    """Return duration (seconds), video codec and pixel format of a file."""
    info = {"duration": 0.0, "vcodec": None, "pix_fmt": None}
    ffprobe = find_tool("ffprobe")
    if not ffprobe:
        return info
    try:
        out = subprocess.run(
            [ffprobe, "-v", "error", "-print_format", "json",
             "-show_format", "-show_streams", path],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            creationflags=NO_WINDOW,
        ).stdout
        data = json.loads(out)
        info["duration"] = float(data.get("format", {}).get("duration") or 0)
        for stream in data.get("streams", []):
            if stream.get("codec_type") == "video":
                info["vcodec"] = stream.get("codec_name")
                info["pix_fmt"] = stream.get("pix_fmt")
                break
    except Exception:
        pass
    return info


def unique_path(base, ext, taken=()):
    path = f"{base}.{ext}"
    n = 1
    while os.path.exists(path) or path in taken:
        path = f"{base}_{n}.{ext}"
        n += 1
    return path


def unique_segment_pattern(src, folder, name, ext, taken):
    """Build an ffmpeg segment output pattern ending in _Part%02d.<ext>.
    Avoids colliding with existing split files or earlier queued jobs."""
    folder = folder or os.path.dirname(src)
    clean = re.sub(r'[\\/:*?"<>|]', "_", name).strip(" .")
    base = clean if clean else os.path.splitext(os.path.basename(src))[0]
    try:
        existing = os.listdir(folder)
    except OSError:
        existing = []
    candidate, n = base, 1
    while True:
        part_re = re.compile(re.escape(candidate) + r"_Part\d+\." + re.escape(ext) + r"$", re.I)
        key = (candidate.lower(), os.path.normcase(os.path.abspath(folder)), ext.lower())
        if key not in taken and not any(part_re.match(f) for f in existing):
            taken.add(key)
            break
        n += 1
        candidate = f"{base}_{n}"
    # Escape '%' in folder/stem so ffmpeg's segment printf parser treats them literally
    safe_prefix = os.path.join(folder, candidate).replace("%", "%%")
    out_pattern = f"{safe_prefix}_Part%02d.{ext}"
    return out_pattern, {"dir": folder, "re": part_re}


KNOWN_EXT = {".mp4", ".mkv", ".webm", ".mp3", ".m4a", ".opus", ".ogg", ".wav", ".aac", ".flac",
             ".jpg", ".jpeg", ".png", ".gif", ".webp", ".flv", ".mov", ".ts", ".avi", ".m4v",
             ".part", ".ytdl", ".json", ".txt", ".vtt", ".srt"}
_FORMAT_EXT = (("mp4", ".mp4"), ("matroska", ".mkv"), ("webm", ".webm"), ("mpegts", ".ts"),
               ("flv", ".flv"), ("avi", ".avi"), ("mp3", ".mp3"), ("ogg", ".ogg"), ("wav", ".wav"))


def detect_extension(path):
    """Look inside a file with ffprobe and return the right extension, or None."""
    ffprobe = find_tool("ffprobe")
    if not ffprobe:
        return None
    try:
        out = subprocess.run(
            [ffprobe, "-v", "error", "-print_format", "json",
             "-show_entries", "format=format_name:stream=codec_type", path],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            creationflags=NO_WINDOW).stdout
        data = json.loads(out)
    except Exception:
        return None
    kinds = {s.get("codec_type") for s in data.get("streams", [])}
    fmt = (data.get("format") or {}).get("format_name", "")
    if not kinds & {"video", "audio"}:
        return None
    for key, ext in _FORMAT_EXT:
        if key in fmt:
            return ext
    if "video" in kinds:
        return ".mp4"
    return ".m4a"


def fix_missing_extensions(folder, before):
    """Files created by a download that have no usable extension get the right one.
    Returns a list of (old_name, new_name)."""
    renamed = []
    try:
        current = set(os.listdir(folder))
    except OSError:
        return renamed
    for name in sorted(current - before):
        path = os.path.join(folder, name)
        if not os.path.isfile(path):
            continue
        if os.path.splitext(name)[1].lower() in KNOWN_EXT:
            continue
        ext = detect_extension(path)
        if not ext:
            continue
        stem = name[: -len(".unknown_video")] if name.endswith(".unknown_video") else name
        target = unique_path(os.path.join(folder, stem), ext.lstrip("."))
        try:
            os.rename(path, target)
            renamed.append((name, os.path.basename(target)))
        except OSError:
            pass
    return renamed


def fmt_bytes(b):
    """Human-readable file size string."""
    try:
        b = float(b)
    except (TypeError, ValueError):
        return "? MB"
    for unit in ("B", "KB", "MB", "GB"):
        if b < 1024:
            return f"{b:.1f} {unit}"
        b /= 1024
    return f"{b:.1f} TB"


def fmt_eta(secs):
    """Human-readable ETA (Estimated Time of Arrival = time remaining)."""
    try:
        secs = int(float(secs))
    except (TypeError, ValueError):
        return "?:??"
    if secs < 0:
        return "?:??"
    m, s = divmod(secs, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def format_hms(secs):
    """Seconds -> HH:MM:SS (adds fractional digits only when non-integer)."""
    secs = max(0.0, float(secs))
    whole = int(secs)
    millis = int(round((secs - whole) * 1000))
    if millis >= 1000:
        whole += 1
        millis = 0
    h, rem = divmod(whole, 3600)
    m, s = divmod(rem, 60)
    if millis == 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    frac = f".{millis:03d}".rstrip("0")
    return f"{h:02d}:{m:02d}:{s:02d}{frac}"


def parse_time(text):
    """'1:30:05', '12:30' or '95.5' -> seconds. Blank -> None. Invalid -> ValueError."""
    text = text.strip()
    if not text:
        return None
    if not re.fullmatch(r"\d+(:\d{1,2}){0,2}(\.\d+)?", text):
        raise ValueError(text)
    secs = 0.0
    for part in text.split(":"):
        secs = secs * 60 + float(part)
    return secs


def calc_equal_sections(duration, parts):
    """Return N yt-dlp --download-sections specs covering 0..duration (ending in -inf)."""
    if parts < 2:
        raise ValueError("Number of parts must be at least 2.")
    if duration <= 0:
        raise ValueError("Video duration is unknown or zero.")
    if int(round(duration)) < parts:
        raise ValueError(f"Video duration ({format_hms(duration)}) is too short for {parts} parts.")
    boundaries = [int(round(duration * i / parts)) for i in range(parts)]
    for i in range(1, len(boundaries)):
        if boundaries[i] <= boundaries[i - 1]:
            boundaries[i] = boundaries[i - 1] + 1
    if boundaries[-1] >= duration:
        raise ValueError(f"Video duration ({format_hms(duration)}) is too short for {parts} parts.")
    specs = []
    for i in range(parts):
        start_s = format_hms(boundaries[i])
        end_s = format_hms(boundaries[i + 1]) if i + 1 < parts else "inf"
        specs.append(f"*{start_s}-{end_s}")
    return specs


def cmd_quote(arg):
    """Quote one argument for cmd.exe (always, so & | < > ^ stay literal).
    Doubles trailing backslashes so drive roots like E:\\ don't escape the closing quote."""
    s = str(arg).replace('"', '\\"')
    s = re.sub(r"(\\+)$", r"\1\1", s)
    return f'"{s}"'


def run_in_console(cmds):
    """Open a real console window and run the given commands one after another.
    The window stays open afterwards so the output can be read. Returns True on success."""
    try:
        if IS_WIN:
            line = " & ".join(" ".join(cmd_quote(a) for a in c) for c in cmds)
            subprocess.Popen(f'cmd.exe /k "{line}"', creationflags=NEW_CONSOLE)
            return True
        script = " ; ".join(shlex.join(c) for c in cmds) + " ; echo ; read -r -p 'Press Enter to close...'"
        for term, prefix in (("x-terminal-emulator", ["-e"]), ("gnome-terminal", ["--"]),
                             ("konsole", ["-e"]), ("xterm", ["-e"])):
            if shutil.which(term):
                subprocess.Popen([term] + prefix + ["bash", "-c", script])
                return True
    except Exception:
        pass
    return False


# ----------------------------------------------------------------- presets
ENGINE_CPU = "CPU (Software)"
ENGINE_QSV = "GPU (Intel QSV)"
ENGINE_OPTIONS = [ENGINE_CPU, ENGINE_QSV]


def make_video_codec(codec, preset="medium", engine=ENGINE_CPU, quality=None, tag_hvc1=True):
    """Build video encoder args for CPU (libx264/libx265) or GPU (h264_qsv/hevc_qsv)."""
    preset = preset.lower()
    is_gpu = engine == ENGINE_QSV
    if is_gpu:
        # Intel QSV does not support ultrafast/superfast presets
        if preset in ("ultrafast", "superfast"):
            preset = "veryfast"
        if codec == "h264":
            q = 20 if quality is None else quality
            return ["-c:v", "h264_qsv", "-preset", preset,
                    "-global_quality", str(q), "-pix_fmt", "nv12"]
        q = 23 if quality is None else quality
        args = ["-c:v", "hevc_qsv", "-preset", preset,
                "-global_quality", str(q), "-pix_fmt", "nv12"]
        if tag_hvc1:
            args += ["-tag:v", "hvc1"]
        return args

    if codec == "h264":
        q = 20 if quality is None else quality
        return ["-c:v", "libx264", "-preset", preset, "-crf", str(q),
                "-pix_fmt", "yuv420p", "-profile:v", "high"]
    q = 23 if quality is None else quality
    args = ["-c:v", "libx265", "-preset", preset, "-crf", str(q),
            "-pix_fmt", "yuv420p"]
    if tag_hvc1:
        args += ["-tag:v", "hvc1"]
    return args


def make_x264(preset="medium"):
    return make_video_codec("h264", preset, ENGINE_CPU)


def make_x265(preset="medium"):
    return make_video_codec("h265", preset, ENGINE_CPU)


AAC_HQ = ["-c:a", "aac", "-b:a", "192k"]
AAC_LQ = ["-c:a", "aac", "-b:a", "128k"]
MAP_AV = ["-map", "0:v:0", "-map", "0:a?"]

# name -> (extension, qsv_codec_or_None, uses_speed, note, callable(preset, engine) -> args)
CONVERT = {
    "MP4  (H.264)": (
        "mp4", "h264", True, "",
        lambda p, e: MAP_AV + make_video_codec("h264", p, e) + AAC_HQ + ["-movflags", "+faststart"]),
    "MP4  (H.265 / HEVC)": (
        "mp4", "h265", True, "",
        lambda p, e: MAP_AV + make_video_codec("h265", p, e) + AAC_HQ + ["-movflags", "+faststart"]),
    "MKV  (H.264, keeps subtitles)": (
        "mkv", "h264", True, "",
        lambda p, e: MAP_AV + ["-map", "0:s?"] + make_video_codec("h264", p, e) + AAC_HQ + ["-c:s", "copy"]),
    "MKV  (H.265, keeps subtitles)": (
        "mkv", "h265", True, "",
        lambda p, e: MAP_AV + ["-map", "0:s?"] + make_video_codec("h265", p, e, tag_hvc1=False) + AAC_HQ + ["-c:s", "copy"]),
    "MP4  (Fast copy, no re-encoding)": (
        "mp4", None, False, "(No re-encoding)",
        lambda p, e: MAP_AV + ["-c", "copy", "-movflags", "+faststart"]),
    "MKV  (Fast copy, no re-encoding)": (
        "mkv", None, False, "(No re-encoding)",
        lambda p, e: MAP_AV + ["-map", "0:s?", "-c", "copy"]),
    "WEBM (VP9)": (
        "webm", None, False, "(CPU only)",
        lambda p, e: MAP_AV + ["-c:v", "libvpx-vp9", "-crf", "32", "-b:v", "0",
                               "-c:a", "libopus", "-b:a", "128k"]),
    "AVI  (MPEG-4)": (
        "avi", None, False, "(CPU only)",
        lambda p, e: MAP_AV + ["-c:v", "mpeg4", "-q:v", "4",
                               "-c:a", "libmp3lame", "-q:a", "4"]),
    "MP3  (audio only)": (
        "mp3", None, False, "(Audio only)",
        lambda p, e: ["-vn", "-c:a", "libmp3lame", "-q:a", "2"]),
    "M4A  (audio only, AAC)": (
        "m4a", None, False, "(Audio only)",
        lambda p, e: ["-vn", "-c:a", "aac", "-b:a", "192k"]),
    "WAV  (audio only)": (
        "wav", None, False, "(Audio only)",
        lambda p, e: ["-vn", "-c:a", "pcm_s16le"]),
    "FLAC (audio only)": (
        "flac", None, False, "(Audio only)",
        lambda p, e: ["-vn", "-c:a", "flac"]),
}
FIRST_PRESET = "MP4  (H.264)"

COMPRESS_LEVELS = ["Light  (best quality)", "Medium (balanced)", "Strong (smallest size)"]
COMPRESS_CODECS = ["H.264 (plays everywhere)", "H.265 (smaller, device must support it)"]
COMPRESS_RES = ["Keep original", "1080p", "720p", "480p"]
SPEED_OPTIONS = ["Ultrafast (fastest, bigger file)", "Fast", "Normal (balanced)", "Slow (smallest, best quality)"]
SPEED_PRESETS = ["ultrafast", "fast", "medium", "slow"]
QSV_SPEED_OPTIONS = ["Veryfast (fastest, bigger file)", "Fast", "Normal (balanced)", "Slow (smallest, best quality)"]
QSV_SPEED_PRESETS = ["veryfast", "fast", "medium", "slow"]
CRF_H264 = [22, 26, 30]
CRF_H265 = [25, 29, 33]

QUALITIES = ["Best available", "2160p", "1440p", "1080p", "720p", "480p", "360p"]

# "Other sites" media types -> yt-dlp arguments
OTHER_MEDIA = [
    ("Video (best quality)",
     ["-f", "bv*+ba/b", "--merge-output-format", "mp4", "--remux-video", "mp4"]),
    ("Audio only (MP3)",
     ["-f", "bestaudio/best", "-x", "--audio-format", "mp3", "--audio-quality", "0"]),
    ("Image / thumbnail",
     ["--skip-download", "--write-thumbnail", "--convert-thumbnails", "jpg"]),
    ("GIF (falls back to video if no GIF exists)",
     ["-f", "b[ext=gif]/bv*+ba/b", "--merge-output-format", "mp4"]),
    ("Everything (video + thumbnail)",
     ["--write-thumbnail", "--merge-output-format", "mp4", "--remux-video", "mp4"]),
]


MEDIA_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".flv", ".ts", ".m4v", ".avi", ".gif",
              ".mp3", ".m4a", ".opus", ".ogg", ".wav", ".aac", ".flac"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}


def free_name(folder, name, exts, part_mode=False):
    """`name`, or 'name (2)', ... when finished files already use it in `folder`.
    A name with unfinished (.part/.ytdl) files is kept, so a stopped download can resume."""
    try:
        files = os.listdir(folder)
    except OSError:
        files = []
    base, n = name, 1
    while True:
        suffix_pat = r"(?:_\d+)?(?:_Part\d+)?" if part_mode else r"(_\d+)?"
        stem_re = re.compile(re.escape(base) + suffix_pat, re.I)
        unfinished = any(
            (f.lower().startswith(base.lower() + ".") or f.lower().startswith(base.lower() + "_"))
            for f in files if f.lower().endswith((".part", ".ytdl"))
        )
        finished = any(
            stem_re.fullmatch(stem) and ext.lower() in exts
            for stem, ext in map(os.path.splitext, files)
        )
        if unfinished or not finished:
            return base
        n += 1
        base = f"{name} ({n})"


def resolve_custom_base(name, folder, exts, part_mode=False):
    """Sanitize a custom filename, avoid overwriting finished files, and escape % for yt-dlp."""
    clean = re.sub(r'[\\/:*?"<>|]', "_", name).strip(" .")
    if not clean:
        return None
    return free_name(folder, clean, exts, part_mode=part_mode).replace("%", "%%")


def custom_template(name, folder, urls, exts, part_suffix="",
                    resolved_base=None, url_index=None):
    """yt-dlp output template for a user-chosen name (numbered when there are several videos)."""
    base = resolved_base
    if base is None:
        base = resolve_custom_base(name, folder, exts, part_mode=bool(part_suffix))
    if not base:
        return None
    if url_index is not None:
        number = f"_{url_index}"
    elif len(urls) > 1:
        number = "_%(autonumber)d"
    else:
        number = "%(playlist_index&_{}|)s"
    return f"{base}{number}{part_suffix}.%(ext)s"


def build_youtube_cmd(ytd, ffmpeg, folder, urls, mode, quality, prefer_h264, live,
                      custom_name="", threads=DOWNLOAD_THREADS,
                      section="", part_index=None,
                      resolved_base=None, url_index=None):
    """yt-dlp command for the YouTube tab. live=True adds --newline for UI parsing."""
    part_suffix = f"_Part{part_index:02d}" if part_index is not None else ""
    out_tmpl = (custom_template(custom_name, folder, urls, MEDIA_EXTS,
                                part_suffix=part_suffix,
                                resolved_base=resolved_base, url_index=url_index)
                or f"%(playlist_title&{{}}/|)s%(title)s{part_suffix}.%(ext)s")
    cmd = list(ytd) + (["--newline"] if live else []) + [
        "--ignore-errors", "--no-warnings", "-N", str(threads), "-P", folder,
        "-o", out_tmpl]
    if ffmpeg:
        cmd += ["--ffmpeg-location", os.path.dirname(ffmpeg) or "."]
    if section:
        cmd += ["--download-sections", section]
    if mode == "audio":
        cmd += ["-f", "bestaudio/best", "-x", "--audio-format", "mp3", "--audio-quality", "0"]
    else:
        m = re.match(r"(\d+)p", quality)
        hf = f"[height<={m.group(1)}]" if m else ""
        if prefer_h264:
            fmt = f"bv*{hf}[vcodec^=avc1]+ba[ext=m4a]/bv*{hf}+ba/b{hf}"
        else:
            fmt = f"bv*{hf}+ba/b{hf}"
        cmd += ["-f", fmt, "--merge-output-format", "mp4"]
    return cmd + list(urls)


def build_other_cmd(ytd, ffmpeg, folder, urls, media_index, live, custom_name="",
                    threads=DOWNLOAD_THREADS,
                    section="", part_index=None,
                    resolved_base=None, url_index=None):
    """yt-dlp command for the Other-sites tab: best quality chosen by yt-dlp itself."""
    image_only = "--skip-download" in OTHER_MEDIA[media_index][1]
    part_suffix = f"_Part{part_index:02d}" if part_index is not None else ""
    out_tmpl = (custom_template(custom_name, folder, urls, IMAGE_EXTS if image_only else MEDIA_EXTS,
                                part_suffix=part_suffix,
                                resolved_base=resolved_base, url_index=url_index)
                or f"%(title).150s [%(id)s]{part_suffix}.%(ext)s")
    cmd = list(ytd) + (["--newline"] if live else []) + [
        "--ignore-errors", "--no-warnings", "-N", str(threads), "-P", folder,
        "-o", out_tmpl]
    if ffmpeg:
        cmd += ["--ffmpeg-location", os.path.dirname(ffmpeg) or "."]
    if section:
        cmd += ["--download-sections", section]
    cmd += OTHER_MEDIA[media_index][1]
    return cmd + list(urls)


def resolve_ffmpeg_args(args, allow_copy, info):
    """Return (args, repack_only). Repack instead of re-encode if already H.264 8-bit."""
    if allow_copy and info["vcodec"] == "h264" and info["pix_fmt"] == "yuv420p":
        return MAP_AV + ["-c:v", "copy"] + AAC_HQ + ["-movflags", "+faststart"], True
    return args, False


def trim_input_args(trim):
    """ffmpeg input options for a (start, end) trim; placed before -i.
    This is the original working system: both -ss and -t go here, before -i."""
    start, end = trim
    args = []
    if start:
        args += ["-ss", f"{start:.3f}"]
    if end is not None:
        args += ["-t", f"{end - (start or 0):.3f}"]
    return args


def trim_output_args(trim):
    """With a start time, stream copy keeps the source's original timestamps
    (e.g. a clip cut from the 1-hour mark still carries ~3600s timestamps), so
    players can read the file's duration as 3 hours instead of the real
    ~2-hour length even though every frame plays fine. Shifting timestamps
    back to zero fixes that, without touching how the trim itself is cut."""
    start, _end = trim
    return ["-avoid_negative_ts", "make_zero"] if start else []


def output_path(src, folder, suffix, ext, taken, name=""):
    """Output file in `folder` (next to the source if blank). `taken` = names of earlier jobs.
    `name`, if given, replaces "<original stem><suffix>" outright (multiple files sharing
    one name still get "_1", "_2", ... from unique_path so nothing is overwritten)."""
    folder = folder or os.path.dirname(src)
    name = re.sub(r'[\\/:*?"<>|]', "_", name).strip(" .")
    stem = name if name else os.path.splitext(os.path.basename(src))[0] + suffix
    path = unique_path(os.path.join(folder, stem), ext, taken)
    taken.add(path)
    return path


# --------------------------------------------------------------------- app
class App:
    def __init__(self, root):
        self.root = root
        root.title("Media Tool — Made by Utkarsh")
        root.update_idletasks()
        sw = root.winfo_screenwidth()
        sh = root.winfo_screenheight()
        w = min(820, max(680, int(sw * 0.6)))
        h = min(int(sh * 0.9), sh - 80)
        x = (sw - w) // 2
        y = max(0, (sh - h) // 2 - 30)
        root.geometry(f"{w}x{h}+{x}+{y}")
        root.minsize(680, min(480, h))
        if sh <= 800:                      # small monitor: open maximized
            try:
                root.state("zoomed")
            except tk.TclError:
                pass
        root.protocol("WM_DELETE_WINDOW", self.on_close)

        self.q = queue.Queue()
        self.busy = False
        self.stop_flag = False
        self.proc = None
        self.mode = tk.StringVar(value="ui")      # "ui" or "cmd"
        self.qsv_support = detect_qsv_encoders()

        self.build_ui()
        self.root.after(100, self.pump)

    # ------------------------------------------------------ close handler
    def on_close(self):
        if self.busy:
            answer = messagebox.askyesno(
                "Job in progress",
                "A job is currently running.\n\n"
                "Closing now may leave an incomplete output file.\n\n"
                "Close anyway?",
                icon="warning",
            )
            if not answer:
                return
            self.stop_flag = True
            if self.proc and self.proc.poll() is None:
                try:
                    self.proc.terminate()
                except Exception:
                    pass
        self.root.destroy()

    # ------------------------------------------------------------------ UI
    def build_ui(self):
        # interface mode selector
        top = ttk.Frame(self.root, padding=(10, 8, 10, 0))
        top.pack(fill="x")
        ttk.Label(top, text="Interface:", font=("", 9, "bold")).pack(side="left")
        ttk.Radiobutton(top, text="UI Mode", variable=self.mode, value="ui").pack(side="left", padx=(8, 0))
        ttk.Radiobutton(top, text="CMD Mode", variable=self.mode, value="cmd").pack(side="left", padx=8)
        ttk.Label(top, text="Built by Utkarsh  ·  © 2026",
                  font=("", 10, "bold"), foreground="#1a6fcc").pack(side="right")

        self._scroll_areas = []

        # status panel: sits directly under the tabs (packed after them, below).
        self.top_bar = top
        outer = ttk.Frame(self.root, padding=(8, 0, 8, 8))
        bottom = self.panel = tk.Frame(outer, relief="groove", bd=2, padx=8, pady=6)
        bottom.pack(fill="both", expand=True)

        # one message line for everything: starting, progress, done, errors
        self.info_var = tk.StringVar(value="Ready")
        ttk.Label(bottom, textvariable=self.info_var, wraplength=650, justify="left",
                  foreground="#cc2200", font=("", 10, "bold")).pack(anchor="w", pady=(2, 0))

        row = ttk.Frame(bottom)
        row.pack(fill="x", pady=(4, 2))

        # Stop button — pure red bg + pure white bold text
        self.stop_btn = tk.Button(
            row, text="Stop", command=self.stop, state="disabled",
            bg="#cc0000", fg="white", activebackground="#990000", activeforeground="white",
            font=("", 10, "bold"), relief="raised", overrelief="sunken", bd=2, padx=14, pady=4,
            disabledforeground="white",
        )
        self.stop_btn.pack(side="left")

        tk.Button(
            row, text="Clear Log", command=self._clear_log,
            bg="#2471a3", fg="white", activebackground="#1a5276", activeforeground="white",
            font=("", 9, "bold"), relief="raised", overrelief="sunken", bd=2, padx=12, pady=3,
        ).pack(side="left", padx=8)

        ttk.Button(row, text="Update Tools", command=self.update_tools).pack(side="right")

        self.build_log_box(bottom)

        main = self.main = ttk.Notebook(self.root)
        main.pack(side="top", fill="x", padx=8, pady=(6, 2))
        outer.pack(side="top", fill="both", expand=True)

        self.tab_dl = ttk.Frame(main, padding=6)
        self.tab_conv = ttk.Frame(main, padding=6)
        main.add(self.tab_dl, text="  Download  ")
        main.add(self.tab_conv, text="  Convert  ")

        self.build_download_tab()

        self.out_folder = tk.StringVar(value="")   # blank = next to the original file
        self.out_folder_display = tk.StringVar(value="Same folder")
        self._out_reset_btns = []
        self.out_folder.trace_add("write", self._sync_out_folder_display)
        inner = ttk.Notebook(self.tab_conv)
        inner.pack(fill="both", expand=True)
        self.tab_convert = self.build_page(inner, "  Video Convert  ", "Convert", self.start_convert)
        self.tab_compress = self.build_page(inner, "  Video Compress  ", "Compress", self.start_compress)
        self.tab_split = self.build_page(inner, "  Split (Lossless)  ", "Split", self.start_split)
        self.build_convert_tab()
        self.build_compress_tab()
        self.build_split_tab()

        self.root.bind_all("<MouseWheel>", self.on_mousewheel)

        self._fit_pending = False
        self.root.bind("<Configure>", self.on_resize)
        self.info_var.trace_add("write", lambda *_: self.schedule_fit())
        self.schedule_fit()

    def on_resize(self, event):
        if event.widget is self.root:
            self.schedule_fit()

    def schedule_fit(self):
        if not self._fit_pending:
            self._fit_pending = True
            self.root.after_idle(self.fit_height)

    def fit_height(self):
        """Make the tabs only as tall as their content, so the Stop button row sits right
        under the action button. In a small window the tabs shrink (and scroll) instead."""
        self._fit_pending = False
        self.root.update_idletasks()
        chrome = self.main.winfo_reqheight() - self._scroll_areas[0][0].winfo_reqheight()
        need = max(body.winfo_reqheight() for _canvas, _bar, body in self._scroll_areas)
        window = self.root.winfo_height()
        room = need if window <= 1 else (window - self.top_bar.winfo_reqheight()
                                         - self.panel.winfo_reqheight() - chrome - 12)
        height = max(60, min(need, room))
        for canvas, _bar, _body in self._scroll_areas:
            canvas.configure(height=height)

    def build_page(self, notebook, title, action, command):
        """A tab with its action button always visible and the rest scrollable."""
        page = ttk.Frame(notebook)
        notebook.add(page, text=title)
        ttk.Button(page, text=action, command=command).pack(side="bottom", pady=6, ipadx=20, ipady=3)
        return self.scrollable(page)

    def scrollable(self, parent):
        """Frame with a vertical scrollbar that appears only when the window is too short."""
        canvas = tk.Canvas(parent, highlightthickness=0, bd=0)
        bar = ttk.Scrollbar(parent, orient="vertical", command=canvas.yview)
        body = ttk.Frame(canvas, padding=10)
        window = canvas.create_window((0, 0), window=body, anchor="nw")
        canvas.configure(yscrollcommand=bar.set)
        canvas.pack(side="left", fill="both", expand=True)

        def refresh(_event=None):
            need, have = body.winfo_reqheight(), canvas.winfo_height()
            height, width = max(need, have), canvas.winfo_width()
            canvas.itemconfigure(window, width=width, height=height)
            canvas.configure(scrollregion=(0, 0, width, height))
            if need > have:
                if not bar.winfo_manager():
                    bar.pack(side="right", fill="y", before=canvas)
            else:
                bar.pack_forget()
                canvas.yview_moveto(0)

        canvas.bind("<Configure>", refresh)
        body.bind("<Configure>", refresh)
        self._scroll_areas.append((canvas, bar, body))
        return body

    def on_mousewheel(self, event):
        """Scroll the tab under the mouse (link boxes and lists scroll themselves)."""
        try:
            widget = self.root.winfo_containing(event.x_root, event.y_root)
        except (KeyError, tk.TclError):
            return
        if widget is None or widget.winfo_class() in ("Text", "Listbox", "TCombobox"):
            return
        while widget is not None:
            for canvas, bar, _body in self._scroll_areas:
                if widget is canvas:
                    if bar.winfo_manager():
                        canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")
                    return
            widget = widget.master

    def build_log_box(self, parent):
        """The log sits inline, right under the Stop row."""
        ttk.Label(parent, text="Log:", font=("", 9, "bold")).pack(anchor="w", pady=(4, 0))
        frame = ttk.Frame(parent)
        frame.pack(fill="both", expand=True, pady=(2, 0))
        self.log = tk.Text(frame, wrap="word", state="disabled", height=6,
                           font=("Consolas", 9), relief="solid", bd=1)
        sb = ttk.Scrollbar(frame, command=self.log.yview)
        self.log.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.log.pack(side="left", fill="both", expand=True)

    def build_file_list(self, parent):
        frame = ttk.Frame(parent)
        frame.pack(fill="x", pady=4)
        box = tk.Listbox(frame, selectmode="extended", height=4)
        sb = ttk.Scrollbar(frame, command=box.yview)
        box.configure(yscrollcommand=sb.set)
        box.pack(side="left", fill="both", expand=True)
        sb.pack(side="left", fill="y")

        btns = ttk.Frame(parent)
        btns.pack(fill="x", pady=4)

        def add():
            for f in filedialog.askopenfilenames(title="Choose video files", filetypes=VIDEO_TYPES):
                if f not in box.get(0, "end"):
                    box.insert("end", f)

        def remove():
            for i in reversed(box.curselection()):
                box.delete(i)

        ttk.Button(btns, text="Choose files...", command=add).pack(side="left")
        ttk.Button(btns, text="Remove selected", command=remove).pack(side="left", padx=6)
        ttk.Button(btns, text="Clear", command=lambda: box.delete(0, "end")).pack(side="left")
        return box

    def build_equal_parts_row(self, parent):
        """Single compact row: full video (default) or split download into N equal parts."""
        state = {
            "mode": tk.StringVar(value="full"),   # "full" | "equal"
            "parts": tk.StringVar(value="2"),
        }
        r = ttk.Frame(parent)
        r.pack(fill="x", pady=(6, 0))
        ttk.Label(r, text="Download as:").pack(side="left")
        ttk.Radiobutton(r, text="Full video", variable=state["mode"], value="full").pack(side="left", padx=(8, 0))
        ttk.Radiobutton(r, text="Equal parts:", variable=state["mode"], value="equal").pack(side="left", padx=(12, 4))
        parts_entry = ttk.Entry(r, textvariable=state["parts"], width=5, state="disabled")
        parts_entry.pack(side="left")
        ttk.Label(r, text="(for large videos)", foreground="gray").pack(side="left", padx=(6, 0))

        def toggle(*_args):
            parts_entry.configure(state="normal" if state["mode"].get() == "equal" else "disabled")

        state["mode"].trace_add("write", toggle)
        return state

    def build_download_tab(self):
        self.dl_folder = tk.StringVar(value=os.path.join(APP_DIR, "downloads"))
        self.yt_custom_name = tk.StringVar()
        self.other_custom_name = tk.StringVar()
        self.threads = tk.StringVar(value=DOWNLOAD_THREADS)
        self.threads_label = tk.StringVar(value=f"Multi-threading: {DOWNLOAD_THREADS}  ▾")

        nb = ttk.Notebook(self.tab_dl)
        nb.pack(fill="both", expand=True)
        yt = self.build_page(nb, "  YouTube  ", "Download", self.start_youtube)
        other = self.build_page(nb, "  Other sites  ", "Download", self.start_other)

        # ---- YouTube
        self.url_text = self.build_link_box(yt, "Paste YouTube links (video or playlist):")

        opts = ttk.LabelFrame(yt, text="Options", padding=8)
        opts.pack(fill="x", pady=6)
        self.dl_mode = tk.StringVar(value="video")
        ttk.Radiobutton(opts, text="Video", variable=self.dl_mode, value="video").pack(side="left")
        ttk.Radiobutton(opts, text="Audio only (MP3)",
                        variable=self.dl_mode, value="audio").pack(side="left", padx=12)
        ttk.Label(opts, text="Quality:").pack(side="left", padx=(18, 0))
        self.dl_quality = ttk.Combobox(opts, values=QUALITIES, state="readonly", width=16)
        self.dl_quality.current(3)
        self.dl_quality.pack(side="left", padx=6)

        self.build_name_row(yt, self.yt_custom_name)
        self.build_folder_row(yt)
        self.yt_sec = self.build_equal_parts_row(yt)

        # ---- Other sites
        self.other_text = self.build_link_box(
            other, "Paste links from any other site (Instagram, Facebook, X, Reddit, ...):")

        media = ttk.Frame(other)
        media.pack(fill="x", pady=6)
        ttk.Label(media, text="Media type:").pack(side="left")
        self.other_media = ttk.Combobox(media, values=[m[0] for m in OTHER_MEDIA],
                                        state="readonly", width=40)
        self.other_media.current(0)
        self.other_media.pack(side="left", padx=6)
        ttk.Label(media, text="(best quality)", foreground="gray").pack(side="left")

        self.build_name_row(other, self.other_custom_name)
        self.build_folder_row(other)
        self.other_sec = self.build_equal_parts_row(other)

    def build_link_box(self, parent, title):
        head = ttk.Frame(parent)
        head.pack(fill="x")
        ttk.Label(head, text=title).pack(side="left")
        box = tk.Text(parent, height=4, wrap="none")
        ttk.Button(head, text="Clear",
                   command=lambda: box.delete("1.0", "end")).pack(side="right")
        box.pack(fill="x", pady=4)
        self._add_paste_menu(box)
        return box

    def build_name_row(self, parent, variable):
        r = ttk.Frame(parent)
        r.pack(fill="x", pady=(0, 6))
        ttk.Label(r, text="File name (optional, blank = video title):").pack(side="left")
        ttk.Entry(r, textvariable=variable).pack(side="left", fill="x", expand=True, padx=(6, 0))

    def build_folder_row(self, parent):
        r = ttk.Frame(parent)
        r.pack(fill="x")
        ttk.Label(r, text="Save to:").pack(side="left")
        self.build_thread_button(r)
        ttk.Button(r, text="Browse...", command=self.pick_folder).pack(side="right")
        ttk.Entry(r, textvariable=self.dl_folder).pack(side="left", fill="x", expand=True, padx=6)

    def build_thread_button(self, parent):
        """Dropdown button: click -> pick 2/4/8/10/16 -> menu closes by itself."""
        mb = ttk.Menubutton(parent, textvariable=self.threads_label)
        menu = tk.Menu(mb, tearoff=0)
        for n in THREAD_CHOICES:
            menu.add_command(label=str(n), command=lambda n=n: self.set_threads(n))
        mb["menu"] = menu
        mb.pack(side="right", padx=(8, 0))

    def set_threads(self, n):
        self.threads.set(str(n))
        self.threads_label.set(f"Multi-threading: {n}  ▾")

    def build_output_name_row(self, parent, variable):
        r = ttk.Frame(parent)
        r.pack(fill="x", pady=(2, 6))
        ttk.Label(r, text="Output file name (optional, blank = original name):").pack(side="left")
        ttk.Entry(r, textvariable=variable).pack(side="left", fill="x", expand=True, padx=(6, 0))

    def _sync_out_folder_display(self, *_args):
        raw = self.out_folder.get().strip().strip('"')
        if raw:
            shown = raw if len(raw) <= 48 else f"{raw[:16]}...{raw[-29:]}"
            self.out_folder_display.set(shown)
            for btn in self._out_reset_btns:
                if not btn.winfo_manager():
                    btn.pack(side="left", padx=(6, 0))
        else:
            self.out_folder_display.set("Same folder")
            for btn in self._out_reset_btns:
                btn.pack_forget()

    def build_output_row(self, parent):
        r = ttk.Frame(parent)
        r.pack(fill="x", pady=(6, 0))
        ttk.Label(r, text="Save to:").pack(side="left")
        ttk.Label(r, textvariable=self.out_folder_display,
                  foreground="#1a6fcc").pack(side="left", padx=(4, 8))
        ttk.Button(r, text="Browse", width=9, command=self.pick_output_folder).pack(side="left")
        reset_btn = ttk.Button(r, text="Reset", width=7,
                               command=lambda: self.out_folder.set(""))
        self._out_reset_btns.append(reset_btn)
        if self.out_folder.get().strip().strip('"'):
            reset_btn.pack(side="left", padx=(6, 0))

    def _sync_speed_box(self, box, use_qsv, enabled=True):
        """Swap speed preset labels for CPU vs Intel QSV while keeping selection index."""
        idx = max(0, box.current())
        opts = QSV_SPEED_OPTIONS if use_qsv else SPEED_OPTIONS
        box.configure(values=opts)
        box.current(min(idx, len(opts) - 1))
        box.configure(state="readonly" if enabled else "disabled")

    def sync_convert_controls(self, *_args):
        """Enable/disable Encoder and Encoding speed based on the selected format."""
        _ext, qsv_codec, uses_speed, fmt_note, _fn = CONVERT[self.conv_fmt.get()]
        if qsv_codec is None:
            self.conv_engine.set(ENGINE_CPU)
            self.conv_engine.configure(state="disabled")
            self.conv_engine_note.set(fmt_note)
            self._sync_speed_box(self.conv_speed, False, enabled=uses_speed)
            return

        if self.qsv_support.get(qsv_codec):
            self.conv_engine.configure(state="readonly")
            is_gpu = self.conv_engine.get() == ENGINE_QSV
            enc_name = ("h264_qsv" if qsv_codec == "h264" else "hevc_qsv") if is_gpu else (
                "libx264" if qsv_codec == "h264" else "libx265")
            self.conv_engine_note.set(f"({enc_name})")
        else:
            self.conv_engine.set(ENGINE_CPU)
            self.conv_engine.configure(state="disabled")
            is_gpu = False
            self.conv_engine_note.set("(QSV not found in ffmpeg)")
        self._sync_speed_box(self.conv_speed, is_gpu, enabled=uses_speed)

    def sync_compress_controls(self, *_args):
        """Enable/disable Encoder and update Speed presets for the chosen compress codec."""
        codec_key = "h265" if self.comp_codec.current() == 1 else "h264"
        if self.qsv_support.get(codec_key):
            self.comp_engine.configure(state="readonly")
            is_gpu = self.comp_engine.get() == ENGINE_QSV
            enc_name = ("h264_qsv" if codec_key == "h264" else "hevc_qsv") if is_gpu else (
                "libx264" if codec_key == "h264" else "libx265")
            self.comp_engine_note.set(f"({enc_name})")
        else:
            self.comp_engine.set(ENGINE_CPU)
            self.comp_engine.configure(state="disabled")
            is_gpu = False
            self.comp_engine_note.set("(QSV not found in ffmpeg)")
        self._sync_speed_box(self.comp_speed, is_gpu, enabled=True)

    def build_convert_tab(self):
        t = self.tab_convert
        ttk.Label(t, text="Choose the video file(s) to convert:").pack(anchor="w")
        self.conv_files = self.build_file_list(t)

        row = ttk.Frame(t)
        row.pack(fill="x", pady=(6, 2))
        ttk.Label(row, text="Convert to:").pack(side="left")
        self.conv_fmt = ttk.Combobox(row, values=list(CONVERT), state="readonly", width=32)
        self.conv_fmt.current(0)
        self.conv_fmt.pack(side="left", padx=6)

        row_eng = ttk.Frame(t)
        row_eng.pack(fill="x", pady=(0, 2))
        ttk.Label(row_eng, text="Encoder:").pack(side="left")
        self.conv_engine = ttk.Combobox(row_eng, values=ENGINE_OPTIONS, state="readonly", width=22)
        self.conv_engine.current(0)
        self.conv_engine.pack(side="left", padx=6)
        self.conv_engine_note = tk.StringVar(value="")
        ttk.Label(row_eng, textvariable=self.conv_engine_note, foreground="gray").pack(side="left", padx=(2, 0))

        row2 = ttk.Frame(t)
        row2.pack(fill="x", pady=(0, 4))
        ttk.Label(row2, text="Encoding speed:").pack(side="left")
        self.conv_speed = ttk.Combobox(row2, values=SPEED_OPTIONS, state="readonly", width=34)
        self.conv_speed.current(2)   # Normal
        self.conv_speed.pack(side="left", padx=6)

        self.conv_fmt.bind("<<ComboboxSelected>>", self.sync_convert_controls)
        self.conv_engine.bind("<<ComboboxSelected>>", self.sync_convert_controls)
        self.sync_convert_controls()

        row3 = ttk.Frame(t)
        row3.pack(fill="x", pady=(0, 2))
        self.conv_start = tk.StringVar()
        self.conv_end = tk.StringVar()
        ttk.Label(row3, text="Start time (optional):").pack(side="left")
        ttk.Entry(row3, textvariable=self.conv_start, width=10).pack(side="left", padx=(6, 14))
        ttk.Label(row3, text="End time (optional):").pack(side="left")
        ttk.Entry(row3, textvariable=self.conv_end, width=10).pack(side="left", padx=6)
        ttk.Label(row3, text="HH:MM:SS, blank = full video", foreground="gray").pack(side="left")

        self.conv_name = tk.StringVar()
        self.build_output_name_row(t, self.conv_name)
        self.build_output_row(t)

    def build_compress_tab(self):
        t = self.tab_compress
        ttk.Label(t, text="Choose the video file(s) to compress:").pack(anchor="w")
        self.comp_files = self.build_file_list(t)

        grid = ttk.Frame(t)
        grid.pack(fill="x", pady=6)

        ttk.Label(grid, text="Compression:").grid(row=0, column=0, sticky="w", pady=2)
        self.comp_level = ttk.Combobox(grid, values=COMPRESS_LEVELS, state="readonly", width=36)
        self.comp_level.current(1)
        self.comp_level.grid(row=0, column=1, padx=6, sticky="w")

        ttk.Label(grid, text="Codec:").grid(row=1, column=0, sticky="w", pady=2)
        self.comp_codec = ttk.Combobox(grid, values=COMPRESS_CODECS, state="readonly", width=36)
        self.comp_codec.current(0)
        self.comp_codec.grid(row=1, column=1, padx=6, sticky="w")

        ttk.Label(grid, text="Resolution:").grid(row=2, column=0, sticky="w", pady=2)
        self.comp_res = ttk.Combobox(grid, values=COMPRESS_RES, state="readonly", width=36)
        self.comp_res.current(0)
        self.comp_res.grid(row=2, column=1, padx=6, sticky="w")

        ttk.Label(grid, text="Encoder:").grid(row=3, column=0, sticky="w", pady=2)
        self.comp_engine = ttk.Combobox(grid, values=ENGINE_OPTIONS, state="readonly", width=36)
        self.comp_engine.current(0)
        self.comp_engine.grid(row=3, column=1, padx=6, sticky="w")
        self.comp_engine_note = tk.StringVar(value="")
        ttk.Label(grid, textvariable=self.comp_engine_note, foreground="gray").grid(row=3, column=2, sticky="w")

        ttk.Label(grid, text="Encoding speed:").grid(row=4, column=0, sticky="w", pady=2)
        self.comp_speed = ttk.Combobox(grid, values=SPEED_OPTIONS, state="readonly", width=36)
        self.comp_speed.current(2)   # Normal
        self.comp_speed.grid(row=4, column=1, padx=6, sticky="w")

        self.comp_codec.bind("<<ComboboxSelected>>", self.sync_compress_controls)
        self.comp_engine.bind("<<ComboboxSelected>>", self.sync_compress_controls)
        self.sync_compress_controls()

        self.comp_name = tk.StringVar()
        self.build_output_name_row(t, self.comp_name)
        self.build_output_row(t)

    def build_split_tab(self):
        t = self.tab_split
        ttk.Label(t, text="Choose the video file(s) to split losslessly (no re-encoding):").pack(anchor="w")
        self.split_files = self.build_file_list(t)

        box = ttk.LabelFrame(t, text="Split Options", padding=8)
        box.pack(fill="x", pady=6)

        self.split_mode = tk.StringVar(value="equal")     # "equal" | "duration"
        self.split_parts = tk.StringVar(value="2")
        self.split_duration = tk.StringVar(value="00:45:00")

        r = ttk.Frame(box)
        r.pack(fill="x")
        ttk.Radiobutton(r, text="Equal parts", variable=self.split_mode, value="equal").pack(side="left")
        ttk.Label(r, text="Count:").pack(side="left", padx=(8, 4))
        parts_entry = ttk.Entry(r, textvariable=self.split_parts, width=6)
        parts_entry.pack(side="left")

        ttk.Radiobutton(r, text="By duration", variable=self.split_mode, value="duration").pack(side="left", padx=(24, 0))
        dur_entry = ttk.Entry(r, textvariable=self.split_duration, width=12, state="disabled")
        dur_entry.pack(side="left", padx=(6, 0))
        ttk.Label(r, text="(HH:MM:SS, MM:SS, or sec)", foreground="gray").pack(side="left", padx=(6, 0))

        ttk.Label(
            box,
            text="Fast copy without re-encoding; each part resets timestamps to 00:00:00 for TV seeking.",
            foreground="gray",
        ).pack(anchor="w", pady=(6, 0))

        def toggle_split(*_args):
            eq = self.split_mode.get() == "equal"
            parts_entry.configure(state="normal" if eq else "disabled")
            dur_entry.configure(state="disabled" if eq else "normal")

        self.split_mode.trace_add("write", toggle_split)

        self.split_name = tk.StringVar()
        self.build_output_name_row(t, self.split_name)
        self.build_output_row(t)

    # ------------------------------------------------------- small actions
    def pick_dir(self, var, title):
        folder = filedialog.askdirectory(title=title)
        if folder:
            var.set(folder)

    def pick_folder(self):
        self.pick_dir(self.dl_folder, "Choose download folder")

    def pick_output_folder(self):
        self.pick_dir(self.out_folder, "Choose output folder")

    def output_folder(self):
        """Chosen folder (created if needed), "" for 'next to the original', None if unusable."""
        folder = self.out_folder.get().strip().strip('"')
        if folder:
            folder = os.path.abspath(folder)
            try:
                os.makedirs(folder, exist_ok=True)
            except OSError as e:
                messagebox.showerror("Folder not usable", f"Could not use this folder:\n\n{e}")
                return None
        return folder

    def read_section_config(self, sec_state):
        """Validate equal-parts controls and return (mode, value) or None on error."""
        if sec_state["mode"].get() == "full":
            return ("full", None)
        raw = sec_state["parts"].get().strip()
        try:
            n = int(raw)
        except ValueError:
            messagebox.showwarning("Invalid parts", "Please enter a whole number of parts (e.g. 2 or 3).")
            return None
        if n < 2 or n > 100:
            messagebox.showwarning("Invalid parts", "Number of parts must be between 2 and 100.")
            return None
        return ("equal", n)

    def say(self, text):
        self.q.put(("log", text))

    def _set_stop_state(self, enabled):
        if enabled:
            self.stop_btn.configure(state="normal", bg="#cc0000", fg="white")
        else:
            self.stop_btn.configure(state="disabled", bg="#cc0000")

    def stop(self):
        self.stop_flag = True
        self.info_var.set("⏳ Stopping...")
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()

    def _clear_log(self):
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.configure(state="disabled")

    @staticmethod
    def _add_paste_menu(widget):
        """Right-click context menu with Copy / Paste / Cut / Select All."""
        menu = tk.Menu(widget, tearoff=0)
        menu.add_command(label="Cut",        command=lambda: widget.event_generate("<<Cut>>"))
        menu.add_command(label="Copy",       command=lambda: widget.event_generate("<<Copy>>"))
        menu.add_command(label="Paste",      command=lambda: widget.event_generate("<<Paste>>"))
        menu.add_separator()
        menu.add_command(label="Select All", command=lambda: widget.event_generate("<<SelectAll>>"))

        def show(event):
            try:
                menu.tk_popup(event.x_root, event.y_root)
            finally:
                menu.grab_release()

        widget.bind("<Button-3>", show)

    def open_console(self, cmds, what):
        """CMD Mode: run commands in a real console window."""
        if run_in_console(cmds):
            self.info_var.set(f"{what} started in a CMD window.")
        else:
            messagebox.showerror("Console not available",
                                 "Could not open a console window. Switch to UI Mode instead.")

    def update_tools(self):
        if self.busy:
            messagebox.showinfo("Job already running",
                                "A job is already running. Please wait for it to finish or press Stop.")
            return
        ytd = ytdlp_cmd()
        cmds = []
        lines = []
        if ytd:
            if len(ytd) == 1:
                cmds.append(ytd + ["-U"])
                lines.append("yt-dlp   ->  yt-dlp -U")
            else:
                cmds.append([sys.executable, "-m", "pip", "install", "-U", "yt-dlp"])
                lines.append("yt-dlp   ->  pip install -U yt-dlp")
        if not cmds:
            messagebox.showinfo("Nothing to update", "yt-dlp was not found in PATH or next to this script.")
            return
        if not messagebox.askyesno(
                "Update tools",
                "A CMD window will open and run:\n\n  " + "\n  ".join(lines) + "\n\nContinue?"):
            return
        self.open_console(cmds, "Update")

    # ----------------------------------------------------- queue -> widgets
    def pump(self):
        try:
            while True:
                kind, val = self.q.get_nowait()
                if kind == "log":
                    self.log.configure(state="normal")
                    self.log.insert("end", val + "\n")
                    self.log.see("end")
                    self.log.configure(state="disabled")
                elif kind in ("status", "info"):
                    self.info_var.set(val)
                elif kind == "done":
                    self.busy = False
                    self._set_stop_state(False)
        except queue.Empty:
            pass
        finally:
            self.root.after(100, self.pump)

    def start_job(self, target, *args):
        if self.busy:
            messagebox.showinfo("Job already running",
                                "The current job is still running (the file may still be finishing).\n\n"
                                "Please wait for the 'Done' message.")
            return
        self.busy = True
        self.stop_flag = False
        self.info_var.set("⏳ Starting, please wait...")
        self._set_stop_state(True)
        threading.Thread(target=self.guard, args=(target, args), daemon=True).start()

    def guard(self, target, args):
        try:
            target(*args)
        except Exception as e:
            self.say(f"ERROR: {e}")
            self.q.put(("status", "⚠ Failed. See the log below for details."))
        finally:
            self.q.put(("done", None))

    def stream(self, cmd, on_line):
        self.proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            encoding="utf-8", errors="replace", creationflags=NO_WINDOW, bufsize=1)
        for line in self.proc.stdout:
            if self.stop_flag:
                self.proc.terminate()
                try:
                    self.proc.stdout.read()   # drain so process can exit
                except Exception:
                    pass
                break
            on_line(line.rstrip())
        self.proc.wait()
        return self.proc.returncode

    # ------------------------------------------------------------ download
    @staticmethod
    def read_urls(widget):
        """Find every link in the box: works for one per line, or several on one line
        separated by spaces, commas, semicolons or run together."""
        text = widget.get("1.0", "end")
        parts = re.split(r"(?=https?://)", text)
        urls = []
        for part in parts:
            m = re.match(r"https?://[^\s,;\"'<>]+", part)
            if m and m.group(0) not in urls:
                urls.append(m.group(0))
        if urls:
            return urls
        return [u for u in re.split(r"[\s,;]+", text) if u]

    def download_folder(self):
        folder = self.dl_folder.get().strip().strip('"') or os.path.join(APP_DIR, "downloads")
        folder = os.path.abspath(folder)
        os.makedirs(folder, exist_ok=True)
        return folder

    def _launch_download(self, is_youtube, urls, ytd, ffmpeg, folder,
                         sec_mode, sec_val, cname, live, threads):
        """Build tasks for Full or Equal-parts downloads and launch them."""
        if is_youtube:
            dl_mode = self.dl_mode.get()
            quality = self.dl_quality.get()
            exts = MEDIA_EXTS

            def make_cmd(u_list, section="", part_index=None, resolved_base=None, url_index=None):
                return build_youtube_cmd(
                    ytd, ffmpeg, folder, u_list, dl_mode, quality, True, live,
                    custom_name=cname, threads=threads,
                    section=section, part_index=part_index,
                    resolved_base=resolved_base, url_index=url_index,
                )
        else:
            media_idx = self.other_media.current()
            image_only = "--skip-download" in OTHER_MEDIA[media_idx][1]
            exts = IMAGE_EXTS if image_only else MEDIA_EXTS

            def make_cmd(u_list, section="", part_index=None, resolved_base=None, url_index=None):
                return build_other_cmd(
                    ytd, ffmpeg, folder, u_list, media_idx, live,
                    custom_name=cname, threads=threads,
                    section=section, part_index=part_index,
                    resolved_base=resolved_base, url_index=url_index,
                )

        if sec_mode == "full":
            cmd = make_cmd(urls)
            if live:
                self.start_job(self.do_download_tasks, [{"label": "", "cmd": cmd, "folder": folder}], folder)
            else:
                self.open_console([cmd], "Download")
            return

        # Equal parts: fetch durations in a background thread so the UI never freezes
        # On Other sites, automatically fall back to full video download if equal parts fail.
        self.start_job(self.do_equal_section_download, ytd, urls, sec_val, make_cmd,
                       cname, folder, exts, live, not is_youtube)

    def start_youtube(self):
        urls = self.read_urls(self.url_text)
        if not urls:
            messagebox.showwarning("No link", "Please paste at least one YouTube link.")
            return
        ytd = ytdlp_cmd()
        if not ytd:
            messagebox.showerror(
                "yt-dlp not found",
                "Put yt-dlp.exe in the same folder as this script, or run:\n\npip install yt-dlp")
            return
        sec_cfg = self.read_section_config(self.yt_sec)
        if sec_cfg is None:
            return
        sec_mode, sec_val = sec_cfg
        ffmpeg = find_tool("ffmpeg")
        if not ffmpeg:
            if sec_mode != "full":
                messagebox.showerror(
                    "ffmpeg required",
                    "ffmpeg is required to download in equal parts.\n"
                    "Put ffmpeg.exe next to this script or add it to PATH.")
                return
            messagebox.showwarning(
                "ffmpeg not found",
                "ffmpeg is needed to merge video + audio and to create MP3.\n"
                "Put ffmpeg.exe next to this script or add it to PATH.")
        folder = self.download_folder()
        live = self.mode.get() == "ui"
        cname = self.yt_custom_name.get().strip()
        self._launch_download(True, urls, ytd, ffmpeg, folder,
                              sec_mode, sec_val, cname, live, self.threads.get())

    def start_other(self):
        urls = self.read_urls(self.other_text)
        if not urls:
            messagebox.showwarning("No link", "Please paste at least one link.")
            return
        ytd = ytdlp_cmd()
        if not ytd:
            messagebox.showerror(
                "yt-dlp not found",
                "Put yt-dlp.exe in the same folder as this script, or run:\n\npip install yt-dlp")
            return
        sec_cfg = self.read_section_config(self.other_sec)
        if sec_cfg is None:
            return
        sec_mode, sec_val = sec_cfg
        media_idx = self.other_media.current()
        image_only = "--skip-download" in OTHER_MEDIA[media_idx][1]
        if sec_mode != "full" and image_only:
            self.say("Equal parts not applicable for 'Image / thumbnail' — downloading normally instead.")
            sec_mode, sec_val = "full", None
        ffmpeg = find_tool("ffmpeg")
        if not ffmpeg:
            if sec_mode != "full":
                self.say("ffmpeg not found — equal parts requires ffmpeg; falling back to full download.")
                sec_mode, sec_val = "full", None
            if not image_only:
                messagebox.showwarning(
                    "ffmpeg not found",
                    "ffmpeg is recommended for merging/remuxing video to MP4 and converting audio to MP3.\n"
                    "Put ffmpeg.exe next to this script or add it to PATH.")
        folder = self.download_folder()
        live = self.mode.get() == "ui"
        cname = self.other_custom_name.get().strip()
        self._launch_download(False, urls, ytd, ffmpeg, folder,
                              sec_mode, sec_val, cname, live, self.threads.get())

    def fetch_video_entries(self, ytd, url):
        """Return list of (entry_url, duration_seconds_or_None) using yt-dlp metadata."""
        cmd = list(ytd) + [
            "--no-warnings", "--skip-download", "--print",
            "%(webpage_url)s\t%(duration)s", url
        ]
        entries = []

        def on_line(line):
            if "\t" in line:
                entry_url, dur_s = line.rsplit("\t", 1)
                try:
                    dur = float(dur_s.strip())
                except ValueError:
                    dur = None
                raw_u = entry_url.strip()
                entries.append((url if (not raw_u or raw_u == "NA") else raw_u, dur))
            elif line.strip():
                self.say(line)

        self.stream(cmd, on_line)
        return entries

    def do_equal_section_download(self, ytd, urls, num_parts, make_cmd,
                                  cname, folder, exts, live, fallback_to_full=False):
        self.q.put(("status", f"⏳ Fetching video duration to calculate {num_parts} equal parts..."))
        resolved_entries = []
        fallback_urls = []
        seen_fallback = set()

        def queue_fallback(target_url, reason):
            self.say(f"Equal parts unavailable for {target_url} ({reason}) — falling back to full video download.")
            if target_url not in seen_fallback:
                seen_fallback.add(target_url)
                fallback_urls.append(target_url)

        for url in urls:
            if self.stop_flag:
                self.q.put(("status", "⛔ Stopped"))
                return
            entries = self.fetch_video_entries(ytd, url)
            if self.stop_flag:
                self.q.put(("status", "⛔ Stopped"))
                return
            if not entries:
                if fallback_to_full:
                    queue_fallback(url, "could not read metadata")
                else:
                    self.say(f"Could not read metadata for: {url}")
                continue
            for entry_url, dur in entries:
                if dur is None or dur <= 0:
                    if fallback_to_full:
                        queue_fallback(entry_url, "duration unavailable")
                    else:
                        self.say(f"Duration unavailable for {entry_url} — download full video and use Split (Lossless).")
                    continue
                try:
                    specs = calc_equal_sections(dur, num_parts)
                except ValueError as e:
                    if fallback_to_full:
                        queue_fallback(entry_url, str(e))
                    else:
                        self.say(f"Skipped {entry_url}: {e}")
                    continue
                self.say(f"Split plan ({num_parts} parts, duration {format_hms(dur)}): " + ", ".join(specs))
                resolved_entries.append((entry_url, specs))

        if not resolved_entries and not fallback_urls:
            self.q.put(("status", "⚠ Could not determine duration for any link. See the log below."))
            return

        total_videos = len(resolved_entries) + len(fallback_urls)
        multi = total_videos > 1
        resolved_base = (resolve_custom_base(cname, folder, exts, part_mode=bool(resolved_entries))
                         if cname else None)

        groups = []
        u_idx = 1
        for entry_url, specs in resolved_entries:
            part_tasks = []
            for p_idx, spec in enumerate(specs, 1):
                label = (f"[Video {u_idx}/{total_videos} · Part {p_idx}/{len(specs)}] "
                         if multi else f"[Part {p_idx}/{len(specs)}] ")
                cmd = make_cmd([entry_url], section=spec, part_index=p_idx,
                               resolved_base=resolved_base,
                               url_index=u_idx if multi else None)
                part_tasks.append({"label": label, "cmd": cmd, "folder": folder, "spec": spec})
            fb_cmd = (make_cmd([entry_url], resolved_base=resolved_base,
                               url_index=u_idx if multi else None)
                      if fallback_to_full else None)
            groups.append({
                "kind": "parts",
                "url": entry_url,
                "u_idx": u_idx,
                "tasks": part_tasks,
                "fallback_cmd": fb_cmd,
            })
            u_idx += 1

        for fb_url in fallback_urls:
            label = f"[Video {u_idx}/{total_videos} · Full] " if multi else "[Full] "
            cmd = make_cmd([fb_url], resolved_base=resolved_base,
                           url_index=u_idx if multi else None)
            groups.append({
                "kind": "full",
                "url": fb_url,
                "u_idx": u_idx,
                "tasks": [{"label": label, "cmd": cmd, "folder": folder, "spec": ""}],
                "fallback_cmd": None,
            })
            u_idx += 1

        if not live:
            cmds = [t["cmd"] for g in groups for t in g["tasks"]]
            if resolved_entries and fallback_urls:
                title = "Download (with Full Fallback)"
            elif fallback_urls:
                title = "Download"
            else:
                title = "Equal-Parts Download"
            self.root.after(0, lambda c=cmds, t=title: self.open_console(c, t))
            return

        if not fallback_to_full:
            self.do_download_tasks([t for g in groups for t in g["tasks"]], folder)
            return

        self._run_download_groups_with_fallback(groups, folder)

    @staticmethod
    def _download_progress_regexes():
        # Example yt-dlp line: [download]  47.3% of   234.50MiB at    2.30MiB/s ETA 01:23
        pct_re = re.compile(
            r"\[download\]\s+([\d.]+)%\s+of\s+~?\s*([\d.]+)\s*(\S+)\s+at\s+([\d.]+\s*\S+/s)\s+ETA\s+(\S+)")
        pct_simple = re.compile(r"\[download\]\s+([\d.]+)%")
        # ffmpeg progress emitted during yt-dlp --download-sections
        ff_re = re.compile(r"size=\s*(\S+)\s+time=([\d:.]+).*?speed=\s*([\d.]+x)")
        return pct_re, pct_simple, ff_re

    def _run_single_download_task(self, task, folder, pct_re, pct_simple, ff_re, skipped):
        """Run one yt-dlp command; return (exit_code, created_finished_file, was_skipped)."""
        label = task.get("label", "")
        cmd = task["cmd"]
        spec = task.get("spec", "")
        if spec:
            self.say(f"-> {label.strip()}  section {spec}")

        skip_before = len(skipped)

        def on_line(line, label=label):
            if "has already been downloaded" in line:
                skipped.append(line)
            m = pct_re.search(line)
            if m:
                pct_s, total_val, total_unit, speed, eta = m.groups()
                try:
                    downloaded = float(pct_s) / 100.0 * float(total_val)
                    dl_str = f"{downloaded:.2f} {total_unit}"
                except ValueError:
                    dl_str = "..."
                self.q.put(("info",
                            f"📥  {label}{dl_str} of {total_val} {total_unit} ({pct_s}%)"
                            f"  |  Speed: {speed}  |  ETA: {eta}"))
                return
            fm = ff_re.search(line)
            if fm:
                sz, tm, sp = fm.groups()
                self.q.put(("info", f"📥  {label}Size: {sz}  |  Time: {tm}  |  Speed: {sp}"))
                return
            if pct_simple.search(line):
                self.q.put(("status", f"{label}Downloading: " + line.replace("[download]", "").strip()))
            elif line.strip():
                self.say(line)
                self.q.put(("status", f"⏳ {label}" + line.strip()[:90]))

        self.q.put(("status", f"⏳ {label}Starting download..."))
        try:
            before = set(os.listdir(folder))
        except OSError:
            before = set()
        code = self.stream(cmd, on_line)
        if not self.stop_flag:
            for _old, new in fix_missing_extensions(folder, before):
                self.say(f"Added missing extension: {new}")
        try:
            after = set(os.listdir(folder))
        except OSError:
            after = before
        created_finished = any(
            not f.lower().endswith((".part", ".ytdl"))
            for f in (after - before)
        )
        was_skipped = len(skipped) > skip_before
        return code, created_finished, was_skipped

    def _run_download_groups_with_fallback(self, groups, folder):
        pct_re, pct_simple, ff_re = self._download_progress_regexes()
        total_videos = len(groups)
        multi = total_videos > 1
        ok_videos = 0
        fallback_count = 0
        skipped = []

        for group in groups:
            if self.stop_flag:
                break
            if group["kind"] == "full":
                fallback_count += 1
                code, _created, _was_skipped = self._run_single_download_task(
                    group["tasks"][0], folder, pct_re, pct_simple, ff_re, skipped)
                if self.stop_flag:
                    break
                if code == 0:
                    ok_videos += 1
                else:
                    self.say(f"FAILED (full video fallback): {group['url']}")
                continue

            try:
                video_before = set(os.listdir(folder))
            except OSError:
                video_before = set()
            parts_ok = True
            for task in group["tasks"]:
                if self.stop_flag:
                    break
                code, created_finished, was_skipped = self._run_single_download_task(
                    task, folder, pct_re, pct_simple, ff_re, skipped)
                if self.stop_flag:
                    break
                if code != 0 or (not created_finished and not was_skipped):
                    parts_ok = False
                    reason = f"exit code {code}" if code != 0 else "no output file created"
                    self.say(f"FAILED: {task['label'].strip()} ({reason})")
                    break
            if self.stop_flag:
                break
            if parts_ok:
                ok_videos += 1
                continue

            # Clean up any incomplete/part files from this failed equal-parts attempt
            try:
                new_files = set(os.listdir(folder)) - video_before
            except OSError:
                new_files = set()
            for fname in sorted(new_files):
                if re.search(r"_Part\d+(?:\.|$)", fname, re.I) or fname.lower().endswith((".part", ".ytdl")):
                    try:
                        os.remove(os.path.join(folder, fname))
                        self.say(f"Removed incomplete part file: {fname}")
                    except OSError:
                        pass

            self.say(f"Equal parts failed for {group['url']} — automatically falling back to full video download.")
            fallback_count += 1
            fb_label = f"[Video {group['u_idx']}/{total_videos} · Full] " if multi else "[Full] "
            fb_task = {"label": fb_label, "cmd": group["fallback_cmd"], "folder": folder, "spec": ""}
            self.q.put(("status", f"⏳ {fb_label}Equal parts failed — retrying as full video..."))
            fb_code, _created, _was_skipped = self._run_single_download_task(
                fb_task, folder, pct_re, pct_simple, ff_re, skipped)
            if self.stop_flag:
                break
            if fb_code == 0:
                ok_videos += 1
            else:
                self.say(f"FAILED (full video fallback): {group['url']}")

        if self.stop_flag:
            self.q.put(("status", "⛔ Stopped"))
        elif ok_videos == total_videos and skipped and not fallback_count:
            self.q.put(("status", f"✅ Done. Already downloaded earlier, so skipped: {len(skipped)}. "
                                  f"Folder: {folder}"))
        elif ok_videos == total_videos:
            if fallback_count == 0:
                if total_videos == 1:
                    self.q.put(("status", f"✅ Done. Saved in: {folder}"))
                else:
                    self.q.put(("status", f"✅ Done: {ok_videos}/{total_videos} video(s). Saved in: {folder}"))
            elif total_videos == 1:
                self.q.put(("status", f"✅ Done (downloaded as full video — equal parts unavailable). Saved in: {folder}"))
            else:
                self.q.put(("status", f"✅ Done: {ok_videos}/{total_videos} video(s) "
                                      f"({fallback_count} downloaded as full video). Saved in: {folder}"))
        else:
            self.q.put(("status", f"⚠ Finished: {ok_videos}/{total_videos} video(s) done. See the log below for details."))

    def do_download_tasks(self, tasks, folder):
        pct_re, pct_simple, ff_re = self._download_progress_regexes()
        total = len(tasks)
        ok = 0
        skipped = []

        for task in tasks:
            if self.stop_flag:
                break
            code, _created, _was_skipped = self._run_single_download_task(
                task, folder, pct_re, pct_simple, ff_re, skipped)
            if self.stop_flag:
                break
            if code == 0:
                ok += 1
            else:
                self.say(f"FAILED: {task.get('label', '').strip() or 'Download'}")

        if self.stop_flag:
            self.q.put(("status", "⛔ Stopped"))
        elif ok == total and skipped:
            self.q.put(("status", f"✅ Done. Already downloaded earlier, so skipped: {len(skipped)}. "
                                  f"Folder: {folder}"))
        elif ok == total:
            if total == 1:
                self.q.put(("status", f"✅ Done. Saved in: {folder}"))
            else:
                self.q.put(("status", f"✅ Done: {ok}/{total} part(s). Saved in: {folder}"))
        else:
            self.q.put(("status", f"⚠ Finished: {ok}/{total} task(s) done. See the log below for details."))

    # ------------------------------------------------------ convert/compress/split
    def start_convert(self):
        files = list(self.conv_files.get(0, "end"))
        if not files:
            messagebox.showwarning("No file selected", "Please select at least one file.")
            return
        if not find_tool("ffmpeg"):
            messagebox.showerror("ffmpeg not found",
                                 "Put ffmpeg.exe (and ffprobe.exe) next to this script or add them to PATH.")
            return
        name = self.conv_fmt.get()
        ext, qsv_codec, uses_speed, _note, args_fn = CONVERT[name]
        engine = self.conv_engine.get() if qsv_codec else ENGINE_CPU
        if engine == ENGINE_QSV and not self.qsv_support.get(qsv_codec):
            self.qsv_support = detect_qsv_encoders()
            self.sync_convert_controls()
            if not self.qsv_support.get(qsv_codec):
                messagebox.showerror("Intel QSV unavailable",
                                     f"{qsv_codec.upper()} QSV encoder was not found in FFmpeg.\n"
                                     "Switch Encoder to CPU (Software).")
                return
        use_qsv = (engine == ENGINE_QSV and qsv_codec is not None)
        presets_list = QSV_SPEED_PRESETS if use_qsv else SPEED_PRESETS
        preset = presets_list[self.conv_speed.current()] if uses_speed else "copy"
        args = args_fn(preset, engine)
        engine_label = ("GPU (QSV)" if use_qsv else ("CPU" if uses_speed else "direct"))
        try:
            start = parse_time(self.conv_start.get())
            end = parse_time(self.conv_end.get())
        except ValueError as e:
            messagebox.showwarning("Invalid time",
                                   f"'{e}' is not a valid time.\n\nUse HH:MM:SS, MM:SS or seconds.")
            return
        if end is not None and end <= (start or 0):
            messagebox.showwarning("Invalid time", "End time must be later than start time.")
            return
        folder = self.output_folder()
        if folder is None:
            return
        trim = (start, end)
        trimmed = bool(start) or end is not None
        out_name = self.conv_name.get().strip()
        jobs, taken = [], set()
        for src in files:
            # re-encode (no stream copy) when trimming, so the cut is frame-accurate
            jobs.append((src, output_path(src, folder, "_converted", ext, taken, out_name), args,
                         name == FIRST_PRESET and not trimmed, preset, trim, None, engine_label))
        self.dispatch_jobs(jobs)

    def start_compress(self):
        files = list(self.comp_files.get(0, "end"))
        if not files:
            messagebox.showwarning("No file selected", "Please select at least one file.")
            return
        if not find_tool("ffmpeg"):
            messagebox.showerror("ffmpeg not found",
                                 "Put ffmpeg.exe (and ffprobe.exe) next to this script or add them to PATH.")
            return
        level = self.comp_level.current()
        h265 = self.comp_codec.current() == 1
        codec_key = "h265" if h265 else "h264"
        engine = self.comp_engine.get()
        if engine == ENGINE_QSV and not self.qsv_support.get(codec_key):
            self.qsv_support = detect_qsv_encoders()
            self.sync_compress_controls()
            if not self.qsv_support.get(codec_key):
                messagebox.showerror("Intel QSV unavailable",
                                     f"{codec_key.upper()} QSV encoder was not found in FFmpeg.\n"
                                     "Switch Encoder to CPU (Software).")
                return
        use_qsv = engine == ENGINE_QSV
        preset = (QSV_SPEED_PRESETS if use_qsv else SPEED_PRESETS)[self.comp_speed.current()]
        q_val = (CRF_H265 if h265 else CRF_H264)[level]

        args = MAP_AV + make_video_codec(codec_key, preset, engine, quality=q_val)
        res = self.comp_res.get()
        if res != "Keep original":
            h = res.rstrip("p")
            args += ["-vf", f"scale=-2:min({h}\\,ih)"]
        args += AAC_LQ + ["-movflags", "+faststart"]

        folder = self.output_folder()
        if folder is None:
            return
        out_name = self.comp_name.get().strip()
        taken = set()
        engine_label = "GPU (QSV)" if use_qsv else "CPU"
        jobs = [(src, output_path(src, folder, "_compressed", "mp4", taken, out_name), args, False, preset,
                 (None, None), None, engine_label)
                for src in files]
        self.dispatch_jobs(jobs)

    def start_split(self):
        files = list(self.split_files.get(0, "end"))
        if not files:
            messagebox.showwarning("No file selected", "Please select at least one file.")
            return
        if not find_tool("ffmpeg"):
            messagebox.showerror("ffmpeg not found",
                                 "Put ffmpeg.exe (and ffprobe.exe) next to this script or add them to PATH.")
            return
        mode = self.split_mode.get()
        num_parts = None
        fixed_secs = None
        if mode == "equal":
            if not find_tool("ffprobe"):
                messagebox.showerror(
                    "ffprobe not found",
                    "ffprobe.exe is required to calculate equal split lengths.\n"
                    "Put ffprobe.exe next to this script, add it to PATH, or use 'By duration'.")
                return
            try:
                num_parts = int(self.split_parts.get().strip())
            except ValueError:
                messagebox.showwarning("Invalid count", "Please enter a whole number of parts (e.g. 2 or 3).")
                return
            if num_parts < 2 or num_parts > 100:
                messagebox.showwarning("Invalid count", "Number of parts must be between 2 and 100.")
                return
        else:
            try:
                fixed_secs = parse_time(self.split_duration.get())
            except ValueError as e:
                messagebox.showwarning("Invalid duration",
                                       f"'{e}' is not a valid duration.\n\nUse HH:MM:SS, MM:SS or seconds.")
                return
            if not fixed_secs or fixed_secs <= 0:
                messagebox.showwarning("Invalid duration", "Please enter a segment duration greater than 0.")
                return

        folder = self.output_folder()
        if folder is None:
            return
        out_name = self.split_name.get().strip()
        jobs, taken = [], set()
        for src in files:
            if mode == "equal":
                dur = probe(src)["duration"]
                if dur <= 0:
                    messagebox.showerror(
                        "Duration unreadable",
                        f"Could not read duration for:\n\n{src}\n\nTry 'By duration' instead.")
                    return
                seg_secs = dur / num_parts
                if seg_secs < 1.0:
                    messagebox.showwarning(
                        "Video too short",
                        f"'{os.path.basename(src)}' is too short to split into {num_parts} equal parts.")
                    return
            else:
                seg_secs = fixed_secs

            ext = os.path.splitext(src)[1].lstrip(".").lower() or "mkv"
            out_pattern, split_info = unique_segment_pattern(src, folder, out_name, ext, taken)
            args = [
                "-c", "copy", "-map", "0",
                "-segment_time", f"{seg_secs:.3f}",
                "-f", "segment", "-reset_timestamps", "1",
                "-segment_start_number", "1",
            ]
            jobs.append((src, out_pattern, args, False, "copy", (None, None), split_info, "copy"))
        self.dispatch_jobs(jobs)

    def dispatch_jobs(self, jobs):
        """UI Mode -> run in background thread; CMD Mode -> real console window."""
        if self.mode.get() == "ui":
            self.start_job(self.run_jobs, jobs)
            return
        ffmpeg = find_tool("ffmpeg")
        cmds = []
        for src, out, args, allow_copy, _preset, trim, _split_info, _engine_label in jobs:
            use_args, _ = resolve_ffmpeg_args(args, allow_copy, probe(src))
            cmds.append([ffmpeg, "-hide_banner", "-n"] + trim_input_args(trim)
                        + ["-i", src] + trim_output_args(trim) + use_args + [out])
        self.open_console(cmds, "Split" if jobs and jobs[0][6] else "Conversion")

    def run_jobs(self, jobs):
        ffmpeg = find_tool("ffmpeg")
        total = len(jobs)
        ok = 0

        # ffmpeg -progress pipe:1 emits key=value lines
        time_re = re.compile(r"out_time_(?:ms|us)=(\d+)")
        size_re = re.compile(r"total_size=(\d+)")
        speed_re = re.compile(r"speed=\s*([\d.]+)x")

        for i, (src, out, args, allow_copy, preset, trim, split_info, engine_label) in enumerate(jobs):
            if self.stop_flag:
                break

            is_split = split_info is not None
            info = probe(src)
            use_args, repack = resolve_ffmpeg_args(args, allow_copy, info)
            if repack:
                self.say("Video is already H.264 (8-bit) — repacking only (will finish quickly).")
                show_engine = "copy (repack)"
            else:
                show_engine = engine_label

            fname = os.path.basename(src)
            self.q.put(("status", f"[{i + 1}/{total}]  {fname}  |  {show_engine}  |  preset: {preset}"))
            self.say(f"-> {os.path.basename(out)}  [{show_engine}, preset: {preset}]")

            try:
                src_size = os.path.getsize(src)
            except OSError:
                src_size = 0

            before_files = set()
            if is_split:
                try:
                    before_files = set(os.listdir(split_info["dir"]))
                except OSError:
                    before_files = set()

            cmd = ([ffmpeg, "-hide_banner", "-loglevel", "warning", "-n"]
                   + trim_input_args(trim) + ["-i", src]
                   + trim_output_args(trim)
                   + use_args
                   + ["-progress", "pipe:1", "-nostats", out])
            dur = info["duration"]
            trimmed = bool(trim[0]) or trim[1] is not None
            if trimmed:
                t_end = min(trim[1], dur) if (trim[1] is not None and dur) else (trim[1] or dur)
                dur = max(t_end - (trim[0] or 0), 0)

            job_state = {"cur_size": 0, "cur_speed": "", "elapsed_s": 0.0}
            tag = f"[{i + 1}/{total}] " if total > 1 else ""
            verb = "split" if is_split else "converted"

            def on_line(line, dur=dur, state=job_state, src_size=src_size,
                        tag=tag, verb=verb, is_split=is_split):
                tm = time_re.match(line)
                sm = size_re.match(line)
                spm = speed_re.match(line)

                if tm:
                    state["elapsed_s"] = int(tm.group(1)) / 1e6
                elif sm:
                    state["cur_size"] = int(sm.group(1))
                elif spm:
                    state["cur_speed"] = spm.group(1) + "x"
                elif line.strip() in ("progress=continue", "progress=end"):
                    elapsed_s = state["elapsed_s"]
                    written = state["cur_size"]
                    speed_str = state["cur_speed"] or "..."

                    if (dur and elapsed_s / dur >= 0.995) or line.strip() == "progress=end":
                        msg = (f"⏳ {tag}Finalizing split parts ({fmt_bytes(written)}), "
                               "please wait... Do not press Stop."
                               if is_split else
                               f"⏳ {tag}Finishing the file ({fmt_bytes(written)}), "
                               "please wait... Do not press Stop.")
                        self.q.put(("info", msg))
                        return

                    if dur and elapsed_s > 0 and written > 0:
                        pct = min(elapsed_s / dur * 100, 100.0)
                        if pct >= 3:
                            est = written / pct * 100
                            size_info = (f"{fmt_bytes(written)} of ~{fmt_bytes(est)} {verb} "
                                         f"({pct:.1f}%)")
                        else:
                            size_info = f"{fmt_bytes(written)} {verb} ({pct:.1f}%)"
                    elif src_size > 0 and written > 0:
                        pct = min(written / src_size * 100, 99.0)
                        size_info = f"{fmt_bytes(written)} {verb} ({pct:.0f}%+)"
                    elif written > 0:
                        size_info = f"{fmt_bytes(written)} {verb}"
                    else:
                        size_info = "Starting..."

                    try:
                        eta_s = (dur - elapsed_s) / float(speed_str.rstrip("x")) if dur else -1
                    except (ValueError, ZeroDivisionError):
                        eta_s = -1

                    self.q.put(("info",
                                f"⚙️  {tag}{size_info}  |  Speed: {speed_str}  |  ETA: {fmt_eta(eta_s)}"))
                elif line.strip() and not re.match(r"^\w+=", line):
                    self.say(line)

            code = self.stream(cmd, on_line)

            if self.stop_flag:
                if is_split:
                    try:
                        new_files = set(os.listdir(split_info["dir"])) - before_files
                    except OSError:
                        new_files = set()
                    for f in new_files:
                        if split_info["re"].match(f):
                            try:
                                os.remove(os.path.join(split_info["dir"], f))
                            except OSError:
                                pass
                elif os.path.exists(out):
                    try:
                        os.remove(out)
                    except OSError:
                        pass
                break
            if code == 0:
                ok += 1
                if is_split:
                    try:
                        new_files = sorted(
                            f for f in (set(os.listdir(split_info["dir"])) - before_files)
                            if split_info["re"].match(f)
                        )
                    except OSError:
                        new_files = []
                    total_bytes = sum(
                        os.path.getsize(os.path.join(split_info["dir"], f))
                        for f in new_files
                        if os.path.exists(os.path.join(split_info["dir"], f))
                    )
                    self.say(f"Done: {len(new_files)} part(s) created  ({fmt_bytes(total_bytes)})")
                else:
                    out_size = fmt_bytes(os.path.getsize(out)) if os.path.exists(out) else "?"
                    self.say(f"Done: {os.path.basename(out)}  ({out_size})")
            else:
                self.say(f"FAILED: {fname}")
                if "GPU" in show_engine:
                    self.say("Tip: GPU (Intel QSV) failed on this file/driver — try switching Encoder to CPU (Software).")

        if self.stop_flag:
            msg = "⛔ Stopped"
        elif ok == total:
            last_dir = jobs[-1][6]["dir"] if jobs[-1][6] else os.path.dirname(jobs[-1][1])
            msg = f"✅ Done: {ok}/{total} file(s). Saved in: {last_dir}"
        else:
            msg = f"⚠ Finished: {ok}/{total} file(s) done. See the log below for details."
        self.q.put(("status", msg))


def main():
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
