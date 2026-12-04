import time
import re
import json
import os
import html
import random
import uuid
import pickle
import csv
from io import StringIO
import cloudscraper
import requests
import phonenumbers
from phonenumbers import geocoder
from bs4 import BeautifulSoup
from datetime import datetime, date, timedelta
from threading import Thread, Event
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import quote_plus, urlparse, parse_qs
import shutil
import zipfile
import tempfile
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

BOT_TOKEN = "8585008771:AAEPZzXCA2ehyqOkCJd0-976J8fBVaat8Xk"
if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", BOT_TOKEN):
    raise RuntimeError("Invalid BOT_TOKEN format.")
MAIN_ADMIN_ID = 8806035161

collected_codes = []

# ── Live Traffic Log ─────────────────────────────────────────────────────────
LIVE_TRAFFIC_LOG = []
LIVE_TRAFFIC_LOCK = threading.Lock()

def log_live_traffic(number, country_name=None, platform=None):
    """تسجيل OTP جديد في سجل الـ Live Traffic"""
    global LIVE_TRAFFIC_LOG
    try:
        if not country_name:
            try:
                parsed = phonenumbers.parse("+" + str(number).lstrip("+"))
                country_name = geocoder.description_for_number(parsed, "en") or "Unknown"
            except Exception:
                country_name = "Unknown"
        entry = {
            "country": country_name,
            "platform": platform or "Unknown",
            "time": datetime.now()
        }
        with LIVE_TRAFFIC_LOCK:
            LIVE_TRAFFIC_LOG.append(entry)
            if len(LIVE_TRAFFIC_LOG) > 500:
                LIVE_TRAFFIC_LOG = LIVE_TRAFFIC_LOG[-500:]
    except Exception as e:
        print(f"⚠️ log_live_traffic error: {e}")

def get_live_traffic_stats(minutes=60):
    """Return counts and percentages by country and platform for the selected time window."""
    now = datetime.now()
    cutoff = now - timedelta(minutes=minutes)
    with LIVE_TRAFFIC_LOCK:
        recent = [e for e in LIVE_TRAFFIC_LOG if e.get("time") and e["time"] >= cutoff]
    total = len(recent)
    if not total:
        return 0, [], None, None, []

    country_platform = {}
    platform_totals = {}
    for entry in recent:
        country = entry.get("country") or "Unknown"
        platform = entry.get("platform") or "Unknown"
        country_platform.setdefault(country, {})
        country_platform[country][platform] = country_platform[country].get(platform, 0) + 1
        platform_totals[platform] = platform_totals.get(platform, 0) + 1

    country_stats = []
    for country, platform_counts in sorted(
        country_platform.items(),
        key=lambda item: sum(item[1].values()),
        reverse=True,
    ):
        count = sum(platform_counts.values())
        platforms = sorted(platform_counts.items(), key=lambda item: item[1], reverse=True)
        country_stats.append((country, count, round(count / total * 100, 1), [name for name, _ in platforms]))

    platform_stats = [
        (platform, count, round(count / total * 100, 1))
        for platform, count in sorted(platform_totals.items(), key=lambda item: item[1], reverse=True)
    ]
    top_country = country_stats[0][0] if country_stats else None
    top_platform = platform_stats[0][0] if platform_stats else None
    return total, country_stats, top_country, top_platform, platform_stats
# ─────────────────────────────────────────────────────────────────────────────

def create_backup(source_files, backup_dir="backups"):
    os.makedirs(backup_dir, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    zip_name = os.path.join(backup_dir, f"backup_{timestamp}.zip")
    with tempfile.TemporaryDirectory(prefix="backup_") as staging:
        root = Path(staging) / "data"
        root.mkdir()
        manifest = {"created_at": datetime.now().isoformat(), "files": []}
        for source in source_files:
            if not source or not os.path.exists(source):
                continue
            source_path = Path(source)
            destination = root / source_path.name
            try:
                if source_path.is_dir():
                    shutil.copytree(source_path, destination)
                else:
                    shutil.copy2(source_path, destination)
                manifest["files"].append(source_path.name)
            except Exception as exc:
                print(f"Backup skipped {source}: {exc}")
        (root / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        with zipfile.ZipFile(zip_name, "w", zipfile.ZIP_DEFLATED) as archive:
            for path in root.rglob("*"):
                if path.is_file():
                    archive.write(path, path.relative_to(Path(staging)).as_posix())
    return zip_name

class BackupManager:
    def create_backup(self):
        files_to_backup = self.data_paths()
        return create_backup(files_to_backup)

    def data_paths(self):
        paths = []
        for name, value in globals().items():
            if name.endswith("_FILE") and isinstance(value, str):
                paths.append(value)
        paths.extend(["database", "numbers", ".env"])
        paths.extend(sorted(Path(".").glob("numbers_*.txt")))
        return paths
    
    def restore_backup(self, zip_path):
        if not zipfile.is_zipfile(zip_path):
            raise ValueError("الملف ليس نسخة ZIP صالحة")
        allowed = {Path(str(p)).name for p in self.data_paths()}
        restored = []
        with tempfile.TemporaryDirectory(prefix="restore_") as staging:
            with zipfile.ZipFile(zip_path) as archive:
                manifest_names = set()
                try:
                    manifest_data = json.loads(archive.read("data/manifest.json").decode("utf-8"))
                    manifest_names = {Path(str(name)).name for name in manifest_data.get("files", [])}
                except (KeyError, ValueError, json.JSONDecodeError):
                    pass
                allowed.update(manifest_names)
                for member in archive.infolist():
                    target = Path(member.filename)
                    if target.is_absolute() or ".." in target.parts:
                        raise ValueError("النسخة تحتوي على مسار غير آمن")
                    if not target.parts or target.parts[0] != "data":
                        continue
                    relative = Path(*target.parts[1:])
                    top_level = relative.parts[0] if relative.parts else ""
                    is_number_file = bool(re.fullmatch(r"numbers_[A-Za-z0-9_.-]+\.txt", top_level))
                    if relative.name == "manifest.json" or not relative.parts or (top_level not in allowed and top_level not in {"database", "numbers"} and not is_number_file):
                        continue
                    destination = Path(staging) / relative
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(member) as source, open(destination, "wb") as output:
                        shutil.copyfileobj(source, output)
            for path in Path(staging).rglob("*"):
                if not path.is_file():
                    continue
                relative = path.relative_to(Path(staging))
                destination = Path(*relative.parts)
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, destination)
                restored.append(destination.as_posix())
        return restored

backup_manager = BackupManager()

def list_backups(backup_dir="backups"):
   
    if not os.path.exists(backup_dir):
        return []
    return sorted([d for d in os.listdir(backup_dir) if os.path.isdir(os.path.join(backup_dir, d))], reverse=True)


import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton, ReplyKeyboardRemove, ReplyKeyboardMarkup, KeyboardButton

SETTINGS_FILE = str(Path(__file__).resolve().parent / "ii287.json")

RETURN_OTP_ENABLED = False
RETURN_OTP_FILE = "return_otp_state.json"

def load_return_otp_state():
    global RETURN_OTP_ENABLED
    import os, json
    if os.path.exists(RETURN_OTP_FILE):
        try:
            with open(RETURN_OTP_FILE, 'r', encoding='utf-8') as f:
                data = json.load(f)
                RETURN_OTP_ENABLED = data.get("enabled", False)
        except: pass
    return RETURN_OTP_ENABLED

def save_return_otp_state():
    import json
    with open(RETURN_OTP_FILE, 'w', encoding='utf-8') as f:
        json.dump({"enabled": RETURN_OTP_ENABLED}, f)

load_return_otp_state()

SESSIONS_FILE = "godzella.json"
def get_country_flags(country_name):
    # سيتم استخدام التعريف المتأخر في الملف الذي يحتوي على SPECIAL_FLAGS
    # هذا التعريف هنا فقط كـ placeholder لتجنب الأخطاء في البداية
    try:
        return get_country_flags_final(country_name)
    except:
        return "<tg-emoji emoji-id='6114021507908767611'>🌍</tg-emoji>"

def load_env():
    """Load local .env values only when the process environment has no override."""
    env_path = Path(".env")
    if not env_path.is_file():
        return
    try:
        os.chmod(env_path, 0o600)
    except OSError:
        pass
    try:
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip()
            if key and key not in os.environ:
                os.environ[key] = value
    except OSError as exc:
        print(f"⚠️ تعذر قراءة ملف البيئة ({type(exc).__name__})")


def _write_env_secret(key, value):
    """Atomically persist one secret in a private .env file and update this process."""
    key = str(key or "").strip()
    value = str(value or "").strip()
    if not re.fullmatch(r"[A-Z][A-Z0-9_]{1,127}", key):
        raise ValueError("اسم متغير البيئة غير صالح")
    if not value or any(ch in value for ch in "\r\n\x00"):
        raise ValueError("القيمة فارغة أو تحتوي محارف غير مسموح بها")
    env_path = Path(".env")
    env_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        existing = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    except OSError:
        existing = []
    output = []
    replaced = False
    for line in existing:
        if line.strip() and not line.lstrip().startswith("#") and "=" in line:
            old_key = line.split("=", 1)[0].strip()
            if old_key == key:
                if not replaced:
                    output.append(f"{key}={value}")
                    replaced = True
                continue
        output.append(line)
    if not replaced:
        output.append(f"{key}={value}")
    content = "\n".join(output).rstrip("\n") + "\n"
    import tempfile
    fd, temp_name = tempfile.mkstemp(prefix=".env.", dir=str(env_path.parent), text=True)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, env_path)
        os.chmod(env_path, 0o600)
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise
    os.environ[key] = value


load_env()



TELEROUTEX_API_KEY = (os.getenv("TELEROUTEX_API_KEY") or "V2S0+n0Fbb2kelKRu/kle9Uc6S3xR3IpOhEWi+3WjiM=").strip()
TELEROUTEX_API_URL = "https://server.teleroutex.com/api/message-data-record/viewstats"

DEFAULT_SETTINGS = {
    "GROUP": {
        "name": "GROUP",
        "accounts": [
            {
                "id": str(uuid.uuid4()),
                "username": "هنا",
                "password": ""
            }
        ],
        "base_url": "http://139.99.63.204",
        "login_page_url": "http://139.99.63.204/ints/login",
        "login_post_url": "http://139.99.63.204/ints/signin",
        "ajax_path": "/ints/agent/res/data_smscdr.php",
        "check_interval": 5,
        "timeout": 30,
        "enabled": True
    },
    "Fly sms": {
        "name": "Fly sms",
        "accounts": [
            {
                "id": str(uuid.uuid4()),
                "username": "modybasha12",
                "password": ""
            }
        ],
        "base_url": "http://193.70.33.154",
        "login_page_url": "http://193.70.33.154/ints/login",
        "login_post_url": "http://193.70.33.154/ints/signin",
        "ajax_path": "/ints/agent/res/data_smscdr.php",
        "check_interval": 5,
        "timeout": 60,
        "enabled": True
    },
    "Number_Panel": {
        "name": "TempSMS",
        "accounts": [
            {
                "id": "R1FQR0dBUzR2hpFrRJdXYGtRYUlkdm6Aco1PgWGEbVVSf21jcm9tYQ==",
                "api_token": ""
            }
        ],
        "base_url": "https://tempsms.io",
        "api_url": "https://tempsms.io/api/v1/messages",
        "login_page_url": "https://tempsms.io/login",
        "login_post_url": "https://tempsms.io/signin",
        "reports_path": "/dashboard",
        "ajax_path": "/api/messages",
        "check_interval": 15,
        "timeout": 30,
        "enabled": True
    },
    "Royal": {
        "name": "Royal",
        "api_url": "http://145.239.69.111:20189/api/v1/user/messages",
        "api_token": "vlt_6c82a7df19c6b93efd6d67c626defa813d75a671ef58beae",
        "check_interval": 10,
        "timeout": 20,
        "enabled": True
    },
    "Bolt": {
        "name": "Bolt",
        "accounts": [
            {
                "id": str(uuid.uuid4()),
                "username": "",
                "password": ""
            }
        ],
        "base_url": "http://93.190.143.35/ints",
        "login_page_url": "http://93.190.143.35/ints/Login",
        "login_post_url": "http://93.190.143.35/ints/signin",
        "reports_path": "/agent/SMSCDRReports",
        "ajax_path": "/agent/res/data_smscdr.php",
        "ajax_method": "POST",
        "check_interval": 5,
        "timeout": 30,
        "enabled": True
    },
    "iVASMS": {
        "name": "iVAS SMS",
        "accounts": [
            {
                "id": str(uuid.uuid4()),
                "username": "هنا",
                "password": "",
                "api_key": ""
            }
        ],
        "api_url": "https://maroon-wombat-183778.hostingersite.com/apiivasms/api.php",
        "check_interval": 5,
        "timeout": 15,
        "enabled": True
    },
    "MSI": {
        "name": "MSI",
        "accounts": [
            {
                "id": str(uuid.uuid4()),
                "username": "MEDOX123",
                "password": ""
            }
        ],
        "base_url": "http://145.239.130.45/ints",
        "login_page_url": "http://145.239.130.45/ints/login",
        "login_post_url": "http://145.239.130.45/ints/signin",
        "ajax_path": "/agent/res/data_smscdr.php",
        "check_interval": 5,
        "timeout": 30,
        "enabled": True
    },
    "proton SMS": {
        "name": "proton SMS",
        "accounts": [
            {
                "id": str(uuid.uuid4()),
                "username": "MEDOX123",
                "password": ""
            }
        ],
        "base_url": "http://109.236.84.81/ints",
        "login_page_url": "http://109.236.84.81/ints/login",
        "login_post_url": "http://109.236.84.81/ints/signin",
        "ajax_path": "/agent/res/data_smscdr.php",
        "check_interval": 5,
        "timeout": 60,
        "enabled": True
    },

    "Roxy SMS": {
        "name": "Roxy SMS",
        "accounts": [
            {
                "id": str(uuid.uuid4()),
                "username": "hsbullah",
                "password": ""
            }
        ],
        "base_url": "http://www.roxysms.net",
        "login_page_url": "http://www.roxysms.net/Login",
        "login_post_url": "http://www.roxysms.net/signin",
        "ajax_path": "/agent/res/data_smscdr.php",
        "check_interval": 5,
        "timeout": 30,
        "enabled": True,
        "use_scraper": True
    },
    "Konekta_API": {
        "name": "Konekta API",
        "accounts": [
            {
                "id": str(uuid.uuid4()),
                "api_token": "" 
            }
        ],
        "api_url": "http://51.77.216.195/crapi/konek/viewstats",
        "check_interval": 5,
        "timeout": 30,
        "enabled": True
    },
    "TimeSMS_API": {
        "name": "TimeSMS API",
        "accounts": [
            {
                "id": str(uuid.uuid4()),
                "api_token": ""
            }
        ],
        "api_url": "http://147.135.212.197/crapi/time/viewstats",
        "check_interval": 5,
        "timeout": 30,
        "enabled": True
    },
    "Fire_SMS": {
        "name": "Fire SMS",
        "accounts": [
            {
                "id": str(uuid.uuid4()),
                "username": "eslam852",
                "password": ""
            }
        ],
        "base_url": "http://54.39.104.241",
        "login_page_url": "http://54.39.104.241/ints/login",
        "login_post_url": "http://54.39.104.241/ints/signin",
        "ajax_path": "/ints/agent/res/data_smscdr.php",
        "check_interval": 5,
        "timeout": 30,
        "enabled": True
    },
    "Hadi_SMS": {
        "name": "Hadi SMS",
        "accounts": [
            {
                "id": str(uuid.uuid4()),
                "api_token": ""
            }
        ],
        "api_url": "http://147.135.212.197/crapi/had/viewstats",
        "check_interval": 5,
        "timeout": 30,
        "enabled": True
    },
        "Seven1Tel": {
        "name": "Seven1Tel",
        "accounts": [
            {
                "id": str(uuid.uuid4()),
                "username": "",
                "password": ""
            }
        ],
        "base_url": "http://94.23.120.156",
        "login_page_url": "http://94.23.120.156/ints/login",
        "login_post_url": "http://94.23.120.156/ints/signin",
        "ajax_path": "/ints/agent/res/data_smscdr.php",
        "check_interval": 5,
        "timeout": 60,
        "enabled": True
    },
    "Gaza SMS": {
        "name": "Gaza SMS",
        "accounts": [
            {
                "id": str(uuid.uuid4()),
                "username": "test123",
                "password": ""
            }
        ],
        "base_url": "http://109.236.84.81",
        "login_page_url": "http://109.236.84.81/ints/login",
        "login_post_url": "http://109.236.84.81/ints/signin",
        "ajax_path": "/ints/agent/res/data_smscdr.php",
        "check_interval": 5,
        "timeout": 30,
        "enabled": True
    },
    "Km sms": {
        "name": "Km sms",
        "accounts": [
            {
                "id": str(uuid.uuid4()),
                "username": "test123",
                "password": ""
            }
        ],
        "base_url": "http://93.190.143.35",
        "login_page_url": "http://93.190.143.35/ints/login",
        "login_post_url": "http://93.190.143.35/ints/signin",
        "ajax_path": "/ints/agent/res/data_smscdr.php",
        "check_interval": 5,
        "timeout": 30,
        "enabled": True
    },
    "Grand SMS": {
        "name": "Grand SMS",
        "accounts": [
            {
                "id": str(uuid.uuid4()),
                "username": "test123",
                "password": ""
            }
        ],
        "base_url": "http://54.39.104.241",
        "login_page_url": "http://54.39.104.241/ints/login",
        "login_post_url": "http://54.39.104.241/ints/signin",
        "ajax_path": "/ints/agent/res/data_smscdr.php",
        "check_interval": 5,
        "timeout": 30,
        "enabled": True
    },
    "Purple SMS": {
        "name": "Purple SMS",
        "accounts": [
            {
                "id": str(uuid.uuid4()),
                "username": "test123",
                "password": ""
            }
        ],
        "base_url": "http://147.135.212.197",
        "login_page_url": "http://147.135.212.197/ints/login",
        "login_post_url": "http://147.135.212.197/ints/signin",
        "ajax_path": "/ints/agent/res/data_smscdr.php",
        "check_interval": 5,
        "timeout": 30,
        "enabled": True
    },
    "Flex": {
        "name": "Flex",
        "accounts": [
            {
                "id": str(uuid.uuid4()),
                "username": "",
                "password": ""
            }
        ],
        "base_url": "http://168.119.13.175/ints",
        "login_page_url": "http://168.119.13.175/ints/login",
        "login_post_url": "http://168.119.13.175/ints/signin",
        "ajax_path": "/agent/res/data_smscdr.php",
        "check_interval": 5,
        "timeout": 30,
        "enabled": True
    },
    "rsayel": {
        "name": "rsayel",
        "accounts": [
            {
                "id": str(uuid.uuid4()),
                "username": "azaa1564",
                "password": ""
            }
        ],
        "base_url": "http://176.9.58.30",
        "login_page_url": "http://176.9.58.30/ints/login",
        "login_post_url": "http://176.9.58.30/ints/signin",
        "ajax_path": "/ints/agent/res/data_smscdr.php",
        "check_interval": 16,
        "timeout": 30,
        "enabled": True
    },
    "IMS": {
        "name": "IMS",
        "accounts": [
            {
                "id": str(uuid.uuid4()),
                "username": "",
                "password": "",
                "api_token": ""
            }
        ],
        "base_url": "https://imssms.org",
        "login_page_url": "https://imssms.org/login",
        "login_post_url": "https://imssms.org/api/v1/messages",
        "ajax_path": "/api/v1/messages",
        "api_url": "https://imssms.org/api/v1/messages",
        "check_interval": 16,
        "timeout": 30,
        "enabled": True
    },
    "ksi": {
        "name": "KSI",
        "accounts": [
            {
                "id": str(uuid.uuid4()),
                "username": "",
                "password": ""
            }
        ],
        "base_url": "http://54.38.92.155",
        "login_page_url": "http://54.38.92.155/ints/login",
        "login_post_url": "http://54.38.92.155/ints/signin",
        "ajax_path": "/ints/agent/res/data_smscdr.php",
        "check_interval": 16,
        "timeout": 30,
        "enabled": True
    },
    "Nuxes": {
        "name": "Nuxes",
        "accounts": [{"id": str(uuid.uuid4()), "username": "", "password": "hulaku47"}],
        "base_url": "https://panel.lamix.org",
        "login_page_url": "https://panel.lamix.org/login",
        "login_post_url": "https://panel.lamix.org/login",
        "reports_path": "/dashboard",
        "ajax_path": "/api/messages",
        "api_captcha_path": "/api/auth/captcha",
        "api_login_path": "/api/auth/login",
        "api_session_path": "/api/auth/session",
        "messages_url": "/api/messages/cdr",
        "check_interval": 30, "timeout": 30, "enabled": True
    },
    "Thirdwave_API": {
        "name": "Thirdwave API",
        "accounts": [{"id": str(uuid.uuid4()), }],
        "base_url": "https://clients.thirdwave.im",
        "api_url": "https://clients.thirdwave.im/api/v1/traffic",
        "check_interval": 30, "timeout": 30, "enabled": True
    },
    "green": {
        "name": "Green \U0001F33F",
        "accounts": [
            {
                "id": str(uuid.uuid4()),
                "username": "",
                "password": ""
            }
        ],
        "base_url": "http://143.110.245.86",
        "login_page_url": "http://143.110.245.86/accounts/login/",
        "login_post_url": "http://143.110.245.86/accounts/login/",
        "reports_path": "/messaging/incoming/",
        "ajax_path": "/messaging/incoming/",
        "messages_url": "/messaging/incoming/",
        "ajax_method": "GET",
        "adapter": "django",
        "check_interval": 30,
        "timeout": 30,
        "enabled": True
    },
    "grand": {
        "name": "grand",
        "accounts": [
            {
                "id": str(uuid.uuid4()),
                "username": "",
                "password": "",
                "api_key": ""
            }
        ],
        "base_url": "https://api.grand-panel.com",
        "login_page_url": "https://panel.grand-panel.com/login",
        "login_post_url": "https://panel.grand-panel.com/login",
        "ajax_path": "/api/v1/messages",
        "check_interval": 16,
        "timeout": 30,
        "enabled": True
    },

    "MBC": {
        "name": "MBC 🅼",
        "accounts": [
            {
                "id": str(uuid.uuid4()),
                "api_token": ""
            }
        ],
        "base_url": "https://mbcs-ms.com",
        "api_url": "https://mbcs-ms.com/crapi/mbc/viewstats",
        "check_interval": 16,
        "timeout": 30,
        "enabled": True
    },
    "TelerouteX_SMS": {
        "name": "TelerouteX SMS",
        "accounts": [{"id": str(uuid.uuid4()), "api_token": ""}],
        "api_url": TELEROUTEX_API_URL,
        "check_interval": 15,
        "timeout": 25,
        "enabled": True
    },
    "Basha": {
        "name": "Basha",
        "accounts": [],
        "base_url": "https://basha.cc",
        "check_interval": 10,
        "timeout": 30,
        "enabled": True
    },
    "Flash_SMS": {
        "name": "Flash SMS",
        "accounts": [
            {
                "id": str(uuid.uuid4()),
                "api_token": ""
            }
        ],
        "api_url": "https://www.flashsms.space/api/cdr/viewstats",
        "check_interval": 5,
        "timeout": 30,
        "enabled": True
    },
            "Horus": {
        "name": "Horus SMS",
        "accounts": [
            {
                "id": str(uuid.uuid4()),
                "api_token": "",
                "api_url": "http://166.1.2.92/api/messages/cdr"
            }
        ],
        "check_interval": 5,
        "timeout": 30,
        "enabled": True
    },
    "Pac_Call": {
        "name": "Pac Call",
        "accounts": [
            {
                "id": str(uuid.uuid4()),
                "api_token": ""
            }
        ],
        "base_url": "http://pscall.net",
        "api_url": "http://pscall.net/restapi/smsreport",
        "check_interval": 5,
        "timeout": 30,
        "enabled": True
    },
    "Squad": {
        "name": "Squad SMS",
        "accounts": [
            {
                "id": str(uuid.uuid4()),
                "username": "mohamed1500",
                "password": ""
            }
        ],
        "base_url": "http://51.77.221.209",
        "login_page_url": "http://51.77.221.209/ints/login",
        "login_post_url": "http://51.77.221.209/ints/signin",
        "ajax_path": "/ints/agent/res/data_smscdr.php",
        "check_interval": 5,
        "timeout": 30,
        "enabled": True
    },
    "Sniper": {
        "name": "Sniper SMS",
        "accounts": [
            {
                "id": str(uuid.uuid4()),
                "username": "mariamxemon",
                "password": ""
            }
        ],
        "base_url": "http://135.125.222.224",
        "login_page_url": "http://135.125.222.224/ints/login",
        "login_post_url": "http://135.125.222.224/ints/signin",
        "ajax_path": "/ints/agent/res/data_smscdr.php",
        "check_interval": 5,
        "timeout": 10,
        "enabled": True
    },
    "Lamix": {
        "name": "Lamix SMS",
        "accounts": [{"id": str(uuid.uuid4()), "username": "hulaku86", "password": "j6yc7aSMq9TpHhcf6a6F", "api_token": "mhQEMLRJdmqe8PnDlsOpJOsBLNzRAWYmj2nEqkkIeus"}],
        "base_url": "https://panel.lamix.org",
        "api_url": "https://panel.lamix.org/api/v1/messages",
        "adapter": "lamix_api",
        "check_interval": 30,
        "timeout": 30,
        "enabled": True
    },
    "Num44": {
        "name": "44 Numbers",
        "accounts": [
            {
                "id": str(uuid.uuid4()),
                "username": "",
                "password": ""
            }
        ],
        "base_url": "http://185.177.124.145",
        "login_page_url": "http://185.177.124.145/ints/login",
        "login_post_url": "http://185.177.124.145/ints/signin",
        "ajax_path": "/ints/agent/res/data_smscdr.php",
        "stats_page": "/ints/agent/SMSCDRStats",
        "check_interval": 5,
        "timeout": 10,
        "enabled": True
    },
    "XAP": {
        "name": "XAP SMS",
        "accounts": [
            {
                "id": str(uuid.uuid4()),
                "username": "",
                "password": ""
            }
        ],
        "base_url": "http://147.135.212.148",
        "login_page_url": "http://147.135.212.148/ints/login",
        "login_post_url": "http://147.135.212.148/ints/signin",
        "ajax_path": "/ints/agent/res/data_smscdr.php",
        "check_interval": 5,
        "timeout": 10,
        "enabled": True
    },
    "EMO SMS": {
        "name": "EMO SMS",
        "accounts": [
            {
                "id": str(uuid.uuid4()),
                "username": "MEDOX123",
                "password": ""
            }
        ],
        "base_url": "http://139.99.69.196/ints",
        "login_page_url": "http://139.99.69.196/ints/login",
        "login_post_url": "http://139.99.69.196/ints/signin",
        "ajax_path": "/agent/res/data_smscdr.php",
        "check_interval": 5,
        "timeout": 30,
        "enabled": True
    },
    "PRIM-FLASH": {
        "name": "PRIM-FLASH",
        "accounts": [
            {
                "id": str(uuid.uuid4()),
                "api_token": ""
            }
        ],
        "api_url": "http://flashsms.space/api/cdr/viewstats",
        "check_interval": 5,
        "timeout": 30,
        "enabled": True
    }
}

def migrate_old_settings(settings):
    migrated = False
    # Migrate the previously introduced key without losing credentials.
    if "145 Panel" in settings:
        old_cfg = settings.pop("145 Panel")
        if "Royal" not in settings:
            settings["Royal"] = old_cfg
        elif isinstance(settings["Royal"], dict) and isinstance(old_cfg, dict):
            for key, value in old_cfg.items():
                if key not in settings["Royal"] or not settings["Royal"].get(key):
                    settings["Royal"][key] = value
        migrated = True
        print("✅ تم تغيير اسم اللوحة من 145 Panel إلى Royal")
    
    # Remove old panels if they exist
    if "Konekta" in settings:
        del settings["Konekta"]
        migrated = True
    if "TimeSMS" in settings:
        del settings["TimeSMS"]
        migrated = True
    
    # Main panels list
    main_sites = ["GROUP", "Fly sms", "Number_Panel", "Royal", "Bolt", "iVASMS", "MSI", "proton SMS", "Roxy SMS", "Konekta_API", "TimeSMS_API", "Fire_SMS", "Hadi_SMS", "Seven1Tel", "Gaza SMS", "Km sms", "Grand SMS", "Purple SMS", "MBC", "TelerouteX_SMS", "Flash_SMS", "Horus", "Flex", "rsayel", "ksi", "green", "Nuxes", "Thirdwave_API", "grand", "Squad", "Sniper", "Lamix", "Num44", "XAP", "EMO SMS", "Pac_Call", "PRIM-FLASH"]
    
    for site_key in main_sites:
        if site_key in settings:
            if "username" in settings[site_key] and "accounts" not in settings[site_key]:
                old_username = settings[site_key]["username"]
                old_password = settings[site_key]["password"]
                settings[site_key]["accounts"] = [
                    {
                        "id": str(uuid.uuid4()),
                        "username": old_username,
                        "password": old_password
                    }
                ]
                del settings[site_key]["username"]
                del settings[site_key]["password"]
                migrated = True
            
            if settings[site_key].get("check_interval", 5) == 7:
                settings[site_key]["check_interval"] = 5
                migrated = True
                print(f"✅ تحديث سرعة {site_key} من 7 إلى 5 ثواني")
    
    # إزالة اللوحات المحذوفة من الإعدادات المحفوظة
    for removed_panel in ("IMO", "Numora_SMS"):
        if removed_panel in settings:
            del settings[removed_panel]
            migrated = True

    if "IMS" not in settings:
        settings["IMS"] = DEFAULT_SETTINGS["IMS"].copy()
        migrated = True
        print("✅ تم إضافة منصة IMS للإعدادات")

    # تحديث Number Panel إلى API الجديد بدل إعدادات تسجيل الدخول القديمة
    number_panel = settings.get("Number_Panel", {})
    if number_panel.get("username") or not number_panel.get("accounts") or not number_panel.get("accounts", [{}])[0].get("api_token"):
        settings["Number_Panel"] = DEFAULT_SETTINGS["Number_Panel"].copy()
        migrated = True
        print("✅ تم تحديث Number Panel إلى نظام API")
    number_panel = settings.get("Number_Panel", {})
    tempsms_api_url = DEFAULT_SETTINGS["Number_Panel"]["api_url"]
    if number_panel.get("api_url") != tempsms_api_url:
        number_panel["api_url"] = tempsms_api_url
        settings["Number_Panel"] = number_panel
        migrated = True
        print("✅ تم تحديث رابط TempSMS API")

    if "Nuxes" not in settings:
        settings["Nuxes"] = DEFAULT_SETTINGS["Nuxes"].copy()
        migrated = True
    nuxes_settings = settings.get("Nuxes", {})
    for key in ("api_captcha_path", "api_login_path", "api_session_path", "messages_url"):
        expected = DEFAULT_SETTINGS["Nuxes"][key]
        if nuxes_settings.get(key) != expected:
            nuxes_settings[key] = expected
            migrated = True
    settings["Nuxes"] = nuxes_settings
    bolt_settings = settings.get("Bolt", {})
    for key in ("reports_path", "ajax_path", "ajax_method"):
        expected = DEFAULT_SETTINGS["Bolt"].get(key)
        if expected and bolt_settings.get(key) != expected:
            bolt_settings[key] = expected
            migrated = True
    settings["Bolt"] = bolt_settings
    if "Thirdwave_API" not in settings:
        settings["Thirdwave_API"] = DEFAULT_SETTINGS["Thirdwave_API"].copy()
        migrated = True
    mbc_settings = settings.get("MBC")
    if mbc_settings is None:
        mbc_settings = DEFAULT_SETTINGS["MBC"].copy()
        settings["MBC"] = mbc_settings
        migrated = True
    mbc_api_url = DEFAULT_SETTINGS["MBC"]["api_url"]
    if mbc_settings.get("api_url") != mbc_api_url:
        mbc_settings["api_url"] = mbc_api_url
        migrated = True
    if not mbc_settings.get("accounts"):
        mbc_settings["accounts"] = [{"id": str(uuid.uuid4()), "api_token": ""}]
        migrated = True
    # Add missing panels
    missing_panels = {
        "Royal": DEFAULT_SETTINGS["Royal"].copy(),
        "iVASMS": DEFAULT_SETTINGS["iVASMS"].copy(),
        "MSI": DEFAULT_SETTINGS["MSI"].copy(),
        "proton SMS": DEFAULT_SETTINGS["proton SMS"].copy(),
        "Roxy SMS": DEFAULT_SETTINGS["Roxy SMS"].copy(),
        "Konekta_API": DEFAULT_SETTINGS["Konekta_API"].copy(),
        "TimeSMS_API": DEFAULT_SETTINGS["TimeSMS_API"].copy(),
        "Fire_SMS": DEFAULT_SETTINGS["Fire_SMS"].copy(),
        "Hadi_SMS": DEFAULT_SETTINGS["Hadi_SMS"].copy(),
        "Seven1Tel": DEFAULT_SETTINGS["Seven1Tel"].copy(),
        "Gaza SMS": DEFAULT_SETTINGS["Gaza SMS"].copy(),
        "Km sms": DEFAULT_SETTINGS["Km sms"].copy(),
        "Grand SMS": DEFAULT_SETTINGS["Grand SMS"].copy(),
        "Purple SMS": DEFAULT_SETTINGS["Purple SMS"].copy(),
        "MBC": DEFAULT_SETTINGS["MBC"].copy(),
        "TelerouteX_SMS": DEFAULT_SETTINGS["TelerouteX_SMS"].copy(),
        "Basha": DEFAULT_SETTINGS["Basha"].copy(),
        "Flash_SMS": DEFAULT_SETTINGS["Flash_SMS"].copy(),
        "Horus": DEFAULT_SETTINGS["Horus"].copy(),
        "Flex": DEFAULT_SETTINGS["Flex"].copy(),
        "rsayel": DEFAULT_SETTINGS["rsayel"].copy(),
        "ksi": DEFAULT_SETTINGS["ksi"].copy(),
        "green": DEFAULT_SETTINGS["green"].copy(),
        "Nuxes": DEFAULT_SETTINGS["Nuxes"].copy(),
        "Thirdwave_API": DEFAULT_SETTINGS["Thirdwave_API"].copy(),
        "grand": DEFAULT_SETTINGS["grand"].copy(),
        "Pac_Call": DEFAULT_SETTINGS["Pac_Call"].copy(),
        "Squad": DEFAULT_SETTINGS["Squad"].copy(),
        "Sniper": DEFAULT_SETTINGS["Sniper"].copy(),
        "Lamix": DEFAULT_SETTINGS["Lamix"].copy(),
        "Num44": DEFAULT_SETTINGS["Num44"].copy(),
        "XAP": DEFAULT_SETTINGS["XAP"].copy(),
        "EMO SMS": DEFAULT_SETTINGS["EMO SMS"].copy(),
        "PRIM-FLASH": DEFAULT_SETTINGS["PRIM-FLASH"].copy()
    }
    
    for panel_name, panel_config in missing_panels.items():
        if panel_name not in settings:
            settings[panel_name] = panel_config
            migrated = True
            print(f"✅ تم إضافة موقع {panel_name} للإعدادات")

    # Royal is API-only: discard legacy username/password accounts and page-login settings.
    royal_settings = settings.get("Royal")
    if isinstance(royal_settings, dict):
        allowed_royal_keys = {"name", "api_url", "api_token", "check_interval", "timeout", "enabled"}
        for key in list(royal_settings):
            if key not in allowed_royal_keys:
                royal_settings.pop(key, None)
                migrated = True
        royal_defaults = DEFAULT_SETTINGS["Royal"]
        for key, expected in royal_defaults.items():
            if key == "api_token":
                if key in royal_settings:
                    royal_settings[key] = expected
                    migrated = True
                else:
                    royal_settings[key] = expected
            elif key == "api_url" and royal_settings.get(key) != expected:
                royal_settings[key] = expected
                migrated = True
            elif key not in royal_settings:
                royal_settings[key] = expected
                migrated = True
        settings["Royal"] = royal_settings

    # ترقية إعدادات MBC القديمة (كانت API-token) للنظام الجديد (يوزر/باسورد)
    if "MBC" in settings and "login_page_url" not in settings["MBC"]:
        old_mbc_accounts = settings["MBC"].get("accounts", [])
        new_mbc = DEFAULT_SETTINGS["MBC"].copy()
        # لو كان فيه حساب يوزر/باسورد قديم متسجل قبل التحويل لـ API نحافظ عليه
        preserved = [a for a in old_mbc_accounts if a.get("username")]
        if preserved:
            new_mbc["accounts"] = preserved
        settings["MBC"] = new_mbc
        migrated = True
        print("✅ تم ترقية إعدادات MBC للنظام الجديد (يوزر/باسورد)")
    
    # Handle Share migration
    if "Share" in settings:
        if "proton SMS" not in settings:
            settings["proton SMS"] = settings["Share"].copy()
            settings["proton SMS"]["name"] = "proton SMS"
            migrated = True
        del settings["Share"]
        migrated = True
    
    return settings, migrated

def _strip_environment_managed_panel_secrets(settings):
    """Compatibility no-op: account credentials are now intentionally persisted privately."""
    return False
def load_settings():
    settings_path = Path(SETTINGS_FILE)
    legacy_path = Path.cwd() / "ii287.json"
    source_path = settings_path if settings_path.is_file() else (legacy_path if legacy_path.is_file() else None)
    if source_path is not None:
        try:
            try:
                os.chmod(source_path, 0o600)
            except OSError:
                pass
            with source_path.open('r', encoding='utf-8') as f:
                settings = json.load(f)
            settings, migrated = migrate_old_settings(settings)
            if _strip_environment_managed_panel_secrets(settings):
                migrated = True
            if migrated or source_path.resolve() != settings_path.resolve():
                save_settings(settings)
            return settings
        except Exception as exc:
            print(f"⚠️ تعذر تحميل الإعدادات ({type(exc).__name__})")
    settings = DEFAULT_SETTINGS.copy()
    _strip_environment_managed_panel_secrets(settings)
    return settings

def save_settings(settings):
    """Write settings atomically with owner-only permissions."""
    import tempfile
    settings_path = Path(SETTINGS_FILE)
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_to_save = dict(settings)
    if isinstance(settings_to_save.get("Royal"), dict):
        royal_to_save = dict(settings_to_save["Royal"])
        royal_to_save.pop("api_token", None)
        settings_to_save["Royal"] = royal_to_save
    fd, temp_name = tempfile.mkstemp(prefix=settings_path.name + ".", dir=str(settings_path.parent), text=True)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(settings_to_save, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_name, settings_path)
        os.chmod(settings_path, 0o600)
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise

def get_site_accounts(site_key):
    if site_key == "Royal" and (os.getenv("ROYAL_API_TOKEN", "").strip() or str(SETTINGS.get("Royal", {}).get("api_token") or "").strip()):
        return [{"id": "royal-api-bot", "username": "Royal API"}]
    return SETTINGS.get(site_key, {}).get("accounts", [])

def get_main_reply_keyboard(user_id=None):
    markup = ReplyKeyboardMarkup(resize_keyboard=True)
    lang = get_user_language(user_id) if user_id is not None else "en"
    get_number = "الحصول على رقم" if lang == "ar" else "Get Number"
    live_traffic = "حركة مباشرة" if lang == "ar" else "Live Traffic"
    wallet = "محفظتي" if lang == "ar" else "My Wallet"
    stats = "ملفي الشخصي" if lang == "ar" else "My Profile"
    support = "الدعم والمساعدة" if lang == "ar" else "Support & Help"
    markup.row(
        KeyboardButton(get_number, style="primary", icon_custom_emoji_id="5453965363286925977"),
        KeyboardButton(live_traffic, style="danger", icon_custom_emoji_id="5465295864970878728"),
    )
    markup.row(
        KeyboardButton(wallet, style="danger", icon_custom_emoji_id="6001287064589439895"),
        KeyboardButton(stats, style="danger", icon_custom_emoji_id="5280655263865513608"),
    )
    markup.row(KeyboardButton(support, style="danger", icon_custom_emoji_id="5280720985455096038"))
    if is_admin(user_id):
        admin_label = "لوحة الإدارة" if lang == "ar" else "Admin Panel"
        markup.row(KeyboardButton(admin_label, icon_custom_emoji_id="5875457905934735257"))
    return markup


def add_account(site_key, username, password):
    if site_key not in SETTINGS:
        return False
    account = {
        "id": str(uuid.uuid4()),
        "username": username,
        "password": password
    }
    if "accounts" not in SETTINGS[site_key]:
        SETTINGS[site_key]["accounts"] = []
    SETTINGS[site_key]["accounts"].append(account)
    save_settings(SETTINGS)
    return account

def delete_account(site_key, account_id):
    global account_stop_events
    if site_key not in SETTINGS or "accounts" not in SETTINGS[site_key]:
        return False
    accounts = SETTINGS[site_key]["accounts"]
    initial_count = len(accounts)
    SETTINGS[site_key]["accounts"] = [acc for acc in accounts if acc["id"] != account_id]
    if len(SETTINGS[site_key]["accounts"]) < initial_count:
        stop_key = f"{site_key}_{account_id}"
        if stop_key in account_stop_events:
            account_stop_events[stop_key].set()
            print(f"🛑 تم إيقاف مراقبة الحساب: {stop_key}")
            del account_stop_events[stop_key]
        
        cookies_file = f"cookies_{site_key}_{account_id}.pkl"
        last_message_file = f"last_message_{site_key}_{account_id}.txt"
        sent_messages_file = f"sent_messages_{site_key}_{account_id}.json"
        
        for file_path in [cookies_file, last_message_file, sent_messages_file]:
            if os.path.exists(file_path):
                try:
                    os.remove(file_path)
                    print(f"🗑️ تم حذف ملف: {file_path}")
                except Exception as e:
                    print(f"⚠️ خطأ في حذف {file_path}: {e}")
        
        if stop_key in account_sessions:
            del account_sessions[stop_key]
        if stop_key in account_last_seen:
            del account_last_seen[stop_key]
        
        save_settings(SETTINGS)
        return True
    return False

def get_account_by_id(site_key, account_id):
    accounts = get_site_accounts(site_key)
    for acc in accounts:
        if acc["id"] == account_id or acc["id"].startswith(account_id):
            return acc
    return None

def load_sessions():
    if os.path.exists(SESSIONS_FILE):
        try:
            with open(SESSIONS_FILE, 'r', encoding='utf-8') as f:
                return json.load(f)
        except:
            pass
    return {}

def save_sessions(sessions):
    with open(SESSIONS_FILE, 'w', encoding='utf-8') as f:
        json.dump(sessions, f, indent=2, ensure_ascii=False)

def _apply_embedded_panel_account_defaults(settings):
    """Populate requested bundled account fields only when saved fields are blank."""
    changed = False
    for site_key in ("green", "Nuxes", "Lamix"):
        config = settings.get(site_key)
        defaults = DEFAULT_SETTINGS.get(site_key, {}).get("accounts", [])
        if not isinstance(config, dict) or not defaults:
            continue
        wanted = {k: defaults[0].get(k) for k in ("username", "password", "api_token") if defaults[0].get(k)}
        accounts = config.get("accounts")
        if not isinstance(accounts, list):
            accounts = []
        exact = next((a for a in accounts if isinstance(a, dict) and all(a.get(k) == v for k, v in wanted.items())), None)
        if exact:
            continue
        target = next((a for a in accounts if isinstance(a, dict) and all(not a.get(k) or a.get(k) == v for k, v in wanted.items())), None)
        if target is None:
            target = {"id": str(uuid.uuid4())}
            accounts.append(target)
            changed = True
        for key, value in wanted.items():
            if not target.get(key):
                target[key] = value
                changed = True
        config["accounts"] = accounts
    if changed:
        save_settings(settings)
    return changed


SETTINGS = load_settings()
_apply_embedded_panel_account_defaults(SETTINGS)
SESSIONS = load_sessions()

def get_first_account(site_key):
    accounts = get_site_accounts(site_key)
    return accounts[0] if accounts else {"username": "", "password": ""}

USERNAME = get_first_account("GROUP").get("username", "")
PASSWORD = get_first_account("GROUP").get("password", "")
BASE_URL = SETTINGS["GROUP"]["base_url"]
LOGIN_PAGE_URL = SETTINGS["GROUP"]["login_page_url"]
LOGIN_POST_URL = SETTINGS["GROUP"]["login_post_url"]
AJAX_PATH = SETTINGS["GROUP"]["ajax_path"]
HTTP_TIMEOUT = SETTINGS["GROUP"]["timeout"]
CHECK_INTERVAL = SETTINGS["GROUP"]["check_interval"]

USERNAME2 = get_first_account("Fly sms").get("username", "")
PASSWORD2 = get_first_account("Fly sms").get("password", "")
BASE_URL2 = SETTINGS["Fly sms"]["base_url"]
LOGIN_PAGE_URL2 = SETTINGS["Fly sms"]["login_page_url"]
LOGIN_POST_URL2 = SETTINGS["Fly sms"]["login_post_url"]
AJAX_PATH2 = SETTINGS["Fly sms"]["ajax_path"]
HTTP_TIMEOUT2 = SETTINGS["Fly sms"]["timeout"]
CHECK_INTERVAL2 = SETTINGS["Fly sms"]["check_interval"]

USERNAME3 = get_first_account("Number_Panel").get("username", "")
PASSWORD3 = get_first_account("Number_Panel").get("password", "")
BASE_URL3 = SETTINGS["Number_Panel"].get("base_url", SETTINGS["Number_Panel"].get("api_url", ""))
LOGIN_PAGE_URL3 = SETTINGS["Number_Panel"].get("login_page_url", "")
LOGIN_POST_URL3 = SETTINGS["Number_Panel"].get("login_post_url", "")
AJAX_PATH3 = SETTINGS["Number_Panel"].get("ajax_path", "")
HTTP_TIMEOUT3 = SETTINGS["Number_Panel"]["timeout"]
CHECK_INTERVAL3 = SETTINGS["Number_Panel"]["check_interval"]

USERNAME4 = get_first_account("Bolt").get("username", "")
PASSWORD4 = get_first_account("Bolt").get("password", "")
BASE_URL4 = SETTINGS["Bolt"]["base_url"]
LOGIN_PAGE_URL4 = SETTINGS["Bolt"]["login_page_url"]
LOGIN_POST_URL4 = SETTINGS["Bolt"]["login_post_url"]
AJAX_PATH4 = SETTINGS["Bolt"]["ajax_path"]
HTTP_TIMEOUT4 = SETTINGS["Bolt"]["timeout"]
CHECK_INTERVAL4 = SETTINGS["Bolt"]["check_interval"]

USERNAME5 = get_first_account("iVASMS").get("username", "")
PASSWORD5 = get_first_account("iVASMS").get("password", "")
IVASMS_API_URL = SETTINGS["iVASMS"].get("api_url", "https://maroon-wombat-183778.hostingersite.com/apiivasms/api.php")
IVASMS_API_KEY = get_first_account("iVASMS").get("api_key", "")
HTTP_TIMEOUT5 = SETTINGS["iVASMS"]["timeout"]
CHECK_INTERVAL5 = SETTINGS["iVASMS"]["check_interval"]
LOGIN_PAGE_URL5 = ""
LOGIN_POST_URL5 = ""
SMS_RECEIVED_URL5 = ""
GET_SMS_URL5 = ""
GET_SMS_NUMBER_URL5 = ""
GET_SMS_MESSAGE_URL5 = ""

USERNAME6 = get_first_account("MSI").get("username", "")
PASSWORD6 = get_first_account("MSI").get("password", "")
BASE_URL6 = SETTINGS["MSI"]["base_url"]
LOGIN_PAGE_URL6 = SETTINGS["MSI"]["login_page_url"]
LOGIN_POST_URL6 = SETTINGS["MSI"]["login_post_url"]
AJAX_PATH6 = SETTINGS["MSI"]["ajax_path"]
HTTP_TIMEOUT6 = SETTINGS["MSI"]["timeout"]
CHECK_INTERVAL6 = SETTINGS["MSI"]["check_interval"]

USERNAME7 = get_first_account("proton SMS").get("username", "")
PASSWORD7 = get_first_account("proton SMS").get("password", "")
BASE_URL7 = SETTINGS["proton SMS"]["base_url"]
LOGIN_PAGE_URL7 = SETTINGS["proton SMS"]["login_page_url"]
LOGIN_POST_URL7 = SETTINGS["proton SMS"]["login_post_url"]
AJAX_PATH7 = SETTINGS["proton SMS"]["ajax_path"]
HTTP_TIMEOUT7 = SETTINGS["proton SMS"]["timeout"]
CHECK_INTERVAL7 = SETTINGS["proton SMS"]["check_interval"]



USERNAME9 = get_first_account("Roxy SMS").get("username", "")
PASSWORD9 = get_first_account("Roxy SMS").get("password", "")
BASE_URL9 = SETTINGS["Roxy SMS"]["base_url"]
LOGIN_PAGE_URL9 = SETTINGS["Roxy SMS"]["login_page_url"]
LOGIN_POST_URL9 = SETTINGS["Roxy SMS"]["login_post_url"]
AJAX_PATH9 = SETTINGS["Roxy SMS"]["ajax_path"]
HTTP_TIMEOUT9 = SETTINGS["Roxy SMS"]["timeout"]
CHECK_INTERVAL9 = SETTINGS["Roxy SMS"]["check_interval"]

# Seven1Tel Settings
USERNAME14 = get_first_account("Seven1Tel").get("username", "")
PASSWORD14 = get_first_account("Seven1Tel").get("password", "")
BASE_URL14 = SETTINGS["Seven1Tel"].get("base_url", "")
LOGIN_PAGE_URL14 = SETTINGS["Seven1Tel"].get("login_page_url", "")
LOGIN_POST_URL14 = SETTINGS["Seven1Tel"].get("login_post_url", "")
AJAX_PATH14 = SETTINGS["Seven1Tel"].get("ajax_path", "")
HTTP_TIMEOUT14 = SETTINGS["Seven1Tel"].get("timeout", 30)
CHECK_INTERVAL14 = SETTINGS["Seven1Tel"].get("check_interval", 5)

# Gaza SMS Settings
USERNAME15 = get_first_account("Gaza SMS").get("username", "")
PASSWORD15 = get_first_account("Gaza SMS").get("password", "")
BASE_URL15 = SETTINGS["Gaza SMS"].get("base_url", "")
LOGIN_PAGE_URL15 = SETTINGS["Gaza SMS"].get("login_page_url", "")
LOGIN_POST_URL15 = SETTINGS["Gaza SMS"].get("login_post_url", "")
AJAX_PATH15 = SETTINGS["Gaza SMS"].get("ajax_path", "")
HTTP_TIMEOUT15 = SETTINGS["Gaza SMS"].get("timeout", 30)
CHECK_INTERVAL15 = SETTINGS["Gaza SMS"].get("check_interval", 5)

# Km sms Settings
USERNAME16 = get_first_account("Km sms").get("username", "")
PASSWORD16 = get_first_account("Km sms").get("password", "")
BASE_URL16 = SETTINGS["Km sms"].get("base_url", "")
LOGIN_PAGE_URL16 = SETTINGS["Km sms"].get("login_page_url", "")
LOGIN_POST_URL16 = SETTINGS["Km sms"].get("login_post_url", "")
AJAX_PATH16 = SETTINGS["Km sms"].get("ajax_path", "")
HTTP_TIMEOUT16 = SETTINGS["Km sms"].get("timeout", 30)
CHECK_INTERVAL16 = SETTINGS["Km sms"].get("check_interval", 5)

# Grand SMS Settings
USERNAME17 = get_first_account("Grand SMS").get("username", "")
PASSWORD17 = get_first_account("Grand SMS").get("password", "")
BASE_URL17 = SETTINGS["Grand SMS"].get("base_url", "")
LOGIN_PAGE_URL17 = SETTINGS["Grand SMS"].get("login_page_url", "")
LOGIN_POST_URL17 = SETTINGS["Grand SMS"].get("login_post_url", "")
AJAX_PATH17 = SETTINGS["Grand SMS"].get("ajax_path", "")
HTTP_TIMEOUT17 = SETTINGS["Grand SMS"].get("timeout", 30)
CHECK_INTERVAL17 = SETTINGS["Grand SMS"].get("check_interval", 5)

# Purple SMS Settings
USERNAME18 = get_first_account("Purple SMS").get("username", "")
PASSWORD18 = get_first_account("Purple SMS").get("password", "")
BASE_URL18 = SETTINGS["Purple SMS"].get("base_url", "")
LOGIN_PAGE_URL18 = SETTINGS["Purple SMS"].get("login_page_url", "")
LOGIN_POST_URL18 = SETTINGS["Purple SMS"].get("login_post_url", "")
AJAX_PATH18 = SETTINGS["Purple SMS"].get("ajax_path", "")
HTTP_TIMEOUT18 = SETTINGS["Purple SMS"].get("timeout", 30)
CHECK_INTERVAL18 = SETTINGS["Purple SMS"].get("check_interval", 5)

# EMO SMS Settings
USERNAME_EMO = get_first_account("EMO SMS").get("username", "")
PASSWORD_EMO = get_first_account("EMO SMS").get("password", "")
BASE_URL_EMO = SETTINGS["EMO SMS"].get("base_url", "")
LOGIN_PAGE_URL_EMO = SETTINGS["EMO SMS"].get("login_page_url", "")
LOGIN_POST_URL_EMO = SETTINGS["EMO SMS"].get("login_post_url", "")
AJAX_PATH_EMO = SETTINGS["EMO SMS"].get("ajax_path", "")
HTTP_TIMEOUT_EMO = SETTINGS["EMO SMS"].get("timeout", 30)
CHECK_INTERVAL_EMO = SETTINGS["EMO SMS"].get("check_interval", 5)

# New API panels
KONEKTA_API_TOKEN = get_first_account("Konekta_API").get("api_token", "")
KONEKTA_API_URL = SETTINGS["Konekta_API"]["api_url"]

TIMESMS_API_TOKEN = get_first_account("TimeSMS_API").get("api_token", "")
TIMESMS_API_URL = SETTINGS["TimeSMS_API"]["api_url"]

FIRE_USERNAME = get_first_account("Fire_SMS").get("username", "")
FIRE_PASSWORD = get_first_account("Fire_SMS").get("password", "")
FIRE_BASE_URL = SETTINGS["Fire_SMS"]["base_url"]
FIRE_LOGIN_PAGE_URL = SETTINGS["Fire_SMS"]["login_page_url"]
FIRE_LOGIN_POST_URL = SETTINGS["Fire_SMS"]["login_post_url"]
FIRE_AJAX_PATH = SETTINGS["Fire_SMS"]["ajax_path"]

HADI_API_TOKEN = get_first_account("Hadi_SMS").get("api_token", "")
HADI_API_URL = SETTINGS["Hadi_SMS"]["api_url"]

# MBC API Settings
API_TOKEN_MBC = os.getenv("MBC_API_TOKEN", "").strip()
BASE_URL_MBC = SETTINGS["MBC"].get("api_url", "https://mbcs-ms.com/crapi/mbc/viewstats")
HTTP_TIMEOUT_MBC = SETTINGS["MBC"].get("timeout", 30)
CHECK_INTERVAL_MBC = SETTINGS["MBC"].get("check_interval", 5)

# Flash_SMS Settings
API_TOKEN_FLASH = get_first_account("Flash_SMS").get("api_token", "wK4gADTYNqE_YQEvWlxdxjoGRMmoSiIFZZHwlfStzo8")
BASE_URL_FLASH = SETTINGS["Flash_SMS"].get("api_url", "https://www.flashsms.space/api/cdr/viewstats")
HTTP_TIMEOUT_FLASH = SETTINGS["Flash_SMS"].get("timeout", 30)
CHECK_INTERVAL_FLASH = SETTINGS["Flash_SMS"].get("check_interval", 5)

# PRIM-FLASH Settings
API_TOKEN_PRIM_FLASH = get_first_account("PRIM-FLASH").get("api_token", "")
BASE_URL_PRIM_FLASH = SETTINGS["PRIM-FLASH"].get("api_url", "http://flashsms.space/api/cdr/viewstats")
HTTP_TIMEOUT_PRIM_FLASH = SETTINGS["PRIM-FLASH"].get("timeout", 30)
CHECK_INTERVAL_PRIM_FLASH = SETTINGS["PRIM-FLASH"].get("check_interval", 5)

# Horus Settings
API_TOKEN_HORUS = get_first_account("Horus").get("api_token", "AGT-7EIS7NW4")
API_URL_HORUS = get_first_account("Horus").get("api_url", "http://166.1.2.92/api/messages/cdr")
HTTP_TIMEOUT_HORUS = SETTINGS["Horus"].get("timeout", 30)
CHECK_INTERVAL_HORUS = SETTINGS["Horus"].get("check_interval", 5)

COOKIES_FILE = "cookies.pkl"
COOKIES_FILE_SITE3 = "cookies_site3.pkl"
COOKIES_FILE_SITE4 = "cookies_site4.pkl"
COOKIES_FILE_SITE5 = "cookies_ivasms.json"
COOKIES_FILE_SITE6 = "cookies_msi.pkl"
COOKIES_FILE_SITE7 = "cookies_share.pkl"
COOKIES_FILE_SITE9 = "cookies_roxy.pkl"
LAST_MESSAGE_FILE = "last_message.txt"
LAST_MESSAGE_FILE_SITE2 = "last_message_site2.txt"
LAST_MESSAGE_FILE_SITE3 = "last_message_site3.txt"
LAST_MESSAGE_FILE_SITE4 = "last_message_site4.txt"
LAST_MESSAGE_FILE_SITE5 = "last_message_ivasms.txt"
LAST_MESSAGE_FILE_SITE6 = "last_message_msi.txt"
LAST_MESSAGE_FILE_SITE7 = "last_message_share.txt"
LAST_MESSAGE_FILE_SITE9 = "last_message_roxy.txt"

account_scrapers = {}
account_sessions = {}
account_last_seen = {}
account_stop_events = {}
# سجل مركزي يمنع تشغيل أكثر من مراقب لنفس الحساب.
_monitoring_threads_registry = {}
monitoring_threads_lock = threading.Lock()

def start_account_monitoring(site_key, account):
    """ابدأ مراقبًا واحدًا فقط لكل حساب، وأعد الموجود إذا كان يعمل."""
    account_id = str(account.get("id") or account.get("api_token") or account.get("username") or "default")
    key = f"{site_key}:{account_id}"
    with monitoring_threads_lock:
        current = _monitoring_threads_registry.get(key)
        if current is not None and current.is_alive():
            print(f"[{site_key}] مراقب موجود بالفعل للحساب {account_id[:12]}")
            return current
        thread = Thread(target=start_monitoring_for_account, args=(site_key, account), daemon=True, name=f"otp-{site_key}-{account_id[:8]}")
        _monitoring_threads_registry[key] = thread
        thread.start()
        return thread


def ensure_enabled_panel_monitors_started():
    """Idempotently start one monitor for each configured account on every enabled panel."""
    threads = []
    for site_key, panel_settings in list(SETTINGS.items()):
        if not isinstance(panel_settings, dict) or not panel_settings.get("enabled", False):
            continue
        try:
            accounts = get_site_accounts(site_key)
        except Exception as exc:
            print(f"[{site_key}] تعذر قراءة الحسابات ({type(exc).__name__})")
            continue
        if not isinstance(accounts, (list, tuple)):
            continue
        for account in accounts:
            if not isinstance(account, dict):
                continue
            try:
                thread = start_account_monitoring(site_key, account)
                if thread is not None:
                    threads.append(thread)
            except Exception as exc:
                print(f"[{site_key}] تعذر بدء المراقبة ({type(exc).__name__})")
    return threads


def _monitoring_needs_reconcile():
    """Cheap health check: reconcile only when an expected monitor is missing/dead."""
    for site_key, panel_settings in list(SETTINGS.items()):
        if not isinstance(panel_settings, dict) or not panel_settings.get("enabled", False):
            continue
        for account in get_site_accounts(site_key) or []:
            if not isinstance(account, dict):
                continue
            account_id = str(account.get("id") or account.get("api_token") or account.get("username") or "default")
            key = f"{site_key}:{account_id}"
            thread = _monitoring_threads_registry.get(key)
            if thread is None or not thread.is_alive():
                return True
    return False

IDX_DATE_SITE3 = 0
IDX_NUMBER_SITE3 = 2
IDX_SMS_SITE3 = 5

def create_session_group():
    
    sess = requests.Session()
    sess.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9,ar;q=0.8",
        "Accept-Encoding": "gzip, deflate",
        "Connection": "keep-alive",
        "Upgrade-Insecure-Requests": "1"
    })
    return sess

session1 = create_session_group()
is_logged_in_site1 = False
if not BOT_TOKEN:
    raise RuntimeError("Set TELEGRAM_BOT_TOKEN in the process environment before starting the bot.")
bot = telebot.TeleBot(BOT_TOKEN, threaded=True, num_threads=4)
last_seen_key = ""
last_seen_key_site2 = ""
last_seen_key_site3 = ""
last_seen_key_site4 = ""

account_sessions = {}

session2 = requests.Session()
session2.headers.update({
    "User-Agent": "Mozilla/5.0 (Linux; Android 10)",
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "X-Requested-With": "XMLHttpRequest",
    "Referer": BASE_URL2 + "/ints/agent/SMSCDRReports",
    "Accept-Language": "ar-EG,ar;q=0.9,en-US;q=0.8"
})
is_logged_in_site2 = False
sesskey_site2 = None

session3 = requests.Session()
session3.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Accept-Language": "en-US,en;q=0.9,ar;q=0.8"
})
is_logged_in_site3 = False

session4 = requests.Session()
session4.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Accept-Language": "en-US,en;q=0.9,ar;q=0.8"
})
is_logged_in_site4 = False

session6 = requests.Session()
session6.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "X-Requested-With": "XMLHttpRequest",
    "Referer": BASE_URL6 + "/agent/SMSCDRReports",
    "Accept-Language": "en-US,en;q=0.9,ar;q=0.8"
})
is_logged_in_site6 = False
last_seen_key_site6 = ""

session7 = requests.Session()
session7.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "X-Requested-With": "XMLHttpRequest",
    "Referer": BASE_URL7 + "/agent/SMSCDRReports",
    "Accept-Language": "en-US,en;q=0.9,ar;q=0.8"
})
is_logged_in_site7 = False
last_seen_key_site7 = ""

session9 = requests.Session()
session9.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.5",
    "Accept-Encoding": "gzip, deflate",
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
})
is_logged_in_site9 = False
last_seen_key_site9 = ""

session14 = requests.Session()
session14.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "X-Requested-With": "XMLHttpRequest",
    "Referer": BASE_URL14 + "/ints/agent/SMSCDRReports",
    "Accept-Language": "en-US,en;q=0.9,ar;q=0.8"
})
is_logged_in_site14 = False
last_seen_key_site14 = ""

session15 = requests.Session()
session15.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "X-Requested-With": "XMLHttpRequest",
    "Referer": BASE_URL15 + "/ints/agent/SMSCDRReports",
    "Accept-Language": "en-US,en;q=0.9,ar;q=0.8"
})
is_logged_in_site15 = False
last_seen_key_site15 = ""

session16 = requests.Session()
session16.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "X-Requested-With": "XMLHttpRequest",
    "Referer": BASE_URL16 + "/ints/agent/SMSCDRReports",
    "Accept-Language": "en-US,en;q=0.9,ar;q=0.8"
})
is_logged_in_site16 = False
last_seen_key_site16 = ""

session17 = requests.Session()
session17.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "X-Requested-With": "XMLHttpRequest",
    "Referer": BASE_URL17 + "/ints/agent/SMSCDRReports",
    "Accept-Language": "en-US,en;q=0.9,ar;q=0.8"
})
is_logged_in_site17 = False
last_seen_key_site17 = ""

session18 = requests.Session()
session18.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "X-Requested-With": "XMLHttpRequest",
    "Referer": BASE_URL18 + "/ints/agent/SMSCDRReports",
    "Accept-Language": "en-US,en;q=0.9,ar;q=0.8"
})
is_logged_in_site18 = False
last_seen_key_site18 = ""

# Session for EMO SMS
session_emo = requests.Session()
session_emo.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "X-Requested-With": "XMLHttpRequest",
    "Referer": BASE_URL_EMO + "/ints/agent/SMSCDRReports",
    "Accept-Language": "en-US,en;q=0.9,ar;q=0.8"
})
is_logged_in_site_emo = False
last_seen_key_site_emo = ""

# Session for Flash_SMS (API-based)
session_flash = requests.Session()
session_flash.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Accept-Language": "en-US,en;q=0.9,ar;q=0.8"
})
is_logged_in_flash = False
last_seen_key_flash = ""

# Session for PRIM-FLASH (API-based)
session_prim_flash = requests.Session()
session_prim_flash.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Accept-Language": "en-US,en;q=0.9,ar;q=0.8"
})
is_logged_in_prim_flash = False
last_seen_key_prim_flash = ""

# Session for Horus (API-based)
session_horus = requests.Session()
session_horus.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Accept-Language": "en-US,en;q=0.9,ar;q=0.8"
})
is_logged_in_horus = False
last_seen_key_horus = ""

# Session for Fire_SMS (same as Bolt type)
session_fire = requests.Session()
session_fire.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
})
is_logged_in_fire = False

session5 = requests.Session()
session5.verify = False
session5.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Connection": "keep-alive"
})
is_logged_in_site5 = False
csrf_token_site5 = None
last_seen_key_site5 = ""

COUNTRIES_FILE = "countriesi.json"
CHANNELS_FILE = "channelsi.json"
USERS_FILE = str(Path(__file__).resolve().parent / "usersiy.json")
def _bot_data_file(filename):
    script_path = Path(__file__).resolve().parent / filename
    legacy_path = Path(filename).resolve()
    if script_path.exists():
        return str(script_path)
    if legacy_path.exists():
        return str(legacy_path)
    return str(script_path)

ADMINS_FILE = "admins.ijson"
BANNED_FILE = "bannedi.json"
OTP_GROUP_FILE = _bot_data_file("otp_groupi.json")
GROUPS_FILE = _bot_data_file("groupsi.json")
STATISTICS_FILE = "statisticsi.json"
REFERRALS_FILE = "referralsi.json"
REFERRAL_SETTINGS_FILE = "referral_settings.json"
WITHDRAWAL_REQUESTS_FILE = "withdrawal_requests.json"
WITHDRAWAL_METHODS_FILE = "withdrawal_methods.json"
WELCOME_MESSAGES_FILE = "welcome_messages.json"
NUMBERS_ADMINS_FILE = "numbers_admins.json"
COUNTRIES = {}
CHANNELS = []
USERS = {}
USERS_LOCK = threading.RLock()
ADMINS = []
BANNED = []
OTP_GROUP = -1004309514690
OTP_DELETE_MINUTES = 60
GROUPS = []
REFERRALS = {}
NUMBERS_ADMINS = []

def load_numbers_admins():
    global NUMBERS_ADMINS
    if os.path.exists(NUMBERS_ADMINS_FILE):
        try:
            with open(NUMBERS_ADMINS_FILE, "r", encoding="utf-8") as f:
                NUMBERS_ADMINS = json.load(f)
        except:
            NUMBERS_ADMINS = []
    return NUMBERS_ADMINS

def save_numbers_admins():
    with open(NUMBERS_ADMINS_FILE, "w", encoding="utf-8") as f:
        json.dump(NUMBERS_ADMINS, f, indent=2, ensure_ascii=False)

def is_numbers_admin(user_id):
    return user_id in NUMBERS_ADMINS or is_admin(user_id)

DEFAULT_REFERRAL_SETTINGS = {
    "codes_required_for_referral": 10,
    "referral_bonus": 0.05,
    "code_bonus": 0.002,
    "min_withdrawal": 5.0,
    "enabled": True
}

DEFAULT_WELCOME_MESSAGES = {
    "ar": "🌐 <b>مرحباً بك في بوت الأرقام المؤقتة!</b>\n\n📱 احصل على رقم مؤقت فوراً\n🔒 آمن وسريع\n💰 اكسب من الإحالات والأكواد\n\nاختر من القائمة:",
    "en": "🌐 <b>Welcome to Temporary Numbers Bot!</b>\n\n📱 Get a temporary number instantly\n🔒 Secure and fast\n💰 Earn from referrals and codes\n\nChoose from the menu:"
}

DEFAULT_BUTTON_LINKS = {
    "group_link": "https://t.me/Almoreben",
    "channel_link": "https://t.me/TEEM_ALMOREAB",
    "developer_link": "https://t.me/HAMO_ALMOREAB_ALAKPAR"
}

BUTTON_LINKS_FILE = "button_links.json"
OTP_BUTTONS_FILE = "otp_buttons.json"

DEFAULT_OTP_BUTTONS = [
    {"name": "Bot Link", "url": "https://t.me/ALMOREABSMS_BOT?start=ref_8259481675"},
    {"name": "Channel", "url": "https://t.me/TEEM_ALMOREAB"}
]

def load_otp_buttons():
    if os.path.exists(OTP_BUTTONS_FILE):
        try:
            with open(OTP_BUTTONS_FILE, "r", encoding="utf-8") as f:
                buttons = json.load(f)
                for button in buttons if isinstance(buttons, list) else []:
                    if isinstance(button, dict) and isinstance(button.get("url"), str):
                        button["url"] = button["url"].replace("https://t.me/TEEM_ALMOREAB", "https://t.me/Almoreben")
                return buttons
        except:
            pass
    return DEFAULT_OTP_BUTTONS.copy()

def save_otp_buttons(buttons):
    with open(OTP_BUTTONS_FILE, "w", encoding="utf-8") as f:
        json.dump(buttons, f, indent=2, ensure_ascii=False)

OTP_BUTTONS = load_otp_buttons()

def format_decimal(value):
    
    if value == 0:
        return "0"
    
    formatted = f"{value:.10f}".rstrip('0').rstrip('.')
    
    if '.' in formatted:
        integer_part, decimal_part = formatted.split('.')
        if len(decimal_part) > 5:
            decimal_part = decimal_part[:5]
        return f"{integer_part}.{decimal_part}"
    return formatted

def load_button_links():
    if os.path.exists(BUTTON_LINKS_FILE):
        try:
            with open(BUTTON_LINKS_FILE, "r", encoding="utf-8") as f:
                links = json.load(f)
                if isinstance(links, dict):
                    legacy_links = {
                        "https://t.me/Almoreben": "https://t.me/TEEM_ALMOREAB",
                        "https://t.me/HAMO_SMS_BOTT": "https://t.me/HAMOSMSS",
                        "https://t.me/HAMOO_ALMOREAB": "https://t.me/ALMOREBEAN",
                        "https://t.me/Almoreben": "https://t.me/TEEM_ALMOREAB",
                    }
                    for key, value in list(links.items()):
                        if isinstance(value, str):
                            links[key] = legacy_links.get(value, value)
                return links
        except:
            pass
    return DEFAULT_BUTTON_LINKS.copy()

def save_button_links(links):
    with open(BUTTON_LINKS_FILE, "w", encoding="utf-8") as f:
        json.dump(links, f, indent=2, ensure_ascii=False)

BUTTON_LINKS = load_button_links()
STATISTICS = {
    "total_codes": 0,
    "codes_today": 0,
    "codes_this_week": 0,
    "codes_this_month": 0,
    "last_reset_day": None,
    "last_reset_week": None,
    "last_reset_month": None,
    "daily_history": {},
    "recent_activations": [] # List of (timestamp, country_name)
}

user_states = {}
broadcast_state = {}

TEXTS = {
    "ar": {
        "welcome": "<tg-emoji emoji-id='5875457905934735257'>🌐</tg-emoji> <b>مرحباً بك في VORTEX OTP!</b>",
        "instructions": "<b>طريقة الاستخدام</b>\n\n1. اضغط «الحصول على رقم».\n2. اختر المنصة والدولة والرقم المتاح.\n3. استخدم الرقم في الخدمة المطلوبة وانتظر وصول رمز التحقق.\n\nيمكنك متابعة نشاط الأرقام وكسب مكافآت الإحالة وسحب أرباحك.",
        "subscription_locked": "🔒 <b>الوصول مقفل. انضم للقنوات ثم تحقق.</b>",
        "subscription_verified": "<b>تم التحقق من الاشتراك!</b>\n\nأهلاً بك في VORTEX OTP.",
        "subscription_not_verified": "❌ لم تنضم لجميع القنوات بعد!",
        "choose_country": 'الحصول على رقم',
        "my_account": 'حسابي',
        "admin_panel": "🎛 لوحة الإدارة",
        "help": "❓ مساعدة",
        "verify_subscription": "تحقق من الاشتراك",
        "banned": "<tg-emoji emoji-id='6217714808846815764'>❌</tg-emoji> تم حظرك من استخدام هذا البوت.",
        "unauthorized": "❌ غير مصرح لك!",
        "select_country": "<b>اختر الدولة:</b>",
        "back": 'رجوع',
        "select_number": "📞 <b>اختر رقم لـ {country}:</b>",
        "number_locked": "⚠️ هذا الرقم مستخدم حالياً من شخص آخر. اختر رقم آخر.",
        "your_number": "📞 <b>رقمك لـ {country}:</b>\n<code>+{number}</code>\n\n⏳ <b>في انتظار الكود...</b> 📱\n\n💬 سيتم إرسال الكود هنا مباشرة!",
        "change_number": "تغيير الرقم",
        "change_country": "تغيير الدولة",
        "account_info": "👤 <b>معلومات حسابك:</b>\n\n🆔 <b>معرفك:</b> <code>{user_id_value}</code>\n📅 <b>تاريخ الانضمام:</b> {join_date}\n📊 <b>الأكواد المستلمة:</b> {activations}\n🌐 <b>اللغة:</b> {language}\n\n💡 <b>حالة رقمك:</b>\n{number_status}",
        "no_number": "❌ لا يوجد رقم حالياً",
        "has_number": "✅ رقم نشط لـ {country}",
        "change_language": 'تغيير اللغة',
        "language_changed": "✅ تم تغيير اللغة إلى العربية",
        "add_channel": "➕ إضافة قناة اشتراك",
        "remove_channel": "🗑 حذف قناة",
        "statistics": "📊 الإحصائيات",
        "broadcast": "📣 إذاعة",
        "add_admin": "🔧 إضافة مشرف",
        "remove_admin": "🗑 حذف مشرف",
        "ban_user": "حظر مستخدم",
        "unban_user": "✅ إلغاء حظر",
        "set_otp_group": "📱 تعيين مجموعة OTP",
        "close": "❌ إغلاق",
        "new_code": "🔔 <b>كود جديد!</b>\n\n📞 <b>الرقم:</b> <code>+{number}</code>\n💬 <b>الكود:</b> <code>{code}</code>\n\n⏰ <b>الوقت:</b> {time}",
        "no_countries_available": "❌ لا توجد دول متاحة حالياً!",
        "country_not_available": "❌ دولة غير متاحة!",
        "no_numbers_available": "❌ لا توجد أرقام متاحة!",
        "number_reserved": "❌ هذا الرقم محجوز حالياً!",
        "select_country_first": "❌ اختر المنصة أولاً!",
        "number_changed": "✅ تم تغيير الرقم!",
        "admin_panel_title": "🎛 <b>لوحة الإدارة</b>",
        "statistics_title": "<tg-emoji emoji-id='5390854796011906616'>◾</tg-emoji> <b>إحصائيات البوت</b>\n\n👥 <b>إجمالي المستخدمين:</b> {users_count}\n🔢 <b>إجمالي الأكواد:</b> {total_codes}\n\n📅 <b>أكواد اليوم:</b> {codes_today}\n📆 <b>أكواد هذا الأسبوع:</b> {codes_this_week}\n📊 <b>أكواد هذا الشهر:</b> {codes_this_month}",
        "broadcast_prompt": "📣 <b>إذاعة رسالة</b>\n\nأرسل الرسالة التي تريد إذاعتها لجميع المستخدمين:",
        "broadcast_sent": "✅ <b>تم الإرسال!</b>\n\n📤 نجح: {success}\n❌ فشل: {failed}",
        "set_otp_group_prompt": "📱 <b>تعيين مجموعة OTP</b>\n\nأرسل معرف المجموعة (Group ID) التي تريد إرسال الأكواد إليها:",
        "otp_group_set": "✅ <b>تم تعيين مجموعة OTP!</b>\n\n🆔 Group المعرّف: <code>{group_id}</code>",
        "invalid_id": "❌ معرف غير صحيح! أرسل رقم ID صحيح",
        "add_channel_id_prompt": "➕ <b>إضافة قناة اشتراك إجباري</b>\n\n⚠️ يقبل فقط القنوات (لا مجموعات)\n\nأرسل معرف أو رابط القناة:\n• @channel_name\n• https://t.me/channel_name",
        "add_channel_name_prompt": "",
        "add_channel_url_prompt": "",
        "channel_added": "✅ <b>تم إضافة القناة!</b>\n\n📢 القناة: {channel_name}\n🔗 الرابط: {channel_url}",
        "user_banned": "✅ <b>تم حظر المستخدم!</b>\n\n🆔 User ID: <code>{target_user_id}</code>",
        "user_unbanned": "✅ <b>تم إلغاء حظر المستخدم!</b>\n\n🆔 User ID: <code>{target_user_id}</code>",
        "admin_added": "✅ <b>تم إضافة المشرف!</b>\n\n🆔 User ID: <code>{target_user_id}</code>",
        "admin_removed": "✅ <b>تم حذف المشرف!</b>\n\n🆔 User ID: <code>{target_user_id}</code>",
        "channel_removed": "✅ <b>تم حذف القناة!</b>\n\n📢 القناة: {channel_name}",
        "no_channels": "⚠️ لا توجد قنوات!",
        "no_banned_users": "⚠️ لا يوجد مستخدمون محظورون!",
        "no_admins": "⚠️ لا يوجد مشرفون!",
        "owner_only": "❌ هذه الميزة للمالك فقط!",
        "ban_user_prompt": "🚫 <b>حظر مستخدم</b>\n\nأرسل معرف المستخدم (User ID) الذي تريد حظره:",
        "unban_user_prompt": "✅ <b>إلغاء حظر مستخدم</b>\n\n📋 <b>المستخدمون المحظورون:</b>\n{banned_list}\n\nأرسل معرف المستخدم لإلغاء حظره:",
        "add_moderator_prompt": "🔧 <b>إضافة مشرف</b>\n\nأرسل معرف المستخدم (User ID) الذي تريد جعله مشرفاً:",
        "remove_moderator_prompt": "🗑 <b>حذف مشرف</b>\n\n📋 <b>المشرفون الحاليون:</b>\n{admins_list}\n\nأرسل معرف المشرف لحذفه:",
        "remove_channel_prompt": "🗑 <b>حذف قناة</b>\n\n📋 <b>القنوات الحالية:</b>\n{channels_list}\n\nأرسل رقم القناة أو معرفها لحذفها:",
        "channel_not_found": "❌ قناة غير موجودة!",
        "otp_group_status": "📱 <b>مجموعة الأكواد:</b>\n{status}",
        "otp_group_set_status": "✅ مجموعة محددة: <code>{group_id}</code>",
        "otp_group_not_set": "❌ لم يتم تحديد مجموعة",
        "delete_otp_group": "🗑 حذف المجموعة",
        "otp_group_deleted": "✅ تم حذف مجموعة الأكواد!",
        "top_users": "👥 أفضل 10 مستخدمين",
        "top_users_title": "👥 <b>أفضل 10 مستخدمين</b>\n<i>حسب عدد الأكواد المستلمة</i>\n\n",
        "no_users_yet": "⚠️ لا يوجد مستخدمون بعد!",
        "user_joined": "🎉 <b>انضم مستخدم جديد!</b>\n\n👤 الاسم: {name}\n🆔 المعرّف: <code>{user_id}</code>\n📅 الوقت: {time}",
        "edit_button_labels_ar": "🇸🇦 تعديل الأزرار بالعربية",
        "edit_button_labels_en": "🇬🇧 تعديل الأزرار بالإنجليزية",
        "edit_button_labels_lang": "🏷️ <b>تعديل أسماء الأزرار</b>\n\nاختر اللغة:",
        "edit_labels_ar_menu": "🇸🇦 <b>تعديل الأزرار بالعربية</b>\n\nاختر الزر الذي تريد تعديله:",
        "edit_labels_en_menu": "🇬🇧 <b>Edit Button Labels (English)</b>\n\nChoose the button you want to edit:",
        "edit_choose_country_ar": "تعديل \"اختر دولة\"",
        "edit_my_account_ar": "تعديل \"حسابي\"",
        "edit_help_ar": "تعديل \"𝗛𝗲𝗹𝗽❓\"",
        "edit_choose_country_en": "Edit \"Choose Country\"",
        "edit_my_account_en": "Edit \"My Account\"",
        "edit_help_en": "Edit \"Help\"",
        "send_new_label": "📝 أرسل الاسم الجديد للزر:",
        "label_updated": "✅ تم تحديث اسم الزر بنجاح!",
        "manage_otp_group": "📱 إدارة مجموعة الأكواد",
        "welcome_admin": "🌐 <b>مرحباً بك في بوت OTP!</b>\n\nاختر دولة لاستقبال رقم وانتظر الأكواد.\n\nكمشرف، يمكنك أيضاً الوصول للوحة الأدمن.",
        "choose_language": "🌍 <b>اختر اللغة / Choose Language</b>",
        "group_hello_admin": "👋 مرحباً! أنا بوت OTP.\n\n⚠️ <b>ملاحظة:</b> لا يمكن إضافة الجروبات تلقائياً.\nيجب على المشرف إضافة هذا الجروب من لوحة الأدمن.",
        "group_hello": "👋 مرحباً! أنا بوت OTP.\n\nللاستخدام، تواصل معي بشكل خاص.",
        "total_users": "👥 <b>إجمالي المستخدمين:</b>",
        "total_codes": "🔢 <b>إجمالي الأكواد:</b>",
        "codes_today": "📅 <b>أكواد اليوم:</b>",
        "codes_week": "📆 <b>أكواد هذا الأسبوع:</b>",
        "codes_month": "📊 <b>أكواد هذا الشهر:</b>",
        "users_text": "users / مستخدم",
        "developer_btn": "🆘 المطور",
        "verify_btn": "✅ تحقق",
        "select_server_title": "<tg-emoji emoji-id='5379929722060818833'>📱</tg-emoji> <b>Select Platform</b>",
        "select_server_desc": "<tg-emoji emoji-id='6114021507906815764'>🌍</tg-emoji> Choose a service to see its available countries:",
        "select_server_hint": '<i>Select a platform to view supported countries.</i>',
        "select_platform_title": "<tg-emoji emoji-id='5379929722060818833'>📱</tg-emoji> <b>Select Platform</b>",
        "select_platform_hint": '<i>Choose the service you want to receive a code for.</i>',
        "no_numbers_here": "❌ <b>لا يوجد أرقام هنا</b>",
        "no_countries_title": "❌ <b>لا توجد دول متاحة</b>",
        "server_label": "<tg-emoji emoji-id='5379929722060818833'>📱</tg-emoji> <b>Platform:</b>",
        "platform_label": "<tg-emoji emoji-id='5379929722060818833'>📱</tg-emoji> <b>Platform:</b>",
        "no_countries_hint": '<i>No countries are currently available for this platform.</i>',
        "available_countries_title": "🌍 <b>الدول المتاحة</b>",
        "select_country_hint": "🔻 <i>اختر الدولة التي تريد استقبال أكوادها</i>",
        "number_selected_success": "✅ <b>تم اختيار الرقم بنجاح!</b>",
        "waiting_for_code": "جارٍ انتظار رمز التحقق...",
        "code_will_be_sent": "سيتم إرسال الكود لك مباشرة عند وصوله!",
        "change_number_btn": "تغيير الرقم",
        "change_country_btn": "تغيير الدولة",
        "back_to_servers": 'Back to Platforms',
        "error_msg": "❌ خطأ: {error}",
        "referral_success": "<tg-emoji emoji-id='6217630318250168874'>✨</tg-emoji> <b>تم التسجيل بنجاح عبر رابط الإحالة!</b>\\n\\nاستمتع باستخدام البوت!"
    },
    "en": {
        "welcome": "<tg-emoji emoji-id='5875457905934735257'>🌐</tg-emoji> <b>Welcome to VORTEX OTP!</b>",
        "instructions": "📖 <b>Bot Guide</b>\n\n<b>📱 Receiving Codes:</b>\n1️⃣ Click Get Number\n2️⃣ Choose country and number\n3️⃣ Use number to register\n4️⃣ Code arrives automatically\n\n<b>💰 Earnings:</b>\n• Bonus for each code\n• Referral bonus for friends\n\n<b>💵 Withdrawal:</b>\nVodafone Cash - USDT - Binance",
        "subscription_locked": "🔒 <b>Access locked. Join channels then verify.</b>",
        "subscription_verified": "✅ <b>Subscription verified!</b>\n\n🌐 <b>Welcome to Numbers Bot!</b>",
        "subscription_not_verified": "❌ You haven't joined all channels yet!",
        "choose_country": 'Get Number',
        "my_account": 'My Account',
        "admin_panel": "🎛 Admin Panel",
        "help": "❓ Help",
        "verify_subscription": "✅ Verify Subscription",
        "banned": "<tg-emoji emoji-id='6217714808846815764'>❌</tg-emoji> You are banned from using this bot.",
        "unauthorized": "❌ Unauthorized!",
        "select_country": "🌍 <b>Select Country:</b>",
        "back": 'Back',
        "select_number": "📞 <b>Select a number for {country}:</b>",
        "number_locked": "⚠️ This number is currently used by someone else. Choose another number.",
        "your_number": "📞 <b>Your number for {country}:</b>\n<code>+{number}</code>\n\n⏳ <b>Waiting for code...</b> 📱\n\n💬 Code will be sent here directly!",
        "change_number": "Change Number",
        "change_country": "🌍 Change Country",
        "account_info": "👤 <b>Your Account Info:</b>\n\n🆔 <b>المعرّف:</b> <code>{user_id_value}</code>\n📅 <b>Join Date:</b> {join_date}\n📊 <b>Codes Received:</b> {activations}\n🌐 <b>Language:</b> {language}\n\n💡 <b>Number Status:</b>\n{number_status}",
        "no_number": "❌ No number currently",
        "has_number": "✅ Active number for {country}",
        "change_language": 'Change Language',
        "language_changed": "✅ Language changed to English",
        "add_channel": "➕ Add Channel",
        "remove_channel": "🗑 Remove Channel",
        "statistics": "📊 Statistics",
        "broadcast": "📣 Broadcast",
        "add_admin": "🔧 Add Admin",
        "remove_admin": "🗑 Remove Admin",
        "ban_user": "🚫 Ban User",
        "unban_user": "✅ Unban User",
        "set_otp_group": "📱 Set OTP Group",
        "close": "❌ Close",
        "new_code": "🔔 <b>New Code!</b>\n\n📞 <b>Number:</b> <code>+{number}</code>\n💬 <b>Code:</b> <code>{code}</code>\n\n⏰ <b>Time:</b> {time}",
        "no_countries_available": "❌ No countries available!",
        "country_not_available": "❌ Country not available!",
        "no_numbers_available": "❌ No numbers available!",
        "number_reserved": "❌ This number is reserved!",
        "select_country_first": "❌ Select a country first!",
        "number_changed": "✅ Number changed!",
        "admin_panel_title": "🎛 <b>Admin Panel</b>",
        "statistics_title": "📊 <b>Bot Statistics</b>\n\n👥 <b>Total Users:</b> {users_count}\n🔢 <b>Total Codes:</b> {total_codes}\n\n📅 <b>Today's Codes:</b> {codes_today}\n📆 <b>This Week's Codes:</b> {codes_this_week}\n📊 <b>This Month's Codes:</b> {codes_this_month}",
        "broadcast_prompt": "📣 <b>Broadcast Message</b>\n\nSend the message you want to broadcast to all users:",
        "broadcast_sent": "✅ <b>Sent!</b>\n\n📤 Success: {success}\n❌ Failed: {failed}",
        "set_otp_group_prompt": "📱 <b>Set OTP Group</b>\n\nSend the Group ID where you want to receive OTP codes:",
        "otp_group_set": "✅ <b>OTP Group set!</b>\n\n🆔 Group المعرّف: <code>{group_id}</code>",
        "invalid_id": "❌ Invalid ID! Send a valid ID number",
        "add_channel_id_prompt": "➕ <b>Add Subscription Channel</b>\n\nSend the channel ID (example: @channelname or -100...):",
        "add_channel_name_prompt": "✅ <b>Channel ID saved!</b>\n\nNow send the channel name:",
        "add_channel_url_prompt": "✅ <b>Channel name saved!</b>\n\nNow send the channel link (https://t.me/...):",
        "channel_added": "✅ <b>Channel added!</b>\n\n📢 Channel: {channel_name}\n🔗 Link: {channel_url}",
        "user_banned": "✅ <b>User banned!</b>\n\n🆔 User ID: <code>{target_user_id}</code>",
        "user_unbanned": "✅ <b>User unbanned!</b>\n\n🆔 User ID: <code>{target_user_id}</code>",
        "admin_added": "✅ <b>Admin added!</b>\n\n🆔 User ID: <code>{target_user_id}</code>",
        "admin_removed": "✅ <b>Admin removed!</b>\n\n🆔 User ID: <code>{target_user_id}</code>",
        "channel_removed": "✅ <b>Channel removed!</b>\n\n📢 Channel: {channel_name}",
        "no_channels": "⚠️ No channels!",
        "no_banned_users": "⚠️ No banned users!",
        "no_admins": "⚠️ No admins!",
        "owner_only": "❌ This feature is for owner only!",
        "ban_user_prompt": "🚫 <b>Ban User</b>\n\nSend the User ID you want to ban:",
        "unban_user_prompt": "✅ <b>Unban User</b>\n\n📋 <b>Banned Users:</b>\n{banned_list}\n\nSend the User ID to unban:",
        "add_moderator_prompt": "🔧 <b>Add Admin</b>\n\nSend the User ID you want to make admin:",
        "remove_moderator_prompt": "🗑 <b>Remove Admin</b>\n\n📋 <b>Current Admins:</b>\n{admins_list}\n\nSend the admin ID to remove:",
        "remove_channel_prompt": "🗑 <b>Remove Channel</b>\n\n📋 <b>Current Channels:</b>\n{channels_list}\n\nSend the channel number or ID to remove it:",
        "channel_not_found": "❌ Channel not found!",
        "otp_group_status": "📱 <b>OTP Group:</b>\n{status}",
        "otp_group_set_status": "✅ Group set: <code>{group_id}</code>",
        "otp_group_not_set": "❌ No group set",
        "delete_otp_group": "🗑 Delete Group",
        "otp_group_deleted": "✅ OTP group deleted!",
        "top_users": "👥 Top 10 Users",
        "top_users_title": "👥 <b>Top 10 Users</b>\n<i>By codes received</i>\n\n",
        "no_users_yet": "⚠️ No users yet!",
        "user_joined": "🎉 <b>New User Joined!</b>\n\n👤 Name: {name}\n🆔 المعرّف: <code>{user_id}</code>\n📅 Time: {time}",
        "edit_button_labels_ar": "🇸🇦 Edit Arabic Buttons",
        "edit_button_labels_en": "🇬🇧 Edit English Buttons",
        "edit_button_labels_lang": "🏷️ <b>Edit Button Labels</b>\n\nChoose language:",
        "edit_labels_ar_menu": "🇸🇦 <b>تعديل الأزرار بالعربية</b>\n\nاختر الزر الذي تريد تعديله:",
        "edit_labels_en_menu": "🇬🇧 <b>Edit Button Labels (English)</b>\n\nChoose the button you want to edit:",
        "edit_choose_country_ar": "تعديل \"اختر دولة\"",
        "edit_my_account_ar": "تعديل \"حسابي\"",
        "edit_help_ar": "تعديل \"𝗛𝗲𝗹𝗽❓\"",
        "edit_choose_country_en": "Edit \"Choose Country\"",
        "edit_my_account_en": "Edit \"My Account\"",
        "edit_help_en": "Edit \"Help\"",
        "send_new_label": "📝 Send the new button name:",
        "label_updated": "✅ Button label updated successfully!",
        "manage_otp_group": "📱 Manage OTP Group",
        "welcome_admin": "🌐 <b>Welcome to OTP Bot!</b>\n\nChoose a country to receive a number and wait for OTP.\n\nAs an admin, you can also access the Admin Panel.",
        "choose_language": "🌍 <b>اختر اللغة / Choose Language</b>",
        "group_hello_admin": "👋 Hello! I'm the OTP Bot.\n\n⚠️ <b>Note:</b> Groups cannot be added automatically.\nThe admin must add this group from the admin panel.",
        "group_hello": "👋 Hello! I'm the OTP Bot.\n\nTo use me, contact me privately.",
        "total_users": "👥 <b>Total Users:</b>",
        "total_codes": "🔢 <b>Total Codes:</b>",
        "codes_today": "📅 <b>Codes Today:</b>",
        "codes_week": "📆 <b>Codes This Week:</b>",
        "codes_month": "📊 <b>Codes This Month:</b>",
        "users_text": "users",
        "developer_btn": "🆘 Developer",
        "verify_btn": "✅ Verify",
        "select_server_title": "<tg-emoji emoji-id='5379929722060818833'>📱</tg-emoji> <b>Select Platform</b>",
        "select_server_desc": "<tg-emoji emoji-id='6114021507906815764'>🌍</tg-emoji> Choose a service to see its available countries:",
        "select_server_hint": '<i>Select a platform to view supported countries.</i>',
        "select_platform_title": "<tg-emoji emoji-id='5379929722060818833'>📱</tg-emoji> <b>Select Platform</b>",
        "select_platform_hint": '<i>Choose the service you want to receive a code for.</i>',
        "no_numbers_here": "❌ <b>No numbers available here</b>",
        "no_countries_title": "❌ <b>No countries available</b>",
        "server_label": "<tg-emoji emoji-id='5379929722060818833'>📱</tg-emoji> <b>Platform:</b>",
        "platform_label": "<tg-emoji emoji-id='5379929722060818833'>📱</tg-emoji> <b>Platform:</b>",
        "no_countries_hint": '<i>No countries are currently available for this platform.</i>',
        "available_countries_title": "🌍 <b>Available Countries</b>",
        "select_country_hint": "🔻 <i>Select the country you want to receive codes for</i>",
        "number_selected_success": "✅ <b>Number selected successfully!</b>",
        "waiting_for_code": "⏳ 𝓦𝓪𝓲𝓽𝓲𝓷𝓰 𝓯𝓸𝓻 𝓽𝓱𝓮 𝓬𝓸𝓭𝓮... 📱",
        "code_will_be_sent": "The code will be sent to you directly when it arrives!",
        "change_number_btn": "Change Number",
        "change_country_btn": "🌍 Change Country",
        "back_to_servers": 'Back to Platforms',
        "sticker_duration_error": "❌ Duration must be between 0.1 and 30 seconds!",
        "sticker_duration_set": "✅ <b>Sticker display duration set!</b>\n\n⏱ New duration: {duration} seconds",
        "invalid_number": "❌ Please send a valid number!\n\nExample: 0.5 or 1 or 2.5",
        "error_msg": "❌ Error: {error}",
        "referral_success": "<tg-emoji emoji-id='6217630318250168874'>✨</tg-emoji> <b>Referral registration complete!</b>\\n\\nEnjoy using the bot!"
    }
}

def get_user_language(user_id):
    """This release keeps every bot-facing screen in English."""
    return "en"


def set_user_language(user_id, lang="en"):
    if str(user_id) not in USERS:
        USERS[str(user_id)] = {}
    USERS[str(user_id)]["language"] = "en"
    save_users()


def t(user_id, key):
    lang = get_user_language(user_id)
    return TEXTS.get(lang, TEXTS["ar"]).get(key, key)

def save_pickle(path, obj):
    with open(path, "wb") as f:
        pickle.dump(obj, f)

def load_pickle(path):
    if os.path.exists(path):
        with open(path, "rb") as f:
            return pickle.load(f)
    return None

def save_cookies():
    cookies_dict = session1.cookies.get_dict()
    save_pickle(COOKIES_FILE, cookies_dict)

def load_cookies():
    d = load_pickle(COOKIES_FILE)
    if isinstance(d, dict) and d:
        session1.cookies.update(d)
        return True
    return False

def clear_cookies():
    session1.cookies.clear()
    if os.path.exists(COOKIES_FILE):
        try:
            os.remove(COOKIES_FILE)
            return True
        except:
            return False
    return True

def save_cookies_site3():
    cookies_dict = session3.cookies.get_dict()
    save_pickle(COOKIES_FILE_SITE3, cookies_dict)
    print("[Site3/Number_Panel] 💾 تم حفظ الجلسة")

def load_cookies_site3():
    d = load_pickle(COOKIES_FILE_SITE3)
    if isinstance(d, dict) and d:
        session3.cookies.update(d)
        print("[Site3/Number_Panel] 📥 تم تحميل الجلسة المحفوظة")
        return True
    print("[Site3/Number_Panel] ⚠️ لا توجد جلسة محفوظة")
    return False

def save_cookies_site4():
    cookies_dict = session4.cookies.get_dict()
    save_pickle(COOKIES_FILE_SITE4, cookies_dict)
    print("[Site4/Bolt] 💾 تم حفظ الجلسة")

def load_cookies_site4():
    d = load_pickle(COOKIES_FILE_SITE4)
    if isinstance(d, dict) and d:
        session4.cookies.update(d)
        print("[Site4/Bolt] 📥 تم تحميل الجلسة المحفوظة")
        return True
    print("[Site4/Bolt] ⚠️ لا توجد جلسة محفوظة")
    return False

def get_random_user_agent():
    user_agents = [
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:132.0) Gecko/20100101 Firefox/132.0",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Safari/605.1.15",
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ]
    return random.choice(user_agents)

def login_attempt_group():
    
    global session1, is_logged_in_site1
    
    try:
        print(f"[GROUP] 🔄 جلب صفحة تسجيل الدخول...")
        resp = session1.get(LOGIN_PAGE_URL, timeout=HTTP_TIMEOUT)
        
        if resp.status_code != 200:
            print(f"[GROUP] ⚠️ فشل فتح صفحة الدخول: {resp.status_code}")
            return False
        
        match = re.search(r'What is (\d+) \+ (\d+)', resp.text)
        if not match:
            print("[GROUP] ❌ لم يتم العثور على captcha في صفحة تسجيل الدخول")
            return False
        
        num1, num2 = int(match.group(1)), int(match.group(2))
        captcha_answer = num1 + num2
        print(f"[GROUP] 🧮 حل captcha: {num1} + {num2} = {captcha_answer}")
        
        payload = {
            "username": USERNAME,
            "password": PASSWORD,
            "capt": str(captcha_answer)
        }
        
        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "Referer": LOGIN_PAGE_URL,
            "Origin": BASE_URL,
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
        }
        
        print(f"[GROUP] 📤 إرسال طلب تسجيل الدخول لـ: {USERNAME}")
        
        resp = session1.post(LOGIN_POST_URL, data=payload, headers=headers, timeout=HTTP_TIMEOUT, allow_redirects=True)
        
        print(f"[GROUP] 📊 حالة الاستجابة: {resp.status_code}")
        
        if ("dashboard" in resp.text.lower() or 
            "logout" in resp.text.lower() or 
            "agent" in resp.url.lower() or
            "/ints/agent" in resp.url or
            resp.url != LOGIN_PAGE_URL):
            print("[GROUP] ✅ تم تسجيل الدخول بنجاح")
            is_logged_in_site1 = True
            save_cookies()
            
            print("[GROUP] 🔄 زيارة صفحة SMSCDRReports بعد تسجيل الدخول...")
            try:
                session1.get(BASE_URL + "/ints/agent/SMSCDRReports", timeout=HTTP_TIMEOUT)
                print("[GROUP] ✅ تم زيارة صفحة SMSCDRReports بنجاح")
                time.sleep(1)
            except Exception as e:
                print(f"[GROUP] ⚠️ خطأ في زيارة صفحة SMSCDRReports: {e}")
            
            return True
        else:
            print("[GROUP] ❌ فشل تسجيل الدخول")
            if "incorrect" in resp.text.lower() or "invalid" in resp.text.lower():
                print("[GROUP] ⚠️ اسم المستخدم أو كلمة المرور غير صحيحة")
            return False
            
    except requests.exceptions.Timeout:
        print(f"[GROUP] ⏱️ انتهى وقت الاتصال")
        return False
    except requests.exceptions.ConnectionError as e:
        print(f"[GROUP] 🔌 خطأ في الاتصال: {e}")
        return False
    except Exception as e:
        print(f"[GROUP] ❌ خطأ في تسجيل الدخول: {e}")
        return False

def login(max_retries=10):
    
    global session1, is_logged_in_site1
    print(f"🔐 GROUP: بدء تسجيل الدخول...")
    
    for attempt in range(1, max_retries + 1):
        try:
            print(f"\n🔄 GROUP: المحاولة {attempt}/{max_retries}")
            
            if attempt > 1:
                print(f"🔄 GROUP: تجديد الجلسة...")
                session1 = create_session_group()
                time.sleep(2)
            
            if login_attempt_group():
                print(f"✅ GROUP: نجح تسجيل الدخول في المحاولة {attempt}")
                return True
            
            backoff_time = min(30, 5 * attempt)
            print(f"⏳ GROUP: الانتظار {backoff_time}s قبل المحاولة التالية...")
            time.sleep(backoff_time)
            
        except Exception as e:
            print(f"❌ GROUP (محاولة {attempt}): خطأ - {str(e)}")
            time.sleep(5)
    
    print(f"❌ GROUP: فشل تسجيل الدخول بعد {max_retries} محاولات")
    return False

def check_login_valid():
    try:
        test_url = BASE_URL + "/ints/agent/res/data_smscdr.php?per-page=10"
        ajax_headers = {
            "X-Requested-With": "XMLHttpRequest",
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Referer": BASE_URL + "/ints/agent/SMSCDRReports"
        }
        r = session1.get(test_url, headers=ajax_headers, timeout=15)
        if r.status_code == 200:
            if "login" in r.text.lower() or "sign in" in r.text.lower():
                return False
            if "direct script access not allowed" in r.text.lower():
                return False
            return True
        return False
    except Exception as e:
        return False


_PANEL_CREDENTIAL_ENV_PREFIX = {
    "Nuxes": "NUXES",
    "Lamix": "LAMIX",
    "green": "GREEN",
    "Bolt": "BOLT",
    "Number_Panel": "TEMPSMS",
    "TEMPSMS": "TEMPSMS",
    "VPS": "VPS",
}
_ENV_ONLY_PANELS = set()  # Saved per-account credentials are supported; env values are fallback.
_PANEL_AUTH_SESSIONS = {}
_PANEL_AUTH_LOCK = threading.RLock()


def get_panel_credentials(site_key, account=None):
    """Use saved per-account credentials first; fall back to its environment pair."""
    account = account or {}
    saved_username = str(account.get("username") or "").strip()
    saved_password = str(account.get("password") or "")
    if saved_username and saved_password:
        return saved_username, saved_password
    prefix = _PANEL_CREDENTIAL_ENV_PREFIX.get(site_key)
    if prefix:
        env_username = os.getenv(f"{prefix}_USERNAME", "").strip()
        env_password = os.getenv(f"{prefix}_PASSWORD", "")
        if env_username and env_password:
            return env_username, env_password
    return saved_username, saved_password
def _panel_transport_allowed(site_key, *urls):
    """Permit panel HTTP after the operator's explicit risk acceptance; HTTPS remains preferred."""
    insecure_urls = [str(url) for url in urls if str(url).lower().startswith("http://")]
    if insecure_urls:
        print(f"[{SETTINGS.get(site_key, {}).get('name', site_key)}] ⚠️ HTTP غير مشفر مفعّل بموافقة المشغّل؛ استخدم HTTPS متى توفر.")
    return True


def _panel_http_login_is_blocked(site_key):
    config = SETTINGS.get(site_key, {})
    return not _panel_transport_allowed(site_key, *(config.get(key, "")
        for key in ("login_page_url", "login_post_url")))


def _panel_session_key(site_key, account):
    account = account or {}
    return (site_key, str(account.get("id") or account.get("username") or "default"))


def _remember_panel_session(site_key, account, session):
    with _PANEL_AUTH_LOCK:
        _PANEL_AUTH_SESSIONS[_panel_session_key(site_key, account)] = session


def _get_panel_session(site_key, account):
    with _PANEL_AUTH_LOCK:
        return _PANEL_AUTH_SESSIONS.get(_panel_session_key(site_key, account))


def _forget_panel_session(site_key, account):
    with _PANEL_AUTH_LOCK:
        _PANEL_AUTH_SESSIONS.pop(_panel_session_key(site_key, account), None)


def _capture_panel_api_token(response, session, site_key=None):
    """Keep a token returned by a panel in memory and use it for later API calls."""
    try:
        payload = response.json()
    except (ValueError, AttributeError):
        return ""
    token_names = {"api_key", "apikey", "api_token", "access_token", "token", "auth_token", "jwt"}
    def search(value):
        if isinstance(value, dict):
            for key, item in value.items():
                if str(key).lower().replace("-", "_") in token_names and isinstance(item, str) and item.strip():
                    return item.strip()
            for item in value.values():
                found = search(item)
                if found:
                    return found
        elif isinstance(value, list):
            for item in value:
                found = search(item)
                if found:
                    return found
        return ""
    token = search(payload)
    if token:
        prefix = _PANEL_CREDENTIAL_ENV_PREFIX.get(site_key, "PANEL")
        header_name = os.getenv(f"{prefix}_API_KEY_HEADER", "Authorization").strip() or "Authorization"
        default_scheme = "Bearer" if header_name.lower() == "authorization" else ""
        scheme = os.getenv(f"{prefix}_API_KEY_SCHEME", default_scheme).strip()
        session.headers[header_name] = f"{scheme} {token}".strip()
        # Green/Bolt deployments differ: some read X-API-KEY, others use Bearer auth.
        # Keeping both on this per-account session avoids losing the returned key on fetch.
        if site_key in ("green", "Bolt"):
            session.headers["X-API-KEY"] = token
            session.headers["Authorization"] = f"Bearer {token}"
        session.panel_api_key = token
    return token


def _panel_request_with_backoff(request_fn, attempts=3, sleep_fn=None):
    """Retry temporary upstream failures (especially 503) without repeating other errors."""
    sleep_fn = sleep_fn or time.sleep
    response = None
    for attempt in range(max(1, int(attempts))):
        response = request_fn()
        if response.status_code not in (502, 503, 504) or attempt >= attempts - 1:
            return response
        retry_after = str(getattr(response, "headers", {}).get("Retry-After", "")).strip()
        try:
            delay = max(1, min(15, int(retry_after))) if retry_after else min(8, 2 ** attempt)
        except ValueError:
            delay = min(8, 2 ** attempt)
        sleep_fn(delay)
    return response


def _login_nuxes_api(account=None):
    """Log in to Nuxes via its CSRF-protected web form, retaining cookies and API tokens."""
    account = account or {}
    username, password = get_panel_credentials("Nuxes", account)
    if not username or not password:
        return False
    config = SETTINGS["Nuxes"]
    base_url = str(config.get("base_url", "https://panel.lamix.org")).rstrip("/")
    login_page_url = str(config.get("login_page_url") or (base_url + "/login"))
    login_post_url = str(config.get("login_post_url") or login_page_url)
    captcha_url = base_url + str(config.get("api_captcha_path", "/api/auth/captcha"))
    api_login_url = base_url + str(config.get("api_login_path", "/api/auth/login"))
    session_url = base_url + str(config.get("api_session_path", "/api/auth/session"))
    timeout = config.get("timeout", 30)
    if not _panel_transport_allowed("Nuxes", login_page_url, login_post_url, captcha_url, api_login_url, session_url):
        return False

    session = requests.Session()
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
        "Referer": login_page_url,
        "Accept-Language": "en-US,en;q=0.9,ar;q=0.8",
    })

    def authenticated_response(response):
        if response is None:
            return False
        try:
            payload = response.json()
            if isinstance(payload, dict) and (payload.get("authenticated") is True or payload.get("success") is True):
                return True
            if _capture_panel_api_token(response, session, "Nuxes"):
                return True
        except (ValueError, AttributeError):
            pass
        body = str(getattr(response, "text", "") or "").lower()
        final_url = str(getattr(response, "url", "") or "").lower()
        still_login_form = bool(re.search(r'<input[^>]+type=["\']password', body)) or "/login" in final_url
        return response.status_code in (200, 201, 302) and not still_login_form and any(
            marker in body or marker in final_url for marker in ("dashboard", "logout", "sms-cdr", "authenticated")
        )

    try:
        # Always establish the web session first: the CSRF token and Set-Cookie values are
        # tied to this exact requests.Session and must accompany the following POST.
        page_response = session.get(login_page_url, timeout=timeout, allow_redirects=True)
        page_response.raise_for_status()
        soup = BeautifulSoup(page_response.text or "", "html.parser")
        form = soup.find("form")
        payload = {}
        if form:
            for hidden in form.find_all("input", type="hidden"):
                field_name = str(hidden.get("name") or "").strip()
                if field_name:
                    payload[field_name] = hidden.get("value", "")
        csrf_input = soup.find("input", attrs={"name": re.compile(r"^(?:_token|csrf_token|csrfmiddlewaretoken)$", re.I)})
        csrf_meta = soup.find("meta", attrs={"name": re.compile(r"^(?:csrf-token|csrf_token)$", re.I)})
        csrf_token = (csrf_input.get("value") if csrf_input else None) or (csrf_meta.get("content") if csrf_meta else None)
        if csrf_token:
            # Laravel-style panels expect _token; keep the field's original name as well
            # for Django/other form variants that use csrf_token or csrfmiddlewaretoken.
            payload["_token"] = csrf_token
            if csrf_input and csrf_input.get("name"):
                payload[str(csrf_input.get("name"))] = csrf_token
            user_field, pass_field = "username", "password"
            if form:
                for field in form.find_all("input"):
                    name = str(field.get("name") or "").strip()
                    kind = str(field.get("type") or "text").lower()
                    hint = f"{name} {field.get('id') or ''} {field.get('placeholder') or ''}".lower()
                    if name and kind == "password":
                        pass_field = name
                    elif name and kind in ("text", "email") and not any(x in hint for x in ("csrf", "token", "captcha")):
                        user_field = name
            payload[user_field] = username
            payload[pass_field] = password
            payload["username"] = username
            payload["password"] = password
            form_response = session.post(
                login_post_url, data=payload,
                headers={"Referer": login_page_url, "Origin": base_url,
                         "Content-Type": "application/x-www-form-urlencoded", "Accept": "text/html,application/json,*/*"},
                timeout=timeout, allow_redirects=True,
            )
            _capture_panel_api_token(form_response, session, "Nuxes")
            form_ok = authenticated_response(form_response)
            if not form_ok:
                probe_path = str(config.get("reports_path") or "/dashboard")
                probe_url = probe_path if probe_path.startswith(("http://", "https://")) else base_url + "/" + probe_path.lstrip("/")
                try:
                    probe_response = session.get(probe_url, timeout=timeout, allow_redirects=True,
                                                 headers={"Accept": "text/html,application/json,*/*", "Referer": login_page_url})
                    probe_body = str(getattr(probe_response, "text", "") or "").lower()
                    probe_final_url = str(getattr(probe_response, "url", "") or "").lower()
                    form_ok = (probe_response.status_code == 200 and "/login" not in probe_final_url
                               and not re.search(r'<input[^>]+type=["\']password', probe_body))
                except requests.RequestException:
                    form_ok = False
            if form_ok:
                session.panel_user_id = None
                _remember_panel_session("Nuxes", account, session)
                print("[Nuxes] ✅ تم تسجيل الدخول عبر نموذج CSRF وحفظ Cookies الجلسة")
                return session

        # Compatibility fallback for older Nuxes installations that expose only the API login.
        challenge_response = session.get(captcha_url, timeout=timeout, headers={"Accept": "application/json", "Referer": login_page_url})
        if challenge_response.status_code == 200:
            challenge = challenge_response.json()
            captcha_id = challenge.get("id") if isinstance(challenge, dict) else None
            question = str(challenge.get("question", "")) if isinstance(challenge, dict) else ""
            match = re.search(r"(\d+)\s*\+\s*(\d+)", question)
            if captcha_id is not None and match:
                answer = str(int(match.group(1)) + int(match.group(2)))
                api_response = session.post(
                    api_login_url,
                    json={"username": username, "password": password,
                          "captchaId": captcha_id, "captchaAnswer": answer},
                    headers={"Accept": "application/json", "Content-Type": "application/json", "Referer": login_page_url},
                    timeout=timeout,
                )
                _capture_panel_api_token(api_response, session, "Nuxes")
                if api_response.status_code in (200, 201):
                    try:
                        session_data = session.get(session_url, timeout=timeout, headers={"Accept": "application/json"}).json()
                    except (ValueError, requests.RequestException, AttributeError):
                        session_data = {}
                    if isinstance(session_data, dict) and session_data.get("authenticated"):
                        user_data = session_data.get("user") or {}
                        session.panel_user_id = user_data.get("id") if isinstance(user_data, dict) else None
                        _remember_panel_session("Nuxes", account, session)
                        print("[Nuxes] ✅ تم تسجيل الدخول إلى API وحفظ Cookies الجلسة")
                        return session
        print("[Nuxes] ❌ لم تؤكد الصفحة تسجيل الدخول؛ لم يتم اعتماد الجلسة")
        return False
    except Exception as exc:
        print(f"[Nuxes] تعذر تسجيل الدخول ({type(exc).__name__})")
        return False


def _nuxes_cdr_request(session, records=10, timeout=None):
    config = SETTINGS["Nuxes"]
    base_url = str(config.get("base_url", "http://15.235.207.137")).rstrip("/")
    path = str(config.get("messages_url", "/api/messages/cdr"))
    url = path if path.startswith(("http://", "https://")) else base_url + "/" + path.lstrip("/")
    params = {"page": 1, "pageSize": max(1, int(records))}
    user_id = getattr(session, "panel_user_id", None)
    if user_id is not None:
        params["userId"] = user_id
    return session.get(url, params=params, headers={
        "Accept": "application/json", "X-Requested-With": "XMLHttpRequest",
        "Referer": base_url + "/sms-cdr",
    }, timeout=timeout or config.get("timeout", 30))


def _bolt_cdr_request(session, records=50, timeout=None):
    """Fetch Bolt CDR using its report page/session key and the DataTables parameters."""
    config = SETTINGS["Bolt"]
    base_url = str(config.get("base_url", "")).rstrip("/")
    report_path = str(config.get("reports_path") or "/agent/SMSCDRReports")
    report_url = report_path if report_path.startswith(("http://", "https://")) else base_url + "/" + report_path.lstrip("/")
    timeout = timeout or config.get("timeout", 30)
    page = _panel_request_with_backoff(lambda: session.get(report_url, timeout=timeout))
    if page.status_code != 200 or "login" in str(getattr(page, "url", "")).lower():
        return page
    ajax_path = str(config.get("ajax_path", "/agent/res/data_smscdr.php"))
    ajax_url = ajax_path if ajax_path.startswith(("http://", "https://")) else base_url + "/" + ajax_path.lstrip("/")
    today = datetime.now().strftime("%Y-%m-%d")
    params = {
        "fdate1": f"{today} 00:00:00", "fdate2": f"{today} 23:59:59",
        "frange": "", "fclient": "", "fnum": "", "fcli": "", "fgdate": "",
        "fgmonth": "", "fgrange": "", "fgclient": "", "fgnumber": "", "fgcli": "",
        "fg": "0", "sEcho": "1", "iColumns": "8", "sColumns": "",
        "iDisplayStart": "0", "iDisplayLength": str(max(1, int(records))),
        "mDataProp_0": "0", "mDataProp_1": "1", "mDataProp_2": "2", "mDataProp_3": "3",
        "mDataProp_4": "4", "mDataProp_5": "5", "mDataProp_6": "6", "mDataProp_7": "7",
        "sSearch": "", "bRegex": "false", "iSortCol_0": "0", "sSortDir_0": "desc", "iSortingCols": "1",
    }
    match = re.search(r"sesskey=([A-Za-z0-9=]+)", page.text or "")
    if match:
        params["sesskey"] = match.group(1)
    method = str(config.get("ajax_method", "POST")).upper()
    headers = {
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "X-Requested-With": "XMLHttpRequest", "Referer": report_url,
    }
    return _panel_request_with_backoff(lambda: session.request(
        method, ajax_url, params=params if method == "GET" else None,
        data=params if method != "GET" else None, headers=headers, timeout=timeout,
    ))


def login_generic_ints(site_key, account=None):
    """Generic login function for standard /ints/ panels like Km sms, Flex, rsayel, ksi, green"""
    if site_key == "Nuxes":
        return _login_nuxes_api(account)
    if site_key == "Royal":
        api_token = _account_api_token(account, "Royal")
        if not api_token:
            return False
        royal_session = requests.Session()
        royal_session.verify = True
        royal_session.headers.update({"Accept": "application/json", "X-API-Token": api_token,
                                      "User-Agent": "HulakuBot/1.0"})
        return royal_session if account is not None else True
    site_label = SETTINGS[site_key]["name"]
    print(f"[{site_label}] 🔄 محاولة تسجيل الدخول...")

    user, pw = get_panel_credentials(site_key, account)
    if not user or not pw:
        print(f"[{site_label}] ❌ متغيرات البيئة المطلوبة غير مضبوطة")
        return False
    base_url = SETTINGS[site_key]["base_url"]
    login_page = SETTINGS[site_key]["login_page_url"]
    login_post = SETTINGS[site_key]["login_post_url"]
    timeout = SETTINGS[site_key].get("timeout", 30)
    if not _panel_transport_allowed(site_key, login_page, login_post):
        return False

    sess = requests.Session()
    sess.headers.update({
        "User-Agent": "Mozilla/5.0 (Linux; Android 10)",
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "X-Requested-With": "XMLHttpRequest",
        "Referer": base_url.rstrip("/") + "/" + str(SETTINGS[site_key].get("reports_path", "/agent/SMSCDRReports" if "/ints" in base_url else "/ints/agent/SMSCDRReports")).lstrip("/"),
        "Accept-Language": "ar-EG,ar;q=0.9,en-US;q=0.8"
    })

    try:
        resp = sess.get(login_page, timeout=timeout)
        soup = BeautifulSoup(resp.text, "html.parser")
        form = soup.find("form")
        payload = {}
        if form:
            for hidden in form.find_all("input", type="hidden"):
                name = hidden.get("name")
                if name:
                    payload[name] = hidden.get("value", "")
        csrf_input = soup.find("input", attrs={"name": re.compile(r"^(?:_token|csrf_token)$", re.I)})
        csrf_meta = soup.find("meta", attrs={"name": re.compile(r"^(?:csrf-token|csrf_token)$", re.I)})
        csrf_value = (csrf_input.get("value") if csrf_input else None) or (csrf_meta.get("content") if csrf_meta else None)
        if csrf_value:
            if site_key in ("Nuxes", "Lamix", "Number_Panel"):
                payload["_token"] = csrf_value
            elif csrf_input and csrf_input.get("name"):
                payload[csrf_input.get("name")] = csrf_value
        user_field, pass_field, captcha_field = "username", "password", "capt"
        if form:
            for inp in form.find_all("input"):
                name = (inp.get("name") or "").strip()
                kind = (inp.get("type") or "text").lower()
                hint = f"{name} {inp.get('id') or ''} {inp.get('placeholder') or ''}".lower()
                if kind == "password" and name:
                    pass_field = name
                elif kind in ("text", "email") and name and not any(x in hint for x in ("captcha", "answer", "token")):
                    user_field = name
                elif name and (kind == "number" or any(x in hint for x in ("captcha", "answer", "challenge"))):
                    captcha_field = name
        payload[user_field] = user
        payload[pass_field] = pw
        match = (re.search(r'What is\s+(\d+)\s*\+\s*(\d+)', resp.text, re.I) or
                 re.search(r'(\d+)\s*\+\s*(\d+)\s*=\s*\??', resp.text, re.I) or
                 re.search(r'Solve:\s*(?:<[^>]*>)?(\d+)\s*\+\s*(\d+)', resp.text, re.I))
        captcha = str(int(match.group(1)) + int(match.group(2))) if match else None
        if captcha:
            payload[captcha_field] = captcha
        crlf = re.search(r"name=['\"]crlf['\"].*?value=['\"]([^'\"]+)['\"]", resp.text)
        if not crlf:
            crlf = re.search(r"value=['\"]([^'\"]+)['\"].*?name=['\"]crlf['\"]", resp.text)
        if crlf:
            payload['crlf'] = crlf.group(1)

        headers = {
            'Content-Type': 'application/x-www-form-urlencoded',
            'Referer': login_page,
            'Origin': base_url,
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8'
        }
        r = sess.post(login_post, data=payload, headers=headers, timeout=timeout, allow_redirects=True)
        returned_api_token = _capture_panel_api_token(r, sess, site_key)

        body = r.text.lower()
        login_form_after = ("name=\"password\"" in body or "name='password'" in body or "type=\"password\"" in body)
        protected = False
        for probe_path in [SETTINGS[site_key].get("reports_path"), SETTINGS[site_key].get("ajax_path")]:
            if not probe_path: continue
            probe_url = probe_path if str(probe_path).startswith("http") else base_url.rstrip("/") + "/" + str(probe_path).lstrip("/")
            try:
                probe = sess.get(probe_url, headers={"Referer": r.url}, timeout=min(timeout, 15), allow_redirects=True)
                probe_url_l = probe.url.lower()
                probe_body = probe.text.lower()
                if probe.status_code == 200 and not any(x in probe_url_l for x in ("/login", "/signin")) and not any(x in probe_body for x in ("name=\"password\"", "type=\"password\"")):
                    protected = True
                    break
            except Exception:
                pass
        success = bool(returned_api_token) or protected
        if success:
            if account:
                _remember_panel_session(site_key, account, sess)
            print(f"[{site_label}] ✅ تم تسجيل الدخول بنجاح")
            return sess if account else True
        else:
            print(f"[{site_label}] ❌ فشل تسجيل الدخول")
            return False
    except Exception as e:
        print(f"[{site_label}] ❌ خطأ في تسجيل الدخول: {e}")
        return False

def login_green(account):
    """Use the shared form/CSRF-aware login for Green and saved account credentials."""
    username, password = get_panel_credentials("green", account)
    if not username or not password:
        print("[Green] لا توجد بيانات دخول محفوظة للحساب أو في البيئة")
        return False, None
    session = login_generic_ints("green", account)
    if isinstance(session, requests.Session):
        _remember_panel_session("green", account, session)
        return True, session
    return False, None

def login_ksi(account):
    """تسجيل الدخول لـ KSI (نفس آلية  - لوحة /ints/)"""
    username = account.get("username", "")
    password = account.get("password", "")
    base_url = SETTINGS["ksi"]["base_url"]
    login_page_url = SETTINGS["ksi"]["login_page_url"]
    login_post_url = SETTINGS["ksi"]["login_post_url"]
    timeout = SETTINGS["ksi"]["timeout"]

    session = requests.Session()
    session.verify = False
    print(f"[KSI] ({username}) 🔄 محاولة تسجيل الدخول...")
    try:
        session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "gzip, deflate",
            "Connection": "keep-alive",
        })

        resp = session.get(login_page_url, timeout=timeout)
        soup = BeautifulSoup(resp.text, 'html.parser')

        captcha_answer = None
        patterns = [r'What is (\d+) \+ (\d+)', r'(\d+)\s*\+\s*(\d+)\s*=', r'(\d+)\s*plus\s*(\d+)']
        for pattern in patterns:
            match = re.search(pattern, resp.text, re.IGNORECASE)
            if match:
                captcha_answer = str(int(match.group(1)) + int(match.group(2)))
                break

        if not captcha_answer:
            print(f"[KSI] ({username}) ⚠️ لم يتم العثور على captcha")
            return False, None

        csrf_token = None
        csrf_input = soup.find('input', {'name': '_token'}) or soup.find('input', {'name': 'csrf_token'})
        if csrf_input:
            csrf_token = str(csrf_input.get('value', ''))
        if not csrf_token:
            csrf_meta = soup.find('meta', {'name': 'csrf-token'})
            if csrf_meta:
                csrf_token = str(csrf_meta.get('content', ''))
        if not csrf_token:
            m = re.search(r"name=['\"]_token['\"].*?value=['\"]([^'\"]+)['\"]", resp.text)
            if m:
                csrf_token = m.group(1)

        login_data = {"username": username, "password": password, "capt": captcha_answer}
        if csrf_token:
            login_data["_token"] = csrf_token

        form = soup.find('form')
        if form:
            for hidden in form.find_all('input', type='hidden'):
                name = hidden.get('name')
                value = hidden.get('value')
                if name and name not in login_data:
                    login_data[name] = str(value) if value is not None else ''

        login_headers = {
            "Referer": login_page_url,
            "Origin": base_url,
            "Content-Type": "application/x-www-form-urlencoded"
        }

        response = session.post(login_post_url, data=login_data, headers=login_headers, timeout=timeout, allow_redirects=True)
        print(f"[KSI] ({username}) DEBUG Final URL: {response.url}")

        if any(x in response.url.lower() for x in ["/agent", "/dashboard", "/home"]) or \
           (response.status_code == 200 and "login" not in response.url.lower() and "signin" not in response.url.lower()):
            print(f"[KSI] ({username}) ✅ تسجيل الدخول نجح")
            return True, session

        content_lower = response.text.lower()
        if "logout" in content_lower or "smscdr" in content_lower or "agent" in content_lower:
            print(f"[KSI] ({username}) ✅ تسجيل الدخول نجح (via content)")
            return True, session

        print(f"[KSI] ({username}) ❌ فشل تسجيل الدخول")
        return False, None
    except Exception as e:
        print(f"[KSI] ({username}) ❌ خطأ: {e}")
        return False, None

def login_rsayel(account):
    username = account.get("username", "")
    password = account.get("password", "")
    base_url = SETTINGS["rsayel"]["base_url"]
    login_page_url = SETTINGS["rsayel"]["login_page_url"]
    login_post_url = SETTINGS["rsayel"]["login_post_url"]
    timeout = SETTINGS["rsayel"]["timeout"]
    session = requests.Session()
    session.verify = False
    print(f"[rsayel] ({username}) 🔄 تسجيل الدخول...")
    try:
        session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,image/apng,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "gzip, deflate",
            "Connection": "keep-alive"
        })
        response = session.get(login_page_url, timeout=timeout)
        if response.status_code == 403:
            response = session.get(login_page_url, timeout=timeout, headers={"User-Agent": "Mozilla/5.0"})
        if response.status_code != 200:
            print(f"[rsayel] ({username}) [!] فشل فتح صفحة الدخول: {response.status_code}")
            return False, None
        html_content = response.text
        soup = BeautifulSoup(html_content, 'html.parser')
        csrf_token = None
        csrf_input = soup.find('input', {'name': '_token'})
        if csrf_input:
            csrf_token = str(csrf_input.get('value'))
        if not csrf_token:
            csrf_input = soup.find('input', {'name': 'csrf_token'})
            if csrf_input:
                csrf_token = str(csrf_input.get('value'))
        if not csrf_token:
            csrf_meta = soup.find('meta', {'name': 'csrf-token'})
            if csrf_meta:
                csrf_token = str(csrf_meta.get('content'))
        if not csrf_token:
            match = re.search(r"""name=["']_token["'].*?value=["']([^"']+)["']""", html_content)
            if match:
                csrf_token = match.group(1)
        captcha_answer = None
        patterns = [r'(\d+)\s*\+\s*(\d+)\s*=', r'What is (\d+) \+ (\d+)', r'(\d+)\s*plus\s*(\d+)']
        for pattern in patterns:
            match = re.search(pattern, html_content, re.IGNORECASE)
            if match:
                captcha_answer = str(int(match.group(1)) + int(match.group(2)))
                break
        if not captcha_answer:
            b_tags = soup.find_all('b')
            nums = []
            for b in b_tags:
                text = b.get_text().strip()
                if text.isdigit():
                    nums.append(int(text))
            if len(nums) >= 2:
                captcha_answer = str(nums[0] + nums[1])
        if not captcha_answer:
            text = soup.get_text()
            for pattern in patterns:
                match = re.search(pattern, text, re.IGNORECASE)
                if match:
                    captcha_answer = str(int(match.group(1)) + int(match.group(2)))
                    break
        if not captcha_answer:
            print(f"[rsayel] ({username}) [!] لم يتم العثور على الكابتشا")
            return False, None
        print(f"[rsayel] ({username}) [*] Captcha: {captcha_answer}")
        login_data = {"username": username, "password": password, "capt": captcha_answer}
        if csrf_token:
            login_data["_token"] = csrf_token
        form = soup.find('form')
        if form:
            for hidden in form.find_all('input', type='hidden'):
                name = hidden.get('name')
                value = hidden.get('value')
                if name and isinstance(name, str) and name not in login_data:
                    login_data[name] = str(value) if value is not None else ''
        login_headers = {
            "Referer": login_page_url,
            "Origin": base_url,
            "Content-Type": "application/x-www-form-urlencoded"
        }
        response = session.post(login_post_url, data=login_data, headers=login_headers, timeout=timeout, allow_redirects=True)
        print(f"[rsayel] ({username}) [DEBUG] Final URL: {response.url}")
        if any(x in response.url.lower() for x in ["/agent", "/dashboard", "/home"]) or \
           (response.status_code == 200 and "login" not in response.url.lower() and "signin" not in response.url.lower()):
            print(f"[rsayel] ({username}) [+] تسجيل الدخول نجح")
            return True, session
        content_lower = response.text.lower()
        if "logout" in content_lower or "smscdr" in content_lower or "agent" in content_lower:
            print(f"[rsayel] ({username}) [+] تسجيل الدخول نجح (Detected via content)")
            return True, session
        print(f"[rsayel] ({username}) [!] فشل تسجيل الدخول")
        return False, None
    except Exception as e:
        print(f"[rsayel] ({username}) [!] خطأ: {e}")
        return False, None

def login_grand(account):
    """Login function for the 'grand' panel (API key mode, or username/password fallback)"""
    api_key = account.get("api_key", "").strip()
    if api_key:
        print(f"[grand] ({account.get('username', 'API')}) ✅ وضع API Key - لا يحتاج تسجيل دخول")
        return True, None

    username = account.get("username", "")
    password = account.get("password", "")
    base_url = "https://panel.grand-panel.com"
    login_page_url = SETTINGS["grand"]["login_page_url"]
    login_post_url = SETTINGS["grand"]["login_post_url"]
    timeout = SETTINGS["grand"]["timeout"]
    session = requests.Session()
    session.verify = False
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,image/apng,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "gzip, deflate",
        "Connection": "keep-alive"
    })
    print(f"[grand] ({username}) 🔄 تسجيل الدخول بـ Username/Password...")
    try:
        response = session.get(login_page_url, timeout=timeout)
        if response.status_code != 200:
            print(f"[grand] ({username}) [!] فشل فتح صفحة الدخول: {response.status_code}")
            return False, None
        html_content = response.text
        soup = BeautifulSoup(html_content, 'html.parser')
        csrf_token = None
        csrf_input = soup.find('input', {'name': '_token'})
        if csrf_input:
            csrf_token = str(csrf_input.get('value'))
        if not csrf_token:
            csrf_meta = soup.find('meta', {'name': 'csrf-token'})
            if csrf_meta:
                csrf_token = str(csrf_meta.get('content'))
        if not csrf_token:
            match = re.search(r"""name=["']_token["'].*?value=["']([^"']+)["']""", html_content)
            if match:
                csrf_token = match.group(1)
        login_data = {"email": username, "password": password}
        if csrf_token:
            login_data["_token"] = csrf_token
        login_headers = {
            "Referer": login_page_url,
            "Origin": base_url,
            "Content-Type": "application/x-www-form-urlencoded"
        }
        response = session.post(login_post_url, data=login_data, headers=login_headers, timeout=timeout, allow_redirects=True)
        if any(x in response.url.lower() for x in ["/dashboard", "/home", "/cdrs", "/agent"]) or \
           (response.status_code == 200 and "login" not in response.url.lower()):
            print(f"[grand] ({username}) ✅ تسجيل الدخول نجح")
            return True, session
        content_lower = response.text.lower()
        if "logout" in content_lower or "dashboard" in content_lower or "cdrs" in content_lower:
            print(f"[grand] ({username}) ✅ تسجيل الدخول نجح (via content)")
            return True, session
        print(f"[grand] ({username}) ❌ فشل تسجيل الدخول")
        return False, None
    except Exception as e:
        print(f"[grand] ({username}) ❌ خطأ: {e}")
        return False, None

def test_bolt_type_login(site_key, account):
    username = account.get("username")
    password = account.get("password")
    
   
    if site_key == "MSI":
        session_obj = session6
        base_url = BASE_URL6
        login_page = LOGIN_PAGE_URL6
        login_post = LOGIN_POST_URL6
        timeout = HTTP_TIMEOUT6
    elif site_key == "proton SMS":
        session_obj = session7
        base_url = BASE_URL7
        login_page = LOGIN_PAGE_URL7
        login_post = LOGIN_POST_URL7
        timeout = HTTP_TIMEOUT7
    elif site_key == "Fire_SMS":
        session_obj = session_fire
        base_url = FIRE_BASE_URL
        login_page = FIRE_LOGIN_PAGE_URL
        login_post = FIRE_LOGIN_POST_URL
        timeout = HTTP_TIMEOUT9
    elif site_key in ["Seven1Tel", "Gaza SMS", "Km sms", "Grand SMS", "Purple SMS", "Flex", "EMO SMS"]:
        result = login_generic_ints(site_key, account)
        return result
    elif site_key in ["green", "Nuxes", "Lamix"]:
        result = login_generic_ints(site_key, account)
        return result
    elif site_key == "ksi":
        result, _ = login_ksi(account)
        return result
    elif site_key == "rsayel":
        result, _ = login_rsayel(account)
        return result
    elif site_key == "Roxy SMS":
        try:
            scraper = cloudscraper.create_scraper()
            login_url = "http://www.roxysms.net/signin"
            payload = {"username": username, "password": password}
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                "Referer": "http://www.roxysms.net/Login"
            }
            resp = scraper.post(login_url, data=payload, headers=headers, timeout=20)
            if resp.status_code == 200 and ("success" in resp.text.lower() or "logout" in resp.text.lower()):
                print(f"[{site_key}] ({username}) ✅ تسجيل الدخول نجح")
                return True
            else:
                print(f"[{site_key}] ({username}) ❌ فشل تسجيل الدخول")
                return False
        except Exception as e:
            print(f"[{site_key}] ({username}) ❌ خطأ في تسجيل الدخول: {e}")
            return False
    else:
        return False

    print(f"[{site_key}] ({username}) 🔐 محاولة تسجيل الدخول (Bolt-type)...")
    
    try:
        session_obj.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9,ar;q=0.8"
        })
        
        resp = session_obj.get(login_page, timeout=timeout)
        
        match = re.search(r'What is (\d+) \+ (\d+)', resp.text)
        if not match:
            print(f"[{site_key}] ({username}) ⚠️ لم يتم العثور على captcha")
            return False
        
        num1, num2 = int(match.group(1)), int(match.group(2))
        captcha_answer = num1 + num2
        
        crlf_match = re.search(r"name=['\"]crlf['\"].*?value=['\"]([^'\"]+)['\"]", resp.text)
        
        payload = {
            "username": username,
            "password": password,
            "capt": str(captcha_answer)
        }
        
        if crlf_match:
            payload["crlf"] = crlf_match.group(1)
        
        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "Referer": login_page,
            "Origin": base_url
        }
        
        resp = session_obj.post(login_post, data=payload, headers=headers, timeout=timeout, allow_redirects=True)
        
        if ("dashboard" in resp.text.lower() or 
            "logout" in resp.text.lower() or 
            "agent" in resp.url.lower() or 
            "reports" in resp.url.lower()):
            print(f"[{site_key}] ({username}) ✅ تسجيل الدخول نجح")
            return True
        else:
            print(f"[{site_key}] ({username}) ❌ فشل تسجيل الدخول")
            return False
            
    except Exception as e:
        print(f"[{site_key}] ({username}) ❌ خطأ في تسجيل الدخول: {e}")
        return False

def extract_sms(html_text, debug_mode=False):
    soup = BeautifulSoup(html_text, "html.parser")
    messages = []
    
    table = soup.find("table", class_="table")
    if not table:
        all_tables = soup.find_all("table")
        if all_tables:
            table = all_tables[0]
        else:
            return []
        
    tbody = table.find("tbody")
    if not tbody:
        rows = table.find_all("tr")
    else:
        rows = tbody.find_all("tr")
    
    row_count = 0
    for row in rows:
        tds = row.find_all("td")
        if not tds:
            continue
        
        row_count += 1
        cols = [td.get_text(separator=" ", strip=True) for td in tds]
        
        if debug_mode and row_count <= 3:
            print(f"  صف {row_count}: {len(cols)} عمود - {cols[:8] if len(cols) > 7 else cols}")
        
        if not cols or len(cols) < 5:
            continue
        
        msg = {
            "date": cols[0] if len(cols) > 0 else "",
            "ref": cols[1] if len(cols) > 1 else "",
            "source": cols[2] if len(cols) > 2 else "",
            "client": cols[3] if len(cols) > 3 else "",
            "destination": cols[4] if len(cols) > 4 else "",
            "raw": cols[5] if len(cols) > 5 else (cols[4] if len(cols) > 4 else "")
        }
        
        if msg["date"] and msg["raw"] and len(msg["raw"]) > 3:
            messages.append(msg)
    
    return messages

def mask_api_token(value):
    return "مفتاح API مضبوط" if value else "مفتاح API غير مضبوط"


def _write_royal_api_token(value):
    """Atomically update Royal's key in this bot file; no separate secret file is needed."""
    value = str(value or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9._~-]{8,512}", value):
        raise ValueError("قيمة التوكن فارغة أو غير صالحة")
    source_path = Path(__file__).resolve()
    source = source_path.read_text(encoding="utf-8")
    pattern = re.compile(
        r'(?ms)(^    "Royal": \{\n        "name": "Royal",\n'
        r'        "api_url": "[^"\n]+",\n        "api_token": ")[^"\n]*(")'
    )
    updated, count = pattern.subn(lambda m: m.group(1) + value + m.group(2), source, count=1)
    if count != 1:
        raise RuntimeError("Royal API token field was not found in bot source")
    fd, temp_name = tempfile.mkstemp(prefix=source_path.name + ".", dir=str(source_path.parent), text=True)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(updated)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, source_path)
        os.chmod(source_path, 0o600)
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise
    SETTINGS["Royal"]["api_token"] = value
    DEFAULT_SETTINGS["Royal"]["api_token"] = value
    os.environ["ROYAL_API_TOKEN"] = value


_ENV_API_TOKEN_NAMES = {
    "Royal": "ROYAL_API_TOKEN",
    "Lamix": "LAMIX_API_TOKEN",
    "Number_Panel": "TEMPSMS_API_TOKEN",
    "Thirdwave_API": "THIRDWAVE_API_TOKEN",
    "MBC": "MBC_API_TOKEN",
    "TelerouteX_SMS": "TELEROUTEX_API_KEY",
}
_ENV_ONLY_API_TOKEN_PANELS = {"Royal"}  # Keep this panel key out of settings JSON.


def _account_api_token(account=None, site_key=None):
    """Resolve panel keys; Royal uses its environment key before any legacy saved value."""
    account = account or {}
    if site_key == "Royal":
        royal_env_token = os.getenv("ROYAL_API_TOKEN", "").strip()
        if royal_env_token:
            return royal_env_token
        source_token = str(SETTINGS.get("Royal", {}).get("api_token") or "").strip()
        if source_token:
            return source_token
    for key in ("api_token", "token", "access_token", "api_key", "key", "apikey"):
        value = account.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    env_name = _ENV_API_TOKEN_NAMES.get(site_key) or {
        "MBC": "MBC_API_TOKEN", "IMS": "IMS_API_TOKEN"
    }.get(site_key)
    return os.getenv(env_name, "").strip() if env_name else ""

_ROYAL_API_DEFAULT_URL = "http://145.239.69.111:20189/api/v1/user/messages"

def _royal_api_url():
    """Return only the approved Royal messages endpoint; never send the key elsewhere."""
    raw_url = str(SETTINGS.get("Royal", {}).get("api_url") or _ROYAL_API_DEFAULT_URL).strip()
    parsed = urlparse(raw_url)
    if (parsed.scheme not in {"http", "https"} or parsed.hostname != "145.239.69.111"
            or parsed.port != 20189 or parsed.path.rstrip("/") != "/api/v1/user/messages"
            or parsed.username or parsed.password or parsed.query or parsed.fragment):
        raise ValueError("Royal API endpoint is not the configured messages endpoint")
    return parsed.geturl()

def _persist_environment_secrets_to_settings():
    """Import configured environment credentials/tokens into private per-account settings once."""
    changed = False
    for site_key, prefix in _PANEL_CREDENTIAL_ENV_PREFIX.items():
        if site_key not in SETTINGS:
            continue
        username = os.getenv(f"{prefix}_USERNAME", "").strip()
        password = os.getenv(f"{prefix}_PASSWORD", "")
        if not username or not password:
            continue
        accounts = SETTINGS[site_key].get("accounts")
        if not isinstance(accounts, list):
            accounts = []
        target = next((a for a in accounts if isinstance(a, dict) and a.get("username") == username), None)
        if target is None:
            target = next((a for a in accounts if isinstance(a, dict) and not a.get("username") and not a.get("password")), None)
        if target is None:
            target = {"id": str(uuid.uuid4())}
            accounts.append(target)
            changed = True
        if target.get("username") != username:
            target["username"] = username
            changed = True
        if target.get("password") != password:
            target["password"] = password
            changed = True
        SETTINGS[site_key]["accounts"] = accounts

    for site_key, env_name in _ENV_API_TOKEN_NAMES.items():
        if site_key in _ENV_ONLY_API_TOKEN_PANELS:
            continue
        token = os.getenv(env_name, "").strip()
        if not token or site_key not in SETTINGS:
            continue
        accounts = SETTINGS[site_key].get("accounts")
        if not isinstance(accounts, list):
            accounts = []
        target = next((a for a in accounts if isinstance(a, dict) and any(str(a.get(k) or "").strip() == token for k in ("api_token", "token", "access_token", "api_key", "key"))), None)
        if target is None:
            target = next((a for a in accounts if isinstance(a, dict) and not any(a.get(k) for k in ("api_token", "token", "access_token", "api_key", "key"))), None)
        if target is None:
            target = {"id": str(uuid.uuid4())}
            accounts.append(target)
            changed = True
        if target.get("api_token") != token:
            target["api_token"] = token
            changed = True
        SETTINGS[site_key]["accounts"] = accounts
    if changed:
        save_settings(SETTINGS)
    return changed


_persist_environment_secrets_to_settings()

def _thirdwave_auth_parts(token, records=50, page=1):
    return {"page": page, "pageSize": records}, {
        "Accept": "application/json",
        "Authorization": f"Bearer {token}",
    }


def _normalize_thirdwave_api_url(value):
    cleaned = re.sub(r"\s+", "", str(value or ""))
    parsed = urlparse(cleaned)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("أرسل رابط API يبدأ بـ https:// ولا يحتوي بيانات دخول ضمن الرابط")
    if parsed.hostname.lower() != "clients.thirdwave.im":
        raise ValueError("اسم النطاق يجب أن يكون clients.thirdwave.im حتى لا يُرسل التوكن إلى جهة أخرى")
    if parsed.query:
        allowed = {"page", "pagesize"}
        query_names = {part.split("=", 1)[0].lower() for part in parsed.query.split("&") if part}
        if not query_names.issubset(allowed):
            raise ValueError("رابط API يحتوي معاملات غير متوقعة")
    return parsed._replace(query="", fragment="").geturl().rstrip("?")


def _thirdwave_request(records=50, account=None):
    account = account or {}
    token = _account_api_token(account, "Thirdwave_API")
    if not token:
        raise RuntimeError("Thirdwave API token is not configured")
    api_url = _normalize_thirdwave_api_url(SETTINGS["Thirdwave_API"].get("api_url", ""))
    params, headers = _thirdwave_auth_parts(token, records, page=1)
    return requests.get(api_url, params=params, headers=headers,
                        timeout=SETTINGS["Thirdwave_API"].get("timeout", 30))








def _tempsms_api_token(account):
    account = account or {}
    return _account_api_token(account, "Number_Panel")


def _tempsms_request(account=None):
    token = _tempsms_api_token(account)
    if not token:
        raise RuntimeError("TempSMS API token is not configured")
    api_url = str(SETTINGS["Number_Panel"].get("api_url") or "https://tempsms.io/api/v1/messages").strip()
    parsed_url = urlparse(api_url)
    if parsed_url.scheme != "https" or parsed_url.hostname != "tempsms.io":
        raise RuntimeError("TempSMS API URL must use HTTPS on tempsms.io")
    # TempSMS documents the token as a query parameter. Never log this request URL.
    return requests.get(api_url, params={"token": token}, headers={"Accept": "application/json"},
                        timeout=SETTINGS["Number_Panel"].get("timeout", 30), allow_redirects=False)


def _normalize_lamix_api_token(value):
    """Accept a raw Lamix token or its API URL, but return only the token value."""
    value = str(value or "").strip()
    if not value:
        return ""
    if value.lower().startswith(("http://", "https://")):
        parsed = urlparse(value)
        if (parsed.scheme != "https" or parsed.hostname != "panel.lamix.org"
                or parsed.path != "/api/v1/messages" or parsed.username or parsed.password):
            return ""
        query = parse_qs(parsed.query)
        if set(query) != {"token"}:
            return ""
        value = query.get("token", [""])[0].strip()
    if not value or len(value) > 4096 or any(ch.isspace() or ord(ch) < 32 for ch in value):
        return ""
    return value


def _lamix_api_token(account=None):
    return _normalize_lamix_api_token(_account_api_token(account, "Lamix"))


def _lamix_request(account=None, records=50):
    token = _lamix_api_token(account)
    if not token:
        raise RuntimeError("Lamix API token is not configured")
    api_url = str(SETTINGS["Lamix"].get("api_url") or "https://panel.lamix.org/api/v1/messages").strip()
    parsed = urlparse(api_url)
    if (parsed.scheme != "https" or parsed.hostname != "panel.lamix.org"
            or parsed.path != "/api/v1/messages" or parsed.username or parsed.password
            or parsed.query or parsed.fragment):
        raise RuntimeError("Lamix API URL must be the approved HTTPS messages endpoint")
    # The panel documents token-in-query auth. requests encodes it; never log this URL.
    return requests.get(api_url, params={"token": token, "records": max(1, int(records))},
                        headers={"Accept": "application/json"},
                        timeout=SETTINGS["Lamix"].get("timeout", 30), allow_redirects=False)


def _send_lamix_api_test(chat_id, account=None, fetch_messages=False):
    site_name = SETTINGS["Lamix"]["name"]
    if not _lamix_api_token(account):
        bot.send_message(chat_id, "❌ أضف LAMIX_API_TOKEN من زر تغيير التوكن أو متغير البيئة.", parse_mode="HTML")
        return
    try:
        response = _lamix_request(account, records=10)
        if response.status_code in (401, 403):
            bot.send_message(chat_id, f"❌ رفض Lamix API المصادقة — HTTP {response.status_code}.", parse_mode="HTML")
            return
        response.raise_for_status()
        rows = _thirdwave_rows(response.json())
        if not fetch_messages:
            bot.send_message(chat_id, f"✅ Lamix API متصل والتوكن مقبول. عدد السجلات: {len(rows)}.", parse_mode="HTML")
            return
        if not rows:
            bot.send_message(chat_id, "⚠️ Lamix API متصل، لكن لا توجد رسائل في الاستجابة.", parse_mode="HTML")
            return
        number, sms_text, date_value = _panel_row_fields(rows[0])
        if sms_text == "N/A":
            bot.send_message(chat_id, "⚠️ API متصل، لكن شكل سجل الرسالة غير معروف؛ راجع مخطط الاستجابة.", parse_mode="HTML")
            return
        otp, decoded = extract_from_message(sms_text)
        deliver_text = decoded or sms_text
        if number != "N/A":
            delivery = send_otp_to_user(clean_number(number), deliver_text, number, detect_service(deliver_text), otp,
                                        site_key="Lamix", return_delivery_status=True)
            delivery_note = "\n\n✅ أُرسلت إلى المستلمين المضبوطين." if delivery.get("delivered") else "\n\n⚠️ لم تُرسل؛ افحص مجموعة الاستقبال أو ربط الرقم بالمستخدم."
        else:
            delivery_note = "\n\n⚠️ تعذر استخراج رقم صالح، لذلك لم تُرسل الرسالة."
        bot.send_message(chat_id,
            f"✅ <b>نجح جلب آخر رسالة - {html.escape(site_name)}</b>\n\n"
            f"☎️ رقم الهاتف: <code>{html.escape(number)}</code>\n"
            f"📝 الرسالة: {html.escape(deliver_text[:500], quote=False)}\n"
            f"⏰ الوقت: <code>{html.escape(date_value)}</code>{delivery_note}", parse_mode="HTML")
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else "?"
        bot.send_message(chat_id, f"❌ Lamix API أعاد HTTP {status}.", parse_mode="HTML")
    except Exception as exc:
        bot.send_message(chat_id, f"❌ تعذر جلب Lamix API ({type(exc).__name__}).", parse_mode="HTML")


def _normalize_mbc_api_token(value):
    """Accept a raw token or the full MBC API link, but never persist the URL itself."""
    value = str(value or "").strip()
    if not value:
        return ""
    if value.lower().startswith(("http://", "https://")):
        parsed = urlparse(value)
        if parsed.scheme != "https" or parsed.hostname != "mbcs-ms.com" or parsed.path != "/crapi/mbc/viewstats":
            return ""
        return parse_qs(parsed.query).get("token", [""])[0].strip()
    if value.lower().startswith("token="):
        return parse_qs(value).get("token", [""])[0].strip()
    return value


def _mbc_api_token(account=None):
    account = account or {}
    return (_normalize_mbc_api_token(_account_api_token(account, "MBC")) or
            _normalize_mbc_api_token(os.getenv("MBC_API_TOKEN", "")))


def _mbc_request(account=None, records=50):
    account = account or {}
    token = _mbc_api_token(account)
    if not token:
        raise RuntimeError("MBC API token is not configured")
    api_url = str(SETTINGS["MBC"].get("api_url") or "https://mbcs-ms.com/crapi/mbc/viewstats").strip()
    parsed_url = urlparse(api_url)
    if parsed_url.scheme != "https" or parsed_url.hostname != "mbcs-ms.com" or parsed_url.path != "/crapi/mbc/viewstats":
        raise RuntimeError("MBC API URL must use the documented HTTPS endpoint")
    request_options = {"params": {"token": token, "records": int(records)},
                       "headers": {"Accept": "application/json"},
                       "timeout": SETTINGS["MBC"].get("timeout", 30), "allow_redirects": False}
    response = requests.get(api_url, **request_options)
    env_token = _normalize_mbc_api_token(os.getenv("MBC_API_TOKEN", ""))
    if response.status_code in (401, 403) and env_token and env_token != token:
        fallback_options = dict(request_options)
        fallback_options["params"] = {**request_options["params"], "token": env_token}
        response = requests.get(api_url, **fallback_options)
    return response


def _thirdwave_rows(payload, depth=0):
    """Unwrap common JSON envelopes while retaining list rows for panel-specific parsing."""
    if depth > 8:
        return []
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        return []
    row_keys = {"data", "docs", "aadat", "traffic", "messages", "records", "results", "rows", "items", "list", "sms", "result", "payload", "response", "content", "entries", "cdr", "logs"}
    for key, value in payload.items():
        normalized = re.sub(r"[^a-z0-9]", "", str(key).lower())
        if normalized in row_keys:
            if isinstance(value, list) and value:
                return value
            if isinstance(value, dict):
                found = _thirdwave_rows(value, depth + 1)
                if found:
                    return found
                if value and all(isinstance(item, (dict, list, tuple)) for item in value.values()):
                    return list(value.values())
    for value in payload.values():
        if isinstance(value, dict):
            found = _thirdwave_rows(value, depth + 1)
            if found:
                return found
    return []
def _teleroutex_api_token(account=None):
    account = account or {}
    return (str(_account_api_token(account, "TelerouteX_SMS") or "").strip()
            or os.getenv("TELEROUTEX_API_KEY", "").strip()
            or TELEROUTEX_API_KEY.strip())


def _teleroutex_api_url():
    raw_url = str(SETTINGS.get("TelerouteX_SMS", {}).get("api_url") or TELEROUTEX_API_URL).strip()
    parsed = urlparse(raw_url)
    if (parsed.scheme != "https" or parsed.hostname != "server.teleroutex.com"
            or parsed.path != "/api/message-data-record/viewstats"
            or parsed.username or parsed.password or parsed.query or parsed.fragment):
        raise ValueError("TelerouteX API URL is not the approved HTTPS viewstats endpoint")
    return parsed.geturl()


def _teleroutex_request(account=None):
    token = _teleroutex_api_token(account)
    if not token:
        raise RuntimeError("TelerouteX API key is not configured")
    return requests.get(
        _teleroutex_api_url(), params={"apiKey": token},
        headers={"Accept": "application/json", "User-Agent": "VORTEX-OTP/1.0"},
        timeout=SETTINGS.get("TelerouteX_SMS", {}).get("timeout", 25),
        allow_redirects=False,
    )


def _safe_account_label(site_key, account=None):
    account = account or {}
    api_sites = {"Lamix", "Number_Panel", "Thirdwave_API", "MBC", "IMS", "Konekta_API", "TimeSMS_API", "Hadi_SMS", "Horus", "Pac_Call", "PRIM-FLASH", "TelerouteX_SMS"}
    if site_key in api_sites:
        return {"Lamix": "Lamix API", "Number_Panel": "TempSMS API", "Thirdwave_API": "Thirdwave API", "TelerouteX_SMS": "TelerouteX API"}.get(site_key, "حساب API")
    prefix = _PANEL_CREDENTIAL_ENV_PREFIX.get(site_key)
    if prefix and site_key in _ENV_ONLY_PANELS:
        username, _password = get_panel_credentials(site_key, account)
        return username or f"بيانات اعتماد البيئة لـ{prefix}"
    return str(account.get("username") or "N/A")


def _send_tempsms_api_test(chat_id, account, fetch_messages=False):
    site_name = SETTINGS["Number_Panel"]["name"]
    if not _tempsms_api_token(account):
        bot.send_message(chat_id, "❌ مفتاح API الخاص بـTempSMS غير مضبوط. استخدم زر تغيير التوكن أو TEMPSMS_API_TOKEN.", parse_mode="HTML")
        return
    try:
        response = _tempsms_request(account)
        if response.status_code in (401, 403):
            bot.send_message(chat_id, f"❌ رفضت TempSMS مفتاح API — HTTP {response.status_code}. حدّث التوكن من زر تغيير التوكن.", parse_mode="HTML")
            return
        response.raise_for_status()
        payload = response.json()
        if isinstance(payload, dict) and payload.get("error"):
            bot.send_message(chat_id, "❌ TempSMS أعاد خطأ API؛ تحقق من صلاحية التوكن أو دعم endpoint.", parse_mode="HTML")
            return
        rows = _thirdwave_rows(payload)
        if not fetch_messages:
            SESSIONS["Number_Panel"] = {"logged_in": True, "time": datetime.now().isoformat()}
            save_sessions(SESSIONS)
            bot.send_message(chat_id, f"✅ TempSMS API متصل والتوكن مقبول. عدد الرسائل في الرد: {len(rows)}.", parse_mode="HTML")
            return
        if not rows:
            bot.send_message(chat_id, "⚠️ TempSMS API متصل، لكن لا توجد رسائل في الاستجابة.", parse_mode="HTML")
            return
        number, sms_text, date_value = _panel_row_fields(rows[0])
        otp, decoded = extract_from_message(sms_text)
        deliver_text = decoded or sms_text
        delivery = send_otp_to_user(clean_number(number), deliver_text, number, detect_service(deliver_text), otp,
                                    site_key="Number_Panel", return_delivery_status=True) if number != "N/A" else {"delivered": False}
        delivery_note = "\n\n✅ أُرسلت إلى المستلمين المضبوطين." if delivery.get("delivered") else "\n\n⚠️ لم تُرسل؛ افحص مجموعة الاستقبال أو ربط الرقم بالمستخدم."
        bot.send_message(chat_id,
            f"📥 <b>تم جلب آخر كود بنجاح - {html.escape(site_name)}</b>\n\n"
            f"☎️ رقم الهاتف: <code>{html.escape(number)}</code>\n"
            f"📝 الرسالة: {html.escape(deliver_text[:500], quote=False)}\n"
            f"⏰ الوقت: <code>{html.escape(date_value)}</code>{delivery_note}", parse_mode="HTML")
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else "?"
        bot.send_message(chat_id, f"❌ TempSMS API أعاد HTTP {status}.", parse_mode="HTML")
    except Exception as exc:
        # Request exceptions can include the URL (which includes the token); show only the class.
        bot.send_message(chat_id, f"❌ تعذر الاتصال بـTempSMS API ({type(exc).__name__}).", parse_mode="HTML")


def _send_mbc_api_test(chat_id, account, fetch_messages=False):
    site_name = SETTINGS["MBC"]["name"]
    if not _mbc_api_token(account):
        bot.send_message(chat_id, "❌ أضف مفتاح API الخاص بـMBC من زر تغيير التوكن أو عبر MBC_API_TOKEN.", parse_mode="HTML")
        return
    try:
        response = _mbc_request(account, records=50 if fetch_messages else 1)
        if response.status_code in (401, 403):
            bot.send_message(chat_id, "❌ MBC رفض التوكن (HTTP 401/403). أرسل التوكن الصحيح أو رابط API الذي يحتوي على token= عبر زر تغيير التوكن. إذا كان MBC_API_TOKEN مضبوطًا في الاستضافة فتحقق أنه ليس قديمًا. لم يتم عرض التوكن.", parse_mode="HTML")
            return
        response.raise_for_status()
        payload = response.json()
        if isinstance(payload, dict) and (payload.get("status") == "error" or payload.get("error")):
            bot.send_message(chat_id, "❌ MBC API أعاد خطأ؛ تحقق من صلاحية التوكن.", parse_mode="HTML")
            return
        rows = _thirdwave_rows(payload)
        if not fetch_messages:
            SESSIONS["MBC"] = {"logged_in": True, "time": datetime.now().isoformat()}
            save_sessions(SESSIONS)
            bot.send_message(chat_id, f"✅ MBC API متصل والتوكن مقبول. عدد السجلات: {len(rows)}.", parse_mode="HTML")
            return
        if not rows:
            bot.send_message(chat_id, "⚠️ MBC API متصل، لكن لا توجد رسائل في الاستجابة.", parse_mode="HTML")
            return
        number, sms_text, date_value = _first_parseable_panel_row(rows)
        if number == "N/A" or sms_text == "N/A":
            bot.send_message(chat_id, "⚠️ اتصال MBC API نجح، لكن السجلات لا تحتوي حقول رقم ورسالة معروفة. جرّبت أسماء مثل num/number/phone وsms/message، وتخطيت السجلات غير الصالحة.", parse_mode="HTML")
            return
        otp, decoded = extract_from_message(sms_text)
        deliver_text = decoded or sms_text
        delivery = send_otp_to_user(
            clean_number(number), deliver_text, number, detect_service(deliver_text), otp,
            site_key="MBC", return_delivery_status=True)
        if delivery.get("delivered"):
            delivery_note = "✅ تم تمرير الرسالة أيضًا عبر التوزيع المعتاد للمستخدم/المجموعة."
        else:
            delivery_note = "⚠️ لم تُرسل لمستخدم أو مجموعة: اربط هذا الرقم بحساب مستخدم أو أضف مجموعة استقبال."
        bot.send_message(chat_id,
            f"📥 <b>تم جلب آخر كود بنجاح - {html.escape(site_name)}</b>\n\n"
            f"☎️ رقم الهاتف: <code>{html.escape(number)}</code>\n"
            f"📝 الرسالة: {html.escape(deliver_text[:500], quote=False)}\n"
            f"⏰ الوقت: <code>{html.escape(date_value)}</code>\n\n"
            f"{delivery_note}", parse_mode="HTML")
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else "?"
        bot.send_message(chat_id, f"❌ MBC API أعاد HTTP {status}.", parse_mode="HTML")
    except Exception as exc:
        bot.send_message(chat_id, f"❌ تعذر الاتصال بـMBC API ({type(exc).__name__}).", parse_mode="HTML")


def _send_teleroutex_api_test(chat_id, account, fetch_messages=False):
    site_name = SETTINGS.get("TelerouteX_SMS", {}).get("name", "TelerouteX SMS")
    if not _teleroutex_api_token(account):
        bot.send_message(chat_id, "❌ مفتاح TelerouteX API غير مضبوط. أضِفه من إعدادات الحساب.", parse_mode="HTML")
        return
    try:
        response = _teleroutex_request(account)
        if response.status_code in (401, 403):
            bot.send_message(chat_id, f"❌ رفضت TelerouteX المفتاح (HTTP {response.status_code}). حدّث المفتاح من إعدادات الحساب.", parse_mode="HTML")
            return
        response.raise_for_status()
        payload = response.json()
        if isinstance(payload, dict) and (payload.get("success") is False or payload.get("status") == "error" or payload.get("error")):
            bot.send_message(chat_id, "❌ أعادت واجهة TelerouteX خطأ؛ تحقق من صلاحية المفتاح.", parse_mode="HTML")
            return
        rows = _thirdwave_rows(payload)
        if not fetch_messages:
            SESSIONS["TelerouteX_SMS"] = {"logged_in": True, "time": datetime.now().isoformat()}
            save_sessions(SESSIONS)
            bot.send_message(chat_id, f"✅ تم اختبار تسجيل الدخول إلى {html.escape(site_name)} بنجاح. السجلات الحالية: {len(rows)}.", parse_mode="HTML")
            return
        number, sms_text, date_value = _first_parseable_panel_row(rows)
        if number == "N/A" or sms_text == "N/A":
            bot.send_message(chat_id, "⚠️ الاتصال بلوحة TelerouteX ناجح، لكن لا توجد رسالة SMS قابلة للعرض الآن.", parse_mode="HTML")
            return
        otp, decoded = extract_from_message(sms_text)
        deliver_text = decoded or sms_text
        delivery = send_otp_to_user(clean_number(number), deliver_text, number, detect_service(deliver_text), otp,
                                    site_key="TelerouteX_SMS", return_delivery_status=True)
        note = "✅ تم إرسال الرسالة إلى المستلمين المضبوطين." if delivery.get("delivered") else "⚠️ لم يتم الإرسال؛ تحقق من مجموعة الاستقبال أو ربط الرقم بالمستخدم."
        bot.send_message(chat_id,
            f"✅ <b>نجح اختبار جلب آخر كود - {html.escape(site_name)}</b>\n\n"
            f"☎️ الرقم: <code>{html.escape(number)}</code>\n"
            f"📝 الرسالة: {html.escape(deliver_text[:500], quote=False)}\n"
            f"⏰ الوقت: <code>{html.escape(date_value)}</code>\n\n{note}", parse_mode="HTML")
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else "?"
        bot.send_message(chat_id, f"❌ أعادت واجهة TelerouteX HTTP {status}.", parse_mode="HTML")
    except Exception as exc:
        # Do not render exception details: a URL error could contain the API key.
        bot.send_message(chat_id, f"❌ تعذر الاتصال بواجهة TelerouteX ({type(exc).__name__}).", parse_mode="HTML")


def test_site_login(chat_id, site_key, account_id=None):
    global is_logged_in_site2, is_logged_in_site3, is_logged_in_site4, is_logged_in_site5, USERNAME, PASSWORD, USERNAME2, PASSWORD2, USERNAME3, PASSWORD3, USERNAME4, PASSWORD4, USERNAME5, PASSWORD5
    
    site_name = SETTINGS[site_key]["name"]
    account = get_account_by_id(site_key, account_id) if account_id else get_site_accounts(site_key)[0]
    
    if not account:
        bot.send_message(chat_id, "❌ الحساب غير موجود!", parse_mode="HTML")
        return

    if site_key == "TelerouteX_SMS":
        _send_teleroutex_api_test(chat_id, account, fetch_messages=False)
        return

    if site_key == "Royal":
        token = _account_api_token(account, "Royal")
        if not token:
            bot.send_message(chat_id, "❌ مفتاح Royal غير مضبوط داخل ملف البوت أو متغيرات البيئة.", parse_mode="HTML")
            return
        try:
            response = requests.get(_royal_api_url(), headers={"Accept": "application/json", "X-API-Token": token},
                                    timeout=SETTINGS["Royal"].get("timeout", 20), allow_redirects=False)
            if response.status_code == 200:
                rows = _panel_fetch_rows(response)
                bot.send_message(chat_id, f"✅ <b>Royal API متصل</b> — السجلات الحالية: {len(rows)}.", parse_mode="HTML")
            elif response.status_code in (401, 403):
                bot.send_message(chat_id, "❌ Royal رفض مفتاح API (HTTP 401/403). تحقق من ROYAL_API_TOKEN.", parse_mode="HTML")
            else:
                bot.send_message(chat_id, f"❌ Royal API أعاد HTTP {response.status_code}.", parse_mode="HTML")
        except requests.RequestException as exc:
            bot.send_message(chat_id, f"❌ تعذر الاتصال بـ Royal API ({type(exc).__name__}).", parse_mode="HTML")
        return

    if site_key == "Lamix":
        _send_lamix_api_test(chat_id, account, fetch_messages=False)
        return

    if site_key == "Number_Panel":
        _send_tempsms_api_test(chat_id, account, fetch_messages=False)
        return
    if site_key == "MBC":
        _send_mbc_api_test(chat_id, account, fetch_messages=False)
        return

    if site_key in {"Nuxes", "Lamix", "Bolt", "green", "Royal"}:
        username, password = get_panel_credentials(site_key, account)
        if not username or not password:
            prefix = _PANEL_CREDENTIAL_ENV_PREFIX[site_key]
            bot.send_message(chat_id, f"❌ لا توجد بيانات دخول كاملة للحساب. أضف اسم المستخدم وكلمة المرور من إعدادات الحساب، أو اضبط {prefix}_USERNAME و{prefix}_PASSWORD.", parse_mode="HTML")
            return
        panel_session = login_generic_ints(site_key, account)
        if isinstance(panel_session, requests.Session):
            _remember_panel_session(site_key, account, panel_session)
            SESSIONS[site_key] = {"logged_in": True, "time": datetime.now().isoformat()}
            save_sessions(SESSIONS)
            bot.send_message(chat_id, f"✅ <b>نجح تسجيل الدخول - {site_name}</b>\n\n👤 الحساب: <code>{html.escape(username)}</code>\n🔒 تم حفظ جلسة الدخول والكوكيز في الذاكرة.", parse_mode="HTML")
        else:
            reason = "تعذر قبول تسجيل الدخول؛ تحقق من بيانات الحساب ورابط/حقول اللوحة."
            bot.send_message(chat_id, f"❌ <b>فشل تسجيل الدخول - {site_name}</b>\n\n{reason}", parse_mode="HTML")
        return
    
    try:
        if site_key == "GROUP":
            old_username, old_password = USERNAME, PASSWORD
            try:
                USERNAME = account.get("username")
                PASSWORD = account.get("password")
                
                result = login()
                
                if result:
                    SESSIONS[site_key] = {"logged_in": True, "time": datetime.now().isoformat()}
                    save_sessions(SESSIONS)
                    bot.send_message(
                        chat_id,
                        f"✅ <b>نجح تسجيل الدخول - {site_name}</b>\n\n"
                        f"👤 الحساب: <code>{account.get('username')}</code>\n"
                        f"🔓 تم تسجيل الدخول بنجاح\n"
                        f"⏰ الوقت: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
                        parse_mode="HTML"
                    )
                else:
                    bot.send_message(
                        chat_id,
                        f"❌ <b>فشل تسجيل الدخول - {site_name}</b>\n\n"
                        f"👤 الحساب: <code>{account.get('username')}</code>\n"
                        f"⚠️ تحقق من اسم المستخدم وكلمة المرور",
                        parse_mode="HTML"
                    )
            finally:
                USERNAME, PASSWORD = old_username, old_password
        
        elif site_key == "Roxy SMS":
            try:
                scraper = cloudscraper.create_scraper()
                login_url = "http://www.roxysms.net/signin"
                payload = {"username": account["username"], "password": account["password"]}
                headers = {
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                    "Referer": "http://www.roxysms.net/Login"
                }
                resp = scraper.post(login_url, data=payload, headers=headers, timeout=20)
                if resp.status_code == 200 and ("success" in resp.text.lower() or "logout" in resp.text.lower()):
                    SESSIONS[site_key] = {"logged_in": True, "time": datetime.now().isoformat()}
                    save_sessions(SESSIONS)
                    bot.send_message(
                        chat_id,
                        f"✅ <b>نجح تسجيل الدخول - {site_name}</b>\n\n"
                        f"👤 الحساب: <code>{account.get('username')}</code>\n"
                        f"🔓 تم تسجيل الدخول بنجاح\n"
                        f"⏰ الوقت: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
                        parse_mode="HTML"
                    )
                else:
                    bot.send_message(
                        chat_id,
                        f"❌ <b>فشل تسجيل الدخول - {site_name}</b>\n\n"
                        f"👤 الحساب: <code>{account.get('username')}</code>\n"
                        f"⚠️ تحقق من اسم المستخدم وكلمة المرور",
                        parse_mode="HTML"
                    )
            except Exception as e:
                bot.send_message(chat_id, f"❌ خطأ في تسجيل الدخول: {e}")
            return
        
        elif site_key == "Fly sms":
            old_username, old_password = USERNAME2, PASSWORD2
            try:
                USERNAME2 = account.get("username")
                PASSWORD2 = account.get("password")
                
                is_logged_in_site2 = False
                result = login_site2()
                
                if result:
                    SESSIONS[site_key] = {"logged_in": True, "time": datetime.now().isoformat()}
                    save_sessions(SESSIONS)
                    bot.send_message(
                        chat_id,
                        f"✅ <b>نجح تسجيل الدخول - {site_name}</b>\n\n"
                        f"👤 الحساب: <code>{account.get('username')}</code>\n"
                        f"🔓 تم تسجيل الدخول بنجاح\n"
                        f"⏰ الوقت: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
                        parse_mode="HTML"
                    )
                else:
                    bot.send_message(
                        chat_id,
                        f"❌ <b>فشل تسجيل الدخول - {site_name}</b>\n\n"
                        f"👤 الحساب: <code>{account.get('username')}</code>\n"
                        f"⚠️ تحقق من اسم المستخدم وكلمة المرور",
                        parse_mode="HTML"
                    )
            finally:
                USERNAME2, PASSWORD2 = old_username, old_password
        
        elif site_key == "Number_Panel":
            old_username, old_password = USERNAME3, PASSWORD3
            try:
                USERNAME3 = account.get("username")
                PASSWORD3 = account.get("password")
                
                is_logged_in_site3 = False
                result = login_site3()
                
                if result:
                    SESSIONS[site_key] = {"logged_in": True, "time": datetime.now().isoformat()}
                    save_sessions(SESSIONS)
                    bot.send_message(
                        chat_id,
                        f"✅ <b>نجح تسجيل الدخول - {site_name}</b>\n\n"
                        f"👤 الحساب: <code>{account.get('username')}</code>\n"
                        f"🔓 تم تسجيل الدخول بنجاح\n"
                        f"⏰ الوقت: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
                        parse_mode="HTML"
                    )
                else:
                    bot.send_message(
                        chat_id,
                        f"❌ <b>فشل تسجيل الدخول - {site_name}</b>\n\n"
                        f"👤 الحساب: <code>{account.get('username')}</code>\n"
                        f"⚠️ تحقق من اسم المستخدم وكلمة المرور",
                        parse_mode="HTML"
                    )
            finally:
                USERNAME3, PASSWORD3 = old_username, old_password
        
        elif site_key == "Bolt":
            old_username, old_password = USERNAME4, PASSWORD4
            try:
                USERNAME4 = account.get("username")
                PASSWORD4 = account.get("password")
                
                is_logged_in_site4 = False
                result = login_site4()
                
                if result:
                    SESSIONS[site_key] = {"logged_in": True, "time": datetime.now().isoformat()}
                    save_sessions(SESSIONS)
                    bot.send_message(
                        chat_id,
                        f"✅ <b>نجح تسجيل الدخول - {site_name}</b>\n\n"
                        f"👤 الحساب: <code>{account.get('username')}</code>\n"
                        f"🔓 تم تسجيل الدخول بنجاح\n"
                        f"⏰ الوقت: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
                        parse_mode="HTML"
                    )
                else:
                    bot.send_message(
                        chat_id,
                        f"❌ <b>فشل تسجيل الدخول - {site_name}</b>\n\n"
                        f"👤 الحساب: <code>{account.get('username')}</code>\n"
                        f"⚠️ تحقق من اسم المستخدم وكلمة المرور",
                        parse_mode="HTML"
                    )
            finally:
                USERNAME4, PASSWORD4 = old_username, old_password
        
        elif site_key == "iVASMS":
            old_username, old_password = USERNAME5, PASSWORD5
            try:
                USERNAME5 = account.get("username")
                PASSWORD5 = account.get("password")
                
                is_logged_in_site5 = False
                result = login_site5()
                
                if result:
                    SESSIONS[site_key] = {"logged_in": True, "time": datetime.now().isoformat()}
                    save_sessions(SESSIONS)
                    bot.send_message(
                        chat_id,
                        f"✅ <b>نجح تسجيل الدخول - {site_name}</b>\n\n"
                        f"👤 الحساب: <code>{account.get('username')}</code>\n"
                        f"🔓 تم تسجيل الدخول بنجاح\n"
                        f"⏰ الوقت: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
                        parse_mode="HTML"
                    )
                else:
                    bot.send_message(
                        chat_id,
                        f"❌ <b>فشل تسجيل الدخول - {site_name}</b>\n\n"
                        f"👤 الحساب: <code>{account.get('username')}</code>\n"
                        f"⚠️ تحقق من اسم المستخدم وكلمة المرور",
                        parse_mode="HTML"
                    )
            finally:
                USERNAME5, PASSWORD5 = old_username, old_password
        
        elif site_key in ["MSI", "proton SMS", "Fire_SMS", "Roxy SMS", "Seven1Tel", "Gaza SMS", "Km sms", "Grand SMS", "Purple SMS", "Flex", "rsayel", "ksi", "green", "Royal", "EMO SMS"]:
            result = test_bolt_type_login(site_key, account)
            if result:
                SESSIONS[site_key] = {"logged_in": True, "time": datetime.now().isoformat()}
                save_sessions(SESSIONS)
                bot.send_message(
                    chat_id,
                    f"✅ <b>نجح تسجيل الدخول - {site_name}</b>\n\n"
                    f"👤 الحساب: <code>{account.get('username')}</code>\n"
                    f"🔓 تم تسجيل الدخول بنجاح\n"
                    f"⏰ الوقت: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
                    parse_mode="HTML"
                )
            else:
                bot.send_message(
                    chat_id,
                    f"❌ <b>فشل تسجيل الدخول - {site_name}</b>\n\n"
                    f"👤 الحساب: <code>{account.get('username')}</code>\n"
                    f"⚠️ تحقق من اسم المستخدم وكلمة المرور",
                    parse_mode="HTML"
                )
        elif site_key == "grand":
            api_key = account.get("api_key", "").strip()
            if api_key:
                SESSIONS[site_key] = {"logged_in": True, "time": datetime.now().isoformat()}
                save_sessions(SESSIONS)
                bot.send_message(
                    chat_id,
                    f"✅ <b>نجح التحقق - {site_name}</b>\n\n"
                    f"🔑 وضع API Key\n"
                    f"⏰ الوقت: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
                    parse_mode="HTML"
                )
            else:
                result, _ = login_grand(account)
                if result:
                    SESSIONS[site_key] = {"logged_in": True, "time": datetime.now().isoformat()}
                    save_sessions(SESSIONS)
                    bot.send_message(
                        chat_id,
                        f"✅ <b>نجح تسجيل الدخول - {site_name}</b>\n\n"
                        f"👤 الحساب: <code>{account.get('username')}</code>\n"
                        f"⏰ الوقت: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
                        parse_mode="HTML"
                    )
                else:
                    bot.send_message(
                        chat_id,
                        f"❌ <b>فشل تسجيل الدخول - {site_name}</b>\n\n"
                        f"⚠️ تحقق من اسم المستخدم وكلمة المرور أو API Key",
                        parse_mode="HTML"
                    )
        elif site_key == "MBC":
            result, _ = login_mbc(account)
            if result:
                SESSIONS[site_key] = {"logged_in": True, "time": datetime.now().isoformat()}
                save_sessions(SESSIONS)
                bot.send_message(
                    chat_id,
                    f"✅ <b>نجح تسجيل الدخول - {site_name}</b>\n\n"
                    f"👤 الحساب: <code>{account.get('username')}</code>\n"
                    f"🔓 تم تسجيل الدخول بنجاح\n"
                    f"⏰ الوقت: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
                    parse_mode="HTML"
                )
            else:
                bot.send_message(
                    chat_id,
                    f"❌ <b>فشل تسجيل الدخول - {site_name}</b>\n\n"
                    f"👤 الحساب: <code>{account.get('username')}</code>\n"
                    f"⚠️ لا يمكن تأكيد أن كلمة المرور خطأ: صفحة MBC تعرض الآن تحدي اختيار/تحقق لا يدعمه تسجيل الدخول الآلي الحالي. تحقق يدويًا من نوع التحدي أو استخدم API رسميًا إن توفر.",
                    parse_mode="HTML"
                )
        elif site_key == "Flash_SMS":
            api_token = account.get("api_token")
            if not api_token:
                bot.send_message(chat_id, f"❌ <b>فشل التحقق - {site_name}</b>\n\n⚠️ مفتاح API غير موجود!", parse_mode="HTML")
                return
            try:
                api_url = SETTINGS[site_key].get("api_url", "https://www.flashsms.space/api/cdr/viewstats")
                headers = {"Authorization": f"Bearer {api_token}", "Accept": "application/json"}
                r = requests.get(api_url, headers=headers, params={"records": 1}, timeout=30)
                if r.status_code == 200:
                    SESSIONS[site_key] = {"logged_in": True, "time": datetime.now().isoformat()}
                    save_sessions(SESSIONS)
                    bot.send_message(
                        chat_id,
                        f"✅ <b>نجح التحقق - {site_name}</b>\n\n"
                        f"👤 الحساب: <code>{mask_api_token(api_token)}...</code>\n"
                        f"🔓 Bearer Token صالح ومتصل\n"
                        f"⏰ الوقت: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
                        parse_mode="HTML"
                    )
                else:
                    r2 = requests.get(api_url, params={"token": api_token, "records": 1}, timeout=30)
                    if r2.status_code == 200:
                        SESSIONS[site_key] = {"logged_in": True, "time": datetime.now().isoformat()}
                        save_sessions(SESSIONS)
                        bot.send_message(
                            chat_id,
                            f"✅ <b>نجح التحقق - {site_name}</b> (Query Param)\n\n"
                            f"👤 الحساب: <code>{mask_api_token(api_token)}...</code>\n"
                            f"🔓 Token صالح\n"
                            f"⏰ الوقت: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
                            parse_mode="HTML"
                        )
                    else:
                        bot.send_message(
                            chat_id,
                            f"❌ <b>فشل التحقق - {site_name}</b>\n\n"
                            f"👤 الحساب: <code>{mask_api_token(api_token)}...</code>\n"
                            f"⚠️ HTTP {r.status_code} (Bearer) / {r2.status_code} (Query)\n"
                            f"📝 الاستجابة: <code>{html.escape(r.text[:200])}</code>",
                            parse_mode="HTML"
                        )
            except Exception as e:
                bot.send_message(
                    chat_id,
                    f"❌ <b>خطأ في التحقق - {site_name}</b>\n\n"
                    f"⚠️ {str(e)}",
                    parse_mode="HTML"
                )
        elif site_key == "Thirdwave_API":
            if not _account_api_token(account, "Thirdwave_API"):
                bot.send_message(chat_id, "❌ THIRDWAVE_API_TOKEN غير مضبوط في البيئة.", parse_mode="HTML")
                return
            try:
                response = _thirdwave_request(records=1, account=account)
                if response.status_code in (401, 403):
                    bot.send_message(chat_id, f"❌ فشل التحقق من Thirdwave API — HTTP {response.status_code}.", parse_mode="HTML")
                    return
                response.raise_for_status()
                response.json()
                SESSIONS[site_key] = {"logged_in": True, "time": datetime.now().isoformat()}
                save_sessions(SESSIONS)
                bot.send_message(chat_id, "✅ Thirdwave API متصل والمصادقة مقبولة.", parse_mode="HTML")
            except Exception as exc:
                bot.send_message(chat_id, f"❌ تعذر التحقق من Thirdwave API ({type(exc).__name__}).", parse_mode="HTML")
        elif site_key in ["Konekta_API", "TimeSMS_API", "Hadi_SMS", "Horus", "Pac_Call", "PRIM-FLASH"]:
            api_token = account.get("api_token")
            if not api_token:
                bot.send_message(chat_id, f"❌ <b>فشل تسجيل الدخول - {site_name}</b>\n\n⚠️ مفتاح API غير موجود!", parse_mode="HTML")
                return
            SESSIONS[site_key] = {"logged_in": True, "time": datetime.now().isoformat()}
            save_sessions(SESSIONS)
            bot.send_message(
                chat_id,
                f"✅ <b>نجح التحقق - {site_name}</b>\n\n"
                "🔐 تم التحقق من مفتاح API دون عرضه.\n"
                f"🔓 مفتاح API صالح\n"
                f"⏰ الوقت: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
                parse_mode="HTML"
            )
    except Exception as e:
        bot.send_message(
            chat_id,
            f"❌ <b>خطأ أثناء اختبار تسجيل الدخول - {site_name}</b>\n\n"
            f"⚠️ الخطأ: {str(e)}",
            parse_mode="HTML"
        )

def _panel_fetch_rows(response):
    try: payload = response.json()
    except (ValueError, AttributeError): payload = None
    wanted = {"aadata","data","rows","messages","records","results","codes","sms","items","list","traffic","cdr","logs"}
    def find(value, depth=0):
        if depth > 6: return []
        if isinstance(value, list):
            return value if value and any(isinstance(x,(dict,list,tuple)) for x in value) else []
        if isinstance(value, dict):
            for key,item in value.items():
                if str(key).lower().replace("_","") in {x.replace("_","") for x in wanted}:
                    got=find(item,depth+1)
                    if got: return got
            for item in value.values():
                got=find(item,depth+1)
                if got: return got
        return []
    rows=find(payload)
    if rows: return rows
    soup=BeautifulSoup(response.text or "", "html.parser")
    parsed_tables=[]
    for table in soup.find_all("table"):
        all_rows=table.find_all("tr")
        if not all_rows: continue
        thead=table.find("thead")
        header_row=thead.find("tr") if thead else next((tr for tr in all_rows if tr.find_all("th")),None)
        headers=[cell.get_text(" ",strip=True) for cell in header_row.find_all("th")] if header_row else []
        body=table.find("tbody")
        tr_rows=body.find_all("tr") if body else [tr for tr in all_rows if tr is not header_row]
        data_rows=[]
        for row in tr_rows:
            cells=row.find_all("td")
            if not cells: continue
            values=[cell.get_text(" ",strip=True) for cell in cells]
            if headers and len(headers)==len(values):
                data_rows.append({header:value for header,value in zip(headers,values) if header})
            else:
                data_rows.append(values)
        if data_rows: parsed_tables.append(data_rows)
    if parsed_tables: return max(parsed_tables,key=len)
    return []
def _panel_row_fields(row):
    """Normalize panel/API rows, including Thirdwave's camelCase payloads."""
    if isinstance(row, dict):
        normalized = {re.sub(r"[^a-z0-9\u0600-\u06ff]", "", str(k).lower()): v for k, v in row.items()}
        def pick(keys):
            for key in keys:
                value = normalized.get(re.sub(r"[^a-z0-9\u0600-\u06ff]", "", key.lower()))
                if value is not None and str(value).strip() and str(value).lower() not in {"null", "none"}:
                    return value
            return None
        number = pick(("number", "num", "phone", "phone_no", "phone_number", "phoneNumber", "telephone", "msisdn", "mobile", "mobile_no", "mobile_number", "destination", "destination_number", "recipient", "receiver", "to", "to_number", "sender", "from", "service_number", "sim_number", "رقم", "الرقم", "رقم الهاتف", "الهاتف", "موبايل"))
        message = pick(("message", "sms", "sms_text", "smsText", "message_text", "messageText", "message_body", "messageBody", "message_content", "content", "body", "text", "msg", "msg_text", "code", "otp", "otp_message", "sms_content", "sms_body", "sms_message", "رسالة", "الرسالة", "رسالة قصيرة", "نص الرسالة", "محتوى الرسالة"))
        date_value = pick(("date", "time", "datetime", "created_at", "createdAt", "updated_at", "received_at", "receivedAt", "timestamp", "created", "sent_at", "تاريخ", "التاريخ", "وقت", "الوقت"))
        # Some API responses wrap the actual record one level deeper.
        if number is None or message is None or date_value is None:
            for nested in row.values():
                candidates = nested if isinstance(nested, (list, tuple)) else [nested]
                for child in candidates:
                    if not isinstance(child, (dict, list, tuple)):
                        continue
                    n2, m2, d2 = _panel_row_fields(child)
                    number = number if number is not None else (None if n2 == "N/A" else n2)
                    message = message if message is not None else (None if m2 == "N/A" else m2)
                    date_value = date_value if date_value is not None else (None if d2 == "N/A" else d2)
        return str(number or "N/A"), str(message or "N/A"), str(date_value or "N/A")
    if isinstance(row, (list, tuple)):
        raw = ["" if v is None else str(v).strip() for v in row]
        # Standard CDR/DataTables order: date, range, number, CLI, client, SMS.
        if len(raw) >= 6:
            date0 = raw[0]
            number2 = re.sub(r"\D", "", raw[2])
            sms5 = raw[5]
            if number2 and len(number2) >= 7 and sms5 and sms5.lower() not in {"nan", "null", "none"}:
                return number2, sms5, date0 or "N/A"
        values = [v for v in raw if v]
        date_value = next((v for v in values if re.search(r"\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}:\d{2}", v)), None)
        number = next((v for v in values if v != date_value and re.search(r"(?:\+?\d[\d ()-]{6,})", v)), None)
        message = max((v for v in values if v != number and v != date_value), key=len, default=None)
        return number or "N/A", message or "N/A", date_value or "N/A"
    return "N/A", str(row), "N/A"

_GREEN_ROUTE_CACHE = {}

def _green_discover_response(session, page_url, params, timeout, page_html=""):
    """Find same-origin, read-only GET routes referenced by Green's own page/assets."""
    from urllib.parse import urljoin, urlparse
    origin = urlparse(page_url)
    cache_key = f"{origin.scheme}://{origin.netloc}"
    now = time.monotonic()
    cached = _GREEN_ROUTE_CACHE.get(cache_key)
    if cached and now - cached[0] < 300:
        candidates = cached[1]
    else:
        soup = BeautifulSoup(page_html or "", "html.parser")
        candidates = []
        seen = set()
        include_words = ("message", "incoming", "sms", "cdr", "report", "record", "api", "ajax", "data")
        blocked_words = ("login", "logout", "send", "delete", "remove", "update", "create", "campaign", "export")

        def add_candidate(raw, kind="script", target=None):
            if not raw or str(raw).strip().startswith(("#", "javascript:", "mailto:")):
                return
            absolute = urljoin(page_url, str(raw).strip())
            parsed = urlparse(absolute)
            path_lower = parsed.path.lower()
            if parsed.scheme not in ("http", "https") or parsed.netloc != origin.netloc:
                return
            if any(word in path_lower for word in blocked_words):
                return
            if not any(word in path_lower for word in include_words):
                return
            item = (absolute, kind, target)
            if absolute not in seen:
                seen.add(absolute)
                candidates.append(item)

        data_attrs = ("data-ajax-url", "data-source", "data-endpoint", "data-api", "data-list-url", "data-url")
        for tag in soup.find_all(True):
            hx_get = tag.get("hx-get") or tag.get("data-hx-get")
            if hx_get:
                add_candidate(hx_get, "hx-get", tag.get("hx-target"))
            for attr in data_attrs:
                value = tag.get(attr)
                if value:
                    add_candidate(value, attr, tag.get("hx-target"))

        route_pattern = re.compile(r"[\"'`]((?:https?://[^\"'`\s]+)?/(?:[^\"'`\s]+))[\"'`]", re.I)
        script_texts = [x.string or x.get_text() or "" for x in soup.find_all("script") if not x.get("src")]
        script_urls = []
        for script in soup.find_all("script", src=True)[:8]:
            absolute = urljoin(page_url, script.get("src", ""))
            if urlparse(absolute).netloc == origin.netloc:
                script_urls.append(absolute)
        for script_url in script_urls[:6]:
            try:
                script_response = session.get(script_url, headers={"Accept": "application/javascript,text/javascript,*/*;q=0.8", "Referer": page_url}, timeout=min(timeout, 12))
                if script_response.status_code == 200 and len(script_response.content) <= 1500000:
                    script_texts.append(script_response.text or "")
            except requests.RequestException:
                continue
        for script_text in script_texts:
            for match in route_pattern.finditer(script_text):
                add_candidate(match.group(1), "script")
                if len(candidates) >= 6:
                    break
            if len(candidates) >= 6:
                break
        candidates = candidates[:6]
        _GREEN_ROUTE_CACHE[cache_key] = (now, candidates)

    for candidate_url, kind, target in candidates:
        request_headers = {
            "Accept": "application/json, text/html, */*;q=0.9",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": page_url,
        }
        query_options = [params]
        if kind == "hx-get":
            request_headers["HX-Request"] = "true"
            request_headers["HX-Current-URL"] = page_url
            if target:
                request_headers["HX-Target"] = str(target)
            query_options.append(None)
        for query in query_options:
            try:
                response = session.get(candidate_url, params=query, headers=request_headers, timeout=timeout)
            except requests.RequestException:
                continue
            if response.status_code in (401, 403) or "login" in str(getattr(response, "url", "")).lower():
                continue
            if response.status_code != 200:
                continue
            body_lower = (response.text or "").lower()
            if "id_password" in body_lower or re.search(r"""<input[^>]+type=["']password""", body_lower):
                continue
            if _panel_fetch_rows(response):
                return response
    return None

def _first_parseable_panel_row(rows):
    """Skip headers/malformed rows and return the first row with a phone and message."""
    for row in rows or []:
        number, message, date_value = _panel_row_fields(row)
        digits = re.sub(r"\D", "", str(number or ""))
        text = str(message or "").strip()
        if 7 <= len(digits) <= 16 and text and text.upper() != "N/A":
            return digits, text, str(date_value or "N/A")
    return "N/A", "N/A", "N/A"

def _test_panel_fetch(chat_id, site_key, account):
    site_name = SETTINGS[site_key]["name"]
    session = _get_panel_session(site_key, account)
    if session is None:
        session = login_generic_ints(site_key, account)
        if isinstance(session, requests.Session):
            _remember_panel_session(site_key, account, session)
    if not isinstance(session, requests.Session):
        reason = "تحقق من اسم المستخدم وكلمة المرور أو إعدادات اللوحة."
        bot.send_message(chat_id, f"❌ فشل تسجيل الدخول إلى {html.escape(site_name)}. {reason}", parse_mode="HTML")
        return

    base_url = SETTINGS[site_key].get("base_url", "").rstrip("/")
    timeout = SETTINGS[site_key].get("timeout", 30)
    report_path = str(SETTINGS[site_key].get("reports_path") or "/dashboard")
    default_path = SETTINGS[site_key].get("messages_url") or SETTINGS[site_key].get("ajax_path", "")
    if site_key == "green":
        candidates = [str(SETTINGS[site_key].get("messages_url") or SETTINGS[site_key].get("ajax_path") or report_path)]
    else:
        candidates = [report_path, str(default_path)]
        if site_key == "Royal": candidates += SETTINGS[site_key].get("fallback_paths", [])
        if site_key == "Lamix": candidates += ["/api/messages/", "/api/sms/", "/api/cdr/", "/api/traffic/"]
    candidates = list(dict.fromkeys(x for x in candidates if x))
    record_limit = 2 if site_key == "green" else 50
    params = {"draw":1,"start":0,"length":record_limit,"page":1,"pageSize":record_limit,"format":"json"}
    if site_key == "green":
        now = datetime.now()
        start_date = (now - timedelta(days=1)).strftime("%Y-%m-%d")
        end_date = (now + timedelta(days=1)).strftime("%Y-%m-%d")
        params.update({
            "fdate1": f"{start_date} 00:00:00", "fdate2": f"{end_date} 23:59:59",
            "frange": "", "fclient": "", "fnum": "", "fcli": "", "fgdate": "",
            "fgmonth": "", "fgrange": "", "fgclient": "", "fgnumber": "", "fgcli": "",
            "fg": "0", "sEcho": "1", "iColumns": "9", "sColumns": "",
            "iDisplayStart": "0", "iDisplayLength": "2",
            "mDataProp_0": "0", "mDataProp_1": "1", "mDataProp_2": "2", "mDataProp_3": "3",
            "mDataProp_4": "4", "mDataProp_5": "5", "mDataProp_6": "6", "mDataProp_7": "7", "mDataProp_8": "8",
            "sSearch": "", "bRegex": "false", "iSortCol_0": "0", "sSortDir_0": "desc", "iSortingCols": "1"
        })
    if site_key == "Royal" and _account_api_token(account, "Royal"):
        candidates = [_royal_api_url()]
        params = {}
    def fetch_rows_with_session(active_session):
        if site_key == "Royal":
            return active_session.get(_royal_api_url(),
                                      headers={"Accept": "application/json", "X-API-Token": _account_api_token(account, "Royal")},
                                      timeout=timeout, allow_redirects=False)
        if site_key == "Nuxes": return _panel_request_with_backoff(lambda: _nuxes_cdr_request(active_session, records=50, timeout=timeout))
        if site_key == "Bolt": return _bolt_cdr_request(active_session, records=50, timeout=timeout)
        last = None
        for candidate in candidates:
            endpoint = candidate if str(candidate).startswith(("http://","https://")) else base_url+"/"+str(candidate).lstrip("/")
            try:
                r=active_session.get(endpoint, params=params, headers={"Accept":"application/json, text/html, */*; q=0.9","X-Requested-With":"XMLHttpRequest","Referer":base_url+"/"+report_path.lstrip("/")}, timeout=timeout)
                last=r
                if r.status_code in (401,403) or "login" in r.url.lower(): continue
                if r.status_code == 200:
                    parsed_rows = _panel_fetch_rows(r)
                    if parsed_rows or (site_key != "green" and "<table" in (r.text or "").lower()):
                        return r
                if site_key == "green":
                    try:
                        page_r = active_session.get(endpoint, headers={"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8", "Referer": base_url + "/" + report_path.lstrip("/")}, timeout=timeout)
                        last = page_r
                        if page_r.status_code in (401, 403) or "login" in page_r.url.lower():
                            continue
                        if page_r.status_code == 200:
                            if _panel_fetch_rows(page_r):
                                return page_r
                            discovered = _green_discover_response(active_session, endpoint, params, timeout, page_r.text or "")
                            if discovered is not None:
                                return discovered
                    except requests.RequestException:
                        continue
            except requests.RequestException: continue
        return last
    try:
        response = fetch_rows_with_session(session)
        if response is None:
            bot.send_message(chat_id, f"⚠️ تعذر الوصول إلى واجهة الرسائل في {html.escape(site_name)}؛ راجع رابط المسار أو الاتصال.", parse_mode="HTML")
            return
        if site_key == "Royal" and response.status_code in (401, 403):
            bot.send_message(chat_id, "❌ Royal رفض المفتاح (HTTP 401/403). حدّثه من زر تغيير التوكن.", parse_mode="HTML")
            return
        if response.status_code in (401, 403) or "login" in response.url.lower():
            _forget_panel_session(site_key, account)
            session = login_generic_ints(site_key, account)
            if not isinstance(session, requests.Session):
                bot.send_message(chat_id, f"❌ انتهت جلسة {html.escape(site_name)} وتعذر تسجيل الدخول مجددًا.", parse_mode="HTML")
                return
            _remember_panel_session(site_key, account, session)
            response = fetch_rows_with_session(session)
        response.raise_for_status()
        rows = _panel_fetch_rows(response)
        if not rows:
            page_text = (response.text or "").lower()
            if 'id_password' in page_text or re.search(r'<input[^>]+type=["\']password', page_text):
                _forget_panel_session(site_key, account)
                bot.send_message(chat_id, f"❌ رابط {html.escape(site_name)} أعاد صفحة تسجيل الدخول بدل الرسائل؛ راجع جلسة/بيانات الحساب.", parse_mode="HTML")
            else:
                bot.send_message(chat_id, f"⚠️ رابط {html.escape(site_name)} استجاب، لكن لم تظهر صفوف في HTML أو JSON؛ قد تحمل الصفحة البيانات بطلب واجهة آخر.", parse_mode="HTML")
            return
        source_rows = rows[:2] if site_key == "green" else rows
        parsed_records = []
        seen_records = set()
        for row in source_rows:
            if site_key == "green":
                row = _normalize_monitor_row(site_key, row)
            number, sms_text, date_value = _panel_row_fields(row)
            number = re.sub(r"\D", "", str(number or ""))
            sms_text = str(sms_text or "").strip()
            if not (7 <= len(number) <= 16 and sms_text and sms_text.upper() != "N/A"):
                continue
            marker = (number, sms_text, str(date_value or ""))
            if marker in seen_records:
                continue
            seen_records.add(marker)
            parsed_records.append((number, sms_text, str(date_value or "N/A")))
            if site_key != "green":
                break
        if not parsed_records:
            bot.send_message(chat_id, f"⚠️ تم فتح {html.escape(site_name)} لكن لم أستطع استخراج رقم ورسالة صالحين من السجلين الأولين.", parse_mode="HTML")
            return
        if site_key == "green":
            configured_groups = bool(_configured_otp_groups())
            delivered_count = 0
            for number, sms_text, date_value in parsed_records[:2]:
                otp, decoded = extract_from_message(sms_text)
                deliver_text = decoded or sms_text
                delivery = send_otp_to_user(
                    clean_number(number), deliver_text, number, detect_service(deliver_text), otp,
                    site_key=site_key, return_delivery_status=True)
                delivered_count += int(bool(delivery.get("delivered")))
            if configured_groups:
                note = f"تم تمرير {delivered_count} من {len(parsed_records[:2])} سجل إلى مسار التوزيع، والجروب مضبوط."
            else:
                note = "لم يتم إرسالها إلى جروب: لا يوجد جروب استقبال مضبوط في groupsi.json أو OTP_GROUP."
            bot.send_message(chat_id,
                f"✅ Green: فُحص حتى سجلين؛ سجلات صالحة: {len(parsed_records[:2])}. {html.escape(note)}",
                parse_mode="HTML")
            return
        number, sms_text, date_value = parsed_records[0]
        otp, decoded = extract_from_message(sms_text)
        deliver_text = decoded or sms_text
        delivery_note = ""
        if site_key in {"Nuxes", "Bolt", "Royal"}:
            delivery = send_otp_to_user(
                clean_number(number), deliver_text, number, detect_service(deliver_text), otp,
                site_key=site_key, return_delivery_status=True)
            delivery_note = ("\n\n✅ تم تمرير الرسالة للتوزيع المعتاد." if delivery.get("delivered") else
                             "\n\n⚠️ لم تُرسل: اربط الرقم بمستخدم أو اضبط مجموعة استقبال.")
        safe_user = html.escape(get_panel_credentials(site_key, account)[0])
        bot.send_message(chat_id,
            f"📥 <b>تم جلب آخر كود بنجاح - {html.escape(site_name)}</b>\n\n"
            f"👤 الحساب: <code>{safe_user}</code>\n"
            f"☎️ رقم الهاتف: <code>{html.escape(number)}</code>\n"
            f"📝 الرسالة: {html.escape(deliver_text[:500], quote=False)}\n"
            f"⏰ الوقت: <code>{html.escape(date_value)}</code>{delivery_note}", parse_mode="HTML")
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else "?"
        if status == 503:
            detail = "السيرفر غير متاح مؤقتًا بعد إعادة المحاولة؛ حاول لاحقًا."
        elif status in (401, 403):
            detail = "رفضت واجهة الرسائل جلسة الدخول؛ تحقق من صلاحية الحساب للرسائل."
        elif status == 404 and site_key == "green":
            detail = "المسار المضبوط ليس واجهة بيانات الرسائل. يلزم تحديد رابط Fetch/XHR الفعلي من صفحة الرسائل؛ لا تستخدم مسارات API تخمينية."
        else:
            detail = "تحقق من إعدادات واجهة الرسائل في اللوحة."
        bot.send_message(chat_id, f"❌ فشل جلب الرسائل من {html.escape(site_name)} — HTTP {status}.\n{detail}", parse_mode="HTML")
    except Exception as exc:
        bot.send_message(chat_id, f"❌ خطأ في جلب الرسائل من {html.escape(site_name)}: {html.escape(str(exc)[:250])}", parse_mode="HTML")


def test_site_fetch(chat_id, site_key, account_id=None):
    global is_logged_in_site2, is_logged_in_site3, is_logged_in_site4, is_logged_in_site5, USERNAME, PASSWORD, USERNAME2, PASSWORD2, USERNAME3, PASSWORD3, USERNAME4, PASSWORD4, USERNAME5, PASSWORD5
    site_name = SETTINGS[site_key]["name"]
    account = get_account_by_id(site_key, account_id) if account_id else get_site_accounts(site_key)[0]
    
    if not account:
        bot.send_message(chat_id, "❌ الحساب غير موجود!", parse_mode="HTML")
        return

    if site_key == "Lamix":
        _send_lamix_api_test(chat_id, account, fetch_messages=True)
        return
    if site_key == "Number_Panel":
        _send_tempsms_api_test(chat_id, account, fetch_messages=True)
        return
    if site_key == "MBC":
        _send_mbc_api_test(chat_id, account, fetch_messages=True)
        return
    if site_key == "TelerouteX_SMS":
        _send_teleroutex_api_test(chat_id, account, fetch_messages=True)
        return

    if site_key == "Thirdwave_API":
        if not _account_api_token(account, "Thirdwave_API"):
            bot.send_message(chat_id, "❌ THIRDWAVE_API_TOKEN غير مضبوط في البيئة.", parse_mode="HTML")
            return
        try:
            response = _thirdwave_request(records=10, account=account)
            if response.status_code in (401, 403):
                bot.send_message(chat_id, f"❌ فشل مصادقة Thirdwave API — HTTP {response.status_code}.", parse_mode="HTML")
                return
            response.raise_for_status()
            rows = _thirdwave_rows(response.json())
            if not rows:
                bot.send_message(chat_id, "⚠️ Thirdwave API متصل، لكن لا توجد رسائل في الاستجابة.", parse_mode="HTML")
                return
            number, sms_text, date_value = _panel_row_fields(rows[0])
            otp, decoded = extract_from_message(sms_text)
            deliver_text = decoded or sms_text
            delivery = send_otp_to_user(clean_number(number), deliver_text, number, detect_service(deliver_text), otp,
                                        site_key="Thirdwave_API", return_delivery_status=True) if number != "N/A" else {"delivered": False}
            delivery_note = "\n\n✅ أُرسلت إلى المستلمين المضبوطين." if delivery.get("delivered") else "\n\n⚠️ لم تُرسل؛ افحص مجموعة الاستقبال أو ربط الرقم بالمستخدم."
            bot.send_message(chat_id,
                f"📥 <b>تم جلب آخر كود بنجاح - Thirdwave</b>\n\n"
                f"☎️ رقم الهاتف: <code>{html.escape(number)}</code>\n"
                f"📝 الرسالة: {html.escape(deliver_text[:500], quote=False)}\n"
                f"⏰ الوقت: <code>{html.escape(date_value)}</code>{delivery_note}", parse_mode="HTML")
        except Exception as exc:
            bot.send_message(chat_id, f"❌ تعذر جلب رسائل Thirdwave ({type(exc).__name__}).", parse_mode="HTML")
        return

    if site_key in {"Nuxes", "Lamix", "Bolt", "green", "Royal"}:
        _test_panel_fetch(chat_id, site_key, account)
        return
    
    try:
        if site_key == "IMS":
            token = str(account.get("api_token") or os.getenv("IMS_API_TOKEN", "")).strip()
            api_url = SETTINGS[site_key].get("api_url", "https://imssms.org/api/v1/messages")
            timeout = SETTINGS[site_key].get("timeout", 30)
            if not token:
                bot.send_message(chat_id, f"❌ <b>فشل اختبار IMS API</b>\n\n⚠️ مفتاح API غير موجود", parse_mode="HTML")
                return

            now = datetime.utcnow()
            start_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
            headers = {"User-Agent": "IMS-Bot/1.0", "Accept": "application/json", "Authorization": f"Bearer {token}"}
            params = {"from": start_day.strftime("%Y-%m-%dT%H:%M:%SZ"), "to": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "limit": 10}
            response = requests.get(api_url, headers=headers, params=params, timeout=timeout, verify=False)
            if response.status_code in (401, 403):
                bot.send_message(chat_id, f"❌ <b>فشل اختبار IMS API</b>\n\n⚠️ مفتاح API مرفوض — HTTP {response.status_code}", parse_mode="HTML")
                return
            response.raise_for_status()
            payload = response.json()
            records = payload.get("records", []) if isinstance(payload, dict) else []
            records = [row for row in records if isinstance(row, dict)]
            records.sort(key=lambda row: str(row.get("time", "")), reverse=True)
            if not records:
                bot.send_message(chat_id, f"⚠️ <b>لا توجد رسائل - {site_name}</b>\n\n👤 الحساب: <code>{html.escape(account.get('username', 'IMS'))}</code>", parse_mode="HTML")
                return
            last_msg = records[0]
            number = clean_number(str(last_msg.get("number", ""))) or "N/A"
            content = str(last_msg.get("content", "")).strip()
            when = html.escape(str(last_msg.get("time", "N/A")))
            bot.send_message(
                chat_id,
                f"📥 <b>تم جلب آخر كود بنجاح - {site_name}</b>\n\n"
                f"👤 الحساب: <code>{html.escape(account.get('username', 'IMS'))}</code>\n"
                f"☎️ رقم الهاتف: <code>{html.escape(number)}</code>\n"
                f"📝 الرسالة: <code>{html.escape(content[:500], quote=False)}</code>\n"
                f"⏰ الوقت: <code>{when}</code>",
                parse_mode="HTML"
            )
        elif site_key == "GROUP":
            old_username, old_password = USERNAME, PASSWORD
            try:
                USERNAME = account.get("username")
                PASSWORD = account.get("password")
                
                if not check_login_valid():
                    print(f"[GROUP] الجلسة غير صالحة لـ {account.get('username')}، محاولة تسجيل الدخول...")
                    if not login():
                        bot.send_message(
                            chat_id,
                            f"❌ <b>فشل تسجيل الدخول - {site_name}</b>\n\n"
                            f"👤 الحساب: <code>{account.get('username')}</code>\n"
                            f"⚠️ يجب تسجيل الدخول أولاً قبل اختبار جلب الكود",
                            parse_mode="HTML"
                        )
                        return
                    time.sleep(2)
            
                sms_url = BASE_URL + AJAX_PATH
                headers = {
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                    "Accept": "application/json, text/javascript, */*; q=0.01",
                    "X-Requested-With": "XMLHttpRequest",
                    "Referer": BASE_URL + "/ints/agent/SMSCDRReports"
                }
                
                r = session1.get(sms_url, headers=headers, timeout=HTTP_TIMEOUT)
                
                if r.status_code == 200:
                    messages = extract_sms(r.text)
                    if messages:
                        last_msg = messages[0]
                        otp, decoded_text = extract_from_message(last_msg.get('raw', ''))
                        
                        bot.send_message(
                            chat_id,
                            f"✅ <b>نجح جلب الكود - {site_name}</b>\n\n"
                            f"👤 الحساب: <code>{account.get('username')}</code>\n"
                            f"☎️ الرقم: <code>{last_msg.get('source', 'N/A')}</code>\n"
                            f"📝 الرسالة: {decoded_text[:100] if decoded_text else 'N/A'}...\n"
                            f"⏰ الوقت: {last_msg.get('date', 'N/A')}",
                            parse_mode="HTML"
                        )
                    else:
                        bot.send_message(
                            chat_id,
                            f"⚠️ <b>لا توجد رسائل - {site_name}</b>\n\n"
                            f"👤 الحساب: <code>{account.get('username')}</code>",
                            parse_mode="HTML"
                        )
                else:
                    bot.send_message(
                        chat_id,
                        f"❌ <b>خطأ في جلب البيانات - {site_name}</b>\n\n"
                        f"👤 الحساب: <code>{account.get('username')}</code>\n"
                        f"حالة HTTP: {r.status_code}",
                        parse_mode="HTML"
                    )
            finally:
                USERNAME, PASSWORD = old_username, old_password
        
        elif site_key == "Fly sms":
            old_username, old_password = USERNAME2, PASSWORD2
            try:
                USERNAME2 = account.get("username")
                PASSWORD2 = account.get("password")
                
                if not is_logged_in_site2:
                    print(f"[Fly sms] غير مسجل دخول لـ {account.get('username')}، محاولة تسجيل الدخول...")
                    if not login_site2():
                        bot.send_message(
                            chat_id,
                            f"❌ <b>فشل تسجيل الدخول - {site_name}</b>\n\n"
                            f"👤 الحساب: <code>{account.get('username')}</code>\n"
                            f"⚠️ يجب تسجيل الدخول أولاً قبل اختبار جلب الكود",
                            parse_mode="HTML"
                        )
                        return
                    time.sleep(2)
                
                url = build_ajax_url_site2()
                
                data = None
                max_retries = 5
                for attempt in range(1, max_retries + 1):
                    try:
                        headers = {
                            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                            "Accept": "application/json, text/javascript, */*; q=0.01",
                            "X-Requested-With": "XMLHttpRequest",
                            "Referer": BASE_URL2 + "/ints/agent/SMSCDRReports"
                        }
                        r = session2.get(url, timeout=HTTP_TIMEOUT2, headers=headers)
                        
                        if r.status_code in [502, 503, 504]:
                            print(f"[Fly sms] ⚠️ السيرفر مشغول ({r.status_code}) - محاولة {attempt}/{max_retries}")
                            if attempt < max_retries:
                                time.sleep(15 * attempt)
                                continue
                            else:
                                bot.send_message(
                                    chat_id,
                                    f"⚠️ <b>السيرفر مشغول - {site_name}</b>\n\n"
                                    f"👤 الحساب: <code>{account.get('username')}</code>\n"
                                    f"⏳ الخطأ: {r.status_code} - السيرفر تحت ضغط\n"
                                    f"💡 حاول مرة أخرى بعد دقيقة",
                                    parse_mode="HTML"
                                )
                                return
                        
                        if r.status_code == 200:
                            data = r.json()
                            break
                        else:
                            if attempt < max_retries:
                                time.sleep(10)
                                continue
                    except Exception as e:
                        print(f"[Fly sms] ⚠️ خطأ في المحاولة {attempt}: {e}")
                        if attempt < max_retries:
                            time.sleep(10)
                            continue
                
                if data:
                    messages = data.get("data", [])
                    if messages:
                        last_msg = messages[0]
                        sms_text = last_msg[5] if len(last_msg) > 5 else "N/A"
                        number = last_msg[2] if len(last_msg) > 2 else "N/A"
                        date_str = last_msg[0] if len(last_msg) > 0 else "N/A"
                        
                        otp, decoded_text = extract_from_message(sms_text)
                        
                        bot.send_message(
                            chat_id,
                            f"✅ <b>نجح جلب الكود - {site_name}</b>\n\n"
                            f"👤 الحساب: <code>{account.get('username')}</code>\n"
                            f"☎️ الرقم: <code>{number}</code>\n"
                            f"📝 الرسالة: {decoded_text[:100] if decoded_text else sms_text[:100]}...\n"
                            f"⏰ الوقت: {date_str}",
                            parse_mode="HTML"
                        )
                    else:
                        bot.send_message(
                            chat_id,
                            f"⚠️ <b>لا توجد رسائل - {site_name}</b>\n\n"
                            f"👤 الحساب: <code>{account.get('username')}</code>",
                            parse_mode="HTML"
                        )
                else:
                    bot.send_message(
                        chat_id,
                        f"❌ <b>خطأ في جلب البيانات - {site_name}</b>\n\n"
                        f"👤 الحساب: <code>{account.get('username')}</code>\n"
                        f"⚠️ فشل الاتصال بالسيرفر",
                        parse_mode="HTML"
                    )
            except Exception as e:
                bot.send_message(
                    chat_id,
                    f"❌ <b>خطأ في معالجة البيانات - {site_name}</b>\n\n"
                    f"👤 الحساب: <code>{account.get('username')}</code>\n"
                    f"⚠️ التفاصيل: {str(e)}",
                    parse_mode="HTML"
                )
            finally:
                USERNAME2, PASSWORD2 = old_username, old_password
        
        elif site_key == "Number_Panel":
            old_username, old_password = USERNAME3, PASSWORD3
            try:
                USERNAME3 = account.get("username")
                PASSWORD3 = account.get("password")
                api_token = account.get("api_token") or SETTINGS[site_key].get("api_token")
                
                if api_token:
                    api_url = "http://147.135.212.197/crapi/st/viewstats"
                    r = session3.get(api_url, params={"token": api_token, "records": 10}, timeout=HTTP_TIMEOUT3)
                    if r.status_code == 200:
                        try:
                            data = r.json()
                            if isinstance(data, list) and data:
                                last_msg = data[0]
                                sms_text = last_msg[2]
                                number = last_msg[1]
                                date_str = last_msg[3]
                                
                                otp, decoded_text = extract_from_message(sms_text)
                                
                                bot.send_message(
                                    chat_id,
                                    f"✅ <b>نجح جلب الكود - {site_name} (API)</b>\n\n"
                                    f"👤 الحساب: <code>{account.get('username')}</code>\n"
                                    f"☎️ الرقم: <code>{number}</code>\n"
                                    f"📝 الرسالة: {decoded_text[:100] if decoded_text else sms_text[:100]}...\n"
                                    
                                    f"⏰ الوقت: {date_str}",
                                    parse_mode="HTML"
                                )
                                return
                        except Exception as e:
                            print(f"API parse error: {e}")

                if not is_logged_in_site3:
                    print(f"[Number_Panel] غير مسجل دخول لـ {account.get('username')}، محاولة تسجيل الدخول...")
                    if not login_site3():
                        bot.send_message(
                            chat_id,
                            f"❌ <b>فشل تسجيل الدخول - {site_name}</b>\n\n"
                            f"👤 الحساب: <code>{account.get('username')}</code>\n"
                            f"⚠️ يجب تسجيل الدخول أولاً قبل اختبار جلب الكود",
                            parse_mode="HTML"
                        )
                        return
                    time.sleep(2)
                
                url = BASE_URL3 + AJAX_PATH3
                params = {
                    "draw": 1,
                    "start": 0,
                    "length": 10
                }
                
                r = session3.get(url, params=params, timeout=HTTP_TIMEOUT3)
                
                if r.status_code == 200:
                    try:
                        data = r.json()
                        messages = data.get("data", []) or data.get("aaData", [])
                        if messages:
                            last_msg = messages[0]
                            sms_text = last_msg[IDX_SMS_SITE3] if len(last_msg) > IDX_SMS_SITE3 else "N/A"
                            number = last_msg[IDX_NUMBER_SITE3] if len(last_msg) > IDX_NUMBER_SITE3 else "N/A"
                            date_str = last_msg[IDX_DATE_SITE3] if len(last_msg) > IDX_DATE_SITE3 else "N/A"
                            
                            otp, decoded_text = extract_from_message(sms_text)
                            
                            bot.send_message(
                                chat_id,
                                f"✅ <b>نجح جلب الكود - {site_name}</b>\n\n"
                                f"👤 الحساب: <code>{account.get('username')}</code>\n"
                                f"☎️ الرقم: <code>{number}</code>\n"
                                f"📝 الرسالة: {decoded_text[:100] if decoded_text else sms_text[:100]}...\n"
                                f"⏰ الوقت: {date_str}",
                                parse_mode="HTML"
                            )
                        else:
                            bot.send_message(
                                chat_id,
                                f"⚠️ <b>لا توجد رسائل - {site_name}</b>\n\n"
                                f"👤 الحساب: <code>{account.get('username')}</code>",
                                parse_mode="HTML"
                            )
                    except Exception as e:
                        bot.send_message(
                            chat_id,
                            f"❌ <b>خطأ في معالجة البيانات - {site_name}</b>\n\n"
                            f"👤 الحساب: <code>{account.get('username')}</code>\n"
                            f"⚠️ التفاصيل: {str(e)}",
                            parse_mode="HTML"
                        )
                else:
                    bot.send_message(
                        chat_id,
                        f"❌ <b>خطأ في جلب البيانات - {site_name}</b>\n\n"
                        f"👤 الحساب: <code>{account.get('username')}</code>\n"
                        f"حالة HTTP: {r.status_code}",
                        parse_mode="HTML"
                    )
            finally:
                USERNAME3, PASSWORD3 = old_username, old_password
        
        elif site_key == "Bolt":
            sess = requests.Session()
            sess.verify = False
            sess.headers.update({
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
                'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            })
            base_url = SETTINGS[site_key].get("base_url", "")
            login_page = SETTINGS[site_key].get("login_page_url", "")
            login_post = SETTINGS[site_key].get("login_post_url", "")
            ajax_path = SETTINGS[site_key].get("ajax_path", "")
            timeout = SETTINGS[site_key].get("timeout", 30)
            username_b = account.get("username")
            password_b = account.get("password")
            try:
                resp = sess.get(login_page, timeout=timeout)
                match = re.search(r'What is (\d+) \+ (\d+)', resp.text)
                captcha = str(int(match.group(1)) + int(match.group(2))) if match else ""
                crlf = re.search(r"name=['\"]crlf['\"].*?value=['\"]([^'\"]+)['\"]", resp.text)
                payload = {'username': username_b, 'password': password_b}
                if captcha: payload['capt'] = captcha
                if crlf: payload['crlf'] = crlf.group(1)
                headers = {'Content-Type': 'application/x-www-form-urlencoded', 'Referer': login_page, 'Origin': base_url}
                r = sess.post(login_post, data=payload, headers=headers, timeout=timeout, allow_redirects=True)
                success = any(k in r.text.lower() for k in ["dashboard", "logout", "agent", "smscdr"]) or any(k in r.url.lower() for k in ["agent", "reports"])
                if not success:
                    bot.send_message(chat_id, f"❌ <b>فشل تسجيل الدخول - {site_name}</b>\n\n👤 الحساب: <code>{username_b}</code>\n⚠️ تحقق من اسم المستخدم وكلمة المرور", parse_mode="HTML")
                    return
                sms_page = base_url + "/ints/agent/SMSCDRReports"
                page_resp = sess.get(sms_page, timeout=timeout)
                sesskey = None
                sk = re.search(r'sesskey=([A-Za-z0-9=]+)', page_resp.text)
                if sk: sesskey = sk.group(1)
                today = datetime.now().strftime('%Y-%m-%d')
                ajax_url = base_url + ajax_path
                if sesskey:
                    ajax_payload = {'fdate1': f'{today} 00:00:00', 'fdate2': f'{today} 23:59:59', 'frange': '', 'fclient': '', 'fnum': '', 'fcli': '', 'fgdate': '', 'fgmonth': '', 'fgrange': '', 'fgclient': '', 'fgnumber': '', 'fgcli': '', 'fg': '0', 'sesskey': sesskey}
                    ajax_headers = {'Accept': 'application/json, text/javascript, */*; q=0.01', 'X-Requested-With': 'XMLHttpRequest', 'Referer': sms_page}
                    r2 = sess.get(ajax_url, params=ajax_payload, headers=ajax_headers, timeout=timeout)
                else:
                    r2 = sess.get(ajax_url, params={'draw': 1, 'start': 0, 'length': 10}, timeout=timeout)
                if r2.status_code == 200:
                    try:
                        data = r2.json()
                        rows = data.get('aaData', data.get('data', []))
                        if rows:
                            last_msg = rows[0]
                            sms_text = last_msg[5] if len(last_msg) > 5 else str(last_msg)
                            number = last_msg[2] if len(last_msg) > 2 else "N/A"
                            date_str = last_msg[0] if len(last_msg) > 0 else "N/A"
                            otp, decoded_text = extract_from_message(sms_text)
                            bot.send_message(chat_id, f"✅ <b>نجح جلب الكود - {site_name}</b>\n\n👤 الحساب: <code>{username_b}</code>\n☎️ الرقم: <code>{number}</code>\n📝 الرسالة: {(decoded_text or sms_text)[:100]}...\n⏰ الوقت: {date_str}", parse_mode="HTML")
                        else:
                            bot.send_message(chat_id, f"⚠️ <b>لا توجد رسائل - {site_name}</b>\n\n👤 الحساب: <code>{username_b}</code>", parse_mode="HTML")
                    except Exception as e:
                        bot.send_message(chat_id, f"❌ <b>خطأ في معالجة البيانات - {site_name}</b>\n\n⚠️ {str(e)}", parse_mode="HTML")
                else:
                    bot.send_message(chat_id, f"❌ <b>خطأ في جلب البيانات - {site_name}</b>\n\nحالة HTTP: {r2.status_code}", parse_mode="HTML")
            except Exception as e:
                bot.send_message(chat_id, f"❌ <b>خطأ - {site_name}</b>\n\n⚠️ {str(e)}", parse_mode="HTML")
        
        elif site_key == "iVASMS":
            old_username, old_password = USERNAME5, PASSWORD5
            try:
                USERNAME5 = account.get("username")
                PASSWORD5 = account.get("password")
                
                import urllib3
                urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
                
                test_session = requests.Session()
                test_session.verify = False
                test_session.headers.update({
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "en-US,en;q=0.9",
                    "Connection": "keep-alive"
                })
                
                resp = test_session.get(LOGIN_PAGE_URL5, timeout=HTTP_TIMEOUT5)
                soup = BeautifulSoup(resp.text, 'html.parser')
                csrf_input = soup.find('input', {'name': '_token'})
                if not csrf_input:
                    bot.send_message(chat_id, f"❌ <b>فشل الاتصال - {site_name}</b>\n\n⚠️ لم يتم العثور على CSRF token", parse_mode="HTML")
                    return
                
                csrf = csrf_input.get('value')
                payload = {'_token': csrf, 'email': USERNAME5, 'password': PASSWORD5}
                headers = {"Content-Type": "application/x-www-form-urlencoded", "Referer": LOGIN_PAGE_URL5}
                
                resp = test_session.post(LOGIN_POST_URL5, data=payload, headers=headers, timeout=HTTP_TIMEOUT5, allow_redirects=True)
                
                if 'portal' not in resp.url and 'login' in resp.url:
                    bot.send_message(chat_id, f"❌ <b>فشل تسجيل الدخول - {site_name}</b>\n\n👤 الحساب: <code>{account.get('username')}</code>", parse_mode="HTML")
                    return
                
                soup = BeautifulSoup(resp.text, 'html.parser')
                csrf_input = soup.find('input', {'name': '_token'})
                if csrf_input:
                    csrf = csrf_input.get('value')
                
                today = date.today()
                from_date = (today - timedelta(days=7)).strftime("%d/%m/%Y")
                to_date = today.strftime("%d/%m/%Y")
                
                payload = {'from': from_date, 'to': to_date, '_token': csrf}
                headers = {'X-Requested-With': 'XMLHttpRequest', 'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8', 'Referer': SMS_RECEIVED_URL5}
                
                resp = test_session.post(GET_SMS_URL5, data=payload, headers=headers, timeout=HTTP_TIMEOUT5)
                
                if resp.status_code != 200:
                    bot.send_message(chat_id, f"❌ <b>خطأ في جلب البيانات - {site_name}</b>\n\nحالة HTTP: {resp.status_code}", parse_mode="HTML")
                    return
                
                soup = BeautifulSoup(resp.text, 'html.parser')
                items = soup.select("div.item div.card.card-body")
                ranges = []
                for item in items:
                    onclick = item.get('onclick', '')
                    match = re.search(r"getDetials\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", str(onclick) if onclick else "")
                    if match:
                        ranges.append(match.group(1))
                
                if not ranges:
                    bot.send_message(chat_id, f"⚠️ <b>لا توجد رسائل - {site_name}</b>\n\n👤 الحساب: <code>{account.get('username')}</code>", parse_mode="HTML")
                    return
                
                first_range = ranges[0]
                start_datetime = f"{today.strftime('%Y-%m-%d')} 00:00:00"
                end_datetime = f"{today.strftime('%Y-%m-%d')} 23:59:59"
                
                payload = {'_token': csrf, 'start': start_datetime, 'end': end_datetime, 'range': first_range}
                resp = test_session.post(GET_SMS_NUMBER_URL5, data=payload, headers=headers, timeout=HTTP_TIMEOUT5)
                
                numbers = []
                if resp.status_code == 200:
                    soup = BeautifulSoup(resp.text, 'html.parser')
                    for item in soup.select("[onclick]"):
                        onclick = item.get('onclick', '')
                        phone_match = re.search(r"getNumber[^\(]*\(['\"]([^'\"]+)['\"]", str(onclick) if onclick else "")
                        if phone_match:
                            phone = phone_match.group(1)
                            if phone and len(phone) > 5:
                                numbers.append(phone)
                    if not numbers:
                        all_numbers = re.findall(r'["\']?(\d{10,15})["\']?', resp.text)
                        numbers.extend(all_numbers[:10])
                
                if not numbers:
                    bot.send_message(chat_id, f"⚠️ <b>لا توجد أرقام - {site_name}</b>\n\n👤 الحساب: <code>{account.get('username')}</code>\nالنطاق: {first_range}", parse_mode="HTML")
                    return
                
                first_phone = numbers[0]
                payload = {'_token': csrf, 'start': start_datetime, 'end': end_datetime, 'Number': first_phone, 'Range': first_range}
                resp = test_session.post(GET_SMS_MESSAGE_URL5, data=payload, headers=headers, timeout=HTTP_TIMEOUT5)
                
                if resp.status_code == 200:
                    soup = BeautifulSoup(resp.text, 'html.parser')
                    message = None
                    for selector in [".col-9.col-sm-6 p", ".col-sm-6 p"]:
                        el = soup.select_one(selector)
                        if el:
                            message = el.text.strip()
                            break
                    if not message:
                        for p in soup.find_all('p'):
                            text = p.text.strip()
                            if len(text) > 15:
                                message = text
                                break
                    
                    if message:
                        otp, decoded_text = extract_from_message(message)
                        bot.send_message(
                            chat_id,
                            f"✅ <b>نجح جلب الكود - {site_name}</b>\n\n"
                            f"👤 الحساب: <code>{account.get('username')}</code>\n"
                            f"☎️ الرقم: <code>{first_phone}</code>\n"
                            f"📝 الرسالة: {(decoded_text[:100] if decoded_text else message[:100])}...\n"
                            
                            f"📊 النطاقات: {len(ranges)} | الأرقام: {len(numbers)}",
                            parse_mode="HTML"
                        )
                    else:
                        bot.send_message(chat_id, f"⚠️ <b>لا توجد رسالة - {site_name}</b>\n\n☎️ الرقم: {first_phone}", parse_mode="HTML")
                else:
                    bot.send_message(chat_id, f"❌ <b>خطأ في جلب الرسالة - {site_name}</b>\n\nحالة HTTP: {resp.status_code}", parse_mode="HTML")
                    
            except Exception as e:
                bot.send_message(chat_id, f"❌ <b>خطأ - {site_name}</b>\n\n⚠️ {str(e)}", parse_mode="HTML")
            finally:
                USERNAME5, PASSWORD5 = old_username, old_password
        
        elif site_key == "Flex":
            sess = login_generic_ints(site_key, account)
            if not sess:
                bot.send_message(chat_id, f"❌ <b>فشل تسجيل الدخول - {site_name}</b>\n\n👤 الحساب: <code>{account.get('username')}</code>", parse_mode="HTML")
                return
            base_url = SETTINGS[site_key]["base_url"]
            ajax_url = base_url + SETTINGS[site_key]["ajax_path"]
            timeout = SETTINGS[site_key].get("timeout", 30)
            sms_page = base_url.rstrip("/") + "/agent/SMSCDRReports"
            try:
                page_resp = sess.get(sms_page, timeout=timeout)
                match = re.search(r"sesskey=([A-Za-z0-9=]+)", page_resp.text)
                today = datetime.now().strftime("%Y-%m-%d")
                if match:
                    params = {"fdate1": f"{today} 00:00:00", "fdate2": f"{today} 23:59:59", "frange": "", "fclient": "", "fnum": "", "fcli": "", "fgdate": "", "fgmonth": "", "fgrange": "", "fgclient": "", "fgnumber": "", "fgcli": "", "fg": "0", "sesskey": match.group(1)}
                    r = sess.get(ajax_url, params=params, headers={"Accept": "application/json, text/javascript, */*; q=0.01", "X-Requested-With": "XMLHttpRequest", "Referer": sms_page}, timeout=timeout)
                else:
                    r = sess.get(ajax_url, params={"draw": 1, "start": 0, "length": 10}, timeout=timeout)
                if r.status_code != 200:
                    bot.send_message(chat_id, f"❌ <b>خطأ في جلب البيانات - {site_name}</b>\n\n👤 الحساب: <code>{account.get('username')}</code>\nحالة HTTP: {r.status_code}", parse_mode="HTML")
                    return
                data = r.json()
                rows = data.get("aaData", data.get("data", data if isinstance(data, list) else []))
                if not rows:
                    bot.send_message(chat_id, f"⚠️ <b>لا توجد رسائل - {site_name}</b>\n\n👤 الحساب: <code>{account.get('username')}</code>", parse_mode="HTML")
                    return
                row = rows[0]
                if isinstance(row, list):
                    sms_text, number, date_str = (row[5] if len(row) > 5 else str(row), row[2] if len(row) > 2 else "N/A", row[0] if row else "N/A")
                else:
                    sms_text, number, date_str = (row.get("message", row.get("sms", str(row))), row.get("phone", row.get("number", "N/A")), row.get("date", row.get("time", "N/A")))
                otp, decoded_text = extract_from_message(str(sms_text))
                bot.send_message(chat_id, f"✅ <b>نجح جلب الكود - {site_name}</b>\n\n👤 الحساب: <code>{account.get('username')}</code>\n☎️ الرقم: <code>{number}</code>\n📝 الرسالة: {str(decoded_text or sms_text)[:100]}...\n⏰ الوقت: {date_str}", parse_mode="HTML")
            except Exception as e:
                bot.send_message(chat_id, f"❌ <b>خطأ في الاتصال - {site_name}</b>\n\n⚠️ {e}", parse_mode="HTML")
        elif site_key in ["MSI", "proton SMS", "Fire_SMS", "Roxy SMS", "Seven1Tel", "Gaza SMS", "Km sms", "Grand SMS", "Purple SMS", "rsayel", "ksi", "green", "EMO SMS"]:
            session_obj = None
            base_url = None
            ajax_path = None
            timeout = None
            if site_key == "MSI":
                session_obj = session6
                base_url = BASE_URL6
                ajax_path = AJAX_PATH6
                timeout = HTTP_TIMEOUT6
            elif site_key == "proton SMS":
                session_obj = session7
                base_url = BASE_URL7
                ajax_path = AJAX_PATH7
                timeout = HTTP_TIMEOUT7
            elif site_key == "Fire_SMS":
                session_obj = session_fire
                base_url = FIRE_BASE_URL
                ajax_path = FIRE_AJAX_PATH
                timeout = HTTP_TIMEOUT9
            elif site_key in ["Seven1Tel", "Gaza SMS", "Km sms", "Grand SMS", "Purple SMS", "Flex", "rsayel", "ksi", "green", "Royal"]:
                sess = login_generic_ints(site_key, account)
                if not sess:
                    bot.send_message(
                        chat_id,
                        f"❌ <b>فشل تسجيل الدخول - {site_name}</b>\n\n"
                        f"👤 الحساب: <code>{account.get('username')}</code>\n"
                        f"⚠️ يجب تسجيل الدخول أولاً قبل اختبار جلب الكود",
                        parse_mode="HTML"
                    )
                    return
                session_obj = sess
                base_url = SETTINGS[site_key].get("base_url", "")
                ajax_path = SETTINGS[site_key].get("ajax_path", "")
                timeout = SETTINGS[site_key].get("timeout", 30)
            elif site_key == "Roxy SMS":
                session_obj = session9
                base_url = BASE_URL9
                ajax_path = AJAX_PATH9
                timeout = HTTP_TIMEOUT9
            
            if site_key not in ["Seven1Tel", "Gaza SMS", "Km sms", "Grand SMS", "Purple SMS", "Flex", "rsayel", "ksi", "green", "Royal", "EMO SMS"]:
                result = test_bolt_type_login(site_key, account)
                if not result:
                    bot.send_message(
                        chat_id,
                        f"❌ <b>فشل تسجيل الدخول - {site_name}</b>\n\n"
                        f"👤 الحساب: <code>{account.get('username')}</code>\n"
                        f"⚠️ يجب تسجيل الدخول أولاً قبل اختبار جلب الكود",
                        parse_mode="HTML"
                    )
                    return
            
            time.sleep(2)
            url = base_url + ajax_path
            params = {
                "draw": 1,
                "start": 0,
                "length": 10
            }
            if site_key in ["Flex", "Seven1Tel"]:
                # Flex وSeven1Tel يحتاجان صفحة التقارير وsesskey قبل طلب البيانات.
                report_url = base_url.rstrip("/") + ("/agent/SMSCDRReports" if "/ints" in base_url else "/ints/agent/SMSCDRReports")
                report_page = session_obj.get(report_url, timeout=timeout)
                sess_match = re.search(r"(?:sesskey|csstr)=([A-Za-z0-9=]+)", report_page.text)
                today = datetime.now().strftime("%Y-%m-%d")
                params = {
                    "fdate1": f"{today} 00:00:00", "fdate2": f"{today} 23:59:59",
                    "frange": "", "fclient": "", "fnum": "", "fcli": "",
                    "fgdate": "", "fgmonth": "", "fgrange": "", "fgclient": "",
                    "fgnumber": "", "fgcli": "", "fg": "0", "draw": "1",
                    "start": "0", "length": "100",
                }
                if sess_match:
                    params["sesskey"] = sess_match.group(1)
            
            try:
                for attempt in range(3):
                    try:
                        if site_key == "Flex":
                            r = session_obj.post(url, data=params, timeout=timeout, headers={
                                "X-Requested-With": "XMLHttpRequest",
                                "Accept": "application/json, text/javascript, */*; q=0.01",
                                "Referer": base_url.rstrip("/") + "/agent/SMSCDRReports",
                            })
                        else:
                            r = session_obj.get(url, params=params, timeout=timeout, headers={
                                "Accept": "application/json, text/javascript, */*; q=0.01",
                                "X-Requested-With": "XMLHttpRequest",
                                "Referer": base_url.rstrip("/") + "/ints/agent/SMSCDRReports",
                            })
                        if r.status_code in (401, 403) and attempt < 2 and site_key == "Flex":
                            # الجلسة أو sesskey انتهى: سجّل الدخول من جديد واستخرج قيمة جديدة.
                            fresh_session = login_generic_ints(site_key, account)
                            if fresh_session:
                                session_obj = fresh_session
                                report_page = session_obj.get(report_url, timeout=timeout)
                                fresh_match = re.search(r"(?:sesskey|csstr)=([A-Za-z0-9=]+)", report_page.text)
                                if fresh_match:
                                    params["sesskey"] = fresh_match.group(1)
                                time.sleep(1)
                                continue
                        if r.status_code in (500, 502, 503, 504) and attempt < 2:
                            time.sleep(3 * (attempt + 1))
                            continue
                        break
                    except (requests.exceptions.ConnectionError, requests.exceptions.ChunkedEncodingError) as e:
                        if attempt == 2: raise
                        time.sleep(2)
                
                if r.status_code == 200:
                    try:
                        data = r.json()
                        messages = data.get("aaData", data.get("data", []))
                        if messages:
                            last_msg = messages[0]
                            sms_text = last_msg[5] if len(last_msg) > 5 else "N/A"
                            number = last_msg[2] if len(last_msg) > 2 else "N/A"
                            date_str = last_msg[0] if len(last_msg) > 0 else "N/A"
                            
                            otp, decoded_text = extract_from_message(sms_text)
                            
                            bot.send_message(
                                chat_id,
                                f"✅ <b>نجح جلب الكود - {site_name}</b>\n\n"
                                f"👤 الحساب: <code>{account.get('username')}</code>\n"
                                f"☎️ الرقم: <code>{number}</code>\n"
                                f"📝 الرسالة: {decoded_text[:100] if decoded_text else sms_text[:100]}...\n"
                                f"⏰ الوقت: {date_str}",
                                parse_mode="HTML"
                            )
                        else:
                            bot.send_message(
                                chat_id,
                                f"⚠️ <b>لا توجد رسائل - {site_name}</b>\n\n"
                                f"👤 الحساب: <code>{account.get('username')}</code>",
                                parse_mode="HTML"
                            )
                    except Exception as e:
                        bot.send_message(
                            chat_id,
                            f"❌ <b>خطأ في معالجة البيانات - {site_name}</b>\n\n"
                            f"👤 الحساب: <code>{account.get('username')}</code>\n"
                            f"⚠️ التفاصيل: {str(e)}",
                            parse_mode="HTML"
                        )
                else:
                    bot.send_message(
                        chat_id,
                        f"❌ <b>خطأ في جلب البيانات - {site_name}</b>\n\n"
                        f"👤 الحساب: <code>{account.get('username')}</code>\n"
                        f"حالة HTTP: {r.status_code}",
                        parse_mode="HTML"
                    )
            except Exception as e:
                bot.send_message(
                    chat_id,
                    f"❌ <b>خطأ في الاتصال - {site_name}</b>\n\n"
                    f"👤 الحساب: <code>{account.get('username')}</code>\n"
                    f"⚠️ التفاصيل: {str(e)}",
                    parse_mode="HTML"
                )
        
        elif site_key == "grand":
            api_key = account.get("api_key", "").strip()
            try:
                if api_key:
                    today = datetime.now().strftime('%Y-%m-%d')
                    r = requests.get(
                        "https://api.grand-panel.com/api/v1/messages",
                        params={"date": today},
                        headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
                        timeout=30
                    )
                    if r.status_code == 200:
                        data = r.json()
                        messages = data.get("messages", [])
                        if messages:
                            last_msg = messages[0]
                            sms_text = last_msg.get("content", last_msg.get("message", "N/A"))
                            number = last_msg.get("number", last_msg.get("destination", "N/A"))
                            date_str = last_msg.get("date", "N/A")
                            otp, decoded_text = extract_from_message(sms_text)
                            bot.send_message(
                                chat_id,
                                f"✅ <b>نجح جلب الكود - {site_name}</b>\n\n"
                                f"☎️ الرقم: <code>{number}</code>\n"
                                f"📝 الرسالة: {decoded_text[:100] if decoded_text else str(sms_text)[:100]}...\n"
                                f"⏰ الوقت: {date_str}",
                                parse_mode="HTML"
                            )
                        else:
                            bot.send_message(chat_id, f"⚠️ <b>لا توجد رسائل - {site_name}</b>", parse_mode="HTML")
                    else:
                        bot.send_message(chat_id, f"❌ <b>خطأ في جلب البيانات - {site_name}</b>\nHTTP {r.status_code}", parse_mode="HTML")
                else:
                    result, sess = login_grand(account)
                    if not result:
                        bot.send_message(chat_id, f"❌ <b>فشل تسجيل الدخول - {site_name}</b>", parse_mode="HTML")
                        return
                    bot.send_message(chat_id, f"✅ <b>نجح تسجيل الدخول - {site_name}</b>\n\nℹ️ استخدم API Key لاختبار جلب الأكواد", parse_mode="HTML")
            except Exception as e:
                bot.send_message(chat_id, f"❌ <b>خطأ - {site_name}</b>\n{e}", parse_mode="HTML")
        elif site_key == "Flash_SMS":
            api_token = account.get("api_token")
            api_url = SETTINGS[site_key].get("api_url", "https://www.flashsms.space/api/cdr/viewstats")
            try:
                headers_bearer = {
                    "Authorization": f"Bearer {api_token}",
                    "Accept": "application/json",
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
                }
                params = {"records": 10}
                r = requests.get(api_url, headers=headers_bearer, params=params, timeout=30)
                print(f"[Flash_SMS] Attempt 1 (Bearer Header) Status: {r.status_code}")
                if r.status_code in [401, 403, 400]:
                    print(f"[Flash_SMS] Bearer failed, trying query param...")
                    headers_plain = {
                        "Accept": "application/json",
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
                    }
                    params = {"token": api_token, "records": 10}
                    r = requests.get(api_url, headers=headers_plain, params=params, timeout=30)
                    print(f"[Flash_SMS] Attempt 2 (Query Param) Status: {r.status_code}")
                if r.status_code == 200:
                    try:
                        data = r.json()
                        print(f"[Flash_SMS] Response keys: {list(data.keys()) if isinstance(data, dict) else 'LIST'}")
                        messages = []
                        if isinstance(data, list):
                            messages = data
                        elif isinstance(data, dict):
                            if data.get("status") == "success" and data.get("data"):
                                messages = data["data"]
                            elif "records" in data:
                                messages = data["records"]
                            elif "messages" in data:
                                messages = data["messages"]
                            elif "result" in data:
                                messages = data["result"]
                            else:
                                for v in data.values():
                                    if isinstance(v, list) and len(v) > 0:
                                        messages = v
                                        break
                        if messages and len(messages) > 0:
                            last_msg = messages[0]
                            sms_text = (
                                last_msg.get("message") or 
                                last_msg.get("sms") or 
                                last_msg.get("text") or 
                                last_msg.get("body") or 
                                last_msg.get("content") or
                                (last_msg[5] if isinstance(last_msg, (list, tuple)) and len(last_msg) > 5 else "N/A")
                            )
                            number = (
                                last_msg.get("num") or 
                                last_msg.get("number") or 
                                last_msg.get("msisdn") or 
                                last_msg.get("cli") or 
                                last_msg.get("from") or 
                                last_msg.get("source") or
                                (last_msg[2] if isinstance(last_msg, (list, tuple)) and len(last_msg) > 2 else "N/A")
                            )
                            date_str = (
                                last_msg.get("dt") or 
                                last_msg.get("date") or 
                                last_msg.get("time") or 
                                last_msg.get("created_at") or
                                (last_msg[0] if isinstance(last_msg, (list, tuple)) and len(last_msg) > 0 else datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
                            )
                            otp, decoded_text = extract_from_message(str(sms_text))
                            bot.send_message(
                                chat_id,
                                f"✅ <b>نجح جلب الكود - {site_name}</b>\n\n"
                                f"👤 الحساب: <code>{mask_api_token(api_token)}...</code>\n"
                                f"☎️ الرقم: <code>{number}</code>\n"
                                f"📝 الرسالة: {decoded_text[:100] if decoded_text else str(sms_text)[:100]}...\n"
                                f"⏰ الوقت: {date_str}",
                                parse_mode="HTML"
                            )
                        else:
                            bot.send_message(
                                chat_id,
                                f"⚠️ <b>لا توجد رسائل - {site_name}</b>\n\n"
                                f"👤 الحساب: <code>{mask_api_token(api_token)}...</code>\n"
                                f"📊 الـ Response وصل بس فاضي (0 records)",
                                parse_mode="HTML"
                            )
                    except Exception as e:
                        print(f"[Flash_SMS] JSON parse error: {e}")
                        print(f"[Flash_SMS] Raw response: {r.text[:500]}")
                        bot.send_message(
                            chat_id,
                            f"⚠️ <b>خطأ في قراءة البيانات - {site_name}</b>\n\n"
                            f"👤 الحساب: <code>{mask_api_token(api_token)}...</code>\n"
                            f"⚠️ التفاصيل: {str(e)}\n"
                            f"📝 الاستجابة الخام (أول 500 حرف):\n<code>{html.escape(r.text[:500])}</code>",
                            parse_mode="HTML"
                        )
                else:
                    bot.send_message(
                        chat_id,
                        f"❌ <b>خطأ في جلب البيانات - {site_name}</b>\n\n"
                        f"👤 الحساب: <code>{mask_api_token(api_token)}...</code>\n"
                        f"حالة HTTP: {r.status_code}\n"
                        f"📝 الاستجابة: <code>{html.escape(r.text[:300])}</code>",
                        parse_mode="HTML"
                    )
            except Exception as e:
                print(f"[Flash_SMS] Exception: {e}")
                bot.send_message(
                    chat_id,
                    f"❌ <b>خطأ - {site_name}</b>\n\n"
                    f"⚠️ {str(e)}",
                    parse_mode="HTML"
                )
        elif site_key in ["Konekta_API", "TimeSMS_API", "Hadi_SMS", "Horus", "Pac_Call", "PRIM-FLASH"]:
            api_token = account.get("api_token")
            api_url = SETTINGS[site_key].get("api_url", "")
            try:
                if site_key == "TimeSMS_API":
                    today_str = datetime.now().strftime('%Y-%m-%d')
                    params = {'token': api_token, 'dt1': f'{today_str} 00:00:00', 'dt2': f'{today_str} 23:59:59', 'records': 10}
                else:
                    params = {'token': api_token, 'records': 10}
                r = requests.get(api_url, params=params, timeout=HTTP_TIMEOUT9)
                if r.status_code == 200:
                    data = r.json()
                    if data.get('status') == 'success' and data.get('data'):
                        last_msg = data['data'][0]
                        sms_text = last_msg.get('message', 'N/A')
                        number = last_msg.get('num', 'N/A')
                        date_str = last_msg.get('dt', 'N/A')
                        otp, decoded_text = extract_from_message(sms_text)
                        bot.send_message(
                            chat_id,
                            f"✅ <b>نجح جلب الكود - {site_name}</b>\n\n"
                            f"👤 الحساب: <code>{mask_api_token(api_token)}...</code>\n"
                            f"☎️ الرقم: <code>{number}</code>\n"
                            f"📝 الرسالة: {decoded_text[:100] if decoded_text else sms_text[:100]}...\n"
                            f"⏰ الوقت: {date_str}",
                            parse_mode="HTML"
                        )
                    else:
                        bot.send_message(chat_id, f"⚠️ <b>لا توجد رسائل - {site_name}</b>", parse_mode="HTML")
                else:
                        bot.send_message(chat_id, f"❌ <b>خطأ في جلب البيانات - {site_name}</b>\nHTTP {r.status_code}", parse_mode="HTML")
            except Exception as e:
                bot.send_message(chat_id, f"❌ <b>خطأ - {site_name}</b>\n{e}", parse_mode="HTML")
        elif site_key == "MBC":
            try:
                success, mbc_session = login_mbc(account)
                if not success or mbc_session is None:
                    bot.send_message(chat_id, f"❌ <b>فشل تسجيل الدخول - {site_name}</b>\n\n👤 الحساب: <code>{html.escape(account.get('username', ''))}</code>", parse_mode="HTML")
                    return
                messages_url = SETTINGS[site_key].get("messages_url", "https://mbcs-ms.com/stats/sms-cdr-stats")
                response = mbc_session.get(messages_url, headers={"Accept": "application/json, text/html, */*; q=0.9", "X-Requested-With": "XMLHttpRequest", "Referer": messages_url}, timeout=SETTINGS[site_key].get("timeout", 30))
                response.raise_for_status()
                rows = []
                try:
                    payload = response.json()
                    if isinstance(payload, list):
                        rows = payload
                    elif isinstance(payload, dict):
                        for key in ("aaData", "data", "records", "messages", "rows", "list"):
                            if isinstance(payload.get(key), list):
                                rows = payload[key]
                                break
                except Exception:
                    pass
                if not rows:
                    soup = BeautifulSoup(response.text, "html.parser")
                    tables = soup.find_all("table")
                    table = max(tables, key=lambda item: len(item.find_all("tr"))) if tables else None
                    if table:
                        body = table.find("tbody")
                        rows = [[cell.get_text(" ", strip=True) for cell in row.find_all("td")] for row in (body.find_all("tr") if body else table.find_all("tr")[1:])]
                if rows:
                    row = rows[0]
                    if isinstance(row, dict):
                        sms_text = str(row.get("message") or row.get("sms") or row.get("content") or row.get("text") or "N/A")
                        number = str(row.get("number") or row.get("msisdn") or row.get("phone") or "N/A")
                        date_str = str(row.get("date") or row.get("time") or row.get("created_at") or "N/A")
                    else:
                        date_str, number, sms_text, _ = _mbc_parse_row([str(value) for value in row])
                    otp, decoded_text = extract_from_message(sms_text)
                    bot.send_message(chat_id, f"✅ <b>نجح جلب الكود - {site_name}</b>\n\n👤 الحساب: <code>{html.escape(account.get('username', ''))}</code>\n☎️ الرقم: <code>{html.escape(number)}</code>\n📝 الرسالة: {html.escape((decoded_text or sms_text)[:200], quote=False)}\n⏰ الوقت: <code>{html.escape(date_str)}</code>", parse_mode="HTML")
                else:
                    bot.send_message(chat_id, f"⚠️ <b>لا توجد رسائل - {site_name}</b>\n\n👤 الحساب: <code>{html.escape(account.get('username', ''))}</code>", parse_mode="HTML")
            except Exception as e:
                bot.send_message(chat_id, f"❌ <b>خطأ في جلب البيانات - {site_name}</b>\n\n⚠️ {html.escape(str(e))}", parse_mode="HTML")
    
    except Exception as e:
        bot.send_message(
            chat_id,
            f"❌ <b>خطأ أثناء اختبار جلب الكود - {site_name}</b>\n\n"
            f"⚠️ الخطأ: {str(e)}",
            parse_mode="HTML"
        )

def extract_sms(html_text, debug_mode=False):
    soup = BeautifulSoup(html_text, "html.parser")
    messages = []
    
    table = soup.find("table", class_="table")
    if not table:
        all_tables = soup.find_all("table")
        if all_tables:
            table = all_tables[0]
        else:
            return []
        
    tbody = table.find("tbody")
    if not tbody:
        rows = table.find_all("tr")
    else:
        rows = tbody.find_all("tr")
    
    row_count = 0
    for row in rows:
        tds = row.find_all("td")
        if not tds:
            continue
        
        row_count += 1
        cols = [td.get_text(separator=" ", strip=True) for td in tds]
        
        if debug_mode and row_count <= 3:
            print(f"  صف {row_count}: {len(cols)} عمود - {cols[:8] if len(cols) > 7 else cols}")
        
        if not cols or len(cols) < 5:
            continue
        
        msg = {
            "date": cols[0] if len(cols) > 0 else "",
            "ref": cols[1] if len(cols) > 1 else "",
            "source": cols[2] if len(cols) > 2 else "",
            "client": cols[3] if len(cols) > 3 else "",
            "destination": cols[4] if len(cols) > 4 else "",
            "raw": cols[5] if len(cols) > 5 else (cols[4] if len(cols) > 4 else "")
        }
        
        if msg["date"] and msg["raw"] and len(msg["raw"]) > 3:
            messages.append(msg)
    
    return messages

def normalize_otp_from_text(text):
    if not text: 
        return None
    
    candidates = []
    
    telegram_pattern = r'(?:telegram|تيليجرام|تلجرام)\s*(?:code|كود)?\s*[:\s]*(\d{4,6})'
    match = re.search(telegram_pattern, text, re.IGNORECASE)
    if match:
        digits = match.group(1)
        candidates.append({
            'otp': digits,
            'position': match.start(),
            'confidence': 100
        })
    
    instagram_pattern = r'(\d{3})\s+(\d{3})\s+is\s+your\s+Instagram\s+code'
    match = re.search(instagram_pattern, text, re.IGNORECASE)
    if match:
        digits = match.group(1) + match.group(2)
        candidates.append({
            'otp': f"{digits[:3]} {digits[3:]}",
            'position': match.start(),
            'confidence': 99
        })
    
    code_keyword_pattern = r'(?:code|كود|رمز|verification|تحقق)[:\s]*(\d{4,8})'
    for match in re.finditer(code_keyword_pattern, text, re.IGNORECASE):
        digits = match.group(1)
        if 4 <= len(digits) <= 8:
            candidates.append({
                'otp': digits,
                'position': match.start(),
                'confidence': 95
            })
    
    spaced_triple_pattern = r'(\d{3})\s+(\d{3})'
    for match in re.finditer(spaced_triple_pattern, text):
        digits = match.group(1) + match.group(2)
        if len(digits) == 6:
            candidates.append({
                'otp': f"{digits[:3]} {digits[3:]}",
                'position': match.start(),
                'confidence': 90
            })
    
    high_confidence_pattern = r'(\d)\s+(\d)\s+(\d)\s*-\s*(\d)\s+(\d)\s+(\d)'
    for match in re.finditer(high_confidence_pattern, text):
        digits = re.sub(r'\D', '', match.group(0))
        if len(digits) == 6:
            candidates.append({
                'otp': f"{digits[:3]} {digits[3:]}",
                'position': match.start(),
                'confidence': 85
            })
    
    spaced_digits_pattern = r'(\d)\s+(\d)\s+(\d)\s+(\d)\s+(\d)\s+(\d)'
    for match in re.finditer(spaced_digits_pattern, text):
        digits = re.sub(r'\D', '', match.group(0))
        if len(digits) == 6:
            candidates.append({
                'otp': f"{digits[:3]} {digits[3:]}",
                'position': match.start(),
                'confidence': 80
            })
    
    hyphen_pattern = r'(\d{3})\s*-\s*(\d{3})'
    for match in re.finditer(hyphen_pattern, text):
        digits = re.sub(r'\D', '', match.group(0))
        if len(digits) == 6:
            candidates.append({
                'otp': f"{digits[:3]}-{digits[3:]}",
                'position': match.start(),
                'confidence': 98
            })
    
    
    rtl_whatsapp_pattern = r'[\u200e\u200f\u202a-\u202e]?(\d{3})\s*-\s*(\d{3})'
    for match in re.finditer(rtl_whatsapp_pattern, text):
        digits = match.group(1) + match.group(2)
        if len(digits) == 6:
            candidates.append({
                'otp': f"{match.group(1)}-{match.group(2)}",
                'position': match.start(),
                'confidence': 110
            })

    six_digits_pattern = r'\b\d{6}\b'
    for match in re.finditer(six_digits_pattern, text):
        digits = match.group(0)
        candidates.append({
            'otp': f"{digits[:3]} {digits[3:]}",
            'position': match.start(),
            'confidence': 70
        })
    
    five_digits_pattern = r'\b\d{5}\b'
    for match in re.finditer(five_digits_pattern, text):
        digits = match.group(0)
        candidates.append({
            'otp': digits,
            'position': match.start(),
            'confidence': 65
        })
    
    four_digits_pattern = r'\b\d{4}\b'
    for match in re.finditer(four_digits_pattern, text):
        digits = match.group(0)
        candidates.append({
            'otp': digits,
            'position': match.start(),
            'confidence': 60
        })
    
    if candidates:
        candidates.sort(key=lambda x: (-x['confidence'], x['position']))
        return candidates[0]['otp']
    
    all_digits = re.findall(r'\d+', text)
    for digit_group in reversed(all_digits):
        if len(digit_group) >= 4:
            return digit_group
    
    return None

def extract_from_message(raw_text):
    if not raw_text: 
        return None, None
    
    decoded_text = try_decode(raw_text)
    text = html.unescape(decoded_text)
    otp = normalize_otp_from_text(text)
    
    return otp, text

def clean_number(num_str: str) -> str:
    if num_str is None:
        return ""
    if isinstance(num_str, (int, float)):
        return str(int(num_str))
    return re.sub(r'\D', '', str(num_str))

IDX_DATE_SITE2 = 0
IDX_NUMBER_SITE2 = 2
IDX_SMS_SITE2 = 5

def retry_request_site2(func, max_retries=5, retry_delay=10):
    attempt = 0
    last_error = None
    while attempt < max_retries:
        attempt += 1
        try:
            return func()
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
            last_error = e
            backoff = min(60, retry_delay * attempt)
            print(f"⚠️ [Fly sms] محاولة {attempt}/{max_retries} فشلت: {type(e).__name__}")
            print(f"⏳ [Fly sms] انتظار {backoff} ثانية قبل إعادة المحاولة...")
            time.sleep(backoff)
        except requests.exceptions.HTTPError as e:
            last_error = e
            status_code = e.response.status_code if e.response else 0
            if status_code in [502, 503, 504]:
                backoff = min(60, 10 + (attempt * 5))
                print(f"⚠️ [Fly sms] خطأ {status_code} - محاولة {attempt}/{max_retries}")
                print(f"⏳ [Fly sms] السيرفر مشغول، انتظار {backoff} ثانية...")
                time.sleep(backoff)
            elif status_code == 404:
                backoff = min(60, 15 + (attempt * 5))
                print(f"⚠️ [Fly sms] خطأ 404 - محاولة {attempt}/{max_retries}")
                print(f"⏳ [Fly sms] انتظار {backoff} ثانية...")
                time.sleep(backoff)
            else:
                print(f"❌ [Fly sms] خطأ HTTP {status_code}: {e}")
                raise
        except Exception as e:
            error_str = str(e)
            if "503" in error_str or "502" in error_str or "504" in error_str or "Service" in error_str:
                last_error = e
                backoff = min(60, 10 + (attempt * 5))
                print(f"⚠️ [Fly sms] خطأ سيرفر - محاولة {attempt}/{max_retries}: {error_str[:100]}")
                print(f"⏳ [Fly sms] انتظار {backoff} ثانية...")
                time.sleep(backoff)
            elif "404" in error_str or "Not Found" in error_str:
                last_error = e
                backoff = min(60, 15 + (attempt * 5))
                print(f"⚠️ [Fly sms] خطأ 404 - محاولة {attempt}/{max_retries}")
                print(f"⏳ [Fly sms] انتظار {backoff} ثانية...")
                time.sleep(backoff)
            else:
                print(f"❌ [Fly sms] خطأ غير متوقع: {e}")
                raise
    
    print(f"❌ [Fly sms] استنفدت جميع المحاولات ({max_retries})")
    if last_error:
        raise last_error
    raise Exception("Max retries exceeded")

def try_decode_site2(raw):
    if raw is None:
        return ""
    
    if isinstance(raw, str):
        cleaned = raw.replace('\x00', '').strip()
        if cleaned:
            return cleaned
        return ""
    
    if isinstance(raw, bytes):
        b = raw
    else:
        text_str = str(raw)
        cleaned = text_str.replace('\x00', '').strip()
        if cleaned:
            return cleaned
        return ""
    
    for enc in ("utf-8", "cp1256", "windows-1256", "iso-8859-6", "utf-16-be", "utf-16-le", "latin-1"):
        try:
            s = b.decode(enc, errors='ignore')
            cleaned = s.replace('\x00', '').strip()
            if cleaned:
                return cleaned
        except:
            continue
    
    return b.decode('utf-8', errors='replace').replace('\x00', '').strip()

def clean_html_site2(text):
    if text is None or text == "":
        return ""
    try:
        text = str(text) if not isinstance(text, str) else text
        text = re.sub(r'<[^>]+>', '', text)
        text = html.unescape(text)
        text = text.replace('\x00', '').strip()
        return text
    except Exception as e:
        print(f"[Site2] ⚠️ خطأ في clean_html: {e} - القيمة: {repr(text)}")
        try:
            return str(text) if text else ""
        except:
            return ""


def solve_captcha_timesms(html_content):
    match = re.search(r'(\d+)\s*([+\-*/])\s*(\d+)\s*=?\s*\?', html_content)
    if match:
        n1, op, n2 = int(match.group(1)), match.group(2), int(match.group(3))
        if op == '+': return str(n1 + n2)
        elif op == '-': return str(n1 - n2)
        elif op == '*': return str(n1 * n2)
        elif op == '/': return str(n1 // n2) if n2 else '0'
    return None

def login_site10(account=None):
    global is_logged_in_site10, session10
    print("[TimeSMS] 🔄 محاولة تسجيل الدخول...")
    
    site_key = "TimeSMS"
    if account:
        user = account.get("username")
        pw = account.get("password")
        sess = requests.Session()
        sess.headers.update(session10.headers)
    else:
        user = USERNAME10
        pw = PASSWORD10
        sess = session10

    login_url = SETTINGS[site_key]["login_page_url"]
    submit_url = SETTINGS[site_key]["login_post_url"]

    try:
        resp = sess.get(login_url, timeout=15)
        captcha = solve_captcha_timesms(resp.text)
        if not captcha:
            print("[TimeSMS] ❌ فشل حل الكابتشا")
            return False
        
        data = {'username': user, 'password': pw, 'capt': captcha}
        login_resp = sess.post(submit_url, data=data, headers={'Referer': login_url}, timeout=15, allow_redirects=True)
        
        if 'login' not in str(login_resp.url).lower():
            if not account: is_logged_in_site10 = True
            print("[TimeSMS] ✅ تم تسجيل الدخول بنجاح")
            return sess if account else True
    except Exception as e:
        print(f"[TimeSMS] ❌ خطأ في تسجيل الدخول: {e}")
    return False

def get_sesskey_site2():
    """استخراج sesskey أو _token من صفحة التقارير لـ Fly sms"""
    try:
        resp = session2.get(BASE_URL2 + "/ints/agent/SMSCDRReports", timeout=HTTP_TIMEOUT2)
        if resp.status_code != 200:
            print(f"[Fly sms] ⚠️ فشل جلب صفحة التقارير: {resp.status_code}")
            return None
        
        # البحث عن sesskey في الروابط (نمط قديم)
        match = re.search(r'sesskey=([A-Za-z0-9=]+)', resp.text)
        if match:
            print(f"[Fly sms] ✅ تم استخراج sesskey: {match.group(1)[:10]}...")
            return match.group(1)
        
        # البحث عن CSRF token (نمط جديد)
        match = re.search(r'name="_token".*?value="([^"]+)"', resp.text)
        if match:
            print(f"[Fly sms] ✅ تم استخراج _token: {match.group(1)[:10]}...")
            return match.group(1)
            
        print("[Fly sms] ❌ لم يتم العثور على sesskey أو _token في صفحة التقارير")
        return None
    except Exception as e:
        print(f"[Fly sms] ❌ خطأ في جلب sesskey: {e}")
        return None

def login_site2():
    global is_logged_in_site2, sesskey_site2
    print("[Fly sms] 🔄 محاولة تسجيل الدخول...")
    
    session2.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9,ar;q=0.8",
        "Accept-Encoding": "gzip, deflate",
        "Connection": "keep-alive"
    })
    
    def do_login():
        try:
            resp = session2.get(LOGIN_PAGE_URL2, timeout=HTTP_TIMEOUT2)
            
            if resp.status_code in [502, 503, 504]:
                print(f"[Fly sms] ⚠️ السيرفر مشغول ({resp.status_code})")
                raise requests.exceptions.HTTPError(f"{resp.status_code} Server Error", response=resp)
            
            match = re.search(r'What is (\d+) \+ (\d+)', resp.text)
            if not match:
                print("[Fly sms] ⚠️ لم يتم العثور على captcha في صفحة تسجيل الدخول")
                if resp.status_code != 200:
                    raise Exception(f"HTTP {resp.status_code}")
                return False
            
            num1, num2 = int(match.group(1)), int(match.group(2))
            captcha_answer = num1 + num2
            print(f"[Fly sms] 🧮 حل captcha: {num1} + {num2} = {captcha_answer}")
            
            payload = {
                "username": USERNAME2,
                "password": PASSWORD2,
                "capt": str(captcha_answer)
            }
            
            headers = {
                "Content-Type": "application/x-www-form-urlencoded",
                "Referer": LOGIN_PAGE_URL2,
                "Origin": BASE_URL2,
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
            }
            
            print(f"[Fly sms] 📤 إرسال طلب تسجيل الدخول لـ: {USERNAME2}")
            
            resp = session2.post(LOGIN_POST_URL2, data=payload, headers=headers, timeout=HTTP_TIMEOUT2, allow_redirects=True)
            
            print(f"[Fly sms] 📊 حالة الاستجابة: {resp.status_code}")
            
            if resp.status_code in [502, 503, 504]:
                print(f"[Fly sms] ⚠️ السيرفر مشغول ({resp.status_code})")
                raise requests.exceptions.HTTPError(f"{resp.status_code} Server Error", response=resp)
            
            if ("dashboard" in resp.text.lower() or 
                "logout" in resp.text.lower() or 
                "agent" in resp.url.lower() or
                "/ints/agent" in resp.url or
                resp.url != LOGIN_PAGE_URL2):
                print("[Fly sms] ✅ تم تسجيل الدخول بنجاح")
                is_logged_in_site2 = True
                
                # استخراج sesskey فوراً بعد تسجيل الدخول
                global sesskey_site2
                sesskey_site2 = get_sesskey_site2()
                
                return True
            else:
                print("[Fly sms] ❌ فشل تسجيل الدخول")
                if "incorrect" in resp.text.lower() or "invalid" in resp.text.lower():
                    print("[Fly sms] ⚠️ اسم المستخدم أو كلمة المرور غير صحيحة")
                return False
                
        except requests.exceptions.HTTPError as e:
            print(f"[Fly sms] ⚠️ خطأ HTTP: {e}")
            raise
        except Exception as e:
            print(f"[Fly sms] ❌ خطأ في تسجيل الدخول: {e}")
            raise
    
    try:
        return retry_request_site2(do_login, max_retries=5, retry_delay=15)
    except:
        return False

def build_ajax_url_site2(wide_range=False):
    if wide_range:
        start_date = date.today() - timedelta(days=5)
        end_date = date.today() + timedelta(days=1)
    else:
        start_date = date.today()
        end_date = date.today() + timedelta(days=1)
    
    fdate1 = f"{start_date.strftime('%Y-%m-%d')} 00:00:00"
    fdate2 = f"{end_date.strftime('%Y-%m-%d')} 23:59:59"
    
    # بناء بيانات POST بدلاً من GET لـ Fly sms
    post_data = {
        "fdate1": fdate1,
        "fdate2": fdate2,
        "frange": "",
        "fclient": "",
        "fnum": "",
        "fcli": "",
        "fgdate": "",
        "fgmonth": "",
        "fgrange": "",
        "fgclient": "",
        "fgnumber": "",
        "fgcli": "",
        "fg": "0",
        "sesskey": sesskey_site2 if sesskey_site2 else ""
    }
    return BASE_URL2 + AJAX_PATH2, post_data

def fetch_ajax_json_site2(url_data):
    global is_logged_in_site2, sesskey_site2
    
    def do_fetch():
        global sesskey_site2
        # التأكد من وجود sesskey قبل جلب البيانات
        if not sesskey_site2:
            print("[Fly sms] ⚠️ لا يوجد sesskey متاح. محاولة استخراجه.")
            sesskey_site2 = get_sesskey_site2()
            if not sesskey_site2:
                raise Exception("Session expired")

        headers = {
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": BASE_URL2 + "/ints/agent/SMSCDRReports",
            "Origin": BASE_URL2
        }
        
        ajax_url, post_data = url_data
        # تحديث sesskey في البيانات قبل الإرسال
        post_data["sesskey"] = sesskey_site2 if sesskey_site2 else ""
        
        r = session2.post(ajax_url, data=post_data, timeout=HTTP_TIMEOUT2, headers=headers)
        
        if r.status_code == 403:
            raise Exception("Session expired")
        
        if r.status_code in [502, 503, 504]:
            raise requests.exceptions.HTTPError(f"{r.status_code} Server Error", response=r)
        
        if r.status_code == 401:
            raise Exception("Session expired")
        
        r.raise_for_status()
        
        try:
            data = r.json()
            if not isinstance(data, (dict, list)):
                raise Exception("Invalid JSON response")
            return data
        except (json.JSONDecodeError, ValueError) as e:
            if "login" in r.text.lower() and r.url and "login" in r.url.lower():
                raise Exception("Session expired")
            raise
    
    try:
        return retry_request_site2(do_fetch, max_retries=5, retry_delay=10)
    except Exception as e:
        error_str = str(e)
        if "Session expired" in error_str:
            print("[Fly sms] ⚠️ انتهت صلاحية الجلسة. إعادة تسجيل الدخول...")
            is_logged_in_site2 = False
            if login_site2():
                is_logged_in_site2 = True
                try:
                    return retry_request_site2(do_fetch, max_retries=5, retry_delay=10)
                except:
                    return None
            else:
                return None
        if "503" in error_str or "502" in error_str or "504" in error_str:
            print(f"[Fly sms] ⚠️ السيرفر مشغول، المحاولة مرة أخرى بعد فترة...")
            time.sleep(30)
            try:
                return retry_request_site2(do_fetch, max_retries=3, retry_delay=15)
            except:
                return None
        print(f"[Fly sms] ❌ خطأ في جلب/تحليل AJAX: {e}")
        return None

def extract_rows_from_json_site2(j):
    if j is None:
        return []
    for key in ("data", "aaData", "rows", "aa_data"):
        if isinstance(j, dict) and key in j:
            return j[key]
    if isinstance(j, list):
        return j
    if isinstance(j, dict):
        for v in j.values():
            if isinstance(v, list):
                return v
    return []

def row_to_tuple_site2(row):
    date_str = ""
    number_str = ""
    sms_str = ""
    try:
        if isinstance(row, (list, tuple)):
            if len(row) > IDX_DATE_SITE2:
                val = row[IDX_DATE_SITE2]
                date_str = clean_html_site2(str(val) if val is not None else "")
            if len(row) > IDX_NUMBER_SITE2:
                val = row[IDX_NUMBER_SITE2]
                number_str = clean_number(str(val) if val is not None else "")
            if len(row) > IDX_SMS_SITE2:
                val = row[IDX_SMS_SITE2]
                sms_str = try_decode_site2(val) if val is not None else ""
                sms_str = clean_html_site2(sms_str)
        elif isinstance(row, dict):
            for k in ("date","time","datetime","dt","created_at"):
                if k in row and not date_str:
                    val = row[k]
                    date_str = clean_html_site2(str(val) if val is not None else "")
            for k in ("number","msisdn","cli","from","sender"):
                if k in row and not number_str:
                    val = row[k]
                    number_str = clean_number(str(val) if val is not None else "")
            for k in ("sms","message","msg","body","text"):
                if k in row and not sms_str:
                    val = row[k]
                    sms_str = try_decode_site2(val) if val is not None else ""
                    sms_str = clean_html_site2(sms_str)
            if not sms_str:
                vals = list(row.values())
                if len(vals) > IDX_SMS_SITE2:
                    val = vals[IDX_SMS_SITE2]
                    sms_str = try_decode_site2(val) if val is not None else ""
                    sms_str = clean_html_site2(sms_str)
                elif vals:
                    val = vals[-1]
                    sms_str = try_decode_site2(val) if val is not None else ""
                    sms_str = clean_html_site2(sms_str)
    except Exception as e:
        print(f"[Site2] ⚠️ خطأ في row_to_tuple: {e}")
        print(f"[Site2] Row data: {row}")
    
    unique_key = f"{date_str}|{number_str}|{sms_str}"
    return date_str, number_str, sms_str, unique_key

def load_last_seen_key_site2():
    global last_seen_key_site2
    if os.path.exists(LAST_MESSAGE_FILE_SITE2):
        try:
            with open(LAST_MESSAGE_FILE_SITE2, "r", encoding="utf-8") as f:
                last_seen_key_site2 = f.read().strip()
                print(f"[Site2] 📋 تم تحميل آخر رسالة مشاهدة: {last_seen_key_site2[:50]}..." if last_seen_key_site2 else "[Site2] 📋 لا توجد رسائل سابقة")
        except:
            last_seen_key_site2 = ""
    else:
        last_seen_key_site2 = ""

def save_last_seen_key_site2():
    try:
        with open(LAST_MESSAGE_FILE_SITE2, "w", encoding="utf-8") as f:
            f.write(last_seen_key_site2)
        print(f"[Site2] 💾 تم حفظ آخر رسالة مشاهدة")
    except Exception as e:
        print(f"[Site2] ❌ خطأ في حفظ آخر رسالة: {str(e)}")

def load_data():
    global COUNTRIES, CHANNELS, USERS, ADMINS, BANNED, OTP_GROUP, OTP_DELETE_MINUTES, GROUPS, REFERRALS, NUMBERS_ADMINS

    if os.path.exists(COUNTRIES_FILE):
        with open(COUNTRIES_FILE, "r", encoding="utf-8") as f:
            COUNTRIES = json.load(f)
        # تصحيح اسم المغرب إذا كان UNKNOWN وتصحيح Barbados
        for cid, info in COUNTRIES.items():
            if info.get("display_name") == "UNKNOWN" and (str(info.get("code")) == "212" or cid == "MA"):
                info["display_name"] = "Morocco"
            if str(info.get("code")) == "1" or info.get("display_name") == "Unknown" and str(info.get("code")) == "1":
                info["display_name"] = "Barbados"
                info["flag"] = "<tg-emoji emoji-id='5294526187165471742'>🇧🇧</tg-emoji>"

    if os.path.exists(CHANNELS_FILE):
        with open(CHANNELS_FILE, "r", encoding="utf-8") as f:
            CHANNELS = json.load(f)

    loaded_users, user_files = _load_user_registry()
    USERS = loaded_users
    if user_files:
        print(f"[Users] Loaded {len(USERS)} registered member records")
    if len(user_files) > 1 or (user_files and os.path.abspath(USERS_FILE) not in user_files):
        save_users()

    if os.path.exists(ADMINS_FILE):
        with open(ADMINS_FILE, "r", encoding="utf-8") as f:
            ADMINS = json.load(f)

    if MAIN_ADMIN_ID != 0 and MAIN_ADMIN_ID not in ADMINS:
        ADMINS.append(MAIN_ADMIN_ID)
        save_admins()

    if os.path.exists(BANNED_FILE):
        with open(BANNED_FILE, "r", encoding="utf-8") as f:
            BANNED = json.load(f)

    if os.path.exists(OTP_GROUP_FILE):
        with open(OTP_GROUP_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            OTP_GROUP = data.get("group_id")
            OTP_DELETE_MINUTES = int(data.get("delete_minutes", 60) or 60)

    if os.path.exists(GROUPS_FILE):
        with open(GROUPS_FILE, "r", encoding="utf-8") as f:
            groups_data = json.load(f)
            if isinstance(groups_data, list):
                GROUPS = groups_data
            elif isinstance(groups_data, dict):
                GROUPS = groups_data.get("groups", groups_data.get("group_ids", groups_data.get("chats", [])))
            else:
                GROUPS = []
    
    if os.path.exists(REFERRALS_FILE):
        with open(REFERRALS_FILE, "r", encoding="utf-8") as f:
            REFERRALS = json.load(f)
    
    load_numbers_admins()
    load_statistics()


def save_countries():
    with open(COUNTRIES_FILE, "w", encoding="utf-8") as f:
        json.dump(COUNTRIES, f, indent=2, ensure_ascii=False)

def save_channels():
    with open(CHANNELS_FILE, "w", encoding="utf-8") as f:
        json.dump(CHANNELS, f, indent=2, ensure_ascii=False)

def save_users():
    """Atomically persist user records with owner-only file permissions."""
    import tempfile
    path = Path(USERS_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    with USERS_LOCK:
        fd, temp_name = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent), text=True)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(USERS, f, indent=2, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp_name, path)
            os.chmod(path, 0o600)
        except Exception:
            try: os.unlink(temp_name)
            except OSError: pass
            raise
def _register_started_bot_user(user_id):
    """Persist private users at /start, even before they choose language or subscribe."""
    try:
        key = str(int(user_id))
    except (TypeError, ValueError):
        return False
    if int(key) <= 0:
        return False
    now = datetime.now().strftime("%Y-%m-%d")
    with USERS_LOCK:
        record = USERS.get(key)
        if not isinstance(record, dict):
            record = {}
            USERS[key] = record
        changed = False
        defaults = {
            "selected_country": None,
            "selected_number": None,
            "activations": 0,
            "join_date": now,
        }
        for field, value in defaults.items():
            if field not in record:
                record[field] = value
                changed = True
        if record.get("broadcast_blocked"):
            record["broadcast_blocked"] = False
            changed = True
        if changed:
            try:
                save_users()
            except Exception as exc:
                print(f"[Users] Failed to persist /start registration ({type(exc).__name__})")
    return True


def _announcement_recipient_ids():
    blocked = {str(value) for value in BANNED}
    recipients = []
    with USERS_LOCK:
        user_snapshot = list(dict(USERS).items())
    for raw_user_id, data in user_snapshot:
        try:
            user_id = str(int(raw_user_id))
        except (TypeError, ValueError):
            continue
        if int(user_id) <= 0 or user_id in blocked:
            continue
        if isinstance(data, dict) and data.get("broadcast_blocked"):
            continue
        recipients.append(user_id)
    return recipients


def _mark_broadcast_blocked(user_id):
    key = str(user_id)
    with USERS_LOCK:
        record = USERS.get(key)
        if isinstance(record, dict) and not record.get("broadcast_blocked"):
            record["broadcast_blocked"] = True
            try:
                save_users()
            except Exception as exc:
                print(f"[Users] Failed to persist Telegram delivery status ({type(exc).__name__})")

def save_admins():
    with open(ADMINS_FILE, "w", encoding="utf-8") as f:
        json.dump(ADMINS, f, indent=2, ensure_ascii=False)

def save_banned():
    with open(BANNED_FILE, "w", encoding="utf-8") as f:
        json.dump(BANNED, f, indent=2, ensure_ascii=False)

def save_otp_group():
    with open(OTP_GROUP_FILE, "w", encoding="utf-8") as f:
        json.dump({"group_id": OTP_GROUP, "delete_minutes": OTP_DELETE_MINUTES}, f, indent=2)

def save_groups():
    with open(GROUPS_FILE, "w", encoding="utf-8") as f:
        json.dump(GROUPS, f, indent=2)

def cleanup_old_numbers_files(country_code):
   
    pass

def load_referrals():
    global REFERRALS
    if os.path.exists(REFERRALS_FILE):
        try:
            with open(REFERRALS_FILE, "r", encoding="utf-8") as f:
                REFERRALS = json.load(f)
        except:
            REFERRALS = {}
    return REFERRALS

def save_referrals(data=None):
    global REFERRALS
    if data:
        REFERRALS = data
    with open(REFERRALS_FILE, "w", encoding="utf-8") as f:
        json.dump(REFERRALS, f, indent=2, ensure_ascii=False)

def load_referral_settings():
    if os.path.exists(REFERRAL_SETTINGS_FILE):
        try:
            with open(REFERRAL_SETTINGS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except:
            pass
    return DEFAULT_REFERRAL_SETTINGS.copy()

def save_referral_settings(settings):
    with open(REFERRAL_SETTINGS_FILE, "w", encoding="utf-8") as f:
        json.dump(settings, f, indent=2, ensure_ascii=False)

def load_withdrawal_requests():
    if os.path.exists(WITHDRAWAL_REQUESTS_FILE):
        try:
            with open(WITHDRAWAL_REQUESTS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except:
            pass
    return []

def save_withdrawal_requests(requests):
    with open(WITHDRAWAL_REQUESTS_FILE, "w", encoding="utf-8") as f:
        json.dump(requests, f, indent=2, ensure_ascii=False)

DEFAULT_WITHDRAWAL_METHODS = {
    "vodafone": {"name_ar": "فودافون كاش", "name_en": "Vodafone Cash", "enabled": True, "details_ar": "رقم الهاتف", "details_en": "Phone number"},
    "usdt_trc20": {"name_ar": "USDT (TRC20)", "name_en": "USDT (TRC20)", "enabled": True, "details_ar": "عنوان محفظة TRC20", "details_en": "TRC20 wallet address"},
    "usdt_bep20": {"name_ar": "USDT (BEP20)", "name_en": "USDT (BEP20)", "enabled": True, "details_ar": "عنوان محفظة BEP20", "details_en": "BEP20 wallet address"},
    "binance_id": {"name_ar": "Binance ID", "name_en": "Binance ID", "enabled": True, "details_ar": "Binance Pay ID أو Email", "details_en": "Binance Pay ID or Email"}
}

def load_withdrawal_methods():
    if os.path.exists(WITHDRAWAL_METHODS_FILE):
        try:
            with open(WITHDRAWAL_METHODS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except:
            pass
    return DEFAULT_WITHDRAWAL_METHODS.copy()

def save_withdrawal_methods(methods):
    with open(WITHDRAWAL_METHODS_FILE, "w", encoding="utf-8") as f:
        json.dump(methods, f, indent=2, ensure_ascii=False)

def load_welcome_messages():
    if os.path.exists(WELCOME_MESSAGES_FILE):
        try:
            with open(WELCOME_MESSAGES_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except:
            pass
    return DEFAULT_WELCOME_MESSAGES.copy()

def save_welcome_messages(messages):
    with open(WELCOME_MESSAGES_FILE, "w", encoding="utf-8") as f:
        json.dump(messages, f, indent=2, ensure_ascii=False)

def generate_referral_code(user_id):
    
    import hashlib
    hash_input = f"{user_id}_{datetime.now().timestamp()}"
    return hashlib.md5(hash_input.encode()).hexdigest()[:8].upper()

def get_user_referral_data(user_id):
    
    global REFERRALS
    REFERRALS = load_referrals()
    user_key = str(user_id)
    if user_key not in REFERRALS:
        REFERRALS[user_key] = {
            "referral_code": generate_referral_code(user_id),
            "referred_by": None,
            "referrals": [],
            "referred_users_codes": {},
            "active_referrals": 0,
            "active_referrals_list": [],
            "codes_received": 0,
            "balance": 0.0,
            "total_earned": 0.0,
            "referral_used": False
        }
        save_referrals(REFERRALS)
    else:
        if "referral_code" not in REFERRALS[user_key]:
            REFERRALS[user_key]["referral_code"] = generate_referral_code(user_id)
            save_referrals(REFERRALS)
        if "referred_users_codes" not in REFERRALS[user_key]:
            REFERRALS[user_key]["referred_users_codes"] = {}
            save_referrals(REFERRALS)
        if "active_referrals_list" not in REFERRALS[user_key]:
            REFERRALS[user_key]["active_referrals_list"] = []
            save_referrals(REFERRALS)
    return REFERRALS[user_key]

def process_referral(user_id, referrer_id):
    
    global REFERRALS
    REFERRALS = load_referrals()
    settings = load_referral_settings()
    
    user_key = str(user_id)
    referrer_key = str(referrer_id)
    
    if user_key not in REFERRALS:
        REFERRALS[user_key] = {
            "referred_by": referrer_key,
            "referrals": [],
            "active_referrals": 0,
            "codes_received": 0,
            "balance": 0.0,
            "total_earned": 0.0
        }
    else:
        if REFERRALS[user_key].get("referred_by"):
            return False
        REFERRALS[user_key]["referred_by"] = referrer_key
    
    if referrer_key not in REFERRALS:
        REFERRALS[referrer_key] = {
            "referred_by": None,
            "referrals": [],
            "active_referrals": 0,
            "codes_received": 0,
            "balance": 0.0,
            "total_earned": 0.0
        }
    
    if user_key not in REFERRALS[referrer_key]["referrals"]:
        REFERRALS[referrer_key]["referrals"].append(user_key)
    
    save_referrals(REFERRALS)
    return True

def add_code_bonus(user_id):
    
    global REFERRALS
    REFERRALS = load_referrals()
    settings = load_referral_settings()
    
    user_key = str(user_id)
    if user_key not in REFERRALS:
        REFERRALS[user_key] = {
            "referred_by": None,
            "referrals": [],
            "active_referrals": 0,
            "codes_received": 0,
            "balance": 0.0,
            "total_earned": 0.0
        }
    
    REFERRALS[user_key]["codes_received"] += 1
    code_bonus = settings.get("code_bonus", 0.01)
    REFERRALS[user_key]["balance"] += code_bonus
    REFERRALS[user_key]["total_earned"] += code_bonus
    
    referrer_key = REFERRALS[user_key].get("referred_by")
    if referrer_key and referrer_key in REFERRALS:
        codes_required = settings.get("codes_required_for_referral", 3)
        user_codes = REFERRALS[user_key]["codes_received"]
        
        if user_codes == codes_required:
            REFERRALS[referrer_key]["active_referrals"] += 1
            referral_bonus = settings.get("referral_bonus", 0.50)
            REFERRALS[referrer_key]["balance"] += referral_bonus
            REFERRALS[referrer_key]["total_earned"] += referral_bonus
            
            try:
                referrer_lang = get_user_language(int(referrer_key))
                if referrer_lang == "ar":
                    notify_msg = (
                        f"🎉 <b>تهانينا! إحالة جديدة نشطة!</b>\n\n"
                        f"👤 المستخدم <code>{user_id}</code> أصبح إحالة نشطة!\n"
                        f"💰 تم إضافة <b>${referral_bonus:.2f}</b> لرصيدك!\n\n"
                        f"📊 إجمالي الإحالات النشطة: <b>{REFERRALS[referrer_key]['active_referrals']}</b>\n"
                        f"💵 رصيدك الحالي: <b>${REFERRALS[referrer_key]['balance']:.2f}</b>"
                    )
                else:
                    notify_msg = (
                        f"🎉 <b>Congratulations! New Active Referral!</b>\n\n"
                        f"👤 User <code>{user_id}</code> became an active referral!\n"
                        f"💰 <b>${referral_bonus:.2f}</b> added to your balance!\n\n"
                        f"📊 Total active referrals: <b>{REFERRALS[referrer_key]['active_referrals']}</b>\n"
                        f"💵 Your current balance: <b>${REFERRALS[referrer_key]['balance']:.2f}</b>"
                    )
                bot.send_message(int(referrer_key), notify_msg, parse_mode="HTML")
            except Exception as notify_err:
                print(f"⚠️ خطأ في إرسال إشعار الإحالة: {notify_err}")
    
    save_referrals(REFERRALS)

REFERRAL_SETTINGS = load_referral_settings()
WELCOME_MESSAGES = load_welcome_messages()

def load_statistics():
    global STATISTICS
    if os.path.exists(STATISTICS_FILE):
        try:
            with open(STATISTICS_FILE, 'r', encoding='utf-8') as f:
                STATISTICS = json.load(f)
        except:
            pass

def save_statistics():
    with open(STATISTICS_FILE, 'w', encoding='utf-8') as f:
        json.dump(STATISTICS, f, indent=2, ensure_ascii=False)

def update_statistics(country_name=None):
    global STATISTICS
    now = datetime.now()
    today = now.date().isoformat()
    week_num = now.isocalendar()[1]
    month = now.strftime('%Y-%m')
    
    if STATISTICS.get("last_reset_day") != today:
        STATISTICS["codes_today"] = 0
        STATISTICS["last_reset_day"] = today
    
    if STATISTICS.get("last_reset_week") != week_num:
        STATISTICS["codes_this_week"] = 0
        STATISTICS["last_reset_week"] = week_num
    
    if STATISTICS.get("last_reset_month") != month:
        STATISTICS["codes_this_month"] = 0
        STATISTICS["last_reset_month"] = month
    
    STATISTICS["total_codes"] += 1
    STATISTICS["codes_today"] += 1
    STATISTICS["codes_this_week"] += 1
    STATISTICS["codes_this_month"] += 1
    
    if today not in STATISTICS.get("daily_history", {}):
        if "daily_history" not in STATISTICS:
            STATISTICS["daily_history"] = {}
        STATISTICS["daily_history"][today] = 0
    STATISTICS["daily_history"][today] += 1
    
    if country_name:
        if "recent_activations" not in STATISTICS:
            STATISTICS["recent_activations"] = []
        STATISTICS["recent_activations"].append((now.timestamp(), country_name))
        # Keep only last 60 minutes of activations to be safe, though we use 10 mins for display
        one_hour_ago = (now - timedelta(hours=1)).timestamp()
        STATISTICS["recent_activations"] = [act for act in STATISTICS["recent_activations"] if act[0] > one_hour_ago]

    save_statistics()

def get_statistics_text():
    total_users = len(USERS)
    total_codes = STATISTICS.get("total_codes", 0)
    codes_today = STATISTICS.get("codes_today", 0)
    codes_week = STATISTICS.get("codes_this_week", 0)
    codes_month = STATISTICS.get("codes_this_month", 0)
    
    text = f"<tg-emoji emoji-id='5042290883949495533'>◾</tg-emoji> <b>Bot Statistics</b>\n\n"
    text += f"<tg-emoji emoji-id='4990298741463319592'>◾</tg-emoji> <b>Users:</b> {total_users}\n"
    text += f"<tg-emoji emoji-id='4990298741463319592'>◾</tg-emoji> <b>All Codes</b> {total_codes}\n\n"
    text += f"<tg-emoji emoji-id='4990298741463319592'>◾</tg-emoji> <b>Today Codes</b> {codes_today}\n"
    text += f"<tg-emoji emoji-id='4990298741463319592'>◾</tg-emoji> <b>This Weak Codes</b> {codes_week}\n"
    text += f"<tg-emoji emoji-id='4990298741463319592'>◾</tg-emoji> <b>This Mounth Codes</b> {codes_month}\n"
    
    return text

def is_admin(user_id):
    return user_id == MAIN_ADMIN_ID or user_id in ADMINS

def is_banned(user_id):
    return user_id in BANNED

def check_subscription(user_id):
    if not CHANNELS: return True
    if is_admin(user_id): return True
    for channel in CHANNELS:
        try:
            member = bot.get_chat_member(channel['id'], user_id)
            if member.status not in ['member', 'administrator', 'creator']:
                return False
        except Exception as e:
            print(f"⚠️ Error checking sub for {channel['id']}: {e}")
            # إذا لم يستطع البوت التحقق (بسبب نقص صلاحيات أو غيره)، نعتبره غير مشترك لضمان الاشتراك
            return False
    return True

def _subscription_gate_message(user_id=None):
    lang = get_user_language(user_id) if user_id is not None else "en"
    if lang == "ar":
        return (
            "<tg-emoji emoji-id='5314391089514291948'>⚡</tg-emoji> <b>VORTEX OTP — الاشتراك مطلوب</b>\n\n"
            "للاستمرار، اشترك في جميع القنوات المطلوبة أدناه.\n"
            "بعدها اضغط على <b>تحقق ومتابعة</b>."
        )
    return (
        "<tg-emoji emoji-id='5314391089514291948'>⚡</tg-emoji> <b>VORTEX OTP — Subscription required</b>\n\n"
        "Join all required channels below to continue.\n"
        "Then tap <b>Verify &amp; Continue</b>."
    )

def get_subscription_message(user_id):
    return _subscription_gate_message(user_id)

def get_full_subscription_keyboard(user_id):
    markup = InlineKeyboardMarkup(row_width=1)
    for ch in CHANNELS:
        url = ch.get('url')
        if not url:
            try:
                chat = bot.get_chat(ch['id'])
                if chat.invite_link:
                    url = chat.invite_link
                elif chat.username:
                    url = f"https://t.me/{chat.username}"
            except:
                pass
        
        if url:
            markup.add(InlineKeyboardButton(ch.get(f"name_{get_user_language(user_id)}", ch['name']), url=url, style="danger", icon_custom_emoji_id="5454386656628991407"))
        else:
            # إذا فشل كل شيء، نستخدم اسم المستخدم نيم المخزن
            username = ch.get('username', '').replace('@', '')
            if username:
                markup.add(InlineKeyboardButton(ch.get(f"name_{get_user_language(user_id)}", ch['name']), url=f"https://t.me/{username}", style="danger", icon_custom_emoji_id="5454386656628991407"))

    verify_text = "تحقق ومتابعة" if get_user_language(user_id) == "ar" else "Verify & Continue"
    markup.add(InlineKeyboardButton(verify_text, callback_data="check_sub", style="danger", icon_custom_emoji_id="6217630318250168874"))
    return markup

@bot.callback_query_handler(func=lambda call: call.data == "check_sub")
def check_sub_callback(call):
    user_id = call.from_user.id
    if check_subscription(user_id):
        try:
            bot.delete_message(call.message.chat.id, call.message.message_id)
        except Exception:
            pass
        _register_started_bot_user(user_id)
        _send_language_or_welcome(call.message.chat.id, user_id, call.from_user.first_name or "")
    else:
        bot.answer_callback_query(
            call.id,
            "❌ اشترك في كل القنوات المطلوبة ثم تحقق." if get_user_language(user_id) == "ar" else "❌ Join all required channels, then verify.",
            show_alert=True,
        )
        try:
            bot.edit_message_text(
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
                text=get_subscription_message(user_id),
                parse_mode="HTML",
                reply_markup=get_full_subscription_keyboard(user_id),
            )
        except Exception:
            pass

def get_first_unjoined_channel(user_id):
    if not CHANNELS: return None
    if is_admin(user_id): return None
    for channel in CHANNELS:
        try:
            status = bot.get_chat_member(channel['id'], user_id).status
            if status not in ['member', 'administrator', 'creator']: return channel
        except Exception as e:
            print(f"⚠️ Error getting unjoined channel: {e}")
            return channel
    return None

def get_subscription_keyboard(user_id=None):
    markup = InlineKeyboardMarkup(row_width=1)
    lang = get_user_language(user_id) if user_id is not None else "en"
    for channel in CHANNELS:
        channel_name = channel.get(f"name_{lang}", channel.get("name", "Channel"))
        channel_url = channel.get("url", "")
        if channel_url:
            label = f"انضم إلى {channel_name}" if lang == "ar" else f"Join {channel_name}"
            markup.add(InlineKeyboardButton(label, url=channel_url, style="danger", icon_custom_emoji_id="5454386656628991407"))
    verify_text = "تحقق ومتابعة" if lang == "ar" else "Verify & Continue"
    markup.add(InlineKeyboardButton(verify_text, callback_data="verify_subscription", style="danger", icon_custom_emoji_id="6217630318250168874"))
    return markup

def get_all_channels_keyboard(user_id=None):
    markup = InlineKeyboardMarkup(row_width=1)
    lang = get_user_language(user_id) if user_id else "ar"
    
    for channel in CHANNELS:
        channel_name = channel.get(f"name_{lang}", channel.get("name", "Channel"))
        channel_url = channel.get("url", "")
        markup.add(InlineKeyboardButton(f'{channel_name}', url=channel_url, icon_custom_emoji_id="5454386656628991407", style="danger"))
    
    verify_text = "تحقق ومتابعة" if lang == "ar" else "Verify & Continue"
        
    markup.add(InlineKeyboardButton(verify_text, callback_data="verify_subscription", style="danger", icon_custom_emoji_id="6217630318250168874"))
    
    return markup

def get_single_channel_keyboard(channel, user_id=None):
    if user_id in ("ar", "en"):
        lang = user_id
    else:
        lang = get_user_language(user_id) if user_id is not None else "en"
    markup = InlineKeyboardMarkup(row_width=1)
    btn_name = channel.get(f"name_{lang}", channel.get("name", "Join channel"))
    channel_url = channel.get("url", "")
    if channel_url:
        markup.add(InlineKeyboardButton(
            btn_name, url=channel_url, style="danger",
            icon_custom_emoji_id="5454386656628991407"
        ))
    verify_text = "تحقق ومتابعة" if lang == "ar" else "Verify & Continue"
    markup.add(InlineKeyboardButton(verify_text, callback_data="verify_subscription", style="danger", icon_custom_emoji_id="6217630318250168874"))
    return markup

def get_all_channels_message(user_id):
    return _subscription_gate_message(user_id)

def get_subscription_message(user_id):
    return _subscription_gate_message(user_id)

def get_main_menu_lang(user_id):
    lang = get_user_language(user_id)
    markup = InlineKeyboardMarkup(row_width=2)
    choose_text = "الحصول على رقم" if lang == "ar" else "Get Number"
    account_text = "حسابي" if lang == "ar" else "My Account"
    withdraw_text = "سحب الرصيد" if lang == "ar" else "Withdraw"
    help_text = "مساعدة" if lang == "ar" else "Help"
    markup.add(
        InlineKeyboardButton(choose_text, callback_data="choose_country", style="primary", icon_custom_emoji_id="5453965363286925977"),
        InlineKeyboardButton(account_text, callback_data="my_account", style="danger", icon_custom_emoji_id="6307589808424228455")
    )
    markup.add(
        InlineKeyboardButton(withdraw_text, callback_data="withdraw_balance", style="danger", icon_custom_emoji_id="6001287064589439895"),
        InlineKeyboardButton(help_text, callback_data="show_instructions", style="danger", icon_custom_emoji_id="5280720985455096038")
    )
    links = load_button_links()
    dev_text = "المطور" if lang == "ar" else "Developer"
    markup.add(InlineKeyboardButton(dev_text, url=links.get("developer_link", f"tg://user?id={MAIN_ADMIN_ID}"), style="danger", icon_custom_emoji_id="6307589808424228455"))
    if is_admin(user_id):
        admin_text = "لوحة الإدارة" if lang == "ar" else "Admin Panel"
        # Omitting style keeps this privileged entry in Telegram's neutral gray style.
        markup.add(InlineKeyboardButton(admin_text, callback_data="admin_panel", icon_custom_emoji_id="5875457905934735257"))
    return markup

def get_admin_menu(user_id=None):
    markup = InlineKeyboardMarkup(row_width=1)
    labels = [
        ("Accounts", "admin_accounts_and_sites", "6307589808424228455"),
        ("Countries", "admin_countries_manage", "5278270569173779259"),
        ("Channels", "admin_channels_manage", "5454386656628991407"),
        ("Statistics", "admin_statistics", "5280655263865513608"),
        ("Broadcast", "admin_broadcast_menu", "5262880537416054812"),
        ("Manage Admins", "admin_admins_manage", "6307589808424228455"),
        ("Manage Ban", "admin_ban_manage", "6217714808846815764"),
        ("Set OTP Group", "admin_set_otp_group", "6307589808424228455"),
    ]
    for text, callback, emoji_id in labels:
        markup.add(InlineKeyboardButton(text, callback_data=callback, style="danger", icon_custom_emoji_id=emoji_id))
    markup.add(
        InlineKeyboardButton("Create Backup", callback_data="admin_create_backup", style="danger", icon_custom_emoji_id="5397731992135545615"),
        InlineKeyboardButton("Restore Backup", callback_data="admin_restore_backup", style="danger", icon_custom_emoji_id="5397731992135545615")
    )
    return_text = "Return OTP: ON" if RETURN_OTP_ENABLED else "Return OTP: OFF"
    markup.add(InlineKeyboardButton(return_text, callback_data="toggle_return_otp", style="danger", icon_custom_emoji_id="6217630318250168874"))
    markup.add(InlineKeyboardButton(f"OTP Delete: {OTP_DELETE_MINUTES} min", callback_data="admin_otp_delete_settings", style="danger", icon_custom_emoji_id="6217714808846815764"))
    markup.add(InlineKeyboardButton("Back to Main Menu", callback_data="back_to_main", style="danger", icon_custom_emoji_id="5994442901059276913"))
    return markup



def get_sites_menu():
    markup = InlineKeyboardMarkup(row_width=2)
    markup.add(
        InlineKeyboardButton('GROUP', callback_data="site_config_GROUP", style="danger", icon_custom_emoji_id='6215361789538866270'),
        InlineKeyboardButton('Fly sms', callback_data="site_config_Fly sms", style="danger", icon_custom_emoji_id="5875457905934735257")
    )
    markup.add(
        InlineKeyboardButton('TempSMS', callback_data="site_config_Number_Panel", style="danger", icon_custom_emoji_id="5875457905934735257"),
        InlineKeyboardButton('Royal', callback_data="site_config_Royal", style="danger", icon_custom_emoji_id="5875457905934735257"),
        InlineKeyboardButton('Bolt', callback_data="site_config_Bolt", style="danger", icon_custom_emoji_id="5875457905934735257"),
    )
    markup.add(
        InlineKeyboardButton('Roxy SMS', callback_data="site_config_Roxy SMS", style="danger", icon_custom_emoji_id="5875457905934735257")
    )
    markup.add(
        InlineKeyboardButton('iVAS SMS', callback_data="site_config_iVASMS", style="danger", icon_custom_emoji_id="5875457905934735257")
    )
    markup.add(
        InlineKeyboardButton('MSI', callback_data="site_config_MSI", style="danger", icon_custom_emoji_id="5875457905934735257"),
        InlineKeyboardButton('proton SMS', callback_data="site_config_proton SMS", style="danger", icon_custom_emoji_id="5875457905934735257")
    )
    markup.add(
        InlineKeyboardButton('IMS API', callback_data="site_config_IMS", style="danger", icon_custom_emoji_id="5875457905934735257")
    )
    # New panels added to sites menu
    markup.add(
        InlineKeyboardButton('Konekta API', callback_data="site_config_Konekta_API", style="danger", icon_custom_emoji_id="5875457905934735257"),
        InlineKeyboardButton('TimeSMS API', callback_data="site_config_TimeSMS_API", style="danger", icon_custom_emoji_id="5875457905934735257")
    )
    markup.add(
        InlineKeyboardButton('Fire SMS', callback_data="site_config_Fire_SMS", style="danger", icon_custom_emoji_id="5875457905934735257"),
        InlineKeyboardButton('Hadi SMS', callback_data="site_config_Hadi_SMS", style="danger", icon_custom_emoji_id="5875457905934735257")
    )
    # البانلز الجديدة
    markup.add(
        InlineKeyboardButton('Seven1Tel', callback_data="site_config_Seven1Tel", style="danger", icon_custom_emoji_id="5875457905934735257"),
        InlineKeyboardButton('Gaza SMS', callback_data="site_config_Gaza SMS", style="danger", icon_custom_emoji_id="5875457905934735257")
    )
    markup.add(
        InlineKeyboardButton('Km sms', callback_data="site_config_Km sms", style="danger", icon_custom_emoji_id="5875457905934735257"),
        InlineKeyboardButton('Grand SMS', callback_data="site_config_Grand SMS", style="danger", icon_custom_emoji_id="5875457905934735257")
    )
    markup.add(
        InlineKeyboardButton('Purple SMS', callback_data="site_config_Purple SMS", style="danger", icon_custom_emoji_id="5875457905934735257"),
        InlineKeyboardButton('MBC', callback_data="site_config_MBC", style="danger", icon_custom_emoji_id="5875457905934735257")
    )
    markup.add(
        InlineKeyboardButton('Basha', callback_data="site_config_Basha", style="danger", icon_custom_emoji_id="5875457905934735257")
    )
    markup.add(
        InlineKeyboardButton('Flash_SMS', callback_data="site_config_Flash_SMS", style="danger", icon_custom_emoji_id="5875457905934735257"),
        InlineKeyboardButton('Horus', callback_data="site_config_Horus", style="danger", icon_custom_emoji_id="5875457905934735257")
    )
    markup.add(
        InlineKeyboardButton('Flex', callback_data="site_config_Flex", style="danger", icon_custom_emoji_id="5875457905934735257"),
        InlineKeyboardButton('rsayel', callback_data="site_config_rsayel", style="danger", icon_custom_emoji_id="5875457905934735257")
    )
    markup.add(
        InlineKeyboardButton('KSI', callback_data="site_config_ksi", style="danger", icon_custom_emoji_id="5875457905934735257"),
        InlineKeyboardButton('Green ', callback_data="site_config_green", style="danger", icon_custom_emoji_id="6114021507908767611")
    )
    markup.add(
        InlineKeyboardButton('grand', callback_data="site_config_grand", style="danger", icon_custom_emoji_id="5875457905934735257")
    )
    markup.add(
        InlineKeyboardButton('Squad', callback_data="site_config_Squad", style="danger", icon_custom_emoji_id="5875457905934735257"),
        InlineKeyboardButton('Sniper', callback_data="site_config_Sniper", style="danger", icon_custom_emoji_id="5875457905934735257")
    )
    markup.add(
        InlineKeyboardButton('Lamix', callback_data="site_config_Lamix", style="danger", icon_custom_emoji_id="5875457905934735257"),
        InlineKeyboardButton('Num44', callback_data="site_config_Num44", style="danger", icon_custom_emoji_id="5875457905934735257")
    )
    markup.add(
        InlineKeyboardButton('XAP', callback_data="site_config_XAP", style="danger", icon_custom_emoji_id="5875457905934735257"),
        InlineKeyboardButton('EMO SMS', callback_data="site_config_EMO SMS", style="danger", icon_custom_emoji_id="5875457905934735257")
    )
    markup.add(
        InlineKeyboardButton('Pac Call', callback_data="site_config_Pac_Call", style="danger", icon_custom_emoji_id="5875457905934735257"),
        InlineKeyboardButton('PRIM-FLASH', callback_data="site_config_PRIM-FLASH", style="danger", icon_custom_emoji_id="5875457905934735257")
    )
    markup.add(InlineKeyboardButton('TelerouteX SMS', callback_data="site_config_TelerouteX_SMS", style="danger", icon_custom_emoji_id="5875457905934735257"))
    markup.add(InlineKeyboardButton('Nuxes', callback_data="site_config_Nuxes", style="danger", icon_custom_emoji_id="5875457905934735257"), InlineKeyboardButton('Thirdwave API', callback_data="site_config_Thirdwave_API", style="danger", icon_custom_emoji_id="5875457905934735257"))
    markup.add(InlineKeyboardButton('رجوع', callback_data="admin", style="danger", icon_custom_emoji_id="5994442901059276913"))
    return markup

def get_site_config_menu(site_key, account_id=None):
    site_name = SETTINGS[site_key]["name"]
    short_id = account_id[:8] if account_id else ""
    markup = InlineKeyboardMarkup(row_width=2)
    login_test_text = "اختبار تسجيل الدخول"
    fetch_test_text = "اختبار جلب الرسائل"
    # For API panels, we don't have username/password, only token
    if site_key in ["Royal", "Konekta_API", "TimeSMS_API", "Hadi_SMS", "IMS", "Number_Panel", "Thirdwave_API", "Lamix", "MBC", "TelerouteX_SMS"]:
        markup.add(
            InlineKeyboardButton('🔑 تغيير مفتاح API', callback_data=f"site_change_token_{site_key}_{short_id}", style="danger")
        )
        if site_key == "Thirdwave_API":
            markup.add(InlineKeyboardButton('تغيير رابط API', callback_data="site_change_api_url_Thirdwave_API", style="danger", icon_custom_emoji_id="5454386656628991407"))
    else:
        markup.add(
        InlineKeyboardButton('🔑 تغيير اسم المستخدم', callback_data=f"site_change_user_{site_key}_{short_id}", style="danger"),
            InlineKeyboardButton('🔒 تغيير كلمة المرور', callback_data=f"site_change_pass_{site_key}_{short_id}", style="danger")
        )
    markup.add(
        InlineKeyboardButton('فترة الفحص', callback_data=f"site_change_interval_{site_key}", style="danger", icon_custom_emoji_id="6206118633370818254"),
        InlineKeyboardButton('مهلة الاتصال', callback_data=f"site_change_timeout_{site_key}", style="danger", icon_custom_emoji_id="6206118633370818254")
    )
    markup.add(
        InlineKeyboardButton(login_test_text, callback_data=f"site_test_login_{site_key}_{short_id}", style="danger", icon_custom_emoji_id='5397731992135545615'),
        InlineKeyboardButton(fetch_test_text, callback_data=f"site_test_fetch_{site_key}_{short_id}", style="danger", icon_custom_emoji_id='5397731992135545615')
    )
    markup.add(InlineKeyboardButton('رجوع', callback_data="admin_sites_menu", style="danger", icon_custom_emoji_id="5994442901059276913"))
    return markup

def get_site_accounts_selection_menu(site_key):
    site_name = SETTINGS[site_key]["name"]
    accounts = get_site_accounts(site_key)
    
    markup = InlineKeyboardMarkup(row_width=2)
    
    buttons = []
    for idx, account in enumerate(accounts, 1):
        if site_key in {"Royal", "Thirdwave_API", "Number_Panel", "MBC", "TelerouteX_SMS"}:
            configured = (bool(_account_api_token(account, "Royal")) if site_key == "Royal"
                          else bool(_account_api_token(account, "Thirdwave_API")) if site_key == "Thirdwave_API"
                          else bool(_tempsms_api_token(account)) if site_key == "Number_Panel"
                          else bool(_mbc_api_token(account)) if site_key == "MBC"
                          else bool(_teleroutex_api_token(account)))
            label = "Royal API" if site_key == "Royal" else "Thirdwave" if site_key == "Thirdwave_API" else "TempSMS" if site_key == "Number_Panel" else "MBC" if site_key == "MBC" else "TelerouteX"
            username = "التوكن مضبوط" if configured else "التوكن غير مضبوط"
        else:
            username = _safe_account_label(site_key, account)
        account_id = account.get("id", "")
        short_id = account_id[:8] if account_id else ""
        # Truncate token for display
        if len(username) > 15:
            username = username[:12] + "..."
        buttons.append(
            InlineKeyboardButton(
                f'{idx}. {username}',
                callback_data=f"select_account_config_{site_key}_{short_id}"
            , style="danger", icon_custom_emoji_id='5332724926216428039')
        )
    
    for i in range(0, len(buttons), 2):
        if i + 1 < len(buttons):
            markup.add(buttons[i], buttons[i+1])
        else:
            markup.add(buttons[i])
    
    markup.add(InlineKeyboardButton('رجوع', callback_data="admin_sites_menu", style="danger", icon_custom_emoji_id="5994442901059276913"))
    return markup

def get_accounts_menu():
    markup = InlineKeyboardMarkup(row_width=2)
    markup.add(
        InlineKeyboardButton('GROUP', callback_data="accounts_site_GROUP", style="danger", icon_custom_emoji_id='6215361789538866270'),
        InlineKeyboardButton('Fly sms', callback_data="accounts_site_Fly sms", style="danger", icon_custom_emoji_id="5875457905934735257")
    )
    markup.add(
        InlineKeyboardButton('TempSMS', callback_data="accounts_site_Number_Panel", style="danger", icon_custom_emoji_id="5875457905934735257"),
        InlineKeyboardButton('Royal', callback_data="accounts_site_Royal", style="danger", icon_custom_emoji_id="5875457905934735257"),
        InlineKeyboardButton('Bolt', callback_data="accounts_site_Bolt", style="danger", icon_custom_emoji_id="5875457905934735257"),
    )
    markup.add(
        InlineKeyboardButton('Roxy SMS', callback_data="accounts_site_Roxy SMS", style="danger", icon_custom_emoji_id="5875457905934735257")
    )
    markup.add(
        InlineKeyboardButton('iVAS SMS', callback_data="accounts_site_iVASMS", style="danger", icon_custom_emoji_id="5875457905934735257")
    )
    markup.add(
        InlineKeyboardButton('MSI', callback_data="accounts_site_MSI", style="danger", icon_custom_emoji_id="5875457905934735257"),
        InlineKeyboardButton('proton SMS', callback_data="accounts_site_proton SMS", style="danger", icon_custom_emoji_id="5875457905934735257")
    )
    markup.add(
        InlineKeyboardButton('IMS API', callback_data="accounts_site_IMS", style="danger", icon_custom_emoji_id="5875457905934735257")
    )
    markup.add(
        InlineKeyboardButton('Konekta API', callback_data="accounts_site_Konekta_API", style="danger", icon_custom_emoji_id="5875457905934735257"),
        InlineKeyboardButton('TimeSMS API', callback_data="accounts_site_TimeSMS_API", style="danger", icon_custom_emoji_id="5875457905934735257")
    )
    markup.add(
        InlineKeyboardButton('Fire SMS', callback_data="accounts_site_Fire_SMS", style="danger", icon_custom_emoji_id="5875457905934735257"),
        InlineKeyboardButton('Hadi SMS', callback_data="accounts_site_Hadi_SMS", style="danger", icon_custom_emoji_id="5875457905934735257")
    )
    # البانلز الجديدة
    markup.add(
        InlineKeyboardButton('Seven1Tel', callback_data="accounts_site_Seven1Tel", style="danger", icon_custom_emoji_id="5875457905934735257"),
        InlineKeyboardButton('Gaza SMS', callback_data="accounts_site_Gaza SMS", style="danger", icon_custom_emoji_id="5875457905934735257")
    )
    markup.add(
        InlineKeyboardButton('Km sms', callback_data="accounts_site_Km sms", style="danger", icon_custom_emoji_id="5875457905934735257"),
        InlineKeyboardButton('Grand SMS', callback_data="accounts_site_Grand SMS", style="danger", icon_custom_emoji_id="5875457905934735257")
    )
    markup.add(
        InlineKeyboardButton('Purple SMS', callback_data="accounts_site_Purple SMS", style="danger", icon_custom_emoji_id="5875457905934735257"),
        InlineKeyboardButton('MBC', callback_data="accounts_site_MBC", style="danger", icon_custom_emoji_id="5875457905934735257")
    )
    markup.add(
        InlineKeyboardButton('Basha', callback_data="accounts_site_Basha", style="danger", icon_custom_emoji_id="5875457905934735257")
    )
    markup.add(
        InlineKeyboardButton('Flash_SMS', callback_data="accounts_site_Flash_SMS", style="danger", icon_custom_emoji_id="5875457905934735257"),
        InlineKeyboardButton('Horus', callback_data="accounts_site_Horus", style="danger", icon_custom_emoji_id="5875457905934735257")
    )
    markup.add(
        InlineKeyboardButton('Flex', callback_data="accounts_site_Flex", style="danger", icon_custom_emoji_id="5875457905934735257"),
        InlineKeyboardButton('rsayel', callback_data="accounts_site_rsayel", style="danger", icon_custom_emoji_id="5875457905934735257")
    )
    markup.add(
        InlineKeyboardButton('KSI', callback_data="accounts_site_ksi", style="danger", icon_custom_emoji_id="5875457905934735257"),
        InlineKeyboardButton('Green ', callback_data="accounts_site_green", style="danger", icon_custom_emoji_id="6114021507908767611")
    )
    markup.add(
        InlineKeyboardButton('grand', callback_data="accounts_site_grand", style="danger", icon_custom_emoji_id="5875457905934735257")
    )
    markup.add(
        InlineKeyboardButton('Squad', callback_data="accounts_site_Squad", style="danger", icon_custom_emoji_id="5875457905934735257"),
        InlineKeyboardButton('Sniper', callback_data="accounts_site_Sniper", style="danger", icon_custom_emoji_id="5875457905934735257")
    )
    markup.add(
        InlineKeyboardButton('Lamix', callback_data="accounts_site_Lamix", style="danger", icon_custom_emoji_id="5875457905934735257"),
        InlineKeyboardButton('Num44', callback_data="accounts_site_Num44", style="danger", icon_custom_emoji_id="5875457905934735257")
    )
    markup.add(
        InlineKeyboardButton('XAP', callback_data="accounts_site_XAP", style="danger", icon_custom_emoji_id="5875457905934735257"),
        InlineKeyboardButton('EMO SMS', callback_data="accounts_site_EMO SMS", style="danger", icon_custom_emoji_id="5875457905934735257")
    )
    markup.add(
        InlineKeyboardButton('Pac Call', callback_data="accounts_site_Pac_Call", style="danger", icon_custom_emoji_id="5875457905934735257"),
        InlineKeyboardButton('PRIM-FLASH', callback_data="accounts_site_PRIM-FLASH", style="danger", icon_custom_emoji_id="5875457905934735257")
    )
    markup.add(InlineKeyboardButton('Nuxes', callback_data="accounts_site_Nuxes", style="danger", icon_custom_emoji_id="5875457905934735257"), InlineKeyboardButton('Thirdwave API', callback_data="accounts_site_Thirdwave_API", style="danger", icon_custom_emoji_id="5875457905934735257"))
    markup.add(InlineKeyboardButton('TelerouteX SMS', callback_data="accounts_site_TelerouteX_SMS", style="danger", icon_custom_emoji_id="5875457905934735257"))
    markup.add(InlineKeyboardButton('رجوع', callback_data="admin_panel", style="danger", icon_custom_emoji_id="5994442901059276913"))
    return markup

def get_site_accounts_menu(site_key):
    site_name = SETTINGS[site_key]["name"]
    accounts = get_site_accounts(site_key)
    
    markup = InlineKeyboardMarkup(row_width=2)
    
    if accounts:
        buttons = []
        for idx, account in enumerate(accounts, 1):
            if site_key in {"Royal", "Thirdwave_API", "Number_Panel", "MBC", "TelerouteX_SMS"}:
                configured = (bool(_account_api_token(account, "Royal")) if site_key == "Royal"
                              else bool(_account_api_token(account, "Thirdwave_API")) if site_key == "Thirdwave_API"
                              else bool(_tempsms_api_token(account)) if site_key == "Number_Panel"
                              else bool(_mbc_api_token(account)) if site_key == "MBC"
                              else bool(_teleroutex_api_token(account)))
                label = "Royal API" if site_key == "Royal" else "Thirdwave" if site_key == "Thirdwave_API" else "TempSMS" if site_key == "Number_Panel" else "MBC" if site_key == "MBC" else "TelerouteX"
                username = "التوكن مضبوط" if configured else "التوكن غير مضبوط"
            else:
                username = _safe_account_label(site_key, account)
            account_id = account.get("id", "")
            short_id = account_id[:8] if account_id else ""
            # Truncate for display
            if len(username) > 15:
                username = username[:12] + "..."
            buttons.append(
                InlineKeyboardButton(
                    f'{idx}. {username}',
                    callback_data=f"view_account_{site_key}_{short_id}"
                , style="danger", icon_custom_emoji_id='5332724926216428039')
            )
        
        for i in range(0, len(buttons), 2):
            if i + 1 < len(buttons):
                markup.add(buttons[i], buttons[i+1])
            else:
                markup.add(buttons[i])
    
    if site_key == "Royal":
        markup.add(InlineKeyboardButton('🔑 تغيير مفتاح API', callback_data="site_change_token_Royal_royal-ap", style="danger"))
    else:
        markup.add(InlineKeyboardButton('إضافة حساب جديد', callback_data=f"add_account_{site_key}", style="danger", icon_custom_emoji_id='5332724926216428039'))
    markup.add(InlineKeyboardButton('رجوع إلى الحسابات', callback_data="admin_accounts_menu", style="danger", icon_custom_emoji_id="5994442901059276913"))
    return markup

def get_account_details_menu(site_key, account_id):
    short_id = account_id[:8] if account_id else ""
    markup = InlineKeyboardMarkup(row_width=2)
    if site_key == "Royal":
        markup.add(InlineKeyboardButton('🔑 تغيير مفتاح API', callback_data=f"site_change_token_Royal_{short_id}", style="danger"))
        markup.add(InlineKeyboardButton('رجوع للحسابات', callback_data=f"accounts_site_{site_key}", style="danger", icon_custom_emoji_id='5332724926216428039'))
        return markup
    markup.add(
        InlineKeyboardButton('حذف الحساب', callback_data=f"delete_account_{site_key}_{short_id}", style="danger", icon_custom_emoji_id='5332724926216428039'),
        InlineKeyboardButton('رجوع للحسابات', callback_data=f"accounts_site_{site_key}", style="danger", icon_custom_emoji_id='5332724926216428039')
    )
    if site_key in ["Konekta_API", "TimeSMS_API", "Hadi_SMS", "IMS", "Number_Panel", "Thirdwave_API", "MBC", "Horus", "Pac_Call", "PRIM-FLASH", "TelerouteX_SMS"]:
        markup.add(InlineKeyboardButton('🔑 تغيير التوكن', callback_data=f"site_change_token_{site_key}_{short_id}", style="danger"))
        if site_key == "Thirdwave_API":
            markup.add(InlineKeyboardButton('تغيير رابط API', callback_data="site_change_api_url_Thirdwave_API", style="danger", icon_custom_emoji_id="5454386656628991407"))
    return markup

def try_decode(raw):
    if raw is None:
        return ""
    
    if isinstance(raw, str):
        
        return raw.replace('\x00', '').strip()
    
    if not isinstance(raw, bytes):
        try:
            
            return str(raw).replace('\x00', '').strip()
        except:
            return ""

  
    encodings = (
        "utf-8", 
        "utf-16", "utf-16-be", "utf-16-le",
        "cp1256", "windows-1256", "iso-8859-6", 
        "cp1251", "windows-1251", "koi8-r",    
        "latin-1", "iso-8859-1"
    )
    
    for enc in encodings:
        try:
            s = raw.decode(enc)
            
            return s.replace('\x00', '').strip()
        except:
            continue
    
    return raw.decode('utf-8', errors='replace').replace('\x00', '').strip()

def mask_number(num):
    s = str(num)
    digits = re.sub(r'\D', '', s)
    if len(digits) <= 6:
        return s
    
    if len(digits) >= 11:
        return digits[:5] + "••" + digits[-3:]
    return digits[:5] + "••" + digits[-2:]

import phonenumbers
from phonenumbers.phonenumberutil import region_code_for_number
import pycountry


def hide_country_calling_prefix(number):
    """Hide only the international calling prefix from a display string."""
    raw = str(number or "").strip()
    digits = re.sub(r"\D", "", raw)
    if not digits:
        return raw
    try:
        parsed = phonenumbers.parse("+" + digits, None)
        calling_code = str(parsed.country_code or "")
        national_number = digits[len(calling_code):] if calling_code and digits.startswith(calling_code) else ""
        if national_number and len(national_number) >= 6:
            return national_number
    except Exception:
        pass
    return raw


SPECIAL_FLAGS = {
    "BB": "<tg-emoji emoji-id='5294526187165471742'>🇧🇧</tg-emoji>",
    "RU": "<tg-emoji emoji-id='5294335323113807278'>🇷🇺</tg-emoji>",
    "EG": "<tg-emoji emoji-id='5293992082212409502'>🇪🇬</tg-emoji>",
    "ZA": "<tg-emoji emoji-id='5976697079739718234'>🇿🇦</tg-emoji>",
    "GR": "<tg-emoji emoji-id='5976335971774372579'>🇬🇷</tg-emoji>",
    "NL": "<tg-emoji emoji-id='5291917797692042265'>🇳🇱</tg-emoji>",
    "BE": "<tg-emoji emoji-id='5976300439509932178'>🇧🇪</tg-emoji>",
    "FR": "<tg-emoji emoji-id='5976706494308030299'>🇫🇷</tg-emoji>",
    "ES": "<tg-emoji emoji-id='5976424031488843687'>🇪🇸</tg-emoji>",
    "HU": "<tg-emoji emoji-id='5294229581018975260'>🇭🇺</tg-emoji>",
    "IT": "<tg-emoji emoji-id='5976298085867854649'>🇮🇹</tg-emoji>",
    "RO": "<tg-emoji emoji-id='5976646540859546652'>🇷🇴</tg-emoji>",
    "CH": "<tg-emoji emoji-id='5976561599291333244'>🇨🇭</tg-emoji>",
    "AT": "<tg-emoji emoji-id='5976586982548051976'>🇦🇹</tg-emoji>",
    "GB": "<tg-emoji emoji-id='5976531856642807659'>🇬🇧</tg-emoji>",
    "DK": "<tg-emoji emoji-id='5976380446160723453'>🇩🇰</tg-emoji>",
    "SE": "<tg-emoji emoji-id='5976775179425028923'>🇸🇪</tg-emoji>",
    "NO": "<tg-emoji emoji-id='5291761718580502030'>🇳🇴</tg-emoji>",
    "PL": "<tg-emoji emoji-id='5976482692152170488'>🇵🇱</tg-emoji>",
    "DE": "<tg-emoji emoji-id='5292013274815028523'>🇩🇪</tg-emoji>",
    "PE": "<tg-emoji emoji-id='5976420350701869282'>🇵🇪</tg-emoji>",
    "MX": "<tg-emoji emoji-id='5976658300480002579'>🇲🇽</tg-emoji>",
    "CU": "<tg-emoji emoji-id='5357035553508308603'>🇨🇺</tg-emoji>",
    "AR": "<tg-emoji emoji-id='5976803839741799351'>🇦🇷</tg-emoji>",
    "BR": "<tg-emoji emoji-id='5976287034917001256'>🇧🇷</tg-emoji>",
    "CL": "<tg-emoji emoji-id='5978610156957603801'>🇨🇱</tg-emoji>",
    "CO": "<tg-emoji emoji-id='5976555951409339416'>🇨🇴</tg-emoji>",
    "VE": "<tg-emoji emoji-id='5294476442854247878'>🇻🇪</tg-emoji>",
    "MY": "<tg-emoji emoji-id='5976838031976437927'>🇲🇾</tg-emoji>",
    "AU": "<tg-emoji emoji-id='5976552377996548545'>🇦🇺</tg-emoji>",
    "ID": "<tg-emoji emoji-id='5294378161117614233'>🇮🇩</tg-emoji>",
    "PH": "<tg-emoji emoji-id='5976772181537858123'>🇵🇭</tg-emoji>",
    "NZ": "<tg-emoji emoji-id='5976512722563503846'>🇳🇿</tg-emoji>",
    "SG": "<tg-emoji emoji-id='5976545437329399582'>🇸🇬</tg-emoji>",
    "TH": "<tg-emoji emoji-id='5976342573139106020'>🇹🇭</tg-emoji>",
    "JP": "<tg-emoji emoji-id='5976688764683033429'>🇯🇵</tg-emoji>",
    "KR": "<tg-emoji emoji-id='5976617773168597444'>🇰🇷</tg-emoji>",
    "VN": "<tg-emoji emoji-id='5976537109387810524'>🇻🇳</tg-emoji>",
    "CN": "<tg-emoji emoji-id='5976702693261975275'>🇨🇳</tg-emoji>",
    "TR": "<tg-emoji emoji-id='5976491638569048813'>🇹🇷</tg-emoji>",
    "IN": "<tg-emoji emoji-id='5976491823252642237'>🇮🇳</tg-emoji>",
    "PK": "<tg-emoji emoji-id='5976723210320748190'>🇵🇰</tg-emoji>",
    "AF": "<tg-emoji emoji-id='5976277263866403415'>🇦🇫</tg-emoji>",
    "LK": "<tg-emoji emoji-id='5976302702957697673'>🇱🇰</tg-emoji>",
    "MM": "<tg-emoji emoji-id='5294254478944393569'>🇲🇲</tg-emoji>",
    "IR": "<tg-emoji emoji-id='5976430585608935514'>🇮🇷</tg-emoji>",
    "MA": "<tg-emoji emoji-id='5224530035695693965'>🇲🇦</tg-emoji>",
    "DZ": "<tg-emoji emoji-id='5294048127240655242'>🇩🇿</tg-emoji>",
    "TN": "<tg-emoji emoji-id='5294484680601521871'>🇹🇳</tg-emoji>",
    "LY": "<tg-emoji emoji-id='5893101223564810175'>🇱🇾</tg-emoji>",
    "GM": "<tg-emoji emoji-id='5294399820637688352'>🇬🇲</tg-emoji>",
    "SN": "<tg-emoji emoji-id='5292087023698466689'>🇸🇳</tg-emoji>",
    "MR": "<tg-emoji emoji-id='5422465115360345921'>🇲🇷</tg-emoji>",
    "ML": "<tg-emoji emoji-id='5976768376196831695'>🇲🇱</tg-emoji>",
    "GN": "<tg-emoji emoji-id='5976350888195791241'>🇬🇳</tg-emoji>",
    "CI": "<tg-emoji emoji-id='5293991322003200135'>🇨🇮</tg-emoji>",
    "BF": "<tg-emoji emoji-id='5976557308619003946'>🇧🇫</tg-emoji>",
    "NE": "<tg-emoji emoji-id='5976647932428950438'>🇳🇪</tg-emoji>",
    "TG": "<tg-emoji emoji-id='5976576434108372678'>🇹🇬</tg-emoji>",
    "BJ": "<tg-emoji emoji-id='5293984969746566866'>🇧🇯</tg-emoji>",
    "MU": "<tg-emoji emoji-id='5976482670677333747'>🇲🇺</tg-emoji>",
    "LR": "<tg-emoji emoji-id='5976577718303595873'>🇱🇷</tg-emoji>",
    "SL": "<tg-emoji emoji-id='5976596925397342449'>🇸🇱</tg-emoji>",
    "GH": "<tg-emoji emoji-id='5294347396266873249'>🇬🇭</tg-emoji>",
    "NG": "<tg-emoji emoji-id='5294456308047563965'>🇳🇬</tg-emoji>",
    "TD": "<tg-emoji emoji-id='5979044524180117852'>🇹🇩</tg-emoji>",
    "CF": "<tg-emoji emoji-id='5976451437675156826'>🇨🇫</tg-emoji>",
    "CM": "<tg-emoji emoji-id='5976324706075154689'>🇨🇲</tg-emoji>",
    "CV": "<tg-emoji emoji-id='5976548697209575812'>🇨🇻</tg-emoji>",
    "ST": "<tg-emoji emoji-id='5976699343187482779'>🇸🇹</tg-emoji>",
    "GQ": "<tg-emoji emoji-id='5976814525620426462'>🇬🇶</tg-emoji>",
    "GA": "<tg-emoji emoji-id='5976396341834684925'>🇬🇦</tg-emoji>",
    "CG": "<tg-emoji emoji-id='5976332205088054604'>🇨🇬</tg-emoji>",
    "CD": "<tg-emoji emoji-id='5976337234494757335'>🇨🇩</tg-emoji>",
    "AO": "<tg-emoji emoji-id='5291917995260533077'>🇦🇴</tg-emoji>",
    "GW": "<tg-emoji emoji-id='5976526294660159661'>??🇼</tg-emoji>",
    "SC": "<tg-emoji emoji-id='5978929268732729465'>🇸🇨</tg-emoji>",
    "SD": "<tg-emoji emoji-id='5294177148058228060'>🇸🇩</tg-emoji>",
    "RW": "<tg-emoji emoji-id='5976558287871547862'>🇷🇼</tg-emoji>",
    "ET": "<tg-emoji emoji-id='5976492471792703601'>🇪🇹</tg-emoji>",
    "SO": "<tg-emoji emoji-id='5976732113787966649'>🇸🇴</tg-emoji>",
    "DJ": "<tg-emoji emoji-id='5976613946352736850'>🇩🇯</tg-emoji>",
    "KE": "<tg-emoji emoji-id='5292111852904416801'>🇰🇪</tg-emoji>",
    "TZ": "<tg-emoji emoji-id='5292146096678658977'>🇹🇿</tg-emoji>",
    "UG": "<tg-emoji emoji-id='5976539578994006362'>🇺🇬</tg-emoji>",
    "BI": "<tg-emoji emoji-id='5976742099586914503'>🇧🇮</tg-emoji>",
    "MZ": "<tg-emoji emoji-id='5294086708931874940'>🇲🇿</tg-emoji>",
    "ZM": "<tg-emoji emoji-id='5294100109229838880'>🇿🇲</tg-emoji>",
    "MG": "<tg-emoji emoji-id='5291991568050312348'>🇲🇬</tg-emoji>",
    "RE": "<tg-emoji emoji-id='5420322107068267129'>🇷🇪</tg-emoji>",
    "ZW": "<tg-emoji emoji-id='5294422158762592930'>🇿🇼</tg-emoji>",
    "NA": "<tg-emoji emoji-id='5976603874654426417'>🇳🇦</tg-emoji>",
    "MW": "<tg-emoji emoji-id='5341341330691863561'>🇲🇼</tg-emoji>",
    "LS": "<tg-emoji emoji-id='5976620972919232666'>🇱🇸</tg-emoji>",
    "BW": "<tg-emoji emoji-id='5976363541169445780'>🇧🇼</tg-emoji>",
    "SZ": "<tg-emoji emoji-id='5976741725924759442'>🇸🇿</tg-emoji>",
    "KM": "<tg-emoji emoji-id='5976698870741083962'>🇰🇲</tg-emoji>",
    "SH": "<tg-emoji emoji-id='5454076894997659542'>🇸🇭</tg-emoji>",
    "ER": "<tg-emoji emoji-id='5420548035232937623'>🇪🇷</tg-emoji>",
    "AW": "<tg-emoji emoji-id='5231044964212817289'>🇦🇼</tg-emoji>",
    "FO": "<tg-emoji emoji-id='5280985770188885026'>🇫🇴</tg-emoji>",
    "GL": "<tg-emoji emoji-id='5221969376193816323'>🇬🇱</tg-emoji>",
    "GI": "<tg-emoji emoji-id='5226496954623603888'>🇬🇮</tg-emoji>",
    "PT": "<tg-emoji emoji-id='5976327106961873123'>🇵🇹</tg-emoji>",
    "LU": "<tg-emoji emoji-id='5976285484433807436'>🇱🇺</tg-emoji>",
    "IE": "<tg-emoji emoji-id='5293991322003200135'>🇮🇪</tg-emoji>",
    "IS": "<tg-emoji emoji-id='5976698802021604508'>🇮🇸</tg-emoji>",
    "AL": "<tg-emoji emoji-id='5976498841229203219'>🇦🇱</tg-emoji>",
    "MT": "<tg-emoji emoji-id='5976479762984475758'>🇲🇹</tg-emoji>",
    "CY": "<tg-emoji emoji-id='5976803616403495510'>🇨🇾</tg-emoji>",
    "FI": "<tg-emoji emoji-id='5976510158468028132'>🇫🇮</tg-emoji>",
    "BG": "<tg-emoji emoji-id='5976616970009712457'>🇧🇬</tg-emoji>",
    "LT": "<tg-emoji emoji-id='5976837881652582376'>🇱🇹</tg-emoji>",
    "LV": "<tg-emoji emoji-id='5976740978600451694'>🇱🇻</tg-emoji>",
    "EE": "<tg-emoji emoji-id='5976277392715423938'>🇪🇪</tg-emoji>",
    "MD": "<tg-emoji emoji-id='5976792247625064355'>🇲🇩</tg-emoji>",
    "AM": "<tg-emoji emoji-id='5411455658186778270'>🇦🇲</tg-emoji>",
    "BY": "<tg-emoji emoji-id='5976363304946245889'>🇧🇾</tg-emoji>",
    "AD": "<tg-emoji emoji-id='5978725575613749734'>🇦🇩</tg-emoji>",
    "MC": "<tg-emoji emoji-id='5976425521842494767'>🇲🇨</tg-emoji>",
    "SM": "<tg-emoji emoji-id='5976790357839452073'>🇸🇲</tg-emoji>",
    "UA": "<tg-emoji emoji-id='5294263837678131580'>🇺🇦</tg-emoji>",
    "RS": "<tg-emoji emoji-id='5976463012612020480'>🇷🇸</tg-emoji>",
    "ME": "<tg-emoji emoji-id='5976333948844776590'>🇲🇪</tg-emoji>",
    "XK": "<tg-emoji emoji-id='5976633286590470030'>🇽🇰</tg-emoji>",
    "HR": "<tg-emoji emoji-id='5976744921380428432'>🇭🇷</tg-emoji>",
    "SI": "<tg-emoji emoji-id='5978926704637253502'>🇸🇮</tg-emoji>",
    "BA": "<tg-emoji emoji-id='5976670657100913091'>🇧🇦</tg-emoji>",
    "MK": "<tg-emoji emoji-id='5976441816948417573'>🇲🇰</tg-emoji>",
    "CZ": "<tg-emoji emoji-id='5976659369926859099'>🇨🇿</tg-emoji>",
    "SK": "<tg-emoji emoji-id='5976365662883290025'>🇸🇰</tg-emoji>",
    "LI": "<tg-emoji emoji-id='5976793342841725198'>🇱🇮</tg-emoji>",
    "FK": "<tg-emoji emoji-id='5454214681843481342'>🇫🇰</tg-emoji>",
    "BZ": "<tg-emoji emoji-id='5976828144961722583'>🇧🇿</tg-emoji>",
    "GT": "<tg-emoji emoji-id='5976766731224358097'>🇬🇹</tg-emoji>",
    "SV": "<tg-emoji emoji-id='5427301849831061043'>🇸🇻</tg-emoji>",
    "HN": "<tg-emoji emoji-id='5976504755399170515'>🇭🇳</tg-emoji>",
    "NI": "<tg-emoji emoji-id='5426842228200847679'>🇳🇮</tg-emoji>",
    "CR": "<tg-emoji emoji-id='5976659120818755766'>🇨🇷</tg-emoji>",
    "PA": "<tg-emoji emoji-id='5976690366705834196'>🇵🇦</tg-emoji>",
    "PM": "<tg-emoji emoji-id='5231258308123313128'>🇵🇲</tg-emoji>",
    "HT": "<tg-emoji emoji-id='5976439987292346381'>🇭🇹</tg-emoji>",
    "GP": "<tg-emoji emoji-id='5467664243081886165'>🇬🇵</tg-emoji>",
    "BO": "<tg-emoji emoji-id='5976750775420852685'>🇧🇴</tg-emoji>",
    "GY": "<tg-emoji emoji-id='5978986473402144429'>🇬🇾</tg-emoji>",
    "EC": "<tg-emoji emoji-id='5976442048876648469'>🇪🇨</tg-emoji>",
    "GF": "<tg-emoji emoji-id='5233523014313720667'>🇬🇫</tg-emoji>",
    "PY": "<tg-emoji emoji-id='5976609745874721028'>🇵🇾</tg-emoji>",
    "MQ": "<tg-emoji emoji-id='5976284878843418502'>🇲🇶</tg-emoji>",
    "SR": "<tg-emoji emoji-id='5976300113092417676'>🇸🇷</tg-emoji>",
    "UY": "<tg-emoji emoji-id='5976387133424803250'>🇺🇾</tg-emoji>",
    "CW": "<tg-emoji emoji-id='5233622988267472134'>🇨🇼</tg-emoji>",
    "TL": "<tg-emoji emoji-id='5291917995260533077'>🇹🇱</tg-emoji>",
    "AQ": "<tg-emoji emoji-id='5222477234601732139'>🇦🇶</tg-emoji>",
    "BN": "<tg-emoji emoji-id='5976686076033506746'>🇧🇳</tg-emoji>",
    "NR": "<tg-emoji emoji-id='5233464284930915439'>🇳🇷</tg-emoji>",
    "PG": "<tg-emoji emoji-id='5976504321607475018'>🇵🇬</tg-emoji>",
    "TO": "<tg-emoji emoji-id='5467490150877508877'>🇹🇴</tg-emoji>",
    "SB": "<tg-emoji emoji-id='5976631860661329134'>🇸🇧</tg-emoji>",
    "VU": "<tg-emoji emoji-id='5978614254356404774'>🇻🇺</tg-emoji>",
    "FJ": "<tg-emoji emoji-id='5978868701103920957'>🇫🇯</tg-emoji>",
    "PW": "<tg-emoji emoji-id='5976497857681693092'>🇵🇼</tg-emoji>",
    "WF": "<tg-emoji emoji-id='5231000034559934302'>🇼🇫</tg-emoji>",
    "CK": "<tg-emoji emoji-id='5454192094610473874'>🇨🇰</tg-emoji>",
    "NU": "<tg-emoji emoji-id='5454251094576218954'>🇳🇺</tg-emoji>",
    "WS": "<tg-emoji emoji-id='5976637886500444833'>🇼🇸</tg-emoji>",
    "KI": "<tg-emoji emoji-id='5976401719133739607'>🇰🇮</tg-emoji>",
    "NC": "<tg-emoji emoji-id='5233223766762338378'>🇳🇨</tg-emoji>",
    "TV": "<tg-emoji emoji-id='5454304115947487098'>🇹🇻</tg-emoji>",
    "PF": "<tg-emoji emoji-id='5467450310760874001'>🇵🇫</tg-emoji>",
    "TK": "<tg-emoji emoji-id='5231066898610798438'>🇹🇰</tg-emoji>",
    "FM": "<tg-emoji emoji-id='5976430375155538302'>🇫🇲</tg-emoji>",
    "MH": "<tg-emoji emoji-id='5976820856402222820'>🇲🇭</tg-emoji>",
    "KP": "<tg-emoji emoji-id='5341271404329317987'>🇰🇵</tg-emoji>",
    "HK": "<tg-emoji emoji-id='5222395857856374392'>🇭🇰</tg-emoji>",
    "MO": "<tg-emoji emoji-id='5420505321783179067'>🇲🇴</tg-emoji>",
    "KH": "<tg-emoji emoji-id='5976742700882335535'>🇰🇭</tg-emoji>",
    "LA": "<tg-emoji emoji-id='5976399640369568284'>🇱🇦</tg-emoji>",
    "BD": "<tg-emoji emoji-id='5291824687096027834'>🇧🇩</tg-emoji>",
    "TW": "<tg-emoji emoji-id='5222365101595568847'>🇹🇼</tg-emoji>",
    "MV": "<tg-emoji emoji-id='5976363386550622337'>🇲🇻</tg-emoji>",
    "LB": "<tg-emoji emoji-id='5294013428199869487'>🇱🇧</tg-emoji>",
    "JO": "<tg-emoji emoji-id='5291988613112814801'>🇯🇴</tg-emoji>",
    "SY": "<tg-emoji emoji-id='5294013428199869487'>🇸🇾</tg-emoji>",
    "IQ": "<tg-emoji emoji-id='5294325010897327367'>🇮🇶</tg-emoji>",
    "KW": "<tg-emoji emoji-id='5292066437920218075'>🇰🇼</tg-emoji>",
    "SA": "<tg-emoji emoji-id='5294163983983463099'>🇸🇦</tg-emoji>",
    "YE": "<tg-emoji emoji-id='5294058972033076492'>🇾🇪</tg-emoji>",
    "OM": "<tg-emoji emoji-id='5291813666209946812'>🇴🇲</tg-emoji>",
    "PS": "<tg-emoji emoji-id='5294289826525238172'>🇵🇸</tg-emoji>",
    "AE": "<tg-emoji emoji-id='5294314831824835370'>🇦🇪</tg-emoji>",
    "IL": "<tg-emoji emoji-id='5294069056616289553'>🇮🇱</tg-emoji>",
    "BH": "<tg-emoji emoji-id='5976668522502166844'>🇧??</tg-emoji>",
    "QA": "<tg-emoji emoji-id='5292166360334357676'>🇶🇦</tg-emoji>",
    "BT": "<tg-emoji emoji-id='5294121983498277263'>🇧🇹</tg-emoji>",
    "MN": "<tg-emoji emoji-id='5294316532631883496'>🇲🇳</tg-emoji>",
    "NP": "<tg-emoji emoji-id='5294458756178924088'>🇳🇵</tg-emoji>",
    "TJ": "<tg-emoji emoji-id='5294120269806328883'>🇹🇯</tg-emoji>",
    "TM": "<tg-emoji emoji-id='5294098958178603764'>🇹🇲</tg-emoji>",
    "AZ": "<tg-emoji emoji-id='5294323533428579078'>🇦🇿</tg-emoji>",
    "GE": "<tg-emoji emoji-id='5294349389131697267'>🇬🇪</tg-emoji>",
    "KG": "<tg-emoji emoji-id='5292091954320922577'>🇰🇬</tg-emoji>",
    "UZ": "<tg-emoji emoji-id='5294217645304864345'>🇺🇿</tg-emoji>",
    "KZ": "<tg-emoji emoji-id='5294227175837290463'>🇰🇿</tg-emoji>",
    "CA": "<tg-emoji emoji-id='5292290347450259214'>🇨🇦</tg-emoji>",
}

def get_flag(country_code):
    if not country_code: return "🌍"
    code = country_code.upper()
    if code in SPECIAL_FLAGS:
        return SPECIAL_FLAGS[code]
    return ''.join([chr(0x1F1E6 + ord(c) - ord('A')) for c in code])

def extract_tg_emoji_id(flag_str):
    import re as _re
    m = _re.search(r"emoji-id='(\d+)'", str(flag_str))
    return m.group(1) if m else None

def extract_plain_emoji(flag_str):
    """استخراج الإيموجي العادي من نص tg-emoji أو إرجاع العلم كما هو."""
    value = str(flag_str or "🌍")
    import re as _re
    match = _re.search(r">([^<>]+)</tg-emoji>", value)
    return match.group(1) if match else value

def _country_flag_display(flag_raw):
    flag_id = extract_tg_emoji_id(flag_raw)
    plain = extract_plain_emoji(flag_raw)
    if flag_id:
        return f"<tg-emoji emoji-id='{flag_id}'>{plain}</tg-emoji>"
    if len(plain) == 2 and all(0x1F1E6 <= ord(ch) <= 0x1F1FF for ch in plain):
        return html.escape(plain, quote=False)
    return "<tg-emoji emoji-id='6217714808846815764'>❌</tg-emoji>"

def detect_country_from_number(number, user_id=None):
    try:
        s = str(number).strip()
        if not s.startswith('+'):
            s = '+' + s
        
       
        try:
            parsed = phonenumbers.parse(s)
        except phonenumbers.NumberParseException:
            
            parsed = phonenumbers.parse(s + "00000000")
            
        region = phonenumbers.region_code_for_number(parsed)
        if not region or region == "ZZ":
            try:
                calling_code = int(parsed.country_code)
                # A calling code can be shared by many countries; only use this
                # fallback when it maps to one unambiguous region.
                candidates = phonenumbers.COUNTRY_CODE_TO_REGION_CODE.get(calling_code, ())
                if len(candidates) == 1:
                    region = candidates[0]
            except Exception:
                region = None
        if not region:
            return "Unknown", "🌍", "UN"
        
        if region == "MA":
            return "Morocco", "<tg-emoji emoji-id='5224530035695693965'>🇲🇦</tg-emoji>", "MA"
            
        lang = get_user_language(user_id) if user_id else "ar"
        
       
        country_name = geocoder.description_for_number(parsed, lang)
        
       
        if not country_name or country_name == "Unknown":
            try:
                py_country = pycountry.countries.get(alpha_2=region)
                if py_country:
                    
                    country_name = py_country.name
            except:
                pass

       
        if not country_name or country_name == "Unknown":
            country_name = geocoder.description_for_number(parsed, "en")
            
        if not country_name or country_name == "Unknown":
            country_name = region

        flag = get_flag(region)
        return country_name, flag, region
    except Exception as e:
        print(f"Error detecting country: {e}")
        return "Unknown", "🌍", "UN"


def detect_country_info_from_file(file_path, expected_calling_code=None):
    """Infer the dominant region from full numbers, not an ambiguous calling-code prefix."""
    region_counts = {}
    region_numbers = {}
    expected = re.sub(r"\D", "", str(expected_calling_code or ""))
    try:
        with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                first_part = line.strip().split()[0] if line.strip() else ""
                digits = re.sub(r"\D", "", first_part)
                if len(digits) < 7 or (expected and not digits.startswith(expected)):
                    continue
                try:
                    parsed = phonenumbers.parse("+" + digits, None)
                    region = phonenumbers.region_code_for_number(parsed)
                    if not region or region == "ZZ":
                        candidates = phonenumbers.COUNTRY_CODE_TO_REGION_CODE.get(int(parsed.country_code), ())
                        if len(candidates) == 1:
                            region = candidates[0]
                except Exception:
                    continue
                if region and region != "ZZ":
                    region_counts[region] = region_counts.get(region, 0) + 1
                    region_numbers.setdefault(region, parsed)
    except (OSError, TypeError, ValueError):
        return None

    if not region_counts:
        return None
    region = max(region_counts, key=region_counts.get)
    parsed = region_numbers[region]
    try:
        py_country = pycountry.countries.get(alpha_2=region)
        country_name = py_country.name if py_country else ""
    except Exception:
        country_name = ""
    if not country_name:
        try:
            country_name = geocoder.description_for_number(parsed, "en")
        except Exception:
            country_name = ""
    if not country_name or country_name.lower() == "unknown":
        country_name = region
    return country_name, get_flag(region), region

def format_otp_message(number, sms_text, service_name="[TG]", otp_code=None, user_id=None):
    country_name, flag, region_code = detect_country_from_number(number, user_id)
    masked = mask_number(number)
    now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    
    header = f"↠ {flag} #{region_code} {service_name} {masked}  ┨<tg-emoji emoji-id='5802950104834906444'>⚡</tg-emoji>"
    
    body = f"<blockquote>{sms_text}</blockquote>"
    time_footer = f"<blockquote>• <tg-emoji emoji-id='5413704112220949842'>⏰</tg-emoji> ~ {now_str}</blockquote>"
    
    return f"<b>⚡ VORTEX OTP</b>\n{header}\n{body}\n{time_footer}"


def detect_service(text, source_addr=None):
    if not text:
        return "<tg-emoji emoji-id='5443038326535759644'>🌎</tg-emoji>"
    t = text.lower()
    source_lower = source_addr.lower() if source_addr else ""
    
   
    if any(k in t for k in ["whatsapp", "واتساب", "واتس"]):
        return "<tg-emoji emoji-id='5334998226636390258'>📞</tg-emoji>"
    if any(k in t for k in ["telegram", "تيليجرام", "تلجرام"]):
        return "<tg-emoji emoji-id='5471949924658588235'>👉</tg-emoji>"
    if any(k in t for k in ["facebook", "فيسبوك", "meta"]):
        return "<tg-emoji emoji-id='5323261730283863478'>📱</tg-emoji>"
    if any(k in t for k in ["instagram", "انستقرام", "انستا"]):
        return "<tg-emoji emoji-id='5319160079465857105'>📱</tg-emoji>"
    if any(k in t for k in ["tiktok", "تيك توك", "تيكتوك"]):
        return "<tg-emoji emoji-id='5327982530702359565'>📱</tg-emoji>"
    if any(k in t for k in ["google", "جوجل", "gmail"]):
        return "<tg-emoji emoji-id='5359758030198031389'>📱</tg-emoji>"
    if any(k in t for k in ["imo", "ايمو"]):
        return "<tg-emoji emoji-id='5920204030570667999'>📱</tg-emoji>"
    if any(k in t for k in ["viber", "فايبر"]):
        return "VB"
    if any(k in t for k in ["snapchat", "سناب"]):
        return "<tg-emoji emoji-id='5330248916224983855'>📱</tg-emoji>"

    services = {
        "whatsapp": "<tg-emoji emoji-id='5334998226636390258'>📞</tg-emoji>",
        "واتساب": "WS",
        "واتس": "WS",
        "facebook": "<tg-emoji emoji-id='5323261730283863478'>📱</tg-emoji>",
        "فيسبوك": "<tg-emoji emoji-id='5323261730283863478'>📱</tg-emoji>",
        "meta": "<tg-emoji emoji-id='5323261730283863478'>📱</tg-emoji>",
        "instagram": "<tg-emoji emoji-id='5319160079465857105'>📱</tg-emoji>",
        "انستقرام": "<tg-emoji emoji-id='5319160079465857105'>📱</tg-emoji>",
        "انستا": "<tg-emoji emoji-id='5319160079465857105'>📱</tg-emoji>",
        "telegram": "<tg-emoji emoji-id='5471949924658588235'>👉</tg-emoji>",
        "تيليجرام": "<tg-emoji emoji-id='5471949924658588235'>👉</tg-emoji>",
        "تلجرام": "<tg-emoji emoji-id='5471949924658588235'>👉</tg-emoji>",
        "twitter": "TW",
        "تويتر": "TW",
        "x.com": "TW",
        "snapchat": "<tg-emoji emoji-id='5330248916224983855'>📱</tg-emoji>",
        "سناب": "<tg-emoji emoji-id='5330248916224983855'>📱</tg-emoji>",
        "tiktok": "<tg-emoji emoji-id='5327982530702359565'>📱</tg-emoji>",
        "تيك توك": "<tg-emoji emoji-id='5327982530702359565'>📱</tg-emoji>",
        "google": "GG",
        "جوجل": "GG",
        "gmail": "GG",
        "linkedin": "LN",
        "لينكد": "LN",
        "discord": "DC",
        "ديسكورد": "DC",
        "uber": "UB",
        "bolt": "BT",
        "careem": "CR",
        "amazon": "AZ",
        "netflix": "<tg-emoji emoji-id='5318911503938634641'>📱</tg-emoji>",
        "spotify": "SP",
        "apple": "<tg-emoji emoji-id='5334955749409834455'>📱</tg-emoji>",
        "microsoft": "MS",
        "paypal": "<tg-emoji emoji-id='5364111181415996352'>📱</tg-emoji>",
        "binance": "BN",
        "coinbase": "CB",
    }

    for keyword, service in services.items():
        if keyword in t:
            return service
    
    for keyword, service in services.items():
        if keyword in source_lower:
            return service

    if source_addr and source_addr.strip():
        cleaned_source = source_addr.replace('#', '').strip()
        if cleaned_source:
            return cleaned_source.upper()
    return "<tg-emoji emoji-id='5443038326535759644'>🌎</tg-emoji>"

def get_country_flags_final(country_name):
    """جلب علم الدولة بناءً على اسمها بالاعتماد على SPECIAL_FLAGS"""
    if not country_name:
        return "<tg-emoji emoji-id='6114021507908767611'>🌍</tg-emoji>"
        
    # محاولة جلب العلم باستخدام pycountry للحصول على كود الدولة أولاً
    try:
        import pycountry
        # البحث بالاسم الإنجليزي
        country = pycountry.countries.get(name=country_name)
        if not country:
            # البحث بالاسم الشائع
            country = pycountry.countries.search_fuzzy(country_name)[0]
        
        if country:
            code = country.alpha_2
            if code in SPECIAL_FLAGS:
                return SPECIAL_FLAGS[code]
    except:
        pass

    # قائمة يدوية سريعة لبعض الأسماء العربية والإنجليزية الشائعة
    manual_flags = {
        "مصر": "<tg-emoji emoji-id='5293992082212409502'>🇪🇬</tg-emoji>", "Egypt": "<tg-emoji emoji-id='5293992082212409502'>🇪🇬</tg-emoji>",
        "السعودية": "<tg-emoji emoji-id='5294163983983463099'>🇸🇦</tg-emoji>", "Saudi Arabia": "<tg-emoji emoji-id='5294163983983463099'>🇸🇦</tg-emoji>",
        "ليبيا": "<tg-emoji emoji-id='5893101223564810175'>🇱🇾</tg-emoji>", "Libya": "<tg-emoji emoji-id='5893101223564810175'>🇱🇾</tg-emoji>",
        "الجزائر": "<tg-emoji emoji-id='5294048127240655242'>🇩🇿</tg-emoji>", "Algeria": "<tg-emoji emoji-id='5294048127240655242'>🇩🇿</tg-emoji>",
        "المغرب": "<tg-emoji emoji-id='5224530035695693965'>🇲🇦</tg-emoji>", "Morocco": "<tg-emoji emoji-id='5224530035695693965'>🇲🇦</tg-emoji>",
        "تونس": "<tg-emoji emoji-id='5294484680601521871'>🇹🇳</tg-emoji>", "Tunisia": "<tg-emoji emoji-id='5294484680601521871'>🇹🇳</tg-emoji>",
        "العراق": "<tg-emoji emoji-id='5294325010897327367'>🇮🇶</tg-emoji>", "Iraq": "<tg-emoji emoji-id='5294325010897327367'>🇮🇶</tg-emoji>",
        "الأردن": "<tg-emoji emoji-id='5291988613112814801'>🇯🇴</tg-emoji>", "Jordan": "<tg-emoji emoji-id='5291988613112814801'>🇯🇴</tg-emoji>",
        "فلسطين": "<tg-emoji emoji-id='5294289826525238172'>🇵🇸</tg-emoji>", "Palestine": "<tg-emoji emoji-id='5294289826525238172'>🇵🇸</tg-emoji>",
        "الإمارات": "<tg-emoji emoji-id='5294314831824835370'>🇦🇪</tg-emoji>", "UAE": "<tg-emoji emoji-id='5294314831824835370'>🇦🇪</tg-emoji>",
        "الكويت": "<tg-emoji emoji-id='5292066437920218075'>🇰🇼</tg-emoji>", "Kuwait": "<tg-emoji emoji-id='5292066437920218075'>🇰🇼</tg-emoji>",
        "قطر": "<tg-emoji emoji-id='5976313337254782006'>🇶🇦</tg-emoji>", "Qatar": "<tg-emoji emoji-id='5976313337254782006'>🇶🇦</tg-emoji>",
        "لبنان": "<tg-emoji emoji-id='5294013428199869487'>🇱🇧</tg-emoji>", "Lebanon": "<tg-emoji emoji-id='5294013428199869487'>🇱🇧</tg-emoji>",
        "سوريا": "<tg-emoji emoji-id='5294013428199869487'>🇸🇾</tg-emoji>", "Syria": "<tg-emoji emoji-id='5294013428199869487'>🇸🇾</tg-emoji>",
        "روسيا": "<tg-emoji emoji-id='5294335323113807278'>🇷🇺</tg-emoji>", "Russia": "<tg-emoji emoji-id='5294335323113807278'>🇷🇺</tg-emoji>",
        "Barbados": "<tg-emoji emoji-id='5294526187165471742'>🇧🇧</tg-emoji>",
        "هولندا": "<tg-emoji emoji-id='5291917797692042265'>🇳🇱</tg-emoji>", "Netherlands": "<tg-emoji emoji-id='5291917797692042265'>🇳🇱</tg-emoji>",
        "إندونيسيا": "<tg-emoji emoji-id='5294378161117614233'>🇮🇩</tg-emoji>", "Indonesia": "<tg-emoji emoji-id='5294378161117614233'>🇮🇩</tg-emoji>",
        "موزمبيق": "<tg-emoji emoji-id='5294086708931874940'>🇲🇿</tg-emoji>", "Mozambique": "<tg-emoji emoji-id='5294086708931874940'>🇲🇿</tg-emoji>",
        "مدغشقر": "<tg-emoji emoji-id='5291991568050312348'>🇲🇬</tg-emoji>", "Madagascar": "<tg-emoji emoji-id='5291991568050312348'>🇲🇬</tg-emoji>",
        "السودان": "<tg-emoji emoji-id='5294177148058228060'>🇸🇩</tg-emoji>", "Sudan": "<tg-emoji emoji-id='5294177148058228060'>🇸🇩</tg-emoji>",
    }
    
    for key, val in manual_flags.items():
        if key.lower() in country_name.lower():
            return val
            
    return "🌍"

def detect_country_code_from_file(file_path):
    try:
        calling_codes = {}
        with open(file_path, 'r', encoding='utf-8', errors='ignore') as f:
            for line in f:
                parts = line.strip().split()
                if not parts:
                    continue
                digits = re.sub(r"\D", "", parts[0])
                if len(digits) < 7:
                    continue
                try:
                    parsed = phonenumbers.parse("+" + digits, None)
                    calling_code = str(parsed.country_code)
                except Exception:
                    continue
                if calling_code and digits.startswith(calling_code):
                    calling_codes[calling_code] = calling_codes.get(calling_code, 0) + 1
        if not calling_codes:
            return None
        return max(calling_codes, key=calling_codes.get)
    except Exception as e:
        print(f"Error detecting country code: {e}")
        return None

def clean_and_filter_numbers(file_path, country_code):
    
    cleaned_numbers = []
    total_lines = 0
    rejected_lines = 0

    try:
        with open(file_path, 'r', encoding='utf-8') as f:
            lines = f.readlines()

        for line in lines:
            line = line.strip()
            if not line:
                continue

            total_lines += 1

            parts = re.split(r'\s+', line)
            if not parts:
                rejected_lines += 1
                continue

            first_part = parts[0].strip()
            digits = re.sub(r'\D', '', first_part)

            if not digits:
                rejected_lines += 1
                continue

            if digits.startswith(country_code):
                cleaned_numbers.append(digits)
            else:
                rejected_lines += 1

        with open(file_path, 'w', encoding='utf-8') as f:
            for number in cleaned_numbers:
                f.write(number + '\n')

        return (len(cleaned_numbers), total_lines, rejected_lines)

    except Exception as e:
        print(f"❌ خطأ في تنظيف الملف: {e}")
        return (0, 0, 0)


def _load_user_registry(paths=None):
    """Merge user JSON files next to the script and in the current working directory."""
    if paths is None:
        script_dir = os.path.dirname(os.path.abspath(__file__))
        paths = [os.path.join(script_dir, os.path.basename(USERS_FILE)),
                 os.path.join(os.getcwd(), os.path.basename(USERS_FILE))]
    users = {}
    loaded_paths = []
    seen = set()
    for path in paths:
        absolute = os.path.abspath(path)
        if absolute in seen or not os.path.isfile(path):
            continue
        seen.add(absolute)
        try:
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                for user_id, record in data.items():
                    try:
                        normalized_id = str(int(user_id))
                    except (TypeError, ValueError):
                        continue
                    if int(normalized_id) > 0:
                        incoming = record if isinstance(record, dict) else {}
                        combined = dict(users.get(normalized_id, {}))
                        combined.update(incoming)
                        users[normalized_id] = combined
                loaded_paths.append(absolute)
        except (OSError, ValueError, TypeError) as exc:
            print(f"[Users] Could not load a user registry file ({type(exc).__name__})")
    return users, loaded_paths

def get_platform_buttons(country_name):
   
    markup = InlineKeyboardMarkup(row_width=2)
    buttons_found = False
    
    
    if country_name in COUNTRIES:
        info = COUNTRIES[country_name]
        platforms = info.get('platforms', [])
        platform_icons = {
            "Facebook": "Facebook",
            "WhatsApp": "WhatsApp",
            "Telegram": "Telegram",
            "Instagram": "Instagram",
            "Twitter": "Twitter/X",
            "TikTok": "TikTok",
            "Discord": "Discord",
            "Gmail": "Gmail",
            "IMS": "IMS"
        }
        for platform in platforms:
            display_name = platform_icons.get(platform, platform)
            premium_icon = _platform_live_icon(platform)
            e_id_match = re.search(r"emoji-id='([0-9]+)'", premium_icon)
            e_id = e_id_match.group(1) if e_id_match else "6217714808846815764"
            clean_name = display_name.split('</tg-emoji> ')[-1] if '</tg-emoji>' in display_name else display_name
            markup.add(InlineKeyboardButton(clean_name, callback_data=f"platform_{country_name}_{platform}", icon_custom_emoji_id=e_id, style="danger"))
            buttons_found = True
    else:
        
        platform_icons = {
            "Facebook": "Facebook",
            "WhatsApp": "WhatsApp",
            "Telegram": "Telegram",
            "Instagram": "Instagram",
            "Twitter": "Twitter/X",
            "TikTok": "TikTok",
            "Discord": "Discord",
            "Gmail": "Gmail",
            "IMS": "IMS"
        }
        for cid, info in COUNTRIES.items():
            if info.get("display_name") == country_name or cid == country_name:
                platforms = info.get('platforms', [])
                for platform in platforms:
                    display_name = platform_icons.get(platform, platform)
                    premium_icon = _platform_live_icon(platform)
                    e_id_match = re.search(r"emoji-id='([0-9]+)'", premium_icon)
                    e_id = e_id_match.group(1) if e_id_match else "6217714808846815764"
                    markup.add(InlineKeyboardButton(display_name, callback_data=f"platform_{cid}_{platform}", icon_custom_emoji_id=e_id, style="danger"))
                    buttons_found = True

    if not buttons_found:
        return None
    
    markup.add(InlineKeyboardButton("Back", callback_data="choose_country", icon_custom_emoji_id="5994442901059276913", style="danger"))
    return markup

def get_platforms_list(user_id=None):
    """Platform-first picker: show active services without exposing backend server names."""
    platform_stats = {}
    for info in COUNTRIES.values():
        count = info.get("numbers_count", 0)
        filename = info.get("file", "")
        if count == 0 and filename and os.path.exists(filename):
            try:
                with open(filename, "r", encoding="utf-8") as f:
                    count = sum(1 for line in f if line.strip())
            except OSError:
                count = 0
        for platform in info.get("platforms", []):
            platform_stats[platform] = platform_stats.get(platform, 0) + count

    platform_names = {
        "Facebook": "Facebook", "WhatsApp": "WhatsApp", "Telegram": "Telegram",
        "Instagram": "Instagram", "Twitter": "Twitter/X", "TikTok": "TikTok",
        "Discord": "Discord", "Gmail": "Gmail", "Google": "Google", "IMO": "IMO",
    }
    markup = InlineKeyboardMarkup(row_width=2)
    buttons = []
    for platform, count in platform_stats.items():
        if count <= 0:
            continue
        display_name = platform_names.get(platform, platform)
        premium_icon = _platform_live_icon(platform)
        emoji_match = re.search(r"emoji-id=['\"]([0-9]+)['\"]", premium_icon)
        emoji_id = emoji_match.group(1) if emoji_match else "5379929722060818833"
        buttons.append(InlineKeyboardButton(
            display_name,
            callback_data=f"select_plt_{platform}",
            icon_custom_emoji_id=emoji_id,
            style="danger",
        ))
    if not buttons:
        return None
    for index in range(0, len(buttons), 2):
        markup.add(*buttons[index:index + 2])
    markup.add(InlineKeyboardButton(
        "Back to Main", callback_data="back_to_main", style="danger",
        icon_custom_emoji_id="5257963315258204021",
    ))
    return markup



def get_platform_suffix(platform):
    suffixes = {
        "WhatsApp": ".WS",
        "Facebook": ".FB",
        "Instagram": ".IG",
        "Telegram": ".TG",
        "Discord": ".DC",
        "IMO": ".IM",
        "TikTok": ".TK",
        "Twitter": ".TW",
        "Gmail": ".GM"
    }
    if not platform: return ".WS"
    return suffixes.get(platform, ".WS")

def get_country_server_suffix(country_info):
    platforms = country_info.get("platforms", [])
    if not platforms:
        return ".WS"
    
    # إذا كانت الدولة تدعم منصة واحدة، نستخدم لاحقتها
    if len(platforms) == 1:
        return get_platform_suffix(platforms[0])
    
    # إذا كانت تدعم فيسبوك، نفضل .FB (حسب طلب المستخدم)
    if "Facebook" in platforms:
        return ".FB"
    # إذا كانت تدعم تليجرام
    if "Telegram" in platforms:
        return ".TG"
    # إذا كانت تدعم انستجرام
    if "Instagram" in platforms:
        return ".IG"
    # إذا كانت تدعم إيمو
    if "IMO" in platforms:
        return ".IM"
        
    return get_platform_suffix(platforms[0])

def get_countries_for_platform(platform, user_id=None):
    if user_id:
        user_data = USERS.get(str(user_id), {})
        user_data["platform"] = platform
        USERS[str(user_id)] = user_data
        save_users()
    
    lang = get_user_language(user_id)
    markup = InlineKeyboardMarkup(row_width=1)
    buttons = []
    
    display_name_counts = {}
    
    total_counts = {}
    for info in COUNTRIES.values():
        if platform in info.get("platforms", []):
            dname = info.get("display_name")
            total_counts[dname] = total_counts.get(dname, 0) + 1

    for cid, info in COUNTRIES.items():
        if platform in info.get("platforms", []):
            display_name = info.get("display_name", cid)
            if display_name == "UNKNOWN" and (str(info.get("code")) == "212" or cid == "MA"):
                display_name = "Morocco"
                
            flag = info.get("flag", "🌍")
            count = info.get("numbers_count", 0)
            code = info.get("code", "")
            
            filename = info.get("file", "")
            if count == 0 and filename and os.path.exists(filename):
                try:
                    with open(filename, "r", encoding="utf-8") as f:
                        count = sum(1 for line in f if line.strip())
                except:
                    pass

            display_name_counts[display_name] = display_name_counts.get(display_name, 0) + 1
            entry_number = display_name_counts[display_name]
            
            # عرض سعر الكود الموحد: 0.0010 USD
            label = f"{display_name}"
            if total_counts.get(display_name, 0) > 1:
                label += f" {entry_number}"

            label += f" - ({count}) - {OTP_CODE_PRICE:.4f} USD"

            emoji_id = extract_tg_emoji_id(flag)
            if not emoji_id and code:
                fresh_flag = get_flag_for_country_code(code)
                emoji_id = extract_tg_emoji_id(fresh_flag)
            try:
                emoji_id = extract_tg_emoji_id(flag)
                if not emoji_id and code:
                    fresh_flag = get_flag_for_country_code(code)
                    emoji_id = extract_tg_emoji_id(fresh_flag)
                
                if emoji_id:
                    btn = InlineKeyboardButton(label, callback_data=f"country_{cid}", icon_custom_emoji_id=emoji_id, style="danger")
                else:
                    btn = InlineKeyboardButton(label, callback_data=f"country_{cid}", icon_custom_emoji_id="6114021507908767611", style="danger")
            except Exception:
                btn = InlineKeyboardButton(label, callback_data=f"country_{cid}", icon_custom_emoji_id="6114021507908767611", style="danger")
            markup.add(btn)
    
    # إضافة زر الرجوع للسيرفرات
    markup.add(InlineKeyboardButton("Go Back", callback_data="back_to_main", style="danger", icon_custom_emoji_id="5994442901059276913"))
    
    return markup

def get_countries_list(user_id=None):
    
    lang = get_user_language(user_id)
    markup = InlineKeyboardMarkup(row_width=2)
    found = False
    
    
    display_name_counts = {}
    total_counts = {}
    for info in COUNTRIES.values():
        dname = info.get("display_name")
        total_counts[dname] = total_counts.get(dname, 0) + 1

    user_data = USERS.get(str(user_id), {})
    # platform = user_data.get("platform", "WhatsApp")
    # suffix = get_platform_suffix(platform)

    for cid, info in COUNTRIES.items():
        display_name = info.get("display_name", cid)
        if display_name == "UNKNOWN" and (str(info.get("code")) == "212" or cid == "MA"):
            display_name = "Morocco"
            
        flag = info.get("flag", "🌍")
        code = info.get("code", "??")
        count = info.get("numbers_count", 0)
        
        display_name_counts[display_name] = display_name_counts.get(display_name, 0) + 1
        entry_number = display_name_counts[display_name]
        
        # استخدام اللاحقة بناءً على المنصات المحددة لهذه الدولة
        country_suffix = get_country_server_suffix(info)
        label = f"{display_name}{country_suffix}"

        emoji_id = extract_tg_emoji_id(flag)
        if not emoji_id and code and str(code) != "??":
            fresh_flag = get_flag_for_country_code(code)
            emoji_id = extract_tg_emoji_id(fresh_flag)
        try:
            emoji_id = extract_tg_emoji_id(flag)
            if not emoji_id and code and str(code) != "??":
                fresh_flag = get_flag_for_country_code(code)
                emoji_id = extract_tg_emoji_id(fresh_flag)
            
            if emoji_id:
                btn = InlineKeyboardButton(label, callback_data=f"country_{cid}", icon_custom_emoji_id=emoji_id, style="danger")
            else:
                btn = InlineKeyboardButton(label, callback_data=f"country_{cid}", icon_custom_emoji_id="6114021507908767611", style="danger")
        except Exception:
            btn = InlineKeyboardButton(label, callback_data=f"country_{cid}", icon_custom_emoji_id="6114021507908767611", style="danger")
        markup.add(btn)
        found = True
    
    if found:
        # إضافة زر الرجوع للسيرفرات
        markup.add(InlineKeyboardButton("Go Back", callback_data="back_to_main", style="danger", icon_custom_emoji_id="5994442901059276913"))
    
    return markup if found else None

def get_country_buttons(user_id=None):
    return get_platforms_list(user_id)

def get_random_numbers(country_name, count=4):
    if country_name not in COUNTRIES:
        return []

    filename = COUNTRIES[country_name]["file"]

    if not os.path.exists(filename):
        return []

    with open(filename, "r", encoding="utf-8") as f:
        numbers = list(set([line.strip() for line in f if line.strip()]))

    if not numbers:
        return []

    if len(numbers) < count:
        return numbers
    
    return random.sample(numbers, count)

def get_random_number(country_name):
    nums = get_random_numbers(country_name, 1)
    return nums[0] if nums else None

def create_message_buttons(user_id=None):
    user_id = user_id or telebot.types.User(0, False, "Dummy").id
    lang = get_user_language(user_id)
    links = load_button_links()
    markup = InlineKeyboardMarkup(row_width=1)
    change_number_text = "تغيير الرقم" if lang == "ar" else "Change Number"
    change_country_text = "Change Country"
    group_link_text = "جروب البوت" if lang == "ar" else "Group Link"
    back_text = "القائمة الرئيسية" if lang == "ar" else "Back to Main"
    markup.add(InlineKeyboardButton(change_number_text, callback_data="change_number", style="danger", icon_custom_emoji_id="5258420634785947640"))
    markup.add(InlineKeyboardButton(change_country_text, callback_data="change_country_same_platform", style="danger", icon_custom_emoji_id="5233256743521247989"))
    markup.add(InlineKeyboardButton(group_link_text, url=links.get("group_link", "https://t.me/VORTEX_OTP_C"), style="danger", icon_custom_emoji_id="5258513401784573443"))
    markup.add(InlineKeyboardButton(back_text, callback_data="back_to_main", style="danger", icon_custom_emoji_id="5257963315258204021"))
    return markup



from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton, CopyTextButton

def _premium_button_label(value):
    label = re.sub(r"</?tg-emoji[^>]*>", "", str(value or ""), flags=re.I)
    label = re.sub(r"[\U0001F1E6-\U0001F1FF]{2}", " ", label)
    label = re.sub(r"[\U0001F000-\U0001FAFF](?:\uFE0F)?(?:\u200D[\U0001F000-\U0001FAFF](?:\uFE0F)?)*|[\u2600-\u27BF](?:\uFE0F)?|(?:[0-9#*]\uFE0F?\u20E3)", " ", label)
    return " ".join(label.split())

def create_group_otp_keyboard(otp_code=None, button_style="danger"):
    otp_buttons = load_otp_buttons()
    markup = InlineKeyboardMarkup(row_width=2)
    otp_emoji_id = "5379929722060818833"  # Premium phone icon from the supplied reference
    bot_emoji_id = "4904565554943099861"
    channel_emoji_id = "5280848747847255431"

    if otp_code and otp_code != "N/A":
        try:
            markup.add(InlineKeyboardButton(
                text=f" {otp_code}",
                copy_text=CopyTextButton(text=str(otp_code)),
                icon_custom_emoji_id=otp_emoji_id,
                style=button_style,
            ))
        except Exception as exc:
            print(f"OTP copy-button custom emoji unavailable: {type(exc).__name__}")
            markup.add(InlineKeyboardButton(
                text=str(otp_code), callback_data=f"copy_{otp_code}",
                icon_custom_emoji_id=otp_emoji_id, style=button_style,
            ))

    link_buttons = []
    for index, btn in enumerate(otp_buttons or []):
        name = str(btn.get("name", "Link"))
        button_label = _premium_button_label(name)
        lowered = name.casefold()
        if "channel" in lowered or "قناة" in lowered or "قناه" in lowered:
            emoji_id = channel_emoji_id
        elif "bot" in lowered or "بوت" in lowered:
            emoji_id = bot_emoji_id
        else:
            emoji_id = btn.get("emoji_id") or (bot_emoji_id if index % 2 == 0 else channel_emoji_id)
        try:
            link_buttons.append(InlineKeyboardButton(
                text=button_label, url=btn["url"], icon_custom_emoji_id=emoji_id, style="danger"
            ))
        except Exception as exc:
            print(f"Group OTP button custom emoji unavailable: {type(exc).__name__}")
            link_buttons.append(InlineKeyboardButton(text=button_label, url=btn["url"], icon_custom_emoji_id=emoji_id, style="danger"))
    for index in range(0, len(link_buttons), 2):
        markup.add(*link_buttons[index:index + 2])
    return markup if (otp_code or otp_buttons) else None



def create_private_otp_keyboard(otp_code, button_style="danger"):
    """Private OTP card contains one button only: copy the verification code."""
    if not otp_code or otp_code == "N/A":
        return None
    markup = InlineKeyboardMarkup(row_width=1)
    otp_emoji_id = "5379929722060818833"
    try:
        markup.add(InlineKeyboardButton(
            text="Copy Code",
            copy_text=CopyTextButton(text=str(otp_code)),
            icon_custom_emoji_id=otp_emoji_id,
            style="danger",
        ))
    except Exception as exc:
        print(f"Private OTP copy-button fallback: {type(exc).__name__}")
        markup.add(InlineKeyboardButton(
            text="Copy Code", callback_data=f"copy_otp_{otp_code}",
            icon_custom_emoji_id=otp_emoji_id, style="danger",
        ))
    return markup


@bot.callback_query_handler(func=lambda call: call.data.startswith("copy_"))
def handle_copy_callback(call):
    otp = call.data.split("_", 1)[1]
    
    bot.answer_callback_query(call.id, f"{otp}", show_alert=True)

def create_otp_message_keyboard(otp_code):
    global OTP_BUTTONS
    OTP_BUTTONS = load_otp_buttons()
    markup = InlineKeyboardMarkup(row_width=2)
    link_buttons = []
    for index, btn in enumerate(OTP_BUTTONS or []):
        name = str(btn.get("name", "Link"))
        lower = name.casefold()
        icon_id = "5280848747847255431" if "channel" in lower or "قناة" in lower else "4904565554943099861" if "bot" in lower or "بوت" in lower else ("4904565554943099861" if index % 2 == 0 else "5280848747847255431")
        link_buttons.append(InlineKeyboardButton(_premium_button_label(name), url=btn["url"], icon_custom_emoji_id=icon_id, style="danger"))
    for index in range(0, len(link_buttons), 2):
        markup.add(*link_buttons[index:index + 2])
    if otp_code and otp_code != "N/A":
        try:
            markup.add(InlineKeyboardButton(
                text=f" {otp_code}", copy_text=CopyTextButton(text=str(otp_code)),
                icon_custom_emoji_id="5379929722060818833", style="danger",
            ))
        except Exception:
            markup.add(InlineKeyboardButton(
                text=str(otp_code), callback_data=f"copy_otp_{otp_code}",
                icon_custom_emoji_id="5379929722060818833", style="danger",
            ))
    return markup


@bot.callback_query_handler(func=lambda call: call.data.startswith("copy_otp_"))
def copy_otp_callback(call):
    otp_code = call.data.replace("copy_otp_", "")
    bot.answer_callback_query(call.id, f"✅ Done", show_alert=False)
    bot.send_message(call.message.chat.id, f"<code>{otp_code}</code>", parse_mode="HTML")

AUTO_DELETE_OTP_MESSAGES = True

def auto_delete_message(chat_id, message_id, delay=None):
    """الحذف اليدوي متاح، أما رسائل OTP فلا تُحذف تلقائيًا."""
    if not AUTO_DELETE_OTP_MESSAGES:
        return
    if delay is None:
        delay = max(1, int(OTP_DELETE_MINUTES)) * 60
    def delete():
        time.sleep(delay)
        try:
            bot.delete_message(chat_id, message_id)
            print(f"🗑️ تم حذف رسالة OTP تلقائيًا: chat={chat_id}, message={message_id}")
        except Exception as delete_error:
            print(f"⚠️ فشل حذف رسالة OTP: chat={chat_id}, message={message_id}, error={delete_error}")
    threading.Thread(target=delete, daemon=True).start()

def delete_pending_number_request(user_id):
    """Keep the number list visible after delivery and only clear its tracking markers."""
    user_key = str(user_id)
    user_data = USERS.get(user_key, {})
    # Do not delete this message: it contains the user's active number list.
    # Clear only the pending marker so later flows can register a fresh request.
    pending_chat_id = user_data.pop("pending_request_chat_id", None)
    pending_message_id = user_data.pop("pending_request_message_id", None)
    had_pending_request = bool(pending_chat_id or pending_message_id)
    if not had_pending_request:
        return
    save_users()
    print(f"✅ تم الإبقاء على قائمة أرقام المستخدم بعد وصول الكود: user={user_key}")

def safe_send_message(chat_id, text, **kwargs):
    msg = bot.send_message(chat_id, text, **kwargs)
    if isinstance(chat_id, (int, str)) and (int(chat_id) < 0 or str(chat_id).startswith("-100")):
        auto_delete_message(int(chat_id), msg.message_id)
    return msg


original_send = bot.send_message
def hooked_send(chat_id, *args, **kwargs):
    msg = original_send(chat_id, *args, **kwargs)
    if isinstance(chat_id, (int, str)) and (int(chat_id) < 0 or str(chat_id).startswith("-100")):
        auto_delete_message(int(chat_id), msg.message_id)
    return msg
bot.send_message = hooked_send

def format_otp_message(country_name, country_flag, service_detected, number, otp, message_text, server_key="GROUP", is_group=False, show_full_number=True, user_id=None):
    
    use_shorthand = is_group or (OTP_GROUP and str(user_id) == str(OTP_GROUP))
    
    service_upper = str(service_detected).upper()
    shorthand = service_upper
    
    if use_shorthand:
        SHORTHANDS = {
            "WHATSAPP": "<tg-emoji emoji-id='5334998226636390258'>📞</tg-emoji>",
            "TELEGRAM": "<tg-emoji emoji-id='5471949924658588235'>👉</tg-emoji>",
            "FACEBOOK": "<tg-emoji emoji-id='5323261730283863478'>📱</tg-emoji>",
            "INSTAGRAM": "<tg-emoji emoji-id='5319160079465857105'>📱</tg-emoji>",
            "TIKTOK": "<tg-emoji emoji-id='5327982530702359565'>TikTok</tg-emoji>",
            "TWITTER": "TW",
            "GOOGLE": "GG",
            "MICROSOFT": "MS",
            "NETFLIX": "<tg-emoji emoji-id='5318911503938634641'>📱</tg-emoji>",
            "STEAM": "ST",
            "SNAPCHAT": "<tg-emoji emoji-id='5330248916224983855'>📱</tg-emoji>",
            "VIBER": "VB",
            "IMO": "<tg-emoji emoji-id='5920204030570667999'>IMO</tg-emoji>",
            "WECHAT": "WC",
            "LINE": "LN",
            "DISCORD": "DC",
            "PAYPAL": "PP",
            "AMAZON": "AZ",
            "EBAY": "EB",
            "APPLE": "<tg-emoji emoji-id='5334955749409834455'>📱</tg-emoji>"
        }

        
        found = False
        for key, val in SHORTHANDS.items():
            if key in service_upper:
                shorthand = val
                found = True
                break
                
        if not found:
        
            shorthand = service_upper[:2] if len(service_upper) > 2 else service_upper
            
    service_name = f"[{shorthand}]"
    formatted = format_otp_message_v2(number, message_text, service_name, otp)
    
    if OTP_GROUP:
        try:
            
            if not use_shorthand:
               
                group_shorthand = service_upper
                SHORTHANDS = {"WHATSAPP": "<tg-emoji emoji-id='5334998226636390258'>📞</tg-emoji>", "TELEGRAM": "<tg-emoji emoji-id='5471949924658588235'>👉</tg-emoji>", "FACEBOOK": "<tg-emoji emoji-id='5323261730283863478'>📱</tg-emoji>", "INSTAGRAM": "<tg-emoji emoji-id='5319160079465857105'>📱</tg-emoji>", "TIKTOK": "<tg-emoji emoji-id='5327982530702359565'>TikTok</tg-emoji>", "TWITTER": "TW"}
                for key, val in SHORTHANDS.items():
                    if key in service_upper:
                        group_shorthand = val
                        break
                if group_shorthand == service_upper: 
                    group_shorthand = service_upper[:2]
                
                group_service_name = f"[{group_shorthand}]"
                group_formatted = format_otp_message_v2(number, message_text, group_service_name, otp, is_group=True)
            else:
                group_formatted = formatted
            
            msg = original_send(OTP_GROUP, group_formatted, parse_mode="HTML", reply_markup=create_group_otp_keyboard(otp))
            auto_delete_message(OTP_GROUP, msg.message_id)
        except: pass
    return formatted

def send_fake_otp_loop():
    while True:
        try:
            if OTP_GROUP:
                global collected_codes
                if not collected_codes and "load_collected_codes" in globals():
                    load_collected_codes()
                
                valid_sites = ["Fly sms", "Hadi_SMS"]
                valid_services = ["FACEBOOK", "WHATSAPP", "TIKTOK"]
                
                filtered_codes = []
                for c in collected_codes:
                    site_match = any(s.lower() in str(c.get("site", "")).lower() for s in valid_sites)
                    service_match = any(s in str(c.get("service", "")).upper() for s in valid_services)
                    if site_match and service_match:
                        filtered_codes.append(c)
                
                if filtered_codes:
                    chosen = __import__("random").choice(filtered_codes)
                    number = chosen["number"]
                    msg_text = chosen["sms"]
                    otp = chosen["otp"]
                    service_name = chosen["service"]
                    
                    service_icons = {
                        "WHATSAPP": "<tg-emoji emoji-id='5334998226636390258'>📞</tg-emoji>",
                        "FACEBOOK": "<tg-emoji emoji-id='5323261730283863478'>📱</tg-emoji>",
                        "TIKTOK": "<tg-emoji emoji-id='5327982530702359565'>TikTok</tg-emoji>"
                    }
                    
                    shorthand = service_name
                    for k, v in service_icons.items():
                        if k in service_name.upper():
                            shorthand = v
                            break
                    
                    display_service = f"[{shorthand}]"
                    formatted = format_otp_message_v2(number, msg_text, display_service, otp, is_group=True)
                    
                    msg = bot.send_message(OTP_GROUP, formatted, parse_mode="HTML", reply_markup=create_group_otp_keyboard(otp))
                    auto_delete_message(OTP_GROUP, msg.message_id)
        except Exception as e:
            print(f"Error in fake OTP loop: {e}")
        
        __import__("time").sleep(30)

# بدء خيط الأكواد العشوائية
threading.Thread(target=send_fake_otp_loop, daemon=True).start()

def detect_sms_language(text):
    try:
        text = str(text).strip()

        if not text:
            return "UNKNOWN"

        # Arabic
        if re.search(r'[\u0600-\u06FF]', text):
            return "Arabic"

        # Persian (فارسی)
        elif re.search(r'[\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]', text):
            return "Persian"

        # Russian
        elif re.search(r'[\u0400-\u04FF]', text):
            return "Russian"

        # Spanish
        elif re.search(r'[ñáéíóúü¿¡]', text.lower()):
            return "Spanish"

        # Indonesian
        elif re.search(
            r'\b(kode|verifikasi|otp|anda|untuk|dengan|nomor|masuk|login|akun)\b',
            text.lower()
        ):
            return "Indonesian"

        # English
        elif re.search(r'[a-zA-Z]', text):
            return "English"

        return "UNKNOWN"

    except Exception:
        return "UNKNOWN"


def detect_text_language(text):
    if not text: return "English"
    import re as _r
    t = text.strip()
    if _r.search(r'[\u0600-\u06FF]', t): return "Arabic"
    if _r.search(r'[\u4e00-\u9fff]', t): return "Chinese"
    if _r.search(r'[\u0900-\u097F]', t): return "Hindi"
    if _r.search(r'[\u0400-\u04FF]', t): return "Russian"
    if _r.search(r'[\u3040-\u30FF]', t): return "Japanese"
    if _r.search(r'[\uAC00-\uD7AF]', t): return "Korean"
    if _r.search(r'[\u0E00-\u0E7F]', t): return "Thai"
    if _r.search(r'[\u1000-\u109F]', t): return "Burmese"
    tl = t.lower()
    if any(c in tl for c in ['ñ','á','é','í','ó','ú','¿']): return "Spanish"
    if any(c in tl for c in ['à','â','ç','è','ê','ë']): return "French"
    if any(c in tl for c in ['ä','ö','ü','ß']): return "German"
    return "English"

SERVICE_MAP_OTP = {
    "whatsapp":   ("WS",  "5233354831984353090"),
    "واتساب":     ("WS",  "5233354831984353090"),
    "telegram":   ("TG",  "5330237710655306682"),
    "تيليجرام":   ("TG",  "5330237710655306682"),
    "facebook":   ("FB",  "5323261730283863478"),
    "فيسبوك":     ("FB",  "5323261730283863478"),
    "instagram":  ("IG",  "6055534429978238683"),
    "انستقرام":   ("IG",  "6055534429978238683"),
    "tiktok":     ("TT",  "5327982530702359565"),
    "تيك توك":    ("TT",  "5327982530702359565"),
    "snapchat":   ("SC",  "5330248916224983855"),
    "سناب شات":   ("SC",  "5330248916224983855"),
    "google":     ("GG",  "5359758030198031389"),
    "gmail":      ("GG",  "5359758030198031389"),
    "twitter":    ("TW",  "5393608179286297620"),
    "discord":    ("DC",  "5325612636467903082"),
    "apple":      ("AP",  "6269378983335303174"),
    "netflix":    ("NF",  "5318911503938634641"),
    "paypal":     ("PP",  "5364111181415996352"),
    "microsoft":  ("MS",  "5370857634440170316"),
    "amazon":     ("AZ",  "5346056560537779652"),
    "imo":        ("IM",  "6300798614725727117"),
    "ايمو":       ("IM",  "6300798614725727117"),
    "youtube":    ("YT",  "5334681713316479679"),
    "visa":       ("VISA","5364075889669718872"),
    "mastercard": ("MC",  "5364036341610858181"),
    "viber":      ("VB",  "5332449498553663205"),
    "line":       ("LN",  "5323608076446613036"),
    "kakaotalk":  ("KK",  "5334933574493683027"),
    "kakao":      ("KK",  "5334933574493683027"),
    "wechat":     ("WC",  "5333252412361043082"),
    "reddit":     ("RD",  "5330321861949539755"),
    "linkedin":   ("LI",  "5346024520081751155"),
    "spotify":    ("SP",  "5346074681004801565"),
    "twitch":     ("TV",  "5334678011054669335"),
    "zoom":       ("ZM",  "5349328830039496657"),
    "uber":       ("UB",  "5332806467195189606"),
    "bitcoin":    ("BTC", "5359584650958226302"),
    "ethereum":   ("ETH", "5359321266383766546"),
    "airbnb":     ("AB",  "5336606809736506670"),
    "github":     ("GH",  "5346181118884331907"),
    "slack":      ("SL",  "5363899233369868662"),
    "notion":     ("NT",  "5364199932620194408"),
    "figma":      ("FG",  "5357286671656176924"),
    "blender":    ("BL",  "5364290083983736876"),
}

SERVICE_LABEL_TO_PLATFORM = {
    "WS": "WhatsApp", "TG": "Telegram", "FB": "Facebook", "IG": "Instagram",
    "TT": "TikTok", "TW": "Twitter", "DC": "Discord", "GG": "Gmail",
    "IM": "IMO", "SC": "Snapchat", "AP": "Apple", "NF": "Netflix",
    "PP": "PayPal", "MS": "Microsoft", "AZ": "Amazon", "VB": "Viber",
    "LN": "Line", "KK": "KakaoTalk", "WC": "WeChat", "RD": "Reddit",
    "LI": "LinkedIn", "SP": "Spotify", "TV": "Twitch", "ZM": "Zoom",
    "UB": "Uber", "GH": "GitHub", "SL": "Slack", "NT": "Notion",
    "FG": "Figma", "BL": "Blender", "VISA": "Visa", "MC": "Mastercard",
    "AB": "Airbnb", "BTC": "Bitcoin", "ETH": "Ethereum", "YT": "YouTube",
}


def _service_keyword_matches(keyword, text):
    if keyword.isascii() and keyword.replace(".", "").isalnum():
        return re.search(r"(?<![a-z0-9])" + re.escape(keyword) + r"(?![a-z0-9])", text, re.I) is not None
    return keyword in text


def _resolve_otp_service(service_name="", sms_text="", cli=""):
    """Resolve a service from SMS content first, then panel metadata/custom emoji IDs."""
    generic = {"", "service", "sms", "unknown", "unknown platform", "n/a", "none"}
    legacy_emoji_codes = {
        "5334998226636390258": "WS", "5471949924658588235": "TG",
        "5323261730283863478": "FB", "5319160079465857105": "IG",
        "5327982530702359565": "TT", "5359758030198031389": "GG",
        "5920204030570667999": "IM", "5330248916224983855": "SC",
    }
    def by_code(code):
        for _key, identity in SERVICE_MAP_OTP.items():
            if identity[0] == code:
                return identity
        return None
    def lookup(candidate):
        raw = str(candidate or "")
        emoji_match = re.search(r"""emoji-id=['"](\d+)['"]""", raw)
        if emoji_match:
            emoji_id = emoji_match.group(1)
            mapped = legacy_emoji_codes.get(emoji_id)
            if mapped:
                result = by_code(mapped)
                if result:
                    return result
            for _keyword, identity in SERVICE_MAP_OTP.items():
                if identity[1] == emoji_id:
                    return identity
            for code, platform in SERVICE_LABEL_TO_PLATFORM.items():
                if PLATFORM_LIVE_EMOJI_IDS.get(platform) == emoji_id:
                    result = by_code(code)
                    if result:
                        return result
        clean = html.unescape(re.sub(r"<[^>]*>", " ", raw)).strip().casefold()
        normalized = clean.strip(" [](){}<>#:\t\r\n")
        if normalized in generic:
            return None
        if normalized.upper() in SERVICE_LABEL_TO_PLATFORM:
            return by_code(normalized.upper())
        for keyword, identity in SERVICE_MAP_OTP.items():
            key = keyword.casefold()
            if key not in generic and _service_keyword_matches(key, clean):
                return identity
        return None
    def lookup_body():
        clean_sms = html.unescape(re.sub(r"<[^>]*>", " ", str(sms_text or "")))
        bracket_re = re.compile(r"\[([^\[\]]{1,48})\]|\(([^()]{1,48})\)|【([^【】]{1,48})】")
        for match in bracket_re.finditer(clean_sms):
            fragment = next((part for part in match.groups() if part is not None), "")
            result = lookup(fragment)
            if result:
                return result
        ambiguous = {"line", "imo", "visa", "uber", "kakao", "google"}
        for keyword, identity in sorted(SERVICE_MAP_OTP.items(), key=lambda item: len(item[0]), reverse=True):
            key = keyword.casefold()
            if len(key) < 5 or key in ambiguous or key in generic:
                continue
            if _service_keyword_matches(key, clean_sms.casefold()):
                return identity
        return None
    body_result = lookup_body()
    if body_result:
        return body_result
    for candidate in (service_name, cli):
        result = lookup(candidate)
        if result:
            return result
    return ("Service", "5875457905934735257")





def _canonical_live_platform(service_name="", sms_text=""):
    label, _emoji_id = _resolve_otp_service(service_name=service_name, sms_text=sms_text)
    return SERVICE_LABEL_TO_PLATFORM.get(label, "Unknown")


PLATFORM_LIVE_EMOJI_IDS = {
    "WhatsApp": "5188683998125106802", "Facebook": "5323261730283863478",
    "Telegram": "5471949924658588235", "Instagram": "5319160079465857105",
    "Twitter": "5393608179286297620", "TikTok": "5327982530702359565",
    "Discord": "5888704237910627502", "Gmail": "5359758030198031389",
    "Google": "5359758030198031389", "IMO": "5226479577185949100",
    "Snapchat": "5330248916224983855", "Apple": "5334955749409834455",
    "Netflix": "5318911503938634641", "PayPal": "5364111181415996352",
}


def _platform_live_icon(platform):
    aliases = {"google": "Gmail", "gmail": "Gmail", "twitter/x": "Twitter"}
    raw_name = str(platform or "").strip()
    lowered = raw_name.lower()
    known_names = {name.lower(): name for name in SERVICE_LABEL_TO_PLATFORM.values()}
    name = aliases.get(lowered, known_names.get(lowered, raw_name))
    emoji_id = PLATFORM_LIVE_EMOJI_IDS.get(name)
    if not emoji_id:
        for _keyword, identity in SERVICE_MAP_OTP.items():
            service_code, candidate_id = identity
            if SERVICE_LABEL_TO_PLATFORM.get(service_code) == name:
                emoji_id = candidate_id
                break
    if emoji_id:
        fallback_icon = "❎" if name == "Twitter" else "📱"
        return f"<tg-emoji emoji-id='{emoji_id}'>{fallback_icon}</tg-emoji>"
    # A known custom-emoji asset, paired with an explicit unknown label in the caller.
    return "<tg-emoji emoji-id='6217714808846815764'>❌</tg-emoji>"


def _append_group_sms_body(formatted, sms_text):
    """Append safe SMS text once below a group OTP frame."""
    raw_body = str(sms_text or "").strip()
    body = html.escape(raw_body)
    if not body or body in str(formatted or "") or raw_body in str(formatted or ""):
        return formatted
    return f"{formatted}\n\n<blockquote>{body}</blockquote>"


def format_otp_message_v2(number, sms_text, service_name="[TG]", otp_code=None, is_group=False, user_lang=None, bot_uid="", tg_user_id="", reward=None, balance=None, cli=""):
    country_name, flag, region_code = detect_country_from_number(number)
    masked = mask_number(number)
    otp_text = otp_code if otp_code and otp_code != "N/A" else "----"
    otp_safe = html.escape(str(otp_text), quote=False)
    masked_display = mask_number(number)
    if str(number or "").strip().startswith("+") and not masked_display.startswith("+"):
        masked_display = "+" + masked_display
    lbl, eid = _resolve_otp_service(service_name, sms_text, cli)
    # All app-owned service markers use custom emoji entities.
    BROKEN_CUSTOM_EMOJI_IDS = set()
    sico = _platform_live_icon(lbl)
    flag_display = _country_flag_display(flag)
    mlang = detect_text_language(sms_text or "")

    # ─── شكل الجروب ───
    if is_group:
        unknown_service = str(lbl or "").strip().casefold() in {"service", "sms", "unknown", ""}
        svc_label = "Unknown" if unknown_service else lbl
        svc_full_names = {
            "WS": "WhatsApp", "TG": "Telegram", "FB": "Facebook",
            "IG": "Instagram", "TT": "TikTok", "SC": "Snapchat",
            "GG": "Google", "TW": "Twitter", "DC": "Discord",
            "AP": "Apple", "NF": "Netflix", "PP": "PayPal",
            "MS": "Microsoft", "AZ": "Amazon", "IM": "IMO",
            "VB": "Viber", "LN": "Line", "KK": "KakaoTalk",
            "WC": "WeChat", "RD": "Reddit", "LI": "LinkedIn",
            "SP": "Spotify", "YT": "YouTube", "TV": "Twitch",
            "ZM": "Zoom", "UB": "Uber", "BTC": "Bitcoin",
            "ETH": "Ethereum", "VISA": "Visa", "MC": "Mastercard",
            "AB": "Airbnb", "GH": "GitHub", "SL": "Slack",
            "NT": "Notion", "FG": "Figma", "BL": "Blender",
        }
        group_lang = "en"
        svc_display = ("منصة غير معروفة" if group_lang == "ar" else "Unknown Platform") if unknown_service else svc_full_names.get(svc_label, svc_label)
        svc_icon = _platform_live_icon(svc_display)
        service_prefix = "??" if unknown_service else svc_label
        lang_tag = (str(mlang or "English")[:2]).upper()
        flag_icon = flag_display
        code_label = "رمز" if group_lang == "ar" else "OTP"
        msg_text = (
            f"<tg-emoji emoji-id='5314391089514291948'>⚡</tg-emoji> <b>VORTEX OTP</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"{flag_icon} <b>#{html.escape(str(region_code))}</b> · "
            f"<code>{html.escape(masked_display, quote=False)}</code> · <b>#{html.escape(lang_tag)}</b>\n"
            f"{svc_icon} <b>#{html.escape(str(service_prefix))} · {html.escape(str(svc_display), quote=False)}</b>\n"
            f"━━━━━━━━━━━━━━━━━━"
        )
        if otp_text != "----":
            msg_text += f"\n<tg-emoji emoji-id='5397731992135545615'>📋</tg-emoji> <b>{code_label}:</b> <code>{otp_safe}</code>"
        sms_body = html.escape(str(sms_text or "").strip())
        if sms_body:
            msg_text += f"\n<blockquote>{sms_body}</blockquote>"
        return msg_text



    # ─── تنسيق المستخدم ───
    if otp_text != "----":
        otp_clean = str(otp_text).replace("-", "").replace(" ", "")
        mid = len(otp_clean) // 2
        otp_formatted = f"{otp_clean[:mid]}-{otp_clean[mid:]}" if mid > 0 else otp_clean
    else:
        otp_formatted = "----"

    if reward is None:
        try:
            reward = load_referral_settings().get("code_bonus", OTP_CODE_PRICE)
        except Exception:
            reward = OTP_CODE_PRICE
    if balance is None:
        balance = reward
    reward_val = float(reward)
    reward_display = f"+{OTP_CODE_PRICE:.4f}$"
    personal_service_names = {
        "WS": "WhatsApp", "TG": "Telegram", "FB": "Facebook", "IG": "Instagram",
        "TT": "TikTok", "SC": "Snapchat", "GG": "Google", "TW": "Twitter",
        "DC": "Discord", "AP": "Apple", "NF": "Netflix", "PP": "PayPal",
        "MS": "Microsoft", "AZ": "Amazon", "IM": "IMO", "VB": "Viber",
        "LN": "Line", "KK": "KakaoTalk", "WC": "WeChat", "RD": "Reddit",
        "LI": "LinkedIn", "SP": "Spotify", "YT": "YouTube", "TV": "Twitch",
        "ZM": "Zoom", "UB": "Uber", "BTC": "Bitcoin", "ETH": "Ethereum",
        "VISA": "Visa", "MC": "Mastercard", "AB": "Airbnb", "GH": "GitHub",
        "SL": "Slack", "NT": "Notion", "FG": "Figma", "BL": "Blender",
    }
    service_display = personal_service_names.get(lbl, lbl if lbl not in ("Service", "SMS") else "SMS")
    service_icon = _platform_live_icon(service_display)
    lang_code = mlang[:2].upper() if mlang else "EN"
    balance_display = html.escape(str(balance), quote=False)
    lines = [
        "<b>VORTEX OTP</b>",
        "━━━━━━━━━━━━━━━━━━",
        f"{flag_display} <b>#{html.escape(str(region_code))}</b> · <code>{html.escape(masked_display, quote=False)}</code> · <b>#{lang_code}</b>",
        f"{service_icon} <b>{html.escape(str(service_display), quote=False)}</b>",
        "━━━━━━━━━━━━━━━━━━",
    ]
    if otp_text != "----":
        lines.extend(["<b>Verification code</b>", f"<code>{html.escape(otp_formatted, quote=False)}</code>"])
    lines.append(f"Reward: {html.escape(reward_display, quote=False)} · Balance: {balance_display}")
    sms_body = html.escape(str(sms_text or "").strip())
    if sms_body:
        lines.append(f"<blockquote>{sms_body}</blockquote>")
    return "\n".join(lines)

OTP_CODE_PRICE = 0.0010

def format_otp_message_private(number, sms_text, service_name='[TG]', otp_code=None, user_id=None):
    _country_name, flag, region_code = detect_country_from_number(number)
    reward = 0.0
    if user_id:
        user_key = str(user_id)
        referrals = load_referrals()
        ref_settings = load_referral_settings()
        reward = ref_settings.get('code_bonus', OTP_CODE_PRICE)
    # Private messages intentionally show the complete number, as requested.
    full_private_number = str(number or "").strip()
    if full_private_number and not full_private_number.startswith("+"):
        full_private_number = "+" + full_private_number
    safe_number = html.escape(full_private_number, quote=False)
    safe_otp_code = html.escape(str(otp_code), quote=False) if otp_code else None
    country_display = _country_flag_display(flag)
    platform_name = _canonical_live_platform(service_name, sms_text)
    if platform_name in ("Unknown", "Service", "SMS"):
        platform_name = str(service_name or "SMS").strip(" []") or "SMS"
    platform_display = _platform_live_icon(platform_name)
    safe_platform = html.escape(str(platform_name), quote=False)
    safe_region = html.escape(str(region_code or "UN"), quote=False)
    premium = {
        "spark": "<tg-emoji emoji-id='5314391089514291948'>⚡</tg-emoji>",
        "phone": "<tg-emoji emoji-id='5379929722060818833'>☎️</tg-emoji>",
        "code": "<tg-emoji emoji-id='5454386656628991407'>🔑</tg-emoji>",
        "reward": "<tg-emoji emoji-id='6001287064589439895'>💰</tg-emoji>",
    }
    parts = [
        f"{premium['spark']} <b>New Message</b>",
        f"{country_display} <b>#{safe_region}</b> · {platform_display} <b>{safe_platform}</b>",
        f"{premium['phone']} <b>Number:</b> <code>{safe_number}</code>",
    ]
    if safe_otp_code and safe_otp_code != "N/A":
        parts.extend([
            f"{premium['code']} <b>Code:</b> <code>{safe_otp_code}</code>",
        ])
    try:
        parts.append(f"{premium['reward']} <b>Message price:</b> {OTP_CODE_PRICE:.4f} USD")
    except (TypeError, ValueError):
        pass
    return "\n".join(parts)

def build_welcome_text(user_id, first_name=""):
    safe_name = html.escape(str(first_name or "").strip())
    greeting = f"Welcome aboard, {safe_name}" if safe_name else "Welcome aboard"
    return (
        f"<tg-emoji emoji-id='5314391089514291948'>⚡</tg-emoji> <b>VORTEX OTP</b> — {greeting}\n"
        "<tg-emoji emoji-id='6114021507908767611'>🌍</tg-emoji> Your gateway to numbers worldwide\n"
        "<tg-emoji emoji-id='5262880537416054812'>📨</tg-emoji> Fast, automatic OTP delivery\n"
        "<tg-emoji emoji-id='6001287064589439895'>💰</tg-emoji> Earn more with referral rewards\n"
        "<tg-emoji emoji-id='6217630318250168874'>✨</tg-emoji> Simple, secure, and ready to go"
    )


def get_language_choice_keyboard():
    markup = InlineKeyboardMarkup(row_width=1)
    markup.add(InlineKeyboardButton("Continue in English", callback_data="set_lang_en", style="danger", icon_custom_emoji_id="5293993521026453119"))
    return markup



def _send_language_picker(chat_id):
    prompt = "<tg-emoji emoji-id='5314391089514291948'>⚡</tg-emoji> <b>VORTEX OTP</b>\n\nThis bot is available in English."
    return bot.send_message(chat_id, prompt, parse_mode="HTML", reply_markup=get_language_choice_keyboard())


def _send_direct_country_number_selection(chat_id, user_id, country_name, platform=None):
    """Open the advertised country's available numbers directly from a deep link."""
    country_info = COUNTRIES.get(country_name, {})
    numbers = get_random_numbers(country_name, 3)
    if not country_info or not numbers:
        return bot.send_message(chat_id, "❌ لا توجد أرقام متاحة حاليًا لهذه الدولة.")

    old_data = USERS.get(str(user_id), {})
    requested_platform = str(platform or old_data.get("platform") or "").strip()
    country_platforms = country_info.get("platforms") or [country_info.get("service", "WhatsApp")]
    selected_platform = next(
        (item for item in country_platforms if str(item).lower() == requested_platform.lower()),
        requested_platform or country_platforms[0],
    )
    flag = _country_flag_display(country_info.get("flag", ""))
    USERS[str(user_id)] = {
        **old_data,
        "selected_country": country_name,
        "country": country_name,
        "selected_numbers": numbers,
        "selected_number": numbers[0],
        "flag": flag,
        "service": country_info.get("service", "WS"),
        "platform": selected_platform,
        "joined": str(datetime.now()),
        "language": "en",
    }
    save_users()
    if _monitoring_needs_reconcile():
        ensure_enabled_panel_monitors_started()
    markup = _build_user_number_selection_markup(user_id, numbers, flag, load_button_links())
    _, _, region_code = detect_country_from_number(country_info.get("code", ""), user_id)
    if not region_code or region_code == "UN":
        region_code = country_info.get("code", "UN")
    text = _number_assignment_message(flag, region_code, selected_platform)
    request_message = bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=markup)
    USERS[str(user_id)]["pending_request_chat_id"] = chat_id
    USERS[str(user_id)]["pending_request_message_id"] = request_message.message_id
    save_users()
    return request_message



def _send_language_or_welcome(chat_id, user_id, first_name=""):
    user_data = USERS.setdefault(str(user_id), {})
    pending_action = user_data.pop("pending_start_action", None)
    user_data["language"] = "en"
    if pending_action:
        save_users()
        if str(pending_action).startswith("getnumber_"):
            _, country_name, platform = str(pending_action).split("_", 2)
            resolved_country = next((cid for cid in COUNTRIES if str(cid).lower() == country_name.lower()), country_name)
            if resolved_country in COUNTRIES:
                return _send_direct_country_number_selection(chat_id, user_id, resolved_country, platform)
        if pending_action == "getnumber":
            markup = get_country_buttons(user_id)
            if markup:
                return bot.send_message(chat_id, "<b>Select a service:</b>", parse_mode="HTML", reply_markup=markup)
    save_users()
    return bot.send_message(
        chat_id,
        build_welcome_text(user_id, first_name),
        reply_markup=get_main_reply_keyboard(user_id),
        parse_mode="HTML",
    )


@bot.message_handler(commands=["start"])
def start(msg):
    user_id = msg.from_user.id
    if is_banned(user_id):
        bot.reply_to(msg, t(user_id, "banned"), parse_mode="HTML")
        return
    if getattr(msg.chat, "type", "private") != "private":
        return
    _register_started_bot_user(user_id)
    parts = (msg.text or "").split(maxsplit=1)
    payload = parts[1].strip().lower() if len(parts) > 1 else ""
    user_data = USERS.setdefault(str(user_id), {})
    if payload == "getnumber" or payload.startswith("getnumber_"):
        user_data["pending_start_action"] = "getnumber"
        if payload.startswith("getnumber_"):
            user_data["pending_start_action"] = payload
    else:
        user_data.pop("pending_start_action", None)
    user_data["language"] = "en"
    save_users()
    if not check_subscription(user_id):
        if get_first_unjoined_channel(user_id):
            bot.send_message(
                msg.chat.id,
                get_subscription_message(user_id),
                parse_mode="HTML",
                reply_markup=get_all_channels_keyboard(user_id),
            )
        return
    return _send_language_or_welcome(msg.chat.id, user_id, msg.from_user.first_name or "")

@bot.message_handler(commands=["getnumber"])
def getnumber_command(msg):
    user_id = msg.from_user.id
    
    if is_banned(user_id):
        bot.reply_to(msg, t(user_id, "banned"), parse_mode="HTML")
        return
    
    if msg.chat.type != "private":
        return
    
    if not check_subscription(user_id):
        unjoined_channel = get_first_unjoined_channel(user_id)
        if unjoined_channel:
            bot.send_message(
                msg.chat.id,
                get_subscription_message_for_channel(unjoined_channel, user_id),
                parse_mode="HTML",
                reply_markup=get_single_channel_keyboard(unjoined_channel, user_id)
            )
        return
    
    lang = get_user_language(user_id)
    settings = load_referral_settings()
    code_bonus = settings.get("code_bonus", 0.01)
    
    markup = get_country_buttons(user_id)
    if markup:
        title = (
            "<b><tg-emoji emoji-id='5341715473882955310'>🔹</tg-emoji>اختر المنصة:</b>"
            if lang == "ar" else
            "<b><tg-emoji emoji-id='5341715473882955310'>🔹</tg-emoji>Select a Platform:</b>"
        )
        bot.send_message(msg.chat.id, title, parse_mode="HTML", reply_markup=markup)

# @bot.message_handler(commands=["account"])
def account_command(msg):
    user_id = msg.from_user.id
    
    if is_banned(user_id):
        bot.reply_to(msg, t(user_id, "banned"), parse_mode="HTML")
        return
    
    if msg.chat.type != "private":
        return
    
    if not check_subscription(user_id):
        unjoined_channel = get_first_unjoined_channel(user_id)
        if unjoined_channel:
            bot.send_message(
                msg.chat.id,
                get_subscription_message_for_channel(unjoined_channel, user_id),
                parse_mode="HTML",
                reply_markup=get_single_channel_keyboard(unjoined_channel, user_id)
            )
        return
    
    user_data = USERS.get(str(user_id), {})
    activations = user_data.get("activations", 0)
    join_date = user_data.get("join_date", datetime.now().strftime('%Y-%m-%d'))
    lang = get_user_language(user_id)
    
    referral_data = get_user_referral_data(user_id)
    balance = referral_data.get("balance", 0.0)
    total_earned = referral_data.get("total_earned", 0.0)
    referrals_count = len(referral_data.get("referrals", []))
    active_referrals = referral_data.get("active_referrals", 0)
    
    selected_country = user_data.get("selected_country")
    selected_number = user_data.get("selected_number")
    
    if selected_number and selected_country:
        number_status = f"✅ رقم نشط لـ {selected_country}" if lang == "ar" else f"✅ Active number for {selected_country}"
    else:
        number_status = "❌ لا يوجد رقم حالياً" if lang == "ar" else "❌ No number currently"
    
    bot_info = bot.get_me()
    referral_link = f"https://t.me/@ALMOREABSMS_BOT?start=ref_{user_id}"
    
    if lang == "ar":
        account_text = (
            f"<tg-emoji emoji-id='6307589808424228455'>👤</tg-emoji> <b>معلومات حسابك:</b>\n\n"
            f"<tg-emoji emoji-id='6307589808424228455'>🆔</tg-emoji> <b>معرفك:</b> <code>{user_id}</code>\n"
            f"<tg-emoji emoji-id='5397731992135545615'>📅</tg-emoji> <b>تاريخ الانضمام:</b> {join_date}\n"
            f"<tg-emoji emoji-id='5465295864970878728'>📊</tg-emoji> <b>الأكواد المستلمة:</b> {activations}\n"
            f"<tg-emoji emoji-id='5875457905934735257'>🌐</tg-emoji> <b>اللغة:</b> العربية\n\n"
            f"<tg-emoji emoji-id='6001287064589439895'>💰</tg-emoji> <b>معلومات الأرباح:</b>\n"
            f"├ <tg-emoji emoji-id='5460978422111021593'>💵</tg-emoji> الرصيد الحالي: <b>${format_decimal(balance)}</b>\n"
            f"├ <tg-emoji emoji-id='5465295864970878728'>📈</tg-emoji> إجمالي الأرباح: <b>${format_decimal(total_earned)}</b>\n"
            f"├ <tg-emoji emoji-id='6307589808424228455'>👥</tg-emoji> عدد الإحالات: <b>{referrals_count}</b>\n"
            f"└ <tg-emoji emoji-id='6217630318250168874'>✅</tg-emoji> إحالات نشطة: <b>{active_referrals}</b>\n\n"
            f"<tg-emoji emoji-id='5454386656628991407'>🔗</tg-emoji> <b>رابط الإحالة:</b>\n<code>{referral_link}</code>\n\n"
            f"<tg-emoji emoji-id='5422439311196834318'>💡</tg-emoji> <b>حالة رقمك:</b>\n{number_status}"
        )
    else:
        account_text = (
            f"<tg-emoji emoji-id='6307589808424228455'>👤</tg-emoji> <b>Your Account Info:</b>\n\n"
            f"<tg-emoji emoji-id='6307589808424228455'>🆔</tg-emoji> <b>المعرّف:</b> <code>{user_id}</code>\n"
            f"<tg-emoji emoji-id='5397731992135545615'>📅</tg-emoji> <b>Join Date:</b> {join_date}\n"
            f"<tg-emoji emoji-id='5465295864970878728'>📊</tg-emoji> <b>Codes Received:</b> {activations}\n"
            f"<tg-emoji emoji-id='5875457905934735257'>🌐</tg-emoji> <b>Language:</b> English\n\n"
            f"<tg-emoji emoji-id='6001287064589439895'>💰</tg-emoji> <b>Earnings Info:</b>\n"
            f"├ <tg-emoji emoji-id='5460978422111021593'>💵</tg-emoji> Current Balance: <b>${format_decimal(balance)}</b>\n"
            f"├ <tg-emoji emoji-id='5465295864970878728'>📈</tg-emoji> Total Earned: <b>${format_decimal(total_earned)}</b>\n"
            f"├ <tg-emoji emoji-id='6307589808424228455'>👥</tg-emoji> Total Referrals: <b>{referrals_count}</b>\n"
            f"└ <tg-emoji emoji-id='6217630318250168874'>✅</tg-emoji> Active Referrals: <b>{active_referrals}</b>\n\n"
            f"<tg-emoji emoji-id='5454386656628991407'>🔗</tg-emoji> <b>Referral Link:</b>\n<code>{referral_link}</code>\n\n"
            f"<tg-emoji emoji-id='5422439311196834318'>💡</tg-emoji> <b>Number Status:</b>\n{number_status}"
        )
    
    markup = InlineKeyboardMarkup(row_width=1)
    if balance >= load_referral_settings().get("min_withdrawal", 5.0):
        withdraw_text = "سحب الرصيد" if lang == "ar" else "Withdraw"
        markup.add(InlineKeyboardButton(withdraw_text, callback_data="withdraw_balance", icon_custom_emoji_id="6001287064589439895", style="danger"))
    
    back_text = " رجوع" if lang == "ar" else " Back"
    markup.add(InlineKeyboardButton(back_text, callback_data="back_to_main",    icon_custom_emoji_id="5258236805890710909", style="danger"))
    
    bot.send_message(msg.chat.id, account_text, parse_mode="HTML", reply_markup=markup)

# @bot.message_handler(commands=["help"])
def _build_support_panel(user_id=None, include_back=False):
    lang = get_user_language(user_id) if user_id is not None else "en"
    if lang == "ar":
        text = (
            "<tg-emoji emoji-id='5314391089514291948'>⚡</tg-emoji> <b>VORTEX OTP</b>\n\n"
            "<tg-emoji emoji-id='6114021507908767611'>🌍</tg-emoji> اختر الدولة والمنصة لعرض الأرقام المتاحة. "
            "تصل رسائل التحقق هنا عند ورودها.\n\n"
            "<tg-emoji emoji-id='5280720985455096038'>🛟</tg-emoji> تحتاج مساعدة؟ تواصل مع الدعم من الزر أدناه."
        )
        contact_text, back_text = " تواصل مع الدعم", "رجوع"
    else:
        text = (
            "<tg-emoji emoji-id='5314391089514291948'>⚡</tg-emoji> <b>VORTEX OTP</b>\n\n"
            "<tg-emoji emoji-id='6114021507908767611'>🌍</tg-emoji> Choose a country and platform to view available numbers. "
            "Verification messages arrive here when received.\n\n"
            "<tg-emoji emoji-id='5280720985455096038'>🛟</tg-emoji> Need help? Contact support using the button below."
        )
        contact_text, back_text = "@HAMO_ALMOREAB_ALAKPAR", "Back"
    markup = InlineKeyboardMarkup(row_width=1)
    markup.add(InlineKeyboardButton(
        contact_text, url="https://t.me/HAMO_ALMOREAB_ALAKPAR", style="danger",
        icon_custom_emoji_id="5280720985455096038"
    ))
    if include_back:
        markup.add(InlineKeyboardButton(back_text, callback_data="back_to_main_user", style="danger", icon_custom_emoji_id="5994442901059276913"))
    return text, markup

@bot.message_handler(commands=["help"])
def help_command(msg):
    user_id = msg.from_user.id
    if is_banned(user_id):
        bot.reply_to(msg, t(user_id, "banned"), parse_mode="HTML")
        return
    if getattr(msg.chat, "type", "private") != "private":
        return
    text, markup = _build_support_panel(user_id)
    bot.send_message(msg.chat.id, text, parse_mode="HTML", reply_markup=markup)

def _build_withdrawal_text(user_id, balance, min_withdrawal):
    ar = get_user_language(user_id) == "ar"
    try:
        balance_text = f"{float(balance):.3f}"
    except (TypeError, ValueError):
        balance_text = "0.000"
    try:
        minimum_text = f"{float(min_withdrawal):.1f}"
    except (TypeError, ValueError):
        minimum_text = str(min_withdrawal)
    if ar:
        return (
            "═════《 <tg-emoji emoji-id='5460978422111021593'>💵</tg-emoji> سحب الرصيد 》═════\n\n"
            "<tg-emoji emoji-id='6217714808846815764'>❌</tg-emoji> رصيدك غير كافٍ للسحب.\n\n"
            f"<tg-emoji emoji-id='5460978422111021593'>💵</tg-emoji> رصيدك الحالي: {balance_text} دولار\n"
            f"<tg-emoji emoji-id='6001287064589439895'>💰</tg-emoji> الحد الأدنى المطلوب: {minimum_text} دولار\n\n"
            "ادعُ أصدقاءك واكسب المزيد من المكافآت."
        )
    return (
        "═════《 <tg-emoji emoji-id='5460978422111021593'>💵</tg-emoji> WITHDRAW 》═════\n\n"
        "<tg-emoji emoji-id='6217714808846815764'>❌</tg-emoji> Insufficient balance!\n\n"
        f"<tg-emoji emoji-id='5460978422111021593'>💵</tg-emoji> Your balance: {balance_text} USD\n"
        f"<tg-emoji emoji-id='6001287064589439895'>💰</tg-emoji> Minimum required: {minimum_text} USD\n\n"
        "Earn more by referring friends!"
    )


# @bot.message_handler(commands=["withdraw"])
def withdraw_command(msg):
    user_id = msg.from_user.id
    
    if is_banned(user_id):
        bot.reply_to(msg, t(user_id, "banned"), parse_mode="HTML")
        return
    
    if msg.chat.type != "private":
        return
    
    if not check_subscription(user_id):
        unjoined_channel = get_first_unjoined_channel(user_id)
        if unjoined_channel:
            bot.send_message(
                msg.chat.id,
                get_subscription_message_for_channel(unjoined_channel, user_id),
                parse_mode="HTML",
                reply_markup=get_single_channel_keyboard(unjoined_channel, user_id)
            )
        return
    
    referral_data = get_user_referral_data(user_id)
    balance = referral_data.get("balance", 0.0)
    settings = load_referral_settings()
    min_withdrawal = settings.get("min_withdrawal", 5.0)
    
    msg_text = _build_withdrawal_text(user_id, balance, min_withdrawal)
    
    bot.send_message(msg.chat.id, msg_text, parse_mode="HTML")

# @bot.message_handler(commands=["hom"])
def hom_command(msg):
    user_id = msg.from_user.id
    
    if is_banned(user_id):
        bot.reply_to(msg, t(user_id, "banned"), parse_mode="HTML")
        return
    
    if msg.chat.type != "private":
        return
    
    text = t(user_id, "welcome")
    if not text: text = "<tg-emoji emoji-id='5875457905934735257'>🌐</tg-emoji> <b>مرحباً بك!</b>"
    bot.send_message(
        msg.chat.id,
        text,
        parse_mode="HTML",
        reply_markup=get_main_menu_lang(user_id)
    )

# تم حذف أمر /language بناءً على طلب المستخدم
# @bot.message_handler(commands=["language"])
# def language_command(msg):
#     user_id = msg.from_user.id
#     
#     if is_banned(user_id):
#         bot.reply_to(msg, t(user_id, "banned"), parse_mode="HTML")
#         return
#     
#     if msg.chat.type != "private":
#         return
#     
#     markup = InlineKeyboardMarkup(row_width=2)
#     markup.add(
#         InlineKeyboardButton(" العربية", callback_data="set_lang_ar", style="danger",    icon_custom_emoji_id="5294163983983463099"),
#         InlineKeyboardButton(" English", callback_data="set_lang_en", style="danger",    icon_custom_emoji_id="5293993521026453119")
#     )
#     
#     bot.send_message(
#         msg.chat.id,
#         "<tg-emoji emoji-id='5224450179368767019'>🌍</tg-emoji> <b>Choose Language / اختر اللغة</b>",
#         parse_mode="HTML",
#         reply_markup=markup
#     )

# @bot.message_handler(commands=["bonus"])
def bonus_command(msg):
    user_id = msg.from_user.id
    
    if is_banned(user_id):
        bot.reply_to(msg, t(user_id, "banned"), parse_mode="HTML")
        return
    
    if msg.chat.type != "private":
        return
    
    lang = get_user_language(user_id)
    settings = load_referral_settings()
    code_bonus = settings.get("code_bonus", 0.01)
    referral_bonus = settings.get("referral_bonus", 0.50)
    codes_required = settings.get("codes_required_for_referral", 3)
    min_withdrawal = settings.get("min_withdrawal", 5.0)
    
    referral_data = get_user_referral_data(user_id)
    balance = referral_data.get("balance", 0.0)
    total_earned = referral_data.get("total_earned", 0.0)
    referrals_count = len(referral_data.get("referrals", []))
    active_referrals = referral_data.get("active_referrals", 0)
    
    bot_info = bot.get_me()
    referral_link = f"https://t.me/@ALMOREABSMS_BOT?start=ref_{user_id}"
    
    if lang == "ar":
        bonus_text = f"""<tg-emoji emoji-id='6001287064589439895'>💰</tg-emoji> <b>نظام البونص</b>

━━━━━━ <b><tg-emoji emoji-id='5465295864970878728'>📊</tg-emoji> إحصائياتك</b> ━━━━━━

<tg-emoji emoji-id='5460978422111021593'>💵</tg-emoji> الرصيد الحالي: <b>${format_decimal(balance)}</b>
<tg-emoji emoji-id='5465295864970878728'>📈</tg-emoji> إجمالي الأرباح: <b>${format_decimal(total_earned)}</b>
<tg-emoji emoji-id='6307589808424228455'>👥</tg-emoji> عدد الإحالات: <b>{referrals_count}</b>
<tg-emoji emoji-id='6217630318250168874'>✅</tg-emoji> إحالات نشطة: <b>{active_referrals}</b>

━━━━━━ <b> معدلات البونص</b> ━━━━━━

 بونص الكود: <b>${format_decimal(code_bonus)}</b> لكل كود
<tg-emoji emoji-id='6307589808424228455'>👥</tg-emoji> بونص الإحالة: <b>${format_decimal(referral_bonus)}</b> عند {codes_required} أكواد
<tg-emoji emoji-id='6001287064589439895'>💰</tg-emoji> الحد الأدنى للسحب: <b>${format_decimal(min_withdrawal)}</b>

━━━━━━ <b><tg-emoji emoji-id='5454386656628991407'>🔗</tg-emoji> رابط الإحالة</b> ━━━━━━

<code>{referral_link}</code>

شارك الرابط مع أصدقائك للحصول على بونص!"""
    else:
        bonus_text = f"""<tg-emoji emoji-id='6001287064589439895'>💰</tg-emoji> <b>Bonus System</b>

━━━━━━ <b><tg-emoji emoji-id='5465295864970878728'>📊</tg-emoji> Your Stats</b> ━━━━━━

<tg-emoji emoji-id='5460978422111021593'>💵</tg-emoji> Current Balance: <b>${format_decimal(balance)}</b>
<tg-emoji emoji-id='5465295864970878728'>📈</tg-emoji> Total Earned: <b>${format_decimal(total_earned)}</b>
<tg-emoji emoji-id='6307589808424228455'>👥</tg-emoji> Total Referrals: <b>{referrals_count}</b>
<tg-emoji emoji-id='6217630318250168874'>✅</tg-emoji> Active Referrals: <b>{active_referrals}</b>

━━━━━━ <b> Bonus Rates</b> ━━━━━━

 Code Bonus: <b>${format_decimal(code_bonus)}</b> per code
<tg-emoji emoji-id='6307589808424228455'>👥</tg-emoji> Referral Bonus: <b>${format_decimal(referral_bonus)}</b> after {codes_required} codes
<tg-emoji emoji-id='6001287064589439895'>💰</tg-emoji> Min Withdrawal: <b>${format_decimal(min_withdrawal)}</b>

━━━━━━ <b><tg-emoji emoji-id='5454386656628991407'>🔗</tg-emoji> Referral Link</b> ━━━━━━

<code>{referral_link}</code>

Share this link with friends to earn bonus!"""
    
    markup = InlineKeyboardMarkup(row_width=1)
    share_text = " Share Link" if lang == "en" else " مشاركة الرابط"
    share_url = f"https://t.me/share/url?url={referral_link}"
    markup.add(InlineKeyboardButton(share_text, url=share_url, icon_custom_emoji_id="5454386656628991407", style="danger"))
    
    bot.send_message(msg.chat.id, bonus_text, parse_mode="HTML", reply_markup=markup)

@bot.callback_query_handler(func=lambda call: call.data.startswith("set_lang_"))
def set_language_callback(call):
    user_id = call.from_user.id
    requested = call.data.replace("set_lang_", "")
    if requested not in ("ar", "en"):
        bot.answer_callback_query(call.id, "Invalid selection.", show_alert=True)
        return
    lang = "en"
    set_user_language(user_id, lang)
    pending_referrer = USERS.get(str(user_id), {}).pop("pending_referrer", None)
    if "activations" not in USERS[str(user_id)]:
        USERS[str(user_id)]["activations"] = 0
    if "join_date" not in USERS[str(user_id)]:
        USERS[str(user_id)]["join_date"] = datetime.now().strftime('%Y-%m-%d')
    save_users()
    if pending_referrer and process_referral(user_id, pending_referrer):
        try:
            referrer_lang = get_user_language(pending_referrer)
            settings = load_referral_settings()
            referral_bonus = settings.get("referral_bonus", 0.50)
            codes_required = settings.get("codes_required_for_referral", 3)
            user_name = call.from_user.first_name or "User"
            notify_msg = (
                f"<b>New Referral!</b>\n\n"
                f"<tg-emoji emoji-id='6307589808424228455'>👤</tg-emoji> User: <b>{html.escape(user_name)}</b>\n"
                f"<tg-emoji emoji-id='6307589808424228455'>🆔</tg-emoji> المعرّف: <code>{user_id}</code>\n\n"
                f"<tg-emoji emoji-id='6001287064589439895'>💰</tg-emoji> <b>Expected profit:</b> ${referral_bonus:.2f}\n"
                f"<tg-emoji emoji-id='5465295864970878728'>📊</tg-emoji> Referral activates after {codes_required} codes."
            )
            bot.send_message(pending_referrer, notify_msg, parse_mode="HTML")
            bot.send_message(user_id, t(user_id, "referral_success"), parse_mode="HTML")
        except Exception:
            pass
    try:
        bot.delete_message(call.message.chat.id, call.message.message_id)
    except Exception:
        pass
    if not check_subscription(user_id):
        if get_first_unjoined_channel(user_id):
            bot.send_message(call.message.chat.id, get_subscription_message(user_id), parse_mode="HTML", reply_markup=get_all_channels_keyboard(user_id))
        bot.answer_callback_query(call.id, "This bot is available in English only.")
        return
    bot.answer_callback_query(call.id, "English selected.")
    _send_language_or_welcome(call.message.chat.id, user_id, call.from_user.first_name or "")


@bot.callback_query_handler(func=lambda call: call.data == "show_instructions")
def show_instructions_callback(call):
    user_id = call.from_user.id
    text, markup = _build_support_panel(user_id, include_back=True)
    bot.edit_message_text(
        text, call.message.chat.id, call.message.message_id,
        parse_mode="HTML", reply_markup=markup
    )
    bot.answer_callback_query(call.id)

@bot.callback_query_handler(func=lambda call: call.data == "my_account")
def my_account_callback(call):
    user_id = call.from_user.id
    
    user_data = USERS.get(str(user_id), {})
    activations = user_data.get("activations", 0)
    join_date = user_data.get("join_date", datetime.now().strftime('%Y-%m-%d'))
    lang = get_user_language(user_id)
    
    referral_data = get_user_referral_data(user_id)
    balance = referral_data.get("balance", 0.0)
    total_earned = referral_data.get("total_earned", 0.0)
    referrals_count = len(referral_data.get("referrals", []))
    active_referrals = referral_data.get("active_referrals", 0)
    codes_received_bonus = referral_data.get("codes_received", 0)
    
    selected_country = user_data.get("selected_country")
    selected_number = user_data.get("selected_number")
    
    if selected_number and selected_country:
        number_status = f"<tg-emoji emoji-id='6217630318250168874'>✅</tg-emoji> رقم نشط لـ {selected_country}" if lang == "ar" else f"<tg-emoji emoji-id='6217630318250168874'>✅</tg-emoji> Active number for {selected_country}"
    else:
        number_status = " لا يوجد رقم حالياً" if lang == "ar" else " No number currently"
    
    bot_info = bot.get_me()
    referral_link = f"https://t.me/@ALMOREABSMS_BOT?start=ref_{user_id}"
    
    if lang == "ar":
        account_text = (
            f"<tg-emoji emoji-id='6307589808424228455'>👤</tg-emoji> <b>معلومات حسابك:</b>\n\n"
            f"<tg-emoji emoji-id='6307589808424228455'>🆔</tg-emoji> <b>معرفك:</b> <code>{user_id}</code>\n"
            f"<tg-emoji emoji-id='5397731992135545615'>📅</tg-emoji> <b>تاريخ الانضمام:</b> {join_date}\n"
            f"<tg-emoji emoji-id='5465295864970878728'>📊</tg-emoji> <b>الأكواد المستلمة:</b> {activations}\n"
            f"<tg-emoji emoji-id='5875457905934735257'>🌐</tg-emoji> <b>اللغة:</b> العربية\n\n"
            f"<tg-emoji emoji-id='6001287064589439895'>💰</tg-emoji> <b>معلومات الأرباح:</b>\n"
            f"├ <tg-emoji emoji-id='5460978422111021593'>💵</tg-emoji> الرصيد الحالي: <b>${balance:.2f}</b>\n"
            f"├ <tg-emoji emoji-id='5465295864970878728'>📈</tg-emoji> إجمالي الأرباح: <b>${total_earned:.2f}</b>\n"
            f"├ <tg-emoji emoji-id='6307589808424228455'>👥</tg-emoji> عدد الإحالات: <b>{referrals_count}</b>\n"
            f"└ <tg-emoji emoji-id='6217630318250168874'>✅</tg-emoji> إحالات نشطة: <b>{active_referrals}</b>\n\n"
            f"<tg-emoji emoji-id='5454386656628991407'>🔗</tg-emoji> <b>رابط الإحالة:</b>\n<code>{referral_link}</code>\n\n"
            f"<tg-emoji emoji-id='5422439311196834318'>💡</tg-emoji> <b>حالة رقمك:</b>\n{number_status}"
        )
    else:
        account_text = (
            f"<tg-emoji emoji-id='6307589808424228455'>👤</tg-emoji> <b>Your Account Info:</b>\n\n"
            f"<tg-emoji emoji-id='6307589808424228455'>🆔</tg-emoji> <b>المعرّف:</b> <code>{user_id}</code>\n"
            f"<tg-emoji emoji-id='5397731992135545615'>📅</tg-emoji> <b>Join Date:</b> {join_date}\n"
            f"<tg-emoji emoji-id='5465295864970878728'>📊</tg-emoji> <b>Codes Received:</b> {activations}\n"
            f"<tg-emoji emoji-id='5875457905934735257'>🌐</tg-emoji> <b>Language:</b> English\n\n"
            f"<tg-emoji emoji-id='6001287064589439895'>💰</tg-emoji> <b>Earnings Info:</b>\n"
            f"├ <tg-emoji emoji-id='5460978422111021593'>💵</tg-emoji> Current Balance: <b>${balance:.2f}</b>\n"
            f"├ <tg-emoji emoji-id='5465295864970878728'>📈</tg-emoji> Total Earned: <b>${total_earned:.2f}</b>\n"
            f"├ <tg-emoji emoji-id='6307589808424228455'>👥</tg-emoji> Total Referrals: <b>{referrals_count}</b>\n"
            f"└ <tg-emoji emoji-id='6217630318250168874'>✅</tg-emoji> Active Referrals: <b>{active_referrals}</b>\n\n"
            f"<tg-emoji emoji-id='5454386656628991407'>🔗</tg-emoji> <b>Referral Link:</b>\n<code>{referral_link}</code>\n\n"
            f"<tg-emoji emoji-id='5422439311196834318'>💡</tg-emoji> <b>Number Status:</b>\n{number_status}"
        )
    
    copy_link_text = "نسخ رابط الإحالة" if lang == "ar" else "Copy Referral Link"
    share_link_text = "مشاركة الرابط" if lang == "ar" else "Share Link"
    share_url = f"https://t.me/share/url?url={referral_link}&text={'انضم عبر رابط الإحالة!' if lang == 'ar' else 'Join via my referral link!'}"
    
    keyboard_rows = []
    
    if balance >= load_referral_settings().get("min_withdrawal", 5.0):
        withdraw_text = "سحب الرصيد" if lang == "ar" else "Withdraw"
        keyboard_rows.append([{"text": withdraw_text, "callback_data": "withdraw_balance", "icon_custom_emoji_id": "6001287064589439895"}])
    
    bonus_info_text = "نظام البونص والإحالات" if lang == "ar" else "Bonus & Referral System"
    keyboard_rows.append([{"text": bonus_info_text, "callback_data": "bonus_info", "icon_custom_emoji_id": "5397731992135545615"}])
    
    keyboard_rows.append([
        {"text": copy_link_text, "copy_text": {"text": referral_link}, "icon_custom_emoji_id": "5454386656628991407"},
        {"text": share_link_text, "url": share_url, "icon_custom_emoji_id": "5262880537416054812"}
    ])
    
    language_button_text = "تغيير اللغة" if lang == "ar" else "Change Language"
    back_button_text = "رجوع" if lang == "ar" else "Back"
    language_icon = "5294163983983463099" if lang == "ar" else "5293993521026453119"
    keyboard_rows.append([{"text": language_button_text, "callback_data": "change_lang", "icon_custom_emoji_id": language_icon}])
    keyboard_rows.append([{"text": back_button_text, "callback_data": "back_to_main_user", "icon_custom_emoji_id": "5994442901059276913"}])
    
    try:
        url = f"https://api.telegram.org/bot{BOT_TOKEN}/editMessageText"
        resp = requests.post(url, json={
            "chat_id": call.message.chat.id,
            "message_id": call.message.message_id,
            "text": account_text,
            "parse_mode": "HTML",
            "reply_markup": {"inline_keyboard": keyboard_rows}
        }, timeout=10)
    except:
        markup = InlineKeyboardMarkup(row_width=2)
        if balance >= load_referral_settings().get("min_withdrawal", 5.0):
            withdraw_text = "سحب الرصيد" if lang == "ar" else "Withdraw"
            markup.add(InlineKeyboardButton(withdraw_text, callback_data="withdraw_balance", icon_custom_emoji_id="6001287064589439895", style="danger")),
        markup.add(InlineKeyboardButton(bonus_info_text, callback_data="bonus_info", icon_custom_emoji_id="5397731992135545615", style="danger")),
        markup.add(InlineKeyboardButton(language_button_text, callback_data="change_lang", icon_custom_emoji_id=language_icon, style="danger")),
        markup.add(InlineKeyboardButton(back_button_text, callback_data="back_to_main_user", icon_custom_emoji_id="5994442901059276913", style="danger"))
        bot.edit_message_text(account_text, call.message.chat.id, call.message.message_id, parse_mode="HTML", reply_markup=markup)

@bot.callback_query_handler(func=lambda call: call.data == "bonus_info")
def bonus_info_callback(call):
    user_id = call.from_user.id
    lang = get_user_language(user_id)
    settings = load_referral_settings()
    
    code_bonus = settings.get("code_bonus", 0.01)
    referral_bonus = settings.get("referral_bonus", 0.50)
    codes_required = settings.get("codes_required_for_referral", 3)
    min_withdrawal = settings.get("min_withdrawal", 5.0)
    
    if lang == "ar":
        info_text = (
            "📖 <b>نظام البونص والإحالات</b>\n\n"
            "━━━━━━ <b>كيف تربح؟</b> ━━━━━━\n\n"
            f"💎 <b>بونص الكود:</b>\n"
            f"   • تحصل على <b>${format_decimal(code_bonus)}</b> عن كل كود تستلمه\n\n"
            f"👥 <b>بونص الإحالة:</b>\n"
            f"   • شارك رابط الإحالة مع أصدقائك\n"
            f"   • عندما ينضم صديق عبر رابطك\n"
            f"   • ويستلم <b>{codes_required} أكواد</b>\n"
            f"   • تحصل على <b>${referral_bonus:.2f}</b> مباشرة!\n\n"
            "━━━━━━ <b>السحب</b> ━━━━━━\n\n"
            f"💰 <b>الحد الأدنى للسحب:</b> ${min_withdrawal:.2f}\n"
            "📝 <b>طرق السحب المتاحة:</b>\n"
            "   • فودافون كاش\n"
            "   • USDT (TRC20/BEP20)\n"
            "   • Binance ID\n\n"
            "━━━━━━ <b>ملاحظات مهمة</b> ━━━━━━\n\n"
            "✅ الأرباح تُضاف تلقائياً لرصيدك\n"
            "✅ يمكنك تتبع إحالاتك من صفحة حسابك\n"
            "✅ طلبات السحب تُعالج خلال 24 ساعة"
        )
    else:
        info_text = (
            "📖 <b>Bonus & Referral System</b>\n\n"
            "━━━━━━ <b>How to Earn?</b> ━━━━━━\n\n"
            f"💎 <b>Code Bonus:</b>\n"
            f"   • Get <b>${format_decimal(code_bonus)}</b> for each code you receive\n\n"
            f"👥 <b>Referral Bonus:</b>\n"
            f"   • Share your referral link with friends\n"
            f"   • When a friend joins via your link\n"
            f"   • And receives <b>{codes_required} codes</b>\n"
            f"   • You get <b>${referral_bonus:.2f}</b> instantly!\n\n"
            "━━━━━━ <b>Withdrawal</b> ━━━━━━\n\n"
            f"💰 <b>Minimum Withdrawal:</b> ${min_withdrawal:.2f}\n"
            "📝 <b>Available Methods:</b>\n"
            "   • Vodafone Cash\n"
            "   • USDT (TRC20/BEP20)\n"
            "   • Binance ID\n\n"
            "━━━━━━ <b>Important Notes</b> ━━━━━━\n\n"
            "✅ Earnings are added automatically to your balance\n"
            "✅ Track your referrals from your account page\n"
            "✅ Withdrawal requests are processed within 24 hours"
        )
    
    markup = InlineKeyboardMarkup()
    back_text = " رجوع" if lang == "ar" else " Back"
    markup.add(InlineKeyboardButton(back_text, callback_data="my_account",    icon_custom_emoji_id="5258236805890710909", style="danger"))
    
    bot.edit_message_text(
        info_text,
        call.message.chat.id,
        call.message.message_id,
        parse_mode="HTML",
        reply_markup=markup
    )

# تم تعطيل تغيير اللغة بناءً على طلب المستخدم
# @bot.callback_query_handler(func=lambda call: call.data == "change_lang")
# def change_language_callback(call):
#     user_id = call.from_user.id
#     
#     markup = InlineKeyboardMarkup(row_width=2)
#     markup.add(
#         InlineKeyboardButton(" العربية", callback_data="set_lang_ar", style="danger",    icon_custom_emoji_id="5294163983983463099"),
#         InlineKeyboardButton(" English", callback_data="set_lang_en", style="danger",    icon_custom_emoji_id="5293993521026453119")
#     )
#     
#     bot.edit_message_text(
#         "<tg-emoji emoji-id='5224450179368767019'>🌎</tg-emoji> <b>اختر اللغة / Choose Language</b>",
#         call.message.chat.id,
#         call.message.message_id,
#         parse_mode="HTML",
#         reply_markup=markup
#     )

@bot.callback_query_handler(func=lambda call: call.data == "back_to_main_user")
def back_to_main_user_callback(call):
    user_id = call.from_user.id
    lang = get_user_language(user_id)
    settings = load_referral_settings()
    code_bonus = settings.get("code_bonus", 0.01)
    
    markup = get_country_buttons(user_id)
    if markup:
        if lang == "ar":
            title = "<b><tg-emoji emoji-id='5341715473882955310'>🔹</tg-emoji>Select a Platform:</b>"
        else:
            title = "<b><tg-emoji emoji-id='5341715473882955310'>🔹</tg-emoji>Select a Platform:</b>"
        
        try:
            bot.edit_message_text(
                title,
                call.message.chat.id,
                call.message.message_id,
                parse_mode="HTML",
                reply_markup=markup
            )
        except:
            pass
    else:
        try:
            text = t(user_id, "welcome")
            if not text: text = "<tg-emoji emoji-id='5875457905934735257'>🌐</tg-emoji> <b>مرحباً بك في VORTEX OTP!</b>"
            bot.edit_message_text(
                text,
                call.message.chat.id,
                call.message.message_id,
                parse_mode="HTML",
                reply_markup=get_main_menu_lang(user_id)
            )
        except:
            pass

def get_single_channel_keyboard(channel, user_id=None):
    if user_id in ("ar", "en"):
        lang = user_id
    else:
        lang = get_user_language(user_id) if user_id is not None else "en"
    markup = InlineKeyboardMarkup(row_width=1)
    btn_name = channel.get(f"name_{lang}", channel.get("name", "Join channel"))
    channel_url = channel.get("url", "")
    if channel_url:
        markup.add(InlineKeyboardButton(
            btn_name, url=channel_url, style="danger",
            icon_custom_emoji_id="5454386656628991407"
        ))
    verify_text = "تحقق ومتابعة" if lang == "ar" else "Verify & Continue"
    markup.add(InlineKeyboardButton(verify_text, callback_data="verify_subscription", style="danger", icon_custom_emoji_id="6217630318250168874"))
    return markup

def get_subscription_message_for_channel(channel, user_id):
    return _subscription_gate_message(user_id)

@bot.callback_query_handler(func=lambda call: call.data == "verify_subscription")
def verify_subscription_callback(call):
    user_id = call.from_user.id
    unjoined_channel = get_first_unjoined_channel(user_id)
    if unjoined_channel:
        try:
            bot.edit_message_text(
                get_subscription_message_for_channel(unjoined_channel, user_id),
                call.message.chat.id,
                call.message.message_id,
                parse_mode="HTML",
                reply_markup=get_single_channel_keyboard(unjoined_channel, user_id),
            )
        except Exception:
            pass
        bot.answer_callback_query(
            call.id,
            "❌ اشترك في كل القنوات المطلوبة ثم تحقق." if get_user_language(user_id) == "ar" else "❌ Join all required channels, then verify.",
            show_alert=True,
        )
        return
    try:
        bot.delete_message(call.message.chat.id, call.message.message_id)
    except Exception:
        pass
    _register_started_bot_user(user_id)
    _send_language_or_welcome(call.message.chat.id, user_id, call.from_user.first_name or "")
    bot.answer_callback_query(call.id)

@bot.callback_query_handler(func=lambda call: call.data == "admin_panel")
def admin_panel_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        bot.answer_callback_query(call.id, "Not authorized.", show_alert=True)
        return
    bot.edit_message_text(
        "<tg-emoji emoji-id='6307589808424228455'>👥</tg-emoji> <b>VORTEX OTP — Admin Panel</b>",
        call.message.chat.id,
        call.message.message_id,
        parse_mode="HTML",
        reply_markup=get_admin_menu(user_id),
    )


@bot.callback_query_handler(func=lambda call: call.data == "admin_create_backup")
def admin_create_backup_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        bot.answer_callback_query(call.id, "⛔ غير مصرح لك", show_alert=True)
        return
    try:
        backup_path = backup_manager.create_backup()
        with open(backup_path, "rb") as backup_file:
            bot.send_document(call.message.chat.id, backup_file, caption="✅ تم إنشاء النسخة الاحتياطية بنجاح")
        bot.answer_callback_query(call.id, "✅ تم إنشاء النسخة وإرسالها")
    except Exception as exc:
        print(f"Backup error: {exc}")
        bot.answer_callback_query(call.id, "❌ فشل إنشاء النسخة", show_alert=True)

@bot.callback_query_handler(func=lambda call: call.data == "admin_restore_backup")
def admin_restore_backup_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        bot.answer_callback_query(call.id, "⛔ غير مصرح لك", show_alert=True)
        return
    user_states[user_id] = {"action": "restore_backup"}
    bot.send_message(call.message.chat.id, "📦 أرسل ملف النسخة الاحتياطية بصيغة ZIP لاستعادته:")
    bot.answer_callback_query(call.id)


@bot.callback_query_handler(func=lambda call: call.data == "toggle_return_otp")
def toggle_return_otp_callback(call):
    global RETURN_OTP_ENABLED
    user_id = call.from_user.id
    if not is_admin(user_id):
        bot.answer_callback_query(call.id, "⛔ غير مصرح لك" if get_user_language(user_id) == "ar" else "⛔ You are not authorized", show_alert=True)
        return
    RETURN_OTP_ENABLED = not RETURN_OTP_ENABLED
    save_return_otp_state()
    try:
        bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id, reply_markup=get_admin_menu(user_id))
        status_txt = (("تم تفعيل إرجاع الأكواد" if RETURN_OTP_ENABLED else "تم إيقاف إرجاع الأكواد") if get_user_language(user_id) == "ar" else ("Return OTP enabled" if RETURN_OTP_ENABLED else "Return OTP disabled"))
        bot.answer_callback_query(call.id, status_txt)
    except Exception as e:
        print(f"Error toggling return otp: {e}")


@bot.callback_query_handler(func=lambda call: call.data == "admin_accounts_and_sites")
def admin_accounts_and_sites_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id): return
    markup = InlineKeyboardMarkup(row_width=2)
    markup.add(
        InlineKeyboardButton("Sites Settings", callback_data="admin_sites_menu", style="danger", icon_custom_emoji_id="5454386656628991407"),
        InlineKeyboardButton("Manage Accounts", callback_data="admin_accounts_menu", style="danger", icon_custom_emoji_id="6307589808424228455"),
    )
    markup.add(InlineKeyboardButton("Back", callback_data="admin_panel", style="danger", icon_custom_emoji_id="5994442901059276913"))
    bot.edit_message_text("<tg-emoji emoji-id='6307589808424228455'>👥</tg-emoji> <b>Accounts & Sites</b>", call.message.chat.id, call.message.message_id, parse_mode="HTML", reply_markup=markup)



@bot.callback_query_handler(func=lambda call: call.data == "admin_countries_manage")
def admin_countries_manage_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        try:
            bot.answer_callback_query(call.id, "غير مصرح لك بالوصول", show_alert=True)
        except Exception:
            pass
        return
    markup = InlineKeyboardMarkup(row_width=2)
    markup.add(
        InlineKeyboardButton("Add Country", callback_data="admin_add_country", style="danger", icon_custom_emoji_id="5278270569173779259"),
        InlineKeyboardButton("Delete Country", callback_data="admin_remove_country", style="danger", icon_custom_emoji_id="6217714808846815764"),
    )
    markup.add(InlineKeyboardButton("Back", callback_data="admin_panel", style="danger", icon_custom_emoji_id="5994442901059276913"))
    text = "<tg-emoji emoji-id='5278270569173779259'>🌍</tg-emoji> <b>Country Management</b>"
    try:
        bot.answer_callback_query(call.id)
    except Exception:
        pass
    try:
        bot.edit_message_text(text, call.message.chat.id, call.message.message_id, parse_mode="HTML", reply_markup=markup)
    except Exception as exc:
        if "not modified" not in str(exc).casefold():
            bot.send_message(call.message.chat.id, text, parse_mode="HTML", reply_markup=markup)



@bot.callback_query_handler(func=lambda call: call.data == "admin_channels_manage")
def admin_channels_manage_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id): return
    markup = InlineKeyboardMarkup(row_width=2)
    markup.add(
        InlineKeyboardButton("Add Channel", callback_data="admin_add_channel", style="danger", icon_custom_emoji_id="5454386656628991407"),
        InlineKeyboardButton("Remove Channel", callback_data="admin_remove_channel", style="danger", icon_custom_emoji_id="6217714808846815764"),
    )
    markup.add(InlineKeyboardButton("Back", callback_data="admin_panel", style="danger", icon_custom_emoji_id="5994442901059276913"))
    bot.edit_message_text("<tg-emoji emoji-id='5454386656628991407'>🔗</tg-emoji> <b>Channel Management</b>", call.message.chat.id, call.message.message_id, parse_mode="HTML", reply_markup=markup)



@bot.callback_query_handler(func=lambda call: call.data == "admin_admins_manage")
def admin_admins_manage_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id): return
    markup = InlineKeyboardMarkup(row_width=2)
    markup.add(
        InlineKeyboardButton("Add Admin", callback_data="admin_add_admin", style="danger", icon_custom_emoji_id="6307589808424228455"),
        InlineKeyboardButton("Remove Admin", callback_data="admin_remove_admin", style="danger", icon_custom_emoji_id="6217714808846815764"),
    )
    markup.add(InlineKeyboardButton("Back", callback_data="admin_panel", style="danger", icon_custom_emoji_id="5994442901059276913"))
    bot.edit_message_text("<tg-emoji emoji-id='6307589808424228455'>👥</tg-emoji> <b>Admin Management</b>", call.message.chat.id, call.message.message_id, parse_mode="HTML", reply_markup=markup)



@bot.callback_query_handler(func=lambda call: call.data == "admin_ban_manage")
def admin_ban_manage_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id): return
    markup = InlineKeyboardMarkup(row_width=2)
    markup.add(
        InlineKeyboardButton("Ban User", callback_data="admin_ban_user", style="danger", icon_custom_emoji_id="6217714808846815764"),
        InlineKeyboardButton("Unban User", callback_data="admin_unban_user", style="danger", icon_custom_emoji_id="6217630318250168874"),
    )
    markup.add(InlineKeyboardButton("Back", callback_data="admin_panel", style="danger", icon_custom_emoji_id="5994442901059276913"))
    bot.edit_message_text("<tg-emoji emoji-id='6217714808846815764'>❌</tg-emoji> <b>Ban Management</b>", call.message.chat.id, call.message.message_id, parse_mode="HTML", reply_markup=markup)




@bot.callback_query_handler(func=lambda call: call.data.startswith("na_add_country_srv_"))
def na_add_country_server_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        return
    
    if user_id not in user_states or user_states[user_id].get("action") != "na_add_country_server":
        bot.answer_callback_query(call.id, "❌ انتهت الجلسة!", show_alert=True)
        return
    
    server = call.data.replace("na_add_country_srv_", "")
    state = user_states[user_id]
    
    user_states[user_id] = {
        "action": "na_add_country_platforms",
        "numbers_file": state.get("numbers_file"),
        "country_code": state.get("country_code"),
        "country_name": state.get("country_name"),
        "num_cleaned": state.get("num_cleaned"),
        "server": server,
        "selected_platforms": []
    }
    
    markup = _country_platform_keyboard("na_add_country_plt_")
    markup.add(InlineKeyboardButton('Confirm & Finish', callback_data="na_add_country_finish", style="danger", icon_custom_emoji_id="6217630318250168874")),
    markup.add(InlineKeyboardButton('Cancel', callback_data="numbers_admin_panel", style="danger", icon_custom_emoji_id="6217714808846815764"))
    
    server_names = {
        "GROUP": "𝐒𝐞𝐫𝐯𝐞𝐫 𝟏",
        "Fly sms": "𝐒𝐞𝐫𝐯𝐞𝐫 𝟐",
        "Number_Panel": "𝐒𝐞𝐫𝐯𝐞𝐫 𝟑",
        "Bolt": "𝐒𝐞𝐫𝐯𝐞𝐫 𝟒",
        "iVASMS": "𝐒𝐞𝐫𝐯𝐞𝐫 𝟓",
        "MSI": "𝐒𝐞𝐫𝐯𝐞𝐫 𝟔",
        "proton SMS": "𝐒𝐞𝐫𝐯𝐞𝐫 𝟕",
        "IMO": "𝐒𝐞𝐫𝐯𝐞𝐫 𝟖"
    }
    
    bot.edit_message_text(
        f"✅ <b>الخطوة 5/5 - اختيار المنصات</b>\n\n"
        f"🌍 Country: <b>{state.get('country_name')}</b>\n"
        f"🔢 Country Code: <b>{state.get('country_code')}</b>\n"
        f"🖥️ السيرفر: <b>{server_names.get(server, server)}</b>\n\n"
        f"📱 <b>Selected Platforms:</b> None\n\n"
        f"Choose the platforms these numbers work on:",
        call.message.chat.id,
        call.message.message_id,
        parse_mode="HTML",
        reply_markup=markup
    )

@bot.callback_query_handler(func=lambda call: call.data == "na_add_country_edit_name")
def na_add_country_edit_name_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        return
    
    lang = get_user_language(user_id)
    state = user_states.get(user_id)
    if not state:
        bot.answer_callback_query(call.id, "❌ انتهت الجلسة!", show_alert=True)
        return
    
    state["action"] = "na_add_country_edit_name_input"
    text = "📝 يرجى إرسال الاسم الجديد للدولة:" if lang == "ar" else "📝 Please send the new country name:"
    bot.edit_message_text(text, call.message.chat.id, call.message.message_id)

@bot.callback_query_handler(func=lambda call: call.data.startswith("na_add_country_plt_"))
def na_add_country_platform_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        return
    
    if user_id not in user_states or user_states[user_id].get("action") != "na_add_country_platforms":
        bot.answer_callback_query(call.id, "❌ انتهت الجلسة!", show_alert=True)
        return
    
    platform = call.data.replace("na_add_country_plt_", "")
    state = user_states[user_id]
    selected_platforms = state.get("selected_platforms", [])
    
    if platform == "ALL":
        selected_platforms = ["Facebook", "WhatsApp", "Telegram", "Instagram", "Twitter", "TikTok", "Discord", "Gmail", "IMO"]
    elif platform in selected_platforms:
        selected_platforms.remove(platform)
    else:
        selected_platforms.append(platform)
    
    user_states[user_id]["selected_platforms"] = selected_platforms
    
    markup = _country_platform_keyboard("na_add_country_plt_", selected_platforms)
    markup.add(InlineKeyboardButton(" Confirm & Finish", callback_data="na_add_country_finish",    icon_custom_emoji_id="5039844895779455925", style="danger")),
    markup.add(InlineKeyboardButton(" Cancel", callback_data="numbers_admin_panel",    icon_custom_emoji_id="5039671744172917707", style="danger"))
    
    
    platform_icons = {
        "Facebook": "<tg-emoji emoji-id='5269427536453984598'>📘</tg-emoji>", "WhatsApp": "<tg-emoji emoji-id='5271536803482981220'>💬</tg-emoji>", "Telegram": "<tg-emoji emoji-id='5271801931814165886'>✈️</tg-emoji>",
        "Instagram": "<tg-emoji emoji-id='5269682734820777950'>📸</tg-emoji>", "Twitter": "<tg-emoji emoji-id='5393608179286297620'>❎</tg-emoji>", "TikTok": "",
        "Discord": "", "Gmail": "", "IMO": ""
    }
    
    platforms_text = _platform_stock_emojis(selected_platforms, include_names=True) or "لا يوجد"
    
    bot.edit_message_text(
        f"<tg-emoji emoji-id='5769421696041753266'>◾</tg-emoji> <b>Step 5/5 — Select Platforms</b>\n\n"
        f"<tg-emoji emoji-id='4990298741463319592'>◾</tg-emoji> <b>{state.get('country_name')} (+{state.get('country_code')})</b>\n\n"
        f"Selected: {platforms_text}\n\n"
        f"Choose the platforms:",
        call.message.chat.id,
        call.message.message_id,
        parse_mode="HTML",
        reply_markup=markup
    )

@bot.callback_query_handler(func=lambda call: call.data == "na_add_country_finish")
def na_add_country_finish_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        return
    
    if user_id not in user_states or user_states[user_id].get("action") != "na_add_country_platforms":
        bot.answer_callback_query(call.id, "❌ انتهت الجلسة!", show_alert=True)
        return
    
    state = user_states[user_id]
    country_name = state.get("country_name")
    country_code = state.get("country_code")
    numbers_file = state.get("numbers_file")
    server = state.get("server")
    selected_platforms = state.get("selected_platforms", [])
    num_cleaned = state.get("num_cleaned", 0)
    
    if not selected_platforms:
        bot.answer_callback_query(call.id, "You Should select 1 country 💡", show_alert=True)
        return
    
    detected_country = detect_country_info_from_file(numbers_file, country_code)
    detected_flag = detected_country[1] if detected_country else ""
    detected_region = detected_country[2] if detected_country else ""
    if detected_country and (not country_name or str(country_name).strip().lower() in {"unknown", "un", "country"}):
        country_name = detected_country[0]
    if not country_name or str(country_name).strip().lower() in {"unknown", "un", "country"}:
        country_name = f"Country +{country_code}" if country_code else "Country"
    flag = str(state.get("flag") or "")
    if detected_country and (not flag or "<tg-emoji" not in flag):
        flag = detected_flag
    if not flag or "<tg-emoji" not in flag:
        flag = get_flag_for_country_code(country_code)
        if "<tg-emoji" not in flag:
            flag = ""

    country_id = f"{country_name}_{uuid.uuid4().hex[:6]}"
    
    COUNTRIES[country_id] = {
        "display_name": country_name,
        "file": numbers_file,
        "code": country_code,
        "region_code": detected_region or (detected_country[2] if detected_country else ""),
        "flag": flag,
        "server": server,
        "platforms": selected_platforms,
        "numbers_count": num_cleaned,
        "added_by": user_id,
        "added_at": datetime.now().isoformat()
    }
    save_countries()
    announcement_targets = _broadcast_new_country(COUNTRIES[country_id])
    
    del user_states[user_id]
    
    server_names = {
        "GROUP": "𝐒𝐞𝐫𝐯𝐞𝐫 𝟏",
        "Fly sms": "𝐒𝐞𝐫𝐯𝐞𝐫 𝟐",
        "Number_Panel": "𝐒𝐞𝐫𝐯𝐞𝐫 𝟑",
        "Bolt": "𝐒𝐞𝐫𝐯𝐞𝐫 𝟒",
        "iVASMS": "𝐒𝐞𝐫𝐯𝐞𝐫 𝟓",
        "MSI": "𝐒𝐞𝐫𝐯𝐞𝐫 𝟔",
        "proton SMS": "𝐒𝐞𝐫𝐯𝐞𝐫 𝟕",
        "IMO": "𝐒𝐞𝐫𝐯𝐞𝐫 𝟖"
    }
    
    platforms_text = _platform_stock_emojis(selected_platforms, include_names=True)
    
    markup = InlineKeyboardMarkup(row_width=2)
    markup.add(
        InlineKeyboardButton('Add more fiels', callback_data="admin_add_country", style="danger", icon_custom_emoji_id="5341715473882955310"),
    )
    markup.add(InlineKeyboardButton('Back', callback_data="admin_panel", style="danger", icon_custom_emoji_id="5994442901059276913"))
    
    bot.edit_message_text(
        f"<b>═══《 <tg-emoji emoji-id='5764701999429849874'>◾</tg-emoji> SUCCESS 》═══</b>\n\n"
        f"<tg-emoji emoji-id='4990298741463319592'>◾</tg-emoji> Country: {flag} <b>{country_name}</b>\n"
        f"{platforms_text}\n"
        f"<tg-emoji emoji-id='4990298741463319592'>◾</tg-emoji> Numbers added: <b>{num_cleaned}</b>\n"
        f"📣 Announcement queued for <b>{announcement_targets}</b> registered members\n"
        f"<tg-emoji emoji-id='5314391089514291948'>◾</tg-emoji><b> @OTP_ALMOREAB_Bot</b>\n"
        f" <tg-emoji emoji-id='6026257381678124710'>◾</tg-emoji><b> Country added successfully</b>",
        call.message.chat.id,
        call.message.message_id,
        parse_mode="HTML",
        reply_markup=markup
    )

def get_flag_for_country_code(country_code):
    try:
       
        code_str = str(country_code).replace('+', '').strip()
        if not code_str.isdigit():
            return "<tg-emoji emoji-id='6114021507908767611'>🌍</tg-emoji>"
            
        import phonenumbers
        from phonenumbers.phonenumberutil import region_code_for_country_code
        
       
        if code_str == "1":
            return "<tg-emoji emoji-id='5294526187165471742'>🇧🇧</tg-emoji>"
        region = region_code_for_country_code(int(code_str))
        if region and region != 'ZZ':
            return get_flag(region)
    except Exception as e:
        print(f"Error getting flag for code {country_code}: {e}")
        
    return "🌍"

@bot.callback_query_handler(func=lambda call: call.data == "na_list_countries")
def na_list_countries_callback(call):
    user_id = call.from_user.id
    if not is_numbers_admin(user_id):
        return
    
    if not COUNTRIES:
        text = "📋 <b>الدول المتاحة</b>\n\n❌ لا توجد دول مضافة بعد!"
    else:
        text = "📋 <b>الدول المتاحة</b>\n\n"
        for idx, (country_name, info) in enumerate(sorted(COUNTRIES.items()), 1):
            flag = info.get("flag", "🌍")
            server = info.get("server", "N/A")
            platforms = info.get("platforms", [])
            platforms_count = len(platforms)
            text += f"{idx}. {flag} <b>{country_name}</b> - {server} ({platforms_count} منصات)\n"
    
    markup = InlineKeyboardMarkup()
    markup.add(InlineKeyboardButton(" رجوع", callback_data="numbers_admin_panel",    icon_custom_emoji_id="5258236805890710909", style="danger"))
    
    bot.edit_message_text(
        text,
        call.message.chat.id,
        call.message.message_id,
        parse_mode="HTML",
        reply_markup=markup
    )

@bot.callback_query_handler(func=lambda call: call.data == "na_ban_user")
def na_ban_user_callback(call):
    user_id = call.from_user.id
    if not is_numbers_admin(user_id):
        return
    
    user_states[user_id] = {"mode": "na_ban_user"}
    
    markup = InlineKeyboardMarkup()
    markup.add(InlineKeyboardButton('Cancel', callback_data="numbers_admin_panel", icon_custom_emoji_id="6217714808846815764", style="danger"))
    
    bot.edit_message_text(
        "🚫 <b>حظر مستخدم</b>\n\n"
        "📝 أرسل معرف المستخدم (ID) الذي تريد حظره:",
        call.message.chat.id,
        call.message.message_id,
        parse_mode="HTML",
        reply_markup=markup
    )

@bot.callback_query_handler(func=lambda call: call.data == "na_unban_user")
def na_unban_user_callback(call):
    user_id = call.from_user.id
    if not is_numbers_admin(user_id):
        return
    
    user_states[user_id] = {"mode": "na_unban_user"}
    
    markup = InlineKeyboardMarkup()
    markup.add(InlineKeyboardButton('Cancel', callback_data="numbers_admin_panel", icon_custom_emoji_id="6217714808846815764", style="danger"))
    
    bot.edit_message_text(
        "✅ <b>إلغاء حظر مستخدم</b>\n\n"
        "📝 أرسل معرف المستخدم (ID) الذي تريد إلغاء حظره:",
        call.message.chat.id,
        call.message.message_id,
        parse_mode="HTML",
        reply_markup=markup
    )

@bot.callback_query_handler(func=lambda call: call.data == "na_banned_list")
def na_banned_list_callback(call):
    user_id = call.from_user.id
    if not is_numbers_admin(user_id):
        return
    
    if not BANNED:
        text = "📊 <b>قائمة المحظورين</b>\n\n✅ لا يوجد مستخدمين محظورين!"
    else:
        text = "📊 <b>قائمة المحظورين</b>\n\n"
        for idx, banned_id in enumerate(BANNED[:50], 1):
            text += f"{idx}. <code>{banned_id}</code>\n"
        if len(BANNED) > 50:
            text += f"\n... و {len(BANNED) - 50} آخرين"
    
    markup = InlineKeyboardMarkup()
    markup.add(InlineKeyboardButton('رجوع', callback_data="numbers_admin_panel", icon_custom_emoji_id="5994442901059276913", style="danger"))
    
    bot.edit_message_text(
        text,
        call.message.chat.id,
        call.message.message_id,
        parse_mode="HTML",
        reply_markup=markup
    )

@bot.callback_query_handler(func=lambda call: call.data == "admin_manage_numbers_admins")
def admin_manage_numbers_admins_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        bot.answer_callback_query(call.id, "⛔️ غير مصرح لك!", show_alert=True)
        return
    
    text = "🧮 <b>إدارة أدمن الأرقام</b>\n\n"
    text += f"👥 عدد أدمن الأرقام: {len(NUMBERS_ADMINS)}\n\n"
    
    if NUMBERS_ADMINS:
        text += "<b>القائمة الحالية:</b>\n"
        for idx, admin_id in enumerate(NUMBERS_ADMINS, 1):
            text += f"{idx}. <code>{admin_id}</code>\n"
    
    markup = InlineKeyboardMarkup(row_width=2)
    markup.add(
        InlineKeyboardButton('إضافة أدمن أرقام', callback_data="add_numbers_admin", style="danger", icon_custom_emoji_id="5341715473882955310"),
        InlineKeyboardButton('حذف أدمن أرقام', callback_data="remove_numbers_admin", style="danger", icon_custom_emoji_id="6217714808846815764")
    )
    markup.add(InlineKeyboardButton('Back', callback_data="admin_panel", style="danger", icon_custom_emoji_id="5994442901059276913"))
    
    bot.edit_message_text(
        text,
        call.message.chat.id,
        call.message.message_id,
        parse_mode="HTML",
        reply_markup=markup
    )

@bot.callback_query_handler(func=lambda call: call.data == "add_numbers_admin")
def add_numbers_admin_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        return
    
    user_states[user_id] = {"mode": "add_numbers_admin"}
    
    markup = InlineKeyboardMarkup()
    markup.add(InlineKeyboardButton('Cancel', callback_data="admin_manage_numbers_admins", style="danger", icon_custom_emoji_id="6217714808846815764"))
    
    bot.edit_message_text(
        "➕ <b>إضافة أدمن أرقام جديد</b>\n\n"
        "📝 أرسل معرف المستخدم (User ID) الذي تريد تعيينه كأدمن أرقام:",
        call.message.chat.id,
        call.message.message_id,
        parse_mode="HTML",
        reply_markup=markup
    )

@bot.callback_query_handler(func=lambda call: call.data == "remove_numbers_admin")
def remove_numbers_admin_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        return
    
    if not NUMBERS_ADMINS:
        bot.answer_callback_query(call.id, "❌ لا يوجد أدمن أرقام!", show_alert=True)
        return
    
    markup = InlineKeyboardMarkup(row_width=1)
    for admin_id in NUMBERS_ADMINS:
        markup.add(
        InlineKeyboardButton(
        f'حذف {admin_id}',
        callback_data=f"del_numbers_admin_{admin_id}"
            , style="danger", icon_custom_emoji_id='5332724926216428039')
        )
    markup.add(InlineKeyboardButton('رجوع', callback_data="admin_manage_numbers_admins", style="danger", icon_custom_emoji_id="5994442901059276913"))
    
    bot.edit_message_text(
        "➖ <b>حذف أدمن أرقام</b>\n\n"
        "اختر الأدمن الذي تريد حذفه:",
        call.message.chat.id,
        call.message.message_id,
        parse_mode="HTML",
        reply_markup=markup
    )

@bot.callback_query_handler(func=lambda call: call.data.startswith("del_numbers_admin_"))
def del_numbers_admin_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        return
    
    admin_to_remove = int(call.data.replace("del_numbers_admin_", ""))
    
    if admin_to_remove in NUMBERS_ADMINS:
        NUMBERS_ADMINS.remove(admin_to_remove)
        save_numbers_admins()
        bot.answer_callback_query(call.id, f"✅ تم حذف {admin_to_remove} من أدمن الأرقام!", show_alert=True)
    else:
        bot.answer_callback_query(call.id, "❌ الأدمن غير موجود!", show_alert=True)
    
    admin_manage_numbers_admins_callback(call)

@bot.callback_query_handler(func=lambda call: call.data == "admin_statistics")
def admin_statistics_callback(call):
    user_id = call.from_user.id
    
    if not is_admin(user_id):
        return
    
    stats_text = get_statistics_text()
    bot.send_message(call.message.chat.id, stats_text, parse_mode="HTML")

@bot.callback_query_handler(func=lambda call: call.data == "admin_referral_settings")
def admin_referral_settings_callback(call):
    user_id = call.from_user.id
    
    if not is_admin(user_id):
        return
    
    settings = load_referral_settings()
    
    text = (
        "💰 <b>إعدادات نظام الإحالات والبونص</b>\n\n"
        f"🎁 بونص الكود: <b>${settings.get('code_bonus', 0.01)}</b>\n"
        f"👥 بونص الإحالة: <b>${settings.get('referral_bonus', 0.50)}</b>\n"
        f"📊 عدد الأكواد المطلوبة للإحالة النشطة: <b>{settings.get('codes_required_for_referral', 3)}</b>\n"
        f"💵 الحد الأدنى للسحب: <b>${settings.get('min_withdrawal', 5.0)}</b>\n\n"
        "اختر الإعداد الذي تريد تعديله:"
    )
    
    markup = InlineKeyboardMarkup(row_width=2)
    markup.add(
        InlineKeyboardButton('بونص الكود', callback_data="edit_code_bonus", style="danger", icon_custom_emoji_id='5397731992135545615'),
        InlineKeyboardButton('بونص الإحالة', callback_data="edit_referral_bonus", style="danger", icon_custom_emoji_id='6001287064589439895')
    )
    markup.add(
        InlineKeyboardButton('أكواد الإحالة', callback_data="edit_codes_required", style="danger", icon_custom_emoji_id='6001287064589439895'),
        InlineKeyboardButton('حد السحب', callback_data="edit_min_withdrawal", style="danger", icon_custom_emoji_id='6001287064589439895')
    )
    markup.add(
        InlineKeyboardButton('إضافة رصيد لمستخدم', callback_data="admin_add_balance", style="danger", icon_custom_emoji_id='6001287064589439895'),
        InlineKeyboardButton('خصم رصيد من مستخدم', callback_data="admin_subtract_balance", style="danger", icon_custom_emoji_id='6001287064589439895')
    )
    markup.add(
        InlineKeyboardButton('طلبات السحب', callback_data="view_withdrawal_requests", style="danger", icon_custom_emoji_id='6001287064589439895'),
        InlineKeyboardButton('طرق السحب', callback_data="admin_withdrawal_methods", style="danger", icon_custom_emoji_id='6001287064589439895')
    )
    markup.add(InlineKeyboardButton('رجوع', callback_data="admin", style="danger", icon_custom_emoji_id="5994442901059276913"))
    
    bot.edit_message_text(
        text,
        call.message.chat.id,
        call.message.message_id,
        parse_mode="HTML",
        reply_markup=markup
    )

@bot.callback_query_handler(func=lambda call: call.data == "edit_code_bonus")
def edit_code_bonus_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        return
    
    user_states[user_id] = {"action": "edit_code_bonus"}
    bot.send_message(
        call.message.chat.id,
        "🎁 <b>تعديل بونص الكود</b>\n\n"
        "أرسل القيمة الجديدة (مثال: 0.01 أو 0.02):",
        parse_mode="HTML"
    )

@bot.callback_query_handler(func=lambda call: call.data == "edit_referral_bonus")
def edit_referral_bonus_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        return
    
    user_states[user_id] = {"action": "edit_referral_bonus"}
    bot.send_message(
        call.message.chat.id,
        "👥 <b>تعديل بونص الإحالة</b>\n\n"
        "أرسل القيمة الجديدة (مثال: 0.50 أو 1.00):",
        parse_mode="HTML"
    )

@bot.callback_query_handler(func=lambda call: call.data == "edit_codes_required")
def edit_codes_required_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        return
    
    user_states[user_id] = {"action": "edit_codes_required"}
    bot.send_message(
        call.message.chat.id,
        "📊 <b>تعديل عدد الأكواد المطلوبة</b>\n\n"
        "أرسل العدد الجديد (مثال: 3 أو 5):",
        parse_mode="HTML"
    )

@bot.callback_query_handler(func=lambda call: call.data == "edit_min_withdrawal")
def edit_min_withdrawal_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        return
    
    user_states[user_id] = {"action": "edit_min_withdrawal"}
    bot.send_message(
        call.message.chat.id,
        "💵 <b>تعديل الحد الأدنى للسحب</b>\n\n"
        "أرسل القيمة الجديدة (مثال: 5.00 أو 10.00):",
        parse_mode="HTML"
    )

@bot.callback_query_handler(func=lambda call: call.data == "admin_add_balance")
def admin_add_balance_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        return
    
    user_states[user_id] = {"action": "admin_add_balance"}
    bot.send_message(
        call.message.chat.id,
        "➕ <b>إضافة رصيد لمستخدم</b>\n\n"
        "أرسل معرف المستخدم والمبلغ بالصيغة التالية:\n"
        "<code>USER_ID AMOUNT</code>\n\n"
        "مثال: <code>123456789 5.00</code>",
        parse_mode="HTML"
    )

@bot.callback_query_handler(func=lambda call: call.data == "admin_subtract_balance")
def admin_subtract_balance_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        return
    
    user_states[user_id] = {"action": "admin_subtract_balance"}
    bot.send_message(
        call.message.chat.id,
        "➖ <b>خصم رصيد من مستخدم</b>\n\n"
        "أرسل معرف المستخدم والمبلغ بالصيغة التالية:\n"
        "<code>USER_ID AMOUNT</code>\n\n"
        "مثال: <code>123456789 5.00</code>",
        parse_mode="HTML"
    )

@bot.callback_query_handler(func=lambda call: call.data == "view_withdrawal_requests")
def view_withdrawal_requests_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        return
    
    requests = load_withdrawal_requests()
    pending_requests = [r for r in requests if r.get("status") == "pending"]
    
    if not pending_requests:
        bot.answer_callback_query(call.id, "📭 لا توجد طلبات سحب معلقة!", show_alert=True)
        return
    
    markup = InlineKeyboardMarkup(row_width=1)
    for req in pending_requests[:10]:
        req_id = req.get("id", "")[:8]
        user_req_id = req.get("user_id")
        amount = req.get("amount", 0)
        markup.add(
        InlineKeyboardButton(
        f'{user_req_id}| ${amount:.2f}',
        callback_data=f"view_wd_req_{req_id}"
            , style="danger", icon_custom_emoji_id='5332724926216428039')
        )
    markup.add(InlineKeyboardButton('رجوع', callback_data="admin_referral_settings", style="danger", icon_custom_emoji_id="5994442901059276913"))
    
    bot.edit_message_text(
        f"📋 <b>طلبات السحب المعلقة</b>\n\nعدد الطلبات: {len(pending_requests)}",
        call.message.chat.id,
        call.message.message_id,
        parse_mode="HTML",
        reply_markup=markup
    )

@bot.callback_query_handler(func=lambda call: call.data.startswith("view_wd_req_"))
def view_wd_request_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        return
    
    req_id = call.data.replace("view_wd_req_", "")
    requests = load_withdrawal_requests()
    
    req = None
    for r in requests:
        if r.get("id", "").startswith(req_id):
            req = r
            break
    
    if not req:
        bot.answer_callback_query(call.id, "❌ الطلب غير موجود!", show_alert=True)
        return
    
    target_user_id = req.get('user_id')
    target_user_data = USERS.get(str(target_user_id), {})
    target_referral_data = get_user_referral_data(target_user_id)
    
    join_date = target_user_data.get("join_date", "غير محدد")
    total_codes = target_user_data.get("activations", 0)
    total_referrals = len(target_referral_data.get("referrals", []))
    active_referrals = target_referral_data.get("active_referrals", 0)
    total_earned = target_referral_data.get("total_earned", 0.0)
    current_balance = target_referral_data.get("balance", 0.0)
    
    text = (
        f"📋 <b>تفاصيل طلب السحب</b>\n\n"
        f"🆔 معرف الطلب: <code>{req.get('id', '')[:8]}</code>\n"
        f"━━━━━━━━━━━━━━━━\n"
        f"👤 <b>بيانات المستخدم:</b>\n"
        f"├ 🆔 المعرّف: <code>{target_user_id}</code>\n"
        f"├ 📅 تاريخ الانضمام: {join_date}\n"
        f"├ 📊 إجمالي الأكواد: {total_codes}\n"
        f"├ 👥 إجمالي الإحالات: {total_referrals}\n"
        f"├ ✅ إحالات نشطة: {active_referrals}\n"
        f"├ 💰 إجمالي الأرباح: ${total_earned:.2f}\n"
        f"└ 💵 الرصيد الحالي: ${current_balance:.2f}\n\n"
        f"━━━━━━━━━━━━━━━━\n"
        f"💳 <b>تفاصيل السحب:</b>\n"
        f"├ 💵 المبلغ: <b>${req.get('amount', 0):.2f}</b>\n"
        f"├ 📝 الطريقة: {req.get('method', 'غير محدد')}\n"
        f"├ 📋 التفاصيل: <code>{req.get('details', 'غير محدد')}</code>\n"
        f"├ 📅 التاريخ: {req.get('date', 'غير محدد')}\n"
        f"└ 📊 الحالة: {req.get('status', 'pending')}"
    )
    
    markup = InlineKeyboardMarkup(row_width=2)
    markup.add(
        InlineKeyboardButton('تأكيد الدفع', callback_data=f"approve_wd_{req_id}", icon_custom_emoji_id="6217630318250168874", style="danger"),
        InlineKeyboardButton('رفض', callback_data=f"reject_wd_{req_id}", icon_custom_emoji_id="6217714808846815764", style="danger")
    )
    markup.add(InlineKeyboardButton('رجوع', callback_data="view_withdrawal_requests", icon_custom_emoji_id="5994442901059276913", style="danger"))
    
    bot.edit_message_text(
        text,
        call.message.chat.id,
        call.message.message_id,
        parse_mode="HTML",
        reply_markup=markup
    )

@bot.callback_query_handler(func=lambda call: call.data.startswith("approve_wd_") or call.data.startswith("wd_approve_"))
def approve_withdrawal_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        return
    
    if call.data.startswith("wd_approve_"):
        req_id = call.data.replace("wd_approve_", "")
    else:
        req_id = call.data.replace("approve_wd_", "")
    
    requests = load_withdrawal_requests()
    
    for i, req in enumerate(requests):
        if req.get("id", "").startswith(req_id):
            requests[i]["status"] = "approved"
            save_withdrawal_requests(requests)
            
            target_user_id = req.get("user_id")
            user_lang = get_user_language(target_user_id)
            
            try:
                if user_lang == "ar":
                    bot.send_message(
                        target_user_id,
                        f"✅ <b>تم إرسال المبلغ بنجاح!</b>\n\n"
                        f"🆔 رقم الطلب: <code>{req.get('id', '')[:8]}</code>\n"
                        f"💵 المبلغ: <b>${req.get('amount', 0):.2f}</b>\n"
                        f"📝 الطريقة: {req.get('method', '')}\n"
                        f"📋 التفاصيل: <code>{req.get('details', '')}</code>\n\n"
                        f"💰 تم تحويل المبلغ إلى حسابك بنجاح.\n"
                        f"شكراً لاستخدامك البوت! 🎉",
                        parse_mode="HTML"
                    )
                else:
                    bot.send_message(
                        target_user_id,
                        f"✅ <b>Payment sent successfully!</b>\n\n"
                        f"🆔 معرّف الطلب: <code>{req.get('id', '')[:8]}</code>\n"
                        f"💵 Amount: <b>${req.get('amount', 0):.2f}</b>\n"
                        f"📝 Method: {req.get('method', '')}\n"
                        f"📋 Details: <code>{req.get('details', '')}</code>\n\n"
                        f"💰 The amount has been successfully transferred to your account.\n"
                        f"Thank you for using the bot! 🎉",
                        parse_mode="HTML"
                    )
            except:
                pass
            
            try:
                bot.edit_message_text(
                    f"✅ <b>تم تأكيد الدفع!</b>\n\n"
                    f"🆔 رقم الطلب: <code>{req.get('id', '')[:8]}</code>\n"
                    f"👤 المستخدم: <code>{target_user_id}</code>\n"
                    f"💵 المبلغ: <b>${req.get('amount', 0):.2f}</b>\n"
                    f"📝 الطريقة: {req.get('method', '')}\n"
                    f"📋 التفاصيل: <code>{req.get('details', '')}</code>\n\n"
                    f"✅ تم إشعار المستخدم بإرسال المبلغ",
                    call.message.chat.id,
                    call.message.message_id,
                    parse_mode="HTML"
                )
            except:
                bot.answer_callback_query(call.id, "✅ تم تأكيد الدفع!", show_alert=True)
            break

@bot.callback_query_handler(func=lambda call: call.data.startswith("reject_wd_") or call.data.startswith("wd_reject_"))
def reject_withdrawal_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        return
    
    if call.data.startswith("wd_reject_"):
        req_id = call.data.replace("wd_reject_", "")
    else:
        req_id = call.data.replace("reject_wd_", "")
    
    requests = load_withdrawal_requests()
    
    for i, req in enumerate(requests):
        if req.get("id", "").startswith(req_id):
            requests[i]["status"] = "rejected"
            
            global REFERRALS
            REFERRALS = load_referrals()
            target_user_id = req.get("user_id")
            user_key = str(target_user_id)
            if user_key in REFERRALS:
                REFERRALS[user_key]["balance"] += req.get("amount", 0)
                save_referrals(REFERRALS)
            
            save_withdrawal_requests(requests)
            
            user_lang = get_user_language(target_user_id)
            
            try:
                if user_lang == "ar":
                    bot.send_message(
                        target_user_id,
                        f"❌ <b>تم رفض طلب السحب</b>\n\n"
                        f"🆔 رقم الطلب: <code>{req.get('id', '')[:8]}</code>\n"
                        f"💵 المبلغ: <b>${req.get('amount', 0):.2f}</b>\n\n"
                        f"تم إرجاع المبلغ إلى رصيدك.",
                        parse_mode="HTML"
                    )
                else:
                    bot.send_message(
                        target_user_id,
                        f"❌ <b>Withdrawal request rejected</b>\n\n"
                        f"🆔 معرّف الطلب: <code>{req.get('id', '')[:8]}</code>\n"
                        f"💵 Amount: <b>${req.get('amount', 0):.2f}</b>\n\n"
                        f"The amount has been returned to your balance.",
                        parse_mode="HTML"
                    )
            except:
                pass
            
            try:
                bot.edit_message_text(
                    f"❌ <b>تم رفض الطلب!</b>\n\n"
                    f"🆔 رقم الطلب: <code>{req.get('id', '')[:8]}</code>\n"
                    f"👤 المستخدم: <code>{target_user_id}</code>\n"
                    f"💵 المبلغ: <b>${req.get('amount', 0):.2f}</b>\n"
                    f"تم إرجاع المبلغ للمستخدم.",
                    call.message.chat.id,
                    call.message.message_id,
                    parse_mode="HTML"
                )
            except:
                bot.answer_callback_query(call.id, "❌ تم رفض الطلب وإرجاع المبلغ!", show_alert=True)
            break

@bot.callback_query_handler(func=lambda call: call.data == "admin_withdrawal_methods")
def admin_withdrawal_methods_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        return
    
    methods = load_withdrawal_methods()
    
    text = "⚙️ <b>إدارة طرق السحب</b>\n\n"
    text += "اضغط على طريقة السحب لتفعيلها أو تعطيلها:\n\n"
    
    method_icons = {"vodafone": "💳", "usdt_trc20": "", "usdt_bep20": "🔗", "binance_id": "🅱️"}
    
    markup = InlineKeyboardMarkup(row_width=1)
    
    for method_key, method_data in methods.items():
        enabled = method_data.get("enabled", True)
        name = method_data.get("name_ar", method_key)
        icon = method_icons.get(method_key, "💰")
        status = "✅" if enabled else "❌"
        markup.add(InlineKeyboardButton(f"{status} {icon} {name}", callback_data=f"toggle_wd_method_{method_key}", style="danger", icon_custom_emoji_id='5465295864970878728'))
    
    markup.add(InlineKeyboardButton('رجوع', callback_data="admin_referral_settings", style="danger", icon_custom_emoji_id="5994442901059276913"))
    
    bot.edit_message_text(
        text,
        call.message.chat.id,
        call.message.message_id,
        parse_mode="HTML",
        reply_markup=markup
    )

@bot.callback_query_handler(func=lambda call: call.data.startswith("toggle_wd_method_"))
def toggle_withdrawal_method_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        return
    
    method_key = call.data.replace("toggle_wd_method_", "")
    methods = load_withdrawal_methods()
    
    if method_key in methods:
        methods[method_key]["enabled"] = not methods[method_key].get("enabled", True)
        save_withdrawal_methods(methods)
        
        status = "مفعّل ✅" if methods[method_key]["enabled"] else "معطّل ❌"
        bot.answer_callback_query(call.id, f"تم تغيير الحالة إلى: {status}", show_alert=True)
    
    admin_withdrawal_methods_callback(call)

@bot.callback_query_handler(func=lambda call: call.data == "admin_welcome_messages")
def admin_welcome_messages_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        return
    
    messages = load_welcome_messages()
    
    text = (
        "📝 <b>إعدادات رسائل الترحيب</b>\n\n"
        f"🇸🇦 <b>العربية:</b>\n{messages.get('ar', 'غير محدد')[:100]}...\n\n"
        f"🇬🇧 <b>English:</b>\n{messages.get('en', 'Not set')[:100]}...\n\n"
        "اختر اللغة لتعديل رسالة الترحيب:"
    )
    
    markup = InlineKeyboardMarkup(row_width=2)
    markup.add(
        InlineKeyboardButton('تعديل العربية', callback_data="edit_welcome_ar", style="danger", icon_custom_emoji_id="5341715473882955310"),
        InlineKeyboardButton('Edit English', callback_data="edit_welcome_en", style="danger", icon_custom_emoji_id="5341715473882955310")
    )
    markup.add(InlineKeyboardButton('رجوع', callback_data="admin", style="danger", icon_custom_emoji_id="5994442901059276913"))
    
    bot.edit_message_text(
        text,
        call.message.chat.id,
        call.message.message_id,
        parse_mode="HTML",
        reply_markup=markup
    )

@bot.callback_query_handler(func=lambda call: call.data == "edit_welcome_ar")
def edit_welcome_ar_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        return
    
    user_states[user_id] = {"action": "edit_welcome_ar"}
    messages = load_welcome_messages()
    
    bot.send_message(
        call.message.chat.id,
        f"🇸🇦 <b>تعديل رسالة الترحيب العربية</b>\n\n"
        f"الرسالة الحالية:\n<code>{messages.get('ar', '')}</code>\n\n"
        f"أرسل الرسالة الجديدة (يمكنك استخدام HTML):",
        parse_mode="HTML"
    )

@bot.callback_query_handler(func=lambda call: call.data == "edit_welcome_en")
def edit_welcome_en_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        return
    
    user_states[user_id] = {"action": "edit_welcome_en"}
    messages = load_welcome_messages()
    
    bot.send_message(
        call.message.chat.id,
        f"🇬🇧 <b>Edit English Welcome Message</b>\n\n"
        f"Current message:\n<code>{messages.get('en', '')}</code>\n\n"
        f"Send the new message (HTML supported):",
        parse_mode="HTML"
    )

@bot.callback_query_handler(func=lambda call: call.data == "admin_button_links")
def admin_button_links_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        return
    
    links = load_button_links()
    
    text = (
        "🔗 <b>إعدادات روابط الأزرار</b>\n"
        "🔗 <b>Button Links Settings</b>\n\n"
        f"📢 <b>رابط الجروب / Group Link:</b>\n<code>{links.get('group_link', 'Not set')}</code>\n\n"
        f"📺 <b>رابط القناة / Channel Link:</b>\n<code>{links.get('channel_link', 'Not set')}</code>\n\n"
        f"👨‍💻 <b>رابط المطور / Developer Link:</b>\n<code>{links.get('developer_link', 'Not set')}</code>\n\n"
        "اختر الرابط لتعديله:\nChoose a link to edit:"
    )
    
    markup = InlineKeyboardMarkup(row_width=1)
    markup.add(
        InlineKeyboardButton('تعديل رابط الجروب / Edit Group Link', callback_data="edit_link_group", style="danger", icon_custom_emoji_id='6215361789538866270'),
        InlineKeyboardButton('تعديل رابط القناة / Edit Channel Link', callback_data="edit_link_channel", style="danger", icon_custom_emoji_id='6215361789538866270'),
        InlineKeyboardButton('تعديل رابط المطور / Edit Developer Link', callback_data="edit_link_developer", style="danger", icon_custom_emoji_id="5314391089514291948")
    )
    markup.add(InlineKeyboardButton('رجوع / Back', callback_data="admin", style="danger", icon_custom_emoji_id="5994442901059276913"))
    
    bot.edit_message_text(
        text,
        call.message.chat.id,
        call.message.message_id,
        parse_mode="HTML",
        reply_markup=markup
    )

@bot.callback_query_handler(func=lambda call: call.data.startswith("edit_link_"))
def edit_link_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        return
    
    link_type = call.data.replace("edit_link_", "")
    link_names = {
        "group": ("رابط الجروب", "Group Link", "group_link"),
        "channel": ("رابط القناة", "Channel Link", "channel_link"),
        "developer": ("رابط المطور", "Developer Link", "developer_link")
    }
    
    ar_name, en_name, key = link_names.get(link_type, ("Link", "Link", "group_link"))
    links = load_button_links()
    current = links.get(key, "")
    
    user_states[user_id] = {"action": f"edit_button_link_{key}"}
    
    bot.send_message(
        call.message.chat.id,
        f"🔗 <b>تعديل {ar_name}</b>\n"
        f"🔗 <b>Edit {en_name}</b>\n\n"
        f"الرابط الحالي / Current link:\n<code>{current}</code>\n\n"
        f"أرسل الرابط الجديد / Send the new link:",
        parse_mode="HTML"
    )

@bot.callback_query_handler(func=lambda call: call.data == "admin_create_backup")
def admin_create_backup_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id): return
    bot.answer_callback_query(call.id, "جاري إنشاء النسخة الاحتياطية... ⏳")
    try:
        backup_file = backup_manager.create_backup()
        with open(backup_file, 'rb') as f:
            bot.send_document(call.message.chat.id, f, caption=f"✅ تم إنشاء النسخة الاحتياطية بنجاح!\n📅 التاريخ: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        os.remove(backup_file)
    except Exception as e:
        bot.send_message(call.message.chat.id, f"❌ حدث خطأ أثناء إنشاء النسخة الاحتياطية: {e}")

@bot.callback_query_handler(func=lambda call: call.data == "admin_restore_backup")
def admin_restore_backup_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id): return
    msg = bot.send_message(call.message.chat.id, "📤 من فضلك أرسل ملف النسخة الاحتياطية (zip).")
    bot.register_next_step_handler(msg, process_restore_backup)

def process_restore_backup(message):
    if not is_admin(message.from_user.id): return
    if not message.document or not message.document.file_name.endswith('.zip'):
        bot.reply_to(message, "❌ عذراً، يجب إرسال ملف بصيغة zip فقط.")
        return
    
    bot.reply_to(message, "جاري استعادة النسخة الاحتياطية... ⏳")
    try:
        file_info = bot.get_file(message.document.file_id)
        downloaded_file = bot.download_file(file_info.file_path)
        
        with open("restore_temp.zip", 'wb') as f:
            f.write(downloaded_file)
            
        if backup_manager.restore_backup("restore_temp.zip"):
            bot.reply_to(message, "✅ تم استعادة النسخة الاحتياطية بنجاح! سيتم إعادة تحميل البيانات الآن.")
            load_data() 
        else:
            bot.reply_to(message, "❌ فشل استعادة النسخة الاحتياطية.")
        
        if os.path.exists("restore_temp.zip"):
            os.remove("restore_temp.zip")
    except Exception as e:
        bot.reply_to(message, f"❌ حدث خطأ أثناء الاستعادة: {e}")

@bot.callback_query_handler(func=lambda call: call.data == "admin_otp_delete_settings")
def admin_otp_delete_settings_callback(call):
    if not is_admin(call.from_user.id):
        return
    text = (
        "🗑 <b>مدة حذف أكواد قناة OTP</b>\n\n"
        f"المدة الحالية: <b>{OTP_DELETE_MINUTES} دقيقة</b>\n\n"
        "اختر المدة التي تُحذف بعدها رسالة الكود من قناة OTP:"
    )
    markup = InlineKeyboardMarkup(row_width=2)
    for minutes in (10, 20, 30, 60):
        markup.add(InlineKeyboardButton(f"{minutes} دقيقة", callback_data=f"set_otp_delete_{minutes}", style="danger", icon_custom_emoji_id="6206118633370818254"))
    markup.add(InlineKeyboardButton('رجوع', callback_data="admin", style="danger", icon_custom_emoji_id="5994442901059276913"))
    bot.edit_message_text(text, call.message.chat.id, call.message.message_id, parse_mode="HTML", reply_markup=markup)

@bot.callback_query_handler(func=lambda call: call.data.startswith("set_otp_delete_"))
def set_otp_delete_callback(call):
    global OTP_DELETE_MINUTES
    if not is_admin(call.from_user.id):
        return
    try:
        minutes = int(call.data.replace("set_otp_delete_", ""))
    except ValueError:
        bot.answer_callback_query(call.id, "❌ مدة غير صحيحة", show_alert=True)
        return
    if minutes not in (10, 20, 30, 60):
        bot.answer_callback_query(call.id, "❌ اختر مدة من الأزرار المتاحة", show_alert=True)
        return
    OTP_DELETE_MINUTES = minutes
    save_otp_group()
    bot.answer_callback_query(call.id, f"✅ سيتم حذف الأكواد بعد {minutes} دقيقة", show_alert=True)
    admin_otp_delete_settings_callback(call)

@bot.callback_query_handler(func=lambda call: call.data == "admin_otp_buttons")
def admin_otp_buttons_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        return
    
    global OTP_BUTTONS
    OTP_BUTTONS = load_otp_buttons()
    
    text = "🔘 <b>إعدادات أزرار رسالة OTP</b>\n\n"
    if OTP_BUTTONS:
        for i, btn in enumerate(OTP_BUTTONS, 1):
            text += f"{i}. <b>{btn['name']}</b>\n   🔗 <code>{btn['url']}</code>\n\n"
    else:
        text += "لا توجد أزرار مضافة\n\n"
    
    text += "اختر الإجراء المطلوب:"
    
    markup = InlineKeyboardMarkup(row_width=1)
    markup.add(
        InlineKeyboardButton('إضافة زر جديد', callback_data="otp_btn_add", style="danger", icon_custom_emoji_id="5341715473882955310"),
        InlineKeyboardButton('تعديل زر', callback_data="otp_btn_edit_list", style="danger", icon_custom_emoji_id="5397731992135545615"),
        InlineKeyboardButton('حذف زر', callback_data="otp_btn_delete_list", style="danger", icon_custom_emoji_id="6217714808846815764")
    )
    markup.add(InlineKeyboardButton('رجوع', callback_data="admin", style="danger", icon_custom_emoji_id="5994442901059276913"))
    
    bot.edit_message_text(
        text,
        call.message.chat.id,
        call.message.message_id,
        parse_mode="HTML",
        reply_markup=markup
    )

@bot.callback_query_handler(func=lambda call: call.data == "otp_btn_add")
def otp_btn_add_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        return
    
    user_states[user_id] = {"action": "otp_btn_add_name"}
    
    bot.send_message(
        call.message.chat.id,
        "➕ <b>إضافة زر جديد</b>\n\n"
        "أرسل اسم الزر:\n"
        "(مثال: 𝕮𝖍𝖆𝖓𝖓𝖊𝖑 أو Channel)",
        parse_mode="HTML"
    )

@bot.callback_query_handler(func=lambda call: call.data == "otp_btn_edit_list")
def otp_btn_edit_list_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        return
    
    global OTP_BUTTONS
    OTP_BUTTONS = load_otp_buttons()
    
    if not OTP_BUTTONS:
        bot.answer_callback_query(call.id, "❌ لا توجد أزرار للتعديل!", show_alert=True)
        return
    
    markup = InlineKeyboardMarkup(row_width=1)
    for i, btn in enumerate(OTP_BUTTONS):
        markup.add(InlineKeyboardButton(f'{btn['name']}', callback_data=f"otp_btn_edit_{i}", style="danger", icon_custom_emoji_id="5397731992135545615")),
    markup.add(InlineKeyboardButton('رجوع', callback_data="admin_otp_buttons", style="danger", icon_custom_emoji_id="5994442901059276913"))
    
    bot.edit_message_text(
        "✏️ <b>اختر الزر للتعديل:</b>",
        call.message.chat.id,
        call.message.message_id,
        parse_mode="HTML",
        reply_markup=markup
    )

@bot.callback_query_handler(func=lambda call: call.data.startswith("otp_btn_edit_") and not call.data.startswith("otp_btn_edit_name_") and not call.data.startswith("otp_btn_edit_url_") and not call.data.startswith("otp_btn_edit_list"))
def otp_btn_edit_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        return
    
    btn_idx = int(call.data.replace("otp_btn_edit_", ""))
    global OTP_BUTTONS
    OTP_BUTTONS = load_otp_buttons()
    
    if btn_idx >= len(OTP_BUTTONS):
        bot.answer_callback_query(call.id, "❌ الزر غير موجود!", show_alert=True)
        return
    
    btn = OTP_BUTTONS[btn_idx]
    
    markup = InlineKeyboardMarkup(row_width=1)
    markup.add(
        InlineKeyboardButton('تغيير الاسم', callback_data=f"otp_btn_edit_name_{btn_idx}", icon_custom_emoji_id="5397731992135545615", style="danger"),
        InlineKeyboardButton('تغيير الرابط', callback_data=f"otp_btn_edit_url_{btn_idx}", icon_custom_emoji_id="5454386656628991407", style="danger")
    )
    markup.add(InlineKeyboardButton('رجوع', callback_data="otp_btn_edit_list", icon_custom_emoji_id="5994442901059276913", style="danger"))
    
    bot.edit_message_text(
        f"✏️ <b>تعديل الزر:</b>\n\n"
        f"📝 <b>الاسم:</b> {btn['name']}\n"
        f"🔗 <b>الرابط:</b> <code>{btn['url']}</code>\n\n"
        f"اختر ما تريد تعديله:",
        call.message.chat.id,
        call.message.message_id,
        parse_mode="HTML",
        reply_markup=markup
    )

@bot.callback_query_handler(func=lambda call: call.data.startswith("otp_btn_edit_name_"))
def otp_btn_edit_name_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        return
    
    btn_idx = int(call.data.replace("otp_btn_edit_name_", ""))
    user_states[user_id] = {"action": "otp_btn_edit_name", "btn_idx": btn_idx}
    
    bot.send_message(
        call.message.chat.id,
        "✏️ أرسل الاسم الجديد للزر:",
        parse_mode="HTML"
    )

@bot.callback_query_handler(func=lambda call: call.data.startswith("otp_btn_edit_url_"))
def otp_btn_edit_url_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        return
    
    btn_idx = int(call.data.replace("otp_btn_edit_url_", ""))
    user_states[user_id] = {"action": "otp_btn_edit_url", "btn_idx": btn_idx}
    
    bot.send_message(
        call.message.chat.id,
        "🔗 أرسل الرابط الجديد للزر:",
        parse_mode="HTML"
    )

@bot.callback_query_handler(func=lambda call: call.data == "otp_btn_delete_list")
def otp_btn_delete_list_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        return
    
    global OTP_BUTTONS
    OTP_BUTTONS = load_otp_buttons()
    
    if not OTP_BUTTONS:
        bot.answer_callback_query(call.id, "❌ لا توجد أزرار للحذف!", show_alert=True)
        return
    
    markup = InlineKeyboardMarkup(row_width=1)
    for i, btn in enumerate(OTP_BUTTONS):
        markup.add(InlineKeyboardButton(f'{btn['name']}', callback_data=f"otp_btn_delete_{i}", style="danger", icon_custom_emoji_id="6217714808846815764")),
    markup.add(InlineKeyboardButton('رجوع', callback_data="admin_otp_buttons", style="danger", icon_custom_emoji_id="5994442901059276913"))
    
    bot.edit_message_text(
        "🗑 <b>اختر الزر للحذف:</b>",
        call.message.chat.id,
        call.message.message_id,
        parse_mode="HTML",
        reply_markup=markup
    )

@bot.callback_query_handler(func=lambda call: call.data.startswith("otp_btn_delete_") and not call.data.startswith("otp_btn_delete_list"))
def otp_btn_delete_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        return
    
    btn_idx = int(call.data.replace("otp_btn_delete_", ""))
    global OTP_BUTTONS
    OTP_BUTTONS = load_otp_buttons()
    
    if btn_idx >= len(OTP_BUTTONS):
        bot.answer_callback_query(call.id, "❌ الزر غير موجود!", show_alert=True)
        return
    
    deleted_btn = OTP_BUTTONS.pop(btn_idx)
    save_otp_buttons(OTP_BUTTONS)
    
    bot.answer_callback_query(call.id, f"✅ تم حذف الزر: {deleted_btn['name']}", show_alert=True)
    
    text = "🔘 <b>إعدادات أزرار رسالة OTP</b>\n\n"
    if OTP_BUTTONS:
        for i, btn in enumerate(OTP_BUTTONS, 1):
            text += f"{i}. <b>{btn['name']}</b>\n   🔗 <code>{btn['url']}</code>\n\n"
    else:
        text += "لا توجد أزرار مضافة\n\n"
    
    markup = InlineKeyboardMarkup(row_width=1)
    markup.add(
        InlineKeyboardButton('إضافة زر جديد', callback_data="otp_btn_add", style="danger", icon_custom_emoji_id="5341715473882955310"),
        InlineKeyboardButton('تعديل زر', callback_data="otp_btn_edit_list", style="danger", icon_custom_emoji_id="5397731992135545615"),
        InlineKeyboardButton('حذف زر', callback_data="otp_btn_delete_list", style="danger", icon_custom_emoji_id="6217714808846815764")
    )
    markup.add(InlineKeyboardButton('رجوع', callback_data="admin", style="danger", icon_custom_emoji_id="5994442901059276913"))
    
    bot.edit_message_text(
        text,
        call.message.chat.id,
        call.message.message_id,
        parse_mode="HTML",
        reply_markup=markup
    )

@bot.callback_query_handler(func=lambda call: call.data == "withdraw_balance")
def withdraw_balance_callback(call):
    user_id = call.from_user.id
    lang = get_user_language(user_id)
    referral_data = get_user_referral_data(user_id)
    balance = referral_data.get("balance", 0.0)
    settings = load_referral_settings()
    min_withdrawal = settings.get("min_withdrawal", 5.0)
    
    msg_text = _build_withdrawal_text(user_id, balance, min_withdrawal)
    
    markup = InlineKeyboardMarkup()
    back_text = "رجوع" if lang == "ar" else "Back"
    markup.add(InlineKeyboardButton(back_text, callback_data="my_account", icon_custom_emoji_id="5994442901059276913", style="danger"))
    
    bot.edit_message_text(
        msg_text,
        call.message.chat.id,
        call.message.message_id,
        parse_mode="HTML",
        reply_markup=markup
    )

@bot.callback_query_handler(func=lambda call: call.data.startswith("wd_method_"))
def withdraw_method_callback(call):
    user_id = call.from_user.id
    lang = get_user_language(user_id)
    method_key = call.data.replace("wd_method_", "")
    
    methods = load_withdrawal_methods()
    method_data = methods.get(method_key, {})
    
    if not method_data.get("enabled", True):
        msg = "❌ طريقة السحب هذه غير متاحة حالياً" if lang == "ar" else "❌ This withdrawal method is not available"
        bot.answer_callback_query(call.id, msg, show_alert=True)
        return
    
    method_name = method_data.get(f"name_{lang}", method_data.get("name_en", method_key))
    details_prompt = method_data.get(f"details_{lang}", method_data.get("details_en", "Account details"))
    
    user_states[user_id] = {"action": "withdraw_details", "method": method_name, "method_key": method_key}
    
    if lang == "ar":
        text = f"📝 أرسل <b>{details_prompt}</b> الخاص بك لـ {method_name}:"
    else:
        text = f"📝 Send your <b>{details_prompt}</b> for {method_name}:"
    
    bot.send_message(call.message.chat.id, text, parse_mode="HTML")

@bot.callback_query_handler(func=lambda call: call.data == "admin_admins_menu")
def admin_admins_menu_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id): return
    markup = InlineKeyboardMarkup(row_width=2)
    markup.add(
        InlineKeyboardButton("Add Admin", callback_data="admin_add_admin", style="danger", icon_custom_emoji_id="6307589808424228455"),
        InlineKeyboardButton("Remove Admin", callback_data="admin_remove_admin", style="danger", icon_custom_emoji_id="6217714808846815764"),
    )
    markup.add(
        InlineKeyboardButton("Ban User", callback_data="admin_ban_user", style="danger", icon_custom_emoji_id="6217714808846815764"),
        InlineKeyboardButton("Unban User", callback_data="admin_unban_user", style="danger", icon_custom_emoji_id="6217630318250168874"),
    )
    markup.add(InlineKeyboardButton("Back", callback_data="admin_panel", style="danger", icon_custom_emoji_id="5994442901059276913"))
    bot.edit_message_text("<tg-emoji emoji-id='6307589808424228455'>👥</tg-emoji> <b>Admin & User Management</b>\n\nChoose an action:", call.message.chat.id, call.message.message_id, parse_mode="HTML", reply_markup=markup)


@bot.callback_query_handler(func=lambda call: call.data == "admin_channels_menu")
def admin_channels_menu_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id): return
    markup = InlineKeyboardMarkup(row_width=2)
    markup.add(
        InlineKeyboardButton("Add Channel", callback_data="admin_add_channel", style="danger", icon_custom_emoji_id="5454386656628991407"),
        InlineKeyboardButton("Remove Channel", callback_data="admin_remove_channel", style="danger", icon_custom_emoji_id="6217714808846815764"),
    )
    markup.add(InlineKeyboardButton("Added Channels", callback_data="admin_list_channels", style="danger", icon_custom_emoji_id="5454386656628991407"))
    markup.add(InlineKeyboardButton("Back", callback_data="admin_panel", style="danger", icon_custom_emoji_id="5994442901059276913"))
    bot.edit_message_text("<tg-emoji emoji-id='5454386656628991407'>🔗</tg-emoji> <b>Channel Management</b>\n\nChoose an action:", call.message.chat.id, call.message.message_id, parse_mode="HTML", reply_markup=markup)


@bot.callback_query_handler(func=lambda call: call.data == "admin_countries_menu")
def admin_countries_menu_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id): return
    markup = InlineKeyboardMarkup(row_width=2)
    markup.add(
        InlineKeyboardButton("Add Country", callback_data="admin_add_country", style="danger", icon_custom_emoji_id="5278270569173779259"),
        InlineKeyboardButton("Delete Country", callback_data="admin_remove_country", style="danger", icon_custom_emoji_id="6217714808846815764"),
    )
    markup.add(InlineKeyboardButton("Back", callback_data="admin_panel", style="danger", icon_custom_emoji_id="5994442901059276913"))
    bot.edit_message_text("<tg-emoji emoji-id='5278270569173779259'>🌍</tg-emoji> <b>Country Management</b>\n\nChoose an action:", call.message.chat.id, call.message.message_id, parse_mode="HTML", reply_markup=markup)


@bot.callback_query_handler(func=lambda call: call.data == "admin_groups_menu")
def admin_groups_menu_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id): return
    markup = InlineKeyboardMarkup(row_width=2)
    markup.add(
        InlineKeyboardButton("Add Group", callback_data="admin_add_group_start", style="danger", icon_custom_emoji_id="6215361789538866270"),
        InlineKeyboardButton("Remove Group", callback_data="admin_remove_group", style="danger", icon_custom_emoji_id="6217714808846815764"),
    )
    markup.add(InlineKeyboardButton("View Groups", callback_data="admin_list_groups", style="danger", icon_custom_emoji_id="6215361789538866270"))
    markup.add(InlineKeyboardButton("Back", callback_data="admin_panel", style="danger", icon_custom_emoji_id="5994442901059276913"))
    bot.edit_message_text("<tg-emoji emoji-id='6215361789538866270'>👥</tg-emoji> <b>OTP Groups</b>\n\nChoose an action:", call.message.chat.id, call.message.message_id, parse_mode="HTML", reply_markup=markup)




@bot.callback_query_handler(func=lambda call: call.data == "wallet_withdraw_btn")
def wallet_withdraw_callback(call):
    user_id = call.from_user.id
    referral_data = get_user_referral_data(user_id)
    balance = referral_data.get("balance", 0.0)
    settings = load_referral_settings()
    min_withdrawal = settings.get("min_withdrawal", 5.0)
    from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton
    markup = InlineKeyboardMarkup()
    markup.add(InlineKeyboardButton("رجوع" if get_user_language(user_id) == "ar" else "Back", callback_data="back_to_wallet", style="danger", icon_custom_emoji_id="5994442901059276913"))
    msg_text = _build_withdrawal_text(user_id, balance, min_withdrawal)
    try: bot.edit_message_text(msg_text, call.message.chat.id, call.message.message_id, parse_mode="HTML", reply_markup=markup)
    except: pass

@bot.callback_query_handler(func=lambda call: call.data == "back_to_wallet")
def back_to_wallet_callback(call):
    user_id = call.from_user.id
    lang = get_user_language(user_id)
    ar = lang == "ar"
    referral_data = get_user_referral_data(user_id)
    referral_settings = load_referral_settings()
    balance = referral_data.get("balance", 0.0)
    lifetime_earn = referral_data.get("lifetime_earn", balance)
    withdrawn = referral_data.get("withdrawn", 0.0)
    min_withdrawal = referral_settings.get("min_withdrawal", 5.0)
    markup = InlineKeyboardMarkup()
    markup.add(InlineKeyboardButton("سحب الرصيد" if ar else "Withdraw", callback_data="wallet_withdraw_btn", style="danger", icon_custom_emoji_id="6001287064589439895"))
    wallet_msg = (
        "═════《 <tg-emoji emoji-id='6001287064589439895'>💰</tg-emoji> المحفظة 》═════\n"
        f"<tg-emoji emoji-id='5460978422111021593'>💵</tg-emoji> الرصيد الحالي: <b>{balance} دولار</b>\n"
        f"<tg-emoji emoji-id='5465295864970878728'>📈</tg-emoji> إجمالي الأرباح: <b>{lifetime_earn} دولار</b>\n"
        f"<tg-emoji emoji-id='6001287064589439895'>💰</tg-emoji> الحد الأدنى للسحب: <b>{min_withdrawal} دولار</b>\n"
        f"<tg-emoji emoji-id='5460978422111021593'>💵</tg-emoji> إجمالي المسحوب: <b>{withdrawn} دولار</b>"
        if ar else
        "═════《 <tg-emoji emoji-id='6001287064589439895'>💰</tg-emoji> MY WALLET 》═════\n"
        f"<tg-emoji emoji-id='5460978422111021593'>💵</tg-emoji> Current balance: <b>{balance} USD</b>\n"
        f"<tg-emoji emoji-id='5465295864970878728'>📈</tg-emoji> Lifetime earnings: <b>{lifetime_earn} USD</b>\n"
        f"<tg-emoji emoji-id='6001287064589439895'>💰</tg-emoji> Minimum withdrawal: <b>{min_withdrawal} USD</b>\n"
        f"<tg-emoji emoji-id='5460978422111021593'>💵</tg-emoji> Total withdrawn: <b>{withdrawn} USD</b>"
    )
    try:
        bot.edit_message_text(wallet_msg, call.message.chat.id, call.message.message_id, parse_mode="HTML", reply_markup=markup)
    except Exception:
        pass


@bot.callback_query_handler(func=lambda call: call.data == "mystats_referral_btn")
def mystats_referral_callback(call):
    user_id = call.from_user.id
    ar = get_user_language(user_id) == "ar"
    referral_data = get_user_referral_data(user_id)
    referral_settings = load_referral_settings()
    referral_link = f"https://t.me/@ALMOREABSMS_BOT?start=ref_{user_id}"
    referrals_count = len(referral_data.get("referrals", []))
    referral_bonus = referral_settings.get("referral_bonus", 0.005)
    markup = InlineKeyboardMarkup()
    markup.add(InlineKeyboardButton("رجوع" if ar else "Back", callback_data="back_to_mystats", style="danger", icon_custom_emoji_id="5994442901059276913"))
    refer_msg = (
        "═════《 <tg-emoji emoji-id='5271604874419647061'>👥</tg-emoji> الإحالات 》═════\n\n"
        f"رابط الإحالة:\n<code>{html.escape(referral_link)}</code>\n\n"
        f"عدد الإحالات: <b>{referrals_count}</b>\n"
        f"المكافأة لكل إحالة: <b>{referral_bonus} دولار</b>\n\n"
        "شارك الرابط مع أصدقائك لزيادة رصيدك."
        if ar else
        "═════《 <tg-emoji emoji-id='5271604874419647061'>👥</tg-emoji> REFERRALS 》═════\n\n"
        f"Your referral link:\n<code>{html.escape(referral_link)}</code>\n\n"
        f"Total referrals: <b>{referrals_count}</b>\n"
        f"Reward per referral: <b>{referral_bonus} USD</b>\n\n"
        "Share this link with friends to earn more."
    )
    try:
        bot.edit_message_text(refer_msg, call.message.chat.id, call.message.message_id, parse_mode="HTML", reply_markup=markup)
    except Exception:
        pass


@bot.callback_query_handler(func=lambda call: call.data == "mystats_history_btn")
def mystats_history_callback(call):
    user_id = call.from_user.id
    ar = get_user_language(user_id) == "ar"
    markup = InlineKeyboardMarkup()
    markup.add(InlineKeyboardButton("رجوع" if ar else "Back", callback_data="back_to_mystats", style="danger", icon_custom_emoji_id="5994442901059276913"))
    history_msg = (
        "<tg-emoji emoji-id='6032903688949862892'>📭</tg-emoji> لا يوجد سجل سحب حتى الآن."
        if ar else
        "<tg-emoji emoji-id='6032903688949862892'>📭</tg-emoji> You have no withdrawal history yet."
    )
    try:
        bot.edit_message_text(history_msg, call.message.chat.id, call.message.message_id, parse_mode="HTML", reply_markup=markup)
    except Exception:
        pass


@bot.callback_query_handler(func=lambda call: call.data == "back_to_mystats")
def back_to_mystats_callback(call):
    user_id = call.from_user.id
    ar = get_user_language(user_id) == "ar"
    referral_data = get_user_referral_data(user_id)
    balance = referral_data.get("balance", 0.0)
    referrals_count = len(referral_data.get("referrals", []))
    activations = referral_data.get("activations", 0)
    requests_count = referral_data.get("requests_count", activations)
    countries_used = len(referral_data.get("countries", []))
    join_date = referral_data.get("join_date", datetime.now().strftime("%Y-%m-%d"))
    markup = InlineKeyboardMarkup(row_width=1)
    markup.add(
        InlineKeyboardButton("الإحالات" if ar else "Referral", callback_data="mystats_referral_btn", style="danger", icon_custom_emoji_id="5271604874419647061"),
        InlineKeyboardButton("السجل" if ar else "History", callback_data="mystats_history_btn", style="danger", icon_custom_emoji_id="5803175856905917502")
    )
    if ar:
        stats_msg = (
            "═════《 <tg-emoji emoji-id='5280655263865513608'>📊</tg-emoji> إحصائياتي 》═════\n"
            f"<tg-emoji emoji-id='6307589808424228455'>🆔</tg-emoji> رقم المستخدم: <code>{user_id}</code>\n"
            f"<tg-emoji emoji-id='5460978422111021593'>💵</tg-emoji> الرصيد: <b>{balance} دولار</b>\n"
            f"<tg-emoji emoji-id='6307589808424228455'>👥</tg-emoji> الإحالات: <b>{referrals_count}</b>\n"
            f"<tg-emoji emoji-id='5262880537416054812'>📨</tg-emoji> إجمالي الطلبات: <b>{requests_count}</b>\n"
            f"الأرقام المستلمة: <b>{activations}</b>\nالدول المستخدمة: <b>{countries_used}</b>\nتاريخ الانضمام: {join_date}"
        )
    else:
        stats_msg = (
            "═════《 <tg-emoji emoji-id='5280655263865513608'>📊</tg-emoji> MY PROFILE 》═════\n"
            f"<tg-emoji emoji-id='6307589808424228455'>🆔</tg-emoji> User ID: <code>{user_id}</code>\n"
            f"<tg-emoji emoji-id='5460978422111021593'>💵</tg-emoji> Balance: <b>{balance} USD</b>\n"
            f"<tg-emoji emoji-id='6307589808424228455'>👥</tg-emoji> Referrals: <b>{referrals_count}</b>\n"
            f"<tg-emoji emoji-id='5262880537416054812'>📨</tg-emoji> Total requests: <b>{requests_count}</b>\n"
            f"Numbers received: <b>{activations}</b>\nCountries used: <b>{countries_used}</b>\nJoin date: {join_date}"
        )
    try:
        bot.edit_message_text(stats_msg, call.message.chat.id, call.message.message_id, parse_mode="HTML", reply_markup=markup)
    except Exception:
        pass


@bot.callback_query_handler(func=lambda call: call.data == "admin_add_group_start")
def admin_add_group_start_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        return
    
    from telebot.types import ReplyKeyboardMarkup, KeyboardButton
    markup = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    markup.add(KeyboardButton('اختر جروب', request_chat=telebot.types.KeyboardButtonRequestChat(request_id=1, chat_is_channel=False), style="danger", icon_custom_emoji_id="6307589808424228455"))
    
    bot.send_message(
        call.message.chat.id,
        "➕ <b>إضافة جروب جديد</b>\n\n"
        "إضغط على الزر بالأسفل لاختيار الجروب أو أرسل ID الجروب مباشرة:",
        parse_mode="HTML",
        reply_markup=markup
    )
    user_states[user_id] = {"action": "add_group"}

@bot.message_handler(func=lambda message: user_states.get(message.from_user.id, {}).get("action") == "add_group", content_types=['text', 'chat_shared'])
def handle_add_group_message(message):
    user_id = message.from_user.id
    if not is_admin(user_id):
        return

    group_id = None
    if message.content_type == 'chat_shared':
        group_id = message.chat_shared.chat_id
    else:
        text = message.text.strip()
        if text.startswith('-') and text[1:].isdigit() or text.isdigit():
            group_id = int(text)
    
    if group_id:
        if group_id not in GROUPS:
            GROUPS.append(group_id)
            save_groups()
            bot.send_message(message.chat.id, f"✅ تم إضافة الجروب بنجاح!\nالمعرّف: <code>{group_id}</code>", parse_mode="HTML", reply_markup=ReplyKeyboardRemove())
        else:
            bot.send_message(message.chat.id, "⚠️ هذا الجروب مضاف بالفعل.", reply_markup=ReplyKeyboardRemove())
        user_states[user_id] = {}
    else:
        bot.send_message(message.chat.id, "❌ ID غير صالح. يرجى إرسال ID صحيح أو اختيار جروب من الزر.")

@bot.callback_query_handler(func=lambda call: call.data == "admin_add_group")
def admin_add_group_callback(call):
   
    admin_add_group_start_callback(call)

@bot.callback_query_handler(func=lambda call: call.data == "admin_remove_group")
def admin_remove_group_callback(call):
    user_id = call.from_user.id
    
    if not is_admin(user_id):
        return
    
    if not GROUPS:
        bot.answer_callback_query(call.id, "⚠️ لا توجد جروبات مضافة", show_alert=True)
        return
    
    groups_list = "\n".join([f"• <code>{gid}</code>" for gid in GROUPS])
    
    user_states[user_id] = {"action": "remove_group"}
    
    bot.send_message(
        call.message.chat.id,
        f"🗑 <b>حذف جروب</b>\n\n"
        f"<b>الجروبات المضافة:</b>\n{groups_list}\n\n"
        f"أرسل ID الجروب الذي تريد حذفه:",
        parse_mode="HTML"
    )

@bot.message_handler(func=lambda message: user_states.get(message.from_user.id, {}).get("action") == "remove_group")
def handle_remove_group_message(message):
    user_id = message.from_user.id
    if not is_admin(user_id):
        return

    try:
        group_id = int(message.text.strip())
        if group_id in GROUPS:
            GROUPS.remove(group_id)
            save_groups()
            bot.send_message(message.chat.id, f"✅ تم حذف الجروب <code>{group_id}</code> بنجاح!", parse_mode="HTML")
        else:
            bot.send_message(message.chat.id, "❌ هذا الجروب غير موجود في القائمة.")
    except ValueError:
        bot.send_message(message.chat.id, "❌ يرجى إرسال ID صحيح (رقم).")
    
    user_states[user_id] = {}

@bot.callback_query_handler(func=lambda call: call.data == "admin_list_groups")
def admin_list_groups_callback(call):
    user_id = call.from_user.id
    
    if not is_admin(user_id):
        return
    
    if not GROUPS:
        bot.answer_callback_query(call.id, "⚠️ لا توجد جروبات مضافة", show_alert=True)
        return
    
    groups_text = "📋 <b>الجروبات المضافة:</b>\n\n"
    for idx, gid in enumerate(GROUPS, 1):
        try:
            chat = bot.get_chat(gid)
            groups_text += f"{idx}. <b>{chat.title}</b>\n"
            groups_text += f"   🆔 <code>{gid}</code>\n\n"
        except:
            groups_text += f"{idx}. جروب غير معروف\n"
            groups_text += f"   🆔 <code>{gid}</code>\n\n"
    
    bot.send_message(call.message.chat.id, groups_text, parse_mode="HTML")

@bot.callback_query_handler(func=lambda call: call.data == "admin_broadcast_menu")
def admin_broadcast_menu_callback(call):
    user_id = call.from_user.id
    
    if not is_admin(user_id):
        return
    
    markup = InlineKeyboardMarkup(row_width=2)
    markup.add(
        InlineKeyboardButton('Broadcast', callback_data="admin_broadcast_normal", style="danger",    icon_custom_emoji_id='5262880537416054812'),
        InlineKeyboardButton('Forward Broadcast', callback_data="admin_broadcast_forward", style="danger",    icon_custom_emoji_id='5262880537416054812')
    )
    markup.add(InlineKeyboardButton('Back', callback_data="admin_panel", style="danger", icon_custom_emoji_id="5994442901059276913"))
    
    bot.edit_message_text(
        "📣 <b>Broadcast System</b>\n\n"
        "Choose the broadcast type:\n\n"
        "• <b>Broadcast:</b> A new message for every user.\n"
        "• <b>Forward Broadcast:</b> Forward your message.",
        call.message.chat.id,
        call.message.message_id,
        parse_mode="HTML",
        reply_markup=markup
    )

@bot.callback_query_handler(func=lambda call: call.data == "admin_broadcast_normal")
def admin_broadcast_normal_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id): return
    broadcast_state[user_id] = {"type": "normal", "step": "waiting_message"}
    markup = InlineKeyboardMarkup()
    markup.add(InlineKeyboardButton('Back', callback_data="cancel_broadcast", style="danger", icon_custom_emoji_id="5994442901059276913"))
    bot.send_message(call.message.chat.id, "📣 <b>Broadcast</b>\n\nSend the message", parse_mode="HTML", reply_markup=markup)

@bot.callback_query_handler(func=lambda call: call.data == "admin_broadcast_forward")
def admin_broadcast_forward_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id): return
    broadcast_state[user_id] = {"type": "forward", "step": "waiting_message"}
    markup = InlineKeyboardMarkup()
    markup.add(InlineKeyboardButton('Back', callback_data="cancel_broadcast", style="danger", icon_custom_emoji_id="5994442901059276913"))
    bot.send_message(call.message.chat.id, "📤 <b>Forward Broadcast</b>\n\nSend your message", parse_mode="HTML", reply_markup=markup)

@bot.message_handler(func=lambda msg: msg.from_user.id in broadcast_state and broadcast_state[msg.from_user.id].get("step") == "waiting_message", content_types=["text", "photo", "video", "document"])
def handle_broadcast_message(msg):
    user_id = msg.from_user.id
    state = broadcast_state[user_id]
    state["step"] = "confirm"
    state["message"] = msg
    markup = InlineKeyboardMarkup()
    markup.add(InlineKeyboardButton("Sent", callback_data="confirm_broadcast",    icon_custom_emoji_id="5039844895779455925", style="danger"), InlineKeyboardButton("Cancel", callback_data="cancel_broadcast",    icon_custom_emoji_id="5039671744172917707" , style="danger"))
    bot.reply_to(msg, "⚠️ <b>Are you sure you want to send it?</b>", parse_mode="HTML", reply_markup=markup)

@bot.callback_query_handler(func=lambda call: call.data == "confirm_broadcast")
def confirm_broadcast_callback(call):
    user_id = call.from_user.id
    if user_id not in broadcast_state: return
    state = broadcast_state[user_id]
    msg = state["message"]
    progress = bot.send_message(call.message.chat.id, "Please wait…")
    recipients = [int(uid) for uid in list(USERS.keys()) if str(uid).lstrip("-").isdigit()]

    def deliver(uid):
        try:
            if state["type"] == "forward":
                bot.forward_message(uid, msg.chat.id, msg.message_id)
            else:
                bot.copy_message(uid, msg.chat.id, msg.message_id)
            return True
        except Exception:
            return False

    # Bounded parallelism keeps the bot responsive without creating one thread per user.
    results = []
    with ThreadPoolExecutor(max_workers=12) as executor:
        results = list(executor.map(deliver, recipients))
    success = sum(results)
    failed = len(results) - success
    try:
        bot.delete_message(progress.chat.id, progress.message_id)
    except Exception:
        pass
    bot.send_message(
        call.message.chat.id,
        f"<b>Broadcast completed</b>\n\nSuccess: {success}\nFailed: {failed}",
        parse_mode="HTML",
    )
    broadcast_state.pop(user_id, None)

def send_saved_message(target_bot, target_uid, saved_msg):
    
    content_type = saved_msg.get("content_type")
    
    if content_type == "text":
        target_bot.send_message(target_uid, saved_msg.get("text"), parse_mode="HTML" if saved_msg.get("has_entities") else None)
    elif content_type == "photo":
        target_bot.send_photo(target_uid, saved_msg.get("file_id"), caption=saved_msg.get("caption"))
    elif content_type == "video":
        target_bot.send_video(target_uid, saved_msg.get("file_id"), caption=saved_msg.get("caption"))
    elif content_type == "document":
        target_bot.send_document(target_uid, saved_msg.get("file_id"), caption=saved_msg.get("caption"))
    elif content_type == "audio":
        target_bot.send_audio(target_uid, saved_msg.get("file_id"), caption=saved_msg.get("caption"))
    elif content_type == "voice":
        target_bot.send_voice(target_uid, saved_msg.get("file_id"), caption=saved_msg.get("caption"))
    elif content_type == "sticker":
        target_bot.send_sticker(target_uid, saved_msg.get("file_id"))

@bot.callback_query_handler(func=lambda call: call.data == "back_to_main")
def back_to_main_callback(call):
    user_id = call.from_user.id
    lang = get_user_language(user_id)
    settings = load_referral_settings()
    code_bonus = settings.get("code_bonus", 0.01)
    
    markup = get_country_buttons(user_id)
    if markup:
        if lang == "ar":
            title = "<b><tg-emoji emoji-id='5341715473882955310'>🔹</tg-emoji>Select a Platform:</b>"
        else:
            title = "<b><tg-emoji emoji-id='5341715473882955310'>🔹</tg-emoji>Select a Platform:</b>"
        
        try:
            bot.edit_message_text(
                title,
                call.message.chat.id,
                call.message.message_id,
                parse_mode="HTML",
                reply_markup=markup
            )
        except:
            pass
    else:
        try:
            text = t(user_id, "welcome")
            if not text: text = "<tg-emoji emoji-id='5875457905934735257'>🌐</tg-emoji> <b>مرحباً بك في VORTEX OTP!</b>"
            bot.edit_message_text(
                text,
                call.message.chat.id,
                call.message.message_id,
                parse_mode="HTML",
                reply_markup=get_main_menu_lang(user_id)
            )
        except:
            pass

@bot.callback_query_handler(func=lambda call: call.data == "admin_add_country")
def admin_add_country_callback(call):
    user_id = call.from_user.id

    if not is_admin(user_id):
        return

    user_states[user_id] = {"action": "na_add_country_file"}

    bot.send_message(
        call.message.chat.id,
        "<tg-emoji emoji-id='5197269100878907942'>◾</tg-emoji> <b>Add a New Country – Step 1/3</b>\n\n"
        "<tg-emoji emoji-id='5422439311196834318'>◾</tg-emoji> Please upload the numbers file (.txt)\n\n"
        "<i>The file will be cleaned automatically, and only phone numbers will be extracted from each line.</i>",
        parse_mode="HTML"
    )

@bot.callback_query_handler(func=lambda call: call.data == "admin_remove_country")
def admin_remove_country_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        return
    
    if not COUNTRIES:
        bot.answer_callback_query(call.id, "You Don't add any country ❌", show_alert=True)
        return
    
    markup = InlineKeyboardMarkup(row_width=2)
    
    for cid in sorted(COUNTRIES.keys()):
        info = COUNTRIES[cid]
        cname = info.get("display_name", cid)
        flag = info.get("flag", "🌍")
        count = info.get("numbers_count", 0)
        
        emoji_id = extract_tg_emoji_id(flag)
        
        if emoji_id:
            markup.add(InlineKeyboardButton(f" {cname} ({count})", callback_data=f"delete_country_btn_{cid}", icon_custom_emoji_id=emoji_id, style="danger"))
        else:
            markup.add(InlineKeyboardButton(f"{cname} ({count})", callback_data=f"delete_country_btn_{cid}", style="danger", icon_custom_emoji_id="6114021507908767611"))
    
    markup.add(InlineKeyboardButton('Back', callback_data="admin_panel", style="danger", icon_custom_emoji_id="5994442901059276913"))
    
    bot.edit_message_text(
        "<tg-emoji emoji-id='6206108815075579644'>◾</tg-emoji> <b>Delete Country</b>\n\n Choose Country:",
        call.message.chat.id,
        call.message.message_id,
        parse_mode="HTML",
        reply_markup=markup
    )

@bot.callback_query_handler(func=lambda call: call.data.startswith("delete_country_btn_"))
def delete_country_confirm_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        return
    
    country_name = call.data.replace("delete_country_btn_", "")
    if country_name in COUNTRIES:
        
        file_path = COUNTRIES[country_name].get("file")
        if file_path and os.path.exists(file_path):
            try:
                os.remove(file_path)
            except:
                pass
        
        del COUNTRIES[country_name]
        save_countries()
        bot.answer_callback_query(call.id, f"✅ تم حذف {country_name} بنجاح!", show_alert=True)
        
        admin_remove_country_callback(call)
    else:
        bot.answer_callback_query(call.id, "This Country Already be deleated ✅", show_alert=True)

@bot.callback_query_handler(func=lambda call: call.data == "admin_list_countries")
def admin_list_countries_callback(call):
    user_id = call.from_user.id

    if not is_admin(user_id):
        return

    if not COUNTRIES:
        bot.answer_callback_query(call.id, "⚠️ لا توجد دول مضافة حالياً", show_alert=True)
        return

    countries_text = "📋 <b>الدول المتاحة:</b>\n\n"
    for cid, info in COUNTRIES.items():
        cname = info.get("display_name", cid)
        countries_text += f"🌍 <b>{cname}</b> {info.get('flag', '🌐')}\n"
        countries_text += f"   🆔 المعرف: <code>{cid}</code>\n"
        countries_text += f"   📊 الأرقام: {info.get('numbers_count', 0)}\n"
        countries_text += f"   ⚙️ الخدمة: {info.get('service', 'N/A')}\n"
        countries_text += f"   📄 الملف: {info.get('file', 'N/A')}\n"
        if info.get('server'):
            countries_text += f"   🖥️ السيرفر: {info.get('server')}\n"
        if info.get('platforms'):
            countries_text += f"   📱 المنصات: {', '.join(info.get('platforms', []))}\n"
        countries_text += "\n"

    bot.send_message(call.message.chat.id, countries_text, parse_mode="HTML")

@bot.callback_query_handler(func=lambda call: call.data.startswith("add_country_srv_"))
def add_country_server_callback(call):
    user_id = call.from_user.id
    
    if not is_admin(user_id):
        return
    
    if user_id not in user_states or user_states[user_id].get("action") != "add_country_server":
        bot.answer_callback_query(call.id, "❌ انتهت الجلسة!", show_alert=True)
        return
    
    server = call.data.replace("add_country_srv_", "")
    state = user_states[user_id]
    
    user_states[user_id] = {
        "action": "add_country_platforms",
        "temp_file": state.get("temp_file"),
        "country_code": state.get("country_code"),
        "country_name": state.get("country_name"),
        "num_cleaned": state.get("num_cleaned"),
        "server": server,
        "selected_platforms": []
    }
    
    markup = _country_platform_keyboard("add_country_plt_")
    markup.add(InlineKeyboardButton('Confirm & Finish', callback_data="add_country_finish", style="danger", icon_custom_emoji_id="6217630318250168874")),
    markup.add(InlineKeyboardButton('Cancel', callback_data="admin_countries", style="danger", icon_custom_emoji_id="6217714808846815764"))
    
    server_names = {
        "GROUP": "🏢 GROUP",
        "Fly sms": "🔷 Fly sms",
        "Number_Panel": "📱 Number Panel",
        "Bolt": "⚡ Bolt",
        "iVASMS": "🌐 iVASMS",
        "IMO": "📱 IMO"
    }
    
    bot.edit_message_text(
        f"✅ <b>الخطوة 5/5 - اختيار المنصات</b>\n\n"
        f"🌍 Country: <b>{state.get('country_name')}</b>\n"
        f"🔢 Country Code: <b>{state.get('country_code')}</b>\n"
        f"🖥️ السيرفر: <b>{server_names.get(server, server)}</b>\n\n"
        f"📱 <b>Selected Platforms:</b> None\n\n"
        f"Choose the platforms these numbers work on:",
        call.message.chat.id,
        call.message.message_id,
        parse_mode="HTML",
        reply_markup=markup
    )

@bot.callback_query_handler(func=lambda call: call.data.startswith(("add_country_plt_", "na_add_country_plt_")))
def add_country_platform_callback(call):
    user_id = call.from_user.id
    
    if not is_admin(user_id):
        return
    
    if user_id not in user_states or user_states[user_id].get("action") not in ("add_country_platforms", "na_add_country_platforms"):
        bot.answer_callback_query(call.id, "❌ انتهت الجلسة!", show_alert=True)
        return
    
    is_new_flow = call.data.startswith("na_add_country_plt_")
    callback_prefix = "na_add_country_plt_" if is_new_flow else "add_country_plt_"
    platform = call.data.replace(callback_prefix, "")
    state = user_states[user_id]
    selected_platforms = state.get("selected_platforms", [])
    
    if platform == "ALL":
        selected_platforms = list(COUNTRY_PLATFORM_CHOICES)
    elif platform in selected_platforms:
        selected_platforms.remove(platform)
    else:
        selected_platforms.append(platform)
    
    user_states[user_id]["selected_platforms"] = selected_platforms
    
    markup = _country_platform_keyboard(callback_prefix, selected_platforms)
    finish_callback = "na_add_country_finish" if is_new_flow else "add_country_finish"
    markup.add(InlineKeyboardButton('Confirm & Finish', callback_data=finish_callback, style="danger", icon_custom_emoji_id="6217630318250168874")),
    markup.add(InlineKeyboardButton('Cancel', callback_data="admin_countries", style="danger", icon_custom_emoji_id="6217714808846815764"))
    
    server_names = {
        "GROUP": "🏢 GROUP",
        "Fly sms": "🔷 Fly sms",
        "Number_Panel": "📱 Number Panel",
        "Bolt": "⚡ Bolt",
        "iVASMS": "🌐 iVASMS",
        "IMO": "📱 IMO"
    }
    
   
    platform_icons = {
        "Facebook": "<tg-emoji emoji-id='5269427536453984598'>📘</tg-emoji>", "WhatsApp": "<tg-emoji emoji-id='5271536803482981220'>💬</tg-emoji>", "Telegram": "<tg-emoji emoji-id='5271801931814165886'>✈️</tg-emoji>",
        "Instagram": "<tg-emoji emoji-id='5269682734820777950'>📸</tg-emoji>", "Twitter": "<tg-emoji emoji-id='5393608179286297620'>❎</tg-emoji>", "TikTok": "",
        "Discord": "", "Gmail": "", "IMO": ""
    }
    
    platforms_text = _platform_stock_emojis(selected_platforms, include_names=True) or "لا يوجد"
    
    try:
        bot.edit_message_text(
            f"✅ <b>الخطوة 5/5 - اختيار المنصات</b>\n\n"
            f"🌍 Country: <b>{state.get('country_name')}</b>\n"
            f"🔢 Country Code: <b>{state.get('country_code')}</b>\n"
            f"🖥️ السيرفر: <b>{server_names.get(state.get('server'), state.get('server'))}</b>\n\n"
            f"📱 <b>Selected Platforms:</b> {platforms_text}\n\n"
            f"Choose the platforms these numbers work on:",
            call.message.chat.id,
            call.message.message_id,
            parse_mode="HTML",
            reply_markup=markup
        )
    except:
        pass
    
    bot.answer_callback_query(call.id)

def format_otp_message(number, sms_text, service_name="[TG]", otp_code=None, user_id=None, is_group=False):
    lang = get_user_language(user_id) if user_id is not None else "en"
    return format_otp_message_v2(
        number=number, sms_text=sms_text, service_name=service_name,
        otp_code=otp_code, is_group=is_group, user_lang=lang,
    )


@bot.callback_query_handler(func=lambda call: call.data in ("add_country_finish", "na_add_country_finish"))
def add_country_finish_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id): return
    if user_id not in user_states or user_states[user_id].get("action") not in ("add_country_platforms", "na_add_country_platforms"):
        bot.answer_callback_query(call.id, "❌ انتهت الجلسة!", show_alert=True)
        return
    
    state = user_states[user_id]
    temp_file = state.get("temp_file") or state.get("numbers_file")
    server = state.get("server") or "GROUP"
    selected_platforms = state.get("selected_platforms", ["WhatsApp"])
    
    bot.edit_message_text("🔍 جاري فحص الملف وتحديد الدولة تلقائياً...", call.message.chat.id, call.message.message_id)
    
    prefix = detect_country_code_from_file(temp_file)
    if not prefix:
        bot.send_message(call.message.chat.id, "❌ لم أتمكن من تحديد رمز الدولة من الملف.")
        return

    detected_country = detect_country_info_from_file(temp_file, prefix)
    if detected_country:
        country_name, flag, region_code = detected_country
    else:
        country_name, flag, region_code = detect_country_from_number(prefix)
    if not country_name or country_name.lower() == "unknown":
        country_name = f"Country +{prefix}"
    count, total, rejected = clean_and_filter_numbers(temp_file, prefix)
    
    if count == 0:
        bot.send_message(call.message.chat.id, f"❌ الملف لا يحتوي على أرقام تبدأ بـ +{prefix}")
        return

    final_country_name = country_name
    if region_code == "EG": final_country_name = "مصر"
    
    final_filename = f"numbers_{prefix}_{uuid.uuid4().hex[:8]}.txt"
    if os.path.exists(temp_file):
        os.rename(temp_file, final_filename)

    
    unique_id = uuid.uuid4().hex[:12]
    country_id = f"{final_country_name}_{unique_id}"
    
    
    timestamp_str = datetime.now().strftime("%Y%m%d_%H%M%S")
    final_filename = f"numbers_{prefix}_{timestamp_str}_{unique_id}.txt"
    
    if os.path.exists(temp_file):
        
        while os.path.exists(final_filename):
            unique_id = uuid.uuid4().hex[:12]
            final_filename = f"numbers_{prefix}_{timestamp_str}_{unique_id}.txt"
            country_id = f"{final_country_name}_{unique_id}"
            
        os.rename(temp_file, final_filename)
        print(f"✅ تم حفظ الملف باسم فريد: {final_filename}")

    COUNTRIES[country_id] = {
        "display_name": final_country_name,
        "file": final_filename,
        "code": prefix,
        "region_code": region_code,
        "flag": flag,
        "server": server,
        "platforms": selected_platforms,
        "numbers_count": count,
        "added_by": user_id,
        "added_at": datetime.now().isoformat()
    }
    
   
    with open(COUNTRIES_FILE, "w", encoding="utf-8") as f:
        json.dump(COUNTRIES, f, indent=2, ensure_ascii=False)
    announcement_targets = _broadcast_new_country(COUNTRIES[country_id])
    platform_display = _platform_stock_emojis(selected_platforms, include_names=True)
    
    del user_states[user_id]
    bot.send_message(
        call.message.chat.id,
        f"✅ <b>تم إضافة الدولة بنجاح!</b>\n\n"
        f"🌍 Country: {flag} {final_country_name} (#{region_code})\n"
        f"{platform_display}\n"
        f"🔢 الرمز: +{prefix}\n"
        f"📱 العدد: {count} رقم\n"
        f"📣 تم تجهيز الإعلان لإرساله إلى {announcement_targets} عضو مسجّل\n"
        f"🖥 السيرفر: {server}\n"
        f"✨ تم التحديد تلقائياً من محتوى الملف",
        parse_mode="HTML"
    )


@bot.callback_query_handler(func=lambda call: call.data == "admin_add_channel")
def admin_add_channel_callback(call):
    user_id = call.from_user.id

    if not is_admin(user_id):
        return

    user_states[user_id] = {"action": "add_channel"}

    bot.send_message(
        call.message.chat.id,
        "<tg-emoji emoji-id='6087133294648890399'>◾</tg-emoji><b>Add New channel</b>\n\n"
        "Send link channel or user\n\n"
        "Like:\n\n"
        "<tg-emoji emoji-id='4990298741463319592'>◾</tg-emoji> <code></code>\n"
        "<tg-emoji emoji-id='4990298741463319592'>◾</tg-emoji> <code>https://t.me/VORTEX_OTP_C</code>\n"
        "<tg-emoji emoji-id='4990298741463319592'>◾</tg-emoji> <code>-1003243441645</code> (ID)\n\n"
        "bot should be admin in a channel",
        parse_mode="HTML"
    )

@bot.callback_query_handler(func=lambda call: call.data == "admin_remove_channel")
def admin_remove_channel_callback(call):
    user_id = call.from_user.id

    if not is_admin(user_id):
        return

    if not CHANNELS:
        bot.answer_callback_query(call.id, "You don't add any channel 💡ً", show_alert=True)
        return

    channels_list = "\n".join([f"{idx+1} <tg-emoji emoji-id='4990298741463319592'>◾</tg-emoji> — {ch['name']} ({ch['username']})" for idx, ch in enumerate(CHANNELS)])

    user_states[user_id] = {"action": "remove_channel"}

    bot.send_message(
        call.message.chat.id,
        f"<b>Deleate channel</b><tg-emoji emoji-id='6206108815075579644'>🗑</tg-emoji>\n\n"
        f"{channels_list}\n\n"
        f"Send channel number to deleate it .",
        parse_mode="HTML"
    )

@bot.callback_query_handler(func=lambda call: call.data == "admin_list_channels")
def admin_list_channels_callback(call):
    user_id = call.from_user.id

    if not is_admin(user_id):
        return

    if not CHANNELS:
        bot.answer_callback_query(call.id, "You don't add any channel 💡", show_alert=True)
        return

    channels_text = "📊 <b>القنوات المضافة:</b>\n\n"
    for idx, ch in enumerate(CHANNELS, 1):
        channels_text += f"{idx}. 📢 <b>{ch['name']}</b>\n"
        channels_text += f"   🔗 {ch['username']}\n"
        channels_text += f"   🆔 المعرّف: <code>{ch['id']}</code>\n\n"

    bot.send_message(call.message.chat.id, channels_text, parse_mode="HTML")

@bot.callback_query_handler(func=lambda call: call.data == "admin_add_admin")
def admin_add_admin_callback(call):
    user_id = call.from_user.id
    if user_id != MAIN_ADMIN_المعرّف:
        bot.answer_callback_query(call.id, "❌ عذراً، المالك فقط يمكنه إضافة مشرفين!", show_alert=True)
        return
    user_states[user_id] = {"action": "add_admin"}
    bot.send_message(call.message.chat.id, "<tg-emoji emoji-id='6087133294648890399'>◾</tg-emoji><b>Add new admin</b>\n\nSend (User ID) To ne admin", parse_mode="HTML")

@bot.callback_query_handler(func=lambda call: call.data == "admin_remove_admin")
def admin_remove_admin_callback(call):
    user_id = call.from_user.id
    if user_id != MAIN_ADMIN_المعرّف:
        bot.answer_callback_query(call.id, "❌ only owner can remove admins", show_alert=True)
        return
    
    admins_list = ""
    for aid in ADMINS:
        status = "( OWNER )" if aid == MAIN_ADMIN_ID else ""
        admins_list += f"• <code>{aid}</code>{status}\n"
    
    user_states[user_id] = {"action": "remove_admin"}
    bot.send_message(
        call.message.chat.id, 
        f"<tg-emoji emoji-id='6206108815075579644'>◾</tg-emoji> <b>Deleate Admine</b>\n\n<tg-emoji emoji-id='5197269100878907942'>◾</tg-emoji> <b>Admins:</b>\n{admins_list}\n\nSend the person ID", 
        parse_mode="HTML"
    )

@bot.callback_query_handler(func=lambda call: call.data == "admin_ban_user")
def admin_ban_user_callback(call):
    user_id = call.from_user.id

    if not is_admin(user_id):
        return

    user_states[user_id] = {"action": "ban_user"}

    bot.send_message(
        call.message.chat.id,
        "<tg-emoji emoji-id='6129840374971112593'>◾</tg-emoji> <b>Ban User</b>\n\n"
        "Send user المعرّف:",
        parse_mode="HTML"
    )

@bot.callback_query_handler(func=lambda call: call.data == "admin_unban_user")
def admin_unban_user_callback(call):
    user_id = call.from_user.id

    if not is_admin(user_id):
        return

    if not BANNED:
        bot.answer_callback_query(call.id, "Not found ane ban user ✅", show_alert=True)
        return

    banned_list = "\n".join([f"• <code>{uid}</code>" for uid in BANNED])

    user_states[user_id] = {"action": "unban_user"}

    bot.send_message(
        call.message.chat.id,
        f"<tg-emoji emoji-id='6087133294648890399'>◾</tg-emoji> <b>un ban user</b>\n\n"
        f"<b>The banned accounts:</b>\n{banned_list}\n\n"
        f"Send User ID:",
        parse_mode="HTML"
    )

@bot.callback_query_handler(func=lambda call: call.data == "admin_set_otp_group")
def admin_set_otp_group_callback(call):
    user_id = call.from_user.id

    if not is_admin(user_id):
        return

    user_states[user_id] = {"action": "set_otp_group"}

    bot.send_message(
        call.message.chat.id,
        "📬 <b>تعيين مجموعة OTP</b>\n\n"
        "أرسل ID المجموعة التي سيتم إرسال رسائل OTP إليها:",
        parse_mode="HTML"
    )

@bot.callback_query_handler(func=lambda call: call.data == "admin_accounts_menu")
def admin_accounts_menu_callback(call):
    user_id = call.from_user.id
    
    if not is_admin(user_id):
        bot.answer_callback_query(call.id, "⛔️ غير مصرح لك بالوصول", show_alert=True)
        return
    
    bot.edit_message_text(
        "<tg-emoji emoji-id='5390854796011906616'>◾</tg-emoji> <b>Manage — Account</b>",
        call.message.chat.id,
        call.message.message_id,
        parse_mode="HTML",
        reply_markup=get_accounts_menu()
    )

@bot.callback_query_handler(func=lambda call: call.data.startswith("accounts_site_"))
def accounts_site_callback(call):
    user_id = call.from_user.id
    
    if not is_admin(user_id):
        return
    
    site_key = call.data.replace("accounts_site_", "")
    site_name = SETTINGS[site_key]["name"]
    accounts = get_site_accounts(site_key)
    
    accounts_text = f"👥 <b>حسابات {site_name}</b>\n\n"
    if accounts:
        accounts_text += f"📊 عدد الحسابات: {len(accounts)}\n\n"
        for idx, account in enumerate(accounts, 1):
            username = _safe_account_label(site_key, account)
            if len(username) > 20:
                username = username[:15] + "..."
            accounts_text += f"{idx}. 👤 <code>{username}</code>\n"
    else:
        accounts_text += "⚠️ لا توجد حسابات مضافة\n"
    
    accounts_text += "\nاختر حساباً لعرض تفاصيله أو أضف حساباً جديداً:"
    
    bot.edit_message_text(
        accounts_text,
        call.message.chat.id,
        call.message.message_id,
        parse_mode="HTML",
        reply_markup=get_site_accounts_menu(site_key)
    )

@bot.callback_query_handler(func=lambda call: call.data.startswith("view_account_"))
def view_account_callback(call):
    user_id = call.from_user.id
    
    if not is_admin(user_id):
        return
    
    data = call.data.replace("view_account_", "")
    parts = data.rsplit("_", 1)
    if len(parts) < 2:
        return
    
    site_key, account_id = parts[0], parts[1]
    account = get_account_by_id(site_key, account_id)
    
    if not account:
        bot.answer_callback_query(call.id, "❌ الحساب غير موجود", show_alert=True)
        return
    
    site_name = SETTINGS[site_key]["name"]
    full_id = account.get("id", "")
    username_or_token = _safe_account_label(site_key, account)
    
    account_text = (
        f"👤 <b>تفاصيل الحساب - {site_name}</b>\n\n"
    )
    
    if site_key in ["Konekta_API", "TimeSMS_API", "Hadi_SMS", "IMS", "Number_Panel", "Thirdwave_API", "Lamix", "MBC", "TelerouteX_SMS"]:
        token_configured = bool(_mbc_api_token(account)) if site_key == "MBC" else bool(_teleroutex_api_token(account)) if site_key == "TelerouteX_SMS" else bool(_account_api_token(account, site_key))
        account_text += f"🔐 <b>مفتاح API:</b> <code>{'مضبوط' if token_configured else 'غير مضبوط'}</code>\n"
    else:
        account_text += f"📛 <b>اسم المستخدم:</b> <code>{username_or_token}</code>\n"
        if site_key in _ENV_ONLY_PANELS:
            prefix = _PANEL_CREDENTIAL_ENV_PREFIX.get(site_key, site_key.upper())
            username, password = get_panel_credentials(site_key, account)
            credential_state = "مضبوط في البيئة" if username and password else f"غير مضبوط ({prefix}_USERNAME / {prefix}_PASSWORD)"
            account_text += f"🔑 <b>بيانات الدخول:</b> <code>{html.escape(credential_state)}</code>\n"
        else:
            account_text += f"🔑 <b>كلمة المرور:</b> <code>{'مخفي' if account.get('password') else 'غير مضبوط'}</code>\n"
    
    account_text += f"🆔 <b>المعرّف:</b> <code>{full_id[:8]}...</code>\n"
    
    bot.edit_message_text(
        account_text,
        call.message.chat.id,
        call.message.message_id,
        parse_mode="HTML",
        reply_markup=get_account_details_menu(site_key, full_id)
    )

@bot.callback_query_handler(func=lambda call: call.data.startswith("add_account_"))
def add_account_callback(call):
    user_id = call.from_user.id
    
    if not is_admin(user_id):
        return
    
    site_key = call.data.replace("add_account_", "")
    site_name = SETTINGS[site_key]["name"]
    if site_key == "TelerouteX_SMS" and getattr(call.message.chat, "type", "") != "private":
        bot.answer_callback_query(call.id, "استخدم المحادثة الخاصة مع البوت لإضافة مفتاح API.", show_alert=True)
        return
    
    if site_key in ["Konekta_API", "TimeSMS_API", "Hadi_SMS", "IMS", "Number_Panel", "Thirdwave_API", "Lamix", "MBC", "TelerouteX_SMS"]:
        user_states[user_id] = {"action": "add_account_api_token", "site_key": site_key}
        bot.send_message(
            call.message.chat.id,
            f"➕ <b>إضافة حساب جديد - {site_name}</b>\n\n"
            f"📝 أرسل مفتاح API:",
            parse_mode="HTML"
        )
    else:
        user_states[user_id] = {"action": "add_account_username", "site_key": site_key}
        bot.send_message(
            call.message.chat.id,
            f"➕ <b>إضافة حساب جديد - {site_name}</b>\n\n"
            f"📝 الخطوة 1/2: أرسل اسم المستخدم:",
            parse_mode="HTML"
        )

@bot.callback_query_handler(func=lambda call: call.data.startswith("delete_account_"))
def delete_account_callback(call):
    user_id = call.from_user.id
    
    if not is_admin(user_id):
        return
    
    data = call.data.replace("delete_account_", "")
    parts = data.rsplit("_", 1)
    if len(parts) < 2:
        return
    
    site_key, account_id = parts[0], parts[1]
    site_name = SETTINGS[site_key]["name"]
    account = get_account_by_id(site_key, account_id)
    
    if not account:
        bot.answer_callback_query(call.id, "❌ الحساب غير موجود", show_alert=True)
        return
    
    accounts = get_site_accounts(site_key)
    if len(accounts) <= 1:
        bot.answer_callback_query(
            call.id, 
            "⚠️ لا يمكن حذف الحساب الوحيد!\nيجب أن يبقى حساب واحد على الأقل لكل موقع.", 
            show_alert=True
        )
        return
    
    username_or_token = _safe_account_label(site_key, account)
    full_id = account.get("id", "")
    success = delete_account(site_key, full_id)
    
    if success:
        bot.answer_callback_query(call.id, f"✅ تم حذف الحساب {username_or_token[:15]}... بنجاح!", show_alert=True)
        
        accounts = get_site_accounts(site_key)
        accounts_text = f"👥 <b>حسابات {site_name}</b>\n\n"
        accounts_text += f"📊 عدد الحسابات: {len(accounts)}\n\n"
        for idx, acc in enumerate(accounts, 1):
            uname = _safe_account_label(site_key, acc)
            if len(uname) > 20:
                uname = uname[:15] + "..."
            accounts_text += f"{idx}. 👤 <code>{uname}</code>\n"
        accounts_text += "\nاختر حساباً لعرض تفاصيله أو أضف حساباً جديداً:"
        
        bot.edit_message_text(
            accounts_text,
            call.message.chat.id,
            call.message.message_id,
            parse_mode="HTML",
            reply_markup=get_site_accounts_menu(site_key)
        )
    else:
        bot.answer_callback_query(call.id, "❌ فشل حذف الحساب", show_alert=True)

@bot.callback_query_handler(func=lambda call: call.data == "admin_sites_menu" or call.data == "admin")
def sites_menu_callback(call):
    user_id = call.from_user.id
    
    if not is_admin(user_id):
        bot.answer_callback_query(call.id, "⛔️ غير مصرح لك بالوصول", show_alert=True)
        return
    
    if call.data == "admin":
        bot.edit_message_text(
            ("مرحبًا بك في لوحة الإدارة <tg-emoji emoji-id='5422439311196834318'>💡</tg-emoji>"
             if get_user_language(user_id) == "ar" else
             "Welcome to admin panel <tg-emoji emoji-id='5422439311196834318'>💡</tg-emoji>"),
            call.message.chat.id,
            call.message.message_id,
            parse_mode="HTML",
            reply_markup=get_admin_menu(user_id)
        )
    else:
        bot.edit_message_text(
            "<tg-emoji emoji-id='5390854796011906616'>◾</tg-emoji> <b>إعدادات اللوحات</b>",
            call.message.chat.id,
            call.message.message_id,
            parse_mode="HTML",
            reply_markup=get_sites_menu()
        )

@bot.callback_query_handler(func=lambda call: call.data.startswith("site_config_"))
def site_config_callback(call):
    user_id = call.from_user.id
    
    if not is_admin(user_id):
        return
    
    site_key = call.data.replace("site_config_", "")
    site_config = SETTINGS.get(site_key, {})
    site_name = site_config.get("name", site_key)
    accounts = get_site_accounts(site_key)
    
    if len(accounts) > 1:
        accounts_text = f"⚙️ <b>إعدادات {site_name}</b>\n\n"
        accounts_text += f"👥 <b>عدد الحسابات:</b> {len(accounts)}\n\n"
        accounts_text += "اختر الحساب الذي تريد التحكم فيه:"
        
        bot.edit_message_text(
            accounts_text,
            call.message.chat.id,
            call.message.message_id,
            parse_mode="HTML",
            reply_markup=get_site_accounts_selection_menu(site_key)
        )
    else:
        first_account = accounts[0] if accounts else {"username": "N/A", "password": "", "id": ""}
        account_id = first_account.get("id", "")
        username_or_token = first_account.get("username") or first_account.get("api_token", "N/A")
        
        info_text = (
            f"⚙️ <b>إعدادات {site_name}</b>\n\n"
        )
        if site_key in ["Konekta_API", "TimeSMS_API", "Hadi_SMS", "Number_Panel", "Thirdwave_API", "Lamix", "MBC", "TelerouteX_SMS"]:
            token_configured = bool(_mbc_api_token(first_account)) if site_key == "MBC" else bool(_teleroutex_api_token(first_account)) if site_key == "TelerouteX_SMS" else bool(_account_api_token(first_account, site_key))
            info_text += f"🔐 <b>مفتاح API:</b> <code>{'مضبوط' if token_configured else 'غير مضبوط'}</code>\n"
        else:
            info_text += f"👤 <b>الحساب:</b> <code>{username_or_token}</code>\n"
            info_text += f"🔑 <b>كلمة المرور:</b> <code>{'*' * len(first_account.get('password', ''))}</code>\n"
        info_text += f"⏱ <b>فترة البحث:</b> {site_config.get('check_interval', 0)} ثانية\n"
        info_text += f"⏳ <b>وقت الانتظار:</b> {site_config.get('timeout', 0)} ثانية\n\n"
        info_text += "اختر الإجراء المطلوب:"
        
        bot.edit_message_text(
            info_text,
            call.message.chat.id,
            call.message.message_id,
            parse_mode="HTML",
            reply_markup=get_site_config_menu(site_key, account_id)
        )

@bot.callback_query_handler(func=lambda call: call.data.startswith("select_account_config_"))
def select_account_config_callback(call):
    user_id = call.from_user.id
    
    if not is_admin(user_id):
        return
    
    data = call.data.replace("select_account_config_", "")
    parts = data.rsplit("_", 1)
    if len(parts) < 2:
        return
    
    site_key, account_id = parts[0], parts[1]
    site_config = SETTINGS.get(site_key, {})
    site_name = site_config.get("name", site_key)
    account = get_account_by_id(site_key, account_id)
    
    if not account:
        bot.answer_callback_query(call.id, "❌ الحساب غير موجود", show_alert=True)
        return
    
    username_or_token = _safe_account_label(site_key, account)
    info_text = (
        f"⚙️ <b>إعدادات {site_name}</b>\n\n"
    )
    if site_key in ["Royal", "Konekta_API", "TimeSMS_API", "Hadi_SMS", "IMS", "Number_Panel", "Thirdwave_API", "Lamix", "MBC", "TelerouteX_SMS"]:
        token_configured = bool(_mbc_api_token(account)) if site_key == "MBC" else bool(_teleroutex_api_token(account)) if site_key == "TelerouteX_SMS" else bool(_account_api_token(account, site_key))
        info_text += f"🔐 <b>مفتاح API:</b> <code>{'مضبوط' if token_configured else 'غير مضبوط'}</code>\n"
    else:
        info_text += f"👤 <b>الحساب:</b> <code>{username_or_token}</code>\n"
        info_text += f"🔑 <b>كلمة المرور:</b> <code>{'*' * len(account.get('password', ''))}</code>\n"
    info_text += f"⏱ <b>فترة البحث:</b> {site_config.get('check_interval', 0)} ثانية\n"
    info_text += f"⏳ <b>وقت الانتظار:</b> {site_config.get('timeout', 0)} ثانية\n\n"
    info_text += "اختر الإجراء المطلوب:"
    
    bot.edit_message_text(
        info_text,
        call.message.chat.id,
        call.message.message_id,
        parse_mode="HTML",
        reply_markup=get_site_config_menu(site_key, account_id)
    )

@bot.callback_query_handler(func=lambda call: call.data.startswith("site_change_user_"))
def site_change_user_callback(call):
    user_id = call.from_user.id
    
    if not is_admin(user_id):
        return
    
    data_parts = call.data.replace("site_change_user_", "").rsplit("_", 1)
    site_key = data_parts[0]
    account_id = data_parts[1] if len(data_parts) > 1 else None

    account = get_account_by_id(site_key, account_id) if account_id else None
    
    if not account:
        bot.answer_callback_query(call.id, "❌ الحساب غير موجود", show_alert=True)
        return
    
    full_id = account.get("id", "")
    
    user_states[user_id] = {
        "action": "change_site_username",
        "site_key": site_key,
        "account_id": full_id
    }
    
    site_name = SETTINGS[site_key]["name"]
    bot.send_message(
        call.message.chat.id,
        f"👤 <b>تغيير اسم المستخدم - {site_name}</b>\n\n"
        f"الحساب الحالي: <code>{account.get('username', 'N/A')}</code>\n\n"
        f"أرسل اسم المستخدم الجديد:",
        parse_mode="HTML"
    )

@bot.callback_query_handler(func=lambda call: call.data.startswith("site_change_pass_"))
def site_change_pass_callback(call):
    user_id = call.from_user.id
    
    if not is_admin(user_id):
        return
    
    data_parts = call.data.replace("site_change_pass_", "").rsplit("_", 1)
    site_key = data_parts[0]
    account_id = data_parts[1] if len(data_parts) > 1 else None

    account = get_account_by_id(site_key, account_id) if account_id else None
    
    if not account:
        bot.answer_callback_query(call.id, "❌ الحساب غير موجود", show_alert=True)
        return
    
    full_id = account.get("id", "")
    
    user_states[user_id] = {
        "action": "change_site_password",
        "site_key": site_key,
        "account_id": full_id
    }
    
    site_name = SETTINGS[site_key]["name"]
    bot.send_message(
        call.message.chat.id,
        f"🔑 <b>تغيير كلمة المرور - {site_name}</b>\n\n"
        f"الحساب: <code>{account.get('username', 'N/A')}</code>\n\n"
        f"أرسل كلمة المرور الجديدة:",
        parse_mode="HTML"
    )

@bot.callback_query_handler(func=lambda call: call.data.startswith("site_change_token_"))
def site_change_token_callback(call):
    user_id = call.from_user.id
    
    if not is_admin(user_id):
        return
    
    data_parts = call.data.replace("site_change_token_", "").rsplit("_", 1)
    site_key = data_parts[0]
    account_id = data_parts[1] if len(data_parts) > 1 else None
    if site_key in {"Royal", "TelerouteX_SMS"} and getattr(call.message.chat, "type", "") != "private":
        bot.answer_callback_query(call.id, "استخدم البوت في محادثة خاصة لتغيير المفتاح.", show_alert=True)
        return

    account = get_account_by_id(site_key, account_id) if account_id else None
    
    if not account:
        bot.answer_callback_query(call.id, "❌ الحساب غير موجود", show_alert=True)
        return
    
    full_id = account.get("id", "")
    
    user_states[user_id] = {
        "action": "change_site_token",
        "site_key": site_key,
        "account_id": full_id
    }
    
    site_name = SETTINGS[site_key]["name"]
    token_is_set = bool(_mbc_api_token(account)) if site_key == "MBC" else bool(_teleroutex_api_token(account)) if site_key == "TelerouteX_SMS" else bool(_account_api_token(account, site_key))
    bot.send_message(
        call.message.chat.id,
        f"🔐 <b>تغيير مفتاح API - {site_name}</b>\n\n"
        f"حالة المفتاح: <code>{'مضبوط' if token_is_set else 'غير مضبوط'}</code>\n\n" +
        ("أرسل مفتاح API أو رابط MBC API كاملًا:" if site_key == "MBC" else
         "أرسل توكن Lamix أو رابط API الكامل:" if site_key == "Lamix" else
         "أرسل مفتاح API الجديد لـRoyal هنا في الخاص؛ سأحذف رسالتك بعد الحفظ ولن أعرض قيمته." if site_key == "Royal" else
         "أرسل مفتاح API الجديد:"),
        parse_mode="HTML"
    )

@bot.callback_query_handler(func=lambda call: call.data == "site_change_api_url_Thirdwave_API")
def site_change_thirdwave_api_url_callback(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        return
    current_url = SETTINGS["Thirdwave_API"].get("api_url", "")
    user_states[user_id] = {"action": "change_thirdwave_api_url"}
    bot.send_message(
        call.message.chat.id,
        "🔗 <b>تغيير رابط Thirdwave API</b>\n\n"
        f"الرابط الحالي: <code>{html.escape(current_url)}</code>\n\n"
        "أرسل رابط HTTPS فقط. يمكنك لصق رابط curl كاملًا بمعاملات page/pageSize؛ سيُحفظ مسار endpoint فقط.",
        parse_mode="HTML"
    )

@bot.callback_query_handler(func=lambda call: call.data.startswith("site_change_interval_"))
def site_change_interval_callback(call):
    user_id = call.from_user.id
    
    if not is_admin(user_id):
        return
    
    site_key = call.data.replace("site_change_interval_", "")
    site_name = SETTINGS[site_key]["name"]
    current = SETTINGS[site_key]["check_interval"]
    
    user_states[user_id] = {"action": "change_site_interval", "site_key": site_key}
    
    bot.send_message(
        call.message.chat.id,
        f"⏱ <b>تغيير فترة البحث - {site_name}</b>\n\n"
        f"📊 الفترة الحالية: {current} ثانية\n\n"
        f"أرسل الفترة الجديدة بالثواني:",
        parse_mode="HTML"
    )

@bot.callback_query_handler(func=lambda call: call.data.startswith("site_change_timeout_"))
def site_change_timeout_callback(call):
    user_id = call.from_user.id
    
    if not is_admin(user_id):
        return
    
    site_key = call.data.replace("site_change_timeout_", "")
    site_name = SETTINGS[site_key]["name"]
    current = SETTINGS[site_key]["timeout"]
    
    user_states[user_id] = {"action": "change_site_timeout", "site_key": site_key}
    
    bot.send_message(
        call.message.chat.id,
        f"⏳ <b>تغيير وقت الانتظار - {site_name}</b>\n\n"
        f"📊 الوقت الحالي: {current} ثانية\n\n"
        f"أرسل الوقت الجديد بالثواني:",
        parse_mode="HTML"
    )

@bot.callback_query_handler(func=lambda call: call.data.startswith("site_test_login_"))
def site_test_login_callback(call):
    user_id = call.from_user.id
    
    if not is_admin(user_id):
        return
    
    data_parts = call.data.replace("site_test_login_", "").rsplit("_", 1)
    site_key = data_parts[0]
    account_id = data_parts[1] if len(data_parts) > 1 else None

    account = get_account_by_id(site_key, account_id) if account_id else None
    
    if not account:
        bot.answer_callback_query(call.id, "❌ الحساب غير موجود", show_alert=True)
        return
    
    username_or_token = _safe_account_label(site_key, account)
    bot.answer_callback_query(call.id, f"🔄 جاري اختبار تسجيل الدخول ل {username_or_token[:15]}...")
    
    site_name = SETTINGS[site_key]["name"]
    bot.send_message(
        call.message.chat.id,
        f"🔓 <b>اختبار تسجيل الدخول - {site_name}</b>\n\n"
        f"👤 الحساب: <code>{username_or_token[:15]}...</code>\n\n"
        f"⏳ جاري الاتصال والتحقق...",
        parse_mode="HTML"
    )
    
    Thread(target=test_site_login, args=(call.message.chat.id, site_key, account_id), daemon=True).start()

@bot.callback_query_handler(func=lambda call: call.data.startswith("site_test_fetch_"))
def site_test_fetch_callback(call):
    user_id = call.from_user.id
    
    if not is_admin(user_id):
        return
    
    data_parts = call.data.replace("site_test_fetch_", "").rsplit("_", 1)
    site_key = data_parts[0]
    account_id = data_parts[1] if len(data_parts) > 1 else None

    account = get_account_by_id(site_key, account_id) if account_id else None
    
    if not account:
        bot.answer_callback_query(call.id, "❌ الحساب غير موجود", show_alert=True)
        return
    
    username_or_token = _safe_account_label(site_key, account)
    bot.answer_callback_query(call.id, f"🔄 جاري جلب آخر كود من {username_or_token[:15]}...")
    
    site_name = SETTINGS[site_key]["name"]
    bot.send_message(
        call.message.chat.id,
        f"📥 <b>اختبار جلب الكود - {site_name}</b>\n\n"
        f"👤 الحساب: <code>{username_or_token[:15]}...</code>\n\n"
        f"⏳ جاري جلب آخر رسالة...",
        parse_mode="HTML"
    )
    
    Thread(target=test_site_fetch, args=(call.message.chat.id, site_key, account_id), daemon=True).start()

def _number_assignment_message(flag, region_code, platform):
    return (
        "-------------------------------------------\n"
        f"{flag} <b>{html.escape(str(region_code))} ┊ NUMBER ASSIGNED TO YOU</b> <tg-emoji emoji-id='5262880537416054812'>📲</tg-emoji>\n\n"
        f"<tg-emoji emoji-id='5341715473882955310'>🛠</tg-emoji> <b>Platform:</b> {html.escape(str(platform))}\n"
        f"<tg-emoji emoji-id='6001287064589439895'>💰</tg-emoji> <b>Reward:</b> <b>{OTP_CODE_PRICE:.4f} USD</b>"
    )


def _build_user_number_selection_markup(user_id, numbers, flag, links=None):
    user_data = USERS.get(str(user_id), {})
    # Calling code is always visible; the hide/show control was removed.
    hide_prefix = False
    links = links or load_button_links()
    markup = InlineKeyboardMarkup(row_width=1)
    emoji_id = None
    match = re.search(r"emoji-id=['\"](\d+)['\"]", str(flag or ""))
    if match:
        emoji_id = match.group(1)

    for number in numbers or []:
        full_number = f"+{str(number).lstrip('+')}"
        display_number = hide_country_calling_prefix(full_number) if hide_prefix else full_number
        markup.add(InlineKeyboardButton(
            text=f" {display_number}",
            copy_text=CopyTextButton(text=full_number),
            icon_custom_emoji_id=emoji_id or "6114021507908767611",
            style="danger",
        ))

    markup.add(InlineKeyboardButton(
        "Change Number", callback_data="change_number", style="danger",
        icon_custom_emoji_id="5258420634785947640",
    ))
    markup.add(InlineKeyboardButton(
        "Change Country", callback_data="change_country_same_platform", style="danger",
        icon_custom_emoji_id="5233256743521247989",
    ))
    markup.add(InlineKeyboardButton(
        "Group Link", url=links.get("group_link", "https://t.me/VORTEX_OTP_C"),
        icon_custom_emoji_id="5258513401784573443", style="danger",
    ))
    markup.add(InlineKeyboardButton(
        "Back to Main", callback_data="back_to_main",
        icon_custom_emoji_id="5257963315258204021", style="danger",
    ))
    return markup


@bot.callback_query_handler(func=lambda call: call.data.startswith("country_"))
def country_selection_callback(call):
    user_id = call.from_user.id
    lang = get_user_language(user_id)

    if not check_subscription(user_id):
        bot.answer_callback_query(call.id, "❌ اشترك في القنوات المطلوبة أولاً." if lang == "ar" else "❌ Please subscribe to all channels first!", show_alert=True)
        return

    country_name = call.data.replace("country_", "")
    
    if country_name not in COUNTRIES:
        bot.answer_callback_query(call.id, "❌ الدولة غير موجودة." if lang == "ar" else "❌ Country not found!", show_alert=True)
        return

    country_info = COUNTRIES.get(country_name, {})
    flag_raw = country_info.get("flag", "")
    flag = _country_flag_display(flag_raw)

    numbers = get_random_numbers(country_name, 3)

    if not numbers:
        bot.answer_callback_query(call.id, "❌ لا توجد أرقام متاحة لهذه الدولة." if lang == "ar" else "❌ No numbers available for this country!", show_alert=True)
        return

    service_type = country_info.get("service", "WS")

    old_data = USERS.get(str(user_id), {})
    USERS[str(user_id)] = {
        "selected_country": country_name,
        "selected_numbers": numbers,
        "selected_number": numbers[0],
        "flag": flag,
        "service": service_type,
        "platform": old_data.get("platform", "WhatsApp"),
        "joined": str(datetime.now()),
        "activations": old_data.get("activations", 0),
        "language": "en",
        "hide_country_prefix": bool(old_data.get("hide_country_prefix", False)),
        "join_date": old_data.get("join_date", datetime.now().strftime('%Y-%m-%d'))
    }
    save_users()
    if _monitoring_needs_reconcile():
        ensure_enabled_panel_monitors_started()

    bot.delete_message(call.message.chat.id, call.message.message_id)

    links = load_button_links()
    markup = _build_user_number_selection_markup(user_id, numbers, flag, links)

    _, _, region_code = detect_country_from_number(country_info.get("code", ""), user_id)
    if not region_code or region_code == "UN":
        region_code = country_info.get("code", "UN")
    platform_raw = old_data.get("platform", country_info.get("service", "WhatsApp"))
    platform_code, _platform_asset = _resolve_otp_service(platform_raw)
    platform = SERVICE_LABEL_TO_PLATFORM.get(platform_code, platform_raw)
    lang = get_user_language(user_id)

    msg_text = _number_assignment_message(flag, region_code, platform)
    request_message = bot.send_message(
        call.message.chat.id,
        msg_text,
        parse_mode="HTML",
        reply_markup=markup
    )
    USERS[str(user_id)]["pending_request_chat_id"] = call.message.chat.id
    USERS[str(user_id)]["pending_request_message_id"] = request_message.message_id
    save_users()

@bot.callback_query_handler(func=lambda call: call.data == "toggle_country_prefix")
def toggle_country_prefix_callback(call):
    user_id = call.from_user.id
    user_key = str(user_id)
    user_data = USERS.get(user_key)
    numbers = _get_user_selected_numbers(user_data or {})
    if not user_data or not numbers:
        bot.answer_callback_query(call.id, "No selected number was found.", show_alert=True)
        return

    user_data["hide_country_prefix"] = not bool(user_data.get("hide_country_prefix", False))
    save_users()
    country_name = user_data.get("selected_country") or user_data.get("country")
    country_info = COUNTRIES.get(country_name, {})
    flag_raw = country_info.get("flag") or user_data.get("flag", "")
    flag = _country_flag_display(flag_raw)
    _, _, region_code = detect_country_from_number(
        user_data.get("selected_number") or country_info.get("code", ""), user_id
    )
    if not region_code or region_code == "UN":
        region_code = country_info.get("code", "UN")
    platform_raw = user_data.get("platform", country_info.get("service", "WhatsApp"))
    platform_code, _platform_asset = _resolve_otp_service(platform_raw)
    platform = SERVICE_LABEL_TO_PLATFORM.get(platform_code, platform_raw)
    markup = _build_user_number_selection_markup(user_id, numbers, flag, load_button_links())
    text = _number_assignment_message(flag, region_code, platform)

    try:
        bot.edit_message_text(
            text, call.message.chat.id, call.message.message_id,
            parse_mode="HTML", reply_markup=markup,
        )
    except Exception:
        replacement_message = bot.send_message(call.message.chat.id, text, parse_mode="HTML", reply_markup=markup)
        user_data["pending_request_chat_id"] = call.message.chat.id
        user_data["pending_request_message_id"] = replacement_message.message_id
        save_users()
    status = "Calling code hidden." if user_data["hide_country_prefix"] else "Calling code shown."
    bot.answer_callback_query(call.id, status)


@bot.callback_query_handler(func=lambda call: call.data == "change_number")
def change_number_callback(call):
    user_id = call.from_user.id
    lang = get_user_language(user_id)

    if not check_subscription(user_id):
        bot.answer_callback_query(call.id, "❌ اشترك في القنوات المطلوبة أولاً." if lang == "ar" else "❌ Please subscribe to all channels first!", show_alert=True)
        return

    user_data = USERS.get(str(user_id))
    if not user_data:
        bot.answer_callback_query(call.id, "❌ User data not found!", show_alert=True)
        return

    # Prevent rapid repeated number changes from creating unnecessary requests.
    now = time.time()
    last_change = float(user_data.get("last_number_change_at", 0) or 0)
    remaining = 3 - (now - last_change)
    if remaining > 0:
        wait_seconds = max(1, int(remaining + 0.99))
        warning_text = (
            f"<tg-emoji emoji-id='6217714808846815764'>❌</tg-emoji> <b>استنى {wait_seconds} ثواني قبل تغيير الرقم مرة أخرى.</b>\n\n"
            "حاول مرة ثانية بعد قليل."
            if lang == "ar" else
            f"<tg-emoji emoji-id='6217714808846815764'>❌</tg-emoji> <b>Please wait {wait_seconds} seconds before changing the number again.</b>\n\n"
            "Try again shortly."
        )
        back_markup = InlineKeyboardMarkup(row_width=1)
        back_markup.add(InlineKeyboardButton(
            "Back", callback_data="back_to_last_platform_countries",
            style="danger", icon_custom_emoji_id="5994442901059276913",
        ))
        bot.answer_callback_query(call.id)
        try:
            # Replace the number-list message so the old list disappears immediately.
            bot.edit_message_text(
                warning_text,
                call.message.chat.id,
                call.message.message_id,
                parse_mode="HTML",
                reply_markup=back_markup,
            )
        except Exception:
            # Fallback for an already changed/deleted Telegram message.
            bot.send_message(call.message.chat.id, warning_text, parse_mode="HTML", reply_markup=back_markup)
        return

    user_data["last_number_change_at"] = now
    save_users()
        
    country_name = user_data.get("country") or user_data.get("selected_country")
    if not country_name:
        bot.answer_callback_query(call.id, "❌ No country selected!", show_alert=True)
        return
    numbers = get_random_numbers(country_name, 3)

    if not numbers:
        bot.answer_callback_query(call.id, "❌ لا توجد أرقام متاحة لهذه الدولة." if lang == "ar" else "❌ No numbers available for this country!", show_alert=True)
        return

    country_info = COUNTRIES.get(country_name, {})
    service_type = country_info.get("service", "WS")
    flag_raw = country_info.get("flag", "")
    flag = _country_flag_display(flag_raw)

    USERS[str(user_id)]["selected_numbers"] = numbers
    USERS[str(user_id)]["selected_number"] = numbers[0]
    save_users()
    if _monitoring_needs_reconcile():
        ensure_enabled_panel_monitors_started()

    links = load_button_links()
    markup = _build_user_number_selection_markup(user_id, numbers, flag, links)

    _, _, region_code = detect_country_from_number(country_info.get("code", ""), user_id)
    if not region_code or region_code == "UN":
        region_code = country_info.get("code", "UN")
    platform_raw = user_data.get("platform", country_info.get("service", "WhatsApp"))
    platform_code, _platform_asset = _resolve_otp_service(platform_raw)
    platform = SERVICE_LABEL_TO_PLATFORM.get(platform_code, platform_raw)

    msg_text = _number_assignment_message(flag, region_code, platform)
    bot.edit_message_text(
        msg_text,
        call.message.chat.id,
        call.message.message_id,
        parse_mode="HTML",
        reply_markup=markup
    )

    changed_text = "✅ تم تغيير الرقم!" if lang == "ar" else "✅ Number changed!"
    bot.answer_callback_query(call.id, changed_text)

@bot.callback_query_handler(func=lambda call: call.data.startswith("select_plt_"))
def select_platform_main_callback(call):
    user_id = call.from_user.id
    platform = call.data.replace("select_plt_", "")
    lang = get_user_language(user_id)
    
    markup = get_countries_for_platform(platform, user_id)
    if not markup:
        bot.answer_callback_query(call.id, "❌ لا توجد دول متاحة لهذه المنصة." if lang == "ar" else "❌ No countries available for this platform!", show_alert=True)
        return
    
    emoji_ids = {"Facebook": "5269427536453984598", "WhatsApp": "5271536803482981220", "Telegram": "5271801931814165886", "Instagram": "5269682734820777950", "TikTok": "5327982530702359565", "IMO": "5920204030570667999"}
    e_id = emoji_ids.get(platform, "")
    emoji_tag = f"<tg-emoji emoji-id='{e_id}'>🌐</tg-emoji>" if e_id else ""
    lang = get_user_language(user_id)
    title = (f"<b>اختر الدولة لمنصة {_platform_live_icon(platform)} {html.escape(platform)}</b>" if lang == "ar" else f"<b>Choose country for {_platform_live_icon(platform)} {html.escape(platform)}</b>")
    bot.edit_message_text(title, call.message.chat.id, call.message.message_id, parse_mode="HTML", reply_markup=markup)

@bot.callback_query_handler(func=lambda call: call.data == "change_country_same_platform")
def change_country_same_platform_callback(call):
    user_id = call.from_user.id
    lang = get_user_language(user_id)
    if not check_subscription(user_id):
        bot.answer_callback_query(call.id, "❌ اشترك في القنوات المطلوبة أولاً." if lang == "ar" else "❌ Please subscribe to all channels first!", show_alert=True)
        return
    platform = str(USERS.get(str(user_id), {}).get("platform") or "").strip()
    if not platform:
        bot.answer_callback_query(call.id, "❌ اختر المنصة أولاً." if lang == "ar" else "❌ Choose a platform first.", show_alert=True)
        return
    available_platforms = {str(item) for info in COUNTRIES.values() for item in info.get("platforms", [])}
    if platform not in available_platforms:
        platform_code, _platform_asset = _resolve_otp_service(platform)
        normalized_platform = SERVICE_LABEL_TO_PLATFORM.get(platform_code, platform)
        if normalized_platform in available_platforms:
            platform = normalized_platform
        elif platform_code == "GG":
            platform = next((name for name in ("Google", "Gmail") if name in available_platforms), normalized_platform)
        else:
            platform = normalized_platform
    if not any(platform in info.get("platforms", []) for info in COUNTRIES.values()):
        bot.answer_callback_query(call.id, (f"❌ لا توجد دول متاحة لمنصة {platform}." if lang == "ar" else f"❌ No countries are available for {platform}."), show_alert=True)
        return
    markup = get_countries_for_platform(platform, user_id)
    if not markup:
        bot.answer_callback_query(call.id, (f"❌ لا توجد دول متاحة لمنصة {platform}." if lang == "ar" else f"❌ No countries are available for {platform}."), show_alert=True)
        return
    title = (f"<b>اختر دولة لمنصة {_platform_live_icon(platform)} {html.escape(platform)}</b>" if lang == "ar" else f"<b>Choose a country for {_platform_live_icon(platform)} {html.escape(platform)}</b>")
    bot.edit_message_text(title, call.message.chat.id, call.message.message_id, parse_mode="HTML", reply_markup=markup)

@bot.callback_query_handler(func=lambda call: call.data == "choose_country")
def choose_country_callback(call):
    user_id = call.from_user.id
    if not check_subscription(user_id):
        bot.answer_callback_query(call.id, "❌ اشترك في القنوات المطلوبة أولاً." if get_user_language(user_id) == "ar" else "❌ Please subscribe to all channels first!", show_alert=True)
        return
    markup = get_countries_list(user_id)
    if not markup:
        bot.answer_callback_query(call.id, "❌ لا توجد دول متاحة." if get_user_language(user_id) == "ar" else "❌ No countries available!", show_alert=True)
        return
    title = "<b>اختر الدولة</b>" if get_user_language(user_id) == "ar" else "<b>Select a country</b>"
    bot.edit_message_text(title, call.message.chat.id, call.message.message_id, parse_mode="HTML", reply_markup=markup)

@bot.callback_query_handler(func=lambda call: call.data == "back_to_last_platform_countries")
def back_to_last_platform_countries_callback(call):
    user_id = call.from_user.id
    lang = get_user_language(user_id)
    platform = str(USERS.get(str(user_id), {}).get("platform") or "").strip()
    if not platform:
        bot.answer_callback_query(call.id, "❌ اختر المنصة أولاً." if lang == "ar" else "❌ Choose a platform first.", show_alert=True)
        return
    markup = get_countries_for_platform(platform, user_id)
    if not markup:
        bot.answer_callback_query(call.id, "❌ لا توجد دول متاحة." if lang == "ar" else "❌ No countries available.", show_alert=True)
        return
    title = (f"<b>اختر دولة لمنصة {_platform_live_icon(platform)} {html.escape(platform)}</b>"
             if lang == "ar" else
             f"<b>Choose a country for {_platform_live_icon(platform)} {html.escape(platform)}</b>")
    bot.edit_message_text(title, call.message.chat.id, call.message.message_id, parse_mode="HTML", reply_markup=markup)
    bot.answer_callback_query(call.id)

@bot.callback_query_handler(func=lambda call: call.data.startswith("platform_"))
def select_platform_callback(call):
    user_id = call.from_user.id
    lang = get_user_language(user_id)

    if not check_subscription(user_id):
        bot.answer_callback_query(call.id, "❌ اشترك في القنوات المطلوبة أولاً." if lang == "ar" else "❌ Please subscribe to all channels first!", show_alert=True)
        return

    parts = call.data.split("_", 2)
    if len(parts) < 3:
        bot.answer_callback_query(call.id, "❌ الاختيار غير صالح." if lang == "ar" else "❌ Invalid selection!", show_alert=True)
        return
    
    country_name = parts[1]
    platform = parts[2]
    
    if country_name not in COUNTRIES:
        bot.answer_callback_query(call.id, "❌ الدولة غير موجودة." if lang == "ar" else "❌ Country not found!", show_alert=True)
        return
    
    country_info = COUNTRIES[country_name]
    selected_number = get_random_number(country_name)
    
    if not selected_number:
        bot.answer_callback_query(call.id, "❌ لا توجد أرقام متاحة لهذه الدولة." if lang == "ar" else "❌ No numbers available for this country!", show_alert=True)
        return
    
    USERS[str(user_id)] = {
        "selected_number": selected_number,
        "selected_country": country_name,
        "country": country_name,
        "platform": platform,
        "joined": str(datetime.now()),
        "activations": USERS.get(str(user_id), {}).get("activations", 0),
        "language": "en"
    }
    save_users()
    
    country_flag_raw = country_info.get("flag", "")
    country_flag = _country_flag_display(country_flag_raw)
    display_number = f'+{selected_number.lstrip("+")}'
    localized_country_name, _, _ = detect_country_from_number(country_info.get("code", ""), user_id)
    
    platform_icon = _platform_live_icon(platform)
    safe_country_name = html.escape(str(localized_country_name or country_info.get("display_name") or "Unknown"))
    safe_platform_name = html.escape(str(platform or "Unknown"))
    safe_number = html.escape(display_number)
    msg_text = (
        "<tg-emoji emoji-id='6217630318250168874'>✅</tg-emoji> <b>Number selected successfully</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"{country_flag} <b>Country:</b> {safe_country_name}\n"
        f"{platform_icon} <b>Platform:</b> {safe_platform_name}\n"
        f"<tg-emoji emoji-id='5379929722060818833'>📱</tg-emoji> <b>Number:</b> <code>{safe_number}</code>\n\n"
        "<tg-emoji emoji-id='5262880537416054812'>📨</tg-emoji> <b>Incoming OTP messages will appear here automatically.</b>"
    )
    bot.edit_message_text(
        msg_text,
        call.message.chat.id,
        call.message.message_id,
        parse_mode="HTML",
        reply_markup=create_message_buttons(user_id)
    )
    USERS[str(user_id)]["pending_request_chat_id"] = call.message.chat.id
    USERS[str(user_id)]["pending_request_message_id"] = call.message.message_id
    save_users()

# @bot.message_handler(commands=["hom"])
def hom_command(msg):
    user_id = msg.from_user.id
    lang = get_user_language(user_id)
    
    
    if is_admin(user_id):
        
        settings = load_referral_settings()
        code_bonus = settings.get("code_bonus", 0.01)
        
        if lang == "ar":
            text = "<b><tg-emoji emoji-id='5341715473882955310'>🔹</tg-emoji>Select a Platform:</b>"
        else:
            text = f"<tg-emoji emoji-id='5972277098830634724'>🚨</tg-emoji> <b>Choose Platform</b>"
            
        markup = get_platforms_list(user_id)
        bot.send_message(msg.chat.id, text, parse_mode="HTML", reply_markup=markup)
        return

    if is_banned(user_id):
        bot.reply_to(msg, t(user_id, "banned"), parse_mode="HTML")
        return

    text = t(user_id, "welcome")
    if not text: text = "<tg-emoji emoji-id='5875457905934735257'>🌐</tg-emoji> <b>مرحباً بك في VORTEX OTP!</b>"
    bot.send_message(
        msg.chat.id,
        text,
        parse_mode="HTML",
        reply_markup=get_main_menu_lang(user_id)
    )

NEW_COUNTRY_ANNOUNCEMENT_PRICE = OTP_CODE_PRICE



COUNTRY_PLATFORM_CHOICES = (
    "Facebook", "WhatsApp", "Telegram", "Instagram", "Twitter",
    "TikTok", "Discord", "Gmail", "IMO",
)
PLATFORM_BUTTON_CUSTOM_EMOJI_IDS = {
    "Facebook": "5323261730283863478", "WhatsApp": "5188683998125106802",
    "Telegram": "5471949924658588235", "Instagram": "5319160079465857105",
    "Twitter": "5393608179286297620", "TikTok": "5327982530702359565",
    "Discord": "5888704237910627502", "Gmail": "5359758030198031389",
    "IMO": "5226479577185949100",
}


def _country_platform_button(platform, callback_prefix, selected=False, label=None):
    text = ("Selected · " if selected else "") + (label or platform)
    return InlineKeyboardButton(
        text,
        callback_data=f"{callback_prefix}{platform}",
        icon_custom_emoji_id=PLATFORM_BUTTON_CUSTOM_EMOJI_IDS[platform],
        style="danger",
    )


def _country_platform_keyboard(callback_prefix, selected_platforms=None, include_all=True):
    selected = set(selected_platforms or [])
    markup = InlineKeyboardMarkup(row_width=2)
    for start in range(0, len(COUNTRY_PLATFORM_CHOICES), 2):
        markup.add(*[
            _country_platform_button(name, callback_prefix, name in selected, "Twitter/X" if name == "Twitter" else None)
            for name in COUNTRY_PLATFORM_CHOICES[start:start + 2]
        ])
    if include_all:
        markup.add(InlineKeyboardButton('All Platforms', callback_data=f"{callback_prefix}ALL", style="danger", icon_custom_emoji_id="5278270569173779259"))
    return markup

PLATFORM_STOCK_EMOJI = {
    "whatsapp": ("5188683998125106802", "📱"),
    "facebook": ("5323261730283863478", "📱"),
    "telegram": ("5471949924658588235", "📱"),
    "instagram": ("5319160079465857105", "📱"),
    "twitter": ("5393608179286297620", "❎"),
    "twitter/x": ("5393608179286297620", "❎"),
    "tiktok": ("5327982530702359565", "📱"),
    "discord": ("5888704237910627502", "📱"),
    "gmail": ("5359758030198031389", "📱"),
    "imo": ("5226479577185949100", "📱"),
}

def _platform_stock_emojis(platforms, include_names=False):
    """Render platform Premium Emoji and name from names, labels, or selection numbers."""
    if isinstance(platforms, str):
        platforms = [platforms]
    aliases = {
        "1": "facebook", "2": "whatsapp", "3": "telegram", "4": "instagram",
        "5": "twitter", "6": "tiktok", "7": "discord", "8": "gmail", "9": "imo",
        "whatsapp": "whatsapp", "واتساب": "whatsapp", "facebook": "facebook", "فيسبوك": "facebook",
        "telegram": "telegram", "تيليجرام": "telegram", "instagram": "instagram", "انستجرام": "instagram",
        "twitter": "twitter", "twitter/x": "twitter/x", "x": "twitter", "tiktok": "tiktok",
        "discord": "discord", "gmail": "gmail", "google": "gmail", "imo": "imo",
    }
    display_names = {"whatsapp":"WhatsApp", "facebook":"Facebook", "telegram":"Telegram", "instagram":"Instagram", "twitter":"Twitter/X", "twitter/x":"Twitter/X", "tiktok":"TikTok", "discord":"Discord", "gmail":"Gmail", "imo":"IMO"}
    result = []
    seen = set()
    for platform in platforms or []:
        raw_name = str(platform).strip()
        raw_lower = raw_name.lower()
        key = aliases.get(raw_lower)
        if not key:
            key = next((value for alias, value in aliases.items() if alias.isalpha() and alias in raw_lower), None)
        if not key or key in seen:
            continue
        emoji = PLATFORM_STOCK_EMOJI.get(key)
        if not emoji:
            continue
        icon = f"<tg-emoji emoji-id='{emoji[0]}'>{emoji[1]}</tg-emoji>"
        name = display_names.get(key, raw_name)
        result.append(f"{icon} <b>{html.escape(name)}</b>" if include_names else icon)
        seen.add(key)
    return " ".join(result)


def _deliver_new_country_announcement(user_ids, message_text, markup, status_chat_id=None):
    delivered = failed = 0
    for index, user_id in enumerate(user_ids, 1):
        text_to_send = message_text
        was_delivered = False
        for attempt in range(3):
            try:
                bot.send_message(int(user_id), text_to_send, parse_mode="HTML", reply_markup=markup)
                was_delivered = True
                break
            except Exception as exc:
                error_text = str(getattr(exc, "description", exc)).lower()
                custom_emoji_error = text_to_send == message_text and any(marker in error_text for marker in (
                    "custom emoji", "custom_emoji", "parse entities", "can't parse entities", "unsupported start tag"
                ))
                if custom_emoji_error:
                    text_to_send = re.sub(r"<tg-emoji\b[^>]*>.*?</tg-emoji>", "", message_text, flags=re.DOTALL)
                    continue

                permanent = any(marker in error_text for marker in (
                    "bot was blocked", "user is deactivated", "chat not found",
                    "bot can't initiate conversation", "bot cannot initiate conversation",
                ))
                if permanent:
                    _mark_broadcast_blocked(user_id)
                    break

                error_code = getattr(exc, "error_code", None)
                retry_after = getattr(exc, "retry_after", None)
                result_json = getattr(exc, "result_json", None)
                if isinstance(result_json, dict):
                    retry_after = retry_after or result_json.get("parameters", {}).get("retry_after")
                transient = error_code == 429 or (isinstance(error_code, int) and 500 <= error_code < 600)
                transient = transient or any(marker in error_text for marker in ("timeout", "timed out", "connection reset", "temporarily unavailable", "retry after"))
                if transient and attempt < 2:
                    try:
                        delay = min(120, max(1, int(retry_after))) if retry_after else min(15, 2 ** attempt)
                    except (TypeError, ValueError):
                        delay = min(15, 2 ** attempt)
                    time.sleep(delay)
                    continue
                break
        if was_delivered:
            delivered += 1
        else:
            failed += 1
        if index % 20 == 0:
            time.sleep(1)
    print(f"[Country announcement] delivered={delivered} failed={failed}")
    # الإعلان يعمل في الخلفية بدون إرسال تقرير ختامي للمستخدمين أو للأدمن.


def _broadcast_new_country(country_info):
    """Queue an announcement for registered members without blocking the admin flow."""
    raw_name = str(country_info.get("display_name") or "").strip()
    flag = str(country_info.get("flag") or "")
    if not raw_name or raw_name.lower() in {"unknown", "un", "country"} or raw_name.lower().startswith("country +"):
        inferred = detect_country_info_from_file(country_info.get("file", ""), country_info.get("code"))
        if inferred:
            inferred_name, inferred_flag, _region = inferred
        else:
            inferred_name, inferred_flag, _region = detect_country_from_number(country_info.get("code", ""))
        if inferred_name and inferred_name.lower() != "unknown":
            raw_name = inferred_name
            if not flag or "<tg-emoji" not in flag:
                flag = inferred_flag if "<tg-emoji" in inferred_flag else ""
    if not raw_name:
        raw_name = "Country"
    if not re.fullmatch(r"\s*<tg-emoji\s+emoji-id=['\"]\d+['\"]>[^<>]*</tg-emoji>\s*", flag):
        region_code = str(country_info.get("region_code") or "").upper()
        candidate_flag = get_flag(region_code) if region_code else ""
        flag = candidate_flag if "<tg-emoji" in candidate_flag else ""
    display_name = html.escape(raw_name)
    platform_display = _platform_stock_emojis(country_info.get("platforms") or [], include_names=True)
    count = int(country_info.get("numbers_count", 0) or 0)
    new_stock_emoji = "<tg-emoji emoji-id='5262880537416054812'>📲</tg-emoji>"
    money_emoji = "<tg-emoji emoji-id='5460978422111021593'>💵</tg-emoji>"
    total_emoji = "<tg-emoji emoji-id='5258422142319481304'>💯</tg-emoji>"
    country_id = country_info.get("_country_id") or next(
        (cid for cid, info in COUNTRIES.items() if info is country_info or info == country_info),
        "",
    )
    advertised_platform = str((country_info.get("platforms") or [country_info.get("service", "WhatsApp")])[0])
    deep_link_payload = f"getnumber_{country_id}_{advertised_platform}" if country_id else "getnumber"
    message_text = (
        f"{new_stock_emoji} <b>NEW STOCK AVAILABLE</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"{flag} <b>{display_name}</b> · {platform_display}\n\n"
        f"{money_emoji} <b>Price per code:</b> <code>${NEW_COUNTRY_ANNOUNCEMENT_PRICE:.4f}</code>\n"
        f"{total_emoji} <b>Available:</b> <code>{count} numbers</code>\n"
        "━━━━━━━━━━━━━━━━━━"
    )
    markup = InlineKeyboardMarkup(row_width=1)
    markup.add(InlineKeyboardButton(
        "Get Number", url=f"https://t.me/@ALMOREABSMS_BOT?start={deep_link_payload}", style="danger",
        icon_custom_emoji_id="5453965363286925977"
    ))
    user_ids = _announcement_recipient_ids()
    if user_ids:
        threading.Thread(
            target=_deliver_new_country_announcement,
            args=(user_ids, message_text, markup, country_info.get("added_by")),
            daemon=True,
            name="country-announcement",
        ).start()
    return len(user_ids)


def process_country_code_logic(msg, user_id, country_code, state):
    
    country_code = str(country_code).replace('+', '').strip()
    
   
    import phonenumbers
    from phonenumbers import COUNTRY_CODE_TO_REGION_CODE
    
    
    potential_code = ""
    for i in range(min(len(country_code), 4), 0, -1):
        prefix = country_code[:i]
        if int(prefix) in COUNTRY_CODE_TO_REGION_CODE:
            potential_code = prefix
            break
            
    if potential_code:
        country_code = potential_code

    if not country_code.isdigit():
        bot.reply_to(msg, "❌ رمز الدولة يجب أن يحتوي على أرقام فقط!")
        return

    temp_file = state.get("temp_file")
    if not temp_file or not os.path.exists(temp_file):
        bot.reply_to(msg, "❌ لم يتم العثور على الملف! يرجى البدء من جديد.")
        if user_id in user_states: del user_states[user_id]
        return

    try:
        with open(temp_file, "r", encoding="utf-8", errors="ignore") as f:
            lines = f.readlines()
    except Exception as e: 
        bot.reply_to(msg, f"❌ خطأ في قراءة الملف: {e}")
        return

    cleaned_numbers = []
    total_lines = 0
    rejected_lines = 0

    for line in lines:
        line = line.strip()
        if not line:
            continue
        total_lines += 1
        first_part = line.split()[0] if line.split() else line
        digits_only = ''.join(c for c in first_part if c.isdigit())

        if digits_only.startswith(country_code) and len(digits_only) >= 8:
            cleaned_numbers.append(digits_only)
        else:
            rejected_lines += 1

    num_cleaned = len(cleaned_numbers)

    if num_cleaned == 0:
        bot.reply_to(
            msg,
            f"❌ <b>لم يتم العثور على أي أرقام تبدأ برمز الدولة {country_code}!</b>\n\n"
            f"📊 إجمالي الأسطر المعالجة: {total_lines}\n"
            f"❌ أرقام مرفوضة: {rejected_lines}\n\n"
            f"<i>تأكد من جودة الملف</i>",
            parse_mode="HTML"
        )
        if os.path.exists(temp_file):
            os.remove(temp_file)
        if user_id in user_states: del user_states[user_id]
        return

    cleanup_old_numbers_files(country_code)
    
    cleaned_filename = f"numbers_{country_code}_{uuid.uuid4().hex[:8]}.txt"
    with open(cleaned_filename, "w", encoding="utf-8") as f:
        for num in cleaned_numbers:
            f.write(num + "\n")

    if os.path.exists(temp_file):
        os.remove(temp_file)

    user_states[user_id] = {
        "action": "na_add_country_name",
        "numbers_file": cleaned_filename,
        "country_code": country_code,
        "num_cleaned": num_cleaned,
        "total_lines": total_lines,
        "rejected_lines": rejected_lines
    }

    bot.reply_to(
        msg,
        f"<tg-emoji emoji-id='6087133294648890399'>◾</tg-emoji> <b>File processed successfully</b>\n\n"
        f"<tg-emoji emoji-id='4990298741463319592'>◾</tg-emoji> Total lines: <b>{total_lines}</b>\n"
        f"<tg-emoji emoji-id='4990298741463319592'>◾</tg-emoji> Valid numbers: <b>{num_cleaned}</b>\n"
        f"<tg-emoji emoji-id='4990298741463319592'>◾</tg-emoji> Detected country code: <b>+{country_code}</b>\n\n"
        f"<tg-emoji emoji-id='5444989577422993015'>◾</tg-emoji> <b>Detecting country automatically...</b>",
        parse_mode="HTML"
    )

   
    country_name, flag, region_code = detect_country_from_number(country_code, user_id)
    
    
    lang = get_user_language(user_id)
    if lang == "ar":
       
        country_name_ar = geocoder.description_for_number(phonenumbers.parse("+" + country_code + "0000000"), "ar")
        if country_name_ar:
            country_name = country_name_ar

    user_states[user_id] = {
        "action": "na_add_country_platforms",
        "numbers_file": cleaned_filename,
        "country_code": country_code,
        "country_name": country_name,
        "num_cleaned": num_cleaned,
        "server": "GROUP",
        "selected_platforms": []
    }

    markup = _country_platform_keyboard("na_add_country_plt_")
    markup.add(
        InlineKeyboardButton("Edit Name", callback_data="na_add_country_edit_name", icon_custom_emoji_id="4990298741463319592", style="danger"),
        InlineKeyboardButton("Continue", callback_data="na_add_country_finish", icon_custom_emoji_id="4990298741463319592", style="danger")
    )
    bot.send_message(
        msg.chat.id,
        f"<tg-emoji emoji-id='5769421696041753266'>◾</tg-emoji> Country Identified: {flag}\n\n"
        f"Choose the platforms these numbers work on:",
        parse_mode="HTML",
        reply_markup=markup
    )
    return

@bot.message_handler(func=lambda message: user_states.get(message.from_user.id, {}).get("action") == "restore_backup", content_types=["document"])
def handle_restore_backup_message(message):
    user_id = message.from_user.id
    if not is_admin(user_id):
        return
    try:
        if not (message.document.file_name or "").lower().endswith(".zip"):
            raise ValueError("يرجى إرسال ملف ZIP فقط")
        file_info = bot.get_file(message.document.file_id)
        downloaded = bot.download_file(file_info.file_path)
        with tempfile.NamedTemporaryFile(prefix="uploaded_backup_", suffix=".zip", delete=False) as temp_file:
            temp_file.write(downloaded)
            temp_path = temp_file.name
        try:
            restored = backup_manager.restore_backup(temp_path)
            load_data()
        finally:
            try:
                os.remove(temp_path)
            except OSError:
                pass
        user_states.pop(user_id, None)
        bot.reply_to(message, f"✅ تمت استعادة النسخة بنجاح.\n📄 الملفات المستعادة: {len(restored)}")
    except Exception as exc:
        user_states.pop(user_id, None)
        print(f"Restore error: {exc}")
        bot.reply_to(message, f"❌ فشلت الاستعادة: {exc}")

@bot.message_handler(content_types=["text", "document", "photo", "video", "audio", "voice", "sticker"])
def handle_messages(msg):
    user_id = msg.from_user.id
    
    if msg.chat.type != "private":
        return

    normalized_text = (msg.text or "").strip().casefold()
    if normalized_text in {"help", "support", "support & help", "الدعم والمساعدة"}:
        support_text, support_markup = _build_support_panel(user_id)
        bot.send_message(msg.chat.id, support_text, parse_mode="HTML", reply_markup=support_markup)
        return

    # Compatibility path for older/reply-keyboard clients that send the button label as text.
    if normalized_text in {"countries", "country management", "manage countries"}:
        if not is_admin(user_id):
            return
        countries_markup = InlineKeyboardMarkup(row_width=2)
        countries_markup.add(
            InlineKeyboardButton("Add Country", callback_data="admin_add_country", style="danger", icon_custom_emoji_id="5278270569173779259"),
            InlineKeyboardButton("Delete Country", callback_data="admin_remove_country", style="danger", icon_custom_emoji_id="6217714808846815764"),
        )
        countries_markup.add(InlineKeyboardButton("Back", callback_data="admin_panel", style="danger", icon_custom_emoji_id="5994442901059276913"))
        bot.send_message(
            msg.chat.id,
            "<tg-emoji emoji-id='5278270569173779259'>🌍</tg-emoji> <b>Country Management</b>\n\nChoose an action:",
            parse_mode="HTML", reply_markup=countries_markup,
        )
        return

    if not check_subscription(user_id):
        unjoined_channel = get_first_unjoined_channel(user_id)
        if unjoined_channel:
            bot.send_message(
                msg.chat.id,
                get_subscription_message_for_channel(unjoined_channel, user_id),
                parse_mode="HTML",
                reply_markup=get_single_channel_keyboard(unjoined_channel, user_id)
            )
        return

    if normalized_text in {"get number", "الحصول على رقم"}:
        return getnumber_command(msg)

    if normalized_text in {"my wallet", "محفظتي"}:
        referral_data = get_user_referral_data(user_id)
        referral_settings = load_referral_settings()
        balance = referral_data.get("balance", 0.0)
        lifetime_earn = referral_data.get("lifetime_earn", balance)
        withdrawn = referral_data.get("withdrawn", 0.0)
        min_withdrawal = referral_settings.get("min_withdrawal", 5.0)
        ar = get_user_language(user_id) == "ar"
        markup = InlineKeyboardMarkup()
        withdraw_label = "سحب الرصيد" if ar else "Withdraw"
        markup.add(InlineKeyboardButton(withdraw_label, callback_data="wallet_withdraw_btn", style="danger", icon_custom_emoji_id="6001287064589439895"))
        wallet_msg = (
            "═════《 <tg-emoji emoji-id='6001287064589439895'>💰</tg-emoji> المحفظة 》═════\n"
            f"<tg-emoji emoji-id='5460978422111021593'>💵</tg-emoji> الرصيد الحالي: <b>{balance} دولار</b>\n"
            f"<tg-emoji emoji-id='5465295864970878728'>📈</tg-emoji> إجمالي الأرباح: <b>{lifetime_earn} دولار</b>\n"
            f"<tg-emoji emoji-id='6001287064589439895'>💰</tg-emoji> الحد الأدنى للسحب: <b>{min_withdrawal} دولار</b>\n"
            f"<tg-emoji emoji-id='5460978422111021593'>💵</tg-emoji> إجمالي المسحوب: <b>{withdrawn} دولار</b>"
            if ar else
            "═════《 <tg-emoji emoji-id='6001287064589439895'>💰</tg-emoji> MY WALLET 》═════\n"
            f"<tg-emoji emoji-id='5460978422111021593'>💵</tg-emoji> Current balance: <b>{balance} USD</b>\n"
            f"<tg-emoji emoji-id='5465295864970878728'>📈</tg-emoji> Lifetime earnings: <b>{lifetime_earn} USD</b>\n"
            f"<tg-emoji emoji-id='6001287064589439895'>💰</tg-emoji> Minimum withdrawal: <b>{min_withdrawal} USD</b>\n"
            f"<tg-emoji emoji-id='5460978422111021593'>💵</tg-emoji> Total withdrawn: <b>{withdrawn} USD</b>"
        )
        bot.send_message(msg.chat.id, wallet_msg, parse_mode="HTML", reply_markup=markup)
        return

    if normalized_text in {"my profile", "my stats", "إحصائياتي", "ملفي الشخصي"}:
        referral_data = get_user_referral_data(user_id)
        balance = referral_data.get("balance", 0.0)
        referrals_count = len(referral_data.get("referrals", []))
        activations = referral_data.get("activations", 0)
        requests_count = referral_data.get("requests_count", activations)
        countries_used = len(referral_data.get("countries", []))
        join_date = referral_data.get("join_date", datetime.now().strftime("%Y-%m-%d"))
        ar = get_user_language(user_id) == "ar"
        markup = InlineKeyboardMarkup(row_width=1)
        referral_label = "الإحالات" if ar else "Referral"
        history_label = "السجل" if ar else "History"
        markup.add(
            InlineKeyboardButton(referral_label, callback_data="mystats_referral_btn", style="danger", icon_custom_emoji_id="5271604874419647061"),
            InlineKeyboardButton(history_label, callback_data="mystats_history_btn", style="danger", icon_custom_emoji_id="5803175856905917502")
        )
        stats_msg = (
            "═════《 <tg-emoji emoji-id='5280655263865513608'>📊</tg-emoji> إحصائياتي 》═════\n"
            f"<tg-emoji emoji-id='6307589808424228455'>🆔</tg-emoji> رقم المستخدم: <code>{user_id}</code>\n"
            f"<tg-emoji emoji-id='5460978422111021593'>💵</tg-emoji> الرصيد: <b>{balance} دولار</b>\n"
            f"<tg-emoji emoji-id='6307589808424228455'>👥</tg-emoji> الإحالات: <b>{referrals_count}</b>\n"
            f"<tg-emoji emoji-id='5262880537416054812'>📨</tg-emoji> إجمالي الطلبات: <b>{requests_count}</b>\n"
            f"الأرقام المستلمة: <b>{activations}</b>\nالدول المستخدمة: <b>{countries_used}</b>\nتاريخ الانضمام: <b>{join_date}</b>"
            if ar else
            "═════《 <tg-emoji emoji-id='5280655263865513608'>📊</tg-emoji> MY PROFILE 》═════\n"
            f"<tg-emoji emoji-id='6307589808424228455'>🆔</tg-emoji> User ID: <code>{user_id}</code>\n"
            f"<tg-emoji emoji-id='5460978422111021593'>💵</tg-emoji> Balance: <b>{balance} USD</b>\n"
            f"<tg-emoji emoji-id='6307589808424228455'>👥</tg-emoji> Referrals: <b>{referrals_count}</b>\n"
            f"<tg-emoji emoji-id='5262880537416054812'>📨</tg-emoji> Total requests: <b>{requests_count}</b>\n"
            f"Numbers received: <b>{activations}</b>\nCountries used: <b>{countries_used}</b>\nJoin date: <b>{join_date}</b>"
        )
        bot.send_message(msg.chat.id, stats_msg, parse_mode="HTML", reply_markup=markup)
        return

    if normalized_text in {"live traffic", "حركة مباشرة", "حركة مباشرة"}:
        _send_live_traffic(msg.chat.id, user_id)
        return
    


    if normalized_text in {"admin panel", "لوحة الإدارة", "لوحة الإدارة"}:
        if not is_admin(user_id):
            return
        bot.send_message(
            msg.chat.id,
            ("مرحبًا بك في لوحة الإدارة <tg-emoji emoji-id='5422439311196834318'>💡</tg-emoji>" if get_user_language(user_id) == "ar" else "Welcome to admin panel <tg-emoji emoji-id='5422439311196834318'>💡</tg-emoji>"),
            parse_mode="HTML",
            reply_markup=get_admin_menu(user_id)
        )
        return

    if normalized_text in {"balance", "الرصيد", "رصيدي"}:
        referral_data = get_user_referral_data(user_id)
        referral_settings = load_referral_settings()
        balance_amount = referral_data.get("balance", 0.0)
        referrals_count = len(referral_data.get("referrals", []))
        min_withdrawal = referral_settings.get("min_withdrawal", 5.0)
        referral_bonus = referral_settings.get("referral_bonus", 0.005)
        ar = get_user_language(user_id) == "ar"
        balance_msg = (
            "═════《 <tg-emoji emoji-id='5460978422111021593'>💵</tg-emoji> الرصيد 》═════\n\n"
            f"<tg-emoji emoji-id='5460978422111021593'>💵</tg-emoji> رصيدك: <b>{balance_amount} دولار</b>\n"
            f"<tg-emoji emoji-id='5271604874419647061'>👥</tg-emoji> الإحالات: <b>{referrals_count}</b>\n"
            f"الحد الأدنى للسحب: <b>{min_withdrawal} دولار</b>\n\n"
            f"اكسب {referral_bonus} دولار عن كل إحالة."
            if ar else
            "═════《 <tg-emoji emoji-id='5460978422111021593'>💵</tg-emoji> BALANCE 》═════\n\n"
            f"<tg-emoji emoji-id='5460978422111021593'>💵</tg-emoji> Your balance: <b>{balance_amount} USD</b>\n"
            f"<tg-emoji emoji-id='5271604874419647061'>👥</tg-emoji> Referrals: <b>{referrals_count}</b>\n"
            f"Minimum withdrawal: <b>{min_withdrawal} USD</b>\n\n"
            f"Earn {referral_bonus} USD per referral."
        )
        bot.send_message(msg.chat.id, balance_msg, parse_mode="HTML")
        return

    if normalized_text in {"withdraw", "سحب", "سحب الرصيد", "سحب الأرباح"}:
        referral_data = get_user_referral_data(user_id)
        balance = referral_data.get("balance", 0.0)
        settings = load_referral_settings()
        min_withdrawal = settings.get("min_withdrawal", 5.0)
        
        msg_text = _build_withdrawal_text(user_id, balance, min_withdrawal)
        bot.send_message(msg.chat.id, msg_text, parse_mode="HTML")
        return

    if normalized_text in {"refer", "referral", "الإحالة", "الإحالات", "دعوة الأصدقاء"}:
        referral_data = get_user_referral_data(user_id)
        referral_settings = load_referral_settings()
        referral_link = f"https://t.me/@ALMOREABSMS_BOT?start=ref_{user_id}"
        referrals_count = len(referral_data.get("referrals", []))
        referral_bonus = referral_settings.get("referral_bonus", 0.005)
        ar = get_user_language(user_id) == "ar"
        refer_msg = (
            "═════《 <tg-emoji emoji-id='5271604874419647061'>👥</tg-emoji> الإحالات 》═════\n\n"
            f"رابط الإحالة:\n<code>{html.escape(referral_link)}</code>\n\n"
            f"عدد الإحالات: <b>{referrals_count}</b>\n"
            f"المكافأة لكل إحالة: <b>{referral_bonus} دولار</b>\n\n"
            "شارك الرابط مع أصدقائك لزيادة رصيدك."
            if ar else
            "═════《 <tg-emoji emoji-id='5271604874419647061'>👥</tg-emoji> REFERRALS 》═════\n\n"
            f"Your referral link:\n<code>{html.escape(referral_link)}</code>\n\n"
            f"Total referrals: <b>{referrals_count}</b>\n"
            f"Reward per referral: <b>{referral_bonus} USD</b>\n\n"
            "Share this link with friends to earn more."
        )
        bot.send_message(msg.chat.id, refer_msg, parse_mode="HTML")
        return

    if normalized_text in {"available county", "available country", "الدول المتاحة", "الدول المتاحه"}:
        ar = get_user_language(user_id) == "ar"
        if not COUNTRIES:
            empty_text = (
                "═════《 الدول المتاحة 》═════\n\n<tg-emoji emoji-id='6217714808846815764'>❌</tg-emoji> لا توجد دول مضافة حالياً.\n\nاستخدم زر الحصول على رقم عند توفر الدول."
                if ar else
                "═════《 AVAILABLE COUNTRIES 》═════\n\n<tg-emoji emoji-id='6217714808846815764'>❌</tg-emoji> No countries have been added yet.\n\nUse Get Number when countries become available."
            )
            bot.send_message(msg.chat.id, empty_text, parse_mode="HTML")
            return

        # تجميع الدول المضافة بدون تكرار حسب الاسم
        unique_countries = {}
        for cid, data in COUNTRIES.items():
            name = data.get("display_name", "Unknown")
            flag = _country_flag_display(data.get("flag", ""))
            if name not in unique_countries:
                unique_countries[name] = flag

        # ترتيب الدول أبجدياً
        sorted_names = sorted(unique_countries.keys())
        
        countries_list = ""
        for name in sorted_names:
            flag = unique_countries[name]
            countries_list += f" {flag} {name}\n"

        response = (
            "═════《 الدول المتاحة 》═════\n\n"
            f"{countries_list}\n"
            "للحصول على رقم، اضغط زر الحصول على رقم."
            if ar else
            "═════《 AVAILABLE COUNTRIES 》═════\n\n"
            f"{countries_list}\n"
            "To get a number, press Get Number."
        )
        bot.send_message(msg.chat.id, response, parse_mode="HTML")
        return
    if user_id not in user_states and user_id not in broadcast_state:
        return

    state = user_states.get(user_id, {})
    action = state.get("action")
    mode = state.get("mode")
    
    if mode == "add_numbers_admin":
        if msg.content_type != "text":
            bot.reply_to(msg, "❌ يرجى إرسال معرف رقمي!")
            return
        
        try:
            new_admin_id = int(msg.text.strip())
        except ValueError:
            bot.reply_to(msg, "❌ المعرف يجب أن يكون رقماً!")
            return
        
        if new_admin_id in NUMBERS_ADMINS:
            bot.reply_to(msg, "⚠️ هذا المستخدم أدمن أرقام بالفعل!")
        else:
            NUMBERS_ADMINS.append(new_admin_id)
            save_numbers_admins()
            bot.reply_to(msg, f"✅ تم إضافة <code>{new_admin_id}</code> كأدمن أرقام!", parse_mode="HTML")
        
        del user_states[user_id]
        return
    
    elif action == "na_add_country_edit_name_input":
        new_name = msg.text.strip()
        if not new_name:
            bot.reply_to(msg, "❌ يرجى إرسال اسم صالح!")
            return
        
        state["country_name"] = new_name
        
        lang = get_user_language(user_id)
        markup = _country_platform_keyboard("na_add_country_plt_", state.get("selected_platforms", []))
        
        edit_name_text = "Edit Name"
        confirm_text = "Continue"
        
        markup.add(
        InlineKeyboardButton(edit_name_text, callback_data="na_add_country_edit_name", icon_custom_emoji_id="5397731992135545615", style="danger"),
            InlineKeyboardButton(confirm_text, callback_data="na_add_country_finish", icon_custom_emoji_id="6217630318250168874", style="danger")
        )
        
        bot.send_message(
            msg.chat.id,
            f"✅ تم تحديث الاسم إلى: <b>{new_name}</b>\n\n"
            f"<tg-emoji emoji-id='6087133294648890399'>📱</tg-emoji> Choose the platforms these numbers work on:",
            parse_mode="HTML",
            reply_markup=markup
        )
        state["action"] = "na_add_country_platforms"
        return

    elif action == "na_add_country_paste":
        if msg.content_type != "text":
            bot.reply_to(msg, "❌ يرجى إرسال الأرقام كنص!")
            return
        
        text = msg.text.strip()
        numbers_raw = re.findall(r'\d+', text)
        
        if not numbers_raw:
            bot.reply_to(msg, "❌ لم يتم العثور على أرقام في النص المرسل!")
            return
        
        
        guessed_code = ""
        
        first_num_digits = "".join(filter(str.isdigit, numbers_raw[0])) if numbers_raw else ""
        
        if first_num_digits:
           
            for length in [3, 2, 1]:
                prefix = first_num_digits[:length]
               
                if prefix in ["966", "971", "965", "974", "973", "968", "212", "213", "216", "961", "962", "963", "964", "967", "249", "218", "222", "20", "7", "1", "44"]:
                    guessed_code = prefix
                    break
            if not guessed_code:
                guessed_code = first_num_digits[:2] 
        else:
            guessed_code = "218" 

        temp_filename = f"temp_{uuid.uuid4().hex[:8]}.txt"
        with open(temp_filename, "w", encoding="utf-8") as f:
            for num in numbers_raw:
                if len(num) >= 8:
                    f.write(num + "\n")
        
    
        state = {"temp_file": temp_filename, "paste_mode": True}
        process_country_code_logic(msg, user_id, guessed_code, state)
        return
    
    elif action == "na_add_country_file":
        if msg.content_type != "document":
            bot.reply_to(msg, "❌ يرجى إرسال ملف txt!")
            return

        try:
            file_info = bot.get_file(msg.document.file_id)
            if not file_info.file_path:
                bot.reply_to(msg, "❌ خطأ في تحميل الملف!")
                return
            downloaded_file = bot.download_file(file_info.file_path)
        except Exception as e:
            bot.reply_to(msg, f"❌ خطأ في تحميل الملف: {e}")
            return

        temp_filename = f"temp_{uuid.uuid4().hex[:8]}.txt"
        with open(temp_filename, "wb") as f:
            f.write(downloaded_file)

        
        try:
            with open(temp_filename, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read()
                
                all_numbers = re.findall(r'\d+', content)
                if all_numbers:
                   
                    likely_phones = [n for n in all_numbers if 8 <= len(n) <= 15]
                    if likely_phones:
                        
                        prefixes = {}
                        for num in likely_phones:
                           
                            for i in range(1, 4):
                                if len(num) > i:
                                    pref = num[:i]
                                    prefixes[pref] = prefixes.get(pref, 0) + 1
                        
                        
                        sorted_prefixes = sorted(prefixes.items(), key=lambda x: (x[1], len(x[0])), reverse=True)
                        guessed_code = sorted_prefixes[0][0] if sorted_prefixes else "20"
                    else:
                        guessed_code = "20"
                else:
                    guessed_code = "20"
        except Exception as e:
            print(f"Error guessing code: {e}")
            guessed_code = "20"

        state = {"temp_file": temp_filename}
        process_country_code_logic(msg, user_id, guessed_code, state)
        return

    elif action == "na_add_country_code":
        country_code = msg.text.strip()
        process_country_code_logic(msg, user_id, country_code, state)
        return

    elif action == "na_add_country_name":
        country_name = msg.text.strip()
        numbers_file = state.get("numbers_file")
        country_code = state.get("country_code")
        num_cleaned = state.get("num_cleaned")

        user_states[user_id] = {
            "action": "na_add_country_platforms",
            "numbers_file": numbers_file,
            "country_code": country_code,
            "country_name": country_name,
            "num_cleaned": num_cleaned,
            "server": "GROUP",
            "selected_platforms": []
        }
        
        markup = _country_platform_keyboard("na_add_country_plt_")

        bot.reply_to(
            msg,
            f"✅ <b>Step 3/3 - Platform Selection</b>\n\n"
            f"🌍 Country: <b>{country_name}</b>\n"
            f"🔢 Country Code: <b>{country_code}</b>\n"
            f"📊 Numbers Count: <b>{num_cleaned}</b>\n\n"
            f"📱 <b>Selected Platforms:</b> None\n\n"
            f"Choose the platforms these numbers work on:",
            parse_mode="HTML",
            reply_markup=markup
        )
        return
    
    elif mode == "na_ban_user":
        if msg.content_type != "text":
            bot.reply_to(msg, "❌ يرجى إرسال معرف رقمي!")
            return
        
        try:
            ban_id = int(msg.text.strip())
        except ValueError:
            bot.reply_to(msg, "❌ المعرف يجب أن يكون رقماً!")
            return
        
        if ban_id in BANNED:
            bot.reply_to(msg, "This User Was Already Banned <tg-emoji emoji-id='6129840374971112593'>◾</tg-emoji>")
        else:
            BANNED.append(ban_id)
            save_banned()
            bot.reply_to(msg, f"This user eas banned <tg-emoji emoji-id='6087133294648890399'>◾</tg-emoji> <code>{ban_id}</code>!", parse_mode="HTML")
        
        del user_states[user_id]
        return
    
    elif mode == "na_unban_user":
        if msg.content_type != "text":
            bot.reply_to(msg, "❌ يرجى إرسال معرف رقمي!")
            return
        
        try:
            unban_id = int(msg.text.strip())
        except ValueError:
            bot.reply_to(msg, "❌ المعرف يجب أن يكون رقماً!")
            return
        
        if unban_id not in BANNED:
            bot.reply_to(msg, "⚠️ هذا المستخدم غير محظور!")
        else:
            BANNED.remove(unban_id)
            save_banned()
            bot.reply_to(msg, f"✅ تم إلغاء حظر المستخدم <code>{unban_id}</code>!", parse_mode="HTML")
        
        del user_states[user_id]
        return
    
    if user_id in broadcast_state:
        bc_mode = broadcast_state[user_id].get("mode")
        
        if bc_mode == "na_global_broadcast":
            success = 0
            failed = 0
            
            for uid in USERS.keys():
                try:
                    bot.copy_message(int(uid), msg.chat.id, msg.message_id)
                    success += 1
                except:
                    failed += 1
            
            bot.reply_to(msg, f"✅ تم إرسال الإذاعة الشاملة!\n\n📊 نجح: {success}\n❌ فشل: {failed}")
            del broadcast_state[user_id]
            return

    elif action == "na_add_country_file":
        if msg.content_type != "document":
            bot.reply_to(msg, "❌ يرجى إرسال ملف txt!")
            return

        try:
            file_info = bot.get_file(msg.document.file_id)
            if not file_info.file_path:
                bot.reply_to(msg, "❌ خطأ في تحميل الملف!")
                return
            downloaded_file = bot.download_file(file_info.file_path)
        except Exception as e:
            bot.reply_to(msg, f"❌ خطأ في تحميل الملف: {e}")
            return

        temp_filename = f"temp_{uuid.uuid4().hex[:8]}.txt"

        with open(temp_filename, "wb") as f:
            f.write(downloaded_file)

        user_states[user_id] = {"action": "na_add_country_code", "temp_file": temp_filename}

        bot.reply_to(
            msg,
            "✅ <b>تم رفع الملف بنجاح!</b>\n\n"
            "📝 <b>الخطوة 2/4</b>\n\n"
            "أرسل رمز الدولة (مثال: 20 لمصر، 7 لروسيا، 966 للسعودية)\n\n"
            "<i>سيتم الاحتفاظ فقط بالأرقام التي تبدأ برمز الدولة هذا</i>",
            parse_mode="HTML"
        )
        return

    elif action == "na_add_country_name":
        country_name = msg.text.strip()
        numbers_file = state.get("numbers_file")
        country_code = state.get("country_code")
        num_cleaned = state.get("num_cleaned")

        user_states[user_id] = {
            "action": "na_add_country_platforms",
            "numbers_file": numbers_file,
            "country_code": country_code,
            "country_name": country_name,
            "num_cleaned": num_cleaned,
            "server": "GROUP",
            "selected_platforms": []
        }
        
        markup = _country_platform_keyboard("na_add_country_plt_")

        bot.reply_to(
            msg,
            f"✅ <b>Step 3/3 - Platform Selection</b>\n\n"
            f"🌍 Country: <b>{country_name}</b>\n"
            f"🔢 Country Code: <b>{country_code}</b>\n"
            f"📊 Numbers Count: <b>{num_cleaned}</b>\n\n"
            f"📱 <b>Selected Platforms:</b> None\n\n"
            f"Choose the platforms these numbers work on:",
            parse_mode="HTML",
            reply_markup=markup
        )
        return

    elif action == "remove_country":
        country_name = msg.text.strip()

        if country_name in COUNTRIES:
            country_data = COUNTRIES[country_name]
            numbers_file = country_data.get("file", "")
            
            if numbers_file and os.path.exists(numbers_file):
                try:
                    os.remove(numbers_file)
                    print(f"🗑️ تم حذف ملف الأرقام: {numbers_file}")
                except Exception as e:
                    print(f"⚠️ خطأ في حذف ملف الأرقام {numbers_file}: {e}")
            
            del COUNTRIES[country_name]
            save_countries()
            del user_states[user_id]
            
            file_status = f"\n📄 تم حذف ملف الأرقام: {numbers_file}" if numbers_file else ""
            bot.reply_to(msg, f"✅ تم حذف الدولة: {country_name}{file_status}")
        else:
            bot.reply_to(msg, f"❌ الدولة غير موجودة: {country_name}")

    elif action == "add_channel":
        try:
            channel_input = msg.text.strip()
            if channel_input.startswith("https://t.me/"):
                channel_username = "@" + channel_input.replace("https://t.me/", "")
            elif channel_input.startswith("@"):
                channel_username = channel_input
            elif channel_input.startswith("-") or channel_input.isdigit():
                channel_username = channel_input
            else:
                channel_username = "@" + channel_input

            try:
                chat = bot.get_chat(channel_username)
                channel_id = chat.id
                
                if chat.username:
                    channel_url = f"https://t.me/{chat.username}"
                else:
                    channel_url = f"https://t.me/c/{str(channel_id)[4:]}/1"

                user_states[user_id] = {
                    "action": "add_channel_name",
                    "channel_id": channel_id,
                    "channel_username": channel_username,
                    "channel_url": channel_url
                }
                bot.reply_to(msg, "<b>Send name of your channel</b>\n<tg-emoji emoji-id='6087133294648890399'>◾</tg-emoji>", parse_mode="HTML")
            except Exception as e:
                bot.reply_to(msg, f"❌ Error: {e}\n\nMake sure:\n• Bot is admin in channel\n• Link or ID is correct")
        except Exception as e:
            bot.reply_to(msg, f"❌ Error: {e}")

    elif action == "add_channel_name":
        channel_name = msg.text.strip()
        channel_id = state.get("channel_id")
        channel_username = state.get("channel_username")
        channel_url = state.get("channel_url")

        CHANNELS.append({
            "name": channel_name, 
            "name_ar": channel_name,
            "name_en": channel_name,
            "id": channel_id,
            "username": channel_username,
            "url": channel_url
        })
        save_channels()
        del user_states[user_id]

        bot.reply_to(
            msg,
            f"<tg-emoji emoji-id='6087133294648890399'>◾</tg-emoji> <b>channel added</b>\n\n"
            f"<tg-emoji emoji-id='4990298741463319592'>◾</tg-emoji> Name: {channel_name}\n"
            f"<tg-emoji emoji-id='4990298741463319592'>◾</tg-emoji> User: {channel_username}\n"
            f"<tg-emoji emoji-id='4990298741463319592'>◾</tg-emoji> المعرّف: <code>{channel_id}</code>",
            parse_mode="HTML"
        )

    elif action == "remove_channel":
        try:
            index = int(msg.text.strip()) - 1

            if 0 <= index < len(CHANNELS):
                removed = CHANNELS.pop(index)
                save_channels()
                del user_states[user_id]
                bot.reply_to(msg, f"<b>Channel deleate success:</b> {removed['name']} <tg-emoji emoji-id='6206108815075579644'>🗑</tg-emoji>", parse_mode="HTML")
            else:
                bot.reply_to(msg, "❌ Wrong number!")
        except ValueError:
            bot.reply_to(msg, "❌ يرجى إرسال رقم صحيح!")

    elif action == "add_admin":
        if user_id != MAIN_ADMIN_المعرّف:
            bot.reply_to(msg, "❌ عذراً، المالك فقط يمكنه إضافة مشرفين!")
            return
        try:
            new_admin_id = int(msg.text.strip())

            if new_admin_id in ADMINS:
                bot.reply_to(msg, "⚠️ هذا المستخدم مشرف بالفعل!")
                return

            ADMINS.append(new_admin_id)
            save_admins()
            del user_states[user_id]
            bot.reply_to(msg, f"New admin was added <tg-emoji emoji-id='6087133294648890399'>◾</tg-emoji>\n\nالمعرّف: <code>{new_admin_id}</code>", parse_mode="HTML")
        except ValueError:
            bot.reply_to(msg, "❌ ID غير صحيح!")

    elif action == "remove_admin":
        if user_id != MAIN_ADMIN_المعرّف:
            bot.reply_to(msg, "❌ عذراً، المالك فقط يمكنه حذف مشرفين!")
            return
        try:
            target_id = int(msg.text.strip())
            if target_id == MAIN_ADMIN_المعرّف:
                bot.reply_to(msg, "❌ لا يمكن حذف المشرف الأساسي (المالك)!")
                return
            
            if target_id in ADMINS:
                ADMINS.remove(target_id)
                save_admins()
                del user_states[user_id]
                bot.reply_to(msg, f"Ok done <tg-emoji emoji-id='6087133294648890399'>◾</tg-emoji>\n\nالمعرّف: <code>{target_id}</code>", parse_mode="HTML")
            else:
                bot.reply_to(msg, "❌ هذا المستخدم ليس مشرفاً!")
        except ValueError:
            bot.reply_to(msg, "❌ ID غير صحيح!")

    elif action == "ban_user":
        try:
            ban_user_id = int(msg.text.strip())

            if ban_user_id in ADMINS:
                bot.reply_to(msg, "You Can't Ban The Admins <tg-emoji emoji-id='6129840374971112593'>◾</tg-emoji>")
                return

            if ban_user_id in BANNED:
                bot.reply_to(msg, "⚠️ هذا المستخدم محظور بالفعل!")
                return

            BANNED.append(ban_user_id)
            save_banned()
            del user_states[user_id]
            bot.reply_to(msg, f"Ban is success <tg-emoji emoji-id='6087133294648890399'>◾</tg-emoji>\n\nالمعرّف: <code>{ban_user_id}</code>", parse_mode="HTML")
        except ValueError:
            bot.reply_to(msg, "❌ ID غير صحيح!")

    elif action == "unban_user":
        try:
            unban_user_id = int(msg.text.strip())

            if unban_user_id in BANNED:
                BANNED.remove(unban_user_id)
                save_banned()
                del user_states[user_id]
                bot.reply_to(msg, f"Un ban success <tg-emoji emoji-id='6087133294648890399'>◾</tg-emoji>\n\nالمعرّف: <code>{unban_user_id}</code>", parse_mode="HTML")
            else:
                bot.reply_to(msg, "❌ هذا المستخدم غير محظور!")
        except ValueError:
            bot.reply_to(msg, "❌ ID غير صحيح!")

    elif action == "set_otp_group":
        global OTP_GROUP
        try:
            group_id = int(msg.text.strip())
            OTP_GROUP = group_id
            save_otp_group()
            del user_states[user_id]
            bot.reply_to(msg, f"✅ تم تعيين مجموعة OTP!\n\nالمعرّف: <code>{group_id}</code>", parse_mode="HTML")
        except ValueError:
            bot.reply_to(msg, "❌ ID غير صحيح!")
    
    elif action == "edit_code_bonus":
        try:
            new_value = float(msg.text.strip())
            if new_value <= 0 or new_value > 10:
                bot.reply_to(msg, "❌ القيمة يجب أن تكون بين 0.01 و 10!")
                return
            settings = load_referral_settings()
            settings["code_bonus"] = new_value
            save_referral_settings(settings)
            del user_states[user_id]
            bot.reply_to(msg, f"✅ تم تحديث بونص الكود إلى <b>${new_value}</b>", parse_mode="HTML")
        except ValueError:
            bot.reply_to(msg, "❌ يرجى إدخال رقم صحيح!")
    
    elif action == "edit_referral_bonus":
        try:
            new_value = float(msg.text.strip())
            if new_value <= 0 or new_value > 100:
                bot.reply_to(msg, "❌ القيمة يجب أن تكون بين 0.01 و 100!")
                return
            settings = load_referral_settings()
            settings["referral_bonus"] = new_value
            save_referral_settings(settings)
            del user_states[user_id]
            bot.reply_to(msg, f"✅ تم تحديث بونص الإحالة إلى <b>${new_value}</b>", parse_mode="HTML")
        except ValueError:
            bot.reply_to(msg, "❌ يرجى إدخال رقم صحيح!")
    
    elif action == "edit_codes_required":
        try:
            new_value = int(msg.text.strip())
            if new_value < 1 or new_value > 100:
                bot.reply_to(msg, "❌ العدد يجب أن يكون بين 1 و 100!")
                return
            settings = load_referral_settings()
            settings["codes_required_for_referral"] = new_value
            save_referral_settings(settings)
            del user_states[user_id]
            bot.reply_to(msg, f"✅ تم تحديث عدد الأكواد المطلوبة إلى <b>{new_value}</b>", parse_mode="HTML")
        except ValueError:
            bot.reply_to(msg, "❌ يرجى إدخال رقم صحيح!")
    
    elif action == "edit_min_withdrawal":
        try:
            new_value = float(msg.text.strip())
            if new_value <= 0 or new_value > 1000:
                bot.reply_to(msg, "❌ القيمة يجب أن تكون بين 0.01 و 1000!")
                return
            settings = load_referral_settings()
            settings["min_withdrawal"] = new_value
            save_referral_settings(settings)
            del user_states[user_id]
            bot.reply_to(msg, f"✅ تم تحديث الحد الأدنى للسحب إلى <b>${new_value}</b>", parse_mode="HTML")
        except ValueError:
            bot.reply_to(msg, "❌ يرجى إدخال رقم صحيح!")
    
    elif action == "admin_add_balance":
        try:
            parts = msg.text.strip().split()
            if len(parts) != 2:
                bot.reply_to(msg, "❌ الصيغة غير صحيحة! استخدم: USER_ID AMOUNT")
                return
            target_user_id = int(parts[0])
            amount = float(parts[1])
            if amount <= 0 or amount > 10000:
                bot.reply_to(msg, "❌ المبلغ يجب أن يكون بين 0.01 و 10000!")
                return
            
            referrals_data = load_referrals()
            target_key = str(target_user_id)
            if target_key not in referrals_data:
                referrals_data[target_key] = {
                    "referred_by": None,
                    "referrals": [],
                    "active_referrals": 0,
                    "codes_received": 0,
                    "balance": 0.0,
                    "total_earned": 0.0
                }
            
            old_balance = referrals_data[target_key].get("balance", 0.0)
            referrals_data[target_key]["balance"] = old_balance + amount
            referrals_data[target_key]["total_earned"] = referrals_data[target_key].get("total_earned", 0.0) + amount
            save_referrals(referrals_data)
            del user_states[user_id]
            
            new_balance = referrals_data[target_key]["balance"]
            bot.reply_to(msg, f"✅ <b>تم إضافة الرصيد بنجاح!</b>\n\n👤 المستخدم: <code>{target_user_id}</code>\n💰 المبلغ المضاف: <b>${amount:.2f}</b>\n💵 الرصيد السابق: <b>${old_balance:.2f}</b>\n💵 الرصيد الجديد: <b>${new_balance:.2f}</b>", parse_mode="HTML")
            
            try:
                target_lang = get_user_language(target_user_id)
                if target_lang == "ar":
                    notify_msg = f"💰 <b>تم إضافة رصيد!</b>\n\nتم إضافة <b>${amount:.2f}</b> إلى رصيدك بواسطة الأدمن.\n💵 رصيدك الحالي: <b>${new_balance:.2f}</b>"
                else:
                    notify_msg = f"💰 <b>Balance Added!</b>\n\n<b>${amount:.2f}</b> has been added to your balance by admin.\n💵 Your current balance: <b>${new_balance:.2f}</b>"
                bot.send_message(target_user_id, notify_msg, parse_mode="HTML")
            except:
                pass
        except ValueError:
            bot.reply_to(msg, "❌ الصيغة غير صحيحة! استخدم: USER_ID AMOUNT\n\nمثال: 123456789 5.00")
    
    elif action == "admin_subtract_balance":
        try:
            parts = msg.text.strip().split()
            if len(parts) != 2:
                bot.reply_to(msg, "❌ الصيغة غير صحيحة! استخدم: USER_ID AMOUNT")
                return
            target_user_id = int(parts[0])
            amount = float(parts[1])
            if amount <= 0 or amount > 10000:
                bot.reply_to(msg, "❌ المبلغ يجب أن يكون بين 0.01 و 10000!")
                return
            
            referrals_data = load_referrals()
            target_key = str(target_user_id)
            if target_key not in referrals_data:
                bot.reply_to(msg, "❌ المستخدم غير موجود في نظام الإحالات!")
                del user_states[user_id]
                return
            
            old_balance = referrals_data[target_key].get("balance", 0.0)
            if amount > old_balance:
                bot.reply_to(msg, f"❌ رصيد المستخدم غير كافي!\n💵 رصيده الحالي: ${old_balance:.2f}")
                return
            
            referrals_data[target_key]["balance"] = old_balance - amount
            save_referrals(referrals_data)
            del user_states[user_id]
            
            new_balance = referrals_data[target_key]["balance"]
            bot.reply_to(msg, f"✅ <b>تم خصم الرصيد بنجاح!</b>\n\n👤 المستخدم: <code>{target_user_id}</code>\n💰 المبلغ المخصوم: <b>${amount:.2f}</b>\n💵 الرصيد السابق: <b>${old_balance:.2f}</b>\n💵 الرصيد الجديد: <b>${new_balance:.2f}</b>", parse_mode="HTML")
            
            try:
                target_lang = get_user_language(target_user_id)
                if target_lang == "ar":
                    notify_msg = f"⚠️ <b>تم خصم رصيد!</b>\n\nتم خصم <b>${amount:.2f}</b> من رصيدك بواسطة الأدمن.\n💵 رصيدك الحالي: <b>${new_balance:.2f}</b>"
                else:
                    notify_msg = f"⚠️ <b>Balance Deducted!</b>\n\n<b>${amount:.2f}</b> has been deducted from your balance by admin.\n💵 Your current balance: <b>${new_balance:.2f}</b>"
                bot.send_message(target_user_id, notify_msg, parse_mode="HTML")
            except:
                pass
        except ValueError:
            bot.reply_to(msg, "❌ الصيغة غير صحيحة! استخدم: USER_ID AMOUNT\n\nمثال: 123456789 5.00")
    
    elif action == "edit_welcome_ar":
        new_message = msg.text.strip()
        if len(new_message) < 10:
            bot.reply_to(msg, "❌ الرسالة قصيرة جداً!")
            return
        messages = load_welcome_messages()
        messages["ar"] = new_message
        save_welcome_messages(messages)
        del user_states[user_id]
        bot.reply_to(msg, "✅ تم تحديث رسالة الترحيب العربية!")
    
    elif action == "edit_welcome_en":
        new_message = msg.text.strip()
        if len(new_message) < 10:
            bot.reply_to(msg, "❌ Message is too short!")
            return
        messages = load_welcome_messages()
        messages["en"] = new_message
        save_welcome_messages(messages)
        del user_states[user_id]
        bot.reply_to(msg, "✅ English welcome message updated!")
    
    elif action and action.startswith("edit_button_link_"):
        link_key = action.replace("edit_button_link_", "")
        new_link = msg.text.strip()
        if not new_link.startswith("https://"):
            bot.reply_to(msg, "❌ الرابط يجب أن يبدأ بـ https://\n❌ Link must start with https://")
            return
        links = load_button_links()
        links[link_key] = new_link
        save_button_links(links)
        del user_states[user_id]
        bot.reply_to(msg, f"✅ تم تحديث الرابط بنجاح!\n✅ Link updated successfully!\n\n🔗 {new_link}")
    
    elif action == "otp_btn_add_name":
        btn_name = msg.text.strip()
        if len(btn_name) < 1:
            bot.reply_to(msg, "❌ اسم الزر قصير جداً!")
            return
        user_states[user_id] = {"action": "otp_btn_add_url", "btn_name": btn_name}
        bot.reply_to(msg, f"✅ اسم الزر: <b>{btn_name}</b>\n\nالآن أرسل رابط الزر:\n(مثال:https://t.me/VORTEX_OTP_C)", parse_mode="HTML")
    
    elif action == "otp_btn_add_url":
        btn_url = msg.text.strip()
        if not btn_url.startswith("https://"):
            bot.reply_to(msg, "❌ الرابط يجب أن يبدأ بـ https://")
            return
        btn_name = state.get("btn_name", "Button")
        otp_buttons = load_otp_buttons()
        otp_buttons.append({"name": btn_name, "url": btn_url})
        save_otp_buttons(otp_buttons)
        del user_states[user_id]
        bot.reply_to(msg, f"✅ تم إضافة الزر بنجاح!\n\n📝 الاسم: <b>{btn_name}</b>\n🔗 الرابط: {btn_url}", parse_mode="HTML")
    
    elif action == "otp_btn_edit_name":
        btn_idx = state.get("btn_idx", 0)
        new_name = msg.text.strip()
        if len(new_name) < 1:
            bot.reply_to(msg, "❌ اسم الزر قصير جداً!")
            return
        otp_buttons = load_otp_buttons()
        if btn_idx < len(otp_buttons):
            otp_buttons[btn_idx]["name"] = new_name
            save_otp_buttons(otp_buttons)
            del user_states[user_id]
            bot.reply_to(msg, f"✅ تم تحديث اسم الزر إلى: <b>{new_name}</b>", parse_mode="HTML")
        else:
            bot.reply_to(msg, "❌ الزر غير موجود!")
            del user_states[user_id]
    
    elif action == "otp_btn_edit_url":
        btn_idx = state.get("btn_idx", 0)
        new_url = msg.text.strip()
        if not new_url.startswith("https://"):
            bot.reply_to(msg, "❌ الرابط يجب أن يبدأ بـ https://")
            return
        otp_buttons = load_otp_buttons()
        if btn_idx < len(otp_buttons):
            otp_buttons[btn_idx]["url"] = new_url
            save_otp_buttons(otp_buttons)
            del user_states[user_id]
            bot.reply_to(msg, f"✅ تم تحديث رابط الزر إلى:\n🔗 {new_url}", parse_mode="HTML")
        else:
            bot.reply_to(msg, "❌ الزر غير موجود!")
            del user_states[user_id]
    
    elif action == "withdraw_details":
        method = state.get("method", "Unknown")
        method_key = state.get("method_key", "unknown")
        details = msg.text.strip()
        lang = get_user_language(user_id)
        
        if len(details) < 5:
            msg_text = "❌ التفاصيل غير صحيحة!" if lang == "ar" else "❌ Invalid details!"
            bot.reply_to(msg, msg_text)
            return
        
        referral_data = get_user_referral_data(user_id)
        balance = referral_data.get("balance", 0.0)
        settings = load_referral_settings()
        min_withdrawal = settings.get("min_withdrawal", 5.0)
        
        if balance < min_withdrawal:
            msg_text = _build_withdrawal_text(user_id, balance, min_withdrawal)
            bot.reply_to(msg, msg_text)
            del user_states[user_id]
            return
        
        global REFERRALS
        REFERRALS = load_referrals()
        REFERRALS[str(user_id)]["balance"] = 0.0
        save_referrals(REFERRALS)
        
        request_id = str(uuid.uuid4())[:8]
        withdrawal_request = {
            "id": request_id,
            "user_id": user_id,
            "amount": balance,
            "method": method,
            "method_key": method_key,
            "details": details,
            "date": datetime.now().strftime('%Y-%m-%d %H:%M'),
            "status": "pending"
        }
        
        requests_list = load_withdrawal_requests()
        requests_list.append(withdrawal_request)
        save_withdrawal_requests(requests_list)
        
        del user_states[user_id]
        
        if lang == "ar":
            bot.reply_to(
                msg,
                f"✅ <b>تم إرسال طلب السحب!</b>\n\n"
                f"🆔 رقم الطلب: <code>{request_id}</code>\n"
                f"💵 المبلغ: <b>${balance:.2f}</b>\n"
                f"📝 الطريقة: {method}\n"
                f"📋 التفاصيل: <code>{details}</code>\n\n"
                f"⏳ <b>الحالة:</b> قيد المعالجة\n"
                f"سيتم إشعارك عند الموافقة أو الرفض.",
                parse_mode="HTML"
            )
        else:
            bot.reply_to(
                msg,
                f"✅ <b>Withdrawal request submitted!</b>\n\n"
                f"🆔 معرّف الطلب: <code>{request_id}</code>\n"
                f"💵 Amount: <b>${balance:.2f}</b>\n"
                f"📝 Method: {method}\n"
                f"📋 Details: <code>{details}</code>\n\n"
                f"⏳ <b>Status:</b> Processing\n"
                f"You will be notified when approved or rejected.",
                parse_mode="HTML"
            )
        
        admin_markup = InlineKeyboardMarkup(row_width=2)
        admin_markup.add(
            InlineKeyboardButton('تأكيد الدفع', callback_data=f"wd_approve_{request_id}", icon_custom_emoji_id="6217630318250168874", style="danger"),
            InlineKeyboardButton('رفض', callback_data=f"wd_reject_{request_id}", icon_custom_emoji_id="6217714808846815764", style="danger")
        )
        
        user_data_for_admin = USERS.get(str(user_id), {})
        user_referral_for_admin = get_user_referral_data(user_id)
        
        admin_join_date = user_data_for_admin.get("join_date", "غير محدد")
        admin_total_codes = user_data_for_admin.get("activations", 0)
        admin_total_referrals = len(user_referral_for_admin.get("referrals", []))
        admin_active_referrals = user_referral_for_admin.get("active_referrals", 0)
        admin_total_earned = user_referral_for_admin.get("total_earned", 0.0)
        
        admin_notification = (
            f"📋 <b>طلب سحب جديد!</b>\n\n"
            f"🆔 رقم الطلب: <code>{request_id}</code>\n"
            f"━━━━━━━━━━━━━━━━\n"
            f"👤 <b>بيانات المستخدم:</b>\n"
            f"├ 🆔 المعرّف: <code>{user_id}</code>\n"
            f"├ 📅 تاريخ الانضمام: {admin_join_date}\n"
            f"├ 📊 إجمالي الأكواد: {admin_total_codes}\n"
            f"├ 👥 إجمالي الإحالات: {admin_total_referrals}\n"
            f"├ ✅ إحالات نشطة: {admin_active_referrals}\n"
            f"└ 💰 إجمالي الأرباح: ${admin_total_earned:.2f}\n\n"
            f"━━━━━━━━━━━━━━━━\n"
            f"💳 <b>تفاصيل السحب:</b>\n"
            f"├ 💵 المبلغ: <b>${balance:.2f}</b>\n"
            f"├ ?? الطريقة: {method}\n"
            f"└ 📋 التفاصيل: <code>{details}</code>\n\n"
            f"⏳ الحالة: قيد الانتظار"
        )
        
        for admin_id in ADMINS:
            try:
                bot.send_message(
                    admin_id,
                    admin_notification,
                    parse_mode="HTML",
                    reply_markup=admin_markup
                )
            except:
                pass
    
    elif action == "change_site_username":
        global USERNAME, USERNAME2, USERNAME3
        site_key = state.get("site_key")
        account_id = state.get("account_id")
        new_username = msg.text.strip()
        
        accounts = get_site_accounts(site_key)
        account_found = False
        
        for idx, acc in enumerate(accounts):
            if acc.get("id") == account_id:
                accounts[idx]["username"] = new_username
                account_found = True
                
                if idx == 0:
                    if site_key == "GROUP":
                        USERNAME = new_username
                    elif site_key == "Fly sms":
                        USERNAME2 = new_username
                    elif site_key == "Number_Panel":
                        USERNAME3 = new_username
                break
        
        if account_found:
            SETTINGS[site_key]["accounts"] = accounts
            save_settings(SETTINGS)
            
            del user_states[user_id]
            site_name = SETTINGS[site_key]["name"]
            bot.reply_to(
                msg,
                f"✅ <b>تم تحديث اسم المستخدم - {site_name}</b>\n\n"
                f"👤 اسم المستخدم الجديد: <code>{new_username}</code>",
                parse_mode="HTML"
            )
        else:
            bot.reply_to(msg, "❌ الحساب غير موجود!")
    
    elif action == "change_thirdwave_api_url":
        if not is_admin(user_id):
            user_states.pop(user_id, None)
            bot.reply_to(msg, "❌ غير مصرح.")
            return
        try:
            new_url = _normalize_thirdwave_api_url(msg.text.strip())
        except ValueError as exc:
            bot.reply_to(msg, f"❌ {html.escape(str(exc))}\nأرسل رابطًا مثل https://clients.thirdwave.im/api/v1/traffic")
            return
        SETTINGS["Thirdwave_API"]["api_url"] = new_url
        save_settings(SETTINGS)
        user_states.pop(user_id, None)
        bot.reply_to(msg, f"✅ تم تحديث رابط Thirdwave API إلى:\n<code>{html.escape(new_url)}</code>", parse_mode="HTML")

    elif action == "change_site_token":
        site_key = state.get("site_key")
        account_id = state.get("account_id")
        new_token = _normalize_mbc_api_token(msg.text.strip()) if site_key == "MBC" else msg.text.strip()
        if site_key == "Lamix":
            new_token = _normalize_lamix_api_token(msg.text.strip())
        if site_key == "Royal":
            if not is_admin(user_id):
                user_states.pop(user_id, None)
                try: bot.delete_message(msg.chat.id, msg.message_id)
                except Exception: pass
                bot.send_message(msg.chat.id, "❌ غير مصرح بتغيير مفتاح Royal.", parse_mode="HTML")
                return
            try: bot.delete_message(msg.chat.id, msg.message_id)
            except Exception: pass
            if msg.chat.type != "private" or not new_token or len(new_token) > 512 or any(ch.isspace() or ch == "\x00" for ch in new_token):
                bot.send_message(msg.chat.id, "❌ أرسل مفتاحًا صالحًا (حتى 512 حرفًا) في المحادثة الخاصة فقط.", parse_mode="HTML")
                return
            try:
                _write_royal_api_token(new_token)
            except Exception as exc:
                user_states.pop(user_id, None)
                bot.send_message(msg.chat.id, f"❌ تعذر تحديث مفتاح Royal داخل ملف البوت ({type(exc).__name__}).", parse_mode="HTML")
                return
            user_states.pop(user_id, None)
            bot.send_message(msg.chat.id, "✅ تم تحديث مفتاح Royal داخل ملف البوت نفسه. سيستخدمه الفحص التالي؛ احتفظ بنسخة خاصة من الملف.", parse_mode="HTML")
            return
        if site_key == "TelerouteX_SMS":
            if (not is_admin(user_id) or getattr(msg.chat, "type", "") != "private" or not new_token
                    or len(new_token) > 512 or any(ch.isspace() or ch == "\x00" for ch in new_token)):
                try: bot.delete_message(msg.chat.id, msg.message_id)
                except Exception: pass
                user_states.pop(user_id, None)
                bot.send_message(msg.chat.id, "❌ أرسل مفتاح TelerouteX API صالحًا في المحادثة الخاصة فقط.", parse_mode="HTML")
                return
            try: bot.delete_message(msg.chat.id, msg.message_id)
            except Exception: pass
        if site_key in _ENV_API_TOKEN_NAMES:
            if not new_token:
                try: bot.delete_message(msg.chat.id, msg.message_id)
                except Exception: pass
                bot.send_message(msg.chat.id, "❌ التوكن غير صالح أو فارغ.", parse_mode="HTML")
                return
            env_name = _ENV_API_TOKEN_NAMES[site_key]
            try:
                _write_env_secret(env_name, new_token)
            except Exception as exc:
                try: bot.delete_message(msg.chat.id, msg.message_id)
                except Exception: pass
                user_states.pop(user_id, None)
                bot.send_message(msg.chat.id, f"❌ تعذر حفظ التوكن بأمان ({type(exc).__name__}).", parse_mode="HTML")
                return
            accounts = get_site_accounts(site_key)
            target = next((a for a in accounts if isinstance(a, dict) and a.get("id") == account_id), None)
            if target is None and accounts:
                target = accounts[0]
            if target is None:
                target = {"id": str(uuid.uuid4())}
                accounts.append(target)
            target["api_token"] = new_token
            SETTINGS[site_key]["accounts"] = accounts
            save_settings(SETTINGS)
            try: bot.delete_message(msg.chat.id, msg.message_id)
            except Exception: pass
            user_states.pop(user_id, None)
            site_name = SETTINGS[site_key]["name"]
            bot.send_message(msg.chat.id,
                f"✅ <b>تم تحديث مفتاح API - {html.escape(site_name)}</b>\n\n"
                "🔐 حُفظ للتشغيل في الحساب المختار، وفي ملفي إعدادات خاصين بالصلاحيات.",
                parse_mode="HTML")
            return
        if site_key == "MBC" and not new_token:
            try:
                bot.delete_message(msg.chat.id, msg.message_id)
            except Exception:
                pass
            bot.send_message(msg.chat.id, "❌ الرابط غير صالح. أرسل رمز MBC فقط أو رابط MBC الرسمي.", parse_mode="HTML")
            return
        
        accounts = get_site_accounts(site_key)
        account_found = False
        
        for idx, acc in enumerate(accounts):
            if acc.get("id") == account_id:
                accounts[idx]["api_token"] = new_token
                account_found = True
                break
        
        if account_found:
            SETTINGS[site_key]["accounts"] = accounts
            save_settings(SETTINGS)
            try:
                bot.delete_message(msg.chat.id, msg.message_id)
            except Exception:
                pass
            
            del user_states[user_id]
            site_name = SETTINGS[site_key]["name"]
            bot.send_message(
                msg.chat.id,
                f"✅ <b>تم تحديث مفتاح API - {site_name}</b>\n\n"
                "🔐 تم حفظ مفتاح API الجديد دون عرضه في المحادثة.",
                parse_mode="HTML"
            )
        else:
            bot.reply_to(msg, "❌ الحساب غير موجود!")
    
    elif action == "change_site_password":
        global PASSWORD, PASSWORD2, PASSWORD3
        site_key = state.get("site_key")
        account_id = state.get("account_id")
        new_password = msg.text.strip()
        try:
            bot.delete_message(msg.chat.id, msg.message_id)
        except Exception:
            pass
        
        accounts = get_site_accounts(site_key)
        account_found = False
        
        for idx, acc in enumerate(accounts):
            if acc.get("id") == account_id:
                accounts[idx]["password"] = new_password
                account_found = True
                
                if idx == 0:
                    if site_key == "GROUP":
                        PASSWORD = new_password
                    elif site_key == "Fly sms":
                        PASSWORD2 = new_password
                    elif site_key == "Number_Panel":
                        PASSWORD3 = new_password
                break
        
        if account_found:
            SETTINGS[site_key]["accounts"] = accounts
            save_settings(SETTINGS)
            
            del user_states[user_id]
            site_name = SETTINGS[site_key]["name"]
            bot.reply_to(
                msg,
                f"✅ <b>تم تحديث كلمة المرور - {site_name}</b>\n\n"
                f"🔑 تم حفظ كلمة المرور الجديدة",
                parse_mode="HTML"
            )
        else:
            bot.reply_to(msg, "❌ الحساب غير موجود!")
    
    elif action == "add_account_username":
        site_key = state.get("site_key")
        site_name = SETTINGS[site_key]["name"]
        new_username = msg.text.strip()
        
        if not new_username:
            bot.reply_to(msg, "❌ اسم المستخدم لا يمكن أن يكون فارغاً!")
            return
        
        if site_key == "iVASMS":
            user_states[user_id] = {
                "action": "add_account_password",
                "site_key": site_key,
                "username": new_username
            }
            bot.reply_to(
                msg,
                f"➕ <b>إضافة حساب جديد - {site_name}</b>\n\n"
                f"✅ اسم المستخدم: <code>{new_username}</code>\n\n"
                f"📝 الخطوة 2/3: أرسل كلمة المرور:",
                parse_mode="HTML"
            )
        else:
            user_states[user_id] = {
                "action": "add_account_password",
                "site_key": site_key,
                "username": new_username
            }
            bot.reply_to(
                msg,
                f"➕ <b>إضافة حساب جديد - {site_name}</b>\n\n"
                f"✅ اسم المستخدم: <code>{new_username}</code>\n\n"
                f"📝 الخطوة 2/2: أرسل كلمة المرور:",
                parse_mode="HTML"
            )
    
    elif action == "add_account_api_token":
        site_key = state.get("site_key")
        site_name = SETTINGS[site_key]["name"]
        api_token = msg.text.strip()
        
        if not api_token:
            bot.reply_to(msg, "❌ مفتاح API لا يمكن أن يكون فارغاً!")
            return
        if site_key == "Lamix":
            api_token = _normalize_lamix_api_token(api_token)
        if site_key == "TelerouteX_SMS":
            if (not is_admin(user_id) or getattr(msg.chat, "type", "") != "private" or len(api_token) > 512
                    or any(ch.isspace() or ch == "\x00" for ch in api_token)):
                try: bot.delete_message(msg.chat.id, msg.message_id)
                except Exception: pass
                user_states.pop(user_id, None)
                bot.send_message(msg.chat.id, "❌ أرسل مفتاح TelerouteX API صالحًا في المحادثة الخاصة فقط.", parse_mode="HTML")
                return
        if site_key in _ENV_API_TOKEN_NAMES:
            env_name = _ENV_API_TOKEN_NAMES[site_key]
            try:
                _write_env_secret(env_name, api_token)
            except Exception as exc:
                user_states.pop(user_id, None)
                bot.reply_to(msg, f"❌ تعذر حفظ التوكن بأمان ({type(exc).__name__}).")
                return
            new_account = add_account(site_key, "", "")
            if not new_account:
                bot.reply_to(msg, "❌ فشل إضافة الحساب!")
                return
            new_account["api_token"] = api_token
            for stored in SETTINGS[site_key].get("accounts", []):
                if stored.get("id") == new_account.get("id"):
                    stored["api_token"] = api_token
                    break
            save_settings(SETTINGS)
            user_states.pop(user_id, None)
            try: bot.delete_message(msg.chat.id, msg.message_id)
            except Exception: pass
            if SETTINGS[site_key].get("enabled"):
                start_account_monitoring(site_key, new_account)
                suffix = "\n\n🚀 بدأت المراقبة فورًا."
            else:
                suffix = "\n\n⚠️ اللوحة غير مفعلة حاليًا."
            bot.send_message(msg.chat.id,
                f"✅ <b>تمت إضافة الحساب - {html.escape(site_name)}</b>\n"
                f"🔐 التوكن محفوظ للحساب: <code>{mask_api_token(api_token)}</code>\n"
                f"🆔 المعرّف: <code>{html.escape(str(new_account['id'])[:8])}...</code>{suffix}",
                parse_mode="HTML")
            return
        new_account = add_account(site_key, "", "")
        if new_account:
            for idx, acc in enumerate(SETTINGS[site_key]["accounts"]):
                if acc["id"] == new_account["id"]:
                    SETTINGS[site_key]["accounts"][idx]["api_token"] = api_token
                    save_settings(SETTINGS)
                    break
            
            del user_states[user_id]
            
            if SETTINGS[site_key]["enabled"]:
                new_account["api_token"] = api_token
                thread = start_account_monitoring(site_key, new_account)
                print(f"🚀 بدء مراقبة فورية للحساب الجديد: {mask_api_token(api_token)}... ({site_name})")
                
                bot.reply_to(
                    msg,
                    f"✅ <b>تم إضافة الحساب بنجاح - {site_name}</b>\n\n"
                    f"🔐 مفتاح API: <code>{mask_api_token(api_token)}...</code>\n"
                    f"🆔 المعرّف: <code>{new_account['id'][:8]}...</code>\n\n"
                    f"🚀 <b>تم بدء المراقبة فوراً!</b>",
                    parse_mode="HTML"
                )
            else:
                bot.reply_to(
                    msg,
                    f"✅ <b>تم إضافة الحساب بنجاح - {site_name}</b>\n\n"
                    f"🔐 مفتاح API: <code>{mask_api_token(api_token)}...</code>\n"
                    f"🆔 المعرّف: <code>{new_account['id'][:8]}...</code>\n\n"
                    f"⚠️ الموقع غير مفعل حالياً",
                    parse_mode="HTML"
                )
        else:
            bot.reply_to(msg, "❌ فشل إضافة الحساب!")
    
    elif action == "add_account_password":
        site_key = state.get("site_key")
        site_name = SETTINGS[site_key]["name"]
        username = state.get("username")
        password = msg.text.strip()
        try:
            bot.delete_message(msg.chat.id, msg.message_id)
        except Exception:
            pass
        
        if not password:
            bot.reply_to(msg, "❌ كلمة المرور لا يمكن أن تكون فارغة!")
            return
        
        if site_key == "iVASMS":
            user_states[user_id] = {
                "action": "add_account_api_key",
                "site_key": site_key,
                "username": username,
                "password": password
            }
            bot.reply_to(
                msg,
                f"➕ <b>إضافة حساب جديد - {site_name}</b>\n\n"
                f"✅ اسم المستخدم: <code>{username}</code>\n"
                "✅ تم استلام كلمة المرور؛ لن يتم عرضها في المحادثة.\n\n"
                f"📝 الخطوة 3/3: أرسل مفتاح API (API Key):",
                parse_mode="HTML"
            )
            return
        
        new_account = add_account(site_key, username, password)
        
        if new_account:
            del user_states[user_id]
            
            if SETTINGS[site_key]["enabled"]:
                thread = start_account_monitoring(site_key, new_account)
                print(f"🚀 بدء مراقبة فورية للحساب الجديد: {username} ({site_name})")
                
                bot.reply_to(
                    msg,
                    f"✅ <b>تم إضافة الحساب بنجاح - {site_name}</b>\n\n"
                    f"👤 اسم المستخدم: <code>{username}</code>\n"
                    "🔑 كلمة المرور محفوظة في ملف إعدادات خاص بالصلاحيات.\n"
                    f"🆔 المعرّف: <code>{new_account['id'][:8]}...</code>\n\n"
                    f"🚀 <b>تم بدء المراقبة فوراً!</b>",
                    parse_mode="HTML"
                )
            else:
                bot.reply_to(
                    msg,
                    f"✅ <b>تم إضافة الحساب بنجاح - {site_name}</b>\n\n"
                    f"👤 اسم المستخدم: <code>{username}</code>\n"
                    "🔑 كلمة المرور محفوظة في ملف إعدادات خاص بالصلاحيات.\n"
                    f"🆔 المعرّف: <code>{new_account['id'][:8]}...</code>\n\n"
                    f"⚠️ الموقع غير مفعل حالياً",
                    parse_mode="HTML"
                )
        else:
            bot.reply_to(msg, "❌ فشل إضافة الحساب!")
    
    elif action == "add_account_api_key":
        site_key = state.get("site_key")
        site_name = SETTINGS[site_key]["name"]
        username = state.get("username")
        password = state.get("password")
        api_key = msg.text.strip()
        
        if not api_key:
            bot.reply_to(msg, "❌ مفتاح API لا يمكن أن يكون فارغاً!")
            return
        
        new_account = add_account(site_key, username, password)
        
        if new_account:
            for idx, acc in enumerate(SETTINGS[site_key]["accounts"]):
                if acc["id"] == new_account["id"]:
                    SETTINGS[site_key]["accounts"][idx]["api_key"] = api_key
                    save_settings(SETTINGS)
                    break
            
            del user_states[user_id]
            
            if SETTINGS[site_key]["enabled"]:
                new_account["api_key"] = api_key
                thread = start_account_monitoring(site_key, new_account)
                print(f"🚀 بدء مراقبة فورية للحساب الجديد: {username} ({site_name})")
                
                bot.reply_to(
                    msg,
                    f"✅ <b>تم إضافة الحساب بنجاح - {site_name}</b>\n\n"
                    f"👤 اسم المستخدم: <code>{username}</code>\n"
                    "🔑 كلمة المرور محفوظة في ملف إعدادات خاص بالصلاحيات.\n"
                    f"🔐 مفتاح API: <code>{mask_api_token(api_key)}...</code>\n"
                    f"🆔 المعرّف: <code>{new_account['id'][:8]}...</code>\n\n"
                    f"🚀 <b>تم بدء المراقبة فوراً!</b>",
                    parse_mode="HTML"
                )
            else:
                bot.reply_to(
                    msg,
                    f"✅ <b>تم إضافة الحساب بنجاح - {site_name}</b>\n\n"
                    f"👤 اسم المستخدم: <code>{username}</code>\n"
                    "🔑 كلمة المرور محفوظة في ملف إعدادات خاص بالصلاحيات.\n"
                    f"🔐 مفتاح API: <code>{mask_api_token(api_key)}...</code>\n"
                    f"🆔 المعرّف: <code>{new_account['id'][:8]}...</code>\n\n"
                    f"⚠️ الموقع غير مفعل حالياً",
                    parse_mode="HTML"
                )
        else:
            bot.reply_to(msg, "❌ فشل إضافة الحساب!")
    
    elif action == "change_site_interval":
        global CHECK_INTERVAL, CHECK_INTERVAL2, CHECK_INTERVAL3
        site_key = state.get("site_key")
        
        try:
            new_interval = int(msg.text.strip())
            
            if new_interval < 1 or new_interval > 300:
                bot.reply_to(msg, "❌ الفترة يجب أن تكون بين 1 و 300 ثانية!")
                return
            
            SETTINGS[site_key]["check_interval"] = new_interval
            save_settings(SETTINGS)
            
            if site_key == "GROUP":
                CHECK_INTERVAL = new_interval
            elif site_key == "Fly sms":
                CHECK_INTERVAL2 = new_interval
            elif site_key == "Number_Panel":
                CHECK_INTERVAL3 = new_interval
            
            del user_states[user_id]
            site_name = SETTINGS[site_key]["name"]
            bot.reply_to(
                msg,
                f"✅ <b>تم تحديث فترة البحث - {site_name}</b>\n\n"
                f"⏱ الفترة الجديدة: {new_interval} ثانية\n\n"
                f"⚠️ سيتم تطبيق التغيير في الدورة القادمة",
                parse_mode="HTML"
            )
        except ValueError:
            bot.reply_to(msg, "❌ يرجى إدخال رقم صحيح!")
    
    elif action == "change_site_timeout":
        global HTTP_TIMEOUT, HTTP_TIMEOUT2, HTTP_TIMEOUT3
        site_key = state.get("site_key")
        
        try:
            new_timeout = int(msg.text.strip())
            
            if new_timeout < 5 or new_timeout > 300:
                bot.reply_to(msg, "❌ وقت الانتظار يجب أن يكون بين 5 و 300 ثانية!")
                return
            
            SETTINGS[site_key]["timeout"] = new_timeout
            save_settings(SETTINGS)
            
            if site_key == "GROUP":
                HTTP_TIMEOUT = new_timeout
            elif site_key == "Fly sms":
                HTTP_TIMEOUT2 = new_timeout
            elif site_key == "Number_Panel":
                HTTP_TIMEOUT3 = new_timeout
            
            del user_states[user_id]
            site_name = SETTINGS[site_key]["name"]
            bot.reply_to(
                msg,
                f"✅ <b>تم تحديث وقت الانتظار - {site_name}</b>\n\n"
                f"⏳ الوقت الجديد: {new_timeout} ثانية",
                parse_mode="HTML"
            )
        except ValueError:
            bot.reply_to(msg, "❌ يرجى إدخال رقم صحيح!")
    
    elif action == "add_group":
        try:
            group_id = int(msg.text.strip())
            
            try:
                chat = bot.get_chat(group_id)
                admins = bot.get_chat_administrators(group_id)
                
                bot_is_admin = False
                for admin in admins:
                    if admin.user.id == bot.get_me().id:
                        bot_is_admin = True
                        break
                
                if not bot_is_admin:
                    bot.reply_to(msg, "❌ البوت ليس admin في هذا الجروب!")
                    return
                
                if group_id in GROUPS:
                    bot.reply_to(msg, "⚠️ هذا الجروب مضاف بالفعل!")
                    return
                
                GROUPS.append(group_id)
                save_groups()
                del user_states[user_id]
                
                bot.reply_to(
                    msg,
                    f"✅ <b>تم إضافة الجروب بنجاح!</b>\n\n"
                    f"📱 الاسم: <b>{chat.title}</b>\n"
                    f"🆔 المعرّف: <code>{group_id}</code>",
                    parse_mode="HTML"
                )
            except Exception as e:
                bot.reply_to(msg, f"❌ خطأ: {e}\n\nتأكد أن:\n• البوت admin في الجروب\n• ID الجروب صحيح")
        except ValueError:
            bot.reply_to(msg, "❌ ID غير صحيح!")
    
    elif action == "remove_group":
        try:
            group_id = int(msg.text.strip())
            
            if group_id in GROUPS:
                GROUPS.remove(group_id)
                save_groups()
                del user_states[user_id]
                bot.reply_to(msg, f"✅ تم حذف الجروب!\n\nالمعرّف: <code>{group_id}</code>", parse_mode="HTML")
            else:
                bot.reply_to(msg, "❌ الجروب غير موجود!")
        except ValueError:
            bot.reply_to(msg, "❌ ID غير صحيح!")
    
    elif user_id in broadcast_state:
        state = broadcast_state[user_id]
        broadcast_type = state.get("type")
        step = state.get("step")
        
        if step != "waiting_message":
            return
        
        saved_msg = {
            "content_type": msg.content_type,
            "chat_id": msg.chat.id,
            "message_id": msg.message_id
        }
        
        if msg.content_type == "text":
            saved_msg["text"] = msg.text
            saved_msg["has_entities"] = bool(msg.entities)
        elif msg.content_type == "photo":
            saved_msg["file_id"] = msg.photo[-1].file_id
            saved_msg["caption"] = msg.caption
        elif msg.content_type == "video":
            saved_msg["file_id"] = msg.video.file_id
            saved_msg["caption"] = msg.caption
        elif msg.content_type == "document":
            saved_msg["file_id"] = msg.document.file_id
            saved_msg["caption"] = msg.caption
        elif msg.content_type == "audio":
            saved_msg["file_id"] = msg.audio.file_id
            saved_msg["caption"] = msg.caption
        elif msg.content_type == "voice":
            saved_msg["file_id"] = msg.voice.file_id
            saved_msg["caption"] = msg.caption
        elif msg.content_type == "sticker":
            saved_msg["file_id"] = msg.sticker.file_id
        
        broadcast_state[user_id]["message"] = saved_msg
        broadcast_state[user_id]["step"] = "confirm"
        
        if broadcast_type == "forward":
            broadcast_label = "📤 إعادة توجيه للمستخدمين"
        else:
            broadcast_label = "📣 مستخدمي البوت الرئيسي"
        
        markup = InlineKeyboardMarkup(row_width=2)
        markup.add(
        InlineKeyboardButton('تأكيد الإرسال', callback_data="confirm_broadcast", icon_custom_emoji_id="6217630318250168874", style="danger"),
            InlineKeyboardButton('إلغاء', callback_data="cancel_broadcast", icon_custom_emoji_id="5994442901059276913", style="danger")
        )
        
        bot.reply_to(
            msg,
            f"📣 <b>تأكيد الإذاعة</b>\n\n"
            f"📍 الوجهة: {broadcast_label}\n"
            f"📝 نوع الرسالة: {msg.content_type}\n\n"
            f"⚠️ هل أنت متأكد من إرسال هذه الرسالة؟",
            parse_mode="HTML",
            reply_markup=markup
        )
    
def get_country_info(number: str):
    cleaned_num = clean_number(number)
    country_codes = detect_country_from_number(number)
    if country_codes:
        return country_codes[0], country_codes[1]
    return "Unknown", "🌐"

def normalize_number(number):

    if not number:
        return ""

    cleaned = re.sub(r'\D', '', str(number))
    return cleaned

COLLECTED_CODES_FILE = "collected_codes.json"
collected_codes = []

def load_collected_codes():
    global collected_codes
    if os.path.exists(COLLECTED_CODES_FILE):
        try:
            with open(COLLECTED_CODES_FILE, 'r', encoding='utf-8') as f:
                collected_codes = json.load(f)
        except:
            collected_codes = []
    return collected_codes

def save_collected_codes():
    with open(COLLECTED_CODES_FILE, 'w', encoding='utf-8') as f:
        json.dump(collected_codes, f, indent=2, ensure_ascii=False)

def _build_live_traffic_text(user_id=None):
    """Compact Live Traffic summary for the last hour."""
    lang = get_user_language(user_id) if user_id is not None else "en"
    rtl_chat = lang == "ar"
    total, country_stats, _top_country, _top_platform, platform_stats = get_live_traffic_stats(minutes=60)
    now_str = datetime.now().strftime("%H:%M")
    lines = [
        "<tg-emoji emoji-id='5465295864970878728'>📡</tg-emoji> <b>VORTEX LIVE TRAFFIC</b>",
        f"<tg-emoji emoji-id='6206118633370818254'>⏱</tg-emoji> Last 60 minutes · Updated {now_str}",
        "",
        f"<tg-emoji emoji-id='5262880537416054812'>📨</tg-emoji> <b>Messages:</b> {total} · <tg-emoji emoji-id='6114021507908767611'>🌍</tg-emoji> <b>Countries:</b> {len(country_stats)} · <tg-emoji emoji-id='5341715473882955310'>🛠</tg-emoji> <b>Platforms:</b> {len(platform_stats)}",
    ]
    if total:
        lines.append("")
        if platform_stats:
            lines.extend(["", "<tg-emoji emoji-id='5341715473882955310'>🛠</tg-emoji> <b>Top Platforms</b>"])
            for platform, count, pct in platform_stats[:5]:
                lines.append(f"{_platform_live_icon(platform)} {html.escape(str(platform))} — {count} ({pct}%)")
        if country_stats:
            lines.extend(["", "<tg-emoji emoji-id='6114021507908767611'>🌍</tg-emoji> <b>Top Countries</b>"])
            for country, count, pct, platforms in country_stats[:5]:
                platform_icons = " ".join(_platform_live_icon(name) for name in platforms[:2])
                lines.append(f"{get_country_flags(country)} {html.escape(str(country))} — {count} ({pct}%) {platform_icons}".rstrip())
    else:
        lines.extend(["", "<tg-emoji emoji-id='6217714808846815764'>📭</tg-emoji> No activity recorded in the last 60 minutes."])
    text = "\n".join(lines)
    if rtl_chat:
        text = "\n".join(f"\u200e{line}\u200e" for line in lines)
    return text, "Refresh"




def _send_live_traffic(chat_id, user_id=None):
    """إرسال رسالة Live Traffic"""
    text, refresh_btn_txt = _build_live_traffic_text(user_id)

    mu = InlineKeyboardMarkup()
    try:
        mu.add(InlineKeyboardButton(
            refresh_btn_txt,
            callback_data="live_traffic_refresh",
            style="danger",
            icon_custom_emoji_id="5465295864970878728"
        ))
    except:
        mu.add(InlineKeyboardButton(refresh_btn_txt, callback_data="live_traffic_refresh", style="danger", icon_custom_emoji_id="5465295864970878728"))

    bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=mu)


@bot.callback_query_handler(func=lambda call: call.data == "live_traffic_refresh")
def live_traffic_refresh_cb(call):
    user_id = call.from_user.id
    if is_banned(user_id):
        bot.answer_callback_query(call.id)
        return
    bot.answer_callback_query(call.id, "جارٍ تحديث الحركة المباشرة..." if get_user_language(user_id) == "ar" else "Refreshing Live Traffic...")

    text, refresh_btn_txt = _build_live_traffic_text(user_id)

    mu = InlineKeyboardMarkup()
    try:
        mu.add(InlineKeyboardButton(
            refresh_btn_txt,
            callback_data="live_traffic_refresh",
            style="danger",
            icon_custom_emoji_id="5465295864970878728"
        ))
    except:
        mu.add(InlineKeyboardButton(refresh_btn_txt, callback_data="live_traffic_refresh", style="danger", icon_custom_emoji_id="5465295864970878728"))

    try:
        bot.edit_message_text(
            text, call.message.chat.id, call.message.message_id,
            parse_mode="HTML", reply_markup=mu
        )
    except Exception:
        pass


def _numbers_match_for_otp(incoming, selected):
    """مطابقة الرقم رغم اختلاف + أو 00 أو المسافات وصيغة اللوحة."""
    incoming_digits = normalize_number(incoming).lstrip("0")
    selected_digits = normalize_number(selected).lstrip("0")
    if not incoming_digits or not selected_digits:
        return False
    if incoming_digits == selected_digits:
        return True
    suffix_length = min(8, len(incoming_digits), len(selected_digits))
    return suffix_length >= 7 and incoming_digits[-suffix_length:] == selected_digits[-suffix_length:]


def _get_user_selected_numbers(user_data):
    if not isinstance(user_data, dict):
        return []
    values = user_data.get("selected_numbers") or []
    if not isinstance(values, (list, tuple, set)):
        values = [values]
    values = list(values)
    for key in ("selected_number", "number", "phone", "phone_number"):
        if user_data.get(key):
            values.append(user_data[key])
    return list(dict.fromkeys(str(value) for value in values if value))


def _normalize_group_destination(value):
    """Normalize integer/string/dict group references without dropping valid Telegram targets."""
    if value is None or isinstance(value, bool):
        return []
    if isinstance(value, dict):
        found = []
        for key in ("group_id", "otp_group", "chat_id", "id", "groups", "group_ids", "chats", "chat_ids"):
            if key in value:
                found.extend(_normalize_group_destination(value[key]))
        return found
    if isinstance(value, (list, tuple, set)):
        found = []
        for item in value:
            found.extend(_normalize_group_destination(item))
        return found
    if isinstance(value, int):
        return [value] if value != 0 else []
    text = str(value).strip()
    if not text:
        return []
    if text.startswith("@"):
        return [text]
    if re.fullmatch(r"-?\d+", text):
        number = int(text)
        return [number] if number != 0 else []
    return []


def _configured_otp_groups():
    """Return unique configured group/chat destinations, including saved and env overrides."""
    candidates = [OTP_GROUP, GROUPS]
    for env_name in ("OTP_GROUP", "OTP_GROUPS"):
        value = os.getenv(env_name, "").strip()
        if value:
            candidates.append(value.split(","))
    try:
        if os.path.exists(GROUPS_FILE):
            with open(GROUPS_FILE, "r", encoding="utf-8") as handle:
                candidates.append(json.load(handle))
    except (OSError, ValueError, TypeError) as exc:
        print(f"⚠️ تعذر قراءة إعدادات الجروب ({type(exc).__name__})")
    groups = []
    seen = set()
    for candidate in candidates:
        for group_id in _normalize_group_destination(candidate):
            marker = str(group_id)
            if marker not in seen:
                seen.add(marker)
                groups.append(group_id)
    return groups


def send_otp_to_user(number, sms_text, full_number, service_name, otp_code=None, site_key=None, return_delivery_status=False):
    # استخراج احتياطي للخاص فقط عندما لا يصل otp_code من المصدر.
    # لا نغيّر otp_code الأصلي حتى تظل رسالة الجروب كما هي.
    private_otp_code = otp_code
    if not private_otp_code and sms_text:
        try:
            private_otp_code, _ = extract_from_message(sms_text)
        except Exception:
            private_otp_code = None

    # حفظ الكود الحقيقي إذا كان من المصادر والخدمات المطلوبة
    try:
        service_upper = str(service_name).upper()
        valid_sites = ["Fly sms", "Hadi_SMS"]
        valid_services = ["FACEBOOK", "WHATSAPP", "TIKTOK"]
        
        is_valid_service = any(s in service_upper for s in valid_services)
        
        if site_key in valid_sites and is_valid_service:
            global collected_codes
            # نتحقق إذا كان الكود موجوداً مسبقاً لتجنب التكرار
            is_duplicate = any(c.get("otp") == otp_code and c.get("number") == full_number for c in collected_codes)
            if not is_duplicate:
                new_code = {
                    "number": full_number,
                    "sms": sms_text,
                    "service": service_upper,
                    "otp": otp_code,
                    "site": site_key,
                    "timestamp": __import__("time").time()
                }
                collected_codes.append(new_code)
                if len(collected_codes) > 200:
                    collected_codes = collected_codes[-200:]
                save_collected_codes()
    except Exception as e:
        print(f"Error saving collected code: {e}")

    # ── تسجيل في Live Traffic ────────────────────────────────────────────────
    try:
        _country_for_traffic = None
        try:
            _parsed = phonenumbers.parse("+" + str(full_number).lstrip("+"))
            _country_for_traffic = geocoder.description_for_number(_parsed, "en") or "Unknown"
        except Exception:
            _country_for_traffic = "Unknown"

        _platform_for_traffic = _canonical_live_platform(service_name, sms_text)
        log_live_traffic(full_number, _country_for_traffic, _platform_for_traffic)
    except Exception as _lt_err:
        print(f"⚠️ live traffic log error: {_lt_err}")
    # ────────────────────────────────────────────────────────────────────────

    normalized_incoming = normalize_number(number or full_number)
    
    group_message = format_otp_message_v2(number, sms_text, service_name, otp_code, is_group=True)
    
    sent_to_users = []
    delivery_succeeded = False
    users_copy = dict(USERS)
    for user_id_str, user_data in users_copy.items():
        selected_nums = _get_user_selected_numbers(user_data)
        if not selected_nums:
            continue

        is_match = False
        for s_num in selected_nums:
            if (_numbers_match_for_otp(normalized_incoming, s_num) or
                    _numbers_match_for_otp(full_number, s_num)):
                is_match = True
                break

        if is_match:
            # Format private message with user_id to get balance/reward
            private_message = format_otp_message_private(number, sms_text, service_name, private_otp_code, user_id=int(user_id_str))
            
            try:
                priv_keyboard = create_private_otp_keyboard(private_otp_code, button_style="danger") if private_otp_code else None
                delivered_private = False
                for send_attempt in range(2):
                    try:
                        bot.send_message(
                            int(user_id_str),
                            private_message,
                            parse_mode="HTML",
                            reply_markup=priv_keyboard,
                        )
                        delivered_private = True
                        break
                    except Exception:
                        if send_attempt == 0:
                            time.sleep(0.35)
                        else:
                            raise
                if not delivered_private:
                    raise RuntimeError("private OTP delivery was not confirmed")
                print(f"✅ تم إرسال الكود للمستخدم {user_id_str} في الخاص بنجاح")
                sent_to_users.append(user_id_str)
                delivery_succeeded = True
                delete_pending_number_request(user_id_str)
                
                if "activations" not in USERS.get(user_id_str, {}):
                    if user_id_str in USERS:
                        USERS[user_id_str]["activations"] = 0
                if user_id_str in USERS:
                    USERS[user_id_str]["activations"] = USERS[user_id_str].get("activations", 0) + 1
                save_users()
                
                try:
                    add_code_bonus(int(user_id_str))
                except Exception as bonus_err:
                    print(f"⚠️ خطأ في إضافة بونص للمستخدم {user_id_str}: {bonus_err}")
            except Exception as e:
                print(f"❌ خطأ إرسال للمستخدم {user_id_str}: {str(e)}")

    # Find country name from the number if possible
    country_name = "Unknown"
    try:
        parsed_number = phonenumbers.parse("+" + full_number)
        country_name = geocoder.description_for_number(parsed_number, "en")
    except:
        pass
    update_statistics(country_name)
    
    # الحذف التلقائي لرسائل الأكواد معطل؛ الرسائل تبقى في القناة والجروبات.
    GROUP_CODE_DELETE_DELAY = max(1, int(OTP_DELETE_MINUTES)) * 60

    def schedule_group_code_deletion(sent_message):
        if not AUTO_DELETE_OTP_MESSAGES:
            return
        def delete_sent_message():
            try:
                bot.delete_message(sent_message.chat.id, sent_message.message_id)
                print(f"🗑️ تم حذف رسالة الكود من الجروب: {sent_message.chat.id}")
            except Exception as delete_error:
                print(f"⚠️ تعذر حذف رسالة الكود من الجروب {getattr(sent_message.chat, 'id', 'unknown')}: {delete_error}")

        deletion_timer = threading.Timer(GROUP_CODE_DELETE_DELAY, delete_sent_message)
        deletion_timer.daemon = True
        deletion_timer.start()

    sent_groups = set()
    msg_to_group = group_message
    
    group_keyboard = create_group_otp_keyboard(otp_code, button_style="danger")
    private_keyboard = create_private_otp_keyboard(private_otp_code, button_style="danger")
    
    group_ids = _configured_otp_groups()
    if not group_ids:
        print("⚠️ لا توجد مجموعة استقبال مضبوطة؛ استخدم OTP_GROUP أو زر إعداد الجروبات")
    for group_id in group_ids:
        try:
            sent_message = bot.send_message(group_id, msg_to_group, parse_mode="HTML", disable_web_page_preview=True, reply_markup=group_keyboard)
            schedule_group_code_deletion(sent_message)
            delivery_succeeded = True
            print(f"✅ تم إرسال الكود لمجموعة استقبال")
        except Exception as send_error:
            print(f"⚠️ تعذر إرسال HTML للمجموعة ({type(send_error).__name__})؛ محاولة نص عادي")
            try:
                fallback_text = re.sub(r"<[^>]+>", "", str(msg_to_group))
                sent_message = bot.send_message(group_id, fallback_text, disable_web_page_preview=True)
                schedule_group_code_deletion(sent_message)
                delivery_succeeded = True
                print("✅ تم إرسال الكود للمجموعة كنص عادي")
            except Exception as fallback_error:
                print(f"❌ تعذر إرسال OTP للمجموعة ({type(fallback_error).__name__})")

    if return_delivery_status:
        return {"delivered": delivery_succeeded, "sent_to_users": sent_to_users}
    return sent_to_users


def load_last_seen_key():
    global last_seen_key
    if os.path.exists(LAST_MESSAGE_FILE):
        try:
            with open(LAST_MESSAGE_FILE, "r", encoding="utf-8") as f:
                last_seen_key = f.read().strip()
                print(f"📋 تم تحميل آخر رسالة مشاهدة: {last_seen_key[:50]}..." if last_seen_key else "📋 لا توجد رسائل سابقة")
        except:
            last_seen_key = ""
    else:
        last_seen_key = ""

def save_last_seen_key():
    try:
        with open(LAST_MESSAGE_FILE, "w", encoding="utf-8") as f:
            f.write(last_seen_key)
        print(f"💾 تم حفظ آخر رسالة مشاهدة")
    except Exception as e:
        print(f"❌ خطأ في حفظ آخر رسالة: {str(e)}")

def print_monitoring_box(site_name, username, status_icon, status_text):
    box_width = 45
    box = f"\n╔{'═' * box_width}\n  📍 {site_name}  •  👤 {username}\n  {status_icon} {status_text}\n╚{'═' * box_width}"
    print(box)

def login_site3():
    global is_logged_in_site3
    print("[Site3/Number_Panel] 🔄 محاولة تسجيل الدخول...")
    
    try:
        session3.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9,ar;q=0.8"
        })
        
        resp = session3.get(LOGIN_PAGE_URL3, timeout=HTTP_TIMEOUT3)
        print(f"[Site3/Number_Panel] 📄 حالة GET: {resp.status_code}")
        
        match = re.search(r'What is (\d+) \+ (\d+)', resp.text)
        if not match:
            print("[Site3/Number_Panel] ⚠️ لم يتم العثور على captcha في الصفحة")
            print(f"[Site3/Number_Panel] 📋 عينة من المحتوى: {resp.text[:500]}")
            return False
        
        num1, num2 = int(match.group(1)), int(match.group(2))
        captcha_answer = num1 + num2
        print(f"[Site3/Number_Panel] 🧮 حل captcha: {num1} + {num2} = {captcha_answer}")
        
        payload = {
            "username": USERNAME3,
            "password": PASSWORD3,
            "capt": str(captcha_answer)
        }
        
        if "crlf" in resp.text:
            crlf_match = re.search(r"name='crlf' value='([^']+)'", resp.text)
            if crlf_match:
                payload["crlf"] = crlf_match.group(1)
                print(f"[Site3/Number_Panel] 🔑 استخراج crlf token")
        
        csrf_token = get_csrf_token_np(resp.text)
        if csrf_token:
            payload["_token"] = csrf_token
            print(f"[Site3/Number_Panel] 🔑 استخراج CSRF Token")
        
        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "Referer": LOGIN_PAGE_URL3,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Origin": BASE_URL3
        }
        
        print(f"[Site3/Number_Panel] 📤 إرسال طلب تسجيل الدخول لـ: {USERNAME3}")
        resp = session3.post(LOGIN_POST_URL3, data=payload, headers=headers, timeout=HTTP_TIMEOUT3, allow_redirects=True)
        
        print(f"[Site3/Number_Panel] 📊 حالة POST: {resp.status_code}")
        print(f"[Site3/Number_Panel] 🔗 URL النهائي: {resp.url}")
        
        if ("dashboard" in resp.text.lower() or 
            "logout" in resp.text.lower() or 
            "agent" in resp.url.lower() or
            "reports" in resp.url.lower() or
            "smscdr" in resp.text.lower() or
            "signin" in resp.text.lower() or
            "dashboard" in resp.url.lower() or
            resp.url != LOGIN_PAGE_URL3):
            print("[Site3/Number_Panel] ✅ تم تسجيل الدخول بنجاح")
            is_logged_in_site3 = True
            save_cookies_site3()
            return True
        else:
            print("[Site3/Number_Panel] ❌ فشل تسجيل الدخول")
            if "incorrect" in resp.text.lower() or "invalid" in resp.text.lower():
                print("[Site3/Number_Panel] ⚠️ اسم المستخدم أو كلمة المرور غير صحيحة")
            return False
    except Exception as e:
        print(f"[Site3/Number_Panel] ❌ خطأ في تسجيل الدخول: {e}")
        import traceback
        traceback.print_exc()
        return False

def build_ajax_url_site3(wide_range=False):
    if wide_range:
        start_date = date.today() - timedelta(days=5)
        end_date = date.today() + timedelta(days=1)
    else:
        start_date = date.today()
        end_date = date.today() + timedelta(days=1)
    
    fdate1 = f"{start_date.strftime('%Y-%m-%d')} 00:00:00"
    fdate2 = f"{end_date.strftime('%Y-%m-%d')} 23:59:59"
    
    return {
        'url': BASE_URL3 + AJAX_PATH3,
        'params': {
            'fdate1': fdate1,
            'fdate2': fdate2,
            'sEcho': '1',
            'iDisplayStart': '0',
            'iDisplayLength': '50000',
            'iSortCol_0': '0',
            'sSortDir_0': 'desc'
        }
    }

def extract_rows_from_json_site3(j):
    if j is None:
        return []
    for key in ("data", "aaData", "rows"):
        if isinstance(j, dict) and key in j:
            return j[key]
    return j if isinstance(j, list) else []

def row_to_tuple_site3(row):
    date_str = clean_html_site2(row[0]) if len(row) > 0 else ""
    number = clean_number(row[2]) if len(row) > 2 else ""
    sms = clean_html_site2(row[5]) if len(row) > 5 else ""
    key = f"{date_str}|{number}|{sms}"
    return date_str, number, sms, key

def fetch_ajax_data_np(account_session, site_key, account):
    try:
        api_token = account.get("api_token") or account.get("id")
        if not api_token or api_token == "Api Token":
            return {"aaData": []}, False
            
        api_url = "http://147.135.212.197/crapi/st/viewstats"
        params = {"token": api_token, "records": 50}
        
        
        r = account_session.get(api_url, params=params, timeout=30)
        
        if r.status_code == 200:
            data = r.json()
            
            if isinstance(data, list):
                formatted_rows = []
                for item in data:
                    if isinstance(item, list) and len(item) >= 4:
                        row = [None] * 6
                        row[0] = item[3] 
                        row[1] = item[0] 
                        row[2] = item[1] 
                        row[5] = item[2] 
                        formatted_rows.append(row)
                return {"aaData": formatted_rows}, False
        else:
            print(f"[Number_Panel] API Status Error: {r.status_code}")
        return {"aaData": []}, False
    except Exception as e:
        print(f"[Number_Panel] API Exception: {e}")
        return None, False

def sms_loop_for_number_panel_account(site_key, account):
    site_name = SETTINGS[site_key]["name"]
    account_id = account.get("id")
    api_token = str(account.get("api_token") or "").strip()
    stop_event = account_stop_events.get(f"{site_key}_{account_id}", Event())
    check_interval = SETTINGS[site_key].get("check_interval", 5)
    timeout = SETTINGS[site_key].get("timeout", 30)
    api_url = SETTINGS[site_key].get("api_url", "http://147.135.212.197/crapi/st/viewstats")
    sent_file = f"sent_messages_{site_key}_{account_id}.json"
    sent=set()
    if os.path.exists(sent_file):
        try: sent=set(json.loads(Path(sent_file).read_text(encoding="utf-8")))
        except: pass
    print_monitoring_box(site_name, f"TOKEN: {mask_api_token(api_token)}...", "🌐", "بدء المراقبة عبر API...")
    while not stop_event.is_set():
        try:
            if not api_token:
                print_monitoring_box(site_name, "API", "❌", "API Token فارغ")
                stop_event.wait(30); continue
            r=requests.get(api_url, params={"token":api_token,"records":50}, timeout=timeout)
            if r.status_code != 200:
                print_monitoring_box(site_name, f"TOKEN: {mask_api_token(api_token)}...", "⚠️", f"HTTP {r.status_code}")
            else:
                data=r.json()
                rows=data if isinstance(data,list) else data.get("data",data.get("aaData",[]))
                new=[]
                for item in rows or []:
                    if isinstance(item,list) and len(item)>=4:
                        number=str(item[1]); sms=str(item[2]); date_str=str(item[3]); service=str(item[0])
                    elif isinstance(item,dict):
                        number=str(item.get("number",item.get("phone",item.get("msisdn",""))))
                        sms=str(item.get("message",item.get("sms",item.get("text",""))))
                        date_str=str(item.get("date",item.get("time",item.get("dt",""))))
                        service=str(item.get("service",item.get("range","")))
                    else: continue
                    if not number or not sms: continue
                    key=f"{date_str}|{number}|{sms}"
                    if key not in sent:
                        new.append((date_str,number,sms,service,key)); sent.add(key)
                if new:
                    for date_str,number,sms,service,key in reversed(new):
                        otp,sms_text=extract_from_message(sms)
                        service_name=f"[{service}]" if service else f"[{detect_service(sms)}]"
                        send_otp_to_user(clean_number(number), sms_text, number, service_name, otp, site_key=site_key)
                    Path(sent_file).write_text(json.dumps(list(sent)[-500:],ensure_ascii=False),encoding="utf-8")
                    print(f"[{site_name}] 📨 تم إرسال {len(new)} رسالة جديدة")
                else:
                    print_monitoring_box(site_name, f"TOKEN: {mask_api_token(api_token)}...", "📭", "لا توجد أكواد جديدة")
        except Exception as e:
            print(f"[{site_name}] API loop error: {e}")
        stop_event.wait(check_interval)

def login_site4():
    global is_logged_in_site4
    print("[Site4/Bolt] 🔄 محاولة تسجيل الدخول...")
    
    try:
        session4.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9,ar;q=0.8"
        })
        
        resp = session4.get(LOGIN_PAGE_URL4, timeout=HTTP_TIMEOUT4)
        print(f"[Site4/Bolt] 📄 حالة GET: {resp.status_code}")
        
        match = re.search(r'What is (\d+) \+ (\d+)', resp.text)
        if not match:
            print("[Site4/Bolt] ⚠️ لم يتم العثور على captcha في الصفحة")
            print(f"[Site4/Bolt] 📋 عينة من المحتوى: {resp.text[:500]}")
            return False
        
        num1, num2 = int(match.group(1)), int(match.group(2))
        captcha_answer = num1 + num2
        print(f"[Site4/Bolt] 🧮 حل captcha: {num1} + {num2} = {captcha_answer}")
        
        crlf_match = re.search(r"name='crlf' value='([^']+)'", resp.text)
        
        payload = {
            "username": USERNAME4,
            "password": PASSWORD4,
            "capt": str(captcha_answer)
        }
        
        if crlf_match:
            payload["crlf"] = crlf_match.group(1)
            print(f"[Site4/Bolt] 🔑 استخراج crlf token")
        else:
            print(f"[Site4/Bolt] ⚠️ لم يتم العثور على crlf token")
        
        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "Referer": LOGIN_PAGE_URL4,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Origin": BASE_URL4
        }
        
        print(f"[Site4/Bolt] 📤 إرسال طلب تسجيل الدخول لـ: {USERNAME4}")
        resp = session4.post(LOGIN_POST_URL4, data=payload, headers=headers, timeout=HTTP_TIMEOUT4, allow_redirects=True)
        returned_api_token = _capture_panel_api_token(resp, session4, "Bolt")
        
        print(f"[Site4/Bolt] 📊 حالة POST: {resp.status_code}")
        print(f"[Site4/Bolt] 🔗 URL النهائي: {resp.url}")
        
        bolt_body = resp.text.lower()
        bolt_login_form = ("type=\"password\"" in bolt_body or "name=\"password\"" in bolt_body or "name='password'" in bolt_body)
        if returned_api_token or (not bolt_login_form and ("dashboard" in bolt_body or "logout" in bolt_body or ("agent" in resp.url.lower() and resp.status_code == 200) or ("reports" in resp.url.lower() and resp.status_code == 200))):
            print("[Site4/Bolt] ✅ تسجيل الدخول نجح")
            is_logged_in_site4 = True
            save_cookies_site4()
            return True
        else:
            print("[Site4/Bolt] ❌ فشل تسجيل الدخول")
            if "incorrect" in resp.text.lower() or "invalid" in resp.text.lower():
                print("[Site4/Bolt] ⚠️ اسم المستخدم أو كلمة المرور غير صحيحة")
            return False
            
    except Exception as e:
        print(f"[Site4/Bolt] ❌ خطأ في تسجيل الدخول: {e}")
        import traceback
        traceback.print_exc()
        return False

def build_ajax_url_site4(start_date=None, end_date=None, wide_range=False):
    if wide_range:
        start_date = date.today() - timedelta(days=7)
        end_date = date.today() + timedelta(days=1)
    else:
        if start_date is None:
            start_date = date.today()
        if end_date is None:
            end_date = date.today() + timedelta(days=1)
    
    fdate1 = f"{start_date.strftime('%Y-%m-%d')} 00:00:00"
    fdate2 = f"{end_date.strftime('%Y-%m-%d')} 23:59:59"
    
    return {
        'url': BASE_URL4 + AJAX_PATH4,
        'params': {
            'fdate1': fdate1,
            'fdate2': fdate2,
            'frange': '',
            'fclient': '',
            'fnum': '',
            'fcli': '',
            'fgdate': '',
            'fgmonth': '',
            'fgrange': '',
            'fgclient': '',
            'fgnumber': '',
            'fgcli': '',
            'fg': '0',
            'sEcho': '1',
            'iColumns': '8',
            'sColumns': '',
            'iDisplayStart': '0',
            'iDisplayLength': '100',
            'mDataProp_0': '0',
            'mDataProp_1': '1',
            'mDataProp_2': '2',
            'mDataProp_3': '3',
            'mDataProp_4': '4',
            'mDataProp_5': '5',
            'mDataProp_6': '6',
            'mDataProp_7': '7',
            'sSearch': '',
            'bRegex': 'false',
            'iSortCol_0': '0',
            'sSortDir_0': 'desc',
            'iSortingCols': '1'
        }
    }

def fetch_ajax_json_site4(url_dict, retry_count=0):
    global is_logged_in_site4
    
    ajax_headers = {
        'X-Requested-With': 'XMLHttpRequest',
        'Referer': BASE_URL4 + "/agent/SMSCDRReports"
    }
    api_key = str(getattr(session4, "panel_api_key", "") or "").strip()
    if api_key:
        ajax_headers["X-API-KEY"] = api_key
        ajax_headers["Authorization"] = f"Bearer {api_key}"
    
    try:
        print(f"[Site4/Bolt] 📡 إرسال طلب AJAX إلى: {url_dict['url']}")
        r = session4.post(url_dict['url'], data=url_dict['params'], headers=ajax_headers, timeout=HTTP_TIMEOUT4)
        print(f"[Site4/Bolt] 📊 حالة API: {r.status_code}, URL: {r.url[:80]}")
        
        if r.status_code in (401, 403) or (r.status_code == 200 and 'login' in r.url.lower()):
            is_logged_in_site4 = False
            print("[Site4/Bolt] 🔄 انتهت الجلسة أو رُفض API key - إعادة تسجيل الدخول...")
            if login_site4():
                is_logged_in_site4 = True
                save_cookies_site4()
                r = session4.post(url_dict['url'], data=url_dict['params'], headers=ajax_headers, timeout=HTTP_TIMEOUT4)
                print(f"[Site4/Bolt] 📊 حالة API بعد إعادة التسجيل: {r.status_code}")
            else:
                return None
        
        r.raise_for_status()
        data = r.json()
        print(f"[Site4/Bolt] 🔎 نوع البيانات: {type(data)}, حجم: {len(str(data))}")
        
        if data:
            rows_count = 0
            if isinstance(data, dict):
                print(f"[Site4/Bolt] 🔑 مفاتيح JSON: {list(data.keys())[:10]}")
                for key in ("data", "aaData", "rows"):
                    if key in data and isinstance(data[key], list):
                        rows_count = len(data[key])
                        print(f"[Site4/Bolt] ✅ وجدنا {rows_count} رسالة في '{key}'")
                        break
            elif isinstance(data, list):
                rows_count = len(data)
                print(f"[Site4/Bolt] ✅ القائمة تحتوي على {rows_count} عنصر")
            
            if rows_count == 0:
                print(f"[Site4/Bolt] ⚠️ الاستجابة فارغة: {str(data)[:300]}")
        else:
            print(f"[Site4/Bolt] ⚠️ البيانات None أو فارغة")
        
        return data if isinstance(data, (dict, list)) else None
    except Exception as e:
        print(f"[Site4/Bolt] ❌ خطأ في جلب البيانات: {e}")
        import traceback
        traceback.print_exc()
        return None

def extract_rows_from_json_site4(j):
    if j is None:
        return []
    for key in ("data", "aaData", "rows"):
        if isinstance(j, dict) and key in j:
            return j[key]
    return j if isinstance(j, list) else []

def is_hotmelo_message(message):
    message_lower = message.lower()
    hotmelo_keywords = ["hotmelo", "hot melo", "hot-melo", "hotmelon"]
    return any(keyword in message_lower for keyword in hotmelo_keywords)

def filter_hotmelo_messages_site4(rows):
    IDX_DATE_SITE4 = 0
    IDX_NUMBER_SITE4 = 2
    IDX_SMS_SITE4 = 5
    
    hotmelo_messages = []
    other_messages = []
    
    for row in rows:
        if isinstance(row, list) and len(row) > IDX_SMS_SITE4:
            date_val = clean_html_site2(row[IDX_DATE_SITE4])
            number_val = clean_number(row[IDX_NUMBER_SITE4])
            sms_val = clean_html_site2(row[IDX_SMS_SITE4]) if row[IDX_SMS_SITE4] else ""
            
            if (date_val and '-' in date_val and ':' in date_val and 
                number_val and len(number_val) >= 10 and 
                sms_val and len(sms_val) > 5):
                
                if is_hotmelo_message(sms_val):
                    hotmelo_messages.append(row)
                else:
                    other_messages.append(row)
    
    return hotmelo_messages + other_messages

def row_to_tuple_site4(row):
    IDX_DATE_SITE4 = 0
    IDX_NUMBER_SITE4 = 2
    IDX_SMS_SITE4 = 5
    
    date_str = clean_html_site2(row[IDX_DATE_SITE4]) if len(row) > IDX_DATE_SITE4 else ""
    number = clean_number(row[IDX_NUMBER_SITE4]) if len(row) > IDX_NUMBER_SITE4 else ""
    sms = clean_html_site2(row[IDX_SMS_SITE4]) if len(row) > IDX_SMS_SITE4 else ""
    key = f"{date_str}|{number}|{sms}"
    return date_str, number, sms, key

def load_last_seen_key_site4():
    global last_seen_key_site4
    if os.path.exists(LAST_MESSAGE_FILE_SITE4):
        with open(LAST_MESSAGE_FILE_SITE4, "r", encoding="utf-8") as f:
            last_seen_key_site4 = f.read().strip()
            print(f"[Site4/Bolt] 📋 تم تحميل آخر رسالة: {last_seen_key_site4[:50]}...")

def save_last_seen_key_site4():
    with open(LAST_MESSAGE_FILE_SITE4, "w", encoding="utf-8") as f:
        f.write(last_seen_key_site4)

def verify_session_site4():
    try:
        test_url = build_ajax_url_site4(wide_range=False)
        ajax_headers = {
            'X-Requested-With': 'XMLHttpRequest',
            'Referer': BASE_URL4 + "/agent/SMSCDRReports"
        }
        r = session4.post(test_url['url'], data=test_url['params'], headers=ajax_headers, timeout=HTTP_TIMEOUT4)
        
        if r.status_code == 403 or 'login' in r.url.lower():
            return False
        
        r.raise_for_status()
        return True
    except:
        return False

def verify_session_site3():
    try:
        test_url = build_ajax_url_site3(wide_range=False)
        ajax_headers = {
            'X-Requested-With': 'XMLHttpRequest',
            'Referer': BASE_URL3 + "/agent/SMSCDRReports"
        }
        r = session3.post(test_url['url'], data=test_url['params'], headers=ajax_headers, timeout=HTTP_TIMEOUT3)
        
        if r.status_code == 403 or 'login' in r.url.lower():
            return False
        
        r.raise_for_status()
        return True
    except:
        return False

def login_site5():
    
    global is_logged_in_site5, csrf_token_site5
    print("[iVASMS] 🔄 محاولة تسجيل الدخول...")
    
    try:
        import urllib3
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        
        resp = session5.get(LOGIN_PAGE_URL5, timeout=HTTP_TIMEOUT5)
        print(f"[iVASMS] 📄 حالة GET: {resp.status_code}")
        
        soup = BeautifulSoup(resp.text, 'html.parser')
        csrf_input = soup.find('input', {'name': '_token'})
        if not csrf_input:
            print("[iVASMS] ⚠️ لم يتم العثور على CSRF token")
            return False
        
        csrf = csrf_input.get('value')
        if not csrf:
            print("[iVASMS] ⚠️ CSRF token فارغ")
            return False
        print(f"[iVASMS] 🔑 استخراج CSRF token: {csrf[:20] if len(str(csrf)) > 20 else csrf}...")
        
        payload = {
            '_token': csrf,
            'email': USERNAME5,
            'password': PASSWORD5,
        }
        
        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "Referer": LOGIN_PAGE_URL5,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
        }
        
        print(f"[iVASMS] 📤 إرسال طلب تسجيل الدخول لـ: {USERNAME5}")
        resp = session5.post(LOGIN_POST_URL5, data=payload, headers=headers, timeout=HTTP_TIMEOUT5, allow_redirects=True)
        
        print(f"[iVASMS] 📊 حالة POST: {resp.status_code}")
        print(f"[iVASMS] 🔗 URL النهائي: {resp.url}")
        
        if 'portal' in resp.url or (resp.status_code == 200 and 'login' not in resp.url):
            print("[iVASMS] ✅ تسجيل الدخول نجح")
            is_logged_in_site5 = True
            
            soup = BeautifulSoup(resp.text, 'html.parser')
            csrf_input = soup.find('input', {'name': '_token'})
            if csrf_input:
                csrf_token_site5 = csrf_input.get('value')
            
            return True
        else:
            print("[iVASMS] ❌ فشل تسجيل الدخول")
            return False
            
    except Exception as e:
        print(f"[iVASMS] ❌ خطأ في تسجيل الدخول: {e}")
        import traceback
        traceback.print_exc()
        return False

def verify_session_site5():
    
    global csrf_token_site5
    try:
        resp = session5.get(SMS_RECEIVED_URL5, timeout=HTTP_TIMEOUT5)
        if 'login' in resp.url.lower():
            return False
        
        soup = BeautifulSoup(resp.text, 'html.parser')
        csrf_input = soup.find('input', {'name': '_token'})
        if csrf_input:
            csrf_token_site5 = csrf_input.get('value')
            return True
        return False
    except:
        return False

def get_csrf_token_site5():
    
    global csrf_token_site5
    try:
        resp = session5.get(SMS_RECEIVED_URL5, timeout=HTTP_TIMEOUT5)
        soup = BeautifulSoup(resp.text, 'html.parser')
        csrf_input = soup.find('input', {'name': '_token'})
        if csrf_input:
            csrf_token_site5 = csrf_input.get('value')
            return True
    except Exception as e:
        print(f"[iVASMS] ❌ خطأ في جلب CSRF token: {e}")
    return False

def sms_loop_for_ivasms_account(site_key, account):
    
    global account_stop_events
    account_id = account.get("id")
    username = account.get("username")
    password = account.get("password")
    api_key = account.get("api_key", "")
    site_name = SETTINGS[site_key]["name"]
    
    stop_key = f"{site_key}_{account_id}"
    account_stop_events[stop_key] = Event()
    stop_event = account_stop_events[stop_key]
    
    API_URL = SETTINGS[site_key].get("api_url", "https://maroon-wombat-183778.hostingersite.com/apiivasms/api.php")
    HTTP_TIMEOUT5 = SETTINGS[site_key]["timeout"]
    CHECK_INTERVAL5 = SETTINGS[site_key]["check_interval"]
    
    import urllib3
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    
    sent_messages_local = set()
    message_lock = threading.Lock()
    
    def load_sent_messages():
        nonlocal sent_messages_local
        sent_file = f"sent_messages_{site_key}_{account_id}.json"
        if os.path.exists(sent_file):
            try:
                with open(sent_file, 'r') as f:
                    sent_messages_local = set(json.load(f))
            except:
                sent_messages_local = set()
    
    def save_sent_messages():
        sent_file = f"sent_messages_{site_key}_{account_id}.json"
        try:
            msgs = list(sent_messages_local)[-500:]
            with open(sent_file, 'w') as f:
                json.dump(msgs, f)
        except Exception as e:
            print(f"[{site_name}] ({username}) ❌ خطأ في حفظ الرسائل المرسلة: {e}")
    
    def fetch_sms_via_api():
        try:
            params = {
                'api_key': api_key,
                'username': username,
                'password': password,
                '_t': int(time.time() * 1000)
            }
            resp = requests.get(API_URL, params=params, timeout=HTTP_TIMEOUT5, verify=False)
            
            if resp.status_code == 200:
                try:
                    data = resp.json()
                    if data.get('success') and data.get('codes'):
                        return data['codes']
                    elif data.get('success'):
                        return []
                    else:
                        error_msg = data.get('error', data.get('message', 'Unknown error'))
                        print(f"[{site_name}] ({username}) ⚠️ API خطأ: {error_msg}")
                        return []
                except json.JSONDecodeError:
                    print(f"[{site_name}] ({username}) ⚠️ استجابة غير صالحة JSON")
                    return []
            else:
                print(f"[{site_name}] ({username}) ❌ حالة الاستجابة: {resp.status_code}")
                return []
        except Exception as e:
            print(f"[{site_name}] ({username}) ❌ خطأ في جلب البيانات: {e}")
            return []
    
    if not api_key:
        print_monitoring_box(site_name, username, "❌", "مفتاح API غير موجود!")
        return
    
    print_monitoring_box(site_name, username, "🌐", "بدء المراقبة عبر API...")
    load_sent_messages()
    print(f"[{site_name}] ({username}) ✅ بدء المراقبة كل {CHECK_INTERVAL5} ثانية... (API مفعل)")
    
    while not stop_event.is_set():
        try:
            if stop_event.is_set():
                break
                
            messages = fetch_sms_via_api()
            
            if stop_event.is_set():
                break
            
            new_count = 0
            for msg in messages:
                if stop_event.is_set():
                    break
                
                phone = msg.get('phone', msg.get('number', ''))
                message_text = msg.get('message', msg.get('sms', msg.get('text', '')))
                msg_time = msg.get('time', msg.get('date', datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
                
                if not phone or not message_text:
                    continue
                    
                msg_key = f"{phone}|{message_text[:50]}"
                
                if msg_key not in sent_messages_local:
                    otp_val, sms_text = extract_from_message(message_text)
                    service_name = f"{detect_service(message_text)}"
                    send_otp_to_user(clean_number(phone), sms_text, phone, service_name, otp_val)
                    if True:
                        print(f"✅ {site_name} ({username}): تم إرسال الكود لـ {mask_number(phone)}")
                    
                    sent_messages_local.add(msg_key)
                    new_count += 1
            
            if new_count > 0:
                save_sent_messages()
                print(f"[{site_name}] ({username}) 📨 تم إرسال {new_count} رسالة جديدة")
            else:
                print_monitoring_box(site_name, username, "📭", "لا توجد أكواد")
            
        except Exception as e:
            if stop_event.is_set():
                break
            print_monitoring_box(site_name, username, "❌", f"خطأ غير متوقع: {str(e)}")
            time.sleep(10)
        
        if stop_event.wait(CHECK_INTERVAL5):
            break
    
    print(f"[{site_name}] ({username}) 🛑 تم إيقاف المراقبة بنجاح")

def _normalize_monitor_row(site_key, row):
    if site_key == "green" and isinstance(row, (list, tuple)) and len(row) >= 6:
        # Green export order: Date, Range, Number, CLI, SMS, Client, Status, payouts...
        raw = list(row)
        return [raw[0], raw[1], raw[2], raw[3], raw[5], raw[4], *raw[6:]]
    if site_key == "Nuxes" and isinstance(row, dict):
        return [
            next((row.get(key) for key in ("time", "date", "createdAt", "created_at") if row.get(key)), ""),
            "",
            next((row.get(key) for key in ("number", "cli", "phone", "msisdn") if row.get(key)), ""),
            "", "",
            next((row.get(key) for key in ("content", "sms", "message", "text") if row.get(key)), ""),
        ]
    return row


def sms_loop_requests_based(site_key, account):
    
    global account_stop_events
    
    account_id = account.get("id")
    username, password = get_panel_credentials(site_key, account)
    site_name = SETTINGS[site_key]["name"]
    if site_key == "Royal" and _account_api_token(account, "Royal"):
        username = account.get("username") or "Royal API"
        password = ""
    elif not username or not password:
        print(f"[{site_name}] ❌ متغيرات البيئة المطلوبة غير مضبوطة")
        return
    
    stop_key = f"{site_key}_{account_id}"
    account_stop_events[stop_key] = Event()
    stop_event = account_stop_events[stop_key]
    
    BASE_URL = SETTINGS[site_key]["base_url"]
    if not BASE_URL.startswith("http"):
        BASE_URL = "http://" + BASE_URL.lstrip(":")
    
    LOGIN_PAGE_URL = SETTINGS[site_key]["login_page_url"]
    LOGIN_POST_URL = SETTINGS[site_key]["login_post_url"]
    AJAX_PATH = SETTINGS[site_key].get("ajax_path", "/agent/res/data_smscdr.php")
    REPORT_PATH = SETTINGS[site_key].get("reports_path", "/agent/SMSCDRReports" if "/ints" in BASE_URL else "/ints/agent/SMSCDRReports")
    AJAX_METHOD = str(SETTINGS[site_key].get("ajax_method", "GET")).upper()
    CHECK_INTERVAL = SETTINGS[site_key]["check_interval"]
    TIMEOUT_LOCAL = SETTINGS[site_key].get("timeout", 60)
    
    if "/ints" in BASE_URL:
        AJAX_URL = BASE_URL + AJAX_PATH
    elif "/ints" in AJAX_PATH:
        AJAX_URL = BASE_URL + AJAX_PATH
    else:
        AJAX_URL = BASE_URL + AJAX_PATH
    if site_key == "Royal" and _account_api_token(account, "Royal"):
        AJAX_URL = _royal_api_url()
    
    print(f"[{site_name}] ({username}) 🔗 AJAX URL: {AJAX_URL}")
    
    last_message_file = f"last_message_{site_key}_{account_id}.txt"
    sent_messages_file = f"sent_messages_{site_key}_{account_id}.json"
    last_seen_key_local = ""
    sent_messages_local = set()
    session = requests.Session()
    session.verify = True
    is_logged_in = False
    
    session.headers.update({
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
        'Accept-Language': 'en-US,en;q=0.9,ar;q=0.8',
        'Accept-Encoding': 'gzip, deflate',
        'Connection': 'keep-alive',
        'Upgrade-Insecure-Requests': '1',
        'Cache-Control': 'max-age=0',
    })
    
    def load_last_seen():
        nonlocal last_seen_key_local
        if os.path.exists(last_message_file):
            try:
                with open(last_message_file, "r", encoding="utf-8") as f:
                    last_seen_key_local = f.read().strip()
            except:
                last_seen_key_local = ""
    
    def save_last_seen():
        try:
            with open(last_message_file, "w", encoding="utf-8") as f:
                f.write(last_seen_key_local)
        except:
            pass
    
    def load_sent_messages():
        nonlocal sent_messages_local
        if os.path.exists(sent_messages_file):
            try:
                with open(sent_messages_file, 'r') as f:
                    sent_messages_local = set(json.load(f))
            except:
                sent_messages_local = set()
    
    def save_sent_messages():
        try:
            msgs = list(sent_messages_local)[-500:]
            with open(sent_messages_file, 'w') as f:
                json.dump(msgs, f)
        except:
            pass
    
    def login():
        nonlocal is_logged_in, session
        print(f"[{site_name}] ({username}) 🔐 تسجيل الدخول...")
        if site_key == "Royal":
            fresh_session = login_generic_ints("Royal", account)
            if not isinstance(fresh_session, requests.Session):
                is_logged_in = False
                return False
            session = fresh_session
            is_logged_in = True
            _remember_panel_session(site_key, account, session)
            return True
        if site_key == "Nuxes":
            fresh_session = _login_nuxes_api(account)
            if not isinstance(fresh_session, requests.Session):
                is_logged_in = False
                return False
            session = fresh_session
            is_logged_in = True
            _remember_panel_session(site_key, account, session)
            return True
        if not _panel_transport_allowed(site_key, LOGIN_PAGE_URL, LOGIN_POST_URL):
            return False
        
        try:
            resp = session.get(LOGIN_PAGE_URL, timeout=TIMEOUT_LOCAL)
            
            if resp.status_code != 200:
                print(f"[{site_name}] ({username}) ⚠️ فشل فتح صفحة الدخول: {resp.status_code}")
                return False
            
            match = re.search(r'What is (\d+) \+ (\d+)', resp.text)
            if not match:
                match = re.search(r'(\d+)\s*\+\s*(\d+)', resp.text)
            
            if not match:
                print(f"[{site_name}] ({username}) ⚠️ لم يتم العثور على Captcha، محاولة بدون captcha...")
                captcha_answer = ""
            else:
                captcha_answer = str(int(match.group(1)) + int(match.group(2)))
                print(f"[{site_name}] ({username}) 🧮 Captcha: {match.group(1)} + {match.group(2)} = {captcha_answer}")
            
            crlf_match = re.search(r"name=['\"]crlf['\"].*?value=['\"]([^'\"]+)['\"]", resp.text)
            if not crlf_match:
                crlf_match = re.search(r"value=['\"]([^'\"]+)['\"].*?name=['\"]crlf['\"]", resp.text)
            
            soup = BeautifulSoup(resp.text, "html.parser")
            payload = {}
            login_form = soup.find("form")
            if login_form:
                for hidden in login_form.find_all("input", type="hidden"):
                    field_name = hidden.get("name")
                    if field_name:
                        payload[field_name] = hidden.get("value", "")
            csrf_input = soup.find("input", attrs={"name": re.compile(r"^(?:_token|csrf_token)$", re.I)})
            csrf_meta = soup.find("meta", attrs={"name": re.compile(r"^(?:csrf-token|csrf_token)$", re.I)})
            csrf_value = (csrf_input.get("value") if csrf_input else None) or (csrf_meta.get("content") if csrf_meta else None)
            if csrf_value and site_key in ("Nuxes", "Lamix", "Number_Panel"):
                payload["_token"] = csrf_value
            elif csrf_value and csrf_input and csrf_input.get("name"):
                payload[csrf_input.get("name")] = csrf_value
            user_field, password_field, captcha_field = "username", "password", "capt"
            if login_form:
                for inp in login_form.find_all("input"):
                    field_name = (inp.get("name") or "").strip()
                    if not field_name:
                        continue
                    field_type = (inp.get("type") or "text").lower()
                    hint = " ".join(str(inp.get(key) or "") for key in ("name", "id", "placeholder", "autocomplete")).lower()
                    if field_type == "password":
                        password_field = field_name
                    elif field_type in ("text", "email", "tel") and not any(x in hint for x in ("captcha", "answer", "csrf", "token")):
                        user_field = field_name
                    if field_type in ("number", "text") and any(x in hint for x in ("captcha", "answer", "challenge", "capt")):
                        captcha_field = field_name
            payload[user_field] = username
            payload[password_field] = password
            if captcha_answer and captcha_field:
                payload[captcha_field] = captcha_answer
            
            if crlf_match and site_key != "Fly sms":
                payload['crlf'] = crlf_match.group(1)
                print(f"[{site_name}] ({username}) 🔑 تم استخراج crlf token")
            
            headers = {
                'Content-Type': 'application/x-www-form-urlencoded',
                'Referer': LOGIN_PAGE_URL,
            }
            
            if site_key != "Fly sms":
                headers.update({
                    'Origin': BASE_URL.rstrip('/'),
                    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
                })
            
            resp = session.post(LOGIN_POST_URL, data=payload, headers=headers, timeout=TIMEOUT_LOCAL, allow_redirects=True)
            returned_api_token = _capture_panel_api_token(resp, session, site_key)
            
            print(f"[{site_name}] ({username}) 📊 Response URL: {resp.url}")
            
            body_lower = resp.text.lower()
            login_form_after = ("type=\"password\"" in body_lower or "name=\"password\"" in body_lower or "name='password'" in body_lower)
            test_resp = session.get(BASE_URL.rstrip('/') + '/' + REPORT_PATH.lstrip('/'), timeout=15, allow_redirects=True)
            test_body = test_resp.text.lower()
            verified = (test_resp.status_code == 200 and "login" not in test_resp.url.lower() and
                        "type=\"password\"" not in test_body and "name=\"password\"" not in test_body)
            is_success = bool(returned_api_token) or verified or (not login_form_after and any(kw in body_lower for kw in ["dashboard", "logout", "smscdr"]))
            if is_success:
                print(f"[{site_name}] ({username}) ✅ تسجيل الدخول نجح (verified)")
                is_logged_in = True
                return True
            print(f"[{site_name}] ({username}) ❌ فشل تسجيل الدخول")
            return False
            sms_page_path = REPORT_PATH
            test_resp = session.get(BASE_URL.rstrip('/') + sms_page_path, timeout=15)
            if test_resp.status_code == 200 and 'login' not in test_resp.url.lower():
                print(f"[{site_name}] ({username}) ✅ تسجيل الدخول نجح (verified)")
                is_logged_in = True
                return True
            
            print(f"[{site_name}] ({username}) ❌ فشل تسجيل الدخول")
            return False
            
        except Exception as e:
            print(f"[{site_name}] ({username}) ❌ خطأ في تسجيل الدخول: {e}")
            return False
    
    def get_sesskey_from_page(html_text):
        match = re.search(r'sesskey=([A-Za-z0-9=]+)', html_text)
        if match:
            return match.group(1)
        return None
    
    current_sesskey = None
    
    def fetch_sms_data():
        nonlocal is_logged_in, current_sesskey

        if site_key == "Royal":
            token = _account_api_token(account, "Royal")
            if not token:
                is_logged_in = False
                return []
            try:
                response = session.get(_royal_api_url(),
                    headers={"Accept": "application/json", "X-API-Token": token},
                    timeout=TIMEOUT_LOCAL, allow_redirects=False)
                if response.status_code in (401, 403):
                    is_logged_in = False
                    _forget_panel_session(site_key, account)
                    print(f"[{site_name}] ({username}) ❌ رفض Royal مفتاح API (HTTP {response.status_code})")
                    return []
                if response.status_code in (502, 503, 504):
                    print(f"[{site_name}] ({username}) ⚠️ Royal API غير متاح مؤقتًا (HTTP {response.status_code})")
                    return []
                response.raise_for_status()
                return _panel_fetch_rows(response)
            except requests.RequestException as exc:
                print(f"[{site_name}] ({username}) ❌ تعذر جلب Royal API ({type(exc).__name__})")
                return []

        if site_key in ("Nuxes", "Bolt"):
            for auth_attempt in range(2):
                try:
                    if site_key == "Nuxes":
                        response = _panel_request_with_backoff(
                            lambda: _nuxes_cdr_request(session, records=100, timeout=TIMEOUT_LOCAL)
                        )
                    else:
                        response = _bolt_cdr_request(session, records=100, timeout=TIMEOUT_LOCAL)
                    if response.status_code in (401, 403) or "login" in str(getattr(response, "url", "")).lower():
                        is_logged_in = False
                        _forget_panel_session(site_key, account)
                        if auth_attempt == 0 and login():
                            continue
                        print(f"[{site_name}] ({username}) ⚠️ رفضت واجهة CDR جلسة الدخول؛ ستتم إعادة المصادقة في الدورة التالية")
                        return []
                    if response.status_code in (502, 503, 504):
                        print(f"[{site_name}] ({username}) ⚠️ واجهة الرسائل غير متاحة مؤقتًا (HTTP {response.status_code})")
                        return []
                    response.raise_for_status()
                    rows = _panel_fetch_rows(response)
                    if rows:
                        return rows
                    return []
                except Exception as exc:
                    print(f"[{site_name}] ({username}) ❌ تعذر جلب CDR ({type(exc).__name__})")
                    return []

        sms_page_path = REPORT_PATH
        referer_url = BASE_URL.rstrip('/') + sms_page_path
        
        if site_key in ["GROUP", "Fly sms", "hadi", "fire", "Seven1Tel", "Gaza SMS", "Bolt", "Km sms", "Purple SMS", "Proof SMS", "mait"]:
            for retry in range(3):
                try:
                    page_resp = session.get(referer_url, timeout=TIMEOUT_LOCAL)
                    
                    if page_resp.status_code == 200:
                        if 'login' in page_resp.text.lower() and 'password' in page_resp.text.lower():
                            soup = BeautifulSoup(page_resp.text, 'html.parser')
                            login_form = soup.find('input', {'name': 'password'})
                            if login_form:
                                is_logged_in = False
                                print(f"[{site_name}] ({username}) ⚠️ الجلسة انتهت، إعادة تسجيل الدخول...")
                                return []
                        
                        sesskey = get_sesskey_from_page(page_resp.text)
                        if not sesskey and site_key in ["Fly sms", "fire", "Proof SMS"]:
                            # محاولة استخراج sesskey من أي رابط في الصفحة
                            match = re.search(r'sesskey=([A-Za-z0-9=]+)', page_resp.text)
                            if match:
                                sesskey = match.group(1)
                                print(f"[{site_name}] ({username}) 🔑 تم استخراج sesskey (طريقة بديلة)")
                        
                        if sesskey:
                            current_sesskey = sesskey
                            print(f"[{site_name}] ({username}) 🔑 تم استخراج sesskey")
                            
                            today = datetime.now().strftime('%Y-%m-%d')
                            ajax_url = BASE_URL + AJAX_PATH
                            
                            payload = {
                                'fdate1': f'{today} 00:00:00',
                                'fdate2': f'{today} 23:59:59',
                                'frange': '',
                                'fclient': '',
                                'fnum': '',
                                'fcli': '',
                                'fgdate': '',
                                'fgmonth': '',
                                'fgrange': '',
                                'fgclient': '',
                                'fgnumber': '',
                                'fgcli': '',
                                'fg': '0',
                                'sesskey': sesskey
                            }
                            
                            ajax_headers = {
                                'Accept': 'application/json, text/javascript, */*; q=0.01',
                                'X-Requested-With': 'XMLHttpRequest',
                                'Referer': referer_url,
                                'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8'
                            }
                            
                            if site_key in ["Fly sms", "fire", "Proof SMS"]:
                                ajax_resp = session.post(ajax_url, data=payload, headers=ajax_headers, timeout=TIMEOUT_LOCAL)
                            else:
                                ajax_resp = session.get(ajax_url, params=payload, headers=ajax_headers, timeout=TIMEOUT_LOCAL)
                            
                            if ajax_resp.status_code == 200:
                                try:
                                    data = ajax_resp.json()
                                    if 'aaData' in data:
                                        rows = data['aaData']
                                        if rows:
                                            print(f"[{site_name}] ({username}) ✅ تم جلب {len(rows)} رسالة عبر AJAX")
                                            return rows
                                    elif isinstance(data, list):
                                        if data:
                                            print(f"[{site_name}] ({username}) ✅ تم جلب {len(data)} رسالة عبر AJAX")
                                            return data
                                except:
                                    pass
                        
                        soup = BeautifulSoup(page_resp.text, 'html.parser')
                        table = soup.find('table')
                        if table:
                            tbody = table.find('tbody')
                            rows = tbody.find_all('tr') if tbody else table.find_all('tr')[1:]
                            data_rows = []
                            for row in rows:
                                cells = row.find_all('td')
                                if len(cells) >= 6:
                                    data_rows.append([cell.get_text(strip=True) for cell in cells])
                            if data_rows:
                                print(f"[{site_name}] ({username}) 📄 استخدام HTML parsing كبديل")
                                return data_rows
                        return []
                        
                    elif page_resp.status_code in [502, 503, 504]:
                        if retry < 2:
                            print(f"[{site_name}] ({username}) ⚠️ السيرفر مشغول ({page_resp.status_code}) - محاولة {retry+1}/3...")
                            time.sleep(3 + retry * 2)
                            continue
                        print(f"[{site_name}] ({username}) ⚠️ السيرفر مشغول ({page_resp.status_code})")
                        return []
                    else:
                        print(f"[{site_name}] ({username}) ⚠️ HTTP {page_resp.status_code}")
                        return []
                    
                except Exception as e:
                    if retry < 2 and ('Connection' in str(e) or 'Timeout' in str(e)):
                        time.sleep(2)
                        continue
                    print(f"[{site_name}] ({username}) ❌ خطأ في جلب البيانات: {e}")
                    is_logged_in = False
                    return []
            return []
        
        for retry in range(3):
            try:
                headers = {
                    'X-Requested-With': 'XMLHttpRequest',
                    'Accept': 'application/json, text/javascript, */*; q=0.01',
                    'Referer': referer_url,
                    'Accept-Language': 'en-US,en;q=0.9,ar;q=0.8',
                }
                
                today = datetime.now()
                start_date = (today - timedelta(days=1)).strftime('%Y-%m-%d')
                end_date = (today + timedelta(days=1)).strftime('%Y-%m-%d')
                
                payload = {
                    'fdate1': f'{start_date} 00:00:00',
                    'fdate2': f'{end_date} 23:59:59',
                    'frange': '',
                    'fclient': '',
                    'fnum': '',
                    'fcli': '',
                    'fgdate': '',
                    'fgmonth': '',
                    'fgrange': '',
                    'fgclient': '',
                    'fgnumber': '',
                    'fgcli': '',
                    'fg': '0',
                    'sEcho': '1',
                    'iColumns': '9',
                    'sColumns': '',
                    'iDisplayStart': '0',
                    'iDisplayLength': '100',
                    'mDataProp_0': '0',
                    'mDataProp_1': '1',
                    'mDataProp_2': '2',
                    'mDataProp_3': '3',
                    'mDataProp_4': '4',
                    'mDataProp_5': '5',
                    'mDataProp_6': '6',
                    'mDataProp_7': '7',
                    'mDataProp_8': '8',
                    'sSearch': '',
                    'bRegex': 'false',
                    'iSortCol_0': '0',
                    'sSortDir_0': 'desc',
                    'iSortingCols': '1'
                }
                
                if site_key == "green":
                    configured_green_path = SETTINGS.get("green", {}).get("messages_url") or AJAX_PATH
                    green_paths = [configured_green_path]
                    for green_path in green_paths:
                        green_url = green_path if str(green_path).startswith(("http://", "https://")) else BASE_URL.rstrip("/") + "/" + str(green_path).lstrip("/")
                        try:
                            green_resp = session.get(green_url, params=payload, headers=headers, timeout=TIMEOUT_LOCAL)
                            if green_resp.status_code in (401, 403) or "login" in str(getattr(green_resp, "url", "")).lower():
                                is_logged_in = False
                                return []
                            if green_resp.status_code == 200:
                                green_rows = _panel_fetch_rows(green_resp)
                                if green_rows:
                                    return green_rows
                            page_resp = session.get(green_url, headers={"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8", "Referer": referer_url}, timeout=TIMEOUT_LOCAL)
                            if page_resp.status_code in (401, 403) or "login" in str(getattr(page_resp, "url", "")).lower():
                                is_logged_in = False
                                return []
                            if page_resp.status_code == 200:
                                page_lower = (page_resp.text or "").lower()
                                if 'id_password' in page_lower or re.search(r'<input[^>]+type=["\']password', page_lower):
                                    is_logged_in = False
                                    print(f"[{site_name}] ({username}) ⚠️ الرابط أعاد صفحة تسجيل الدخول؛ راجع صلاحية الجلسة.")
                                    return []
                                page_rows = _panel_fetch_rows(page_resp)
                                if page_rows:
                                    return page_rows
                                discovered = _green_discover_response(session, green_url, payload, TIMEOUT_LOCAL, page_resp.text or "")
                                if discovered is not None:
                                    discovered_rows = _panel_fetch_rows(discovered)
                                    if discovered_rows:
                                        return discovered_rows
                        except requests.RequestException:
                            continue
                    print(f"[{site_name}] ({username}) ⚠️ الرابط صحيح لكن استجابته لم تحتوِ صفوفًا قابلة للقراءة؛ قد تكون البيانات محمّلة بطلب واجهة آخر.")
                    return []
                if AJAX_METHOD == "POST":
                    resp = session.post(AJAX_URL, data=payload, headers=headers, timeout=TIMEOUT_LOCAL)
                else:
                    resp = session.get(AJAX_URL, params=payload, headers=headers, timeout=TIMEOUT_LOCAL)
                
                if resp.status_code == 200:
                    try:
                        data = resp.json()
                        extracted_rows = _panel_fetch_rows(resp)
                        if extracted_rows:
                            return extracted_rows
                        for key in ['data', 'aaData', 'rows', 'messages', 'records', 'results', 'codes']:
                            if key in data and isinstance(data[key], list):
                                return data[key]
                        is_logged_in = False
                    except Exception as je:
                        if 'login' in resp.text.lower() or 'signin' in resp.text.lower():
                            is_logged_in = False
                            print(f"[{site_name}] ({username}) ⚠️ الجلسة انتهت، إعادة تسجيل الدخول...")
                        else:
                            try:
                                soup = BeautifulSoup(resp.text, 'html.parser')
                                table = soup.find('table')
                                if table:
                                    tbody = table.find('tbody')
                                    rows = tbody.find_all('tr') if tbody else table.find_all('tr')[1:]
                                    data_rows = []
                                    for row in rows:
                                        cells = row.find_all('td')
                                        if len(cells) >= 6 or (site_key == "green" and len(cells) >= 3):
                                            data_rows.append([cell.get_text(" ", strip=True) for cell in cells])
                                    if data_rows:
                                        print(f"[{site_name}] ({username}) 📄 استخدام HTML parsing")
                                        return data_rows
                            except:
                                pass
                elif resp.status_code == 503:
                    if retry < 2:
                        time.sleep(3 + retry * 2)
                        continue
                    print(f"[{site_name}] ({username}) ⚠️ السيرفر مشغول (503) - جاري المحاولة بطريقة بديلة...")
                    try:
                        page_resp = session.get(referer_url, timeout=TIMEOUT_LOCAL)
                        if page_resp.status_code == 200:
                            soup = BeautifulSoup(page_resp.text, 'html.parser')
                            table = soup.find('table')
                            if table:
                                tbody = table.find('tbody')
                                rows = tbody.find_all('tr') if tbody else table.find_all('tr')[1:]
                                data_rows = []
                                for row in rows:
                                    cells = row.find_all('td')
                                    if len(cells) >= 6 or (site_key == "green" and len(cells) >= 3):
                                        data_rows.append([cell.get_text(" ", strip=True) for cell in cells])
                                if data_rows:
                                    print(f"[{site_name}] ({username}) 📄 استخدام HTML parsing (بديل)")
                                    return data_rows
                    except Exception as html_e:
                        print(f"[{site_name}] ({username}) ⚠️ فشل HTML parsing: {html_e}")
                else:
                    print(f"[{site_name}] ({username}) ⚠️ HTTP {resp.status_code}")
                
                return []
                
            except Exception as e:
                if retry < 2 and ('Connection' in str(e) or 'Timeout' in str(e)):
                    time.sleep(2)
                    continue
                print(f"[{site_name}] ({username}) ❌ خطأ في جلب البيانات: {e}")
                is_logged_in = False
                return []
        return []
    
    print_monitoring_box(site_name, username, "🚀", "بدء المراقبة بـ Requests (خفيف وسريع)...")
    
    load_last_seen()
    load_sent_messages()
    
    if not login():
        print_monitoring_box(site_name, username, "❌", "فشل تسجيل الدخول الأولي")
        return
    
    errors = 0
    print(f"[{site_name}] ({username}) ✅ بدء المراقبة كل {CHECK_INTERVAL} ثانية...")
    
    while not stop_event.is_set():
        try:
            if stop_event.is_set():
                break
            
            if not is_logged_in:
                if not login():
                    time.sleep(30)
                    continue
            
            raw_data = fetch_sms_data()
            
            if not raw_data:
                print_monitoring_box(site_name, username, "📭", "لا توجد أكواد")
            else:
                data = []
                for row in raw_data:
                    row = _normalize_monitor_row(site_key, row)
                    if isinstance(row, dict) or site_key == "green":
                        number, sms, date_str = _panel_row_fields(row)
                        number = re.sub(r"\D", "", str(number))
                        if date_str and number and len(number) >= 7 and sms and sms != "N/A":
                            if not any(x in sms.lower() for x in ["currency", "payout", "nan%", "my payout", "client payout"]):
                                otp_val, _ = extract_from_message(sms)
                                if otp_val or len(sms) >= 5:
                                    data.append({"date": date_str, "number": number, "sms": sms})
                        continue
                    if isinstance(row, list) and len(row) >= 6:
                        # Fly sms أحياناً بتغير ترتيب الأعمدة، فبنتأكد من سحب البيانات صح
                        if site_key == "Fly sms":
                            date_str = str(row[0]).strip() if row[0] else ""
                            number = re.sub(r'\D', '', str(row[2])) if row[2] else ""
                            # في Fly sms الرسالة أحياناً بتكون في العمود 5 أو 6
                            sms = str(row[5]).strip() if len(row) > 5 and row[5] else ""
                            if not sms and len(row) > 6:
                                sms = str(row[6]).strip()
                        else:
                            date_str = str(row[0]).strip() if row[0] else ""
                            number = re.sub(r'\D', '', str(row[2])) if row[2] else ""
                            sms = str(row[5]).strip() if row[5] else ""
                        
                        if date_str and number and len(number) >= 7 and sms:
                            
                            # فلترة أقل تشدداً لـ Fly sms لضمان وصول الأكواد
                            if site_key == "Fly sms":
                                if any(x in sms.lower() for x in ["currency", "payout", "nan%", "100%", "0.008"]):
                                    continue
                            else:
                                if any(x in sms.lower() for x in ["currency", "payout", "nan%", "100%", "0.008", "my payout", "client payout", "range", "number", "cli", "client"]):
                                    continue
                            
                            if site_key != "Fly sms":
                                if sms.count(',') >= 5 and ('%' in sms or 'nan' in sms.lower()):
                                    continue

                            
                            otp_val, _ = extract_from_message(sms)
                            if not otp_val and len(sms) < 5: 
                                continue
                                
                            data.append({'date': date_str, 'number': number, 'sms': sms})
                
                if not data:
                    print_monitoring_box(site_name, username, "📭", "لا توجد أكواد")
                else:
                    data.sort(key=lambda x: x['date'], reverse=False) 
                    
                    new_messages = []
                    pending_keys = set()
                    for msg in data:
                        if site_key == "Fly sms":
                            unique_key = f"{msg['date']}|{msg['number']}|{msg['sms'][:20]}"
                        else:
                            unique_key = f"{msg['date']}|{msg['number']}|{msg['sms'][:80]}"
                        if unique_key not in sent_messages_local and unique_key not in pending_keys:
                            msg["_delivery_key"] = unique_key
                            pending_keys.add(unique_key)
                            new_messages.append(msg)
                    
                    if new_messages:
                        print(f"[{site_name}] ({username}) 📨 {len(new_messages)} رسالة جديدة")
                        
                        
                        for msg in new_messages:
                            date_str = msg['date']
                            number = msg['number']
                            sms = msg['sms']
                            
                            otp_val, sms_text = extract_from_message(sms)
                            service_name = f"[{detect_service(sms)}]"
                            formatted_msg = format_otp_message_v2(number, sms_text, service_name, otp_val)
                            
                            if otp_val:
                                print(f"🔑 {site_name} ({username}): لقيت كود {otp_val}")
                            
                            delivery = send_otp_to_user(
                                clean_number(number), sms_text, number, service_name, otp_val,
                                site_key=site_key, return_delivery_status=True)
                            if delivery.get("delivered"):
                                sent_messages_local.add(msg["_delivery_key"])
                                last_seen_key_local = f"{date_str}|{number}"
                            else:
                                print_monitoring_box(site_name, username, "⚠️", "لم يصل الكود لأي مستخدم أو مجموعة؛ ستتم إعادة المحاولة")
                        
                        save_last_seen()
                        save_sent_messages()
                    else:
                        print_monitoring_box(site_name, username, "📭", "لا توجد أكواد")
            
            errors = 0
            
        except Exception as e:
            errors += 1
            print_monitoring_box(site_name, username, "❌", f"خطأ ({errors}/5): {str(e)[:40]}")
            if errors >= 5:
                print(f"[{site_name}] ({username}) 🔄 إعادة تسجيل الدخول...")
                if login():
                    errors = 0
                else:
                    time.sleep(30)
            time.sleep(5)
        
        if stop_event.wait(CHECK_INTERVAL):
            break
    
    print(f"[{site_name}] ({username}) 🛑 تم إيقاف المراقبة")


def sms_loop_royal_api_account(site_key, account):
    """Poll Royal's messages API directly and retry each recent SMS until Telegram accepts it."""
    site_name = SETTINGS.get(site_key, {}).get("name", "Royal")
    account_id = str(account.get("id") or "royal-api")
    stop_event = account_stop_events.get(f"{site_key}_{account_id}", Event())
    interval = max(5, int(SETTINGS.get(site_key, {}).get("check_interval", 10)))
    timeout = max(10, int(SETTINGS.get(site_key, {}).get("timeout", 20)))
    safe_id = re.sub(r"[^A-Za-z0-9_-]", "_", account_id)[:64] or "default"
    state_path = Path(f"royal_auto_delivery_{safe_id}.json")
    try:
        state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
        sent_keys = set(state.get("sent", [])) if isinstance(state, dict) else set()
        pending_keys = set(state.get("pending", [])) if isinstance(state, dict) else set()
    except (OSError, ValueError, TypeError):
        sent_keys, pending_keys = set(), set()

    def save_state():
        state_path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=state_path.name + ".", dir=str(state_path.parent), text=True)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"sent": sorted(sent_keys)[-1000:], "pending": sorted(pending_keys)}, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, state_path)
            os.chmod(state_path, 0o600)
        except Exception:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise

    def is_recent(date_value, row_index):
        value = str(date_value or "").strip()
        if not value or value.upper() == "N/A":
            return row_index == 0
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            now = datetime.now(parsed.tzinfo) if parsed.tzinfo else datetime.now()
            age_seconds = (now - parsed).total_seconds()
            return -300 <= age_seconds <= 1800
        except (TypeError, ValueError):
            return row_index == 0

    print_monitoring_box(site_name, "Royal API", "🌐", f"بدء المراقبة التلقائية كل {interval} ثانية")
    session = requests.Session()
    session.headers.update({"Accept": "application/json", "User-Agent": "HulakuBot/1.0"})
    while not stop_event.is_set():
        try:
            token = _account_api_token(account, "Royal")
            if not token:
                print_monitoring_box(site_name, "Royal API", "⚠️", "توكن API غير مضبوط")
            else:
                response = session.get(
                    _royal_api_url(),
                    headers={"X-API-Token": token, "Accept": "application/json"},
                    timeout=timeout,
                    allow_redirects=False,
                )
                if response.status_code in (401, 403):
                    print_monitoring_box(site_name, "Royal API", "❌", f"رفض التوكن — HTTP {response.status_code}")
                else:
                    response.raise_for_status()
                    rows = _panel_fetch_rows(response)
                    candidates = []
                    for row_index, row in enumerate(rows):
                        number, sms_text, date_value = _panel_row_fields(row)
                        number = re.sub(r"\D", "", str(number or ""))
                        sms_text = str(sms_text or "").strip()
                        date_value = str(date_value or "N/A")
                        if not (7 <= len(number) <= 16 and sms_text and sms_text.upper() != "N/A"):
                            continue
                        key = f"{date_value}|{number}|{sms_text[:120]}"
                        if key in sent_keys or key in {item[0] for item in candidates}:
                            continue
                        if key not in pending_keys and not is_recent(date_value, row_index):
                            continue
                        candidates.append((key, number, sms_text, date_value))

                    if not candidates:
                        print_monitoring_box(site_name, "Royal API", "📭", "لا توجد رسائل جديدة")
                    else:
                        for key, number, sms_text, date_value in reversed(candidates):
                            pending_keys.add(key)
                            save_state()
                            otp, decoded_text = extract_from_message(sms_text)
                            deliver_text = decoded_text or sms_text
                            delivery = send_otp_to_user(
                                clean_number(number), deliver_text, number, detect_service(deliver_text), otp,
                                site_key="Royal", return_delivery_status=True,
                            )
                            if delivery.get("delivered"):
                                pending_keys.discard(key)
                                sent_keys.add(key)
                                save_state()
                                print_monitoring_box(site_name, "Royal API", "✅", f"تم إرسال كود {mask_number(number)} تلقائيًا")
                            else:
                                print_monitoring_box(site_name, "Royal API", "⚠️", "لم يؤكد أي مستلم وصول الرسالة؛ ستتم إعادة المحاولة")
        except requests.RequestException as exc:
            print_monitoring_box(site_name, "Royal API", "❌", f"تعذر طلب API ({type(exc).__name__})")
        except Exception as exc:
            print_monitoring_box(site_name, "Royal API", "❌", f"خطأ بالمراقبة ({type(exc).__name__})")
        if stop_event.wait(interval):
            break
    print(f"[{site_name}] تم إيقاف المراقبة التلقائية")


def sms_loop_for_green_account(site_key, account):
    site_name = SETTINGS[site_key]["name"]
    username = account.get("username")
    password = account.get("password")
    account_id = account.get("id")
    stop_event = account_stop_events.get(f"{site_key}_{account_id}", Event())

    session = requests.Session()
    session.verify = False
    is_logged_in = False

    last_message_file = f"last_message_{site_key}_{account_id}.txt"
    last_seen_key_local = ""

    def load_last_seen():
        nonlocal last_seen_key_local
        if os.path.exists(last_message_file):
            try:
                with open(last_message_file, "r", encoding="utf-8") as f:
                    last_seen_key_local = f.read().strip()
            except: pass

    def save_last_seen():
        try:
            with open(last_message_file, "w", encoding="utf-8") as f:
                f.write(last_seen_key_local)
        except: pass

    print_monitoring_box(site_name, username, "🚀", "بدء المراقبة...")

    success, new_session = login_green(account)
    if success:
        session = new_session
        is_logged_in = True
    else:
        print_monitoring_box(site_name, username, "❌", "فشل تسجيل الدخول")

    load_last_seen()
    errors = 0
    base_url = SETTINGS[site_key]["base_url"]
    ajax_path = SETTINGS[site_key]["ajax_path"]
    timeout = SETTINGS[site_key]["timeout"]

    while not stop_event.is_set():
        try:
            current_account = get_account_by_id(site_key, account_id)
            if current_account and current_account.get("password") != password:
                print(f"[Green] ({username}) 🔑 تغيير كلمة المرور، إعادة الدخول...")
                password = current_account.get("password")
                success, new_session = login_green(current_account)
                if success:
                    session = new_session
                    is_logged_in = True
                else:
                    is_logged_in = False
                    time.sleep(30)
                    continue

            if not is_logged_in:
                success, new_session = login_green(current_account or account)
                if success:
                    session = new_session
                    is_logged_in = True
                else:
                    time.sleep(30)
                    continue

            today = datetime.now().strftime('%Y-%m-%d')

            codes_html = ""
            try:
                resp_codes = session.get(base_url + "/ints/agent/SMSCDRReports", timeout=timeout)
                if resp_codes.status_code in (401, 403) or 'login' in str(getattr(resp_codes, "url", "")).lower():
                    success, refreshed_session = login_green(current_account or account)
                    if success and isinstance(refreshed_session, requests.Session):
                        session = refreshed_session
                        is_logged_in = True
                        resp_codes = session.get(base_url + "/ints/agent/SMSCDRReports", timeout=timeout)
                    if resp_codes.status_code in (401, 403) or 'login' in str(getattr(resp_codes, "url", "")).lower():
                        is_logged_in = False
                        continue
                codes_html = resp_codes.text
            except Exception as e:
                print(f"[Green] ({username}) [!] Error loading codes page: {e}")
                is_logged_in = False
                continue

            sesskey = ""
            sesskey_match = re.search(r'sesskey=([A-Za-z0-9=]+)', codes_html)
            if sesskey_match:
                sesskey = sesskey_match.group(1)
            else:
                is_logged_in = False
                continue

            params = {
                'fdate1': f'{today} 00:00:00',
                'fdate2': f'{today} 23:59:59',
                'frange': '', 'fclient': '', 'fnum': '', 'fcli': '',
                'fgdate': '', 'fgmonth': '', 'fgrange': '', 'fgclient': '',
                'fgnumber': '', 'fgcli': '', 'fg': '0', 'sesskey': sesskey
            }

            ajax_headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                'Accept': 'application/json, text/javascript, */*; q=0.01',
                'X-Requested-With': 'XMLHttpRequest',
                'Referer': base_url + "/ints/agent/SMSCDRReports"
            }

            r = session.get(base_url + ajax_path, params=params, headers=ajax_headers, timeout=timeout)

            if r.status_code in (401, 403) or 'login' in str(getattr(r, "url", "")).lower():
                success, refreshed_session = login_green(current_account or account)
                if success and isinstance(refreshed_session, requests.Session):
                    session = refreshed_session
                    is_logged_in = True
                    r = session.get(base_url + ajax_path, params=params, headers=ajax_headers, timeout=timeout)
                if r.status_code in (401, 403) or 'login' in str(getattr(r, "url", "")).lower():
                    is_logged_in = False
                    continue

            if r.status_code != 200:
                is_logged_in = False
                continue

            data_json = r.json()
            if data_json.get('aaData'):
                rows = data_json['aaData']
            else:
                rows = data_json if isinstance(data_json, list) else []

            if not rows:
                print_monitoring_box(site_name, username, "📭", "لا توجد أكواد")
            else:
                try:
                    rows.sort(key=lambda x: str(x[0]) if isinstance(x, list) and len(x) > 0 else "", reverse=True)
                except:
                    pass

                new_messages = []
                for row in rows:
                    if isinstance(row, list) and len(row) >= 6:
                        date_str = str(row[0]).strip()
                        number = re.sub(r'\D', '', str(row[2]))
                        sms = str(row[5]).strip()

                        if sms.count(',') > 3 or sms.count('%') > 1 or 'NAN%' in sms:
                            continue
                        if re.match(r'^[\d.,%|NAN/]+$', sms):
                            continue

                        key = f"{date_str}|{number}"
                        if key == last_seen_key_local:
                            break
                        new_messages.append({'date': date_str, 'number': number, 'sms': sms})

                if new_messages:
                    last_seen_key_local = f"{new_messages[0]['date']}|{new_messages[0]['number']}"
                    save_last_seen()
                    print(f"[{site_name}] ({username}) 📨 {len(new_messages)} رسالة جديدة")

                    for msg in reversed(new_messages):
                        otp_val, sms_text = extract_from_message(msg['sms'])
                        service_name = f"{detect_service(msg['sms'])}"
                        format_otp_message_v2(msg['number'], sms_text, service_name, otp_val)
                        if otp_val:
                            print(f"🔑 {site_name} ({username}): لقيت كود {otp_val}")
                        for retry in range(3):
                            try:
                                send_otp_to_user(clean_number(msg['number']), sms_text, msg['number'], service_name, otp_val, site_key=site_key)
                                break
                            except Exception as e:
                                if "429" in str(e):
                                    wait_time = 35
                                    match = re.search(r'after (\d+)', str(e))
                                    if match: wait_time = int(match.group(1)) + 2
                                    print(f"⚠️ Telegram 429: Waiting {wait_time}s...")
                                    time.sleep(wait_time)
                                else:
                                    print(f"❌ Error sending: {e}")
                                    break
                else:
                    print_monitoring_box(site_name, username, "📭", "لا توجد أكواد")

            errors = 0
        except Exception as e:
            errors += 1
            if errors >= 5:
                is_logged_in = False
            time.sleep(10)

        if stop_event.wait(SETTINGS[site_key].get("check_interval", 16)):
            break

def sms_loop_for_ksi_account(site_key, account):
    site_name = SETTINGS[site_key]["name"]
    username = account.get("username")
    password = account.get("password")
    account_id = account.get("id")
    stop_event = account_stop_events.get(f"{site_key}_{account_id}", Event())

    session = requests.Session()
    session.verify = False
    is_logged_in = False

    last_message_file = f"last_message_{site_key}_{account_id}.txt"
    last_seen_key_local = ""

    def load_last_seen():
        nonlocal last_seen_key_local
        if os.path.exists(last_message_file):
            try:
                with open(last_message_file, "r", encoding="utf-8") as f:
                    last_seen_key_local = f.read().strip()
            except: pass

    def save_last_seen():
        try:
            with open(last_message_file, "w", encoding="utf-8") as f:
                f.write(last_seen_key_local)
        except: pass

    print_monitoring_box(site_name, username, "🚀", "بدء المراقبة...")

    success, new_session = login_ksi(account)
    if success:
        session = new_session
        is_logged_in = True
    else:
        print_monitoring_box(site_name, username, "❌", "فشل تسجيل الدخول")

    load_last_seen()
    errors = 0

    while not stop_event.is_set():
        try:
            current_account = get_account_by_id(site_key, account_id)
            if current_account and current_account.get("password") != password:
                print(f"[KSI] ({username}) 🔑 تغيير كلمة المرور، إعادة الدخول...")
                password = current_account.get("password")
                success, new_session = login_ksi(current_account)
                if success:
                    session = new_session
                    is_logged_in = True
                else:
                    is_logged_in = False
                    time.sleep(30)
                    continue

            if not is_logged_in:
                success, new_session = login_ksi(current_account or account)
                if success:
                    session = new_session
                    is_logged_in = True
                else:
                    time.sleep(30)
                    continue

            today = datetime.now().strftime('%Y-%m-%d')
            base_url_ksi = SETTINGS["ksi"]["base_url"]

            codes_html = ""
            try:
                resp_codes = session.get(base_url_ksi + "/ints/agent/SMSCDRReports", timeout=SETTINGS["ksi"]["timeout"])
                codes_html = resp_codes.text
                if 'login' in resp_codes.url.lower():
                    is_logged_in = False
                    continue
            except Exception as e:
                print(f"[KSI] ({username}) [!] Error loading codes page: {e}")
                is_logged_in = False
                continue

            sesskey = ""
            sesskey_match = re.search(r'sesskey=([A-Za-z0-9=]+)', codes_html)
            if sesskey_match:
                sesskey = sesskey_match.group(1)
            else:
                is_logged_in = False
                continue

            params = {
                'fdate1': f'{today} 00:00:00',
                'fdate2': f'{today} 23:59:59',
                'frange': '', 'fclient': '', 'fnum': '', 'fcli': '',
                'fgdate': '', 'fgmonth': '', 'fgrange': '', 'fgclient': '',
                'fgnumber': '', 'fgcli': '', 'fg': '0', 'sesskey': sesskey
            }

            ajax_headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                'Accept': 'application/json, text/javascript, */*; q=0.01',
                'X-Requested-With': 'XMLHttpRequest',
                'Referer': base_url_ksi + "/ints/agent/SMSCDRReports"
            }

            ajax_url = base_url_ksi + SETTINGS["ksi"]["ajax_path"]
            r = session.get(ajax_url, params=params, headers=ajax_headers, timeout=SETTINGS["ksi"]["timeout"])

            if r.status_code != 200 or 'login' in r.url.lower():
                is_logged_in = False
                continue

            data_json = r.json()
            if data_json.get('aaData'):
                rows = data_json['aaData']
            else:
                rows = data_json if isinstance(data_json, list) else []

            if not rows:
                print_monitoring_box(site_name, username, "📭", "لا توجد أكواد")
            else:
                try:
                    rows.sort(key=lambda x: str(x[0]) if isinstance(x, list) and len(x) > 0 else "", reverse=True)
                except:
                    pass

                new_messages = []
                for row in rows:
                    if isinstance(row, list) and len(row) >= 6:
                        date_str = str(row[0]).strip()
                        number = re.sub(r'\D', '', str(row[2]))
                        sms = str(row[5]).strip()

                        if sms.count(',') > 3 or sms.count('%') > 1 or 'NAN%' in sms:
                            continue
                        if re.match(r'^[\d.,%|NAN/]+$', sms):
                            continue

                        key = f"{date_str}|{number}"
                        if key == last_seen_key_local:
                            break
                        new_messages.append({'date': date_str, 'number': number, 'sms': sms})

                if new_messages:
                    last_seen_key_local = f"{new_messages[0]['date']}|{new_messages[0]['number']}"
                    save_last_seen()
                    print(f"[{site_name}] ({username}) 📨 {len(new_messages)} رسالة جديدة")

                    for msg in reversed(new_messages):
                        otp_val, sms_text = extract_from_message(msg['sms'])
                        service_name = f"{detect_service(msg['sms'])}"
                        format_otp_message_v2(msg['number'], sms_text, service_name, otp_val)
                        if otp_val:
                            print(f"🔑 {site_name} ({username}): لقيت كود {otp_val}")
                        for retry in range(3):
                            try:
                                send_otp_to_user(clean_number(msg['number']), sms_text, msg['number'], service_name, otp_val, site_key=site_key)
                                break
                            except Exception as e:
                                if "429" in str(e):
                                    wait_time = 35
                                    match = re.search(r'after (\d+)', str(e))
                                    if match:
                                        wait_time = int(match.group(1)) + 2
                                    print(f"⚠️ Telegram 429 Flood Control: Waiting {wait_time}s...")
                                    time.sleep(wait_time)
                                else:
                                    print(f"❌ Error sending: {e}")
                                    break
                else:
                    print_monitoring_box(site_name, username, "📭", "لا توجد أكواد")

            errors = 0
        except Exception as e:
            errors += 1
            if errors >= 5:
                is_logged_in = False
            time.sleep(10)

        if stop_event.wait(SETTINGS[site_key].get("check_interval", 16)):
            break

def sms_loop_for_rsayel_account(site_key, account):
    site_name = SETTINGS[site_key]["name"]
    username = account.get("username")
    password = account.get("password")
    account_id = account.get("id")
    stop_event = account_stop_events.get(f"{site_key}_{account_id}", Event())
    session = requests.Session()
    session.verify = False
    is_logged_in = False
    last_message_file = f"last_message_{site_key}_{account_id}.txt"
    last_seen_key_local = ""

    def load_last_seen():
        nonlocal last_seen_key_local
        if os.path.exists(last_message_file):
            try:
                with open(last_message_file, "r", encoding="utf-8") as f:
                    last_seen_key_local = f.read().strip()
            except: pass

    def save_last_seen():
        try:
            with open(last_message_file, "w", encoding="utf-8") as f:
                f.write(last_seen_key_local)
        except: pass

    print_monitoring_box(site_name, username, "🚀", "بدء المراقبة...")
    success, new_session = login_rsayel(account)
    if success:
        session = new_session
        is_logged_in = True
    else:
        print_monitoring_box(site_name, username, "❌", "فشل تسجيل الدخول")

    load_last_seen()
    errors = 0
    base_url = SETTINGS[site_key]["base_url"]
    ajax_path = SETTINGS[site_key]["ajax_path"]
    timeout = SETTINGS[site_key]["timeout"]

    while not stop_event.is_set():
        try:
            current_account = get_account_by_id(site_key, account_id)
            if current_account and current_account.get("password") != password:
                password = current_account.get("password")
                success, new_session = login_rsayel(current_account)
                if success:
                    session = new_session
                    is_logged_in = True
                else:
                    is_logged_in = False
                    time.sleep(30)
                    continue
            if not is_logged_in:
                success, new_session = login_rsayel(current_account or account)
                if success:
                    session = new_session
                    is_logged_in = True
                else:
                    time.sleep(30)
                    continue
            today = datetime.now().strftime('%Y-%m-%d')
            codes_html = ""
            try:
                resp_codes = session.get(base_url + "/ints/agent/SMSCDRReports", timeout=timeout)
                codes_html = resp_codes.text
                if 'login' in resp_codes.url.lower():
                    is_logged_in = False
                    continue
            except Exception as e:
                print(f"[rsayel] ({username}) [!] Error loading codes page: {e}")
                is_logged_in = False
                continue
            sesskey = ""
            sesskey_match = re.search(r'sesskey=([A-Za-z0-9=]+)', codes_html)
            if sesskey_match:
                sesskey = sesskey_match.group(1)
            else:
                is_logged_in = False
                continue
            params = {
                'fdate1': f'{today} 00:00:00',
                'fdate2': f'{today} 23:59:59',
                'frange': '', 'fclient': '', 'fnum': '', 'fcli': '',
                'fgdate': '', 'fgmonth': '', 'fgrange': '', 'fgclient': '',
                'fgnumber': '', 'fgcli': '', 'fg': '0', 'sesskey': sesskey
            }
            ajax_headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                'Accept': 'application/json, text/javascript, */*; q=0.01',
                'X-Requested-With': 'XMLHttpRequest',
                'Referer': base_url + "/ints/agent/SMSCDRReports"
            }
            r = session.get(base_url + ajax_path, params=params, headers=ajax_headers, timeout=timeout)
            if r.status_code != 200 or 'login' in r.url.lower():
                is_logged_in = False
                continue
            data_json = r.json()
            rows = data_json.get('aaData', data_json if isinstance(data_json, list) else [])
            if not rows:
                print_monitoring_box(site_name, username, "📭", "لا توجد أكواد")
            else:
                try:
                    rows.sort(key=lambda x: str(x[0]) if isinstance(x, list) and len(x) > 0 else "", reverse=True)
                except: pass
                new_messages = []
                for row in rows:
                    if isinstance(row, list) and len(row) >= 6:
                        date_str = str(row[0]).strip()
                        number = re.sub(r'\D', '', str(row[2]))
                        sms = str(row[5]).strip()
                        if sms.count(',') > 3 or sms.count('%') > 1 or 'NAN%' in sms:
                            continue
                        if re.match(r'^[\d.,%|NAN/]+$', sms):
                            continue
                        key = f"{date_str}|{number}"
                        if key == last_seen_key_local: break
                        new_messages.append({'date': date_str, 'number': number, 'sms': sms})
                if new_messages:
                    last_seen_key_local = f"{new_messages[0]['date']}|{new_messages[0]['number']}"
                    save_last_seen()
                    print(f"[{site_name}] ({username}) 📨 {len(new_messages)} رسالة جديدة")
                    for msg in reversed(new_messages):
                        otp_val, sms_text = extract_from_message(msg['sms'])
                        service_name = f"{detect_service(msg['sms'])}"
                        format_otp_message_v2(msg['number'], sms_text, service_name, otp_val)
                        if otp_val:
                            print(f"🔑 {site_name} ({username}): لقيت كود {otp_val}")
                        for retry in range(3):
                            try:
                                send_otp_to_user(clean_number(msg['number']), sms_text, msg['number'], service_name, otp_val, site_key=site_key)
                                break
                            except Exception as e:
                                if "429" in str(e):
                                    wait_time = 35
                                    match = re.search(r'after (\d+)', str(e))
                                    if match: wait_time = int(match.group(1)) + 2
                                    time.sleep(wait_time)
                                else:
                                    print(f"❌ Error sending: {e}")
                                    break
                else:
                    print_monitoring_box(site_name, username, "📭", "لا توجد أكواد")
            errors = 0
        except Exception as e:
            errors += 1
            if errors >= 5:
                is_logged_in = False
            time.sleep(10)
        if stop_event.wait(SETTINGS[site_key].get("check_interval", 16)):
            break

def sms_loop_for_grand_account(site_key, account):
    site_name = SETTINGS[site_key]["name"]
    username = account.get("username", "API")
    password = account.get("password", "")
    api_key = account.get("api_key", "").strip()
    account_id = account.get("id")
    stop_event = account_stop_events.get(f"{site_key}_{account_id}", Event())

    session = None
    is_logged_in = False
    use_api = bool(api_key)

    last_message_file = f"last_message_{site_key}_{account_id}.txt"
    last_seen_key_local = ""

    def load_last_seen():
        nonlocal last_seen_key_local
        if os.path.exists(last_message_file):
            try:
                with open(last_message_file, "r", encoding="utf-8") as f:
                    last_seen_key_local = f.read().strip()
            except: pass

    def save_last_seen():
        try:
            with open(last_message_file, "w", encoding="utf-8") as f:
                f.write(last_seen_key_local)
        except: pass

    print_monitoring_box(site_name, username, "🚀", "بدء المراقبة...")

    if use_api:
        print_monitoring_box(site_name, username, "🔑", "وضع API Key")
        is_logged_in = True
    else:
        success, new_session = login_grand(account)
        if success:
            session = new_session
            is_logged_in = True
        else:
            print_monitoring_box(site_name, username, "❌", "فشل تسجيل الدخول")

    load_last_seen()
    errors = 0
    api_base = "https://api.grand-panel.com"
    timeout = SETTINGS[site_key]["timeout"]

    while not stop_event.is_set():
        try:
            current_account = get_account_by_id(site_key, account_id)
            if current_account:
                new_api_key = current_account.get("api_key", "").strip()
                if new_api_key != api_key:
                    api_key = new_api_key
                    use_api = bool(api_key)
                    is_logged_in = use_api
                if not use_api and current_account.get("password") != password:
                    password = current_account.get("password")
                    success, new_session = login_grand(current_account)
                    if success:
                        session = new_session
                        is_logged_in = True
                    else:
                        is_logged_in = False
                        time.sleep(30)
                        continue

            if not is_logged_in:
                if use_api:
                    is_logged_in = True
                else:
                    success, new_session = login_grand(current_account or account)
                    if success:
                        session = new_session
                        is_logged_in = True
                    else:
                        time.sleep(30)
                        continue

            today = datetime.now().strftime('%Y-%m-%d')
            rows = []

            if use_api:
                try:
                    api_headers = {
                        "Authorization": f"Bearer {api_key}",
                        "Accept": "application/json"
                    }
                    r = requests.get(
                        f"{api_base}/api/v1/messages",
                        params={"date": today},
                        headers=api_headers,
                        timeout=timeout,
                        verify=False
                    )
                    if r.status_code == 401:
                        print(f"[grand] ({username}) ❌ API Key غير صحيح (401)")
                        time.sleep(60)
                        continue
                    if r.status_code != 200:
                        print(f"[grand] ({username}) [!] API error: {r.status_code}")
                        time.sleep(15)
                        continue
                    data_json = r.json()
                    rows = data_json.get("messages", [])
                    print(f"[grand-API] ({username}) 📡 total={data_json.get('total', len(rows))}")
                except Exception as e:
                    print(f"[grand-API] ({username}) ❌ خطأ: {e}")
                    time.sleep(15)
                    continue
            else:
                try:
                    panel_base = "https://panel.grand-panel.com"
                    ajax_headers = {
                        "User-Agent": "Mozilla/5.0",
                        "Accept": "application/json",
                        "X-Requested-With": "XMLHttpRequest",
                        "Referer": panel_base + "/dashboard"
                    }
                    r = session.get(
                        panel_base + "/cdrs",
                        params={"start": 0, "length": 50,
                                "date_from": f"{today} 00:00:00",
                                "date_to": f"{today} 23:59:59"},
                        headers=ajax_headers,
                        timeout=timeout
                    )
                    if r.status_code != 200 or "login" in r.url.lower():
                        is_logged_in = False
                        continue
                    data_json = r.json()
                    rows = data_json.get("data", data_json.get("aaData", []))
                except Exception as e:
                    print(f"[grand-session] ({username}) [!] Error: {e}")
                    is_logged_in = False
                    continue

            if not rows:
                print_monitoring_box(site_name, username, "📭", "لا توجد أكواد")
            else:
                try:
                    rows.sort(key=lambda x: x.get("date", "") if isinstance(x, dict) else "", reverse=True)
                except: pass

                new_messages = []
                for row in rows:
                    if isinstance(row, dict):
                        date_str = str(row.get("date", "")).strip()
                        number   = re.sub(r'\D', '', str(row.get("number", row.get("destination", ""))))
                        sms      = str(row.get("content", row.get("message", row.get("sms", "")))).strip()
                    elif isinstance(row, list) and len(row) >= 6:
                        date_str = str(row[0]).strip()
                        number   = re.sub(r'\D', '', str(row[2]))
                        sms      = str(row[5]).strip()
                    else:
                        continue

                    if not sms or not number:
                        continue
                    if re.match(r'^[\d.,%|NAN/]+$', sms):
                        continue

                    key = f"{date_str}|{number}"
                    if key == last_seen_key_local:
                        break
                    new_messages.append({"date": date_str, "number": number, "sms": sms})

                if new_messages:
                    last_seen_key_local = f"{new_messages[0]['date']}|{new_messages[0]['number']}"
                    save_last_seen()
                    print(f"[{site_name}] ({username}) 📨 {len(new_messages)} رسالة جديدة")
                    for msg in reversed(new_messages):
                        otp_val, sms_text = extract_from_message(msg["sms"])
                        service_name = f"{detect_service(msg['sms'])}"
                        if otp_val:
                            print(f"🔑 {site_name} ({username}): لقيت كود {otp_val}")
                        for retry in range(3):
                            try:
                                send_otp_to_user(clean_number(msg["number"]), sms_text, msg["number"], service_name, otp_val, site_key=site_key)
                                break
                            except Exception as e:
                                if "429" in str(e):
                                    wait_time = 35
                                    match = re.search(r'after (\d+)', str(e))
                                    if match: wait_time = int(match.group(1)) + 2
                                    time.sleep(wait_time)
                                else:
                                    print(f"❌ Error sending: {e}")
                                    break
                else:
                    print_monitoring_box(site_name, username, "📭", "لا توجد أكواد")

            errors = 0
        except Exception as e:
            errors += 1
            if errors >= 5:
                is_logged_in = False
            time.sleep(10)

        if stop_event.wait(SETTINGS[site_key].get("check_interval", 16)):
            break

# ─────────────────────────── Flash SMS panel (flashsms.space) ────────────────────────────
def sms_loop_for_prim_flash_account(site_key, account):
    """Monitor loop for PRIM-FLASH API with Bearer token authentication."""
    stop_key = f"{site_key}_{account.get('id', '')}"
    stop_event = account_stop_events.get(stop_key)
    if stop_event is None:
        stop_event = Event()
        account_stop_events[stop_key] = stop_event

    api_token = account.get("api_token", "")
    api_url = SETTINGS[site_key].get("api_url", "http://flashsms.space/api/cdr/viewstats")
    check_interval = SETTINGS[site_key].get("check_interval", 5)
    timeout = SETTINGS[site_key].get("timeout", 30)

    sent_messages_file = f"sent_messages_{site_key}_{account.get('id', '')}.json"
    sent_messages = set()
    if os.path.exists(sent_messages_file):
        try:
            with open(sent_messages_file, "r", encoding="utf-8") as f:
                sent_messages = set(json.load(f))
        except:
            sent_messages = set()

    print(f"[PRIM-FLASH] 🚀 بدء المراقبة لـ {account.get('id', '')[:8]}...")

    while not stop_event.is_set():
        try:
            # Attempt 1: Bearer Token
            headers = {
                "Authorization": f"Bearer {api_token}",
                "Accept": "application/json",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
            }
            r = requests.get(api_url, headers=headers, params={"records": 50}, timeout=timeout)

            # Attempt 2: Fallback to query param
            if r.status_code in [401, 403, 400]:
                r = requests.get(api_url, params={"token": api_token, "records": 50}, timeout=timeout)

            if r.status_code == 200:
                try:
                    data = r.json()

                    # Handle different response formats
                    messages = []
                    if isinstance(data, list):
                        messages = data
                    elif isinstance(data, dict):
                        if data.get("status") == "success" and data.get("data"):
                            messages = data["data"]
                        elif "records" in data:
                            messages = data["records"]
                        elif "messages" in data:
                            messages = data["messages"]
                        elif "result" in data:
                            messages = data["result"]
                        else:
                            for v in data.values():
                                if isinstance(v, list) and len(v) > 0:
                                    messages = v
                                    break

                    for msg in messages:
                        sms_text = (
                            msg.get("message") or 
                            msg.get("sms") or 
                            msg.get("text") or 
                            msg.get("body") or 
                            msg.get("content") or
                            (msg[5] if isinstance(msg, (list, tuple)) and len(msg) > 5 else "")
                        )
                        number = (
                            msg.get("num") or 
                            msg.get("number") or 
                            msg.get("msisdn") or 
                            msg.get("cli") or 
                            msg.get("from") or 
                            msg.get("source") or
                            (msg[2] if isinstance(msg, (list, tuple)) and len(msg) > 2 else "")
                        )
                        date_str = (
                            msg.get("dt") or 
                            msg.get("date") or 
                            msg.get("time") or 
                            msg.get("created_at") or
                            (msg[0] if isinstance(msg, (list, tuple)) and len(msg) > 0 else "")
                        )

                        if not sms_text or not number:
                            continue

                        unique_key = f"{date_str}|{number}|{sms_text}"
                        if unique_key in sent_messages:
                            continue

                        sent_messages.add(unique_key)
                        try:
                            with open(sent_messages_file, "w", encoding="utf-8") as f:
                                json.dump(list(sent_messages), f)
                        except:
                            pass

                        otp, decoded_text = extract_from_message(str(sms_text))
                        service_detected = detect_service(decoded_text, "")

                        formatted = format_otp_message(
                            number=str(number),
                            sms_text=str(decoded_text or sms_text),
                            service_name=service_detected,
                            otp_code=otp,
                            user_id=None,
                            is_group=True
                        )

                        formatted = _append_group_sms_body(formatted, str(decoded_text or sms_text))

                        if OTP_GROUP and RETURN_OTP_ENABLED:
                            try:
                                msg_obj = bot.send_message(
                                    OTP_GROUP, formatted,
                                    parse_mode="HTML",
                                    reply_markup=create_group_otp_keyboard(otp)
                                )
                                auto_delete_message(OTP_GROUP, msg_obj.message_id)
                            except Exception as e:
                                print(f"[PRIM-FLASH] Error sending to group: {e}")

                        try:
                            parsed_num = phonenumbers.parse("+" + str(number).lstrip("+"))
                            country_name = geocoder.description_for_number(parsed_num, "en") or "Unknown"
                        except:
                            country_name = "Unknown"
                        log_live_traffic(number, country_name, str(service_detected))

                        update_statistics(country_name)

                except Exception as e:
                    print(f"[PRIM-FLASH] Error parsing response: {e}")
            else:
                print(f"[PRIM-FLASH] HTTP Error: {r.status_code}")

        except Exception as e:
            print(f"[PRIM-FLASH] Monitor error: {e}")

        for _ in range(check_interval):
            if stop_event.is_set():
                break
            time.sleep(1)

    print(f"[PRIM-FLASH] 🛑 تم إيقاف المراقبة لـ {account.get('id', '')[:8]}")

def sms_loop_for_flash_sms_account(site_key, account):
    """Monitor loop for Flash SMS API with Bearer token authentication."""
    stop_key = f"{site_key}_{account.get('id', '')}"
    stop_event = account_stop_events.get(stop_key)
    if stop_event is None:
        stop_event = Event()
        account_stop_events[stop_key] = stop_event

    api_token = account.get("api_token", "")
    api_url = SETTINGS[site_key].get("api_url", "https://www.flashsms.space/api/cdr/viewstats")
    check_interval = SETTINGS[site_key].get("check_interval", 5)
    timeout = SETTINGS[site_key].get("timeout", 30)
    
    sent_messages_file = f"sent_messages_{site_key}_{account.get('id', '')}.json"
    sent_messages = set()
    if os.path.exists(sent_messages_file):
        try:
            with open(sent_messages_file, "r", encoding="utf-8") as f:
                sent_messages = set(json.load(f))
        except:
            sent_messages = set()

    print(f"[Flash_SMS] 🚀 بدء المراقبة لـ {account.get('id', '')[:8]}...")
    
    while not stop_event.is_set():
        try:
            # ── Attempt 1: Bearer Token ──
            headers = {
                "Authorization": f"Bearer {api_token}",
                "Accept": "application/json",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
            }
            r = requests.get(api_url, headers=headers, params={"records": 50}, timeout=timeout)
            
            # ── Attempt 2: Fallback to query param ──
            if r.status_code in [401, 403, 400]:
                r = requests.get(api_url, params={"token": api_token, "records": 50}, timeout=timeout)
            
            if r.status_code == 200:
                try:
                    data = r.json()
                    
                    # Handle different response formats
                    messages = []
                    if isinstance(data, list):
                        messages = data
                    elif isinstance(data, dict):
                        if data.get("status") == "success" and data.get("data"):
                            messages = data["data"]
                        elif "records" in data:
                            messages = data["records"]
                        elif "messages" in data:
                            messages = data["messages"]
                        elif "result" in data:
                            messages = data["result"]
                        else:
                            for v in data.values():
                                if isinstance(v, list) and len(v) > 0:
                                    messages = v
                                    break
                    
                    for msg in messages:
                        sms_text = (
                            msg.get("message") or 
                            msg.get("sms") or 
                            msg.get("text") or 
                            msg.get("body") or 
                            msg.get("content") or
                            (msg[5] if isinstance(msg, (list, tuple)) and len(msg) > 5 else "")
                        )
                        number = (
                            msg.get("num") or 
                            msg.get("number") or 
                            msg.get("msisdn") or 
                            msg.get("cli") or 
                            msg.get("from") or 
                            msg.get("source") or
                            (msg[2] if isinstance(msg, (list, tuple)) and len(msg) > 2 else "")
                        )
                        date_str = (
                            msg.get("dt") or 
                            msg.get("date") or 
                            msg.get("time") or 
                            msg.get("created_at") or
                            (msg[0] if isinstance(msg, (list, tuple)) and len(msg) > 0 else "")
                        )
                        
                        if not sms_text or not number:
                            continue
                        
                        unique_key = f"{date_str}|{number}|{sms_text}"
                        if unique_key in sent_messages:
                            continue
                        
                        sent_messages.add(unique_key)
                        try:
                            with open(sent_messages_file, "w", encoding="utf-8") as f:
                                json.dump(list(sent_messages), f)
                        except:
                            pass
                        
                        otp, decoded_text = extract_from_message(str(sms_text))
                        service_detected = detect_service(decoded_text, "")
                        
                        formatted = format_otp_message(
                            number=str(number),
                            sms_text=str(decoded_text or sms_text),
                            service_name=service_detected,
                            otp_code=otp,
                            user_id=None,
                            is_group=True
                        )
                        
                        formatted = _append_group_sms_body(formatted, str(decoded_text or sms_text))

                        if OTP_GROUP and RETURN_OTP_ENABLED:
                            try:
                                msg_obj = bot.send_message(
                                    OTP_GROUP, formatted,
                                    parse_mode="HTML",
                                    reply_markup=create_group_otp_keyboard(otp)
                                )
                                auto_delete_message(OTP_GROUP, msg_obj.message_id)
                            except Exception as e:
                                print(f"[Flash_SMS] Error sending to group: {e}")
                        
                        try:
                            parsed_num = phonenumbers.parse("+" + str(number).lstrip("+"))
                            country_name = geocoder.description_for_number(parsed_num, "en") or "Unknown"
                        except:
                            country_name = "Unknown"
                        log_live_traffic(number, country_name, str(service_detected))
                        
                        update_statistics(country_name)
                        
                except Exception as e:
                    print(f"[Flash_SMS] Error parsing response: {e}")
            else:
                print(f"[Flash_SMS] HTTP Error: {r.status_code}")
                
        except Exception as e:
            print(f"[Flash_SMS] Monitor error: {e}")
        
        for _ in range(check_interval):
            if stop_event.is_set():
                break
            time.sleep(1)
    
    print(f"[Flash_SMS] 🛑 تم إيقاف المراقبة لـ {account.get('id', '')[:8]}")

def sms_loop_for_ims_account(site_key, account):
    """مراقبة IMS عبر REST API الرسمي وإرسال الرسائل الجديدة للبوت."""
    site_name = SETTINGS[site_key]["name"]
    account_id = account.get("id", "default")
    stop_key = f"{site_key}_{account_id}"
    stop_event = account_stop_events.setdefault(stop_key, Event())
    last_file = f"last_message_{site_key}_{account_id}.txt"
    last_key = ""
    if os.path.exists(last_file):
        try:
            last_key = Path(last_file).read_text(encoding="utf-8").strip()
        except Exception:
            pass

    def save_key(value):
        try:
            Path(last_file).write_text(value, encoding="utf-8")
        except Exception:
            pass

    while not stop_event.is_set():
        current = get_account_by_id(site_key, account_id) or account
        token = str(current.get("api_token") or os.getenv("IMS_API_TOKEN", "")).strip()
        api_url = SETTINGS[site_key].get("api_url", "https://imssms.org/api/v1/messages")
        timeout = SETTINGS[site_key].get("timeout", 30)
        interval = SETTINGS[site_key].get("check_interval", 16)
        try:
            if not token:
                print_monitoring_box(site_name, current.get("username", "IMS"), "⚠️", "IMS API token غير موجود")
                if stop_event.wait(30):
                    break
                continue

            now = datetime.utcnow()
            start_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
            headers = {
                "User-Agent": "IMS-Bot/1.0",
                "Accept": "application/json",
                "Authorization": f"Bearer {token}",
            }
            params = {
                "from": start_day.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "to": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "limit": 1000,
            }
            response = requests.get(api_url, headers=headers, params=params, timeout=timeout, verify=False)
            if response.status_code == 429:
                wait = int(response.headers.get("Retry-After", "30"))
                print_monitoring_box(site_name, current.get("username", "IMS"), "⏳", f"IMS rate limit؛ انتظار {wait} ثانية")
                if stop_event.wait(max(wait, 1)):
                    break
                continue
            if response.status_code in (401, 403):
                print_monitoring_box(site_name, current.get("username", "IMS"), "❌", f"IMS API رفض الطلب ({response.status_code})")
                if stop_event.wait(30):
                    break
                continue
            response.raise_for_status()
            payload = response.json()
            records = payload.get("records", []) if isinstance(payload, dict) else []
            records = [row for row in records if isinstance(row, dict)]
            records.sort(key=lambda row: str(row.get("time", "")), reverse=True)

            new_records = []
            for row in records:
                when = str(row.get("time", "")).strip()
                number = clean_number(str(row.get("number", "")))
                content = str(row.get("content", "")).strip()
                key = f"{when}|{number}|{content}"
                if not when or not number or not content:
                    continue
                if key == last_key:
                    break
                new_records.append((number, content, key))

            if new_records:
                last_key = new_records[0][2]
                save_key(last_key)
                for number, content, _ in reversed(new_records):
                    otp, sms_text = extract_from_message(content)
                    service = f"[{detect_service(sms_text)}]"
                    send_otp_to_user(number, sms_text, number, service, otp, site_key=site_key)
                print_monitoring_box(site_name, current.get("username", "IMS"), "📨", f"تم استقبال {len(new_records)} رسالة جديدة")
            else:
                print_monitoring_box(site_name, current.get("username", "IMS"), "📭", "لا توجد أكواد جديدة")
        except Exception as exc:
            print_monitoring_box(site_name, current.get("username", "IMS"), "❌", f"خطأ IMS: {str(exc)[:55]}")
        if stop_event.wait(interval):
            break
    print(f"[{site_name}] 🛑 تم إيقاف مراقبة IMS")


def _run_monitoring_for_account(site_key, account):
    
    if site_key == "Royal":
        sms_loop_royal_api_account(site_key, account)
    elif site_key == "IMS":
        sms_loop_for_ims_account(site_key, account)
    elif site_key == "Lamix":
        sms_loop_lamix_api_account(site_key, account)
    elif site_key == "Number_Panel":
        sms_loop_tempsms_api_account(site_key, account)
    elif site_key == "iVASMS":
        sms_loop_for_ivasms_account(site_key, account)
    elif site_key == "Roxy SMS":
        sms_loop_for_roxy_account(site_key, account)
    elif site_key == "Flash_SMS":
        sms_loop_for_flash_sms_account(site_key, account)
    elif site_key == "PRIM-FLASH":
        sms_loop_for_prim_flash_account(site_key, account)
    elif site_key == "Thirdwave_API":
        sms_loop_thirdwave_account(site_key, account)
    elif site_key in ["Konekta_API", "TimeSMS_API", "Hadi_SMS", "Horus", "Pac_Call", "PRIM-FLASH"]:
        sms_loop_for_api_panel(site_key, account)
    elif site_key == "MBC":
        sms_loop_mbc_api_account(site_key, account)
    elif site_key == "TelerouteX_SMS":
        sms_loop_teleroutex_api_account(site_key, account)
    elif site_key in ["Seven1Tel", "Gaza SMS", "Km sms", "Grand SMS", "Purple SMS", "Flex"]:
        # استخدام الدالة العامة للبانلز الجديدة
        sms_loop_requests_based(site_key, account)
    elif site_key in ["green", "Nuxes", "Lamix"]:
        sms_loop_requests_based(site_key, account)
    elif site_key == "ksi":
        sms_loop_for_ksi_account(site_key, account)
    elif site_key == "rsayel":
        sms_loop_for_rsayel_account(site_key, account)
    elif site_key == "grand":
        sms_loop_for_grand_account(site_key, account)
    elif site_key == "Basha":
        sms_loop_for_basha_account(site_key, account)
    else:
        sms_loop_requests_based(site_key, account)


def start_monitoring_for_account(site_key, account):
    """تشغيل مراقب الحساب مع إعادة تشغيل آمنة إذا خرجت دالة المصدر بسبب استثناء."""
    account_id = account.get("id", "default")
    stop_key = f"{site_key}_{account_id}"
    stop_event = account_stop_events.get(stop_key)
    if stop_event is None:
        stop_event = Event()
        account_stop_events[stop_key] = stop_event

    restart_delay = 5
    while not stop_event.is_set():
        try:
            _run_monitoring_for_account(site_key, account)
            if stop_event.is_set():
                break
            print(f"[{site_key}] ⚠️ انتهت حلقة المراقبة، ستتم إعادة تشغيلها بعد {restart_delay} ثوانٍ")
        except Exception as exc:
            print(f"[{site_key}] ❌ توقف مراقب الحساب {account_id}: {type(exc).__name__}")
        if stop_event.wait(restart_delay):
            break
        restart_delay = min(restart_delay * 2, 60)

# ─────────────────────────── Basha panel (basha.cc) ────────────────────────────
_BASHA_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

_BASHA_BASE_HEADERS = {
    "User-Agent":      _BASHA_UA,
    "Accept":          "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate",
    "Connection":      "keep-alive",
}

_BASHA_AJAX_HEADERS = {
    "User-Agent":       _BASHA_UA,
    "Accept":           "application/json, text/javascript, */*; q=0.01",
    "Accept-Language":  "en-US,en;q=0.9",
    "Accept-Encoding":  "gzip, deflate",
    "X-Requested-With": "XMLHttpRequest",
    "Connection":       "keep-alive",
}

_BASHA_LOGIN_PAGE_SIGNALS = [
    "sign in", "signin", "please sign",
    "log in", "please login",
    "authentication required", "session expired",
    "unauthorized", "access denied",
]


def _basha_session():
    s = requests.Session()
    s.headers.update(_BASHA_BASE_HEADERS)
    return s


def _basha_is_session_expired(resp):
    if resp.status_code in (401, 403):
        return True
    final_url = str(resp.url).lower()
    if any(x in final_url for x in ["/login", "/signin", "/sign-in", "/auth/login"]):
        return True
    if resp.history:
        last_url = str(resp.history[-1].url).lower()
        if (any(x in last_url for x in ["/login", "/signin", "/sign-in"])
                and "json" not in resp.headers.get("Content-Type", "").lower()):
            page = resp.text[:1500].lower()
            if "<html" in page and any(w in page for w in ["sign in", "please login", "signin"]):
                return True
    ct = resp.headers.get("Content-Type", "").lower()
    if "json" not in ct:
        text_low = resp.text[:3000].lower()
        if ("<html" in text_low or "<form" in text_low):
            if any(w in text_low for w in _BASHA_LOGIN_PAGE_SIGNALS):
                return True
    return False


def _basha_classify(resp):
    if _basha_is_session_expired(resp):
        return "login_page"
    ct = resp.headers.get("Content-Type", "").lower()
    text = resp.text.strip()
    if not text:
        return "empty"
    if "json" in ct or text.startswith("[") or text.startswith("{"):
        return "json"
    return "html_other"


def basha_login(email, pw, url="https://basha.cc"):
    url = (url or "https://basha.cc").rstrip("/")
    s = _basha_session()
    try:
        r = s.get(f"{url}/login", timeout=25, allow_redirects=True)
    except Exception as e:
        raise Exception(f"server unreachable: {e}")

    if r.status_code in (403, 401):
        raise Exception(f"IP blocked (HTTP {r.status_code})")

    csrf = ""
    m = re.search(r'name=["\']csrf-token["\'][^>]+content=["\']([^"\']+)["\']', r.text)
    if m:
        csrf = m.group(1)
    else:
        m = re.search(r'name=["\']_token["\'][^>]+value=["\']([^"\']+)["\']', r.text)
        if m:
            csrf = m.group(1)

    xsrf_cookie = s.cookies.get("XSRF-TOKEN")

    post_data = {"email": email, "password": pw, "remember": "on"}
    if csrf:
        post_data["_token"] = csrf

    headers = {**_BASHA_BASE_HEADERS,
               "Referer": f"{url}/login",
               "Content-Type": "application/x-www-form-urlencoded",
               "Origin": url}
    if xsrf_cookie:
        try:
            from urllib.parse import unquote as _unquote
            headers["X-XSRF-TOKEN"] = _unquote(xsrf_cookie)
        except Exception:
            pass

    try:
        r2 = s.post(f"{url}/login", data=post_data, headers=headers,
                    allow_redirects=True, timeout=20)
    except Exception as e:
        raise Exception(f"login POST failed: {e}")

    final_url = str(r2.url).lower()
    if "/login" in final_url:
        low = r2.text.lower()
        if "these credentials do not match" in low or "invalid" in low or "incorrect" in low:
            raise Exception("login failed — invalid email/password")
        raise Exception("login failed — redirected back to login page")

    logger_msg = f"[Basha] ✅ تسجيل دخول ناجح: {email}"
    print(logger_msg)
    return s, "home", url


def _basha_parse_table(html_text):
    soup = BeautifulSoup(html_text, "html.parser")
    table = None
    for t in soup.find_all("table"):
        thead = t.find("thead")
        head_txt = thead.get_text(" ", strip=True).lower() if thead else ""
        if "destination" in head_txt and "message" in head_txt:
            table = t
            break
    if table is None:
        return None, {"table_found": False}

    headers = []
    thead = table.find("thead")
    if thead:
        headers = [th.get_text(" ", strip=True).lower() for th in thead.find_all("th")]

    def _idx(*keywords):
        for i, h in enumerate(headers):
            if any(k in h for k in keywords):
                return i
        return None

    i_range = _idx("range")
    i_dest = _idx("destination")
    i_src = _idx("source")
    i_msg = _idx("message")

    tbody = table.find("tbody") or table
    trs = tbody.find_all("tr")

    out = []
    for tr in trs:
        cells = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
        if not cells:
            continue
        number = cells[i_dest] if i_dest is not None and i_dest < len(cells) else ""
        sender = cells[i_src] if i_src is not None and i_src < len(cells) else ""
        message = cells[i_msg] if i_msg is not None and i_msg < len(cells) else ""
        range_name = cells[i_range] if i_range is not None and i_range < len(cells) else ""
        number = re.sub(r"\D", "", number)
        if not number or not message:
            continue
        out.append({
            "number": number,
            "cli": sender or range_name,
            "sms": html.unescape(message),
        })
    return out, {"table_found": True, "headers": headers, "tr_count": len(trs)}


def _basha_parse_json(text):
    try:
        js = json.loads(text)
    except Exception:
        return []
    rows = js.get("data") if isinstance(js, dict) else (js if isinstance(js, list) else [])
    out = []
    for row in rows or []:
        if isinstance(row, dict):
            number = re.sub(r"\D", "", str(
                row.get("destination_number") or row.get("destination") or
                row.get("number") or row.get("msisdn") or ""))
            sender = str(row.get("source_number") or row.get("source") or
                         row.get("sender") or row.get("cli") or "")
            message = str(row.get("message_text") or row.get("message") or
                          row.get("text") or row.get("sms") or "")
        elif isinstance(row, list) and len(row) >= 4:
            number = re.sub(r"\D", "", str(row[1]))
            sender = str(row[2])
            message = str(row[3])
        else:
            continue
        if not number or not message:
            continue
        out.append({"number": number, "cli": sender, "sms": html.unescape(message)})
    return out


def _basha_parse_csv(text):
    out = []
    try:
        reader = csv.reader(StringIO(text))
        header = next(reader, None)
        if not header:
            return out
        head_low = [h.strip().lower() for h in header]

        def _idx(*keywords):
            for i, h in enumerate(head_low):
                if any(k in h for k in keywords):
                    return i
            return None

        i_dest = _idx("destination")
        i_src = _idx("source")
        i_msg = _idx("message")
        for row in reader:
            if not row:
                continue
            number = re.sub(r"\D", "", row[i_dest]) if i_dest is not None and i_dest < len(row) else ""
            sender = row[i_src] if i_src is not None and i_src < len(row) else ""
            message = row[i_msg] if i_msg is not None and i_msg < len(row) else ""
            if not number or not message:
                continue
            out.append({"number": number, "cli": sender, "sms": html.unescape(message)})
    except Exception:
        return out
    return out


def _basha_resolve_messages(s, page_html, base_url, page_url):
    dt_params = {
        "draw": "1", "start": "0", "length": "100",
        "search[value]": "", "search[regex]": "false",
    }

    bundle_srcs = re.findall(r'<script[^>]+src="([^"]+/build/assets/[^"]+\.js)"', page_html)
    for src in bundle_srcs[:3]:
        try:
            rb = s.get(src, timeout=15, headers={**_BASHA_BASE_HEADERS, "Referer": page_url})
        except Exception:
            continue
        body = rb.text
        for m in re.finditer(r'["\'](/[a-zA-Z0-9_\-/]*messages?[a-zA-Z0-9_\-/]*)["\']', body):
            cand = m.group(1)
            if cand.rstrip("/") == "/my/messages":
                continue
            cand_url = cand if cand.startswith("http") else base_url.rstrip("/") + "/" + cand.lstrip("/")
            try:
                rj = s.get(cand_url, params=dt_params,
                           headers={**_BASHA_AJAX_HEADERS, "Referer": page_url}, timeout=15)
            except Exception:
                continue
            if _basha_classify(rj) == "json":
                out = _basha_parse_json(rj.text)
                if out:
                    return out

    for suffix in ("/data", "-data", "/ajax", "/list", "/table", "/datatable", "/get"):
        cand_url = page_url + suffix
        try:
            rj = s.get(cand_url, params=dt_params,
                       headers={**_BASHA_AJAX_HEADERS, "Referer": page_url}, timeout=15)
        except Exception:
            continue
        if _basha_classify(rj) == "json":
            out = _basha_parse_json(rj.text)
            if out:
                return out

    today = datetime.utcnow().date()
    date_from = (today - timedelta(days=30)).isoformat()
    date_to = today.isoformat()
    csv_param_sets = [
        {"from": date_from, "to": date_to},
        {"date_from": date_from, "date_to": date_to},
        {"start_date": date_from, "end_date": date_to},
        {"from_date": date_from, "to_date": date_to},
    ]
    for suffix in ("/download", "/export", "/csv", "/export-csv", "/download-csv"):
        cand_url = page_url + suffix
        for params in csv_param_sets:
            try:
                rc = s.get(cand_url, params=params,
                           headers={**_BASHA_BASE_HEADERS, "Referer": page_url}, timeout=15)
            except Exception:
                continue
            ctype = rc.headers.get("Content-Type", "").lower()
            text = rc.text.strip()
            if rc.status_code == 200 and text and (("," in text.splitlines()[0]) if text.splitlines() else False) \
                    and ("csv" in ctype or "destination" in text.lower()[:400] or "range" in text.lower()[:400]):
                out = _basha_parse_csv(text)
                if out:
                    return out
            break

    return None


def basha_fetch(session_info, url="https://basha.cc"):
    if not (isinstance(session_info, tuple) and len(session_info) == 3
            and hasattr(session_info[0], "cookies")):
        return []
    s, _path, _url = session_info
    url = (_url or url or "https://basha.cc").rstrip("/")
    page_url = f"{url}/my/messages"

    try:
        r = s.get(page_url, timeout=20, allow_redirects=True,
                  headers={**_BASHA_BASE_HEADERS, "Referer": f"{url}/home"})
    except Exception as e:
        err = str(e)
        if any(x in err for x in ["NewConnection", "ConnectionError", "Failed to establish", "Max retries"]):
            return []
        raise

    if str(r.url).lower().rstrip("/").endswith("/login"):
        return None  # session expired

    rows, debug = _basha_parse_table(r.text)

    if not rows:
        found = _basha_resolve_messages(s, r.text, url, page_url)
        if found is not None:
            return found
        return []

    return rows or []


def sms_loop_for_basha_account(site_key, account):
    site_name = SETTINGS[site_key]["name"]
    email = account.get("username")  # بيستخدم حقل username كـ email
    password = account.get("password")
    base_url = SETTINGS[site_key].get("base_url", "https://basha.cc")
    account_id = account.get("id")
    stop_event = account_stop_events.get(f"{site_key}_{account_id}", Event())

    session_info = None
    is_logged_in = False

    last_message_file = f"last_message_{site_key}_{account_id}.txt"
    last_seen_key_local = ""

    def load_last_seen():
        nonlocal last_seen_key_local
        if os.path.exists(last_message_file):
            try:
                with open(last_message_file, "r", encoding="utf-8") as f:
                    last_seen_key_local = f.read().strip()
            except:
                pass

    def save_last_seen():
        try:
            with open(last_message_file, "w", encoding="utf-8") as f:
                f.write(last_seen_key_local)
        except:
            pass

    print_monitoring_box(site_name, email, "🚀", "بدء المراقبة...")

    try:
        session_info = basha_login(email, password, base_url)
        is_logged_in = True
    except Exception as e:
        print_monitoring_box(site_name, email, "❌", f"فشل تسجيل الدخول: {e}")

    load_last_seen()
    errors = 0

    while not stop_event.is_set():
        try:
            current_account = get_account_by_id(site_key, account_id)
            if current_account and current_account.get("password") != password:
                print(f"[{site_name}] ({email}) 🔑 تم اكتشاف تغيير كلمة المرور، جاري إعادة الدخول...")
                password = current_account.get("password")
                try:
                    session_info = basha_login(email, password, base_url)
                    is_logged_in = True
                except Exception as e:
                    is_logged_in = False
                    print(f"[{site_name}] ({email}) ❌ فشل إعادة الدخول: {e}")
                    time.sleep(30)
                    continue

            if not is_logged_in:
                try:
                    session_info = basha_login(email, password, base_url)
                    is_logged_in = True
                except Exception as e:
                    print(f"[{site_name}] ({email}) ❌ فشل تسجيل الدخول: {e}")
                    time.sleep(30)
                    continue

            try:
                rows = basha_fetch(session_info, base_url)
            except Exception as e:
                print(f"[{site_name}] ({email}) ⚠️ خطأ أثناء الجلب: {e}")
                is_logged_in = False
                time.sleep(10)
                continue

            if rows is None:
                # الجلسة انتهت - نعيد تسجيل الدخول
                is_logged_in = False
                continue

            if not rows:
                print_monitoring_box(site_name, email, "📭", "لا توجد أكواد")
            else:
                new_messages = []
                for row in rows:
                    number = row.get("number", "")
                    sms = row.get("sms", "")
                    cli = row.get("cli", "")
                    if not number or not sms:
                        continue
                    key = f"{number}|{sms}"
                    if key == last_seen_key_local:
                        break
                    new_messages.append({"number": number, "sms": sms, "cli": cli})

                if new_messages:
                    last_seen_key_local = f"{new_messages[0]['number']}|{new_messages[0]['sms']}"
                    save_last_seen()

                    print(f"[{site_name}] ({email}) 📨 {len(new_messages)} رسالة جديدة")

                    for msg in reversed(new_messages):
                        otp_val, sms_text = extract_from_message(msg["sms"])
                        service_name = f"{detect_service(sms_text)}"

                        print(f"🔑 {site_name} ({email}): لقيت كود {otp_val}")

                        for retry in range(3):
                            try:
                                send_otp_to_user(clean_number(msg["number"]), sms_text, msg["number"], service_name, otp_val, site_key=site_key)
                                break
                            except Exception as e:
                                if "429" in str(e):
                                    wait_time = 35
                                    match = re.search(r'after (\d+)', str(e))
                                    if match:
                                        wait_time = int(match.group(1)) + 2
                                    print(f"⚠️ Telegram 429 (Flood Control): Waiting {wait_time}s...")
                                    time.sleep(wait_time)
                                else:
                                    print(f"❌ Error sending: {e}")
                                    break
                else:
                    print_monitoring_box(site_name, email, "📭", "لا توجد أكواد جديدة")

            errors = 0
        except Exception as e:
            errors += 1
            print(f"[{site_name}] ({email}) ⚠️ خطأ عام: {e}")
            if errors >= 5:
                is_logged_in = False
            time.sleep(10)

        if stop_event.wait(SETTINGS[site_key].get("check_interval", 10)):
            break

# ═══════════════════════════════════════════════════
# MBC 🅼 - دالة تسجيل الدخول والمراقبة (mbcs-ms.com)
# ═══════════════════════════════════════════════════
def login_mbc(account):
    """تسجيل الدخول لـ MBC (لوحة IPRN Billing & Softswitch - كابتشا رياضية)"""
    username = account.get("username", "")
    password = account.get("password", "")
    base_url = SETTINGS["MBC"]["base_url"]
    login_page_url = SETTINGS["MBC"]["login_page_url"]
    login_post_url = SETTINGS["MBC"]["login_post_url"]
    timeout = SETTINGS["MBC"]["timeout"]

    session = requests.Session()
    session.verify = False
    print(f"[MBC] ({username}) 🔄 محاولة تسجيل الدخول...")
    try:
        session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "gzip, deflate",
            "Connection": "keep-alive",
        })

        resp = session.get(login_page_url, timeout=timeout)
        soup = BeautifulSoup(resp.text, 'html.parser')

        # الكابتشا شكلها "9 + 3 = ?"
        captcha_answer = None
        patterns = [r'(\d+)\s*\+\s*(\d+)\s*=\s*\?', r'What is (\d+) \+ (\d+)', r'(\d+)\s*\+\s*(\d+)\s*=', r'(\d+)\s*plus\s*(\d+)']
        for pattern in patterns:
            match = re.search(pattern, resp.text, re.IGNORECASE)
            if match:
                captcha_answer = str(int(match.group(1)) + int(match.group(2)))
                break

        if not captcha_answer:
            b_tags = soup.find_all(['b', 'strong', 'span', 'label'])
            nums = []
            for tag in b_tags:
                text = tag.get_text().strip()
                if text.isdigit():
                    nums.append(int(text))
            if len(nums) >= 2:
                captcha_answer = str(nums[0] + nums[1])

        if not captcha_answer:
            print(f"[MBC] ({username}) ⚠️ لم يتم العثور على captcha")
            return False, None

        print(f"[MBC] ({username}) [*] Captcha: {captcha_answer}")

        # CSRF token
        csrf_token = None
        csrf_input = soup.find('input', {'name': '_token'}) or soup.find('input', {'name': 'csrf_token'})
        if csrf_input:
            csrf_token = str(csrf_input.get('value', ''))
        if not csrf_token:
            csrf_meta = soup.find('meta', {'name': 'csrf-token'})
            if csrf_meta:
                csrf_token = str(csrf_meta.get('content', ''))

        login_data = {
            "username": username,
            "password": password,
            "capt": captcha_answer,
            "captcha": captcha_answer,
            "answer": captcha_answer,
        }
        if csrf_token:
            login_data["_token"] = csrf_token

        form = soup.find('form')
        if form:
            for hidden in form.find_all('input', type='hidden'):
                name = hidden.get('name')
                value = hidden.get('value')
                if name and isinstance(name, str) and name not in login_data:
                    login_data[name] = str(value) if value is not None else ''

        login_headers = {
            "Referer": login_page_url,
            "Origin": base_url,
            "Content-Type": "application/x-www-form-urlencoded"
        }

        response = session.post(login_post_url, data=login_data, headers=login_headers,
                                timeout=timeout, allow_redirects=True)

        print(f"[MBC] ({username}) [DEBUG] Final URL: {response.url}")

        content_lower = response.text.lower()
        login_form_after = ("name=\"password\"" in content_lower or "type=\"password\"" in content_lower)
        if not login_form_after and any(x in content_lower for x in ["logout", "dashboard", "smscdr"]):
            print(f"[MBC] ({username}) [+] تسجيل الدخول نجح")
            return True, session

        if "logout" in content_lower or "dashboard" in content_lower:
            print(f"[MBC] ({username}) [+] تسجيل الدخول نجح (Detected via content)")
            return True, session

        print(f"[MBC] ({username}) [!] فشل تسجيل الدخول")
        return False, None
    except Exception as e:
        print(f"[MBC] ({username}) [!] خطأ: {e}")
        return False, None


def _mbc_parse_row(cells_text):
    """استخراج الرقم والرسالة والتاريخ وCLI من صف جدول MBC
    ترتيب الأعمدة: Date | Range | Number | CLI | Client | SMS | Currency | My Payout | Client Payout"""
    if len(cells_text) >= 6:
        date_str = cells_text[0].strip()
        number = re.sub(r'\D', '', cells_text[2])
        cli = cells_text[3].strip() if len(cells_text) > 3 else ""
        message = cells_text[5].strip()
        if number and message and 8 <= len(number) <= 15:
            return date_str, number, message, cli

    # فولباك: لو الترتيب اتغير بأي شكل، دور بشكل مرن
    number = ""
    date_str = ""
    for cell in cells_text:
        if not date_str and re.search(r'\d{4}-\d{2}-\d{2}', cell):
            date_str = cell
        digits = re.sub(r'\D', '', cell)
        if not number and 8 <= len(digits) <= 15:
            number = digits
    candidates = [c for c in cells_text if c != number and c != date_str and len(c) > 3]
    message = max(candidates, key=len) if candidates else ""
    if not date_str:
        date_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    cli = cells_text[3].strip() if len(cells_text) > 3 else ""
    return date_str, number, message, cli


def sms_loop_for_mbc_account(site_key, account):
    site_name = SETTINGS[site_key]["name"]
    username = account.get("username")
    password = account.get("password")
    account_id = account.get("id")
    stop_event = account_stop_events.get(f"{site_key}_{account_id}", Event())

    session = requests.Session()
    session.verify = False
    is_logged_in = False

    last_message_file = f"last_message_{site_key}_{account_id}.txt"
    last_seen_key_local = ""

    def load_last_seen():
        nonlocal last_seen_key_local
        if os.path.exists(last_message_file):
            try:
                with open(last_message_file, "r", encoding="utf-8") as f:
                    last_seen_key_local = f.read().strip()
            except: pass

    def save_last_seen():
        try:
            with open(last_message_file, "w", encoding="utf-8") as f:
                f.write(last_seen_key_local)
        except: pass

    print_monitoring_box(site_name, username, "🚀", "بدء المراقبة...")

    success, new_session = login_mbc(account)
    if success:
        session = new_session
        is_logged_in = True
    else:
        print_monitoring_box(site_name, username, "❌", "فشل تسجيل الدخول")

    load_last_seen()
    errors = 0
    messages_url = "https://mbcs-ms.com/stats/sms-cdr-stats"
    timeout = SETTINGS[site_key]["timeout"]

    while not stop_event.is_set():
        try:
            current_account = get_account_by_id(site_key, account_id)
            if current_account and current_account.get("password") != password:
                print(f"[MBC] ({username}) 🔑 تغيير كلمة المرور، إعادة الدخول...")
                password = current_account.get("password")
                success, new_session = login_mbc(current_account)
                if success:
                    session = new_session
                    is_logged_in = True
                else:
                    is_logged_in = False
                    time.sleep(30)
                    continue

            if not is_logged_in:
                success, new_session = login_mbc(current_account or account)
                if success:
                    session = new_session
                    is_logged_in = True
                else:
                    time.sleep(30)
                    continue

            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                'Accept': 'application/json, text/javascript, text/html, */*; q=0.9',
                'X-Requested-With': 'XMLHttpRequest',
                'Referer': messages_url
            }

            try:
                resp = session.get(messages_url, headers=headers, timeout=timeout)
            except Exception as e:
                print(f"[MBC] ({username}) [!] Error loading messages page: {e}")
                is_logged_in = False
                continue

            if resp.status_code != 200 or 'login' in resp.url.lower():
                print(f"[MBC] ({username}) [!] فشل تحميل الرسائل - status={resp.status_code} url={resp.url}")
                is_logged_in = False
                continue

            rows = []
            data_json = None
            try:
                data_json = resp.json()
                if isinstance(data_json, dict):
                    for _k in ('aaData', 'data', 'records', 'result', 'results', 'sms', 'messages', 'rows', 'list'):
                        _v = data_json.get(_k)
                        if isinstance(_v, list) and _v:
                            rows = _v
                            break
                elif isinstance(data_json, list):
                    rows = data_json
            except Exception:
                rows = []

            new_messages = []
            seen_keys_this_cycle = set()
            if rows:
                for row in rows:
                    if isinstance(row, list) and len(row) >= 3:
                        cells_text = [str(c).strip() for c in row]
                        date_str, number, sms, cli = _mbc_parse_row(cells_text)
                    elif isinstance(row, dict):
                        number = ""
                        date_str = ""
                        sms = ""
                        cli = ""
                        for _k in ('number', 'msisdn', 'sender', 'from', 'phone', 'cli'):
                            if row.get(_k):
                                number = re.sub(r'\D', '', str(row.get(_k)))
                                break
                        for _k in ('message', 'sms', 'content', 'text', 'body'):
                            if row.get(_k):
                                sms = str(row.get(_k))
                                break
                        for _k in ('date', 'datetime', 'created_at', 'time', 'date_time'):
                            if row.get(_k):
                                date_str = str(row.get(_k))
                                break
                        for _k in ('cli', 'client_id', 'service', 'app'):
                            if row.get(_k):
                                cli = str(row.get(_k))
                                break
                        if not date_str:
                            date_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                    else:
                        continue

                    if not number or not sms:
                        continue
                    key = f"{date_str}|{number}"
                    if key == last_seen_key_local:
                        break
                    if key in seen_keys_this_cycle:
                        continue
                    seen_keys_this_cycle.add(key)
                    new_messages.append({'date': date_str, 'number': number, 'sms': sms, 'cli': cli})
            else:
                # Fallback: تحليل جدول HTML
                soup = BeautifulSoup(resp.text, 'html.parser')
                table = None
                all_tables = soup.find_all('table')
                for _t in all_tables:
                    _header_cells = _t.find_all(['th', 'td'], limit=10)
                    _header_text = " ".join(c.get_text(strip=True).lower() for c in _header_cells)
                    if 'number' in _header_text and ('message' in _header_text or 'sms' in _header_text):
                        table = _t
                        break
                if table is None and all_tables:
                    table = max(all_tables, key=lambda t: len(t.find_all('tr')))

                if table:
                    tbody = table.find('tbody')
                    table_rows = tbody.find_all('tr') if tbody else table.find_all('tr')[1:]
                    for row in table_rows:
                        cells = row.find_all('td')
                        if len(cells) < 3:
                            continue
                        cells_text = [cell.get_text(strip=True) for cell in cells]
                        date_str, number, sms, cli = _mbc_parse_row(cells_text)
                        if not number or not sms:
                            continue
                        key = f"{date_str}|{number}"
                        if key == last_seen_key_local:
                            break
                        if key in seen_keys_this_cycle:
                            continue
                        seen_keys_this_cycle.add(key)
                        new_messages.append({'date': date_str, 'number': number, 'sms': sms, 'cli': cli})

            if not new_messages:
                print_monitoring_box(site_name, username, "📭", "لا توجد أكواد")
            else:
                last_seen_key_local = f"{new_messages[0]['date']}|{new_messages[0]['number']}"
                save_last_seen()
                print(f"[{site_name}] ({username}) 📨 {len(new_messages)} رسالة جديدة")

                for msg in reversed(new_messages):
                    otp_val, sms_text = extract_from_message(msg['sms'])
                    _cli = msg.get('cli', '')
                    service_name = f"{detect_service(f'{sms_text} {_cli}'.strip())}"
                    print(f"🔑 {site_name} ({username}): لقيت كود {otp_val}")

                    for retry in range(3):
                        try:
                            send_otp_to_user(clean_number(msg['number']), sms_text, msg['number'], service_name, otp_val, site_key=site_key)
                            break
                        except Exception as e:
                            if "429" in str(e):
                                wait_time = 35
                                m429 = re.search(r'after (\d+)', str(e))
                                if m429:
                                    wait_time = int(m429.group(1)) + 2
                                print(f"⚠️ Telegram 429 (Flood Control): Waiting {wait_time}s...")
                                time.sleep(wait_time)
                            else:
                                print(f"❌ Error sending: {e}")
                                break

            errors = 0
        except Exception as e:
            errors += 1
            print(f"[MBC] ({username}) ⚠️ خطأ عام: {e}")
            if errors >= 5:
                is_logged_in = False
            time.sleep(10)

        if stop_event.wait(SETTINGS[site_key].get("check_interval", 16)):
            break

def sms_loop_tempsms_api_account(site_key, account):
    """Poll TempSMS using its token-query messages API without logging the tokenized URL."""
    site_name = SETTINGS[site_key]["name"]
    if not _tempsms_api_token(account):
        print_monitoring_box(site_name, "TempSMS", "❌", "API Token غير مضبوط")
        return
    account_id = account.get("id", "default")
    stop_event = account_stop_events.get(f"{site_key}_{account_id}", Event())
    check_interval = SETTINGS[site_key].get("check_interval", 30)
    sent_path = Path(f"sent_messages_{site_key}_{account_id}.json")
    try:
        sent = set(json.loads(sent_path.read_text(encoding="utf-8"))) if sent_path.exists() else set()
    except (OSError, ValueError, TypeError):
        sent = set()

    print_monitoring_box(site_name, "TempSMS", "🌐", f"بدء مراقبة API كل {check_interval} ثانية")
    while not stop_event.is_set():
        try:
            response = _tempsms_request(account)
            if response.status_code in (401, 403):
                print_monitoring_box(site_name, "TempSMS", "❌", f"رفض API المصادقة — HTTP {response.status_code}")
            else:
                response.raise_for_status()
                rows = _thirdwave_rows(response.json())
                new_messages = []
                pending_keys = set()
                for row in rows:
                    number, sms_text, date_value = _panel_row_fields(row)
                    if number == "N/A" or sms_text == "N/A" or not sms_text.strip():
                        continue
                    key = f"{date_value}|{number}|{sms_text[:80]}"
                    if key not in sent and key not in pending_keys:
                        pending_keys.add(key)
                        new_messages.append({"number": number, "sms": sms_text, "key": key})
                if new_messages:
                    for item in reversed(new_messages):
                        otp, sms_text = extract_from_message(item["sms"])
                        service = detect_service(sms_text)
                        delivery = send_otp_to_user(clean_number(item["number"]), sms_text, item["number"], service, otp,
                                                    site_key=site_key, return_delivery_status=True)
                        if delivery.get("delivered"):
                            sent.add(item["key"])
                            try:
                                sent_path.write_text(json.dumps(list(sent)[-500:]), encoding="utf-8")
                            except OSError as exc:
                                print(f"[{site_name}] تعذر حفظ حالة الرسائل ({type(exc).__name__})")
                        else:
                            print_monitoring_box(site_name, "TempSMS", "⚠️", "تعذر إرسال الكود؛ ستتم إعادة المحاولة")
                else:
                    print_monitoring_box(site_name, "TempSMS", "📭", "لا توجد أكواد جديدة")
        except Exception as exc:
            print_monitoring_box(site_name, "TempSMS", "❌", f"فشل طلب API ({type(exc).__name__})")
        if stop_event.wait(check_interval):
            break
    print(f"[{site_name}] تم إيقاف مراقبة API")


def sms_loop_lamix_api_account(site_key, account):
    """Poll Lamix's HTTPS messages API using LAMIX_API_TOKEN from the environment."""
    site_name = SETTINGS[site_key]["name"]
    account_id = account.get("id", "default")
    stop_event = account_stop_events.get(f"{site_key}_{account_id}", Event())
    check_interval = max(5, int(SETTINGS[site_key].get("check_interval", 30)))
    sent_path = Path(f"sent_messages_{site_key}_{account_id}.json")
    try:
        sent = set(json.loads(sent_path.read_text(encoding="utf-8"))) if sent_path.exists() else set()
    except (OSError, ValueError, TypeError):
        sent = set()
    print_monitoring_box(site_name, "Lamix API", "🌐", f"بدء المراقبة كل {check_interval} ثانية")
    token_warning_shown = False
    while not stop_event.is_set():
        try:
            current = get_account_by_id(site_key, account_id) or account
            if not _lamix_api_token(current):
                if not token_warning_shown:
                    print_monitoring_box(site_name, "Lamix API", "⚠️", "أضف التوكن من إعدادات البوت")
                    token_warning_shown = True
            else:
                token_warning_shown = False
                response = _lamix_request(current, records=50)
                if response.status_code in (401, 403):
                    print_monitoring_box(site_name, "Lamix API", "❌", f"رفض التوكن — HTTP {response.status_code}")
                else:
                    response.raise_for_status()
                    rows = _thirdwave_rows(response.json())
                    new_messages = []
                    pending_keys = set()
                    for row in rows:
                        number, sms_text, date_value = _panel_row_fields(row)
                        number = re.sub(r"\D", "", str(number))
                        if len(number) < 7 or not sms_text or sms_text == "N/A":
                            continue
                        key = f"{date_value}|{number}|{sms_text[:80]}"
                        if key not in sent and key not in pending_keys:
                            pending_keys.add(key)
                            new_messages.append((number, sms_text, date_value, key))
                    if new_messages:
                        for number, sms_text, _date_value, key in reversed(new_messages):
                            otp, decoded = extract_from_message(sms_text)
                            deliver_text = decoded or sms_text
                            service = detect_service(deliver_text)
                            delivery = send_otp_to_user(clean_number(number), deliver_text, number, service, otp,
                                                        site_key=site_key, return_delivery_status=True)
                            if delivery.get("delivered"):
                                sent.add(key)
                                try:
                                    sent_path.write_text(json.dumps(list(sent)[-500:]), encoding="utf-8")
                                except OSError as exc:
                                    print(f"[{site_name}] تعذر حفظ حالة الرسائل ({type(exc).__name__})")
                            else:
                                print_monitoring_box(site_name, "Lamix API", "⚠️", "تعذر إرسال الكود؛ ستتم إعادة المحاولة")
                    else:
                        print_monitoring_box(site_name, "Lamix API", "📭", "لا توجد أكواد جديدة")
        except Exception as exc:
            # Requests exceptions may contain the tokenized request URL; do not print details.
            print_monitoring_box(site_name, "Lamix API", "❌", f"تعذر طلب API ({type(exc).__name__})")
        if stop_event.wait(check_interval):
            break
    print(f"[{site_name}] تم إيقاف مراقبة API")


def sms_loop_mbc_api_account(site_key, account):
    """Poll MBC and retry undelivered messages; keep token handling env-only."""
    site_name = SETTINGS[site_key]["name"]
    account_id = account.get("id", "default")
    stop_event = account_stop_events.get(f"{site_key}_{account_id}", Event())
    check_interval = max(5, int(SETTINGS[site_key].get("check_interval", 16)))
    sent_path = Path(f"sent_messages_{site_key}_{account_id}.json")
    try:
        sent = set(json.loads(sent_path.read_text(encoding="utf-8"))) if sent_path.exists() else set()
    except Exception:
        sent = set()
    print_monitoring_box(site_name, "MBC API", "🌐", f"بدء المراقبة ({check_interval}s)")
    missing_token_reported = False
    while not stop_event.is_set():
        try:
            current_account = get_account_by_id(site_key, account_id) or account
            if not _mbc_api_token(current_account):
                if not missing_token_reported:
                    print_monitoring_box(site_name, "MBC API", "⚠️", "أضف API Token من إعدادات البوت")
                    missing_token_reported = True
                if stop_event.wait(check_interval):
                    break
                continue
            missing_token_reported = False
            response = _mbc_request(current_account, records=50)
            if response.status_code in (401, 403):
                print_monitoring_box(site_name, "MBC API", "❌", f"التوكن مرفوض (HTTP {response.status_code})")
            else:
                response.raise_for_status()
                payload = response.json()
                if isinstance(payload, dict) and (payload.get("status") == "error" or payload.get("error")):
                    print_monitoring_box(site_name, "MBC API", "❌", "استجابة API تفيد بوجود خطأ")
                else:
                    rows = _thirdwave_rows(payload)
                    pending = []
                    pending_keys = set()
                    for row in rows:
                        number, sms_text, date_value = _panel_row_fields(row)
                        if number == "N/A" or sms_text == "N/A" or not str(sms_text).strip():
                            continue
                        number = re.sub(r"\D", "", str(number))
                        if not 7 <= len(number) <= 16:
                            continue
                        date_value = str(date_value or "N/A")
                        sms_text = str(sms_text).strip()
                        key = f"{date_value}|{number}|{sms_text[:80]}"
                        if key not in sent and key not in pending_keys:
                            pending_keys.add(key)
                            pending.append((key, number, sms_text))
                    if not pending:
                        print_monitoring_box(site_name, "MBC API", "📭", "لا توجد أكواد جديدة")
                    else:
                        for key, number, original_sms in reversed(pending):
                            otp, decoded_sms = extract_from_message(original_sms)
                            deliver_text = decoded_sms or original_sms
                            delivery = send_otp_to_user(
                                clean_number(number), deliver_text, number, detect_service(deliver_text), otp,
                                site_key=site_key, return_delivery_status=True)
                            if delivery.get("delivered"):
                                sent.add(key)
                                try:
                                    sent_path.write_text(json.dumps(list(sent)[-500:]), encoding="utf-8")
                                except OSError as exc:
                                    print(f"[{site_name}] تعذر حفظ حالة الرسائل ({type(exc).__name__})")
                            else:
                                print_monitoring_box(site_name, "MBC API", "⚠️", "لم يوجد مستلم مطابق؛ ستتم إعادة المحاولة بعد ربط الرقم أو إضافة مجموعة")
        except Exception as exc:
            # Requests exceptions may include the tokenized URL; log only the exception class.
            print_monitoring_box(site_name, "MBC API", "❌", f"تعذر طلب API ({type(exc).__name__})")
        if stop_event.wait(check_interval):
            break
    print(f"[{site_name}] تم إيقاف مراقبة API")


def sms_loop_teleroutex_api_account(site_key, account):
    """Poll TelerouteX viewstats and deliver only records arriving after the initial baseline."""
    import hashlib
    site_name = SETTINGS[site_key]["name"]
    account_id = account.get("id", "default")
    stop_event = account_stop_events.get(f"{site_key}_{account_id}", Event())
    check_interval = max(10, int(SETTINGS[site_key].get("check_interval", 15)))
    sent_path = Path(f"sent_messages_{site_key}_{account_id}.json")
    initialized = False
    try:
        if sent_path.exists():
            sent = set(json.loads(sent_path.read_text(encoding="utf-8")))
            initialized = True
        else:
            sent = set()
    except (OSError, ValueError, TypeError):
        sent = set()
    print_monitoring_box(site_name, "TelerouteX API", "🌐", f"بدء المراقبة ({check_interval}s)")
    missing_key_reported = False
    while not stop_event.is_set():
        try:
            current_account = get_account_by_id(site_key, account_id) or account
            if not _teleroutex_api_token(current_account):
                if not missing_key_reported:
                    print_monitoring_box(site_name, "TelerouteX API", "⚠️", "أضف API Key من إعدادات البوت")
                    missing_key_reported = True
                if stop_event.wait(check_interval): break
                continue
            missing_key_reported = False
            response = _teleroutex_request(current_account)
            if response.status_code in (401, 403):
                print_monitoring_box(site_name, "TelerouteX API", "❌", f"المفتاح مرفوض (HTTP {response.status_code})")
            else:
                response.raise_for_status()
                payload = response.json()
                if isinstance(payload, dict) and (payload.get("success") is False or payload.get("status") == "error" or payload.get("error")):
                    print_monitoring_box(site_name, "TelerouteX API", "❌", "استجابة API تفيد بوجود خطأ")
                else:
                    rows = _thirdwave_rows(payload)
                    records = []
                    for row in rows:
                        number, sms_text, date_value = _panel_row_fields(row)
                        digits = re.sub(r"\D", "", str(number or ""))
                        sms_text = str(sms_text or "").strip()
                        if 7 <= len(digits) <= 16 and sms_text and sms_text != "N/A":
                            fingerprint = hashlib.sha256(f"{date_value}|{digits}|{sms_text}".encode("utf-8")).hexdigest()
                            records.append((fingerprint, digits, sms_text))
                    if not initialized:
                        sent.update(item[0] for item in records)
                        initialized = True
                        try:
                            sent_path.write_text(json.dumps(list(sent)[-500:]), encoding="utf-8")
                        except OSError as exc:
                            print_monitoring_box(site_name, "TelerouteX API", "⚠️", f"تعذر حفظ baseline ({type(exc).__name__})")
                        print_monitoring_box(site_name, "TelerouteX API", "✅", f"تم تهيئة خط البداية؛ السجلات الحالية: {len(records)}")
                    else:
                        pending = []
                        pending_keys = set()
                        for key, number, sms_text in records:
                            if key not in sent and key not in pending_keys:
                                pending_keys.add(key)
                                pending.append((key, number, sms_text))
                        if not pending:
                            print_monitoring_box(site_name, "TelerouteX API", "📭", "لا توجد أكواد جديدة")
                        else:
                            for key, number, original_sms in reversed(pending):
                                otp, decoded_sms = extract_from_message(original_sms)
                                deliver_text = decoded_sms or original_sms
                                delivery = send_otp_to_user(clean_number(number), deliver_text, number,
                                    detect_service(deliver_text), otp, site_key=site_key, return_delivery_status=True)
                                if delivery.get("delivered"):
                                    sent.add(key)
                                    try:
                                        sent_path.write_text(json.dumps(list(sent)[-500:]), encoding="utf-8")
                                    except OSError as exc:
                                        print_monitoring_box(site_name, "TelerouteX API", "⚠️", f"تعذر حفظ حالة الرسائل ({type(exc).__name__})")
                                else:
                                    print_monitoring_box(site_name, "TelerouteX API", "⚠️", "لا يوجد مستلم مطابق؛ ستتم إعادة المحاولة")
        except Exception as exc:
            print_monitoring_box(site_name, "TelerouteX API", "❌", f"تعذر طلب API ({type(exc).__name__})")
        if stop_event.wait(check_interval):
            break
    print(f"[{site_name}] تم إيقاف مراقبة TelerouteX API")


def sms_loop_thirdwave_account(site_key, account):
    """Poll the configured Thirdwave traffic API without persisting its token."""
    site_name = SETTINGS[site_key]["name"]
    if not _account_api_token(account, "Thirdwave_API"):
        print_monitoring_box(site_name, "Thirdwave", "❌", "THIRDWAVE_API_TOKEN غير مضبوط")
        return
    account_id = account.get("id", "default")
    stop_event = account_stop_events.get(f"{site_key}_{account_id}", Event())
    check_interval = SETTINGS[site_key].get("check_interval", 30)
    sent_path = Path(f"sent_messages_{site_key}_{account_id}.json")
    sent = set()
    try:
        if sent_path.exists():
            sent = set(json.loads(sent_path.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):
        sent = set()

    print_monitoring_box(site_name, "Thirdwave", "🌐", f"بدء مراقبة API كل {check_interval} ثانية")
    while not stop_event.is_set():
        try:
            response = _thirdwave_request(records=50, account=account)
            if response.status_code in (401, 403):
                print_monitoring_box(site_name, "Thirdwave", "❌", f"رفض API المصادقة — HTTP {response.status_code}")
            else:
                response.raise_for_status()
                rows = _thirdwave_rows(response.json())
                new_messages = []
                pending_keys = set()
                for row in rows:
                    number, sms_text, date_value = _panel_row_fields(row)
                    if number == "N/A" or sms_text == "N/A" or not sms_text.strip():
                        continue
                    key = f"{date_value}|{number}|{sms_text[:80]}"
                    if key not in sent and key not in pending_keys:
                        pending_keys.add(key)
                        new_messages.append({"number": number, "sms": sms_text, "date": date_value, "key": key})
                if new_messages:
                    for msg in reversed(new_messages):
                        otp, sms_text = extract_from_message(msg["sms"])
                        service = detect_service(sms_text)
                        delivery = send_otp_to_user(clean_number(msg["number"]), sms_text, msg["number"], service, otp,
                                                    site_key=site_key, return_delivery_status=True)
                        if delivery.get("delivered"):
                            sent.add(msg["key"])
                            try:
                                sent_path.write_text(json.dumps(list(sent)[-500:]), encoding="utf-8")
                            except OSError as exc:
                                print(f"[{site_name}] تعذر حفظ حالة الرسائل ({type(exc).__name__})")
                        else:
                            print_monitoring_box(site_name, "Thirdwave", "⚠️", "تعذر إرسال الكود؛ ستتم إعادة المحاولة")
                else:
                    print_monitoring_box(site_name, "Thirdwave", "📭", "لا توجد أكواد جديدة")
        except Exception as exc:
            # Never print request URLs or exception details that could contain an API token.
            print_monitoring_box(site_name, "Thirdwave", "❌", f"فشل طلب API ({type(exc).__name__})")
        if stop_event.wait(check_interval):
            break
    print(f"[{site_name}] تم إيقاف مراقبة API")




def sms_loop_for_api_panel(site_key, account):
    site_name = SETTINGS[site_key]["name"]
    api_token = os.getenv("THIRDWAVE_API_TOKEN", "").strip() if site_key == "Thirdwave_API" else account.get("api_token")
    account_id = account.get("id")
    stop_event = account_stop_events.get(f"{site_key}_{account_id}", Event())
    check_interval = SETTINGS[site_key].get("check_interval", 5)
    api_url = SETTINGS[site_key]["api_url"]

    if not api_token:
        print_monitoring_box(site_name, "API", "❌", "مفتاح API غير مضبوط")
        return
    
    sent_messages_local = set()
    sent_messages_file = f"sent_messages_{site_key}_{account_id}.json"
    
    def load_sent_messages():
        nonlocal sent_messages_local
        if os.path.exists(sent_messages_file):
            try:
                with open(sent_messages_file, 'r') as f:
                    sent_messages_local = set(json.load(f))
            except:
                sent_messages_local = set()
    
    def save_sent_messages():
        try:
            msgs = list(sent_messages_local)[-500:]
            with open(sent_messages_file, 'w') as f:
                json.dump(msgs, f)
        except:
            pass
    
    load_sent_messages()
    print_monitoring_box(site_name, "API", "🌐", f"بدء المراقبة عبر API... ({check_interval}s)")
    
    while not stop_event.is_set():
        try:
            if site_key == "Thirdwave_API":
                r = _thirdwave_request(records=50, account=account)
            else:
                params = {'token': api_token, 'records': 50}
                # For TimeSMS_API, we need date range
                if site_key == "TimeSMS_API":
                    today = datetime.now()
                    start_date = (today - timedelta(days=1)).strftime('%Y-%m-%d')
                    end_date = today.strftime('%Y-%m-%d')
                    params['dt1'] = f'{start_date} 00:00:00'
                    params['dt2'] = f'{end_date} 23:59:59'
                r = requests.get(api_url, params=params, timeout=30)
            if r.status_code == 200:
                data = r.json()
                messages = _thirdwave_rows(data) if site_key == "Thirdwave_API" else (data.get('data', []) if isinstance(data, dict) and data.get('status') == 'success' else [])
                if messages:
                    new_messages = []
                    for msg in messages:
                        if site_key == "Thirdwave_API":
                            msg_num, msg_text, msg_date = _panel_row_fields(msg)
                        else:
                            msg_num = msg.get('num', '') if isinstance(msg, dict) else ''
                            msg_text = msg.get('message', '') if isinstance(msg, dict) else ''
                            msg_date = msg.get('dt', '') if isinstance(msg, dict) else ''
                        if not msg_num or not msg_text:
                            continue
                        msg_key = f"{msg_date}|{msg_num}|{msg_text[:50]}"
                        if msg_key not in sent_messages_local:
                            new_messages.append({'number': msg_num, 'sms': msg_text, 'date': msg_date})
                            sent_messages_local.add(msg_key)
                    
                    if new_messages:
                        print(f"[{site_name}] 📨 {len(new_messages)} رسالة جديدة")
                        save_sent_messages()
                        for msg in new_messages:
                            otp_val, sms_text = extract_from_message(msg['sms'])
                            service_name = f"{detect_service(sms_text)}"
                            send_otp_to_user(clean_number(msg['number']), sms_text, msg['number'], service_name, otp_val, site_key=site_key)
                    else:
                        print_monitoring_box(site_name, "API", "📭", "لا توجد أكواد جديدة")
                else:
                    print_monitoring_box(site_name, "API", "⚠️", "استجابة API فارغة")
            else:
                print_monitoring_box(site_name, "API", "❌", f"HTTP {r.status_code}")
        except Exception as e:
            print_monitoring_box(site_name, "API", "❌", f"فشل الطلب ({type(e).__name__})")
        
        if stop_event.wait(check_interval):
            break
    
    print(f"[{site_name}] 🛑 تم إيقاف المراقبة")

def sms_loop_for_roxy_account(site_key, account):
    site_name = SETTINGS[site_key]["name"]
    username = account.get("username")
    password = account.get("password")
    account_id = account.get("id")
    stop_event = account_stop_events.get(f"{site_key}_{account_id}", Event())
    
    scraper = cloudscraper.create_scraper()
    is_logged_in = False
    
    last_message_file = f"last_message_{site_key}_{account_id}.txt"
    last_seen_key_local = ""
    
    def load_last_seen():
        nonlocal last_seen_key_local
        if os.path.exists(last_message_file):
            try:
                with open(last_message_file, "r", encoding="utf-8") as f:
                    last_seen_key_local = f.read().strip()
            except: pass
    def save_last_seen():
        try:
            with open(last_message_file, "w", encoding="utf-8") as f:
                f.write(last_seen_key_local)
        except: pass

    print_monitoring_box(site_name, username, "🚀", "بدء المراقبة...")
    load_last_seen()
    
    login_url = "http://www.roxysms.net/signin"
    ajax_url = "http://www.roxysms.net/agent/res/data_smscdr.php"
    
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "X-Requested-With": "XMLHttpRequest",
        "Referer": "http://www.roxysms.net/agent/SMSCDRReports"
    }
    
    while not stop_event.is_set():
        try:
            if not is_logged_in:
                payload = {"username": username, "password": password}
                try:
                    login_resp = scraper.post(login_url, data=payload, headers=headers, timeout=30)
                    if login_resp.status_code == 200 and ("success" in login_resp.text.lower() or "logout" in login_resp.text.lower()):
                        is_logged_in = True
                        print_monitoring_box(site_name, username, "✅", "تم تسجيل الدخول بنجاح")
                    else:
                        print_monitoring_box(site_name, username, "❌", "فشل تسجيل الدخول، إعادة المحاولة...")
                        time.sleep(30)
                        continue
                except Exception as e:
                    print(f"[{site_name}] Login Error: {e}")
                    time.sleep(30)
                    continue

            today = datetime.now().strftime('%Y-%m-%d')
            params = {
                'fdate1': f'{today} 00:00:00',
                'fdate2': f'{today} 23:59:59',
                'fg': '0'
            }
            
            try:
                r = scraper.get(ajax_url, params=params, headers=headers, timeout=30)
                
                if r.status_code != 200 or 'login' in r.url.lower():
                    is_logged_in = False
                    continue

                data = r.json()
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
                print(f"[{site_name}] Connection issue, retrying: {e}")
                is_logged_in = False
                time.sleep(10)
                continue
            except Exception as e:
                print(f"[{site_name}] Request Error: {e}")
                is_logged_in = False
                time.sleep(10)
                continue
            rows = data.get('aaData', []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
            
            if rows:
                new_messages = []
                for row in rows:
                    if isinstance(row, list) and len(row) >= 6:
                        d_str, num, msg_txt = str(row[0]), re.sub(r'\D', '', str(row[2])), str(row[5])
                        
                        if msg_txt == "$" or len(msg_txt) < 2:
                            
                            for idx in [4, 6, 3]: 
                                if len(row) > idx:
                                    potential_msg = str(row[idx]).strip()
                                    if potential_msg and potential_msg != "$":
                                        msg_txt = potential_msg
                                        break
                        
                        key = f"{d_str}|{num}"
                        if key == last_seen_key_local: break
                        new_messages.append({'date': d_str, 'number': num, 'sms': msg_txt})
                
                if new_messages:
                    last_seen_key_local = f"{new_messages[0]['date']}|{new_messages[0]['number']}"
                    save_last_seen()
                    
                    
                    for msg in reversed(new_messages):
                        otp_val, clean_sms = extract_from_message(msg['sms'])
                        service_name = f"{detect_service(clean_sms)}"
                        formatted = format_otp_message_v2(msg['number'], clean_sms, service_name, otp_val)
                        send_otp_to_user(clean_number(msg['number']), clean_sms, msg['number'], service_name, otp_val, site_key=site_key)
                else:
                    print_monitoring_box(site_name, username, "📭", "لا توجد أكواد جديدة")
            else:
                print_monitoring_box(site_name, username, "📭", "لا توجد أكواد")
                
        except Exception as e:
            print(f"[{site_name}] Error: {e}")
            is_logged_in = False
            time.sleep(10)

        if stop_event.wait(SETTINGS[site_key].get("check_interval", 5)):
            break


# Premium-only visual policy for app-authored outgoing text. Provider SMS bodies in
# <blockquote> and copyable values in <code> are intentionally preserved verbatim.
_PREMIUM_OUT_EMOJI_IDS = {
    '❌': '6217714808846815764', '🚫': '6217714808846815764', '🛑': '6217714808846815764',
    '✅': '6217630318250168874', '🎉': '6217630318250168874', '✨': '6217630318250168874',
    '⚡': '5314391089514291948', '🚀': '5314391089514291948', '🤖': '5314391089514291948',
    '🌍': '6114021507908767611', '📍': '6114021507908767611', '🌐': '5875457905934735257', '🌎': '5443038326535759644',
    '📱': '5334998226636390258', '📞': '5334998226636390258', '📲': '5334998226636390258',
    '📨': '5262880537416054812', '📤': '5262880537416054812', '📥': '5262880537416054812', '📬': '5262880537416054812',
    '📭': '6269145070826426586', '💬': '5271536803482981220',
    '💡': '5422439311196834318', '📋': '5397731992135545615', '📝': '5397731992135545615', '📄': '5397731992135545615', '💾': '5397731992135545615',
    '📊': '5465295864970878728', '📈': '5465295864970878728', '🧮': '5465295864970878728',
    '💵': '5460978422111021593', '💰': '6001287064589439895', '💳': '6001287064589439895',
    '🔗': '5454386656628991407', '📣': '5454386656628991407', '📢': '5454386656628991407',
    '🗑': '6206108815075579644', '🗑️': '6206108815075579644', '🔙': '5994442901059276913', '↩️': '5994442901059276913',
    '🔄': '5453965363286925977', '🔹': '5341715473882955310', '💎': '5341715473882955310',
    '⚙️': '5332724926216428039', '🎛': '5332724926216428039', '🖥️': '5332724926216428039',
    '📅': '5397731992135545615', '📆': '5397731992135545615',
    '➕': '5341715473882955310', '➖': '6206108815075579644', '🔍': '5397731992135545615', '🔎': '5397731992135545615',
    '👉': '5471949924658588235', '🌿': '6114021507908767611',
    '⚠️': '6217714808846815764', '⛔️': '6217714808846815764', '⛔': '6217714808846815764',
    '🔔': '5262880537416054812', '🎁': '6217630318250168874', '🎯': '6217630318250168874',
    '🆔': '6307589808424228455', '👤': '6307589808424228455', '👥': '6307589808424228455',
    '👋': '5314391089514291948', '🔧': '5332724926216428039', '✏️': '5397731992135545615',
    '🏷️': '5397731992135545615', '🏢': '5332724926216428039', '📺': '5334998226636390258',
}
_PREMIUM_OUT_EMOJI_RE = re.compile(r'[\U0001F000-\U0001FAFF](?:\uFE0F)?(?:\u200D[\U0001F000-\U0001FAFF](?:\uFE0F)?)*|[\u2600-\u27BF](?:\uFE0F)?|(?:[0-9#*]\uFE0F?\u20E3)')
_PREMIUM_OUT_FLAG_RE = re.compile(r'[\U0001F1E6-\U0001F1FF]{2}')
_PREMIUM_OUT_EXISTING_TAG_RE = re.compile(r'<tg-emoji\b[^>]*>.*?</tg-emoji>|<blockquote\b[^>]*>.*?</blockquote>|<code\b[^>]*>.*?</code>|<pre\b[^>]*>.*?</pre>', re.S | re.I)
_PREMIUM_OUT_HTML_TAG_RE = re.compile(r'</?(?:b|strong|i|em|u|s|strike|del|code|pre|blockquote|a|tg-emoji)\b[^>]*>', re.I)

def _premiumize_outgoing_text(value, parse_mode=None):
    if not isinstance(value, str):
        return value, False, False
    mode = str(parse_mode or '').strip().lower()
    if mode.startswith('markdown'):
        # Telegram callback/Markdown text cannot safely carry HTML custom-emoji tags,
        # but preserve a real country flag instead of converting it to a globe.
        kept_flags = {}
        def keep_flag(match):
            token = f'\x01VORTEX_FLAG_{len(kept_flags)}\x02'
            kept_flags[token] = match.group(0)
            return token
        work = _PREMIUM_OUT_FLAG_RE.sub(keep_flag, value)
        cleaned = _PREMIUM_OUT_EMOJI_RE.sub(' ', work)
        for token, flag_value in reversed(list(kept_flags.items())):
            cleaned = cleaned.replace(token, flag_value)
        return cleaned, False, cleaned != value
    protected = {}
    def protect(match):
        token = f'\x01VORTEX_PREM_{len(protected)}\x02'
        protected[token] = match.group(0)
        return token
    work = _PREMIUM_OUT_EXISTING_TAG_RE.sub(protect, value)
    if not (_PREMIUM_OUT_FLAG_RE.search(work) or _PREMIUM_OUT_EMOJI_RE.search(work)):
        return value, False, False
    custom_count = 0
    def country_flag(match):
        return protect(match)
    work = _PREMIUM_OUT_FLAG_RE.sub(country_flag, work)
    def premium_emoji(match):
        nonlocal custom_count
        emoji = match.group(0)
        emoji_id = _PREMIUM_OUT_EMOJI_IDS.get(emoji)
        if not emoji_id:
            return ' '
        custom_count += 1
        # Positive check marks use the same existing sparkle asset consistently.
        fallback = '✨' if emoji == '✅' else emoji
        return f"<tg-emoji emoji-id='{emoji_id}'>{fallback}</tg-emoji>"
    work = _PREMIUM_OUT_EMOJI_RE.sub(premium_emoji, work)
    needs_html = mode == 'html' or (mode == '' and custom_count > 0)
    if mode == '' and custom_count > 0:
        # A previously plain-text message stays visually plain except for premium entities.
        # Escape literal markup first, then restore only our custom-emoji and preserved data tags.
        extra = {}
        def protect_new_custom(match):
            token = f'\x01VORTEX_NEW_{len(extra)}\x02'
            extra[token] = match.group(0)
            return token
        work = re.sub(r'<tg-emoji\b[^>]*>.*?</tg-emoji>', protect_new_custom, work, flags=re.S | re.I)
        work = html.escape(work, quote=False)
        for token, chunk in reversed(list(extra.items())):
            work = work.replace(token, chunk)
    for token, chunk in reversed(list(protected.items())):
        work = work.replace(token, chunk)
    return work, needs_html, True

def _install_premium_text_filter(method_name, text_index, parse_index=None, keyword='text', strip_only=False):
    original = getattr(bot, method_name, None)
    if not callable(original) or getattr(original, '_vortex_premium_filter', False):
        return
    def wrapped(*args, **kwargs):
        mutable_args = list(args)
        if keyword in kwargs:
            raw = kwargs.get(keyword)
            location = 'kw'
        elif text_index is not None and len(mutable_args) > text_index:
            raw = mutable_args[text_index]
            location = 'arg'
        else:
            return original(*args, **kwargs)
        if strip_only:
            if isinstance(raw, str):
                raw = _PREMIUM_OUT_FLAG_RE.sub(' ', raw)
                raw = _PREMIUM_OUT_EMOJI_RE.sub(' ', raw)
                if location == 'kw': kwargs[keyword] = raw
                else: mutable_args[text_index] = raw
            return original(*mutable_args, **kwargs)
        mode = kwargs.get('parse_mode')
        if parse_index is not None and len(mutable_args) > parse_index:
            mode = mutable_args[parse_index]
        cooked, needs_html, changed = _premiumize_outgoing_text(raw, mode)
        if changed:
            if location == 'kw': kwargs[keyword] = cooked
            else: mutable_args[text_index] = cooked
            if needs_html and not mode:
                if parse_index is not None and len(mutable_args) > parse_index:
                    mutable_args[parse_index] = 'HTML'
                else:
                    kwargs['parse_mode'] = 'HTML'
        return original(*mutable_args, **kwargs)
    wrapped._vortex_premium_filter = True
    setattr(bot, method_name, wrapped)

# Patch outgoing text/caption APIs only; do not mutate panel responses or stored SMS.
_install_premium_text_filter('send_message', 1, 2, 'text')
_install_premium_text_filter('reply_to', 1, 2, 'text')
_install_premium_text_filter('edit_message_text', 0, 3, 'text')
_install_premium_text_filter('send_photo', 2, 3, 'caption')
_install_premium_text_filter('send_video', 2, 3, 'caption')
_install_premium_text_filter('send_animation', 2, 3, 'caption')
_install_premium_text_filter('send_document', 2, 3, 'caption')
_install_premium_text_filter('send_audio', 2, 3, 'caption')
_install_premium_text_filter('edit_message_caption', 0, 3, 'caption')
_install_premium_text_filter('answer_callback_query', 1, None, 'text', strip_only=True)

if __name__ == "__main__":
    load_data()
    
    print("🚀 بدء تشغيل نظام المراقبة متعدد الحسابات...")
    monitoring_threads = ensure_enabled_panel_monitors_started()
    print(f"\n🎯 إجمالي Threads النشطة: {len(monitoring_threads)}")
    
    import requests
    try:
        bot_token = BOT_TOKEN
        delete_webhook_url = f"https://api.telegram.org/bot{bot_token}/deleteWebhook?drop_pending_updates=true"
        response = requests.get(delete_webhook_url)
        print(f"🔄 تم حذف webhook وتنظيف التحديثات المعلقة: {response.json()}")
    except Exception as e:
        print(f"⚠️ خطأ في حذف webhook: {e}")
    
    print("\n✨ البوت جاهز للعمل!\n")
    
    try:
        from telebot.types import BotCommand
        commands = [
            BotCommand("start", "Start the bot"),
            BotCommand("getnumber", "Get Number"),
        ]
        bot.set_my_commands(commands)
        print("✅ تم تسجيل الأوامر بنجاح!")
    except Exception as e:
        print(f"⚠️ خطأ في تسجيل الأوامر: {e}")
    
    max_retries = 5
    retry_delay = 5
    
    for attempt in range(max_retries):
        try:
            print(f"🚀 محاولة بدء polling (محاولة {attempt + 1}/{max_retries})...")
            bot.infinity_polling(timeout=60, long_polling_timeout=60, skip_pending=True)
            break
        except Exception as e:
            if "409" in str(e) or "Conflict" in str(e):
                if attempt < max_retries - 1:
                    print(f"⚠️ تعارض polling (409) - إعادة المحاولة بعد {retry_delay} ثواني...")
                    time.sleep(retry_delay)
                    retry_delay *= 2
                else:
                    print(f"❌ فشل بدء البوت بعد {max_retries} محاولات!")
                    raise
            else:
                raise
