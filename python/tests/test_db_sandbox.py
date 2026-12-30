"""
Tests for the §4.5 sandbox hook and query recording.

The runtime does not own the application's transaction: the adopter's
``sandbox_run(dispatch)`` hook does, and ``rolledBack`` is reported only from what
that hook observed. These tests pin that contract, including the false-positive
an engine-level ``rollback`` event used to produce.
"""

import asyncio

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from tokensafe_python.core.db_sandbox import DBSandbox
from tokensafe_python.core.runtime import OUMVRuntime
from tokensafe_python.core.sandbox_session import (
    bind_sandbox_session,
    current_sandbox_session,
    reset_sandbox_session,
)
from tokensafe_python.protocol.errors import OumvError


def test_db_sandbox_recording():
    sandbox = DBSandbox()
    assert sandbox._is_recording is False

    sandbox.start_recording()
    sandbox._query_log.append({"sql": "SELECT 1", "parameters": {}})
    assert sandbox._is_recording is True

    queries = sandbox.stop_recording()
    assert len(queries) == 1
    assert queries[0]["sql"] == "SELECT 1"
    assert sandbox._is_recording is False


async def test_db_sandbox_hook_reports_its_own_outcome():
    """A sync or async hook, a bool, a mapping or a SandboxOutcome all normalize."""
    sandbox = DBSandbox(run=lambda dispatch: {"rolled_back": True, "queries": 3})
    assert sandbox.has_run_hook() is True
    outcome = await sandbox.run(lambda: None)
    assert outcome.rolled_back is True
    assert outcome.queries == 3

    async def async_hook(dispatch):
        await dispatch()
        return True

    async def dispatch():
        return None

    sandbox = DBSandbox(run=async_hook)
    outcome = await sandbox.run(dispatch)
    assert outcome.rolled_back is True

    sandbox = DBSandbox(run=lambda dispatch: False)
    assert (await sandbox.run(lambda: None)).rolled_back is False


def test_db_sandbox_without_hook_cannot_run():
    sandbox = DBSandbox()
    assert sandbox.has_run_hook() is False
    with pytest.raises(RuntimeError):
        asyncio.run(sandbox.run(lambda: None))


def test_engine_rollback_event_is_not_evidence():
    """A ROLLBACK on any connection of the engine must not imply a sandbox rollback."""
    engine = create_engine("sqlite:///:memory:")
    sandbox = DBSandbox(engine=engine)
    sandbox.start_recording()
    with engine.connect() as conn:
        conn.begin().rollback()
    queries = sandbox.stop_recording()
    assert hasattr(sandbox, "start_recording") and queries == []
    assert not hasattr(sandbox, "rollback_observed"), "the engine event is observation, not evidence"


def _engine_with_row():
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT)"))
        conn.execute(text("INSERT INTO items (id, name) VALUES (1, 'a')"))
    return engine


def _sandbox_runtime(engine, *, rolled_back=True, fail_from_call=None, queries=1):
    calls = []
    hook_calls = []

    async def hook(dispatch):
        hook_calls.append(1)
        with engine.connect() as conn:
            tx = conn.begin()
            session = Session(bind=conn)
            token = bind_sandbox_session(session)
            try:
                await dispatch()
            finally:
                reset_sandbox_session(token)
                session.close()
                tx.rollback()
        return {"rolled_back": rolled_back, "queries": queries}

    runtime = OUMVRuntime(db_engine=engine, db_sandbox_run=hook)

    async def execute(path, method, body=None, headers=None, query_params=None, dry_run=True):
        calls.append(path)
        assert dry_run is True, "the sandbox must dispatch with the dry-run header"
        session = current_sandbox_session()
        assert session is not None, "the route must use the session the hook bound"
        session.execute(text("UPDATE items SET name = 'b' WHERE id = 1"))
        if fail_from_call is not None and len(calls) >= fail_from_call:
            return {"error": "boom"}, 500
        return {"ok": True}, 200

    runtime.set_action_executor(execute)
    return runtime, calls, hook_calls


async def test_verify_sandbox_reports_the_hooks_rollback():
    engine = _engine_with_row()
    runtime, _calls, hook_calls = _sandbox_runtime(engine)

    result = await runtime.handle_oumv_verify(target="POST /api/items", sandbox={"mode": "rollback"})

    assert result["status"] == "passed"
    assert result["rolledBack"] is True
    assert result["rollbackStatus"] == "verified"
    assert result["dbDiff"]["rollback"] is True
    assert result["dbDiff"]["queries"] == 1
    assert result["dbDiff"]["driver"] == "sqlite"
    assert "persistent database state" not in result["scope"]["notExecuted"]
    assert len(hook_calls) == 1

    with engine.connect() as conn:
        assert conn.execute(text("SELECT name FROM items WHERE id = 1")).scalar_one() == "a"


async def test_verify_sandbox_reports_unverified_when_the_hook_does_not_roll_back():
    engine = _engine_with_row()
    runtime, _calls, _hook_calls = _sandbox_runtime(engine, rolled_back=False)

    result = await runtime.handle_oumv_verify(target="POST /api/items", sandbox={"mode": "rollback"})

    assert result["rolledBack"] is False
    assert result["rollbackStatus"] == "unverified"
    assert "persistent database state" in result["scope"]["notExecuted"]


async def test_verify_sandbox_without_hook_is_rejected():
    """§4.5: sandbox=rollback without the advertised capability is -32006."""
    runtime = OUMVRuntime()

    async def execute(path, method, body=None, headers=None, query_params=None, dry_run=True):
        return {"ok": True}, 200

    runtime.set_action_executor(execute)
    with pytest.raises(OumvError) as exc:
        await runtime.handle_oumv_verify(target="POST /api/items", sandbox={"mode": "rollback"})

    assert exc.value.code == -32006
    assert exc.value.data["reason"] == "capability_not_advertised"


async def test_verify_sandbox_multistep_uses_one_hook_window():
    engine = _engine_with_row()
    runtime, calls, hook_calls = _sandbox_runtime(engine, fail_from_call=2)

    result = await runtime.handle_oumv_verify(
        steps=[{"target": "POST /a"}, {"target": "POST /b"}], sandbox={"mode": "rollback"}
    )

    assert result["status"] == "failed"
    assert [step["status"] for step in result["steps"]] == ["passed", "failed"]
    assert calls == ["/a", "/b"]
    assert len(hook_calls) == 1, "the whole request must run inside one transaction"


async def test_verify_sandbox_rejects_unknown_mode():
    runtime = OUMVRuntime()
    with pytest.raises(OumvError) as excinfo:
        await runtime.handle_oumv_verify(target="GET /", sandbox={"mode": "commit"})
    assert excinfo.value.code == -32006



def test_fastapi_adopts_the_engine_the_app_already_holds(tmp_path):
    """ORM autodetect: the .NET AddDbContext discovery is the template.

    A FastAPI app that exposes its engine on `app.state` gets the transactional
    sandbox without a second wiring line; an app that exposes nothing keeps the
    honest no-sandbox capability.
    """
    from fastapi import FastAPI
    from tokensafe_python.adapters.fastapi import TokenSafeFastAPI

    engine = create_engine(f"sqlite:///{tmp_path / 'auto.sqlite'}")
    app = FastAPI()
    app.state.engine = engine
    mounted = TokenSafeFastAPI(app, auto_discover=False, project_root=str(tmp_path))
    assert mounted.runtime.db_sandbox.has_engine() is True

    plain = FastAPI()
    unmounted = TokenSafeFastAPI(plain, auto_discover=False, project_root=str(tmp_path))
    assert unmounted.runtime.db_sandbox.has_engine() is False


async def test_query_blocks_mutating_ctes_pragmas_and_comment_bypass():
    engine = _engine_with_row()
    runtime = OUMVRuntime(db_engine=engine)
    for bad_sql in (
        "WITH d AS (DELETE FROM items RETURNING id) SELECT * FROM d",
        "SELECT /* ; */ 1; DROP TABLE items",
        "PRAGMA writable_schema = 1",
        "SELECT 'a\\'; COMMIT; DROP TABLE items; --'",
        "PRAGMA query_only(0)",
        "PRAGMA journal_mode(WAL)",
        "COMMIT",
        "ROLLBACK",
        "BEGIN",
        "RELEASE sp1",
        "SAVEPOINT sp1",
        "EXEC sp_help",
        "EXECUTE stmt",
        "LOAD ext",
        "IMPORT tbl",
        "SELECT /* unclosed comment",
        "SELECT 'unclosed string",
        "SELECT 1 /*!50000 INTO OUTFILE '/tmp/x' */",
        "SELECT /* /* */ ' */ ; DROP TABLE items; -- '",
        "WITH a AS (SELECT $$'$$), b AS (DELETE FROM items RETURNING *) SELECT * FROM b",
        "SELECT $tag$hello$tag$",
        "SELECT 1 # ' \n DROP TABLE items -- '",
        "SELECT 'x\\' ' DROP TABLE items -- '",
        "PRAGMA optimize",
        "SELECT pg_read_file('/etc/passwd')",
        "SELECT dblink('host=evil', 'SELECT 1')",
        "SELECT set_config('search_path', 'public', false)",
    ):
        with pytest.raises(OumvError) as excinfo:
            await runtime.handle_oumv_query(sql=bad_sql)
        assert excinfo.value.code == -32003, f"{bad_sql!r} should be blocked"


def test_discovery_reports_canonical_protocol_version(tmp_path):
    import json
    from tokensafe_python.core.discovery import DiscoveryManager
    from tokensafe_python.protocol import PROTOCOL_VERSION

    (tmp_path / ".tokensafe").mkdir()
    mgr = DiscoveryManager(project_root=str(tmp_path))
    mgr.register_runtime(framework="fastapi", port=8000)
    data = json.loads((tmp_path / ".tokensafe" / "runtime.json").read_text(encoding="utf-8"))
    assert data["protocol_version"] == PROTOCOL_VERSION == "1.11.0"


async def test_query_truncated_false_when_row_count_equals_limit():
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT)"))
        conn.execute(text("INSERT INTO items (id, name) VALUES (1, 'a'), (2, 'b')"))
    runtime = OUMVRuntime(db_engine=engine)
    exact = await runtime.handle_oumv_query(sql="SELECT id, name FROM items ORDER BY id", limit=2)
    assert exact["rowCount"] == 2
    assert exact["truncated"] is False

    more = await runtime.handle_oumv_query(sql="SELECT id, name FROM items ORDER BY id", limit=1)
    assert more["rowCount"] == 1
    assert more["truncated"] is True


async def test_sqlite_query_does_not_poison_pooled_connection():
    from sqlalchemy.pool import StaticPool

    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT)"))
        conn.execute(text("INSERT INTO items (id, name) VALUES (1, 'a')"))
    runtime = OUMVRuntime(db_engine=engine)
    ok = await runtime.handle_oumv_query(sql="SELECT id, name FROM items")
    assert ok["rowCount"] == 1
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO items (id, name) VALUES (2, 'b')"))
    with engine.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM items")).scalar() == 2


def test_http_binding_package_version_matches_package():
    from tokensafe_python.adapters import _http_binding
    from tokensafe_python.version import __version__

    assert _http_binding.PACKAGE_VERSION == __version__
