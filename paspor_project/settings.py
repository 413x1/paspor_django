"""
Django settings for the PASPOR project (Kementerian Pekerjaan Umum).

Alur yang diimplementasikan pada tahap ini: Perjalanan Luar Negeri
Non-Kedinasan, dengan 3 role: Pegawai, Admin Unor, Admin Biro PAKLN.
Alur Perjalanan Dinas Luar Negeri (PDLN) dengan role tambahan Admin BPSDM
akan menyusul pada tahap pengembangan berikutnya.
"""

import os
from pathlib import Path
from urllib.parse import quote

BASE_DIR = Path(__file__).resolve().parent.parent


def _load_dotenv(path):
    """Muat pasangan KEY=VALUE dari file `.env` ke ``os.environ`` tanpa
    menimpa variabel yang sudah di-set di lingkungan. Sengaja dibuat minimal
    agar proyek tidak butuh dependency tambahan (python-dotenv, dkk.)."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw_lines = fh.readlines()
    except OSError:
        return
    for raw in raw_lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            os.environ.setdefault(key, value)


_load_dotenv(BASE_DIR / ".env")


def env(key, default=None):
    return os.environ.get(key, default)


# ---------------------------------------------------------------------------
# Security
# ---------------------------------------------------------------------------
SECRET_KEY = env("DJANGO_SECRET_KEY", "django-insecure-CHANGE-ME-IN-PRODUCTION")

DEBUG = env("DJANGO_DEBUG", "True") == "True"

ALLOWED_HOSTS = [h.strip() for h in env("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",") if h.strip()]

# Origin lengkap (dengan skema & port) yang boleh mengirim form POST,
# mis. "http://10.101.21.55:8000,https://paspor.domainanda.go.id".
# Wajib diisi bila aplikasi diakses lewat reverse proxy / domain HTTPS.
CSRF_TRUSTED_ORIGINS = [o.strip() for o in env("DJANGO_CSRF_TRUSTED_ORIGINS", "").split(",") if o.strip()]

# Aktifkan hanya bila aplikasi berada di belakang reverse proxy HTTPS
# (mis. Reverse Proxy DSM) yang mengirim header X-Forwarded-Proto.
if env("DJANGO_BEHIND_HTTPS_PROXY", "False") == "True":
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True


# ---------------------------------------------------------------------------
# Application definition
# ---------------------------------------------------------------------------
INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.humanize",
    "django_ratelimit",  # pembatas percobaan login (accounts/pembatas_login.py)

    # Aplikasi PASPOR
    "paspor",
    "accounts",
    "pengajuan",
    "notifications",
    "logs",
    "fileupload",
    "clients",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    # Sajikan file static (CSS/JS/gambar) langsung dari Gunicorn saat DEBUG=False.
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "accounts.middleware.PembatasLoginMiddleware",  # blokir sementara IP setelah 5x login gagal
    "accounts.middleware.PeranAktifMiddleware",  # peran aktif user ber-role ganda
    "django.contrib.messages.middleware.MessageMiddleware",
    "paspor.middleware.UnggahDitolakMiddleware",  # unggahan bukan-PDF -> status 400
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

# Izinkan halaman & berkas media dibingkai (iframe) oleh aplikasi PASPOR
# sendiri — dipakai untuk pratinjau dokumen di dalam modal.
X_FRAME_OPTIONS = "SAMEORIGIN"

ROOT_URLCONF = "paspor_project.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "notifications.context_processors.notifications",
                "pengajuan.context_processors.badge_sidebar",
                "pengajuan.context_processors.breadcrumbs",
                "accounts.context_processors.status_profil",
                "accounts.context_processors.logout_sso",
            ],
        },
    },
]

WSGI_APPLICATION = "paspor_project.wsgi.application"


# ---------------------------------------------------------------------------
# Database (MySQL)
# ---------------------------------------------------------------------------
# Butuh driver `mysqlclient` (lihat requirements.txt). Konfigurasi dapat
# ditimpa melalui environment variable, contoh nilai ada di file .env.example.
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.mysql",
        "NAME": env("DB_NAME", "paspor_db"),
        "USER": env("DB_USER", "paspor_user"),
        "PASSWORD": env("DB_PASSWORD", "paspor_password"),
        "HOST": env("DB_HOST", "127.0.0.1"),
        "PORT": env("DB_PORT", "3306"),
        "OPTIONS": {
            "charset": "utf8mb4",
        },
    }
}


# ---------------------------------------------------------------------------
# Custom user model
# ---------------------------------------------------------------------------
AUTH_USER_MODEL = "accounts.User"

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "home"
LOGOUT_REDIRECT_URL = "login"


# ---------------------------------------------------------------------------
# Internationalization
# ---------------------------------------------------------------------------
LANGUAGE_CODE = "id-id"
TIME_ZONE = "Asia/Jakarta"
USE_I18N = True
USE_TZ = True


# ---------------------------------------------------------------------------
# Static & media files
# ---------------------------------------------------------------------------
STATIC_URL = "static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"

# Media tidak lagi disimpan di disk lokal — semua FileField & unggahan
# memakai bucket S3 (lihat STORAGES di bawah). MEDIA_ROOT hanya dipakai
# sebagai sumber oleh command `sync_media_to_s3` untuk memindahkan berkas
# lama ke bucket.
MEDIA_ROOT = BASE_DIR / "media"

# Batas ukuran unggahan dokumen (10 MB), selaras dengan aturan pada mockup.
DATA_UPLOAD_MAX_MEMORY_SIZE = 10 * 1024 * 1024
FILE_UPLOAD_MAX_MEMORY_SIZE = 10 * 1024 * 1024

# ---------------------------------------------------------------------------
# Object storage (S3-compatible: Garage di Synology NAS)
# ---------------------------------------------------------------------------
# Seluruh berkas unggahan (FileField pada app `pengajuan` maupun app
# `fileupload`) disimpan lewat django-storages ke bucket S3. Penjelasan
# lengkap ada di wiki/instructions/S3BUCKET_FILE_UPLOAD.MD.
from botocore.config import Config as BotoConfig  # noqa: E402

S3_ENDPOINT = env("S3_ENDPOINT", "http://127.0.0.1:3900")
S3_BUCKET_NAME = env("S3_BUCKET_NAME", "paspor-uploads")
S3_REGION_NAME = env("S3_REGION_NAME", "garage")
S3_QUERYSTRING_EXPIRE = int(env("S3_QUERYSTRING_EXPIRE", "3600"))

STORAGES = {
    "default": {
        "BACKEND": "storages.backends.s3.S3Storage",
        "OPTIONS": {
            "endpoint_url": S3_ENDPOINT,
            "access_key": os.environ["S3_ACCESS_KEY"],   # Key ID (wajib)
            "secret_key": os.environ["S3_SECRET_KEY"],   # Secret key (wajib)
            "bucket_name": S3_BUCKET_NAME,
            "region_name": S3_REGION_NAME,
            # `addressing_style` & `signature_version` diabaikan django-storages
            # bila `client_config` diisi, jadi keduanya diset di sini. Timeout
            # mencegah request menggantung bila NAS tidak bisa dijangkau.
            "client_config": BotoConfig(
                s3={"addressing_style": "path"},
                signature_version="s3v4",
                connect_timeout=5,
                read_timeout=30,
                retries={"max_attempts": 2, "mode": "standard"},
            ),
            "default_acl": None,
            "file_overwrite": False,
            "querystring_auth": True,                     # presigned download links
            "querystring_expire": S3_QUERYSTRING_EXPIRE,  # default 1 jam
        },
    },
    # WhiteNoise: file static dikompresi (gzip/brotli) saat collectstatic.
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedStaticFilesStorage"},
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Integrasi Platform BPSDM (pencalonan beasiswa, PDLN Tipe 2) — kosong = pakai
# data stub lokal (paspor/integrasi/pintar.py). Lihat BISNIS_PROSES_PDLN.MD §12.
PINTAR_API_URL = env("PINTAR_API_URL", "")
PINTAR_API_TOKEN = env("PINTAR_API_TOKEN", "")
PINTAR_API_TIMEOUT = int(env("PINTAR_API_TIMEOUT", "5"))

# Integrasi e-HRM lewat API Gateway PU (data kepegawaian, email & nomor HP). EHRM_ENABLED=False
# atau konfigurasi belum lengkap = e-HRM tidak dihubungi dan dipakai data stub lokal (paspor/integrasi/ehrm.py).
# Lihat MEKANISME_LOGIN.MD §3.5.
EHRM_ENABLED = env("EHRM_ENABLED", "False") == "True"
EHRM_LOGIN_URL = env("EHRM_LOGIN_URL", "")
EHRM_EMAIL = env("EHRM_EMAIL", "")
EHRM_PASSWORD = env("EHRM_PASSWORD", "")                       # hanya dari environment/.env
EHRM_API_KEY = env("EHRM_API_KEY", "")                         # hanya dari environment/.env
EHRM_PEGAWAI_API_URL = env("EHRM_PEGAWAI_API_URL", "")
EHRM_TIMEOUT = int(env("EHRM_TIMEOUT", "10"))                  # detik, per permintaan

# Login SSO Kementerian PU: OAuth 2.0 Authorization Code (Pedoman Teknis SSO PU v1.0),
# lihat MEKANISME_LOGIN.MD §3 & §8. Selama SSO_ENABLED=False dan DEBUG=True tersedia stub
# pilih-NIP di /login/sso/. Tahap lokal: SSO_BASE_URL menunjuk server SSO tiruan
# (tools/sso_tiruan/), bukan sso.pu.go.id. Kelengkapan diperiksa `manage.py check`
# (accounts/checks.py).
SSO_ENABLED = env("SSO_ENABLED", "False") == "True"
SSO_BASE_URL = env("SSO_BASE_URL", "").rstrip("/")             # mis. https://sso.pu.go.id
SSO_CLIENT_ID = env("SSO_CLIENT_ID", "")
SSO_CLIENT_SECRET = env("SSO_CLIENT_SECRET", "")               # hanya dari environment/.env
SSO_REDIRECT_URI = env("SSO_REDIRECT_URI", "")                 # harus sama dengan yang didaftarkan
SSO_POST_LOGOUT_REDIRECT_URI = env("SSO_POST_LOGOUT_REDIRECT_URI", "")
SSO_SCOPES = env("SSO_SCOPES", "email profile roles offline_access")
SSO_TIMEOUT = int(env("SSO_TIMEOUT", "10"))                    # detik, untuk token & userinfo
SSO_PKCE = env("SSO_PKCE", "False") == "True"                  # aktifkan bila didukung SSO PU
# Logout SSO dibuka di popup yang mengirim postMessage("SSOWindowClose") ke jendela PASPOR.
# COOP bawaan Django ("same-origin") memutus hubungan popup lintas situs dengan pembukanya,
# sehingga pesan itu tidak pernah sampai. "same-origin-allow-popups" tetap mengisolasi PASPOR
# dari jendela yang membukanya, tetapi mengizinkan popup yang dibuka PASPOR.
SECURE_CROSS_ORIGIN_OPENER_POLICY = "same-origin-allow-popups" if SSO_ENABLED else "same-origin"

AUTHENTICATION_BACKENDS = [
    "django.contrib.auth.backends.ModelBackend",
    "accounts.sso.SsoBackend",  # sesi user yang masuk lewat SSO
]


# ---------------------------------------------------------------------------
# Log Sistem (lihat wiki/instructions/SYSTEM_LOGGING.MD)
# ---------------------------------------------------------------------------
# Percayai header X-Forwarded-For untuk mengambil IP klien pada Log Sistem.
# Aktifkan HANYA bila aplikasi berjalan di belakang reverse proxy tepercaya
# (mis. Synology); bila tidak, header ini bisa dipalsukan pengguna.
ACTIVITY_LOG_TRUST_PROXY = env("ACTIVITY_LOG_TRUST_PROXY", "False") == "True"

# Log teknis (error/peringatan sistem) -> konsol + file bergilir. Log aktivitas
# pengguna TIDAK di sini, melainkan di database (model logs.ActivityLog).
LOG_DIR = Path(env("LOG_DIR", str(BASE_DIR / "var" / "log")))
_LOG_HANDLERS = {"console": {"class": "logging.StreamHandler", "formatter": "ringkas"}}
try:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    # Pastikan file log bisa ditulis user proses ini (mis. file milik root
    # sisa build image), agar dictConfig tidak gagal saat startup.
    with open(LOG_DIR / "paspor.log", "a", encoding="utf-8"):
        pass
    _LOG_HANDLERS["file"] = {
        "class": "logging.handlers.RotatingFileHandler",
        "filename": str(LOG_DIR / "paspor.log"),
        "maxBytes": 5 * 1024 * 1024,
        "backupCount": 5,
        "encoding": "utf-8",
        "formatter": "ringkas",
    }
except OSError:
    pass  # folder/file log tidak bisa ditulis (mis. FS read-only): cukup ke konsol

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "ringkas": {"format": "{asctime} {levelname} {name}: {message}", "style": "{"},
    },
    "handlers": _LOG_HANDLERS,
    "loggers": {
        "logs": {"handlers": list(_LOG_HANDLERS), "level": "INFO", "propagate": False},
        "pengajuan": {"handlers": list(_LOG_HANDLERS), "level": "INFO", "propagate": False},
        "notifications": {"handlers": list(_LOG_HANDLERS), "level": "INFO", "propagate": False},
        "django.request": {"handlers": list(_LOG_HANDLERS), "level": "WARNING", "propagate": False},
    },
}


# ---------------------------------------------------------------------------
# Email notifikasi (lihat wiki/instructions/EMAIL_NOTIF_IMPLEMENTATION_PLAN.MD)
# ---------------------------------------------------------------------------
def _env_bool(key, default="False"):
    return str(env(key, default)).strip().lower() in ("1", "true", "yes", "on")


# SALKLAR PENGAMAN: bila False (bawaan), email tetap dicatat di EmailLog dengan
# status "skipped" tetapi TIDAK dikirim via SMTP. Aktifkan hanya di .env produksi.
MAIL_ALLOW_SEND = _env_bool("MAIL_ALLOW_SEND", "False")

EMAIL_BACKEND = {
    "smtp": "django.core.mail.backends.smtp.EmailBackend",
    "console": "django.core.mail.backends.console.EmailBackend",
}.get(str(env("MAIL_DRIVER", "smtp")).strip().lower(), "django.core.mail.backends.smtp.EmailBackend")
EMAIL_HOST = env("MAIL_HOST", "localhost")
EMAIL_PORT = int(env("MAIL_PORT", "587"))
EMAIL_HOST_USER = env("MAIL_USERNAME", "")
EMAIL_HOST_PASSWORD = env("MAIL_PASSWORD", "")
_MAIL_ENCRYPTION = str(env("MAIL_ENCRYPTION", "tls")).strip().lower()
EMAIL_USE_TLS = _MAIL_ENCRYPTION == "tls"      # STARTTLS (port 587)
EMAIL_USE_SSL = _MAIL_ENCRYPTION == "ssl"      # SSL langsung (port 465)
EMAIL_TIMEOUT = int(env("MAIL_TIMEOUT_MS", "15000")) / 1000   # Django memakai detik
DEFAULT_FROM_EMAIL = f'"{env("MAIL_FROM_NAME", "PASPOR PU")}" <{env("MAIL_FROM_EMAIL", "noreply@example.com")}>'

MAIL_SITE_NAME = env("MAIL_SITE_NAME", "PASPOR PU")
# Alamat dasar untuk tautan absolut di email (mis. http://10.101.21.55:8000).
SITE_BASE_URL = str(env("SITE_BASE_URL", "http://127.0.0.1:8000")).rstrip("/")
# Opsional: bila diisi, SEMUA email dialihkan ke alamat ini (untuk pengujian).
MAIL_DEV_REDIRECT_TO = env("MAIL_DEV_REDIRECT_TO", "").strip()

# Antrean email berbasis database (notifications.EmailLog).
MAIL_QUEUE = {
    "ENABLE_WORKER": _env_bool("MAIL_DB_QUEUE_ENABLE_WORKER", "False"),
    "INTERVAL": int(env("MAIL_DB_QUEUE_WORKER_INTERVAL_MS", "15000")) / 1000,
    "BATCH_SIZE": int(env("MAIL_DB_QUEUE_WORKER_BATCH_SIZE", "20")),
    "MAX_ATTEMPTS": int(env("MAIL_DB_QUEUE_MAX_ATTEMPTS", "5")),
    "RETRY_DELAY": int(env("MAIL_DB_QUEUE_RETRY_DELAY_MS", "30000")) / 1000,
    "LOCK_TTL": int(env("MAIL_DB_QUEUE_LOCK_TTL_MS", "60000")) / 1000,
    # Jeda antar email dalam satu putaran (detik); menjaga batas kecepatan SMTP.
    "SEND_PACING": int(env("MAIL_DB_QUEUE_SEND_PACING_MS", "2000")) / 1000,
}

# ---------------------------------------------------------------------------
# Celery + Redis (lihat wiki/instructions/CELERY_IMPLEMENTATION_PLAN.MD)
# ---------------------------------------------------------------------------
# SAKLAR bertahap: False (bawaan) = pengiriman email tetap oleh worker loop `kirim_email_antrean`
# (service `mail-worker`). True = pengiriman oleh task Celery `notifications.kirim_antrean_email`.
# Jangan menyalakan keduanya sekaligus pada produksi (aman karena baris dikunci, tetapi boros).
MAIL_USE_CELERY = _env_bool("MAIL_USE_CELERY", "False")

# Koneksi Redis dibangun dari REDIS_* (Redis berupa instance terpisah; REDIS_HOST diisi IP/host-nya di .env).
# Password boleh berisi karakter khusus; di-URL-encode otomatis. CELERY_BROKER_URL (opsional) menimpa seluruhnya.
REDIS_HOST = env("REDIS_HOST", "127.0.0.1")
REDIS_PORT = env("REDIS_PORT", "6379")
REDIS_DB = env("REDIS_DB", "0")
REDIS_PASSWORD = env("REDIS_PASSWORD", "")
_redis_auth = f":{quote(REDIS_PASSWORD, safe='')}@" if REDIS_PASSWORD else ""
CELERY_BROKER_URL = env("CELERY_BROKER_URL") or f"redis://{_redis_auth}{REDIS_HOST}:{REDIS_PORT}/{REDIS_DB}"

# ---------------------------------------------------------------------------
# Cache & pembatas login (accounts/pembatas_login.py)
# ---------------------------------------------------------------------------
# Penghitung login gagal & daftar blokir IP disimpan di cache. Produksi WAJIB
# Redis agar berlaku lintas worker Gunicorn (LocMem = per proses). Bawaan:
# "redis" bila DEBUG=False, "locmem" bila DEBUG=True; timpa dengan DJANGO_CACHE_BACKEND.
CACHE_BACKEND = env("DJANGO_CACHE_BACKEND", "locmem" if DEBUG else "redis")
CACHE_REDIS_DB = env("CACHE_REDIS_DB", "1")  # DB terpisah dari broker Celery (REDIS_DB)
if CACHE_BACKEND == "redis":
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": f"redis://{_redis_auth}{REDIS_HOST}:{REDIS_PORT}/{CACHE_REDIS_DB}",
            "KEY_PREFIX": "paspor",
            "OPTIONS": {"socket_connect_timeout": 3, "socket_timeout": 3},
        }
    }
    # RedisCache bawaan Django mendukung incr atomik, hanya tidak ada di daftar resmi django-ratelimit.
    SILENCED_SYSTEM_CHECKS = ["django_ratelimit.W001"]
else:
    CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
    # LocMem hanya untuk pengembangan satu proses (penghitung tidak dibagi antar worker).
    SILENCED_SYSTEM_CHECKS = ["django_ratelimit.E003", "django_ratelimit.W001"]
RATELIMIT_USE_CACHE = "default"
LOGIN_BATAS_GAGAL = int(env("LOGIN_BATAS_GAGAL", "5"))        # kali gagal per IP + username sebelum diblokir
LOGIN_BATAS_GAGAL_IP = int(env("LOGIN_BATAS_GAGAL_IP", "20"))  # kali gagal per IP (semua username), tidak direset login berhasil
LOGIN_DURASI_BLOKIR = int(env("LOGIN_DURASI_BLOKIR", "600"))  # detik (10 menit)
CELERY_TIMEZONE = TIME_ZONE                       # Asia/Jakarta: jam jadwal Beat dibaca sebagai WIB
CELERY_TASK_IGNORE_RESULT = True                  # status dicatat di tabel sendiri (EmailLog), bukan result backend
CELERY_TASK_ACKS_LATE = True                      # pesan dianggap selesai setelah task sukses
CELERY_TASK_REJECT_ON_WORKER_LOST = True
CELERY_WORKER_PREFETCH_MULTIPLIER = 1             # worker tidak menimbun banyak pesan sekaligus
CELERY_TASK_SOFT_TIME_LIMIT = 270
CELERY_TASK_TIME_LIMIT = 300                      # batas keras 5 menit per task
CELERY_BROKER_CONNECTION_RETRY_ON_STARTUP = True
CELERY_BROKER_TRANSPORT_OPTIONS = {
    "socket_connect_timeout": 3,                  # Redis mati: gagal cepat, jangan menggantung request web
    "socket_timeout": 5,
    "visibility_timeout": 3600,
}
CELERY_TASK_DEFAULT_QUEUE = "default"
CELERY_TASK_ROUTES = {"notifications.*": {"queue": "email"}}

CELERY_BEAT_SCHEDULE = {}
if MAIL_USE_CELERY:
    # Jaring pengaman: menyapu baris EmailLog `pending` bila pesan Celery hilang (mis. Redis restart)
    # atau baris menunggu backoff. Jadwal statis (django-celery-beat belum kompatibel dengan Django 6.1).
    CELERY_BEAT_SCHEDULE["antrean-email-jaring-pengaman"] = {
        "task": "notifications.kirim_antrean_email",
        "schedule": 60.0,
        "options": {"expires": 55},
    }
