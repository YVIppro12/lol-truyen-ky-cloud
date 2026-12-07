#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Lightweight unified reverse proxy + RFC 6455 WebSocket-to-TCP bridge for LOL Truyen Ky on Render Free (512MB).
Routes:
  - GET /health              -> 200 OK JSON status & RAM/port probes
  - GET /cloud_diag?key=...  -> ps, ss -lnt, meminfo, container logs
  - GET /ws_game             -> WSS/WS tunnel <-> 127.0.0.1:8902 (hp_servergateway.exe)
  - GET /server_apk.xml      -> LocalBridge XML (or raw XML with ?raw=1)
  - /pay*, /anticheat*, /sepay*, /admin*, /gm*, /giftcode*, /top*, /spin* -> 127.0.0.1:8088 (lol_sepay_server.py)
  - All other paths          -> 127.0.0.1:8080 (php -S)
"""
import base64
import glob
import hashlib
import http.client
import json
import os
import socket
import struct
import subprocess
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

START_TS = time.time()
LISTEN_PORT = int(os.environ.get("PORT", "10000"))
READY_FILE = "/tmp/lol_ready"
RAW_SERVER_XML = "/home/user/TTYXServer/wwwroot/server_apk.xml"
WS_MAGIC = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_WS_FRAME = 4 * 1024 * 1024

HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
}

SEPAY_PREFIXES = ("/ios", "/pay", "/anticheat", "/sepay", "/admin", "/gm", "/giftcode", "/top", "/spin", "/update", "/tai", "/download", "/loginproxy/gift.php", "/patch/gift.php", "/gift.php")

LOCALBRIDGE_SERVER_XML = (
    '<?xml version="1.0" encoding="utf-8" ?>\n'
    "<root>\n"
    '\t<r id="1" area="Server 1" name="LOL Truyen Ky" url="127.0.0.1" port="18902" state="1" '
    'channel="dev" noticeUrl="http://127.0.0.1:18080/patch/notice.txt" '
    'ucloginproxy="http://127.0.0.1:18080/loginproxy/login_query.php?sid=%s&amp;userId=%s&amp;centerType=%s" '
    'patchproxy="http://127.0.0.1:18080/patch/patch4.xml"/>\n'
    "</root>\n"
)


def probe_tcp(port, timeout=0.3):
    """Passive Linux /proc/net/tcp LISTEN check (state 0A) so we NEVER open/drop fake TCP sockets on Wine game servers!"""
    hex_port = f"{int(port):04X}"
    found_proc = False
    for path in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(path, "r", encoding="utf-8") as f:
                found_proc = True
                next(f, None)
                for line in f:
                    cols = line.split()
                    if len(cols) >= 4 and cols[3] == "0A":
                        local_port = cols[1].rsplit(":", 1)[-1].upper()
                        if local_port == hex_port:
                            return True
        except OSError:
            continue
    if found_proc:
        return False
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        try:
            s.close()
        except OSError:
            pass


def measure_rss_total_mb():
    total_kb = 0
    for status_path in glob.glob("/proc/[0-9]*/status"):
        try:
            with open(status_path, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        parts = line.split()
                        if len(parts) >= 2 and parts[1].isdigit():
                            total_kb += int(parts[1])
                        break
        except OSError:
            continue
    return round(total_kb / 1024.0, 1)


def measure_cgroup_mem_mb():
    for path in ("/sys/fs/cgroup/memory.current", "/sys/fs/cgroup/memory/memory.usage_in_bytes"):
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = f.read().strip()
            if raw.isdigit():
                return round(int(raw) / (1024.0 * 1024.0), 1)
        except OSError:
            continue
    return None


def measure_cgroup_stat_mb():
    stats = {}
    for path in ("/sys/fs/cgroup/memory.stat", "/sys/fs/cgroup/memory/memory.stat"):
        try:
            with open(path, "r", encoding="utf-8") as f:
                for line in f:
                    parts = line.split()
                    if len(parts) == 2 and parts[1].isdigit():
                        k = parts[0]
                        if k in ("anon", "file", "slab", "rss", "cache"):
                            stats[k] = round(int(parts[1]) / (1024.0 * 1024.0), 1)
            if stats:
                return stats
        except OSError:
            continue
    return stats


def recv_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("socket closed")
        buf.extend(chunk)
    return bytes(buf)


def build_ws_frame(opcode, payload):
    length = len(payload)
    first_byte = 0x80 | (opcode & 0x0F)
    if length < 126:
        header = struct.pack("!BB", first_byte, length)
    elif length < 65536:
        header = struct.pack("!BBH", first_byte, 126, length)
    else:
        header = struct.pack("!BBQ", first_byte, 127, length)
    return header + payload


def read_ws_frame(sock):
    b1, b2 = recv_exact(sock, 2)
    fin = (b1 >> 7) & 1
    opcode = b1 & 0x0F
    masked = (b2 >> 7) & 1
    length = b2 & 0x7F
    if length == 126:
        (length,) = struct.unpack("!H", recv_exact(sock, 2))
    elif length == 127:
        (length,) = struct.unpack("!Q", recv_exact(sock, 8))
    if length > MAX_WS_FRAME:
        raise ValueError(f"WS frame too large: {length}")
    mask_key = recv_exact(sock, 4) if masked else b""
    payload = recv_exact(sock, length) if length else b""
    if masked and length:
        unmasked = bytearray(length)
        for i, b in enumerate(payload):
            unmasked[i] = b ^ mask_key[i & 3]
        payload = bytes(unmasked)
    return fin, opcode, payload


def run_cmd_capture(cmd):
    try:
        return subprocess.check_output(cmd, stderr=subprocess.STDOUT, text=True, timeout=5)
    except Exception as e:
        return f"<error: {e}>\n"


class UnifiedHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        # Keep stdout quiet in production except errors
        pass

    def _send_bytes(self, status, content_type, body, extra_headers=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD" and body:
            self.wfile.write(body)

    def _handle_health(self):
        cg_stats = measure_cgroup_stat_mb()
        payload = {
            "ok": True,
            "ready": os.path.exists(READY_FILE),
            "gateway_8902": probe_tcp(8902),
            "sm_8400": probe_tcp(8400),
            "mail_8407": probe_tcp(8407),
            "php_8080": probe_tcp(8080),
            "sepay_8088": probe_tcp(8088),
            "cgroup_mem_mb": measure_cgroup_mem_mb(),
            "cgroup_anon_mb": cg_stats.get("anon", cg_stats.get("rss")),
            "cgroup_file_mb": cg_stats.get("file", cg_stats.get("cache")),
            "rss_total_mb": measure_rss_total_mb(),
            "uptime_s": int(time.time() - START_TS),
        }
        self._send_bytes(200, "application/json; charset=utf-8", json.dumps(payload))

    def _handle_diag(self, parsed):
        qs = urllib.parse.parse_qs(parsed.query)
        key = (qs.get("key") or [""])[0]
        expected = os.environ.get("SEPAY_SECRET", "LOL_SEPAY_2026")
        if key != expected:
            self._send_bytes(403, "text/plain; charset=utf-8", "Forbidden\n")
            return

        parts = []
        parts.append("=== CGROUP MEMORY ===")
        for cg in ("/sys/fs/cgroup/memory.current", "/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.usage_in_bytes", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
            try:
                with open(cg, "r", encoding="utf-8") as f:
                    val = f.read().strip()
                mb = f" ({round(int(val)/(1024*1024), 1)} MB)" if val.isdigit() else ""
                parts.append(f"{cg}: {val}{mb}")
            except OSError:
                continue
        cg_stat = measure_cgroup_stat_mb()
        if cg_stat:
            parts.append(f"memory.stat MB: anon={cg_stat.get('anon', cg_stat.get('rss'))} file={cg_stat.get('file', cg_stat.get('cache'))} slab={cg_stat.get('slab')}")
        parts.append("\n=== PROCESSES (RSS KB) ===")
        parts.append(run_cmd_capture(["ps", "-eo", "pid,ppid,rss,vsz,comm", "--sort=-rss"]))
        parts.append("=== LISTENING SOCKETS ===")
        parts.append(run_cmd_capture(["ss", "-lnt"]))
        parts.append("=== /proc/meminfo (top 12) ===")
        try:
            with open("/proc/meminfo", "r", encoding="utf-8", errors="ignore") as f:
                lines = [next(f, "") for _ in range(12)]
            parts.append("".join(lines))
        except OSError as e:
            parts.append(f"<error: {e}>\n")

        parts.append("=== LOG TAILS ===")
        for log_path in sorted(glob.glob("/home/user/logs/*.log")):
            try:
                with open(log_path, "r", encoding="utf-8", errors="replace") as f:
                    lines = f.readlines()
                bname = os.path.basename(log_path)
                if bname == "srv_mail.log":
                    content = "".join(lines[-120:])
                elif len(lines) > 50 and (bname.startswith("srv_") or bname == "seed_import.log"):
                    content = "".join(lines[:25]) + f"\n... ({len(lines) - 50} lines omitted) ...\n" + "".join(lines[-25:])
                else:
                    content = "".join(lines[-30:])
                parts.append(f"--- {log_path} ---\n" + content)
            except OSError as e:
                parts.append(f"--- {log_path} (err: {e}) ---\n")

        parts.append("=== SERVER INTERNAL LOG TAILS ===")
        for d in ("serverlog", "servermanager", "servermail", "servergateway", "serverbattle"):
            logs = sorted(glob.glob(f"/home/user/TTYXServer/Server/{d}/log/*.log"))
            if logs:
                lp = logs[-1]
                try:
                    with open(lp, "r", encoding="utf-8", errors="replace") as f:
                        tail = f.readlines()[-25:]
                    parts.append(f"--- {lp} ---\n" + "".join(tail))
                except OSError as e:
                    parts.append(f"--- {lp} (err: {e}) ---\n")

        self._send_bytes(200, "text/plain; charset=utf-8", "\n".join(parts))

    def _handle_server_xml(self, parsed):
        qs = urllib.parse.parse_qs(parsed.query)
        if qs.get("raw") == ["1"] and os.path.isfile(RAW_SERVER_XML):
            with open(RAW_SERVER_XML, "rb") as f:
                self._send_bytes(200, "application/xml; charset=utf-8", f.read())
            return
        self._send_bytes(200, "application/xml; charset=utf-8", LOCALBRIDGE_SERVER_XML)

    def _handle_ws_game(self):
        ws_key = self.headers.get("Sec-WebSocket-Key", "").strip()
        if not ws_key:
            self._send_bytes(400, "text/plain; charset=utf-8", "Missing Sec-WebSocket-Key\n")
            return

        tcp_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        tcp_sock.settimeout(5.0)
        try:
            tcp_sock.connect(("127.0.0.1", 8902))
            tcp_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            tcp_sock.settimeout(None)
        except OSError:
            try:
                tcp_sock.close()
            except OSError:
                pass
            self._send_bytes(503, "text/plain; charset=utf-8", "Game gateway :8902 unavailable\n")
            return

        accept_val = base64.b64encode(hashlib.sha1((ws_key + WS_MAGIC).encode("ascii")).digest()).decode("ascii")
        handshake = (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept_val}\r\n"
            "\r\n"
        ).encode("ascii")

        ws_sock = self.connection
        ws_sock.settimeout(None)
        try:
            ws_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        ws_sock.sendall(handshake)
        self.close_connection = True

        stop_event = threading.Event()
        ws_write_lock = threading.Lock()

        def close_both():
            stop_event.set()
            for s in (tcp_sock, ws_sock):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    s.close()
                except OSError:
                    pass

        def ws_to_tcp():
            try:
                while not stop_event.is_set():
                    _, opcode, payload = read_ws_frame(ws_sock)
                    if opcode in (0x0, 0x1, 0x2):
                        if payload:
                            tcp_sock.sendall(payload)
                    elif opcode == 0x8:
                        with ws_write_lock:
                            try:
                                ws_sock.sendall(build_ws_frame(0x8, b""))
                            except OSError:
                                pass
                        break
                    elif opcode == 0x9:
                        with ws_write_lock:
                            ws_sock.sendall(build_ws_frame(0xA, payload))
                    elif opcode == 0xA:
                        continue
            except Exception:
                pass
            finally:
                close_both()

        def tcp_to_ws():
            try:
                while not stop_event.is_set():
                    data = tcp_sock.recv(16384)
                    if not data:
                        break
                    frame = build_ws_frame(0x2, data)
                    with ws_write_lock:
                        ws_sock.sendall(frame)
            except Exception:
                pass
            finally:
                close_both()

        t1 = threading.Thread(target=ws_to_tcp, daemon=True)
        t2 = threading.Thread(target=tcp_to_ws, daemon=True)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

    def _proxy_http(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path or "/"
        target_port = 8088 if path.startswith(SEPAY_PREFIXES) else 8080

        body = b""
        cl = self.headers.get("Content-Length")
        if cl and cl.isdigit():
            length = int(cl)
            if length > 0:
                body = self.rfile.read(length)

        fwd_headers = {}
        for k, v in self.headers.items():
            kl = k.lower()
            if kl in HOP_BY_HOP or kl == "content-length":
                continue
            fwd_headers[k] = v
        fwd_headers["Connection"] = "close"
        fwd_headers.setdefault("X-Forwarded-For", self.client_address[0])
        if body:
            fwd_headers["Content-Length"] = str(len(body))

        target_path = path + (f"?{parsed.query}" if parsed.query else "")
        conn = None
        try:
            conn = http.client.HTTPConnection("127.0.0.1", target_port, timeout=90)
            conn.request(self.command, target_path, body=body if body else None, headers=fwd_headers)
            resp = conn.getresponse()
            cl_hdr = resp.getheader("Content-Length")
            if cl_hdr and cl_hdr.isdigit():
                # Stream response in 64KB chunks (zero RAM spike even for large files!)
                self.send_response(resp.status, resp.reason)
                for k, v in resp.getheaders():
                    kl = k.lower()
                    if kl in HOP_BY_HOP or kl == "content-length":
                        continue
                    self.send_header(k, v)
                self.send_header("Content-Length", cl_hdr)
                self.end_headers()
                if self.command != "HEAD":
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
            else:
                resp_body = resp.read()
                self.send_response(resp.status, resp.reason)
                for k, v in resp.getheaders():
                    kl = k.lower()
                    if kl in HOP_BY_HOP or kl == "content-length":
                        continue
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(resp_body)))
                self.end_headers()
                if self.command != "HEAD" and resp_body:
                    self.wfile.write(resp_body)
        except Exception as e:
            self._send_bytes(503, "text/plain; charset=utf-8", f"Backend :{target_port} unavailable ({e})\n")
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def _serve_patch_static(self, path):
        """Stream /patch/* directly from disk in 64KB chunks (zero RAM spike for 30MB+ OTA RVP!)."""
        patch_root = os.path.realpath("/home/user/TTYXServer/wwwroot/patch")
        rel = urllib.parse.unquote(path[len("/patch/"):]).lstrip("/")
        if not rel or ".." in rel or "\\" in rel:
            return False
        full_p = os.path.realpath(os.path.join(patch_root, rel))
        if not full_p.startswith(patch_root + os.sep) or not os.path.isfile(full_p):
            return False
        ext = os.path.splitext(full_p)[1].lower()
        ctype = {
            ".rvp": "application/octet-stream",
            ".xml": "application/xml; charset=utf-8",
            ".txt": "text/plain; charset=utf-8",
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".json": "application/json; charset=utf-8",
        }.get(ext, "application/octet-stream")
        fsize = os.path.getsize(full_p)
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(fsize))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            with open(full_p, "rb") as fp:
                while True:
                    chunk = fp.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        return True

    def _handle_root(self):
        ready = os.path.exists(READY_FILE)
        gw = probe_tcp(8902)
        status_txt = "ĐANG HOẠT ĐỘNG" if (ready and gw) else "ĐANG KHỞI ĐỘNG"
        st_color = "#4ade80" if (ready and gw) else "#fbbf24"
        html = (
            "<!doctype html><html lang='vi'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>LOL Truyền Kỳ Online 2026</title></head>"
            "<body style='margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;"
            "background:radial-gradient(circle at top,#1a335c,#090e1f 75%);color:#f1f5f9;"
            "font-family:system-ui,-apple-system,Segoe UI,sans-serif;padding:16px'>"
            "<div style='width:100%;max-width:440px;background:rgba(15,23,46,.95);border:1.5px solid rgba(250,204,21,.5);"
            "border-radius:20px;padding:28px 22px;text-align:center;box-shadow:0 20px 60px rgba(0,0,0,.6)'>"
            "<div style='font-size:12px;font-weight:700;color:#bae6fd;margin-bottom:6px'>🔥 V6.2 KHO BÁU GAME CŨ · 73 TƯỚNG · FULL ĐỒ CAM+3</div>"
            "<h1 style='margin:0 0 8px;font-size:24px;color:#fde047'>⚔️ LOL TRUYỀN KỲ ONLINE</h1>"
            f"<div style='font-size:13px;color:{st_color};font-weight:700;margin-bottom:22px'>● Máy chủ: {status_txt}</div>"
            "<a href='/pay' style='display:block;padding:13px;margin-bottom:10px;border-radius:12px;"
            "background:linear-gradient(135deg,#fde047,#e58716);color:#230d02;font-weight:900;font-size:15px;text-decoration:none'>"
            "💎 NẠP KIM CƯƠNG TỰ ĐỘNG</a>"
            "<a href='/giftcode' style='display:block;padding:13px;margin-bottom:10px;border-radius:12px;"
            "background:linear-gradient(135deg,#38bdf8,#2563eb);color:#fff;font-weight:800;font-size:15px;text-decoration:none'>"
            "🎁 NHẬP GIFTCODE NHẬN QUÀ</a>"
            "<a href='/spin' style='display:block;padding:13px;margin-bottom:10px;border-radius:12px;"
            "background:linear-gradient(135deg,#c084fc,#7e22ce);color:#fff;font-weight:800;font-size:15px;text-decoration:none'>"
            "🎡 VÒNG QUAY HẮC TINH (FREE MỖI NGÀY)</a>"
            "<a href='/ios' style='display:block;padding:13px;margin-bottom:10px;border-radius:12px;"
            "background:linear-gradient(135deg,#f8fafc,#cbd5e1);color:#0f172a;font-weight:900;font-size:15px;text-decoration:none'>"
            "🍎 CHƠI TRÊN IPHONE / IPAD (BẢN iOS V5)</a>"
            "<a href='/tai?os=android' style='display:block;padding:13px;border-radius:12px;"
            "background:#1e293b;border:1px solid #475569;color:#e2e8f0;font-weight:800;font-size:14px;text-decoration:none'>"
            "📲 TẢI GAME ANDROID (APK MỚI NHẤT)</a>"
            "</div></body></html>"
        )
        self._send_bytes(200, "text/html; charset=utf-8", html)

    def do_GET(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path or "/"
        if path == "/" and not parsed.query:
            return self._handle_root()
        if path == "/health":
            return self._handle_health()
        if path == "/cloud_diag":
            return self._handle_diag(parsed)
        if path == "/ws_game" and self.headers.get("Upgrade", "").lower() == "websocket":
            return self._handle_ws_game()
        if path == "/server_apk.xml":
            return self._handle_server_xml(parsed)
        if path.startswith("/patch/") and self._serve_patch_static(path):
            return
        return self._proxy_http()

    def do_POST(self):
        return self._proxy_http()

    def do_HEAD(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path or "/"
        if path == "/" and not parsed.query:
            return self._handle_root()
        if path == "/health":
            return self._handle_health()
        if path == "/server_apk.xml":
            return self._handle_server_xml(parsed)
        if path.startswith("/patch/") and self._serve_patch_static(path):
            return
        return self._proxy_http()

    def do_OPTIONS(self):
        return self._proxy_http()


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 128


def start_keepalive_thread():
    """Periodically ping external HTTPS /health every 8 min to keep Render Free warm."""
    ext_url = (os.environ.get("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
    if not ext_url:
        return
    target = ext_url + "/health"

    def _loop():
        import urllib.request
        time.sleep(120)
        while True:
            try:
                req = urllib.request.Request(target, headers={"User-Agent": "lol-keepalive/1.0"})
                with urllib.request.urlopen(req, timeout=15) as r:
                    _ = r.read(256)
            except Exception:
                pass
            time.sleep(480)

    threading.Thread(target=_loop, daemon=True).start()


if __name__ == "__main__":
    start_keepalive_thread()
    srv = ReusableThreadingHTTPServer(("0.0.0.0", LISTEN_PORT), UnifiedHandler)
    print(f"[cloud_proxy] Listening on 0.0.0.0:{LISTEN_PORT}", flush=True)
    srv.serve_forever()
