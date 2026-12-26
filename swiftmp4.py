import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import uuid
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox
import customtkinter as ctk

APP_NAME = "SwiftMP4"
VIDEO_EXT = ".mkv"

ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("blue")

BG = "#0f131a"
SURFACE = "#171d27"
SURFACE_2 = "#1f2735"
BORDER = "#2b3545"
TEXT = "#e9eef6"
MUTED = "#94a4ba"
ACCENT = "#3b82f6"
ACCENT_HOVER = "#2563eb"

STATUS_STYLE = {
    "Queued": ("#253248", "#a9bdd8"),
    "Converting": ("#1d3a5f", "#82b7ff"),
    "Done": ("#173b2d", "#65dfa5"),
    "Failed": ("#472228", "#ff929b"),
    "Cancelled": ("#3b3346", "#c9b7dc"),
}

MP4_VIDEO_CODECS = {"h264", "hevc", "av1", "mpeg4", "mjpeg", "vp9", "prores", "dnxhd"}
MP4_AUDIO_CODECS = {"aac", "mp3", "alac", "ac3", "eac3", "mp2", "flac"}
TEXT_SUB_CODECS = {"subrip", "srt", "ass", "ssa", "text", "mov_text", "webvtt",
                   "subviewer", "subviewer1", "microdvd", "jacosub", "sami",
                   "vplayer", "realtext", "pjs"}


def base_dir() -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS)
    return Path(__file__).resolve().parent


def bundled_binary(name: str) -> str:
    exe = f"{name}.exe" if os.name == "nt" else name
    candidate = base_dir() / exe
    if candidate.exists():
        return str(candidate)
    candidate2 = base_dir() / "ffmpeg" / exe
    if candidate2.exists():
        return str(candidate2)
    return exe


FFMPEG = bundled_binary("ffmpeg")
FFPROBE = bundled_binary("ffprobe")

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def popen_kwargs() -> dict:
    kw = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "stdin": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if os.name == "nt":
        kw["creationflags"] = CREATE_NO_WINDOW
    return kw


def probe_media(path: str) -> dict:
    info = {
        "duration": None,
        "video_index": None,
        "video_copy": True,
        "audio_codecs": [],
        "sub_indices": [],
        "dropped_subs": [],
        "warnings": [],
    }
    cmd = [FFPROBE, "-v", "error", "-show_streams", "-show_format", "-of", "json", path]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0)
        if p.returncode != 0:
            info["warnings"].append("Could not inspect streams with ffprobe; subtitles may be dropped.")
            return info
        data = json.loads(p.stdout)
    except Exception as e:
        info["warnings"].append(f"Could not inspect streams with ffprobe: {e}")
        return info

    fmt = data.get("format") or {}
    val = fmt.get("duration")
    if val and val != "N/A":
        try:
            info["duration"] = max(0.0, float(val))
        except ValueError:
            pass

    for st in data.get("streams") or []:
        ctype = st.get("codec_type")
        codec = (st.get("codec_name") or "").lower()
        idx = st.get("index")
        disp = st.get("disposition") or {}
        if ctype == "video" and info["video_index"] is None and not disp.get("attached_pic"):
            info["video_index"] = idx
            info["video_copy"] = codec in MP4_VIDEO_CODECS
        elif ctype == "audio":
            info["audio_codecs"].append(codec)
        elif ctype == "subtitle":
            if codec in TEXT_SUB_CODECS:
                info["sub_indices"].append(idx)
            else:
                info["dropped_subs"].append(codec or "unknown")

    if info["dropped_subs"]:
        codecs = ", ".join(sorted(set(info["dropped_subs"])))
        info["warnings"].append(
            f"Subtitles with codec(s) {codecs} cannot be kept in MP4 and were dropped.")
    return info


def probe_duration_seconds(path: str) -> float | None:
    return probe_media(path)["duration"]


def safe_output_path(src: Path, out_dir: Path) -> Path:
    base = out_dir / (src.stem + ".mp4")
    if not base.exists():
        return base
    i = 1
    while True:
        cand = out_dir / f"{src.stem} ({i}).mp4"
        if not cand.exists():
            return cand
        i += 1


def format_cmd(cmd: list[str]) -> str:
    return " ".join(cmd)


class ConversionError(Exception):
    pass


class Converter:
    TIME_RE = re.compile(r"time=(\d+):(\d+):(\d+(?:\.\d+)?)")

    def __init__(self, src: Path, out_dir: Path, progress_cb, log_cb):
        self.src = src
        self.out_dir = out_dir
        self.progress_cb = progress_cb
        self.log_cb = log_cb
        self.proc: subprocess.Popen | None = None
        self.cancelled = False
        self._lock = threading.Lock()
        self.partial: Path | None = None
        self.media: dict = {}
        self.warnings: list[str] = []
        self._last_stderr = ""

    def cancel(self):
        with self._lock:
            self.cancelled = True
            p = self.proc
        if p and p.poll() is None:
            try:
                p.terminate()
                try:
                    p.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    p.kill()
                    try:
                        p.wait(timeout=3)
                    except Exception:
                        pass
            except Exception:
                pass

    def _run_ffmpeg(self, cmd: list[str], duration: float | None, stage: str) -> int:
        self.log_cb(f"[{stage}] Running: {format_cmd(cmd)}")
        with self._lock:
            if self.cancelled:
                return -1
            self.proc = subprocess.Popen(cmd, **popen_kwargs())
        assert self.proc is not None
        stderr_lines: list[str] = []
        assert self.proc.stderr is not None
        for line in self.proc.stderr:
            stderr_lines.append(line)
            if len(stderr_lines) > 200:
                stderr_lines = stderr_lines[-200:]
            m = self.TIME_RE.search(line)
            if m and duration and duration > 0:
                h, mm, s = int(m.group(1)), int(m.group(2)), float(m.group(3))
                cur = h * 3600 + mm * 60 + s
                pct = max(0.0, min(99.5, (cur / duration) * 100.0))
                self.progress_cb(pct, stage)
            if self.cancelled:
                break
        rc = self.proc.wait()
        self._last_stderr = "".join(stderr_lines).strip()
        return rc

    def _tail_error(self) -> str:
        text = getattr(self, "_last_stderr", "") or ""
        lines = [l.strip() for l in text.splitlines() if l.strip()]
        if not lines:
            return "Unknown ffmpeg error."
        interesting = [l for l in lines if not l.startswith("frame=") and not l.startswith("size=")]
        pick = interesting[-4:] if interesting else lines[-2:]
        msg = " | ".join(pick)
        return msg[:800]

    def _stage_cmd(self, v_copy: bool, audio_mode: str, temp_out: Path) -> list[str]:
        cmd = [FFMPEG, "-y", "-i", str(self.src)]
        v_idx = self.media["video_index"]
        vmap = f"0:{v_idx}" if v_idx is not None else "0:v:0"
        cmd += ["-map", vmap, "-map", "0:a?"]
        for idx in self.media["sub_indices"]:
            cmd += ["-map", f"0:{idx}"]
        if v_copy:
            cmd += ["-c:v", "copy"]
        else:
            cmd += ["-c:v", "libx264", "-preset", "medium", "-crf", "23"]
        if audio_mode == "auto":
            codecs = self.media["audio_codecs"]
            if any(c not in MP4_AUDIO_CODECS for c in codecs):
                for i, codec in enumerate(codecs):
                    cmd += ["-c:a:" + str(i), "copy" if codec in MP4_AUDIO_CODECS else "aac"]
                cmd += ["-b:a", "192k"]
            else:
                cmd += ["-c:a", "copy"]
        else:
            cmd += ["-c:a", "aac", "-b:a", "192k"]
        if self.media["sub_indices"]:
            cmd += ["-c:s", "mov_text"]
        cmd += ["-movflags", "+faststart", str(temp_out)]
        return cmd

    def _build_stages(self, temp_out: Path) -> list[tuple[str, list[str]]]:
        video_copy = self.media["video_copy"]
        codecs = self.media["audio_codecs"]
        audio_copied = any(c in MP4_AUDIO_CODECS for c in codecs) if codecs else True
        stages = []
        name = ("Copy compatible streams, mov_text subtitles"
                if video_copy and audio_copied else
                "Convert incompatible streams, mov_text subtitles")
        stages.append((name, self._stage_cmd(video_copy, "auto", temp_out)))
        if audio_copied:
            stages.append(("Re-encode audio to AAC", self._stage_cmd(video_copy, "aac", temp_out)))
        if video_copy:
            stages.append(("Full re-encode H.264 + AAC", self._stage_cmd(False, "aac", temp_out)))
        total = len(stages)
        return [(f"Stage {i}/{total}: {label}", cmd) for i, (label, cmd) in enumerate(stages, 1)]

    def _finalize(self, temp_out: Path, final_out: Path) -> Path:
        if final_out.exists():
            raise ConversionError(f"Output already exists: {final_out.name}")
        try:
            try:
                os.link(temp_out, final_out)
            except OSError:
                fd = os.open(final_out, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                with os.fdopen(fd, "wb") as dst, open(temp_out, "rb") as src:
                    shutil.copyfileobj(src, dst, 1024 * 1024)
            try:
                temp_out.unlink()
            except OSError:
                pass
        except FileExistsError as e:
            raise ConversionError(f"Output already exists: {final_out.name}") from e
        except OSError as e:
            raise ConversionError(f"Failed to finalize output: {e}") from e
        self.partial = None
        return final_out

    def run(self) -> Path:
        self.media = probe_media(str(self.src))
        self.warnings.extend(self.media["warnings"])
        duration = self.media["duration"]
        out_dir = self.out_dir
        out_dir.mkdir(parents=True, exist_ok=True)
        final_out = safe_output_path(self.src, out_dir)
        temp_out = final_out.with_name(f".{final_out.stem}.swiftmp4.{uuid.uuid4().hex[:8]}.mp4")
        self.partial = temp_out
        stages = self._build_stages(temp_out)

        last_err = "Conversion failed."
        for name, cmd in stages:
            if self.cancelled:
                self._cleanup_partial()
                raise ConversionError("Cancelled by user.")
            self.progress_cb(0.0, name)
            if temp_out.exists():
                try:
                    temp_out.unlink()
                except Exception:
                    pass
            rc = self._run_ffmpeg(cmd, duration, name)
            if self.cancelled:
                self._cleanup_partial()
                raise ConversionError("Cancelled by user.")
            if rc == 0 and temp_out.exists() and temp_out.stat().st_size > 0:
                try:
                    out = self._finalize(temp_out, final_out)
                except ConversionError:
                    self._cleanup_partial()
                    raise
                self.progress_cb(100.0, "Done")
                return out
            else:
                last_err = self._tail_error() or f"{name} failed (exit code {rc})."
                self.log_cb(f"[{name}] Failed: {last_err}")
                self._cleanup_partial()

        self._cleanup_partial()
        raise ConversionError(last_err)

    def _cleanup_partial(self):
        p = self.partial
        if p and p.exists():
            try:
                p.unlink()
                self.log_cb(f"Deleted partial output: {p.name}")
            except Exception as e:
                self.log_cb(f"Warning: could not delete partial output {p}: {e}")


class FileCard:
    def __init__(self, app: "App", idx: int, path: Path):
        self.app = app
        self.idx = idx
        self.path = path
        self._status = None
        self._message = None
        self._pct = None
        self._showing_details = False

        self.root = ctk.CTkFrame(
            app.scroll_frame, fg_color=SURFACE, bg_color=BG, corner_radius=14,
            border_width=1, border_color=BORDER)
        self.root.pack(fill="x", padx=8, pady=(0, 8))
        self.root.grid_columnconfigure(0, weight=1)
        self.root.bind("<Button-1>", lambda e: self.app._select_card(self.idx))

        self.name = tk.Label(self.root, text=path.name, bg=SURFACE, fg=TEXT,
                             font=("Segoe UI", 10, "bold"), anchor="w", justify="left")
        self.name.grid(row=0, column=0, sticky="w", padx=(16, 8), pady=(12, 0))
        self.name.bind("<Button-1>", lambda e: self.app._select_card(self.idx))

        badge_bg, badge_fg = STATUS_STYLE["Queued"]
        self.badge = ctk.CTkLabel(self.root, text="Queued", font=app.fonts["badge"],
                                  corner_radius=8, padx=10, pady=3,
                                  fg_color=badge_bg, text_color=badge_fg)
        self.badge.grid(row=0, column=1, sticky="e", padx=(8, 0), pady=(12, 0))
        self.badge.bind("<Button-1>", lambda e: self.app._select_card(self.idx))

        self.action = ctk.CTkButton(
            self.root, text="Cancel", width=90, height=28, corner_radius=8,
            fg_color=SURFACE_2, hover_color=BORDER, text_color=TEXT,
            font=app.fonts["small_bold"], command=lambda: self.app.cancel_item(self.idx))
        self.action.grid(row=0, column=2, sticky="e", padx=(8, 16), pady=(12, 0))

        self.details = tk.Label(self.root, text="", bg=SURFACE, fg=MUTED,
                                font=("Segoe UI", 8), anchor="w", justify="left",
                                wraplength=app._detail_wraplength())
        self.details.bind("<Button-1>", lambda e: self.app._select_card(self.idx))

        self.bar = ctk.CTkProgressBar(self.root, height=6, corner_radius=3,
                                      fg_color=SURFACE_2, progress_color=ACCENT,
                                      bg_color=SURFACE)
        self.bar.set(0)
        self.bar.grid(row=2, column=0, columnspan=3, sticky="ew", padx=16, pady=(10, 12))

    def update(self, status: str, progress: float, message: str):
        if status != self._status:
            self._status = status
            bg, fg = STATUS_STYLE.get(status, STATUS_STYLE["Queued"])
            self.badge.configure(text=status, fg_color=bg, text_color=fg)
            label = "Remove" if status in ("Done", "Failed", "Cancelled") else "Cancel"
            if self.action.cget("text") != label:
                self.action.configure(text=label)
        pct = max(0.0, min(100.0, float(progress)))
        if self._pct is None or abs(pct - self._pct) > 0.05:
            self._pct = pct
            self.bar.set(pct / 100.0)
        if message != self._message:
            self._message = message
            if message:
                self.details.configure(text=message, wraplength=self.app._detail_wraplength())
                if not self._showing_details:
                    self.details.grid(row=1, column=0, columnspan=3, sticky="w",
                                      padx=16, pady=(6, 0))
                    self._showing_details = True
            elif self._showing_details:
                self.details.grid_forget()
                self._showing_details = False

    def resize_wrap(self):
        if self._showing_details:
            self.details.configure(wraplength=self.app._detail_wraplength())

    def destroy(self):
        self.root.destroy()


class App(ctk.CTk):
    def __init__(self):
        super().__init__()
        self.title(APP_NAME)
        self.geometry("1040x680")
        self.minsize(760, 500)
        self.configure(fg_color=BG)
        self.fonts = {
            "title": ctk.CTkFont(family="Segoe UI", size=24, weight="bold"),
            "subtitle": ctk.CTkFont(family="Segoe UI", size=12),
            "section": ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            "body": ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
            "small": ctk.CTkFont(family="Segoe UI", size=11),
            "small_bold": ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            "badge": ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            "empty": ctk.CTkFont(family="Segoe UI", size=19, weight="bold"),
            "primary": ctk.CTkFont(family="Segoe UI", size=14, weight="bold"),
        }
        self.cards: dict[int, FileCard] = {}
        self._selected: set[int] = set()
        self._resize_after = None

        self.items: list[dict] = []
        self.queue: queue.Queue = queue.Queue()
        self.worker_thread: threading.Thread | None = None
        self.running = False
        self.cancel_all_flag = False
        self.current_index: int | None = None
        self._state_lock = threading.Lock()
        self._closing = False
        self._poll_after_id = None

        self._build_ui()
        self._show_empty_if_needed()
        self.bind("<Configure>", self._on_configure)
        self._poll_queue()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _build_ui(self):
        bottom = ctk.CTkFrame(self, fg_color=SURFACE, bg_color=BG, corner_radius=16)
        bottom.pack(side="bottom", fill="x", padx=18, pady=(0, 18))

        head = ctk.CTkFrame(bottom, fg_color=SURFACE, bg_color=SURFACE)
        head.pack(fill="x", padx=18, pady=(14, 4))
        ctk.CTkLabel(head, text="Overall progress", font=self.fonts["section"],
                     text_color=TEXT, fg_color=SURFACE, anchor="w").pack(side="left")
        self.overall_pct = ctk.CTkLabel(head, text="0%", font=self.fonts["small_bold"],
                                        text_color=MUTED, fg_color=SURFACE, anchor="e")
        self.overall_pct.pack(side="right")
        self.overall_var = tk.DoubleVar(value=0.0)
        self.overall_bar = ctk.CTkProgressBar(bottom, height=8, corner_radius=4,
                                              fg_color=SURFACE_2, progress_color=ACCENT,
                                              bg_color=SURFACE, variable=self.overall_var)
        self.overall_bar.set(0.0)
        self.overall_bar.pack(fill="x", padx=18, pady=(0, 12))

        btn_row = ctk.CTkFrame(bottom, fg_color=SURFACE, bg_color=SURFACE)
        btn_row.pack(fill="x", padx=18, pady=(0, 14))
        self.status_label = ctk.CTkLabel(btn_row, text="Ready. FFmpeg: " + FFMPEG,
                                         font=self.fonts["small"], text_color=MUTED,
                                         fg_color=SURFACE, anchor="w", justify="left")
        self.status_label.pack(side="left", fill="x", expand=True, padx=(0, 12))
        self.start_btn = ctk.CTkButton(btn_row, text="Start Conversion", width=190, height=42,
                                       corner_radius=10, fg_color=ACCENT, hover_color=ACCENT_HOVER,
                                       text_color="#ffffff", font=self.fonts["primary"],
                                       command=self.start)
        self.start_btn.pack(side="right")
        self.cancel_all_btn = ctk.CTkButton(btn_row, text="Cancel All", width=120, height=42,
                                            corner_radius=10, fg_color=SURFACE_2, hover_color=BORDER,
                                            text_color=TEXT, font=self.fonts["small_bold"],
                                            state="disabled", command=self.cancel_all)
        self.cancel_all_btn.pack(side="right", padx=(0, 8))

        header = ctk.CTkFrame(self, fg_color=SURFACE, bg_color=BG, corner_radius=16, height=80)
        header.pack(side="top", fill="x", padx=18, pady=(18, 10))
        header.grid_propagate(False)
        header.grid_columnconfigure(0, weight=1)
        header.grid_rowconfigure(0, weight=1)

        title_box = ctk.CTkFrame(header, fg_color=SURFACE, bg_color=SURFACE)
        title_box.grid(row=0, column=0, sticky="w", padx=(20, 8), pady=10)
        ctk.CTkLabel(title_box, text=APP_NAME, font=self.fonts["title"],
                     text_color=TEXT, fg_color=SURFACE, anchor="w").pack(anchor="w")
        ctk.CTkLabel(title_box, text="Convert MKV to MP4 — lossless first, smart fallback",
                     font=self.fonts["subtitle"], text_color=MUTED,
                     fg_color=SURFACE, anchor="w").pack(anchor="w", pady=(2, 0))

        actions = ctk.CTkFrame(header, fg_color=SURFACE, bg_color=SURFACE)
        actions.grid(row=0, column=1, sticky="e", padx=(8, 16), pady=10)
        ctk.CTkButton(actions, text="Add File(s)", width=110, height=34, corner_radius=10,
                      fg_color=SURFACE_2, hover_color=BORDER, text_color=TEXT,
                      font=self.fonts["small_bold"], command=self.add_files).pack(side="left", padx=(0, 8))
        ctk.CTkButton(actions, text="Add Folder", width=110, height=34, corner_radius=10,
                      fg_color=SURFACE_2, hover_color=BORDER, text_color=TEXT,
                      font=self.fonts["small_bold"], command=self.add_folder).pack(side="left", padx=(0, 8))
        ctk.CTkButton(actions, text="Clear List", width=96, height=34, corner_radius=10,
                      fg_color=SURFACE_2, hover_color=BORDER, text_color=MUTED,
                      font=self.fonts["small_bold"], command=self.clear_list).pack(side="left")

        out_row = ctk.CTkFrame(self, fg_color=SURFACE, bg_color=BG, corner_radius=12, height=52)
        out_row.pack(side="top", fill="x", padx=18, pady=(0, 10))
        out_row.grid_propagate(False)
        out_row.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(out_row, text="Output folder", font=self.fonts["small_bold"],
                     text_color=MUTED, fg_color=SURFACE).grid(row=0, column=0, sticky="w", padx=(16, 10))
        self.out_var = tk.StringVar(value="(Same as source file)")
        self.out_entry = ctk.CTkEntry(out_row, textvariable=self.out_var, height=32,
                                      corner_radius=8, fg_color=SURFACE_2, border_color=BORDER,
                                      text_color=TEXT, font=self.fonts["small"])
        self.out_entry.grid(row=0, column=1, sticky="ew", padx=(0, 10))
        ctk.CTkButton(out_row, text="Browse...", width=92, height=32, corner_radius=8,
                      fg_color=SURFACE_2, hover_color=BORDER, text_color=TEXT,
                      font=self.fonts["small_bold"], command=self.choose_output).grid(row=0, column=2, padx=(0, 8))
        ctk.CTkButton(out_row, text="Use Source Folder", width=140, height=32, corner_radius=8,
                      fg_color=SURFACE_2, hover_color=BORDER, text_color=MUTED,
                      font=self.fonts["small_bold"], command=self.use_source_output).grid(row=0, column=3, padx=(0, 16))

        content = ctk.CTkFrame(self, fg_color=BG, bg_color=BG)
        content.pack(side="top", fill="both", expand=True, padx=18, pady=(0, 10))

        self.empty_area = ctk.CTkFrame(content, fg_color=SURFACE_2, bg_color=BG,
                                       corner_radius=18, border_width=1, border_color=BORDER)
        inner = ctk.CTkFrame(self.empty_area, fg_color=SURFACE_2, bg_color=SURFACE_2)
        inner.place(relx=0.5, rely=0.5, anchor="center")
        ctk.CTkLabel(inner, text="Add MKV files or a folder", font=self.fonts["empty"],
                     text_color=TEXT, fg_color=SURFACE_2).pack()
        ctk.CTkLabel(inner, text="Click here to choose files or a folder to convert",
                     font=self.fonts["subtitle"], text_color=MUTED,
                     fg_color=SURFACE_2).pack(pady=(8, 0))
        self._bind_empty_click(self.empty_area)

        self.scroll_frame = ctk.CTkScrollableFrame(content, fg_color=BG, bg_color=BG,
                                                   corner_radius=12,
                                                   scrollbar_button_color=BORDER,
                                                   scrollbar_fg_color="transparent")

    def _bind_empty_click(self, widget):
        widget.bind("<Button-1>", lambda e: self._empty_click())
        for child in widget.winfo_children():
            self._bind_empty_click(child)

    def _empty_click(self):
        choice = messagebox.askyesnocancel(
            APP_NAME, "Add individual MKV files (Yes) or a folder of MKV files (No)?")
        if choice is True:
            self.add_files()
        elif choice is False:
            self.add_folder()

    def _detail_wraplength(self) -> int:
        return max(280, self.winfo_width() - 100)

    def _on_configure(self, event):
        if event.widget is not self:
            return
        if self._resize_after is not None:
            try:
                self.after_cancel(self._resize_after)
            except Exception:
                pass
        self._resize_after = self.after(100, self._apply_resize)

    def _apply_resize(self):
        self._resize_after = None
        for card in self.cards.values():
            card.resize_wrap()

    def _show_empty_if_needed(self):
        if self.items:
            self.empty_area.pack_forget()
            self.scroll_frame.pack(fill="both", expand=True)
        else:
            self.scroll_frame.pack_forget()
            self.empty_area.pack(fill="both", expand=True)

    def add_files(self):
        paths = filedialog.askopenfilenames(
            title="Select MKV file(s)",
            filetypes=[("MKV files", "*.mkv"), ("All files", "*.*")]
        )
        self._add_paths([Path(p) for p in paths])

    def add_folder(self):
        folder = filedialog.askdirectory(title="Select folder containing MKV files")
        if not folder:
            return
        p = Path(folder)
        files = sorted([x for x in p.rglob("*") if x.is_file() and x.suffix.lower() == VIDEO_EXT])
        if not files:
            messagebox.showinfo(APP_NAME, "No MKV files found in the selected folder.")
            return
        self._add_paths(files)

    def _add_paths(self, paths: list[Path]):
        added = 0
        existing = {str(it["path"]).lower() for it in self.items}
        for p in paths:
            if p.suffix.lower() != VIDEO_EXT:
                continue
            key = str(p).lower()
            if key in existing:
                continue
            idx = len(self.items)
            item = {
                "path": p,
                "status": "Queued",
                "progress": 0.0,
                "message": "",
                "converter": None,
                "cancel_requested": False,
                "out_dir": None,
            }
            self.items.append(item)
            self.cards[idx] = FileCard(self, idx, p)
            existing.add(key)
            added += 1
        if added:
            self._show_empty_if_needed()
            self._update_overall()

    def clear_list(self):
        if self.running:
            messagebox.showwarning(APP_NAME, "Cannot clear the list while conversion is running.")
            return
        for card in self.cards.values():
            card.destroy()
        self.cards.clear()
        self.items.clear()
        self._selected.clear()
        self.overall_var.set(0.0)
        self.overall_pct.configure(text="0%")
        self.status_label.configure(text="List cleared.")
        self._show_empty_if_needed()

    def choose_output(self):
        folder = filedialog.askdirectory(title="Select output folder")
        if folder:
            self.out_var.set(folder)

    def use_source_output(self):
        self.out_var.set("(Same as source file)")

    def _resolve_out_dir(self, src: Path) -> Path:
        val = self.out_var.get().strip()
        if not val or val == "(Same as source file)":
            return src.parent
        return Path(val)

    def start(self):
        if self.running:
            return
        if not self.items:
            messagebox.showwarning(APP_NAME, "Add at least one MKV file first.")
            return
        ff = Path(FFMPEG)
        if not ff.exists() and not shutil.which(FFMPEG):
            messagebox.showerror(APP_NAME, f"FFmpeg not found.\n\nExpected bundled or on PATH: {FFMPEG}\n\nPlace ffmpeg.exe next to the app or install FFmpeg.")
            return
        val = self.out_var.get().strip()
        if val and val != "(Same as source file)":
            od = Path(val)
            try:
                od.mkdir(parents=True, exist_ok=True)
            except Exception as e:
                messagebox.showerror(APP_NAME, f"Cannot create/access output folder:\n{e}")
                return

        to_run = []
        for idx, it in enumerate(self.items):
            if it["status"] in ("Queued", "Failed", "Cancelled"):
                it["status"] = "Queued"
                it["progress"] = 0.0
                it["message"] = ""
                it["converter"] = None
                it["cancel_requested"] = False
                self._set_row(idx, "Queued", 0.0, "")
                to_run.append(idx)
        if not to_run:
            messagebox.showinfo(APP_NAME, "Nothing to convert. Add files or clear completed items.")
            return

        for idx in to_run:
            self.items[idx]["out_dir"] = self._resolve_out_dir(self.items[idx]["path"])

        self.running = True
        self.cancel_all_flag = False
        self.start_btn.configure(state="disabled")
        self.cancel_all_btn.configure(state="normal")
        self.status_label.configure(text="Converting...")
        self.worker_thread = threading.Thread(target=self._worker, args=(to_run,), daemon=True)
        self.worker_thread.start()

    def _worker(self, indices: list[int]):
        for idx in indices:
            if self.cancel_all_flag:
                break
            with self._state_lock:
                item = self.items[idx]
                if item["status"] in ("Cancelled", "Done", "Failed"):
                    continue
                item["status"] = "Claimed"
                item["cancel_requested"] = False
            src: Path = item["path"]
            out_dir = item["out_dir"]

            if not src.exists():
                self.queue.put(("status", idx, "Failed", 0.0, "Source file not found."))
                self.queue.put(("overall", None, None))
                continue

            def progress_cb(pct, stage, i=idx):
                self.queue.put(("progress", i, pct, stage))

            def log_cb(msg, i=idx):
                self.queue.put(("log", i, msg))

            converter = Converter(src, out_dir, progress_cb, log_cb)
            with self._state_lock:
                item["converter"] = converter
                cancel_now = item["cancel_requested"]
            if cancel_now:
                converter.cancel()
            self.queue.put(("status", idx, "Converting", 0.0, "Starting..."))
            self.queue.put(("current", idx))
            for warning in converter.warnings:
                self.queue.put(("log", idx, "Warning: " + warning))
            try:
                out = converter.run()
                msg = f"Saved: {out}"
                if converter.warnings:
                    msg += " | Warning: " + "; ".join(converter.warnings)
                self.queue.put(("status", idx, "Done", 100.0, msg))
            except ConversionError as e:
                msg = str(e)
                if "Cancelled" in msg:
                    self.queue.put(("status", idx, "Cancelled", 0.0, msg))
                else:
                    self.queue.put(("status", idx, "Failed", 0.0, msg))
            except Exception as e:
                self.queue.put(("status", idx, "Failed", 0.0, f"Unexpected error: {e}"))
            finally:
                with self._state_lock:
                    item["converter"] = None
                self.queue.put(("current", None))
                self.queue.put(("overall", None, None))

        self.queue.put(("finished", None, None))

    def _select_card(self, idx: int):
        self._selected = {idx}

    def cancel_item(self, idx: int):
        if idx < 0 or idx >= len(self.items):
            return
        with self._state_lock:
            status = self.items[idx]["status"]
        if status in ("Done", "Failed", "Cancelled"):
            self.remove_item(idx)
        else:
            self._cancel_indices([idx])

    def remove_item(self, idx: int):
        if self.running or idx < 0 or idx >= len(self.items):
            return
        card = self.cards.pop(idx, None)
        if card:
            card.destroy()
        self.items.pop(idx)
        self._selected.clear()
        old_cards = self.cards
        self.cards = {}
        for new_idx, c in enumerate(old_cards.values()):
            c.idx = new_idx
            self.cards[new_idx] = c
        self._show_empty_if_needed()
        self._update_overall()

    def _cancel_indices(self, selected: list[int]):
        changed = False
        for idx in selected:
            if idx < 0 or idx >= len(self.items):
                continue
            conv = None
            with self._state_lock:
                item = self.items[idx]
                status = item["status"]
                if status == "Queued":
                    item["status"] = "Cancelled"
                    self._set_row(idx, "Cancelled", 0.0, "Cancelled by user.")
                    changed = True
                elif status in ("Claimed", "Converting"):
                    item["cancel_requested"] = True
                    conv = item["converter"]
                    changed = True
            if conv:
                conv.cancel()
                self.status_label.configure(text="Cancelling selected file...")
        if changed:
            self._update_overall()

    def cancel_selected(self):
        self._cancel_indices(list(self._selected))

    def cancel_all(self):
        if not self.running:
            return
        self.cancel_all_flag = True
        convs = []
        with self._state_lock:
            for idx, item in enumerate(self.items):
                if item["status"] == "Queued":
                    item["status"] = "Cancelled"
                    self._set_row(idx, "Cancelled", 0.0, "Cancelled by user.")
                elif item["status"] in ("Claimed", "Converting"):
                    item["cancel_requested"] = True
                    if item["converter"]:
                        convs.append(item["converter"])
        for conv in convs:
            conv.cancel()
        self._update_overall()
        self.status_label.configure(text="Cancelling all...")

    def _set_row(self, idx: int, status: str, progress: float, message: str):
        if idx < 0 or idx >= len(self.items):
            return
        self.items[idx]["status"] = status
        self.items[idx]["progress"] = progress
        self.items[idx]["message"] = message
        card = self.cards.get(idx)
        if card:
            card.update(status, progress, message)

    def _poll_queue(self):
        try:
            while True:
                msg = self.queue.get_nowait()
                kind = msg[0]
                if kind == "status":
                    _, idx, status, progress, message = msg
                    self._set_row(idx, status, progress, message)
                elif kind == "progress":
                    _, idx, pct, stage = msg
                    self._set_row(idx, "Converting", pct, stage)
                elif kind == "log":
                    _, idx, text = msg
                    if self.items[idx]["status"] == "Converting":
                        self._set_row(idx, "Converting", self.items[idx]["progress"], text[:300])
                elif kind == "overall":
                    self._update_overall()
                    done = sum(1 for it in self.items if it["status"] in ("Done", "Failed", "Cancelled"))
                    self.status_label.configure(text=f"Progress: {done}/{len(self.items)} file(s)")
                elif kind == "current":
                    _, idx = msg
                    self.current_index = idx
                elif kind == "finished":
                    self.running = False
                    self.current_index = None
                    self.start_btn.configure(state="normal")
                    self.cancel_all_btn.configure(state="disabled")
                    self._update_overall()
                    self._summarize()
        except queue.Empty:
            pass
        self._poll_after_id = self.after(100, self._poll_queue)

    def _update_overall(self):
        if not self.items:
            self.overall_var.set(0.0)
            self.overall_pct.configure(text="0%")
            return
        done = sum(1 for it in self.items if it["status"] in ("Done", "Failed", "Cancelled"))
        pct = done / len(self.items)
        self.overall_var.set(pct)
        self.overall_pct.configure(text=f"{int(pct * 100)}%")

    def _summarize(self):
        total = len(self.items)
        done = sum(1 for it in self.items if it["status"] == "Done")
        failed = sum(1 for it in self.items if it["status"] == "Failed")
        cancelled = sum(1 for it in self.items if it["status"] == "Cancelled")
        self.status_label.configure(
            text=f"Finished. {done}/{total} succeeded, {failed} failed, {cancelled} cancelled.")

    def _destroy_app(self):
        if self._poll_after_id is not None:
            try:
                self.after_cancel(self._poll_after_id)
            except Exception:
                pass
            self._poll_after_id = None
        if self._resize_after is not None:
            try:
                self.after_cancel(self._resize_after)
            except Exception:
                pass
            self._resize_after = None
        self.destroy()

    def _on_close(self):
        if self._closing:
            return
        if self.running:
            if not messagebox.askyesno(APP_NAME, "A conversion is running. Cancel it and exit?"):
                return
            self._closing = True
            self.cancel_all()
            self.status_label.configure(text="Waiting for conversion cleanup...")
            self.after(50, self._wait_for_worker)
        else:
            self._destroy_app()

    def _wait_for_worker(self):
        if self.worker_thread and self.worker_thread.is_alive():
            self.after(50, self._wait_for_worker)
            return
        self._destroy_app()


def main():
    if os.name == "nt":
        try:
            from ctypes import windll
            windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            try:
                from ctypes import windll
                windll.user32.SetProcessDPIAware()
            except Exception:
                pass
    app = App()
    app.mainloop()


if __name__ == "__main__":
    main()
