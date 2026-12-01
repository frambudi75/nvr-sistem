import gc
import glob
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import shutil
import subprocess
import sys
import tempfile
import time
import threading
import urllib.parse
from datetime import datetime, timedelta
import psutil
from recorder import Recorder
from cleanup import Cleaner
from web import start_web_server
from notifier import send_notification

try:
    from ai_detector import AIDetector
except Exception as e:
    AIDetector = None
    logging.warning(f"AI Detector module could not be loaded: {e}. AI detection features will be disabled.")

# Configure logging
log_file_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'nvr.log')
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.StreamHandler(sys.stdout),
        RotatingFileHandler(log_file_path, maxBytes=5 * 1024 * 1024, backupCount=3, encoding='utf-8')
    ]
)
logger = logging.getLogger("NVR-Main")

class NVRManager:
    def __init__(self, config_path):
        self.config_path = config_path
        self.config = {}
        self.recorders = {} # dict of camera_id -> Recorder
        self.ai_detectors = {} # dict of camera_id -> AIDetector
        self.camera_states = {} # dict of camera_id -> state ("online" or "offline")
        self.camera_fail_count = {} # dict of camera_id -> consecutive fail counts
        self.camera_next_retry = {} # dict of camera_id -> next retry epoch timestamp
        self._probed_substreams = set()
        self._last_temp_cleanup = 0.0
        self.auto_optimize_state = {
            "enabled": True,
            "mode": "normal",
            "cpu_percent": 0.0,
            "ram_percent": 0.0,
            "ai_interval_sec": 2,
            "mjpeg_fps": 10,
            "mjpeg_width": 640,
            "last_optimized_at": None,
            "last_summary": "Ready",
            "auto_substreams_found": 0
        }
        self.storage_path = "/recordings"
        self.segment_time = 900
        self.cleaner = None
        
        self.load_config()

    @staticmethod
    def get_default_config_path():
        # 1. Check persistent volume first
        if os.path.exists("/recordings/config.json"):
            return "/recordings/config.json"
            
        app_dir = os.path.dirname(os.path.abspath(__file__))
        local_persistent = os.path.join(os.path.dirname(app_dir), 'recordings', 'config.json')
        if os.path.exists(local_persistent):
            return local_persistent

        # 2. Check root config.json
        root_config = os.path.join(os.path.dirname(app_dir), 'config.json')
        if os.path.exists(root_config):
            return root_config

        return '/config.json'

    def load_config(self):
        try:
            with open(self.config_path, 'r') as f:
                self.config = json.load(f)
                
            self.storage_path = self.config.get("storage_path", os.path.join(os.path.dirname(self.config_path), "recordings"))
            # On Windows, map /recordings to relative folder
            if os.name == 'nt' and (self.storage_path.startswith('/') or self.storage_path.startswith('\\')):
                self.storage_path = os.path.join(os.path.dirname(self.config_path), self.storage_path.lstrip('/\\'))
            self.segment_time = self.config.get("segment_time", 900)
            os.makedirs(self.storage_path, exist_ok=True)

            # Auto-persist: ensure active config resides inside storage_path (persistent volume)
            persistent_config = os.path.join(self.storage_path, "config.json")
            if os.path.abspath(self.config_path) != os.path.abspath(persistent_config):
                if not os.path.exists(persistent_config):
                    try:
                        with open(persistent_config, 'w') as pf:
                            json.dump(self.config, pf, indent=2)
                        logger.info(f"Auto-migrated config to persistent storage: {persistent_config}")
                    except Exception as pe:
                        logger.warning(f"Could not create persistent config: {pe}")
                if os.path.exists(persistent_config):
                    self.config_path = persistent_config
                    with open(self.config_path, 'r') as f:
                        self.config = json.load(f)
                    logger.info(f"Using persistent config: {self.config_path}")

            return True
        except Exception as e:
            logger.error(f"Failed to load config from {self.config_path}: {e}")
            self.config = {"cameras": []}
            return False

    def save_config(self):
        try:
            with open(self.config_path, 'w') as f:
                json.dump(self.config, f, indent=2)
            return True
        except Exception as e:
            logger.error(f"Failed to save config to {self.config_path}: {e}")
            return False

    def is_within_schedule(self, cam_id, cameras_config=None):
        if cameras_config is None:
            cameras_config = {cam["id"]: cam for cam in self.config.get("cameras", [])}
        cam = cameras_config.get(cam_id)
        if not cam: return False
        
        schedule = cam.get("schedule", {})
        if not schedule.get("enabled", False):
            return True
            
        start_str = schedule.get("start", "18:00")
        end_str = schedule.get("end", "06:00")
        
        now = datetime.now().time()
        
        try:
            start_time = datetime.strptime(start_str, "%H:%M").time()
            end_time = datetime.strptime(end_str, "%H:%M").time()
        except ValueError:
            return True
            
        if start_time < end_time:
            return start_time <= now <= end_time
        else:
            return now >= start_time or now <= end_time

    def sync_cameras(self):
        """Starts/stops recorders based on current config and schedule."""
        cameras_config = {cam["id"]: cam for cam in self.config.get("cameras", [])}
        
        # Stop recorders that are no longer in config, disabled, or outside schedule
        for cam_id, recorder in list(self.recorders.items()):
            if cam_id not in cameras_config or not cameras_config[cam_id].get("enabled", True) or not self.is_within_schedule(cam_id, cameras_config):
                recorder.stop()
                del self.recorders[cam_id]
                
                if cam_id in self.ai_detectors:
                    self.ai_detectors[cam_id].stop()
                    del self.ai_detectors[cam_id]
                    
                if cam_id in self.camera_states:
                    del self.camera_states[cam_id]
                if cam_id in self.camera_fail_count:
                    del self.camera_fail_count[cam_id]
        
        # Start new recorders
        for cam_id, cam in cameras_config.items():
            if cam.get("enabled", True) and self.is_within_schedule(cam_id, cameras_config) and cam_id not in self.recorders:
                recorder = Recorder(cam, self.storage_path, self.segment_time)
                self.recorders[cam_id] = recorder
                recorder.start()
                self.camera_states[cam_id] = "online"

        # Manage AI Detectors lifecycle (start/stop based on camera enabled and ai_detection toggle)
        if AIDetector:
            for cam_id, cam in cameras_config.items():
                ai_wanted = (
                    cam.get("enabled", True) and 
                    cam.get("ai_detection", True) and 
                    self.is_within_schedule(cam_id, cameras_config) and 
                    cam_id in self.recorders
                )
                if ai_wanted and cam_id not in self.ai_detectors:
                    try:
                        ai_det = AIDetector(cam, self.storage_path, self)
                        self.ai_detectors[cam_id] = ai_det
                        ai_det.start()
                    except Exception as e:
                        logger.error(f"Failed to start AI Detector for {cam.get('name', cam_id)}: {e}")
                elif not ai_wanted and cam_id in self.ai_detectors:
                    self.ai_detectors[cam_id].stop()
                    del self.ai_detectors[cam_id]
                
    def reload_config(self):
        """Called by Web UI after config is updated."""
        logger.info("Reloading configuration...")
        self.load_config()
        self.sync_cameras()
        # Note: Retention change won't affect running cleaner immediately in this basic version,
        # but it will pick it up eventually or we can recreate the cleaner.

    def monitor_health(self):
        now = time.time()
        for cam_id, recorder in self.recorders.items():
            is_healthy = recorder.check_health()
            prev_state = self.camera_states.get(cam_id, "online")
            
            if not is_healthy:
                fails = self.camera_fail_count.get(cam_id, 0) + 1
                self.camera_fail_count[cam_id] = fails
                
                # Hanya kirim notif offline jika gagal 3x berturut-turut (sekitar 30 detik)
                if prev_state == "online" and fails >= 3:
                    # State changed to offline
                    self.camera_states[cam_id] = "offline"
                    msg = f"⚠️ <b>[NVR Alert]</b> <b>{recorder.camera_name}</b> ({cam_id}) terputus/offline! Mencoba menghubungkan kembali..."
                    logger.warning(msg)
                    send_notification(self.config, msg)

                if fails > 3 and now < self.camera_next_retry.get(cam_id, 0):
                    continue

                logger.warning(f"Camera {recorder.camera_name} down. Restarting (Fail count: {fails})...")
                recorder.start()
                if fails <= 3:
                    self.camera_next_retry[cam_id] = 0
                else:
                    delay = min(60, 10 * (2 ** min(fails - 3, 3)))
                    self.camera_next_retry[cam_id] = now + delay
            else:
                self.camera_fail_count[cam_id] = 0
                self.camera_next_retry.pop(cam_id, None)
                if prev_state == "offline":
                    # State changed back to online
                    self.camera_states[cam_id] = "online"
                    msg = f"✅ <b>[NVR Alert]</b> <b>{recorder.camera_name}</b> ({cam_id}) terhubung kembali (online)."
                    logger.info(msg)
                    send_notification(self.config, msg)

    def run_auto_optimize_cycle(self, force_cleanup=False):
        opt_cfg = self.config.get("auto_optimize", {})
        enabled = opt_cfg.get("enabled", True)
        cpu_high = float(opt_cfg.get("cpu_high", 80))
        ram_high = float(opt_cfg.get("ram_high", 85))

        cpu = psutil.cpu_percent(interval=None)
        ram = psutil.virtual_memory().percent
        prev_mode = self.auto_optimize_state.get("mode", "normal")

        if not enabled:
            mode = "normal"
        elif cpu >= cpu_high or ram >= ram_high:
            mode = "eco"
        elif prev_mode == "eco" and (cpu > max(40, cpu_high - 20) or ram > max(50, ram_high - 15)):
            mode = "eco"
        else:
            mode = "normal"

        if mode != prev_mode:
            logger.info(f"Auto-Optimize switched mode: {prev_mode} -> {mode} (CPU={cpu}%, RAM={ram}%)")

        self.auto_optimize_state.update({
            "enabled": enabled,
            "mode": mode,
            "cpu_percent": cpu,
            "ram_percent": ram,
            "mjpeg_fps": 5 if mode == "eco" else 10,
            "mjpeg_width": 480 if mode == "eco" else 640,
            "ai_interval_sec": 8 if mode == "eco" else 2
        })

        cleaned_files = 0
        freed_bytes = 0
        now = time.time()
        if force_cleanup or (now - self._last_temp_cleanup) > 300:
            temp_dir = tempfile.gettempdir()
            for pattern in ("clip_*.mp4", "concat_*.txt"):
                for fpath in glob.glob(os.path.join(temp_dir, pattern)):
                    try:
                        if force_cleanup or (now - os.path.getmtime(fpath)) > 600:
                            freed_bytes += os.path.getsize(fpath)
                            os.remove(fpath)
                            cleaned_files += 1
                    except Exception:
                        pass
            gc.collect()
            self._last_temp_cleanup = now
            ts_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            freed_kb = round(freed_bytes / 1024, 1)
            self.auto_optimize_state["last_optimized_at"] = ts_str
            self.auto_optimize_state["last_summary"] = (
                f"Mode {mode.upper()} | Temp dibersihkan: {cleaned_files} file ({freed_kb} KB)"
            )

        return {
            "mode": mode,
            "cpu_percent": cpu,
            "ram_percent": ram,
            "cleaned_temp_files": cleaned_files,
            "freed_kb": round(freed_bytes / 1024, 1),
            "last_optimized_at": self.auto_optimize_state["last_optimized_at"]
        }

    def auto_probe_substreams(self, force=False):
        opt_cfg = self.config.get("auto_optimize", {})
        if not opt_cfg.get("enabled", True) or not opt_cfg.get("auto_substream", True):
            return 0

        found = 0
        for cam in self.config.get("cameras", []):
            cid = cam.get("id")
            if not cid or not cam.get("enabled", True) or cam.get("substream_url"):
                continue
            brand = cam.get("brand", "")
            if brand not in ("hikvision", "dahua", "tapo", "generic"):
                continue
            if not force and cid in self._probed_substreams:
                continue
            self._probed_substreams.add(cid)

            ip = cam.get("ip")
            user = cam.get("username")
            password = cam.get("password")
            port = cam.get("port") or "554"
            if not ip or not user or not password:
                continue

            auth = f"{user}:{urllib.parse.quote(str(password), safe='')}"
            if brand == "hikvision":
                sub_url = f"rtsp://{auth}@{ip}:{port}/Streaming/Channels/102"
            elif brand == "dahua":
                sub_url = f"rtsp://{auth}@{ip}:{port}/cam/realmonitor?channel=1&subtype=1"
            else:
                sub_url = f"rtsp://{auth}@{ip}:{port}/stream2"

            cmd = [
                "ffprobe",
                "-rtsp_transport", "tcp",
                "-timeout", "4000000",
                "-analyzeduration", "1000000",
                "-probesize", "500000",
                "-v", "error",
                "-select_streams", "v:0",
                "-show_entries", "stream=codec_name",
                "-of", "csv=p=0",
                "-i", sub_url
            ]
            try:
                proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=6)
                if proc.returncode == 0 and proc.stdout.decode("utf-8", errors="ignore").strip():
                    cam["substream_url"] = sub_url
                    found += 1
                    logger.info(f"Auto-detected working sub-stream for {cam.get('name', cid)} ({brand})")
            except Exception as e:
                logger.debug(f"Sub-stream probe skipped/failed for {cid}: {e}")

        if found > 0:
            self.save_config()
            self.auto_optimize_state["auto_substreams_found"] += found
        return found

    def build_daily_digest_message(self):
        cameras = self.config.get("cameras", [])
        enabled_cams = [c for c in cameras if c.get("enabled", True)]
        online_count = 0
        offline_names = []

        for cam in enabled_cams:
            cid = cam.get("id")
            cname = cam.get("name", cid)
            rec = self.recorders.get(cid)
            if rec and rec.check_health():
                online_count += 1
            elif self.is_within_schedule(cid):
                offline_names.append(cname)

        try:
            total, used, free = shutil.disk_usage(self.storage_path)
            total_gb = round(total / (1024 ** 3), 2)
            used_gb = round(used / (1024 ** 3), 2)
            free_gb = round(free / (1024 ** 3), 2)
            percent_used = round((used / total) * 100, 1) if total > 0 else 0
        except Exception:
            total_gb = used_gb = free_gb = percent_used = 0

        est_days = max(1, round(free_gb / (max(1, online_count) * 22))) if free_gb > 0 else 0

        cutoff = time.time() - 86400
        ai_alerts_24h = 0
        if os.path.exists(self.storage_path):
            for cam in cameras:
                alerts_dir = os.path.join(self.storage_path, cam.get("id", ""), "alerts")
                if os.path.isdir(alerts_dir):
                    try:
                        for fname in os.listdir(alerts_dir):
                            if fname.endswith(".jpg"):
                                fpath = os.path.join(alerts_dir, fname)
                                if os.path.getmtime(fpath) >= cutoff:
                                    ai_alerts_24h += 1
                    except Exception:
                        pass

        offline_text = ", ".join(offline_names) if offline_names else "Tidak ada (semua normal)"
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
        return (
            f"📊 <b>[NVR Daily Digest]</b> Laporan Kesehatan Sistem ({now_str})\n"
            f"• Kamera Aktif: <b>{online_count}/{len(enabled_cams)}</b> online\n"
            f"• Kamera Offline: {offline_text}\n"
            f"• Storage: <b>{used_gb} GB / {total_gb} GB</b> ({percent_used}%) | Sisa: <b>{free_gb} GB</b> (~{est_days} hari)\n"
            f"• Deteksi AI (24 jam terakhir): <b>{ai_alerts_24h}</b> snapshot"
        )


def cleanup_worker(nvr_manager, interval=600):
    while True:
        try:
            # 1. Retention Days Cleanup
            retention_days = nvr_manager.config.get("retention_days", 7)
            if retention_days > 0:
                cleaner = Cleaner(nvr_manager.storage_path, retention_days)
                cleaner.cleanup_old_files()
                
            # 1.5 Per-Camera Quota Purge
            for cam in nvr_manager.config.get("cameras", []):
                quota_gb = cam.get("max_quota_gb", 0)
                if quota_gb > 0:
                    cam_dir = os.path.join(nvr_manager.storage_path, cam["id"])
                    if os.path.exists(cam_dir):
                        total_size = 0
                        mp4_files = []
                        for root, dirs, files in os.walk(cam_dir):
                            for file in files:
                                if file.endswith(".mp4"):
                                    fpath = os.path.join(root, file)
                                    try:
                                        sz = os.path.getsize(fpath)
                                        total_size += sz
                                        mp4_files.append((fpath, os.path.getmtime(fpath), sz))
                                    except Exception:
                                        continue
                        
                        quota_bytes = quota_gb * 1024 * 1024 * 1024
                        if total_size > quota_bytes:
                            logger.info(f"Camera {cam['id']} exceeded quota ({total_size/(1024**3):.2f} GB > {quota_gb} GB). Purging old files...")
                            mp4_files.sort(key=lambda x: x[1])
                            freed = 0
                            for fpath, mtime, sz in mp4_files:
                                try:
                                    os.remove(fpath)
                                    freed += sz
                                    if (total_size - freed) <= quota_bytes:
                                        break
                                except Exception as e:
                                    logger.error(f"Failed to delete {fpath} for quota purge: {e}")
                
            # 2. Smart Storage Purge
            smart_config = nvr_manager.config.get("smart_cleanup", {})
            min_free_gb = smart_config.get("min_free_gb", 5)
            
            if min_free_gb > 0:
                import shutil
                total, used, free = shutil.disk_usage(nvr_manager.storage_path)
                free_gb = free / (1024**3)
                
                if free_gb < min_free_gb:
                    logger.warning(f"Free storage ({free_gb:.2f} GB) is below minimum threshold ({min_free_gb} GB). Starting smart cleanup...")
                    
                    # Gather all MP4 files with their modified times
                    mp4_files = []
                    for root, dirs, files in os.walk(nvr_manager.storage_path):
                        for file in files:
                            if file.endswith(".mp4"):
                                file_path = os.path.join(root, file)
                                try:
                                    mtime = os.path.getmtime(file_path)
                                    size = os.path.getsize(file_path)
                                    mp4_files.append((file_path, mtime, size))
                                except Exception:
                                    continue
                                    
                    # Sort by modified time (oldest first)
                    mp4_files.sort(key=lambda x: x[1])
                    
                    deleted_count = 0
                    freed_space = 0
                    
                    for file_path, mtime, size in mp4_files:
                        try:
                            os.remove(file_path)
                            deleted_count += 1
                            freed_space += size
                            logger.info(f"Smart Cleanup deleted oldest file: {file_path}")
                            
                            # Re-evaluate free space
                            total, used, free = shutil.disk_usage(nvr_manager.storage_path)
                            free_gb = free / (1024**3)
                            
                            if free_gb >= (min_free_gb + 2): # Safety margin
                                break
                        except Exception as e:
                            logger.error(f"Failed to delete {file_path} during smart cleanup: {e}")
                            
                    if deleted_count > 0:
                        freed_mb = freed_space / (1024 * 1024)
                        msg = f"⚠️ <b>[NVR Storage Warning]</b> Kapasitas penyimpanan bebas ({free_gb:.2f} GB) berada di bawah batas minimum ({min_free_gb} GB). Smart Cleanup menghapus {deleted_count} rekaman tertua untuk membebaskan {freed_mb:.2f} MB."
                        logger.warning(msg)
                        send_notification(nvr_manager.config, msg)
        except Exception as e:
            logger.error(f"Error in cleanup worker: {e}")
        time.sleep(interval)


def backup_worker(nvr_manager, interval=3600):
    """Runs scheduled backups periodically (every 1 hour by default if enabled)."""
    while True:
        try:
            backup_cfg = nvr_manager.config.get("backup", {})
            if backup_cfg.get("enabled", False):
                from backup import BackupManager
                bm = BackupManager(nvr_manager.config, nvr_manager.storage_path)
                nvr_manager.backup_manager = bm
                bm.run_backup()
        except Exception as e:
            logger.error(f"Error in backup worker: {e}")
        time.sleep(interval)


def daily_digest_worker(nvr_manager, interval=60):
    """Sends a daily system health summary once per day at the configured HH:MM."""
    last_sent_date = None
    while True:
        try:
            digest_cfg = nvr_manager.config.get("daily_digest", {})
            if digest_cfg.get("enabled", False):
                target_time = digest_cfg.get("time", "08:00")
                now = datetime.now()
                today_str = now.strftime("%Y-%m-%d")
                if now.strftime("%H:%M") == target_time and last_sent_date != today_str:
                    msg = nvr_manager.build_daily_digest_message()
                    send_notification(nvr_manager.config, msg)
                    last_sent_date = today_str
                    logger.info("Sent daily health digest notification.")
        except Exception as e:
            logger.error(f"Error in daily digest worker: {e}")
        time.sleep(interval)


def auto_optimize_worker(nvr_manager, interval=15):
    """Monitors CPU/RAM load, probes sub-streams once after boot, and cleans temp artifacts."""
    psutil.cpu_percent(interval=None)
    time.sleep(20)
    try:
        nvr_manager.auto_probe_substreams()
    except Exception as e:
        logger.error(f"Error in initial sub-stream probe: {e}")

    while True:
        try:
            nvr_manager.run_auto_optimize_cycle()
        except Exception as e:
            logger.error(f"Error in auto-optimize worker: {e}")
        time.sleep(interval)


def main():
    logger.info("Starting NVR Engine...")
    
    config_path = os.environ.get("CONFIG_PATH", NVRManager.get_default_config_path())
    logger.info(f"Using config file at: {config_path}")
    
    nvr = NVRManager(config_path)
    nvr.sync_cameras()

    # Start cleanup thread (runs every 10 minutes / 600s)
    cleanup_thread = threading.Thread(target=cleanup_worker, args=(nvr, 600), daemon=True)
    cleanup_thread.start()

    # Start backup thread (runs every 1 hour / 3600s)
    backup_thread = threading.Thread(target=backup_worker, args=(nvr, 3600), daemon=True)
    backup_thread.start()

    # Start daily health digest thread (checks every 60s)
    digest_thread = threading.Thread(target=daily_digest_worker, args=(nvr, 60), daemon=True)
    digest_thread.start()

    # Start auto-optimize worker thread (checks every 15s)
    optimize_thread = threading.Thread(target=auto_optimize_worker, args=(nvr, 15), daemon=True)
    optimize_thread.start()

    # Start Web Server in a daemon thread
    web_thread = threading.Thread(target=start_web_server, args=(nvr, 5000), daemon=True)
    web_thread.start()

    try:
        while True:
            try:
                nvr.sync_cameras()
                nvr.monitor_health()
            except Exception as e:
                logger.error(f"Error in main loop iteration: {e}", exc_info=True)
            time.sleep(10)
    except KeyboardInterrupt:
        logger.info("Received exit signal. Shutting down...")
    finally:
        for recorder in nvr.recorders.values():
            recorder.stop()
        for ai_det in nvr.ai_detectors.values():
            ai_det.stop()
        logger.info("NVR Engine stopped.")

if __name__ == "__main__":
    main()
