"""Contract tests for the versioned HTTP examples in contracts/http/v1/.

Two layers:

* `HttpContractManifestTests` check the fixture bundle itself (digests, metadata,
  distinct sample sections, route resolution, additive-field tolerance and the
  synthetic invalid-type samples consumers replay in their own parser tests).
* The remaining classes drive the real Django/DRF views with real serializers and
  the in-memory providers from `core.settings_test`, then assert the rendered
  responses equal the recorded samples. Only clocks are pinned (fixed UTC time,
  fixed throttle timer) so timestamps are stable; no service is mocked.

Every identifier and date in the fixtures is synthetic. K2 and K3 consume the
same files; see contracts/http/v1/README.md.
"""
import copy
import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, override_settings
from django.urls import Resolver404, resolve
from rest_framework import status
from rest_framework.test import APIClient, APITestCase
from rest_framework.throttling import SimpleRateThrottle

from account.views import get_tokens_for_user
from billing.models import PaddlePlanMap
from files.models import File, Folder
from integrations.registry import get_private_storage, get_storage
from plans.models import Plan, UsageEvent, UserPlan
from sync.services import FEED_SETTLE, ZERO_UUID, encode_cursor

User = get_user_model()

CONTRACT_DIR = Path(settings.BASE_DIR) / "contracts" / "http" / "v1"
MANIFEST_PATH = CONTRACT_DIR / "manifest.json"
FIXTURE_FILES = (
    "profile.json",
    "email_login.json",
    "public_catalog.json",
    "my_plan_and_quota.json",
    "files_and_sync.json",
    "account.json",
    "billing.json",
    "library_tools.json",
    "token_limit.json",
)
SECTIONS = ("success", "error", "null", "extra_field", "invalid_type")
SINGLE_SAMPLE_SECTIONS = ("success", "null", "extra_field")
# A response without a body has no fields to extend or mistype.
BODY_SECTIONS = {"extra_field", "invalid_type"}
METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}

FIXED_NOW = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
USER_ID = "00000000-0000-4000-8000-0000000000a1"
EMAIL = "contract.user@example.test"
NAME = "Contract User"
PASSWORD = "synthetic-password-1"
NIL_UUID = "00000000-0000-0000-0000-000000000000"
JWT_PLACEHOLDER = "<jwt>"
CURSOR_PLACEHOLDER = "<cursor>"

_fixture_cache: dict[str, dict] = {}


# --------------------------------------------------------------------------- #
# Fixture access
# --------------------------------------------------------------------------- #
def load_fixture(name: str) -> dict:
    if name not in _fixture_cache:
        _fixture_cache[name] = json.loads((CONTRACT_DIR / name).read_text(encoding="utf-8"))
    return _fixture_cache[name]


def operation(name: str, operation_id: str) -> dict:
    for candidate in load_fixture(name)["operations"]:
        if candidate["id"] == operation_id:
            return candidate
    raise KeyError(operation_id)


def has_body(candidate: dict) -> bool:
    return candidate.get("response_kind") != "no_content"


def all_operations():
    for name in FIXTURE_FILES:
        for candidate in load_fixture(name)["operations"]:
            yield name, candidate


def iso(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


# --------------------------------------------------------------------------- #
# Semantic type predicates used by the invalid_type samples
# --------------------------------------------------------------------------- #
def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_integer(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_uuid_string(value) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return str(uuid.UUID(value)) == value.lower()
    except ValueError:
        return False


def _is_iso_datetime(value) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).tzinfo is not None
    except ValueError:
        return False


PREDICATES = {
    "uuid-string": _is_uuid_string,
    "string": lambda v: isinstance(v, str),
    "number": _is_number,
    "non-negative-integer": lambda v: _is_integer(v) and v >= 0,
    "epoch-millis": lambda v: _is_integer(v) and v >= 0,
    "boolean": lambda v: isinstance(v, bool),
    "iso-datetime-string": _is_iso_datetime,
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
}

_MISSING = object()


def type_name(value) -> str:
    if value is _MISSING:
        return "missing"
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    return "object"


def lookup(body, path: str):
    """Value at `a.b[0].c` (an empty path is the root), or _MISSING."""
    node = body
    for chunk in filter(None, path.split(".")):
        name, *indexes = chunk.split("[")
        if name:
            if not isinstance(node, dict) or name not in node:
                return _MISSING
            node = node[name]
        for index in indexes:
            position = int(index.rstrip("]"))
            if not isinstance(node, list) or position >= len(node):
                return _MISSING
            node = node[position]
    return node


def project(body, template):
    """`body` limited to the keys/positions present in `template` (what a tolerant client reads)."""
    if isinstance(template, dict) and isinstance(body, dict):
        return {key: project(body[key], template[key]) for key in template if key in body}
    if isinstance(template, list) and isinstance(body, list):
        return [project(item, template[i]) for i, item in enumerate(body[: len(template)])]
    return body


# --------------------------------------------------------------------------- #
# Bundle integrity and metadata
# --------------------------------------------------------------------------- #
class HttpContractManifestTests(SimpleTestCase):
    def test_manifest_lists_every_json_fixture_with_exact_bytes_and_digest(self):
        manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        self.assertEqual((manifest["contract"], manifest["version"]), ("http", "v1"))
        on_disk = {path.name for path in CONTRACT_DIR.glob("*.json")} - {"manifest.json"}
        self.assertEqual(on_disk, set(manifest["fixtures"]), "every fixture JSON must be registered")
        self.assertEqual(on_disk, set(FIXTURE_FILES))
        for name, entry in manifest["fixtures"].items():
            data = (CONTRACT_DIR / name).read_bytes()
            self.assertEqual(entry["bytes"], len(data), name)
            self.assertEqual(entry["sha256"], hashlib.sha256(data).hexdigest(), name)
            self.assertTrue(entry["description"], name)
            ids = [candidate["id"] for candidate in load_fixture(name)["operations"]]
            self.assertEqual(entry["operations"], ids, name)
        self.assertTrue((CONTRACT_DIR / "README.md").is_file())

    def test_every_operation_declares_required_metadata(self):
        seen: set[str] = set()
        for name, candidate in all_operations():
            where = f"{name}:{candidate.get('id')}"
            self.assertNotIn(candidate["id"], seen, where)
            seen.add(candidate["id"])
            self.assertIn("v1", candidate["supported_versions"], where)
            self.assertIn(candidate["method"], METHODS, where)
            self.assertIsInstance(candidate["required_headers"], dict, where)
            self.assertTrue(candidate["routes"]["canonical"].startswith("/api/"), where)
            self.assertIsInstance(candidate["routes"]["legacy_aliases"], list, where)
            if not has_body(candidate):
                self.assertEqual((candidate["success"]["status"], candidate["success"]["body"]), (204, None), where)
                self.assertEqual(BODY_SECTIONS & set(candidate), set(), where)
            omitted = set() if has_body(candidate) else BODY_SECTIONS
            for section in SECTIONS:
                if section not in omitted:
                    self.assertIn(section, candidate, f"{where} lacks {section}")
            for section in SINGLE_SAMPLE_SECTIONS:
                if section in omitted:
                    continue
                sample = candidate[section]
                self.assertIsInstance(sample["status"], int, f"{where}.{section}")
                self.assertIn("body", sample, f"{where}.{section}")
                self.assertTrue(sample["semantics"], f"{where}.{section} needs expected semantics")
            response_kind = candidate.get("response_kind", "standard")
            if response_kind == "error_envelope":
                self.assertTrue(candidate["id"].endswith("_refusal"), where)
                ref = candidate.get("success_contract_ref")
                self.assertTrue(ref and (Path(settings.BASE_DIR) / ref).is_file(), f"{where} needs success_contract_ref")
            else:
                self.assertIn(response_kind, ("standard", "no_content"), where)
                self.assertTrue(200 <= candidate["success"]["status"] < 300, f"{where}.success must be 2xx")
            self.assertTrue(candidate["error"], f"{where} needs at least one error sample")
            for case, sample in candidate["error"].items():
                if not sample.get("partial_error"):  # a per-item rejection inside a 200 batch
                    self.assertGreaterEqual(sample["status"], 400, f"{where}.error.{case}")
                self.assertTrue(sample["semantics"], f"{where}.error.{case}")
            if has_body(candidate):
                self.assertTrue(candidate["invalid_type"], f"{where} needs at least one invalid_type sample")

    def test_canonical_routes_and_legacy_aliases_resolve(self):
        for name, candidate in all_operations():
            routes = [candidate["routes"]["canonical"], *candidate["routes"]["legacy_aliases"]]
            handlers = set()
            for route in routes:
                try:
                    handlers.add(resolve(route).func)
                except Resolver404:
                    self.fail(f"{name}:{candidate['id']} route {route} does not resolve")
            self.assertEqual(len(handlers), 1, f"{candidate['id']}: aliases must serve the same view")

    def test_success_null_and_extra_field_samples_are_distinct(self):
        for name, candidate in all_operations():
            if not has_body(candidate):
                continue
            bodies = [json.dumps(candidate[section]["body"], sort_keys=True) for section in SINGLE_SAMPLE_SECTIONS]
            # Set only where answering an empty input differently would leak something.
            same = candidate.get("null_matches_success", False)
            self.assertEqual(bodies[0] == bodies[1], same, candidate["id"])
            self.assertEqual(len(set(bodies)), 2 if same else 3, f"{candidate['id']} must keep success, null and extra_field distinct")
            invalid = [json.dumps(sample["body"], sort_keys=True) for sample in candidate["invalid_type"].values()]
            self.assertEqual(len(set(invalid)), len(invalid), candidate["id"])
            self.assertNotIn(json.dumps(candidate["success"]["body"], sort_keys=True), invalid, candidate["id"])

    def test_extra_field_samples_add_fields_a_tolerant_client_ignores(self):
        for name, candidate in all_operations():
            if not has_body(candidate):
                continue
            success, extra = candidate["success"], candidate["extra_field"]
            self.assertEqual(extra["status"], success["status"], candidate["id"])
            self.assertEqual(project(extra["body"], success["body"]), success["body"], candidate["id"])
            self.assertNotEqual(extra["body"], success["body"], candidate["id"])

    def test_invalid_type_samples_violate_their_declared_predicates(self):
        for name, candidate in all_operations():
            success = candidate["success"]["body"]
            for case, sample in candidate.get("invalid_type", {}).items():
                where = f"{candidate['id']}.invalid_type.{case}"
                self.assertTrue(sample["violations"], where)
                for violation in sample["violations"]:
                    predicate = PREDICATES[violation["expected"]]
                    self.assertTrue(predicate(lookup(success, violation["path"])), f"{where}: valid sample must satisfy {violation}")
                    actual = lookup(sample["body"], violation["path"])
                    self.assertFalse(predicate(actual), f"{where}: invalid sample must violate {violation}")
                    self.assertEqual(type_name(actual), violation["actual"], where)


# --------------------------------------------------------------------------- #
# Shared helpers for the real-view tests
# --------------------------------------------------------------------------- #
def make_user(plan: str = Plan.FREE, *, email: str = EMAIL, name: str = NAME, user_id: str = USER_ID,
              active: bool = True, verified: bool | None = None):
    is_verified = active if verified is None else verified
    user = User(id=user_id, email=email, name=name, is_active=active, is_verified=is_verified)
    user.set_password(PASSWORD)
    user.save()
    UserPlan.objects.filter(user=user).update(plan=Plan.objects.get(slug=plan))
    return User.objects.get(pk=user.pk)  # fresh instance: no cached user_plan


def apply_fixture_plans():
    """Give the seeded plans the exact synthetic limits recorded in public_catalog.json."""
    for plan in operation("public_catalog.json", "plans_list")["success"]["body"]["plans"]:
        values = {key: value for key, value in plan.items() if key != "slug"}
        values["monthly_price_usd"] = Decimal(str(values["monthly_price_usd"]))
        Plan.objects.filter(slug=plan["slug"]).update(**values)


def set_event_times(user, kind: str, created_at: list[datetime]):
    """Create usage events for `user`/`kind` at fixed instants (auto_now_add cannot be set directly)."""
    events = UsageEvent.objects.bulk_create(UsageEvent(user=user, kind=kind) for _ in created_at)
    for event, moment in zip(events, created_at):
        UsageEvent.objects.filter(pk=event.pk).update(created_at=moment)


@override_settings(TIME_ZONE="UTC")
class ContractCase(APITestCase):
    """Real views, real serializers, pinned UTC clock; no request is ever mocked."""

    def setUp(self):
        apply_fixture_plans()
        clock = patch("plans.services.now", return_value=FIXED_NOW)
        clock.start()
        self.addCleanup(clock.stop)

    def authed(self, user) -> APIClient:
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def assertSample(self, response, sample: dict, body=None):
        self.assertEqual(response.status_code, sample["status"], response.content)
        self.assertEqual(response.json() if body is None else body, sample["body"])


# --------------------------------------------------------------------------- #
# Profile
# --------------------------------------------------------------------------- #
class ProfileContractTests(ContractCase):
    url = "/api/account/profile/"

    def setUp(self):
        super().setUp()
        self.op = operation("profile.json", "profile_get")
        self.user = make_user()

    def bearer(self, user) -> APIClient:
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {get_tokens_for_user(user)['access']}")
        return client

    def test_profile_with_a_real_jwt_renders_the_uuid_as_a_string(self):
        response = self.bearer(self.user).get(self.url)
        self.assertSample(response, self.op["success"])
        body = response.json()
        self.assertIsInstance(body["id"], str, "the id must stay a string, never a number")
        self.assertEqual(str(uuid.UUID(body["id"])), body["id"])
        self.assertEqual(set(body), {"id", "email", "name"})

    def test_blank_name_is_an_empty_string_never_null(self):
        user = make_user(email="blank@example.test", name="", user_id="00000000-0000-4000-8000-0000000000b2")
        response = self.bearer(user).get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["name"], "")
        self.assertEqual({**self.op["null"]["body"], "id": response.json()["id"], "email": response.json()["email"]},
                         response.json())

    def test_unauthenticated_request_is_401_with_the_wrapped_errors_body(self):
        self.assertSample(APIClient().get(self.url), self.op["error"]["unauthenticated"])

    def test_additive_fields_do_not_change_what_a_tolerant_reader_sees(self):
        response = self.bearer(self.user).get(self.url)
        extra = self.op["extra_field"]["body"]
        self.assertEqual(project(extra, response.json()), response.json())


# --------------------------------------------------------------------------- #
# Email login
# --------------------------------------------------------------------------- #
class EmailLoginContractTests(ContractCase):
    url = "/api/account/login/"

    def setUp(self):
        super().setUp()
        self.op = operation("email_login.json", "email_login")

    def post(self, payload):
        return APIClient().post(self.url, payload, format="json")

    def normalized(self, response) -> dict:
        body = copy.deepcopy(response.json())  # response.json() is cached; do not mutate it
        for key in ("refresh", "access"):
            self.assertEqual(body["token"][key].count("."), 2, "tokens are JWTs")
            body["token"][key] = JWT_PLACEHOLDER
        return body

    def test_verified_user_receives_tokens_that_authenticate_the_profile_view(self):
        user = make_user()
        sample = self.op["success"]
        response = self.post(sample["request"])
        self.assertSample(response, sample, body=self.normalized(response))
        access = response.json()["token"]["access"]
        profile = APIClient()
        profile.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
        self.assertEqual(profile.get("/api/account/profile/").json()["id"], str(user.id))

    @override_settings(ENVIRONMENT="production")
    def test_unverified_user_gets_403_with_the_nested_verification_instruction(self):
        make_user(active=False)
        sample = self.op["error"]["verification_required"]
        response = self.post(sample["request"])
        self.assertSample(response, sample)
        self.assertEqual(response.json()["errors"]["non_field_errors"],
                         ["Please verify your email before logging in."])

    @override_settings(ENVIRONMENT="production")
    def test_active_but_unverified_user_also_gets_403_with_verification_instruction(self):
        make_user(active=True, verified=False)
        sample = self.op["error"]["verification_required"]
        response = self.post(sample["request"])
        self.assertSample(response, sample)

    @override_settings(ENVIRONMENT="production")
    def test_bad_password_and_unknown_email_share_one_distinct_401(self):
        make_user()
        sample = self.op["error"]["invalid_credentials"]
        self.assertSample(self.post(sample["request"]), sample)
        self.assertSample(self.post({"email": "nobody@example.test", "password": PASSWORD}), sample)
        self.assertNotEqual(sample["body"], self.op["error"]["verification_required"]["body"])
        self.assertNotEqual(sample["status"], self.op["error"]["verification_required"]["status"])

    @override_settings(ENVIRONMENT="production")
    def test_wrong_password_on_an_unverified_account_is_401_not_403(self):
        make_user(active=False)
        sample = self.op["error"]["invalid_credentials"]
        self.assertSample(self.post(sample["request"]), sample)

    def test_field_validation_errors_are_keyed_by_field(self):
        sample = self.op["error"]["invalid_email_format"]
        self.assertSample(self.post(sample["request"]), sample)
        null = self.op["null"]
        self.assertSample(self.post(null["request"]), null)


# --------------------------------------------------------------------------- #
# Public plans and billing catalog
# --------------------------------------------------------------------------- #
class PublicPlansContractTests(ContractCase):
    url = "/api/plans/"

    def setUp(self):
        super().setUp()
        self.op = operation("public_catalog.json", "plans_list")

    def test_public_plans_render_prices_limits_and_cloud_sync(self):
        response = APIClient().get(self.url)
        self.assertSample(response, self.op["success"])
        for plan in response.json()["plans"]:
            self.assertIsInstance(plan["monthly_price_usd"], float)
            self.assertIsInstance(plan["cloud_sync"], bool)
            for key, value in plan.items():
                if key.startswith(("daily_", "max_", "transcript_", "storage_")):
                    self.assertTrue(PREDICATES["non-negative-integer"](value), f"{plan['slug']}.{key}")
        self.assertEqual([p["slug"] for p in response.json()["plans"]], ["guest", "free", "pro", "premium"])

    def test_inactive_plans_are_hidden_and_an_empty_catalog_is_a_list(self):
        Plan.objects.update(is_active=False)
        self.assertSample(APIClient().get(self.url), self.op["null"])

    def test_catalog_is_read_only(self):
        sample = self.op["error"]["method_not_allowed"]
        self.assertSample(APIClient().post(self.url, {}, format="json"), sample)

    def test_me_and_public_plan_objects_share_one_shape(self):
        me = self.authed(make_user(Plan.FREE)).get("/api/plans/me/").json()["plan"]
        public = next(p for p in APIClient().get(self.url).json()["plans"] if p["slug"] == "free")
        self.assertEqual(me, public)


class BillingCatalogContractTests(ContractCase):
    url = "/api/billing/catalog/"

    def setUp(self):
        super().setUp()
        self.op = operation("public_catalog.json", "billing_catalog")

    def map_plans(self, rows):
        for row in rows:
            PaddlePlanMap.objects.create(
                plan=Plan.objects.get(slug=row["plan_slug"]),
                paddle_price_id_monthly=row["paddle_price_id_monthly"],
                paddle_price_id_annual=row["paddle_price_id_annual"],
                annual_price_usd=Decimal(str(row["annual_price_usd"])),
            )

    def get_sorted(self):
        response = APIClient().get(self.url)
        body = copy.deepcopy(response.json())
        body["catalog"] = sorted(body["catalog"], key=lambda row: row["plan_slug"])  # view order is unspecified
        return response, body

    def test_catalog_renders_prices_annual_selection_and_paddle_ids(self):
        self.map_plans(self.op["success"]["body"]["catalog"])
        response, body = self.get_sorted()
        self.assertSample(response, self.op["success"], body=body)
        for row in body["catalog"]:
            self.assertIsInstance(row["monthly_price_usd"], float)
            self.assertIsInstance(row["annual_price_usd"], float)
            self.assertEqual(row["annual_price_usd"], row["monthly_price_usd"] * 10, "annual is sold at 10x monthly")
        self.assertNotIn("free", [row["plan_slug"] for row in body["catalog"]])

    def test_without_mappings_the_catalog_is_an_empty_list(self):
        self.assertSample(APIClient().get(self.url), self.op["null"])

    def test_unsynced_price_ids_are_blank_strings_not_null(self):
        sample = self.op["variants"]["unsynced_price_ids"]
        self.map_plans(sample["body"]["catalog"])
        self.assertSample(APIClient().get(self.url), sample)

    def test_inactive_plans_are_left_out(self):
        self.map_plans(self.op["success"]["body"]["catalog"])
        Plan.objects.filter(slug="premium").update(is_active=False)
        self.assertEqual([r["plan_slug"] for r in APIClient().get(self.url).json()["catalog"]], ["pro"])

    def test_catalog_is_read_only(self):
        sample = self.op["error"]["method_not_allowed"]
        self.assertSample(APIClient().delete(self.url), sample)


# --------------------------------------------------------------------------- #
# Signed-in plan, usage counters and quota 429
# --------------------------------------------------------------------------- #
class MyPlanContractTests(ContractCase):
    url = "/api/plans/me/"

    def setUp(self):
        super().setUp()
        self.op = operation("my_plan_and_quota.json", "plans_me")

    def test_summary_and_chat_counters_with_a_reset_timestamp(self):
        user = make_user(Plan.FREE)
        set_event_times(user, UsageEvent.KIND_SUMMARY, [datetime(2026, 1, 15, 10, 0, tzinfo=UTC), datetime(2026, 1, 15, 11, 0, tzinfo=UTC)])
        set_event_times(user, UsageEvent.KIND_CHAT, [datetime(2026, 1, 15, 10, 30, tzinfo=UTC)])
        response = self.authed(user).get(self.url)
        self.assertSample(response, self.op["success"])
        usage = response.json()["usage"]
        self.assertEqual(set(usage), {"summary", "chat"})
        self.assertEqual(iso(usage["summary"]["resets_at"]), datetime(2026, 1, 16, 10, 0, tzinfo=UTC))

    def test_events_older_than_24_hours_are_not_counted(self):
        user = make_user(Plan.FREE)
        set_event_times(user, UsageEvent.KIND_CHAT, [FIXED_NOW - timedelta(hours=24, seconds=1)])
        self.assertSample(self.authed(user).get(self.url), self.op["null"])

    def test_unused_counters_have_a_null_reset(self):
        response = self.authed(make_user(Plan.FREE)).get(self.url)
        self.assertSample(response, self.op["null"])
        for kind in ("summary", "chat"):
            self.assertIsNone(response.json()["usage"][kind]["resets_at"])

    def test_zero_limit_plan_reports_zero_remaining_and_no_reset(self):
        sample = self.op["variants"]["zero_limit"]
        self.assertSample(self.authed(make_user(Plan.GUEST)).get(self.url), sample)

    def test_unauthenticated_request_is_401_without_an_errors_wrapper(self):
        self.assertSample(APIClient().get(self.url), self.op["error"]["unauthenticated"])


class _StubSummaryLLM:
    def __init__(self, summary: str, keypoints: list[str]):
        self._summary = summary
        self._keypoints = keypoints

    def structured(self, prompt, response_model, *, temperature=None):
        return response_model(summary=self._summary, keypoints=list(self._keypoints))


class QuotaContractTests(ContractCase):
    """Summary 200 responses, plan-limit 429 refusals, and throttling 429s."""

    def exhaust(self, user, kind, count, hour=9):
        set_event_times(user, kind, [datetime(2026, 1, 15, hour, 0, tzinfo=UTC)] * count)

    def check_limit(self, op, plan, kind, count, sample):
        user = make_user(plan)
        self.exhaust(user, kind, count)
        client = self.authed(user)
        for route in (op["routes"]["canonical"], *op["routes"]["legacy_aliases"]):
            response = client.post(route, sample["request"], format="json")
            self.assertSample(response, sample)
            self.assertEqual(response.json()["code"], "limit_exceeded")
            self.assertNotIn("Retry-After", response, "a plan limit is not a throttle")
        self.assertEqual(UsageEvent.objects.filter(user=user, kind=kind).count(), count, "a refusal records no usage")

    def test_summary_create_renders_200_on_canonical_and_legacy_routes(self):
        op = operation("my_plan_and_quota.json", "summary_create")
        sample = op["success"]
        user = make_user(Plan.FREE)
        client = self.authed(user)
        llm = _StubSummaryLLM(sample["body"]["summary"], sample["body"]["keypoints"])
        with patch("videos.services.summarize.get_llm", return_value=llm):
            for route in (op["routes"]["canonical"], *op["routes"]["legacy_aliases"]):
                response = client.post(route, sample["request"], format="json")
                self.assertSample(response, sample)
        self.assertEqual(UsageEvent.objects.filter(user=user, kind=UsageEvent.KIND_SUMMARY).count(), 2)

    def test_summary_create_empty_keypoints_and_validation_error(self):
        op = operation("my_plan_and_quota.json", "summary_create")
        client = self.authed(make_user(Plan.FREE))
        null_sample = op["null"]
        llm = _StubSummaryLLM(null_sample["body"]["summary"], null_sample["body"]["keypoints"])
        with patch("videos.services.summarize.get_llm", return_value=llm):
            response = client.post(op["routes"]["canonical"], null_sample["request"], format="json")
            self.assertSample(response, null_sample)
        missing = op["error"]["missing_transcription"]
        self.assertSample(client.post(op["routes"]["canonical"], missing["request"], format="json"), missing)

    def test_daily_chat_limit_on_the_canonical_and_legacy_routes(self):
        op = operation("my_plan_and_quota.json", "chat_limit_refusal")
        self.check_limit(op, Plan.FREE, UsageEvent.KIND_CHAT, 15, op["success"])

    def test_daily_summary_limit_on_the_canonical_and_legacy_routes(self):
        op = operation("my_plan_and_quota.json", "summary_create")
        self.check_limit(op, Plan.FREE, UsageEvent.KIND_SUMMARY, 5, op["error"]["daily_limit_exceeded"])

    def test_premium_has_nothing_to_upgrade_to_so_the_cta_is_wait(self):
        op = operation("my_plan_and_quota.json", "chat_limit_refusal")
        self.check_limit(op, Plan.PREMIUM, UsageEvent.KIND_CHAT, 200, op["variants"]["premium_wait"])

    def test_zero_limit_plan_omits_resets_at_instead_of_sending_null(self):
        client = self.authed(make_user(Plan.GUEST))
        cases = (
            (operation("my_plan_and_quota.json", "chat_limit_refusal"), "null"),
            (operation("my_plan_and_quota.json", "summary_create"), "feature_not_available"),
        )
        for op, key in cases:
            sample = op["null"] if key == "null" else op["error"][key]
            response = client.post(op["routes"]["canonical"], sample["request"], format="json")
            self.assertSample(response, sample)
            self.assertNotIn("resets_at", response.json())

    def test_unauthenticated_requests_never_reach_quota_enforcement(self):
        for op_id in ("chat_limit_refusal", "summary_create"):
            op = operation("my_plan_and_quota.json", op_id)
            sample = op["error"]["unauthenticated"]
            self.assertSample(APIClient().post(op["routes"]["canonical"], sample["request"], format="json"), sample)

    def test_resets_at_matches_the_me_summary_for_the_same_user(self):
        user = make_user(Plan.FREE)
        self.exhaust(user, UsageEvent.KIND_CHAT, 15)
        client = self.authed(user)
        refusal = client.post(
            "/api/videos/chat/",
            operation("my_plan_and_quota.json", "chat_limit_refusal")["success"]["request"],
            format="json",
        ).json()
        me = client.get("/api/plans/me/").json()["usage"]["chat"]
        self.assertEqual(refusal["resets_at"], me["resets_at"])
        self.assertEqual((me["used"], me["limit"], me["remaining"]), (15, 15, 0))

    def test_throttling_has_the_same_envelope_but_a_different_reason_and_cta(self):
        throttle = operation("files_and_sync.json", "sync_status")["error"]["rate_limited"]
        quota = operation("my_plan_and_quota.json", "chat_limit_refusal")["success"]
        self.assertEqual(set(throttle["body"]), set(quota["body"]))
        self.assertEqual(throttle["body"]["code"], quota["body"]["code"])
        self.assertEqual((throttle["body"]["reason"], throttle["body"]["cta"]), ("rate_limited", "wait"))
        self.assertEqual((quota["body"]["reason"], quota["body"]["cta"]), ("daily_chat_limit", "upgrade"))


# --------------------------------------------------------------------------- #
# Files and folders (canonical + legacy routes)
# --------------------------------------------------------------------------- #
class FilesContractTests(ContractCase):
    def setUp(self):
        super().setUp()
        self.files_op = operation("files_and_sync.json", "files_list")
        self.files_upload_op = operation("files_and_sync.json", "files_upload")
        self.files_update_op = operation("files_and_sync.json", "files_update")
        self.files_delete_op = operation("files_and_sync.json", "files_delete")
        self.folders_op = operation("files_and_sync.json", "folders_list")
        self.folders_create_op = operation("files_and_sync.json", "folders_create")
        self.folders_update_op = operation("files_and_sync.json", "folders_update")
        self.folders_delete_op = operation("files_and_sync.json", "folders_delete")
        self.storage = get_storage()
        self.storage.clear()
        self.user = make_user(Plan.FREE)
        self.client = self.authed(self.user)

    def seed_files(self, which):
        for item in which:
            created = File(
                id=item["id"], user_id=USER_ID, name=item["name"], path=item["path"], size=item["size"],
                created_date=iso(item["created_date"]),
            )
            if item["folder_id"] != NIL_UUID:
                created.folder_id = uuid.UUID(item["folder_id"])
            created.save()  # a file without a folder keeps the model default

    def seed_folders(self):
        for item in self.folders_op["success"]["body"]:
            Folder.objects.create(id=item["id"], name=item["name"], user_id=USER_ID)
            Folder.objects.filter(pk=item["id"]).update(created_date=iso(item["created_date"]))

    def get_both(self, op):
        for route in (op["routes"]["canonical"], *op["routes"]["legacy_aliases"]):
            yield route, self.client.get(route)

    def test_files_render_on_the_canonical_and_the_legacy_route(self):
        self.seed_files(self.files_op["success"]["body"]["files"])
        routes = [route for route, _ in self.get_both(self.files_op)]
        self.assertEqual(routes, ["/api/files/files/", "/api/userspace/files/"])
        for route, response in self.get_both(self.files_op):
            self.assertSample(response, self.files_op["success"])
            for item in response.json()["files"]:
                self.assertIsInstance(item["size"], float)
                self.assertTrue(PREDICATES["uuid-string"](item["id"]), route)
                self.assertTrue(PREDICATES["uuid-string"](item["folder_id"]), route)

    def test_unfiled_files_carry_the_nil_uuid_never_null(self):
        self.seed_files(self.files_op["null"]["body"]["files"])
        for route, response in self.get_both(self.files_op):
            self.assertSample(response, self.files_op["null"])
            self.assertEqual(response.json()["files"][0]["folder_id"], NIL_UUID, route)

    def test_empty_library_and_other_users_files(self):
        other = make_user(Plan.FREE, email="other@example.test", user_id="00000000-0000-4000-8000-0000000000b3")
        File.objects.create(user_id=other.id, name="theirs.pdf", path="https://storage.example.test/x", size=1.0)
        for _, response in self.get_both(self.files_op):
            self.assertSample(response, self.files_op["variants"]["empty_library"])

    def test_folders_render_as_a_bare_array_with_aggregates_on_both_routes(self):
        self.seed_folders()
        self.seed_files(self.files_op["success"]["body"]["files"][:1])
        for route, response in self.get_both(self.folders_op):
            body = sorted(response.json(), key=lambda folder: folder["created_date"])  # view order is unspecified
            self.assertSample(response, self.folders_op["success"], body=body)
            self.assertIsInstance(response.json(), list, route)
            self.assertNotIn("user_id", response.json()[0], "user_id is write-only")

    def test_no_folders_is_an_empty_array(self):
        for _, response in self.get_both(self.folders_op):
            self.assertSample(response, self.folders_op["null"])

    def test_unauthenticated_requests_are_401_on_every_route(self):
        for op in (self.files_op, self.folders_op):
            for route in (op["routes"]["canonical"], *op["routes"]["legacy_aliases"]):
                self.assertSample(APIClient().get(route), op["error"]["unauthenticated"])
        for op in (self.files_upload_op, self.folders_create_op):
            for route in (op["routes"]["canonical"], *op["routes"]["legacy_aliases"]):
                self.assertSample(APIClient().post(route, {}, format="json"), op["error"]["unauthenticated"])
        for op in (self.files_update_op, self.folders_update_op):
            for route in (op["routes"]["canonical"], *op["routes"]["legacy_aliases"]):
                self.assertSample(APIClient().patch(route, {}, format="json"), op["error"]["unauthenticated"])
        for op in (self.files_delete_op, self.folders_delete_op):
            for route in (op["routes"]["canonical"], *op["routes"]["legacy_aliases"]):
                self.assertSample(APIClient().delete(route, {}, format="json"), op["error"]["unauthenticated"])

    def _normalize_uploaded_file(self, response) -> dict:
        body = copy.deepcopy(response.json())
        file_data = body["file"]
        self.assertTrue(PREDICATES["uuid-string"](file_data["id"]))
        expected_id = self.files_upload_op["success"]["body"]["file"]["id"]
        file_data["id"] = expected_id
        prefix = f"memory://bucket.com/userspace/{USER_ID}/"
        self.assertTrue(file_data["path"].startswith(prefix) and file_data["path"].endswith(".pdf"))
        key_uuid = file_data["path"][len(prefix) : -len(".pdf")]
        self.assertTrue(PREDICATES["uuid-string"](key_uuid))
        file_data["path"] = f"{prefix}{expected_id}.pdf"
        return body

    def test_files_upload_success_and_validation_errors_on_canonical_and_legacy_routes(self):
        op = self.files_upload_op
        sample = op["success"]
        with patch("files.views.now", return_value=FIXED_NOW):
            for route in (op["routes"]["canonical"], *op["routes"]["legacy_aliases"]):
                File.objects.filter(user_id=USER_ID).delete()
                pdf = SimpleUploadedFile("upload.pdf", b"%PDF-1.4\nabc", content_type="application/pdf")
                response = self.client.post(route, {"file": pdf}, format="multipart")
                self.assertSample(response, sample, body=self._normalize_uploaded_file(response))
        self.assertSample(self.client.post(op["routes"]["canonical"], {}, format="multipart"), op["error"]["missing_file"])
        self.assertSample(self.client.post(op["routes"]["canonical"], {}, format="multipart"), op["null"])
        txt = SimpleUploadedFile("notes.txt", b"hello world!", content_type="text/plain")
        self.assertSample(
            self.client.post(op["routes"]["canonical"], {"file": txt}, format="multipart"),
            op["error"]["non_pdf_file"],
        )

    def test_files_upload_429_max_file_size_and_storage_limit(self):
        op = self.files_upload_op
        oversized = SimpleUploadedFile(
            "too-large.pdf", b"%PDF-1.4\n" + b"0" * (10 * 1024 * 1024), content_type="application/pdf"
        )
        for route in (op["routes"]["canonical"], *op["routes"]["legacy_aliases"]):
            oversized.seek(0)
            response = self.client.post(route, {"file": oversized}, format="multipart")
            self.assertSample(response, op["error"]["max_file_size"])
            self.assertNotIn("resets_at", response.json())

        # Fill the 100 MB free storage quota in DB metadata, then try uploading a small PDF.
        File.objects.create(
            user_id=USER_ID,
            name="full.pdf",
            path=f"memory://bucket.com/userspace/{USER_ID}/full.pdf",
            size=100 * 1024 * 1024,
        )
        small = SimpleUploadedFile("small.pdf", b"%PDF-1.4\nabc", content_type="application/pdf")
        for route in (op["routes"]["canonical"], *op["routes"]["legacy_aliases"]):
            small.seek(0)
            response = self.client.post(route, {"file": small}, format="multipart")
            self.assertSample(response, op["error"]["storage_limit"])
            self.assertNotIn("resets_at", response.json())

    def test_files_update_rename_move_and_errors_on_both_routes(self):
        op = self.files_update_op
        self.seed_folders()
        for route in (op["routes"]["canonical"], *op["routes"]["legacy_aliases"]):
            File.objects.filter(user_id=USER_ID).delete()
            self.seed_files(self.files_op["success"]["body"]["files"][:1])
            self.assertSample(self.client.patch(route, op["success"]["request"], format="json"), op["success"])
            # Reset and verify moving back to unfiled (nil UUID) preserves name.
            File.objects.filter(user_id=USER_ID).delete()
            self.seed_files(self.files_op["success"]["body"]["files"][:1])
            self.assertSample(self.client.patch(route, op["null"]["request"], format="json"), op["null"])
        self.assertSample(
            self.client.patch(op["routes"]["canonical"], op["error"]["missing_file_id"]["request"], format="json"),
            op["error"]["missing_file_id"],
        )
        self.assertSample(
            self.client.patch(op["routes"]["canonical"], op["error"]["not_found"]["request"], format="json"),
            op["error"]["not_found"],
        )

    def test_files_delete_and_errors_on_both_routes(self):
        op = self.files_delete_op
        file_id = op["success"]["request"]["file_id"]
        for route in (op["routes"]["canonical"], *op["routes"]["legacy_aliases"]):
            File.objects.filter(user_id=USER_ID).delete()
            key = f"userspace/{USER_ID}/{file_id}.pdf"
            stored_path = self.storage.upload(key, b"%PDF-1.4\nabc", "application/pdf")
            File.objects.create(id=file_id, user_id=USER_ID, name="lecture-notes.pdf", path=stored_path, size=12.0)
            self.assertSample(self.client.delete(route, op["success"]["request"], format="json"), op["success"])
            self.assertFalse(File.objects.filter(id=file_id).exists())
            self.assertFalse(self.storage.exists(key))
        self.assertSample(
            self.client.delete(op["routes"]["canonical"], op["null"]["request"], format="json"),
            op["null"],
        )
        self.assertSample(
            self.client.delete(op["routes"]["canonical"], op["error"]["not_found"]["request"], format="json"),
            op["error"]["not_found"],
        )

    def test_folders_create_update_delete_on_canonical_and_legacy_routes(self):
        create_op = self.folders_create_op
        for route in (create_op["routes"]["canonical"], *create_op["routes"]["legacy_aliases"]):
            Folder.objects.filter(user_id=USER_ID).delete()
            response = self.client.post(route, create_op["success"]["request"], format="json")
            body = copy.deepcopy(response.json())
            self.assertTrue(PREDICATES["uuid-string"](body["id"]))
            self.assertTrue(PREDICATES["iso-datetime-string"](body["created_date"]))
            self.assertTrue(body["created_date"].endswith("Z"))
            body["id"] = create_op["success"]["body"]["id"]
            body["created_date"] = create_op["success"]["body"]["created_date"]
            self.assertSample(response, create_op["success"], body=body)
        self.assertSample(
            self.client.post(create_op["routes"]["canonical"], create_op["error"]["missing_name"]["request"], format="json"),
            create_op["error"]["missing_name"],
        )
        self.assertSample(
            self.client.post(create_op["routes"]["canonical"], create_op["null"]["request"], format="json"),
            create_op["null"],
        )

        update_op = self.folders_update_op
        for route in (update_op["routes"]["canonical"], *update_op["routes"]["legacy_aliases"]):
            Folder.objects.filter(user_id=USER_ID).delete()
            self.seed_folders()
            self.assertSample(self.client.patch(route, update_op["success"]["request"], format="json"), update_op["success"])
        self.assertSample(
            self.client.patch(update_op["routes"]["canonical"], update_op["null"]["request"], format="json"),
            update_op["null"],
        )
        self.assertSample(
            self.client.patch(update_op["routes"]["canonical"], update_op["error"]["not_found"]["request"], format="json"),
            update_op["error"]["not_found"],
        )

        delete_op = self.folders_delete_op
        folder_id = delete_op["success"]["request"]["folder_id"]
        file_id = self.files_op["success"]["body"]["files"][0]["id"]
        for route in (delete_op["routes"]["canonical"], *delete_op["routes"]["legacy_aliases"]):
            Folder.objects.filter(user_id=USER_ID).delete()
            File.objects.filter(user_id=USER_ID).delete()
            self.seed_folders()
            key = f"userspace/{USER_ID}/{file_id}.pdf"
            stored_path = self.storage.upload(key, b"%PDF-1.4\nabc", "application/pdf")
            File.objects.create(
                id=file_id,
                user_id=USER_ID,
                folder_id=uuid.UUID(folder_id),
                name="lecture-notes.pdf",
                path=stored_path,
                size=12.0,
            )
            self.assertSample(self.client.delete(route, delete_op["success"]["request"], format="json"), delete_op["success"])
            self.assertFalse(Folder.objects.filter(id=folder_id).exists())
            self.assertFalse(self.storage.exists(key))
        self.assertSample(
            self.client.delete(delete_op["routes"]["canonical"], delete_op["null"]["request"], format="json"),
            delete_op["null"],
        )
        self.assertSample(
            self.client.delete(delete_op["routes"]["canonical"], delete_op["error"]["not_found"]["request"], format="json"),
            delete_op["error"]["not_found"],
        )


# --------------------------------------------------------------------------- #
# Cloud sync
# --------------------------------------------------------------------------- #
class SyncContractCase(ContractCase):
    plan = Plan.PRO

    def setUp(self):
        super().setUp()
        clock = patch("sync.services.now", return_value=FIXED_NOW)
        clock.start()
        self.addCleanup(clock.stop)
        self.storage = get_private_storage()
        self.storage.clear()
        self.user = make_user(self.plan)
        self.client = self.authed(self.user)
        self.ops = {item["id"]: item for item in load_fixture("files_and_sync.json")["operations"]}

    def send(self, op_id, sample, client=None):
        op = self.ops[op_id]
        client = client or self.client
        route = op["routes"]["canonical"]
        if op["method"] == "GET":
            return client.get(route, sample.get("request", {}).get("query", {}))
        return client.post(route, sample["request"], format="json")

    def push(self, sample):
        response = self.send("sync_push", sample)
        self.assertEqual(response.status_code, 200, response.content)
        return response

    def upload_and_commit(self):
        op = self.ops["sync_screenshot_upload_url"]
        upload = self.send("sync_screenshot_upload_url", op["success"])
        self.assertSample(upload, op["success"])
        key = f"sync/{USER_ID}/screenshots/{op['success']['request']['client_id']}"
        self.storage.put(key, b"x" * op["success"]["request"]["size_bytes"], "image/jpeg")  # the client's direct PUT
        commit_op = self.ops["sync_screenshot_commit"]
        commit = self.send("sync_screenshot_commit", commit_op["success"])
        self.assertSample(commit, commit_op["success"])


class SyncStatusContractTests(SyncContractCase):
    def test_enabled_status_for_a_paid_plan(self):
        op = self.ops["sync_status"]
        response = self.send("sync_status", op["success"])
        self.assertSample(response, op["success"])
        self.assertIsNone(response.json()["read_only_since"])

    def test_unavailable_status_for_a_free_plan_has_null_retention_fields(self):
        op = self.ops["sync_status"]
        client = self.authed(make_user(Plan.FREE, email="free@example.test", user_id="00000000-0000-4000-8000-0000000000b4"))
        self.assertSample(self.send("sync_status", op["null"], client), op["null"])

    def test_unauthenticated_is_401(self):
        op = self.ops["sync_status"]
        self.assertSample(self.send("sync_status", op["success"], APIClient()), op["error"]["unauthenticated"])

    def test_rate_limited_is_a_wait_cta_throttle_with_retry_after(self):
        op = self.ops["sync_status"]
        sample = op["error"]["rate_limited"]
        rates = {**settings.API_THROTTLE_RATES, "sync_read": sample["throttle_rate"]}
        with (
            override_settings(API_THROTTLE_RATES=rates),
            patch.object(SimpleRateThrottle, "timer", staticmethod(lambda: 1000.0)),
            patch("plans.throttling.now", return_value=FIXED_NOW),
        ):
            self.assertEqual(self.send("sync_status", op["success"]).status_code, 200)
            response = self.send("sync_status", op["success"])
        self.assertSample(response, sample)
        self.assertEqual(response["Retry-After"], sample["response_headers"]["Retry-After"])
        self.assertEqual(response.json()["cta"], "wait")
        self.assertNotEqual(response.json()["reason"], "daily_chat_limit")


class SyncPushContractTests(SyncContractCase):
    def test_note_summary_and_keypoints_are_created_then_resolved_by_last_write_wins(self):
        op = self.ops["sync_push"]
        variants = op["variants"]
        order =["keypoints_created", "note_updated", "conflict_stale", "unchanged_replay", "note_tombstone",
                 "screenshot_tombstone"]
        steps = [op["success"], op["null"], *(variants[name] for name in order)]
        for step in steps:
            self.assertSample(self.push(step), step)

    def test_stale_conflict_returns_the_winning_state_with_http_200(self):
        op = self.ops["sync_push"]
        for step in (op["success"], op["variants"]["note_updated"]):
            self.push(step)
        response = self.push(op["variants"]["conflict_stale"])
        result = response.json()["results"][0]
        self.assertEqual(result["status"], "stale")
        self.assertEqual(result["item"]["text"], "Edited idea")
        self.assertEqual(response.status_code, 200)

    def test_tombstones_keep_no_content(self):
        op = self.ops["sync_push"]
        self.push(op["success"])
        tombstone = self.push(op["variants"]["note_tombstone"]).json()["results"][0]["item"]
        self.assertEqual((tombstone["deleted"], tombstone["text"]), (True, ""))
        shot = self.push(op["variants"]["screenshot_tombstone"]).json()["results"][0]["item"]
        self.assertEqual((shot["deleted"], shot["image_url"]), (True, None))

    def test_per_item_rejection_and_batch_validation_errors(self):
        op = self.ops["sync_push"]
        for case in ("rejected_unknown_type", "empty_batch"):
            sample = op["error"][case]
            self.assertSample(self.send("sync_push", sample), sample)

    def test_unauthenticated_and_plan_gated_pushes(self):
        op = self.ops["sync_push"]
        sample = op["error"]["unauthenticated"]
        self.assertSample(self.send("sync_push", op["success"], APIClient()), sample)
        gated = op["error"]["sync_not_available"]
        free = self.authed(make_user(Plan.FREE, email="free@example.test", user_id="00000000-0000-4000-8000-0000000000b4"))
        response = self.send("sync_push", gated, free)
        self.assertSample(response, gated)
        self.assertNotIn("resets_at", response.json())


class SyncScreenshotContractTests(SyncContractCase):
    def test_pending_upload_then_commit_publishes_a_presigned_image_url(self):
        self.upload_and_commit()

    def test_a_pending_screenshot_has_no_image_url_until_committed(self):
        op = self.ops["sync_screenshot_upload_url"]
        screenshot = self.send("sync_screenshot_upload_url", op["success"]).json()["screenshot"]
        self.assertEqual((screenshot["status"], screenshot["image_url"]), ("pending", None))

    def test_repeating_the_upload_request_after_commit_returns_a_null_upload(self):
        self.upload_and_commit()
        op = self.ops["sync_screenshot_upload_url"]
        self.assertSample(self.send("sync_screenshot_upload_url", op["null"]), op["null"])

    def test_commit_before_the_put_lands_is_a_409_upload_missing(self):
        op = self.ops["sync_screenshot_upload_url"]
        self.send("sync_screenshot_upload_url", op["success"])
        commit = self.ops["sync_screenshot_commit"]
        sample = commit["error"]["upload_missing"]
        self.assertSample(self.send("sync_screenshot_commit", sample), sample)

    def test_commit_without_an_upload_request_is_404(self):
        commit = self.ops["sync_screenshot_commit"]
        sample = commit["error"]["not_found"]
        self.assertSample(self.send("sync_screenshot_commit", sample), sample)

    def test_a_deleted_screenshot_cannot_be_uploaded_again(self):
        self.push(self.ops["sync_push"]["variants"]["screenshot_tombstone"])
        op = self.ops["sync_screenshot_upload_url"]
        sample = op["error"]["screenshot_deleted"]
        request = {**sample["request"], "client_id": self.ops["sync_push"]["variants"]["screenshot_tombstone"]["request"]["items"][0]["client_id"]}
        response = self.client.post(op["routes"]["canonical"], request, format="json")
        self.assertEqual((response.status_code, response.json()), (sample["status"], sample["body"]))

    def test_null_input_and_missing_auth_are_rejected(self):
        for op_id in ("sync_screenshot_commit", "sync_screenshot_upload_url"):
            op = self.ops[op_id]
            unauth = op["error"]["unauthenticated"]
            self.assertSample(self.send(op_id, op["success"], APIClient()), unauth)
        commit = self.ops["sync_screenshot_commit"]
        self.assertSample(self.send("sync_screenshot_commit", commit["null"]), commit["null"])

    def test_plan_gated_upload_is_a_429_without_resets_at(self):
        op = self.ops["sync_screenshot_upload_url"]
        sample = op["error"]["sync_not_available"]
        free = self.authed(make_user(Plan.FREE, email="free@example.test", user_id="00000000-0000-4000-8000-0000000000b4"))
        self.assertSample(self.send("sync_screenshot_upload_url", sample, free), sample)

    def test_screenshot_image_url_returns_fresh_presigned_url_and_404_for_tombstone_or_pending(self):
        op = self.ops["sync_screenshot_image_url"]
        # Pending (uncommitted) screenshot has no live downloadable URL -> 404.
        self.send("sync_screenshot_upload_url", self.ops["sync_screenshot_upload_url"]["success"])
        self.assertSample(self.client.get(op["routes"]["canonical"]), op["null"])

        # After commit, returns exact presigned URL and TTL.
        key = f"sync/{USER_ID}/screenshots/{self.ops['sync_screenshot_upload_url']['success']['request']['client_id']}"
        self.storage.put(key, b"x" * self.ops["sync_screenshot_upload_url"]["success"]["request"]["size_bytes"], "image/jpeg")
        self.send("sync_screenshot_commit", self.ops["sync_screenshot_commit"]["success"])
        self.assertSample(self.client.get(op["routes"]["canonical"]), op["success"])

        # Deleted tombstone -> 404 null sample; unknown id -> 404 not_found.
        self.push(self.ops["sync_push"]["variants"]["screenshot_tombstone"])
        self.assertSample(self.client.get(op["null"]["route"]), op["null"])
        self.assertSample(self.client.get(op["error"]["not_found"]["route"]), op["error"]["not_found"])

        # Auth and plan gate.
        self.assertSample(APIClient().get(op["routes"]["canonical"]), op["error"]["unauthenticated"])
        free = self.authed(make_user(Plan.FREE, email="free@example.test", user_id="00000000-0000-4000-8000-0000000000b4"))
        self.assertSample(free.get(op["routes"]["canonical"]), op["error"]["sync_not_available"])


class SyncPullContractTests(SyncContractCase):
    def seed_feed(self):
        push = self.ops["sync_push"]
        for step in (push["success"], push["null"], push["variants"]["keypoints_created"],
                     push["variants"]["screenshot_tombstone"]):
            self.push(step)
        self.upload_and_commit()

    def pull(self, sample):
        response = self.send("sync_changes", sample)
        self.assertEqual(response.status_code, sample["status"], response.content)
        return response

    def normalized(self, response) -> dict:
        body = copy.deepcopy(response.json())
        self.assertEqual(body["next_cursor"], encode_cursor(FIXED_NOW - FEED_SETTLE, ZERO_UUID),
                         "the cursor lags the clock by the settle window")
        body["next_cursor"] = CURSOR_PLACEHOLDER
        body["items"] = sorted(body["items"], key=lambda item: (item["type"], item["client_id"] or ""))
        return body

    def test_feed_mixes_every_item_variant_including_tombstones_and_committed_screenshots(self):
        sample = self.ops["sync_changes"]["success"]
        self.seed_feed()
        response = self.pull(sample)
        self.assertSample(response, sample, body=self.normalized(response))
        types = {item["type"] for item in response.json()["items"]}
        self.assertEqual(types, {"note", "screenshot", "summary", "keypoints"})
        for item in response.json()["items"]:
            self.assertTrue(PREDICATES["epoch-millis"](item["updated_at"]))

    def test_pending_uploads_never_appear_in_the_feed(self):
        self.send("sync_screenshot_upload_url", self.ops["sync_screenshot_upload_url"]["success"])
        sample = self.ops["sync_changes"]["null"]
        response = self.pull(sample)
        self.assertSample(response, sample, body=self.normalized(response))

    def test_empty_feed(self):
        sample = self.ops["sync_changes"]["null"]
        response = self.pull(sample)
        self.assertSample(response, sample, body=self.normalized(response))

    def test_resuming_from_the_cursor_is_idempotent(self):
        self.seed_feed()
        first = self.pull(self.ops["sync_changes"]["success"]).json()
        again = self.client.get("/api/sync/changes/", {"since": first["next_cursor"]}).json()
        self.assertFalse(again["has_more"])
        by_key = {(item["type"], item["client_id"], item["content_id"]): item for item in first["items"]}
        for item in again["items"]:
            self.assertEqual(item, by_key[(item["type"], item["client_id"], item["content_id"])])

    def test_invalid_cursor_is_a_structured_sync_error(self):
        sample = self.ops["sync_changes"]["error"]["invalid_cursor"]
        self.assertSample(self.pull(sample), sample)

    def test_plan_gate_and_authentication(self):
        op = self.ops["sync_changes"]
        gated = op["error"]["sync_not_available"]
        free = self.authed(make_user(Plan.FREE, email="free@example.test", user_id="00000000-0000-4000-8000-0000000000b4"))
        self.assertSample(self.send("sync_changes", gated, free), gated)
        self.assertSample(self.send("sync_changes", op["success"], APIClient()), op["error"]["unauthenticated"])

    def test_sync_content_returns_only_live_items_and_handles_empty_validation_and_gates(self):
        op = self.ops["sync_content"]
        self.seed_feed()
        response = self.send("sync_content", op["success"])
        body = copy.deepcopy(response.json())
        body["items"] = sorted(body["items"], key=lambda item: (item["type"], item["client_id"] or ""))
        self.assertSample(response, op["success"], body=body)
        self.assertTrue(all(not item["deleted"] for item in body["items"]))

        self.assertSample(self.send("sync_content", op["null"]), op["null"])
        self.assertSample(self.send("sync_content", op["error"]["missing_content_id"]), op["error"]["missing_content_id"])
        self.assertSample(self.send("sync_content", op["success"], APIClient()), op["error"]["unauthenticated"])
        free = self.authed(make_user(Plan.FREE, email="free@example.test", user_id="00000000-0000-4000-8000-0000000000b4"))
        self.assertSample(self.send("sync_content", op["error"]["sync_not_available"], free), op["error"]["sync_not_available"])
