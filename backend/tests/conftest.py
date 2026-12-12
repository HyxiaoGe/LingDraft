from __future__ import annotations

import os

import psycopg
import pytest
from langgraph.store.memory import InMemoryStore

from app import aio, config
from app.api import research_runner
from app.api.run_store import MemoryRunStore
from app.files.store import MemoryFileStore
from app.knowledge.libraries import MemoryLibraryStore
from app.knowledge.store import MemoryChunkStore
from app.scheduled.store import MemoryTaskStore
from app.graph.research import graph as research_graph
from app.research_llm import COMPAT

# .env 里的 LINGDRAFT_DATABASE_URL 是 dev 上的库，测试不碰。对话的存储默认换成内存的（见 _storage）；
# 设了 LINGDRAFT_TEST_DATABASE_URL 时存这个库，整套测试在 Postgres 上跑（每个测试前清空；别指向有用的库）
config.DATABASE_URL = os.environ.get("LINGDRAFT_TEST_DATABASE_URL", "")
config.DREAM_ENABLED = False  # 不开整理记忆的定时任务（它会建真实模型的运行器）
config.SCHEDULED_ENABLED = False  # 不开用户的定时任务到点发起的循环：测试自己调 fire_due
config.FILE_PARSE_ISOLATED = False  # 用户发的文件在测试进程里解析（起子进程每次一秒多）；子进程的那条路单独测（tests/test_files.py）
config.AUTH_CLIENT_ID = ""  # 本机 .env 里配的登录测试不用：认人的在 _auth 里换成假 auth 的
config.DOUBAO_SPEECH_API_KEY = None  # 本机 .env 里的语音 key 测试不用，要的测试自己设
# 本机 .env 里配了的新几家的 key 测试不用（和 CI 一样只有 DeepSeek、豆包的设置），要哪家的测试自己设
for _spec in COMPAT.values():
    if _spec.key_name != "ARK_API_KEY":
        setattr(config, _spec.key_name, None)


@pytest.fixture(autouse=True)
def _auth():
    """每个测试一个新的认人的（见 tests/auth_helpers）：登录用假 auth 的钥匙验，游客令牌用固定密钥，领游客身份的计数也重来。"""
    from app.api import main as api_main
    from tests import auth_helpers
    api_main.set_authenticator(auth_helpers.make_authenticator())
    yield
    api_main.set_authenticator(None)


@pytest.fixture(autouse=True)
def _files_dir(tmp_path, monkeypatch):
    """用户发的文件的原件存在这个测试自己的临时目录里。"""
    monkeypatch.setattr(config, "FILES_DIR", tmp_path / "files")
    monkeypatch.setattr(config, "TTS_CACHE_DIR", tmp_path / "tts")  # 朗读的缓存也是


@pytest.fixture(autouse=True)
def _check_summaries(monkeypatch):
    """线程列表里每行从检查点算出来的那几项记在库里、不用每次读检查点（见 ResearchRunner._alist_threads）。
    测试里每次取列表都把记着的和现算的对一遍，对不上就报错：哪条路改了对话、记着的却没跟着作废，整套测试里谁取了列表谁就会报出来。"""
    monkeypatch.setattr(research_runner.ResearchRunner, "check_summaries", True)


@pytest.fixture(autouse=True)
def _storage(monkeypatch):
    """不传检查点建的对话运行器，存储从 research_runner.open_storage 来。
    没设测试库：换成内存的，同一个测试里建的运行器共用一份，再建一个就像服务重启（运行器的状态丢了，库里的还在）。
    设了：开真的 Postgres，每个测试前清空，测试完关掉每个运行器的连接池，免得连接数攒满。"""
    if not config.DATABASE_URL:
        shared = (research_graph.memory_checkpointer(), InMemoryStore(), MemoryRunStore())
        files, chunks, libraries, tasks = MemoryFileStore(), MemoryChunkStore(), MemoryLibraryStore(), MemoryTaskStore()

        async def in_memory(url):
            return shared
        monkeypatch.setattr(research_runner, "open_storage", in_memory)
        monkeypatch.setattr(research_runner, "open_files", lambda runs: files if runs is shared[2] else MemoryFileStore())
        monkeypatch.setattr(research_runner, "open_chunks", lambda runs: chunks if runs is shared[2] else MemoryChunkStore())
        monkeypatch.setattr(research_runner, "open_libraries", lambda runs: libraries if runs is shared[2] else MemoryLibraryStore())
        monkeypatch.setattr(research_runner, "open_tasks", lambda runs: tasks if runs is shared[2] else MemoryTaskStore())
        yield
        return
    with psycopg.connect(config.DATABASE_URL, autocommit=True) as c:
        for sql in ("TRUNCATE checkpoints, checkpoint_blobs, checkpoint_writes", "TRUNCATE runs", "TRUNCATE pending_messages", "TRUNCATE store",
                    "TRUNCATE model_costs", "TRUNCATE quota_resets", "TRUNCATE files, file_parts CASCADE", "TRUNCATE free_used_up", "TRUNCATE kb_libraries",
                    "TRUNCATE scheduled_tasks", "TRUNCATE thread_owners"):
            try:
                c.execute(sql)
            except psycopg.errors.UndefinedTable:  # 还没有哪个测试建过表
                pass
    opened = []
    real = research_runner.open_storage

    async def keep(url):
        opened.append(await real(url))
        return opened[-1]
    monkeypatch.setattr(research_runner, "open_storage", keep)
    yield
    for saver, _, _ in opened:
        aio.run(saver.conn.close())  # 三样共用这一个池子
