"""Settings for the isolated test suite. Selected by pyproject.toml for pytest.

Every guard runs before `core.settings` is imported, so a process outside the
test container stops here without reading `.env` or opening a connection.
"""
import os

os.environ["PYTHON_DOTENV_DISABLED"] = "1"

from core import isolation  # noqa: E402

_database = isolation.test_database(os.environ)
os.environ.update(isolation.TEST_PROVIDERS)

from core.settings import *  # noqa: E402,F401,F403
from core.settings import DATABASES as _PRODUCTION_DATABASES  # noqa: E402

_default = _PRODUCTION_DATABASES["default"]
DATABASES = {
    "default": {
        "ENGINE": _default["ENGINE"],
        **_database,
        "CONN_MAX_AGE": _default["CONN_MAX_AGE"],
        "CONN_HEALTH_CHECKS": _default["CONN_HEALTH_CHECKS"],
        "OPTIONS": {
            "pool": dict(_default["OPTIONS"]["pool"]),
            "sslmode": "disable",
        },
    }
}

from integrations import registry  # noqa: E402

registry._PROVIDERS["oauth"]["unconfigured"] = "core.doubles.UnconfiguredOAuth"

# Tests run without collectstatic. This looks files up on demand instead of scanning STATIC_ROOT.
WHITENOISE_AUTOREFRESH = True
EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
