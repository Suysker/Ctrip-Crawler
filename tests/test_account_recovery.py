"""Mixed collection failures preserve bounded account switching across restarts."""
import copy

import pytest

from test_runner import app_module, config, successful_worker


def scenario(tmp_path, failures, *, rounds=1):
    app = app_module()
    accounts = [{"alias": alias, "username": "fixture-" + alias, "password": "fixture-password"}
                for alias in ("account_1", "account_2")]
    cfg = dict(config(app, tmp_path, accounts), auto_recovery_rounds=rounds,
               auto_recovery_cooldown=0.001, retry_delays=[0.01, 0.01])
    app.FileStore(tmp_path, "fixed").create({
        "run_id": "fixed", "cities": [{"name": "Origin", "code": "AAA"},
                                     {"name": "Destination", "code": "BBB"}],
        "dates": ["2099-01-01"], "options": {"direct_flight": True}, "config": app.public_config(cfg),
    })
    pending, calls = list(failures), []
    base = successful_worker(app, [])

    class Worker(base):
        def __init__(self, cfg, identity, state, **kwargs):
            super().__init__(cfg, identity, state, **kwargs)
            self.alias = kwargs["alias"]

        def call(self, kind, value, **kwargs):
            if kind == "collect":
                code = pending.pop(0) if pending else None
                calls.append((value["task"]["index"], self.alias, code))
                if code:
                    raise app.CrawlerError(code, "Controlled collection failure")
            return super().call(kind, value, **kwargs)

    return app, cfg, Worker, calls


@pytest.mark.parametrize("code", ["challenge", "needs_auth", "credentials_invalid", "account_disabled"])
def test_exhausted_mixed_failures_use_one_bounded_round_for_another_account(tmp_path, code):
    app, cfg, worker, calls = scenario(tmp_path, ["memory_limit", "memory_limit", code])
    runner = app.Runner(cfg, worker_factory=worker)
    waits = []
    wait = runner._wait_until

    def observe_wait(value):
        if runner.control.get("current", {}).get("automatic_recoveries"):
            waits.append(copy.deepcopy(runner.control))
        wait(value)

    runner._wait_until = observe_wait
    assert runner.run(run_id="fixed") == 0
    assert calls[:4] == [(0, "account_1", "memory_limit"), (0, "account_1", "memory_limit"),
                         (0, "account_1", code), (0, "account_2", None)]
    waiting = waits[0]
    current = waiting["current"]
    assert current["attempt_count"] == 3 and current["max_attempts"] == 6
    assert current["work_used"] >= 0.02 and current["extra_work_budget"] == 300
    assert "account_1" in waiting["blocked_accounts"]
    assert "account_1" in waiting["auth_used_aliases"]
    record, = current["automatic_recoveries"]
    assert record["error_code"] == code
    assert record["old_max_attempts"] == 3 and record["new_max_attempts"] == 6
    receipt = next(app.read_json(path) for path in tmp_path.rglob("*.meta.json")
                   if app.read_json(path)["task_index"] == 0)
    assert receipt["automatic_recoveries"] == current["automatic_recoveries"]
    assert receipt["account_alias"] == "account_2"


@pytest.mark.parametrize("failures,rounds", [
    (["memory_limit", "memory_limit", "challenge"], 0),
    (["memory_limit", "challenge", "challenge"], 1),
])
def test_no_round_or_no_available_account_does_not_expand_the_task(tmp_path, failures, rounds):
    app, cfg, worker, calls = scenario(tmp_path, failures, rounds=rounds)
    for _ in range(2):
        with pytest.raises(app.CrawlerError) as caught:
            app.Runner(cfg, worker_factory=worker).run(run_id="fixed")
        assert caught.value.code == "task_exhausted"
    state = app.read_json(tmp_path / ".runs/fixed/progress.json")
    assert len(calls) == 3
    assert state["current"]["max_attempts"] == 3
    assert not state["current"].get("automatic_recoveries")


@pytest.mark.parametrize("stop_at", ["before_mark", "after_mark", "after_mark_legacy", "after_grant"])
def test_account_recovery_restart_reuses_mark_and_one_durable_grant(tmp_path, stop_at):
    app, cfg, worker, calls = scenario(tmp_path, ["memory_limit", "memory_limit", "challenge"])
    runner = app.Runner(cfg, worker_factory=worker)
    mark = runner._mark_account
    wait = runner._wait_until

    def interrupted_mark(*args, **kwargs):
        if stop_at == "before_mark":
            raise KeyboardInterrupt
        mark(*args, **kwargs)
        if stop_at in ("after_mark", "after_mark_legacy"):
            raise KeyboardInterrupt

    def interrupted_wait(value):
        if stop_at == "after_grant" and runner.control.get("current", {}).get("automatic_recoveries"):
            raise KeyboardInterrupt
        wait(value)

    runner._mark_account = interrupted_mark
    runner._wait_until = interrupted_wait
    with pytest.raises(KeyboardInterrupt):
        runner.run(run_id="fixed")
    plan_before = (tmp_path / ".runs/fixed/run.json").read_bytes()
    state = app.read_json(runner.control_path)
    pool_before = runner.pool.record("account_1")
    if stop_at == "after_mark_legacy":
        state["last_error"].pop("account_failure", None)
        app.atomic_json(runner.control_path, state)
    resumed = app.Runner(cfg, worker_factory=worker)
    assert resumed.run(run_id="fixed") == 0
    assert (tmp_path / ".runs/fixed/run.json").read_bytes() == plan_before
    assert calls[3] == (0, "account_2", None)
    pool_after = resumed.pool.record("account_1")
    if stop_at != "before_mark":
        assert pool_after["pool_revision"] == pool_before["pool_revision"]
        assert pool_after["cooldown_until"] == pool_before["cooldown_until"]
    receipt = next(app.read_json(path) for path in tmp_path.rglob("*.meta.json")
                   if app.read_json(path)["task_index"] == 0)
    assert len(receipt["automatic_recoveries"]) == 1
    assert receipt["automatic_recoveries"][0]["new_max_attempts"] == 6


def test_explicit_login_after_failure_before_mark_is_not_undone_by_replay(tmp_path):
    app, cfg, worker, calls = scenario(tmp_path, ["memory_limit", "memory_limit", "challenge"])
    runner = app.Runner(cfg, worker_factory=worker)

    def interrupted_mark(*args, **kwargs):
        raise KeyboardInterrupt

    runner._mark_account = interrupted_mark
    with pytest.raises(KeyboardInterrupt):
        runner.run(run_id="fixed")
    snapshot = runner.pool.load_session("account_1")
    snapshot["session_revision"] += 1
    runner.pool.commit_session("account_1", snapshot, explicit_auth=True, auth_id="fixture-later-login")
    authenticated = runner.pool.record("account_1")
    resumed = app.Runner(cfg, worker_factory=worker)
    with pytest.raises(app.CrawlerError) as caught:
        resumed.run(run_id="fixed")
    assert caught.value.code == "task_exhausted"
    record = resumed.pool.record("account_1")
    assert record["state"] == "ready"
    assert record["pool_revision"] == authenticated["pool_revision"]
    assert record["cooldown_until"] is None
    assert len(calls) == 3


@pytest.mark.parametrize("manual", [False, True])
def test_interrupted_mark_is_restored_before_dispatch_even_with_remaining_budget(tmp_path, manual):
    failures = ["memory_limit", "memory_limit", "challenge"] if manual else ["challenge"]
    app, cfg, worker, calls = scenario(tmp_path, failures)
    runner = app.Runner(cfg, worker_factory=worker)

    def interrupted_mark(*args, **kwargs):
        raise KeyboardInterrupt

    runner._mark_account = interrupted_mark
    with pytest.raises(KeyboardInterrupt):
        runner.run(run_id="fixed")
    kwargs = {"retry_current": "0:3", "recovery_reason": "Controlled fixture repaired"} if manual else {}
    assert app.Runner(cfg, worker_factory=worker).run(resume="fixed", **kwargs) == 0
    assert calls[len(failures)] == (0, "account_2", None)


@pytest.mark.parametrize("stop_before_switch", [False, True])
def test_failed_manual_auth_does_not_hide_the_completed_account_switch(tmp_path, stop_before_switch):
    app, cfg, base, calls = scenario(tmp_path, ["memory_limit", "memory_limit", "challenge"])
    cfg["challenge_policy"] = "wait_then_switch"
    pool = app.AccountPool(tmp_path, cfg["accounts"])
    pool.commit_session("account_1", {"session_identity_id": "fixture-account-1", "session_revision": 0,
        "identity": {"fixture": "stable"}, "state": {"cookies": []}}, explicit_auth=True, auth_id="fixture-initial")

    class Worker(base):
        def call(self, kind, value, **kwargs):
            if kind == "auth" and self.alias == "account_1":
                raise app.CrawlerError("auth_failed", "Controlled unsuccessful manual verification")
            return super().call(kind, value, **kwargs)

    runner = app.Runner(cfg, worker_factory=Worker)
    if stop_before_switch:
        authenticate = runner._authenticate

        def interrupted_auth(**kwargs):
            try:
                return authenticate(**kwargs)
            except app.CrawlerError as error:
                if error.code == "auth_failed":
                    raise KeyboardInterrupt
                raise

        runner._authenticate = interrupted_auth
        with pytest.raises(KeyboardInterrupt):
            runner.run(run_id="fixed")
        runner = app.Runner(cfg, worker_factory=Worker)
    assert runner.run(run_id="fixed") == 0
    assert calls[3] == (0, "account_2", None)
    assert runner.pool.record("account_1")["reason"] == "auth_failed"
    receipt = next(app.read_json(path) for path in tmp_path.rglob("*.meta.json")
                   if app.read_json(path)["task_index"] == 0)
    assert len(receipt["automatic_recoveries"]) == 1
    assert receipt["automatic_recoveries"][0]["error_code"] == "auth_failed"


@pytest.mark.parametrize("key,value", [("task_index", 99), ("attempt_id", "unrelated")])
def test_stale_account_failure_cannot_mark_or_expand_current_task(tmp_path, key, value):
    app, cfg, worker, calls = scenario(tmp_path, ["memory_limit", "memory_limit", "challenge"])
    runner = app.Runner(cfg, worker_factory=worker)

    def interrupted_mark(*args, **kwargs):
        raise KeyboardInterrupt

    runner._mark_account = interrupted_mark
    with pytest.raises(KeyboardInterrupt):
        runner.run(run_id="fixed")
    state = app.read_json(runner.control_path)
    state["last_error"][key] = value
    app.atomic_json(runner.control_path, state)
    with pytest.raises(app.CrawlerError) as caught:
        app.Runner(cfg, worker_factory=worker).run(run_id="fixed")
    assert caught.value.code == "task_exhausted"
    assert len(calls) == 3
    assert app.AccountPool(tmp_path, cfg["accounts"]).record("account_1")["state"] == "ready"
