#!/usr/bin/env python3
"""
pm5_web: a web companion for the Proxmark 5. Run commands from any device.

    script run pm5_web [--host 0.0.0.0] [--port 8765] [--password X]
                       [--cert cert.pem --key key.pem] [--echo]
                       [--remote [--relay-port 18889]] [--behind-proxy]

The script runs inside the pm3 client, so it uses the client's existing link to
the device: USB, the BLE bridge (-p tcp:127.0.0.1:18888) or BWM WiFi
(-p tcp:<ip>:18888). It serves a console page. Every browser that logs in
sees the same live output, and commands from all of them run one after another.

Remote mode (--remote)
  The client runs on device A with no Proxmark (start it offline, no -p).
  The Proxmark pairs with device B, which opens the page and presses
  Connect Bluetooth or Connect USB. The browser on B talks to the PM5 over Web Bluetooth or
  Web Serial and carries the bytes over a WebSocket (/api/link) to a relay
  on A (127.0.0.1:18889); the client on A then runs `hw connect` to that
  relay. Browsers allow Bluetooth/USB only on HTTPS or localhost, so serve
  it with --cert/--key or behind an HTTPS reverse proxy (Caddy, nginx,
  `tailscale serve`); with a proxy, add --behind-proxy.

Security
  * Anyone who logs in can run any client command, so there is a password
    (generated and printed at start unless --password or PM5_WEB_PASSWORD
    sets it). Repeated wrong guesses lock an address out for a while.
  * Sessions are HttpOnly, SameSite=Strict cookies. Every POST needs an
    X-PM5 header, and an Origin header (when sent) must match the Host
    header, so other sites can't drive it.
  * Plain HTTP unless --cert/--key are given. Use it on your LAN, a
    tailnet, or behind an HTTPS reverse proxy. Don't forward the plain
    HTTP port to the internet.

Stop
  * The page's Stop button aborts the running command, as <Enter> would in
    the client console. This needs the client to run in a Windows console
    (e.g. the ProxSpace window). Elsewhere, wait for the command to end.
  * Press <Enter> in the client console while no command runs to stop the
    server and return to the pm3> prompt.

Python standard library only.
"""

import argparse
import base64
import collections
import hashlib
import hmac
import http.server
import json
import os
import queue
import secrets
import signal
import socket
import struct
import sys
import threading
import time
import urllib.parse

import pm3

try:
    import msvcrt
except ImportError:
    msvcrt = None

BLOCKED = ("quit", "exit", "q", "ws")
BLOCKED_SCRIPTS = ("pm5_web", "ws_console")
MAX_QUEUE = 20
SCROLLBACK = 4000          # events kept for late joiners
SESSION_TTL = 12 * 3600    # seconds
LOCKOUT_FAILS = 5
LOCKOUT_SECS = 300


# ---------------------------------------------------------------- abort ----

def _win_console():
    """Return (kernel32, stdin handle) when the client has a real console."""
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        h = k32.GetStdHandle(wintypes.DWORD(-10 & 0xFFFFFFFF))  # STD_INPUT_HANDLE
        mode = wintypes.DWORD()
        if not h or not k32.GetConsoleMode(h, ctypes.byref(mode)):
            return None
        return k32, h
    except Exception:
        return None


def inject_enter():
    """Put an <Enter> key press in the client's console input.

    The client polls the console for <Enter> during long commands
    (kbd_enter_pressed), so this aborts them like a key press would.
    """
    con = _win_console()
    if con is None:
        return False
    import ctypes
    from ctypes import wintypes
    k32, h = con

    class KEY_EVENT_RECORD(ctypes.Structure):
        _fields_ = [("bKeyDown", wintypes.BOOL), ("wRepeatCount", wintypes.WORD),
                    ("wVirtualKeyCode", wintypes.WORD), ("wVirtualScanCode", wintypes.WORD),
                    ("uChar", wintypes.WCHAR), ("dwControlKeyState", wintypes.DWORD)]

    class INPUT_RECORD(ctypes.Structure):
        _fields_ = [("EventType", wintypes.WORD), ("Event", KEY_EVENT_RECORD)]

    recs = (INPUT_RECORD * 2)()
    for i, down in enumerate((True, False)):
        recs[i].EventType = 1  # KEY_EVENT
        recs[i].Event = KEY_EVENT_RECORD(down, 1, 0x0D, 0x1C, "\r", 0)
    written = wintypes.DWORD()
    return bool(k32.WriteConsoleInputW(h, recs, 2, ctypes.byref(written)))


def flush_console_input():
    con = _win_console()
    if con is not None:
        con[0].FlushConsoleInputBuffer(con[1])


def enter_pressed():
    """True when <Enter> was pressed in the client console."""
    if msvcrt is not None:
        pressed = False
        while msvcrt.kbhit():
            pressed |= msvcrt.getwch() == "\r"
        return pressed
    if sys.stdin is None or not os.isatty(sys.stdin.fileno()):
        return False
    import select
    if select.select([sys.stdin], [], [], 0)[0]:
        return sys.stdin.readline() != ""
    return False


# ---------------------------------------------------------------- state ----

class Hub:
    """Shared console: scrollback, live listeners, command queue."""

    def __init__(self):
        self.lock = threading.Lock()
        self.events = collections.deque(maxlen=SCROLLBACK)
        self.seq = 0
        self.listeners = set()
        self.jobs = queue.Queue()
        self.queued = 0
        self.busy = None          # command now running
        self.started = 0.0
        self.stop_sent = False
        self.link = None          # remote mode: None off, False idle, True linked

    def publish(self, ev):
        with self.lock:
            self.seq += 1
            ev["id"] = self.seq
            self.events.append(ev)
            for q in list(self.listeners):
                try:
                    q.put_nowait(ev)
                except queue.Full:
                    self.listeners.discard(q)   # too slow, it reconnects

    def state(self):
        return {"t": "state", "busy": self.busy, "queued": self.queued,
                "since": self.started if self.busy else None,
                "link": self.link}

    def subscribe(self):
        q = queue.Queue(maxsize=5000)
        with self.lock:
            history = list(self.events)
            self.listeners.add(q)
        return q, history

    def unsubscribe(self, q):
        with self.lock:
            self.listeners.discard(q)


class Auth:
    def __init__(self, password):
        self.password = password
        self.sessions = {}            # token -> expiry
        self.fails = {}               # ip -> [count, first failure time]
        self.lock = threading.Lock()

    def locked(self, ip):
        with self.lock:
            f = self.fails.get(ip)
            if f and f[0] >= LOCKOUT_FAILS:
                if time.time() - f[1] < LOCKOUT_SECS:
                    return True
                del self.fails[ip]
            return False

    def login(self, ip, given):
        ok = hmac.compare_digest(given.encode(), self.password.encode())
        with self.lock:
            if not ok:
                f = self.fails.setdefault(ip, [0, time.time()])
                f[0] += 1
                return None
            self.fails.pop(ip, None)
            tok = secrets.token_urlsafe(32)
            self.sessions[tok] = time.time() + SESSION_TTL
            return tok

    def check(self, tok):
        if not tok:
            return False
        with self.lock:
            exp = self.sessions.get(tok)
            if exp is None:
                return False
            if exp < time.time():
                del self.sessions[tok]
                return False
            return True

    def logout(self, tok):
        with self.lock:
            self.sessions.pop(tok, None)


def blocked(cmd):
    words = cmd.split()
    if not words:
        return True
    if words[0].lower() in BLOCKED:
        return True
    if len(words) >= 3 and words[0].lower() == "script" and words[1].lower() == "run":
        name = os.path.splitext(os.path.basename(words[2]))[0].lower()
        return name in BLOCKED_SCRIPTS
    return False


# -------------------------------------------------------- remote relay ----
#
# Remote mode: the Proxmark is plugged into (or paired with) the device that
# opens the page, not the machine running this server. The browser talks to
# the Proxmark over Web Bluetooth or Web Serial and pipes the raw bytes over a
# WebSocket to /api/link. The relay exposes that stream on 127.0.0.1 as a TCP
# port, and the pm3 client here connects to it with hw connect -p tcp:...

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
WS_MAX = 1 << 20


def ws_accept(key):
    return base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()


def read_exact(rfile, n):
    buf = b""
    while len(buf) < n:
        chunk = rfile.read(n - len(buf))
        if not chunk:
            raise EOFError
        buf += chunk
    return buf


def ws_read(rfile):
    """One client frame as (opcode, payload). Raises EOFError on close."""
    b0, b1 = read_exact(rfile, 2)
    n = b1 & 0x7F
    if n == 126:
        n = struct.unpack(">H", read_exact(rfile, 2))[0]
    elif n == 127:
        n = struct.unpack(">Q", read_exact(rfile, 8))[0]
    if not b1 & 0x80 or n > WS_MAX:      # clients must mask; cap the size
        raise EOFError
    mask = read_exact(rfile, 4)
    data = read_exact(rfile, n)
    if n:
        key = (mask * (n // 4 + 1))[:n]
        data = (int.from_bytes(data, "big") ^ int.from_bytes(key, "big")).to_bytes(n, "big")
    return b0 & 0x0F, data


def ws_frame(op, data=b""):
    n = len(data)
    if n < 126:
        head = struct.pack(">BB", 0x80 | op, n)
    elif n < 65536:
        head = struct.pack(">BBH", 0x80 | op, 126, n)
    else:
        head = struct.pack(">BBQ", 0x80 | op, 127, n)
    return head + data


class Relay:
    def __init__(self, hub, port):
        self.hub = hub
        self.port = port
        self.lock = threading.Lock()      # guards ws / tcp below
        self.wfile = None                 # linked browser
        self.conn = None
        self.tcp = None                   # pm3 client connection
        self.running = True
        self.lsock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.lsock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        self.lsock.bind(("127.0.0.1", port))
        self.lsock.listen(1)
        hub.link = False

    def start(self):
        threading.Thread(target=self.accept_loop, daemon=True).start()

    def stop(self):
        self.running = False
        for s in (self.lsock, self.tcp, self.conn):
            try:
                if s:
                    s.close()
            except OSError:
                pass

    def accept_loop(self):
        while self.running:
            try:
                c, _ = self.lsock.accept()
            except OSError:
                break
            c.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            with self.lock:
                old, self.tcp = self.tcp, c
            if old:
                old.close()
            threading.Thread(target=self.pump, args=(c,), daemon=True).start()

    def send_ws(self, op, data=b""):
        with self.lock:
            w = self.wfile
            if w is None:
                return False
            try:
                w.write(ws_frame(op, data))
                w.flush()
                return True
            except OSError:
                return False

    def pump(self, c):                    # pm3 client -> browser
        while True:
            try:
                data = c.recv(4096)
            except OSError:
                break
            if not data:
                break
            self.send_ws(2, data)         # dropped when nothing is linked
        with self.lock:
            if self.tcp is c:
                self.tcp = None
        c.close()

    def serve_ws(self, rfile, wfile, conn, who):
        with self.lock:
            old, self.wfile, self.conn = self.conn, wfile, conn
        if old:                           # newest browser wins
            try:
                old.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        hub = self.hub
        hub.link = True
        hub.publish({"t": "note", "text": "device linked from " + who})
        cmd = "hw connect -p tcp:127.0.0.1:%d" % self.port
        with hub.lock:
            hub.queued += 1
        hub.jobs.put((cmd, who))
        hub.publish(hub.state())
        try:
            while self.running:
                op, data = ws_read(rfile)
                if op in (0, 1, 2):
                    tcp = self.tcp
                    if tcp and data:
                        try:
                            tcp.sendall(data)
                        except OSError:
                            pass
                elif op == 8:
                    self.send_ws(8, data[:2])
                    break
                elif op == 9:
                    self.send_ws(10, data)
        except (EOFError, OSError, ValueError):
            pass
        finally:
            with self.lock:
                mine = self.wfile is wfile
                if mine:
                    self.wfile = self.conn = None
                    tcp, self.tcp = self.tcp, None
            if mine:
                if tcp:
                    tcp.close()           # the pm3 client sees the device go
                hub.link = False
                hub.publish({"t": "note", "text": "device unlinked"})
                hub.publish(hub.state())


# ----------------------------------------------------------------- http ----

def make_handler(hub, auth, page, relay=None):

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "pm5_web"
        sys_version = ""

        def log_message(self, fmt, *args):   # keep the client console clean
            pass

        # -- helpers
        def ip(self):
            # Behind a reverse proxy every request comes from the proxy, so the
            # real address is the last hop it appended to X-Forwarded-For.
            if self.server.behind_proxy:
                fwd = self.headers.get("X-Forwarded-For", "").split(",")[-1].strip()
                if fwd:
                    return fwd
            return self.client_address[0]

        def cookie(self):
            for part in self.headers.get("Cookie", "").split(";"):
                k, _, v = part.strip().partition("=")
                if k == "pm5s":
                    return v
            return None

        def send(self, code, body=b"", ctype="application/json", extra=()):
            if isinstance(body, (dict, list)):
                body = json.dumps(body).encode()
            elif isinstance(body, str):
                body = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; script-src 'unsafe-inline'; "
                             "style-src 'unsafe-inline'; frame-ancestors 'none'")
            for k, v in extra:
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def authed(self):
            return auth.check(self.cookie())

        def body_json(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n > 8192:
                raise ValueError("too large")
            raw = self.rfile.read(n) if n else b"{}"
            return json.loads(raw or b"{}")

        def same_origin(self):
            if self.headers.get("X-PM5") != "1":
                return False
            origin = self.headers.get("Origin")
            if origin is None:
                return True
            host = self.headers.get("Host", "")
            return urllib.parse.urlsplit(origin).netloc == host

        # -- GET
        def do_GET(self):
            path = urllib.parse.urlsplit(self.path).path
            if path == "/":
                return self.send(200, page, "text/html; charset=utf-8")
            if path == "/api/status":
                if not self.authed():
                    return self.send(401, {"error": "login"})
                return self.send(200, hub.state())
            if path == "/api/events":
                if not self.authed():
                    return self.send(401, {"error": "login"})
                return self.events()
            if path == "/api/link":
                return self.link()
            return self.send(404, {"error": "not found"})

        def link(self):
            if relay is None:
                return self.send(404, {"error": "remote mode is off"})
            if not self.authed():
                return self.send(401, {"error": "login"})
            origin = self.headers.get("Origin")
            if not origin or urllib.parse.urlsplit(origin).netloc != self.headers.get("Host", ""):
                return self.send(403, {"error": "origin"})
            key = self.headers.get("Sec-WebSocket-Key", "")
            if self.headers.get("Upgrade", "").lower() != "websocket" or not key:
                return self.send(400, {"error": "websocket only"})
            self.send_response(101)
            self.send_header("Upgrade", "websocket")
            self.send_header("Connection", "Upgrade")
            self.send_header("Sec-WebSocket-Accept", ws_accept(key))
            self.end_headers()
            self.wfile.flush()
            self.close_connection = True
            self.connection.settimeout(None)
            relay.serve_ws(self.rfile, self.wfile, self.connection, self.ip())

        def events(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            q, history = hub.subscribe()
            try:
                self.wfile.write(b"event: reset\ndata: {}\n\n")
                for ev in history:
                    self.wfile.write(f"data: {json.dumps(ev)}\n\n".encode())
                self.wfile.write(f"data: {json.dumps(hub.state())}\n\n".encode())
                self.wfile.flush()
                while not self.server.stopping:
                    try:
                        ev = q.get(timeout=15)
                        data = f"data: {json.dumps(ev)}\n\n"
                        # send what's waiting in one write
                        while len(data) < 65536:
                            try:
                                data += f"data: {json.dumps(q.get_nowait())}\n\n"
                            except queue.Empty:
                                break
                    except queue.Empty:
                        data = ": ping\n\n"
                    if self.server.stopping:
                        break
                    self.wfile.write(data.encode())
                    self.wfile.flush()
            except (OSError, ValueError):
                pass
            finally:
                hub.unsubscribe(q)

        # -- POST
        def do_POST(self):
            path = urllib.parse.urlsplit(self.path).path
            if not self.same_origin():
                return self.send(403, {"error": "bad origin"})
            try:
                data = self.body_json()
            except (ValueError, json.JSONDecodeError):
                return self.send(400, {"error": "bad request"})

            if path == "/api/login":
                if auth.locked(self.ip()):
                    return self.send(429, {"error": "too many attempts, wait a few minutes"})
                tok = auth.login(self.ip(), str(data.get("password", "")))
                if tok is None:
                    print(f"[!] pm5_web: failed login from {self.ip()}", flush=True)
                    return self.send(401, {"error": "wrong password"})
                secure = "; Secure" if (self.server.tls or self.server.behind_proxy) else ""
                print(f"[+] pm5_web: {self.ip()} logged in", flush=True)
                return self.send(200, {"ok": True}, extra=[(
                    "Set-Cookie",
                    f"pm5s={tok}; Path=/; HttpOnly; SameSite=Strict; Max-Age={SESSION_TTL}{secure}")])

            if not self.authed():
                return self.send(401, {"error": "login"})

            if path == "/api/logout":
                auth.logout(self.cookie())
                return self.send(200, {"ok": True},
                                 extra=[("Set-Cookie", "pm5s=; Path=/; Max-Age=0")])

            if path == "/api/run":
                line = str(data.get("cmd", "")).replace("\r", " ").replace("\n", " ").strip()
                cmds = [c.strip() for c in line.split(";") if c.strip()]
                if not cmds:
                    return self.send(400, {"error": "empty command"})
                bad = [c for c in cmds if blocked(c)]
                if bad:
                    return self.send(403, {"error": f"not allowed from the web: {bad[0]}"})
                with hub.lock:
                    if hub.queued + len(cmds) > MAX_QUEUE:
                        return self.send(429, {"error": "queue full"})
                    hub.queued += len(cmds)
                for c in cmds:
                    hub.jobs.put((c, self.ip()))
                hub.publish(hub.state())
                return self.send(200, {"ok": True, "queued": hub.queued})

            if path == "/api/stop":
                with hub.lock:
                    running = hub.busy is not None
                    drop = 0
                    if data.get("clear"):
                        while True:
                            try:
                                hub.jobs.get_nowait()
                                drop += 1
                            except queue.Empty:
                                break
                        hub.queued -= drop
                    sent = False
                    if running and not hub.stop_sent:
                        sent = inject_enter()
                        hub.stop_sent = sent
                if drop:
                    hub.publish({"t": "note", "text": f"cleared {drop} queued command(s)"})
                hub.publish(hub.state())
                if running and not sent and not hub.stop_sent:
                    return self.send(200, {"ok": False, "error":
                                           "can't send Stop: the client has no Windows console"})
                return self.send(200, {"ok": True, "stopped": running})

            return self.send(404, {"error": "not found"})

    return Handler


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False
    stopping = False
    tls = False
    behind_proxy = False

    def handle_error(self, request, client_address):
        # A browser dropping an idle keep-alive socket isn't worth a traceback.
        if isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            return
        super().handle_error(request, client_address)


def lan_addresses():
    addrs = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))   # no packet is sent
        addrs.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            addrs.add(info[4][0])
    except OSError:
        pass
    addrs.discard("127.0.0.1")
    return sorted(addrs)


# ----------------------------------------------------------------- main ----

class OfflineClient:
    """Stands in for pm3.pm3() when the client starts with no device.

    The C side ignores the device pointer for console calls, so passing
    NULL runs commands the same way, `hw connect` included.
    """

    name = "Proxmark"

    def console_stream(self, cmd, cb, quiet=True):
        return pm3._pm3.pm3_console_stream(None, cmd, cb, quiet)


def main():
    ap = argparse.ArgumentParser(prog="script run pm5_web",
                                 description="Web companion: run client commands from any device")
    ap.add_argument("--host", default="0.0.0.0",
                    help="address to listen on (default 0.0.0.0, all interfaces; 127.0.0.1 for this PC only)")
    ap.add_argument("--port", type=int, default=8765, help="port (default 8765)")
    ap.add_argument("--password", help="login password (default: PM5_WEB_PASSWORD, or a generated one)")
    ap.add_argument("--cert", help="TLS certificate (PEM) to serve HTTPS (or PM5_WEB_CERT)")
    ap.add_argument("--key", help="TLS private key (PEM) (or PM5_WEB_KEY)")
    ap.add_argument("--echo", action="store_true", help="also show command output in this console")
    ap.add_argument("--remote", action="store_true",
                    help="the Proxmark connects to the browser's device (Web Bluetooth / Web Serial)")
    ap.add_argument("--relay-port", type=int, default=18889,
                    help="local TCP port the pm3 client uses to reach the browser (default 18889)")
    ap.add_argument("--behind-proxy", action="store_true",
                    help="running behind an HTTPS reverse proxy (Caddy, nginx): trust X-Forwarded-For "
                         "for the client address and mark the session cookie Secure "
                         "(also on with PM5_WEB_BEHIND_PROXY=1)")
    args = ap.parse_args()
    if os.environ.get("PM5_WEB_BEHIND_PROXY", "").lower() in ("1", "true", "yes"):
        args.behind_proxy = True
    # Container panels set options through the environment.
    args.cert = args.cert or os.environ.get("PM5_WEB_CERT") or None
    args.key = args.key or os.environ.get("PM5_WEB_KEY") or None

    password = args.password or os.environ.get("PM5_WEB_PASSWORD") or secrets.token_urlsafe(9)
    if len(password) < 6:
        print("[-] pm5_web: use a password of 6 characters or more", flush=True)
        return

    try:
        p = pm3.pm3()
    except OSError:
        if not args.remote:
            print("[-] pm5_web needs a connected Proxmark (or use --remote)", flush=True)
            return
        # Offline client: the device arrives later through `hw connect`.
        p = OfflineClient()

    here = os.path.dirname(os.path.abspath(__file__))
    page = PAGE.replace("__DEVICE__", html_escape(getattr(p, "name", "") or "Proxmark"))
    page = page.replace("__REMOTE__", "1" if args.remote else "0")
    hub = Hub()
    auth = Auth(password)

    relay = None
    if args.remote:
        try:
            relay = Relay(hub, args.relay_port)
        except OSError as e:
            print(f"[-] pm5_web: can't open relay port 127.0.0.1:{args.relay_port}: {e}", flush=True)
            return

    try:
        srv = Server((args.host, args.port), make_handler(hub, auth, page.encode(), relay))
    except OSError as e:
        print(f"[-] pm5_web: can't listen on {args.host}:{args.port}: {e}", flush=True)
        if relay:
            relay.stop()
        return
    srv.behind_proxy = args.behind_proxy
    scheme = "http"
    if args.cert or args.key:
        if not (args.cert and args.key):
            print("[-] pm5_web: give both --cert and --key", flush=True)
            return
        # Embedded Python (inside proxmark3.exe) can't find _ssl's DLLs on its own,
        # so import ssl only when TLS is wanted and point it at the Python bin dir.
        for d in (os.path.join(sys.base_prefix, "bin"), sys.base_prefix):
            try:
                os.add_dll_directory(d)
            except (OSError, AttributeError):
                pass
        import ssl
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(args.cert, args.key)
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
        srv.tls = True
        scheme = "https"

    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.3}, daemon=True)
    t.start()
    if relay:
        relay.start()

    print("[+] pm5_web is running", flush=True)
    hosts = ["127.0.0.1"] + (lan_addresses() if args.host in ("0.0.0.0", "") else [])
    if args.host not in ("0.0.0.0", "", "127.0.0.1"):
        hosts = [args.host]
    for h in hosts:
        print(f"[=]   {scheme}://{h}:{args.port}/", flush=True)
    if args.password or os.environ.get("PM5_WEB_PASSWORD"):
        print("[=] password: the one you set", flush=True)
    else:
        print(f"[=] password: {password}", flush=True)
    if args.behind_proxy:
        print("[=] behind a reverse proxy: open the proxy's HTTPS address, not the URLs above", flush=True)
    elif not srv.tls and args.host != "127.0.0.1":
        print("[!] plain HTTP: use it on your LAN or Tailscale, don't expose it to the internet", flush=True)
    if _win_console() is None:
        print("[!] no Windows console: the page's Stop button can't abort commands (they run to the end)", flush=True)
    if relay:
        print(f"[=] remote mode: open the page on the device the Proxmark is paired with,", flush=True)
        print(f"[=]   then press Connect Bluetooth or Connect USB (relay on 127.0.0.1:{args.relay_port})", flush=True)
        if not (srv.tls or args.behind_proxy):
            print("[!] browsers allow Bluetooth/USB only on HTTPS or localhost: use --cert/--key or an HTTPS proxy", flush=True)
    print("[=] Press <Enter> here (with no command running) to stop the server", flush=True)

    def on_output(text):
        if text:
            hub.publish({"t": "out", "text": text})

    # Stop cleanly on Ctrl-C / SIGTERM (docker stop, the panel's Stop button),
    # even when started with SIGINT ignored, as background jobs are.
    def on_signal(signum, frame):
        raise KeyboardInterrupt
    for name in ("SIGINT", "SIGTERM"):
        try:
            signal.signal(getattr(signal, name), on_signal)
        except (AttributeError, ValueError, OSError):
            pass    # not the main thread, or no such signal here

    try:
        while True:
            try:
                cmd, who = hub.jobs.get(timeout=0.25)
            except queue.Empty:
                if enter_pressed():
                    break
                continue
            with hub.lock:
                hub.queued = max(0, hub.queued - 1)
                hub.busy = cmd
                hub.started = time.time()
                hub.stop_sent = False
            hub.publish({"t": "cmd", "cmd": cmd, "who": who})
            hub.publish(hub.state())
            if args.echo:
                print(f"[web {who}] {cmd}", flush=True)
            t0 = time.time()
            try:
                rc = p.console_stream(cmd, on_output, not args.echo)
            except Exception as e:      # keep serving whatever one command does
                hub.publish({"t": "out", "text": f"[-] pm5_web: {e}\n"})
                rc = -1
            with hub.lock:
                aborted = hub.stop_sent
                hub.busy = None
                hub.stop_sent = False
            if aborted:
                # the command may have ended before it read our <Enter>
                flush_console_input()
            hub.publish({"t": "done", "cmd": cmd, "rc": rc,
                         "ms": int((time.time() - t0) * 1000), "aborted": aborted})
            hub.publish(hub.state())
    except KeyboardInterrupt:
        pass
    finally:
        srv.stopping = True
        if relay:
            relay.stop()
        hub.publish({"t": "note", "text": "server stopped"})
        srv.shutdown()
        srv.server_close()
        print("[+] pm5_web stopped", flush=True)


def html_escape(s):
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
             .replace('"', "&quot;"))


# ----------------------------------------------------------------- page ----

PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="color-scheme" content="dark">
<title>PM5 console</title>
<style>
  :root {
    --bg: #0f1113; --panel: #171a1d; --line: #262b30; --text: #d7dade; --dim: #8a929a;
    --accent: #6cb6ff; --ok: #5fd38d; --err: #ff6b6b; --warn: #f2c15b; --info: #8fb8ff;
    --mono: ui-monospace, "Cascadia Mono", "SF Mono", Menlo, Consolas, monospace;
    --sans: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
  }
  * { box-sizing: border-box; }
  html, body { height: 100%; margin: 0; background: var(--bg); color: var(--text); font: 15px/1.4 var(--sans); }
  body { display: flex; flex-direction: column; height: 100dvh; }
  header { display: flex; align-items: center; gap: 12px; padding: 10px 14px;
           padding-top: max(10px, env(safe-area-inset-top)); border-bottom: 1px solid var(--line); background: var(--panel); }
  header h1 { font-size: 15px; font-weight: 600; margin: 0; }
  #status { font-size: 13px; color: var(--dim); flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  #status.busy { color: var(--warn); }
  #status.off { color: var(--err); }
  button { font: 14px var(--sans); color: var(--text); background: #22272c; border: 1px solid #343b42;
           border-radius: 8px; padding: 8px 12px; min-height: 40px; cursor: pointer; }
  button:hover { background: #2a3036; }
  button:focus-visible, input:focus-visible { outline: 2px solid var(--accent); outline-offset: 1px; }
  button:disabled { opacity: .45; cursor: default; }
  button.primary { background: #1f4f80; border-color: #2c6aa8; }
  button.danger { background: #5a2226; border-color: #8a333a; }
  button.link { background: none; border: none; color: var(--dim); min-height: 0; padding: 4px 6px; }
  #out { flex: 1; overflow-y: auto; margin: 0; padding: 12px 14px; font: 13px/1.45 var(--mono);
         white-space: pre-wrap; word-break: break-word; }
  #out .cmd { color: var(--accent); margin-top: 10px; }
  #out .meta { color: var(--dim); font-size: 12px; }
  #out .ok { color: var(--ok); } #out .err { color: var(--err); } #out .warn { color: var(--warn); }
  #out .info { color: var(--info); } #out .dbg { color: var(--dim); }
  .quick { display: flex; gap: 8px; padding: 8px 14px; overflow-x: auto; border-top: 1px solid var(--line); }
  .quick button { white-space: nowrap; font: 13px var(--mono); min-height: 36px; }
  form#run { display: flex; gap: 8px; padding: 10px 14px; padding-bottom: max(10px, env(safe-area-inset-bottom));
             border-top: 1px solid var(--line); background: var(--panel); }
  form#run label { position: absolute; left: -9999px; }
  input { font: 15px var(--mono); color: var(--text); background: #0b0d0f; border: 1px solid #343b42;
          border-radius: 8px; padding: 8px 10px; min-height: 40px; min-width: 0; }
  #cmd { flex: 1; }
  #login { margin: auto; width: min(360px, 92vw); display: flex; flex-direction: column; gap: 12px; }
  #login h1 { font-size: 18px; margin: 0; }
  #login p { margin: 0; color: var(--dim); font-size: 14px; }
  #login .error { color: var(--err); min-height: 1.4em; }
  #app { display: none; flex-direction: column; flex: 1; min-height: 0; }
  body.in #app { display: flex; } body.in #login { display: none; }
  .ansi-b { font-weight: 700; }
  #device { display: none; align-items: center; flex-wrap: wrap; gap: 8px; padding: 8px 14px;
            border-bottom: 1px solid var(--line); background: var(--panel); }
  body.remote #device { display: flex; }
  #devstate { font-size: 13px; color: var(--dim); flex: 1; min-width: 12em; }
  #devstate.on { color: var(--ok); } #devstate.err { color: var(--err); }
  #devhint { flex-basis: 100%; margin: 0; font-size: 13px; color: var(--dim); }
  #devhint:empty { display: none; }
</style>
</head>
<body>
<form id="login" autocomplete="on">
  <h1>PM5 console</h1>
  <p>Enter the password the pm3 client printed when pm5_web started.</p>
  <input id="pw" type="password" name="password" autocomplete="current-password" aria-label="Password" placeholder="Password" required>
  <button class="primary" type="submit">Log in</button>
  <div class="error" id="loginerr" role="alert"></div>
</form>

<div id="app">
  <header>
    <h1>__DEVICE__</h1>
    <div id="status" role="status" aria-live="polite">Connecting</div>
    <button class="link" id="clear" type="button">Clear</button>
    <button class="link" id="logout" type="button">Log out</button>
  </header>
  <section id="device" aria-label="Proxmark connection">
    <div id="devstate" role="status" aria-live="polite">No Proxmark connected to this device</div>
    <button type="button" id="usebt">Connect Bluetooth</button>
    <button type="button" id="useusb">Connect USB</button>
    <button type="button" id="devoff" hidden>Disconnect</button>
    <p id="devhint"></p>
  </section>
  <pre id="out" aria-live="off"></pre>
  <div class="quick" role="group" aria-label="Common commands">
    <button type="button" data-cmd="hw version">hw version</button>
    <button type="button" data-cmd="hw status">hw status</button>
    <button type="button" data-cmd="hf search">hf search</button>
    <button type="button" data-cmd="lf search">lf search</button>
    <button type="button" data-cmd="hf 14a info">hf 14a info</button>
    <button type="button" data-cmd="hf mfu info">hf mfu info</button>
    <button type="button" data-cmd="pm5 bwm ble status">ble status</button>
    <button type="button" data-cmd="pm5 bwm wifi status">wifi status</button>
  </div>
  <form id="run" autocomplete="off">
    <label for="cmd">Command</label>
    <input id="cmd" enterkeyhint="send" autocapitalize="off" autocorrect="off" spellcheck="false" placeholder="pm3 command, ; to chain">
    <button class="primary" type="submit" id="send">Run</button>
    <button class="danger" type="button" id="stop" disabled>Stop</button>
  </form>
</div>

<script>
"use strict";
const $ = (id) => document.getElementById(id);
const out = $("out"), status = $("status");
let es = null, busy = null, queued = 0, since = 0, timer = null;
const hist = JSON.parse(localStorage.getItem("pm5hist") || "[]"); let hpos = hist.length;

async function post(path, body) {
  const r = await fetch(path, { method: "POST", credentials: "same-origin",
    headers: { "Content-Type": "application/json", "X-PM5": "1" }, body: JSON.stringify(body || {}) });
  let data = {}; try { data = await r.json(); } catch (e) {}
  return { status: r.status, data };
}

// ---- output rendering: ANSI colours, else colour by [+] [-] [!] prefixes
const SGR = { 30:"#5b6168",31:"#ff6b6b",32:"#5fd38d",33:"#f2c15b",34:"#6cb6ff",35:"#d69cff",36:"#5fd3d3",37:"#d7dade",
              90:"#8a929a",91:"#ff8f8f",92:"#86e5a9",93:"#ffd98a",94:"#9ccdff",95:"#e3b8ff",96:"#8ee8e8",97:"#ffffff" };
let pending = "", sgr = { fg: null, b: false }, curLine = null;
function prefixClass(t) {
  const m = /^\s*\[([+\-!=#?])\]/.exec(t);
  return m ? ({ "+":"ok","-":"err","!":"warn","=":"info","#":"dbg","?":"info" })[m[1]] : "";
}
function newLine(cls) { curLine = document.createElement("div"); if (cls) curLine.className = cls; out.appendChild(curLine); return curLine; }
function appendText(text) {
  const stick = out.scrollHeight - out.scrollTop - out.clientHeight < 40;
  text = pending + text.replace(/\r(?!\n)/g, "\n").replace(/\r/g, ""); pending = "";
  const esc = text.lastIndexOf("\x1b");
  if (esc >= 0 && !/^\x1b\[[0-9;]*[A-Za-z]/.test(text.slice(esc))) { pending = text.slice(esc); text = text.slice(0, esc); }
  const parts = text.split(/(\x1b\[[0-9;]*[A-Za-z])/);
  for (const part of parts) {
    if (!part) continue;
    if (part[0] === "\x1b") {
      if (part.endsWith("m")) for (const c of (part.slice(2, -1) || "0").split(";").map(Number)) {
        if (c === 0) sgr = { fg: null, b: false }; else if (c === 1) sgr.b = true; else if (c === 22) sgr.b = false;
        else if (c === 39) sgr.fg = null; else if (SGR[c]) sgr.fg = SGR[c];
      }
      continue;
    }
    const lines = part.split("\n");
    lines.forEach((seg, i) => {
      if (i > 0 || !curLine || curLine.dataset.kind !== "out") { newLine(); curLine.dataset.kind = "out"; }
      if (!seg) return;
      if (!curLine.textContent) { const c = prefixClass(seg); if (c) curLine.className = c; }
      const span = document.createElement("span"); span.textContent = seg;
      if (sgr.fg) span.style.color = sgr.fg; if (sgr.b) span.className = "ansi-b";
      curLine.appendChild(span);
    });
  }
  while (out.childElementCount > 6000) out.firstChild.remove();
  if (stick) out.scrollTop = out.scrollHeight;
}
function appendLine(text, cls) {
  const l = newLine(cls); l.textContent = text; l.dataset.kind = "meta"; out.scrollTop = out.scrollHeight;
}

function render() {
  $("stop").disabled = !busy && !queued;
  status.className = busy ? "busy" : "";
  if (!es || es.readyState !== 1) { status.className = "off"; status.textContent = "Reconnecting"; return; }
  if (busy) {
    const s = Math.round((Date.now() / 1000 - since));
    status.textContent = `Running: ${busy} (${s}s)` + (queued ? `, ${queued} queued` : "");
  } else status.textContent = queued ? `${queued} queued` : "Ready";
}

function onEvent(ev) {
  if (ev.t === "out") appendText(ev.text);
  else if (ev.t === "cmd") { sgr = { fg: null, b: false }; appendLine(`pm3 --> ${ev.cmd}`, "cmd"); }
  else if (ev.t === "done") appendLine(`${ev.aborted ? "stopped" : "done"} in ${(ev.ms / 1000).toFixed(1)}s` +
                                       (ev.rc && !ev.aborted ? `, code ${ev.rc}` : ""), "meta");
  else if (ev.t === "note") appendLine(ev.text, "meta");
  else if (ev.t === "state") { busy = ev.busy; queued = ev.queued; since = ev.since || 0; linked = ev.link; render(); devRender(); }
}

function connect() {
  if (es) es.close();
  es = new EventSource("/api/events");
  es.addEventListener("reset", () => { out.textContent = ""; curLine = null; pending = ""; });
  es.onmessage = (m) => onEvent(JSON.parse(m.data));
  es.onopen = render;
  es.onerror = async () => {
    render();
    const r = await fetch("/api/status", { credentials: "same-origin" }).catch(() => null);
    if (r && r.status === 401) { es.close(); es = null; showLogin(); }
  };
  clearInterval(timer); timer = setInterval(render, 1000);
}

function showLogin(msg) { document.body.classList.remove("in"); $("loginerr").textContent = msg || ""; $("pw").focus(); }
function showApp() { document.body.classList.add("in"); connect(); $("cmd").focus(); }

$("login").addEventListener("submit", async (e) => {
  e.preventDefault();
  const r = await post("/api/login", { password: $("pw").value }).catch(() => ({ status: 0, data: { error: "can't reach the server" } }));
  if (r.status === 200) { $("pw").value = ""; showApp(); } else showLogin(r.data.error || "login failed");
});
$("logout").onclick = async () => { await post("/api/logout"); if (es) es.close(); es = null; showLogin(); };
$("clear").onclick = () => { out.textContent = ""; curLine = null; };

async function run(cmd) {
  cmd = cmd.trim(); if (!cmd) return;
  if (hist[hist.length - 1] !== cmd) { hist.push(cmd); if (hist.length > 200) hist.shift(); localStorage.setItem("pm5hist", JSON.stringify(hist)); }
  hpos = hist.length;
  const r = await post("/api/run", { cmd });
  if (r.status === 401) return showLogin("session ended, log in again");
  if (r.status !== 200) appendLine(r.data.error || `error ${r.status}`, "err");
}
$("run").addEventListener("submit", (e) => { e.preventDefault(); const c = $("cmd").value; $("cmd").value = ""; run(c); });
document.querySelectorAll(".quick button").forEach((b) => b.onclick = () => run(b.dataset.cmd));
$("stop").onclick = async () => {
  const r = await post("/api/stop", { clear: true });
  if (r.data && r.data.error) appendLine(r.data.error, "warn");
};
$("cmd").addEventListener("keydown", (e) => {
  if (e.key === "ArrowUp" && hpos > 0) { $("cmd").value = hist[--hpos]; e.preventDefault(); }
  else if (e.key === "ArrowDown") { hpos = Math.min(hist.length, hpos + 1); $("cmd").value = hist[hpos] || ""; e.preventDefault(); }
});

// ---- remote mode: this browser carries the Proxmark link to the server
// device <-> this page <-> WebSocket /api/link <-> relay <-> pm3 client
const REMOTE = "__REMOTE__" === "1";
const BLE_SVC = "0000ae86-0000-1000-8000-00805f9b34fb", BLE_CHR = "0000ae88-0000-1000-8000-00805f9b34fb";
let linked = null, dev = null, link = null, relink = null, devErr = "";

function devRender() {
  if (!REMOTE) return;
  const st = $("devstate");
  st.className = devErr ? "err" : (dev && linked ? "on" : "");
  if (devErr) st.textContent = devErr;
  else if (!dev) st.textContent = "No Proxmark connected to this device";
  else if (linked) st.textContent = `${dev.label} connected and linked to the server`;
  else st.textContent = `${dev.label} connected, linking to the server`;
  $("usebt").hidden = $("useusb").hidden = !!dev;
  $("devoff").hidden = !dev;
}

function devHint() {
  const why = [];
  if (!window.isSecureContext) why.push("Bluetooth and USB only work over HTTPS (or on localhost). Start pm5_web with --cert/--key, or put it behind an HTTPS reverse proxy.");
  else {
    if (!navigator.bluetooth) why.push("This browser has no Web Bluetooth: use Chrome or Edge (on iPhone, the Bluefy app).");
    if (!navigator.serial) why.push("This browser has no Web Serial, so USB is unavailable: use Chrome or Edge on a computer.");
  }
  $("usebt").disabled = !window.isSecureContext || !navigator.bluetooth;
  $("useusb").disabled = !window.isSecureContext || !navigator.serial;
  $("devhint").textContent = why.join(" ");
}

function openLink() {
  clearTimeout(relink); relink = null;
  if (!dev) return;
  const ws = new WebSocket((location.protocol === "https:" ? "wss" : "ws") + "://" + location.host + "/api/link");
  ws.binaryType = "arraybuffer";
  ws.onmessage = (m) => { if (dev && m.data instanceof ArrayBuffer) dev.write(new Uint8Array(m.data)); };
  ws.onclose = () => {
    if (link !== ws) return;
    link = null; devRender();
    if (dev) relink = setTimeout(openLink, 2000);   // server restarted or another tab took over
  };
  link = ws;
}

function toServer(u8) { if (link && link.readyState === 1) link.send(u8); }

function devLost(msg) {
  if (!dev) return;
  const d = dev; dev = null;
  try { d.close(); } catch (e) {}
  clearTimeout(relink); relink = null;
  if (link) { const ws = link; link = null; ws.close(); }
  devErr = msg || ""; devRender();
}

async function useBluetooth() {
  devErr = "";
  const d = await navigator.bluetooth.requestDevice({ filters: [{ services: [BLE_SVC] }, { namePrefix: "PM5" }], optionalServices: [BLE_SVC] });
  $("devstate").textContent = `Connecting to ${d.name || "Proxmark"}`;
  const gatt = await d.gatt.connect();
  const chr = await (await gatt.getPrimaryService(BLE_SVC)).getCharacteristic(BLE_CHR);
  chr.addEventListener("characteristicvaluechanged", (e) => {
    const v = e.target.value; toServer(new Uint8Array(v.buffer, v.byteOffset, v.byteLength).slice());
  });
  await chr.startNotifications();
  d.addEventListener("gattserverdisconnected", () => devLost("Bluetooth connection lost"));
  let chain = Promise.resolve();
  const put = chr.writeValueWithoutResponse ? (b) => chr.writeValueWithoutResponse(b) : (b) => chr.writeValue(b);
  return {
    label: d.name || "Bluetooth Proxmark",
    write(u8) {
      chain = chain.then(async () => { for (let i = 0; i < u8.length; i += 20) await put(u8.slice(i, i + 20)); })
                   .catch((e) => devLost("Bluetooth write failed: " + e.message));
    },
    close() { if (gatt.connected) gatt.disconnect(); },
  };
}

async function useUsb() {
  devErr = "";
  const port = await navigator.serial.requestPort();
  await port.open({ baudRate: 115200 });
  const writer = port.writable.getWriter();
  const reader = port.readable.getReader();
  let closing = false;
  (async () => {
    try { for (;;) { const { value, done } = await reader.read(); if (done) break; if (value) toServer(value); } }
    catch (e) { if (!closing) devLost("USB connection lost"); }
  })();
  let chain = Promise.resolve();
  return {
    label: "USB Proxmark",
    write(u8) { chain = chain.then(() => writer.write(u8)).catch((e) => devLost("USB write failed: " + e.message)); },
    async close() {
      closing = true;
      try { await reader.cancel(); } catch (e) {} reader.releaseLock();
      try { writer.releaseLock(); } catch (e) {}
      try { await port.close(); } catch (e) {}
    },
  };
}

async function attach(how) {
  if (dev) return;
  $("usebt").disabled = $("useusb").disabled = true;
  try { dev = await how(); devErr = ""; openLink(); }
  catch (e) { if (e.name !== "NotFoundError") devErr = "Couldn't connect: " + e.message; }   // NotFoundError: picker cancelled
  finally { devHint(); devRender(); }
}

if (REMOTE) {
  document.body.classList.add("remote");
  $("usebt").onclick = () => attach(useBluetooth);
  $("useusb").onclick = () => attach(useUsb);
  $("devoff").onclick = () => devLost("");
  devHint(); devRender();
}

fetch("/api/status", { credentials: "same-origin" }).then((r) => r.status === 200 ? showApp() : showLogin()).catch(() => showLogin());
</script>
</body>
</html>
"""

if __name__ == "__main__":
    main()
