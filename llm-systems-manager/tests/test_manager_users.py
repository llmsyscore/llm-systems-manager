from __future__ import annotations
import os
import pytest
import manager_users


@pytest.fixture
def store(tmp_path):
    return manager_users.UserStore(tmp_path / "manager_users.json")


class TestUserStoreCrud:
    def test_create_and_get(self, store):
        store.create("alice", "scrypt$x$y", "operator")
        u = store.get("alice")
        assert u["role"] == "operator"
        assert u["disabled"] is False
        assert u["password_hash"] == "scrypt$x$y"

    def test_username_is_normalized_lowercase(self, store):
        store.create("Alice", "h", "admin")
        assert store.get("alice") is not None
        assert store.get("Alice") is not None  # get normalizes too

    def test_create_rejects_bad_username(self, store):
        with pytest.raises(ValueError):
            store.create("has space", "h", "admin")

    @pytest.mark.parametrize("name", [".bob", ".", "..", "", "a" * 33])
    def test_create_rejects_names_a_layout_file_cannot_have(self, store, name):
        with pytest.raises(ValueError):
            store.create(name, "h", "admin")

    @pytest.mark.parametrize("name", ["bob", "b.ob", "-bob", "_bob", "0", "a" * 32])
    def test_create_accepts_every_name_that_gets_its_own_layout(self, store, name):
        import manager_mod as M
        store.create(name, "h", "admin")
        assert M._LAYOUT_USER_RE.match(name)

    def test_create_rejects_bad_role(self, store):
        with pytest.raises(ValueError):
            store.create("bob", "h", "superuser")

    def test_create_duplicate_raises(self, store):
        store.create("bob", "h", "admin")
        with pytest.raises(ValueError):
            store.create("bob", "h2", "operator")

    def test_list_omits_password_hash(self, store):
        store.create("bob", "secret-hash", "admin")
        rows = store.list()
        assert rows and all("password_hash" not in r for r in rows)
        assert rows[0]["username"] == "bob"

    def test_set_password_updates_hash(self, store):
        store.create("bob", "old", "admin")
        store.set_password("bob", "new")
        assert store.get("bob")["password_hash"] == "new"

    def test_set_role_and_disabled(self, store):
        store.create("a", "h", "admin")
        store.create("b", "h", "operator")
        store.set_role("b", "admin")
        assert store.get("b")["role"] == "admin"
        store.set_disabled("b", True)
        assert store.get("b")["disabled"] is True

    def test_delete(self, store):
        store.create("a", "h", "admin")
        store.create("b", "h", "operator")
        store.delete("b")
        assert store.get("b") is None

    def test_stamp_login_sets_last_login(self, store):
        store.create("a", "h", "admin")
        store.stamp_login("a")
        assert store.get("a")["last_login"] is not None


class TestLastAdminInvariant:
    def _two(self, store):
        store.create("admin1", "h", "admin")
        store.create("op1", "h", "operator")
        return store

    def test_cannot_delete_last_enabled_admin(self, store):
        self._two(store)
        with pytest.raises(ValueError):
            store.delete("admin1")

    def test_cannot_demote_last_enabled_admin(self, store):
        self._two(store)
        with pytest.raises(ValueError):
            store.set_role("admin1", "operator")

    def test_cannot_disable_last_enabled_admin(self, store):
        self._two(store)
        with pytest.raises(ValueError):
            store.set_disabled("admin1", True)

    def test_second_admin_allows_demoting_first(self, store):
        self._two(store)
        store.create("admin2", "h", "admin")
        store.set_role("admin1", "operator")  # admin2 still admin → allowed
        assert store.get("admin1")["role"] == "operator"

    def test_disabled_admin_does_not_count(self, store):
        store.create("admin1", "h", "admin")
        store.create("admin2", "h", "admin")
        store.set_disabled("admin2", True)
        with pytest.raises(ValueError):
            store.delete("admin1")  # admin2 disabled → admin1 is the last ENABLED admin


class TestSeedAndPersistence:
    def test_seed_admin_populates_empty_store(self, store):
        assert store.is_empty()
        store.seed_admin("llmadmin", "scrypt$d$h")
        assert not store.is_empty()
        assert store.get("llmadmin")["role"] == "admin"

    def test_seed_admin_noop_when_not_empty(self, store):
        store.create("bob", "h", "admin")
        store.seed_admin("llmadmin", "x")  # store not empty → no change
        assert store.get("llmadmin") is None

    def test_persists_0600_across_instances(self, tmp_path):
        p = tmp_path / "manager_users.json"
        manager_users.UserStore(p).create("a", "h", "admin")
        assert oct(os.stat(p).st_mode & 0o777) == "0o600"
        assert manager_users.UserStore(p).get("a")["role"] == "admin"

    def test_needs_reset_ignores_operators_and_disabled_admins(self, store):
        store.create("a", "h", "admin")
        store.create("b", "h", "admin")
        store.create("c", "h", "operator")
        store.set_disabled("b", True)
        assert store.needs_reset() is False
        data = store._load()
        data["users"]["a"]["disabled"] = True
        store._save(data)
        assert store.needs_reset() is True


class TestLockoutTracker:
    def _tr(self, **kw):
        # Injectable clock so tests don't sleep.
        clk = {"t": 1000.0}
        kw.setdefault("threshold", 3)
        kw.setdefault("window_s", 60)
        kw.setdefault("duration_s", 120)
        tr = manager_users.LockoutTracker(clock=lambda: clk["t"], **kw)
        return tr, clk

    def test_stale_entries_are_swept(self):
        tr, clk = self._tr()
        for i in range(500):
            tr.record_failure(f"user:{i}")
        for _ in range(3):
            tr.record_failure("locked-then-expired")
        clk["t"] += 121  # past the window and the lock
        for _ in range(tr.SWEEP_EVERY):
            tr.record_failure("fresh")
            tr.clear("fresh")
        assert tr._fails == {} and tr._locked_until == {}

    def test_sweep_keeps_live_failures_and_locks(self):
        tr, clk = self._tr()
        for _ in range(3):
            tr.record_failure("locked")
        clk["t"] += 61  # past the window, inside the lock
        tr.record_failure("recent")
        for i in range(tr.SWEEP_EVERY):
            tr.record_failure(f"user:{i}")
        assert tr.is_locked("locked") is True
        assert tr.fail_count("recent") == 1

    def test_locking_leaves_no_empty_failure_list(self):
        tr, _ = self._tr()
        for _ in range(3):
            tr.record_failure("alice")
        assert "alice" not in tr._fails

    def test_oversized_username_is_not_kept_whole(self, tmp_path):
        manager_users_init_for_test(tmp_path)
        manager_users.authenticate("x" * 5000, "pw", "10.0.0.1")
        assert max(len(k) for k in manager_users.LOCKOUT._fails) < 50

    def test_not_locked_initially(self):
        tr, _ = self._tr()
        assert tr.is_locked("alice") is False

    def test_locks_after_threshold(self):
        tr, _ = self._tr()
        for _ in range(3):
            tr.record_failure("alice")
        assert tr.is_locked("alice") is True

    def test_below_threshold_not_locked(self):
        tr, _ = self._tr()
        tr.record_failure("alice")
        tr.record_failure("alice")
        assert tr.is_locked("alice") is False

    def test_failures_outside_window_dont_count(self):
        tr, clk = self._tr()
        tr.record_failure("alice")
        tr.record_failure("alice")
        clk["t"] += 61  # window is 60s → earlier fails expire
        tr.record_failure("alice")
        assert tr.is_locked("alice") is False

    def test_lock_expires_after_duration(self):
        tr, clk = self._tr()
        for _ in range(3):
            tr.record_failure("alice")
        assert tr.is_locked("alice") is True
        clk["t"] += 121  # duration is 120s
        assert tr.is_locked("alice") is False

    def test_clear_resets(self):
        tr, _ = self._tr()
        for _ in range(3):
            tr.record_failure("alice")
        tr.clear("alice")
        assert tr.is_locked("alice") is False

    def test_keys_are_independent(self):
        tr, _ = self._tr()
        for _ in range(3):
            tr.record_failure("alice")
        assert tr.is_locked("bob") is False

    def test_retry_after_is_positive_when_locked(self):
        tr, _ = self._tr()
        for _ in range(3):
            tr.record_failure("alice")
        assert tr.retry_after("alice") > 0
        assert tr.retry_after("bob") == 0

    def test_fail_count_tracks_unlocked_attempts(self):
        tr, _ = self._tr()
        assert tr.fail_count("alice") == 0
        tr.record_failure("alice")
        tr.record_failure("alice")
        assert tr.fail_count("alice") == 2

    def test_fail_count_resets_to_zero_once_locked(self):
        tr, _ = self._tr()
        for _ in range(3):
            tr.record_failure("alice")
        assert tr.is_locked("alice") is True
        assert tr.fail_count("alice") == 0

    def test_fail_count_expires_failures_outside_window(self):
        tr, clk = self._tr()
        tr.record_failure("alice")
        clk["t"] += 61
        assert tr.fail_count("alice") == 0

    def test_minutes_left_is_none_when_not_locked(self):
        tr, _ = self._tr()
        assert tr.minutes_left("alice") is None

    def test_minutes_left_rounds_up_and_counts_down(self):
        tr, clk = self._tr(duration_s=125)  # 125s → 3 whole minutes
        tr.record_failure("alice")
        tr.record_failure("alice")
        tr.record_failure("alice")
        assert tr.minutes_left("alice") == 3
        clk["t"] += 61  # 64s left → still rounds up to 2
        assert tr.minutes_left("alice") == 2


class TestConfigDefaults:
    def test_manager_auth_has_role_and_lockout_defaults(self):
        from config.unified_config import ManagerAuth
        a = ManagerAuth()
        assert a.bypass_role == "admin"
        assert a.lockout_threshold == 5
        assert a.lockout_window_s == 900
        assert a.lockout_duration_s == 900


class TestAuthenticate:
    @pytest.fixture
    def wired(self, tmp_path):
        import auth
        manager_users.init(
            tmp_path / "manager_users.json",
            threshold=3, window_s=60, duration_s=120,
        )
        manager_users.STORE.create("alice", auth.scrypt_hash("pw-alice"), "operator")
        manager_users.STORE.create("root", auth.scrypt_hash("pw-root"), "admin")
        manager_users.LOCKOUT.clear("user:alice")
        manager_users.LOCKOUT.clear("ip:1.2.3.4")
        return manager_users

    def test_success_returns_role(self, wired):
        r = wired.authenticate("alice", "pw-alice", "1.2.3.4")
        assert r["ok"] is True and r["role"] == "operator" and r["username"] == "alice"

    def test_wrong_password_fails(self, wired):
        r = wired.authenticate("alice", "nope", "1.2.3.4")
        assert r["ok"] is False and r.get("locked") is not True

    def test_unknown_user_is_generic_failure(self, wired):
        r = wired.authenticate("ghost", "x", "1.2.3.4")
        assert r["ok"] is False

    def test_disabled_user_cannot_login(self, wired):
        wired.STORE.set_disabled("alice", True)
        r = wired.authenticate("alice", "pw-alice", "1.2.3.4")
        assert r["ok"] is False

    def test_lock_after_threshold_then_blocks_even_correct_pw(self, wired):
        for _ in range(3):
            wired.authenticate("alice", "wrong", "9.9.9.9")
        r = wired.authenticate("alice", "pw-alice", "9.9.9.9")
        assert r["ok"] is False and r["locked"] is True

    def test_success_clears_failures(self, wired):
        wired.authenticate("alice", "wrong", "5.5.5.5")
        wired.authenticate("alice", "pw-alice", "5.5.5.5")  # success clears
        # one more wrong should not be at threshold yet
        wired.authenticate("alice", "wrong", "5.5.5.5")
        assert wired.LOCKOUT.is_locked("user:alice") is False


class TestOperatorDenyMatcher:
    @pytest.mark.parametrize("path", [
        "/api/admin/users", "/api/admin/system-health", "/api/admin/export/manager",
        "/api/agents", "/api/agents/abc/approve", "/api/agents/metrics",
        "/api/terminal/create", "/api/lms/terminal/create",
        "/api/vllm/terminal/create",
        "/api/admin/push-ca-to-agents",
    ])
    def test_denied_paths(self, path):
        import auth
        assert auth._operator_denied(path) is True

    @pytest.mark.parametrize("path", [
        "/api/me", "/api/account/password", "/api/agents/list-by-provider",
        "/api/agents/hosts",
        "/api/metrics", "/api/llm/models", "/api/lmstudio/metrics",
        "/api/alarm/alerts/", "/api/history",
    ])
    def test_allowed_paths(self, path):
        import auth
        assert auth._operator_denied(path) is False


class TestRequireAdminRole:
    # Unit-test _require_admin directly in a request context — no registered
    # route needed (the /api/admin/users route lands in Task 7). _require_admin
    # returns None to admit, or a (jsonify, 403) tuple to deny.
    def test_operator_role_denied(self, monkeypatch):
        import manager_mod as M
        from flask import g
        monkeypatch.setattr(M, "_admin_ip_allowed", lambda _ip: True, raising=False)
        with M.app.test_request_context("/api/admin/x"):
            g.auth_role = "operator"
            deny = M._require_admin()
        assert deny is not None and deny[1] == 403
        assert deny[0].get_json().get("role_denied") is True

    def test_admin_role_with_ip_allowed_passes(self, monkeypatch):
        import manager_mod as M
        from flask import g
        monkeypatch.setattr(M, "_admin_ip_allowed", lambda _ip: True, raising=False)
        with M.app.test_request_context("/api/admin/x"):
            g.auth_role = "admin"
            assert M._require_admin() is None  # role + IP both pass → admit

    def test_admin_role_but_ip_denied(self, monkeypatch):
        import manager_mod as M
        from flask import g
        monkeypatch.setattr(M, "_admin_ip_allowed", lambda _ip: False, raising=False)
        with M.app.test_request_context("/api/admin/x"):
            g.auth_role = "admin"
            deny = M._require_admin()
        assert deny is not None and deny[1] == 403  # IP gate still applies

    def test_no_role_no_session_fails_closed(self, monkeypatch):
        # No g.auth_role and no session (an agent/anon context the gate exempted)
        # must be DENIED even on an allowed admin IP — fail closed, not open.
        import manager_mod as M
        import auth
        monkeypatch.setattr(M, "_admin_ip_allowed", lambda _ip: True, raising=False)
        monkeypatch.setattr(auth, "auth_mode", lambda: "required")
        with M.app.test_request_context("/api/admin/x"):
            deny = M._require_admin()
        assert deny is not None and deny[1] == 403

    def test_bypass_admin_mode_admits_without_session(self, monkeypatch):
        # trusted_cidr/disabled with bypass_role=admin still admits (legacy LAN).
        import manager_mod as M
        import auth
        monkeypatch.setattr(M, "_admin_ip_allowed", lambda _ip: True, raising=False)
        monkeypatch.setattr(auth, "auth_mode", lambda: "disabled")
        monkeypatch.setattr(auth, "_bypass_role", lambda: "admin")
        with M.app.test_request_context("/api/admin/x"):
            assert M._require_admin() is None


class TestExemptedAdminRouteRoleGate:
    # /api/remote/host-metrics/last is _require_admin-gated but the gate exempts
    # the /api/remote/ prefix (never sets g.auth_role) — effective_role must still
    # resolve the session role and deny operators end-to-end on this route.
    def _client(self, tmp_path, monkeypatch, role):
        import manager_mod as M
        import auth
        monkeypatch.setattr(M, "_admin_ip_allowed", lambda _ip: True, raising=False)
        manager_users_init_for_test(tmp_path)
        user = "llmadmin"
        if role == "operator":
            manager_users.STORE.create("op1", auth.scrypt_hash("op1pass1"), "operator")
            user = "op1"
        M.app.config.update(TESTING=True)
        c = M.app.test_client()
        with c.session_transaction() as sess:
            sess["auth_ok"] = True
            sess["role"] = role
            sess["user"] = user
            sess["pw_at"] = manager_users.auth.password_stamp(manager_users.STORE.get(user))
        return c

    def test_operator_denied_on_exempted_admin_route(self, tmp_path, monkeypatch):
        c = self._client(tmp_path, monkeypatch, "operator")
        r = c.get("/api/remote/host-metrics/last")
        assert r.status_code == 403 and r.get_json().get("role_denied") is True

    def test_admin_allowed_on_exempted_admin_route(self, tmp_path, monkeypatch):
        c = self._client(tmp_path, monkeypatch, "admin")
        r = c.get("/api/remote/host-metrics/last")
        assert r.status_code != 403  # admin passes the role+IP gate


class TestCertBundleGateExemption:
    # The gate's cert-bundle exemption admits only /api/agents/<id>/cert-bundle;
    # any other path ending in that segment takes the normal auth check.
    @pytest.fixture(autouse=True)
    def _required_mode(self, monkeypatch):
        import auth
        monkeypatch.setattr(auth, "auth_mode", lambda: "required")

    def test_agent_cert_route_is_exempt(self):
        import manager_mod as M
        import auth
        with M.app.test_request_context("/api/agents/a1/cert-bundle", method="POST"):
            assert auth._auth_gate() is None

    @pytest.mark.parametrize("path", [
        "/api/benchmark/live/runs/cert-bundle",
        "/api/agents/cert-bundle",
        "/api/agents/a1/x/cert-bundle",
        "/api/agents//cert-bundle",
        "/proxy/openclaw/cert-bundle",
        "/x/api/agents/a1/cert-bundle",
    ])
    def test_other_cert_bundle_suffixes_are_gated(self, path):
        import manager_mod as M
        import auth
        with M.app.test_request_context(path):
            deny = auth._auth_gate()
        assert deny is not None


class TestSessionRevocation:
    # Disabling / deleting / demoting a user takes effect on the NEXT request —
    # the gate re-derives role + validity from the store, not the signed cookie.
    def _logged_in(self, tmp_path, monkeypatch, username, role):
        import manager_mod as M
        import auth
        monkeypatch.setattr(M, "_admin_ip_allowed", lambda _ip: True, raising=False)
        manager_users_init_for_test(tmp_path)
        if username != "llmadmin":
            manager_users.STORE.create(username, auth.scrypt_hash(username + "pw1"), role)
        M.app.config.update(TESTING=True)
        c = M.app.test_client()
        with c.session_transaction() as sess:
            sess["auth_ok"] = True
            sess["role"] = role
            sess["user"] = username
            sess["pw_at"] = manager_users.auth.password_stamp(manager_users.STORE.get(username))
        return c

    def test_disabled_user_session_revoked(self, tmp_path, monkeypatch):
        c = self._logged_in(tmp_path, monkeypatch, "op1", "operator")
        assert c.get("/api/me").status_code == 200  # works while enabled
        manager_users.STORE.set_disabled("op1", True)
        r = c.get("/api/me")
        assert r.status_code == 401 and r.get_json().get("auth_required") is True

    def test_deleted_user_session_revoked(self, tmp_path, monkeypatch):
        c = self._logged_in(tmp_path, monkeypatch, "op1", "operator")
        manager_users.STORE.delete("op1")
        assert c.get("/api/me").status_code == 401

    def test_demoted_admin_loses_admin_immediately(self, tmp_path, monkeypatch):
        c = self._logged_in(tmp_path, monkeypatch, "admin2", "admin")
        assert c.get("/api/admin/users").status_code == 200  # admin2 is admin
        manager_users.STORE.set_role("admin2", "operator")   # llmadmin still admin
        r = c.get("/api/admin/users")
        assert r.status_code == 403 and r.get_json().get("role_denied") is True


def manager_users_init_for_test(tmp_path):
    import auth
    manager_users.init(tmp_path / "mu.json", threshold=5, window_s=900, duration_s=900)
    manager_users.STORE.seed_admin("llmadmin", auth.scrypt_hash("ci-admin-pw-1"))


class TestUserRoutes:
    @pytest.fixture
    def admin_client(self, tmp_path, monkeypatch):
        import manager_mod as M
        import auth
        monkeypatch.setattr(M, "_admin_ip_allowed", lambda _ip: True, raising=False)
        manager_users_init_for_test(tmp_path)
        manager_users.STORE.create("op1", auth.scrypt_hash("op1pass1"), "operator") \
            if manager_users.STORE.get("op1") is None else None
        M.app.config.update(TESTING=True)
        c = M.app.test_client()
        with c.session_transaction() as sess:
            sess["auth_ok"] = True
            sess["role"] = "admin"
            sess["user"] = "llmadmin"
            sess["pw_at"] = manager_users.auth.password_stamp(manager_users.STORE.get("llmadmin"))
        return c

    def test_list_users(self, admin_client):
        r = admin_client.get("/api/admin/users")
        assert r.status_code == 200
        names = {u["username"] for u in r.get_json()["users"]}
        assert {"llmadmin", "op1"} <= names
        assert all("password_hash" not in u for u in r.get_json()["users"])

    def test_create_user(self, admin_client):
        r = admin_client.post("/api/admin/users",
                              json={"username": "newop", "password": "longenough", "role": "operator"})
        assert r.status_code == 200 and r.get_json()["ok"] is True

    def test_create_rejects_short_password(self, admin_client):
        r = admin_client.post("/api/admin/users",
                              json={"username": "x2", "password": "short", "role": "operator"})
        assert r.status_code == 400

    def test_create_duplicate_409(self, admin_client):
        r = admin_client.post("/api/admin/users",
                              json={"username": "op1", "password": "longenough", "role": "operator"})
        assert r.status_code == 409

    def test_reset_password(self, admin_client):
        r = admin_client.patch("/api/admin/users/op1", json={"password": "brandnewpw"})
        assert r.status_code == 200

    def test_patch_invalid_role_400(self, admin_client):
        r = admin_client.patch("/api/admin/users/op1", json={"role": "superuser"})
        assert r.status_code == 400  # malformed role is a bad request, not a conflict

    def test_patch_demote_last_admin_409(self, admin_client):
        r = admin_client.patch("/api/admin/users/llmadmin", json={"role": "operator"})
        assert r.status_code == 409  # last enabled admin can't be demoted

    def test_cannot_delete_self(self, admin_client):
        r = admin_client.delete("/api/admin/users/llmadmin")
        assert r.status_code == 409  # self-delete blocked

    def test_cannot_delete_last_admin(self, admin_client):
        r = admin_client.delete("/api/admin/users/llmadmin")
        assert r.status_code == 409

    def test_delete_operator(self, admin_client):
        r = admin_client.delete("/api/admin/users/op1")
        assert r.status_code == 200

    def test_unlock(self, admin_client):
        manager_users.LOCKOUT.record_failure("user:op1")
        r = admin_client.post("/api/admin/users/op1/unlock")
        assert r.status_code == 200

    def test_me_reports_role(self, admin_client):
        r = admin_client.get("/api/me")
        d = r.get_json()
        assert d["role"] == "admin" and d["is_admin"] is True and d["username"] == "llmadmin"

    def test_me_admin_access_true_when_role_admin_and_ip_allowed(self, admin_client, monkeypatch):
        import auth
        monkeypatch.setattr(auth, "_admin_ip_allowed", lambda _ip: True, raising=False)
        d = admin_client.get("/api/me").get_json()
        assert d["is_admin"] is True
        assert d.get("admin_ip") is True
        assert d.get("admin_access") is True

    def test_me_admin_access_false_when_role_admin_but_ip_denied(self, admin_client, monkeypatch):
        # The #117 bug: admin role from outside the admin CIDR must NOT get the
        # admin tab — admin_access tracks the role AND IP gate, is_admin stays role.
        import auth
        monkeypatch.setattr(auth, "_admin_ip_allowed", lambda _ip: False, raising=False)
        d = admin_client.get("/api/me").get_json()
        assert d["is_admin"] is True
        assert d.get("admin_ip") is False
        assert d.get("admin_access") is False

    def test_me_operator_has_no_admin_access(self, tmp_path, monkeypatch):
        # Operator role never gets admin_access even from an allowed admin IP.
        import manager_mod as M
        import auth
        monkeypatch.setattr(auth, "_admin_ip_allowed", lambda _ip: True, raising=False)
        manager_users_init_for_test(tmp_path)
        manager_users.STORE.create("op1", auth.scrypt_hash("op1pass1"), "operator")
        M.app.config.update(TESTING=True)
        c = M.app.test_client()
        with c.session_transaction() as sess:
            sess["auth_ok"] = True
            sess["role"] = "operator"
            sess["user"] = "op1"
            sess["pw_at"] = manager_users.auth.password_stamp(manager_users.STORE.get("op1"))
        d = c.get("/api/me").get_json()
        assert d["is_admin"] is False
        assert d.get("admin_access") is False

    def test_account_password_requires_current(self, admin_client):
        r = admin_client.post("/api/account/password",
                              json={"current_password": "wrong", "new_password": "anotherlongpw"})
        assert r.status_code == 403
        assert r.get_json()["field"] == "current_password"

    def test_admin_auth_is_default_tracks_login_store(self, admin_client):
        # The Authentication card's temporary-password warning must reflect the
        # LOGIN store (manager_users.json), and clear only on a REAL password
        # change — not the legacy manager_auth.json (#125 divergence fix).
        import auth
        manager_users.STORE.set_temporary("llmadmin", auth.scrypt_hash("temp-pw-1234"))
        # Signed in on the temporary password, the session is walled (#866) until it changes.
        with admin_client.session_transaction() as sess:
            sess["pw_at"] = auth.password_stamp(manager_users.STORE.get("llmadmin"))
        r0 = admin_client.get("/api/admin/auth")
        assert r0.status_code == 403 and r0.get_json()["password_change_required"] is True
        r = admin_client.post("/api/account/password",
                              json={"current_password": "temp-pw-1234", "new_password": "a-real-password"})
        assert r.status_code == 200
        d1 = admin_client.get("/api/admin/auth").get_json()
        assert d1["is_default"] is False
        assert d1["default_user"] == "llmadmin"

    def test_admin_auth_reports_admin_cidrs_and_bypass_role(self, admin_client, monkeypatch):
        import manager_mod as M
        monkeypatch.setattr(M.settings.manager.security, "admin_cidrs",
                            ["127.0.0.1", "10.0.0.0/8"], raising=False)
        monkeypatch.setattr(M.settings.manager.auth, "bypass_role", "operator", raising=False)
        d = admin_client.get("/api/admin/auth").get_json()
        assert d["admin_cidrs"] == ["127.0.0.1", "10.0.0.0/8"]
        assert d["bypass_role"] == "operator"

    def test_admin_auth_bypass_role_falls_back_to_admin_when_invalid(self, admin_client, monkeypatch):
        import manager_mod as M
        monkeypatch.setattr(M.settings.manager.auth, "bypass_role", "superuser", raising=False)
        assert admin_client.get("/api/admin/auth").get_json()["bypass_role"] == "admin"

    def test_users_list_reports_zero_failed_count_and_null_lock_when_clean(self, admin_client):
        rows = admin_client.get("/api/admin/users").get_json()["users"]
        op1 = next(r for r in rows if r["username"] == "op1")
        assert op1["failed_count"] == 0
        assert op1["lock_minutes_left"] is None
        assert op1["locked"] is False

    def test_users_list_reports_failed_count_before_lockout(self, admin_client):
        manager_users.LOCKOUT.record_failure("user:op1")
        manager_users.LOCKOUT.record_failure("user:op1")
        rows = admin_client.get("/api/admin/users").get_json()["users"]
        op1 = next(r for r in rows if r["username"] == "op1")
        assert op1["failed_count"] == 2
        assert op1["lock_minutes_left"] is None
        assert op1["locked"] is False

    def test_users_list_reports_lock_minutes_left_once_locked(self, admin_client):
        for _ in range(5):  # default threshold=5 (manager_users_init_for_test)
            manager_users.LOCKOUT.record_failure("user:op1")
        rows = admin_client.get("/api/admin/users").get_json()["users"]
        op1 = next(r for r in rows if r["username"] == "op1")
        assert op1["locked"] is True
        # 900s lockout window rounds up to 15 whole minutes.
        assert op1["lock_minutes_left"] == 15
        # Fails reset to 0 the moment the account locks.
        assert op1["failed_count"] == 0


class TestAdminIpOk:
    # auth.admin_ip_ok() is the IP half of the admin gate, consumed by /api/me.
    def test_true_when_remote_in_admin_cidr(self, monkeypatch):
        import manager_mod as M
        import auth
        monkeypatch.setattr(auth, "_admin_ip_allowed", lambda _ip: True, raising=False)
        with M.app.test_request_context("/api/me", environ_base={"REMOTE_ADDR": "10.0.0.5"}):
            assert auth.admin_ip_ok() is True

    def test_false_when_remote_outside_admin_cidr(self, monkeypatch):
        import manager_mod as M
        import auth
        monkeypatch.setattr(auth, "_admin_ip_allowed", lambda _ip: False, raising=False)
        with M.app.test_request_context("/api/me", environ_base={"REMOTE_ADDR": "1.2.3.4"}):
            assert auth.admin_ip_ok() is False


class TestDataFlowVllm:
    # #370: the health data_flow must expose a vLLM push row alongside
    # llama/lms so the Admin panel can render it.
    @pytest.fixture
    def admin_client(self, tmp_path, monkeypatch):
        import manager_mod as M
        monkeypatch.setattr(M, "_admin_ip_allowed", lambda _ip: True, raising=False)
        manager_users_init_for_test(tmp_path)
        M.app.config.update(TESTING=True)
        c = M.app.test_client()
        with c.session_transaction() as sess:
            sess["auth_ok"] = True
            sess["role"] = "admin"
            sess["user"] = "llmadmin"
            sess["pw_at"] = manager_users.auth.password_stamp(manager_users.STORE.get("llmadmin"))
        return c

    def test_data_flow_includes_primary_vllm_push(self, admin_client):
        r = admin_client.get("/api/admin/system-health")
        assert r.status_code == 200
        df = r.get_json()["data_flow"]
        assert "primary_llama_push" in df and "primary_lms_push" in df
        assert "primary_vllm_push" in df
        assert "has_agent" in df["primary_vllm_push"]


# ── #1256: the store is parsed once per on-disk change, not once per request ──

def test_reads_parse_the_file_once_until_it_changes(tmp_path, monkeypatch):
    store = manager_users.UserStore(tmp_path / "manager_users.json")
    store.create("a", "h", "admin")
    assert store.get("a")["role"] == "admin"
    loads = []
    real = manager_users.json.load
    monkeypatch.setattr(manager_users.json, "load", lambda f: loads.append(1) or real(f))
    for _ in range(50):
        assert store.get("a")["role"] == "admin"
        assert store.needs_reset() is False
    assert loads == []


def test_external_rewrite_is_picked_up(tmp_path):
    p = tmp_path / "manager_users.json"
    store = manager_users.UserStore(p)
    store.create("a", "h", "admin")
    assert store.get("b") is None
    other = manager_users.UserStore(p)
    other.create("b", "h", "operator")
    assert store.get("b")["role"] == "operator"


def test_returned_user_is_a_copy(tmp_path):
    store = manager_users.UserStore(tmp_path / "manager_users.json")
    store.create("a", "h", "admin")
    store.get("a")["role"] = "operator"
    assert store.get("a")["role"] == "admin"


class TestPasswordResetEndsSessions:
    """#1514: a sign-in ends when its user's password changes elsewhere."""

    @pytest.fixture
    def app(self, tmp_path, monkeypatch):
        import auth
        import manager_mod as M
        monkeypatch.setattr(M, "_admin_ip_allowed", lambda _ip: True, raising=False)
        monkeypatch.setattr(auth, "auth_mode", lambda: "required")
        manager_users_init_for_test(tmp_path)
        manager_users.STORE.create("op1", auth.scrypt_hash("op1pass1"), "operator")
        return M.app

    def _login(self, app, user, pw):
        c = app.test_client()
        assert c.post("/login", data={"username": user, "password": pw}).status_code == 302
        assert c.get("/api/me").status_code == 200
        return c

    def test_admin_reset_ends_the_users_sessions_only(self, app):
        admin = self._login(app, "llmadmin", "ci-admin-pw-1")
        op = self._login(app, "op1", "op1pass1")
        assert admin.patch("/api/admin/users/op1", json={"password": "brandnewpw"}).status_code == 200
        assert op.get("/api/me").status_code == 401
        assert admin.get("/api/me").status_code == 200
        self._login(app, "op1", "brandnewpw")

    def test_own_change_keeps_this_session_and_ends_the_others(self, app):
        here, other = self._login(app, "op1", "op1pass1"), self._login(app, "op1", "op1pass1")
        r = here.post("/api/account/password", json={"current_password": "op1pass1", "new_password": "op1pass2"})
        assert r.status_code == 200
        assert here.get("/api/me").status_code == 200
        assert other.get("/api/me").status_code == 401

    def test_admin_resetting_their_own_password_stays_signed_in(self, app):
        here, other = (self._login(app, "llmadmin", "ci-admin-pw-1") for _ in range(2))
        assert here.patch("/api/admin/users/llmadmin", json={"password": "brandnewpw"}).status_code == 200
        assert here.get("/api/me").status_code == 200
        assert other.get("/api/me").status_code == 401

    def test_role_change_does_not_end_the_session(self, app):
        op = self._login(app, "op1", "op1pass1")
        manager_users.STORE.set_role("op1", "admin")
        assert op.get("/api/me").get_json()["role"] == "admin"

    def test_ended_session_leaves_the_browser_cookie_alone(self, app):
        import auth
        op = self._login(app, "op1", "op1pass1")
        manager_users.STORE.set_password("op1", auth.scrypt_hash("elsewhere1"))
        r = op.get("/api/me")
        assert r.status_code == 401 and "Set-Cookie" not in r.headers

    def test_response_in_flight_during_a_change_does_not_resend_the_old_cookie(self, app, monkeypatch):
        import auth
        op = self._login(app, "op1", "op1pass1")
        assert "Set-Cookie" in op.get("/api/me").headers
        view = app.view_functions["whoami"]

        def changed_meanwhile():
            manager_users.STORE.set_password("op1", auth.scrypt_hash("elsewhere1"))
            return view()
        monkeypatch.setitem(app.view_functions, "whoami", changed_meanwhile)
        r = op.get("/api/me")
        assert r.status_code == 200 and "Set-Cookie" not in r.headers

    def test_login_page_shows_the_sign_in_form_to_an_ended_session(self, app):
        import auth
        op = self._login(app, "op1", "op1pass1")
        manager_users.STORE.set_temporary("op1", auth.scrypt_hash("temp-pw-1234"))
        assert b"/api/account/password" not in op.get("/login").data

    def _tool_status(self, app, user, pw, change):
        import manager_mod as M
        import auth
        self._login(app, user, pw)
        u = manager_users.STORE.get(user)
        ticket = M._issue_tool_ticket("openclaw", user, u["role"], auth.password_stamp(u))
        with app.test_request_context(f"/proxy/openclaw/?tool_ticket={ticket}"):
            value = M._exchange_tool_ticket(ticket).headers["Set-Cookie"].split(";")[0].split("=", 1)[1]
        change()
        with app.test_request_context("/proxy/openclaw/", headers={"Cookie": f"{M._TOOL_COOKIE}={value}"}):
            return M._tool_cookie_claims()

    def test_tool_cookie_follows_the_user(self, app):
        import auth
        S = manager_users.STORE
        assert self._tool_status(app, "op1", "op1pass1", lambda: None) == ("op1", "operator")
        assert self._tool_status(app, "op1", "op1pass1", lambda: S.set_role("op1", "admin")) == ("op1", "admin")
        assert self._tool_status(app, "op1", "op1pass1",
                                 lambda: S.set_password("op1", auth.scrypt_hash("op1pass2"))) is None
        assert self._tool_status(app, "op1", "op1pass2", lambda: S.set_disabled("op1", True)) is None
        S.set_disabled("op1", False)
        assert self._tool_status(app, "op1", "op1pass2", lambda: S.retire(
            lambda h: auth.scrypt_verify("op1pass2", h))) is None
        S.set_password("op1", auth.scrypt_hash("op1pass3"))
        after_delete = self._tool_status(app, "op1", "op1pass3", lambda: S.delete("op1"))
        assert after_delete is None

    def test_tool_ticket_route_ties_the_ticket_to_the_session(self, app, monkeypatch):
        import auth
        import manager_mod as M
        monkeypatch.setattr(M, "_tools_ports", lambda: (5447, 5448))
        seen = []
        real = M._issue_tool_ticket
        monkeypatch.setattr(M, "_issue_tool_ticket", lambda *a: seen.append(a[-1]) or real(*a))
        c = self._login(app, "llmadmin", "ci-admin-pw-1")
        assert c.get("/api/tool-ticket?tool=openclaw").status_code == 200
        monkeypatch.setattr(auth, "auth_mode", lambda: "disabled")
        assert c.get("/api/tool-ticket?tool=openclaw").status_code == 200
        assert seen == [auth.password_stamp(manager_users.STORE.get("llmadmin")), None]

    def test_tool_cookie_from_an_older_release_is_refused(self, app):
        import time
        import manager_mod as M
        old = M._sign_tool_claims({"u": "op1", "r": "admin", "e": int(time.time()) + 60}, b"tool-cookie-key")
        with app.test_request_context("/proxy/openclaw/", headers={"Cookie": f"{M._TOOL_COOKIE}={old}"}):
            assert M._tool_cookie_claims() is None

    def test_tool_ticket_from_an_older_release_is_refused(self, app):
        import time
        import manager_mod as M
        old = M._sign_tool_claims({"t": "openclaw", "u": "op1", "r": "admin", "n": "old",
                                   "e": int(time.time()) + 60}, b"tool-ticket-key")
        assert M._consume_tool_ticket(old) is None

    def test_tool_cookie_issued_without_a_sign_in_ends_with_that_mode(self, app, monkeypatch):
        import auth
        import manager_mod as M
        monkeypatch.setattr(auth, "auth_mode", lambda: "disabled")
        ticket = M._issue_tool_ticket("openclaw", "", "admin")
        with app.test_request_context(f"/proxy/openclaw/?tool_ticket={ticket}"):
            value = M._exchange_tool_ticket(ticket).headers["Set-Cookie"].split(";")[0].split("=", 1)[1]
        with app.test_request_context("/proxy/openclaw/", headers={"Cookie": f"{M._TOOL_COOKIE}={value}"}):
            assert M._tool_cookie_claims() == ("", "admin")
            monkeypatch.setattr(auth, "auth_mode", lambda: "required")
            assert M._tool_cookie_claims() is None

    def test_session_without_a_password_stamp_is_ended(self, app):
        c = app.test_client()
        with c.session_transaction() as sess:
            sess.update(auth_ok=True, user="op1", role="operator")
        assert c.get("/api/me").status_code == 401

    def test_create_says_what_a_username_may_contain(self, app):
        admin = self._login(app, "llmadmin", "ci-admin-pw-1")
        r = admin.post("/api/admin/users", json={"username": ".bob", "password": "longenough"})
        assert r.status_code == 400 and "not starting with a dot" in r.get_json()["error"]

    def test_login_page_with_a_destination_does_not_resend_an_ended_session(self, app):
        import auth
        op = self._login(app, "op1", "op1pass1")
        manager_users.STORE.set_password("op1", auth.scrypt_hash("elsewhere1"))
        assert "Set-Cookie" not in op.get("/login?next=/companion").headers
        r = op.post("/login?next=/companion", data={"username": "op1", "password": "elsewhere1"})
        assert r.headers["Location"].endswith("/companion")
        assert op.get("/api/me").status_code == 200

    def test_signed_in_request_reads_the_user_store_once_more_only_after_a_save(self, app, monkeypatch):
        op = self._login(app, "op1", "op1pass1")
        reads = []
        real = manager_users.UserStore.get
        monkeypatch.setattr(manager_users.UserStore, "get", lambda s, u: reads.append(u) or real(s, u))
        assert "Set-Cookie" in op.get("/api/layout").headers
        assert len(reads) == 2  # role and temporary-password checks in the gate
