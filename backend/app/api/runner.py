"""对话运行的执行基础：占位、事件日志、读流（断线、刷新后接着读）。

同一个线程同时只能有一次执行：请求被接受时就占位（排队也算），执行结束才释放，浏览器断开不影响。
执行的事件先进日志、再由连接去读：断线或刷新后按事件 id 接着读，执行本身不受连接影响。
对话的每次执行还记一行运行记录（见 app.api.run_store、ResearchRunner._arecord），和事件日志用同一个 id；出错时连同堆栈一起记下，也打进日志。
对话的执行是对话事件循环里的任务（见 app.api.research_runner.ResearchRunner）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import uuid
from collections import OrderedDict
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any, Protocol

from pydantic import BaseModel

_THREAD_ID = re.compile(r"[0-9A-Za-z_-]{1,64}")
HEARTBEAT_S = 15  # 这么久没有事件就发一行注释保活：nginx 之类的代理默认 60 秒没数据就断开

log = logging.getLogger(__name__)


def valid_thread_id(thread_id: str) -> bool:
    return bool(_THREAD_ID.fullmatch(thread_id))


class RunConflict(Exception):
    """这个线程已经有一次执行在排队或运行。"""


class RunRegistry(Protocol):
    """线程的运行占位：页面刷新回来时据此判断“还在跑”，重复提交据此拒绝。

    admit 是原子的“占位成功 / 已被占用”，调用方不加锁；多 worker 部署时换成共享存储的实现（如 Redis SET NX），接口不变。
    get 返回 {"queued": 是否还在排队, "since": 开始执行的时间（ISO，开始后才有）, "stopping": 用户是不是点了停止}。
    request_stop 给占着位的执行记一个“要停”，执行自己去查（stop_requested）、自己停；没有执行占着位返回 False。
    """

    def admit(self, key: str) -> bool: ...
    def started(self, key: str) -> None: ...
    def get(self, key: str) -> dict | None: ...
    def request_stop(self, key: str) -> bool: ...
    def stop_requested(self, key: str) -> bool: ...
    def release(self, key: str) -> None: ...
    def busy(self) -> int: ...  # 占着位的（排着队、在跑的）有几个


class LocalRunRegistry:
    """进程内实现，单进程部署够用。"""

    def __init__(self) -> None:
        self._mu = threading.Lock()
        self._runs: dict[str, dict] = {}

    def admit(self, key: str) -> bool:
        with self._mu:
            if key in self._runs:
                return False
            self._runs[key] = {"queued": True, "stopping": False}
            return True

    def started(self, key: str) -> None:
        with self._mu:
            if key in self._runs:
                self._runs[key].update(queued=False, since=datetime.now(UTC).isoformat(timespec="seconds"))

    def get(self, key: str) -> dict | None:
        with self._mu:
            run = self._runs.get(key)
            return dict(run) if run else None

    def request_stop(self, key: str) -> bool:
        with self._mu:
            if key not in self._runs:
                return False
            self._runs[key]["stopping"] = True
            return True

    def stop_requested(self, key: str) -> bool:
        with self._mu:
            return bool(self._runs.get(key, {}).get("stopping"))

    def release(self, key: str) -> None:
        with self._mu:
            self._runs.pop(key, None)

    def busy(self) -> int:
        with self._mu:
            return len(self._runs)


_runs = LocalRunRegistry()


def busy() -> int:
    """这个进程里排着队、在跑的执行有几个。部署前看它，等正在跑的回答跑完再重启（见 /api/health、.github/workflows/ci.yml）。"""
    return _runs.busy()


class EventLog(Protocol):
    """每个线程最近一次执行的事件，按序号编号（1 起）；页面断线或刷新后从序号接着读。

    open 开始一次执行并把它记成这个线程的当前执行；append / close 只写自己那次执行，旧执行收尾时写不进新执行。
    close 追加一个 end 事件。wait 让连接等到有新事件再读，不轮询：逐字的片段一写进来就发出去。
    多 worker 部署时换成共享存储的实现（如 Redis Stream，wait 用阻塞读），接口不变。
    """

    def open(self, key: str) -> str: ...
    def append(self, run: str, event: dict) -> None: ...
    def close(self, run: str) -> None: ...
    def current(self, key: str) -> str | None: ...
    def read(self, run: str, after: int) -> tuple[list[tuple[int, dict]], bool]: ...  # (序号大于 after 的事件, 是否已结束)
    async def wait(self, run: str, after: int, timeout: float) -> bool: ...  # 等到有序号大于 after 的事件或已结束；超时返回 False


class LocalEventLog:
    """进程内实现：只留最近 max_runs 次执行。进程重启就没了，那时执行本身也停了，状态以检查点为准。"""

    def __init__(self, max_runs: int = 64) -> None:
        self._mu = threading.Lock()
        self._runs: OrderedDict[str, dict] = OrderedDict()
        self._current: dict[str, str] = {}
        self._max = max_runs

    def open(self, key: str) -> str:
        run = uuid.uuid4().hex  # 也是运行记录的 id，要长期不重复
        with self._mu:
            self._runs[run] = {"key": key, "events": [], "ended": False, "waiters": []}
            self._current[key] = run
            ended = [r for r, log in self._runs.items() if log["ended"]]
            for r in ended[: max(0, len(self._runs) - self._max)]:  # 只丢已结束的，最早的先丢
                log = self._runs.pop(r)
                if self._current.get(log["key"]) == r:
                    del self._current[log["key"]]
        return run

    def append(self, run: str, event: dict) -> None:
        with self._mu:
            log = self._runs.get(run)
            if not log or log["ended"]:
                return
            log["events"].append(event)
            waiters, log["waiters"] = log["waiters"], []
        _wake(waiters)

    def close(self, run: str) -> None:
        with self._mu:
            log = self._runs.get(run)
            if not log or log["ended"]:
                return
            log["events"].append({"event": "end", "data": {}})
            log["ended"] = True
            waiters, log["waiters"] = log["waiters"], []
        _wake(waiters)

    def current(self, key: str) -> str | None:
        with self._mu:
            return self._current.get(key)

    def read(self, run: str, after: int) -> tuple[list[tuple[int, dict]], bool]:
        with self._mu:
            log = self._runs.get(run)
            if log is None:
                return [], True
            return list(enumerate(log["events"][after:], start=after + 1)), log["ended"]

    async def wait(self, run: str, after: int, timeout: float) -> bool:
        # 写日志的是工作线程，等的是事件循环里的连接：登记一个 asyncio.Event，写的时候从工作线程叫醒它
        waiter = (asyncio.get_running_loop(), asyncio.Event())
        with self._mu:
            log = self._runs.get(run)
            if log is None or log["ended"] or len(log["events"]) > after:
                return True
            log["waiters"].append(waiter)
        try:
            await asyncio.wait_for(waiter[1].wait(), timeout)
            return True
        except TimeoutError:
            return False
        finally:
            with self._mu:
                log = self._runs.get(run)
                if log and waiter in log["waiters"]:
                    log["waiters"].remove(waiter)


def _wake(waiters: list) -> None:
    for loop, ev in waiters:
        try:
            loop.call_soon_threadsafe(ev.set)
        except RuntimeError:  # 那个连接的事件循环已经关了
            pass


_log = LocalEventLog()


def _sse_text(ev: dict, eid: str | None = None) -> str:
    head = f"id: {eid}\n" if eid else ""
    return f"{head}event: {ev['event']}\ndata: {json.dumps(ev['data'], ensure_ascii=False)}\n\n"


def jsonable(x: Any) -> Any:
    if isinstance(x, BaseModel):
        return x.model_dump()
    if isinstance(x, dict):
        return {k: jsonable(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [jsonable(v) for v in x]
    return x


class BaseRunner:
    """场景无关的部分：占位（runs）、事件日志（events）、把日志读成 SSE（_stream、follow）。
    子类定义状态视图（state_view）和怎么执行。"""

    api_prefix = "/api/threads"
    runs: RunRegistry = _runs
    events: EventLog = _log

    def _run_key(self, thread_id: str) -> str:
        return f"{self.api_prefix}:{thread_id}"

    def state_view(self, thread_id: str) -> dict:
        raise NotImplementedError

    # ---- 读流 ----

    async def _stream(self, run: str, after: int = 0) -> AsyncIterator[str]:
        """把一次执行里序号大于 after 的事件吐成 SSE（id 是“执行-序号”），读到 end 为止；有新事件马上发，安静太久就发注释行保活。"""
        while True:
            evs, ended = self.events.read(run, after)
            for n, ev in evs:
                after = n
                yield _sse_text(ev, f"{run}-{n}")
            if ended:
                return
            if not await self.events.wait(run, after, HEARTBEAT_S):
                yield ": ping\n\n"

    def follow(self, thread_id: str, after: str | None = None) -> AsyncIterator[str]:
        """接上这个线程当前的执行。after 是页面收到的最后一个事件 id。

        执行还没结束：属于这次执行就从它后面接着读，否则（刷新过、或是上一次执行的 id）从头补发。
        这一轮已经结束（占位退了）、日志还开着，只差收尾的事件（对话是推荐问题）：没见过这次执行的页面打开时拿到的已经是结束后的状态，
        从现在接着读，不从头补发整轮（补发时页面会把答完的一轮当成正在跑的再显示一遍）。
        已经结束：只补这个页面自己那次执行没收到的尾巴；其余情况（没见过这次执行、日志没了、进程重启过）只发当前状态。
        """
        key = self._run_key(thread_id)
        run = self.events.current(key)
        prev, _, n = (after or "").rpartition("-")
        if run is not None:
            start = int(n) if prev == run and n.isdigit() else 0
            evs, ended = self.events.read(run, start)
            if not ended and not start and evs and self.runs.get(key) is None:
                return self._stream(run, evs[-1][0])
            if not ended or (start and evs):
                return self._stream(run, start)
        return self._snapshot(thread_id)

    async def _snapshot(self, thread_id: str) -> AsyncIterator[str]:
        yield _sse_text({"event": "state", "data": self.state_view(thread_id)})
        yield _sse_text({"event": "end", "data": {}})
