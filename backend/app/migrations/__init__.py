"""表结构的迁移：带版本号的 SQL 文件，按号从小到大跑，跑过的记在 schema_migrations 表里（#171）。

以前每张表的建表语句跟着各自的存储，启动时 `CREATE TABLE IF NOT EXISTS`、缺列 `ADD COLUMN IF NOT EXISTS`，散在八个文件里，
没有版本号，几个环境是不是一样靠记得起过服务。现在都在 versions/ 下面：

- 文件名是 `四位号_说明.sql`，号连续、不重复。要改表就加一个新文件，不改已经跑过的：跑过的记着内容的哈希，对不上就起不来，
  免得一个库按旧内容建、另一个按新内容建。
- 起服务时（见 research_runner.open_storage）和记账的连接第一次连上时（见 costs.PostgresLedger）跑一遍。没跑过的在同一个事务里
  依次跑完再记下，中间哪个出错就都不算，下次起来重跑；拿着 advisory 锁，几个进程同时起来也只有一个在跑。
- 0001 是收拢时的基线：就是原来散着的那些语句（都带 IF NOT EXISTS），在已经建好的库上跑一遍什么也不改，只是记下版本。
- LangGraph 的检查点、Store 有它们自己的迁移（checkpoint_migrations、store_migrations），不归这里。
- 不做往回退：回退版本时新加的列、表留着不碍事；真要撤掉一个改动，加一个新的迁移把它撤掉。
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

from psycopg.rows import tuple_row

VERSIONS = Path(__file__).parent / "versions"
LOCK = 1710171  # advisory 锁的号：随便取的，只要别的地方不用
_NAME = re.compile(r"^(\d{4})_[a-z0-9_]+\.sql$")
_TABLE = """CREATE TABLE IF NOT EXISTS schema_migrations (
    version integer PRIMARY KEY, name text NOT NULL, checksum text NOT NULL, applied_at timestamptz NOT NULL DEFAULT now())"""


class MigrationError(RuntimeError):
    pass


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    sql: str

    @property
    def checksum(self) -> str:
        return hashlib.sha256(self.sql.replace("\r\n", "\n").encode()).hexdigest()


def load(folder: Path = VERSIONS) -> list[Migration]:
    """versions/ 下的迁移，按号排好。文件名不合规矩、号重复或者不连续都直接报错：写错了在测试和起服务时就看得见。"""
    out = []
    for path in sorted(folder.iterdir()):
        if path.suffix != ".sql":
            continue
        m = _NAME.match(path.name)
        if not m:
            raise MigrationError(f"迁移文件名要是“四位号_小写说明.sql”：{path.name}")
        out.append(Migration(int(m.group(1)), path.stem, path.read_text(encoding="utf-8")))
    out.sort(key=lambda m: m.version)
    for i, m in enumerate(out, start=1):
        if m.version != i:
            raise MigrationError(f"迁移的号要从 0001 起连续不重复：第 {i} 个是 {m.name}")
    return out


def _check(applied: dict[int, str], migrations: list[Migration]) -> list[Migration]:
    """要跑的那些；跑过的内容改了、或者库里记着这份代码没有的版本（库比代码新），都报错。"""
    known = {m.version for m in migrations}
    newer = sorted(v for v in applied if v not in known)
    if newer:
        raise MigrationError(f"库里跑过这份代码里没有的迁移 {newer}：库比代码新，先换上新代码")
    for m in migrations:
        if m.version in applied and applied[m.version] != m.checksum:
            raise MigrationError(f"迁移 {m.name} 跑过以后内容改了：改表要加新的迁移，不改已经跑过的")
    return [m for m in migrations if m.version not in applied]


def migrate(conn, migrations: list[Migration] | None = None) -> list[str]:
    """同步的连接（记账用）：把没跑过的跑完，返回这次跑了哪些。"""
    migrations = load() if migrations is None else migrations
    with conn.transaction():
        cur = conn.cursor(row_factory=tuple_row)
        cur.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK,))
        cur.execute(_TABLE)
        cur.execute("SELECT version, checksum FROM schema_migrations")
        todo = _check(dict(cur.fetchall()), migrations)
        for m in todo:
            cur.execute(m.sql, prepare=False)  # 一个文件多条语句：预处理的不行（对话的连接池全都预处理，见 graph.postgres_pool）
            cur.execute("INSERT INTO schema_migrations (version, name, checksum) VALUES (%s, %s, %s)", (m.version, m.name, m.checksum))
    return [m.name for m in todo]


async def amigrate(conn, migrations: list[Migration] | None = None) -> list[str]:
    """异步的连接（对话的连接池）：同上。"""
    migrations = load() if migrations is None else migrations
    async with conn.transaction():
        cur = conn.cursor(row_factory=tuple_row)
        await cur.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK,))
        await cur.execute(_TABLE)
        await cur.execute("SELECT version, checksum FROM schema_migrations")
        todo = _check(dict(await cur.fetchall()), migrations)
        for m in todo:
            await cur.execute(m.sql, prepare=False)  # 一个文件多条语句：预处理的不行（对话的连接池全都预处理，见 graph.postgres_pool）
            await cur.execute("INSERT INTO schema_migrations (version, name, checksum) VALUES (%s, %s, %s)", (m.version, m.name, m.checksum))
    return [m.name for m in todo]
