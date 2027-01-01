"""Production security settings, CORS, ALLOWED_HOSTS, JWT rotation, HSTS, and .env.example tests.

Each settings test imports `core.settings` in a fresh subprocess so module-level
environment evaluation is tested accurately without mutating the running test process.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

from django.test import SimpleTestCase, override_settings
from rest_framework.test import APIClient

BACKEND_DIR = Path(__file__).resolve().parent.parent

INSPECT_SETTINGS = """
import json
import core.settings as s
print(json.dumps({
    "DEBUG": s.DEBUG,
    "ALLOWED_HOSTS": s.ALLOWED_HOSTS,
    "CORS_ALLOW_ALL_ORIGINS": s.CORS_ALLOW_ALL_ORIGINS,
    "CORS_ALLOWED_ORIGINS": s.CORS_ALLOWED_ORIGINS,
    "SECURE_SSL_REDIRECT": s.SECURE_SSL_REDIRECT,
    "SECURE_PROXY_SSL_HEADER": list(s.SECURE_PROXY_SSL_HEADER),
    "SECURE_REDIRECT_EXEMPT": s.SECURE_REDIRECT_EXEMPT,
    "SESSION_COOKIE_SECURE": s.SESSION_COOKIE_SECURE,
    "CSRF_COOKIE_SECURE": s.CSRF_COOKIE_SECURE,
    "SESSION_COOKIE_HTTPONLY": s.SESSION_COOKIE_HTTPONLY,
    "SESSION_COOKIE_SAMESITE": s.SESSION_COOKIE_SAMESITE,
    "CSRF_COOKIE_SAMESITE": s.CSRF_COOKIE_SAMESITE,
    "SECURE_CONTENT_TYPE_NOSNIFF": s.SECURE_CONTENT_TYPE_NOSNIFF,
    "SECURE_HSTS_SECONDS": s.SECURE_HSTS_SECONDS,
    "SECURE_HSTS_INCLUDE_SUBDOMAINS": s.SECURE_HSTS_INCLUDE_SUBDOMAINS,
    "SECURE_HSTS_PRELOAD": s.SECURE_HSTS_PRELOAD,
    "CSRF_TRUSTED_ORIGINS": s.CSRF_TRUSTED_ORIGINS,
    "JWT_ACCESS_SECONDS": int(s.SIMPLE_JWT["ACCESS_TOKEN_LIFETIME"].total_seconds()),
    "JWT_REFRESH_DAYS": s.SIMPLE_JWT["REFRESH_TOKEN_LIFETIME"].days,
    "JWT_ROTATE_REFRESH_TOKENS": s.SIMPLE_JWT["ROTATE_REFRESH_TOKENS"],
    "JWT_BLACKLIST_AFTER_ROTATION": s.SIMPLE_JWT["BLACKLIST_AFTER_ROTATION"],
    "THROTTLE_ACCOUNT_DELETE": s.API_THROTTLE_RATES["account_delete"],
    "THROTTLE_PASSWORD_CHANGE": s.API_THROTTLE_RATES["password_change"],
    "GOOGLE_APPLICATION_CREDENTIALS": s.GOOGLE_APPLICATION_CREDENTIALS,
    "GOOGLE_ANALYTICS_PROPERTY_ID": s.GOOGLE_ANALYTICS_PROPERTY_ID,
}))
"""

CLEAR_KEYS = [
    "DJANGO_ENV",
    "SECRET_KEY",
    "ALLOWED_HOSTS",
    "CORS_ALLOW_ALL_ORIGINS",
    "CORS_ALLOWED_ORIGINS",
    "CSRF_TRUSTED_ORIGINS",
    "SECURE_SSL_REDIRECT",
    "SESSION_COOKIE_SECURE",
    "CSRF_COOKIE_SECURE",
    "SESSION_COOKIE_SAMESITE",
    "CSRF_COOKIE_SAMESITE",
    "SECURE_HSTS_SECONDS",
    "SECURE_HSTS_INCLUDE_SUBDOMAINS",
    "SECURE_HSTS_PRELOAD",
    "JWT_ACCESS_TOKEN_LIFETIME_MINUTES",
    "JWT_REFRESH_TOKEN_LIFETIME_DAYS",
    "JWT_ROTATE_REFRESH_TOKENS",
    "JWT_BLACKLIST_AFTER_ROTATION",
    "THROTTLE_ACCOUNT_DELETE",
    "THROTTLE_PASSWORD_CHANGE",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "GOOGLE_ANALYTICS_PROPERTY_ID",
]


def load_settings(env_overrides: dict[str, str]) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in CLEAR_KEYS}
    env["PYTHON_DOTENV_DISABLED"] = "1"
    env.update(env_overrides)
    result = subprocess.run(
        [sys.executable, "-c", INSPECT_SETTINGS],
        cwd=BACKEND_DIR,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_production_enforces_cors_ssl_cookies_conservative_hsts_and_safe_jwt_defaults():
    cfg = load_settings(
        {
            "DJANGO_ENV": "production",
            "SECRET_KEY": "synthetic-prod-secret-key-for-settings-test",
            "CORS_ALLOW_ALL_ORIGINS": "True",
        }
    )
    assert cfg["DEBUG"] is False
    assert cfg["ALLOWED_HOSTS"] == [
        "clipinsights-159611886407.europe-west1.run.app",
        "api.clipinsights.org",
        "localhost",
        "127.0.0.1",
    ]
    assert not any(host == "*" or host.startswith(".") for host in cfg["ALLOWED_HOSTS"])
    assert cfg["CORS_ALLOW_ALL_ORIGINS"] is False
    site_origins = {
        "https://app.clipinsights.org",
        "https://clipinsights.org",
        "https://www.clipinsights.org",
    }
    assert set(cfg["CORS_ALLOWED_ORIGINS"]) == site_origins | {
        "https://www.youtube.com",
        "chrome-extension://ccgechmifoecebnimnccgahnoklklilj",
    }
    assert cfg["SECURE_SSL_REDIRECT"] is True
    assert cfg["SECURE_PROXY_SSL_HEADER"] == ["HTTP_X_FORWARDED_PROTO", "https"]
    assert r"^health/$" in cfg["SECURE_REDIRECT_EXEMPT"]
    assert cfg["SESSION_COOKIE_SECURE"] is True
    assert cfg["CSRF_COOKIE_SECURE"] is True
    assert cfg["SESSION_COOKIE_HTTPONLY"] is True
    assert cfg["SESSION_COOKIE_SAMESITE"] == "Lax"
    assert cfg["CSRF_COOKIE_SAMESITE"] == "Lax"
    assert cfg["SECURE_CONTENT_TYPE_NOSNIFF"] is True
    assert cfg["SECURE_HSTS_SECONDS"] == 300
    assert cfg["SECURE_HSTS_INCLUDE_SUBDOMAINS"] is False
    assert cfg["SECURE_HSTS_PRELOAD"] is False
    assert set(cfg["CSRF_TRUSTED_ORIGINS"]) == site_origins | {
        "https://api.clipinsights.org",
        "https://clipinsights-159611886407.europe-west1.run.app",
    }
    assert cfg["JWT_ACCESS_SECONDS"] == 300
    assert cfg["JWT_REFRESH_DAYS"] == 7
    assert cfg["JWT_ROTATE_REFRESH_TOKENS"] is True
    assert cfg["JWT_BLACKLIST_AFTER_ROTATION"] is True
    assert cfg["THROTTLE_ACCOUNT_DELETE"] == "5/hour"
    assert cfg["THROTTLE_PASSWORD_CHANGE"] == "5/hour"
    assert cfg["GOOGLE_APPLICATION_CREDENTIALS"] == ""


def test_production_reads_env_overrides_for_hosts_hsts_jwt_rotation_and_credentials():
    cfg = load_settings(
        {
            "DJANGO_ENV": "production",
            "SECRET_KEY": "synthetic-prod-secret-key-for-settings-test",
            "ALLOWED_HOSTS": "clipinsights-159611886407.europe-west1.run.app, clipinsights-alt123-ew.a.run.app, api.clipinsights.org, localhost, 127.0.0.1",
            "CORS_ALLOWED_ORIGINS": "https://app.clipinsights.org, https://clipinsights.org",
            "CSRF_TRUSTED_ORIGINS": "https://app.clipinsights.org",
            "SECURE_HSTS_SECONDS": "31536000",
            "SECURE_HSTS_INCLUDE_SUBDOMAINS": "True",
            "SECURE_HSTS_PRELOAD": "True",
            "JWT_ACCESS_TOKEN_LIFETIME_MINUTES": "15",
            "JWT_REFRESH_TOKEN_LIFETIME_DAYS": "14",
            "JWT_ROTATE_REFRESH_TOKENS": "False",
            "JWT_BLACKLIST_AFTER_ROTATION": "False",
            "THROTTLE_PASSWORD_CHANGE": "10/hour",
            "GOOGLE_APPLICATION_CREDENTIALS": "/secrets/ga4/service-account.json",
            "GOOGLE_ANALYTICS_PROPERTY_ID": "999999999",
        }
    )
    assert "clipinsights-alt123-ew.a.run.app" in cfg["ALLOWED_HOSTS"]
    assert cfg["CORS_ALLOW_ALL_ORIGINS"] is False
    assert cfg["CORS_ALLOWED_ORIGINS"] == [
        "https://app.clipinsights.org",
        "https://clipinsights.org",
    ]
    assert cfg["CSRF_TRUSTED_ORIGINS"] == ["https://app.clipinsights.org"]
    assert cfg["SECURE_HSTS_SECONDS"] == 31536000
    assert cfg["SECURE_HSTS_INCLUDE_SUBDOMAINS"] is True
    assert cfg["SECURE_HSTS_PRELOAD"] is True
    assert cfg["JWT_ACCESS_SECONDS"] == 900
    assert cfg["JWT_REFRESH_DAYS"] == 14
    assert cfg["JWT_ROTATE_REFRESH_TOKENS"] is False
    assert cfg["JWT_BLACKLIST_AFTER_ROTATION"] is False
    assert cfg["THROTTLE_PASSWORD_CHANGE"] == "10/hour"
    assert cfg["GOOGLE_APPLICATION_CREDENTIALS"] == "/secrets/ga4/service-account.json"
    assert cfg["GOOGLE_ANALYTICS_PROPERTY_ID"] == "999999999"


def test_blank_allowed_hosts_falls_back_to_production_defaults():
    cfg = load_settings(
        {
            "DJANGO_ENV": "production",
            "SECRET_KEY": "synthetic-prod-secret-key-for-settings-test",
            "ALLOWED_HOSTS": "   ",
        }
    )
    assert cfg["ALLOWED_HOSTS"] == [
        "clipinsights-159611886407.europe-west1.run.app",
        "api.clipinsights.org",
        "localhost",
        "127.0.0.1",
    ]


def test_development_disables_https_only_defaults_and_keeps_jwt_rotation():
    cfg = load_settings({"DJANGO_ENV": "development"})
    assert cfg["DEBUG"] is True
    assert cfg["CORS_ALLOW_ALL_ORIGINS"] is True
    assert "chrome-extension://afdfonkbhihjnemcdjpgeohjhpjginff" in cfg["CORS_ALLOWED_ORIGINS"]
    assert cfg["SECURE_SSL_REDIRECT"] is False
    assert cfg["SESSION_COOKIE_SECURE"] is False
    assert cfg["CSRF_COOKIE_SECURE"] is False
    assert cfg["SECURE_HSTS_SECONDS"] == 0
    assert cfg["SECURE_HSTS_INCLUDE_SUBDOMAINS"] is False
    assert cfg["SECURE_HSTS_PRELOAD"] is False
    assert cfg["JWT_ROTATE_REFRESH_TOKENS"] is True
    assert cfg["JWT_BLACKLIST_AFTER_ROTATION"] is True


def test_staging_enforces_strict_cors_with_exact_unpacked_dev_extension_origin():
    cfg = load_settings({"DJANGO_ENV": "staging"})
    assert cfg["CORS_ALLOW_ALL_ORIGINS"] is False
    assert "chrome-extension://ccgechmifoecebnimnccgahnoklklilj" in cfg["CORS_ALLOWED_ORIGINS"]
    assert "chrome-extension://afdfonkbhihjnemcdjpgeohjhpjginff" in cfg["CORS_ALLOWED_ORIGINS"]

    strict_dev = load_settings({"DJANGO_ENV": "development", "CORS_ALLOW_ALL_ORIGINS": "False"})
    assert strict_dev["CORS_ALLOW_ALL_ORIGINS"] is False
    assert "chrome-extension://afdfonkbhihjnemcdjpgeohjhpjginff" in strict_dev["CORS_ALLOWED_ORIGINS"]


def test_no_hardcoded_google_service_account_path():
    settings_source = (BACKEND_DIR / "core" / "settings.py").read_text(encoding="utf-8")
    assert "clip-insights-459600" not in settings_source
    assert "GOOGLE_CREDENTIALS_JSON" not in settings_source


def test_env_example_template_boots_cleanly_and_preserves_provider_defaults():
    """Copying .env.example to .env verbatim (per docs/DEVELOPMENT.md) must not break
    numeric settings or override string defaults with empty strings."""
    env_example = BACKEND_DIR / ".env.example"
    assert env_example.is_file()
    raw_text = env_example.read_text(encoding="utf-8")
    assert "PADDLE_ENV=" in raw_text
    assert "PADDLE_ENVIRONMENT=" not in raw_text

    script = """
import json
import os
from pathlib import Path
from dotenv import load_dotenv

load_dotenv(Path(".env.example"), override=True)
import core.settings as s
from integrations.registry import invalid_providers
from integrations.llm import gemini as llm_gemini, fireworks as llm_fireworks
from integrations.embeddings import gemini as emb_gemini, fireworks as emb_fireworks
from integrations.payment.paddle import PaddlePayment
from integrations.storage.s3 import S3Storage

os.environ["AWS_REGION"] = "us-west-004"
storage = S3Storage(bucket="demo-bucket", access_key="k", secret_key="s")
paddle = PaddlePayment()

print(json.dumps({
    "invalid_providers": invalid_providers(),
    "llm_gemini_model": llm_gemini.LLM_MODEL,
    "llm_gemini_temp": llm_gemini.LLM_TEMPERATURE,
    "llm_gemini_max_tokens": llm_gemini.LLM_MAX_OUTPUT_TOKENS,
    "llm_fireworks_model": llm_fireworks.LLM_MODEL,
    "llm_fireworks_temp": llm_fireworks.LLM_TEMPERATURE,
    "llm_fireworks_max_tokens": llm_fireworks.LLM_MAX_OUTPUT_TOKENS,
    "emb_gemini_model": emb_gemini.EMBEDDING_MODEL,
    "emb_gemini_dims": emb_gemini.EMBEDDING_DIMENSIONS,
    "emb_fireworks_model": emb_fireworks.EMBEDDING_MODEL,
    "storage_public_base": storage._public_base,
    "paddle_env": paddle.environment,
    "jwt_rotate": s.SIMPLE_JWT["ROTATE_REFRESH_TOKENS"],
    "jwt_blacklist": s.SIMPLE_JWT["BLACKLIST_AFTER_ROTATION"],
    "password_change_throttle": s.API_THROTTLE_RATES["password_change"],
}))
"""
    minimal_env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        "PYTHON_DOTENV_DISABLED": "1",
    }
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=BACKEND_DIR,
        env=minimal_env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["invalid_providers"] == []
    assert data["llm_gemini_model"] == "gemini-3-flash-preview"
    assert data["llm_gemini_temp"] == 0.0
    assert data["llm_gemini_max_tokens"] == 8000
    assert data["llm_fireworks_model"] == "accounts/fireworks/models/deepseek-v4-flash"
    assert data["llm_fireworks_temp"] == 0.0
    assert data["llm_fireworks_max_tokens"] == 8000
    assert data["emb_gemini_model"] == "models/gemini-embedding-001"
    assert data["emb_gemini_dims"] == 768
    assert data["emb_fireworks_model"] == "nomic-ai/nomic-embed-text-v1.5"
    assert data["storage_public_base"] == "https://demo-bucket.s3.us-west-004.backblazeb2.com"
    assert data["paddle_env"] == "sandbox"
    assert data["jwt_rotate"] is True
    assert data["jwt_blacklist"] is True
    assert data["password_change_throttle"] == "5/hour"


def test_production_passes_django_security_deploy_checks():
    env = {k: v for k, v in os.environ.items() if k not in CLEAR_KEYS}
    env.update(
        {
            "PYTHON_DOTENV_DISABLED": "1",
            "DJANGO_SETTINGS_MODULE": "core.settings",
            "DJANGO_ENV": "production",
            "SECRET_KEY": "a" * 60 + "!@#123XYZ",
            "DATABASE_HOST": "localhost",
            "DATABASE_NAME": "check_only",
            "DATABASE_USER": "check_only",
            "DATABASE_PASSWORD": "synthetic",
            "DATABASE_PORT": "26257",
        }
    )
    # W009 is the synthetic key check; W005/W021 reflect intentional conservative initial HSTS
    # rollout (includeSubDomains=False, preload=False until HTTPS is verified on all subdomains).
    script = (
        "import django; django.setup(); "
        "from django.core.checks import run_checks, Tags; "
        "allowed = {'security.W009', 'security.W005', 'security.W021'}; "
        "msgs = [m for m in run_checks(tags=[Tags.security], include_deployment_checks=True) "
        "if m.id not in allowed]; "
        "assert not msgs, [f'{m.id}: {m.msg}' for m in msgs]"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=BACKEND_DIR,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr


class CorsAndHostEnforcementTests(SimpleTestCase):
    @override_settings(
        CORS_ALLOW_ALL_ORIGINS=False,
        CORS_ALLOWED_ORIGINS=[
            "https://app.clipinsights.org",
            "https://clipinsights.org",
            "https://www.clipinsights.org",
            "https://www.youtube.com",
            "chrome-extension://ccgechmifoecebnimnccgahnoklklilj",
        ],
    )
    def test_allowed_origin_receives_cors_header_and_unknown_origin_is_denied(self):
        client = APIClient()
        for origin in (
            "https://app.clipinsights.org",
            "https://clipinsights.org",
            "https://www.clipinsights.org",
            "https://www.youtube.com",
            "chrome-extension://ccgechmifoecebnimnccgahnoklklilj",
        ):
            allowed = client.get("/health/", HTTP_ORIGIN=origin)
            assert allowed.get("Access-Control-Allow-Origin") == origin

        for bad_origin in (
            "https://evil.example",
            "https://preview-123.vercel.app",
            "chrome-extension://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "chrome-extension://afdfonkbhihjnemcdjpgeohjhpjginff",
        ):
            denied = client.get("/health/", HTTP_ORIGIN=bad_origin)
            assert "Access-Control-Allow-Origin" not in denied

    @override_settings(
        ALLOWED_HOSTS=[
            "clipinsights-159611886407.europe-west1.run.app",
            "api.clipinsights.org",
            "localhost",
            "127.0.0.1",
        ]
    )
    def test_allowed_hosts_accepts_known_hosts_and_rejects_untrusted_run_app_hosts(self):
        client = APIClient()
        for host in (
            "clipinsights-159611886407.europe-west1.run.app",
            "api.clipinsights.org",
            "localhost:8080",
            "127.0.0.1:8080",
        ):
            resp = client.get("/health/", HTTP_HOST=host)
            assert resp.status_code == 200, host

        for bad_host in (
            "other-service-xyz-ew.a.run.app",
            "evil.example",
            "169.254.169.254",
        ):
            resp = client.get("/health/", HTTP_HOST=bad_host)
            assert resp.status_code == 400, bad_host

    @override_settings(
        ALLOWED_HOSTS=[
            "clipinsights-159611886407.europe-west1.run.app",
            "api.clipinsights.org",
            "localhost",
            "127.0.0.1",
        ],
        SECURE_SSL_REDIRECT=True,
        SECURE_REDIRECT_EXEMPT=[r"^health/$"],
        SECURE_PROXY_SSL_HEADER=("HTTP_X_FORWARDED_PROTO", "https"),
    )
    def test_health_probe_exempt_from_ssl_redirect_and_paddle_webhook_reachable_over_https(self):
        client = APIClient()
        for host in ("localhost:8080", "127.0.0.1:8080"):
            health = client.get("/health/", HTTP_HOST=host)
            assert health.status_code == 200, host

        http_webhook = client.post(
            "/api/billing/webhook/",
            data="{}",
            content_type="application/json",
            HTTP_HOST="clipinsights-159611886407.europe-west1.run.app",
        )
        assert http_webhook.status_code == 301

        for host in ("clipinsights-159611886407.europe-west1.run.app", "api.clipinsights.org"):
            https_webhook = client.post(
                "/api/billing/webhook/",
                data="{}",
                content_type="application/json",
                HTTP_HOST=host,
                HTTP_X_FORWARDED_PROTO="https",
            )
            # Reaches PaddleWebhookView (signature/payload check, not 400 DisallowedHost or 403 CSRF or 301).
            assert https_webhook.status_code == 400, host
            assert https_webhook.json().get("error") in {"invalid signature", "invalid payload"}
