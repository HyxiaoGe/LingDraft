"""表结构的迁移（#171）：文件名、号、跑过的内容都管住；在 Postgres 上跑两遍不出事，出错整批不算，改了跑过的起不来。"""
from __future__ import annotations

import psycopg
import pytest

from app import config
from app.knowledge.store import DIMS
from app.migrations import Migration, MigrationError, _check, load, migrate

postgres = pytest.mark.skipif(not config.DATABASE_URL, reason="要 Postgres（设 LINGDRAFT_TEST_DATABASE_URL）")


def test_versions_load_in_order():
    got = load()
    assert [m.version for m in got] == list(range(1, len(got) + 1))
    assert got[0].name == "0001_baseline"


def test_baseline_vector_size_matches_the_code():
    assert f"vector({DIMS})" in load()[0].sql


@pytest.mark.parametrize("names, message", [
    (["0001_a.sql", "0003_c.sql"], "连续"),
    (["0001_a.sql", "0001_b.sql"], "连续"),
    (["1_a.sql"], "文件名"),
    (["0001_Upper.sql"], "文件名"),
])
def test_bad_folders_are_refused(tmp_path, names, message):
    for n in names:
        (tmp_path / n).write_text("SELECT 1;")
    with pytest.raises(MigrationError, match=message):
        load(tmp_path)


def test_check_refuses_edited_or_unknown_versions():
    a, b = Migration(1, "0001_a", "SELECT 1;"), Migration(2, "0002_b", "SELECT 2;")
    assert _check({}, [a, b]) == [a, b]
    assert _check({1: a.checksum}, [a, b]) == [b]
    assert _check({1: a.checksum}, [a, b]) == [b]
    assert Migration(1, "0001_a", "SELECT 1;\r\n").checksum == Migration(1, "0001_a", "SELECT 1;\n").checksum  # 换行不算改
    with pytest.raises(MigrationError, match="内容改了"):
        _check({1: "old"}, [a, b])
    with pytest.raises(MigrationError, match="库比代码新"):
        _check({1: a.checksum, 2: b.checksum, 3: "x"}, [a, b])


@pytest.fixture
def scratch():
    """单独一个 schema 里跑自己写的迁移，不碰测试库里真的 schema_migrations。"""
    with psycopg.connect(config.DATABASE_URL, autocommit=True) as conn:
        conn.execute("DROP SCHEMA IF EXISTS migtest CASCADE")
        conn.execute("CREATE SCHEMA migtest")
        conn.execute("SET search_path TO migtest")
        try:
            yield conn
        finally:
            conn.execute("DROP SCHEMA IF EXISTS migtest CASCADE")


@postgres
def test_runs_once_records_and_picks_up_new_ones(scratch):
    first = [Migration(1, "0001_t", "CREATE TABLE t (id int PRIMARY KEY);")]
    assert migrate(scratch, first) == ["0001_t"]
    assert migrate(scratch, first) == []  # 跑过的不再跑
    second = [*first, Migration(2, "0002_t_name", "ALTER TABLE t ADD COLUMN name text; INSERT INTO t VALUES (1, 'a');")]
    assert migrate(scratch, second) == ["0002_t_name"]
    assert scratch.execute("SELECT version, name FROM schema_migrations ORDER BY version").fetchall() == [(1, "0001_t"), (2, "0002_t_name")]
    assert scratch.execute("SELECT name FROM t").fetchall() == [("a",)]
    with pytest.raises(MigrationError, match="内容改了"):
        migrate(scratch, [Migration(1, "0001_t", "CREATE TABLE t (id bigint PRIMARY KEY);"), second[1]])


@postgres
def test_a_failing_batch_leaves_nothing_behind(scratch):
    batch = [Migration(1, "0001_ok", "CREATE TABLE ok (id int);"), Migration(2, "0002_bad", "ALTER TABLE missing ADD COLUMN x int;")]
    with pytest.raises(psycopg.errors.UndefinedTable):
        migrate(scratch, batch)
    assert scratch.execute("SELECT to_regclass('migtest.ok')").fetchone() == (None,)  # 前一个也撤了
    assert scratch.execute("SELECT to_regclass('migtest.schema_migrations')").fetchone() == (None,)  # 连记录的表也一起撤了


@postgres
def test_real_versions_are_applied_and_baseline_is_idempotent():
    """起过服务的测试库上，真的迁移都记下了；基线再整个跑一遍也不报错（已经建好的库就是这样收进来的）。"""
    with psycopg.connect(config.DATABASE_URL, autocommit=True) as conn:
        migrate(conn)
        got = [r[0] for r in conn.execute("SELECT name FROM schema_migrations ORDER BY version")]
        assert got == [m.name for m in load()]
        conn.execute(load()[0].sql)
