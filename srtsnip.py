#!/usr/bin/env python3
"""
srtsnip - an interactive terminal editor for SRT subtitles.

Works on plain .srt files and on Matroska (.mkv) files with embedded
SubRip subtitle tracks. MKV files are rewritten with a stream-copy remux
(no re-encoding) into a temporary file which then replaces the original.

Usage:
    srtsnip.py FILE [--track N]

Keys:
    Up/Down, PgUp/PgDn   move the highlight
    b / e                jump to beginning / end
    d                    delete highlighted subtitle (re-indexes the rest)
    u                    undo the last delete
    s or /               search (live filter); Enter keeps it, Esc clears it
    w                    write changes to disk (same format as the input)
    q                    quit
"""

import argparse
import codecs
import curses
import json
import locale
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
from dataclasses import dataclass, field

MKV_EXTS = {".mkv", ".mka", ".mk3d", ".webm"}
EDITABLE_CODECS = {"subrip", "srt", "text"}
SEP = " \u23ce "  # " ⏎ " shown between the lines of a multi-line subtitle


class SubError(Exception):
    """A user-facing error."""


# ---------------------------------------------------------------------------
# SRT model and I/O
# ---------------------------------------------------------------------------

@dataclass
class Cue:
    start: str
    end: str
    lines: list = field(default_factory=list)
    extra: str = ""  # anything after the end timestamp (e.g. position info)

    @property
    def text(self):
        return SEP.join(self.lines)


TIMING_RE = re.compile(r"^\s*(\d+:\d\d:\d\d[,.]\d+)\s*-->\s*(\d+:\d\d:\d\d[,.]\d+)(.*)$")


def parse_srt(text):
    """Parse SRT text into a list of Cues. Returns (cues, skipped_count)."""
    text = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    cues, skipped = [], 0
    for block in re.split(r"\n[ \t]*\n", text.strip("\n")):
        lines = block.split("\n")
        # Leading blank lines can appear when there are runs of blank lines.
        while lines and not lines[0].strip():
            lines.pop(0)
        if not lines:
            continue
        for i in range(min(2, len(lines))):
            m = TIMING_RE.match(lines[i])
            if m:
                body = [ln.rstrip() for ln in lines[i + 1:]]
                cues.append(Cue(m.group(1), m.group(2), body, m.group(3).rstrip()))
                break
        else:
            skipped += 1
    return cues, skipped


def format_srt(cues):
    out = []
    for n, c in enumerate(cues, 1):
        out.append("\n".join([str(n), f"{c.start} --> {c.end}{c.extra}", *c.lines]))
    return "\n\n".join(out) + "\n"


def decode_bytes(raw):
    """Decode subtitle bytes, returning (text, encoding, has_bom)."""
    if raw.startswith(codecs.BOM_UTF8):
        return raw[3:].decode("utf-8", errors="replace"), "utf-8", True
    if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return raw.decode("utf-16"), "utf-16", True
    for enc in ("utf-8", "cp1252"):
        try:
            return raw.decode(enc), enc, False
        except UnicodeDecodeError:
            pass
    return raw.decode("latin-1"), "latin-1", False


# ---------------------------------------------------------------------------
# External tools
# ---------------------------------------------------------------------------

def install_hint():
    """Best-guess command to install ffmpeg on this OS."""
    if sys.platform == "darwin":
        return "brew install ffmpeg"
    if sys.platform.startswith("freebsd"):
        return "sudo pkg install ffmpeg"
    try:
        info = platform.freedesktop_os_release()
    except OSError:
        info = {}
    ids = [info.get("ID", "")] + info.get("ID_LIKE", "").split()
    for os_id, cmd in (("debian", "sudo apt install ffmpeg"),
                       ("ubuntu", "sudo apt install ffmpeg"),
                       ("fedora", "sudo dnf install ffmpeg"),
                       ("rhel", "sudo dnf install ffmpeg"),
                       ("arch", "sudo pacman -S ffmpeg"),
                       ("opensuse", "sudo zypper install ffmpeg"),
                       ("suse", "sudo zypper install ffmpeg"),
                       ("alpine", "sudo apk add ffmpeg"),
                       ("gentoo", "sudo emerge media-video/ffmpeg"),
                       ("void", "sudo xbps-install ffmpeg")):
        if os_id in ids:
            return cmd
    return None


def check_tools():
    """Exit with install instructions if ffmpeg/ffprobe are missing."""
    missing = [t for t in ("ffmpeg", "ffprobe") if not shutil.which(t)]
    if not missing:
        return
    hint = install_hint()
    msg = (f"srtsnip: editing MKV files requires ffmpeg, but {' and '.join(missing)} "
           f"{'is' if len(missing) == 1 else 'are'} not on your PATH.\n")
    msg += (f"Install it with:\n\n    {hint}\n" if hint else
            "Install it with your package manager, or see https://ffmpeg.org/download.html\n")
    sys.exit(msg)


def run(cmd):
    try:
        res = subprocess.run(cmd, capture_output=True, text=True)
    except FileNotFoundError:
        raise SubError(f"'{cmd[0]}' was not found - please install ffmpeg")
    if res.returncode != 0:
        msg = (res.stderr or "").strip().splitlines()
        raise SubError(f"{cmd[0]} failed: {msg[-1] if msg else 'exit ' + str(res.returncode)}")
    return res.stdout


def ffprobe(path):
    out = run(["ffprobe", "-v", "error", "-show_streams", "-show_format",
               "-of", "json", path])
    return json.loads(out)


def run_ffmpeg(args, duration, progress=None):
    """Run ffmpeg, reporting progress (0..1) via the callback."""
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y",
           "-progress", "pipe:1", "-nostats", *args]
    with tempfile.TemporaryFile(mode="w+") as errf:
        try:
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errf, text=True)
        except FileNotFoundError:
            raise SubError("'ffmpeg' was not found - please install ffmpeg")
        try:
            for line in p.stdout:
                if progress and duration and line.startswith("out_time_us="):
                    try:
                        us = int(line.split("=", 1)[1])
                    except ValueError:
                        continue
                    progress(max(0.0, min(1.0, us / 1e6 / duration)))
            p.wait()
        except BaseException:
            p.kill()
            p.wait()
            raise
        if p.returncode != 0:
            errf.seek(0)
            lines = errf.read().strip().splitlines()
            raise SubError("ffmpeg failed: " + (lines[-1] if lines else f"exit {p.returncode}"))
    if progress:
        progress(1.0)


# ---------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------

class SrtSource:
    kind = "SRT"

    def __init__(self, path):
        self.path = path
        self.encoding, self.bom, self.newline = "utf-8", False, "\n"
        self.skipped = 0

    @property
    def pending_default(self):
        return False

    def label(self):
        return f"SRT ({self.encoding}{', BOM' if self.bom else ''})"

    def load(self, progress=None):
        with open(self.path, "rb") as f:
            raw = f.read()
        text, self.encoding, self.bom = decode_bytes(raw)
        self.newline = "\r\n" if "\r\n" in text else "\n"
        cues, self.skipped = parse_srt(text)
        return cues

    def save(self, cues, progress=None):
        text = format_srt(cues).replace("\n", self.newline)
        if self.encoding == "utf-16":
            data = text.encode("utf-16")  # always writes a BOM
        else:
            data = text.encode(self.encoding, errors="replace")
            if self.bom:
                data = codecs.BOM_UTF8 + data
        d, name = os.path.split(os.path.abspath(self.path))
        fd, tmp = tempfile.mkstemp(dir=d, prefix=f".{name}.", suffix=".srtsnip-tmp")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            shutil.copymode(self.path, tmp)
            os.replace(tmp, self.path)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise


@dataclass
class Track:
    index: int          # ffprobe stream index
    number: int         # 1-based position among subtitle streams
    codec: str
    lang: str
    title: str
    default: bool
    forced: bool
    editable: bool


class MkvSource:
    kind = "MKV"

    def __init__(self, path):
        self.path = path
        self.track = None
        self.skipped = 0
        self.reprobe()

    def reprobe(self):
        info = ffprobe(self.path)
        self.streams = info.get("streams", [])
        try:
            self.duration = float(info.get("format", {}).get("duration") or 0)
        except ValueError:
            self.duration = 0.0
        self.tracks = []
        for s in self.streams:
            if s.get("codec_type") != "subtitle":
                continue
            tags = s.get("tags", {})
            disp = s.get("disposition", {})
            codec = s.get("codec_name", "?")
            self.tracks.append(Track(
                index=s["index"], number=len(self.tracks) + 1, codec=codec,
                lang=tags.get("language", "und"), title=tags.get("title", ""),
                default=bool(disp.get("default")), forced=bool(disp.get("forced")),
                editable=codec in EDITABLE_CODECS))
        if self.track:
            self.track = next(t for t in self.tracks if t.index == self.track.index)

    @property
    def editable_tracks(self):
        return [t for t in self.tracks if t.editable]

    @property
    def current_default(self):
        return next((t for t in self.tracks if t.default), None)

    @property
    def pending_default(self):
        return self.track is not None and not (
            self.track.default and
            all(not t.default for t in self.tracks if t is not self.track))

    def label(self):
        t = self.track
        title = f' "{t.title}"' if t.title else ""
        return f"MKV track {t.number}/{len(self.tracks)} {t.lang}{title}"

    def load(self, progress=None):
        t = self.track
        fd, tmp = tempfile.mkstemp(suffix=".srt", prefix="srtsnip-")
        os.close(fd)
        try:
            codec = "copy" if t.codec == "subrip" else "srt"
            run_ffmpeg(["-copyts", "-i", self.path, "-map", f"0:{t.index}", "-c:s", codec,
                        "-f", "srt", tmp], self.duration, progress)
            with open(tmp, "rb") as f:
                text, _, _ = decode_bytes(f.read())
        finally:
            os.unlink(tmp)
        cues, self.skipped = parse_srt(text)
        return cues

    def save(self, cues, progress=None):
        src = os.path.abspath(self.path)
        d, name = os.path.split(src)
        size = os.path.getsize(src)
        free = shutil.disk_usage(d).free
        if free < size * 1.05:
            raise SubError(f"not enough free space to remux: need ~{size / 1e9:.1f} GB, "
                           f"have {free / 1e9:.1f} GB")

        fd, srt_tmp = tempfile.mkstemp(suffix=".srt", prefix="srtsnip-")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(format_srt(cues))
        out_tmp = os.path.join(d, f".{name}.srtsnip-tmp")

        # -copyts keeps every stream's stored timestamps exactly (no start-time
        # normalisation, which would otherwise drift tracks on every save).
        args = ["-copyts", "-i", src, "-i", srt_tmp, "-map_metadata", "0", "-map_chapters", "0"]
        expected = []
        out_n = 0
        for s in self.streams:
            ctype = s.get("codec_type")
            if ctype not in ("video", "audio", "subtitle", "attachment"):
                continue  # data streams can't be muxed back reliably
            edited = s["index"] == self.track.index
            args += ["-map", "1:0" if edited else f"0:{s['index']}"]
            expected.append("subrip" if edited else s.get("codec_name"))
            if edited:
                tags = s.get("tags", {})
                for key in ("language", "title"):
                    if key in tags:
                        args += [f"-metadata:s:{out_n}", f"{key}={tags[key]}"]
            if ctype != "attachment":
                flags = {k for k, v in s.get("disposition", {}).items() if v == 1}
                if ctype == "subtitle":
                    if edited:
                        flags.add("default")
                    else:
                        flags.discard("default")
                args += [f"-disposition:{out_n}", "+".join(sorted(flags)) or "0"]
            out_n += 1
        args += ["-c", "copy", "-default_mode", "passthrough", "-f", "matroska", out_tmp]

        try:
            run_ffmpeg(args, self.duration, progress)
            self._verify(out_tmp, expected)
            shutil.copymode(src, out_tmp)
            os.replace(out_tmp, src)
        finally:
            for p in (srt_tmp, out_tmp):
                if os.path.exists(p):
                    os.unlink(p)
        self.reprobe()

    def _verify(self, path, expected):
        info = ffprobe(path)
        got = [s.get("codec_name") for s in info.get("streams", [])]
        if got != expected:
            raise SubError(f"remux verification failed: streams {got} != {expected}")
        try:
            dur = float(info.get("format", {}).get("duration") or 0)
        except ValueError:
            dur = 0.0
        if self.duration and abs(dur - self.duration) > 2.0:
            raise SubError(f"remux verification failed: duration {dur:.1f}s "
                           f"vs original {self.duration:.1f}s")


def detect(path):
    ext = os.path.splitext(path)[1].lower()
    if ext == ".srt":
        return SrtSource(path)
    if ext in MKV_EXTS:
        return MkvSource(path)
    try:
        fmt = ffprobe(path).get("format", {}).get("format_name", "")
        if "matroska" in fmt:
            return MkvSource(path)
    except SubError:
        pass
    return SrtSource(path)


# ---------------------------------------------------------------------------
# Terminal UI helpers
# ---------------------------------------------------------------------------

C_HEADER, C_SEL, C_INDEX, C_TIME, C_MATCH, C_OK, C_ERR, C_DEFAULT, C_KEY = range(1, 10)


def colors_enabled():
    # Honor https://no-color.org/: any non-empty NO_COLOR disables color.
    return curses.has_colors() and not os.environ.get("NO_COLOR")


def init_colors():
    curses.curs_set(0)
    if not colors_enabled():
        return
    curses.start_color()
    try:
        curses.use_default_colors()
        bg = -1
    except curses.error:
        bg = curses.COLOR_BLACK
    curses.init_pair(C_HEADER, curses.COLOR_WHITE, curses.COLOR_BLUE)
    curses.init_pair(C_SEL, curses.COLOR_BLACK, curses.COLOR_CYAN)
    curses.init_pair(C_INDEX, curses.COLOR_YELLOW, bg)
    curses.init_pair(C_TIME, curses.COLOR_CYAN, bg)
    curses.init_pair(C_MATCH, curses.COLOR_BLACK, curses.COLOR_YELLOW)
    curses.init_pair(C_OK, curses.COLOR_GREEN, bg)
    curses.init_pair(C_ERR, curses.COLOR_WHITE, curses.COLOR_RED)
    curses.init_pair(C_DEFAULT, curses.COLOR_GREEN, bg)
    curses.init_pair(C_KEY, curses.COLOR_BLACK, curses.COLOR_WHITE)


def cp(n, fallback=0):
    return curses.color_pair(n) if colors_enabled() else fallback


def char_width(ch):
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in "WF" else 1


def clean(s):
    return "".join(" " if ch == "\t" else ("?" if ord(ch) < 32 else ch) for ch in s)


def draw_segments(win, y, x, segments, width):
    """Draw [(text, attr)] starting at (y, x) within `width` columns,
    truncating with an ellipsis. Returns the column after the last char."""
    total = sum(char_width(c) for t, _ in segments for c in t)
    limit = width if total <= width else width - 1
    col = 0
    for text, attr in segments:
        buf = []
        for ch in text:
            w = char_width(ch)
            if col + w > limit:
                break
            buf.append(ch)
            col += w
        if buf:
            try:
                win.addstr(y, x, "".join(buf), attr)
            except curses.error:
                pass
            x += sum(char_width(c) for c in buf)
        if col + 1 > limit and total > width:
            break
    if total > width and width > 0:
        try:
            win.addstr(y, x, "\u2026", segments[-1][1] if segments else 0)
        except curses.error:
            pass
        x += 1
    return x


def fill_line(win, y, attr, width):
    try:
        win.addstr(y, 0, " " * width, attr)
    except curses.error:
        pass


def progress_screen(stdscr, title):
    """Return a callback that draws a centred progress bar."""
    last = [-1]

    def cb(frac):
        pct = int(frac * 100)
        if pct == last[0]:
            return
        last[0] = pct
        h, w = stdscr.getmaxyx()
        stdscr.erase()
        bw = max(10, min(50, w - 20))
        filled = int(bw * frac)
        draw_segments(stdscr, h // 2 - 1, 2, [(title, curses.A_BOLD)], w - 4)
        draw_segments(stdscr, h // 2, 2, [("\u2588" * filled, cp(C_OK, curses.A_BOLD)),
                                         ("\u2591" * (bw - filled), curses.A_DIM),
                                         (f" {pct:3d}%", 0)], w - 4)
        stdscr.refresh()
    return cb


def pick_track(stdscr, source):
    """Let the user choose a subtitle track. Returns a Track or None."""
    tracks = source.tracks
    editable = [i for i, t in enumerate(tracks) if t.editable]
    dflt = source.current_default
    sel = tracks.index(dflt) if dflt and dflt.editable else editable[0]
    while True:
        stdscr.erase()
        h, w = stdscr.getmaxyx()
        fill_line(stdscr, 0, cp(C_HEADER, curses.A_REVERSE), w - 1)
        draw_segments(stdscr, 0, 1, [(f"srtsnip \u2014 {os.path.basename(source.path)}",
                                      cp(C_HEADER, curses.A_REVERSE) | curses.A_BOLD)], w - 2)
        draw_segments(stdscr, 2, 2, [("Choose a subtitle track to edit:", curses.A_BOLD)], w - 4)
        for row, t in enumerate(tracks):
            y = 4 + row
            if y >= h - 3:
                break
            is_sel = row == sel
            base = cp(C_SEL, curses.A_REVERSE) if is_sel else (0 if t.editable else curses.A_DIM)
            if is_sel:
                fill_line(stdscr, y, base, w - 1)
            segs = [(f" {'\u25b6' if is_sel else ' '} {t.number:>2}. ", base),
                    (f"{t.lang:<4}", base | curses.A_BOLD),
                    (f" {t.codec:<18}", base)]
            if t.default:
                segs.append(("\u2605 DEFAULT ", base | curses.A_BOLD if is_sel
                             else cp(C_DEFAULT) | curses.A_BOLD))
            if t.forced:
                segs.append(("[forced] ", base))
            if t.title:
                segs.append((f'"{clean(t.title)}" ', base))
            if not t.editable:
                segs.append(("(unsupported: not SubRip text)", base | curses.A_DIM))
            draw_segments(stdscr, y, 0, segs, w - 1)
        draw_segments(stdscr, h - 2, 2, [
            ("The track you edit will become the default subtitle track when saved.",
             curses.A_DIM)], w - 4)
        draw_segments(stdscr, h - 1, 2, [
            ("\u2191\u2193", curses.A_BOLD), (" choose   ", 0),
            ("Enter", curses.A_BOLD), (" edit   ", 0),
            ("q", curses.A_BOLD), (" quit", 0)], w - 4)
        stdscr.refresh()
        key = stdscr.get_wch()
        if key in (curses.KEY_UP, "k"):
            prev = [i for i in editable if i < sel]
            sel = prev[-1] if prev else sel
        elif key in (curses.KEY_DOWN, "j"):
            nxt = [i for i in editable if i > sel]
            sel = nxt[0] if nxt else sel
        elif key in ("\n", "\r", curses.KEY_ENTER):
            return tracks[sel]
        elif key in ("q", "\x1b"):
            return None


# ---------------------------------------------------------------------------
# Editor
# ---------------------------------------------------------------------------

class Editor:
    def __init__(self, stdscr, source, cues):
        self.scr = stdscr
        self.source = source
        self.cues = cues
        self.view = list(range(len(cues)))
        self.sel = 0
        self.top = 0
        self.undo = []
        self.change_id = 0
        self.saved_id = 0
        self.query = ""
        self.pattern = None
        self.searching = False
        self.msg = ("", 0)
        self.orig_default = getattr(source, "current_default", None)
        if source.skipped:
            self.set_msg(f"Warning: skipped {source.skipped} malformed block(s)", "err")

    # -- state helpers ------------------------------------------------------
    @property
    def dirty(self):
        return self.change_id != self.saved_id or self.source.pending_default

    def set_msg(self, text, kind="info"):
        attr = {"ok": cp(C_OK, curses.A_BOLD) | curses.A_BOLD,
                "err": cp(C_ERR, curses.A_REVERSE) | curses.A_BOLD}.get(kind, 0)
        self.msg = (text, attr)

    def current(self):
        return self.view[self.sel] if self.view else None

    def rebuild_view(self, keep=None):
        """Recompute the filtered view, trying to keep master index `keep` selected."""
        if self.pattern:
            self.view = [i for i, c in enumerate(self.cues) if self.pattern.search(c.text)]
        else:
            self.view = list(range(len(self.cues)))
        if keep is not None and self.view:
            # select `keep` if visible, else the next visible cue after it
            pos = next((p for p, m in enumerate(self.view) if m >= keep), len(self.view) - 1)
            self.sel = pos
        self.sel = max(0, min(self.sel, len(self.view) - 1))

    def set_query(self, q):
        keep = self.current()
        self.query = q
        self.pattern = re.compile(re.escape(q), re.IGNORECASE) if q else None
        self.rebuild_view(keep)

    # -- drawing --------------------------------------------------------------
    def body_height(self):
        return max(1, self.scr.getmaxyx()[0] - 3)

    def draw(self):
        scr = self.scr
        scr.erase()
        h, w = scr.getmaxyx()
        if h < 5 or w < 30:
            draw_segments(scr, 0, 0, [("Terminal too small", curses.A_BOLD)], w - 1)
            scr.refresh()
            return
        W = w - 1  # never write to the last column

        # header
        hattr = cp(C_HEADER, curses.A_REVERSE)
        fill_line(scr, 0, hattr, W)
        segs = [(f" {os.path.basename(self.source.path)} ", hattr | curses.A_BOLD),
                (f"\u00b7 {self.source.label()} \u00b7 {len(self.cues)} subtitles ", hattr)]
        if isinstance(self.source, MkvSource):
            t = self.source.track
            if self.source.pending_default:
                old = self.orig_default.lang if self.orig_default else "none"
                segs.append((f"\u00b7 default: {t.lang} \u2190 {old} (pending) ", hattr | curses.A_BOLD))
            else:
                segs.append(("\u00b7 \u2605 default ", hattr))
        if self.change_id != self.saved_id:
            segs.append(("[modified] ", hattr | curses.A_BOLD))
        draw_segments(scr, 0, 0, segs, W)

        # body
        bh = self.body_height()
        n = len(self.view)
        if self.sel < self.top:
            self.top = self.sel
        elif self.sel >= self.top + bh:
            self.top = self.sel - bh + 1
        self.top = max(0, min(self.top, max(0, n - bh)))
        iw = max(3, len(str(len(self.cues))))
        if not n:
            empty = "No subtitles match the search." if self.pattern else "No subtitles."
            draw_segments(scr, 2, 2, [(empty, curses.A_DIM)], W - 2)
        for row in range(min(bh, n - self.top)):
            p = self.top + row
            self.draw_row(1 + row, self.view[p], p == self.sel, iw, W)

        # status / search line
        y = h - 2
        if self.searching:
            draw_segments(scr, y, 0, [(" Search: ", curses.A_BOLD), (self.query, 0),
                                      ("\u2588", curses.A_BLINK),
                                      (f"   {n} match{'es' if n != 1 else ''}", curses.A_DIM)], W)
        elif self.msg[0]:
            draw_segments(scr, y, 0, [(f" {self.msg[0]} ", self.msg[1])], W)
        elif self.pattern:
            draw_segments(scr, y, 0, [(f' filter: "{self.query}" ', cp(C_INDEX) | curses.A_BOLD),
                                      (f"({n} matches)  Esc clears", curses.A_DIM)], W)

        # key hints
        kattr = cp(C_KEY, curses.A_REVERSE)
        hints = [("\u2191\u2193", "move"), ("b/e", "begin/end"), ("d", "delete"),
                 ("u", "undo"), ("s", "search"), ("w", "write"), ("q", "quit")]
        if self.searching:
            hints = [("type", "filter"), ("Enter", "keep"), ("Esc", "clear"), ("\u2191\u2193", "move")]
        segs = []
        for k, label in hints:
            segs += [(f" {k} ", kattr | curses.A_BOLD), (f" {label}  ", 0)]
        draw_segments(scr, h - 1, 0, segs, W)
        scr.refresh()

    def draw_row(self, y, m, selected, iw, W):
        cue = self.cues[m]
        if selected:
            base = cp(C_SEL, curses.A_REVERSE)
            fill_line(self.scr, y, base, W)
            iattr = tattr = base | curses.A_BOLD
            sep_attr = base
        else:
            base = 0
            iattr = cp(C_INDEX) | curses.A_BOLD
            tattr = cp(C_TIME)
            sep_attr = curses.A_DIM
        segs = [(f" {m + 1:>{iw}} ", iattr), (f"{cue.start} \u2192 {cue.end} ", tattr), (" ", base)]

        text = clean(cue.text)
        attrs = [base] * len(text)
        pos = 0
        for i, ln in enumerate(cue.lines):
            pos += len(clean(ln))
            if i < len(cue.lines) - 1:
                for k in range(pos, pos + len(SEP)):
                    attrs[k] = sep_attr
                pos += len(SEP)
        if self.pattern:
            for mt in self.pattern.finditer(text):
                for k in range(mt.start(), mt.end()):
                    attrs[k] = cp(C_MATCH, curses.A_REVERSE) | curses.A_BOLD
        start = 0
        for k in range(1, len(text) + 1):
            if k == len(text) or attrs[k] != attrs[start]:
                segs.append((text[start:k], attrs[start]))
                start = k
        draw_segments(self.scr, y, 0, segs, W)

    def draw_progress(self, label):
        last = [-1]

        def cb(frac):
            pct = int(frac * 100)
            if pct == last[0]:
                return
            last[0] = pct
            h, w = self.scr.getmaxyx()
            bw = max(10, min(40, w - 30))
            filled = int(bw * frac)
            fill_line(self.scr, h - 2, 0, w - 1)
            draw_segments(self.scr, h - 2, 0, [
                (f" {label} ", curses.A_BOLD), ("\u2588" * filled, cp(C_OK, curses.A_BOLD)),
                ("\u2591" * (bw - filled), curses.A_DIM), (f" {pct:3d}%", 0)], w - 1)
            self.scr.refresh()
        return cb

    # -- actions --------------------------------------------------------------
    def delete(self):
        m = self.current()
        if m is None:
            return
        cue = self.cues.pop(m)
        self.undo.append((m, cue))
        self.change_id += 1
        self.rebuild_view(keep=m)
        self.set_msg(f"Deleted #{m + 1}: {clean(cue.text)}")

    def undo_delete(self):
        if not self.undo:
            self.set_msg("Nothing to undo")
            return
        m, cue = self.undo.pop()
        self.cues.insert(m, cue)
        self.change_id += 1
        self.rebuild_view(keep=m)
        self.set_msg(f"Restored #{m + 1}: {clean(cue.text)}")

    def write(self):
        if not self.dirty:
            self.set_msg("No changes to write")
            return
        label = "Remuxing" if isinstance(self.source, MkvSource) else "Writing"
        self.msg = ("", 0)
        self.draw()
        cb = self.draw_progress(label)
        cb(0.0)
        t0 = time.monotonic()
        try:
            self.source.save(self.cues, cb)
        except SubError as e:
            self.set_msg(f"Write failed: {e} (original file unchanged)", "err")
            return
        except OSError as e:
            self.set_msg(f"Write failed: {e}", "err")
            return
        self.saved_id = self.change_id
        self.orig_default = getattr(self.source, "current_default", None)
        self.set_msg(f"Wrote {len(self.cues)} subtitles to "
                     f"{os.path.basename(self.source.path)} ({time.monotonic() - t0:.1f}s)", "ok")

    def confirm(self, question):
        h, w = self.scr.getmaxyx()
        fill_line(self.scr, h - 2, 0, w - 1)
        draw_segments(self.scr, h - 2, 0, [(f" {question} [y/N] ", cp(C_ERR, curses.A_REVERSE)
                                            | curses.A_BOLD)], w - 1)
        self.scr.refresh()
        key = self.scr.get_wch()
        return key in ("y", "Y")

    def move(self, delta):
        if self.view:
            self.sel = max(0, min(len(self.view) - 1, self.sel + delta))

    # -- main loop ------------------------------------------------------------
    def run(self):
        while True:
            self.draw()
            try:
                key = self.scr.get_wch()
            except curses.error:
                continue
            if key == curses.KEY_RESIZE:
                continue
            if not self.searching:
                self.msg = ("", 0)

            # keys common to both modes
            if key == curses.KEY_UP:
                self.move(-1)
            elif key == curses.KEY_DOWN:
                self.move(1)
            elif key == curses.KEY_PPAGE:
                self.move(-self.body_height())
            elif key == curses.KEY_NPAGE:
                self.move(self.body_height())
            elif key == curses.KEY_HOME:
                self.sel = 0
            elif key == curses.KEY_END:
                self.sel = max(0, len(self.view) - 1)
            elif self.searching:
                self.search_key(key)
            elif key == "q":
                if not self.dirty or self.confirm("Unsaved changes \u2014 quit anyway?"):
                    return
            elif key == "b":
                self.sel = 0
            elif key == "e":
                self.sel = max(0, len(self.view) - 1)
            elif key == "d":
                self.delete()
            elif key == "u":
                self.undo_delete()
            elif key in ("s", "/"):
                self.searching = True
                self.set_query(self.query)
            elif key == "w":
                self.write()
            elif key == "\x1b" and self.pattern:
                self.set_query("")

    def search_key(self, key):
        if key in ("\n", "\r", curses.KEY_ENTER):
            self.searching = False
            if not self.query:
                self.set_query("")
        elif key == "\x1b":
            self.searching = False
            self.set_query("")
        elif key in (curses.KEY_BACKSPACE, "\x7f", "\b"):
            self.set_query(self.query[:-1])
        elif key == "\x15":  # Ctrl-U clears the query
            self.set_query("")
        elif isinstance(key, str) and key.isprintable():
            self.set_query(self.query + key)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def app(stdscr, source, track_no):
    init_colors()
    if isinstance(source, MkvSource):
        if track_no is not None:
            track = source.tracks[track_no - 1]
        elif len(source.tracks) > 1:
            track = pick_track(stdscr, source)
            if track is None:
                return
        else:
            track = source.editable_tracks[0]
        source.track = track
        cues = source.load(progress_screen(stdscr, f"Extracting subtitle track {track.number} "
                                                   f"({track.lang}) from "
                                                   f"{os.path.basename(source.path)}\u2026"))
    else:
        cues = source.load()
    Editor(stdscr, source, cues).run()


def main():
    ap = argparse.ArgumentParser(description="Interactive SRT subtitle editor for .srt and .mkv files.")
    ap.add_argument("file", help=".srt file or .mkv with embedded subtitles")
    ap.add_argument("--track", type=int, metavar="N",
                    help="MKV: edit the Nth subtitle track (1-based) without prompting")
    args = ap.parse_args()

    if not os.path.isfile(args.file):
        sys.exit(f"srtsnip: no such file: {args.file}")
    locale.setlocale(locale.LC_ALL, "")
    os.environ.setdefault("ESCDELAY", "25")

    if os.path.splitext(args.file)[1].lower() in MKV_EXTS:
        check_tools()

    try:
        source = detect(args.file)
        if isinstance(source, MkvSource):
            if not source.editable_tracks:
                kinds = ", ".join(sorted({t.codec for t in source.tracks})) or "none"
                sys.exit(f"srtsnip: no editable (SubRip) subtitle tracks found "
                         f"(subtitle codecs present: {kinds})")
            if args.track is not None:
                if not 1 <= args.track <= len(source.tracks):
                    sys.exit(f"srtsnip: --track must be between 1 and {len(source.tracks)}")
                if not source.tracks[args.track - 1].editable:
                    sys.exit(f"srtsnip: track {args.track} is "
                             f"{source.tracks[args.track - 1].codec}, not SubRip text")
        curses.wrapper(app, source, args.track)
    except SubError as e:
        sys.exit(f"srtsnip: {e}")
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
