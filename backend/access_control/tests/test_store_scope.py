"""A store-bound account is capped at its stores: everything not opened is refused."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
from pathlib import Path
from unittest.mock import patch

from django.db import connection
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import URLPattern, URLResolver, get_resolver

from access_control.models import AccessControlDataRevision, AppUser, PermissionAuditEvent, StaffProfile
from access_control.policy import PolicyError, normalize_scope, scope_covers
from access_control.service import resolve_user, user_state
from access_control.store_scope import StoreScopeError, registered_stores, resolve_principal_stores, resolve_store
from sales.auth import PrincipalEnvelopeError, verify_principal
from sales.tests.factories import TEST_SECRET


STAFF_SECRET = "django-staff-entry-test-secret-at-least-32-bytes"
ADMIN = "dengweizhang321@gmail.com"
STAFF = "clerk@example.test"
USERS = "/api/access-control/users"
STORE_A = "jd-maidehao-operator1"
STORE_B = "jd-chudian-weizhang"
EXPECTED = json.loads((Path(__file__).resolve().parents[3] / "tests/fixtures/store-scope.json").read_text(encoding="utf-8"))
SECRETS = {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET, "TERUISI_DJANGO_STAFF_SECRET": STAFF_SECRET}
NO_DIMENSIONS = {"warehouses": [], "channels": [], "platforms": []}
# What the permission settings page sends; tests/access-form.test.ts builds the same payloads.
PAGE = json.loads((Path(__file__).resolve().parents[3] / "tests/fixtures/access-form-payloads.json").read_text(encoding="utf-8"))


def bound(*stores):
    return {**NO_DIMENSIONS, "stores": list(stores)}


def headers(path, *, method="GET", body=b"", secret=TEST_SECRET, key=None, request_id="store-test-1",
            email=STAFF, role="viewer", scope=None, **claims):
    principal = {"email": email, "displayName": "测试", "role": role, "scope": scope, **claims}
    encoded = base64.urlsafe_b64encode(json.dumps(principal, ensure_ascii=False).encode()).decode().rstrip("=")
    path_only, _, query = path.partition("?")
    stamp = str(int(time.time()))
    digest = hashlib.sha256(body).hexdigest()
    canonical = "\n".join(["v1", stamp, request_id, method, path_only, query, digest, encoded])
    result = {
        "X-Teruisi-Principal": encoded, "X-Teruisi-Timestamp": stamp, "X-Teruisi-Request-Id": request_id,
        "X-Teruisi-Content-SHA256": digest,
        "X-Teruisi-Signature": "v1=" + hmac.new(secret.encode(), canonical.encode(), hashlib.sha256).hexdigest(),
    }
    if key is not None:
        result["X-Teruisi-Key"] = key
    return result


class StoreMappingTests(SimpleTestCase):
    def test_every_enabled_store_maps_to_the_expected_names(self):
        enabled = sorted(key for key, row in registered_stores().items() if row["enabled"])
        self.assertEqual(enabled, sorted(row[0] for row in EXPECTED["stores"]))
        for key, platform, shop, channel in EXPECTED["stores"]:
            store = resolve_store(key)
            self.assertEqual((store.platform, store.netshop_shop_name, store.sales_channel), (platform, shop, channel))

    def test_unknown_and_disabled_numbers_are_errors(self):
        for key in ["jd-unknown", "京东", "", None, "jd-maidehao-operator1 ", "JD-MAIDEHAO-OPERATOR1", *EXPECTED["disabled"]]:
            with self.subTest(key=key), self.assertRaises(StoreScopeError):
                resolve_store(key)

    def test_disabled_store_drops_out_but_nothing_left_is_an_error(self):
        disabled = EXPECTED["disabled"][0]
        self.assertEqual([item.store_key for item in resolve_principal_stores([STORE_A, disabled])], [STORE_A])
        for keys in ([disabled], [], [STORE_A, "jd-unknown"]):
            with self.subTest(keys=keys), self.assertRaises(StoreScopeError):
                resolve_principal_stores(keys)


class StoreScopePolicyTests(SimpleTestCase):
    def test_only_the_three_shapes_are_accepted(self):
        self.assertIsNone(normalize_scope(None))
        self.assertEqual(normalize_scope(bound(STORE_B, STORE_A, STORE_B)), bound(STORE_B, STORE_A))
        for value in [bound(), {**bound(STORE_A), "platforms": ["京东"]}, {"stores": [STORE_A]}, bound("京东 店")]:
            with self.subTest(value=value), self.assertRaises(PolicyError):
                normalize_scope(value)

    def test_coverage_never_crosses_between_store_and_older_scopes(self):
        legacy = {**NO_DIMENSIONS, "platforms": ["京东"]}
        self.assertTrue(scope_covers(bound(STORE_A, STORE_B), bound(STORE_A)))
        for current, snapshot in [(bound(STORE_A), bound(STORE_B)), (legacy, bound(STORE_A)),
                                  (bound(STORE_A), NO_DIMENSIONS), (bound(STORE_A), None)]:
            self.assertFalse(scope_covers(current, snapshot))


@patch.dict("os.environ", SECRETS)
class VerifyPrincipalTests(SimpleTestCase):
    def verify(self, store_page="store-panorama", **kwargs):
        kwargs.setdefault("scope", bound(STORE_A))
        kwargs.setdefault("pages", ["store-panorama"])
        request = RequestFactory().get("/api/netshop/x", headers=headers("/api/netshop/x", **kwargs))
        return verify_principal(request, store_page=store_page)

    def refused(self, status=403, **kwargs):
        with self.assertRaises(PrincipalEnvelopeError) as caught:
            self.verify(**kwargs)
        self.assertEqual(caught.exception.status, status, str(caught.exception))

    def test_granted_page_opens_with_main_and_staff_keys(self):
        for extra in ({}, {"secret": STAFF_SECRET, "key": "staff"}):
            principal = self.verify(**extra)
            self.assertEqual(principal.store_keys, (STORE_A,))
            self.assertFalse(principal.can_view_cost)

    def test_store_account_is_refused_unless_endpoint_and_grant_both_match(self):
        self.refused(store_page=None)
        self.refused(store_page="cs-manager")
        self.refused(pages=[])
        self.refused(pages="store-panorama")
        self.refused(scope=bound("jd-unknown"))
        self.refused(scope=bound(EXPECTED["disabled"][0]))
        self.refused(role="admin")
        self.refused(scope={**bound(STORE_A), "platforms": ["京东"]})

    def test_missing_grants_mean_none_and_older_accounts_keep_defaults(self):
        request = RequestFactory().get("/x", headers=headers("/x", scope=bound(STORE_A)))
        with self.assertRaises(PrincipalEnvelopeError):
            verify_principal(request, store_page="store-panorama")
        request = RequestFactory().get("/x", headers=headers("/x", role="admin", scope=None, canViewCost=False))
        principal = verify_principal(request)
        self.assertEqual((principal.pages, principal.can_view_cost, principal.store_keys), ((), True, ()))

    def test_staff_key_can_only_speak_for_a_store_viewer(self):
        staff = {"secret": STAFF_SECRET, "key": "staff"}
        self.refused(role="admin", scope=None, **staff)
        self.refused(role="viewer", scope=None, **staff)
        self.refused(scope=NO_DIMENSIONS, **staff)
        self.refused(scope={**NO_DIMENSIONS, "platforms": ["京东"]}, **staff)
        self.refused(role="admin", **staff)
        self.refused(store_page=None, **staff)
        # A staff signature never passes as the main key, nor the other way round.
        self.refused(401, secret=STAFF_SECRET)
        self.refused(401, key="staff")
        self.refused(401, key="main")

    def test_staff_key_is_off_when_weak_or_same_as_the_main_key(self):
        for staff_secret in ("", "short", TEST_SECRET):
            with patch.dict("os.environ", {"TERUISI_DJANGO_STAFF_SECRET": staff_secret}):
                self.refused(503, secret=staff_secret or "x", key="staff")

    def test_5_1b_8_missing_scope_key_is_refused_while_explicit_null_is_unrestricted(self):
        principal_without_scope = {"email": ADMIN, "displayName": "管理员", "role": "admin"}
        encoded = base64.urlsafe_b64encode(
            json.dumps(principal_without_scope, ensure_ascii=False).encode()
        ).decode().rstrip("=")
        stamp = str(int(time.time()))
        digest = hashlib.sha256(b"").hexdigest()
        canonical = "\n".join(["v1", stamp, "missing-scope-1", "GET", "/x", "", digest, encoded])
        sig = "v1=" + hmac.new(TEST_SECRET.encode(), canonical.encode(), hashlib.sha256).hexdigest()
        req = RequestFactory().get("/x", headers={
            "X-Teruisi-Principal": encoded, "X-Teruisi-Timestamp": stamp,
            "X-Teruisi-Request-Id": "missing-scope-1", "X-Teruisi-Content-SHA256": digest,
            "X-Teruisi-Signature": sig,
        })
        with self.assertRaises(PrincipalEnvelopeError) as caught:
            verify_principal(req)
        self.assertEqual(caught.exception.status, 403)
        # Explicit scope=None still passes as unrestricted.
        ok_req = RequestFactory().get("/x", headers=headers("/x", email=ADMIN, role="admin", scope=None))
        self.assertIsNone(verify_principal(ok_req).scope)


@patch.dict("os.environ", SECRETS)
class StoreAccountRecordTests(TestCase):
    def setUp(self):
        AccessControlDataRevision.objects.filter(domain="access-control").update(revision=1, source_digest="a" * 64)
        self.sequence = 0

    def send(self, method, path, payload, *, email=ADMIN, role="admin"):
        self.sequence += 1
        body = json.dumps(payload, ensure_ascii=False).encode()
        return getattr(self.client, method.lower())(
            path, data=body, content_type="application/json",
            headers=headers(path, method=method, body=body, email=email, role=role,
                            request_id=f"store-write-{self.sequence}"),
        )

    def create(self, **changes):
        payload = {"email": STAFF, "displayName": "店员", "role": "viewer", "status": "active",
                   "scope": bound(STORE_A), "reason": "入职", "jobLabel": "店长",
                   "pages": ["cs-manager", "store-panorama"], "canViewCost": True}
        payload.update(changes)
        return self.send("POST", USERS, {key: value for key, value in payload.items() if value is not ...})

    def update(self, version, **changes):
        payload = {"email": STAFF, "displayName": "店员", "role": "viewer", "status": "active",
                   "scope": bound(STORE_A), "expectedVersion": version, "reason": "调整"}
        payload.update(changes)
        return self.send("PUT", USERS, payload)

    def resolved(self):
        response = self.send("POST", "/api/access-control/principal/resolve",
                             {"email": STAFF, "displayName": "店员"}, email=STAFF, role="viewer")
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["user"]

    def test_binding_is_saved_resolved_audited_and_rebinding_applies_at_once(self):
        created = self.create()
        self.assertEqual(created.status_code, 201, created.content)
        user = self.resolved()
        self.assertEqual(user["scope"], bound(STORE_A))
        self.assertEqual((user["jobLabel"], user["pages"], user["canViewCost"]),
                         ("店长", ["store-panorama", "cs-manager"], True))

        rebound = self.update(1, scope=bound(STORE_B), pages=["store-panorama"], canViewCost=False)
        self.assertEqual(rebound.status_code, 200, rebound.content)
        user = self.resolved()
        self.assertEqual((user["scope"], user["pages"], user["canViewCost"], user["jobLabel"], user["version"]),
                         (bound(STORE_B), ["store-panorama"], False, "店长", 2))
        audit = PermissionAuditEvent.objects.filter(target_email=STAFF).order_by("-sequence").first()
        self.assertEqual(audit.before_state["scope"]["stores"], [STORE_A])
        self.assertEqual(audit.after_state["scope"]["stores"], [STORE_B])
        self.assertEqual((audit.before_state["canViewCost"], audit.after_state["canViewCost"]), (True, False))

        only_grants = self.update(2, scope=bound(STORE_B), canViewCost=True)
        self.assertEqual(only_grants.status_code, 200, only_grants.content)
        self.assertEqual(self.update(3, scope=bound(STORE_B), canViewCost=True).status_code, 400)

    def test_stores_and_grants_are_read_together(self):
        self.assertEqual(self.create().status_code, 201)
        account = resolve_user(STAFF)
        self.assertEqual(self.update(1, scope=bound(STORE_B), canViewCost=False).status_code, 200)
        # What was resolved before the rebinding stays one consistent pair.
        state = user_state(account)
        self.assertEqual((state["scope"], state["canViewCost"]), (bound(STORE_A), True))
        with CaptureQueriesContext(connection) as queries:
            state = user_state(resolve_user(STAFF))
        self.assertEqual((state["scope"], state["canViewCost"]), (bound(STORE_B), False))
        grant_reads = [query["sql"] for query in queries if "access_control_staff_profiles" in query["sql"]]
        self.assertEqual(len(grant_reads), 1)
        self.assertIn('FROM "access_control_users"', grant_reads[0])
        with CaptureQueriesContext(connection) as queries:
            resolve_user(ADMIN)
        self.assertNotIn("access_control_staff_profiles", " ".join(query["sql"] for query in queries))

    def test_invalid_bindings_are_rejected_without_writing(self):
        cases = [
            {"scope": bound("jd-unknown")}, {"scope": bound(EXPECTED["disabled"][0])}, {"scope": bound()},
            {"scope": {**bound(STORE_A), "platforms": ["京东"]}}, {"role": "analyst"}, {"role": "admin"},
            {"pages": ["finance"]}, {"canViewCost": "yes"}, {"jobLabel": "总监"},
            {"scope": None}, {"scope": NO_DIMENSIONS},
        ]
        for changes in cases:
            with self.subTest(changes=changes):
                self.assertEqual(self.create(**changes).status_code, 400)
        self.assertFalse(AppUser.objects.filter(email=STAFF).exists())
        self.assertFalse(StaffProfile.objects.exists())

    def test_new_binding_without_grants_opens_nothing(self):
        created = self.create(pages=..., canViewCost=..., jobLabel=...)
        self.assertEqual(created.status_code, 201, created.content)
        self.assertEqual((created.json()["user"]["pages"], created.json()["user"]["canViewCost"]), ([], False))

    def test_page_that_knows_no_stores_keeps_the_binding(self):
        self.assertEqual(self.create().status_code, 201)
        disabled = self.update(1, scope=NO_DIMENSIONS, status="disabled")
        self.assertEqual(disabled.status_code, 200, disabled.content)
        self.assertEqual(disabled.json()["user"]["scope"], bound(STORE_A))
        self.assertEqual(disabled.json()["user"]["pages"], ["store-panorama", "cs-manager"])

    def test_unbinding_clears_grants_and_older_records_keep_their_fields(self):
        self.assertEqual(self.create().status_code, 201)
        unbound = self.update(1, scope=NO_DIMENSIONS, status="disabled", unbindStores=True)
        self.assertEqual(unbound.status_code, 200, unbound.content)
        self.assertNotIn("pages", unbound.json()["user"])
        profile = StaffProfile.objects.get(user_id=STAFF)
        self.assertEqual((profile.pages, profile.can_view_cost, profile.job_label), ([], False, ""))
        self.assertEqual(self.update(2, scope=None).status_code, 200)
        self.assertNotIn("pages", self.resolved())

    def test_page_that_knows_no_stores_cannot_widen_a_store_account(self):
        self.assertEqual(self.create().status_code, 201)
        platform = {**NO_DIMENSIONS, "platforms": ["京东"]}
        for status in ("active", "disabled"):
            for scope in (platform, None):
                with self.subTest(status=status, scope=scope):
                    response = self.update(1, scope=scope, status=status)
                    self.assertEqual(response.status_code, 400, response.content)
                    self.assertIn("解除店铺绑定", str(response.json()))
        self.assertEqual(self.resolved()["scope"], bound(STORE_A))

    def test_only_an_explicit_unbinding_of_a_disabled_account_changes_its_range(self):
        self.assertEqual(self.create().status_code, 201)
        retired = {**NO_DIMENSIONS, "platforms": ["已停用"]}
        for changes in (
            {"scope": retired, "unbindStores": True},  # still enabled
            {"scope": None, "status": "disabled", "unbindStores": True},
            {"scope": bound(STORE_B), "status": "disabled", "unbindStores": True},
            {"scope": retired, "status": "disabled", "unbindStores": "true"},
        ):
            with self.subTest(changes=changes):
                self.assertEqual(self.update(1, **changes).status_code, 400)
        self.assertEqual(AppUser.objects.get(email=STAFF).scope, bound(STORE_A))
        self.assertEqual(self.create(email="other@example.test", unbindStores=False).status_code, 400)
        response = self.update(1, scope=retired, status="disabled", unbindStores=True)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["user"]["scope"], retired)
        self.assertEqual(self.update(2, scope=retired, status="disabled", unbindStores=True).status_code, 400)

    def test_payloads_built_by_the_settings_page_are_accepted(self):
        self.assertEqual(self.send("POST", USERS, PAGE["createNothingChosen"]).status_code, 201)
        self.assertEqual(self.resolved()["scope"], NO_DIMENSIONS)
        self.assertEqual(self.send("POST", USERS, PAGE["createShopManager"]).status_code, 201)
        self.assertEqual(self.update(1).status_code, 200)

        def put(name, version):
            # The page route adds the address from its URL.
            response = self.send("PUT", USERS, {**PAGE[name], "email": STAFF, "expectedVersion": version})
            self.assertEqual(response.status_code, 200, response.content)
            return response.json()["user"]

        saved = put("switchToService", 2)
        self.assertEqual((saved["jobLabel"], saved["canViewCost"], saved["scope"]), ("客服", False, bound(STORE_A)))
        self.assertEqual(put("disable", 3)["status"], "disabled")
        audits = PermissionAuditEvent.objects.filter(target_email=STAFF).count()
        saved = put("unbind", 4)
        self.assertEqual((saved["status"], saved["scope"]), ("disabled", NO_DIMENSIONS))
        self.assertFalse(StaffProfile.objects.filter(user_id=STAFF, can_view_cost=True).exists())
        self.assertEqual(PermissionAuditEvent.objects.filter(target_email=STAFF).count(), audits + 1)

    def test_leaving_scope_out_is_refused_and_only_an_explicit_null_is_unrestricted(self):
        def snapshot():
            return (list(AppUser.objects.order_by("email").values_list("email", "role", "status", "scope", "version")),
                    PermissionAuditEvent.objects.count(), AccessControlDataRevision.objects.get(domain="access-control").revision)

        def assert_refused(method, payload):
            before = snapshot()
            response = self.send(method, USERS, payload)
            self.assertEqual(response.status_code, 400, response.content)
            self.assertIn("scope", str(response.json()))
            self.assertEqual(snapshot(), before)

        limited = {**NO_DIMENSIONS, "platforms": ["京东"]}
        base = {"email": STAFF, "displayName": "店员", "role": "viewer", "status": "active", "reason": "测试"}
        for role in ("viewer", "admin"):
            with self.subTest(way="create", role=role):
                assert_refused("POST", {**base, "role": role})
        self.assertEqual(self.send("POST", USERS, {**base, "scope": limited}).status_code, 201)
        for changes in ({}, {"role": "admin"}, {"displayName": "改名"}):
            with self.subTest(way="update", changes=changes):
                assert_refused("PUT", {**base, **changes, "expectedVersion": 1})

        widened = self.send("PUT", USERS, {**base, "scope": None, "expectedVersion": 1})
        self.assertEqual(widened.status_code, 200, widened.content)
        self.assertIsNone(widened.json()["user"]["scope"])
        created = self.send("POST", USERS, {**base, "email": "second@example.test", "scope": None})
        self.assertEqual(created.status_code, 201, created.content)
        self.assertIsNone(created.json()["user"]["scope"])

    def test_promotion_and_service_jobs_can_never_see_cost(self):
        def snapshot():
            return (list(AppUser.objects.order_by("email").values_list("email", "role", "status", "version")),
                    list(StaffProfile.objects.values_list("user_id", "job_label", "pages", "can_view_cost")),
                    PermissionAuditEvent.objects.count(), AccessControlDataRevision.objects.get(domain="access-control").revision)

        def assert_refused(send):
            before = snapshot()
            response = send()
            self.assertEqual(response.status_code, 400, response.content)
            self.assertIn("推广和客服不能看成本", str(response.json()))
            self.assertEqual(snapshot(), before)

        for index, job in enumerate(("推广", "客服")):
            other = f"job{index}@example.test"
            with self.subTest(job=job, way="create"):
                assert_refused(lambda: self.create(email=other, jobLabel=job, canViewCost=True))
            self.assertEqual(self.create(email=other, jobLabel=job, canViewCost=False).status_code, 201)
            with self.subTest(job=job, way="switch cost on"):
                assert_refused(lambda: self.update(1, email=other, canViewCost=True))
            with self.subTest(job=job, way="both together"):
                assert_refused(lambda: self.update(1, email=other, jobLabel=job, canViewCost=True, pages=[]))
            manager = f"manager{index}@example.test"
            self.assertEqual(self.create(email=manager, jobLabel="店长", canViewCost=True).status_code, 201)
            with self.subTest(job=job, way="change only the job"):
                assert_refused(lambda: self.update(1, email=manager, jobLabel=job))
            self.assertEqual(self.update(1, email=manager, jobLabel=job, canViewCost=False).status_code, 200)

    def test_last_admin_cannot_become_a_store_account(self):
        response = self.send("PUT", USERS, {
            "email": ADMIN, "displayName": "系统管理员", "role": "viewer", "status": "active",
            "scope": bound(STORE_A), "expectedVersion": 1, "reason": "不允许"})
        self.assertEqual(response.status_code, 409, response.content)

    def test_store_account_cannot_manage_permissions(self):
        self.assertEqual(self.create().status_code, 201)
        response = self.client.get(USERS, headers=headers(USERS, scope=bound(STORE_A), pages=["store-panorama"]))
        self.assertEqual(response.status_code, 403, response.content)


def _routes(patterns, prefix=""):
    for pattern in patterns:
        route = prefix + str(pattern.pattern)
        if isinstance(pattern, URLResolver):
            yield from _routes(pattern.url_patterns, route)
        elif isinstance(pattern, URLPattern):
            yield route


def _path(route):
    samples = {"int": "1", "uuid": "00000000-0000-4000-8000-000000000001"}
    route = re.sub(r"\^\(\?P<\w+>.*\)\$$", "x", route)  # catch-all dispatcher
    return "/" + re.sub(r"<(?:(\w+):)?\w+>", lambda match: samples.get(match.group(1), "x"), route)


def _ai_paths():
    """The AI app has one URL pattern; its sub-paths are the literals its dispatcher compares."""
    source = (Path(__file__).resolve().parents[2] / "ai_assistant/views.py").read_text(encoding="utf-8")
    exact = re.findall(r'path == "([a-z0-9/_-]+)"', source)
    prefixes = [value + "x" for value in re.findall(r'path\.startswith\("([a-z0-9/_-]+/)"\)', source)]
    return {"/api/ai/" + value for value in exact + prefixes}


@patch.dict("os.environ", SECRETS)
@override_settings(FINANCE_RAW_WORKBOOK_BYTES_V2_ENABLED=True)
class EveryRouteRefusesStoreAccountsTests(TestCase):
    """Enumerates the URL table, so a route added later is covered without editing this test."""

    # Local health probes: they take no identity and return no business rows.
    PROBES = {"/health/live", "/health/ready", "/health/business-smoke", "/api/market/health/reads"}
    # Machine endpoints with their own credential; pre-auth login/session endpoints verify signature only.
    OWN_CREDENTIAL = {
        "/api/ai/pi/gateway",
        "/api/ai/pi/n8n-admission",
        "/api/access-control/login/start",
        "/api/access-control/login/complete",
        "/api/access-control/session/resolve",
        "/api/access-control/session/revoke",
    }
    # Step 5-3 explicitly opened single-store read-only routes (double-layer storeKey filtered).
    OPENED_53_ROUTES = {
        "/api/netshop/insights-context",
        "/api/netshop/store-panorama",
        "/api/netshop/cs-manager",
        "/api/netshop/product-insights",
        "/api/netshop/product-insights/detail",
        "/api/netshop/products",
        "/api/netshop/product-performance",
        "/api/netshop/promotion-insights",
        "/api/netshop/promotion-insights/detail",
        "/api/netshop/promotion-performance",
        "/api/netshop/promotion-performance/items",
        "/api/netshop/promotion-performance/overview",
        "/api/sales/category-analysis",
        "/api/sales/category-analysis/detail",
        "/api/sales/category-analysis/subdivisions",
        "/api/sales/shop-detail",
        "/api/workflow/operations-records",  # GET only for store-panorama; POST explicitly tested as 403
    }
    # One upload endpoint checks its binary content type before it reads the identity.
    ATTEMPTS = [("GET", "application/json"), *((method, "application/json") for method in ("POST", "PUT", "PATCH", "DELETE")),
                ("POST", "application/octet-stream")]

    def test_no_route_serves_a_store_account(self):
        claims = {"scope": bound(STORE_A), "pages": ["store-panorama", "cs-manager"], "canViewCost": True}
        ai_paths = _ai_paths()
        self.assertGreater(len(ai_paths), 10)
        paths = sorted(
            ({ _path(route) for route in _routes(get_resolver().url_patterns) } | ai_paths)
            - self.PROBES
            - self.OPENED_53_ROUTES
        )
        self.assertGreater(len(paths), 150)
        leaked, unrefused = [], []
        self.client.raise_request_exception = False
        for path in paths:
            statuses = []
            for method, content_type in self.ATTEMPTS:
                for extra in ({}, {"secret": STAFF_SECRET, "key": "staff"}):
                    body = b"" if method == "GET" else b"{}"
                    response = self.client.generic(
                        method, path, body, content_type=content_type,
                        headers=headers(path, method=method, body=body, **claims, **extra),
                    )
                    statuses.append(response.status_code)
            if any(200 <= status < 300 for status in statuses):
                leaked.append(path)
            if 403 not in statuses and path not in self.OWN_CREDENTIAL:
                unrefused.append((path, sorted(set(statuses))))
        self.assertEqual(leaked, [])
        self.assertEqual(unrefused, [])
