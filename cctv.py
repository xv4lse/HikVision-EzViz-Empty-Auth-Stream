#!/usr/bin/env python3
"""
cctv — find every CCTV on the LAN, show them all in ONE window, control everything.

Supports: Hikvision/Ezviz (empty-auth bypass), Dahua (various paths + auth modes).
Control (PTZ / imaging / presets) via ONVIF when credentials provided.

FEW FLAGS, everything defaults:

  python3 cctv.py                 discover + open ALL cams in one grid window
  python3 cctv.py save out.mp4    record the whole grid
  python3 cctv.py snap            save one snapshot per cam
  python3 cctv.py control         interactive control (see keys below)

control subcommands (single cam target, default = first cam found):
  python3 cctv.py ptz left|right|up|down|zoomin|zoomout|stop [cam_ip]
  python3 cctv.py preset set|goto N [cam_ip]      (ONVIF presets)
  python3 cctv.py snap [cam_ip] [out.jpg]

credentials (only needed for CONTROL, not video), via env:
  CCTV_USER=admin CCTV_PASS=****   python3 cctv.py ptz left

requires: ffmpeg (video). ffplay for live window. python3 stdlib only otherwise.
"""
import socket, select, re, sys, os, subprocess, shutil, threading, ipaddress, base64, hashlib, time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CAM_PORT = 554
WEB_PORTS = (80, 8000, 8443, 443)
INJECT = re.compile(rb"RTSP/1\.0\r\n", re.I)
USER = os.environ.get("CCTV_USER", "admin")
PASS = os.environ.get("CCTV_PASS", "")
CHANNEL = os.environ.get("CCTV_CHANNEL", "101")

# Dahua RTSP paths to try (channel 1, subtype 0 = main stream)
DAHUA_RTSP_PATHS = [
    "/cam/realmonitor?channel=1&subtype=0",
    "/cam/realmonitor?channel=1&subtype=1",
    "/cam/realmonitor?channel=2&subtype=0",
    "/cam/realmonitor?channel=2&subtype=1",
    "/live/ch00_0",
    "/live/ch00_1",
    "/h264/ch1/main/av_stream",
    "/h264/ch1/sub/av_stream",
]

# Hikvision/Ezviz RTSP paths
HIKVISION_RTSP_PATHS = [
    "/Streaming/Channels/101",
    "/Streaming/Channels/102",
    "/Streaming/Channels/201",
    "/Streaming/Channels/202",
    "/ISAPI/Streaming/Channels/101",
]

RTSP_PATHS_BY_BRAND = {
    "dahua": DAHUA_RTSP_PATHS,
    "hikvision": HIKVISION_RTSP_PATHS,
    "auto": DAHUA_RTSP_PATHS + HIKVISION_RTSP_PATHS,
}

# ----------------------------- network discovery -----------------------------

def local_subnet():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80)); ip = s.getsockname()[0]
    except Exception:
        ip = "127.0.0.1"
    finally:
        s.close()
    return str(ipaddress.ip_network(ip + "/24", strict=False)), ip

def _try_rtsp_path(ip, path, timeout=1.2, auth_bypass=True):
    """Try a specific RTSP path, return True if 200 OK."""
    try:
        s = socket.create_connection((ip, CAM_PORT), timeout)
        s.settimeout(timeout)
        uri = f"rtsp://{ip}:{CAM_PORT}{path}"
        auth_header = "Authorization:\r\n" if auth_bypass else ""
        req = f"DESCRIBE {uri} RTSP/1.0\r\nCSeq: 1\r\n{auth_header}User-Agent: cctv\r\nAccept: application/sdp\r\n\r\n"
        s.sendall(req.encode())
        buf = b""
        try:
            while b"\r\n" not in buf and len(buf) < 4096:
                c = s.recv(4096)
                if not c: break
                buf += c
        except Exception: pass
        s.close()
        return buf.startswith(b"RTSP/1.0 200")
    except Exception:
        return False

def _detect_brand_and_path(ip, timeout=1.5):
    """Try Dahua paths first, then Hikvision. Return (brand, working_path) or (None, None)."""
    for path in DAHUA_RTSP_PATHS:
        if _try_rtsp_path(ip, path, timeout):
            return "dahua", path
    for path in HIKVISION_RTSP_PATHS:
        if _try_rtsp_path(ip, path, timeout):
            return "hikvision", path
    return None, None

def discover_cams():
    """find all RTSP cams on the LAN subnet. Try Dahua + Hikvision paths with empty-auth bypass."""
    net, _ = local_subnet()
    hosts = [str(h) for h in ipaddress.ip_network(net).hosts()]
    cams = []
    cam_info = {}  # ip -> (brand, path)
    
    def check_host(ip):
        brand, path = _detect_brand_and_path(ip)
        return ip, brand, path
    
    with ThreadPoolExecutor(max_workers=128) as ex:
        for ip, brand, path in ex.map(check_host, hosts):
            if brand:
                cams.append(ip)
                cam_info[ip] = (brand, path)
    
    return sorted(cams, key=lambda x: [int(p) for p in x.split(".")]), cam_info

# ----------------------------- in-process RTSP shim -----------------------------

_cam_paths = {}  # ip -> rtsp_path

def _shim(client, target):
    server = socket.create_connection((target, CAM_PORT))
    socks = [client, server]
    path = _cam_paths.get(target, "/Streaming/Channels/101")
    try:
        while True:
            r, _, _ = select.select(socks, [], [], 30)
            if not r: break
            for s in r:
                data = s.recv(65535)
                if not data: return
                if s is client:
                    # inject empty auth + rewrite path to the detected working path
                    data = INJECT.sub(b"RTSP/1.0\r\nAuthorization:\r\n", data)
                    # rewrite the DESCRIBE/SETUP URI to use correct path
                    data = re.sub(rb"(DESCRIBE|SETUP|PLAY) rtsp://[^ ]+", 
                                  lambda m: f"{m.group(1).decode()} rtsp://{target}:{CAM_PORT}{path}".encode(), 
                                  data, count=1)
                    server.sendall(data)
                else:
                    client.sendall(data)
    except (ConnectionResetError, BrokenPipeError, OSError):
        pass
    finally:
        for s in (client, server):
            try: s.close()
            except Exception: pass

def start_shim(target):
    l = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    l.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    l.bind(("127.0.0.1", 0)); l.listen(16)
    port = l.getsockname()[1]
    def loop():
        while True:
            try: c, _ = l.accept()
            except OSError: return
            threading.Thread(target=_shim, args=(c, target), daemon=True).start()
    threading.Thread(target=loop, daemon=True).start()
    return port

def src_for(ip):
    path = _cam_paths.get(ip, f"/Streaming/Channels/{CHANNEL}")
    return f"rtsp://127.0.0.1:{start_shim(ip)}{path}"

def need(b): 
    if not shutil.which(b): sys.exit(f"[!] '{b}' tidak ditemukan di PATH. install ffmpeg.")

# ----------------------------- one-window grid -----------------------------

def build_grid(srcs, output=None, live=True):
    """ffmpeg xstack tiles all streams into a single window / file."""
    need("ffmpeg")
    n = len(srcs)
    if n == 0: sys.exit("[!] tidak ada CCTV ditemukan.")
    cols = int(n ** 0.5) + (1 if int(n ** 0.5) ** 2 < n else 0)
    rows = (n + cols - 1) // cols

    cmd = ["ffmpeg", "-loglevel", "error"]
    for s in srcs:
        cmd += ["-rtsp_transport", "tcp", "-i", s]

    if n == 1:
        filt = "[0:v]scale=1280:-2[v]"
    else:
        W, H = 1280, 720
        parts = ";".join(f"[{i}:v]scale={W}:{H},setsar=1[s{i}]" for i in range(n))
        pads = "".join(f"[s{i}]" for i in range(n))
        layout = "|".join(f"{(i % cols) * W}_{(i // cols) * H}" for i in range(n))
        filt = f"{parts};{pads}xstack=inputs={n}:layout={layout}:fill=black[v]"

    if live:
        need("ffplay")
        # ffmpeg -> mpegts pipe -> ffplay single window
        pipe = subprocess.Popen(
            cmd + ["-filter_complex", filt, "-map", "[v]", "-f", "mpegts", "pipe:1"],
            stdout=subprocess.PIPE)
        subprocess.run(["ffplay", "-loglevel", "error", "-window_title",
                        f"CCTV x{n}", "-i", "-"], stdin=pipe.stdout)
        pipe.wait()
    else:
        out = output or "cctv_grid.mp4"
        subprocess.run(cmd + ["-filter_complex", filt, "-map", "[v]", "-c", "copy" if False else "libx264",
                              "-pix_fmt", "yuv420p", out, "-y"])
        print(f"[+] grid saved -> {out}")

# ----------------------------- snapshots -----------------------------

def snap(ip, out=None):
    need("ffmpeg"); src = src_for(ip)
    out = out or f"snap_{ip}.jpg"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-rtsp_transport", "tcp",
                    "-i", src, "-frames:v", "1", out])
    if os.path.exists(out) and os.path.getsize(out) > 0:
        print(f"[+] {ip} -> {out} ({os.path.getsize(out)} bytes)"); return True
    print(f"[!] {ip} no frame"); return False

# ----------------------------- ONVIF control (needs auth) -----------------------------

# Profile tokens to try (Hikvision uses numeric, Dahua uses Profile_N)
PROFILE_TOKENS = [
    "Profile_1", "Profile_2", "Profile_3",
    "1", "2", "3", "101", "102", "201", "202",
    "main", "sub",
]

ONVIF_PTZ_ENDPOINTS = [
    "/onvif/PTZ",
    "/onvif/device_service",
    "/onvif",
]

def _wsse():
    """ONVIF WS-UsernameToken (digest password). needs real creds."""
    nonce = os.urandom(16); created = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    digest = base64.b64encode(hashlib.sha1(nonce + created.encode() + PASS.encode()).digest()).decode()
    return (f'<s:Header><wsse:Security xmlns:wsse="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd" '
            f'xmlns:wsu="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd">'
            f'<wsse:UsernameToken><wsse:Username>{USER}</wsse:Username>'
            f'<wsse:Password Type="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordDigest">{digest}</wsse:Password>'
            f'<wsse:Nonce EncodingType="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-soap-message-security-1.0#Base64Binary">{base64.b64encode(nonce).decode()}</wsse:Nonce>'
            f'<wsu:Created>{created}</wsu:Created></wsse:UsernameToken></wsse:Security></s:Header>')

def _soap(ip, path, body, auth=True):
    try:
        s = socket.create_connection((ip, 80), 5); s.settimeout(6)
        head = _wsse() if (auth and PASS) else ""
        env = (f'<?xml version="1.0"?><s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" '
               f'xmlns:ptz="http://www.onvif.org/ver20/ptz/wsdl" xmlns:tptz="http://www.onvif.org/ver20/ptz/wsdl" '
               f'xmlns:tt="http://www.onvif.org/ver10/schema">{head}<s:Body>{body}</s:Body></s:Envelope>')
        req = (f"POST {path} HTTP/1.1\r\nHost: {ip}\r\nContent-Type: application/soap+xml; charset=utf-8\r\n"
               f"Content-Length: {len(env)}\r\nConnection: close\r\n\r\n" + env)
        s.sendall(req.encode()); buf = b""
        while True:
            c = s.recv(4096)
            if not c: break
            buf += c
        s.close(); return buf
    except Exception as e:
        return b"ERR " + str(e).encode()

def _try_onvif_ptz(ip, body):
    """Try multiple ONVIF endpoints and profile tokens."""
    for endpoint in ONVIF_PTZ_ENDPOINTS:
        for token in PROFILE_TOKENS:
            body_with_token = body.replace("{PROFILE_TOKEN}", token)
            r = _soap(ip, endpoint, body_with_token)
            code = r.split(b"\r\n")[0]
            if b"200" in code and b"Unauthorized" not in r and b"Fault" not in r:
                return r, token, endpoint
    return None, None, None

PTZ_DIR = {
    "left":   ('<Velocity><PanTilt xmlns="http://www.onvif.org/ver10/schema" x="-0.5" y="0"/></Velocity>'),
    "right":  ('<Velocity><PanTilt xmlns="http://www.onvif.org/ver10/schema" x="0.5" y="0"/></Velocity>'),
    "up":     ('<Velocity><PanTilt xmlns="http://www.onvif.org/ver10/schema" x="0" y="0.5"/></Velocity>'),
    "down":   ('<Velocity><PanTilt xmlns="http://www.onvif.org/ver10/schema" x="0" y="-0.5"/></Velocity>'),
    "zoomin": ('<Velocity><Zoom xmlns="http://www.onvif.org/ver10/schema" x="0.5"/></Velocity>'),
    "zoomout":('<Velocity><Zoom xmlns="http://www.onvif.org/ver10/schema" x="-0.5"/></Velocity>'),
}

def ptz(ip, direction):
    if not PASS:
        print("[i] kontrol PTZ butuh kredensial: set CCTV_USER + CCTV_PASS (verification code).")
    if direction in ("stop",):
        body = f'<Stop xmlns="http://www.onvif.org/ver20/ptz/wsdl"><ProfileToken>{{PROFILE_TOKEN}}</ProfileToken><PanTilt>true</PanTilt><Zoom>true</Zoom></Stop>'
    else:
        vel = PTZ_DIR.get(direction)
        if not vel: sys.exit(f"[!] arah tidak dikenal: {direction}")
        body = f'<ContinuousMove xmlns="http://www.onvif.org/ver20/ptz/wsdl"><ProfileToken>{{PROFILE_TOKEN}}</ProfileToken>{vel}</ContinuousMove>'
    
    r, token, endpoint = _try_onvif_ptz(ip, body)
    if r:
        code = r.split(b"\r\n")[0]
        print(f"[ptz {direction}] {ip} -> {code.decode(errors='ignore')} OK (token={token}, ep={endpoint})")
        if direction not in ("stop",):
            time.sleep(0.4); ptz(ip, "stop")
    else:
        print(f"[ptz {direction}] {ip} -> failed (tried all endpoints/tokens)")

def preset(ip, action, token="1"):
    if action == "set":
        body = f'<SetPreset xmlns="http://www.onvif.org/ver20/ptz/wsdl"><ProfileToken>{{PROFILE_TOKEN}}</ProfileToken><PresetToken>{token}</PresetToken></SetPreset>'
    else:
        body = f'<GotoPreset xmlns="http://www.onvif.org/ver20/ptz/wsdl"><ProfileToken>{{PROFILE_TOKEN}}</ProfileToken><PresetToken>{token}</PresetToken></GotoPreset>'
    r, used_token, endpoint = _try_onvif_ptz(ip, body)
    if r:
        print(f"[preset {action} {token}] {ip} -> OK (token={used_token}, ep={endpoint})")
    else:
        print(f"[preset {action} {token}] {ip} -> failed (tried all endpoints/tokens)")
    print(f"[preset {action} {token}] {ip} -> {r.split(chr(13).encode())[0].decode(errors='ignore')}")

# ----------------------------- interactive control -----------------------------

def control_mode(cams):
    target = cams[0] if cams else None
    print("interactive control (kamera pertama). kunci:")
    print("  arrow/pan: j/k/h/l (turun/atas/kiri/kanan)  z=zoom in  x=zoom out  s=stop")
    print("  snap=n  record toggle=r  quit=q   (kontrol PTZ butuh CCTV_PASS)")
    print("video grid tetap berjalan di window lain. ketik kunci + enter.\n")
    while True:
        try: k = input("> ").strip().lower()
        except (EOFError, KeyboardInterrupt): break
        if k in ("q", "quit"): break
        m = {"j": "down", "k": "up", "h": "left", "l": "right", "z": "zoomin", "x": "zoomout", "s": "stop"}
        if k in m and target: ptz(target, m[k])
        elif k == "n" and target: snap(target)
        elif k == "r": print("record: pakai 'python3 cctv.py save out.mp4' di window lain.")

# ----------------------------- main -----------------------------

def main():
    args = sys.argv[1:]
    if args and args[0] in ("-h", "--help"):
        print(__doc__); return

    mode = args[0] if args and args[0] in ("save", "snap", "control", "ptz", "preset") else None

    print("[*] mencari semua CCTV di jaringan...", file=sys.stderr)
    cams, cam_info = discover_cams()
    if not cams:
        sys.exit("[!] tidak ada CCTV ditemukan (RTSP 554 + empty-auth bypass).")
    
    # populate shim paths
    for ip, (brand, path) in cam_info.items():
        _cam_paths[ip] = path
        print(f"[+] {ip} -> {brand} ({path})", file=sys.stderr)
    
    print(f"[+] {len(cams)} kamera: {', '.join(cams)}", file=sys.stderr)

    if mode == "ptz":
        direction = args[1] if len(args) > 1 else "left"
        ip = args[2] if len(args) > 2 else cams[0]
        ptz(ip, direction); return
    if mode == "preset":
        action = args[1] if len(args) > 1 else "goto"
        token = args[2] if len(args) > 2 else "1"
        ip = args[3] if len(args) > 3 else cams[0]
        preset(ip, action, token); return
    if mode == "snap":
        ip = args[1] if len(args) > 1 else None
        targets = [ip] if ip else cams
        for c in targets: snap(c, args[2] if ip and len(args) > 2 else None)
        return

    srcs = [src_for(c) for c in cams]

    if mode == "control":
        # launch grid live, then interactive controls
        t = threading.Thread(target=build_grid, args=(srcs,), kwargs={"live": True}, daemon=True)
        t.start(); time.sleep(1)
        control_mode(cams); return

    if mode == "save":
        out = args[1] if len(args) > 1 else "cctv_grid.mp4"
        build_grid(srcs, output=out, live=False); return

    # default: one-window grid
    build_grid(srcs, live=True)

if __name__ == "__main__":
    main()
