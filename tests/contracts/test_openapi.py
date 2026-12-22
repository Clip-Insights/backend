"""K2: the OpenAPI document, its coverage, and compatibility with supported releases.

1. The tracked document equals a fresh generation (no stale snapshot).
2. Every API operation Django routes is either modeled or explicitly pending.
3. Recorded K1 bodies (contracts/http/v1/, which the K1 tests tie to real
   responses) validate against the schema of every modeled operation, and every
   synthetic `invalid_type` body is rejected.
4. The schema generated from the code under test has no breaking change against
   each supported release baseline. Baselines and the contracted operation set
   (`modeled` + `aliases` in `coverage.json`) come from the base revision
   (copied in by ./scripts/test-backend), never from the files under test, so a
   change that edits a serializer and the snapshot together still fails while
   unmodeled `pending` stubs are not treated as release contracts.
5. The oasdiff rule set catches a removed required property, a changed type and
   a response field that became nullable, and accepts an additive field.
"""
import copy
import hashlib
import json
import re
import subprocess
import warnings
from pathlib import Path

import pytest
from django.urls import URLPattern, URLResolver, get_resolver, path, re_path
from openapi_schema_validator import OAS30ReadValidator
from rest_framework.test import APIClient

from core.openapi import SCHEMA_PATH, build_schema, render

ROOT = Path(__file__).resolve().parents[2]
CONTRACTS = ROOT / "contracts"
COVERAGE = CONTRACTS / "openapi" / "v1" / "coverage.json"
RELEASES = CONTRACTS / "openapi" / "releases"
BASE = ROOT / ".contract-base"
K1 = CONTRACTS / "http" / "v1"
OASDIFF = "oasdiff"
HTTP_METHODS = frozenset({"get", "put", "post", "patch", "delete", "options", "head", "trace"})

# Recorded K1 statuses that the schema leaves undocumented on purpose: DRF's
# generic 405 body is the same on every route and no client parses it.
UNDOCUMENTED_STATUSES = {("plans_list", 405), ("billing_catalog", 405)}


@pytest.fixture(scope="module")
def schema():
    return build_schema()


def _operations(schema):
    for path, item in schema["paths"].items():
        for method, operation in item.items():
            if method in {"get", "put", "post", "patch", "delete"}:
                yield f"{method.upper()} {path}", operation


def _coverage():
    return json.loads(COVERAGE.read_text(encoding="utf-8"))


# 1. Snapshot


def test_tracked_document_matches_generated_schema(schema):
    tracked = (ROOT / SCHEMA_PATH).read_text(encoding="utf-8")
    assert tracked == render(schema), (
        f"{SCHEMA_PATH} is stale. Regenerate it with ./scripts/test-backend --export-openapi "
        "and review the diff."
    )


def test_generation_is_deterministic(schema):
    assert render(build_schema()) == render(schema)


# 2. Coverage


def _django_api_operations(patterns=None) -> set[str]:
    """Every (method, path) Django routes under /api/, independent of drf-spectacular.

    A non-DRF view under /api/ would be invisible to drf-spectacular, so it fails here.
    """
    found: set[str] = set()
    unrecognized: list[str] = []

    def walk(patterns, prefix):
        for pattern in patterns:
            if isinstance(pattern, URLResolver):
                walk(pattern.url_patterns, prefix + str(pattern.pattern))
            elif isinstance(pattern, URLPattern):
                route = prefix + str(pattern.pattern)
                # re_path() patterns keep their regex anchors (`^api/...$`).
                if not route.replace("^", "").startswith("api/"):
                    continue
                view = getattr(pattern.callback, "cls", None)
                if view is None:
                    unrecognized.append(route)
                    continue
                path = "/" + re.sub(r"<(?:\w+:)?(\w+)>", r"{\1}", route)
                for method in ("get", "put", "post", "patch", "delete"):
                    if hasattr(view, method):
                        found.add(f"{method.upper()} {path}")

    walk(get_resolver().url_patterns if patterns is None else patterns, "")
    assert unrecognized == [], f"/api/ routes that are not DRF views, so cannot be documented: {unrecognized}"
    return found


def test_schema_documents_every_routed_api_operation(schema):
    documented = {key for key, _ in _operations(schema)}
    routed = _django_api_operations()
    assert routed, "found no /api/ routes; the route walk is broken"
    assert sorted(routed - documented) == [], "routed but missing from the OpenAPI document"
    assert sorted(documented - routed) == [], "documented but not routed"


@pytest.mark.parametrize(
    "pattern",
    [path("api/example/", lambda request: None), re_path(r"^api/example/$", lambda request: None)],
    ids=["path", "re_path"],
)
def test_route_walk_rejects_non_drf_api_views(pattern):
    with pytest.raises(AssertionError, match="not DRF views"):
        _django_api_operations([pattern])


def test_every_operation_is_modeled_or_explicitly_pending(schema):
    coverage = _coverage()
    modeled = set(coverage["modeled"])
    pending = set(coverage["pending"])
    aliases = coverage["aliases"]
    alias_keys = set(aliases)
    documented = {key for key, _ in _operations(schema)}
    assert sorted(modeled & pending) == [], "an operation cannot be both modeled and pending"
    assert sorted(modeled & alias_keys) == [], "an operation cannot be both modeled and an alias"
    assert sorted(pending & alias_keys) == [], "an operation cannot be both pending and an alias"
    assert sorted(documented - modeled - pending - alias_keys) == [], (
        "new operation: model it, map it in `aliases`, or add it to `pending` in coverage.json with a reason"
    )
    assert sorted((modeled | pending | alias_keys) - documented) == [], "coverage.json lists an unknown operation"
    bad_targets = {alias: target for alias, target in aliases.items() if target not in modeled}
    assert bad_targets == {}, f"alias targets must be modeled operations: {bad_targets}"
    assert all(reason.strip() for reason in coverage["pending"].values())


def test_alias_operations_match_their_canonical_schemas(schema):
    operations = dict(_operations(schema))
    aliases = _coverage()["aliases"]
    assert aliases, "expected at least one legacy alias in coverage.json"
    for alias, canonical in sorted(aliases.items()):
        assert operations[alias]["responses"] == operations[canonical]["responses"], (
            f"{alias} responses differ from canonical {canonical}"
        )
        assert operations[alias].get("requestBody") == operations[canonical].get("requestBody"), (
            f"{alias} requestBody differs from canonical {canonical}"
        )


def test_modeled_operations_document_every_response_body(schema):
    operations = dict(_operations(schema))
    for key in _coverage()["modeled"]:
        for status, response in operations[key]["responses"].items():
            if status == "204":
                assert "content" not in response, f"{key} documents a body for 204"
                continue
            content = response.get("content", {}).get("application/json", {})
            assert content.get("schema"), f"{key} {status} has no response schema"


def test_k1_legacy_aliases_stay_documented(schema):
    documented = {key for key, _ in _operations(schema)}
    for operation in _k1_operations():
        for alias in operation["routes"]["legacy_aliases"]:
            assert f"{operation['method']} {alias}" in documented, (
                f"{operation['id']}: legacy route {alias} is gone; installed clients still call it"
            )


# 3. Recorded bodies against the schema


def _k1_operations():
    for path in sorted(K1.glob("*.json")):
        if path.name != "manifest.json":
            yield from json.loads(path.read_text(encoding="utf-8"))["operations"]


def _samples(operation):
    """(label, status, body) for every recorded body the server can produce."""
    for section in ("success", "null", "extra_field"):
        sample = operation.get(section)
        if sample and "body" in sample:
            yield section, sample["status"], sample["body"]
    for group in ("error", "variants"):
        for name, sample in (operation.get(group) or {}).items():
            if "body" in sample:
                yield f"{group}.{name}", sample["status"], sample["body"]


def _validator(schema, operation_key, status):
    operation = dict(_operations(schema))[operation_key]
    response = operation["responses"].get(str(status))
    if response is None:
        return None
    body_schema = response["content"]["application/json"]["schema"]
    document = {**body_schema, "components": schema["components"]}
    # Read validator: response bodies must carry their required readOnly fields too.
    return OAS30ReadValidator(document, format_checker=OAS30ReadValidator.FORMAT_CHECKER)


def _modeled_k1():
    by_id = {operation["id"]: operation for operation in _k1_operations()}
    for key, k1_id in sorted(_coverage()["modeled"].items()):
        yield key, by_id[k1_id]


def test_modeled_operations_match_their_k1_routes():
    for key, operation in _modeled_k1():
        routes = operation["routes"]
        expected_path = (
            re.sub(r"<(?:\w+:)?(\w+)>", r"{\1}", routes["route_template"])
            if "route_template" in routes
            else routes["canonical"]
        )
        assert key == f"{operation['method']} {expected_path}"


def test_recorded_bodies_validate_against_the_schema(schema):
    checked = 0
    for key, operation in _modeled_k1():
        for label, status, body in _samples(operation):
            if status == 204:
                assert body is None and "204" in dict(_operations(schema))[key]["responses"], f"{key} {label}"
                continue
            validator = _validator(schema, key, status)
            if validator is None:
                assert (operation["id"], status) in UNDOCUMENTED_STATUSES, (
                    f"{operation['id']} {label}: status {status} is not documented"
                )
                continue
            errors = [error.message for error in validator.iter_errors(body)]
            assert errors == [], f"{operation['id']} {label} ({status}): {errors}"
            checked += 1
    assert checked >= 251, f"only {checked} recorded bodies were checked"


def test_every_invalid_type_sample_is_rejected(schema):
    checked = 0
    for key, operation in _modeled_k1():
        for name, sample in operation.get("invalid_type", {}).items():
            validator = _validator(schema, key, sample["status"])
            assert validator is not None, f"{operation['id']} {name}: undocumented status"
            assert not validator.is_valid(sample["body"]), (
                f"{operation['id']} invalid_type.{name} passed the schema: {sample['violations']}"
            )
            checked += 1
    assert checked >= 114, f"only {checked} invalid samples were checked"


def _key_paths(body, prefix=()):
    """Paths to every object key in a body, descending into the first list item."""
    if isinstance(body, dict):
        for key, value in body.items():
            yield (*prefix, key)
            yield from _key_paths(value, (*prefix, key))
    elif isinstance(body, list) and body:
        yield from _key_paths(body[0], (*prefix, 0))


def _without(body, path):
    trimmed = copy.deepcopy(body)
    parent = trimmed
    for step in path[:-1]:
        parent = parent[step]
    del parent[path[-1]]
    return trimmed


def test_every_key_the_server_sends_is_required(schema):
    """Removing any key from a recorded success body must break the schema: the views
    always emit every documented field, so none may be optional unless the operation
    says so in `optional_success_keys`."""
    checked = 0
    for key, operation in _modeled_k1():
        success = operation["success"]
        if success["status"] == 204:
            continue
        validator = _validator(schema, key, success["status"])
        optional = set(operation.get("optional_success_keys", []))
        for path in _key_paths(success["body"]):
            name = ".".join(map(str, path))
            assert validator.is_valid(_without(success["body"], path)) == (name in optional), (
                f"{operation['id']}: `{name}` is {'required' if name in optional else 'optional'} in the schema"
            )
            checked += 1
    assert checked >= 238, f"only {checked} keys were checked"


def _login_validator(schema, status):
    return _validator(schema, "POST /api/account/login/", status)


def test_real_login_error_shapes_match_the_schema(schema):
    """Errors raised before or around the view, which K1 does not record."""
    client = APIClient()
    url = "/api/account/login/"
    malformed = client.post(url, data="{", content_type="application/json")
    bad_token = client.post(
        url,
        {"email": "contract.user@example.test", "password": "x"},
        format="json",
        HTTP_AUTHORIZATION="Bearer not-a-token",
    )
    profile = APIClient().get("/api/account/profile/", HTTP_AUTHORIZATION="Bearer not-a-token")
    cases = [
        ("malformed JSON", malformed, 400, _login_validator(schema, 400)),
        ("rejected bearer token", bad_token, 401, _login_validator(schema, 401)),
        ("profile with a rejected token", profile, 401, _validator(schema, "GET /api/account/profile/", 401)),
    ]
    for name, response, status, validator in cases:
        assert response.status_code == status, (name, response.status_code, response.content)
        body = json.loads(response.content)
        errors = [error.message for error in validator.iter_errors(body)]
        assert errors == [], f"{name}: {body} -> {errors}"


@pytest.mark.parametrize(
    "body",
    [{"errors": {}}, {"errors": {"non_field_errors": []}}, {"errors": {"email": ["Enter a valid email address."]}}],
)
def test_login_refusal_must_carry_a_non_field_message(schema, body):
    assert not _login_validator(schema, 403).is_valid(body)


# 4. Compatibility with supported releases


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def breaking_changes(baseline: Path, candidate: Path) -> subprocess.CompletedProcess:
    """oasdiff's breaking-change check; a non-zero exit means at least one error-level change."""
    return subprocess.run(
        [OASDIFF, "breaking", str(baseline), str(candidate), "--fail-on", "ERR", "--format", "text"],
        capture_output=True,
        text=True,
        timeout=120,
    )


def _contracted_keys(coverage: dict) -> set[str]:
    return set(coverage["modeled"]) | set(coverage.get("aliases", {}))


def _contract_view(document: dict, keys: set[str]) -> dict:
    """Return a deep copy of `document` keeping only operations in `keys`.

    Non-method path-item keys (such as `parameters`) are kept only when at least
    one operation remains on that path; paths left without operations are dropped.
    `components` and all other top-level sections stay untouched.
    """
    filtered = copy.deepcopy(document)
    kept_paths = {}
    for route, item in filtered.get("paths", {}).items():
        kept_methods = {
            method
            for method in item
            if method in HTTP_METHODS and f"{method.upper()} {route}" in keys
        }
        if not kept_methods:
            continue
        kept_paths[route] = {
            key: value
            for key, value in item.items()
            if key not in HTTP_METHODS or key in kept_methods
        }
    filtered["paths"] = kept_paths
    return filtered


def _check_release(
    baseline_doc: dict,
    keys: set[str],
    candidate_path: Path,
    tmp_path: Path,
) -> subprocess.CompletedProcess:
    filtered_baseline = tmp_path / "contract-baseline.json"
    filtered_baseline.write_text(render(_contract_view(baseline_doc, keys)), encoding="utf-8")
    return breaking_changes(filtered_baseline, candidate_path)


def _release_source() -> tuple[Path, str]:
    revision = BASE / "REVISION"
    assert revision.is_file(), (
        "No base revision for the API compatibility check. Run `git fetch origin main` "
        "(the base is the merge base with origin/main) or set CLIP_CONTRACT_BASE."
    )
    sha = revision.read_text().strip()
    if (BASE / "contracts" / "openapi").is_dir():
        return BASE / "contracts" / "openapi" / "releases", f"base revision {sha[:12]}"
    # Only the change that introduces contracts/openapi/ has no baselines to inherit.
    warnings.warn(f"Base {sha[:12]} predates contracts/openapi/; checking this change's own baselines.")
    return RELEASES, "this change (bootstrap)"


def _release_operations(release: dict, own_releases: list[dict]) -> set[str]:
    """The operations a release promises: those modeled or aliased when it was cut.

    Each manifest entry lists them in `operations`. The list belongs to the release,
    not to whichever revision is the base: an operation modeled later was a generated
    stub in that baseline and is no contract of it. A base manifest written before
    entries carried `operations` may borrow the list from this change's entry for the
    same baseline (same id and digest), once; after that change merges, the base has
    its own list and this change's copy is ignored.
    """
    if "operations" in release:
        return set(release["operations"])
    own = next(
        (entry for entry in own_releases if entry["id"] == release["id"] and entry["sha256"] == release["sha256"]),
        None,
    )
    assert own is not None and own.get("operations"), (
        f"release {release['id']}: the base manifest lists no `operations` and this change "
        "has no entry with the same id and digest that does"
    )
    warnings.warn(f"release {release['id']}: base manifest has no `operations`; using this change's list.")
    return set(own["operations"])


def test_candidate_is_compatible_with_every_supported_release(schema, tmp_path):
    releases_dir, source = _release_source()
    manifest = releases_dir / "manifest.json"
    assert manifest.is_file(), f"{source} has contracts/openapi/ but no releases/manifest.json"
    releases = json.loads(manifest.read_text(encoding="utf-8"))["releases"]
    assert releases, f"{source} lists no supported releases"
    own_releases = json.loads((RELEASES / "manifest.json").read_text(encoding="utf-8"))["releases"]

    candidate = tmp_path / "candidate.json"
    candidate.write_text(render(schema), encoding="utf-8")
    failures = []
    for release in releases:
        baseline = releases_dir / release["schema"]
        assert baseline.is_file(), f"release {release['id']}: baseline {release['schema']} is missing"
        assert _sha256(baseline) == release["sha256"], f"release {release['id']}: baseline digest mismatch"
        baseline_doc = json.loads(baseline.read_text(encoding="utf-8"))
        operations = _release_operations(release, own_releases)
        result = _check_release(baseline_doc, operations, candidate, tmp_path)
        if result.returncode != 0:
            failures.append(f"release {release['id']} ({source}):\n{result.stdout}{result.stderr}")
    assert failures == [], "\n\n".join(failures)


def test_release_operations_belong_to_the_release():
    base = {"id": "r1", "sha256": "abc", "operations": ["GET /api/a/"]}
    assert _release_operations(base, [{"id": "r1", "sha256": "abc", "operations": ["GET /api/b/"]}]) == {
        "GET /api/a/"
    }, "a base entry's own list wins over this change's"
    legacy = {"id": "r1", "sha256": "abc"}
    with pytest.warns(UserWarning, match="base manifest has no `operations`"):
        assert _release_operations(legacy, [{"id": "r1", "sha256": "abc", "operations": ["GET /api/b/"]}]) == {
            "GET /api/b/"
        }
    for own in ([], [{"id": "r1", "sha256": "other", "operations": ["GET /api/b/"]}], [{"id": "r1", "sha256": "abc"}]):
        with pytest.raises(AssertionError, match="lists no `operations`"):
            _release_operations(legacy, own)


def test_operations_modeled_after_a_release_are_not_its_contracts(schema, tmp_path):
    """A release cut while an operation was pending holds a generated stub for it. Modeling
    the operation later changes that stub; the release must not treat it as a promise."""
    modeled = sorted(_coverage()["modeled"])
    later, earlier = modeled[-1], set(modeled[:-1])
    baseline = _replace_first_2xx(schema, later)  # the release's stub differs from today's model
    candidate = tmp_path / "candidate.json"
    candidate.write_text(render(schema), encoding="utf-8")
    assert _check_release(baseline, earlier, candidate, tmp_path).returncode == 0
    promised = _check_release(baseline, earlier | {later}, candidate, tmp_path)
    assert "error\t[response-success-status-removed]" in promised.stdout, promised.stdout


def test_release_manifest_in_this_change_is_consistent():
    """Baselines a change adds must be well-formed; they take effect once merged."""
    releases = json.loads((RELEASES / "manifest.json").read_text(encoding="utf-8"))["releases"]
    # Once merged, this manifest becomes the base of every later change; an empty one
    # would fail them all, including a change that restores it.
    assert releases, "releases/manifest.json must list at least one supported release"
    assert len({release["id"] for release in releases}) == len(releases)
    coverage = _coverage()
    contracted = _contracted_keys(coverage)
    for release in releases:
        assert _sha256(RELEASES / release["schema"]) == release["sha256"], release["id"]
        # Cut a release with the operations modeled or aliased at that moment.
        operations = release.get("operations")
        assert operations, f"release {release['id']}: list the operations it promises in `operations`"
        assert operations == sorted(set(operations)), f"release {release['id']}: `operations` must be sorted and unique"
        baseline = dict(_operations(json.loads((RELEASES / release["schema"]).read_text(encoding="utf-8"))))
        assert sorted(set(operations) - set(baseline)) == [], f"release {release['id']}: unknown operations"
        assert sorted(set(operations) - contracted) == [], (
            f"release {release['id']}: promises operations that are not modeled or aliased"
        )


# 5. The rule set itself


def _component(document, name):
    return document["components"]["schemas"][name]


def _mutations():
    def remove_required_property(document):
        counter = _component(document, "UsageCounter")
        del counter["properties"]["remaining"]
        counter["required"].remove("remaining")

    def wrong_primitive(document):
        _component(document, "UsageCounter")["properties"]["used"] = {"type": "string"}

    def became_nullable(document):
        _component(document, "Plan")["properties"]["slug"]["nullable"] = True

    # name -> (mutation, the oasdiff rule that must report it)
    return {
        "removed required property": (remove_required_property, "response-required-property-removed"),
        "wrong primitive": (wrong_primitive, "response-property-type-changed"),
        "changed nullability": (became_nullable, "response-property-became-nullable"),
    }


@pytest.mark.parametrize("name", sorted(_mutations()))
def test_breaking_mutations_fail_even_with_an_updated_snapshot(schema, tmp_path, name):
    mutate, rule = _mutations()[name]
    mutated = copy.deepcopy(schema)
    mutate(mutated)
    # The change ships the edited serializer and a regenerated snapshot together:
    # the snapshot check is satisfied, so only the release comparison can catch it.
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(render(mutated), encoding="utf-8")
    assert snapshot.read_text(encoding="utf-8") == render(mutated)
    result = _check_release(schema, _contracted_keys(_coverage()), snapshot, tmp_path)
    assert result.returncode != 0, f"oasdiff accepted: {name}\n{result.stdout}"
    assert f"error\t[{rule}]" in result.stdout, result.stdout


def test_additive_response_field_is_compatible(schema, tmp_path):
    extended = copy.deepcopy(schema)
    counter = _component(extended, "UsageCounter")
    counter["properties"]["available"] = {"type": "integer", "minimum": 0}
    counter["required"].append("available")
    candidate = tmp_path / "candidate.json"
    candidate.write_text(render(extended), encoding="utf-8")
    result = _check_release(schema, _contracted_keys(_coverage()), candidate, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "No breaking changes" in result.stdout, result.stdout


def test_contract_view_keeps_only_contracted_operations():
    document = {
        "openapi": "3.0.3",
        "info": {"title": "Test", "version": "1.0.0"},
        "paths": {
            "/api/files/": {
                "parameters": [{"name": "x-trace", "in": "header"}],
                "get": {"responses": {"200": {"description": "ok"}}},
                "delete": {"responses": {"204": {"description": "stub"}}},
            },
            "/api/pending-only/": {
                "parameters": [{"name": "id", "in": "path"}],
                "post": {"responses": {"200": {"description": "stub"}}},
            },
        },
        "components": {
            "schemas": {
                "Item": {"type": "object", "properties": {"id": {"type": "string"}}},
            }
        },
    }
    original = copy.deepcopy(document)

    result = _contract_view(document, {"GET /api/files/"})

    assert document == original, "_contract_view must not mutate its input"
    assert result == {
        "openapi": "3.0.3",
        "info": {"title": "Test", "version": "1.0.0"},
        "paths": {
            "/api/files/": {
                "parameters": [{"name": "x-trace", "in": "header"}],
                "get": {"responses": {"200": {"description": "ok"}}},
            },
        },
        "components": original["components"],
    }


def _replace_first_2xx(document: dict, operation_key: str) -> dict:
    method_name, route = operation_key.split(" ", 1)
    mutated = copy.deepcopy(document)
    responses = mutated["paths"][route][method_name.lower()]["responses"]
    old_status = next(code for code in sorted(responses) if code.startswith("2"))
    new_status = next(code for code in ("201", "200", "202", "204") if code not in responses)
    responses[new_status] = responses.pop(old_status)
    return mutated


def test_pending_operation_stubs_are_not_release_contracts(schema, tmp_path):
    operations = dict(_operations(schema))
    pending_key = next(
        key
        for key in sorted(_coverage()["pending"])
        if any(code.startswith("2") for code in operations[key]["responses"])
    )
    mutated = _replace_first_2xx(schema, pending_key)
    raw_baseline = tmp_path / "raw-baseline.json"
    raw_baseline.write_text(render(schema), encoding="utf-8")
    candidate = tmp_path / "candidate.json"
    candidate.write_text(render(mutated), encoding="utf-8")

    raw_result = breaking_changes(raw_baseline, candidate)
    assert raw_result.returncode != 0, f"expected raw oasdiff to fail on {pending_key}\n{raw_result.stdout}"
    assert "error\t[response-success-status-removed]" in raw_result.stdout, raw_result.stdout

    filtered_result = _check_release(schema, _contracted_keys(_coverage()), candidate, tmp_path)
    assert filtered_result.returncode == 0, filtered_result.stdout + filtered_result.stderr
    assert "No breaking changes" in filtered_result.stdout, filtered_result.stdout


def test_modeled_operation_status_change_fails_release_check(schema, tmp_path):
    mutated = _replace_first_2xx(schema, "GET /api/plans/me/")
    candidate = tmp_path / "candidate.json"
    candidate.write_text(render(mutated), encoding="utf-8")

    result = _check_release(schema, _contracted_keys(_coverage()), candidate, tmp_path)
    assert result.returncode != 0, f"oasdiff accepted 2xx status change on modeled operation\n{result.stdout}"
    assert "error\t[response-success-status-removed]" in result.stdout, result.stdout
