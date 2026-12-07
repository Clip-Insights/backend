"""SECRET_KEY comes from the environment and is mandatory in production.

Each case imports `core.settings` in a fresh interpreter, because settings are
evaluated once per process. `DJANGO_SECRET_KEY` is always set explicitly (empty
means "missing"): python-dotenv never overrides a variable that already exists,
so a developer's `.env` cannot leak into these checks.
"""
import os
import re
import subprocess
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent

PRINT_KEY = "import core.settings as s; print(s.SECRET_KEY)"


def run_settings(env_overrides: dict[str, str]) -> subprocess.CompletedProcess:
    env = {**os.environ, **env_overrides}
    return subprocess.run(
        [sys.executable, "-c", PRINT_KEY],
        cwd=BACKEND_DIR,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_production_uses_the_key_from_the_environment():
    result = run_settings({"DJANGO_ENV": "production", "DJANGO_SECRET_KEY": "prod-key-from-env"})
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "prod-key-from-env"


def test_production_refuses_to_start_without_a_key():
    result = run_settings({"DJANGO_ENV": "production", "DJANGO_SECRET_KEY": ""})
    assert result.returncode != 0
    assert "ImproperlyConfigured" in result.stderr
    assert "DJANGO_SECRET_KEY must be set" in result.stderr


def test_production_treats_a_blank_key_as_missing():
    result = run_settings({"DJANGO_ENV": "production", "DJANGO_SECRET_KEY": "   "})
    assert result.returncode != 0
    assert "DJANGO_SECRET_KEY must be set" in result.stderr


def test_development_falls_back_to_a_dev_only_key():
    result = run_settings({"DJANGO_ENV": "development", "DJANGO_SECRET_KEY": ""})
    assert result.returncode == 0, result.stderr
    key = result.stdout.strip()
    assert key.startswith("django-insecure-dev-only")


def test_settings_do_not_hardcode_a_secret_key():
    settings_source = (BACKEND_DIR / "core" / "settings.py").read_text(encoding="utf-8")
    hardcoded = re.findall(r"^SECRET_KEY\s*=\s*['\"]", settings_source, flags=re.MULTILINE)
    assert hardcoded == [], "SECRET_KEY must come from DJANGO_SECRET_KEY, not a literal"
