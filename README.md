# cctv

LAN CCTV discovery + single-window grid viewer with PTZ control.

Supports **Dahua** and **Hikvision/Ezviz** cameras. Finds cameras via RTSP empty-authorization bypass (no creds needed for video). ONVIF PTZ/presets work when credentials provided.

## Features

- **Auto-discovery** — scans `/24` subnet, detects brand (Dahua/Hikvision) per camera
- **Multi-brand RTSP** — tries Dahua paths (`/cam/realmonitor`, `/live/ch00_0`, etc) then Hikvision paths (`/Streaming/Channels/101`)
- **Single-window grid** — ffmpeg xstack tiles all streams into one ffplay window
- **Recording** — save grid to mp4
- **Snapshots** — one jpeg per camera
- **PTZ control** — ONVIF ContinuousMove, Stop, Preset set/goto (needs auth)
- **Interactive mode** — live grid + keyboard PTZ control

## Requirements

- Python 3.8+
- ffmpeg + ffplay in PATH
- Network access to cameras (port 554 TCP)

## Install

```bash
git clone https://github.com/YOUR_USERNAME/cctv.git
cd cctv
# optional: python3 -m venv venv && source venv/bin/activate
```

## Usage

```bash
# discover all cameras, open grid window
python3 cctv.py

# record grid to file
python3 cctv.py save out.mp4

# snapshots (one per cam)
python3 cctv.py snap

# interactive PTZ control (opens grid, then accepts keys)
python3 cctv.py control
```

### PTZ / Presets (requires credentials)

```bash
export CCTV_USER=admin
export CCTV_PASS=your_password

# single PTZ command
python3 cctv.py ptz left [cam_ip]
python3 cctv.py ptz right [cam_ip]
python3 cctv.py ptz up|down|zoomin|zoomout|stop [cam_ip]

# presets
python3 cctv.py preset set 1 [cam_ip]
python3 cctv.py preset goto 1 [cam_ip]

# snapshot single cam
python3 cctv.py snap [cam_ip] [out.jpg]
```

### Interactive control keys

| key | action |
|-----|--------|
| `h` / `l` | pan left / right |
| `k` / `j` | tilt up / down |
| `z` / `x` | zoom in / out |
| `s` | stop |
| `n` | snapshot |
| `q` | quit |

## Environment Variables

| variable | default | description |
|----------|---------|-------------|
| `CCTV_USER` | `admin` | ONVIF username |
| `CCTV_PASS` | *(empty)* | ONVIF password (required for PTZ) |
| `CCTV_CHANNEL` | `101` | Hikvision channel (101=main, 102=sub, 201=cam2 main...) |

## How It Works

1. **Discovery** — scans local `/24` for port 554, sends RTSP DESCRIBE with empty `Authorization:` header. Tries Dahua paths first, then Hikvision paths. Returns IP + detected brand + working path.

2. **RTSP Shim** — runs a local TCP proxy per camera on `127.0.0.1:random_port`. Injects empty `Authorization:` header into client requests and rewrites the RTSP URI to the camera's working path.

3. **Grid** — ffmpeg pulls all shim streams, scales to 1280x720, xstack tiles into single MPEG-TS pipe → ffplay.

4. **ONVIF PTZ** — SOAP over HTTP port 80 with WS-Security UsernameToken (digest). Tries multiple endpoints (`/onvif/PTZ`, `/onvif/device_service`) and profile tokens (`Profile_1`, `101`, `1`, etc) for cross-brand compatibility.

## Supported Cameras (tested)

| Brand | Models | RTSP Path |
|-------|--------|-----------|
| Dahua | IPC-HFW, IPC-HDBW, SD series | `/cam/realmonitor?channel=1&subtype=0` |
| Hikvision | DS-2CD, DS-2DE, Ezviz | `/Streaming/Channels/101` |

## License

MIT — do whatever, no warranty.