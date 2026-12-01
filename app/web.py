from flask import Flask, render_template, request, jsonify, Response, send_from_directory, session, redirect, url_for
from functools import wraps
from datetime import datetime
import hmac
import json
import logging
import re
import secrets
import subprocess
import os
import time
import threading
import glob
import shutil
import uuid
import psutil

logger = logging.getLogger("NVR-Web")

app = Flask(__name__)
app.secret_key = os.environ.get('NVR_SECRET_KEY') or secrets.token_hex(32)
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['TEMPLATES_AUTO_RELOAD'] = True

nvr_manager = None

_login_attempts = {}
_login_lock = threading.Lock()
_LOGIN_MAX_ATTEMPTS = 5
_LOGIN_WINDOW_SECS = 300

def _mask_rtsp_url(url):
    if not url or not isinstance(url, str):
        return url
    return re.sub(r'(rtsp://)[^@]+@', r'\1***@', url)

def _sanitize_config_for_viewer(cfg):
    sanitized_cams = []
    for cam in cfg.get("cameras", []):
        sanitized_cams.append({
            "id": cam.get("id"),
            "name": cam.get("name"),
            "brand": cam.get("brand"),
            "enabled": cam.get("enabled", True),
            "group": cam.get("group", ""),
            "ai_detection": cam.get("ai_detection", True),
            "max_quota_gb": cam.get("max_quota_gb", 0),
            "schedule": cam.get("schedule", {}),
            "rtsp_url": _mask_rtsp_url(cam.get("rtsp_url", "")),
            "substream_url": _mask_rtsp_url(cam.get("substream_url", "")) if cam.get("substream_url") else ""
        })
    return {
        "storage_path": cfg.get("storage_path", "/recordings"),
        "segment_time": cfg.get("segment_time", 900),
        "retention_days": cfg.get("retention_days", 7),
        "floorplan_pins": cfg.get("floorplan_pins", []),
        "cameras": sanitized_cams
    }

def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not session.get('logged_in'):
            # If it's an API request, return 401 instead of redirecting
            if request.path.startswith('/api/'):
                return jsonify({"status": "error", "message": "Unauthorized"}), 401
            return redirect(url_for('login', next=request.url))
        return f(*args, **kwargs)
    return decorated_function
def admin_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not session.get('logged_in') or session.get('role') != 'admin':
            if request.path.startswith('/api/'):
                return jsonify({"status": "error", "message": "Admin privileges required"}), 403
            return redirect(url_for('index'))
        return f(*args, **kwargs)
    return decorated_function

@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        client_ip = request.remote_addr or "unknown"
        now = time.time()

        with _login_lock:
            attempts = [ts for ts in _login_attempts.get(client_ip, []) if now - ts < _LOGIN_WINDOW_SECS]
            if attempts:
                _login_attempts[client_ip] = attempts
            else:
                _login_attempts.pop(client_ip, None)
            if len(attempts) >= _LOGIN_MAX_ATTEMPTS:
                return render_template("login.html", error="Terlalu banyak percobaan login gagal. Coba lagi dalam 5 menit."), 429

        username = request.form.get("username") or ""
        password = request.form.get("password") or ""
        
        # Read credentials from config auth block or fallback
        auth_config = nvr_manager.config.get("auth", {})
        
        # Check Admin
        admin_user = str(auth_config.get("admin_user", nvr_manager.config.get("admin_user", "admin")))
        admin_pass = str(auth_config.get("admin_pass", nvr_manager.config.get("admin_pass", "admin")))
        
        # Check Viewer
        viewer_user = str(auth_config.get("viewer_user", "viewer"))
        viewer_pass = str(auth_config.get("viewer_pass", "viewer"))
        
        if hmac.compare_digest(username, admin_user) and hmac.compare_digest(password, admin_pass):
            with _login_lock:
                _login_attempts.pop(client_ip, None)
            session['logged_in'] = True
            session['role'] = 'admin'
            return redirect(url_for('index'))
        elif hmac.compare_digest(username, viewer_user) and hmac.compare_digest(password, viewer_pass):
            with _login_lock:
                _login_attempts.pop(client_ip, None)
            session['logged_in'] = True
            session['role'] = 'viewer'
            return redirect(url_for('index'))
        else:
            with _login_lock:
                _login_attempts.setdefault(client_ip, []).append(now)
            return render_template("login.html", error="Invalid credentials")
            
    return render_template("login.html")

@app.route("/logout")
def logout():
    session.pop('logged_in', None)
    return redirect(url_for('login'))


@app.route("/manifest.json")
def manifest():
    static_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static')
    return send_from_directory(static_dir, 'manifest.json', mimetype='application/manifest+json')

@app.route("/sw.js")
def service_worker():
    static_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static')
    return send_from_directory(static_dir, 'sw.js', mimetype='application/javascript')

@app.route("/static/<path:filename>")
def serve_static(filename):
    static_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static')
    return send_from_directory(static_dir, filename)

@app.route("/")
@login_required
def index():
    user_role = session.get('role', 'viewer')
    resp = app.make_response(render_template("index.html", config=nvr_manager.config, role=user_role))
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return resp

@app.route("/api/config", methods=["GET"])
@login_required
def get_config():
    if session.get("role") != "admin":
        return jsonify(_sanitize_config_for_viewer(nvr_manager.config))
    return jsonify(nvr_manager.config)

@app.route("/api/config", methods=["POST"])
@admin_required
def update_config():
    try:
        new_config = request.json
        if not isinstance(new_config, dict):
            return jsonify({"status": "error", "message": "Invalid configuration payload"}), 400
        if "secret_key" not in new_config and "secret_key" in nvr_manager.config:
            new_config["secret_key"] = nvr_manager.config["secret_key"]
        nvr_manager.config = new_config
        
        # Save to file
        if nvr_manager.save_config():
            # Reload engine with new config
            nvr_manager.reload_config()
            return jsonify({"status": "success", "message": "Configuration updated and applied"}), 200
        else:
            return jsonify({"status": "error", "message": "Failed to save configuration file"}), 500
    except Exception as e:
        logger.error(f"Error updating config: {e}")
        return jsonify({"status": "error", "message": str(e)}), 400

@app.route("/api/config/export", methods=["GET"])
@admin_required
def export_config():
    export_data = dict(nvr_manager.config)
    export_data.pop("secret_key", None)
    filename = f"nvr_config_backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    return Response(
        json.dumps(export_data, indent=2),
        mimetype="application/json",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'}
    )

@app.route("/api/config/import", methods=["POST"])
@admin_required
def import_config():
    try:
        new_config = request.get_json(silent=True)
        if not isinstance(new_config, dict) or not isinstance(new_config.get("cameras"), list):
            return jsonify({"status": "error", "message": "Format JSON tidak valid. Field 'cameras' (array) wajib ada."}), 400

        if os.path.exists(nvr_manager.config_path):
            try:
                shutil.copy2(nvr_manager.config_path, f"{nvr_manager.config_path}.bak")
            except Exception as be:
                logger.warning(f"Could not create config backup: {be}")

        if "secret_key" not in new_config and "secret_key" in nvr_manager.config:
            new_config["secret_key"] = nvr_manager.config["secret_key"]

        nvr_manager.config = new_config
        if nvr_manager.save_config():
            nvr_manager.reload_config()
            return jsonify({"status": "success", "message": "Konfigurasi berhasil diimpor dan diterapkan."}), 200
        return jsonify({"status": "error", "message": "Gagal menyimpan konfigurasi baru."}), 500
    except Exception as e:
        logger.error(f"Error importing config: {e}")
        return jsonify({"status": "error", "message": str(e)}), 400

@app.route("/api/test_camera", methods=["POST"])
@admin_required
def test_camera():
    rtsp_url = request.json.get("rtsp_url")
    if not rtsp_url:
        return jsonify({"status": "error", "message": "RTSP URL is required"}), 400
    
    logger.info(f"Testing RTSP connection: {_mask_rtsp_url(rtsp_url)}")
    command = [
        "ffprobe",
        "-rtsp_transport", "tcp",
        "-timeout", "8000000",
        "-analyzeduration", "1500000",
        "-probesize", "500000",
        "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=codec_name,width,height",
        "-of", "json",
        "-i", rtsp_url
    ]
    
    try:
        process = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
        if process.returncode == 0:
            info_suffix = ""
            try:
                probe_data = json.loads(process.stdout.decode("utf-8"))
                streams = probe_data.get("streams") or []
                if streams:
                    s = streams[0]
                    codec = s.get("codec_name")
                    width = s.get("width")
                    height = s.get("height")
                    parts = []
                    if codec:
                        parts.append(str(codec))
                    if width and height:
                        parts.append(f"{width}x{height}")
                    if parts:
                        info_suffix = f" ({' '.join(parts)})"
            except Exception:
                pass
            return jsonify({"status": "success", "message": f"Connection successful!{info_suffix}"}), 200
        else:
            err_msg = process.stderr.decode('utf-8').strip()
            return jsonify({"status": "error", "message": f"Connection failed: {err_msg}"}), 400
    except subprocess.TimeoutExpired:
        return jsonify({"status": "error", "message": "Connection timed out (15s)"}), 400
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route("/api/status", methods=["GET"])
@login_required
def get_status():
    status = []
    cameras_config = {cam["id"]: cam for cam in nvr_manager.config.get("cameras", [])}
    
    for cam_id, cam in cameras_config.items():
        fail_count = getattr(nvr_manager, "camera_fail_count", {}).get(cam_id, 0)
        cam_status = {
            "id": cam_id,
            "name": cam.get("name"),
            "enabled": cam.get("enabled", True),
            "recording": False,
            "fail_count": fail_count
        }
        if cam_id in nvr_manager.recorders:
            recorder = nvr_manager.recorders[cam_id]
            cam_status["recording"] = recorder.check_health()
        
        status.append(cam_status)
        
    return jsonify(status)

@app.route("/api/cameras/<cam_id>/toggle", methods=["POST"])
@admin_required
def toggle_camera(cam_id):
    try:
        cameras = nvr_manager.config.get("cameras", [])
        cam = next((c for c in cameras if c.get("id") == cam_id), None)
        if not cam:
            return jsonify({"status": "error", "message": "Camera not found"}), 404
        
        # Toggle enabled
        current_state = cam.get("enabled", True)
        new_state = not current_state
        cam["enabled"] = new_state
        
        if nvr_manager.save_config():
            nvr_manager.sync_cameras()
            return jsonify({
                "status": "success", 
                "cam_id": cam_id, 
                "enabled": new_state,
                "message": f"Camera {'enabled' if new_state else 'disabled'} successfully"
            }), 200
        else:
            return jsonify({"status": "error", "message": "Failed to save configuration"}), 500
    except Exception as e:
        logger.error(f"Error toggling camera {cam_id}: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route("/api/health", methods=["GET"])
def health_check():
    if not nvr_manager:
        return jsonify({"status": "starting", "recording_cameras": 0}), 503
    active_count = sum(1 for r in nvr_manager.recorders.values() if r.check_health())
    return jsonify({"status": "ok", "recording_cameras": active_count}), 200

@app.route("/api/sysinfo", methods=["GET"])
@login_required
def get_sysinfo():
    try:
        total, used, free = shutil.disk_usage(nvr_manager.storage_path)
        cpu = psutil.cpu_percent(interval=None)
        ram = psutil.virtual_memory().percent
        
        return jsonify({
            "storage_path": nvr_manager.storage_path,
            "total_gb": round(total / (1024**3), 2),
            "used_gb": round(used / (1024**3), 2),
            "free_gb": round(free / (1024**3), 2),
            "percent_used": round((used / total) * 100, 1) if total > 0 else 0,
            "cpu_percent": cpu,
            "ram_percent": ram,
            "auto_optimize": getattr(nvr_manager, "auto_optimize_state", {})
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route("/api/system/optimize", methods=["GET", "POST"])
@login_required
def system_optimize():
    if request.method == "GET":
        return jsonify(getattr(nvr_manager, "auto_optimize_state", {})), 200
    if session.get("role") != "admin":
        return jsonify({"status": "error", "message": "Admin privileges required"}), 403
    try:
        reaped = reap_idle_streams(force_snapshot_clear=True)
        result = nvr_manager.run_auto_optimize_cycle(force_cleanup=True)
        substreams_found = nvr_manager.auto_probe_substreams(force=True)
        return jsonify({
            "status": "success",
            "reaped_streams": reaped,
            "substreams_found": substreams_found,
            "result": result
        }), 200
    except Exception as e:
        logger.error(f"Error running system optimize: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route("/api/system/restart", methods=["POST"])
@admin_required
def restart_engine():
    try:
        # Just reload config and sync cameras to soft-restart recording streams
        nvr_manager.reload_config()
        return jsonify({"status": "success", "message": "NVR Engine restarted successfully"}), 200
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route("/api/system/logs", methods=["GET"])
@login_required
def get_logs():
    try:
        log_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'nvr.log')
        if not os.path.exists(log_path):
            return jsonify({"logs": ["Log file not found."]})
            
        # Noise patterns to filter out from display
        noise_patterns = ['werkzeug', 'BrokenPipeError', 'ssl.SSLError', 'UNEXPECTED_EOF', 'Broken pipe', '_sslobj']
        
        with open(log_path, 'r') as f:
            lines = f.readlines()
            logs = []
            for line in lines:
                stripped = line.strip()
                if stripped and not any(p in stripped for p in noise_patterns):
                    logs.append(stripped)
            logs = logs[-100:]
            
        return jsonify({"logs": logs})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route("/api/users/change_password", methods=["POST"])
@admin_required
def change_password():
    try:
        data = request.json
        new_user = data.get("username")
        new_pass = data.get("password")
        
        if not new_user or not new_pass:
            return jsonify({"status": "error", "message": "Username and password required"}), 400
            
        nvr_manager.config["admin_user"] = new_user
        nvr_manager.config["admin_pass"] = new_pass
        auth_block = nvr_manager.config.setdefault("auth", {})
        auth_block["admin_user"] = new_user
        auth_block["admin_pass"] = new_pass
        
        if nvr_manager.save_config():
            return jsonify({"status": "success", "message": "Credentials updated"}), 200
        else:
            return jsonify({"status": "error", "message": "Failed to save config"}), 500
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route("/api/notifications/daily_digest/test", methods=["POST"])
@admin_required
def test_daily_digest():
    try:
        from notifier import _send_telegram, _send_discord
        msg = nvr_manager.build_daily_digest_message()
        notif_cfg = nvr_manager.config.get("notifications", {})
        tg_cfg = notif_cfg.get("telegram", {})
        dc_cfg = notif_cfg.get("discord", {})

        if not tg_cfg.get("enabled") and not dc_cfg.get("enabled"):
            return jsonify({"status": "error", "message": "Aktifkan minimal satu kanal notifikasi (Telegram atau Discord) terlebih dahulu."}), 400

        results = {}
        has_error = False
        if tg_cfg.get("enabled"):
            ok, err = _send_telegram(tg_cfg.get("bot_token"), tg_cfg.get("chat_id"), msg)
            results["telegram"] = {"status": "success"} if ok else {"status": "error", "message": err}
            if not ok:
                has_error = True
        if dc_cfg.get("enabled"):
            ok, err = _send_discord(dc_cfg.get("webhook_url"), msg)
            results["discord"] = {"status": "success"} if ok else {"status": "error", "message": err}
            if not ok:
                has_error = True

        if has_error:
            return jsonify({"status": "error", "results": results}), 400
        return jsonify({"status": "success", "message": "Daily Health Digest berhasil dikirim.", "results": results}), 200
    except Exception as e:
        logger.error(f"Error sending test daily digest: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route("/api/notifications/test", methods=["POST"])
@admin_required
def test_notifications_route():
    try:
        data = request.json
        telegram_settings = data.get("telegram")
        discord_settings = data.get("discord")
        
        from notifier import test_notification
        results = test_notification(telegram_settings, discord_settings)
        
        # Check if there are failures
        has_error = False
        for channel, res in results.items():
            if res.get("status") == "error":
                has_error = True
                
        if has_error:
            return jsonify({"status": "error", "results": results}), 400
        return jsonify({"status": "success", "results": results}), 200
    except Exception as e:
        logger.error(f"Error testing notification: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500

mjpeg_broadcasters = {}
mjpeg_lock = threading.Lock()
snapshot_cache = {}

class MjpegBroadcaster:
    """Shares a single FFmpeg MJPEG reader across all concurrent viewers for one camera."""
    def __init__(self, cam_id, rtsp_url):
        self.cam_id = cam_id
        self.rtsp_url = rtsp_url
        self.process = None
        self.thread = None
        self.cond = threading.Condition()
        self.frame = None
        self.frame_seq = 0
        self.frame_ts = 0.0
        self.subscribers = 0
        self.last_sub_ts = time.time()
        self.running = False

    def start(self):
        with self.cond:
            if self.running:
                return
            self.running = True
            self.thread = threading.Thread(target=self._reader_loop, daemon=True)
            self.thread.start()

    def stop(self):
        with self.cond:
            self.running = False
            proc = self.process
            self.cond.notify_all()
        if proc:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=1)
                except Exception:
                    pass

    def _reader_loop(self):
        opt_state = getattr(nvr_manager, "auto_optimize_state", {}) if nvr_manager else {}
        target_width = int(opt_state.get("mjpeg_width", 640))
        target_fps = int(opt_state.get("mjpeg_fps", 10))
        command = [
            "ffmpeg",
            "-rtsp_transport", "tcp",
            "-timeout", "5000000",
            "-fflags", "nobuffer",
            "-flags", "low_delay",
            "-i", self.rtsp_url,
            "-vf", f"scale={target_width}:-2",
            "-r", str(target_fps),
            "-f", "image2pipe",
            "-vcodec", "mjpeg",
            "-q:v", "5",
            "-"
        ]
        proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        with self.cond:
            self.process = proc
        buffer = b""
        try:
            while self.running:
                chunk = proc.stdout.read(8192)
                if not chunk:
                    break
                buffer += chunk
                while True:
                    start = buffer.find(b'\xff\xd8')
                    if start == -1:
                        buffer = buffer[-1:] if buffer.endswith(b'\xff') else b""
                        break
                    end = buffer.find(b'\xff\xd9', start + 2)
                    if end == -1:
                        buffer = buffer[start:]
                        break
                    frame = buffer[start:end + 2]
                    buffer = buffer[end + 2:]
                    now_ts = time.time()
                    with self.cond:
                        self.frame = frame
                        self.frame_seq += 1
                        self.frame_ts = now_ts
                        self.cond.notify_all()
                    snapshot_cache[self.cam_id] = (now_ts, frame)

                if self.subscribers <= 0 and (time.time() - self.last_sub_ts) > 10:
                    break
        finally:
            try:
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=1)
            except Exception:
                pass
            try:
                if proc.stdout:
                    proc.stdout.close()
            except Exception:
                pass
            with self.cond:
                self.running = False
                self.process = None
                self.cond.notify_all()

    def subscribe(self):
        with self.cond:
            self.subscribers += 1
            self.last_sub_ts = time.time()
        self.start()
        last_seq = 0
        try:
            while True:
                with self.cond:
                    if self.frame_seq == last_seq:
                        self.cond.wait(timeout=5.0)
                    if self.frame_seq == last_seq:
                        if not self.running:
                            break
                        continue
                    frame = self.frame
                    last_seq = self.frame_seq
                if frame:
                    yield (b'--frame\r\n'
                           b'Content-Type: image/jpeg\r\n\r\n' + frame + b'\r\n')
        finally:
            with self.cond:
                self.subscribers = max(0, self.subscribers - 1)
                self.last_sub_ts = time.time()

def get_mjpeg_broadcaster(cam_id, rtsp_url):
    stale = None
    with mjpeg_lock:
        b = mjpeg_broadcasters.get(cam_id)
        if b and b.rtsp_url != rtsp_url:
            stale = mjpeg_broadcasters.pop(cam_id)
            b = None
        if not b:
            b = MjpegBroadcaster(cam_id, rtsp_url)
            mjpeg_broadcasters[cam_id] = b
    if stale:
        stale.stop()
    return b

@app.route("/api/ptz/<cam_id>/<direction>", methods=["POST"])
@login_required
def ptz_control(cam_id, direction):
    import urllib.request
    import urllib.error
    import base64
    
    cameras_config = {cam["id"]: cam for cam in nvr_manager.config.get("cameras", [])}
    if cam_id not in cameras_config:
        return jsonify({"status": "error", "message": "Camera not found"}), 404
        
    cam = cameras_config[cam_id]
    brand = cam.get("brand", "generic")
    
    if brand != "hikvision":
        return jsonify({"status": "error", "message": "PTZ currently only supported for Hikvision via ISAPI in this version."}), 400
        
    ip = cam.get("ip")
    user = cam.get("username")
    password = cam.get("password")
    
    if not ip or not user or not password:
        return jsonify({"status": "error", "message": "Camera IP, Username, or Password missing"}), 400
        
    # Map direction to ISAPI PTZ continuous move values (pan, tilt)
    # Range is -100 to 100.
    ptz_map = {
        "up": (0, 60),
        "down": (0, -60),
        "left": (-60, 0),
        "right": (60, 0),
        "stop": (0, 0)
    }
    
    if direction not in ptz_map:
        return jsonify({"status": "error", "message": "Invalid direction"}), 400
        
    pan, tilt = ptz_map[direction]
    
    xml_data = f"""<?xml version="1.0" encoding="UTF-8"?>
<PTZData version="2.0" xmlns="http://www.isapi.org/ver20/XMLSchema">
<pan>{pan}</pan>
<tilt>{tilt}</tilt>
</PTZData>"""

    url = f"http://{ip}/ISAPI/PTZCtrl/channels/1/continuous"
    req = urllib.request.Request(url, data=xml_data.encode('utf-8'), method='PUT')
    
    auth_b64 = base64.b64encode(f"{user}:{password}".encode('utf-8')).decode('utf-8')
    req.add_header("Authorization", f"Basic {auth_b64}")
    req.add_header("Content-Type", "application/xml")
    
    try:
        response = urllib.request.urlopen(req, timeout=3)
        if response.getcode() == 200:
            return jsonify({"status": "success"})
        else:
            return jsonify({"status": "error", "message": f"HTTP {response.getcode()}"}), 500
    except urllib.error.HTTPError as e:
        # Hikvision may require Digest Auth, which is complex for urllib. 
        # But some allow Basic. If it fails, we just return error.
        return jsonify({"status": "error", "message": f"Auth or protocol error: {e.code}"}), 500
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route("/api/stream/<cam_id>")
@login_required
def stream_camera(cam_id):
    cameras_config = {cam["id"]: cam for cam in nvr_manager.config.get("cameras", [])}
    if cam_id not in cameras_config:
        return "Camera not found", 404
        
    cam = cameras_config[cam_id]
    rtsp_url = cam.get("substream_url") or cam.get("rtsp_url")
    if not rtsp_url:
        return "RTSP URL missing", 404
        
    broadcaster = get_mjpeg_broadcaster(cam_id, rtsp_url)
    return Response(broadcaster.subscribe(), mimetype='multipart/x-mixed-replace; boundary=frame')

@app.route("/api/snapshot/<cam_id>")
@login_required
def get_camera_snapshot(cam_id):
    cameras_config = {cam["id"]: cam for cam in nvr_manager.config.get("cameras", [])}
    if cam_id not in cameras_config:
        return "Camera not found", 404
        
    cam = cameras_config[cam_id]
    rtsp_url = cam.get("substream_url") or cam.get("rtsp_url")
    if not rtsp_url:
        return "RTSP URL missing", 404
        
    is_download = request.args.get("download") == "1"
    download_filename = f"snapshot_{cam_id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.jpg"

    def make_snapshot_response(data):
        headers = {"Cache-Control": "public, max-age=10"}
        if is_download:
            headers["Content-Disposition"] = f'attachment; filename="{download_filename}"'
        return Response(data, mimetype="image/jpeg", headers=headers)

    now = time.time()

    with mjpeg_lock:
        active_b = mjpeg_broadcasters.get(cam_id)
    if active_b and active_b.frame is not None and (now - active_b.frame_ts) < 5.0:
        return make_snapshot_response(active_b.frame)

    cached = snapshot_cache.get(cam_id)
    if cached and (now - cached[0] < 12):
        return make_snapshot_response(cached[1])

    try:
        cmd = [
            "ffmpeg",
            "-y",
            "-rtsp_transport", "tcp",
            "-timeout", "3000000",
            "-analyzeduration", "1000000",
            "-probesize", "500000",
            "-i", rtsp_url,
            "-vframes", "1",
            "-q:v", "4",
            "-f", "image2",
            "-"
        ]
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=4)
        if proc.returncode == 0 and len(proc.stdout) > 200:
            snapshot_cache[cam_id] = (now, proc.stdout)
            return make_snapshot_response(proc.stdout)
        elif cached:
            return make_snapshot_response(cached[1])
        else:
            return "Snapshot capture failed", 500
    except Exception as e:
        if cached:
            return make_snapshot_response(cached[1])
        return f"Snapshot error: {e}", 500

def generate_audio_stream(rtsp_url):
    cmd = [
        "ffmpeg",
        "-rtsp_transport", "tcp",
        "-timeout", "5000000",
        "-i", rtsp_url,
        "-vn",
        "-acodec", "libmp3lame",
        "-b:a", "64k",
        "-ar", "22050",
        "-f", "mp3",
        "-"
    ]
    process = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=4096
    )
    try:
        while True:
            chunk = process.stdout.read(4096)
            if not chunk:
                break
            yield chunk
    finally:
        try:
            process.terminate()
            process.wait(timeout=1)
        except Exception:
            try:
                process.kill()
            except Exception:
                pass

@app.route("/api/audio/<cam_id>")
@login_required
def stream_camera_audio(cam_id):
    cameras_config = {cam["id"]: cam for cam in nvr_manager.config.get("cameras", [])}
    if cam_id not in cameras_config:
        return "Camera not found", 404
        
    cam = cameras_config[cam_id]
    rtsp_url = cam.get("rtsp_url")
    if not rtsp_url:
        return "RTSP URL missing", 404
        
    return Response(generate_audio_stream(rtsp_url), mimetype="audio/mpeg")

# Stream session engine
import tempfile
hls_sessions = {}
hls_lock = threading.Lock()
_hls_reaper_started = False

def _stop_hls_session(cam_id):
    """Stops an active HLS FFmpeg process and cleans up its directory. Caller must hold hls_lock."""
    session_data = hls_sessions.pop(cam_id, None)
    if not session_data:
        return False
    proc = session_data.get("process")
    if proc and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=1)
            except Exception:
                pass
    hls_dir = session_data.get("dir")
    if hls_dir and os.path.exists(hls_dir):
        shutil.rmtree(hls_dir, ignore_errors=True)
    return True

def reap_idle_streams(force_snapshot_clear=False):
    """Terminates idle or dead HLS and MJPEG FFmpeg processes and trims stale snapshot cache."""
    now = time.time()
    reaped = 0
    with hls_lock:
        stale_ids = []
        for cam_id, sess in list(hls_sessions.items()):
            proc = sess.get("process")
            if proc is None or proc.poll() is not None or (now - sess.get("last_active", 0) > 45):
                stale_ids.append(cam_id)
        for cam_id in stale_ids:
            logger.info(f"Reaping idle/dead HLS session for camera {cam_id}")
            if _stop_hls_session(cam_id):
                reaped += 1

    to_stop = []
    with mjpeg_lock:
        for cam_id, b in list(mjpeg_broadcasters.items()):
            if not b.running or (b.subscribers <= 0 and (now - b.last_sub_ts) > 12):
                to_stop.append(mjpeg_broadcasters.pop(cam_id))
    for b in to_stop:
        logger.info(f"Reaping idle/dead MJPEG broadcaster for camera {b.cam_id}")
        b.stop()
        reaped += 1

    if force_snapshot_clear:
        for cid in list(snapshot_cache.keys()):
            if now - snapshot_cache[cid][0] > 30:
                snapshot_cache.pop(cid, None)

    return reaped

def _hls_reaper_loop():
    """Periodically terminates idle or dead HLS and MJPEG FFmpeg processes."""
    while True:
        time.sleep(15)
        reap_idle_streams()

def get_or_start_hls_stream(cam_id, rtsp_url):
    with hls_lock:
        now = time.time()
        temp_base = tempfile.gettempdir()
        hls_dir = os.path.join(temp_base, f"nvr_hls_{cam_id}")
        os.makedirs(hls_dir, exist_ok=True)
        
        session = hls_sessions.get(cam_id)
        if session and session["process"].poll() is None:
            session["last_active"] = now
            return hls_dir
            
        for f in glob.glob(os.path.join(hls_dir, "*")):
            try: os.remove(f)
            except: pass
            
        cmd = [
            "ffmpeg", "-y",
            "-rtsp_transport", "tcp",
            "-timeout", "5000000",
            "-i", rtsp_url,
            "-c:v", "copy",
            "-c:a", "aac", "-b:a", "64k",
            "-f", "hls",
            "-hls_time", "1",
            "-hls_list_size", "3",
            "-hls_flags", "delete_segments+split_by_time+temp_file",
            os.path.join(hls_dir, "index.m3u8")
        ]
        
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        hls_sessions[cam_id] = {
            "process": proc,
            "last_active": now,
            "dir": hls_dir
        }
        return hls_dir

@app.route("/api/hls/<cam_id>/stop", methods=["POST"])
@login_required
def stop_hls_stream_route(cam_id):
    with hls_lock:
        _stop_hls_session(cam_id)
    return jsonify({"status": "stopped"}), 200

@app.route("/api/hls/<cam_id>/index.m3u8")
@login_required
def hls_playlist(cam_id):
    cameras_config = {cam["id"]: cam for cam in nvr_manager.config.get("cameras", [])}
    if cam_id not in cameras_config:
        return "Camera not found", 404
        
    rtsp_url = cameras_config[cam_id].get("rtsp_url")
    if not rtsp_url:
        return "RTSP URL missing", 404
        
    hls_dir = get_or_start_hls_stream(cam_id, rtsp_url)
    playlist_path = os.path.join(hls_dir, "index.m3u8")
    
    for _ in range(30):
        if os.path.exists(playlist_path) and os.path.getsize(playlist_path) > 0:
            break
        time.sleep(0.1)
        
    if not os.path.exists(playlist_path):
        return "Stream initializing, retry shortly", 503
        
    resp = send_from_directory(hls_dir, "index.m3u8", mimetype="application/vnd.apple.mpegurl")
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return resp

@app.route("/api/hls/<cam_id>/<path:segment>")
@login_required
def hls_segment(cam_id, segment):
    temp_base = tempfile.gettempdir()
    hls_dir = os.path.join(temp_base, f"nvr_hls_{cam_id}")
    if cam_id in hls_sessions:
        hls_sessions[cam_id]["last_active"] = time.time()
    return send_from_directory(hls_dir, segment, mimetype="video/MP2T")

# Floor plan and backup routes
@app.route("/api/floorplan/image", methods=["GET"])
@login_required
def get_floorplan_image():
    floorplan_file = os.path.join(nvr_manager.storage_path, "floorplan.jpg")
    if not os.path.exists(floorplan_file):
        return "No floorplan uploaded", 404
    return send_from_directory(nvr_manager.storage_path, "floorplan.jpg", mimetype="image/jpeg")

@app.route("/api/floorplan/upload", methods=["POST"])
@admin_required
def upload_floorplan_image():
    if "file" not in request.files:
        return jsonify({"status": "error", "message": "No file uploaded"}), 400
    file = request.files["file"]
    if file.filename == "":
        return jsonify({"status": "error", "message": "Empty filename"}), 400
    
    floorplan_file = os.path.join(nvr_manager.storage_path, "floorplan.jpg")
    file.save(floorplan_file)
    return jsonify({"status": "success", "message": "Floorplan image saved successfully."}), 200

@app.route("/api/floorplan/pins", methods=["GET", "POST"])
@login_required
def handle_floorplan_pins():
    if request.method == "POST":
        if session.get("role") != "admin":
            return jsonify({"status": "error", "message": "Admin required"}), 403
        data = request.json or []
        nvr_manager.config["floorplan_pins"] = data
        nvr_manager.save_config()
        return jsonify({"status": "success", "message": "Pins updated"}), 200
    else:
        return jsonify(nvr_manager.config.get("floorplan_pins", []))

@app.route("/api/backup/trigger", methods=["POST"])
@admin_required
def trigger_backup_route():
    try:
        from backup import BackupManager
        bm = BackupManager(nvr_manager.config, nvr_manager.storage_path)
        result = bm.run_backup()
        return jsonify(result), 200
    except Exception as e:
        logger.error(f"Error triggering backup: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route("/api/backup/status", methods=["GET"])
@login_required
def get_backup_status_route():
    if hasattr(nvr_manager, "backup_manager") and nvr_manager.backup_manager:
        return jsonify(nvr_manager.backup_manager.last_backup_status)
    return jsonify({"status": "Idle", "last_run": None, "message": "No active backup job"})

@app.route("/api/recordings/<cam_id>")
@login_required
def list_recordings(cam_id):
    cam_dir = os.path.join(nvr_manager.storage_path, cam_id)
    if not os.path.exists(cam_dir):
        return jsonify([])
        
    files = glob.glob(os.path.join(cam_dir, "*.mp4"))
    files.sort(reverse=True)
    
    dates_map = {}
    for f in files:
        basename = os.path.basename(f)
        date_str = os.path.basename(os.path.dirname(f))
        
        # Fallback if it's not in a date folder
        if "-" not in date_str or len(date_str) != 10:
            try:
                date_str = basename.split('_')[0]
            except:
                continue
                
        try:
            time_str = basename.split('_')[1].replace('.mp4', '').replace('-', ':')
            
            if date_str not in dates_map:
                dates_map[date_str] = []
            
            # Subpath for URL
            if os.path.basename(os.path.dirname(f)) == date_str:
                subpath = f"{date_str}/{basename}"
            else:
                subpath = basename
            
            dates_map[date_str].append({
                "time": time_str,
                "filename": basename,
                "path": f"/recordings/{cam_id}/{subpath}"
            })
        except:
            continue
            
    result = []
    for date, times in dates_map.items():
        result.append({"date": date, "files": times})
        
    return jsonify(result)

@app.route("/api/events/<cam_id>/<date_str>")
@login_required
def get_camera_events(cam_id, date_str):
    """
    Returns detected AI events (snapshots) for a specific camera and date.
    Used to render interactive event markers on the timeline scrubber.
    """
    alerts_dir = os.path.join(nvr_manager.storage_path, cam_id, "alerts")
    events = []
    if os.path.exists(alerts_dir):
        pattern = os.path.join(alerts_dir, f"alert_{date_str}_*.jpg")
        for f in glob.glob(pattern):
            basename = os.path.basename(f)
            try:
                time_part = basename.replace(f"alert_{date_str}_", "").replace(".jpg", "")
                parts = [int(p) for p in time_part.split("-")]
                time_str = f"{parts[0]:02d}:{parts[1]:02d}:{parts[2]:02d}"
                seconds = parts[0] * 3600 + parts[1] * 60 + parts[2]
                events.append({
                    "time": time_str,
                    "seconds": seconds,
                    "filename": basename,
                    "snapshot_url": f"/recordings/{cam_id}/alerts/{basename}"
                })
            except Exception:
                continue
                
    events.sort(key=lambda x: x["seconds"])
    return jsonify(events)

@app.route("/api/system/storage_analytics", methods=["GET"])
@login_required
def get_storage_analytics():
    try:
        analytics = []
        cameras_config = {cam["id"]: cam for cam in nvr_manager.config.get("cameras", [])}
        
        if os.path.exists(nvr_manager.storage_path):
            for item in os.listdir(nvr_manager.storage_path):
                item_path = os.path.join(nvr_manager.storage_path, item)
                if os.path.isdir(item_path):
                    cam_id = item
                    cam_name = cameras_config.get(cam_id, {}).get("name", cam_id)
                    
                    total_size = 0
                    files_count = 0
                    for root, _, files in os.walk(item_path):
                        for file in files:
                            if file.endswith(".mp4"):
                                file_path = os.path.join(root, file)
                                try:
                                    total_size += os.path.getsize(file_path)
                                    files_count += 1
                                except:
                                    continue
                                    
                    size_gb = round(total_size / (1024**3), 3)
                    analytics.append({
                        "id": cam_id,
                        "name": cam_name,
                        "size_gb": size_gb,
                        "files_count": files_count
                    })
        return jsonify(analytics)
    except Exception as e:
        logger.error(f"Error computing storage analytics: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route("/api/storage/cleanup/run_auto", methods=["POST"])
@admin_required
def run_auto_cleanup():
    try:
        from cleanup import Cleaner
        retention_days = nvr_manager.config.get("retention_days", 7)
        
        # 1. Retention cleanup
        if retention_days > 0:
            cleaner = Cleaner(nvr_manager.storage_path, retention_days)
            cleaner.cleanup_old_files()

        # 2. Smart storage cleanup if under min_free_gb
        smart_config = nvr_manager.config.get("smart_cleanup", {})
        min_free_gb = smart_config.get("min_free_gb", 5)
        if min_free_gb > 0 and os.path.exists(nvr_manager.storage_path):
            total, used, free = shutil.disk_usage(nvr_manager.storage_path)
            free_gb = free / (1024**3)
            if free_gb < min_free_gb:
                mp4_files = []
                for root, dirs, files in os.walk(nvr_manager.storage_path):
                    for file in files:
                        if file.endswith(".mp4"):
                            fpath = os.path.join(root, file)
                            try:
                                mp4_files.append((fpath, os.path.getmtime(fpath), os.path.getsize(fpath)))
                            except Exception:
                                pass
                mp4_files.sort(key=lambda x: x[1])
                for fpath, mtime, sz in mp4_files:
                    try:
                        os.remove(fpath)
                        total, used, free = shutil.disk_usage(nvr_manager.storage_path)
                        if (free / (1024**3)) >= (min_free_gb + 2):
                            break
                    except Exception:
                        pass
                        
        return jsonify({
            "status": "success",
            "message": "Auto-cleanup triggered successfully."
        }), 200
    except Exception as e:
        logger.error(f"Error triggering auto cleanup: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route("/api/storage/cleanup/manual", methods=["POST"])
@admin_required
def manual_cleanup():
    try:
        data = request.json or {}
        days = data.get("days")
        cam_id = data.get("cam_id") # "all" or specific cam_id
        clear_alerts = data.get("clear_alerts", False)
        
        deleted_files = 0
        freed_bytes = 0
        
        target_dirs = []
        if cam_id and cam_id != "all":
            cam_path = os.path.join(nvr_manager.storage_path, cam_id)
            if os.path.exists(cam_path):
                target_dirs.append(cam_path)
        else:
            if os.path.exists(nvr_manager.storage_path):
                target_dirs = [os.path.join(nvr_manager.storage_path, d) for d in os.listdir(nvr_manager.storage_path) if os.path.isdir(os.path.join(nvr_manager.storage_path, d))]

        now = time.time()
        cutoff_time = (now - (float(days) * 86400)) if (days is not None and str(days) != "" and float(days) >= 0) else None

        for tdir in target_dirs:
            for root, dirs, files in os.walk(tdir, topdown=False):
                # If clear_alerts is True, delete files in alerts dir
                if clear_alerts and os.path.basename(root) == "alerts":
                    for file in files:
                        fpath = os.path.join(root, file)
                        try:
                            freed_bytes += os.path.getsize(fpath)
                            os.remove(fpath)
                            deleted_files += 1
                        except Exception:
                            pass
                            
                for file in files:
                    if file.endswith(".mp4"):
                        fpath = os.path.join(root, file)
                        try:
                            mtime = os.path.getmtime(fpath)
                            if cutoff_time is None or mtime < cutoff_time:
                                freed_bytes += os.path.getsize(fpath)
                                os.remove(fpath)
                                deleted_files += 1
                        except Exception:
                            pass

        freed_mb = round(freed_bytes / (1024 * 1024), 2)
        return jsonify({
            "status": "success",
            "deleted_files": deleted_files,
            "freed_mb": freed_mb,
            "message": f"Successfully deleted {deleted_files} files, freeing {freed_mb} MB."
        }), 200
    except Exception as e:
        logger.error(f"Error during manual cleanup: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route("/api/recordings/<cam_id>/date/<date_str>", methods=["DELETE"])
@admin_required
def delete_date_recordings(cam_id, date_str):
    try:
        cam_dir = os.path.join(nvr_manager.storage_path, cam_id)
        if not os.path.exists(cam_dir):
            return jsonify({"status": "error", "message": "Camera directory not found"}), 404
            
        deleted_count = 0
        freed_bytes = 0
        
        for root, dirs, files in os.walk(cam_dir):
            for file in files:
                if file.endswith(".mp4") and file.startswith(date_str):
                    fpath = os.path.join(root, file)
                    try:
                        freed_bytes += os.path.getsize(fpath)
                        os.remove(fpath)
                        deleted_count += 1
                    except Exception:
                        pass
                        
        freed_mb = round(freed_bytes / (1024 * 1024), 2)
        return jsonify({
            "status": "success",
            "deleted_files": deleted_count,
            "freed_mb": freed_mb,
            "message": f"Deleted {deleted_count} files for date {date_str} ({freed_mb} MB freed)."
        }), 200
    except Exception as e:
        logger.error(f"Error deleting date recordings: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route("/recordings/<cam_id>/<path:filename>")
@login_required
def serve_recording(cam_id, filename):
    directory = os.path.join(nvr_manager.storage_path, cam_id)
    resp = send_from_directory(directory, filename, as_attachment=request.args.get('download') == '1', max_age=86400)
    resp.headers["Accept-Ranges"] = "bytes"
    return resp

@app.route("/api/playback/transcode/<cam_id>/<path:filename>")
@login_required
def transcode_playback(cam_id, filename):
    """
    Server-side FFmpeg proxy for video playback compatibility.
    Uses ultra-fast stream-copy when already H.264 to start instantly (<50ms),
    or transcodes on-the-fly only if codec is HEVC/H.265.
    """
    filepath = os.path.join(nvr_manager.storage_path, cam_id, filename)
    if not os.path.exists(filepath):
        return "File not found", 404

    # Probe codec to avoid heavy CPU re-encoding if already H.264
    is_h264 = True
    try:
        probe_cmd = ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_name", "-of", "csv=p=0", filepath]
        codec_res = subprocess.run(probe_cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=2)
        codec_name = codec_res.stdout.decode().strip().lower()
        if codec_name in ["hevc", "h265"]:
            is_h264 = False
    except Exception:
        is_h264 = True

    def generate():
        if is_h264:
            command = [
                "ffmpeg",
                "-i", filepath,
                "-c:v", "copy",
                "-movflags", "frag_keyframe+empty_moov+faststart",
                "-f", "mp4",
                "-loglevel", "error",
                "pipe:1"
            ]
        else:
            command = [
                "ffmpeg",
                "-i", filepath,
                "-c:v", "libx264",
                "-preset", "ultrafast",
                "-crf", "23",
                "-profile:v", "baseline",
                "-level", "3.1",
                "-pix_fmt", "yuv420p",
                "-an",
                "-movflags", "frag_keyframe+empty_moov+faststart",
                "-f", "mp4",
                "-loglevel", "error",
                "pipe:1"
            ]
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            while True:
                chunk = process.stdout.read(65536)
                if not chunk:
                    break
                yield chunk
        finally:
            try:
                process.kill()
                process.wait()
            except Exception:
                pass

    return Response(generate(), mimetype='video/mp4')

@app.route("/api/recordings/export_clip", methods=["POST"])
@login_required
def export_clip():
    import time
    import tempfile
    from flask import send_file
    
    try:
        data = request.json
        cam_id = data.get("cam_id")
        date = data.get("date")
        start_time = data.get("start_time")
        end_time = data.get("end_time")
        
        time_lapse = data.get("time_lapse", False)
        
        if not all([cam_id, date, start_time, end_time]):
            return jsonify({"status": "error", "message": "Missing required fields (cam_id, date, start_time, end_time)"}), 400
            
        try:
            start_parts = [int(x) for x in start_time.split(':')]
            end_parts = [int(x) for x in end_time.split(':')]
            start_secs = start_parts[0] * 3600 + start_parts[1] * 60 + (start_parts[2] if len(start_parts) > 2 else 0)
            end_secs = end_parts[0] * 3600 + end_parts[1] * 60 + (end_parts[2] if len(end_parts) > 2 else 0)
        except Exception as e:
            return jsonify({"status": "error", "message": f"Invalid time format (HH:MM:SS): {e}"}), 400
            
        duration = end_secs - start_secs
        if duration <= 0:
            return jsonify({"status": "error", "message": "End time must be after start time"}), 400
        
        # Extended limit for time-lapse
        max_duration = 10800 if time_lapse else 1800
        if duration > max_duration:
            return jsonify({"status": "error", "message": f"Max clip duration is {int(max_duration/60)} minutes"}), 400
            
        cam_dir = os.path.join(nvr_manager.storage_path, cam_id)
        if not os.path.exists(cam_dir):
            return jsonify({"status": "error", "message": "Camera recordings directory not found"}), 404
            
        files = list(set(
            glob.glob(os.path.join(cam_dir, "*.mp4")) +
            glob.glob(os.path.join(cam_dir, date, "*.mp4"))
        ))
        overlapping = []
        
        for f in files:
            basename = os.path.basename(f)
            if not basename.startswith(date):
                continue
            try:
                time_part = basename.split('_')[1].replace('.mp4', '')
                time_parts = [int(x) for x in time_part.split('-')]
                file_start_secs = time_parts[0] * 3600 + time_parts[1] * 60 + time_parts[2]
                file_end_secs = file_start_secs + nvr_manager.segment_time
                
                if file_start_secs < end_secs and file_end_secs > start_secs:
                    overlapping.append((file_start_secs, f))
            except Exception:
                continue
                
        if not overlapping:
            return jsonify({"status": "error", "message": "No recording file covers the requested time range on this date"}), 404

        overlapping.sort(key=lambda item: item[0])
        offset = max(0, start_secs - overlapping[0][0])
            
        temp_dir = tempfile.gettempdir()
        now = time.time()
        for f in glob.glob(os.path.join(temp_dir, "clip_*.mp4")):
            try:
                if now - os.path.getmtime(f) > 600:
                    os.remove(f)
            except:
                pass
                
        safe_start = start_time.replace(':', '-')
        safe_end = end_time.replace(':', '-')
        output_filename = f"clip_{cam_id}_{date}_{safe_start}_{safe_end}.mp4"
        temp_output_path = os.path.join(temp_dir, output_filename)
        concat_list_path = None

        try:
            if len(overlapping) == 1:
                selected_file = overlapping[0][1]
                if time_lapse:
                    command = [
                        "ffmpeg", "-y",
                        "-ss", str(offset),
                        "-t", str(duration),
                        "-i", selected_file,
                        "-filter:v", "setpts=0.05*PTS",
                        "-an",
                        "-loglevel", "error",
                        temp_output_path
                    ]
                else:
                    command = [
                        "ffmpeg", "-y",
                        "-ss", str(offset),
                        "-t", str(duration),
                        "-i", selected_file,
                        "-c", "copy",
                        "-map", "0",
                        "-loglevel", "error",
                        temp_output_path
                    ]
            else:
                concat_list_path = os.path.join(temp_dir, f"concat_{uuid.uuid4().hex}.txt")
                with open(concat_list_path, "w", encoding="utf-8") as cf:
                    for _, seg_path in overlapping:
                        escaped = os.path.abspath(seg_path).replace("'", "'\\''")
                        cf.write(f"file '{escaped}'\n")
                if time_lapse:
                    command = [
                        "ffmpeg", "-y",
                        "-f", "concat", "-safe", "0",
                        "-i", concat_list_path,
                        "-ss", str(offset),
                        "-t", str(duration),
                        "-filter:v", "setpts=0.05*PTS",
                        "-an",
                        "-loglevel", "error",
                        temp_output_path
                    ]
                else:
                    command = [
                        "ffmpeg", "-y",
                        "-f", "concat", "-safe", "0",
                        "-i", concat_list_path,
                        "-ss", str(offset),
                        "-t", str(duration),
                        "-c", "copy",
                        "-avoid_negative_ts", "make_zero",
                        "-loglevel", "error",
                        temp_output_path
                    ]

            logger.info(f"Exporting clip ({len(overlapping)} segment(s)): {command}")
            process = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            if process.returncode != 0:
                err_msg = process.stderr.decode('utf-8').strip()
                return jsonify({"status": "error", "message": f"FFmpeg cutting failed: {err_msg}"}), 500
        finally:
            if concat_list_path and os.path.exists(concat_list_path):
                try:
                    os.remove(concat_list_path)
                except Exception:
                    pass
            
        if not os.path.exists(temp_output_path) or os.path.getsize(temp_output_path) == 0:
            return jsonify({"status": "error", "message": "Output clip is empty or was not created"}), 500
            
        return send_file(temp_output_path, as_attachment=True, download_name=output_filename, mimetype='video/mp4')
        
    except Exception as e:
        logger.error(f"Error exporting clip: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500

def check_and_generate_ssl_certs(cert_path, key_path):
    if os.path.exists(cert_path) and os.path.exists(key_path):
        return True
    
    logger.info("SSL certificates not found. Attempting to generate self-signed certificates...")
    try:
        command = [
            "openssl", "req",
            "-x509",
            "-newkey", "rsa:4096",
            "-nodes",
            "-out", cert_path,
            "-keyout", key_path,
            "-days", "365",
            "-subj", "/CN=localhost"
        ]
        result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if result.returncode == 0:
            logger.info(f"Self-signed SSL certificates successfully generated: {cert_path}, {key_path}")
            return True
        else:
            logger.error(f"OpenSSL failed to generate certificate. Return code: {result.returncode}. Error: {result.stderr.strip()}")
            return False
    except FileNotFoundError:
        logger.warning("openssl command not found in system PATH. Cannot generate SSL certificates.")
        return False
    except Exception as e:
        logger.error(f"Unexpected error while generating SSL certificates: {e}")
        return False

def start_web_server(manager_instance, port=5000):
    global nvr_manager, _hls_reaper_started
    nvr_manager = manager_instance

    secret_key = os.environ.get("NVR_SECRET_KEY") or nvr_manager.config.get("secret_key")
    if not secret_key:
        secret_key = secrets.token_hex(32)
        nvr_manager.config["secret_key"] = secret_key
        nvr_manager.save_config()
    app.secret_key = secret_key

    if not _hls_reaper_started:
        _hls_reaper_started = True
        threading.Thread(target=_hls_reaper_loop, daemon=True).start()

    psutil.cpu_percent(interval=None)

    log = logging.getLogger('werkzeug')
    log.setLevel(logging.ERROR)

    try:
        from waitress import serve
        logger.info(f"Starting Web Dashboard on port {port} (Waitress WSGI, 16 threads)")
        serve(app, host="0.0.0.0", port=port, threads=16, channel_timeout=120)
    except ImportError:
        logger.info(f"Starting Web Dashboard on port {port} (HTTP threaded fallback)")
        app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False, threaded=True)
