"""
StormCast - share your Windows screen (video + system audio) to an Android / Google TV
or Chromecast on the same Wi-Fi, up to 4K HDR, with adjustable quality.

Pipeline:
  Desktop Duplication (FFmpeg ddagrab, 8-bit SDR or 10-bit HDR)
  + WASAPI loopback audio (PyAudioWPatch)
  -> hardware HEVC/H.264 encoder (Intel QSV / NVIDIA NVENC / AMD AMF, software fallback)
  -> low-latency HLS (fMP4 segments) served on the LAN
  -> Google Cast tells the TV to play it.
"""
import ctypes
import http.server
import json
import os
import queue
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk

import fastcast
import winmute
from functools import partial
from tkinter import messagebox, ttk

APP_DIR = os.path.dirname(os.path.abspath(__file__))
SETTINGS_FILE = os.path.join(APP_DIR, "settings.json")
LOG_FILE = os.path.join(APP_DIR, "stormcast.log")
CREATE_NO_WINDOW = 0x08000000

PRESETS = {
    "Maximum - 4K HDR10, 30 fps, 35 Mbps": dict(res="2160p (4K)", fps=30, hdr=True, codec="HEVC (H.265)", vbit=35, abit=320),
    "Ultra - 4K, 60 fps, 30 Mbps": dict(res="2160p (4K)", fps=60, hdr=False, codec="HEVC (H.265)", vbit=30, abit=320),
    "Studio - 4K, 60 fps, 60 Mbps (strong 5 GHz Wi-Fi)": dict(res="2160p (4K)", fps=60, hdr=False, codec="HEVC (H.265)", vbit=60, abit=320),
    "High - 1440p, 60 fps, 20 Mbps": dict(res="1440p", fps=60, hdr=False, codec="HEVC (H.265)", vbit=20, abit=256),
    "Balanced - 1080p, 60 fps, 12 Mbps": dict(res="1080p", fps=60, hdr=False, codec="H.264", vbit=12, abit=192),
    "Data saver - 720p, 30 fps, 5 Mbps": dict(res="720p", fps=30, hdr=False, codec="H.264", vbit=5, abit=128),
}
CUSTOM = "Custom"
RESOLUTIONS = {
    "Native (screen size)": None,
    "2160p (4K)": (3840, 2160),
    "1440p": (2560, 1440),
    "1080p": (1920, 1080),
    "720p": (1280, 720),
}
CODECS = ["HEVC (H.265)", "H.264"]
LATENCY = {"Low (1 s segments)": 1, "Stable (2 s segments)": 2}
AUDIO_BITRATES = [320, 256, 192, 128]

DEFAULTS = dict(preset="Ultra - 4K, 60 fps, 30 Mbps", **PRESETS["Ultra - 4K, 60 fps, 30 Mbps"],
                latency="Low (1 s segments)", cursor=True, mute_pc=True, av_offset_ms=0, monitor=0,
                tv="", manual_ip="", port=8765)


def log(msg):
    line = time.strftime("%H:%M:%S ") + msg
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


# --------------------------------------------------------------------------- FFmpeg

def find_ffmpeg():
    candidates = [
        os.path.join(APP_DIR, "ffmpeg", "bin", "ffmpeg.exe"),
        os.path.join(APP_DIR, "ffmpeg.exe"),
        shutil.which("ffmpeg"),
        os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Links\ffmpeg.exe"),
    ]
    pkgs = os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Packages")
    if os.path.isdir(pkgs):
        for d in os.listdir(pkgs):
            if "ffmpeg" in d.lower():
                for root, _, files in os.walk(os.path.join(pkgs, d)):
                    if "ffmpeg.exe" in files:
                        candidates.append(os.path.join(root, "ffmpeg.exe"))
    for c in candidates:
        if c and os.path.isfile(c):
            return c
    return None


def run_quiet(args, timeout=20):
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                           creationflags=CREATE_NO_WINDOW, errors="replace")
        return p.returncode, p.stdout + p.stderr
    except (subprocess.TimeoutExpired, OSError) as e:
        return -1, str(e)


def probe_monitors(ffmpeg):
    """Return [(index, width, height)] for each screen Desktop Duplication can capture."""
    mons = []
    for i in range(6):
        rc, out = run_quiet([ffmpeg, "-hide_banner", "-f", "lavfi", "-i", f"ddagrab=output_idx={i}",
                             "-frames:v", "1", "-f", "null", "-"], timeout=10)
        m = re.search(r"Video: .*?(\d{3,5})x(\d{3,5})", out)
        if rc != 0 or not m:
            break
        mons.append((i, int(m.group(1)), int(m.group(2))))
    return mons


def probe_encoders(ffmpeg):
    """Return {name: {'ok': bool, 'tenbit': bool}} for encoders that actually work here."""
    order = ["hevc_qsv", "hevc_nvenc", "hevc_amf", "h264_qsv", "h264_nvenc", "h264_amf", "libx265", "libx264"]
    res = {}
    for enc in order:
        base = [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                "color=black:s=1280x720:r=30", "-frames:v", "5"]
        rc, _ = run_quiet(base + ["-pix_fmt", "nv12" if "264" in enc or "265" not in enc else "yuv420p",
                                  "-c:v", enc, "-f", "null", "-"])
        if rc != 0 and enc.startswith("lib"):
            rc, _ = run_quiet(base + ["-pix_fmt", "yuv420p", "-c:v", enc, "-f", "null", "-"])
        if rc != 0:
            continue
        tenbit = False
        if enc.startswith("hevc") or enc == "libx265":
            pf = "yuv420p10le" if enc == "libx265" else "p010le"
            rc10, _ = run_quiet(base + ["-pix_fmt", pf, "-c:v", enc, "-profile:v", "main10", "-f", "null", "-"])
            tenbit = rc10 == 0
        res[enc] = {"tenbit": tenbit}
    return res


def pick_encoder(encoders, codec, hdr):
    want = ["hevc_qsv", "hevc_nvenc", "hevc_amf", "libx265"] if codec.startswith("HEVC") else \
           ["h264_qsv", "h264_nvenc", "h264_amf", "libx264"]
    for e in want:
        if e in encoders and (not hdr or encoders[e]["tenbit"]):
            return e
    return None


def fit_size(sw, sh, box):
    if box is None:
        w, h = sw, sh
    else:
        s = min(box[0] / sw, box[1] / sh)
        w, h = sw * s, sh * s
    return max(2, int(round(w / 2)) * 2), max(2, int(round(h / 2)) * 2)


def build_ffmpeg_cmd(ffmpeg, cfg, enc, src, audio_fmt, mode, direct_audio_port=None):
    """mode: 'gpu' keeps frames on the GPU (fast); 'cpu' converts on the CPU (compatible)."""
    fps, seg, hdr = int(cfg["fps"]), LATENCY[cfg["latency"]], bool(cfg["hdr"])
    direct = direct_audio_port is not None
    if direct:
        seg = 1  # one key frame per second so the TV can recover quickly
    W, H = fit_size(src[1], src[2], RESOLUTIONS[cfg["res"]])
    grab = (f"ddagrab=output_idx={src[0]}:framerate={fps}:draw_mouse={1 if cfg['cursor'] else 0}"
            f":output_fmt={'10bit' if hdr else '8bit'}")
    if mode == "gpu" and enc.endswith("_qsv"):
        vf = f"hwmap=derive_device=qsv,format=qsv,vpp_qsv=w={W}:h={H}:format=nv12:out_range=tv:out_color_matrix=bt709"
    elif mode == "gpu":
        vf = None  # NVENC / AMF take the D3D11 desktop texture directly (native size, SDR only)
    else:
        matrix = "bt2020" if hdr else "bt709"
        vf = (f"hwdownload,format={'x2bgr10' if hdr else 'bgra'},"
              f"scale={W}:{H}:flags=bicubic:out_color_matrix={matrix}:out_range=tv,"
              f"format={'p010le' if hdr else 'nv12'}")
        if enc == "libx265" and hdr:
            vf = vf.replace("p010le", "yuv420p10le")
        elif enc.startswith("lib"):
            vf = vf.replace("nv12", "yuv420p")

    tags = ("setparams=range=tv:color_primaries=bt2020:color_trc=smpte2084:colorspace=bt2020nc" if hdr else
            "setparams=range=tv:color_primaries=bt709:color_trc=bt709:colorspace=bt709")
    vf = f"{vf},{tags}" if vf else None
    rate, ch = audio_fmt
    vb = int(cfg["vbit"])
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "warning", "-stats", "-stats_period", "1", "-y",
           "-f", "lavfi", "-i", grab]
    off = int(cfg.get("av_offset_ms", 0) or 0)
    if off:
        cmd += ["-itsoffset", f"{off / 1000:.3f}"]
    cmd += ["-f", "s16le", "-ar", str(rate), "-ch_layout", {1: "mono", 2: "stereo", 6: "5.1", 8: "7.1"}.get(ch, f"{ch}c"), "-i", "pipe:0"]
    inputs_end = len(cmd)
    if vf:
        cmd += ["-vf", vf]
    cmd += ["-c:v", enc, "-b:v", f"{vb}M", "-maxrate", f"{int(vb * 1.5)}M", "-bufsize", f"{vb * 2}M",
            "-g", str(fps * seg), "-force_key_frames", f"expr:gte(t,n_forced*{seg})"]
    if enc.endswith("_qsv"):
        cmd += ["-preset", "veryfast", "-async_depth", "4", "-forced_idr", "1", "-bf", "0"]
    elif enc.endswith("_nvenc"):
        cmd += ["-preset", "p4", "-tune", "ll", "-rc", "vbr", "-forced-idr", "1"]
    elif enc.endswith("_amf"):
        cmd += ["-usage", "lowlatency", "-quality", "speed", "-rc", "vbr_peak"]
    else:
        cmd += ["-preset", "veryfast", "-tune", "zerolatency"]
    if hdr:
        cmd += ["-profile:v", "main10", "-color_primaries", "bt2020", "-color_trc", "smpte2084",
                "-colorspace", "bt2020nc", "-color_range", "tv"]
        if enc == "libx265":
            cmd += ["-x265-params", "hdr10=1:repeat-headers=1:colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc"]
    else:
        cmd += ["-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-color_range", "tv"]
        if "264" in enc:
            cmd += ["-profile:v", "high"]
    if ("hevc" in enc or enc == "libx265") and not direct:
        cmd += ["-tag:v", "hvc1"]
    vopts = cmd[inputs_end:] + ["-threads", "0"]
    del cmd[inputs_end:]
    cmd[1:1] = ["-filter_threads", str(max(2, (os.cpu_count() or 4) - 2))]
    aopts = ["-af", "aresample=async=1000", "-c:a", "aac", "-b:a", f"{int(cfg['abit'])}k", "-ar", "48000", "-ac", "2"]
    if not direct:
        cmd += ["-map", "0:v", "-map", "1:a"] + vopts + aopts + [
            "-f", "hls", "-hls_time", str(seg), "-hls_list_size", "10", "-hls_delete_threshold", "10",
            "-hls_flags", "delete_segments+independent_segments+omit_endlist",
            "-hls_segment_type", "fmp4", "-hls_fmp4_init_filename", "init.mp4",
            "-hls_segment_filename", "seg_%05d.m4s", "stream.m3u8"]
    else:
        hevc = "hevc" in enc or enc == "libx265"
        cmd += ["-map", "0:v"] + vopts + [
            "-bsf:v", "hevc_metadata=aud=insert" if hevc else "h264_metadata=aud=insert",
            "-flush_packets", "1", "-f", "hevc" if hevc else "h264", "pipe:1",
            "-map", "1:a"] + aopts + ["-flush_packets", "1", "-f", "adts", f"tcp://127.0.0.1:{direct_audio_port}"]
    return cmd, (W, H)


# --------------------------------------------------------------------------- Windows HDR state

def windows_hdr_states():
    """Return a list of booleans (one per active display path): is Windows HDR switched on?"""
    try:
        user32 = ctypes.windll.user32
        n_paths, n_modes = ctypes.c_uint32(), ctypes.c_uint32()
        QDC_ONLY_ACTIVE_PATHS = 2
        if user32.GetDisplayConfigBufferSizes(QDC_ONLY_ACTIVE_PATHS, ctypes.byref(n_paths), ctypes.byref(n_modes)):
            return []
        paths = (ctypes.c_byte * (72 * n_paths.value))()
        modes = (ctypes.c_byte * (64 * n_modes.value))()
        if user32.QueryDisplayConfig(QDC_ONLY_ACTIVE_PATHS, ctypes.byref(n_paths), paths,
                                     ctypes.byref(n_modes), modes, None):
            return []
        raw = bytes(paths)
        states = []
        for i in range(n_paths.value):
            low, high, tid = struct.unpack_from("<IiI", raw, i * 72 + 20)
            # DISPLAYCONFIG_GET_ADVANCED_COLOR_INFO = 9; header(20) + value + encoding + bpc = 32 bytes
            buf = (ctypes.c_byte * 32)()
            struct.pack_into("<IIIiI", buf, 0, 9, 32, low, high, tid)
            if user32.DisplayConfigGetDeviceInfo(buf) == 0:
                value = struct.unpack_from("<I", bytes(buf), 20)[0]
                states.append(bool(value & 0x2))  # advancedColorEnabled
            else:
                states.append(False)
        return states
    except Exception as e:  # noqa: BLE001
        log(f"HDR query failed: {e}")
        return []


# --------------------------------------------------------------------------- System audio

class AudioPump(threading.Thread):
    """Captures whatever the PC is playing (WASAPI loopback) and feeds raw PCM to FFmpeg.
    Fills silence when nothing is playing, so the video never stalls."""

    def __init__(self):
        super().__init__(daemon=True)
        import pyaudiowpatch as pyaudio
        self.pa_mod = pyaudio
        self.pa = pyaudio.PyAudio()
        wasapi = self.pa.get_host_api_info_by_type(pyaudio.paWASAPI)
        spk = self.pa.get_device_info_by_index(wasapi["defaultOutputDevice"])
        if not spk.get("isLoopbackDevice"):
            for lb in self.pa.get_loopback_device_info_generator():
                if spk["name"] in lb["name"]:
                    spk = lb
                    break
            else:
                raise RuntimeError("No loopback device found for the default speakers.")
        self.device = spk
        self.rate = int(spk["defaultSampleRate"])
        self.channels = max(1, int(spk["maxInputChannels"]))
        self.out = None
        self.stop_evt = threading.Event()

    @property
    def fmt(self):
        return self.rate, self.channels

    def run(self):
        pa = self.pa_mod
        stream = self.pa.open(format=pa.paInt16, channels=self.channels, rate=self.rate, input=True,
                              input_device_index=self.device["index"], frames_per_buffer=480)
        frame_bytes = 2 * self.channels
        start = time.perf_counter()
        written = 0
        try:
            while not self.stop_evt.is_set():
                avail = stream.get_read_available()
                if avail > 0:
                    data = stream.read(avail, exception_on_overflow=False)
                    # drop backlog (e.g. while FFmpeg was still starting) to keep A/V in sync
                    if avail > self.rate // 5:
                        data = data[-(self.rate // 20) * frame_bytes:]
                        start = time.perf_counter() - (written + len(data) // frame_bytes) / self.rate
                    self.out.write(data)
                    written += len(data) // frame_bytes
                else:
                    due = int((time.perf_counter() - start) * self.rate)
                    lag = due - written
                    if lag > self.rate * 0.03:
                        self.out.write(b"\x00" * (lag * frame_bytes))
                        written += lag
                    time.sleep(0.004)
        except (BrokenPipeError, OSError, ValueError):
            pass
        finally:
            try:
                stream.stop_stream()
                stream.close()
            except Exception:  # noqa: BLE001
                pass
            self.pa.terminate()

    def stop(self):
        self.stop_evt.set()


# --------------------------------------------------------------------------- LAN web server

def read_shared(path):
    """Read a file without blocking FFmpeg from replacing it (FILE_SHARE_DELETE on Windows)."""
    k32 = ctypes.windll.kernel32
    k32.CreateFileW.restype = ctypes.c_void_p
    h = k32.CreateFileW(path, 0x80000000, 7, None, 3, 0x80, None)  # GENERIC_READ, share all, OPEN_EXISTING
    if h in (None, ctypes.c_void_p(-1).value):
        return None
    try:
        chunks, buf, n = [], ctypes.create_string_buffer(65536), ctypes.c_uint32()
        while k32.ReadFile(ctypes.c_void_p(h), buf, 65536, ctypes.byref(n), None) and n.value:
            chunks.append(buf.raw[:n.value])
        return b"".join(chunks)
    finally:
        k32.CloseHandle(ctypes.c_void_p(h))


class StreamHandler(http.server.SimpleHTTPRequestHandler):
    extensions_map = {**http.server.SimpleHTTPRequestHandler.extensions_map,
                      ".m3u8": "application/vnd.apple.mpegurl", ".m4s": "video/iso.segment",
                      ".mp4": "video/mp4"}

    def end_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Cache-Control", "no-cache" if self.path.endswith(".m3u8") else "max-age=60")
        super().end_headers()

    def do_GET(self):
        if self.path.split("?")[0].endswith(".m3u8"):
            # Serve the live playlist with a start hint so the TV joins near the live edge
            body = read_shared(os.path.join(self.directory, "stream.m3u8"))
            if body is None:
                self.send_error(404)
                return
            seg = re.search(rb"#EXT-X-TARGETDURATION:(\d+)", body)
            offset = 3 * int(seg.group(1)) if seg else 3
            body = body.replace(b"#EXT-X-MAP", b"#EXT-X-START:TIME-OFFSET=-%d,PRECISE=YES\n#EXT-X-MAP" % offset, 1)
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        super().do_GET()

    def do_OPTIONS(self):
        self.send_response(204)
        self.end_headers()

    def log_message(self, fmt, *args):
        if os.environ.get("TVCAST_DEBUG"):
            log("http " + self.client_address[0] + " " + (fmt % args))


class StreamServer:
    def __init__(self, port):
        self.dir = tempfile.mkdtemp(prefix="stormcast_")
        handler = partial(StreamHandler, directory=self.dir)
        try:
            self.httpd = http.server.ThreadingHTTPServer(("0.0.0.0", port), handler)
        except OSError:
            self.httpd = http.server.ThreadingHTTPServer(("0.0.0.0", 0), handler)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def reset_dir(self):
        for f in os.listdir(self.dir):
            try:
                os.remove(os.path.join(self.dir, f))
            except OSError:
                pass

    def close(self):
        self.httpd.shutdown()
        shutil.rmtree(self.dir, ignore_errors=True)


def local_ip_for(host):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((host, 8009))
        return s.getsockname()[0]
    finally:
        s.close()


# --------------------------------------------------------------------------- Casting session

class CastSession:
    def __init__(self, app, cfg, cast, src, ffmpeg, encoders):
        self.app, self.cfg, self.cast, self.src = app, cfg, cast, src
        self.ffmpeg, self.encoders = ffmpeg, encoders
        self.proc = None
        self.audio = None
        self.server = None
        self.stopped = threading.Event()

    def status(self, text):
        self.app.q.put(("status", text))

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    def _launch(self, enc, mode):
        self.server.reset_dir()
        self.audio = AudioPump()
        cmd, size = build_ffmpeg_cmd(self.ffmpeg, self.cfg, enc, self.src, self.audio.fmt, mode)
        log("ffmpeg: " + subprocess.list2cmdline(cmd))
        self.proc = subprocess.Popen(cmd, cwd=self.server.dir, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.PIPE, bufsize=0, creationflags=CREATE_NO_WINDOW)
        self.audio.out = self.proc.stdin
        self.audio.start()
        threading.Thread(target=self._read_stats, args=(self.proc,), daemon=True).start()
        return size

    def _wait_ready(self, segs_needed, timeout=25):
        m3u8 = os.path.join(self.server.dir, "stream.m3u8")
        t0 = time.time()
        while time.time() - t0 < timeout and not self.stopped.is_set():
            if self.proc.poll() is not None:
                return False
            body = read_shared(m3u8)
            if body and body.count(b"#EXTINF") >= segs_needed:
                return True
            time.sleep(0.2)
        return False

    def _kill_pipeline(self):
        if self.audio:
            self.audio.stop()
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.stdin.close()
            except OSError:
                pass
            try:
                self.proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self.proc.kill()

    def _run(self):
        try:
            cfg = self.cfg
            hdr = bool(cfg["hdr"])
            codec = "HEVC (H.265)" if hdr else cfg["codec"]
            enc = pick_encoder(self.encoders, codec, hdr)
            if not enc:
                raise RuntimeError(f"No working {codec}{' 10-bit' if hdr else ''} encoder was found on this PC.")
            self.status("Connecting to the TV...")
            self.cast.wait(timeout=15)
            host = self.cast.cast_info.host
            self.server = StreamServer(int(cfg.get("port", 8765)))
            url = f"http://{local_ip_for(host)}:{self.server.port}/stream.m3u8"

            W, H = fit_size(self.src[1], self.src[2], RESOLUTIONS[cfg["res"]])
            modes = ["gpu", "cpu"]
            if hdr or (not enc.endswith("_qsv") and ((W, H) != (self.src[1], self.src[2]) or enc.startswith("lib"))):
                modes = ["cpu"]
            ready = False
            for mode in modes:
                self.status(f"Starting encoder ({enc}, {mode.upper()} path)...")
                size = self._launch(enc, mode)
                if self._wait_ready(4):
                    ready = True
                    break
                self._kill_pipeline()
                if self.stopped.is_set():
                    return
                log(f"{mode} path failed: {self.app.last_ffmpeg_error}")
            if not ready:
                raise RuntimeError("The encoder could not start.\n\n" + (self.app.last_ffmpeg_error or ""))

            self.status("Sending stream to the TV (the picture appears in about 15 seconds)...")
            mc = self.cast.media_controller
            title = f"PC screen - {size[0]}x{size[1]} {'HDR10' if hdr else 'SDR'} {cfg['fps']} fps"
            kwargs = dict(title=title, stream_type="LIVE", autoplay=True)
            info = {"hlsSegmentFormat": "fmp4", "hlsVideoSegmentFormat": "fmp4"}
            try:
                mc.play_media(url, "application/vnd.apple.mpegurl", media_info=info, **kwargs)
            except TypeError:
                mc.play_media(url, "application/vnd.apple.mpegurl", **kwargs)
            mc.block_until_active(timeout=20)
            self.app.q.put(("casting", f"Casting {size[0]}x{size[1]} {'HDR10' if hdr else 'SDR'} "
                                       f"{cfg['fps']} fps · {enc} · {cfg['vbit']} Mbps → {self.cast.name}"))
            log(f"casting {url} to {self.cast.name}")
            while not self.stopped.wait(2):
                if self.proc.poll() is not None:
                    raise RuntimeError("The encoder stopped unexpectedly.\n\n" + (self.app.last_ffmpeg_error or ""))
                st = mc.status
                if st and st.player_state:
                    self.app.q.put(("tvstate", st.player_state))
        except Exception as e:  # noqa: BLE001
            log(f"error: {e!r}")
            if not self.stopped.is_set():
                self.app.q.put(("error", str(e)))
        finally:
            self._kill_pipeline()

    def _read_stats(self, proc):
        buf = b""
        while True:
            chunk = proc.stderr.read(256)
            if not chunk:
                break
            buf += chunk
            parts = re.split(rb"[\r\n]", buf)
            buf = parts.pop()
            for p in parts:
                line = p.decode("utf-8", "replace").strip()
                if not line:
                    continue
                if line.startswith("frame=") or "fps=" in line and "bitrate=" in line:
                    self.app.q.put(("stats", line))
                else:
                    self.app.last_ffmpeg_error = (self.app.last_ffmpeg_error + "\n" + line)[-1500:]
                    log("ffmpeg> " + line)

    def stop(self):
        self.stopped.set()
        try:
            self.cast.quit_app()
        except Exception:  # noqa: BLE001
            pass
        self._kill_pipeline()
        if self.server:
            self.server.close()


class DirectSession(CastSession):
    """PC -> StormCast app on the TV (or a phone): direct low-delay stream, no Google Cast."""

    def __init__(self, app, cfg, device, src, ffmpeg, encoders):
        super().__init__(app, cfg, None, src, ffmpeg, encoders)
        self.device = device
        self.sender = None

    def _run(self):
        try:
            cfg = self.cfg
            hdr = bool(cfg["hdr"])
            codec = "HEVC (H.265)" if hdr else cfg["codec"]
            if not self.device.get("hevc", True):
                codec, hdr = "H.264", False
            enc = pick_encoder(self.encoders, codec, hdr)
            if not enc:
                raise RuntimeError(f"No working {codec} encoder was found on this PC.")
            W, H = fit_size(self.src[1], self.src[2], RESOLUTIONS[cfg["res"]])
            note = ""
            modes = ["gpu", "cpu"]
            if hdr or (not enc.endswith("_qsv") and ((W, H) != (self.src[1], self.src[2]) or enc.startswith("lib"))):
                modes = ["cpu"]
            name = self.device["name"]
            for i, mode in enumerate(modes):
                self.status(f"Connecting to {name}…")
                self.sender = fastcast.DirectSender(self.device["host"], int(self.device.get("port", fastcast.STREAM_PORT)),
                                                    "hevc" if "hevc" in enc or enc == "libx265" else "h264", (W, H),
                                                    int(cfg["fps"]), lambda m: self.app.q.put(("error", m)))
                self.audio = AudioPump()
                cmd, size = build_ffmpeg_cmd(self.ffmpeg, cfg, enc, self.src, self.audio.fmt, mode,
                                             direct_audio_port=self.sender.audio_port)
                log("ffmpeg (direct): " + subprocess.list2cmdline(cmd))
                self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                             bufsize=0, creationflags=CREATE_NO_WINDOW)
                self.audio.out = self.proc.stdin
                self.audio.start()
                threading.Thread(target=self._read_stats, args=(self.proc,), daemon=True).start()
                self.sender.connect(socket.gethostname())
                t0 = time.time()
                first = self.proc.stdout.read(1)
                if first:
                    break
                self._kill_pipeline()
                self.sender.stop()
                if i == len(modes) - 1 or self.stopped.is_set():
                    raise RuntimeError("The encoder could not start.\n\n" + (self.app.last_ffmpeg_error or ""))
            self.app.q.put(("casting", f"Casting {W}x{H} {'HDR10' if hdr else 'SDR'} {cfg['fps']} fps · {enc} · "
                                       f"{cfg['vbit']} Mbps → {name} (direct, low delay){note}"))

            class Prefixed:
                def __init__(self, first, f):
                    self.first, self.f = first, f
                def read(self, n):
                    if self.first:
                        b, self.first = self.first, b""
                        return b
                    return self.f.read(n)
            self.sender.feed_video(Prefixed(first, self.proc.stdout))
            if not self.stopped.is_set():
                raise RuntimeError("The encoder stopped unexpectedly.\n\n" + (self.app.last_ffmpeg_error or ""))
        except ConnectionRefusedError:
            self.app.q.put(("error", f"{self.device['name']} is not receiving. Open StormCast on it so it is ready to receive."))
        except Exception as e:  # noqa: BLE001
            log(f"direct error: {e!r}")
            if not self.stopped.is_set():
                self.app.q.put(("error", str(e)))
        finally:
            self._kill_pipeline()
            if self.sender:
                self.sender.stop()

    def stop(self):
        self.stopped.set()
        if self.sender:
            self.sender.stop()
        self._kill_pipeline()


# --------------------------------------------------------------------------- GUI

C = dict(bg="#0B1020", card="#151B34", card2="#1E2650", field="#232C5A", border="#2E3A74", fg="#EEF2FF",
         muted="#9AA4D4", yellow="#FFD60A", orange="#FB923C", pink="#F472B6", purple="#A78BFA",
         cyan="#22D3EE", green="#34D399", red="#F87171")


def _shade(hex_color, f):
    r, g, b = (int(hex_color[i:i + 2], 16) for i in (1, 3, 5))
    if f > 0:
        r, g, b = (int(v + (255 - v) * f) for v in (r, g, b))
    else:
        r, g, b = (int(v * (1 + f)) for v in (r, g, b))
    return "#%02x%02x%02x" % (r, g, b)


class StormButton(tk.Label):
    """Flat coloured button with hover; turns red while its text starts with 'Stop'."""

    def __init__(self, parent, text, color, command, small=False, stop_color=None, stop_word="Stop"):
        self.base, self.stop_color, self.stop_word, self.command = color, stop_color or C["red"], stop_word, command
        self.enabled, self.hover = True, False
        big = ("Segoe UI Black", 14) if not small else ("Segoe UI Semibold", 10)
        super().__init__(parent, text=text, font=big, cursor="hand2", padx=12 if small else 18,
                         pady=4 if small else 12)
        self.bind("<Enter>", lambda e: self._set_hover(True))
        self.bind("<Leave>", lambda e: self._set_hover(False))
        self.bind("<Button-1>", lambda e: self.enabled and self.command())
        self._paint()

    def _set_hover(self, on):
        self.hover = on
        self._paint()

    def _paint(self):
        col = self.stop_color if str(self.cget("text")).startswith(self.stop_word) else self.base
        if not self.enabled:
            col = C["border"]
        super().configure(bg=_shade(col, 0.25) if self.hover and self.enabled else col,
                          fg=C["bg"] if self.enabled else C["muted"])

    def configure(self, cnf=None, **kw):
        if "state" in kw:
            self.enabled = kw.pop("state") != "disabled"
        res = super().configure(cnf, **kw)
        self._paint()
        return res

    config = configure

    def state(self, flags):
        self.configure(state="disabled" if "disabled" in flags else "normal")


class PresetChip(tk.Frame):
    """Clickable quality preset card: name + details, filled with its colour when chosen."""

    def __init__(self, parent, app, name, color):
        super().__init__(parent, cursor="hand2", highlightthickness=2)
        self.app, self.name, self.color = app, name, color
        title, _, detail = name.partition(" - ")
        self.t = tk.Label(self, text=title, font=("Segoe UI Semibold", 10), anchor="w")
        self.d = tk.Label(self, text=detail or "your own settings", font=("Segoe UI", 8), anchor="w",
                          justify="left", wraplength=app.px(130))
        self.t.pack(fill="x", padx=app.px(8), pady=(app.px(5), 0))
        self.d.pack(fill="x", padx=app.px(8), pady=(0, app.px(6)))
        for w in (self, self.t, self.d):
            w.bind("<Button-1>", self._click)
        self.paint(False)

    def _click(self, _e):
        if self.name in PRESETS:
            self.app.preset_var.set(self.name)
            self.app._apply_preset()

    def paint(self, on):
        bg = self.color if on else C["card2"]
        self.configure(bg=bg, highlightbackground=self.color if on else C["border"],
                       highlightcolor=self.color)
        self.t.configure(bg=bg, fg=C["bg"] if on else self.color)
        self.d.configure(bg=bg, fg=C["bg"] if on else C["muted"])

class App:
    def __init__(self, root):
        self.root = root
        self.q = queue.Queue()
        self.cfg = dict(DEFAULTS)
        try:
            with open(SETTINGS_FILE, encoding="utf-8") as f:
                self.cfg.update(json.load(f))
        except (OSError, ValueError):
            pass
        self.ffmpeg = find_ffmpeg()
        self.encoders = {}
        self.monitors = []
        self.casts = {}
        self.directs = {}
        self.browser = None
        self.session = None
        self.last_ffmpeg_error = ""
        self._loading_preset = False
        self._build_ui()
        self.root.after(100, self._poll)
        threading.Thread(target=self._startup_probe, daemon=True).start()
        self.refresh_tvs()

    # ---- layout
    def _build_ui(self):
        r = self.root
        r.title("StormCast - share your screen over Wi-Fi")
        self.s = max(1.0, r.winfo_fpixels("1i") / 96.0)          # DPI scale for pixel sizes
        px = self.px
        r.geometry(f"{px(1040)}x{px(760)}")
        r.minsize(px(420), px(420))
        r.configure(bg=C["bg"])
        try:
            r.iconbitmap(default=os.path.join(APP_DIR, "assets", "stormcast.ico"))
        except tk.TclError:
            pass
        self._style()
        self._wraps = []          # (label, share of the content width) - re-wrapped on resize

        # header: gradient bar with logo and name
        self.header = tk.Canvas(r, height=px(92), highlightthickness=0, bd=0, bg=C["bg"])
        self.header.pack(fill="x")
        self.logo = None
        try:
            img = tk.PhotoImage(file=os.path.join(APP_DIR, "assets", "stormcast.png"))
            self.logo = img.subsample(max(1, round(256 / px(64))))
        except tk.TclError:
            pass
        self.header.bind("<Configure>", lambda e: self._draw_header())

        # tab pills
        bar = tk.Frame(r, bg=C["bg"])
        bar.pack(fill="x", padx=px(18), pady=(px(12), px(4)))
        self.tab_btns = {}
        for key, text, color in (("tv", "🖥  PC → TV", C["yellow"]), ("phone", "📱  Phone → PC", C["cyan"])):
            b = tk.Label(bar, text=text, font=("Segoe UI Semibold", 11), padx=px(18), pady=px(7), cursor="hand2")
            b.pack(side="left", padx=(0, px(8)))
            b.bind("<Button-1>", lambda e, k=key: self._show_tab(k))
            b.color = color
            self.tab_btns[key] = b
        self.wifi_lbl = tk.Label(bar, text="All devices on the same Wi-Fi  ·  sound goes with the picture",
                                 bg=C["bg"], fg=C["muted"], font=("Segoe UI", 9))
        self.wifi_lbl.pack(side="right")

        # scrollable body
        holder = tk.Frame(r, bg=C["bg"])
        holder.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(holder, bg=C["bg"], highlightthickness=0, bd=0)
        sb = ttk.Scrollbar(holder, orient="vertical", command=self.canvas.yview, style="Storm.Vertical.TScrollbar")
        def autohide(lo, hi):          # only show the scrollbar when the content does not fit
            if float(lo) <= 0.0 and float(hi) >= 1.0:
                sb.pack_forget()
            elif not sb.winfo_ismapped():
                sb.pack(side="right", fill="y", before=self.canvas)
            sb.set(lo, hi)
        self.canvas.configure(yscrollcommand=autohide)
        self.canvas.pack(side="left", fill="both", expand=True)
        self.body = tk.Frame(self.canvas, bg=C["bg"])
        self.body_id = self.canvas.create_window(0, 0, window=self.body, anchor="nw")
        self.body.bind("<Configure>", lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", self._on_resize)
        r.bind_all("<MouseWheel>", self._on_wheel)

        self.tab_tv = tk.Frame(self.body, bg=C["bg"])
        self.tab_phone = tk.Frame(self.body, bg=C["bg"])
        self._build_tv_tab(self.tab_tv)
        self._build_phone_tab(self.tab_phone)
        self._show_tab("tv")
        r.protocol("WM_DELETE_WINDOW", self.on_close)

    def px(self, n):
        return int(round(n * self.s))

    def _style(self):
        st = ttk.Style()
        st.theme_use("clam")
        st.configure(".", background=C["card"], foreground=C["fg"], fieldbackground=C["field"],
                     bordercolor=C["border"], lightcolor=C["field"], darkcolor=C["field"],
                     troughcolor=C["field"], focuscolor=C["yellow"], font=("Segoe UI", 10))
        st.configure("TCombobox", arrowcolor=C["yellow"], background=C["field"], padding=self.px(5),
                     arrowsize=self.px(13))
        st.map("TCombobox", fieldbackground=[("readonly", C["field"])], foreground=[("readonly", C["fg"])],
               selectbackground=[("readonly", C["field"])], selectforeground=[("readonly", C["fg"])],
               bordercolor=[("focus", C["yellow"]), ("hover", C["purple"])], arrowcolor=[("hover", "#ffffff")])
        st.configure("TEntry", padding=self.px(5), insertcolor=C["fg"])
        st.map("TEntry", bordercolor=[("focus", C["yellow"])])
        st.configure("TSpinbox", arrowcolor=C["yellow"], padding=self.px(4), insertcolor=C["fg"], arrowsize=self.px(11))
        st.configure("TCheckbutton", background=C["card"], foreground=C["fg"], indicatorbackground=C["field"],
                     indicatorforeground=C["bg"], indicatormargin=self.px(4), padding=self.px(2),
                     indicatorsize=self.px(15))
        st.map("TCheckbutton", indicatorbackground=[("selected", C["yellow"]), ("active", C["border"])],
               background=[("active", C["card"])], foreground=[("disabled", C["muted"])])
        st.configure("Horizontal.TScale", background=C["yellow"], troughcolor=C["field"],
                     bordercolor=C["card"], lightcolor=C["yellow"], darkcolor=C["orange"],
                     sliderlength=self.px(22), sliderthickness=self.px(18), gripcount=0)
        st.configure("Storm.Vertical.TScrollbar", arrowsize=self.px(14), background=C["card2"], troughcolor=C["bg"],
                     bordercolor=C["bg"], arrowcolor=C["muted"], lightcolor=C["card2"], darkcolor=C["card2"])
        r = self.root
        for k, v in (("*TCombobox*Listbox.background", C["field"]), ("*TCombobox*Listbox.foreground", C["fg"]),
                     ("*TCombobox*Listbox.selectBackground", C["yellow"]),
                     ("*TCombobox*Listbox.selectForeground", C["bg"]), ("*TCombobox*Listbox.font", ("Segoe UI", 10))):
            r.option_add(k, v)

    def _draw_header(self):
        c, px = self.header, self.px
        w, h = c.winfo_width(), c.winfo_height()
        c.delete("all")
        stops = [(0.0, (0x4F, 0x46, 0xE5)), (0.55, (0x93, 0x33, 0xEA)), (1.0, (0xF5, 0x9E, 0x0B))]
        step = max(2, w // 160)
        for x in range(0, w, step):
            t = x / max(1, w - 1)
            for (t0, a), (t1, b) in zip(stops, stops[1:]):
                if t0 <= t <= t1:
                    f = (t - t0) / (t1 - t0)
                    col = "#%02x%02x%02x" % tuple(int(a[i] + (b[i] - a[i]) * f) for i in range(3))
                    break
            c.create_rectangle(x, 0, x + step, h, fill=col, outline=col)
        x = px(18)
        if self.logo:
            c.create_image(x, h // 2, image=self.logo, anchor="w")
            x += self.logo.width() + px(14)
        c.create_text(x, h // 2 - px(10), text="Storm", anchor="w", fill="#ffffff", font=("Segoe UI Black", 22))
        tw = c.bbox(c.find_all()[-1])[2]
        c.create_text(tw, h // 2 - px(10), text="Cast", anchor="w", fill=C["yellow"], font=("Segoe UI Black", 22))
        c.create_text(x + px(2), h // 2 + px(20), anchor="w", fill="#E0E7FF", font=("Segoe UI", 10),
                      text="PC → TV  ·  Phone → TV  ·  Phone → PC   —   up to 4K HDR, with sound")
        free = max(c.bbox(i)[2] for i in c.find_all()) + px(30)
        for i, (fx, fy) in enumerate(((0.25, 0.2), (0.55, 0.62), (0.85, 0.22))):  # little storm bolts
            if w - free < px(60):
                break
            bx, by, k = free + (w - free) * fx, h * fy, px(7) * (1.2 if i == 1 else 1)
            c.create_polygon(bx, by, bx + k, by, bx + k * 0.3, by + k * 1.1, bx + k * 1.1, by + k * 1.1,
                             bx - k * 0.6, by + k * 2.8, bx - k * 0.1, by + k * 1.5, bx - k * 0.8, by + k * 1.5,
                             fill="#FFE97A", outline="")

    def _show_tab(self, key):
        self.current_tab = key
        for k, b in self.tab_btns.items():
            on = k == key
            b.configure(bg=b.color if on else C["card2"], fg=C["bg"] if on else C["fg"])
        self.tab_tv.pack_forget()
        self.tab_phone.pack_forget()
        (self.tab_tv if key == "tv" else self.tab_phone).pack(fill="both", expand=True, padx=self.px(18), pady=self.px(8))
        self.canvas.yview_moveto(0)
        self.root.after_idle(self._relayout)

    def _on_wheel(self, e):
        if self.canvas.bbox("all") and self.body.winfo_height() > self.canvas.winfo_height():
            self.canvas.yview_scroll(int(-e.delta / 120) * 3, "units")

    def _on_resize(self, e):
        self.canvas.itemconfigure(self.body_id, width=e.width)
        if getattr(self, "_last_w", None) != e.width:
            self._last_w = e.width
            self._relayout()

    def card(self, parent, title, accent, icon=""):
        px = self.px
        outer = tk.Frame(parent, bg=C["card"], highlightthickness=1, highlightbackground=C["border"])
        tk.Frame(outer, bg=accent, height=px(4)).pack(fill="x")
        tk.Label(outer, text=f"{icon}  {title}" if icon else title, bg=C["card"], fg=accent,
                 font=("Segoe UI Semibold", 12)).pack(anchor="w", padx=px(16), pady=(px(10), px(4)))
        inner = tk.Frame(outer, bg=C["card"])
        inner.pack(fill="both", expand=True, padx=px(16), pady=(0, px(14)))
        return outer, inner

    def lbl(self, parent, text="", muted=False, wrap=None, **kw):
        kw.setdefault("font", ("Segoe UI", 9 if muted else 10))
        l = tk.Label(parent, text=text, bg=kw.pop("bg", C["card"]), fg=C["muted"] if muted else C["fg"],
                     justify="left", anchor="w", **kw)
        if wrap:
            self._wraps.append((l, wrap))
        return l

    # ---- PC -> TV tab
    def _build_tv_tab(self, tab):
        px = self.px
        self.res_var = tk.StringVar(value=self.cfg["res"])
        self.fps_var = tk.StringVar(value=str(self.cfg["fps"]))
        self.codec_var = tk.StringVar(value=self.cfg["codec"])
        self.vbit_var = tk.IntVar(value=int(self.cfg["vbit"]))
        self.abit_var = tk.StringVar(value=str(self.cfg["abit"]))
        self.hdr_var = tk.BooleanVar(value=bool(self.cfg["hdr"]))
        self.lat_var = tk.StringVar(value=self.cfg["latency"])
        self.cursor_var = tk.BooleanVar(value=bool(self.cfg["cursor"]))
        self.mute_var = tk.BooleanVar(value=bool(self.cfg.get("mute_pc", True)))
        self.off_var = tk.IntVar(value=int(self.cfg.get("av_offset_ms", 0)))
        self.preset_var = tk.StringVar(value=self.cfg["preset"])

        # devices
        self.dev_card, dev = self.card(tab, "Where to cast", C["cyan"], "📺")
        dev.columnconfigure(1, weight=1)
        self.lbl(dev, "TV").grid(row=0, column=0, sticky="w")
        self.tv_var = tk.StringVar()
        self.tv_box = ttk.Combobox(dev, textvariable=self.tv_var, state="readonly")
        self.tv_box.grid(row=0, column=1, sticky="ew", padx=px(8))
        StormButton(dev, "⟳  Search", C["cyan"], self.refresh_tvs, small=True).grid(row=0, column=2, sticky="ew")
        self.lbl(dev, "TV IP (optional)").grid(row=1, column=0, sticky="w", pady=(px(8), 0))
        self.ip_var = tk.StringVar(value=self.cfg.get("manual_ip", ""))
        ttk.Entry(dev, textvariable=self.ip_var).grid(row=1, column=1, sticky="ew", padx=px(8), pady=(px(8), 0))
        StormButton(dev, "＋  Add", C["purple"], self.refresh_tvs, small=True).grid(row=1, column=2, sticky="ew",
                                                                                   pady=(px(8), 0))
        self.lbl(dev, "Screen").grid(row=2, column=0, sticky="w", pady=(px(8), 0))
        self.mon_var = tk.StringVar()
        self.mon_box = ttk.Combobox(dev, textvariable=self.mon_var, state="readonly")
        self.mon_box.grid(row=2, column=1, columnspan=2, sticky="ew", padx=(px(8), 0), pady=(px(8), 0))
        self.mon_box.bind("<<ComboboxSelected>>", lambda e: self._update_hdr_note())
        self.lbl(dev, "“StormCast app” = StormCast open on the TV, under 1 s delay.  "
                      "“Google Cast” = nothing to install, 3-5 s delay.", muted=True, wrap=0.9
                 ).grid(row=3, column=0, columnspan=3, sticky="w", pady=(px(10), 0))

        # quality
        self.q_card, q = self.card(tab, "Quality", C["pink"], "✨")
        self.chip_frame = tk.Frame(q, bg=C["card"])
        self.chip_frame.pack(fill="x")
        chip_colors = [C["orange"], C["yellow"], C["pink"], C["purple"], C["cyan"], C["green"]]
        self.chips = []
        for (name, _), col in zip(PRESETS.items(), chip_colors):
            self.chips.append(PresetChip(self.chip_frame, self, name, col))
        self.chips.append(PresetChip(self.chip_frame, self, CUSTOM, C["muted"]))

        self.q_grid = tk.Frame(q, bg=C["card"])
        self.q_grid.pack(fill="x", pady=(px(12), 0))
        self.q_fields = [
            ("Resolution", ttk.Combobox(self.q_grid, textvariable=self.res_var, state="readonly",
                                        values=list(RESOLUTIONS), width=14)),
            ("Frame rate", ttk.Combobox(self.q_grid, textvariable=self.fps_var, state="readonly",
                                        values=["30", "60"], width=6)),
            ("Video codec", ttk.Combobox(self.q_grid, textvariable=self.codec_var, state="readonly",
                                         values=CODECS, width=14)),
            ("Audio (kbps)", ttk.Combobox(self.q_grid, textvariable=self.abit_var, state="readonly",
                                          values=[str(a) for a in AUDIO_BITRATES], width=6)),
            ("Google Cast delay", ttk.Combobox(self.q_grid, textvariable=self.lat_var, state="readonly",
                                               values=list(LATENCY), width=14)),
            ("A/V sync (ms)", ttk.Spinbox(self.q_grid, from_=-1000, to=1000, increment=20,
                                          textvariable=self.off_var, width=6)),
        ]
        self.q_labels = [self.lbl(self.q_grid, t) for t, _ in self.q_fields]

        bf = tk.Frame(q, bg=C["card"])
        bf.pack(fill="x", pady=(px(12), 0))
        bf.columnconfigure(1, weight=1)
        self.lbl(bf, "Video bitrate").grid(row=0, column=0, sticky="w")
        ttk.Scale(bf, from_=2, to=120, variable=self.vbit_var, orient="horizontal",
                  command=lambda v: self.vbit_var.set(int(float(v)))).grid(row=0, column=1, sticky="ew", padx=px(10))
        self.vbit_lbl = tk.Label(bf, width=8, bg=C["card"], fg=C["yellow"], font=("Segoe UI Semibold", 11))
        self.vbit_lbl.grid(row=0, column=2)

        self.toggles = tk.Frame(q, bg=C["card"])
        self.toggles.pack(fill="x", pady=(px(10), 0))
        self.toggle_ws = [
            ttk.Checkbutton(self.toggles, text="HDR10 (10-bit colour)", variable=self.hdr_var),
            ttk.Checkbutton(self.toggles, text="Show mouse pointer", variable=self.cursor_var),
            ttk.Checkbutton(self.toggles, text="Sound only on the TV (mute this PC)", variable=self.mute_var),
        ]
        self.hdr_note = tk.Label(q, text="", bg=C["card"], fg=C["orange"], justify="left", anchor="w",
                                 font=("Segoe UI", 9))
        self._wraps.append((self.hdr_note, 0.9))
        self.hdr_note.pack(fill="x", pady=(px(6), 0))

        for v in (self.res_var, self.fps_var, self.codec_var, self.vbit_var, self.abit_var, self.hdr_var):
            v.trace_add("write", lambda *a: self._on_quality_edit())
        self.preset_var.trace_add("write", lambda *a: self._paint_chips())
        self._on_quality_edit(initial=True)
        self._paint_chips()

        # action + status
        self.act = tk.Frame(tab, bg=C["bg"])
        self.btn = StormButton(self.act, "Start casting", C["yellow"], self.toggle)
        self.btn.pack(fill="x")
        st = tk.Frame(self.act, bg=C["card"], highlightthickness=1, highlightbackground=C["border"])
        st.pack(fill="x", pady=(px(10), 0))
        row = tk.Frame(st, bg=C["card"])
        row.pack(fill="x", padx=px(14), pady=(px(10), px(2)))
        self.dot = tk.Canvas(row, width=px(14), height=px(14), bg=C["card"], highlightthickness=0)
        self.dot.pack(side="left", anchor="n", pady=px(3))
        self.status_var = tk.StringVar(value="Looking for TVs and checking this PC...")
        sl = tk.Label(row, textvariable=self.status_var, bg=C["card"], fg=C["fg"], justify="left", anchor="w",
                      font=("Segoe UI Semibold", 10))
        sl.pack(side="left", fill="x", expand=True, padx=(px(8), 0))
        self._wraps.append((sl, 0.85))
        self.stats_var = tk.StringVar(value="")
        stl = tk.Label(st, textvariable=self.stats_var, bg=C["card"], fg=C["muted"], justify="left", anchor="w",
                       font=("Segoe UI", 9))
        stl.pack(fill="x", padx=px(36), pady=(0, px(10)))
        self._wraps.append((stl, 0.85))
        self.status_var.trace_add("write", lambda *a: self._paint_dot())
        self._paint_dot()

    def _paint_dot(self):
        t = self.status_var.get().lower()
        col = (C["green"] if t.startswith("casting") else C["red"] if ("error" in t or "no tv" in t or "fail" in t)
               else C["yellow"] if ("search" in t or "looking" in t or "start" in t) else C["cyan"])
        self.dot.delete("all")
        p = self.px
        self.dot.create_oval(p(2), p(2), p(13), p(13), fill=col, outline="")

    def _paint_chips(self):
        for ch in self.chips:
            ch.paint(ch.name == self.preset_var.get())

    def _relayout(self):
        """Re-arrange cards and fields for the current window width."""
        if not hasattr(self, "dev_card"):
            return
        px = self.px
        w = max(1, self.canvas.winfo_width() - px(36))
        wide = w >= px(980)
        if getattr(self, "_wide", None) != wide:
            self._wide = wide
            for f in (self.dev_card, self.q_card, self.act):
                f.grid_forget()
            tab = self.tab_tv
            if wide:
                tab.columnconfigure(0, weight=5, uniform="c")
                tab.columnconfigure(1, weight=6, uniform="c")
                tab.rowconfigure(1, weight=1)
                self.dev_card.grid(row=0, column=0, sticky="new", padx=(0, px(8)))
                self.act.grid(row=1, column=0, sticky="new", padx=(0, px(8)), pady=(px(14), 0))
                self.q_card.grid(row=0, column=1, rowspan=2, sticky="new", padx=(px(8), 0))
            else:
                tab.columnconfigure(0, weight=1, uniform="")
                tab.columnconfigure(1, weight=0, uniform="")
                tab.rowconfigure(1, weight=0)
                self.dev_card.grid(row=0, column=0, sticky="ew")
                self.q_card.grid(row=1, column=0, sticky="ew", pady=(px(14), 0))
                self.act.grid(row=2, column=0, sticky="ew", pady=(px(14), px(10)))
        qw = w * 6 / 11 if wide else w
        # quality fields: two pairs per row when there is room, else one
        pairs = 2 if qw >= px(500) else 1
        if getattr(self, "_pairs", None) != pairs:
            self._pairs = pairs
            for i in range(4):
                self.q_grid.columnconfigure(i, weight=0)
            for i, ((_, wdg), lab) in enumerate(zip(self.q_fields, self.q_labels)):
                r_, c_ = divmod(i, pairs)
                lab.grid(row=r_, column=2 * c_, sticky="w", pady=px(4), padx=(px(16) if c_ else 0, px(8)))
                wdg.grid(row=r_, column=2 * c_ + 1, sticky="ew", pady=px(4))
                self.q_grid.columnconfigure(2 * c_ + 1, weight=1)
            for i, t in enumerate(self.toggle_ws):
                t.grid_forget()
                t.grid(row=i // pairs if pairs == 1 else (0 if i < 2 else 1),
                       column=0 if pairs == 1 else (i % 2 if i < 2 else 0), sticky="w", padx=(0, px(18)),
                       columnspan=1 if (pairs == 1 or i < 2) else 2)
        if w >= px(760):
            self.wifi_lbl.pack(side="right")
        else:
            self.wifi_lbl.pack_forget()
        cols = max(2, min(4, int(qw // px(150))))
        if getattr(self, "_chip_cols", None) != cols:
            self._chip_cols = cols
            for i in range(7):
                self.chip_frame.columnconfigure(i, weight=1 if i < cols else 0, uniform="chip" if i < cols else "")
            for i, ch in enumerate(self.chips):
                ch.grid(row=i // cols, column=i % cols, sticky="nsew", padx=px(3), pady=px(3))
        for ch in self.chips:
            ch.d.configure(wraplength=max(px(80), int((qw - px(40)) / cols) - px(24)))
        left = w * 5 / 11 if wide else w           # width of the devices / status column
        for lab, share in self._wraps:
            path = str(lab)
            base = qw if path.startswith(str(self.q_card)) else w if path.startswith(str(self.tab_phone)) else left
            lab.configure(wraplength=max(px(200), int(base * share)))

    # ---- phone -> PC tab
    def _build_phone_tab(self, tab):
        px = self.px
        self.ph_full = tk.BooleanVar(value=False)
        self.ph_top = tk.BooleanVar(value=False)
        card, inner = self.card(tab, "Show your phone's screen on this PC", C["cyan"], "📱")
        card.pack(fill="x")
        steps = [("1", "Install StormCast.apk on your Android phone (Android 7+, sound needs Android 10+).", C["yellow"]),
                 ("2", "Press “Start receiving” below.", C["pink"]),
                 ("3", "On the phone open StormCast, pick this PC under “Cast this screen to…” and press "
                       "Start casting. Picture quality is chosen on the phone.", C["green"])]
        for n, text, col in steps:
            rw = tk.Frame(inner, bg=C["card"])
            rw.pack(fill="x", pady=px(4))
            tk.Label(rw, text=n, bg=col, fg=C["bg"], font=("Segoe UI Black", 10), width=2).pack(side="left", anchor="n")
            self.lbl(rw, text, wrap=0.85).pack(side="left", fill="x", expand=True, padx=(px(10), 0))
        opts = tk.Frame(inner, bg=C["card"])
        opts.pack(fill="x", pady=(px(8), 0))
        ttk.Checkbutton(opts, text="Open the phone screen full screen", variable=self.ph_full).pack(anchor="w")
        ttk.Checkbutton(opts, text="Keep the phone window on top", variable=self.ph_top).pack(anchor="w")
        self.ph_btn = StormButton(tab, "Start receiving", C["cyan"], self.toggle_receiver, stop_color=C["red"],
                                  stop_word="Stop")
        self.ph_btn.pack(fill="x", pady=(px(14), 0))
        self.ph_status = tk.StringVar(value=f"This PC will appear on the phone as \"{socket.gethostname()}\" "
                                            f"({', '.join(sorted(fastcast.local_ips())) or '?'}).")
        stl = tk.Label(tab, textvariable=self.ph_status, bg=C["bg"], fg=C["fg"], justify="left", anchor="w",
                       font=("Segoe UI", 10))
        stl.pack(fill="x", pady=(px(10), 0))
        self._wraps.append((stl, 0.95))
        c2, i2 = self.card(tab, "Other ways", C["purple"], "⚡")
        c2.pack(fill="x", pady=(px(14), px(10)))
        self.lbl(i2, "Phone → TV: open StormCast on the TV (it waits to receive), then cast from the phone.\n"
                     "PC → phone: on the phone choose “Receive on this device”, then pick it in the PC → TV tab.",
                 wrap=0.9).pack(fill="x")
        self.receiver = None

    def toggle_receiver(self):
        if self.receiver:
            self.receiver.stop()
            self.receiver = None
            self.ph_btn.config(text="Start receiving")
            self.ph_status.set("Stopped receiving.")
            return
        ffplay = self.ffmpeg and os.path.join(os.path.dirname(self.ffmpeg), "ffplay.exe")
        if not ffplay or not os.path.isfile(ffplay):
            messagebox.showerror("StormCast", "ffplay.exe was not found next to FFmpeg. Run setup.ps1 again.")
            return
        try:
            self.receiver = fastcast.PhoneReceiver(ffplay, socket.gethostname(),
                                                   lambda m: self.q.put(("phstatus", m)),
                                                   fullscreen=self.ph_full.get(), on_top=self.ph_top.get())
            self.receiver.start()
        except OSError as e:
            self.receiver = None
            messagebox.showerror("StormCast", f"Could not start receiving: {e}")
            return
        self.ph_btn.config(text="Stop receiving")
        self.ph_status.set(f"Waiting for a phone… This PC is \"{socket.gethostname()}\" "
                           f"({', '.join(sorted(fastcast.local_ips()))}).")

    # ---- quality controls
    def _apply_preset(self):
        name = self.preset_var.get()
        if name not in PRESETS:
            return
        p = PRESETS[name]
        self._loading_preset = True
        self.res_var.set(p["res"])
        self.fps_var.set(str(p["fps"]))
        self.codec_var.set(p["codec"])
        self.vbit_var.set(p["vbit"])
        self.abit_var.set(str(p["abit"]))
        self.hdr_var.set(p["hdr"])
        self._loading_preset = False
        self._on_quality_edit()

    def _on_quality_edit(self, initial=False):
        self.vbit_lbl.config(text=f"{self.vbit_var.get()} Mbps")
        if not self._loading_preset and not initial:
            cur = self._collect()
            match = next((n for n, p in PRESETS.items()
                          if all(str(cur[k]) == str(v) for k, v in p.items())), CUSTOM)
            self.preset_var.set(match)
        if self.hdr_var.get() and self.codec_var.get() != "HEVC (H.265)":
            self.codec_var.set("HEVC (H.265)")
        self._update_hdr_note()
        if self.session:
            self.btn.config(text="Apply new quality (restarts stream)")

    def _update_hdr_note(self):
        notes = []
        if self.hdr_var.get():
            states = windows_hdr_states()
            idx = self.mon_box.current() if self.mon_box.current() >= 0 else 0
            on = states[idx] if idx < len(states) else any(states)
            if not on:
                notes.append("Windows HDR is OFF for this screen, so the stream will be sent as SDR. "
                             "Turn on 'Use HDR' in Settings > System > Display for real HDR.")
        if self.encoders and self.hdr_var.get() and not pick_encoder(self.encoders, "HEVC (H.265)", True):
            notes.append("This PC has no 10-bit HEVC encoder; HDR is not available.")
        if self.codec_var.get() == "H.264" and self.res_var.get() == "2160p (4K)" and self.fps_var.get() == "60":
            notes.append("Many TVs cannot play H.264 at 4K 60 fps; use HEVC for 4K.")
        if self.vbit_var.get() > 40:
            notes.append("Above ~40 Mbps needs a strong 5 GHz Wi-Fi link; lower it if the TV keeps buffering.")
        self.hdr_note.config(text="  ".join(notes))

    def _collect(self):
        return dict(preset=self.preset_var.get(), res=self.res_var.get(), fps=int(self.fps_var.get()),
                    codec=self.codec_var.get(), vbit=int(self.vbit_var.get()), abit=int(self.abit_var.get()),
                    hdr=bool(self.hdr_var.get()), latency=self.lat_var.get(), cursor=bool(self.cursor_var.get()), mute_pc=bool(self.mute_var.get()),
                    av_offset_ms=int(self.off_var.get() or 0), monitor=max(0, self.mon_box.current()),
                    tv=self.tv_var.get(), manual_ip=self.ip_var.get().strip(), port=int(self.cfg.get("port", 8765)))

    # ---- background probes
    def _startup_probe(self):
        if not self.ffmpeg:
            self.q.put(("fatal", "FFmpeg was not found. Run setup.ps1 first (it installs FFmpeg)."))
            return
        self.q.put(("monitors", probe_monitors(self.ffmpeg)))
        self.q.put(("encoders", probe_encoders(self.ffmpeg)))

    def refresh_tvs(self):
        self.status_var.set("Searching for TVs on your Wi-Fi...")
        ip = self.ip_var.get().strip()
        threading.Thread(target=self._discover, args=(ip,), daemon=True).start()

    def _discover(self, ip):
        try:
            import pychromecast
            if self.browser:
                try:
                    self.browser.stop_discovery()
                except Exception:  # noqa: BLE001
                    pass
            direct = []
            t = threading.Thread(target=lambda: direct.extend(fastcast.search(3.0)), daemon=True)
            t.start()
            casts, self.browser = pychromecast.get_chromecasts(timeout=6, known_hosts=[ip] if ip else None)
            t.join()
            self.q.put(("tvs", (casts, direct)))
        except Exception as e:  # noqa: BLE001
            self.q.put(("status", f"TV search failed: {e}"))

    # ---- event loop
    def _poll(self):
        try:
            while True:
                kind, val = self.q.get_nowait()
                if kind == "tvs":
                    casts, direct = val
                    self.casts = {f"{c.name}  (Google Cast · 3-5 s delay)": c for c in casts}
                    self.directs = {f"{d.get('name', d['host'])}  (StormCast app · <1 s delay)": d for d in direct}
                    names = sorted(self.directs) + sorted(self.casts)
                    self.tv_box["values"] = names
                    if names:
                        saved = self.cfg.get("tv")
                        self.tv_var.set(saved if saved in names else names[0])
                        self.status_var.set(f"Found {len(names)} TV(s). Choose quality and press Start casting.")
                    else:
                        self.status_var.set("No TV found. Turn the TV on, check it is on the same Wi-Fi, "
                                            "then press Search again or type the TV's IP address.")
                elif kind == "monitors":
                    self.monitors = val
                    self.mon_box["values"] = [f"Screen {i + 1}: {w}x{h}" for i, w, h in val]
                    if val:
                        self.mon_box.current(min(int(self.cfg.get("monitor", 0)), len(val) - 1))
                    self._update_hdr_note()
                elif kind == "encoders":
                    self.encoders = val
                    hw = [e for e in val if not e.startswith("lib")]
                    self.stats_var.set("Encoders: " + (", ".join(hw) if hw else "software only (4K will be slow)"))
                    self._update_hdr_note()
                elif kind == "status":
                    self.status_var.set(val)
                elif kind == "phstatus":
                    self.ph_status.set(val)
                elif kind == "casting":
                    self.status_var.set(val)
                    self.btn.config(text="Stop casting")
                elif kind == "tvstate":
                    pass
                elif kind == "stats":
                    m = {k: v for k, v in re.findall(r"(\w+)=\s*(\S+)", val)}
                    now, frames = time.time(), int(m.get("frame", "0") or 0)
                    prev = getattr(self, "_fps_mark", None)
                    real = None
                    if prev and now - prev[0] >= 0.9:
                        real = (frames - prev[1]) / (now - prev[0])
                    if not prev or real is not None:
                        self._fps_mark = (now, frames)
                    if real is not None:
                        self._real_fps = real
                    real = getattr(self, "_real_fps", None)
                    txt = (f"Encoding: {real:.0f} fps" if real is not None else "Encoding:") + \
                          f" · {self.session.cfg['vbit'] if self.session else '?'} Mbps target · running {m.get('time', '?')}"
                    if self.session and real is not None and real < 0.85 * self.session.cfg["fps"] \
                            and frames > 5 * self.session.cfg["fps"]:
                        txt += ("  ⚠ This PC can't keep up with these settings - lower the resolution or "
                                "frame rate" + (" (HDR is converted on the CPU)." if self.session.cfg["hdr"] else "."))
                    self.stats_var.set(txt)
                elif kind == "error":
                    self._end_session()
                    self.status_var.set("Stopped because of an error.")
                    messagebox.showerror("StormCast", val)
                elif kind == "fatal":
                    self.status_var.set(val)
                    self.btn.configure(state="disabled")
        except queue.Empty:
            pass
        self.root.after(150, self._poll)

    # ---- actions
    def toggle(self):
        if self.session and self.btn.cget("text").startswith("Apply"):
            self._end_session()
            self.start()
        elif self.session:
            self._end_session()
            self.status_var.set("Stopped.")
        else:
            self.start()

    def start(self):
        cfg = self._collect()
        cast = self.casts.get(cfg["tv"])
        direct = self.directs.get(cfg["tv"])
        if not cast and not direct:
            messagebox.showwarning("StormCast", "Choose a TV first (press Search again if the list is empty).")
            return
        if not self.monitors:
            messagebox.showwarning("StormCast", "No screen available to capture yet. Wait a moment and try again.")
            return
        if cfg["hdr"]:
            states = windows_hdr_states()
            idx = cfg["monitor"]
            if not (states[idx] if idx < len(states) else any(states)):
                cfg["hdr"] = False
        self.cfg = cfg
        self._save()
        self.last_ffmpeg_error = ""
        if direct:
            self.session = DirectSession(self, cfg, direct, self.monitors[cfg["monitor"]], self.ffmpeg, self.encoders)
        else:
            self.session = CastSession(self, cfg, cast, self.monitors[cfg["monitor"]], self.ffmpeg, self.encoders)
        self.session.start()
        self.btn.config(text="Stop casting")
        if cfg.get("mute_pc"):
            self._mute_pc(True)

    def _mute_pc(self, on):
        """Silence the PC speakers while casting; the stream still carries the sound (WASAPI loopback)."""
        try:
            if on:
                if getattr(self, "_was_muted", None) is None:
                    self._was_muted = winmute.get_mute()
                winmute.set_mute(True)
            elif getattr(self, "_was_muted", None) is not None:
                winmute.set_mute(self._was_muted)
                self._was_muted = None
        except Exception as e:  # noqa: BLE001
            log(f"mute failed: {e!r}")

    def _end_session(self):
        if self.session:
            s, self.session = self.session, None
            self._mute_pc(False)
            self._fps_mark = self._real_fps = None
            threading.Thread(target=s.stop, daemon=True).start()
        self.btn.config(text="Start casting")
        self.stats_var.set("")

    def _save(self):
        try:
            with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
                json.dump(self.cfg, f, indent=2)
        except OSError:
            pass

    def on_close(self):
        self.cfg = self._collect()
        self._save()
        if self.session:
            self.session.stop()
        self._mute_pc(False)
        if getattr(self, "receiver", None):
            self.receiver.stop()
        if self.browser:
            try:
                self.browser.stop_discovery()
            except Exception:  # noqa: BLE001
                pass
        self.root.destroy()


def main():
    try:  # hide the console window when started with python.exe
        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, 0)
    except Exception:  # noqa: BLE001
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:  # noqa: BLE001
        pass
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        ff = find_ffmpeg()
        print("ffmpeg:", ff)
        print("monitors:", probe_monitors(ff))
        print("encoders:", probe_encoders(ff))
        print("windows HDR per display:", windows_hdr_states())
        sys.exit(0)
    main()
