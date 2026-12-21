"""Executable architecture rules for the backend.

Static rules read source with `ast` and never import application code. Runtime
rules check settings, routing and the Django system checks. None of them builds
a provider client or reaches the network, so they are safe in the isolated suite.
"""
import ast
import fnmatch
import os
import re
import tomllib
from datetime import date
from pathlib import Path
from unittest import mock

from django.apps import apps
from django.core import checks
from django.core.management import call_command
from django.test import SimpleTestCase, override_settings
from django.urls import include, path, resolve
from rest_framework.response import Response
from rest_framework.views import APIView

from core import checks as core_checks
from integrations import registry

ROOT = Path(__file__).resolve().parents[2]

# Every runtime dependency in pyproject.toml must be explicitly classified here so
# a newly added vendor SDK cannot slip past the boundary scan unreviewed.
FRAMEWORK_DEPENDENCIES = frozenset({
    "django",
    "django-cockroachdb",
    "django-cors-headers",
    "djangorestframework",
    "djangorestframework-simplejwt",
    "drf-spectacular",
    "psycopg",
    "python-dotenv",
    "uvicorn",
})

# Maps each vendor / raw HTTP dependency in pyproject.toml to the top-level Python
# import names that only root integrations/ may import.
VENDOR_DEPENDENCIES: dict[str, tuple[str, ...]] = {
    "boto3": ("boto3", "botocore"),
    "google-auth": ("google",),
    "google-generativeai": ("google",),
    "groq": ("groq",),
    "instructor": ("instructor",),
    "langchain-google-genai": ("langchain", "langchain_google_genai", "langchain_core"),
    "openai": ("openai",),
    "requests": ("requests",),
    "resend": ("resend",),
    "youtube-transcript-api": ("youtube_transcript_api",),
    "yt-dlp": ("yt_dlp",),
}

# Vendor SDKs and raw HTTP clients that only root integrations/ may import.
VENDOR_SDKS = frozenset(
    {"httpx"} | {mod for mods in VENDOR_DEPENDENCIES.values() for mod in mods}
)

# Top-level directories that are not production Django apps.
NON_APP_TOP_LEVEL_DIRS = frozenset({
    "contracts",
    "docs",
    "integrations",
    "scripts",
    "tests",
    "__pycache__",
})

# Existing violations that need a larger change than this guardrail. Keyed by
# (path, vendor module). Each has a reason, owner, cleanup note, issue and expiry:
# a new entry needs review, an entry whose import is gone fails (delete it),
# and an expired entry fails.
KNOWN_EXCEPTIONS = {
    ("videos/services/transcribe.py", "yt_dlp"): {
        "reason": "YouTube audio download has no provider in integrations/ yet.",
        "owner": "@anaswaleedtahir",
        "cleanup": "Move yt_dlp_download behind integrations/transcription or a new media provider.",
        "issue": "Clip-Insights/backend#69 (R1 follow-up: extract yt_dlp media adapter)",
        "expires": date(2027, 3, 31),
    },
}
TEST_FILE_PATTERNS = ("tests.py", "test_*.py", "*_test.py")
EXCLUDED_NESTED_DIRS = frozenset({"migrations", "__pycache__"})
_DEP_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+")


def _dependency_name(requirement: str) -> str:
    match = _DEP_NAME_RE.match(requirement.strip())
    if not match:
        raise ValueError(f"Could not parse dependency name from {requirement!r}")
    return match.group(0).lower().replace("_", "-")


def unclassified_dependencies(requirements: list[str]) -> list[str]:
    known = FRAMEWORK_DEPENDENCIES | set(VENDOR_DEPENDENCIES)
    return sorted(name for req in requirements if (name := _dependency_name(req)) not in known)


def is_test_file(relative_path: str) -> bool:
    name = Path(relative_path).name
    return any(fnmatch.fnmatch(name, pattern) for pattern in TEST_FILE_PATTERNS)


def _is_forbidden_integration_import(module: str) -> bool:
    """Outside root integrations/, allow only registry, keys, and *.base protocols."""
    parts = module.split(".")
    if parts[0] != "integrations" or len(parts) == 1:
        return False
    if parts[1] in {"registry", "keys"}:
        return False
    if len(parts) >= 3 and parts[2] == "base":
        return False
    return True


def forbidden_imports(source: str) -> list[tuple[int, str, str]]:
    """Return (line, module, kind) for every forbidden vendor or concrete-adapter import."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            modules = [node.module]
        else:
            continue
        for module in modules:
            top = module.split(".")[0]
            if top in VENDOR_SDKS:
                found.append((node.lineno, module, "vendor"))
            elif _is_forbidden_integration_import(module):
                found.append((node.lineno, module, "adapter"))
    return found


def violations(files: dict[str, str], exceptions=None, today: date | None = None) -> list[str]:
    """Apply the rule to {relative path: source}. Test files and root integrations/ are exempt.

    `exceptions` maps (path, module) to a record with an `expires` date. A listed
    import is allowed until it expires; a listed entry that matches nothing is stale.
    """
    exceptions = {} if exceptions is None else exceptions
    today = today or date.today()
    problems = []
    used = set()
    for relative_path, source in sorted(files.items()):
        parts = Path(relative_path).parts
        if (
            is_test_file(relative_path)
            or (parts and parts[0] in {"integrations", "tests"})
            or EXCLUDED_NESTED_DIRS.intersection(parts[:-1])
        ):
            continue
        for line, module, kind in forbidden_imports(source):
            key = (relative_path, module.split(".")[0] if kind == "vendor" else module)
            if key in exceptions:
                used.add(key)
                if exceptions[key]["expires"] < today:
                    problems.append(f"{relative_path}:{line} exception for {key[1]} expired on {exceptions[key]['expires']}")
                continue
            if kind == "adapter":
                problems.append(
                    f"{relative_path}:{line} imports concrete adapter {module}; use integrations.registry or integrations.<kind>.base"
                )
            else:
                problems.append(f"{relative_path}:{line} imports {module}; go through integrations.registry instead")
    problems += [f"stale exception {key}: the import is gone, delete the entry" for key in sorted(set(exceptions) - used)]
    return problems


def discover_production_packages(root: Path = ROOT) -> tuple[str, ...]:
    """Discover top-level Python packages so new Django apps are scanned automatically."""
    packages = []
    for entry in sorted(root.iterdir()):
        if not entry.is_dir() or entry.name.startswith(".") or entry.name in NON_APP_TOP_LEVEL_DIRS:
            continue
        if any(entry.rglob("*.py")):
            packages.append(entry.name)
    return tuple(packages)


def production_sources(root: Path = ROOT) -> dict[str, str]:
    files = {}
    for package in discover_production_packages(root):
        for current, directories, names in os.walk(root / package):
            directories[:] = [d for d in directories if d not in EXCLUDED_NESTED_DIRS]
            for name in names:
                if name.endswith(".py") and not is_test_file(name):
                    full = Path(current, name)
                    files[str(full.relative_to(root))] = full.read_text(encoding="utf-8")
    return files


class VendorImportRuleTests(SimpleTestCase):
    def test_every_pyproject_dependency_is_classified(self):
        data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        deps = data["project"]["dependencies"]
        self.assertEqual(
            unclassified_dependencies(deps),
            [],
            "Classify every new runtime dependency in FRAMEWORK_DEPENDENCIES or VENDOR_DEPENDENCIES.",
        )
        self.assertEqual(unclassified_dependencies([*deps, "stripe>=10.0"]), ["stripe"])

    def test_production_code_has_no_direct_vendor_sdk_imports(self):
        sources = production_sources()
        self.assertGreater(len(sources), 50, "the scan found too few files to be trusted")
        self.assertEqual(violations(sources, KNOWN_EXCEPTIONS), [])

    def test_view_importing_a_vendor_sdk_or_raw_http_client_fails(self):
        for statement in (
            "from google.auth.exceptions import TransportError",
            "import boto3",
            "import yt_dlp as ytdl",
            "from langchain_core.messages import HumanMessage",
            "import requests",
            "import httpx",
        ):
            with self.subTest(statement=statement):
                result = violations({"account/views.py": f"{statement}\n"})
                self.assertEqual(len(result), 1)
                self.assertIn("account/views.py:1", result[0])

    def test_view_importing_a_concrete_integration_adapter_fails(self):
        for statement in (
            "from integrations.oauth.google import GoogleOAuthVerifier",
            "import integrations.storage.s3",
            "from integrations.payment.paddle import PaddlePayment",
        ):
            with self.subTest(statement=statement):
                result = violations({"account/views.py": f"{statement}\n"})
                self.assertEqual(len(result), 1)
                self.assertIn("concrete adapter", result[0])

    def test_nested_integrations_directory_is_not_exempt(self):
        result = violations({"videos/integrations/helper.py": "import boto3\n"})
        self.assertEqual(len(result), 1)
        self.assertIn("videos/integrations/helper.py:1", result[0])

    def test_lazy_import_inside_a_function_fails(self):
        source = "def view(request):\n    from groq import Groq\n    return Groq()\n"
        self.assertEqual(len(violations({"videos/views.py": source})), 1)

    def test_adapter_registry_and_base_imports_pass(self):
        source = (
            "from integrations.registry import get_llm\n"
            "from integrations.oauth.base import OAuthTransportError\n"
            "from integrations.keys import load_api_keys\n"
        )
        self.assertEqual(violations({"videos/services/chat.py": source}), [])

    def test_test_files_and_root_integrations_may_import_vendor_sdks(self):
        source = "from google.auth.exceptions import TransportError\n"
        for relative_path in (
            "account/test_deletion.py", "account/tests.py", "account/oauth_test.py",
            "integrations/oauth/google.py", "account/migrations/0001_initial.py",
        ):
            with self.subTest(path=relative_path):
                self.assertEqual(violations({relative_path: source}), [])

    def test_similar_names_are_not_vendor_imports(self):
        source = "import googleapiclient_stub\nfrom .google import helper\nimport instructors\n"
        self.assertEqual(violations({"core/views.py": source}), [])

    def test_known_exceptions_have_required_adoption_metadata(self):
        for key, record in KNOWN_EXCEPTIONS.items():
            with self.subTest(exception=key):
                for field in ("reason", "owner", "cleanup", "issue"):
                    self.assertTrue(record.get(field), f"Missing {field} on exception {key}")
                self.assertIsInstance(record["expires"], date)

    def test_listed_exception_is_allowed_until_it_expires(self):
        source = "import yt_dlp\n"
        exceptions = {("videos/x.py", "yt_dlp"): {"expires": date(2027, 1, 1)}}
        self.assertEqual(violations({"videos/x.py": source}, exceptions, date(2027, 1, 1)), [])
        expired = violations({"videos/x.py": source}, exceptions, date(2027, 1, 2))
        self.assertEqual(len(expired), 1)
        self.assertIn("expired", expired[0])
        # the exception covers that file and module only: the other file violates, the entry is stale
        self.assertEqual(len(violations({"videos/y.py": source}, exceptions, date(2026, 1, 1))), 2)

    def test_stale_exception_fails(self):
        exceptions = {("videos/x.py", "yt_dlp"): {"expires": date(2099, 1, 1)}}
        result = violations({"videos/x.py": "import os\n"}, exceptions)
        self.assertEqual(len(result), 1)
        self.assertIn("stale", result[0])

    def test_scan_reads_files_from_disk_and_discovers_apps(self):
        packages = discover_production_packages()
        self.assertTrue({"account", "billing", "core", "files", "plans", "sync", "utils", "videos"} <= set(packages))
        self.assertNotIn("integrations", packages)
        sources = production_sources()
        self.assertIn("account/views.py", sources)
        self.assertNotIn("account/test_deletion.py", sources)
        self.assertFalse([p for p in sources if p.startswith("integrations/")])


class PreservedNamesTests(SimpleTestCase):
    def test_app_labels_keep_migration_history(self):
        self.assertEqual(apps.get_app_config("userspace").name, "files")
        self.assertEqual(apps.get_app_config("textutils").name, "videos")

    def test_legacy_url_aliases_resolve_to_the_current_views(self):
        aliases = {
            "/api/textutils/chat/": "/api/videos/chat/",
            "/api/textutils/summary/": "/api/videos/summary/",
            "/api/textutils/tokenlimit/": "/api/videos/tokenlimit/",
            "/api/userspace/files/": "/api/files/files/",
            "/api/userspace/folders/": "/api/files/folders/",
        }
        for legacy, current in aliases.items():
            with self.subTest(path=legacy):
                old, new = resolve(legacy), resolve(current)
                self.assertEqual(old.func, new.func)
                self.assertEqual(old.url_name, new.url_name)


class ProviderNameCheckTests(SimpleTestCase):
    def run_check(self, unset=(), **environment):
        with mock.patch.dict(os.environ, environment):
            for name in unset:
                os.environ.pop(name, None)
            # Fails the test if any client were built.
            with mock.patch.object(registry, "_import_class", side_effect=AssertionError("built a client")):
                return core_checks.check_provider_names(None)

    def test_configured_names_pass(self):
        self.assertEqual(self.run_check(), [])

    def test_every_provider_kind_has_a_selector_and_every_selector_a_kind(self):
        self.assertEqual(set(registry._SELECTORS), set(registry._PROVIDERS))

    def test_unknown_provider_name_is_reported_without_building_a_client(self):
        errors = self.run_check(unset=["PRIVATE_STORAGE_PROVIDER"], LLM_PROVIDER="gpt-nine", STORAGE_PROVIDER="floppy")
        messages = " ".join(error.msg for error in errors)
        self.assertEqual({error.id for error in errors}, {"core.E001"})
        self.assertIn("LLM_PROVIDER='gpt-nine'", messages)
        self.assertIn("STORAGE_PROVIDER='floppy'", messages)
        # private storage falls back to STORAGE_PROVIDER, so it is reported too
        self.assertIn("PRIVATE_STORAGE_PROVIDER='floppy'", messages)

    def test_provider_names_are_case_insensitive_like_the_registry(self):
        self.assertEqual(self.run_check(LLM_PROVIDER="NOOP"), [])

    def test_check_is_registered_with_django(self):
        self.assertIn(core_checks.check_provider_names, checks.registry.registry.get_checks())
        self.assertIn(core_checks.check_throttle_scopes, checks.registry.registry.get_checks(include_deployment_checks=False))


class ScopedView(APIView):
    throttle_scope = "sync_read"

    def get(self, request):
        return Response({})


class UnknownScopeView(APIView):
    throttle_scope = "made_up_scope"

    def get(self, request):
        return Response({})


valid_urlpatterns = [path("scoped/", ScopedView.as_view())]
invalid_urlpatterns = [*valid_urlpatterns, path("unknown/", UnknownScopeView.as_view())]


class ThrottleScopeCheckTests(SimpleTestCase):
    def test_real_routes_declare_only_configured_scopes(self):
        scopes = core_checks.declared_throttle_scopes()
        self.assertTrue({"sync_read", "sync_push", "account_delete"} <= set(scopes))
        self.assertEqual(core_checks.check_throttle_scopes(None), [])

    def check_with(self, patterns):
        with mock.patch.object(core_checks, "get_resolver") as resolver:
            resolver.return_value.url_patterns = patterns
            return core_checks.check_throttle_scopes(None)

    def test_valid_scope_passes(self):
        self.assertEqual(self.check_with(valid_urlpatterns), [])

    def test_unknown_scope_is_reported_with_the_view(self):
        errors = self.check_with(invalid_urlpatterns)
        self.assertEqual([error.id for error in errors], ["core.E002"])
        self.assertIn("made_up_scope", errors[0].msg)
        self.assertIn("UnknownScopeView", errors[0].msg)

    def test_scope_is_found_inside_included_patterns(self):
        self.assertEqual(len(self.check_with([path("api/", include(invalid_urlpatterns))])), 1)

    @override_settings(API_THROTTLE_RATES={})
    def test_missing_rates_setting_reports_each_real_scope(self):
        self.assertTrue(core_checks.check_throttle_scopes(None))

    def test_django_check_runs_both_checks_cleanly(self):
        call_command("check")
