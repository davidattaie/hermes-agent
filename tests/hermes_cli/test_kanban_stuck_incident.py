"""Durable, one-per-episode dispatcher escalation (t_6b710339)."""
import asyncio
from argparse import Namespace

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as dispatch


@pytest.fixture(autouse=True)
def seed_card():
    """One spawnable ready card: an episode with nothing to name raises nothing."""
    with kbc.connect_closing() as conn:
        return kb.create_task(conn, title="seed", assignee="default")


def incidents():
    with kbc.connect_closing(kb.kanban_home() / "kanban.db") as conn:
        return conn.execute(
            "SELECT * FROM tasks WHERE idempotency_key LIKE 'dispatcher-stuck:%'"
        ).fetchall()


def tick(**kwargs):
    return dispatch.note_stuck_tick(
        board="default", ready_pending=True, spawned=False,
        results=[dispatch.DispatchResult(respawn_guarded=[("t_wait", "active_pr")])],
        **kwargs,
    )


def test_threshold_and_no_duplicate():
    from datetime import UTC, datetime
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="waiting", assignee="default")
    for _ in range(11):
        tick()
    assert incidents() == []
    tick()
    rows = incidents()
    assert len(rows) == 1
    assert rows[0]["assignee"] == "olly"
    assert rows[0]["status"] == "ready"
    assert tid in rows[0]["body"]
    timestamp = rows[0]["body"].split("First stuck (UTC): ")[1].splitlines()[0]
    assert datetime.fromisoformat(timestamp).tzinfo == UTC
    assert "active_pr=1" in rows[0]["body"]
    assert "12 consecutive ticks" in rows[0]["body"]
    for _ in range(20):
        tick()
    assert len(incidents()) == 1


def ready_card(title):
    with kbc.connect_closing() as conn:
        return kb.create_task(conn, title=title, assignee="default")


def close_incidents():
    with kbc.connect_closing() as conn, kbc.write_txn(conn):
        conn.execute("UPDATE tasks SET status='done' WHERE idempotency_key LIKE 'dispatcher-stuck:%'")


def ticks(n, result=None, **kwargs):
    for _ in range(n):
        dispatch.note_stuck_tick(
            board="default", ready_pending=kwargs.get("ready_pending", True),
            spawned=kwargs.get("spawned", False),
            results=[result or dispatch.DispatchResult(respawn_guarded=[("t_wait", "active_pr")])],
        )


def test_own_spawn_does_not_reraise_the_same_stuck_card():
    """The incident card's own spawn resets the episode; that must not loop."""
    ready_card("held")
    ticks(12)
    ticks(1, spawned=True)
    ticks(30)
    assert len(incidents()) == 1
    close_incidents()
    ticks(1, spawned=True)
    ticks(30)
    assert len(incidents()) == 1


def test_real_recovery_reports_a_relapse(seed_card):
    ticks(12)
    close_incidents()
    with kbc.connect_closing() as conn, kbc.write_txn(conn):
        conn.execute("UPDATE tasks SET status='blocked' WHERE id = ?", (seed_card,))
    ticks(1, ready_pending=False)
    with kbc.connect_closing() as conn, kbc.write_txn(conn):
        conn.execute("UPDATE tasks SET status='ready' WHERE id = ?", (seed_card,))
    ticks(12)
    assert len(incidents()) == 2


def test_open_incident_suppresses_a_new_stuck_card_until_closed():
    ready_card("held")
    ticks(12)
    newer = ready_card("also held")
    ticks(1, spawned=True)
    ticks(20)
    assert len(incidents()) == 1
    close_incidents()
    ticks(1)
    assert len(incidents()) == 2
    assert newer in incidents()[1]["body"]
    assert incidents()[0]["id"] not in incidents()[1]["body"]


def test_capacity_wait_is_not_stuck():
    ticks(40, result=dispatch.DispatchResult(capacity_full=True))
    assert incidents() == []


def test_per_profile_cap_wait_is_not_stuck(seed_card):
    ticks(40, result=dispatch.DispatchResult(skipped_per_profile_capped=[(seed_card, "default", 1)]))
    assert incidents() == []


def test_capped_cards_are_not_reported_as_stuck(seed_card):
    held = ready_card("held")
    ticks(12, result=dispatch.DispatchResult(
        respawn_guarded=[(held, "active_pr")], skipped_per_profile_capped=[(seed_card, "default", 1)]))
    assert held in incidents()[0]["body"] and seed_card not in incidents()[0]["body"]


def test_capped_ticks_do_not_bank_toward_a_later_locked_tick(seed_card):
    ticks(100, result=dispatch.DispatchResult(skipped_per_profile_capped=[(seed_card, "default", 1)]))
    ticks(1, result=dispatch.DispatchResult(skipped_locked=True))
    assert incidents() == []


def test_episode_starts_only_when_there_is_a_card_to_name(seed_card):
    with kbc.connect_closing() as conn, kbc.write_txn(conn):
        conn.execute("UPDATE tasks SET status='done' WHERE id = ?", (seed_card,))
    ticks(100)
    ready_card("newly held")
    ticks(11)
    assert incidents() == []
    ticks(1)
    assert "12 consecutive ticks" in incidents()[0]["body"]


def test_incident_card_alone_raises_nothing(seed_card):
    """A stuck project board's card must not make the main board look stuck."""
    ticks(12)
    with kbc.connect_closing() as conn, kbc.write_txn(conn):
        conn.execute("UPDATE tasks SET status='done' WHERE id = ?", (seed_card,))
        conn.execute("UPDATE dispatcher_stuck_episodes SET ticks = 0, reported_incident = NULL, reported_ids = NULL")
    ticks(30)
    assert len(incidents()) == 1


def test_unspawnable_cards_do_not_defeat_the_repeat_window():
    ticks(12)
    close_incidents()
    with kbc.connect_closing() as conn:
        kb.create_task(conn, title="terminal lane", assignee="orion-cc")
        kb.create_task(conn, title="unrouted")
    ticks(1, spawned=True)
    ticks(30)
    assert len(incidents()) == 1


def test_false_empty_probe_keeps_the_repeat_window():
    ticks(12)
    close_incidents()
    ticks(1, ready_pending=False)
    ticks(30)
    assert len(incidents()) == 1


@pytest.mark.parametrize("caps", [dict(max_spawn=1), dict(max_in_progress=1)])
def test_dispatch_reports_capacity_full(caps):
    ready_card("running")
    with kbc.connect_closing() as conn, kbc.write_txn(conn):
        conn.execute("UPDATE tasks SET status='running', claim_lock='x'")
    with kbc.connect_closing() as conn:
        result = dispatch.DispatchResult()
        may_spawn, _ = dispatch._tick_spawn_budget(
            conn, result, max_spawn=caps.get("max_spawn"),
            max_in_progress=caps.get("max_in_progress"), board="default")
    assert (may_spawn, result.capacity_full) == (False, True)


def test_busy_board_does_not_hide_a_stuck_board(monkeypatch):
    from gateway import kanban_watchers as watchers
    from gateway.kanban_watchers_dispatcher import _KanbanDispatcher
    from hermes_cli.kanban_db_boards import create_board
    create_board("busy")
    class Runner(watchers.GatewayKanbanWatchersMixin):
        _running = True
        ticks = 0
        def _kanban_dispatcher_boot(self):
            return dict, kb, {}
        async def _sleep_between_ticks(self, interval):
            self.ticks += 1
            self._running = self.ticks < 12
    async def no_delay(*args):
        return None
    monkeypatch.setattr(watchers.asyncio, "sleep", no_delay)
    monkeypatch.setattr(watchers, "_kanban_dispatch_allowed", lambda: True)
    monkeypatch.setattr(watchers, "_resolve_auto_decompose_settings", lambda load: (False, 0))
    monkeypatch.setattr(dispatch, "reap_worker_zombies", list)
    monkeypatch.setattr(dispatch, "has_spawnable_ready", lambda conn: True)
    monkeypatch.setattr(_KanbanDispatcher, "_board_slugs", lambda self: ["default", "busy"])
    monkeypatch.setattr(_KanbanDispatcher, "tick_once_for_board", lambda self, slug: dispatch.DispatchResult(
        spawned=[("t_x", "olly", "/w")] if slug == "busy" else []))
    kb.init_db()
    asyncio.run(Runner()._kanban_dispatcher_watcher())
    assert [r["idempotency_key"].split(":")[1] for r in incidents()] == ["default"]


@pytest.mark.parametrize("reset", [dict(spawned=True), dict(ready_pending=False), dict(paused=True)])
def test_reset_then_new_episode(reset, monkeypatch):
    monkeypatch.setattr(dispatch.time, "time", lambda: 1000.0)
    for _ in range(12):
        tick()
    dispatch.note_stuck_tick(board="default", ready_pending=reset.get("ready_pending", True),
                             spawned=reset.get("spawned", False), paused=reset.get("paused", False))
    close_incidents()
    ready_card("newly stuck")
    for _ in range(11):
        tick()
    assert len(incidents()) == 1
    tick()
    rows = incidents()
    assert len(rows) == 2
    assert rows[0]["idempotency_key"] != rows[1]["idempotency_key"]


def test_restart_mid_episode_reuses_key(monkeypatch):
    import os
    import subprocess
    import sys
    for _ in range(6):
        tick()
    with kbc.connect_closing() as conn:
        started = conn.execute("SELECT started FROM dispatcher_stuck_episodes").fetchone()[0]
    env = dict(os.environ, HERMES_KANBAN_HOME=str(kb.kanban_home()))
    command = [sys.executable, "-c",
               "from hermes_cli.kanban_db_dispatch import note_stuck_tick; "
               "[note_stuck_tick(board='default', ready_pending=True, spawned=False) for _ in range(6)]"]
    subprocess.run(command, env=env, check=True, capture_output=True, text=True)
    row = incidents()[0]
    assert row["idempotency_key"] == f"dispatcher-stuck:default:{started}"
    subprocess.run(command, env=env, check=True, capture_output=True, text=True)
    assert len(incidents()) == 1


def test_creation_failure_retries_same_episode(monkeypatch, caplog):
    for _ in range(11):
        tick()
    create = kb.create_task
    def fail(*args, **kwargs):
        raise OSError("incident write unavailable")
    monkeypatch.setattr(kb, "create_task", fail)
    tick()
    assert incidents() == []
    assert "stuck incident update failed" in caplog.text
    monkeypatch.setattr(kb, "create_task", create)
    tick()
    assert len(incidents()) == 1


def fail_first_create(monkeypatch):
    create = kb.create_task
    calls = 0
    def flaky(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("incident store temporarily unavailable")
        return create(*args, **kwargs)
    monkeypatch.setattr(kb, "create_task", flaky)


@pytest.mark.parametrize("fail_once", [False, True])
def test_cli_callback_creates_incident(monkeypatch, fail_once):
    from hermes_cli import kanban_ops
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="waiting", assignee="default")
    monkeypatch.setattr(dispatch, "has_spawnable_ready", lambda conn: True)
    if fail_once:
        fail_first_create(monkeypatch)
    def daemon(**kwargs):
        for _ in range(13):
            kwargs["on_tick"](dispatch.DispatchResult())
    monkeypatch.setattr(dispatch, "run_daemon", daemon)
    args = Namespace(force=True, verbose=False, interval=60, max=None)
    assert kanban_ops._cmd_daemon(args) == 0
    assert len(incidents()) == 1
    assert tid in incidents()[0]["body"]


@pytest.mark.parametrize("value,threshold", [("3", 3), ("0", 12), ("-1", 12), ("oops", 12)])
def test_threshold_override(monkeypatch, value, threshold):
    monkeypatch.setenv("HERMES_KANBAN_STUCK_INCIDENT_TICKS", value)
    for _ in range(threshold - 1):
        tick()
    assert incidents() == []
    tick()
    assert len(incidents()) == 1


def test_project_incident_is_on_main_board(monkeypatch):
    kb.create_board("project")
    with kbc.connect_closing(board="project") as conn:
        tid = kb.create_task(conn, title="project waiting", assignee="default", board="project")
    monkeypatch.setenv("HERMES_KANBAN_DB", str(kb.kanban_db_path("project")))
    monkeypatch.setenv("HERMES_KANBAN_BOARD", "project")
    for _ in range(12):
        dispatch.note_stuck_tick(board="project", ready_pending=True, spawned=False)
    rows = incidents()
    assert len(rows) == 1
    assert rows[0]["idempotency_key"].startswith("dispatcher-stuck:project:")
    assert tid in rows[0]["body"]
    with kbc.connect_closing(board="project") as conn:
        assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 1


def test_concurrent_ticks_create_one_incident():
    from concurrent.futures import ThreadPoolExecutor
    tick()
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: tick(), range(24)))
    assert len(incidents()) == 1


def test_archived_incident_is_not_recreated():
    for _ in range(12):
        tick()
    with kbc.connect_closing() as conn, kbc.write_txn(conn):
        conn.execute("UPDATE tasks SET status='archived' WHERE idempotency_key LIKE 'dispatcher-stuck:%'")
    for _ in range(12):
        tick()
    assert len(incidents()) == 1


@pytest.mark.parametrize("fail_once", [False, True])
def test_gateway_loop_creates_incident(monkeypatch, fail_once, caplog):
    from gateway import kanban_watchers as watchers
    from gateway.kanban_watchers_dispatcher import _KanbanDispatcher
    class Runner(watchers.GatewayKanbanWatchersMixin):
        _running = True
        ticks = 0
        def _kanban_dispatcher_boot(self):
            return dict, kb, {}
        async def _sleep_between_ticks(self, interval):
            self.ticks += 1
            self._running = self.ticks < 13
    async def no_delay(*args):
        return None
    monkeypatch.setattr(watchers.asyncio, "sleep", no_delay)
    monkeypatch.setattr(watchers, "_kanban_dispatch_allowed", lambda: True)
    monkeypatch.setattr(watchers, "_resolve_auto_decompose_settings", lambda load: (False, 0))
    monkeypatch.setattr(dispatch, "reap_worker_zombies", list)
    monkeypatch.setattr(dispatch, "has_spawnable_ready", lambda conn: True)
    monkeypatch.setattr(_KanbanDispatcher, "_board_slugs", lambda self: ["default"])
    monkeypatch.setattr(_KanbanDispatcher, "tick_once_for_board", lambda self, slug: dispatch.DispatchResult())
    kb.init_db()
    if fail_once:
        fail_first_create(monkeypatch)
    asyncio.run(Runner()._kanban_dispatcher_watcher())
    assert len(incidents()) == 1
    assert "unexpected watcher error" not in caplog.text
