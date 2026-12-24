#!/usr/bin/env python3
"""vidshrink - recursively compress videos to a target resolution with ffmpeg.

Mirrors the folder structure and file names of SOURCE into TARGET, keeps the
aspect ratio and (by default) the original video codec, and strips metadata.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

VIDEO_EXTS = {
    ".mp4", ".m4v", ".mov", ".mkv", ".webm", ".avi", ".wmv", ".flv",
    ".mpg", ".mpeg", ".ts", ".mts", ".m2ts", ".3gp", ".ogv",
}

# codec name (as reported by ffprobe) -> (encoder, quality flag, default quality, extra args)
ENCODERS = {
    "h264": ("libx264", "-crf", 23, []),
    "hevc": ("libx265", "-crf", 28, []),
    "av1": ("libsvtav1", "-crf", 32, []),
    "vp9": ("libvpx-vp9", "-crf", 32, ["-b:v", "0"]),
    "vp8": ("libvpx", "-crf", 10, ["-b:v", "2M"]),
    "mpeg4": ("mpeg4", "-q:v", 5, []),
    "mpeg2video": ("mpeg2video", "-q:v", 5, []),
    "theora": ("libtheora", "-q:v", 7, []),  # 0-10, higher is better
}
PRESET_ENCODERS = {"libx264", "libx265"}
# Codecs that -c can't select and whose quality scale is unrelated to CRF (theora's
# even runs the other way), so a -q meant for the other files must not reach them.
NO_CRF = {"mpeg4", "mpeg2video", "theora"}
# x264/x265 preset names and their rough SVT-AV1 equivalents (0 = slowest, 13 = fastest),
# so one -p value works for a folder with mixed codecs.
PRESET_NAMES = {
    "ultrafast": 12, "superfast": 11, "veryfast": 10, "faster": 9, "fast": 8,
    "medium": 6, "slow": 4, "slower": 3, "veryslow": 2,
}
MP4_LIKE = {".mp4", ".m4v", ".mov", ".3gp"}
# Containers that can't hold every codec above: extension -> video codecs that
# ffmpeg muxes into it and can read back, preferred fallback first. Unlisted
# containers (.mkv) take them all.
_MPEG = ("h264", "hevc", "mpeg4", "mpeg2video")
_NO_HEVC = ("h264", "av1", "vp9", "vp8", "mpeg4", "mpeg2video", "theora")
CONTAINER_VIDEO = {
    ".mp4": ("h264", "hevc", "av1", "vp9", "mpeg4", "mpeg2video"),
    ".m4v": ("h264", "mpeg4"),
    ".mov": ("h264", "hevc", "mpeg4", "mpeg2video", "theora"),
    ".3gp": ("h264", "mpeg4"),
    ".webm": ("vp9", "av1", "vp8"),
    ".ogv": ("theora", "vp8"),
    ".flv": ("h264", "hevc", "av1", "vp9"),
    ".avi": _NO_HEVC, ".wmv": _NO_HEVC,
    ".mpg": _MPEG, ".mpeg": _MPEG, ".ts": _MPEG, ".mts": _MPEG, ".m2ts": _MPEG,
}
# Same for the -a encoders; unlisted containers take both aac and opus.
CONTAINER_AUDIO = {
    ".m4v": {"aac"}, ".mov": {"aac"}, ".3gp": {"aac"}, ".avi": {"aac"}, ".wmv": {"aac"},
    ".webm": {"opus"}, ".ogv": {"opus"},
    ".mpg": set(), ".mpeg": set(),
}
# ffmpeg's generic shutdown messages, which bury the line that says what went wrong.
FFMPEG_NOISE = (
    "Error sending frames to consumers", "Task finished with error",
    "Terminating thread with error", "Nothing was written into output file",
    "Conversion failed!",
)

_procs: set[subprocess.Popen] = set()
_procs_lock = threading.Lock()
_cancelled = threading.Event()


class Display:
    """Serialises output and, on a terminal, keeps one live progress line per
    file that is currently being encoded below the scrolling log."""

    def __init__(self) -> None:
        self.live = sys.stdout.isatty()
        self._lock = threading.Lock()
        self._active: dict[object, str] = {}
        self._drawn = 0

    def _erase(self) -> None:
        if self._drawn:
            sys.stdout.write(f"\x1b[{self._drawn}A\x1b[J")  # cursor up, clear below
            self._drawn = 0

    def _draw(self) -> None:
        width = shutil.get_terminal_size().columns - 1
        for text in self._active.values():
            sys.stdout.write(fit(text, width) + "\n")
        self._drawn = len(self._active)
        sys.stdout.flush()

    def log(self, msg: str, *, err: bool = False) -> None:
        with self._lock:
            if self.live:
                self._erase()
                sys.stdout.flush()
            print(msg, file=sys.stderr if err else sys.stdout, flush=True)
            if self.live:
                self._draw()

    def progress(self, key: object, text: str | None) -> None:
        """Set (or with None: remove) the live line of one file."""
        if not self.live:
            return
        with self._lock:
            if text is None:
                self._active.pop(key, None)
            else:
                self._active[key] = text
            self._erase()
            self._draw()


display = Display()
log = display.log


def fit(text: str, width: int) -> str:
    """Truncates text to width terminal columns. Wide characters (CJK, emoji) take
    two columns, combining ones none; unprintable ones are replaced, since a
    newline in a file name would break the redraw."""
    out, used = [], 0
    for ch in text:
        if unicodedata.category(ch) in ("Mn", "Me", "Cf"):
            w = 0
        elif not ch.isprintable():
            ch, w = "?", 1
        else:
            w = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        if used + w > width:
            break
        out.append(ch)
        used += w
    return "".join(out)


def clock(seconds: float) -> str:
    s_ = max(0, int(seconds))
    h, m, sec = s_ // 3600, s_ % 3600 // 60, s_ % 60
    return f"{h}:{m:02}:{sec:02}" if h else f"{m}:{sec:02}"


def human(n: int) -> str:
    size = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{n} B"


@dataclass(frozen=True)
class Resolution:
    """Either a short-side cap (720 -> 720p) or a WxH bounding box."""

    short: int | None = None
    box: tuple[int, int] | None = None

    @staticmethod
    def parse(text: str) -> "Resolution":
        t = text.strip().lower()
        if m := re.fullmatch(r"(\d+)p?", t):
            n = int(m.group(1))
            if n >= 16:
                return Resolution(short=n)
        elif m := re.fullmatch(r"(\d+)[x:](\d+)", t):
            w, h = int(m.group(1)), int(m.group(2))
            if w >= 16 and h >= 16:
                return Resolution(box=(w, h))
        raise argparse.ArgumentTypeError(
            f"invalid resolution {text!r} (use e.g. 720, 1080p or 1280x720)"
        )

    def scale_filter(self) -> str:
        # Expressions are evaluated by ffmpeg after auto-rotation, so portrait
        # phone videos are handled correctly. Never upscales; keeps dimensions even.
        if self.short is not None:
            n = self.short
            return (
                f"scale=w='if(gte(iw,ih),-2,trunc(min({n},iw)/2)*2)'"
                f":h='if(gte(iw,ih),trunc(min({n},ih)/2)*2,-2)'"
            )
        w, h = self.box  # type: ignore[misc]
        return (
            f"scale=w='min({w},iw)':h='min({h},ih)'"
            ":force_original_aspect_ratio=decrease:force_divisible_by=2"
        )


def probe(path: Path) -> tuple[list[dict], float]:
    """Returns (streams, duration in seconds or 0 if unknown)."""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_streams",
         "-show_format", str(path)],
        capture_output=True, text=True, errors="replace", check=True,
        start_new_session=True,  # keep the terminal's Ctrl-C away from ffprobe
    ).stdout
    info = json.loads(out)
    try:
        duration = float(info.get("format", {}).get("duration", 0))
    except (TypeError, ValueError):
        duration = 0.0
    return info.get("streams", []), duration


def build_command(src: Path, tmp: Path, streams: list[dict], args) -> tuple[list[str], str]:
    video = next(
        (s for s in streams
         if s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic")),
        None,
    )
    if video is None:
        raise ValueError("no video stream")

    ext = src.suffix.lower()
    source_codec = video.get("codec_name", "")
    wanted = source_codec if args.codec == "keep" else args.codec
    allowed = CONTAINER_VIDEO.get(ext)

    def usable(c: str) -> bool:
        return c in ENCODERS and (allowed is None or c in allowed)

    codec, note = wanted, ""
    if not usable(wanted):
        # Prefer the codec the file already has, then the container's default.
        codec = next(c for c in (source_codec, *(allowed or ("h264",))) if usable(c))
        why = (f"{wanted} not supported in {ext}" if wanted in ENCODERS
               else f"no encoder for {wanted or 'unknown'}")
        note = f" ({why}, using {codec})"
    encoder, qflag, qdefault, extra = ENCODERS[codec]

    audio = args.audio
    if audio != "copy" and audio not in CONTAINER_AUDIO.get(ext, {"aac", "opus"}):
        note += f" ({audio} audio not supported in {ext}, copying audio)"
        audio = "copy"

    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-nostats",
           "-progress", "pipe:1", "-y", "-i", str(src)]
    cmd += ["-map", "0:V", "-map", "0:a?", "-map", "0:s?"]
    cmd += ["-vf", args.resolution.scale_filter()]
    quality = qdefault
    if args.crf is not None:
        if codec in NO_CRF:
            note += f" (-q ignored for {codec})"
        else:
            quality = args.crf
    cmd += ["-c:v", encoder, qflag, str(quality), *extra]
    if args.preset:
        if encoder in PRESET_ENCODERS and args.preset in PRESET_NAMES:
            cmd += ["-preset", args.preset]
        elif encoder == "libsvtav1":
            cmd += ["-preset", str(PRESET_NAMES.get(args.preset, args.preset))]
    if codec == "hevc" and ext in MP4_LIKE:
        cmd += ["-tag:v", "hvc1"]

    if audio == "copy":
        cmd += ["-c:a", "copy"]
    else:
        cmd += ["-c:a", "aac" if audio == "aac" else "libopus", "-b:a", args.audio_bitrate]
    cmd += ["-c:s", "copy"]

    # Strip all metadata (global, per-stream, encoder tags); chapters are kept.
    cmd += ["-map_metadata", "-1", "-fflags", "+bitexact", "-flags:v", "+bitexact",
            "-flags:a", "+bitexact"]
    # ...but keep the language of audio/subtitle tracks, which players rely on.
    for kind, spec in (("audio", "a"), ("subtitle", "s")):
        idx = 0
        for s in streams:
            if s.get("codec_type") != kind:
                continue
            lang = s.get("tags", {}).get("language")
            if lang and lang != "und":
                cmd += [f"-metadata:s:{spec}:{idx}", f"language={lang}"]
            idx += 1

    if ext in MP4_LIKE:
        cmd += ["-movflags", "+faststart"]
    cmd.append(str(tmp))
    return cmd, f"{codec}{note}"


def encode(cmd: list[str], duration: float, label: str) -> tuple[int, str]:
    """Runs ffmpeg, feeding its progress into the live display. Returns (rc, stderr)."""
    started = time.monotonic()
    with tempfile.TemporaryFile(mode="w+", errors="replace") as errfile:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errfile,
                                text=True, errors="replace", start_new_session=True)
        with _procs_lock:
            _procs.add(proc)
            if _cancelled.is_set():  # cancel() ran before this process was registered
                proc.terminate()
        try:
            display.progress(proc, f"run   {label}   0%")
            done = speed = 0.0
            for line in proc.stdout:  # type: ignore[union-attr]
                key, _, value = line.strip().partition("=")
                try:
                    if key == "out_time_us":
                        done = int(value) / 1e6
                    elif key == "speed":
                        speed = float(value.rstrip("x"))
                except ValueError:
                    pass  # "N/A" before the first frame
                if key != "progress":
                    continue
                elapsed = clock(time.monotonic() - started)
                if duration > 0:
                    pct = min(100, done / duration * 100)
                    eta = clock((duration - done) / speed) if speed > 0 else "?"
                    stats = f"{pct:3.0f}%  {speed:.2f}x  elapsed {elapsed}  ETA {eta}"
                else:
                    stats = f"{clock(done)} encoded  {speed:.2f}x  elapsed {elapsed}"
                display.progress(proc, f"run   {label} {stats}")
            proc.wait()
        finally:
            display.progress(proc, None)
            with _procs_lock:
                _procs.discard(proc)
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        errfile.seek(0)
        return proc.returncode, errfile.read()


def process(src: Path, dst: Path, num: str, args) -> tuple[str, int, int]:
    """Returns (status, source bytes, output bytes); status is
    done/copied/skipped/failed."""
    rel = src.relative_to(args.source)
    if _cancelled.is_set():
        return "skipped", 0, 0
    if dst.exists() and not args.overwrite:
        log(f"skip  {num} {rel} (exists)")
        return "skipped", 0, 0

    tmp = dst.with_name(f".{dst.stem}.vidshrink-tmp{dst.suffix}")
    try:
        streams, duration = probe(src)
        cmd, desc = build_command(src, tmp, streams, args)
    except (subprocess.CalledProcessError, ValueError, json.JSONDecodeError) as e:
        reason = e.stderr.strip() if isinstance(e, subprocess.CalledProcessError) else str(e)
        log(f"FAIL  {num} {rel}: {reason or 'ffprobe failed'}", err=True)
        return "failed", 0, 0

    if _cancelled.is_set():
        return "skipped", 0, 0
    if args.dry_run:
        log(f"would encode {num} {rel} -> {dst} [{desc}]")
        return "done", 0, 0

    if not display.live:
        log(f"run   {num} {rel} [{desc}]")  # no live line when piped: announce the start
    started = time.monotonic()
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        returncode, stderr = encode(cmd, duration, f"{num} {rel} [{desc}]")
        if _cancelled.is_set():
            return "skipped", 0, 0
        if returncode != 0:
            lines = stderr.strip().splitlines()
            lines = [ln for ln in lines if not any(n in ln for n in FFMPEG_NOISE)] or lines
            tail = "\n      ".join(lines[-4:])
            log(f"FAIL  {num} {rel} [{desc}]\n      {tail}", err=True)
            return "failed", 0, 0
        before, after = src.stat().st_size, tmp.stat().st_size
        pct = f"{after / before * 100:.0f}%" if before else "n/a"
        if args.keep_smaller and after >= before:
            # Encoding didn't pay off: put an untouched copy of the original in place.
            shutil.copyfile(src, tmp)
            if _cancelled.is_set():
                return "skipped", 0, 0
            os.replace(tmp, dst)
            log(f"copy  {num} {rel} [{desc}] encode was {human(after)} ({pct} of "
                f"{human(before)}), kept original")
            return "copied", before, before
        os.replace(tmp, dst)
    except OSError as e:  # unwritable target, disk full, source vanished, ...
        if _cancelled.is_set():
            return "skipped", 0, 0
        log(f"FAIL  {num} {rel} [{desc}]: {e}", err=True)
        return "failed", 0, 0
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass

    log(f"ok    {num} {rel} [{desc}] {human(before)} -> {human(after)} ({pct}) "
        f"in {clock(time.monotonic() - started)}")
    return "done", before, after


def find_videos(source: Path, target: Path, exts: set[str]) -> list[Path]:
    found = []
    for root, dirs, files in os.walk(source):
        rootp = Path(root)
        # Don't descend into the target if it lives inside the source.
        dirs[:] = sorted(d for d in dirs if (rootp / d).resolve() != target)
        found += [rootp / f for f in sorted(files)
                  if Path(f).suffix.lower() in exts and ".vidshrink-tmp" not in f]
    return found


def parse_exts(values: list[str] | None) -> set[str]:
    """['mp4,.MKV', 'mov'] -> {'.mp4', '.mkv', '.mov'}"""
    return {"." + e.strip().lower().lstrip(".")
            for v in values or [] for e in v.split(",") if e.strip().strip(".")}


def parse_preset(text: str) -> str:
    t = text.strip().lower()
    if t in PRESET_NAMES or (t.isdigit() and int(t) <= 13):
        return t
    raise argparse.ArgumentTypeError(
        f"invalid preset {text!r} (use {', '.join(PRESET_NAMES)} or 0-13 for av1)")


def parse_args(argv=None):
    p = argparse.ArgumentParser(
        prog="vidshrink",
        description="Recursively compress all videos in SOURCE to a target resolution, "
                    "writing them to TARGET with the same folder structure and file names.",
    )
    p.add_argument("source", type=Path, help="directory to scan recursively")
    p.add_argument("target", type=Path, help="directory to write compressed videos to")
    p.add_argument("-r", "--resolution", type=Resolution.parse, default=Resolution(short=720),
                   metavar="RES",
                   help="720 / 1080p caps the shorter side (so portrait videos work too); "
                        "1280x720 fits inside a box. Aspect ratio is always kept and "
                        "videos are never upscaled (default: 720)")
    p.add_argument("-c", "--codec", choices=["keep", "h264", "hevc", "av1", "vp9"],
                   default="keep", help="video codec; 'keep' re-encodes with the codec of "
                                        "the source file (default: keep)")
    p.add_argument("-q", "--crf", type=int, metavar="N",
                   help="quality value, lower is better/larger "
                        "(defaults: h264 23, hevc 28, av1 32, vp9 32); not applied to "
                        "files kept as mpeg4, mpeg2 or theora")
    p.add_argument("-p", "--preset", type=parse_preset, metavar="NAME",
                   help="speed preset: ultrafast ... veryslow for h264/hevc/av1, or a "
                        "number 0 (slowest) to 13 (fastest) that applies to av1 only")
    p.add_argument("-a", "--audio", choices=["copy", "aac", "opus"], default="copy",
                   help="audio handling (default: copy)")
    p.add_argument("--audio-bitrate", default="128k", metavar="RATE",
                   help="bitrate when re-encoding audio (default: 128k)")
    p.add_argument("-j", "--jobs", type=int, default=1, metavar="N",
                   help="files to encode in parallel (default: 1; ffmpeg is already "
                        "multi-threaded)")
    p.add_argument("-i", "--include", "-e", "--ext", dest="include", action="append",
                   metavar="EXT",
                   help="only process these extensions, e.g. -i mp4,mkv (repeatable or "
                        "comma-separated); default: common video formats")
    p.add_argument("-x", "--exclude", action="append", metavar="EXT",
                   help="ignore these extensions, e.g. -x wmv,avi (repeatable or "
                        "comma-separated)")
    p.add_argument("-k", "--keep-smaller", action="store_true",
                   help="if the encoded file is not smaller than the original, copy the "
                        "original (unchanged, metadata included) to TARGET instead")
    p.add_argument("-f", "--overwrite", action="store_true",
                   help="re-encode files that already exist in TARGET (default: skip them)")
    p.add_argument("-n", "--dry-run", action="store_true",
                   help="show what would be done without encoding")
    args = p.parse_args(argv)

    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            p.error(f"{tool} not found in PATH")
    if not args.source.is_dir():
        p.error(f"source is not a directory: {args.source}")
    args.source = args.source.resolve()
    args.target = args.target.resolve()
    if args.source == args.target:
        p.error("source and target must be different directories")
    if args.jobs < 1:
        p.error("--jobs must be at least 1")
    args.exts = (parse_exts(args.include) or VIDEO_EXTS) - parse_exts(args.exclude)
    if not args.exts:
        p.error("--include/--exclude leave no extensions to process")
    return args


def cancel(*_):
    _cancelled.set()
    with _procs_lock:
        for proc in _procs:
            proc.terminate()


def main(argv=None) -> int:
    args = parse_args(argv)
    # File names with bytes that aren't valid text must not crash the log.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    videos = find_videos(args.source, args.target, args.exts)
    if not videos:
        log("no videos found")
        return 0
    log(f"{len(videos)} video(s) found in {args.source}")

    if hasattr(signal, "SIGPIPE"):  # not on Windows
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    signal.signal(signal.SIGINT, cancel)
    signal.signal(signal.SIGTERM, cancel)

    counts = {"done": 0, "copied": 0, "skipped": 0, "failed": 0}
    total_before = total_after = 0
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        width = len(str(len(videos)))
        futures = [pool.submit(process, v, args.target / v.relative_to(args.source),
                               f"[{i:{width}}/{len(videos)}]", args)
                   for i, v in enumerate(videos, 1)]
        for fut in as_completed(futures):
            status, before, after = fut.result()
            counts[status] += 1
            total_before += before
            total_after += after

    if _cancelled.is_set():
        log("interrupted", err=True)
        return 130
    summary = f"{counts['done']} {'would be encoded' if args.dry_run else 'done'}, "
    if args.keep_smaller:
        summary += f"{counts['copied']} copied, "
    summary += f"{counts['skipped']} skipped, {counts['failed']} failed"
    if total_before:
        summary += (f" - {human(total_before)} -> {human(total_after)} "
                    f"({total_after / total_before * 100:.0f}%)")
    log(summary)
    return 1 if counts["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
