"""
StormCast direct protocol ("TVC1") for the Windows app — the same protocol as the Android app.

  * search()          finds TVs / phones / PCs running StormCast in Receive mode (UDP 47800)
  * Responder         answers those searches so phones can find this PC
  * PhoneReceiver     shows a phone's screen + sound on this PC (TCP 47801, played with ffplay)
  * DirectSender      streams FFmpeg output (Annex-B video + ADTS audio) to a receiver

Stream: "TVC1" | int32 len | json, then packets: u8 type | u8 flags | i64 pts_us | i32 len | payload
  1 VIDEO_CONFIG = i32 w | i32 h | parameter sets,  2 VIDEO_FRAME (flags&1 = key),
  3 AUDIO_CONFIG = i32 rate | i32 channels | AudioSpecificConfig,  4 AUDIO_FRAME = raw AAC
"""
import json
import os
import queue
import socket
import struct
import subprocess
import threading
import time

DISCOVERY_PORT = 47800
STREAM_PORT = 47801
MAGIC = b"TVC1"
VIDEO_CONFIG, VIDEO_FRAME, AUDIO_CONFIG, AUDIO_FRAME = 1, 2, 3, 4
CREATE_NO_WINDOW = 0x08000000
AAC_RATES = [96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000, 7350]


def _broadcast_targets():
    t = {"255.255.255.255"}
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127."):
                t.add(ip.rsplit(".", 1)[0] + ".255")
    except OSError:
        pass
    return t


def local_ips():
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    return ips


def search(timeout=2.0):
    """Return [{'name','host','port','kind',...}] of StormCast receivers on the LAN."""
    found = {}
    mine = local_ips()
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    s.settimeout(0.25)
    end = time.time() + timeout
    next_send = 0
    sweeps = 0
    try:
        while time.time() < end:
            if time.time() >= next_send:
                # broadcasts, plus every address on the local /24: many routers drop broadcasts between devices
                targets = _broadcast_targets()
                if sweeps < 2:
                    targets |= {f"{ip.rsplit('.', 1)[0]}.{i}" for ip in mine if not ip.startswith("127.")
                                for i in range(1, 255)}
                    sweeps += 1
                for t in targets:
                    try:
                        s.sendto(b"TVCAST?", (t, DISCOVERY_PORT))
                    except OSError:
                        pass
                next_send = time.time() + 0.6
            try:
                data, addr = s.recvfrom(2048)
            except (socket.timeout, OSError):
                continue
            if addr[0] in mine:
                continue
            try:
                o = json.loads(data.decode("utf-8"))
            except ValueError:
                continue
            o["host"] = addr[0]
            o.setdefault("port", STREAM_PORT)
            found[addr[0]] = o
    finally:
        s.close()
    return list(found.values())


class Responder(threading.Thread):
    def __init__(self, name):
        super().__init__(daemon=True)
        self.reply = json.dumps({"name": name, "port": STREAM_PORT, "kind": "pc",
                                 "maxW": 7680, "maxH": 4320, "hevc": True}).encode()
        self.sock = None

    def run(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("0.0.0.0", DISCOVERY_PORT))
        except OSError:
            return
        self.sock = s
        while True:
            try:
                data, addr = s.recvfrom(256)
            except OSError:
                break
            if data.strip() == b"TVCAST?":
                try:
                    s.sendto(self.reply, addr)
                except OSError:
                    pass

    def stop(self):
        if self.sock:
            self.sock.close()


def _read_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("closed")
        buf += chunk
    return bytes(buf)


def adts_header(asc, frame_len):
    obj = (asc[0] >> 3) & 0x1F
    freq_idx = ((asc[0] & 0x07) << 1) | (asc[1] >> 7)
    chans = (asc[1] >> 3) & 0x0F
    full = frame_len + 7
    return bytes([
        0xFF, 0xF1,
        ((obj - 1) & 0x3) << 6 | (freq_idx & 0xF) << 2 | (chans >> 2) & 0x1,
        (chans & 0x3) << 6 | (full >> 11) & 0x3,
        (full >> 3) & 0xFF,
        (full & 0x7) << 5 | 0x1F,
        0xFC,
    ])


# --------------------------------------------------------------------------- Phone -> PC

class PhoneReceiver:
    """Listens for phones and shows their screen in an ffplay window (with sound)."""

    def __init__(self, ffplay, name, on_status, fullscreen=False, on_top=False):
        self.ffplay, self.name, self.on_status = ffplay, name, on_status
        self.fullscreen, self.on_top = fullscreen, on_top
        self.server = None
        self.responder = None
        self.session_sock = None
        self.running = False

    def start(self):
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.server.bind(("0.0.0.0", STREAM_PORT))
        self.server.listen(2)
        self.running = True
        self.responder = Responder(self.name)
        self.responder.start()
        threading.Thread(target=self._accept, daemon=True).start()

    def stop(self):
        self.running = False
        if self.responder:
            self.responder.stop()
        for s in (self.server, self.session_sock):
            try:
                s and s.close()
            except OSError:
                pass

    def _accept(self):
        while self.running:
            try:
                conn, addr = self.server.accept()
            except OSError:
                break
            old = self.session_sock
            if old:
                try:
                    old.close()
                except OSError:
                    pass
            self.session_sock = conn
            threading.Thread(target=self._session, args=(conn, addr), daemon=True).start()

    def _ffplay(self, args, title=None):
        cmd = [self.ffplay, "-hide_banner", "-loglevel", "error", "-fflags", "nobuffer", "-flags", "low_delay",
               "-probesize", "32", "-analyzeduration", "0"] + args
        if title:
            cmd += ["-window_title", title]
        cmd += ["-i", "pipe:0"]
        return subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                bufsize=0, creationflags=CREATE_NO_WINDOW)

    def _session(self, conn, addr):
        vproc = aproc = None
        sender = addr[0]
        try:
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 << 20)
            if _read_exact(conn, 4) != MAGIC:
                return
            (n,) = struct.unpack(">i", _read_exact(conn, 4))
            hdr = json.loads(_read_exact(conn, n).decode("utf-8"))
            sender = hdr.get("name", sender)
            fmt = "hevc" if hdr.get("codec") == "hevc" else "h264"
            self.on_status(f"Receiving from {sender}…")
            asc = None
            while self.running:
                ptype, flags, pts, ln = struct.unpack(">BBqi", _read_exact(conn, 14))
                data = _read_exact(conn, ln)
                if ptype == VIDEO_CONFIG:
                    w, h = struct.unpack(">ii", data[:8])
                    if vproc:
                        vproc.kill()
                    args = ["-framedrop", "-use_wallclock_as_timestamps", "1", "-f", fmt]
                    scr = 0.85
                    try:
                        import ctypes
                        sw, sh = ctypes.windll.user32.GetSystemMetrics(0), ctypes.windll.user32.GetSystemMetrics(1)
                        s = min(sw * scr / w, sh * scr / h, 1.0)
                        args = ["-x", str(int(w * s)), "-y", str(int(h * s))] + args
                    except Exception:  # noqa: BLE001
                        pass
                    if self.fullscreen:
                        args = ["-fs"] + args
                    if self.on_top:
                        args = ["-alwaysontop"] + args
                    vproc = self._ffplay(args, f"{sender} — StormCast")
                    vproc.stdin.write(data[8:])
                    self.on_status(f"Showing {sender} ({w}x{h}, {fmt.upper()}). Close the video window to stop.")
                elif ptype == VIDEO_FRAME and vproc:
                    if vproc.poll() is not None:
                        break  # the user closed the window
                    vproc.stdin.write(data)
                elif ptype == AUDIO_CONFIG:
                    asc = data[8:]
                    if aproc:
                        aproc.kill()
                    aproc = self._ffplay(["-nodisp", "-f", "aac"])
                elif ptype == AUDIO_FRAME and aproc and asc:
                    try:
                        aproc.stdin.write(adts_header(asc, len(data)) + data)
                    except OSError:
                        aproc = None
        except (OSError, ConnectionError, ValueError, struct.error):
            pass
        finally:
            for p in (vproc, aproc):
                if p:
                    try:
                        p.kill()
                    except OSError:
                        pass
            try:
                conn.close()
            except OSError:
                pass
            if self.running:
                self.on_status(f"{sender} stopped. Waiting for a phone…")


# --------------------------------------------------------------------------- PC -> TV app

def _nal_units(au):
    """Yield (nal_header_byte_index, start) for each NAL in an Annex-B buffer."""
    i, n = 0, len(au)
    while True:
        j = au.find(b"\x00\x00\x01", i)
        if j < 0 or j + 3 >= n:
            return
        yield j + 3
        i = j + 3


class DirectSender:
    """Reads FFmpeg's Annex-B video (stdout) and ADTS audio (local TCP) and sends them to a receiver."""

    def __init__(self, host, port, codec, size, fps, on_error):
        self.host, self.port, self.codec, self.size, self.fps = host, port, codec, size, fps
        self.on_error = on_error
        self.q = queue.Queue()
        self.stopped = threading.Event()
        self.sock = None
        self.audio_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.audio_srv.bind(("127.0.0.1", 0))
        self.audio_srv.listen(1)
        self.audio_port = self.audio_srv.getsockname()[1]
        self.video_queued = 0
        self.lock = threading.Lock()

    def connect(self, name):
        s = socket.create_connection((self.host, self.port), timeout=6)
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 256 << 10)  # small: queueing happens where we can drop
        s.settimeout(None)
        hdr = json.dumps({"name": name, "codec": self.codec, "fps": self.fps, "audio": True}).encode()
        s.sendall(MAGIC + struct.pack(">i", len(hdr)) + hdr)
        self.sock = s
        threading.Thread(target=self._writer, daemon=True).start()
        threading.Thread(target=self._audio_reader, daemon=True).start()

    def _put(self, ptype, flags, pts, payload):
        if ptype == VIDEO_FRAME:
            with self.lock:
                self.video_queued += 1
        self.q.put((ptype, struct.pack(">BBqi", ptype, flags, pts, len(payload)) + payload))

    def _writer(self):
        try:
            while not self.stopped.is_set():
                try:
                    item = self.q.get(timeout=0.3)
                except queue.Empty:
                    continue
                ptype, blob = item
                if ptype == VIDEO_FRAME:
                    with self.lock:
                        self.video_queued -= 1
                self.sock.sendall(blob)
        except OSError:
            if not self.stopped.is_set():
                self.on_error("The TV stopped receiving (was StormCast closed on the TV?).")

    def _drop_video(self):
        with self.q.mutex:
            kept = [it for it in self.q.queue if it[0] != VIDEO_FRAME]
            self.q.queue.clear()
            self.q.queue.extend(kept)
        with self.lock:
            self.video_queued = 0

    def feed_video(self, stdout):
        """Blocking: split the Annex-B stream into access units on AUD NALs and send them."""
        hevc = self.codec == "hevc"
        aud = b"\x00\x00\x01\x46\x01" if hevc else b"\x00\x00\x01\x09"
        buf = b""
        last_cfg = None
        wait_key = False
        t0 = time.perf_counter()
        while not self.stopped.is_set():
            chunk = stdout.read(65536)
            if not chunk:
                break
            buf += chunk
            while True:
                first = buf.find(aud)
                nxt = buf.find(aud, first + 1) if first >= 0 else -1
                if nxt < 0:
                    break
                au, buf = buf[first:nxt], buf[nxt:]
                key, params = False, []
                starts = list(_nal_units(au))
                for k, st in enumerate(starts):
                    t = (au[st] >> 1) & 0x3F if hevc else au[st] & 0x1F
                    if (hevc and 16 <= t <= 21) or (not hevc and t == 5):
                        key = True
                    if (hevc and t in (32, 33, 34)) or (not hevc and t in (7, 8)):
                        end = starts[k + 1] - 3 if k + 1 < len(starts) else len(au)
                        params.append(b"\x00\x00\x00\x01" + au[st:end].rstrip(b"\x00"))
                if params:
                    cfg = b"".join(params)
                    if cfg != last_cfg:
                        last_cfg = cfg
                        self._put(VIDEO_CONFIG, 0, 0, struct.pack(">ii", *self.size) + cfg)
                with self.lock:
                    behind = self.video_queued > max(4, self.fps // 6)
                if behind:            # Wi-Fi can't keep up: skip to the next key frame instead of lagging
                    self._drop_video()
                    wait_key = True
                if wait_key and not key:
                    continue
                wait_key = False
                self._put(VIDEO_FRAME, 1 if key else 0, int((time.perf_counter() - t0) * 1e6), au)

    def _audio_reader(self):
        try:
            self.audio_srv.settimeout(30)
            conn, _ = self.audio_srv.accept()
        except OSError:
            return
        buf = b""
        sent_cfg = False
        t0 = time.perf_counter()
        try:
            while not self.stopped.is_set():
                chunk = conn.recv(65536)
                if not chunk:
                    break
                buf += chunk
                while len(buf) >= 7:
                    if buf[0] != 0xFF or (buf[1] & 0xF0) != 0xF0:
                        i = buf.find(b"\xff", 1)
                        buf = buf[i:] if i > 0 else b""
                        continue
                    flen = ((buf[3] & 0x3) << 11) | (buf[4] << 3) | (buf[5] >> 5)
                    if len(buf) < flen:
                        break
                    hlen = 7 if buf[1] & 0x1 else 9
                    hdr = buf[:7]
                    frame, buf = buf[hlen:flen], buf[flen:]
                    if not sent_cfg:
                        sent_cfg = True
                        self._send_audio_cfg(hdr)
                    self._put(AUDIO_FRAME, 0, int((time.perf_counter() - t0) * 1e6), frame)
        except OSError:
            pass

    def _send_audio_cfg(self, hdr):
        obj = ((hdr[2] >> 6) & 0x3) + 1
        fi = (hdr[2] >> 2) & 0xF
        ch = ((hdr[2] & 0x1) << 2) | (hdr[3] >> 6)
        asc = bytes([(obj << 3) | (fi >> 1), ((fi & 1) << 7) | (ch << 3)])
        self._put(AUDIO_CONFIG, 0, 0, struct.pack(">ii", AAC_RATES[fi], ch) + asc)

    def stop(self):
        self.stopped.set()
        for s in (self.sock, self.audio_srv):
            try:
                s and s.close()
            except OSError:
                pass
