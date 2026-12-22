#!/usr/bin/env python3
# Voice2Txt - Linux voice-to-text (GTK3 + X11 XInput2/XTest), port of the
# Windows WinForms build in ../Voice2Txt.cs.
#
# Hold the hotkey (default: F3) to talk, release -> DeepSeek ASR
# (POST https://api.deepseek.com/v1/tools/asr) transcribes, result is pasted
# into the focused window.  Config is shared with the Windows build:
#   API_KEY / HOTKEY / BASE_URL / AUTO_PASTE in
#   ${XDG_CONFIG_HOME:-~/.config}/Voice2Txt/config.txt
# API key priority: DEEPSEEK_API_KEY > VOICE_TO_TEXT_API_KEY > config file.
#
# Requirements: Python 3.8+, PyGObject (Gtk 3), X11 (XInput2 + XTest),
# parec (PulseAudio/PipeWire) or arecord (alsa-utils).

import array
import ctypes
import glob
import json
import math
import os
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import warnings
from ctypes import (
    CFUNCTYPE,
    POINTER,
    Structure,
    Union,
    byref,
    c_byte,
    c_char_p,
    c_int,
    c_long,
    c_ubyte,
    c_uint,
    c_ulong,
    c_void_p,
    cast,
    sizeof,
)
from datetime import datetime
from pathlib import Path

# GTK 3's StatusIcon is deprecated but still the only XEmbed tray API in
# Gtk 3; silence the runtime warning so terminal launches stay clean.
warnings.filterwarnings("ignore", category=DeprecationWarning)

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GdkPixbuf, GLib, Gtk  # noqa: E402

try:
    import dbus
    import dbus.service
    import dbus.mainloop.glib
except Exception:
    dbus = None

VERSION = "0.2.0"
DEFAULT_ENDPOINT = "https://api.deepseek.com/v1/tools/asr"

APP_DIR_NAME = "Voice2Txt"


def _config_dir():
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return Path(base) / APP_DIR_NAME


CONFIG_DIR = _config_dir()
CONFIG_PATH = CONFIG_DIR / "config.txt"
HISTORY_PATH = CONFIG_DIR / "history.jsonl"
LOG_PATH = CONFIG_DIR / "debug.log"
AUTOSTART_PATH = (
    Path(os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config"))
    / "autostart"
    / "voice2txt.desktop"
)
def _asset_path(name):
    if getattr(sys, "frozen", False):
        base = getattr(sys, "_MEIPASS", os.path.dirname(sys.executable))
        candidate = os.path.join(base, "assets", name)
        if os.path.exists(candidate):
            return candidate
    return os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "assets", name
    )


ASSET_ICON = _asset_path("fan_icon.png")
if not os.path.exists(ASSET_ICON):
    ASSET_ICON = _asset_path("icon_256.png")
ASSET_TRAY_ICON = _asset_path("fan_tray.png")
ASSET_TRAY_FRAMES_DIR = os.path.join(os.path.dirname(ASSET_TRAY_ICON), "fan_frames")


_fan_sensor_path = None


def read_fan_rpm():
    """Read the fan speed (RPM) from applesmc / hwmon sysfs; None if absent."""
    global _fan_sensor_path
    paths = []
    if _fan_sensor_path:
        paths = [_fan_sensor_path]
    else:
        paths = sorted(glob.glob("/sys/devices/platform/applesmc.*/fan*_input"))
        if not paths:
            paths = sorted(glob.glob("/sys/class/hwmon/hwmon*/fan*_input"))
    for path in paths:
        try:
            with open(path, "r") as f:
                value = int(f.read().strip())
            if not _fan_sensor_path and value >= 0:
                _fan_sensor_path = path
            return value
        except Exception:
            continue
    return None


def log(message):
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write("%s %s\n" % (stamp, message))
    except Exception:
        pass


# ----------------------------------------------------------------------
# Config / history / autostart
# ----------------------------------------------------------------------
class Config:
    def __init__(self):
        self.api_key = ""
        self.hotkey = "F3"
        self.base_url = ""
        self.auto_paste = True

    @property
    def endpoint(self):
        url = (self.base_url or "").strip()
        return url if url else DEFAULT_ENDPOINT

    @classmethod
    def load(cls):
        cfg = cls()
        values = {}
        try:
            if CONFIG_PATH.exists():
                for raw in CONFIG_PATH.read_text(encoding="utf-8", errors="replace").splitlines():
                    line = raw.strip()
                    if not line or line.startswith("#"):
                        continue
                    if "=" not in line:
                        continue
                    key, value = line.split("=", 1)
                    key = key.strip().upper()
                    if key:
                        values[key] = value.strip()
        except Exception as exc:
            log("config load failed: %s" % exc)

        key = (
            os.environ.get("DEEPSEEK_API_KEY")
            or os.environ.get("VOICE_TO_TEXT_API_KEY")
            or values.get("API_KEY")
            or values.get("DEEPSEEK_API_KEY")
            or ""
        )
        cfg.api_key = key.strip()
        if values.get("HOTKEY"):
            cfg.hotkey = values["HOTKEY"]
        if "BASE_URL" in values:
            cfg.base_url = values["BASE_URL"]
        if "AUTO_PASTE" in values:
            cfg.auto_paste = values["AUTO_PASTE"].strip().lower() in ("1", "true")
        return cfg

    def save(self):
        try:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            lines = [
                "# Voice2Txt local config. Keep this file private; it contains your API key.",
                "API_KEY=" + self.api_key,
                "HOTKEY=" + self.hotkey,
                "BASE_URL=" + self.base_url,
                "AUTO_PASTE=" + ("1" if self.auto_paste else "0"),
            ]
            CONFIG_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
            try:
                os.chmod(CONFIG_PATH, 0o600)
            except OSError:
                pass
        except Exception as exc:
            log("config save failed: %s" % exc)


def history_append(text):
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        row = {"time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "text": text}
        with open(HISTORY_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception as exc:
        log("history append failed: %s" % exc)


def history_load():
    rows = []
    try:
        if HISTORY_PATH.exists():
            for line in HISTORY_PATH.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    node = json.loads(line)
                    rows.append((str(node.get("time", "")), str(node.get("text", ""))))
                except Exception:
                    rows.append(("", line))
    except Exception as exc:
        log("history load failed: %s" % exc)
    rows.reverse()
    return rows


def get_autostart():
    return AUTOSTART_PATH.exists()


def set_autostart(enabled):
    try:
        if not enabled:
            if AUTOSTART_PATH.exists():
                AUTOSTART_PATH.unlink()
            return
        AUTOSTART_PATH.parent.mkdir(parents=True, exist_ok=True)
        def quote(s):
            return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'

        if getattr(sys, "frozen", False):
            exec_line = quote(sys.executable) + " --hidden"
        else:
            script = os.path.abspath(__file__)
            exec_line = quote(sys.executable or "python3") + " " + quote(script)
        lines = [
            "[Desktop Entry]",
            "Type=Application",
            "Name=Voice2Txt",
            "Comment=Hold hotkey to talk, release to paste",
            "Exec=" + exec_line,
            "Terminal=false",
            "X-GNOME-Autostart-enabled=true",
        ]
        icon_path = ASSET_ICON
        if getattr(sys, "frozen", False):
            candidate = os.path.join(
                os.path.expanduser("~"), ".local", "share", "icons", "hicolor",
                "256x256", "apps", "voice2txt.png",
            )
            icon_path = candidate if os.path.exists(candidate) else ""
        if icon_path and os.path.exists(icon_path):
            lines.append("Icon=" + quote(icon_path))
        AUTOSTART_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except Exception as exc:
        log("autostart failed: %s" % exc)


# ----------------------------------------------------------------------
# DeepSeek ASR client
# POST https://api.deepseek.com/v1/tools/asr
#   Authorization: Bearer <key>
#   multipart/form-data, field "file" = 16-bit PCM WAV (<= 120 s, <= 8 MiB)
#   response: {"request_id":"...","text":"...","duration_ms":3200}
# ----------------------------------------------------------------------
class AsrError(Exception):
    pass


def recognize_wav(wav_bytes, api_key, endpoint, timeout=180):
    api_key = (api_key or "").strip()
    if not api_key:
        raise AsrError("请先在设置中填入 DeepSeek API Key（或设置环境变量 DEEPSEEK_API_KEY）。")
    boundary = "----Voice2TxtBoundary" + uuid.uuid4().hex
    head = (
        "--%s\r\n"
        'Content-Disposition: form-data; name="file"; filename="audio.wav"\r\n'
        "Content-Type: audio/wav\r\n\r\n" % boundary
    ).encode("ascii")
    tail = ("\r\n--%s--\r\n" % boundary).encode("ascii")
    body = head + wav_bytes + tail
    req = urllib.request.Request(
        endpoint,
        data=body,
        method="POST",
        headers={
            "Authorization": "Bearer " + api_key,
            "Content-Type": "multipart/form-data; boundary=" + boundary,
            "User-Agent": "Voice2Txt/" + VERSION,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        raw = b""
        try:
            raw = exc.read()
        except Exception:
            pass
        message = None
        try:
            node = json.loads(raw.decode("utf-8", "replace"))
            err = node.get("error") if isinstance(node, dict) else None
            if isinstance(err, dict):
                message = err.get("message")
            elif isinstance(err, str):
                message = err
        except Exception:
            pass
        if not message:
            text = raw.decode("utf-8", "replace").strip()
            if text and not text.startswith("<"):
                message = " ".join(text.split())[:160]
            else:
                message = "HTTP %d" % exc.code
        if exc.code == 401:
            message += "（请核对 DeepSeek API Key；当前端点：%s）" % endpoint
        elif exc.code == 413:
            message += "（音频超过 8 MiB 上限）"
        elif exc.code == 429:
            message += "（并发请求超过上限，请稍后再试）"
        raise AsrError(message)
    except Exception as exc:
        raise AsrError(str(exc))
    try:
        node = json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        raise AsrError("识别接口返回了无法解析的内容")
    if not isinstance(node, dict):
        raise AsrError("识别接口返回了无法解析的内容")
    text = node.get("text")
    return (text or "").strip()


def fetch_balance_info(api_key, endpoint, timeout=15):
    """Query DeepSeek account balance: GET <origin>/user/balance."""
    api_key = (api_key or "").strip()
    if not api_key:
        raise AsrError("请先填写 DeepSeek API Key")
    parts = urllib.parse.urlsplit(endpoint)
    balance_url = "%s://%s/user/balance" % (parts.scheme, parts.netloc)
    req = urllib.request.Request(
        balance_url,
        method="GET",
        headers={
            "Authorization": "Bearer " + api_key,
            "Accept": "application/json",
            "User-Agent": "Voice2Txt/" + VERSION,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        raw = b""
        try:
            raw = exc.read()
        except Exception:
            pass
        message = None
        try:
            node = json.loads(raw.decode("utf-8", "replace"))
            err = node.get("error") if isinstance(node, dict) else None
            if isinstance(err, dict):
                message = err.get("message")
            elif isinstance(err, str):
                message = err
        except Exception:
            pass
        if not message:
            text = raw.decode("utf-8", "replace").strip()
            if text and not text.startswith("<"):
                message = " ".join(text.split())[:160]
            else:
                message = "HTTP %d" % exc.code
        if exc.code == 401:
            message += "（请核对 DeepSeek API Key）"
        raise AsrError(message)
    except Exception as exc:
        raise AsrError(str(exc))
    try:
        node = json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        raise AsrError("余额接口返回了无法解析的内容")
    if not isinstance(node, dict):
        raise AsrError("余额接口返回了无法解析的内容")
    infos = []
    raw_infos = node.get("balance_infos") or []
    if isinstance(raw_infos, list):
        for item in raw_infos:
            if not isinstance(item, dict):
                continue
            infos.append(
                {
                    "currency": str(item.get("currency", "")),
                    "total": str(item.get("total_balance", "")),
                    "granted": str(item.get("granted_balance", "")),
                    "topped": str(item.get("topped_up_balance", "")),
                }
            )
    return {"available": bool(node.get("is_available")), "infos": infos}


# ----------------------------------------------------------------------
# Audio helpers
# ----------------------------------------------------------------------
def wrap_wav(pcm, sample_rate=16000):
    header = (
        b"RIFF"
        + (36 + len(pcm)).to_bytes(4, "little")
        + b"WAVE"
        + b"fmt "
        + (16).to_bytes(4, "little")
        + (1).to_bytes(2, "little")  # PCM
        + (1).to_bytes(2, "little")  # mono
        + sample_rate.to_bytes(4, "little")
        + (sample_rate * 2).to_bytes(4, "little")
        + (2).to_bytes(2, "little")  # block align
        + (16).to_bytes(2, "little")  # bits per sample
        + b"data"
        + len(pcm).to_bytes(4, "little")
    )
    return header + pcm


def rms_s16le(data):
    n = len(data) // 2
    if n == 0:
        return 0
    samples = array.array("h")
    samples.frombytes(data[: n * 2])
    if sys.byteorder == "big":
        samples.byteswap()
    total = 0
    for s in samples:
        total += s * s
    return int(math.sqrt(total / float(n)))


class MicRecorder:
    """Reads 16 kHz mono s16le PCM from parec (preferred) or arecord."""

    CHUNK_BYTES = 3200  # 100 ms

    def __init__(self, on_data):
        self.on_data = on_data
        self.proc = None
        self.thread = None
        self.running = False

    @staticmethod
    def _command():
        parec = shutil.which("parec")
        if parec:
            return [
                parec,
                "--raw",
                "--format=s16le",
                "--rate=16000",
                "--channels=1",
                "--latency-msec=100",
            ]
        arecord = shutil.which("arecord")
        if arecord:
            return [arecord, "-q", "-f", "S16_LE", "-r", "16000", "-c", "1", "-t", "raw", "-D", "default"]
        raise RuntimeError("找不到 parec 或 arecord，请安装 PipeWire/PulseAudio 工具或 alsa-utils")

    def start(self):
        if self.running:
            return
        self.proc = subprocess.Popen(
            self._command(),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        )
        self.running = True
        self.thread = threading.Thread(target=self._read_loop, daemon=True)
        self.thread.start()

    def _read_loop(self):
        fd = self.proc.stdout.fileno()
        pending = b""
        try:
            while self.running:
                try:
                    data = os.read(fd, 8192)
                except OSError:
                    break
                if not data:
                    break
                pending += data
                while len(pending) >= self.CHUNK_BYTES:
                    chunk = pending[: self.CHUNK_BYTES]
                    pending = pending[self.CHUNK_BYTES :]
                    if self.running:
                        self.on_data(chunk)
            if self.running and len(pending) >= 2:
                self.on_data(pending[: (len(pending) // 2) * 2])
        except Exception as exc:
            log("mic read loop failed: %s" % exc)

    def stop(self):
        was_running = self.running
        self.running = False
        proc = self.proc
        self.proc = None
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass
            try:
                proc.wait(timeout=1.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            try:
                proc.stdout.close()
            except Exception:
                pass
        if was_running and self.thread is not None and self.thread is not threading.current_thread():
            self.thread.join(timeout=0.5)
        self.thread = None


# ----------------------------------------------------------------------
# Segmented "streaming" recognizer: DeepSeek ASR is one-shot per call, so
# cut on silence / length and show text as segments complete.
# ----------------------------------------------------------------------
class Recognizer:
    SAMPLE_RATE = 16000
    SPEECH_RMS = 200        # quiet-mic friendly
    SILENCE_FLUSH_MS = 500  # breath pauses trigger a cut
    MAX_SEGMENT_MS = 4500   # worst-case latency for live display
    MAX_SEGMENT_BYTES = SAMPLE_RATE * 2 * MAX_SEGMENT_MS // 1000

    def __init__(self, config, on_live, on_final, on_status, on_error):
        self.config = config
        self.on_live = on_live
        self.on_final = on_final
        self.on_status = on_status
        self.on_error = on_error
        self._lock = threading.Lock()
        self._session_id = 0
        self._recording = False
        self._mic = None
        self._seg_chunks = []
        self._seg_has_speech = False
        self._seg_silence_ms = 0
        self._seg_bytes = 0
        self._seg_peak_rms = 0
        self._results = []
        self._next_seg = 0
        self._in_flight = 0
        self._errors = 0
        self._finishing = False

    def start(self):
        sid = None
        with self._lock:
            self._session_id += 1
            sid = self._session_id
            self._seg_chunks = []
            self._seg_has_speech = False
            self._seg_silence_ms = 0
            self._seg_bytes = 0
            self._seg_peak_rms = 0
            self._results = []
            self._next_seg = 0
            self._in_flight = 0
            self._errors = 0
            self._finishing = False
            self._recording = True
        self.on_status("● 正在聆听…")
        mic = MicRecorder(lambda chunk: self._on_data(chunk, sid))
        try:
            mic.start()
        except Exception as exc:
            with self._lock:
                self._recording = False
            self.on_error("麦克风错误: %s" % exc)
            return False
        with self._lock:
            self._mic = mic
        self.on_status("● 说话中… 松开即结束并插入")
        return True

    def stop(self):
        with self._lock:
            if not self._recording:
                return
            self._recording = False
            mic = self._mic
            self._mic = None
            sid = self._session_id
        if mic is not None:
            mic.stop()
        final = None
        with self._lock:
            if sid != self._session_id:
                return
            self._flush_locked(sid)
            self._finishing = True
            if self._in_flight == 0:
                final = self._take_final_locked(sid)
        if final is not None:
            self.on_final(final[0], final[1])
        else:
            self.on_status("正在识别，稍候自动插入…")

    def _on_data(self, chunk, sid):
        with self._lock:
            if sid != self._session_id or not self._recording:
                return
            self._seg_chunks.append(chunk)
            self._seg_bytes += len(chunk)
            rms = rms_s16le(chunk)
            chunk_ms = int(len(chunk) / 2 * 1000 / self.SAMPLE_RATE)
            if rms >= self.SPEECH_RMS:
                self._seg_has_speech = True
                self._seg_silence_ms = 0
                if rms > self._seg_peak_rms:
                    self._seg_peak_rms = rms
            else:
                if self._seg_has_speech:
                    self._seg_silence_ms += chunk_ms
            silence_cut = self._seg_has_speech and self._seg_silence_ms >= self.SILENCE_FLUSH_MS
            length_cut = self._seg_bytes >= self.MAX_SEGMENT_BYTES
            if silence_cut or length_cut:
                self._flush_locked(sid)

    def _flush_locked(self, sid):
        if not self._seg_chunks:
            return
        if not self._seg_has_speech:
            self._seg_chunks = []
            self._seg_bytes = 0
            self._seg_silence_ms = 0
            self._seg_peak_rms = 0
            return
        pcm = b"".join(self._seg_chunks)
        peak = self._seg_peak_rms
        self._seg_chunks = []
        self._seg_bytes = 0
        self._seg_has_speech = False
        self._seg_silence_ms = 0
        self._seg_peak_rms = 0

        index = self._next_seg
        self._next_seg += 1
        while len(self._results) <= index:
            self._results.append("")
        self._in_flight += 1
        wav = wrap_wav(pcm, self.SAMPLE_RATE)
        log(
            "segment %d sent (%.1fs, peakRms=%d)"
            % (index, len(pcm) / 2.0 / self.SAMPLE_RATE, peak)
        )
        threading.Thread(
            target=self._recognize_segment, args=(index, wav, sid), daemon=True
        ).start()

    def _recognize_segment(self, index, wav, sid):
        text = ""
        try:
            text = recognize_wav(wav, self.config.api_key, self.config.endpoint)
        except Exception as exc:
            log("segment %d failed: %s" % (index, exc))
            with self._lock:
                if sid == self._session_id:
                    self._errors += 1
        final = None
        live = None
        with self._lock:
            if sid != self._session_id:
                return
            while len(self._results) <= index:
                self._results.append("")
            self._results[index] = text
            self._in_flight -= 1
            if self._finishing:
                if self._in_flight == 0:
                    final = self._take_final_locked(sid)
            else:
                live = "".join(self._results)
        if live is not None:
            self.on_live(live)
        if final is not None:
            self.on_final(final[0], final[1])

    def _take_final_locked(self, sid):
        if sid != self._session_id or not self._finishing or self._in_flight > 0:
            return None
        full = "".join(self._results)
        errors = self._errors
        self._results = []
        self._next_seg = 0
        self._errors = 0
        self._finishing = False
        return full, errors


# ----------------------------------------------------------------------
# Hotkey parsing + matching
# ----------------------------------------------------------------------
MOD_ORDER = ["ctrl", "shift", "alt", "win"]
MOD_NAMES = {"ctrl": "Ctrl", "shift": "Shift", "alt": "Alt", "win": "Win"}
MOD_ALIASES = {
    "CTRL": "ctrl",
    "CONTROL": "ctrl",
    "SHIFT": "shift",
    "ALT": "alt",
    "WIN": "win",
    "SUPER": "win",
    "META": "win",
}
MOD_KEYSYMS = {
    "ctrl": ["Control_L", "Control_R"],
    "shift": ["Shift_L", "Shift_R"],
    "alt": ["Alt_L", "Alt_R"],
    "win": ["Super_L", "Super_R"],
}
KEY_ALIASES = {
    "SPACE": "space",
    "ENTER": "Return",
    "RETURN": "Return",
    "TAB": "Tab",
    "ESC": "Escape",
    "ESCAPE": "Escape",
    "BACKSPACE": "BackSpace",
    "DELETE": "Delete",
    "HOME": "Home",
    "END": "End",
    "LEFT": "Left",
    "RIGHT": "Right",
    "UP": "Up",
    "DOWN": "Down",
    "PAGEUP": "Prior",
    "PAGEDOWN": "Next",
    "INSERT": "Insert",
    "PAUSE": "Pause",
    "PRINT": "Print",
    "MENU": "Menu",
}
KEY_DISPLAY = {
    "space": "Space",
    "Return": "Enter",
    "Tab": "Tab",
    "Escape": "Esc",
    "BackSpace": "BackSpace",
    "Delete": "Delete",
    "Home": "Home",
    "End": "End",
    "Left": "Left",
    "Right": "Right",
    "Up": "Up",
    "Down": "Down",
    "Insert": "Insert",
    "Pause": "Pause",
    "Print": "Print",
    "Menu": "Menu",
}
KEY_MODS = {
    "Control_L": "ctrl",
    "Control_R": "ctrl",
    "Shift_L": "shift",
    "Shift_R": "shift",
    "Alt_L": "alt",
    "Alt_R": "alt",
    "Super_L": "win",
    "Super_R": "win",
    "Meta_L": "win",
    "Meta_R": "win",
}


def keysym_for_token(x11, token):
    t = (token or "").strip()
    if not t:
        return 0
    up = t.upper()
    if up in KEY_ALIASES:
        return x11.string_to_keysym(KEY_ALIASES[up])
    if len(t) == 1 and t.isalnum():
        return x11.string_to_keysym(t.lower())
    for cand in (t, t.lower(), t.capitalize()):
        ks = x11.string_to_keysym(cand)
        if ks:
            return ks
    return 0


def token_from_key_name(name):
    if not name:
        return None
    low = name.lower()
    for ksym, display in KEY_DISPLAY.items():
        if ksym.lower() == low:
            return display
    if len(name) == 1:
        return name.upper() if name.isalpha() else name
    if name.startswith("F") and name[1:].isdigit():
        return name
    if name.startswith("KP_") and len(name) == 4:
        return name[3:]
    return name


def format_combo(mods, key_token):
    parts = [MOD_NAMES[m] for m in MOD_ORDER if m in mods]
    if key_token:
        parts.append(key_token)
    return "+".join(parts)


class HotkeyCombo:
    def __init__(self, mods, key_token):
        self.mods = list(mods)
        self.key_token = key_token
        self.key_codes = set()
        self.mod_codes = {}

    def resolve(self, x11):
        table = x11.mod_keycodes()
        for mod in self.mods:
            self.mod_codes[mod] = table.get(mod, set())
        if self.key_token:
            ks = keysym_for_token(x11, self.key_token)
            kc = int(x11.keysym_to_keycode(ks)) if ks else 0
            if kc:
                self.key_codes = {kc}
            else:
                log("hotkey: unknown key '%s'" % self.key_token)

    def matches(self, down):
        for mod in self.mods:
            codes = self.mod_codes.get(mod)
            if not codes or not (codes & down):
                return False
        if self.key_token is None:
            return bool(self.mods)
        return bool(self.key_codes & down)


class HotkeySet:
    def __init__(self, text):
        raw = (text or "").strip()
        self.display = raw if raw else "未设置"
        self.alternates = []
        for part in raw.split("|"):
            combo = self._parse_one(part)
            if combo is not None:
                self.alternates.append(combo)

    @staticmethod
    def _parse_one(text):
        mods = []
        key_token = None
        for raw in text.split("+"):
            p = raw.strip().upper()
            if not p:
                continue
            if p in MOD_ALIASES:
                mod = MOD_ALIASES[p]
                if mod not in mods:
                    mods.append(mod)
            else:
                key_token = raw.strip()
        if not mods and key_token is None:
            return None
        mods.sort(key=lambda m: MOD_ORDER.index(m))
        return HotkeyCombo(mods, key_token)

    def resolve(self, x11):
        for combo in self.alternates:
            combo.resolve(x11)

    def matches(self, down):
        for combo in self.alternates:
            if combo.matches(down):
                return True
        return False


def clear_xfce_shortcut_conflicts(x11, spec):
    """Remove XFCE global shortcut bindings for our bare hotkey keys.

    On MacBook keyboards F3 emits XF86LaunchA, which XFCE binds to
    `xfce4-screenshooter -f -c`. While the key is held for voice input, key
    auto-repeat makes XFCE spawn screenshooter repeatedly; each run takes a
    screenshot and claims the clipboard, clobbering the recognized text and
    breaking paste. Remove only the conflicting custom binding for the key.
    """
    exe = shutil.which("xfconf-query")
    if not exe:
        return
    for combo in spec.alternates:
        if not combo.key_token or combo.mods:
            continue
        ks = keysym_for_token(x11, combo.key_token)
        name = x11.keysym_to_name(ks) if ks else ""
        if not name:
            continue
        prop = "/commands/custom/" + name
        try:
            cur = subprocess.run(
                [exe, "-c", "xfce4-keyboard-shortcuts", "-p", prop, "-v"],
                capture_output=True,
                text=True,
                timeout=2,
            )
            if cur.returncode != 0:
                continue
            value = cur.stdout.strip()
            if not value:
                continue
            rem = subprocess.run(
                [exe, "-c", "xfce4-keyboard-shortcuts", "-p", prop, "-r"],
                capture_output=True,
                text=True,
                timeout=2,
            )
            if rem.returncode == 0:
                log("xfce: removed conflicting shortcut %s = %s" % (name, value))
            else:
                log(
                    "xfce: failed to remove shortcut %s: %s"
                    % (name, rem.stderr.strip())
                )
        except Exception as exc:
            log("xfce: shortcut check failed: %s" % exc)


# ----------------------------------------------------------------------
# X11 / XInput2 / XTest via ctypes
# ----------------------------------------------------------------------
GENERIC_EVENT = 35
PROPERTY_NOTIFY = 28
SELECTION_CLEAR = 29
SELECTION_REQUEST = 30
SELECTION_NOTIFY = 31
CLIENT_MESSAGE = 33
XI_RAW_KEY_PRESS = 13
XI_RAW_KEY_RELEASE = 14
PROPERTY_CHANGE_MASK = 1 << 22
XA_ATOM = 4
XA_CARDINAL = 6
XA_WINDOW = 33


class XIEventMask(Structure):
    _fields_ = [("deviceid", c_int), ("mask_len", c_int), ("mask", POINTER(c_ubyte))]


class XGenericEventCookie(Structure):
    _fields_ = [
        ("type", c_int),
        ("pad0", c_int),
        ("serial", c_ulong),
        ("send_event", c_int),
        ("pad1", c_int),
        ("display", c_void_p),
        ("extension", c_int),
        ("evtype", c_int),
        ("cookie", c_uint),
        ("pad2", c_int),
        ("data", c_void_p),
    ]


class XIRawEvent(Structure):
    _fields_ = [
        ("type", c_int),
        ("pad0", c_int),
        ("serial", c_ulong),
        ("send_event", c_int),
        ("pad1", c_int),
        ("display", c_void_p),
        ("extension", c_int),
        ("evtype", c_int),
        ("time", c_ulong),
        ("deviceid", c_int),
        ("sourceid", c_int),
        ("detail", c_int),
    ]


class XPropertyEvent(Structure):
    _fields_ = [
        ("type", c_int),
        ("pad0", c_int),
        ("serial", c_ulong),
        ("send_event", c_int),
        ("pad1", c_int),
        ("display", c_void_p),
        ("window", c_ulong),
        ("atom", c_ulong),
        ("time", c_ulong),
        ("state", c_int),
        ("pad2", c_int),
    ]


class XClientMessageEvent(Structure):
    _fields_ = [
        ("type", c_int),
        ("pad0", c_int),
        ("serial", c_ulong),
        ("send_event", c_int),
        ("pad1", c_int),
        ("display", c_void_p),
        ("window", c_ulong),
        ("message_type", c_ulong),
        ("format", c_int),
        ("pad2", c_int),
        ("data", c_long * 5),
    ]


class XSelectionRequestEvent(Structure):
    _fields_ = [
        ("type", c_int),
        ("pad0", c_int),
        ("serial", c_ulong),
        ("send_event", c_int),
        ("pad1", c_int),
        ("display", c_void_p),
        ("owner", c_ulong),
        ("requestor", c_ulong),
        ("selection", c_ulong),
        ("target", c_ulong),
        ("property", c_ulong),
        ("time", c_ulong),
    ]


class XSelectionEvent(Structure):
    _fields_ = [
        ("type", c_int),
        ("pad0", c_int),
        ("serial", c_ulong),
        ("send_event", c_int),
        ("pad1", c_int),
        ("display", c_void_p),
        ("requestor", c_ulong),
        ("selection", c_ulong),
        ("target", c_ulong),
        ("property", c_ulong),
        ("time", c_ulong),
    ]


class XResClientIdSpec(Structure):
    _fields_ = [("client", c_ulong), ("mask", c_ulong)]


class XResClientIdValue(Structure):
    _fields_ = [
        ("spec", c_ulong),
        ("type", c_ulong),
        ("length", c_ulong),
        ("value", POINTER(c_ubyte)),
    ]


class XSelectionClearEvent(Structure):
    _fields_ = [
        ("type", c_int),
        ("pad0", c_int),
        ("serial", c_ulong),
        ("send_event", c_int),
        ("pad1", c_int),
        ("display", c_void_p),
        ("window", c_ulong),
        ("atom", c_ulong),
        ("time", c_ulong),
    ]


class _XEventUnion(Union):
    _fields_ = [
        ("type", c_int),
        ("cookie", XGenericEventCookie),
        ("property", XPropertyEvent),
        ("client", XClientMessageEvent),
        ("selection_request", XSelectionRequestEvent),
        ("selection", XSelectionEvent),
        ("selection_clear", XSelectionClearEvent),
        ("pad", c_long * 24),
    ]


class XEvent(Structure):
    _fields_ = [("u", _XEventUnion)]


assert sizeof(XEvent) == 192, "unexpected XEvent size: %d" % sizeof(XEvent)
assert sizeof(XGenericEventCookie) == 56
assert sizeof(XClientMessageEvent) == 96
assert sizeof(XSelectionRequestEvent) == 80
assert sizeof(XSelectionEvent) == 72
assert sizeof(XSelectionClearEvent) == 56

XErrorHandler = CFUNCTYPE(c_int, c_void_p, c_void_p)


def _ignore_x_error(_display, _event):
    return 0


_X_ERROR_HANDLER = XErrorHandler(_ignore_x_error)


class X11:
    def __init__(self):
        self.xlib = ctypes.CDLL("libX11.so.6")
        self.xi = ctypes.CDLL("libXi.so.6")
        try:
            self.xtst = ctypes.CDLL("libXtst.so.6")
        except OSError:
            self.xtst = None
        self._setup_signatures()
        self.dpy = self.xlib.XOpenDisplay(None)
        if not self.dpy:
            raise RuntimeError(
                "无法打开 X11 显示（需要 X11 会话；Wayland 下请改用 Xorg 会话登录）"
            )
        self.root = self.xlib.XDefaultRootWindow(self.dpy)
        self._atoms = {}
        self._mod_keycodes = None
        self._raw_selected = False
        self._prop_selected = False
        self.last_raw_time = 0
        try:
            self.xlib.XSetErrorHandler(_X_ERROR_HANDLER)
        except Exception:
            pass
        try:
            self.xlib.XkbSetDetectableAutoRepeat(self.dpy, 1, None)
        except Exception:
            pass

    def _setup_signatures(self):
        X = self.xlib
        X.XOpenDisplay.restype = c_void_p
        X.XOpenDisplay.argtypes = [c_char_p]
        X.XDefaultRootWindow.restype = c_ulong
        X.XDefaultRootWindow.argtypes = [c_void_p]
        X.XCloseDisplay.argtypes = [c_void_p]
        X.XConnectionNumber.restype = c_int
        X.XConnectionNumber.argtypes = [c_void_p]
        X.XPending.restype = c_int
        X.XPending.argtypes = [c_void_p]
        X.XNextEvent.restype = c_int
        X.XNextEvent.argtypes = [c_void_p, POINTER(XEvent)]
        X.XGetEventData.restype = c_int
        X.XGetEventData.argtypes = [c_void_p, POINTER(XGenericEventCookie)]
        X.XFreeEventData.argtypes = [c_void_p, POINTER(XGenericEventCookie)]
        X.XSync.restype = c_int
        X.XSync.argtypes = [c_void_p, c_int]
        X.XFlush.restype = c_int
        X.XFlush.argtypes = [c_void_p]
        X.XStringToKeysym.restype = c_ulong
        X.XStringToKeysym.argtypes = [c_char_p]
        X.XKeysymToString.restype = c_void_p
        X.XKeysymToString.argtypes = [c_ulong]
        X.XKeysymToKeycode.restype = c_ubyte
        X.XKeysymToKeycode.argtypes = [c_void_p, c_ulong]
        X.XInternAtom.restype = c_ulong
        X.XInternAtom.argtypes = [c_void_p, c_char_p, c_int]
        X.XGetWindowProperty.restype = c_int
        X.XGetWindowProperty.argtypes = [
            c_void_p,
            c_ulong,
            c_ulong,
            c_long,
            c_long,
            c_int,
            c_ulong,
            POINTER(c_ulong),
            POINTER(c_int),
            POINTER(c_ulong),
            POINTER(c_ulong),
            POINTER(c_void_p),
        ]
        X.XFree.restype = c_int
        X.XFree.argtypes = [c_void_p]
        X.XGetInputFocus.restype = c_int
        X.XGetInputFocus.argtypes = [c_void_p, POINTER(c_ulong), POINTER(c_int)]
        X.XSelectInput.restype = c_int
        X.XSelectInput.argtypes = [c_void_p, c_ulong, c_long]
        X.XSendEvent.restype = c_int
        X.XSendEvent.argtypes = [c_void_p, c_ulong, c_int, c_long, POINTER(XEvent)]
        X.XkbSetDetectableAutoRepeat.restype = c_int
        X.XkbSetDetectableAutoRepeat.argtypes = [c_void_p, c_int, c_void_p]
        X.XSetErrorHandler.restype = c_void_p
        X.XSetErrorHandler.argtypes = [XErrorHandler]
        X.XQueryTree.restype = c_int
        X.XQueryTree.argtypes = [
            c_void_p,
            c_ulong,
            POINTER(c_ulong),
            POINTER(c_ulong),
            POINTER(POINTER(c_ulong)),
            POINTER(c_uint),
        ]
        X.XSetInputFocus.restype = c_int
        X.XSetInputFocus.argtypes = [c_void_p, c_ulong, c_int, c_ulong]
        X.XGetWindowAttributes.restype = c_int
        X.XGetWindowAttributes.argtypes = [c_void_p, c_ulong, c_void_p]

        self.xi.XISelectEvents.restype = c_int
        self.xi.XISelectEvents.argtypes = [
            c_void_p,
            c_ulong,
            POINTER(XIEventMask),
            c_int,
        ]
        if self.xtst is not None:
            self.xtst.XTestFakeKeyEvent.restype = c_int
            self.xtst.XTestFakeKeyEvent.argtypes = [c_void_p, c_uint, c_int, c_ulong]

    def atom(self, name):
        atom = self._atoms.get(name)
        if atom is None:
            atom = self.xlib.XInternAtom(self.dpy, name.encode("ascii"), 0)
            self._atoms[name] = atom
        return atom

    def string_to_keysym(self, name):
        return int(self.xlib.XStringToKeysym(name.encode("ascii")))

    def keysym_to_keycode(self, keysym):
        if not keysym:
            return 0
        return int(self.xlib.XKeysymToKeycode(self.dpy, keysym))

    def keysym_to_name(self, keysym):
        if not keysym:
            return ""
        ptr = self.xlib.XKeysymToString(keysym)
        if not ptr:
            return ""
        return ctypes.string_at(ptr).decode("ascii", "replace")

    def connection_number(self):
        return int(self.xlib.XConnectionNumber(self.dpy))

    def mod_keycodes(self):
        if self._mod_keycodes is None:
            table = {}
            for mod, names in MOD_KEYSYMS.items():
                codes = set()
                for name in names:
                    kc = self.keysym_to_keycode(self.string_to_keysym(name))
                    if kc:
                        codes.add(kc)
                table[mod] = codes
            self._mod_keycodes = table
        return self._mod_keycodes

    def select_raw_key_events(self):
        if self._raw_selected:
            return
        mask = (c_ubyte * 2)(0, 0)
        mask[XI_RAW_KEY_PRESS // 8] |= 1 << (XI_RAW_KEY_PRESS % 8)
        mask[XI_RAW_KEY_RELEASE // 8] |= 1 << (XI_RAW_KEY_RELEASE % 8)
        device_mask = XIEventMask(1, 2, mask)  # XIAllMasterDevices
        r = self.xi.XISelectEvents(self.dpy, self.root, byref(device_mask), 1)
        self.xlib.XSync(self.dpy, 0)
        if r != 0:
            raise RuntimeError("XISelectEvents 失败: %s" % r)
        self._raw_selected = True

    def select_active_window_events(self):
        if self._prop_selected:
            return
        self.xlib.XSelectInput(self.dpy, self.root, PROPERTY_CHANGE_MASK)
        self.xlib.XSync(self.dpy, 0)
        self._prop_selected = True

    def process_events(self, handler):
        ev = XEvent()
        while self.xlib.XPending(self.dpy) > 0:
            self.xlib.XNextEvent(self.dpy, byref(ev))
            cookie = ev.u.cookie
            if cookie.type == GENERIC_EVENT and cookie.extension != 0:
                if self.xlib.XGetEventData(self.dpy, byref(ev.u.cookie)):
                    try:
                        evtype = ev.u.cookie.evtype
                        if evtype in (XI_RAW_KEY_PRESS, XI_RAW_KEY_RELEASE):
                            raw = cast(ev.u.cookie.data, POINTER(XIRawEvent)).contents
                            self.last_raw_time = int(raw.time)
                            handler("raw", evtype, int(raw.detail))
                    finally:
                        self.xlib.XFreeEventData(self.dpy, byref(ev.u.cookie))
            elif cookie.type == PROPERTY_NOTIFY:
                atom = ev.u.property.atom
                if atom == self.atom("_NET_ACTIVE_WINDOW"):
                    handler("active", 0, 0)

    def get_input_focus(self):
        w = c_ulong(0)
        rev = c_int(0)
        self.xlib.XGetInputFocus(self.dpy, byref(w), byref(rev))
        return int(w.value)

    def get_active_window(self):
        xid = self._get_property_window(self.root, "_NET_ACTIVE_WINDOW")
        if xid:
            return xid
        w = c_ulong(0)
        rev = c_int(0)
        self.xlib.XGetInputFocus(self.dpy, byref(w), byref(rev))
        return int(w.value)

    def _get_property_window(self, window, name):
        atom = self.atom(name)
        actual_type = c_ulong(0)
        actual_format = c_int(0)
        nitems = c_ulong(0)
        bytes_after = c_ulong(0)
        prop = c_void_p()
        r = self.xlib.XGetWindowProperty(
            self.dpy,
            window,
            atom,
            0,
            1,
            0,
            XA_WINDOW,
            byref(actual_type),
            byref(actual_format),
            byref(nitems),
            byref(bytes_after),
            byref(prop),
        )
        if r != 0 or not prop.value:
            return 0
        try:
            if nitems.value < 1:
                return 0
            return int(cast(prop, POINTER(c_ulong))[0])
        finally:
            self.xlib.XFree(prop)

    def parent_window(self, xid):
        if not xid:
            return 0
        root = c_ulong(0)
        parent = c_ulong(0)
        children = POINTER(c_ulong)()
        nchildren = c_uint(0)
        r = self.xlib.XQueryTree(
            self.dpy,
            xid,
            byref(root),
            byref(parent),
            byref(children),
            byref(nchildren),
        )
        if children:
            self.xlib.XFree(children)
        if r == 0:
            return 0
        return int(parent.value)

    def is_window_ancestor(self, ancestor, window):
        if not ancestor or not window:
            return False
        w = window
        for _ in range(64):
            if w == ancestor:
                return True
            if not w or w == self.root:
                return False
            parent = self.parent_window(w)
            if not parent or parent == w:
                return False
            w = parent
        return False

    def focus_belongs_to(self, target):
        if not target:
            return False
        focus = self.get_input_focus()
        if focus in (0, 1):  # None or PointerRoot
            return False
        return self.is_window_ancestor(target, focus)

    def set_input_focus(self, xid, timestamp=0):
        if not xid:
            return
        # RevertToParent = 2
        self.xlib.XSetInputFocus(self.dpy, xid, 2, timestamp)
        self.xlib.XSync(self.dpy, 0)

    def window_exists(self, xid):
        if not xid:
            return False
        buf = (c_byte * 256)()
        r = self.xlib.XGetWindowAttributes(self.dpy, xid, cast(buf, c_void_p))
        self.xlib.XSync(self.dpy, 0)
        return r != 0

    def _get_property_cardinal(self, window, name):
        atom = self.atom(name)
        actual_type = c_ulong(0)
        actual_format = c_int(0)
        nitems = c_ulong(0)
        bytes_after = c_ulong(0)
        prop = c_void_p()
        r = self.xlib.XGetWindowProperty(
            self.dpy,
            window,
            atom,
            0,
            1,
            0,
            0,  # AnyPropertyType
            byref(actual_type),
            byref(actual_format),
            byref(nitems),
            byref(bytes_after),
            byref(prop),
        )
        if r != 0 or not prop.value:
            return 0
        try:
            if nitems.value < 1 or actual_format.value != 32:
                return 0
            return int(cast(prop, POINTER(c_ulong))[0])
        finally:
            self.xlib.XFree(prop)

    def window_pid(self, xid):
        w = xid
        for _ in range(32):
            if not w or w == self.root:
                break
            pid = self._get_property_cardinal(w, "_NET_WM_PID")
            if pid:
                return pid
            w = self.parent_window(w)
        return 0

    def activate_window(self, xid, timestamp=0):
        if not xid:
            return
        ev = XEvent()
        c = ev.u.client
        c.type = CLIENT_MESSAGE
        c.serial = 0
        c.send_event = 1
        c.display = self.dpy
        c.window = xid
        c.message_type = self.atom("_NET_ACTIVE_WINDOW")
        c.format = 32
        for i in range(5):
            c.data[i] = 0
        c.data[0] = 2  # source indication: pager
        c.data[1] = int(timestamp or 0)
        mask = (1 << 20) | (1 << 19)  # SubstructureRedirect | SubstructureNotify
        self.xlib.XSendEvent(self.dpy, self.root, 0, mask, byref(ev))
        self.xlib.XSync(self.dpy, 0)

    def send_keysym_event(self, keysym_name, down):
        if self.xtst is None:
            log("paste: libXtst missing")
            return False
        keycode = self.keysym_to_keycode(self.string_to_keysym(keysym_name))
        if not keycode:
            log("paste: keycode lookup failed for %s" % keysym_name)
            return False
        self.xtst.XTestFakeKeyEvent(self.dpy, keycode, 1 if down else 0, 0)
        self.xlib.XFlush(self.dpy)
        return True

    def close(self):
        if self.dpy:
            try:
                self.xlib.XCloseDisplay(self.dpy)
            except Exception:
                pass
            self.dpy = None


class ClipboardOwner:
    """Owns the X11 CLIPBOARD selection on a dedicated connection/thread.

    Serving clipboard requests on its own X connection keeps paste working
    even while the GTK main loop is busy, and every request is reported so
    the app can verify that a paste keystroke actually reached the target
    application instead of guessing by timing.
    """

    TEXT_TARGETS = (
        "UTF8_STRING",
        "TEXT",
        "text/plain;charset=utf-8",
        "text/plain;charset=UTF-8",
        "text/plain",
        "STRING",
    )
    ATOM_NAMES = (
        "CLIPBOARD",
        "TARGETS",
        "UTF8_STRING",
        "TEXT",
        "STRING",
        "text/plain;charset=utf-8",
        "text/plain;charset=UTF-8",
        "text/plain",
        "_NET_WM_PID",
    )

    def __init__(self, on_request=None):
        self._on_request = on_request
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._pending = None
        self._seq = 0
        self._done_seq = 0
        self._owner_ok = False
        self._text = b""
        self._stop = False
        self._ready = threading.Event()
        self._error = None
        self._pipe_r, self._pipe_w = os.pipe()
        self._thread = threading.Thread(
            target=self._run, name="v2t-clipboard", daemon=True
        )
        self._thread.start()
        if not self._ready.wait(3.0):
            raise RuntimeError("clipboard thread did not start")
        if self._error is not None:
            raise RuntimeError(str(self._error))

    def _run(self):
        xlib = ctypes.CDLL("libX11.so.6")
        try:
            self._setup(xlib)
            self._ready.set()
            self._loop()
        except Exception as exc:
            self._error = exc
            self._ready.set()
        finally:
            dpy = getattr(self, "_dpy", None)
            if dpy:
                try:
                    xlib.XCloseDisplay(dpy)
                except Exception:
                    pass
            self._ready.set()

    def _setup(self, xlib):
        X = xlib
        X.XOpenDisplay.restype = c_void_p
        X.XOpenDisplay.argtypes = [c_char_p]
        X.XCloseDisplay.argtypes = [c_void_p]
        X.XDefaultRootWindow.restype = c_ulong
        X.XDefaultRootWindow.argtypes = [c_void_p]
        X.XCreateSimpleWindow.restype = c_ulong
        X.XCreateSimpleWindow.argtypes = [
            c_void_p,
            c_ulong,
            c_int,
            c_int,
            c_uint,
            c_uint,
            c_uint,
            c_ulong,
            c_ulong,
        ]
        X.XInternAtom.restype = c_ulong
        X.XInternAtom.argtypes = [c_void_p, c_char_p, c_int]
        X.XGetAtomName.restype = c_void_p
        X.XGetAtomName.argtypes = [c_void_p, c_ulong]
        X.XSetSelectionOwner.restype = c_int
        X.XSetSelectionOwner.argtypes = [c_void_p, c_ulong, c_ulong, c_ulong]
        X.XGetSelectionOwner.restype = c_ulong
        X.XGetSelectionOwner.argtypes = [c_void_p, c_ulong]
        X.XChangeProperty.restype = c_int
        X.XChangeProperty.argtypes = [
            c_void_p,
            c_ulong,
            c_ulong,
            c_ulong,
            c_int,
            c_int,
            c_void_p,
            c_int,
        ]
        X.XSendEvent.restype = c_int
        X.XSendEvent.argtypes = [c_void_p, c_ulong, c_int, c_long, POINTER(XEvent)]
        X.XFlush.restype = c_int
        X.XFlush.argtypes = [c_void_p]
        X.XSync.restype = c_int
        X.XSync.argtypes = [c_void_p, c_int]
        X.XPending.restype = c_int
        X.XPending.argtypes = [c_void_p]
        X.XNextEvent.restype = c_int
        X.XNextEvent.argtypes = [c_void_p, POINTER(XEvent)]
        X.XConnectionNumber.restype = c_int
        X.XConnectionNumber.argtypes = [c_void_p]
        X.XFree.restype = c_int
        X.XFree.argtypes = [c_void_p]
        X.XQueryTree.restype = c_int
        X.XQueryTree.argtypes = [
            c_void_p,
            c_ulong,
            POINTER(c_ulong),
            POINTER(c_ulong),
            POINTER(POINTER(c_ulong)),
            POINTER(c_uint),
        ]
        X.XGetWindowProperty.restype = c_int
        X.XGetWindowProperty.argtypes = [
            c_void_p,
            c_ulong,
            c_ulong,
            c_long,
            c_long,
            c_int,
            c_ulong,
            POINTER(c_ulong),
            POINTER(c_int),
            POINTER(c_ulong),
            POINTER(c_ulong),
            POINTER(c_void_p),
        ]
        X.XSetErrorHandler.restype = c_void_p
        X.XSetErrorHandler.argtypes = [XErrorHandler]
        try:
            X.XSetErrorHandler(_X_ERROR_HANDLER)
        except Exception:
            pass

        dpy = X.XOpenDisplay(None)
        if not dpy:
            raise RuntimeError("无法打开 X11 显示")
        root = X.XDefaultRootWindow(dpy)
        win = X.XCreateSimpleWindow(dpy, root, 0, 0, 1, 1, 0, 0, 0)
        atoms = {}
        for name in self.ATOM_NAMES:
            atoms[name] = int(X.XInternAtom(dpy, name.encode("ascii"), 0))
        self._xlib = X
        self._dpy = dpy
        self._root = root
        self._win = int(win)
        self._atoms = atoms
        self._names = {v: k for k, v in atoms.items()}
        self._xres = None
        try:
            xres = ctypes.CDLL("libXRes.so.1")
            xres.XResQueryClientIds.restype = c_int
            xres.XResQueryClientIds.argtypes = [
                c_void_p,
                c_ulong,
                POINTER(XResClientIdSpec),
                POINTER(c_ulong),
                POINTER(POINTER(XResClientIdValue)),
            ]
            xres.XResClientIdsDestroy.restype = None
            xres.XResClientIdsDestroy.argtypes = [
                c_ulong,
                POINTER(XResClientIdValue),
            ]
            self._xres = xres
        except Exception:
            self._xres = None

    def _loop(self):
        X = self._xlib
        xfd = int(X.XConnectionNumber(self._dpy))
        while True:
            with self._lock:
                if self._stop:
                    break
            try:
                readable, _, _ = select.select([xfd, self._pipe_r], [], [], 0.5)
            except (InterruptedError, OSError):
                continue
            if self._pipe_r in readable:
                try:
                    os.read(self._pipe_r, 4096)
                except OSError:
                    pass
            self._flush_pending()
            while X.XPending(self._dpy) > 0:
                ev = XEvent()
                X.XNextEvent(self._dpy, byref(ev))
                etype = ev.u.type
                if etype == SELECTION_REQUEST:
                    self._serve(ev.u.selection_request)
                elif etype == SELECTION_CLEAR:
                    with self._lock:
                        was_owner = self._owner_ok
                        self._owner_ok = False
                    if was_owner:
                        log("clipboard: ownership lost")

    def _flush_pending(self):
        with self._lock:
            pending = self._pending
            self._pending = None
        if pending is None:
            return
        data, seq = pending
        self._text = data
        clip = self._atoms["CLIPBOARD"]
        self._xlib.XSetSelectionOwner(self._dpy, clip, self._win, 0)
        self._xlib.XSync(self._dpy, 0)
        owner = int(self._xlib.XGetSelectionOwner(self._dpy, clip))
        ok = owner == self._win
        with self._cond:
            self._owner_ok = ok
            self._done_seq = seq
            self._cond.notify_all()

    def set_text(self, text):
        data = (text or "").encode("utf-8")
        with self._cond:
            if self._stop:
                return False
            self._seq += 1
            seq = self._seq
            self._pending = (data, seq)
        try:
            os.write(self._pipe_w, b"x")
        except OSError:
            pass
        with self._cond:
            deadline = time.monotonic() + 1.0
            while self._done_seq < seq and not self._stop:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(remaining)
            return self._done_seq >= seq and self._owner_ok

    def owns(self):
        with self._lock:
            return self._owner_ok

    def text(self):
        with self._lock:
            return self._text.decode("utf-8", "replace")

    def _atom_name(self, atom):
        name = self._names.get(atom)
        if name is not None:
            return name
        ptr = self._xlib.XGetAtomName(self._dpy, atom)
        if not ptr:
            return ""
        try:
            name = ctypes.string_at(ptr).decode("ascii", "replace")
        finally:
            self._xlib.XFree(ptr)
        self._names[atom] = name
        return name

    def _get_cardinal(self, window, atom):
        actual_type = c_ulong(0)
        actual_format = c_int(0)
        nitems = c_ulong(0)
        bytes_after = c_ulong(0)
        prop = c_void_p()
        r = self._xlib.XGetWindowProperty(
            self._dpy,
            window,
            atom,
            0,
            1,
            0,
            0,
            byref(actual_type),
            byref(actual_format),
            byref(nitems),
            byref(bytes_after),
            byref(prop),
        )
        if r != 0 or not prop.value:
            return 0
        try:
            if nitems.value < 1 or actual_format.value != 32:
                return 0
            return int(cast(prop, POINTER(c_ulong))[0])
        finally:
            self._xlib.XFree(prop)

    def _res_pid(self, window):
        if self._xres is None:
            return 0
        try:
            spec = XResClientIdSpec(int(window), 2)  # XRES_CLIENT_ID_PID_MASK
            n = c_ulong(0)
            vals = POINTER(XResClientIdValue)()
            self._xres.XResQueryClientIds(
                self._dpy, 1, byref(spec), byref(n), byref(vals)
            )
            pid = 0
            if vals and n.value:
                for i in range(n.value):
                    val = vals[i]
                    if val.type == 2 and val.length >= 4 and val.value:
                        raw = bytes(bytearray(val.value[j] for j in range(4)))
                        pid = int.from_bytes(raw, "little")
                        break
                self._xres.XResClientIdsDestroy(n, vals)
            return pid
        except Exception:
            return 0

    def _pid_for_window(self, window):
        pid = self._res_pid(window)
        if pid:
            return pid
        pid_atom = self._atoms.get("_NET_WM_PID", 0)
        w = int(window)
        for _ in range(32):
            if not w or w == self._root:
                break
            if pid_atom:
                pid = self._get_cardinal(w, pid_atom)
                if pid:
                    return pid
            root = c_ulong(0)
            parent = c_ulong(0)
            children = POINTER(c_ulong)()
            nchildren = c_uint(0)
            r = self._xlib.XQueryTree(
                self._dpy,
                w,
                byref(root),
                byref(parent),
                byref(children),
                byref(nchildren),
            )
            if children:
                self._xlib.XFree(children)
            if r == 0 or not parent.value:
                break
            w = int(parent.value)
        return 0

    def _serve(self, ev):
        requestor = int(ev.requestor)
        selection = int(ev.selection)
        target = int(ev.target)
        prop = int(ev.property) or target
        ok = False
        clip = self._atoms["CLIPBOARD"]
        if selection == clip and requestor:
            try:
                if target == self._atoms["TARGETS"]:
                    names = ("TARGETS",) + self.TEXT_TARGETS
                    atoms = [self._atoms[n] for n in names]
                    arr = (c_long * len(atoms))(*atoms)
                    self._xlib.XChangeProperty(
                        self._dpy,
                        requestor,
                        prop,
                        XA_ATOM,
                        32,
                        0,
                        cast(arr, c_void_p),
                        len(atoms),
                    )
                    ok = True
                else:
                    name = self._atom_name(target)
                    if name in self.TEXT_TARGETS:
                        data = self._text
                        if name == "STRING":
                            data = data.decode("utf-8", "replace").encode(
                                "latin-1", "replace"
                            )
                        self._xlib.XChangeProperty(
                            self._dpy,
                            requestor,
                            prop,
                            target,
                            8,
                            0,
                            c_char_p(data),
                            len(data),
                        )
                        ok = True
            except Exception as exc:
                log("clipboard serve failed: %s" % exc)
                ok = False
        notify = XEvent()
        n = notify.u.selection
        n.type = SELECTION_NOTIFY
        n.send_event = 1
        n.display = self._dpy
        n.requestor = requestor
        n.selection = selection
        n.target = target
        n.property = prop if ok else 0
        n.time = int(ev.time)
        if requestor:
            self._xlib.XSendEvent(self._dpy, requestor, 0, 0, byref(notify))
        self._xlib.XFlush(self._dpy)
        if ok:
            pid = self._pid_for_window(requestor)
            info = {
                "pid": pid,
                "requestor": requestor,
                "target": self._atom_name(target),
                "ok": ok,
                "when": time.monotonic(),
            }
            cb = self._on_request
            if cb is not None:
                try:
                    cb(info)
                except Exception as exc:
                    log("clipboard callback failed: %s" % exc)

    def close(self):
        with self._lock:
            self._stop = True
        try:
            os.write(self._pipe_w, b"x")
        except OSError:
            pass
        if self._thread.is_alive():
            self._thread.join(timeout=1.0)
        for fd in (self._pipe_r, self._pipe_w):
            try:
                os.close(fd)
            except OSError:
                pass
        self._pipe_r = self._pipe_w = -1


class HotkeyMonitor:
    HOLD_MS = 250
    CAPTURE_TIMEOUT_S = 8

    def __init__(self, x11, on_press, on_release, on_active_change=None, on_tap=None):
        self.x11 = x11
        self.on_press = on_press
        self.on_release = on_release
        self.on_active_change = on_active_change
        self.on_tap = on_tap
        self.spec = HotkeySet("F3")
        self.down = set()
        self.combo_down = False
        self.talking = False
        self._hold_source = None
        self.capturing = False
        self._capture_cb = None
        self._capture_timeout_cb = None
        self._capture_timer = None
        self._capture_mods = set()
        try:
            self.keymap = Gdk.Keymap.get_for_display(Gdk.Display.get_default())
        except Exception:
            self.keymap = Gdk.Keymap.get_default()
        self.watch_id = None
        self.last_raw_time = 0

    def start(self):
        self.x11.select_raw_key_events()
        self.x11.select_active_window_events()
        fd = self.x11.connection_number()
        self.watch_id = GLib.io_add_watch(
            fd, GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR, self._on_io
        )

    def dispose(self):
        self.cancel_capture()
        self._cancel_hold()
        if self.watch_id is not None:
            try:
                GLib.source_remove(self.watch_id)
            except Exception:
                pass
            self.watch_id = None

    def set_hotkey(self, text):
        spec = HotkeySet(text)
        spec.resolve(self.x11)
        self.spec = spec
        self._cancel_hold()
        self.combo_down = False
        self.talking = False

    def _on_io(self, fd, condition):
        try:
            self.x11.process_events(self._handle_event)
        except Exception as exc:
            log("x11 event error: %s" % exc)
        return True

    def _handle_event(self, kind, evtype, keycode):
        if kind == "raw":
            self.last_raw_time = self.x11.last_raw_time
            if evtype == XI_RAW_KEY_PRESS:
                self._key_down(keycode)
            elif evtype == XI_RAW_KEY_RELEASE:
                self._key_up(keycode)
        elif kind == "active" and self.on_active_change is not None:
            try:
                self.on_active_change(self.x11.get_active_window())
            except Exception as exc:
                log("active window callback failed: %s" % exc)

    def _key_name(self, keycode):
        try:
            ok, entries, keyvals = self.keymap.get_entries_for_keycode(keycode)
            if keyvals:
                for kv in keyvals:
                    name = Gdk.keyval_name(kv)
                    if name:
                        return name
        except Exception:
            pass
        return None

    def _mods_down(self):
        mods = set()
        table = self.x11.mod_keycodes()
        for mod, codes in table.items():
            if codes & self.down:
                mods.add(mod)
        return mods

    def _key_down(self, keycode):
        if keycode in self.down:
            return  # auto-repeat / duplicate
        self.down.add(keycode)
        if self.capturing:
            name = self._key_name(keycode)
            mod = KEY_MODS.get(name or "")
            if mod:
                self._capture_mods.add(mod)
                return
            token = token_from_key_name(name)
            if token == "Esc":
                self._finish_capture(None)
                return
            if token:
                self._finish_capture(format_combo(self._mods_down(), token))
            return
        self._apply_combo_edge()

    def _key_up(self, keycode):
        if keycode not in self.down:
            return
        self.down.remove(keycode)
        if self.capturing:
            if not self.down and self._capture_mods:
                self._finish_capture(format_combo(self._capture_mods, None))
            return
        self._apply_combo_edge()

    def _apply_combo_edge(self):
        now = self.spec.matches(self.down)
        if now and not self.combo_down:
            self.combo_down = True
            if not self.talking:
                self._cancel_hold()
                self._hold_source = GLib.timeout_add(self.HOLD_MS, self._hold_fired)
        elif not now and self.combo_down:
            self.combo_down = False
            was_pending_hold = self._hold_source is not None
            self._cancel_hold()
            if self.talking:
                self.talking = False
                self.on_release()
            elif was_pending_hold and self.on_tap is not None:
                self.on_tap()

    def _hold_fired(self):
        self._hold_source = None
        if self.combo_down and not self.talking:
            self.talking = True
            self.on_press()
        return False

    def _cancel_hold(self):
        if self._hold_source is not None:
            try:
                GLib.source_remove(self._hold_source)
            except Exception:
                pass
            self._hold_source = None

    def begin_capture(self, on_captured, on_timeout):
        self.cancel_capture()
        self.capturing = True
        self._capture_cb = on_captured
        self._capture_timeout_cb = on_timeout
        self._capture_mods = set()
        self._capture_timer = GLib.timeout_add_seconds(
            self.CAPTURE_TIMEOUT_S, self._capture_timed_out
        )

    def cancel_capture(self):
        if self._capture_timer is not None:
            try:
                GLib.source_remove(self._capture_timer)
            except Exception:
                pass
            self._capture_timer = None
        self.capturing = False
        self._capture_cb = None
        self._capture_timeout_cb = None
        self._capture_mods = set()

    def _capture_timed_out(self):
        self._capture_timer = None
        cb = self._capture_timeout_cb
        self.capturing = False
        self._capture_cb = None
        self._capture_timeout_cb = None
        if cb is not None:
            cb()
        return False

    def _finish_capture(self, result):
        if self._capture_timer is not None:
            try:
                GLib.source_remove(self._capture_timer)
            except Exception:
                pass
            self._capture_timer = None
        self.capturing = False
        cb = self._capture_cb
        self._capture_cb = None
        self._capture_timeout_cb = None
        self._capture_mods = set()
        if cb is not None:
            cb(result)


# ----------------------------------------------------------------------
# Single instance: Unix socket, second launch asks the first to show
# ----------------------------------------------------------------------
class SingleInstance:
    def __init__(self):
        runtime = os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()
        self.path = os.path.join(runtime, "voice2txt.sock")
        self.server = None

    def acquire(self):
        if os.path.exists(self.path):
            try:
                client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                client.settimeout(0.5)
                client.connect(self.path)
                try:
                    client.sendall(b"show\n")
                finally:
                    client.close()
                return False
            except OSError:
                try:
                    os.unlink(self.path)
                except OSError:
                    pass
        try:
            self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.server.bind(self.path)
            self.server.listen(4)
            self.server.setblocking(False)
        except OSError as exc:
            log("single instance socket failed: %s" % exc)
            self.server = None
        return True

    def watch(self, on_show):
        if self.server is None:
            return

        def on_accept(fd, condition):
            try:
                conn, _ = self.server.accept()
                try:
                    conn.recv(64)
                except OSError:
                    pass
                finally:
                    conn.close()
            except OSError:
                pass
            on_show()
            return True

        GLib.io_add_watch(self.server.fileno(), GLib.IO_IN, on_accept)

    def close(self):
        if self.server is not None:
            try:
                self.server.close()
            except Exception:
                pass
            self.server = None
        try:
            os.unlink(self.path)
        except OSError:
            pass


# ----------------------------------------------------------------------
# GTK UI
# ----------------------------------------------------------------------
CSS_LIGHT = b"""
#v2t-main, #v2t-settings {
    background-color: #f5f7fa;
    color: #1f2933;
}
.v2t-status {
    background-color: #eaf2fd;
    color: #1e4e8c;
    border-radius: 8px;
    padding: 7px 12px;
    font-size: 13px;
}
.v2t-recording {
    background-color: #fdecec;
    color: #b3261e;
    border-radius: 8px;
    padding: 7px 12px;
    font-size: 13px;
    font-weight: 600;
}
textview.v2t-text, textview.v2t-text text {
    background-color: #ffffff;
    color: #1f2933;
    font-size: 15px;
}
button.v2t-primary {
    background-color: #1e88e5;
    background-image: none;
    color: #ffffff;
    border: none;
    border-radius: 8px;
    padding: 7px 16px;
    font-weight: 600;
}
button.v2t-primary:hover {
    background-color: #1976d2;
}
.v2t-card {
    background-color: #ffffff;
    border-width: 1px;
    border-style: solid;
    border-color: #e1e7ef;
    border-radius: 12px;
}
.v2t-title {
    font-size: 15px;
    font-weight: 600;
    color: #1f2933;
}
.v2t-label {
    font-size: 12px;
    font-weight: 600;
    color: #5f6a7a;
}
.v2t-muted {
    color: #6b7a90;
    font-size: 12px;
}
.v2t-error {
    color: #b3261e;
    font-size: 12px;
}
.v2t-amount {
    font-size: 28px;
    font-weight: 700;
    color: #1f2933;
}
.v2t-pill-ok {
    background-color: #e6f6ec;
    color: #1b7f3b;
    border-radius: 999px;
    padding: 2px 10px;
    font-size: 12px;
    font-weight: 600;
}
.v2t-pill-bad {
    background-color: #fdecec;
    color: #b3261e;
    border-radius: 999px;
    padding: 2px 10px;
    font-size: 12px;
    font-weight: 600;
}
"""

CSS_DARK = b"""
#v2t-main, #v2t-settings {
    background-color: #1e2024;
    color: #e6edf3;
}
.v2t-status {
    background-color: #1d2d44;
    color: #93c5fd;
    border-radius: 8px;
    padding: 7px 12px;
    font-size: 13px;
}
.v2t-recording {
    background-color: #3b1d20;
    color: #fca5a5;
    border-radius: 8px;
    padding: 7px 12px;
    font-size: 13px;
    font-weight: 600;
}
textview.v2t-text, textview.v2t-text text {
    background-color: #26292f;
    color: #e6edf3;
    caret-color: #60a5fa;
    font-size: 15px;
}
button.v2t-primary {
    background-color: #2563eb;
    background-image: none;
    color: #ffffff;
    border: none;
    border-radius: 8px;
    padding: 7px 16px;
    font-weight: 600;
}
button.v2t-primary:hover {
    background-color: #1d4ed8;
}
.v2t-card {
    background-color: #26292f;
    border-width: 1px;
    border-style: solid;
    border-color: #383d47;
    border-radius: 12px;
}
.v2t-title {
    font-size: 15px;
    font-weight: 600;
    color: #f1f5f9;
}
.v2t-label {
    font-size: 12px;
    font-weight: 600;
    color: #cbd5e1;
}
.v2t-muted {
    color: #94a3b8;
    font-size: 12px;
}
.v2t-error {
    color: #f87171;
    font-size: 12px;
}
.v2t-amount {
    font-size: 28px;
    font-weight: 700;
    color: #f1f5f9;
}
.v2t-pill-ok {
    background-color: #163626;
    color: #6ee7b7;
    border-radius: 999px;
    padding: 2px 10px;
    font-size: 12px;
    font-weight: 600;
}
.v2t-pill-bad {
    background-color: #3b1d20;
    color: #fca5a5;
    border-radius: 999px;
    padding: 2px 10px;
    font-size: 12px;
    font-weight: 600;
}
"""


def _pixbuf_to_argb(pixbuf):
    """GdkPixbuf RGBA -> SNI IconPixmap ARGB32 (network byte order)."""
    width = pixbuf.get_width()
    height = pixbuf.get_height()
    channels = pixbuf.get_n_channels()
    stride = pixbuf.get_rowstride()
    data = pixbuf.get_pixels()
    out = bytearray(width * height * 4)
    pos = 0
    for y in range(height):
        row = y * stride
        for x in range(width):
            i = row + x * channels
            r = data[i]
            g = data[i + 1] if channels >= 3 else r
            b = data[i + 2] if channels >= 3 else r
            a = data[i + 3] if channels == 4 else 255
            out[pos] = a
            out[pos + 1] = r
            out[pos + 2] = g
            out[pos + 3] = b
            pos += 4
    return bytes(out)


class StatusNotifierItem(dbus.service.Object if dbus is not None else object):
    """Minimal org.kde.StatusNotifierItem implementation (SNI tray icon)."""

    WATCHER_NAME = "org.kde.StatusNotifierWatcher"
    WATCHER_PATH = "/StatusNotifierWatcher"

    def __init__(self, app, pixmaps):
        if dbus is None:
            raise RuntimeError("dbus unavailable")
        dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
        self._app = app
        self._pixmaps = pixmaps  # list of (Int32 w, Int32 h, ByteArray argb)
        self._idx = 0
        self._tooltip_title = "风扇转速"
        self._tooltip_sub = ""
        self._registered = False
        self._closed = False
        self._health_timer = None
        self._bus = dbus.SessionBus()
        self._service_name = "org.kde.StatusNotifierItem-%d-1" % os.getpid()
        self._bus_name = dbus.service.BusName(self._service_name, bus=self._bus)
        super().__init__(self._bus, "/StatusNotifierItem")
        try:
            self._bus.add_signal_receiver(
                self._on_watcher_owner_changed,
                signal_name="NameOwnerChanged",
                dbus_interface="org.freedesktop.DBus",
                arg0=self.WATCHER_NAME,
            )
            self._bus.add_signal_receiver(
                self._on_host_registered,
                signal_name="StatusNotifierHostRegistered",
                dbus_interface="org.kde.StatusNotifierWatcher",
                path=self.WATCHER_PATH,
            )
        except Exception as exc:
            log("tray: SNI signal subscribe failed: %s" % exc)
        self._register()
        self._health_timer = GLib.timeout_add_seconds(5, self._health_tick)

    def _register(self):
        if self._closed:
            return False
        try:
            watcher = self._bus.get_object(self.WATCHER_NAME, self.WATCHER_PATH)
            iface = dbus.Interface(watcher, "org.kde.StatusNotifierWatcher")
            iface.RegisterStatusNotifierItem(self._service_name)
            if not self._registered:
                log("tray: StatusNotifierItem registered")
            self._registered = True
            return True
        except Exception as exc:
            if self._registered:
                log("tray: StatusNotifierItem lost watcher: %s" % exc)
            self._registered = False
            return False

    def _watcher_items(self):
        watcher = self._bus.get_object(self.WATCHER_NAME, self.WATCHER_PATH)
        props = dbus.Interface(watcher, "org.freedesktop.DBus.Properties")
        return [
            str(i)
            for i in props.Get(
                "org.kde.StatusNotifierWatcher", "RegisteredStatusNotifierItems"
            )
        ]

    def _is_registered_with_watcher(self):
        try:
            unique = str(self._bus.get_name_owner(self._service_name))
        except Exception:
            return False
        for item in self._watcher_items():
            base = item.split("/", 1)[0]
            if base in (unique, self._service_name):
                return True
        return False

    def _on_watcher_owner_changed(self, _name, _old_owner, new_owner):
        if self._closed:
            return
        if new_owner:
            log("tray: watcher restarted (%s), re-registering" % new_owner)
            self._registered = False
            GLib.idle_add(self._register)

    def _on_host_registered(self, *_args):
        if self._closed:
            return
        GLib.idle_add(self._ensure_registered)

    def _health_tick(self):
        if self._closed:
            return False
        self._ensure_registered()
        return True

    def _ensure_registered(self):
        if self._closed:
            return False
        try:
            registered = self._is_registered_with_watcher()
        except Exception:
            registered = False
        if registered:
            self._registered = True
        else:
            self._registered = False
            self._register()
        return False

    def _tooltip_struct(self):
        return dbus.Struct(
            (
                dbus.String(""),
                dbus.Array([], signature="(iiay)"),
                dbus.String(self._tooltip_title),
                dbus.String(self._tooltip_sub),
            ),
            signature="sa(iiay)ss",
        )

    def _prop(self, name):
        if name == "Category":
            return "ApplicationStatus"
        if name == "Id":
            return "voice2txt"
        if name == "Title":
            return "Voice2Txt"
        if name == "Status":
            return "Active"
        if name == "WindowId":
            return dbus.Int32(0)
        if name == "IconThemePath":
            return ""
        if name == "IconName":
            return ""
        if name == "IconPixmap":
            return dbus.Array([self._pixmaps[self._idx]], signature="(iiay)")
        if name == "AttentionIconName":
            return ""
        if name == "AttentionIconPixmap":
            return dbus.Array([], signature="(iiay)")
        if name == "AttentionMovieName":
            return ""
        if name == "OverlayIconName":
            return ""
        if name == "OverlayIconPixmap":
            return dbus.Array([], signature="(iiay)")
        if name == "ToolTip":
            return self._tooltip_struct()
        if name == "ItemIsMenu":
            return False
        if name == "Menu":
            return dbus.ObjectPath("/MenuBar")
        return ""

    @dbus.service.method(
        "org.freedesktop.DBus.Properties",
        in_signature="ss",
        out_signature="v",
    )
    def Get(self, interface, prop):
        return self._prop(prop)

    @dbus.service.method(
        "org.freedesktop.DBus.Properties",
        in_signature="s",
        out_signature="a{sv}",
    )
    def GetAll(self, interface):
        names = [
            "Category", "Id", "Title", "Status", "WindowId", "IconThemePath",
            "IconName", "IconPixmap", "AttentionIconName", "AttentionIconPixmap",
            "AttentionMovieName", "OverlayIconName", "OverlayIconPixmap",
            "ToolTip", "ItemIsMenu", "Menu",
        ]
        return dbus.Dictionary(
            dict((n, self._prop(n)) for n in names), signature="sv"
        )

    @dbus.service.signal("org.kde.StatusNotifierItem", signature="")
    def NewIcon(self):
        pass

    @dbus.service.signal("org.kde.StatusNotifierItem", signature="")
    def NewToolTip(self):
        pass

    @dbus.service.method("org.kde.StatusNotifierItem", in_signature="ii", out_signature="")
    def Activate(self, x, y):
        GLib.idle_add(lambda: (self._app.show_main(), False)[1])

    @dbus.service.method("org.kde.StatusNotifierItem", in_signature="ii", out_signature="")
    def SecondaryActivate(self, x, y):
        GLib.idle_add(lambda: (self._app.show_main(), False)[1])

    @dbus.service.method("org.kde.StatusNotifierItem", in_signature="ii", out_signature="")
    def ContextMenu(self, x, y):
        GLib.idle_add(lambda: (self._app.show_main(), False)[1])

    @dbus.service.method("org.kde.StatusNotifierItem", in_signature="ii", out_signature="")
    def Scroll(self, delta, orientation):
        pass

    def set_frame(self, idx):
        if idx == self._idx:
            return
        self._idx = idx % len(self._pixmaps)
        self.NewIcon()

    def set_tooltip(self, title, subtitle):
        changed = (title != self._tooltip_title or subtitle != self._tooltip_sub)
        self._tooltip_title = title
        self._tooltip_sub = subtitle
        if changed:
            self.NewToolTip()

    def shutdown(self):
        self._closed = True
        if self._health_timer is not None:
            try:
                GLib.source_remove(self._health_timer)
            except Exception:
                pass
            self._health_timer = None
        try:
            self._bus.remove_signal_receiver(
                self._on_watcher_owner_changed,
                signal_name="NameOwnerChanged",
                dbus_interface="org.freedesktop.DBus",
                arg0=self.WATCHER_NAME,
            )
            self._bus.remove_signal_receiver(
                self._on_host_registered,
                signal_name="StatusNotifierHostRegistered",
                dbus_interface="org.kde.StatusNotifierWatcher",
                path=self.WATCHER_PATH,
            )
        except Exception:
            pass
        try:
            self.remove_from_connection()
        except Exception:
            pass


_CLIPBOARD_OWNER = None
_CLIPBOARD_OWNER_FAILED = False
_CLIPBOARD_REQUEST_CALLBACK = None


def _get_clipboard_owner():
    global _CLIPBOARD_OWNER, _CLIPBOARD_OWNER_FAILED
    if _CLIPBOARD_OWNER is None and not _CLIPBOARD_OWNER_FAILED:
        def dispatch(info):
            cb = _CLIPBOARD_REQUEST_CALLBACK
            if cb is not None:
                try:
                    cb(info)
                except Exception as exc:
                    log("clipboard callback dispatch failed: %s" % exc)

        try:
            _CLIPBOARD_OWNER = ClipboardOwner(on_request=dispatch)
        except Exception as exc:
            log("clipboard owner unavailable: %s" % exc)
            _CLIPBOARD_OWNER_FAILED = True
    return _CLIPBOARD_OWNER


def _clipboard_set(text):
    owner = _get_clipboard_owner()
    if owner is not None:
        try:
            if owner.set_text(text):
                return True
        except Exception as exc:
            log("clipboard owner set failed: %s" % exc)
    try:
        clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        clipboard.set_text(text, -1)
        try:
            Gdk.Display.get_default().sync()
        except Exception:
            pass
        return True
    except Exception as exc:
        log("clipboard set failed: %s" % exc)
        return False


class MainWindow(Gtk.Window):
    def __init__(self, app):
        super().__init__(title="Voice2Txt")
        self.app = app
        self.is_talk_panel = False
        self.set_name("v2t-main")
        self.set_default_size(620, 420)
        self.set_size_request(520, 360)
        if os.path.exists(ASSET_ICON):
            try:
                self.set_icon_from_file(ASSET_ICON)
            except Exception:
                pass
        self.connect("delete-event", self._on_delete)

        vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)

        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        header.set_margin_start(14)
        header.set_margin_end(14)
        header.set_margin_top(12)
        header.set_margin_bottom(6)
        self.status = Gtk.Label(label="就绪", xalign=0.0)
        self.status.set_line_wrap(True)
        self.status.get_style_context().add_class("v2t-status")
        header.pack_start(self.status, True, True, 0)
        vbox.pack_start(header, False, False, 0)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        scrolled.set_margin_start(14)
        scrolled.set_margin_end(14)
        scrolled.set_margin_top(2)
        scrolled.set_margin_bottom(4)
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.textview = Gtk.TextView()
        self.textview.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.textview.set_left_margin(14)
        self.textview.set_right_margin(14)
        self.textview.set_top_margin(12)
        self.textview.set_bottom_margin(12)
        self.textview.get_style_context().add_class("v2t-text")
        scrolled.add(self.textview)
        vbox.pack_start(scrolled, True, True, 0)

        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        bar.set_margin_start(14)
        bar.set_margin_end(14)
        bar.set_margin_top(6)
        bar.set_margin_bottom(14)
        self.talk_btn = Gtk.Button(label="按住说话")
        self.talk_btn.get_style_context().add_class("v2t-primary")
        self.talk_btn.set_size_request(112, 36)
        self.talk_btn.connect("pressed", self._on_talk_pressed)
        self.talk_btn.connect("released", self._on_talk_released)
        bar.pack_start(self.talk_btn, False, False, 0)
        for label, handler in (
            ("复制", self._on_copy),
            ("再次插入", self._on_reinsert),
            ("历史", self._on_history),
            ("设置", self._on_settings),
            ("清空", self._on_clear),
            ("退出", self._on_quit),
        ):
            button = Gtk.Button(label=label)
            button.connect("clicked", lambda _b, fn=handler: fn())
            bar.pack_start(button, False, False, 0)
        vbox.pack_start(bar, False, False, 0)
        self.add(vbox)

    def _on_delete(self, *_args):
        self.hide()
        return True

    def _on_talk_pressed(self, *_args):
        self.app.start_button_session()

    def _on_talk_released(self, *_args):
        self.app.stop_button_session()

    def _on_copy(self):
        text = self.get_text()
        if text:
            if _clipboard_set(text):
                self.app.set_status("已复制到剪贴板")

    def _on_reinsert(self):
        self.app.reinsert()

    def _on_history(self):
        dialog = HistoryDialog(self)
        dialog.run()
        dialog.destroy()

    def _on_settings(self):
        self.app.open_settings()

    def _on_clear(self):
        self.set_text("")
        self.app.set_status("就绪")

    def _on_quit(self):
        self.app.quit()

    def set_recording(self, recording):
        ctx = self.status.get_style_context()
        if recording:
            ctx.remove_class("v2t-status")
            ctx.add_class("v2t-recording")
        else:
            ctx.remove_class("v2t-recording")
            ctx.add_class("v2t-status")

    def _center_on_pointer_monitor(self):
        try:
            display = Gdk.Display.get_default()
            seat = display.get_default_seat()
            pos = seat.get_pointer().get_position()
            monitor = display.get_monitor_at_point(int(pos.x), int(pos.y))
            geom = monitor.get_geometry()
            w, h = self.get_default_size()
            x = geom.x + max(0, (geom.width - w) // 2)
            y = geom.y + max(0, (geom.height - h) // 2)
            self.move(x, y)
        except Exception:
            pass

    def show_as_talk_panel(self):
        # Non-activating, always-on-top panel: the real app page shown while
        # holding the hotkey, without stealing focus from the target window.
        self.is_talk_panel = True
        self.set_accept_focus(False)
        self.set_focus_on_map(False)
        self.set_skip_taskbar_hint(True)
        self.set_skip_pager_hint(True)
        self.set_keep_above(True)
        self._center_on_pointer_monitor()
        self.show_all()

    def show_normal(self):
        self.is_talk_panel = False
        self.set_accept_focus(True)
        self.set_focus_on_map(True)
        self.set_skip_taskbar_hint(False)
        self.set_skip_pager_hint(False)
        self.set_keep_above(False)
        self._center_on_pointer_monitor()
        self.show_all()
        self.deiconify()
        self.present()

    def get_text(self):
        buf = self.textview.get_buffer()
        start, end = buf.get_bounds()
        return buf.get_text(start, end, False)

    def set_text(self, text):
        buf = self.textview.get_buffer()
        buf.set_text(text or "")
        if text:
            buf.place_cursor(buf.get_end_iter())


class SettingsDialog(Gtk.Dialog):
    def __init__(self, parent, config, monitor):
        super().__init__(title="Voice2Txt 设置", transient_for=parent, modal=True)
        self.config = config
        self.monitor = monitor
        self.set_name("v2t-settings")
        self.set_default_size(540, -1)
        self.add_button("取消", Gtk.ResponseType.CANCEL)
        self.add_button("保存", Gtk.ResponseType.OK)
        self.set_default_response(Gtk.ResponseType.OK)

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        outer.set_margin_start(20)
        outer.set_margin_end(20)
        outer.set_margin_top(18)
        outer.set_margin_bottom(12)

        key_title = Gtk.Label(label="DeepSeek API Key", xalign=0.0)
        key_title.get_style_context().add_class("v2t-label")
        key_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.key_entry = Gtk.Entry()
        self.key_entry.set_hexpand(True)
        self.key_entry.set_visibility(False)
        self.key_entry.set_text(config.api_key)
        show_key = Gtk.CheckButton(label="显示")
        show_key.connect(
            "toggled", lambda w: self.key_entry.set_visibility(w.get_active())
        )
        key_row.pack_start(self.key_entry, True, True, 0)
        key_row.pack_start(show_key, False, False, 0)

        # -- balance card ------------------------------------------------
        card_event = Gtk.EventBox()
        card_event.get_style_context().add_class("v2t-card")
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        card.set_margin_start(16)
        card.set_margin_end(16)
        card.set_margin_top(12)
        card.set_margin_bottom(14)
        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        title = Gtk.Label(label="DeepSeek 账户余额", xalign=0.0)
        title.get_style_context().add_class("v2t-title")
        self.balance_pill = Gtk.Label(label="")
        self.balance_btn = Gtk.Button(label="刷新")
        self.balance_btn.connect("clicked", self._on_balance_clicked)
        top.pack_start(title, False, False, 0)
        top.pack_start(self.balance_pill, False, False, 0)
        top.pack_end(self.balance_btn, False, False, 0)
        self.balance_amount = Gtk.Label(label="—", xalign=0.0)
        self.balance_amount.get_style_context().add_class("v2t-amount")
        self.balance_detail = Gtk.Label(label="打开设置时自动查询", xalign=0.0)
        self.balance_detail.set_line_wrap(True)
        self.balance_detail.set_max_width_chars(52)
        self.balance_detail.get_style_context().add_class("v2t-muted")
        card.pack_start(top, False, False, 0)
        card.pack_start(self.balance_amount, False, False, 0)
        card.pack_start(self.balance_detail, False, False, 0)
        card_event.add(card)

        hotkey_title = Gtk.Label(label="按住说话热键", xalign=0.0)
        hotkey_title.get_style_context().add_class("v2t-label")
        hotkey_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.hotkey_entry = Gtk.Entry()
        self.hotkey_entry.set_hexpand(True)
        self.hotkey_entry.set_text(config.hotkey)
        capture_btn = Gtk.Button(label="录制热键…")
        capture_btn.connect("clicked", self._on_capture_clicked)
        hotkey_row.pack_start(self.hotkey_entry, True, True, 0)
        hotkey_row.pack_start(capture_btn, False, False, 0)

        self.capture_status = Gtk.Label(
            label="长按触发、点按忽略；例如 F3（保存后生效）", xalign=0.0
        )
        self.capture_status.get_style_context().add_class("v2t-muted")

        options = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.paste_check = Gtk.CheckButton(label="识别完成后自动粘贴到前台窗口")
        self.paste_check.set_active(config.auto_paste)
        self.autostart_check = Gtk.CheckButton(label="开机自启动")
        self.autostart_check.set_active(get_autostart())
        options.pack_start(self.paste_check, False, False, 0)
        options.pack_start(self.autostart_check, False, False, 0)

        outer.pack_start(key_title, False, False, 0)
        outer.pack_start(key_row, False, False, 0)
        outer.pack_start(card_event, False, False, 0)
        outer.pack_start(hotkey_title, False, False, 0)
        outer.pack_start(hotkey_row, False, False, 0)
        outer.pack_start(self.capture_status, False, False, 0)
        outer.pack_start(options, False, False, 0)

        self._balance_seq = 0
        self.get_content_area().add(outer)
        self.connect("destroy", lambda *_a: monitor.cancel_capture())
        self.show_all()
        if config.api_key.strip():
            self._refresh_balance()

    @staticmethod
    def _money(currency, value):
        symbol = {"CNY": "¥", "USD": "$"}.get(currency, "")
        if symbol:
            return "%s%s" % (symbol, value)
        return ("%s %s" % (currency, value)).strip()

    def _set_pill(self, text, ok):
        ctx = self.balance_pill.get_style_context()
        for cls in ("v2t-pill-ok", "v2t-pill-bad"):
            try:
                ctx.remove_class(cls)
            except Exception:
                pass
        if text:
            ctx.add_class("v2t-pill-ok" if ok else "v2t-pill-bad")
        self.balance_pill.set_text(text)

    def _set_balance_style(self, error=False):
        ctx = self.balance_detail.get_style_context()
        if error:
            ctx.remove_class("v2t-muted")
            ctx.add_class("v2t-error")
        else:
            ctx.remove_class("v2t-error")
            ctx.add_class("v2t-muted")

    def _show_balance(self, info):
        infos = info.get("infos") or []
        ordered = sorted(
            infos,
            key=lambda x: (0 if x.get("currency") == "CNY" else 1, x.get("currency", "")),
        )
        nonzero = [
            item
            for item in ordered
            if str(item.get("total", "")) not in ("", "0", "0.0", "0.00")
        ]
        shown = nonzero if nonzero else ordered
        primary = shown[0] if shown else None
        if primary is not None:
            self.balance_amount.set_text(
                self._money(primary.get("currency", ""), primary.get("total", "0"))
            )
        else:
            self.balance_amount.set_text("—")
        available = bool(info.get("available"))
        self._set_pill("可用" if available else "不可用", available)
        lines = []
        for item in shown:
            currency = item.get("currency", "")
            total = item.get("total", "0")
            granted = item.get("granted", "0") or "0"
            topped = item.get("topped", "0") or "0"
            lines.append(
                "%s %s · 充值 %s · 赠金 %s"
                % (currency, total, topped, granted)
            )
        self._set_balance_style(False)
        self.balance_detail.set_text("\n".join(lines) if lines else "暂无余额信息")

    def _on_capture_clicked(self, *_args):
        self.capture_status.set_text("请按下按键组合… 8 秒内有效（Esc 取消）")
        self.monitor.begin_capture(self._on_captured, self._on_capture_timeout)

    def _on_balance_clicked(self, *_args):
        self._refresh_balance()

    def _refresh_balance(self):
        key = self.key_entry.get_text().strip()
        if not key:
            self.balance_amount.set_text("—")
            self._set_pill("", True)
            self._set_balance_style(True)
            self.balance_detail.set_text("请先填写 API Key")
            return
        self.balance_amount.set_text("…")
        self._set_pill("", True)
        self._set_balance_style(False)
        self.balance_detail.set_text("正在查询余额…")
        self._balance_seq += 1
        seq = self._balance_seq
        endpoint = self.config.endpoint

        def worker():
            try:
                info = fetch_balance_info(key, endpoint)
                err = None
            except Exception as exc:
                info = None
                err = str(exc)

            def apply():
                if seq != self._balance_seq:
                    return False
                try:
                    if info is not None:
                        self._show_balance(info)
                    else:
                        self.balance_amount.set_text("—")
                        self._set_pill("", True)
                        self._set_balance_style(True)
                        self.balance_detail.set_text("查询失败：%s" % err)
                except Exception:
                    pass
                return False

            GLib.idle_add(apply)

        threading.Thread(target=worker, daemon=True).start()

    def _on_captured(self, spec):
        if spec:
            self.hotkey_entry.set_text(spec)
            self.capture_status.set_text("已捕获：%s，保存后生效" % spec)
        else:
            self.capture_status.set_text("已取消录制")

    def _on_capture_timeout(self):
        self.capture_status.set_text("没有捕获到按键，请重试")

    def save(self):
        self.config.api_key = self.key_entry.get_text().strip()
        hotkey = self.hotkey_entry.get_text().strip()
        self.config.hotkey = hotkey if hotkey else "F3"
        self.config.auto_paste = self.paste_check.get_active()
        self.config.save()
        set_autostart(self.autostart_check.get_active())


class HistoryDialog(Gtk.Dialog):
    def __init__(self, parent):
        super().__init__(title="识别历史（双击复制）", transient_for=parent, modal=True)
        self.set_default_size(520, 380)
        self.add_button("关闭", Gtk.ResponseType.CLOSE)
        self.store = Gtk.ListStore(str, str)
        for when, text in history_load():
            self.store.append([(when + "  " + text).strip(), text])
        tree = Gtk.TreeView(model=self.store)
        column = Gtk.TreeViewColumn("历史", Gtk.CellRendererText(), text=0)
        column.set_expand(True)
        tree.append_column(column)
        tree.connect("row-activated", self._on_row_activated)
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        scrolled.add(tree)
        scrolled.set_border_width(8)
        self.get_content_area().add(scrolled)
        self.show_all()

    def _on_row_activated(self, tree, path, _column):
        it = self.store.get_iter(path)
        if it is not None:
            text = self.store.get_value(it, 1)
            if text:
                _clipboard_set(text)


class App:
    def __init__(self, config, single):
        self.config = config
        self.single = single
        self.paste_target = 0
        self.session_by_hotkey = False
        self._button_session = False
        self._live_text = ""
        self._settings_open = False
        self._paste_pid = 0
        self._paste_seq = 0
        self._paste_waiting = False
        self._paste_keys_sent = False
        self._paste_keys_sent_at = 0.0
        self._paste_confirmed = False
        self._paste_attempts = 0
        self._paste_used_insert = False
        self._paste_timestamp = 0
        self._paste_suffix = ""
        self._clipboard_text = ""
        self._bounce_hints = None

        global _CLIPBOARD_REQUEST_CALLBACK
        _CLIPBOARD_REQUEST_CALLBACK = self._clipboard_request_from_thread

        self.x11 = X11()
        self.monitor = HotkeyMonitor(
            self.x11,
            on_press=self._on_talk_press,
            on_release=self._on_talk_release,
            on_active_change=self._on_active_window,
            on_tap=self._on_talk_tap,
        )
        self.monitor.set_hotkey(config.hotkey)
        clear_xfce_shortcut_conflicts(self.x11, self.monitor.spec)

        self.main_window = MainWindow(self)
        self.main_window.realize()
        self._pending_hide = False
        self.set_status(
            "就绪 — 长按 %s 说话，短按打开截图工具，或按住「按住说话」按钮"
            % self.monitor.spec.display
        )

        self.engine = Recognizer(
            config,
            on_live=lambda text: self._post(self._on_live, text),
            on_final=lambda full, errors: self._post(self._on_final, full, errors),
            on_status=lambda msg: self._post(self._on_status, msg),
            on_error=lambda msg: self._post(self._on_error, msg),
        )

        self.single.watch(self.show_main)
        self.monitor.start()
        self._setup_tray()
        self._update_title()

    def _setup_tray(self):
        self.tray = None
        self.tray_sni = None
        self.tray_menu = None
        self._tray_timer = None
        self._rpm_timer = None
        self._tray_frames = []
        self._fan_rpm = read_fan_rpm()
        self._fan_phase = 0.0
        self._fan_frame_idx = -1
        try:
            frames = []
            if os.path.isdir(ASSET_TRAY_FRAMES_DIR):
                for i in range(24):
                    path = os.path.join(ASSET_TRAY_FRAMES_DIR, "fan_%02d.png" % i)
                    if os.path.exists(path):
                        try:
                            pb = GdkPixbuf.Pixbuf.new_from_file(path)
                            frames.append(
                                pb.scale_simple(
                                    32, 32, GdkPixbuf.InterpType.BILINEAR
                                )
                            )
                        except Exception:
                            pass
            self._tray_frames = frames
            # Modern StatusNotifierItem tray (matches SNI peer icons' spacing)
            if dbus is not None and frames:
                try:
                    pixmaps = []
                    for pb in frames:
                        pixmaps.append(
                            (
                                dbus.Int32(pb.get_width()),
                                dbus.Int32(pb.get_height()),
                                dbus.ByteArray(_pixbuf_to_argb(pb)),
                            )
                        )
                    self.tray_sni = StatusNotifierItem(self, pixmaps)
                    log("tray: StatusNotifierItem registered")
                except Exception as exc:
                    log("SNI tray failed, falling back to StatusIcon: %s" % exc)
                    self.tray_sni = None
            if self.tray_sni is None:
                if frames:
                    tray = Gtk.StatusIcon.new_from_pixbuf(frames[0])
                    self._fan_frame_idx = 0
                elif os.path.exists(ASSET_TRAY_ICON):
                    tray = Gtk.StatusIcon.new_from_file(ASSET_TRAY_ICON)
                elif os.path.exists(ASSET_ICON):
                    tray = Gtk.StatusIcon.new_from_file(ASSET_ICON)
                else:
                    tray = Gtk.StatusIcon.new_from_icon_name("audio-input-microphone")
                menu = Gtk.Menu()
                item_show = Gtk.MenuItem(label="显示主窗口")
                item_show.connect("activate", lambda *_a: self.show_main())
                item_settings = Gtk.MenuItem(label="设置")
                item_settings.connect("activate", lambda *_a: self._tray_settings())
                item_quit = Gtk.MenuItem(label="退出")
                item_quit.connect("activate", lambda *_a: self.quit())
                menu.append(item_show)
                menu.append(item_settings)
                menu.append(Gtk.SeparatorMenuItem())
                menu.append(item_quit)
                menu.show_all()
                tray.connect("activate", lambda *_a: self.show_main())
                tray.connect("popup-menu", self._on_tray_popup, menu)
                self.tray = tray
                self.tray_menu = menu
                tray.set_visible(True)
            self._update_tray_tooltip()
            if frames:
                self._tray_timer = GLib.timeout_add(50, self._fan_animate_tick)
            self._rpm_timer = GLib.timeout_add_seconds(1, self._fan_rpm_tick)
        except Exception as exc:
            log("tray setup failed: %s" % exc)

    def _update_tray_tooltip(self):
        if self._fan_rpm is None:
            sub = "不可用"
        else:
            sub = "%d RPM" % self._fan_rpm
        if self.tray_sni is not None:
            try:
                self.tray_sni.set_tooltip("风扇转速", sub)
            except Exception:
                pass
            return True
        if self.tray is None:
            return False
        self.tray.set_tooltip_text("风扇转速：" + sub)
        return True

    def _fan_rpm_tick(self):
        self._fan_rpm = read_fan_rpm()
        return self._update_tray_tooltip()

    def _fan_animate_tick(self):
        if (self.tray_sni is None and self.tray is None) or not self._tray_frames:
            return True
        rpm = self._fan_rpm or 0
        if rpm <= 0:
            return True
        # 24 frames per turn; scale so 6500 RPM ~= 1.1 frames per 50 ms tick (~0.9 rev/s).
        step = max(0.05, (rpm / 6500.0) * 1.1)
        self._fan_phase = (self._fan_phase + step) % len(self._tray_frames)
        idx = int(self._fan_phase) % len(self._tray_frames)
        if idx != self._fan_frame_idx:
            self._fan_frame_idx = idx
            if self.tray_sni is not None:
                try:
                    self.tray_sni.set_frame(idx)
                except Exception:
                    pass
            elif self.tray is not None:
                try:
                    self.tray.set_from_pixbuf(self._tray_frames[idx])
                except Exception:
                    pass
        return True

    def _on_tray_popup(self, icon, button, activate_time, menu):
        try:
            menu.popup(
                None, None, Gtk.StatusIcon.position_menu, icon, button, activate_time
            )
        except Exception as exc:
            log("tray menu failed: %s" % exc)

    def _tray_settings(self):
        self.show_main()
        self.open_settings()

    def _post(self, fn, *args):
        def _run():
            try:
                fn(*args)
            except Exception as exc:
                log("ui callback failed: %s" % exc)
            return False

        GLib.idle_add(_run)

    def _own_xids(self):
        xids = set()
        try:
            gw = self.main_window.get_window()
            if gw is not None:
                xids.add(int(gw.get_xid()))
        except Exception:
            pass
        return xids

    def _is_own_window(self, xid):
        return xid in self._own_xids()

    def _on_active_window(self, xid):
        # Remember the last external active window for paste/reinsert, but do
        # not overwrite it while a session is running (focus may flicker).
        if self.session_by_hotkey or self._button_session:
            return
        if xid and not self._is_own_window(xid):
            self.paste_target = xid

    def _update_title(self):
        self.main_window.set_title(
            "Voice2Txt — 长按 %s 说话" % self.monitor.spec.display
        )

    def show_main(self):
        self._update_title()
        self.main_window.show_normal()

        def activate():
            try:
                gw = self.main_window.get_window()
                if gw is not None:
                    self.x11.activate_window(int(gw.get_xid()))
            except Exception:
                pass
            return False

        GLib.timeout_add(60, activate)

    def open_settings(self):
        if self._settings_open:
            return
        self._settings_open = True
        try:
            dialog = SettingsDialog(self.main_window, self.config, self.monitor)
            response = dialog.run()
            if response == Gtk.ResponseType.OK:
                dialog.save()
                self.monitor.set_hotkey(self.config.hotkey)
                clear_xfce_shortcut_conflicts(self.x11, self.monitor.spec)
                self._update_title()
                self.set_status("设置已保存")
            dialog.destroy()
        finally:
            self._settings_open = False

    def set_status(self, message):
        self.main_window.status.set_text(message)

    def _on_status(self, message):
        self.set_status(message)

    def _on_error(self, message):
        by_hotkey = self.session_by_hotkey
        self.set_status(message)
        self.main_window.set_recording(False)
        self.main_window.talk_btn.set_label("按住说话")
        self.session_by_hotkey = False
        self._button_session = False
        if by_hotkey:
            self.main_window.hide()

    def _on_live(self, text):
        self._live_text = text
        self.main_window.set_text(text)

    def _schedule_hide_panel(self, delay=300):
        if self._pending_hide:
            GLib.timeout_add(delay, self._hide_panel_now)

    def _hide_panel_now(self):
        self._pending_hide = False
        self.session_by_hotkey = False
        if not self._button_session:
            self.main_window.set_recording(False)
            self.main_window.hide()
        return False

    def _on_final(self, full, errors):
        log("final: len=%d errors=%d" % (len(full), errors))
        by_hotkey = self.session_by_hotkey
        self._live_text = ""
        self.main_window.set_recording(False)
        self.main_window.talk_btn.set_label("按住说话")
        self.main_window.set_text(full)
        self.session_by_hotkey = False
        self._pending_hide = by_hotkey and not self._button_session
        if not full:
            if errors > 0:
                self.set_status("识别失败（%d 段出错）" % errors)
            else:
                self.set_status("没有识别到语音")
            self._schedule_hide_panel(1200)
            return
        history_append(full)
        suffix = "（%d 段识别失败）" % errors if errors > 0 else ""
        self._paste_suffix = suffix
        if self.config.auto_paste:
            self._clipboard_text = full
            if not _clipboard_set(full):
                self.set_status("识别完成（剪贴板写入失败）" + suffix)
                self._schedule_hide_panel(1200)
                return
            if self._do_paste():
                self.set_status("正在粘贴" + suffix)
            else:
                self.set_status("已识别（点击目标窗口后按「再次插入」）" + suffix)
                self._schedule_hide_panel(1200)
        else:
            self.set_status("已识别（自动粘贴已关闭）" + suffix)
            self._schedule_hide_panel(800)

    def _on_talk_press(self):
        if self._settings_open:
            return
        if not self.config.api_key.strip():
            self.show_main()
            self.open_settings()
            return
        self._cancel_paste_tracking()
        log("talk press: active=%s hotkey=%s" % (hex(self.x11.get_active_window() or 0), self.monitor.spec.display))
        self._on_active_window(self.x11.get_active_window())
        self.session_by_hotkey = True
        self._button_session = False
        self._live_text = ""
        self._paste_timestamp = 0
        self.main_window.set_title("Voice2Txt — 正在说话")
        self.main_window.show_as_talk_panel()
        self.main_window.set_recording(True)
        self._start_session()

    def _on_talk_release(self):
        if not self.session_by_hotkey:
            return
        self._paste_timestamp = self.monitor.last_raw_time or 0
        self._stop_session()

    def _on_talk_tap(self):
        if self._settings_open or self.session_by_hotkey or self._button_session:
            return
        exe = shutil.which("xfce4-screenshooter")
        if not exe:
            log("tap: xfce4-screenshooter not found")
            return
        try:
            subprocess.Popen(
                [exe],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            log("tap: launched xfce4-screenshooter")
        except Exception as exc:
            log("tap: failed to launch xfce4-screenshooter: %s" % exc)

    def start_button_session(self):
        if not self.config.api_key.strip():
            self.show_main()
            self.open_settings()
            return
        if self.session_by_hotkey:
            return
        self._cancel_paste_tracking()
        self._button_session = True
        self._live_text = ""
        self._start_session()

    def stop_button_session(self):
        if self.session_by_hotkey:
            return
        self._stop_session()

    def _start_session(self):
        self.main_window.set_text("")
        self.main_window.talk_btn.set_label("松开结束")
        self.main_window.set_recording(True)
        if not self.engine.start():
            self.main_window.talk_btn.set_label("按住说话")
            self.main_window.set_recording(False)
            if self.session_by_hotkey:
                self.main_window.hide()
                self.session_by_hotkey = False

    def _stop_session(self):
        self.main_window.talk_btn.set_label("按住说话")
        self.main_window.set_recording(False)
        self.engine.stop()

    def _clipboard_request_from_thread(self, info):
        GLib.idle_add(self._on_clipboard_request, info)

    def _on_clipboard_request(self, info):
        pid = int(info.get("pid") or 0)
        requestor = int(info.get("requestor") or 0)
        log(
            "clipboard: request pid=%s requestor=%s target=%s"
            % (pid, hex(requestor), info.get("target") or "")
        )
        if not self._paste_waiting or not self._paste_keys_sent:
            return
        if pid == os.getpid():
            return
        # Ignore clipboard monitors/probes that fetched the selection when we
        # claimed it (before the paste keystroke could have reached the app).
        when = float(info.get("when") or 0)
        if when and when < self._paste_keys_sent_at + 0.010:
            log("paste: ignored clipboard probe before key delivery")
            return
        if self._paste_pid and pid and pid != self._paste_pid:
            log(
                "paste: ignored clipboard request from unrelated pid=%s (target pid=%s)"
                % (pid, self._paste_pid)
            )
            return
        if self._paste_confirmed:
            return
        self._paste_confirmed = True
        self._paste_waiting = False
        log(
            "paste: confirmed — target requested clipboard (pid=%s)"
            % (pid or self._paste_pid)
        )
        self.set_status("已识别并粘贴" + self._paste_suffix)
        if self._pending_hide:
            self._schedule_hide_panel(160)

    def _focus_on(self, xid):
        try:
            return self.x11.focus_belongs_to(xid)
        except Exception:
            return False

    def _poll_focus(self, xid, seq, timeout_ms, done):
        if seq != self._paste_seq:
            return
        if self._focus_on(xid):
            done(True)
            return
        deadline = time.monotonic() + timeout_ms / 1000.0

        def tick():
            if seq != self._paste_seq:
                return False
            if self._focus_on(xid):
                done(True)
                return False
            if time.monotonic() >= deadline:
                done(False)
                return False
            return True

        GLib.timeout_add(20, tick)

    def _cancel_paste_tracking(self):
        self._paste_seq += 1
        self._paste_waiting = False
        self._paste_keys_sent = False
        self._paste_keys_sent_at = 0.0
        self._paste_confirmed = False
        self._restore_panel_hints()

    def _save_and_set_focusable(self, focusable):
        if focusable:
            self._bounce_hints = (
                self.main_window.get_accept_focus(),
                self.main_window.get_focus_on_map(),
            )
            self.main_window.set_accept_focus(True)
            self.main_window.set_focus_on_map(True)
            try:
                self.main_window.get_display().sync()
            except Exception:
                pass

    def _restore_panel_hints(self):
        hints = self._bounce_hints
        self._bounce_hints = None
        if not hints:
            return
        try:
            self.main_window.set_accept_focus(bool(hints[0]))
            self.main_window.set_focus_on_map(bool(hints[1]))
            self.main_window.get_display().sync()
        except Exception:
            pass

    def _ensure_clipboard_owned(self):
        if not self._clipboard_text:
            return
        owner = _get_clipboard_owner()
        if owner is None or owner.owns():
            return
        try:
            ok = owner.set_text(self._clipboard_text)
            log("clipboard: re-claimed text (ok=%s)" % ok)
        except Exception as exc:
            log("clipboard: re-claim failed: %s" % exc)

    def _do_paste(self):
        target = self.paste_target
        active = self.x11.get_active_window()
        focus = self.x11.get_input_focus()
        log(
            "paste: start target=%s active=%s focus=%s"
            % (hex(target or 0), hex(active or 0), hex(focus or 0))
        )
        if not target or self._is_own_window(target):
            log("paste: no external target window")
            return False
        if not self.x11.window_exists(target):
            log("paste: target window no longer exists")
            self.paste_target = 0
            return False
        self._paste_seq += 1
        seq = self._paste_seq
        self._paste_waiting = True
        self._paste_keys_sent = False
        self._paste_keys_sent_at = 0.0
        self._paste_confirmed = False
        self._paste_attempts = 0
        self._paste_used_insert = False
        self._paste_pid = self.x11.window_pid(target)
        self._ensure_clipboard_owned()
        log("paste: target pid=%s ts=%s" % (self._paste_pid, self._paste_timestamp))
        self._ensure_focus_then_paste(target, seq)
        return True

    def _ensure_focus_then_paste(self, target, seq, stage=0):
        if seq != self._paste_seq:
            return
        if self._focus_on(target):
            log("paste: input focus already on target %s" % hex(target))
            self._begin_paste_attempt(target, seq)
            return
        if stage == 0:
            # Ask the window manager first, using the hotkey release time so
            # focus-stealing prevention accepts the activation.
            log("paste: activating target via WM ts=%s" % self._paste_timestamp)
            self.x11.activate_window(target, self._paste_timestamp)
            self._poll_focus(
                target, seq, 450, lambda ok: self._after_focus_stage(target, seq, 0, ok)
            )
        elif stage == 1:
            self._bounce_focus(target, seq)
        else:
            # Last resort: set X input focus directly on the target.
            log("paste: direct XSetInputFocus target=%s" % hex(target))
            self.x11.set_input_focus(target)
            self._poll_focus(
                target, seq, 200, lambda ok: self._after_focus_stage(target, seq, 2, ok)
            )

    def _after_focus_stage(self, target, seq, stage, ok):
        if seq != self._paste_seq:
            return
        if ok:
            log(
                "paste: focus on target after stage %d (active=%s focus=%s)"
                % (
                    stage,
                    hex(self.x11.get_active_window() or 0),
                    hex(self.x11.get_input_focus() or 0),
                )
            )
            self._begin_paste_attempt(target, seq)
            return
        if stage == 0:
            log(
                "paste: WM activation did not focus target (active=%s focus=%s); bouncing"
                % (
                    hex(self.x11.get_active_window() or 0),
                    hex(self.x11.get_input_focus() or 0),
                )
            )
            self._ensure_focus_then_paste(target, seq, 1)
        elif stage == 1:
            self._ensure_focus_then_paste(target, seq, 2)
        else:
            log(
                "paste: unable to focus target (active=%s focus=%s); aborting"
                % (
                    hex(self.x11.get_active_window() or 0),
                    hex(self.x11.get_input_focus() or 0),
                )
            )
            self._paste_give_up(
                target, seq, "无法激活目标窗口，文字已复制到剪贴板"
            )

    def _bounce_focus(self, target, seq):
        own_xid = 0
        try:
            gw = self.main_window.get_window()
            if gw is not None:
                own_xid = int(gw.get_xid())
        except Exception:
            pass
        if not own_xid:
            self._ensure_focus_then_paste(target, seq, 2)
            return
        log(
            "paste: bounce own=%s focus=%s"
            % (hex(own_xid), hex(self.x11.get_input_focus() or 0))
        )
        self._save_and_set_focusable(True)
        self.x11.activate_window(own_xid, 0)

        def after_own(ok):
            if seq != self._paste_seq:
                self._restore_panel_hints()
                return
            log(
                "paste: bounce own focused=%s active=%s focus=%s"
                % (
                    ok,
                    hex(self.x11.get_active_window() or 0),
                    hex(self.x11.get_input_focus() or 0),
                )
            )
            self.x11.activate_window(target, self._paste_timestamp)
            self._poll_focus(target, seq, 450, after_target)

        def after_target(ok):
            self._restore_panel_hints()
            if seq != self._paste_seq:
                return
            if ok:
                log("paste: bounce focused target")
                self._begin_paste_attempt(target, seq)
            else:
                log(
                    "paste: bounce did not focus target (active=%s focus=%s); direct focus"
                    % (
                        hex(self.x11.get_active_window() or 0),
                        hex(self.x11.get_input_focus() or 0),
                    )
                )
                self._ensure_focus_then_paste(target, seq, 2)

        self._poll_focus(own_xid, seq, 250, after_own)

    def _begin_paste_attempt(self, target, seq):
        if seq != self._paste_seq:
            return
        self._paste_attempts += 1
        attempt = self._paste_attempts
        self._paste_waiting = True
        self._paste_keys_sent = False
        self._ensure_clipboard_owned()
        log(
            "paste: Ctrl+V attempt %d active=%s focus=%s"
            % (
                attempt,
                hex(self.x11.get_active_window() or 0),
                hex(self.x11.get_input_focus() or 0),
            )
        )
        # Clear stale synthetic modifiers from an interrupted paste.
        for keysym in ("Control_L", "Shift_L", "v", "Insert"):
            self.x11.send_keysym_event(keysym, False)
        self._paste_keys_sent = True
        self._paste_keys_sent_at = time.monotonic()
        self._send_combo(
            "Control_L",
            "v",
            seq,
            lambda: self._after_paste_sent(target, seq, attempt),
        )

    def _send_combo(self, modifier, key, seq, on_done):
        steps = [(modifier, True), (key, True), (key, False), (modifier, False)]
        state = {"index": 0}

        def step():
            if seq != self._paste_seq:
                return False
            i = state["index"]
            if i >= len(steps):
                on_done()
                return False
            keysym, down = steps[i]
            state["index"] = i + 1
            self.x11.send_keysym_event(keysym, down)
            GLib.timeout_add(20, step)
            return False

        step()

    def _after_paste_sent(self, target, seq, attempt):
        if seq != self._paste_seq:
            return
        log(
            "paste: sent Ctrl+V attempt %d active=%s focus=%s confirmed=%s"
            % (
                attempt,
                hex(self.x11.get_active_window() or 0),
                hex(self.x11.get_input_focus() or 0),
                self._paste_confirmed,
            )
        )
        if self._paste_confirmed:
            return
        GLib.timeout_add(
            750, lambda: self._check_paste_confirm(target, seq, attempt)
        )

    def _check_paste_confirm(self, target, seq, attempt):
        if seq != self._paste_seq:
            return False
        if self._paste_confirmed or not self._paste_waiting:
            return False
        if attempt < 3:
            log(
                "paste: no clipboard request after attempt %d; refocusing and retrying"
                % attempt
            )
            if attempt == 1:
                self._refocus_for_retry(target, seq)
            else:
                # Last focus strategy: bounce through our own window so the
                # target receives a real FocusIn cycle before pasting again.
                log("paste: retrying with focus bounce")
                self._bounce_focus(target, seq)
        elif not self._paste_used_insert:
            self._start_shift_insert(target, seq)
        else:
            self._paste_give_up(
                target, seq, "已识别，但目标窗口未响应粘贴（文字已复制到剪贴板）"
            )
        return False

    def _refocus_for_retry(self, target, seq):
        if seq != self._paste_seq:
            return
        if not self._focus_on(target):
            self._ensure_focus_then_paste(target, seq)
            return
        focus = self.x11.get_input_focus()
        if focus != target:
            # Focus may sit on an app helper window; try the toplevel itself.
            log("paste: retry focusing toplevel (was %s)" % hex(focus or 0))
            self.x11.set_input_focus(target)

            def after():
                if seq == self._paste_seq:
                    self._begin_paste_attempt(target, seq)
                return False

            GLib.timeout_add(40, after)
            return
        self._begin_paste_attempt(target, seq)

    def _start_shift_insert(self, target, seq):
        if seq != self._paste_seq:
            return
        self._paste_used_insert = True
        self._paste_waiting = True
        self._paste_keys_sent = False
        self._ensure_clipboard_owned()
        log(
            "paste: no clipboard request after 3 Ctrl+V attempts; trying Shift+Insert"
        )
        focus = self.x11.get_input_focus()
        if focus != target and self._focus_on(target):
            self.x11.set_input_focus(target)
        for keysym in ("Control_L", "Shift_L", "v", "Insert"):
            self.x11.send_keysym_event(keysym, False)
        self._paste_keys_sent = True
        self._paste_keys_sent_at = time.monotonic()
        self._send_combo(
            "Shift_L", "Insert", seq, lambda: self._after_shift_insert_sent(target, seq)
        )

    def _after_shift_insert_sent(self, target, seq):
        if seq != self._paste_seq:
            return
        log(
            "paste: sent Shift+Insert active=%s focus=%s confirmed=%s"
            % (
                hex(self.x11.get_active_window() or 0),
                hex(self.x11.get_input_focus() or 0),
                self._paste_confirmed,
            )
        )
        if self._paste_confirmed:
            return

        def check():
            if seq != self._paste_seq:
                return False
            if self._paste_confirmed or not self._paste_waiting:
                return False
            self._paste_give_up(
                target, seq, "已识别，但目标窗口未响应粘贴（文字已复制到剪贴板）"
            )
            return False

        GLib.timeout_add(750, check)

    def _paste_give_up(self, target, seq, message):
        if seq != self._paste_seq:
            return
        self._paste_waiting = False
        self._paste_keys_sent = False
        log(
            "paste: giving up target=%s pid=%s attempts=%d confirmed=%s"
            % (
                hex(target or 0),
                self._paste_pid,
                self._paste_attempts,
                self._paste_confirmed,
            )
        )
        self.set_status(message)
        if self._pending_hide:
            self._schedule_hide_panel(1000)

    def reinsert(self):
        text = self.main_window.get_text()
        if not text:
            self.set_status("没有可插入的文字")
            return
        self._clipboard_text = text
        if not _clipboard_set(text):
            self.set_status("剪贴板写入失败")
            return
        if self._do_paste():
            self.set_status("正在插入…")
        else:
            self.set_status("请先点击目标窗口，再回到本窗口用「复制」粘贴")

    def quit(self):
        for attr in ("_tray_timer", "_rpm_timer"):
            source = getattr(self, attr, None)
            if source is not None:
                try:
                    GLib.source_remove(source)
                except Exception:
                    pass
                setattr(self, attr, None)
        if getattr(self, "tray_sni", None) is not None:
            try:
                self.tray_sni.shutdown()
            except Exception:
                pass
            self.tray_sni = None
        if getattr(self, "tray", None) is not None:
            try:
                self.tray.set_visible(False)
            except Exception:
                pass
        self.monitor.dispose()
        self.single.close()
        global _CLIPBOARD_OWNER, _CLIPBOARD_REQUEST_CALLBACK
        _CLIPBOARD_REQUEST_CALLBACK = None
        if _CLIPBOARD_OWNER is not None:
            try:
                _CLIPBOARD_OWNER.close()
            except Exception:
                pass
            _CLIPBOARD_OWNER = None
        self.x11.close()
        Gtk.main_quit()


_CSS_PROVIDER = None


def _is_dark_theme():
    try:
        settings = Gtk.Settings.get_default()
        if settings is not None:
            if settings.get_property("gtk-application-prefer-dark-theme"):
                return True
            theme_name = (settings.get_property("gtk-theme-name") or "").lower()
            if "dark" in theme_name:
                return True
    except Exception:
        pass
    try:
        out = subprocess.check_output(
            ["gsettings", "get", "org.gnome.desktop.interface", "color-scheme"],
            stderr=subprocess.DEVNULL,
            timeout=1,
        ).decode("utf-8", "ignore").lower()
        if "prefer-dark" in out:
            return True
    except Exception:
        pass
    return False


def _apply_theme_css(*_args):
    global _CSS_PROVIDER
    try:
        screen = Gdk.Screen.get_default()
        if screen is None:
            return
        if _CSS_PROVIDER is None:
            _CSS_PROVIDER = Gtk.CssProvider()
            Gtk.StyleContext.add_provider_for_screen(
                screen, _CSS_PROVIDER, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
            )
        dark = _is_dark_theme()
        _CSS_PROVIDER.load_from_data(CSS_DARK if dark else CSS_LIGHT)
    except Exception:
        pass


def _install_css():
    try:
        _apply_theme_css()
        settings = Gtk.Settings.get_default()
        if settings is not None:
            settings.connect("notify::gtk-theme-name", _apply_theme_css)
            settings.connect("notify::gtk-application-prefer-dark-theme", _apply_theme_css)
    except Exception:
        pass


def main():
    hidden = "--hidden" in sys.argv[1:]
    os.environ.pop("GTK_MODULES", None)
    log("==== started v%s pid=%d hidden=%s" % (VERSION, os.getpid(), hidden))
    try:
        Gtk.init([])
    except Exception:
        pass
    _install_css()
    single = SingleInstance()
    if not single.acquire():
        log("another instance is running; asked it to show the window")
        return 0
    config = Config.load()
    log(
        "config loaded: key=%s hotkey=%s endpoint=%s"
        % ("yes" if config.api_key else "NO", config.hotkey, config.endpoint)
    )
    try:
        app = App(config, single)
    except Exception as exc:
        log("startup failed: %s" % exc)
        try:
            dialog = Gtk.MessageDialog(
                message_type=Gtk.MessageType.ERROR,
                buttons=Gtk.ButtonsType.OK,
                text="Voice2Txt 启动失败",
            )
            dialog.format_secondary_text(str(exc))
            dialog.run()
            dialog.destroy()
        except Exception:
            print("Voice2Txt 启动失败: %s" % exc, file=sys.stderr)
        single.close()
        return 1
    if not config.api_key.strip():
        app.show_main()
        GLib.idle_add(lambda: (app.open_settings(), False)[1])
    elif not hidden:
        app.show_main()
    Gtk.main()
    log("==== exited")
    return 0


if __name__ == "__main__":
    sys.exit(main())
