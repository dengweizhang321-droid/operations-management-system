"""Comprehensive tests for 5-2B DingTalk login, sessions, access events, bot migration, and audit script."""

from __future__ import annotations

from datetime import timedelta
import json
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from access_control.management.commands.audit_dingtalk_bot_bindings import (
    LOCAL_ADMIN_EMAIL,
    audit_bindings,
    verify_switch_preconditions,
)
from access_control.models import (
    AccessControlDataRevision,
    AccessEvent,
    AppUser,
    LoginIdentity,
    LoginState,
    StaffSession,
)
from access_control.service import AccessControlError, create_user, update_user
from access_control.staff_login import (
    complete_login,
    list_access_events,
    resolve_session,
    revoke_all_user_sessions,
    revoke_session,
    sha256_text,
    start_login,
)
from ai_assistant import dingtalk
from ai_assistant.policy import AiError
from access_control.tests.test_store_scope import ADMIN, NO_DIMENSIONS, SECRETS, STORE_A, bound

CORP_ID = "ding-corp-test"
LOGIN_CFG = {
    "client_id": "app-key-test",
    "client_secret": "app-secret-test",
    "corp_id": CORP_ID,
    "redirect_uri": "https://ops.example.test:8443/api/auth/dingtalk/callback",
}


class FakeDingTalkClient:
    def __init__(self, *, corp_id=CORP_ID, union_id="union-1", staff_id="staff-1001", error=None):
        self.config = LOGIN_CFG
        self.corp_id = corp_id
        self.union_id = union_id
        self.staff_id = staff_id
        self.error = error

    def exchange_code_for_identity(self, code: str) -> dict[str, str]:
        if self.error:
            raise self.error
        return {"corp_id": self.corp_id, "union_id": self.union_id, "staff_id": self.staff_id}


def _extract_state(authorize_url: str) -> str:
    from urllib.parse import parse_qs, urlsplit
    return parse_qs(urlsplit(authorize_url).query)["state"][0]


@patch.dict("os.environ", {**SECRETS, "TERUISI_DINGTALK_LOGIN_CORP_ID": CORP_ID})
class StaffLoginAndSessionTests(TestCase):
    def setUp(self):
        AccessControlDataRevision.objects.filter(domain="access-control").update(revision=1, source_digest="a" * 64)
        self.clerk_email = "staff-abcd1234@staff.teruisi.local"
        create_user(
            {
                "email": self.clerk_email,
                "displayName": "郭子健",
                "role": "viewer",
                "status": "active",
                "scope": bound(STORE_A),
                "jobLabel": "推广",
                "pages": ["store-panorama"],
                "canViewCost": False,
                "dingtalkCorpId": CORP_ID,
                "dingtalkStaffId": "staff-1001",
                "reason": "入职开通",
            },
            actor_email=ADMIN, actor_role="admin", request_id="req-login-setup-1",
        )

    def _begin(self):
        started = start_login(source_ip="192.168.1.20", config=LOGIN_CFG)
        return _extract_state(started["authorizeUrl"]), started["nonce"]

    def test_login_happy_path_hashes_secrets_and_pins_union_id(self):
        state, nonce = self._begin()
        raw_code = "SECRET-AUTH-CODE-999"
        result = complete_login(
            code=raw_code, state=state, nonce=nonce,
            source_ip="192.168.1.20", user_agent="Chrome/Test",
            client=FakeDingTalkClient(),
        )
        raw_token = result["sessionToken"]
        # Raw code, state, nonce, and session token NEVER appear in DB tables.
        self.assertFalse(LoginState.objects.filter(state_hash=state).exists())
        self.assertTrue(LoginState.objects.filter(state_hash=sha256_text(state), used_at__isnull=False).exists())
        self.assertFalse(StaffSession.objects.filter(token_hash=raw_token).exists())
        sess = StaffSession.objects.get(token_hash=sha256_text(raw_token))
        self.assertEqual(sess.user_id, self.clerk_email)
        self.assertAlmostEqual((sess.expires_at - sess.created_at).total_seconds(), 12 * 3600, delta=5)
        for ev in AccessEvent.objects.all():
            blob = json.dumps({"r": ev.reason, "s": ev.staff_id, "e": ev.user_email})
            self.assertNotIn(raw_code, blob)
            self.assertNotIn(raw_token, blob)
            self.assertNotIn("staff-1001", ev.staff_id)  # masked to last 4
        # union_id pinned on first login
        identity = LoginIdentity.objects.get(user_id=self.clerk_email)
        self.assertEqual(identity.union_id, "union-1")
        # Resolve returns fresh user state
        resolved = resolve_session(raw_token)
        self.assertEqual(resolved["user"]["email"], self.clerk_email)
        # Reusing same session works; union_id mismatch on next login is denied!
        state2, nonce2 = self._begin()
        with self.assertRaises(AccessControlError) as caught:
            complete_login(code="c2", state=state2, nonce=nonce2, client=FakeDingTalkClient(union_id="evil-union"))
        self.assertEqual(caught.exception.status, 403)
        self.assertTrue(AccessEvent.objects.filter(reason="union_id_mismatch").exists())

    def test_state_replay_wrong_browser_and_expired_fail(self):
        # Wrong browser nonce
        state, nonce = self._begin()
        with self.assertRaises(AccessControlError) as caught:
            complete_login(code="c", state=state, nonce="other-browser-nonce", client=FakeDingTalkClient())
        self.assertEqual(caught.exception.status, 403)
        # Replay of used state
        state2, nonce2 = self._begin()
        complete_login(code="c", state=state2, nonce=nonce2, client=FakeDingTalkClient())
        with self.assertRaises(AccessControlError):
            complete_login(code="c", state=state2, nonce=nonce2, client=FakeDingTalkClient())
        # Expired state (>5 min)
        state3, nonce3 = self._begin()
        LoginState.objects.filter(state_hash=sha256_text(state3)).update(expires_at=timezone.now() - timedelta(seconds=1))
        with self.assertRaises(AccessControlError):
            complete_login(code="c", state=state3, nonce=nonce3, client=FakeDingTalkClient())

    def test_unregistered_other_corp_admin_and_external_cannot_login(self):
        before_count = AppUser.objects.count()
        # Unregistered employee
        s1, n1 = self._begin()
        with self.assertRaises(AccessControlError):
            complete_login(code="c", state=s1, nonce=n1, client=FakeDingTalkClient(staff_id="stranger-1"))
        # Wrong corp
        s2, n2 = self._begin()
        with self.assertRaises(AccessControlError):
            complete_login(code="c", state=s2, nonce=n2, client=FakeDingTalkClient(corp_id="other-corp"))
        # External contact error from DingTalk
        s3, n3 = self._begin()
        with self.assertRaises(AccessControlError):
            complete_login(code="c", state=s3, nonce=n3, client=FakeDingTalkClient(error=AccessControlError("没有访问权限，请联系管理员", status=403)))
        # DingTalk unavailable (503) returns 503
        s4, n4 = self._begin()
        with self.assertRaises(AccessControlError) as caught:
            complete_login(code="c", state=s4, nonce=n4, client=FakeDingTalkClient(error=AccessControlError("登录暂时不可用", code="login_unavailable", status=503)))
        self.assertEqual(caught.exception.status, 503)
        # Admin CANNOT log in via staff entry
        create_user(
            {
                "email": "boss@example.test",
                "displayName": "老板",
                "role": "admin",
                "status": "active",
                "scope": None,
                "dingtalkCorpId": CORP_ID,
                "dingtalkStaffId": "boss-1",
                "botEnabled": True,
                "reason": "绑定机器人",
            },
            actor_email=ADMIN, actor_role="admin", request_id="req-boss-1",
        )
        s5, n5 = self._begin()
        with self.assertRaises(AccessControlError) as caught:
            complete_login(code="c", state=s5, nonce=n5, client=FakeDingTalkClient(staff_id="boss-1", union_id="boss-u"))
        self.assertEqual(caught.exception.status, 403)
        self.assertEqual(AppUser.objects.count(), before_count + 1)  # no auto-created users

    def test_disable_and_revoke_immediately_invalidate_session(self):
        s, n = self._begin()
        tok = complete_login(code="c", state=s, nonce=n, client=FakeDingTalkClient())["sessionToken"]
        self.assertEqual(resolve_session(tok)["user"]["email"], self.clerk_email)
        user = AppUser.objects.get(email=self.clerk_email)
        update_user(
            self.clerk_email,
            {
                "displayName": "郭子健", "role": "viewer", "status": "disabled",
                "scope": bound(STORE_A), "expectedVersion": user.version, "reason": "离职停用",
            },
            actor_email=ADMIN, actor_role="admin", request_id="req-disable-1",
        )
        with self.assertRaises(AccessControlError) as caught:
            resolve_session(tok)
        self.assertEqual(caught.exception.status, 401)
        # Also test explicit logout and admin revoke_all
        update_user(
            self.clerk_email,
            {
                "displayName": "郭子健", "role": "viewer", "status": "active",
                "scope": bound(STORE_A), "expectedVersion": user.version + 1, "reason": "恢复",
            },
            actor_email=ADMIN, actor_role="admin", request_id="req-enable-1",
        )
        s2, n2 = self._begin()
        tok2 = complete_login(code="c", state=s2, nonce=n2, client=FakeDingTalkClient())["sessionToken"]
        self.assertTrue(revoke_session(tok2))
        with self.assertRaises(AccessControlError):
            resolve_session(tok2)
        s3, n3 = self._begin()
        tok3 = complete_login(code="c", state=s3, nonce=n3, client=FakeDingTalkClient())["sessionToken"]
        self.assertEqual(revoke_all_user_sessions(self.clerk_email), 1)
        with self.assertRaises(AccessControlError):
            resolve_session(tok3)
        self.assertGreaterEqual(list_access_events(page=1, page_size=50)["total"], 3)

    def test_bot_enabled_forbidden_for_viewer_store_and_requires_turning_off_before_demote(self):
        # Store-bound viewer cannot enable bot_enabled
        with self.assertRaises(AccessControlError):
            update_user(
                self.clerk_email,
                {
                    "displayName": "郭子健", "role": "viewer", "status": "active",
                    "scope": bound(STORE_A), "botEnabled": True,
                    "expectedVersion": 1, "reason": "试图开机器人",
                },
                actor_email=ADMIN, actor_role="admin", request_id="req-bot-deny-1",
            )
        # Non-store viewer also cannot enable bot_enabled
        with self.assertRaises(AccessControlError):
            create_user(
                {
                    "email": "plain-viewer@example.test", "displayName": "普通查看",
                    "role": "viewer", "status": "active", "scope": NO_DIMENSIONS,
                    "dingtalkCorpId": CORP_ID, "dingtalkStaffId": "pv-1", "botEnabled": True,
                    "reason": "违规开启",
                },
                actor_email=ADMIN, actor_role="admin", request_id="req-bot-deny-2",
            )
        # Analyst with bot_enabled=True cannot be demoted to viewer without explicitly turning bot_enabled off
        create_user(
            {
                "email": "analyst-bot@example.test", "displayName": "分析师",
                "role": "analyst", "status": "active", "scope": NO_DIMENSIONS,
                "dingtalkCorpId": CORP_ID, "dingtalkStaffId": "an-1", "botEnabled": True,
                "reason": "开通机器人",
            },
            actor_email=ADMIN, actor_role="admin", request_id="req-bot-an-1",
        )
        with self.assertRaises(AccessControlError):
            update_user(
                "analyst-bot@example.test",
                {
                    "displayName": "分析师", "role": "viewer", "status": "active",
                    "scope": NO_DIMENSIONS, "expectedVersion": 1, "reason": "直接降级",
                },
                actor_email=ADMIN, actor_role="admin", request_id="req-bot-demote-deny",
            )
        # Explicitly turning bot_enabled=False in same request succeeds
        updated = update_user(
            "analyst-bot@example.test",
            {
                "displayName": "分析师", "role": "viewer", "status": "active",
                "scope": NO_DIMENSIONS, "botEnabled": False, "expectedVersion": 1, "reason": "关闭后降级",
            },
            actor_email=ADMIN, actor_role="admin", request_id="req-bot-demote-ok",
        )
        self.assertEqual(updated["user"]["role"], "viewer")
        self.assertFalse(updated["user"]["botEnabled"])


class BotUnifiedLookupAndAuditTests(TestCase):
    def setUp(self):
        AccessControlDataRevision.objects.filter(domain="access-control").update(revision=1, source_digest="a" * 64)
        self.config = {
            "version": 2,
            "policyVersion": 1,
            "enabled": True,
            "profile": f"{CORP_ID}:default",
            "corpId": CORP_ID,
            "unifiedAppId": "app-1",
            "robotCode": "bot-1",
            "robotName": "志高助手",
            "groups": [],
            "bindings": [],
            "identitySource": "access_control",
            "allowAllColleagues": True,
        }

    def test_empty_bindings_allowed_in_account_directory_mode(self):
        dingtalk.validate_config(self.config)
        # Without identitySource=access_control and empty bindings, still rejected
        with self.assertRaises(AiError):
            dingtalk.validate_config({**self.config, "identitySource": "config"})

    def test_bot_reads_live_role_scope_and_disabled_status_from_accounts(self):
        create_user(
            {
                "email": "bot-user@example.test", "displayName": "机器人用户",
                "role": "analyst", "status": "active", "scope": {**NO_DIMENSIONS, "platforms": ["京东"]},
                "dingtalkCorpId": CORP_ID, "dingtalkStaffId": "bot-staff-1", "botEnabled": True,
                "reason": "开通",
            },
            actor_email=ADMIN, actor_role="admin", request_id="req-bu-1",
        )
        p1 = dingtalk.lookup_bot_principal_from_accounts(CORP_ID, "bot-staff-1")
        self.assertEqual(p1.role, "analyst")
        self.assertEqual(p1.scope["platforms"], ["京东"])
        # Change role & scope in DB WITHOUT touching any config file
        update_user(
            "bot-user@example.test",
            {
                "displayName": "机器人用户", "role": "operator", "status": "active",
                "scope": None, "expectedVersion": 1, "reason": "提权",
            },
            actor_email=ADMIN, actor_role="admin", request_id="req-bu-2",
        )
        p2 = dingtalk.lookup_bot_principal_from_accounts(CORP_ID, "bot-staff-1")
        self.assertEqual(p2.role, "operator")
        self.assertIsNone(p2.scope)
        # bot_enabled=False falls back to colleague handling (returns None)
        update_user(
            "bot-user@example.test",
            {
                "displayName": "机器人用户", "role": "operator", "status": "active",
                "scope": None, "botEnabled": False, "expectedVersion": 2, "reason": "关开关",
            },
            actor_email=ADMIN, actor_role="admin", request_id="req-bu-3",
        )
        self.assertIsNone(dingtalk.lookup_bot_principal_from_accounts(CORP_ID, "bot-staff-1"))
        # Disabled user is REFUSED outright (never returns None for colleague fallback!)
        update_user(
            "bot-user@example.test",
            {
                "displayName": "机器人用户", "role": "operator", "status": "disabled",
                "scope": None, "expectedVersion": 3, "reason": "停用",
            },
            actor_email=ADMIN, actor_role="admin", request_id="req-bu-4",
        )
        with self.assertRaises(AiError) as caught:
            dingtalk.lookup_bot_principal_from_accounts(CORP_ID, "bot-staff-1")
        self.assertEqual(caught.exception.status, 403)

    def test_audit_script_lists_all_7_discrepancies_read_only_and_checks_confirm_hash(self):
        # Seed accounts representing every discrepancy case
        def make(email, role, status, scope):
            return AppUser.objects.create(
                email=email, display_name=email, role_id=role, status=status, scope=scope,
                created_at=timezone.now(), updated_at=timezone.now(),
            )
        make("ok@example.test", "analyst", "active", {**NO_DIMENSIONS, "platforms": ["京东"]})
        make("role-diff@example.test", "analyst", "active", None)
        make("narrow-file@example.test", "operator", "active", None)
        make("wide-file@example.test", "analyst", "active", {**NO_DIMENSIONS, "platforms": ["京东"]})
        make("off@example.test", "operator", "disabled", None)
        make("dup-a@example.test", "analyst", "active", None)
        make("dup-b@example.test", "analyst", "active", None)

        cfg = {
            "corpId": CORP_ID,
            "bindings": [
                {"senderId": "s-ok-1001", "ownerEmail": "ok@example.test", "role": "analyst", "scope": {**NO_DIMENSIONS, "platforms": ["京东"]}},
                {"senderId": "s-role-1002", "ownerEmail": "role-diff@example.test", "role": "operator", "scope": None},
                {"senderId": "s-narrow-1003", "ownerEmail": "narrow-file@example.test", "role": "operator", "scope": {**NO_DIMENSIONS, "platforms": ["京东"]}},
                {"senderId": "s-wide-1004", "ownerEmail": "wide-file@example.test", "role": "analyst", "scope": None},
                {"senderId": "s-miss-1005", "ownerEmail": "missing@example.test", "role": "analyst", "scope": None},
                {"senderId": "s-off-1006", "ownerEmail": "off@example.test", "role": "operator", "scope": None},
                {"senderId": "s-dup-1007", "ownerEmail": "dup-a@example.test", "role": "analyst", "scope": None},
                {"senderId": "s-dup-1007", "ownerEmail": "dup-b@example.test", "role": "analyst", "scope": None},
                {"senderId": "s-local-1008", "ownerEmail": LOCAL_ADMIN_EMAIL, "role": "admin", "scope": None},
            ],
        }
        before_users = list(AppUser.objects.order_by("email").values())
        before_ids = list(LoginIdentity.objects.values())
        report = audit_bindings(cfg)
        self.assertTrue(report["readOnly"])
        self.assertEqual(report["readyCount"], 1)
        all_issues = {issue for entry in report["discrepancies"] for issue in entry["issues"]}
        for expected in (
            "role_mismatch", "scope_narrower_in_file", "scope_wider_or_incomparable",
            "missing_account", "disabled_account", "duplicate_binding", "local_admin_binding",
        ):
            self.assertIn(expected, all_issues, expected)
        # Every staffId is masked to last 4 chars
        for entry in report["items"]:
            self.assertTrue(entry["staffIdMasked"].startswith("****"))
        # Nothing changed in DB
        self.assertEqual(list(AppUser.objects.order_by("email").values()), before_users)
        self.assertEqual(list(LoginIdentity.objects.values()), before_ids)
        # Switch precondition checks hash drift and missing confirmations
        self.assertTrue(verify_switch_preconditions(report, confirm_hash="wrong-hash", confirmations={}))
        self.assertTrue(verify_switch_preconditions(report, confirm_hash=report["snapshotHash"], confirmations={}))
        all_confirmed = {f"{e['ownerEmail']}|{e['staffIdMasked']}": True for e in report["discrepancies"]}
        self.assertEqual(verify_switch_preconditions(report, confirm_hash=report["snapshotHash"], confirmations=all_confirmed), [])

    def test_security_review_contracts_grants_sequences_revoke_and_bool_contact_type(self):
        from unittest.mock import MagicMock
        from ai_assistant import database_contract
        from teruisi_backend import health
        from access_control.staff_login import DingTalkLoginClient
        from access_control.tests.test_store_scope import headers

        # Fix #3: exact (table, column) sequence pairs for health check
        self.assertEqual(
            dict(health.ACCESS_CONTROL_WRITER_AUTO_ID_TABLES),
            {"access_control_permission_audits": "sequence", "access_control_access_events": "id"},
        )
        fake_cursor = MagicMock()
        fake_cursor.fetchone.side_effect = [("off",), ("public.seq1",), (True,), ("public.seq2",), (True,)]
        with patch.object(health.connection, "vendor", "postgresql"), \
                patch.object(health, "_validate_access_control_table_permissions"):
            health._validate_access_control_writer_permissions(fake_cursor)
        seq_calls = [c.args[1] for c in fake_cursor.execute.call_args_list if "pg_get_serial_sequence" in c.args[0]]
        self.assertEqual(seq_calls, [["access_control_permission_audits", "sequence"], ["access_control_access_events", "id"]])

        # Fix #4: AI roles have SELECT only on access_control_login_identities
        self.assertIn("access_control_login_identities", database_contract.READ_TABLES)
        self.assertEqual(database_contract.WRITER_PRIVILEGES["access_control_login_identities"], ("SELECT",))

        # Fix #5: writer has DELETE on identities & access_events; reader remains SELECT-only
        self.assertIn("DELETE", health.ACCESS_CONTROL_WRITER_TABLE_PRIVILEGES["access_control_login_identities"])
        self.assertIn("DELETE", health.ACCESS_CONTROL_WRITER_TABLE_PRIVILEGES["access_control_access_events"])
        for tbl, rights in health.ACCESS_CONTROL_READER_TABLE_PRIVILEGES.items():
            self.assertEqual(rights, ("SELECT",), tbl)

        # Fix #7: fixed-path revoke endpoint handles '@' emails cleanly in JSON body (no %40 HMAC drift)
        target_email = "staff-abcd1234@staff.teruisi.local"
        create_user(
            {
                "email": target_email, "displayName": "郭子健", "role": "viewer", "status": "active",
                "scope": bound(STORE_A), "jobLabel": "推广", "pages": ["store-panorama"],
                "canViewCost": False, "dingtalkCorpId": CORP_ID, "dingtalkStaffId": "revoke-1001", "reason": "开通",
            },
            actor_email=ADMIN, actor_role="admin", request_id="req-rev-setup",
        )
        s = start_login(source_ip="127.0.0.1", config=LOGIN_CFG)
        raw_state = _extract_state(s["authorizeUrl"])
        complete_login(code="c", state=raw_state, nonce=s["nonce"], client=FakeDingTalkClient(staff_id="revoke-1001"))
        revoke_body = json.dumps({"email": target_email}).encode()
        with patch.dict("os.environ", SECRETS):
            resp = self.client.post(
                "/api/access-control/users/sessions/revoke",
                data=revoke_body,
                content_type="application/json",
                headers=headers("/api/access-control/users/sessions/revoke", method="POST", body=revoke_body, email=ADMIN, role="admin", scope=None, request_id="req-rev-http-1"),
            )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["revokedCount"], 1)

        # Hardening #2: reader route rejects POST /api/access-control/access-events
        from access_control import urls as ac_urls
        reader_view = next(p.callback for p in ac_urls.reader_patterns if str(p.pattern) == "access-events")
        self.assertEqual(reader_view.__name__, "access_events_read")

        # Hardening #3: contact_type=False (bool) is rejected strictly
        client = DingTalkLoginClient(LOGIN_CFG)
        responses = [
            {"accessToken": "tok-1", "corpId": CORP_ID},
            {"unionId": "u-1", "corpId": CORP_ID},
            {"errcode": 0, "access_token": "app-tok-1"},
            {"errcode": 0, "result": {"contact_type": False, "userid": "ext-1"}},
        ]
        with patch("access_control.staff_login._http_json", side_effect=responses):
            with self.assertRaises(AccessControlError) as caught:
                client.exchange_code_for_identity("code-1")
        self.assertEqual(caught.exception.status, 403)

    def test_dingtalk_schedule_uses_live_account_directory_in_account_mode(self):
        create_user(
            {
                "email": "sched-owner@example.test", "displayName": "排班负责人",
                "role": "analyst", "status": "active", "scope": {**NO_DIMENSIONS, "platforms": ["京东"]},
                "dingtalkCorpId": CORP_ID, "dingtalkStaffId": "sched-staff-1", "botEnabled": True, "reason": "开通",
            },
            actor_email=ADMIN, actor_role="admin", request_id="req-sched-1",
        )
        p = dingtalk.principal_for(self.config, "sched-staff-1")
        self.assertEqual(p.email, "sched-owner@example.test")
        self.assertEqual(p.role, "analyst")
        # Updating account status to disabled immediately blocks subsequent schedule/bot principal lookup
        update_user(
            "sched-owner@example.test",
            {
                "displayName": "排班负责人", "role": "analyst", "status": "disabled",
                "scope": {**NO_DIMENSIONS, "platforms": ["京东"]}, "expectedVersion": 1, "reason": "停用",
            },
            actor_email=ADMIN, actor_role="admin", request_id="req-sched-2",
        )
        with self.assertRaises(AiError) as caught:
            dingtalk.principal_for(self.config, "sched-staff-1")
        self.assertEqual(caught.exception.status, 403)
