"""Regressions: SQL validation, read-only queries, edits, previews and verify assertions."""

import asyncio
import hashlib
import threading
from contextlib import contextmanager

import pytest
from sqlalchemy import create_engine

from tokensafe_python.core.runtime import OUMVRuntime
from tokensafe_python.protocol.errors import OumvError


def _sha(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


async def _error(awaitable) -> OumvError:
    with pytest.raises(OumvError) as excinfo:
        await awaitable
    return excinfo.value


# ---- read-only SQL -------------------------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1; DROP TABLE t",
        "SELECT 1--1; DROP TABLE t",  # MySQL: `--` without a space is arithmetic
        'SELECT "a\\"" ; DROP TABLE t -- "',  # MySQL: backslash escapes in double quotes
        "SELECT 1 -- x\r; DROP TABLE t",  # PostgreSQL: CR ends a line comment
        "SELECT 1 AS [']; DROP TABLE t; --']",  # SQLite / SQL Server bracket identifiers
        "SELECT 1 AS [a]]']; DROP TABLE t; --'",  # SQL Server: ]] is an escaped bracket
        "SELECT 1 AS [-- ]; DROP TABLE t",  # comment marker inside a bracket identifier
        "SELECT $é$'$é$; DROP TABLE t --'",  # PostgreSQL: non-ASCII dollar-quote tag
        "SELECT 1 /*M!50000 ; DROP TABLE t */",  # MariaDB executable comment
        "SELECT \"pg_read_file\"('/etc/passwd')",  # quoted name hides the function
        "SELECT \"set_config\" /* x */ ('a','b',true)",
    ],
)
def test_ambiguous_sql_is_refused(sql):
    assert OUMVRuntime._is_read_only_sql(sql) is False


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1;",
        "SELECT ';' AS x",
        "SELECT 'it''s; fine'",
        'SELECT "a;b" FROM t WHERE "b" IN (1)',
        "SELECT 1 -- it's a note; really\n",
        "SELECT 1 -- windows\r\n FROM t",
        "SELECT 1; -- done",
        "/* a; b */ SELECT 1",
        "SELECT 1 --\n",
        "SELECT ARRAY['a','b'][1]",
        "SELECT 'C:\\dir' AS p",
        "SELECT * FROM t WHERE id = $1",
        "WITH x AS (SELECT 1) SELECT * FROM x",
    ],
)
def test_ordinary_reads_stay_accepted(sql):
    assert OUMVRuntime._is_read_only_sql(sql) is True


async def test_query_binds_positional_params_and_leaves_literals_alone():
    runtime = OUMVRuntime(db_engine=create_engine("sqlite://"))

    bound = await runtime.handle_oumv_query(sql="SELECT ? AS a, ? AS b", params=[7, "x"])
    literal = await runtime.handle_oumv_query(sql="SELECT 'at :noon, 100%' AS a")

    assert (bound["columns"], bound["rows"]) == (["a", "b"], [[7, "x"]])
    assert literal["rows"] == [["at :noon, 100%"]]


class _FakeMySQL:
    """DB-API stand-in that enforces MySQL's transaction rules for the statements used."""

    paramstyle = "format"
    Error = Warning = type("Error", (Exception,), {})

    def __init__(self):
        self.log = []
        self.read_only = False

    def connect(self, *_args, **_kwargs):
        return self

    def cursor(self, *_args):
        return _FakeCursor(self)

    def rollback(self):
        self.log.append("ROLLBACK")
        self.read_only = False

    def commit(self):
        self.log.append("COMMIT")

    def close(self):
        pass


class _FakeCursor:
    rowcount = 1
    lastrowid = None

    def __init__(self, server):
        self.server = server
        self.description = None

    def execute(self, sql, params=None):
        self.server.log.append((sql, params) if params else sql)
        if sql == "START TRANSACTION READ ONLY":
            self.server.read_only = True
        elif sql.startswith("SELECT"):
            assert self.server.read_only, "the read ran outside a read-only transaction"
            self.description = [("v", None, None, None, None, None, None)]

    def fetchmany(self, _size=None):
        return [(1,)]

    def close(self):
        pass


@pytest.mark.parametrize("params, call", [(None, "SELECT v FROM t"), ([5], ("SELECT v FROM t WHERE id = %s", (5,)))])
async def test_mysql_query_runs_in_a_read_only_transaction(params, call):
    server = _FakeMySQL()
    engine = create_engine("mysql+pymysql://", module=server, creator=server.connect, _initialize=False)
    runtime = OUMVRuntime(db_engine=engine)

    result = await runtime.handle_oumv_query(sql=call if params is None else call[0], params=params)

    assert result["rows"] == [[1]]
    assert server.log[:3] == ["START TRANSACTION READ ONLY", call, "ROLLBACK"]
    assert "COMMIT" not in server.log


# ---- edits ----------------------------------------------------------------


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKENSAFE_HOME", str(tmp_path / "home"))
    root = tmp_path / "app"
    root.mkdir()
    return root, OUMVRuntime(project_root=str(root))


SOURCE = "def one():\n    return 1\n\n\nTWO = 2\n"


async def test_create_refuses_broken_or_missing_source(workspace):
    root, runtime = workspace

    broken = await _error(runtime.handle_oumv_mutate(path="pkg/new.py", mode="create", replacement="def broken(:\n"))
    missing = await _error(runtime.handle_oumv_mutate(path="pkg/new.py", mode="create"))

    assert broken.code == -32002
    assert missing.data["reason"] == "replacement_required"
    assert not (root / "pkg").exists()


@pytest.mark.parametrize(
    "edit",
    [
        {"mode": "patch", "hunks": [{"target": "return 1", "replacement": "return 11"}]},
        {"mode": "symbol", "symbol": "one", "replacement": "def one():\n    return 11"},
        {"mode": "replace", "replacement": "TWO = 3\n"},
    ],
)
async def test_preview_reports_the_bytes_apply_writes(workspace, edit):
    root, runtime = workspace
    (root / "a.py").write_text(SOURCE, encoding="utf-8")
    params = {"path": "a.py", "expectedVersion": _sha(SOURCE), **edit}

    preview = (await runtime.handle_oumv_preview(**params))["previews"][0]
    assert (root / "a.py").read_text(encoding="utf-8") == SOURCE
    applied = await runtime.handle_oumv_mutate(**params)

    assert preview["newVersion"] == applied["newVersion"] == _sha((root / "a.py").read_text(encoding="utf-8"))
    assert preview["unchanged"] is False
    assert "+" in preview["diff"]


@pytest.mark.parametrize(
    "edit",
    [
        {"mode": "patch", "hunks": []},
        {"mode": "patch", "hunks": [{"target": "absent", "replacement": "x"}]},
        {"mode": "patch", "hunks": [{"target": "TWO = 2", "replacement": "TWO = ("}]},
        {"mode": "symbol", "symbol": "absent", "replacement": "x = 1"},
        {"mode": "replace", "replacement": "def broken(:\n"},
        {"mode": "create", "replacement": "x = 1\n"},
        {"mode": "delete", "expectedVersion": None},
        {"mode": "delete", "expectedVersion": _sha("stale")},
        {"mode": "delete", "replacement": "x"},
        {"mode": "rename"},
        {"mode": "rename", "renameTo": "b.py"},
        {"mode": "rename", "renameTo": "../out.py"},
    ],
)
async def test_preview_refuses_what_apply_refuses(workspace, edit):
    root, runtime = workspace
    (root / "a.py").write_text(SOURCE, encoding="utf-8")
    (root / "b.py").write_text("", encoding="utf-8")
    params = {"path": "a.py", "expectedVersion": _sha(SOURCE), **edit}

    previewed = await _error(runtime.handle_oumv_preview(**params))
    applied = await _error(runtime.handle_oumv_mutate(**params))

    assert previewed.code == applied.code


@pytest.mark.parametrize("edit", [{"mode": "delete"}, {"mode": "rename", "renameTo": "c.py"}])
async def test_preview_of_delete_and_rename_claims_no_new_bytes(workspace, edit):
    root, runtime = workspace
    (root / "a.py").write_text(SOURCE, encoding="utf-8")

    result = await runtime.handle_oumv_preview(path="a.py", expectedVersion=_sha(SOURCE), **edit)

    preview = result["previews"][0]
    assert preview["wouldApply"] is True
    assert "newVersion" not in preview and "diff" not in preview
    assert (root / "a.py").exists()


async def test_apply_never_replays_a_preview(workspace):
    root, runtime = workspace
    (root / "a.py").write_text(SOURCE, encoding="utf-8")
    params = {"path": "a.py", "expectedVersion": _sha(SOURCE), "replacement": "TWO = 3\n"}

    await runtime.handle_oumv_preview(**params, idempotencyKey="k")
    refused = await _error(runtime.handle_oumv_mutate(**params, idempotencyKey="k"))

    assert (refused.code, refused.data["reason"]) == (-32001, "idempotency_key_reused")
    assert (await runtime.handle_oumv_mutate(**params, idempotencyKey="k2"))["status"] == "APPLIED"


async def test_concurrent_requests_with_one_key_apply_once(workspace):
    root, runtime = workspace
    (root / "a.py").write_text(SOURCE, encoding="utf-8")
    dispatched = []

    async def execute(path, **_kwargs):
        dispatched.append(path)
        await asyncio.sleep(0.05)
        return {"ok": True}, 200

    runtime.set_action_executor(execute)
    params = {
        "path": "a.py",
        "expectedVersion": _sha(SOURCE),
        "replacement": "TWO = 3\n",
        "verify": {"target": "GET /x"},
        "idempotencyKey": "k",
    }

    first, second = await asyncio.gather(
        runtime.handle_oumv_mutate(**params), runtime.handle_oumv_mutate(**params)
    )

    assert first == second
    assert first["status"] == "APPLIED"
    assert dispatched == ["/x"]


@pytest.mark.parametrize("edit", [{"mode": "delete"}, {"mode": "rename", "renameTo": "moved.py"}])
async def test_delete_and_rename_check_the_version_under_the_lock(workspace, monkeypatch, edit):
    """A writer that held the lock first must win: its bytes may not be removed."""
    root, runtime = workspace
    target = root / "a.py"
    target.write_text(SOURCE, encoding="utf-8")
    original = runtime._file_lock
    locked = []

    @contextmanager
    def lock_after_another_writer(path):
        with original(path):
            locked.append(path)
            target.write_text("CHANGED = 1\n", encoding="utf-8")
            yield

    monkeypatch.setattr(runtime, "_file_lock", lock_after_another_writer)
    error = await _error(runtime.handle_oumv_mutate(path="a.py", expectedVersion=_sha(SOURCE), **edit))

    assert error.code == -32001
    assert target.read_text(encoding="utf-8") == "CHANGED = 1\n"
    assert len(locked) == (2 if edit["mode"] == "rename" else 1)


def test_opposite_renames_do_not_deadlock(workspace):
    root, runtime = workspace
    (root / "a.py").write_text(SOURCE, encoding="utf-8")
    outcomes = []

    def move(source, target):
        try:
            asyncio.run(
                runtime.handle_oumv_mutate(path=source, mode="rename", renameTo=target, expectedVersion=_sha(SOURCE))
            )
            outcomes.append("moved")
        except OumvError as error:
            outcomes.append(error.code)

    threads = [threading.Thread(target=move, args=pair, daemon=True) for pair in (("a.py", "b.py"), ("b.py", "a.py"))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=4)

    assert len(outcomes) == 2 and "moved" in outcomes


# ---- verify ---------------------------------------------------------------


def _verifying_runtime(**kwargs) -> OUMVRuntime:
    runtime = OUMVRuntime(**kwargs)

    async def execute(path, **_kwargs):
        return {"total": 1}, 200

    runtime.set_action_executor(execute)
    return runtime


WRONG = {"fields": {"total": 2}}


async def _rolled_back(dispatch):
    await dispatch()
    return True


@pytest.mark.parametrize("sandbox", [None, {"mode": "rollback"}])
async def test_verify_evaluates_expect(sandbox):
    runtime = _verifying_runtime(db_sandbox_run=_rolled_back)
    extra = {"sandbox": sandbox} if sandbox else {}

    failed = await runtime.handle_oumv_verify(target="GET /a", expect=WRONG, **extra)
    passed = await runtime.handle_oumv_verify(target="GET /a", expect={"fields": {"total": 1}}, **extra)
    plain = await runtime.handle_oumv_verify(target="GET /a", **extra)
    steps = await runtime.handle_oumv_verify(
        steps=[{"target": "GET /a", "expect": WRONG}, {"target": "GET /b"}], **extra
    )
    top = await runtime.handle_oumv_verify(steps=[{"target": "GET /a"}], expect=WRONG, **extra)

    assert (failed["status"], failed["transportStatus"], failed["assertionStatus"]) == ("failed", "passed", "failed")
    assert failed["assertionMismatches"][0]["path"] == "total"
    assert (passed["status"], passed["assertionStatus"]) == ("passed", "passed")
    assert (plain["status"], plain["assertionStatus"]) == ("passed", "not_checked")
    assert (steps["status"], steps["assertionStatus"]) == ("failed", "failed")
    assert [step["assertionStatus"] for step in steps["steps"]] == ["failed", "not_checked"]
    assert (top["status"], top["assertionStatus"]) == ("failed", "failed")


async def test_unexecuted_sql_invariants_are_not_a_pass():
    result = await _verifying_runtime().handle_oumv_verify(
        target="GET /a", expect={"statusCode": 200, "sqlInvariants": [{"query": "SELECT 1"}]}
    )

    assert result["assertionStatus"] == "not_checked"
