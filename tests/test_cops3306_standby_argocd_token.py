"""COPS-3306 - the standby replica must keep its ArgoCD JWT fresh.

Both replicas log in at startup, but only the leader ran the proactive
refresh in main_iteration(). The standby serves JFrog webhooks locally, so
once its startup token expired every such webhook failed with
"token is expired". These tests cover the standby periodic refresh, its
failure backoff, the single reactive retry on expiry in
discover_path_app_map() and _jfrog_hard_refresh(), concurrent refresh
deduplication, and that 403 / permission-denied errors are never retried.
"""
import json
import os
import sys
import threading
import time
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
os.environ.setdefault("BB_USER", "t")
os.environ.setdefault("BB_TOKEN", "t")
os.environ.setdefault("ARGOCD_PASS", "t")
import diff_preview as m  # noqa: E402
import logsink  # noqa: E402

EXPIRED = ('{"level":"fatal","msg":"rpc error: code = Unauthenticated desc = '
           'invalid session: token is expired"}')
DENIED = 'rpc error: code = PermissionDenied desc = permission denied'

APPS = [{
    "metadata": {"name": "pv-synth-a-ms", "namespace": "argocd",
                 "annotations": {"argocd.argoproj.io/manifest-generate-paths":
                                 "/appspace/micro-services/pv-synth-a"}},
    "spec": {"project": "appspace-dev",
             "sources": [{"chart": "appspace-ms", "targetRevision": "1.0.0-dev"}]},
}]


@pytest.fixture(autouse=True)
def token_state(monkeypatch):
    monkeypatch.setattr(m, "_argocd_token", "old-token", raising=False)
    # An expired session means the token was issued long ago.
    monkeypatch.setattr(m, "_argocd_token_ts",
                        time.monotonic() - m.ARGOCD_TOKEN_TTL - 10,
                        raising=False)
    monkeypatch.setattr(m, "_argocd_token_refresh_retry_at", 0.0, raising=False)
    monkeypatch.setattr(m, "_argocd_token_reactive_retry_at", 0.0, raising=False)
    monkeypatch.setattr(m, "_consecutive_login_fails", 0, raising=False)
    monkeypatch.setattr(m, "_path_map_cache", {}, raising=False)
    monkeypatch.setattr(m, "_path_map_ts", 0.0, raising=False)
    monkeypatch.setattr(logsink, "log", lambda *a, **k: None)
    # monkeypatch restores these after each test, so a rebuild done here
    # cannot leak app maps into later test modules.
    for name in ("_app_chart_map", "_app_chart_revision_map",
                 "_app_chart_registry_map", "_app_value_files_map",
                 "_app_namespace_map", "_app_repo_map", "_repo_path_maps",
                 "_app_project_map", "_path_map_count",
                 "_path_map_app_count"):
        if hasattr(m, name):
            monkeypatch.setattr(m, name, getattr(m, name))
    yield


def _stale(monkeypatch):
    # Relative to monotonic(): see the uptime caveat in
    # tests/test_coverage_deep_branches.py.
    monkeypatch.setattr(m, "_argocd_token_ts",
                        time.monotonic() - m.ARGOCD_TOKEN_TTL - 10)


def _login_sets(monkeypatch, new_token="new-token", fail=False):
    calls = []

    def login():
        calls.append(1)
        if fail:
            m._consecutive_login_fails += 1
            raise RuntimeError("session api down")
        m._argocd_token = new_token
        m._argocd_token_ts = time.monotonic()
    monkeypatch.setattr(m, "argocd_login", login)
    return calls


class _Elector:
    def __init__(self, leading):
        self.leading = leading

    def is_leader(self):
        return self.leading

    def start(self):
        pass

    def release(self):
        pass


def _run_standby_passes(monkeypatch, passes):
    """Run main() as standby for exactly `passes` loop passes."""
    monkeypatch.setattr(
        m, "_start_health_server",
        lambda *a, **k: type("S", (), {"shutdown": lambda self: None})())
    monkeypatch.setattr(m, "_start_heartbeat", lambda: None)
    monkeypatch.setattr(m, "OCI_USER", "user")
    monkeypatch.setattr(m, "OCI_PASS", "secret")
    monkeypatch.setattr(m, "_start_oci_selfcheck_loop", lambda: None)
    monkeypatch.setattr(m, "_startup_argocd_login", lambda: None)
    monkeypatch.setattr(m, "_make_leader_elector", lambda: _Elector(False))
    monkeypatch.setattr(m, "main_iteration", lambda: None)
    state = {"n": 0}

    class Wake:
        def wait(self, timeout=None):
            state["n"] += 1
            if state["n"] >= passes:
                m._shutdown = True
            return False

        def clear(self):
            pass
    monkeypatch.setattr(m, "_wake", Wake())
    saved = m._shutdown
    saved_leader = m._leader
    m._shutdown = False
    try:
        m.main()
    finally:
        # main() stores the elector in the module global _leader; leaving a
        # standby elector there would make later tests skip comment writes.
        m._shutdown = saved
        m._leader = saved_leader


# a) standby periodic refresh -------------------------------------------

def test_standby_loop_refreshes_stale_token(monkeypatch):
    _stale(monkeypatch)
    logins = _login_sets(monkeypatch)
    _run_standby_passes(monkeypatch, 3)
    assert len(logins) == 1, "standby refreshes once, then the token is fresh"
    assert m._argocd_token == "new-token"


def test_standby_loop_leaves_fresh_token_alone(monkeypatch):
    monkeypatch.setattr(m, "_argocd_token_ts", time.monotonic())
    logins = _login_sets(monkeypatch)
    _run_standby_passes(monkeypatch, 3)
    assert logins == []


def test_leader_main_iteration_still_refreshes(monkeypatch):
    monkeypatch.setattr(m, "_prune_helm_cache", lambda: None)
    monkeypatch.setattr(m, "_touch_progress", lambda: None)
    _stale(monkeypatch)
    logins = _login_sets(monkeypatch)
    monkeypatch.setattr(m, "discover_path_app_map", lambda: {"p": ["a"]})
    monkeypatch.setattr(m, "get_open_prs", lambda repo=None: [])
    try:
        m.main_iteration()
    except Exception:
        pass
    assert len(logins) >= 1


# b) standby backoff ------------------------------------------------------

def test_standby_failed_refresh_backs_off_and_keeps_token(monkeypatch):
    _stale(monkeypatch)
    logins = _login_sets(monkeypatch, fail=True)
    _run_standby_passes(monkeypatch, 5)
    assert len(logins) == 1, "a failed standby refresh must not retry every 5s pass"
    assert m._argocd_token == "old-token"
    assert m._consecutive_login_fails < m.LOGIN_FAIL_THRESHOLD


def test_standby_retries_after_backoff_window(monkeypatch):
    _stale(monkeypatch)
    logins = _login_sets(monkeypatch, fail=True)
    assert m._refresh_argocd_token_if_due(standby=True) is False
    assert m._refresh_argocd_token_if_due(standby=True) is False
    assert len(logins) == 1
    monkeypatch.setattr(
        m, "_argocd_token_refresh_retry_at", time.monotonic() - 1)
    m._refresh_argocd_token_if_due(standby=True)
    assert len(logins) == 2


def test_leader_refresh_failure_is_not_gated_by_standby_backoff(monkeypatch):
    _stale(monkeypatch)
    logins = _login_sets(monkeypatch, fail=True)
    m._refresh_argocd_token_if_due(standby=True)
    m._refresh_argocd_token_if_due()
    assert len(logins) == 2


# d) concurrent deduplication --------------------------------------------

def test_concurrent_proactive_refresh_logs_in_once(monkeypatch):
    _stale(monkeypatch)
    calls = []

    def slow_login():
        calls.append(1)
        time.sleep(0.2)
        m._argocd_token = "new-token"
        m._argocd_token_ts = time.monotonic()
    monkeypatch.setattr(m, "argocd_login", slow_login)
    threads = [threading.Thread(target=m._refresh_argocd_token_if_due,
                                kwargs={"standby": bool(i % 2)})
               for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(calls) == 1


def test_concurrent_reactive_renew_logs_in_once(monkeypatch):
    calls = []

    def slow_login():
        calls.append(1)
        time.sleep(0.2)
        m._argocd_token = "new-token"
    monkeypatch.setattr(m, "argocd_login", slow_login)
    results = []
    threads = [threading.Thread(
        target=lambda: results.append(
            m._renew_argocd_token_after_expiry("old-token")))
        for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(calls) == 1
    assert results == [True] * 8


# c) reactive single retry ------------------------------------------------

def _fake_run(monkeypatch, outcomes, record):
    """subprocess.run stub: outcomes is a list of (rc, stderr, stdout)."""
    seq = list(outcomes)

    def run(cmd, **kw):
        record.append((kw.get("env") or {}).get("ARGOCD_AUTH_TOKEN"))
        rc, err, out = seq.pop(0) if len(seq) > 1 else seq[0]
        return SimpleNamespace(returncode=rc, stderr=err, stdout=out)
    monkeypatch.setattr(m.subprocess, "run", run)


def test_discover_retries_once_after_expired_token(monkeypatch):
    logins = _login_sets(monkeypatch)
    seen = []
    _fake_run(monkeypatch, [(1, EXPIRED, ""), (0, "", json.dumps(APPS))], seen)
    result = m.discover_path_app_map()
    assert "pv-synth-a-ms" in json.dumps(result)
    assert len(logins) == 1
    assert seen == ["old-token", "new-token"]


def test_discover_retries_only_once_when_still_expired(monkeypatch):
    logins = _login_sets(monkeypatch)
    seen = []
    _fake_run(monkeypatch, [(1, EXPIRED, "")], seen)
    with pytest.raises(RuntimeError, match="app list failed"):
        m.discover_path_app_map()
    assert len(seen) == 2
    assert len(logins) == 1


def test_discover_reuses_token_renewed_by_another_thread(monkeypatch):
    logins = _login_sets(monkeypatch)
    seen = []

    def run(cmd, **kw):
        tok = (kw.get("env") or {}).get("ARGOCD_AUTH_TOKEN")
        seen.append(tok)
        if tok == "old-token":
            m._argocd_token = "other-thread-token"
            return SimpleNamespace(returncode=1, stderr=EXPIRED, stdout="")
        return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps(APPS))
    monkeypatch.setattr(m.subprocess, "run", run)
    m.discover_path_app_map()
    assert logins == [], "token already renewed elsewhere: no second login"
    assert seen == ["old-token", "other-thread-token"]


def test_discover_raises_when_renewal_login_fails(monkeypatch):
    _login_sets(monkeypatch, fail=True)
    seen = []
    _fake_run(monkeypatch, [(1, EXPIRED, "")], seen)
    with pytest.raises(RuntimeError, match="app list failed"):
        m.discover_path_app_map()
    assert len(seen) == 1


def _jfrog_env(monkeypatch):
    monkeypatch.setattr(m, "_app_chart_map", {"pv-synth-a-ms": "appspace-ms"})
    monkeypatch.setattr(m, "_app_chart_revision_map",
                        {"pv-synth-a-ms": "1.0.0-dev"})
    monkeypatch.setattr(m, "_app_project_map", {"pv-synth-a-ms": "appspace-dev"})
    monkeypatch.setattr(m, "discover_path_app_map", lambda: {"p": ["x"]})


def test_jfrog_hard_refresh_retries_once_after_expired_token(monkeypatch):
    _jfrog_env(monkeypatch)
    logins = _login_sets(monkeypatch)
    seen = []
    _fake_run(monkeypatch, [(1, EXPIRED, ""), (0, "", "")], seen)
    m._jfrog_hard_refresh("appspace-ms", "1.0.0-dev")
    assert len(logins) == 1
    assert seen == ["old-token", "new-token"]


def test_jfrog_hard_refresh_retries_only_once(monkeypatch):
    _jfrog_env(monkeypatch)
    logins = _login_sets(monkeypatch)
    seen = []
    _fake_run(monkeypatch, [(1, EXPIRED, "")], seen)
    m._jfrog_hard_refresh("appspace-ms", "1.0.0-dev")
    assert len(seen) == 2
    assert len(logins) == 1


# e) no retry on 403 ------------------------------------------------------

def test_discover_does_not_retry_permission_denied(monkeypatch):
    logins = _login_sets(monkeypatch)
    seen = []
    _fake_run(monkeypatch, [(1, DENIED, "")], seen)
    with pytest.raises(RuntimeError, match="app list failed"):
        m.discover_path_app_map()
    assert len(seen) == 1
    assert logins == []


def test_jfrog_hard_refresh_does_not_retry_permission_denied(monkeypatch):
    _jfrog_env(monkeypatch)
    logins = _login_sets(monkeypatch)
    seen = []
    _fake_run(monkeypatch, [(1, DENIED, "")], seen)
    m._jfrog_hard_refresh("appspace-ms", "1.0.0-dev")
    assert len(seen) == 1
    assert logins == []


@pytest.mark.parametrize("text,expected", [
    (EXPIRED, True),
    ("rpc error: code = Unauthenticated desc = invalid session", True),
    (DENIED, False),
    ("403 Forbidden", False),
    ("permission denied: unauthenticated", False),
    ("connection refused", False),
    ("", False),
])
def test_error_classification(text, expected):
    assert m._argocd_error_is_expired_token(text) is expected


def test_concurrent_reactive_renew_failure_logs_in_once(monkeypatch):
    calls = []

    def failing_login():
        calls.append(1)
        time.sleep(0.1)
        m._consecutive_login_fails += 1
        raise RuntimeError("session api down")
    monkeypatch.setattr(m, "argocd_login", failing_login)
    results = []
    threads = [threading.Thread(
        target=lambda: results.append(
            m._renew_argocd_token_after_expiry("old-token")))
        for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(calls) == 1, "failed reactive re-login must back off"
    assert results == [False] * 8
    assert m._consecutive_login_fails < m.LOGIN_FAIL_THRESHOLD


def test_reactive_renew_retries_after_backoff_window(monkeypatch):
    calls = _login_sets(monkeypatch, fail=True)
    assert m._renew_argocd_token_after_expiry("old-token") is False
    assert m._renew_argocd_token_after_expiry("old-token") is False
    assert len(calls) == 1
    monkeypatch.setattr(m, "_argocd_token_reactive_retry_at",
                        time.monotonic() - 1)
    m._renew_argocd_token_after_expiry("old-token")
    assert len(calls) == 2


def test_reactive_backoff_does_not_hide_token_renewed_elsewhere(monkeypatch):
    calls = _login_sets(monkeypatch, fail=True)
    assert m._renew_argocd_token_after_expiry("old-token") is False
    monkeypatch.setattr(m, "_argocd_token", "fresh-from-proactive")
    assert m._renew_argocd_token_after_expiry("old-token") is True
    assert len(calls) == 1


def test_snapshot_does_not_wait_for_login_in_progress(monkeypatch):
    """The rebuild runs under _path_map_lock, so its token read must not
    block behind a login that holds the token lock."""
    started = threading.Event()
    release = threading.Event()

    def slow_login():
        started.set()
        release.wait(5)
        m._argocd_token = "new-token"
    monkeypatch.setattr(m, "argocd_login", slow_login)
    t = threading.Thread(target=m._renew_argocd_token_after_expiry,
                         args=("old-token",))
    t.start()
    assert started.wait(5)
    try:
        t0 = time.monotonic()
        with m._path_map_lock:
            m._argocd_env_for_call()
        assert time.monotonic() - t0 < 1.0
    finally:
        release.set()
        t.join()


def test_fresh_token_rejected_as_expired_does_not_relogin(monkeypatch):
    logins = _login_sets(monkeypatch)
    monkeypatch.setattr(m, "_argocd_token_ts", time.monotonic())
    assert m._renew_argocd_token_after_expiry("old-token") is False
    assert logins == []


def test_failed_standby_refresh_also_cools_down_reactive_renew(monkeypatch):
    _stale(monkeypatch)
    calls = _login_sets(monkeypatch, fail=True)
    m._refresh_argocd_token_if_due(standby=True)
    assert m._renew_argocd_token_after_expiry("old-token") is False
    assert len(calls) == 1


def test_env_for_call_matches_token_used(monkeypatch):
    env, tok = m._argocd_env_for_call()
    assert tok == "old-token" and env["ARGOCD_AUTH_TOKEN"] == "old-token"
    monkeypatch.setattr(m, "_argocd_token", "")
    monkeypatch.setenv("ARGOCD_AUTH_TOKEN", "inherited")
    env, tok = m._argocd_env_for_call()
    assert tok == "" and "ARGOCD_AUTH_TOKEN" not in env
