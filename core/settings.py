import os
import sys
from pathlib import Path
from dotenv import load_dotenv
from datetime import timedelta
from django.core.exceptions import ImproperlyConfigured
from utils.logger import TracebackFormatter
from datetime import datetime

if "pytest" in sys.modules:
    from core import isolation

    isolation.test_database(os.environ)
    os.environ["PYTHON_DOTENV_DISABLED"] = "1"

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent

ENVIRONMENT = os.getenv("DJANGO_ENV", "development")
IS_PRODUCTION = ENVIRONMENT == "production"
DEBUG = not IS_PRODUCTION


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return int(raw.strip())


def _env_list(name: str, default: list[str] | None = None) -> list[str]:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return list(default or [])
    return [item.strip() for item in raw.split(",") if item.strip()]


_DEV_ONLY_SECRET_KEY = "django-insecure-dev-only-never-use-in-production"
SECRET_KEY = os.getenv("SECRET_KEY", "").strip()
if not SECRET_KEY:
    if IS_PRODUCTION:
        raise ImproperlyConfigured("SECRET_KEY must be set when DJANGO_ENV=production.")
    SECRET_KEY = _DEV_ONLY_SECRET_KEY

_DEFAULT_PRODUCTION_HOSTS = [
    "clipinsights-159611886407.europe-west1.run.app",
    "api.clipinsights.org",
    "localhost",
    "127.0.0.1",
]
ALLOWED_HOSTS = _env_list(
    "ALLOWED_HOSTS",
    _DEFAULT_PRODUCTION_HOSTS if IS_PRODUCTION else ["*"],
)

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "corsheaders",
    "rest_framework",
    "rest_framework_simplejwt",
    "rest_framework_simplejwt.token_blacklist",
    "drf_spectacular",
    "core.apps.CoreConfig",
    "files.apps.FilesConfig",
    "videos.apps.VideosConfig",
    "account",
    "analytics",
    "plans",
    "billing",
    "sync",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "core.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "analytics" / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]
GOOGLE_APPLICATION_CREDENTIALS = os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
GOOGLE_ANALYTICS_PROPERTY_ID = os.getenv("GOOGLE_ANALYTICS_PROPERTY_ID", "").strip()

WSGI_APPLICATION = "core.wsgi.application"

CORS_ALLOW_CREDENTIALS = True
CORS_ALLOW_ALL_ORIGINS = (
    False if IS_PRODUCTION else _env_bool("CORS_ALLOW_ALL_ORIGINS", ENVIRONMENT == "development")
)
_DEFAULT_PRODUCTION_CORS_ORIGINS = [
    "https://app.clipinsights.org",
    "https://clipinsights.org",
    "https://www.clipinsights.org",
    "https://www.youtube.com",
    "chrome-extension://ccgechmifoecebnimnccgahnoklklilj",
]
# Deterministic public development extension ID for unpacked local/staging Chrome testing only.
# Never included in _DEFAULT_PRODUCTION_CORS_ORIGINS.
_UNPACKED_DEV_EXTENSION_ORIGIN = "chrome-extension://afdfonkbhihjnemcdjpgeohjhpjginff"
_DEFAULT_NON_PRODUCTION_CORS_ORIGINS = [
    *_DEFAULT_PRODUCTION_CORS_ORIGINS,
    "http://localhost:3000",
    "http://127.0.0.1:3000",
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    _UNPACKED_DEV_EXTENSION_ORIGIN,
]
CORS_ALLOWED_ORIGINS = _env_list(
    "CORS_ALLOWED_ORIGINS",
    _DEFAULT_PRODUCTION_CORS_ORIGINS if IS_PRODUCTION else _DEFAULT_NON_PRODUCTION_CORS_ORIGINS,
)

SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SECURE_SSL_REDIRECT = _env_bool("SECURE_SSL_REDIRECT", IS_PRODUCTION)
SECURE_REDIRECT_EXEMPT = [r"^health/$"]
SESSION_COOKIE_SECURE = _env_bool("SESSION_COOKIE_SECURE", IS_PRODUCTION)
CSRF_COOKIE_SECURE = _env_bool("CSRF_COOKIE_SECURE", IS_PRODUCTION)
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = os.getenv("SESSION_COOKIE_SAMESITE", "Lax").strip() or "Lax"
CSRF_COOKIE_SAMESITE = os.getenv("CSRF_COOKIE_SAMESITE", "Lax").strip() or "Lax"
SECURE_CONTENT_TYPE_NOSNIFF = True
# Conservative initial HSTS rollout (5 min, no preload); ramp up via env vars after HTTPS verification.
SECURE_HSTS_SECONDS = _env_int("SECURE_HSTS_SECONDS", 300 if IS_PRODUCTION else 0)
SECURE_HSTS_INCLUDE_SUBDOMAINS = _env_bool("SECURE_HSTS_INCLUDE_SUBDOMAINS", False)
SECURE_HSTS_PRELOAD = _env_bool("SECURE_HSTS_PRELOAD", False)

_DEFAULT_PRODUCTION_CSRF_ORIGINS = [
    "https://app.clipinsights.org",
    "https://clipinsights.org",
    "https://www.clipinsights.org",
    "https://api.clipinsights.org",
    "https://clipinsights-159611886407.europe-west1.run.app",
]
CSRF_TRUSTED_ORIGINS = _env_list(
    "CSRF_TRUSTED_ORIGINS",
    _DEFAULT_PRODUCTION_CSRF_ORIGINS if IS_PRODUCTION else [],
)

DATABASES = {
    "default": {
        "ENGINE": "django_cockroachdb",
        "NAME": os.getenv("DATABASE_NAME", ""),
        "USER": os.getenv("DATABASE_USER", ""),
        "PASSWORD": os.getenv("DATABASE_PASSWORD", ""),
        "HOST": os.getenv("DATABASE_HOST", ""),
        "PORT": os.getenv("DATABASE_PORT", ""),
        "CONN_MAX_AGE": 0,
        "CONN_HEALTH_CHECKS": True,
        'OPTIONS': {
            'pool': {
                'min_size': int(os.getenv("DB_POOL_MIN_SIZE", 1)),
                'max_size': int(os.getenv("DB_POOL_MAX_SIZE", 10)),
                'timeout': 10,
                'max_idle': 300,
                'max_lifetime': 1800,
            },
            'sslmode': 'verify-full',
            **(
                {'sslrootcert': os.environ['DATABASE_CERT_PATH']}
                if os.environ.get('DATABASE_CERT_PATH')
                else {}
            ),
        }
    }
}

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = os.getenv("TZ", "Asia/Karachi")
USE_I18N = True
USE_TZ = True

STATIC_ROOT = BASE_DIR / "static/"
STATIC_URL = "/static/"
# collectstatic adds a content hash to each file name. WhiteNoise caches those
# names forever and every other name for 60 seconds.
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
}

MEDIA_ROOT = BASE_DIR / "media/"
MEDIA_URL = "/media/"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

AUTH_USER_MODEL = "account.User"

DATA_UPLOAD_MAX_MEMORY_SIZE = 10 * 1024 * 1024

REST_FRAMEWORK = {
    "DEFAULT_RENDERER_CLASSES": ("rest_framework.renderers.JSONRenderer",),
    "DEFAULT_AUTHENTICATION_CLASSES": (
        "rest_framework_simplejwt.authentication.JWTAuthentication",
    ),
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
}

SPECTACULAR_SETTINGS = {
    "TITLE": "Clip Insights API",
    "VERSION": "1",
    "SERVE_INCLUDE_SCHEMA": False,
    "COMPONENT_SPLIT_REQUEST": True,
    "SCHEMA_PATH_PREFIX": r"/api/",
    "SORT_OPERATIONS": True,
    "SORT_OPERATION_PARAMETERS": True,
}

API_THROTTLE_RATES = {
    "sync_read": os.getenv("THROTTLE_SYNC_READ", "120/min"),
    "sync_push": os.getenv("THROTTLE_SYNC_PUSH", "60/min"),
    "sync_upload": os.getenv("THROTTLE_SYNC_UPLOAD", "30/min"),
    "sync_commit": os.getenv("THROTTLE_SYNC_COMMIT", "30/min"),
    "account_delete": os.getenv("THROTTLE_ACCOUNT_DELETE", "5/hour"),
    "password_change": os.getenv("THROTTLE_PASSWORD_CHANGE", "5/hour"),
}

_JWT_ACCESS_MINUTES = _env_int("JWT_ACCESS_TOKEN_LIFETIME_MINUTES", 5)
_JWT_REFRESH_DAYS = _env_int("JWT_REFRESH_TOKEN_LIFETIME_DAYS", 7)
if _JWT_ACCESS_MINUTES <= 0:
    raise ImproperlyConfigured("JWT_ACCESS_TOKEN_LIFETIME_MINUTES must be a positive integer.")
if _JWT_REFRESH_DAYS <= 0:
    raise ImproperlyConfigured("JWT_REFRESH_TOKEN_LIFETIME_DAYS must be a positive integer.")

SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=_JWT_ACCESS_MINUTES),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=_JWT_REFRESH_DAYS),
    # Default off for backwards compatibility with older clients (e.g. extension v4.1.0);
    # enable in stages via env vars after rotation-aware clients are adopted (see docs/RELEASE.md).
    "ROTATE_REFRESH_TOKENS": _env_bool("JWT_ROTATE_REFRESH_TOKENS", False),
    "BLACKLIST_AFTER_ROTATION": _env_bool("JWT_BLACKLIST_AFTER_ROTATION", False),
}

EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
EMAIL_HOST = os.getenv("EMAIL_HOST", "smtp.gmail.com")
EMAIL_PORT = int(os.getenv("EMAIL_PORT", 587))
EMAIL_HOST_USER = os.getenv("EMAIL_USERNAME")
EMAIL_HOST_PASSWORD = os.getenv("EMAIL_PASSWORD")
EMAIL_USE_TLS = os.getenv("EMAIL_USE_TLS", "True") == "True"
EMAIL_USE_SSL = os.getenv("EMAIL_USE_SSL", "False") == "True"
DEFAULT_FROM_EMAIL = os.getenv("DEFAULT_FROM_EMAIL", EMAIL_HOST_USER)
EMAIL_TIMEOUT = int(os.getenv("EMAIL_TIMEOUT", 15))
PASSWORD_RESET_TIMEOUT = 60 * 60

LOG_DIR = os.path.join(BASE_DIR, "logs")
os.makedirs(LOG_DIR, exist_ok=True)

LOG_FILE = os.path.join(LOG_DIR, f"{datetime.now().strftime('%Y-%m-%d')}.log")
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "detailed": {
            "()": TracebackFormatter,
            "format": "[%(asctime)s.%(msecs)03d] %(levelname)s "
                    "%(name)s.py:%(lineno)d (%(funcName)s) :: %(message)s",
            "datefmt": "%Y-%m-%d %H:%M:%S",
        },
    },
    "handlers": {
        "file": {
            "level": "INFO",
            "class": "logging.handlers.RotatingFileHandler",
            "filename": LOG_FILE,
            "maxBytes": 50 * 1024 * 1024,
            "backupCount": 10,
            "formatter": "detailed",
            "encoding": "utf-8",
        },
        "console": {
            "level": "INFO",
            "class": "logging.StreamHandler",
            "formatter": "detailed",
        },
    },
    "root": {
        "handlers": ["file", "console"],
        "level": "INFO",
    },
    "loggers": {
        "django": {
            "handlers": ["file", "console"],
            "level": "INFO",
            "propagate": False,
        },
        "django.request": {
            "handlers": ["file", "console"],
            "level": "ERROR",
            "propagate": False,
        },
    },
}

AUTH_USER_MODEL = "account.User"

GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID")
GOOGLE_EXTENSION_CLIENT_ID = os.environ.get("GOOGLE_EXTENSION_CLIENT_ID")
