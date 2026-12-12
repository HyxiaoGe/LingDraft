"""对话场景的模型接入层：ResearchPlanner 协议，LiveResearchPlanner（用哪家的模型见 app/models.toml）与 FakeResearchPlanner（离线）。

agent 本身由 app.graph.research.agent 构建，这里提供它要的聊天模型和查资料的工具，以及几个不带工具的快模型步骤：
起标题、推荐问题，内容审核拦下请求时把资料一条条单独送审，还有对话太长时给之前几轮写短版（见 graph.research.compaction）。
这几步和 agent 一样在对话的事件循环里异步地跑（见 app.aio）；整理记忆（dream）在后台线程里，是同步的。
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import math
import re
import shlex
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal, NamedTuple, Protocol
from uuid import UUID, uuid4

import httpx
from fastmcp import Context, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.tools import ToolResult
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_core.tools import BaseTool
from langgraph.constants import TAG_NOSTREAM
from PIL import Image, ImageDraw
from pydantic import BaseModel, ConfigDict, Field

from app import aio, config, costs, model_catalog
from app.clock import Clock
from app.costs import MeteredChatModel
from app.graph.research import history, prompts
from app.graph.research.compaction import RECALL_TOOL as RECALL
from app.graph.research.sources import DOCS_TOOL, KB_TOOL, doc_snippets, kb_hits, search_hits
from app.model_catalog import Catalog, ModelUse
from app.model_guard import ContentBlocked, FreeTierUsedUp, GuardedChatModel, Interrupted, ModelUnavailable, free_failed, guard_key
from app.tools import docs_mcp, flyai_mcp, image_mcp, maps_mcp, web_mcp, weather_mcp
from app.tools.docs_mcp import LIBRARY_TOOL, docs_tools
from app.tools.flyai_mcp import FLIGHT_TOOL, ITINERARY_TOOL, TRAIN_TOOL, TravelTool
from app.tools.gateway import IMAGE_MIME_TYPES, MAX_UPLOAD_BYTES, GatewayClient
from app.tools.image_mcp import ImageTool
from app.tools.location import GEO_META_KEY
from app.tools.maps_mcp import PLACE_TOOL, ROUTE_TOOL, MapsTool
from app.tools.research_tools import TIME_TOOL, make_research_tools
from app.tools.vision import ImageUris, view_prompt
from app.graph.research.history import (ASK_TOOL, CREATE_TASK_TOOL, CREATE_TOOL, DELETE_TASK_TOOL, EDIT_TOOL, FILE_TOOL, LIST_TASKS_TOOL,
                                        PAGES_TOOL, RUN_TOOL, SKILL_TOOL, TASK_TOOLS, UPDATE_TASK_TOOL, VIEW_TOOL, WRITE_TOOLS)
from app.tools.weather_mcp import WEATHER_TOOL, WeatherTool
from app.tools.web_mcp import READ_TOOL, SEARCH_TOOL, WebTool

log = logging.getLogger(__name__)

PROBE_WORKERS = 4  # 单条送审同时发几个
TITLE_TIMEOUT = 8  # 照 Fusion：起标题的超时（秒）
FIRST_TOKEN_S = 30  # 主 agent、子 agent 等第一个片段最多多少秒，过了换备用（2026-11-08 Sean 定，见 model_guard 的说明）。实测 V4 Pro 10 万 token 没命中缓存约 10 秒
WHEN_TIMEOUT = 20  # 定时任务表单里把一句话说的时间转成 cron 的超时（秒）：用户在表单里等着
ROUTE_TIMEOUT = 10  # Auto 第一句话判断难易的超时（秒）：慢了当复杂，不让用户多等
TITLE_MAX_TOKENS = 64  # 起标题最多生成这么多：标题要的是 15 个字以内，模型不照做、去回答问题时到这里就截住
SUMMARY_MAX_TOKENS = 2000  # 写短版最多生成这么多（要的是 300 词、600 字以内）

# ---- 结构化输出 schema（扁平、全部 required，符合 strict 模式） ----


class Route(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(description="One short sentence on why")
    simple: bool = Field(description="True if a lightweight model can answer this conversation well")


class When(BaseModel):
    """一句话说的“什么时候跑”转成的：重复的给 cron，只跑一次的给 run_at，看不懂的两样都空着。"""
    model_config = ConfigDict(extra="forbid")
    cron: str = Field(description="For a repeating schedule: a 5-field cron expression in Asia/Shanghai time. Otherwise an empty string.")
    run_at: str = Field(description="For a single run: the date and time in Asia/Shanghai as 'YYYY-MM-DD HH:MM'. Otherwise an empty string.")


class Suggestions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    questions: list[str] = Field(description="Three follow-up questions the user may want to ask")


# ---- 协议 ----


class ResearchPlanner(Protocol):
    gateway: GatewayClient  # 按编号取图、删图（画的图存在 image-service 里，见 app.tools.gateway）
    clock: Clock  # 模型看得到的当前时间（见 app.clock）
    catalog: Catalog  # 模型选项（见 app/models.toml）

    def usable(self, ref: str) -> bool: ...  # 这个模型能不能用（配了 key）

    def chat_model(self, use: ModelUse, *, sub: bool = False) -> BaseChatModel: ...  # 主 agent（sub 是子 agent）这一轮用的模型

    def tools(self) -> list: ...

    async def connect_tools(self) -> None: ...  # 连上还没连上的 MCP 工具（见 McpTools）；有没连上的照常抛出（见 research_runner）

    async def title(self, text: str) -> str: ...

    async def route(self, text: str) -> bool: ...  # Auto 第一句话：简单的（轻量模型就够）返回 True；出错照常抛出（调用方当复杂）

    async def suggest(self, question: str, reply: str) -> list[str]: ...

    async def when(self, text: str, now: str) -> tuple[str, str]: ...  # 一句话说的什么时候跑 →（cron，run_at），看不懂的都是空的（见 When）

    async def blocked(self, texts: Sequence[str]) -> list[bool]: ...

    async def summarize(self, prompt: str) -> str: ...

    async def image_uri(self, image_id: str) -> str | None: ...  # 按编号取图给模型看（data URI）；服务里没了是 None（见 app.tools.vision）

    async def view_image(self, uri: str, question: str) -> str: ...  # 看图工具：看图的模型看这张图、回答问题（见 app.tools.vision）

    def dream(self, prompt: str) -> str: ...  # 整理记忆：提示词进，json 文字出（见 graph.research.memory）。后台线程里调，同步的


# ---- 思考计时 ----

THINKING_MS = "thinking_ms"  # 思考用时记在消息的 response_metadata 里的键


class ThinkingClock:
    """一次模型调用思考了多久：从第一个思考片段到第一个正文或工具调用片段，还没等到就算到现在。"""

    def __init__(self) -> None:
        self._start: float | None = None
        self._end: float | None = None

    def see(self, msg: AIMessageChunk) -> bool:
        """记下一个片段。返回 True：思考到这个片段为止（它是思考之后第一个正文或工具调用片段）。"""
        t = time.monotonic()
        if history.thinking_of(msg):
            self._start = self._start or t
        elif self._start is not None and self._end is None and (history.text_of(msg) or msg.tool_call_chunks):
            self._end = t
            return True
        return False

    def ms(self) -> int | None:
        """没有思考片段就是 None。"""
        return None if self._start is None else int(((self._end or time.monotonic()) - self._start) * 1000)


class ThinkingTimer(BaseCallbackHandler):
    """记下每次模型调用思考了多久（见 ThinkingClock），写进这条消息的 response_metadata[THINKING_MS]，随消息存进检查点。
    只有流式调用才有片段，才计时。用户点了停止、调用没跑完的，由运行器存那半截消息时一起记（见 api.research_runner.StreamBuffer）。
    run_inline：异步调用时直接在事件循环里调（只记个时间），不然每个片段都要转到线程池里调一次。"""

    run_inline = True

    def __init__(self) -> None:
        self._mu = threading.Lock()
        self._runs: dict[UUID, ThinkingClock] = {}

    def on_chat_model_start(self, serialized, messages, *, run_id: UUID, **kwargs: Any) -> None:
        pass  # 不实现的话回调管理器会退回 on_llm_start，把消息全转成字符串

    def on_llm_new_token(self, token, *, chunk=None, run_id: UUID, **kwargs: Any) -> None:
        msg = getattr(chunk, "message", None)
        if not isinstance(msg, AIMessageChunk):
            return
        with self._mu:
            self._runs.setdefault(run_id, ThinkingClock()).see(msg)

    def on_llm_end(self, response, *, run_id: UUID, **kwargs: Any) -> None:
        with self._mu:
            clock = self._runs.pop(run_id, None)
        ms = clock.ms() if clock else None
        if ms is None or not response.generations or not response.generations[0]:
            return
        msg = getattr(response.generations[0][0], "message", None)
        if msg is not None:  # 就是最后存进 state 的那个消息对象
            msg.response_metadata[THINKING_MS] = ms

    def on_llm_error(self, error, *, run_id: UUID, **kwargs: Any) -> None:
        with self._mu:
            self._runs.pop(run_id, None)


# ---- 聊天模型工厂 ----

ARK_PROVIDER = "volcengine"  # 豆包消息的 response_metadata["model_provider"]（见 COMPAT）


def _take_thinking(msg: BaseMessage, said: dict, provider: str) -> None:
    """接口回来的思考字段（整条的 message 或流式的 delta）放进 additional_kwargs，提供方标成这一家的（见 ChatCompat）。"""
    msg.response_metadata = {**msg.response_metadata, "model_provider": provider}
    for k in history.THINKING_KEYS:
        if said.get(k) is not None:
            msg.additional_kwargs[k] = said[k]


def _pass_back(msgs: list[BaseMessage], payload: dict, keys: Sequence[str]) -> None:
    """模型消息 additional_kwargs 里的这几样原样放回发出去的那条 assistant 消息。条数对不上（转换时合并或拆开了消息）就不动。"""
    if len(msgs) != len(payload.get("messages", [])):
        return
    for m, d in zip(msgs, payload["messages"]):
        if isinstance(m, AIMessage):
            d.update({k: m.additional_kwargs[k] for k in keys if m.additional_kwargs.get(k) is not None})


def make_chat_model(ref: str, *, thinking: bool, effort: str = "", timeout: int = 180, callbacks: list | None = None,
                    max_tokens: int | None = None, guard: str | None = None, purpose: str = costs.AGENT,
                    first_token_s: float | None = None) -> BaseChatModel:
    """按"厂商:模型"建聊天模型（LangChain init_chat_model 的写法，模型选项见 app/models.toml）。effort 是思考强度，空的是厂商默认。
    不直接用 init_chat_model：它只建得出 LangChain 自己的类，我们要的是补过的子类（见下面各家的函数）。接新的一家：OpenAI 兼容接口的
    在 COMPAT 里加一行（开关思考的参数先实测），别的在 PROVIDERS 里加一个建模型的函数。
    每次调用都过熔断，服务商的错误换成 ModelUnavailable / ContentBlocked（见 app.model_guard）。
    熔断默认按模型名记，同一个模型的各种用途一起断开；guard 给了就这个用途单独记（见 LiveResearchPlanner 的起标题）。
    first_token_s：流式调用等第一个有内容的片段最多多少秒，过了算不可用（见 model_guard）；不给是不限。
    每次调用记一行成本（见 app.costs），purpose 是记账时的用途：主 agent、子 agent 用的是 agent（子 agent 的由 task 工具标出来），
    内部用途是它的名字（见 role_model）。"""
    provider, _, name = ref.partition(":")
    build = PROVIDERS.get(provider)
    if build is None:
        raise ValueError(f"未知的模型提供方：{provider}")
    return build(name, thinking=thinking, effort=effort, timeout=timeout, callbacks=callbacks, max_tokens=max_tokens, guard=guard,
                 purpose=purpose, first_token_s=first_token_s)


def usable(ref: str) -> bool:
    """这个模型能不能用：认得这家、配了 key。"""
    provider = ref.partition(":")[0]
    return provider in PROVIDERS and bool(API_KEYS[provider]())


class Compat(NamedTuple):
    """一家 OpenAI 兼容接口：思考在 reasoning_content 里（豆包还有加密原文 encrypted_content），各家只是开关思考的参数不一样。
    2026-11-05 逐家实测过（默认思不思考、怎么关、带工具时传回思考报不报错、流式的字段），结果写在下面 COMPAT 各家的说明里。"""

    label: str  # 消息的 response_metadata["model_provider"]：不能用 openai 这类 LangChain 专门解析的名字，不然读不到思考（见 ChatCompat）
    base_url: Callable[[], str]
    key: Callable[[], str | None]
    key_name: str
    on: dict  # 开思考时请求里带的（放进 extra_body）
    off: dict | None  # 关思考时带的；None 是关不掉：这些模型的选项写 thinking = "always"，要了关思考也照常思考
    effort: bool = True  # 认 reasoning_effort（思考强度，选项里写了 effort 才带）
    temperature: float | None = None


_OFF = {"thinking": {"type": "disabled"}}

COMPAT: dict[str, Compat] = {
    # 豆包（火山方舟）：开关都要明说；思考只有开关，effort 不用
    "ark": Compat(ARK_PROVIDER, lambda: config.ARK_BASE_URL, lambda: config.ARK_API_KEY, "ARK_API_KEY",
                  {"thinking": {"type": "enabled"}}, _OFF, effort=False, temperature=0),
    # Kimi：默认思考，thinking disabled 能关（K3.1 Pro 实测，reasoning_effort=none 也行；enable_thinking 不认）
    "moonshot": Compat("moonshot", lambda: config.MOONSHOT_BASE_URL, lambda: config.MOONSHOT_API_KEY, "MOONSHOT_API_KEY", {}, _OFF),
    # Grok：一直思考，关不掉（thinking disabled 不理，reasoning_effort=none 报 400）；思考多半不返回，只在用量里有 reasoning_tokens，带工具时偶尔回一两句
    "xai": Compat("xai", lambda: config.XAI_BASE_URL, lambda: config.XAI_API_KEY, "XAI_API_KEY", {}, None),
    # 千问（阿里云百炼）：默认思考，enable_thinking 开关
    "dashscope": Compat("dashscope", lambda: config.DASHSCOPE_BASE_URL, lambda: config.DASHSCOPE_API_KEY, "DASHSCOPE_API_KEY",
                        {"enable_thinking": True}, {"enable_thinking": False}),
    # 小米 MiMo：默认思考，thinking disabled 能关（enable_thinking 不认）
    "mimo": Compat("mimo", lambda: config.MIMO_BASE_URL, lambda: config.MIMO_API_KEY, "MIMO_API_KEY", {}, _OFF),
    # 智谱：默认思考。GLM-5.2 thinking disabled 能关；5.3 系列一直思考，传关思考报 400（"该模型始终思考"，选项写 always，不会传关）。
    # reasoning_effort 5.3 认 low/high/max，5.2 也认
    "zhipuai": Compat("zhipuai", lambda: config.ZHIPUAI_BASE_URL, lambda: config.ZHIPUAI_API_KEY, "ZHIPUAI_API_KEY", {}, _OFF),
    # 腾讯混元（TokenHub）：默认思考，thinking disabled 能关（enable_thinking 不认）
    "hunyuan": Compat("hunyuan", lambda: config.HUNYUAN_BASE_URL, lambda: config.HUNYUAN_API_KEY, "HUNYUAN_API_KEY", {}, _OFF),
    # TokenHub 上别家的模型（免费额度，见 models.toml 的 [[free]]）：和混元同一个地址、同一个 key，记账、熔断分开记。2026-11-08 逐个实测：
    # 默认思考，thinking disabled 能关（GLM 5.3 系列、MiniMax M3.1 Flash 关不掉，选项写的 always）；工具调用不带思考发回去也不报错
    # （直连 DeepSeek 报 400）；MiniMax 不带 reasoning_split 时思考夹在正文的 <think> 里，别家不认这个参数、带了也不影响
    "tokenhub": Compat("tokenhub", lambda: config.HUNYUAN_BASE_URL, lambda: config.HUNYUAN_API_KEY, "HUNYUAN_API_KEY",
                       {"reasoning_split": True}, {"reasoning_split": True, **_OFF}),
    # MiniMax：不带 reasoning_split 时 M3 的思考夹在正文的 <think> 里，带了才放进 reasoning_content；开思考的值是 adaptive，
    # 传 enabled 报 400，所以开的时候不传；M3.1 Flash 关不掉（关了报 400）
    "minimax": Compat("minimax", lambda: config.MINIMAX_BASE_URL, lambda: config.MINIMAX_API_KEY, "MINIMAX_API_KEY",
                      {"reasoning_split": True}, {"reasoning_split": True, **_OFF}),
}


def _compat(provider: str) -> Callable[..., BaseChatModel]:
    spec = COMPAT[provider]

    def build(name: str, *, thinking: bool, effort: str, timeout: int, callbacks: list | None, max_tokens: int | None,
              guard: str | None, purpose: str, first_token_s: float | None = None) -> BaseChatModel:
        """走 ChatOpenAI，它只认 OpenAI 官方的字段，各家的思考不取，这里补（见 ChatCompat）。"""
        from langchain_openai import ChatOpenAI

        class ChatCompat(GuardedChatModel, MeteredChatModel, ChatOpenAI):
            """OpenAI 兼容接口的一家。思考放进 additional_kwargs：reasoning_content 是页面上显示的思考；豆包 2.x 还回 encrypted_content
            （加密的思考原文）。提供方标成这一家的名字，不用 ChatOpenAI 标的 openai：标成 openai 的话 content_blocks 按 OpenAI 的格式读，
            读不到 additional_kwargs 里的思考（见 history.thinking_of）。
            发出去时原样传回，之前几轮的也传（和 DeepSeek 一样，下一轮发出去的开头不变）：方舟文档说带工具的多轮对话不传加密原文推理效果会下降，
            改过的报 Invalid signature；别家实测传不传都不报错。"""

            def _guard_key(self) -> str:  # 按“厂商:模型”：直连的和托管在百炼上的同一个模型（免费额度）各断各的
                return guard_key(f"{provider}:{name}", guard)

            def _first_token_s(self) -> float | None:
                return first_token_s

            def _cost_ref(self) -> str:
                return f"{provider}:{name}"

            def _cost_purpose(self) -> str:
                return purpose

            def _create_chat_result(self, response, generation_info=None):
                result = super()._create_chat_result(response, generation_info)
                if isinstance(response, dict):
                    said = (response.get("choices") or [{}])[0].get("message") or {}
                else:  # openai 的对象：多出来的字段当属性取（整个 model_dump 的话，结构化输出的 parsed 字段会报序列化警告）
                    msg = getattr((getattr(response, "choices", None) or [None])[0], "message", None)
                    said = {k: getattr(msg, k, None) for k in history.THINKING_KEYS}
                for g in result.generations[:1]:
                    _take_thinking(g.message, said, spec.label)
                return result

            def _convert_chunk_to_generation_chunk(self, chunk, default_chunk_class, base_generation_info):
                gen = super()._convert_chunk_to_generation_chunk(chunk, default_chunk_class, base_generation_info)
                if gen and (choices := chunk.get("choices")):
                    _take_thinking(gen.message, choices[0].get("delta") or {}, spec.label)
                return gen

            def _get_request_payload(self, input_, *, stop=None, **kwargs):
                payload = super()._get_request_payload(input_, stop=stop, **kwargs)
                _pass_back(self._convert_input(input_).to_messages(), payload, history.THINKING_KEYS)
                return payload

        key = spec.key()
        if not key:
            raise RuntimeError(f"未设置 {spec.key_name}")
        body = spec.on if thinking else (spec.off or {})
        kw: dict[str, Any] = {"reasoning_effort": effort} if thinking and effort and spec.effort else {}
        if spec.temperature is not None:
            kw["temperature"] = spec.temperature
        return ChatCompat(
            model=name, base_url=spec.base_url(), api_key=key, extra_body=dict(body) or None, timeout=timeout, max_retries=2,
            stream_usage=True, callbacks=callbacks, max_tokens=max_tokens, **kw,
        )

    return build


def _deepseek(name: str, *, thinking: bool, effort: str, timeout: int, callbacks: list | None, max_tokens: int | None,
              guard: str | None, purpose: str, first_token_s: float | None = None) -> BaseChatModel:
    """DeepSeek 思考模式下：带工具的请求要把 reasoning_content 原样传回（langchain-openai / langchain-deepseek 都不做，这里补）。
    同一轮里的不传接口报 400；之前几轮的照它现在的文档也传，会拼进上下文，只传这一轮的话，下一轮上一轮的消息变了，前缀缓存从那里断
    （2026-11-01 Sean 定）。不接受强制 tool_choice（with_structured_output 会设），这里去掉；temperature 无效。"""
    from langchain_deepseek import ChatDeepSeek

    if not config.DEEPSEEK_API_KEY:
        raise RuntimeError("未设置 DEEPSEEK_API_KEY")

    class ChatDeepSeekRT(GuardedChatModel, MeteredChatModel, ChatDeepSeek):
        def _guard_key(self) -> str:
            return guard_key(f"deepseek:{name}", guard)

        def _first_token_s(self) -> float | None:
            return first_token_s

        def _cost_ref(self) -> str:
            return f"deepseek:{name}"

        def _cost_purpose(self) -> str:
            return purpose

        def _get_request_payload(self, input_, *, stop=None, **kwargs):
            payload = super()._get_request_payload(input_, stop=stop, **kwargs)
            if thinking and payload.get("tool_choice") not in (None, "auto", "none"):
                payload.pop("tool_choice")
            _pass_back(self._convert_input(input_).to_messages(), payload, (history.REASONING,))
            return payload

    kw: dict[str, Any] = ({"reasoning_effort": effort} if effort else {}) if thinking else {"temperature": 0}
    return ChatDeepSeekRT(
        model=name, api_key=config.DEEPSEEK_API_KEY, api_base=config.DEEPSEEK_BASE_URL,
        extra_body={"thinking": {"type": "enabled" if thinking else "disabled"}}, timeout=timeout, max_retries=2,
        stream_usage=True, callbacks=callbacks, max_tokens=max_tokens, **kw,
    )


PROVIDERS: dict[str, Callable[..., BaseChatModel]] = {"deepseek": _deepseek, **{p: _compat(p) for p in COMPAT}}  # 厂商 → 建模型的函数
API_KEYS: dict[str, Callable[[], str | None]] = {"deepseek": lambda: config.DEEPSEEK_API_KEY, **{p: c.key for p, c in COMPAT.items()}}


def role_model(catalog: Catalog, role: str, **kw: Any) -> BaseChatModel:
    """内部用途（见 models.toml 的 [roles]）直连的模型，不走免费额度：只有单条送审用（见 LiveResearchPlanner.blocked），别的用 RoleModel。"""
    use = catalog.role(role)
    return make_chat_model(use.ref, thinking=use.thinking, effort=use.effort, purpose=role, **kw)


class RoleModel:
    """内部用途（起标题、写短版、评测的裁判……，见 models.toml 的 [roles]）用的模型：先走同一个模型的免费额度（[[free]] 的 same_as），
    没成（见 model_guard.free_failed）这次换直连；额度用完的记下，以后不再走（见 Catalog.role_uses）。每次调用现挑，到期了下一次就直连。
    kw 是建模型的参数（超时、熔断单独记的用途……，见 make_chat_model），免费的、直连的一样。
    shape 把聊天模型包成这次要调的（结构化输出、bind 参数），调用方给。"""

    def __init__(self, catalog: Catalog, role: str, usable: Callable[[str], bool], **kw: Any) -> None:
        self.catalog, self.role, self.usable, self.kw = catalog, role, usable, kw
        self._models: dict[str, BaseChatModel] = {}
        self.model(catalog.role(role))  # 直连的先建好：没配 key 启动就报错

    def model(self, use: ModelUse) -> BaseChatModel:
        if use.ref not in self._models:
            self._models[use.ref] = make_chat_model(use.ref, thinking=use.thinking, effort=use.effort, purpose=self.role, **self.kw)
        return self._models[use.ref]

    async def ainvoke(self, messages: Any, config: dict | None = None, shape: Callable[[BaseChatModel], Any] = lambda m: m) -> Any:
        *frees, direct = self.catalog.role_uses(self.role, self.usable)
        for use in frees:
            try:
                return await shape(self.model(use)).ainvoke(messages, config=config)
            except Exception as e:
                if not self._switch(use, e):
                    raise
        return await shape(self.model(direct)).ainvoke(messages, config=config)

    def invoke(self, messages: Any, config: dict | None = None, shape: Callable[[BaseChatModel], Any] = lambda m: m) -> Any:
        *frees, direct = self.catalog.role_uses(self.role, self.usable)
        for use in frees:
            try:
                return shape(self.model(use)).invoke(messages, config=config)
            except Exception as e:
                if not self._switch(use, e):
                    raise
        return shape(self.model(direct)).invoke(messages, config=config)

    def _switch(self, use: ModelUse, e: Exception) -> bool:
        """免费额度这次没成，换不换直连：该换的（见 model_guard.free_failed）记下、打日志；别的（结构化输出没按格式……）照常抛出。"""
        if not free_failed(e):
            return False
        if isinstance(e, FreeTierUsedUp):
            self.catalog.used_up(use.ref)
        log.warning("%s 的免费额度这次没成，换直连：%s: %s: %s", self.role, use.ref, type(e).__name__, e)
        return True


# ---- 真实模型 ----


def _structured(llm, schema):
    """结构化输出走工具调用（强制调这个工具、strict）：DeepSeek 只有这一种（langchain-deepseek 把 json_schema 也换成它）；
    百炼、TokenHub 上的 DeepSeek 有的不认 json_schema（400），强制调工具都认（2026-11-08 实测）。
    模型偶尔直接回一段文字、不调工具，langchain 这时给 None 而不报错。
    转成异常，交给调用方的重试或失败处理，不让 None 流进后面的步骤。"""

    def parsed(out: dict):
        if out["parsed"] is None:
            raise RuntimeError(f"模型没有按结构返回：{out['parsing_error'] or '没有调用结构化输出'}")
        return out["parsed"]

    return llm.with_structured_output(schema, method="function_calling", strict=True, include_raw=True) | parsed


class McpTools:
    """agent-tools 的 MCP 工具：搜索、读页、画图、地图（查地点、比路线）、航班火车、天气、查文档（Context7）。target 是各自的 MCP 地址
    （网关的客户端，或者进程内的假服务）；地图的两个工具在同一个服务里，共用一个地址；航班、火车也是；找库、查文档也是。
    没连上的：搜索、读页、画图、地图、航班火车先用同名的占位工具（调了说服务暂时连不上，见 app.tools.web_mcp、image_mcp、maps_mcp、flyai_mcp），
    天气、查文档先不带。wrap 是连上以后给每个工具再包的一层（评测录像，见 app.evals.tape）。"""

    def __init__(self, search: Any, read: Any, weather: Any, image: Any, maps: Any, flyai: Any, docs: Any,
                 wrap: Callable[[BaseTool], BaseTool] | None = None) -> None:
        self.web = [WebTool(SEARCH_TOOL, search), WebTool(READ_TOOL, read)]
        self.image = ImageTool(image)
        self.maps = [MapsTool(PLACE_TOOL, maps), MapsTool(ROUTE_TOOL, maps)]
        self.travel = [TravelTool(FLIGHT_TOOL, flyai), TravelTool(TRAIN_TOOL, flyai)]
        self.weather = WeatherTool(weather)
        self.docs = docs_tools(docs)
        for t in (*self.web, self.image, *self.maps, *self.travel, self.weather, *self.docs):
            t.wrap = wrap

    def tools(self, own: list) -> list:
        """顺序固定（搜索、读页、画图、地图、航班火车、灵稿自己的、天气、找库、查文档）：工具列表在请求的前缀里，顺序变了前缀缓存就断了。"""
        return [*(t.current() for t in self.web), self.image.current(), *(t.current() for t in self.maps),
                *(t.current() for t in self.travel), *own, *([self.weather.tool] if self.weather.tool else []),
                *(t.tool for t in self.docs if t.tool)]

    async def connect(self) -> None:
        """同时连还没连上的，连上一个算一个；有没连上的抛 RuntimeError（第一个的原因在 __cause__ 里）。"""
        todo = [t for t in (*self.web, self.image, *self.maps, *self.travel, self.weather, *self.docs) if t.tool is None]
        errors = [(t.name, e) for t, e in zip(todo, await asyncio.gather(*(t.connect() for t in todo), return_exceptions=True), strict=True)
                  if isinstance(e, BaseException)]
        if errors:
            raise RuntimeError(f"没连上 {'、'.join(n for n, _ in errors)}：{type(errors[0][1]).__name__}: {errors[0][1]}") from errors[0][1]


class LiveResearchPlanner:
    def __init__(self, gateway: GatewayClient | None = None, scene: str = "research", *, clock: Clock | None = None,
                 wrap_tool: Callable[[BaseTool], BaseTool] | None = None, catalog: Catalog | None = None) -> None:
        """scene 是调 agent-tools 时记账的场景（网关按它分开记）：评测用 research_eval。clock、wrap_tool 评测回放用（见 app.evals.tape）。"""
        self.clock = clock or Clock()
        self.catalog = catalog or model_catalog.load()
        if unknown := sorted(r for r in self.catalog.refs() if r.partition(":")[0] not in PROVIDERS):
            raise ValueError(f"models.toml 里有不认得的厂商：{unknown}")
        self._models: dict[ModelUse, BaseChatModel] = {}  # 主 agent、子 agent 用的模型，用到时才建（见 chat_model）
        # 内部用途各用哪个模型见 models.toml 的 [roles]，都不开思考（整理记忆除外）：都是小活，开思考慢得多。
        # 先走同一个模型的免费额度（见 RoleModel）；单条送审不走：只认得 DeepSeek 的拦截（见 app.model_guard.is_blocked）。
        # 起标题照 Fusion 超时短：标题是锦上添花，慢了、坏了就用原话（见 graph.research.agent._TitleJob）。
        # 熔断单独记：超时短只是不想等，不说明服务坏了，不能把同一个模型上的子 agent、写短版一起断开；
        # 连续超时就先不起标题（断开期间直接用原话，回答也不用再等它）
        self._titler = RoleModel(self.catalog, "title", self.usable, timeout=TITLE_TIMEOUT, max_tokens=TITLE_MAX_TOKENS, guard="起标题")
        self._suggester = RoleModel(self.catalog, "suggest", self.usable, timeout=120)
        self._prober = role_model(self.catalog, "probe", timeout=120)
        self._summarizer = RoleModel(self.catalog, "summarize", self.usable, timeout=120, max_tokens=SUMMARY_MAX_TOKENS)
        self._dreamer = RoleModel(self.catalog, "dream", self.usable, timeout=300)
        self._router = RoleModel(self.catalog, "route", self.usable, timeout=ROUTE_TIMEOUT, guard="判断难易")  # 熔断单独记，理由和起标题一样
        self._scheduler = RoleModel(self.catalog, "schedule", self.usable, timeout=WHEN_TIMEOUT, guard="认时间")  # 定时任务表单里一句话说的时间
        self._viewer = RoleModel(self.catalog, "vision", self.usable, timeout=120, guard="看图")  # 看图工具；熔断单独记：它坏了不拦别的用 Flash 的
        # Auto 的两个、备用的先建好：没配 key 在这里就报错，不等到第一个对话
        auto = self.catalog.plan(None, None, self.usable)
        self.chat_model(auto.agent)
        self.chat_model(auto.subagent, sub=True)
        self.chat_model(self.catalog.plan(self.catalog.auto.fallback, None, self.usable).agent)
        url, key = config.AGENT_TOOLS_URL, config.AGENT_TOOLS_API_KEY
        self.gateway = gateway or GatewayClient(url, key, scene=scene)  # 按编号取图、删图（图存在 image-service 里）
        self._image_uris = ImageUris(self.gateway)
        self._tools = make_research_tools(self.clock)
        self._mcp = McpTools(lambda: web_mcp.gateway_target(SEARCH_TOOL, url, key, scene=scene),
                             lambda: web_mcp.gateway_target(READ_TOOL, url, key, scene=scene),
                             lambda: weather_mcp.gateway_target(url, key, scene=scene),
                             lambda: image_mcp.gateway_target(url, key, scene=scene),
                             lambda: maps_mcp.gateway_target(url, key, scene=scene),
                             lambda: flyai_mcp.gateway_target(url, key, scene=scene),
                             lambda: docs_mcp.gateway_target(url, key, scene=scene), wrap=wrap_tool)

    def usable(self, ref: str) -> bool:
        return usable(ref)

    def chat_model(self, use: ModelUse, *, sub: bool = False) -> BaseChatModel:
        """主 agent、子 agent 用的模型：同样的（模型、思考开关、强度）共用一个，用到时才建。以后后台改了选项，作废这里就能不重启生效。
        sub 不影响建出来的模型（主 agent、子 agent 用同一个模型时熔断一起断开），只是离线的假实现用它分开主 agent 和子 agent。"""
        if (m := self._models.get(use)) is None:
            m = self._models[use] = make_chat_model(use.ref, thinking=use.thinking, effort=use.effort, callbacks=[ThinkingTimer()],
                                                    first_token_s=FIRST_TOKEN_S, max_tokens=self.catalog.max_output)
        return m

    def tools(self) -> list:
        return self._mcp.tools(self._tools)

    async def connect_tools(self) -> None:
        await self._mcp.connect()

    async def title(self, text: str) -> str:
        """调用方不带这次运行的上下文来调（见 agent._TitleJob），字不进页面。"""
        out = await self._titler.ainvoke([("user", prompts.render("title.prompt", content=text))], config={"run_name": "title"})
        return str(out.content).strip()

    async def route(self, text: str) -> bool:
        res = await self._router.ainvoke([("user", prompts.render("route.prompt", message=text))], {"run_name": "route"}, lambda m: _structured(m, Route))
        log.info("Auto 判断难易：%s（%s）", "简单" if res.simple else "复杂", res.reason)
        return res.simple

    async def when(self, text: str, now: str) -> tuple[str, str]:
        res = await self._scheduler.ainvoke([("user", prompts.render("scheduled.when", text=text, now=now))], {"run_name": "schedule"},
                                            lambda m: _structured(m, When))
        return res.cron.strip(), res.run_at.strip()

    async def suggest(self, question: str, reply: str) -> list[str]:
        res = await self._suggester.ainvoke([("user", prompts.render("suggest.prompt", question=question, reply=reply))], {"run_name": "suggest"},
                                            lambda m: _structured(m, Suggestions))
        return [q.strip() for q in res.questions if q.strip()]

    async def blocked(self, texts: Sequence[str]) -> list[bool]:
        """每段文字单独发一次（只有这段、不思考、只要 1 个 token），看内容审核拦不拦，同时最多 PROBE_WORKERS 个。服务不可用照常抛出。
        在 agent 调模型的那一步里调：片段标 nostream，不进这次运行的消息流（不然页面上会当成回答）。"""
        probe = self._prober.bind(max_tokens=1)
        slots = asyncio.Semaphore(PROBE_WORKERS)

        async def one(text: str) -> bool:
            async with slots:
                try:
                    await probe.ainvoke([("user", text)], config={"tags": [TAG_NOSTREAM]})
                except ContentBlocked:
                    return True
                return False

        return await aio.gather(*(one(t) for t in texts))

    async def summarize(self, prompt: str) -> str:
        """在 agent 调模型之前那一步里调（点了停止跟着这次运行一起取消），片段标 nostream，不进这次运行的消息流。"""
        out = await self._summarizer.ainvoke([("user", prompt)], config={"tags": [TAG_NOSTREAM], "run_name": "summarize"})
        return str(out.content).strip()

    async def image_uri(self, image_id: str) -> str | None:
        return await self._image_uris.get(image_id)

    async def view_image(self, uri: str, question: str) -> str:
        """在工具里调：片段标 nostream，不进这次运行的消息流（页面上只显示“看图”这一步）。"""
        out = await self._viewer.ainvoke(view_prompt(uri, question), {"tags": [TAG_NOSTREAM], "run_name": "view_image"})
        return out.text.strip()

    def dream(self, prompt: str) -> str:
        """按 JSON 输出（response_format json_object）：开着思考也能用，不像结构化输出要强制调工具。"""
        out = self._dreamer.invoke([("user", prompt)], {"run_name": "dream"}, lambda m: m.bind(response_format={"type": "json_object"}))
        return str(out.content)


# ---- 离线假实现 ----


FAKE_PLACES = {"广州": "广东省·广州", "北京市·北京·朝阳": "北京市·北京·朝阳", "辽宁省·朝阳": "辽宁省·朝阳"}
FAKE_SKY = ["晴", "多云", "小雨", "阴"]
FAKE_HERE = "广东省·深圳·福田"  # 假服务按用户的当前位置查出来的地方（给了位置就是这里，不看坐标）
FAKE_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def _fake_device(ctx: Context | None) -> dict | None:
    """这次调用带来的用户位置（MCP 请求 _meta 里的 agent-tools/geolocation，见 app.tools.location）；没带是 None。"""
    request = ctx.request_context if ctx is not None else None
    meta = getattr(request, "meta", None)
    if meta is not None and not isinstance(meta, dict):
        meta = meta.model_dump() if hasattr(meta, "model_dump") else vars(meta)
    raw = (meta or {}).get(GEO_META_KEY)
    return raw if isinstance(raw, dict) and "longitude" in raw and "latitude" in raw else None


def _fake_forecast(location: str, requested_date: str | None, here: dict | None | bool = False) -> dict:
    """假的 weather-service（结果的样子照真的，见 agent-tools 的 services/weather/README.md）：地方只有广州和两个朝阳；
    逐日从北京时间今天起 15 天（没问哪天给 4 天），逐小时从这个小时起 7 天（没问哪天给 24 个）、每天 14～16 点有雨。
    here 不是 False：按用户的当前位置查（给了位置是 FAKE_HERE，没给报 location_unavailable）。"""
    if here is None:
        return {"ok": False, "error": {"code": "location_unavailable", "message": "The device location was not provided.", "retryable": False}}
    if location.strip() == "朝阳":
        return {"ok": False, "error": {"code": "ambiguous_location", "message": "The place name matches several areas.",
                                       "retryable": False, "candidates": ["北京市·北京·朝阳", "辽宁省·朝阳"]}}
    place = FAKE_HERE if here else next((label for name, label in FAKE_PLACES.items() if name in location), None)
    if place is None:
        return {"ok": False, "error": {"code": "location_not_found", "message": "The weather service could not find this place.",
                                       "retryable": False}}
    now = datetime.now(timezone(timedelta(hours=8))).replace(minute=0, second=0, microsecond=0)
    today = now.date()
    days = [{"date": (d := today + timedelta(days=k)).isoformat(), "weekday": FAKE_WEEKDAYS[d.weekday()],
             "day_weather": FAKE_SKY[k % len(FAKE_SKY)], "night_weather": "晴", "high_c": 30 - k, "low_c": 21 - k,
             "day_wind_direction": "北风", "day_wind_power": "1-3级"}
            for k in range(15)]
    hourly = []
    for k in range(168):
        at = now + timedelta(hours=k)
        wet = 14 <= at.hour <= 16
        hourly.append({"time": at.isoformat(), "temp_c": 22 + round(8 * max(0.0, 1 - abs(at.hour - 14) / 9)),
                       "weather": "小雨" if wet else "晴", "pop": 70 if wet else 0, "precip_mm": 1.2 if wet else 0.0})
    out: dict = {"ok": True, "resolved_location": place, "local_today": today.isoformat()}
    limitations = []
    if requested_date:
        try:
            ahead = (date.fromisoformat(requested_date) - today).days
        except ValueError:
            return {"ok": False, "error": {"code": "invalid_arguments", "message": "requested_date must be YYYY-MM-DD", "retryable": False}}
        out["requested_date"] = requested_date
        if not 0 <= ahead < 7:  # 逐小时只在没指定日期、问今天起 7 天内的某天时取
            hourly = []
        if picked := [d for d in days if d["date"] == requested_date]:
            days, hourly = picked, [h for h in hourly if h["time"][:10] == requested_date]
        else:  # 不在范围里：一天都不给，只给能查的头尾两天
            out["forecast_range"] = {"first_date": days[0]["date"], "last_date": days[-1]["date"]}
            days, hourly = [], []
            limitations.append("requested_date_not_covered")
    else:
        days, hourly = days[:4], hourly[:24]
    out |= {"day_count": len(days), "forecast_days": days}
    if hourly:
        wet = [h for h in hourly if h["precip_mm"] > 0]
        peak = max(hourly, key=lambda h: h["pop"])
        summary = {"window": f"{hourly[0]['time']} ~ {hourly[-1]['time']}", "temp_min_c": min(h["temp_c"] for h in hourly),
                   "temp_max_c": max(h["temp_c"] for h in hourly), "max_pop_percent": peak["pop"], "max_pop_time": peak["time"],
                   "precipitation_hours": len(wet)}
        if wet:
            summary |= {"first_precipitation_time": wet[0]["time"], "last_precipitation_time": wet[-1]["time"],
                        "total_precip_mm": round(sum(h["precip_mm"] for h in wet), 1)}
        out |= {"hourly": hourly, "hourly_summary": summary}
    return out | {"fetched_at": now.isoformat(timespec="seconds"), "limitations": limitations}


def fake_weather_server() -> FastMCP:
    """进程内的假 weather-service（MCP），离线模式、测试、评测用。"""
    server = FastMCP("weather")

    @server.tool(name=WEATHER_TOOL, description="Get the weather forecast for a named place (offline fake of the QWeather service).",
                 output_schema=None)
    async def get_weather(location: str, requested_date: str | None = None,
                          location_source: Literal["named", "current_location"] = "named", ctx: Context | None = None) -> ToolResult:
        res = _fake_forecast(location, requested_date, _fake_device(ctx) if location_source == "current_location" else False)
        if not res["ok"]:
            text = f"No forecast was fetched: {res['error']['code']}. Do not fabricate weather facts."
        else:
            text = json.dumps({k: v for k, v in res.items() if k != "hourly"}, ensure_ascii=False)
        return ToolResult(content=text, structured_content=res)

    return server


FAKE_AMBIGUOUS_PLACE = "鼓楼"  # 假 maps-service 里重名的地名
_FAKE_MAPS_HIDDEN = {"ok", "photo_url", "map_url", "provider", "providers"}  # 照 maps-service：模型看不到的字段


def _fake_for_model(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _fake_for_model(v) for k, v in value.items() if k not in _FAKE_MAPS_HIDDEN}
    if isinstance(value, list):
        return [_fake_for_model(v) for v in value]
    return value


def _fake_maps_failure(code: str, place: str, argument: str) -> ToolResult:
    error: dict[str, Any] = {"code": code, "message": code, "retryable": code == "ambiguous_location", "place_name": place}
    if code == "ambiguous_location":
        error |= {"candidate_argument": argument, "candidates": [
            {"candidate": 1, "city": "北京市", "district": "东城区", "category": "风景名胜", "location": "116.39,39.94"},
            {"candidate": 2, "city": "南京市", "district": "鼓楼区", "category": "区县级地名", "location": "118.77,32.06"}]}
    return ToolResult(content=f"No result was fetched: {code} for {place}. Do not fabricate place or route facts.",
                      structured_content={"ok": False, "error": error})


def fake_maps_server() -> FastMCP:
    """进程内的假 maps-service（MCP）：查地点给两个固定的地方，比路线按要的方式给固定的路线；地名是 FAKE_AMBIGUOUS_PLACE 时重名。
    结果的样子照 agent-tools 的 services/maps/README.md。"""
    server = FastMCP("maps")

    @server.tool(name=PLACE_TOOL, description="Search for places in mainland China (offline fake of the map service).", output_schema=None)
    async def place_search(query: str, anchor_source: Literal["named", "current_location", "none"], city: str | None = None,
                           near: str | None = None, near_candidate: int | None = None, radius_m: int = 3000, limit: int = 5,
                           ctx: Context | None = None) -> ToolResult:
        here = anchor_source == "current_location"
        if here and _fake_device(ctx) is None:
            return _fake_maps_failure("location_unavailable", "current_location", "")
        if anchor_source == "named" and (near or "").strip() == FAKE_AMBIGUOUS_PLACE and near_candidate is None:
            return _fake_maps_failure("ambiguous_location", FAKE_AMBIGUOUS_PLACE, "near_candidate")
        places = [{"place_id": f"amap_FAKE{k}", "name": f"{query.split('|')[0]}{k}号店", "address": f"中山东一路{k}号", "district": "黄浦区",
                   "city": "上海市", "category": "餐饮服务;咖啡厅;咖啡厅", "rating": 4.5 - k / 10, "reference_cost_yuan": 30 + k * 5,
                   "map_url": f"https://uri.amap.com/marker?poiid=FAKE{k}&src=lingdraft", "provider": "amap",
                   **({"distance_m": 100 * k} if anchor_source == "named" or here else {})} for k in (1, 2)][:limit]
        res: dict[str, Any] = {"ok": True, "status": "success", "query": query, "result_count": len(places), "places": places,
                               "limitations": [], "providers": ["amap"]}
        if city:
            res["city"] = city
        if anchor_source == "named" and near:
            res |= {"near": near, "anchor": {"source": "named", "label": near.strip(), "city": "上海市"}}
        if here:  # 照真的：当前位置没有名字，只有哪个城市
            res["anchor"] = {"source": "current_location", "city": "上海市"}
        return ToolResult(content=json.dumps(_fake_for_model(res), ensure_ascii=False), structured_content=res)

    @server.tool(name=ROUTE_TOOL, description="Compare transport modes between two places (offline fake of the map service).", output_schema=None)
    async def route_compare(origin: str, destination: str, origin_source: Literal["named", "current_location"],
                            destination_source: Literal["named", "current_location"], modes: list[str], origin_city: str | None = None,
                            destination_city: str | None = None, origin_candidate: int | None = None, destination_candidate: int | None = None,
                            origin_place_id: str | None = None, destination_place_id: str | None = None,
                            requested_departure_time: str | None = None, ctx: Context | None = None) -> ToolResult:
        if "current_location" in (origin_source, destination_source) and _fake_device(ctx) is None:
            return _fake_maps_failure("location_unavailable", "current_location", "")
        if origin.strip() == FAKE_AMBIGUOUS_PLACE and origin_candidate is None:
            return _fake_maps_failure("ambiguous_location", FAKE_AMBIGUOUS_PLACE, "origin_candidate")
        made = {
            "driving": {"mode": "driving", "distance_m": 23007, "duration_s": 3540, "summary": "速度最快", "toll_yuan": 0, "provider": "amap"},
            "transit": {"mode": "transit", "duration_s": 3000, "fare_yuan": 5, "transit_type": "subway", "transfers": 0,
                        "walking_distance_m": 1061, "provider": "amap",
                        "legs": [{"kind": "walking", "distance_m": 43, "duration_s": 60},
                                 {"kind": "subway", "line_name": "地铁10号线", "departure_stop": origin.strip(), "arrival_stop": "豫园",
                                  "via_stop_count": 13, "distance_m": 18137, "duration_s": 2040, "entrance": "北2入口", "exit": "6口"},
                                 {"kind": "walking", "distance_m": 1018, "duration_s": 900}]},
            "walking": {"mode": "walking", "distance_m": 19000, "duration_s": 15000, "provider": "amap"},
        }
        routes = [made[m] for m in modes if m in made]
        res: dict[str, Any] = {"ok": True, "status": "success" if len(routes) == len(modes) else "degraded",
                               "origin": ({"source": "current_location", "city": "上海市"} if origin_source == "current_location"
                                          else {"source": "named", "label": origin.strip(), "city": "上海市"}),
                               "destination": ({"source": "current_location", "city": "上海市"} if destination_source == "current_location"
                                               else {"source": "named", "label": destination.strip(), "city": "上海市"}),
                               "routes": routes, "unavailable_modes": [m for m in modes if m not in made],
                               "limitations": ["departure_time_not_applied"] if requested_departure_time else [], "providers": ["amap"]}
        if requested_departure_time:
            res["requested_departure_time"] = requested_departure_time
        return ToolResult(content=json.dumps(_fake_for_model(res), ensure_ascii=False), structured_content=res)

    return server


FAKE_UNKNOWN_PLACE = "火星"  # 假 flyai 认不出的地名
FAKE_NO_SERVICE = "无班次"  # 假 flyai 查不到班次的目的地


def _fake_option_id(kind: str, number: str, day: str) -> str:
    return "opt_" + hashlib.sha256(f"{kind}|{number}|{day}".encode()).hexdigest()[:20]


def _fake_service(kind: str, origin: str, destination: str, day: str, number: str, carrier: str, dep: str, arr: str, minutes: int,
                  travel_class: str, price: float) -> dict:
    station = (lambda city: f"{city}机场") if kind == "flight" else (lambda city: f"{city}南站")
    return {"option_id": _fake_option_id(kind, number, day), "number": number, ("airline" if kind == "flight" else "train_type"): carrier,
            "departure": {"city": origin, "station": station(origin), **({"terminal": "T2"} if kind == "flight" else {}), "time": f"{day}T{dep}"},
            "arrival": {"city": destination, "station": station(destination), "time": f"{day}T{arr}", "day_offset": 0},
            "duration_minutes": minutes, "travel_class": travel_class, "price_yuan": price,
            "booking_url": f"https://router.feizhu.com/fake/{number}"}


def _fake_travel(kind: str, origin: str, destination: str, departure_date: str, query: dict) -> ToolResult:
    o, d = origin.strip(), destination.strip()
    if FAKE_UNKNOWN_PLACE in (o, d):
        which = "origin" if o == FAKE_UNKNOWN_PLACE else "destination"
        error = {"code": f"{which}_not_recognized", "message": f"{which} not recognized", "retryable": False}
        return ToolResult(content=f"No result was fetched: the travel service did not recognize the {which}.",
                          structured_content={"ok": False, "error": error})
    if d == FAKE_NO_SERVICE:
        return ToolResult(content="This query returned no direct services.",
                          structured_content={"ok": False, "error": {"code": "no_services", "message": "no services", "retryable": False}})
    if kind == "flight":
        services = [_fake_service(kind, o, d, departure_date, "MU5101", "东航", "08:00", "10:15", 135, "经济舱", 1060),
                    _fake_service(kind, o, d, departure_date, "CA1501", "国航", "09:30", "11:40", 130, "经济舱", 990)]
    else:
        services = [_fake_service(kind, o, d, departure_date, "G1", "高铁", "07:00", "11:29", 269, "二等座", 662),
                    _fake_service(kind, o, d, departure_date, "G3", "高铁", "08:00", "12:32", 272, "二等座", 662)]
    res = {"ok": True, "observed_at": "2026-11-04T10:00:00+08:00", "query": {"origin": o, "destination": d, "departure_date": departure_date, **query},
           "services": services, "limitations": []}
    hidden = {"ok", "booking_url"}  # 照 flyai：模型看不到的字段
    shown = {k: v for k, v in res.items() if k not in hidden} | {"services": [{k: v for k, v in s.items() if k not in hidden} for s in services]}
    return ToolResult(content=json.dumps(shown, ensure_ascii=False), structured_content=res)


def fake_flyai_server() -> FastMCP:
    """进程内的假 flyai（MCP）：航班、火车各给两个固定的班次，站名是“城市机场”“城市南站”；FAKE_UNKNOWN_PLACE 认不出，
    目的地是 FAKE_NO_SERVICE 时没有班次。结果的样子照 agent-tools 的 services/flyai/README.md。"""
    server = FastMCP("flyai")

    @server.tool(name=FLIGHT_TOOL, description="Search one-way direct flights (offline fake of the travel service).", output_schema=None)
    async def search_flights(origin: str, destination: str, departure_date: str, cabin_class: str | None = None,
                             departure_after_hour: int | None = None, departure_before_hour: int | None = None,
                             arrival_before_hour: int | None = None, max_price_yuan: float | None = None, sort_by: str | None = None,
                             limit: int | None = None) -> ToolResult:
        return _fake_travel("flight", origin, destination, departure_date, {"cabin_class": cabin_class} if cabin_class else {})

    @server.tool(name=TRAIN_TOOL, description="Search one-way direct trains (offline fake of the travel service).", output_schema=None)
    async def search_trains(origin: str, destination: str, departure_date: str, train_category: Literal["high_speed", "all"],
                            seat_class: str | None = None, departure_after_hour: int | None = None, departure_before_hour: int | None = None,
                            arrival_before_hour: int | None = None, max_price_yuan: float | None = None, sort_by: str | None = None,
                            limit: int | None = None) -> ToolResult:
        return _fake_travel("train", origin, destination, departure_date, {"train_category": train_category})

    return server


FAKE_READ_MAX_CHARS = 8000  # 照 reader-service：正文最多给这么多字


FAKE_LIBRARY_ID = "/websites/langchain_oss_python"
# 照 2026-11-04 真实调的样子（两段同一页、一段另一页）
FAKE_DOCS = """### Trim messages using @before_model middleware

Source: https://docs.langchain.com/oss/python/langchain/short-term-memory

Keep only the last few messages to fit the context window.

```python
@before_model
def trim_messages(state: AgentState, runtime: Runtime) -> dict[str, Any] | None:
    return None
```

--------------------------------

### Create decorator-based middleware with @before_model and @wrap_model_call

Source: https://docs.langchain.com/oss/python/langchain/middleware/custom

Decorators like @before_model inspect or update state before model calls.

--------------------------------

### Create middleware > Decorator-based middleware

Source: https://docs.langchain.com/oss/python/langchain/middleware/custom

Quick and simple for single-hook middleware."""


def fake_docs_server() -> FastMCP:
    """进程内的假 Context7（agent-tools 的 context7 服务转的官方 MCP）：工具名、参数、结果的样子照真的，库只有 LangChain；
    找不到库、找不到文档照真的回 isError 和一句话。"""
    server = FastMCP("context7")

    @server.tool(name=LIBRARY_TOOL, description="Resolves a package/product name to a Context7-compatible library ID and returns matching libraries.")
    def resolve(query: str, libraryName: str) -> str:  # noqa: N803 参数名照 Context7
        if "langchain" not in libraryName.lower():
            raise ToolError(f'No libraries found for "{libraryName}". Try a different search term.')
        return ("Available Libraries:\n\n- Title: LangChain OSS Python\n"
                f"- Context7-compatible library ID: {FAKE_LIBRARY_ID}\n- Code Snippets: 12246\n- Source Reputation: High\n----------\n"
                "- Title: LangChain v1\n- Context7-compatible library ID: /websites/langchain_oss_python_releases_langchain-v1\n"
                "- Code Snippets: 28\n- Source Reputation: High")

    @server.tool(name=DOCS_TOOL, description="Retrieves and queries up-to-date documentation and code examples from Context7 for any programming library or framework.")
    def query(libraryId: str, query: str, language: str | None = None) -> str:  # noqa: N803
        if libraryId != FAKE_LIBRARY_ID:
            raise ToolError(f'Library "{libraryId}" not found. Please check the library ID or your access permissions.')
        return FAKE_DOCS

    return server


def fake_search_server(hits: list[dict] | None = None) -> FastMCP:
    """进程内的假 search-service（MCP）：每次搜索给 3 条稳定的候选（测试给了 hits 就每次都给这几条）。结果的样子照 agent-tools 的 search_web。"""
    server = FastMCP("search")

    @server.tool(name=SEARCH_TOOL, description="Search the web and get candidate sources (offline fake of the search service).",
                 output_schema=None)
    async def search_web(query: str, count: int = 10, recency_days: int | None = None, domains: list[str] | None = None) -> ToolResult:
        q = query.strip()
        slug = re.sub(r"\W+", "-", q)[:24] or "q"
        found = hits if hits is not None else [
            {"title": f"关于“{q}”的评测 {i}", "url": f"https://example.test/{slug}/{i}", "snippet": f"摘要 {i}：围绕“{q}”的说明。",
             "published_at": f"2026-0{i}-01"} for i in (1, 2, 3)]
        res: dict[str, Any] = {"ok": True, "query": q, "results": found[:count]}
        text = json.dumps(res, ensure_ascii=False, separators=(",", ":"))
        return ToolResult(content=text, structured_content={**res, "meta": {"provider": "fake", "cached": False}})

    return server


def fake_read_server(page_repeat: int = 5) -> FastMCP:
    """进程内的假 reader-service（MCP）：正文是一句话重复 page_repeat 遍；网址以 /3 结尾的读不到（404）。"""
    server = FastMCP("reader")

    @server.tool(name=READ_TOOL, description="Read one web page and get its text (offline fake of the reader service).", output_schema=None)
    async def read_page(url: str, full_page: bool = False) -> ToolResult:
        if url.endswith("/3"):
            error = {"code": "page_not_found", "message": "The page does not exist.", "retryable": False, "status": 404}
            return ToolResult(content="The page does not exist (the site returned HTTP 404). Use another source.",
                              structured_content={"ok": False, "error": error})
        body = f"正文：{url} 的内容。" * page_repeat
        res: dict[str, Any] = {"ok": True, "url": url, "title": "正文标题", "content": body[:FAKE_READ_MAX_CHARS]}
        if len(body) > FAKE_READ_MAX_CHARS:
            res["truncated"] = True
        res["content_chars"] = len(body)
        return ToolResult(content=json.dumps(res, ensure_ascii=False), structured_content={**res, "meta": {"provider": "fake"}})

    return server


FAKE_IMAGE_FILTERED = "【违规图】"  # 画图的描述里有它，假 image-service 按内容审核没过拒绝
FAKE_CHUNK_GAP_S = 0.0  # 假模型异步流式时片段之间隔多久；测试停止时调大，让已经吐出的片段先到页面（真模型片段之间有网络的空档）
FAKE_IMAGE_SLOW = "慢慢画"  # 描述里有它，假 image-service 过几秒才出图（看占位、试停止：点了停止马上断开）
FAKE_IMAGE_SLOW_S = 6.0


def _fake_png(prompt: str, ratio: str, edit: bool) -> bytes:
    """按比例画一张纯色底、带个方块的 PNG，颜色随描述变；改出来的图方块是白的。"""
    w, h = (int(x) for x in ratio.split(":"))
    size = (512, round(512 * h / w)) if w >= h else (round(512 * w / h), 512)
    d = hashlib.md5(prompt.encode()).digest()
    img = Image.new("RGB", size, (60 + d[0] % 150, 60 + d[1] % 150, 60 + d[2] % 150))
    ImageDraw.Draw(img).rectangle((size[0] // 3, size[1] // 3, size[0] * 2 // 3, size[1] * 2 // 3),
                                  fill=(255, 255, 255) if edit else (20, 24, 31))
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


FAKE_RATIOS = ("1:1", "2:3", "3:2", "3:4", "4:3", "4:5", "5:4", "9:16", "16:9", "21:9", "1:4", "4:1", "1:8", "8:1")
FakeRatio = Literal[FAKE_RATIOS]  # 照 image-service：比例不在可选值里，参数校验不过（MCP 的 isError）


def _closest(width: int, height: int) -> str:
    target = math.log(width / height)
    return min(FAKE_RATIOS, key=lambda r: abs(math.log(int(r.split(":")[0]) / int(r.split(":")[1])) - target))


class FakeImageService:
    """进程内的假 image-service：MCP 的 generate_image（照 /v2/mcp：图存在服务里，结果里只有编号）出图、存在这里，
    传图、取图、删图走假网关（POST /image/v1/images、GET / DELETE /image/v1/images/{id}，见 gateway_client）。离线模式、测试、评测用。
    calls 记下每次画图的参数；描述里有 FAKE_IMAGE_FILTERED 按内容审核没过拒绝，有 FAKE_IMAGE_SLOW 过几秒才出图。
    测试可以设 fail（下一次起都按这个错误回）、block（出图前等它）、reference_status（找参考图的结果）。"""

    def __init__(self) -> None:
        self.made: dict[str, tuple[bytes, int, int]] = {}
        self.calls: list[dict] = []
        self.deleted: list[str] = []
        self.uploaded: list[str] = []
        self.fail: dict | None = None
        self.block: threading.Event | None = None
        self.reference_status = "found"

    def server(self) -> FastMCP:
        server = FastMCP("image-service")

        @server.tool(name="generate_image", output_schema=None,
                     description="Generate a new image, or edit an image generated earlier (offline fake of image-service).")
        async def generate_image(prompt: str, aspect_ratio: FakeRatio | None = None, style: str | None = None, regenerate: bool = False,
                                 reference_subject: str | None = None, quality: Literal["standard", "high"] | None = None,
                                 source_image_id: str | None = None) -> ToolResult:
            args = {"prompt": prompt, "aspect_ratio": aspect_ratio, "style": style, "regenerate": regenerate,
                    "reference_subject": reference_subject, "quality": quality, "source_image_id": source_image_id}
            self.calls.append({k: v for k, v in args.items() if v not in (None, False)})
            return await self._generate(prompt, aspect_ratio, quality, reference_subject, (source_image_id or "").strip() or None)

        return server

    async def _generate(self, prompt: str, ratio: str | None, quality: str | None, subject: str | None, source: str | None) -> ToolResult:
        def failure(code: str, text: str) -> ToolResult:
            return ToolResult(content=text, structured_content={"ok": False, "error": {"code": code, "message": code, "retryable": False}})

        if source is not None and source not in self.made:
            return failure("source_image_unavailable", "The image to edit could not be found among the editable images of this conversation.")
        if self.fail is not None:
            return ToolResult(content=f"Image generation failed (error code: {self.fail['code']}).", structured_content={"ok": False, "error": self.fail})
        if FAKE_IMAGE_FILTERED in prompt:
            return failure("content_filtered", "The image model refused this request under its content safety filter. Do not retry on your own.")
        if self.block is not None:
            await asyncio.to_thread(self.block.wait, 10)  # 在线程里等，不卡对话的事件循环（点了停止，这里跟着取消）
        if FAKE_IMAGE_SLOW in prompt:
            await asyncio.sleep(FAKE_IMAGE_SLOW_S)
        if ratio is None:
            ratio = _closest(*self.made[source][1:]) if source else "1:1"
        data = _fake_png(prompt, ratio, source is not None)
        with Image.open(io.BytesIO(data)) as im:
            width, height = im.size
        iid = str(uuid4())
        self.made[iid] = (data, width, height)
        model = "doubao-seedream-5-0-pro" if quality == "high" else "doubao-seedream-5-0-flash"
        image = {"id": iid, "mime_type": "image/png", "width": width, "height": height, "bytes": len(data), "model": model,
                 "edited_from": source, "created_at": "2026-11-04T00:00:00+00:00"}
        text = (f"The image was {'edited' if source else 'generated'}. Image id: {iid}. Use it only as source_image_id if the user later asks "
                "to change this image; never show it to the user. Do not output an image link, a markdown image, or the image id.")
        return ToolResult(content=text, structured_content={
            "ok": True, "image": image, "requested_model": model, "fallback_used": False, "grounding_used": False, "cached": False,
            "reference_search": {"status": self.reference_status} if subject else None})

    async def handle(self, req: httpx.Request) -> httpx.Response:
        """假网关：传图、取图、删图。传图照服务：PNG / JPEG / WebP、不超过 4 MB，传上来的和画的一样能改。"""
        if req.method == "POST" and req.url.path == "/image/v1/images":
            return self._upload(req.content)
        iid = req.url.path.removeprefix("/image/v1/images/")
        if iid == req.url.path:
            return httpx.Response(404, json={"error": "not_found"})
        if req.method == "DELETE":
            self.deleted.append(iid)
            self.made.pop(iid, None)
            return httpx.Response(204)
        got = self.made.get(iid)
        return httpx.Response(200, content=got[0], headers={"content-type": "image/png"}) if got else httpx.Response(404)

    def _upload(self, data: bytes) -> httpx.Response:
        if len(data) > MAX_UPLOAD_BYTES:
            return httpx.Response(413, json={"error": "image_too_large"})
        try:
            with Image.open(io.BytesIO(data)) as im:
                mime, (width, height) = Image.MIME.get(im.format or ""), im.size
        except (OSError, SyntaxError):
            mime = None
        if mime not in IMAGE_MIME_TYPES:
            return httpx.Response(415, json={"error": "unsupported_image"})
        iid = str(uuid4())
        self.made[iid] = (data, width, height)
        self.uploaded.append(iid)
        return httpx.Response(201, json={"id": iid, "mime_type": mime, "width": width, "height": height, "bytes": len(data),
                                         "model": "upload", "edited_from": None, "created_at": "2026-11-06T00:00:00+00:00"})

    def gateway_client(self, sandbox: FakeSandbox | None = None) -> GatewayClient:
        async def handle(req: httpx.Request) -> httpx.Response:
            if sandbox is not None and req.url.path.startswith(FakeSandbox.PREFIX):
                return await sandbox.handle(req)
            return await self.handle(req)
        return GatewayClient("http://fake-gw", "fake-key", scene="research", transport=httpx.MockTransport(handle))


FAKE_RUN_SLOW_S = 3.0


def _fake_pdf(pages: int = 1) -> bytes:
    """用 pypdfium2 造一份真能打开、能按页渲染的空白 PDF（960x540 宽屏比例）。"""
    import pypdfium2 as pdfium

    doc = pdfium.PdfDocument.new()
    try:
        for _ in range(max(1, pages)):
            p = doc.new_page(960, 540)
            p.close()
        buf = io.BytesIO()
        doc.save(buf)
        return buf.getvalue()
    finally:
        doc.close()


def _pptx_slides(data: bytes) -> int | None:
    """认是不是合法的 pptx zip，是的话回幻灯片张数（至少 1），不是回 None。"""
    import zipfile

    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            names = z.namelist()
    except zipfile.BadZipFile:
        return None
    if "ppt/presentation.xml" not in names:
        return None
    n = sum(1 for name in names if name.startswith("ppt/slides/slide") and name.endswith(".xml"))
    return max(1, n)


class FakeSandbox:
    """进程内的假沙箱（照 agent-tools 的 sandbox-service 经网关的接口：/sandbox/v1/workspaces/{工作区}…）。离线模式、测试用。
    不真的跑命令，按行认几个假指令，别的行当没输出的普通命令：
    - echo X：标准输出一行 X；ls：列出工作区里的文件（一行一个）；cat 路径：输出那个文件的文字；
    - chart 路径：在那里写一张 PNG（每次内容不一样）；write 路径 文字：写一个文本文件；big 路径 N：写 N 字节；rm 路径：删掉；
    - convert-doc 源 目标 [--title 标题]：照真的转换程序的用法，写一个假的结果（开头是 %PDF 或 PK，后面跟着源文件的内容；源是 PPT 也一样）；
      源文件不在就报错、退出码 1，后面的不跑；
    - fail N：报错一行、退出码 N，后面的不跑；slow：等几秒（block 设了就等它，试停止）；
    - timeout / memory：算超时、内存不够被杀掉（退出码 137）。
    测试可以设 fail（(HTTP 状态, 错误码)：下一次起每个请求都这样回）、block（slow 等它）；runs、cancelled、deleted 记下调用。"""

    PREFIX = "/sandbox/v1/workspaces/"

    def __init__(self) -> None:
        self.workspaces: dict[str, dict[str, bytes]] = {}
        self.runs: list[tuple[str, str, int]] = []
        self.puts: list[tuple[str, str]] = []
        self.cancelled: list[str] = []
        self.deleted: list[str] = []
        self.fail: tuple[int, str] | None = None
        self.block: threading.Event | None = None
        self.running = 0  # 正在跑的命令数（测试看是不是一条一条跑的）
        self.most = 0
        self._n = 0

    @staticmethod
    def _error(status: int, code: str) -> httpx.Response:
        return httpx.Response(status, json={"error": {"code": code, "message": code}})

    async def handle(self, req: httpx.Request) -> httpx.Response:
        ws, _, op = req.url.path.removeprefix(self.PREFIX).partition("/")
        if self.fail is not None:
            return self._error(*self.fail)
        path = req.url.params.get("path", "")
        files = self.workspaces.get(ws)
        if op == "" and req.method == "DELETE":
            self.deleted.append(ws)
            return httpx.Response(200, json={"deleted": self.workspaces.pop(ws, None) is not None})
        if op == "files" and req.method == "GET":
            if files is None:
                return self._error(404, "workspace_not_found")
            return httpx.Response(200, json={"files": [{"path": p, "size": len(d)} for p, d in sorted(files.items())]})
        if op == "file" and req.method == "PUT":
            self.workspaces.setdefault(ws, {})[path] = req.content
            self.puts.append((ws, path))
            return httpx.Response(200, json={"path": path, "size": len(req.content)})
        if op == "file" and req.method == "GET":
            return httpx.Response(200, content=files[path]) if files and path in files else self._error(404, "not_found")
        if op == "file" and req.method == "DELETE":
            return httpx.Response(200, json={"deleted": bool(files) and files.pop(path, None) is not None})
        if op == "cancel" and req.method == "POST":
            self.cancelled.append(ws)
            return httpx.Response(200, json={"cancelled": True})
        if op == "run" and req.method == "POST":
            body = json.loads(req.content)
            return httpx.Response(200, json=await self._run(ws, str(body["command"]), int(body["timeout_seconds"])))
        return self._error(404, "not_found")

    async def _run(self, ws: str, command: str, timeout: int) -> dict:
        self.runs.append((ws, command, timeout))
        files = self.workspaces.setdefault(ws, {})
        before = set(files)
        wrote: set[str] = set()  # 照服务：写过的就算改了（按修改时间认），内容一样也算
        out: list[str] = []
        err, code, killed = "", 0, None
        self.running += 1
        self.most = max(self.most, self.running)
        try:
            for line in command.splitlines():
                word, _, rest = line.strip().partition(" ")
                if word == "echo":
                    out.append(rest)
                elif word == "ls":
                    out += sorted(files)
                elif word == "cat":
                    out.append(files.get(rest.strip(), b"").decode("utf-8", "replace"))
                elif word == "chart":
                    self._n += 1
                    files[rest.strip()] = _fake_png(f"{rest}{self._n}", "4:3", False)
                    wrote.add(rest.strip())
                elif word == "write":
                    path, _, text = rest.partition(" ")
                    files[path] = text.encode()
                    wrote.add(path)
                elif word == "big":
                    path, _, size = rest.partition(" ")
                    files[path] = b"x" * int(size)
                    wrote.add(path)
                elif word == "pdf":
                    path, _, count = rest.strip().partition(" ")
                    files[path] = _fake_pdf(int(count or 1))
                    wrote.add(path)
                elif word == "convert-doc":
                    src, dst = shlex.split(rest)[:2]
                    if src not in files:
                        err, code = f"convert-doc: {src} does not exist\n", 1
                        break
                    if dst == ".lingdraft_view_pages.pdf":
                        slides = _pptx_slides(files[src])
                        if slides is None:
                            err, code = f"convert-doc: {src} is not a valid presentation\n", 1
                            break
                        files[dst] = _fake_pdf(slides)
                    else:
                        files[dst] = (b"%PDF-1.7\n" if dst.endswith(".pdf") else b"PK\x03\x04") + files[src]
                    wrote.add(dst)
                    out.append(f"Wrote {dst} (1 page, 1 KB).")
                elif word == "rm":
                    files.pop(rest.strip(), None)
                elif word == "slow":
                    if self.block is not None:
                        await asyncio.to_thread(self.block.wait, 10)
                    else:
                        await asyncio.sleep(FAKE_RUN_SLOW_S)
                elif word in ("timeout", "memory"):
                    code, killed = 137, word
                    break
                elif word == "fail":
                    err, code = "Traceback (most recent call last):\nValueError: boom\n", int(rest or 1)
                    break
        finally:
            self.running -= 1
        changed = [{"path": p, "size": len(d), "sha256": hashlib.sha256(d).hexdigest()} for p, d in sorted(files.items())
                   if p in wrote and not p.startswith("uploads/")]
        changed.sort(key=lambda c: not c["path"].startswith("outputs/"))
        return {"exit_code": code, "killed": killed, "duration_ms": 1200, "stdout": "".join(f"{o}\n" for o in out), "stdout_truncated": False,
                "stderr": err, "stderr_truncated": False, "changed": changed, "deleted": sorted(p for p in before if p not in files),
                "changed_truncated": False, "workspace": {"disk_bytes": sum(map(len, files.values())), "entries": len(files), "over_quota": False}}


_FAKE_IMAGE_ID = re.compile(r"Image id: ([0-9a-f-]{36})")  # 生图结果里给模型的编号（image-service 的结果里写的）
FAKE_USAGE = {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120,
              "input_token_details": {"cache_read": 60}, "output_token_details": {"reasoning": 5}}
_BAD_ARGS = '{"query": "a" x}'  # 解析不了的参数


def _budget_note(m: BaseMessage) -> bool:
    return isinstance(m, HumanMessage) and str(m.content).startswith("<budget>")


def _turn_start(messages: list[BaseMessage]) -> int:
    """这一轮用户的话的位置：最后一条用户消息，子 agent 请求末尾的预算提醒（<budget>）、用户插进这一轮的话不算。"""
    return next((i for i in range(len(messages) - 1, -1, -1) if history.is_request(messages[i]) and not _budget_note(messages[i])), -1)


class FakeToolModel(BaseChatModel):
    """按这一轮的进度发固定的工具调用：搜 → 读 → 文字回复。每次回复都带一段假思考和用量。

    用户的话里的关键字控制特殊路径（只给测试用）：
    - “直接答”：不调工具直接回复；“不回复”：最后不给文字；
    - “坏JSON”：第一步先发一个参数无法解析的工具调用；“一直坏”：每次都发。
    - “几点”：先取当前时间，再照常往下走。
    - “天气”：先查天气，地名是“天气”前面那段（没有就是广州），再照常搜、读。
    - “附近”：查地点，在“附近”前面那个地名附近查（没有就是外滩），查完直接回复，不搜；
      “路线”：比虹桥火车站到外滩的驾车和公交，起点改成“从……到”里的地名，算完直接回复，不搜。
    - “当前位置”：按用户的当前位置查（见 _here）：带“天气”查天气，带“路线”比当前位置到外滩的路线，别的查附近的咖啡；
      “两处”：同一条消息里查天气、查附近；“再查”：查完接着再查一次附近。没拿到位置的：用户说了个地方就按它查天气，否则回复问在哪；
      “硬要”：没拿到也再选一次当前位置。都不搜。
    - “航班”：查北京到上海明天的航班；“高铁”：查北京到上海明天的高铁；“行程”：去程查航班、回程查高铁，查完用 present_itinerary
      排成一个方案；“接站”：查完高铁，从查到的第一趟的到达站比路线到外滩。地名在“从……到……”里给就用那两个。都不搜。
    - “画”：画一张图（描述就是用户的话，“横”的是 16:9），画完直接回复，不搜；“改图”：改这段对话里最近画的（或用户发的）那张；
      “再画”“再生成”：用上一次的参数再画一张（regenerate）。
    - “子任务”：派一个子 agent（task），拿到报告后回复，引用报告里的来源；“分头”：一次派两个，并行。“派N个”：一次派 N 个。
    - “一直搜”：每次并行搜两个，不管预算，直到请求末尾的预算提醒说搜索用完了（子 agent 才有这条提醒）。
    - “取回”：用 recall 取回这段对话第一次搜索的第一个来源；“取回第N轮”：取回第 N 轮。取到后回复取到的开头。
    - “文件里”：读用户发的文件（read_file，见 _read_file），或者回复收到了哪几个文件。
    - “跑命令：X”：在沙箱里跑 X（run_command，“；”换成换行；假沙箱认的指令见 FakeSandbox），跑完照结果回复；“跑两次：X”：跑完再跑一遍；
      “一起跑：X”：同一条消息里跑两遍。没有这个工具就说没有。
    - “知识库里”：查知识库，查的是“知识库里”后面那段，引用查到的第一个来源；没有这个工具就说没有。
    - “用技能：X”：读名字是 X 的技能（load_skill），读完回复读到的开头；没有这个工具就说没有。
    - “问我”：先问用户一个问题（ask_user，带两个选项），拿到回答（或跳过）后回复，回复里说收到了什么；“边搜边问”：同一条消息里搜一次、问一次；
      “问两个”：同一条消息里问两个；“一直问”：每拿到一个回答就接着问下一个，直到工具说不能再问了。
    - “建定时任务：X”：建一个每天 07:22 的定时任务，交代是 X（“一次性”的只跑一次，“太密”的每 5 分钟一次，会被工具拒掉），建完照结果回复；
      “停定时任务”“删定时任务”：先列出来，再停掉、删掉第一个。没有这几个工具就说没有。
    用户插进这一轮的话不改这些路径，给出文字回复时开头说一声收到了哪些（测试据此看模型有没有看到）。
    内容审核（模拟服务商）：请求里任何地方有 FAKE_BLOCKED 就整个拒绝；用户的话里有“查完就拦”时，有工具结果就拒绝；
    有“输出拦截”时，吐完思考后输出被截断。
    模型服务生成到一半断了（Interrupted，模拟 model_guard 换好的错误）：用户的话里有“中途断”时，写文字回复时吐完思考和前半段正文就断，
    这一轮里只断一次（主 agent、子 agent 各一次：子任务的说明里带着用户的话）；“一直断”：每次都断。
    子 agent 出错：用户的话里有“出错”时，派出去的第 1 个子 agent 搜完以后模型服务不可用（ModelUnavailable），别的子 agent 照常。
    """

    bound: list[str] = Field(default_factory=list)
    prefix: str = "fake"  # 消息 id 的前缀：子 agent 的假模型用另一个，和主 agent 的消息分得开
    tool_choice: str | None = None  # "none"：不许调工具，直接回复
    gates: list = Field(default_factory=list)  # 测试用：放进去的 threading.Event，每次调用先等它（模拟慢模型）；bind_tools 复制后还是同一个 list
    # 异步调用时等闸门、定回复（_ready）放到线程里做：测试里改写 _message 的子类可以在里面同步地等，不卡事件循环

    @property
    def _llm_type(self) -> str:
        return "fake-tool-model"

    def bind_tools(self, tools: Any, **kwargs: Any) -> FakeToolModel:
        return self.model_copy(update={"bound": [getattr(t, "name", getattr(t, "__name__", "")) for t in tools],
                                       "tool_choice": kwargs.get("tool_choice")})

    def _decide(self, messages: list[BaseMessage]) -> tuple[str, list[dict]]:
        # 用户的话：最后一条用户消息，子 agent 请求末尾的预算提醒（<budget>，见 subagent.SubagentPrompt）、插进这一轮的话不算
        i = _turn_start(messages)
        text, turn = history.text_of(messages[i]), messages[i + 1:]
        names = [tc["name"] for m in turn if isinstance(m, AIMessage) for tc in m.tool_calls]
        bad = [tc for m in turn if isinstance(m, AIMessage) for tc in m.invalid_tool_calls]
        hits = _hits(messages)
        # 工具调用 id 里带上一段随机的：只按消息条数，去掉内容审核停下的那一轮以后条数会和之前重复，结果就对错了调用
        n = f"{len(messages)}{uuid4().hex[:6]}"

        def call(tool: str, **args) -> tuple[str, list[dict]]:
            return "", [{"name": tool, "args": args, "id": f"call_{tool}_{n}"}]

        if "出错" in text and "第1方面" in text and hits:  # 只有子 agent 的任务说明里有“第N方面”
            raise ModelUnavailable("模型服务暂时不可用（连接失败），稍后再试")
        if self.tool_choice == "none":
            return (f"不能再查了，按查到的说 [{hits[0]['id']}]。" if hits else "不能再查了，没查到。"), []
        if "坏JSON" in text and (not bad or "一直坏" in text) and not names:
            return "", [{"name": "search_web", "args": _BAD_ARGS, "id": f"bad_{n}", "invalid": True}]
        if "几点" in text and TIME_TOOL in self.bound and TIME_TOOL not in names:
            return call(TIME_TOOL)
        if any(k in text for k in ("建定时任务", "停定时任务", "删定时任务")):  # 排在“直接答”前面：交代里可以带着别的关键字
            return self._schedule(text, turn, call, CREATE_TASK_TOOL in self.bound)
        if "直接答" in text:
            return "直接回答：这个问题不用查。", []
        # 这一轮问过了的，工具后来不给了（用户点了“别再问了”）也照样把回复说完
        if any(k in text for k in ("问我", "边搜边问", "问两个", "一直问")) and (ASK_TOOL in self.bound or ASK_TOOL in names):
            return self._ask(text, turn, n)
        if any(k in text for k in ("写文档", "写网页", "写代码文件", "改文档", "重写文档")) and CREATE_TOOL in self.bound:
            return self._write(text, messages, turn, call)
        if "当前位置" in text and WEATHER_TOOL in self.bound and PLACE_TOOL in self.bound:
            return self._here(text, turn, n)
        if "天气" in text and WEATHER_TOOL in self.bound and WEATHER_TOOL not in names:
            return call(WEATHER_TOOL, location=text.split("天气")[0].strip()[:8] or "广州")
        if "文档" in text and LIBRARY_TOOL in self.bound:
            return self._docs(text, turn, call)
        if ("附近" in text or "路线" in text) and PLACE_TOOL in self.bound:
            return self._maps(text, turn, call)
        if any(k in text for k in ("航班", "高铁", "行程", "接站")) and FLIGHT_TOOL in self.bound:
            return self._travel(text, turn, call)
        if "图里" in text:
            return self._look(text, messages, turn, call)
        if "知识库里" in text or "资料库" in text:
            return self._knowledge(text, turn, call, KB_TOOL in self.bound)
        if m := re.search(r"用技能[：:]\s*([\w-]+)", text):
            return self._skill(m.group(1), turn, call, SKILL_TOOL in self.bound)
        if m := re.search(r"看版面[：:]\s*(\S+)(?:[ \t]+([^\n]+))?", text):
            return self._pages(m.group(1), (m.group(2) or "").strip() or None, turn, call, PAGES_TOOL in self.bound)
        if m := re.search(r"(跑命令|跑两次|一起跑)[：:](.+)", text, re.S):
            return self._run(m.group(1), m.group(2).replace("；", "\n"), turn, n, RUN_TOOL in self.bound)
        if "文件里" in text:
            return self._read_file(text, messages, turn, call)
        if any(k in text for k in ("画", "改图", "再生成")) and "generate_image" in self.bound:
            return self._draw(text, messages, turn, call)
        if any(k in text for k in ("子任务", "分头", "派")) and "task" in self.bound:
            return self._delegate(text, turn, n)
        if "一直搜" in text and "search_web" in self.bound:  # 每次并行搜两个，直到预算提醒说搜索用完了
            note = messages[-1] if _budget_note(messages[-1]) else None
            if note is not None and re.search(r"search_web Budget Remaining: 0\b", str(note.content)):
                return "预算用完了，按查到的说。", []
            return "", [{"name": "search_web", "args": {"query": f"{text[:10]}{n}{k}", "count": 3}, "id": f"call_search_web_{n}{k}"} for k in "ab"]
        if "取回" in text and RECALL in self.bound:
            return self._recall(text, messages, turn, call)
        if "search_web" not in names:
            return call("search_web", query=text.splitlines()[0][:20], count=3)
        if "read_page" not in names and hits:
            return call("read_page", url=hits[0]["url"])
        if "不回复" in text:
            return "", []
        return f"结论：可以用但不稳定 [{hits[0]['id']}]，详情见第二条 [{hits[1]['id']}]。" if hits else "没查到。", []

    @staticmethod
    def _docs(text: str, turn: list[BaseMessage], call) -> tuple[str, list[dict]]:
        """“X 的文档”：先找库（库名是话里第一个英文词），再查文档，引用查到的第一段；没做成就照说。"""
        done = {m.name: m for m in turn if isinstance(m, ToolMessage) and m.name in (LIBRARY_TOOL, DOCS_TOOL)}
        lib, docs = done.get(LIBRARY_TOOL), done.get(DOCS_TOOL)
        if lib is None:
            name = m.group(0) if (m := re.search(r"[A-Za-z][\w.\-]*", text)) else text[:10]
            return call(LIBRARY_TOOL, libraryName=name, query=text[:40])
        if lib.status == "error":
            return "没找到这个库。", []
        if docs is None:
            return call(DOCS_TOOL, libraryId=(lib.artifact or {}).get("libraries", [FAKE_LIBRARY_ID])[0], query=text[:40])
        if docs.status == "error" or not (snippets := doc_snippets(docs)):
            return "文档没查成。", []
        return f"用 @before_model 在调模型前改消息 [{snippets[0]['id']}]。", []

    @staticmethod
    def _here(text: str, turn: list[BaseMessage], n: str) -> tuple[str, list[dict]]:
        here = history.CURRENT_LOCATION
        weather = {"name": WEATHER_TOOL, "args": {"location": here, "location_source": here}, "id": f"call_{WEATHER_TOOL}_{n}"}
        nearby = {"name": PLACE_TOOL, "args": {"query": "咖啡", "anchor_source": here, "limit": 2}, "id": f"call_{PLACE_TOOL}_{n}"}
        route = {"name": ROUTE_TOOL, "id": f"call_{ROUTE_TOOL}_{n}", "args": {
            "origin": here, "origin_source": here, "destination": "外滩", "destination_source": "named", "modes": ["driving", "transit"]}}
        done = [m for m in turn if isinstance(m, ToolMessage) and m.name in (WEATHER_TOOL, PLACE_TOOL, ROUTE_TOOL)]
        if not done:
            return "", [weather, nearby] if "两处" in text else [route if "路线" in text else weather if "天气" in text else nearby]
        if done[-1].status == "error":
            said = (history.located_of(done[-1]) or {}).get("answer")
            if said and len(done) == 1:
                return "", [{**weather, "args": {"location": said}}]
            if "硬要" in text and len(done) == 1:
                return "", [nearby]
            return "没拿到你的位置，你在哪个城市？", []
        if "再查" in text and len(done) == 1:
            return "", [nearby]
        return "查好了，看卡片。", []

    @staticmethod
    def _maps(text: str, turn: list[BaseMessage], call) -> tuple[str, list[dict]]:
        if done := next((m for m in reversed(turn) if isinstance(m, ToolMessage) and m.name in (PLACE_TOOL, ROUTE_TOOL)), None):
            return ("地图没查成。" if done.status == "error" else "查好了，看卡片。"), []
        if "路线" in text:
            origin = m.group(1) if (m := re.search(r"从(\S+?)到", text)) else "虹桥火车站"
            return call(ROUTE_TOOL, origin=origin, destination="外滩", origin_source="named", destination_source="named",
                        modes=["driving", "transit"])
        near = text.split("附近")[0].strip()[-6:] or "外滩"
        return call(PLACE_TOOL, query="咖啡", anchor_source="named", near=near, city="上海", limit=2)

    @staticmethod
    def _travel(text: str, turn: list[BaseMessage], call) -> tuple[str, list[dict]]:
        done = {m.name: m for m in turn if isinstance(m, ToolMessage)}
        found = [s for m in done.values() if m.name in (FLIGHT_TOOL, TRAIN_TOOL) and m.status != "error"
                 for s in ((m.artifact or {}).get("structured_content") or {}).get("services", [])]
        m = re.search(r"从(\S+?)到(\S+?)(?:的|$|，|。|\s)", text)
        origin, destination = (m.group(1), m.group(2)) if m else ("北京", "上海")
        day = (date.today() + timedelta(days=1)).isoformat()
        back = (date.today() + timedelta(days=3)).isoformat()
        if "行程" in text:
            if FLIGHT_TOOL not in done:
                return call(FLIGHT_TOOL, origin=origin, destination=destination, departure_date=day)
            if TRAIN_TOOL not in done:
                return call(TRAIN_TOOL, origin=destination, destination=origin, departure_date=back, train_category="high_speed")
            if ITINERARY_TOOL not in done and len(found) >= 3:
                out = next(s for s in found if s["departure"]["city"] == origin)
                ret = next(s for s in found if s["departure"]["city"] == destination)
                return call(ITINERARY_TOOL, title=f"{origin}{destination}往返", plans=[
                    {"title": "去飞回铁", "reason": "去程赶时间坐飞机，回程坐高铁。", "option_ids": [out["option_id"], ret["option_id"]]}])
            return ("排好了，看行程卡。" if ITINERARY_TOOL in done and done[ITINERARY_TOOL].status != "error" else "没排成。"), []
        tool = FLIGHT_TOOL if "航班" in text else TRAIN_TOOL
        if tool not in done:
            extra = {} if tool == FLIGHT_TOOL else {"train_category": "high_speed"}
            return call(tool, origin=origin, destination=destination, departure_date=day, **extra)
        if "接站" in text and found and ROUTE_TOOL not in done:
            arrival = found[0]["arrival"]
            return call(ROUTE_TOOL, origin=arrival["station"], origin_city=arrival["city"], destination="外滩", origin_source="named",
                        destination_source="named", modes=["transit"])
        return ("没查成。" if done[tool].status == "error" else "查好了，看卡片。"), []

    @staticmethod
    def _draw(text: str, messages: list[BaseMessage], turn: list[BaseMessage], call) -> tuple[str, list[dict]]:
        if done := next((m for m in reversed(turn) if isinstance(m, ToolMessage) and m.name == "generate_image"), None):
            return ("没画成。" if done.status == "error" else "画好了，看看要不要调整。"), []
        prompt = text.splitlines()[0][:200]
        # 画的图在生图结果里（写着 Image id），用户发的图记在那句话上（见 history.attached_images）
        ids = [i for m in messages for i in ([a.id for a in history.attached_images(m)] if isinstance(m, HumanMessage) else
                                             _FAKE_IMAGE_ID.findall(str(m.content)) if isinstance(m, ToolMessage) and m.name == "generate_image" else [])]
        if "改图" in text and ids:
            return call("generate_image", prompt=prompt, source_image_id=ids[-1])
        before = [tc["args"] for m in messages if isinstance(m, AIMessage) for tc in m.tool_calls if tc["name"] == "generate_image"]
        if ("再画" in text or "再生成" in text) and before:
            return call("generate_image", **{**before[-1], "regenerate": True})
        return call("generate_image", prompt=prompt, **({"aspect_ratio": "16:9"} if "横" in text else {}))

    def _look(self, text: str, messages: list[BaseMessage], turn: list[BaseMessage], call) -> tuple[str, list[dict]]:
        """问“图里”有什么：有看图工具（看不见图的模型）就拿最近一张用户发的图去问，看完照结果回复；
        没有（看得见图的）回复这次收到了几张图（图片块），测试看给没给图。"""
        if VIEW_TOOL not in self.bound:
            seen = sum(1 for m in messages if isinstance(m, HumanMessage) and isinstance(m.content, list)
                       for b in m.content if isinstance(b, dict) and b.get("type") == "image_url")
            return f"看到了 {seen} 张图。", []
        if done := next((m for m in reversed(turn) if isinstance(m, ToolMessage) and m.name == VIEW_TOOL), None):
            return ("没看成。" if done.status == "error" else f"看了：{done.content}"), []
        ids = [a.id for m in messages for a in history.attached_images(m)]
        wanted = m.group(1) if (m := re.search(r"看编号(\S+)", text)) else ids[-1] if ids else "none"
        return call(VIEW_TOOL, image_id=wanted, question=text.splitlines()[0][:40])

    @staticmethod
    def _schedule(text: str, turn: list[BaseMessage], call, offered: bool) -> tuple[str, list[dict]]:
        if not offered:
            return "这里不能用定时任务。", []
        done = [m for m in turn if isinstance(m, ToolMessage) and m.name in TASK_TOOLS]
        if "建定时任务" in text:
            if done:
                return (f"没建成：{done[-1].content}" if done[-1].status == "error" else f"建好了：{json.loads(done[-1].content)['task_id']}"), []
            prompt = text.split("建定时任务", 1)[1].lstrip("：:").strip() or "每天的简报"
            when = {"run_at": "2099-01-01 09:00"} if "一次性" in text else {"cron": "*/5 * * * *" if "太密" in text else "22 7 * * *"}
            return call(CREATE_TASK_TOOL, title="每日简报", prompt=prompt, **when)
        if not done:
            return call(LIST_TASKS_TOOL)
        if done[-1].name == LIST_TASKS_TOOL:
            if not (tasks := json.loads(done[-1].content)["tasks"]):
                return "没有定时任务。", []
            if "删定时任务" in text:
                return call(DELETE_TASK_TOOL, task_id=tasks[0]["task_id"])
            return call(UPDATE_TASK_TOOL, task_id=tasks[0]["task_id"], paused=True)
        return ("没办成。" if done[-1].status == "error" else "删了。" if "删定时任务" in text else "停了。"), []

    @staticmethod
    def _ask(text: str, turn: list[BaseMessage], n: str) -> tuple[str, list[dict]]:
        """问用户：还没问过就问（选项里故意带一个重复的、一个空的，工具会整理掉）；有了结果就回复，说收到的回答、跳过了，还是没问成。"""
        results = [m for m in turn if isinstance(m, ToolMessage) and m.name == ASK_TOOL]

        def ask(k: str = "") -> dict:
            return {"name": ASK_TOOL, "args": {"question": f"这份对比是用来选型，还是做分享{k}？", "options": ["选型", "分享", "选型", " "]},
                    "id": f"call_ask_user_{n}{k}"}

        if not results:
            if "边搜边问" in text:
                return "", [{"name": "search_web", "args": {"query": text.splitlines()[0][:20], "count": 3}, "id": f"call_search_web_{n}"}, ask()]
            return "", [ask("a"), ask("b")] if "问两个" in text else [ask()]
        if "一直问" in text and history.ask_answer(results[-1]) is not None:
            return "", [ask(str(len(results) + 1))]
        said = []
        for m in results:
            got = history.ask_answer(m)
            said.append("没问成" if got is None else "你跳过了，我按选型做" if got.get("skip") else f"收到回答：{got.get('answer')}")
        return "；".join(said) + "。", []

    @staticmethod
    def _knowledge(text: str, turn: list[BaseMessage], call, offered: bool) -> tuple[str, list[dict]]:
        if not offered:
            return "没有知识库可查。", []
        if done := next((m for m in reversed(turn) if isinstance(m, ToolMessage) and m.name == KB_TOOL), None):
            if done.status == "error":
                return "知识库没查成。", []
            return (f"知识库里说 [{hits[0]['id']}]。" if (hits := kb_hits(done)) else "知识库里没有。"), []
        # “知识库里X”查全部；“资料库「名字」里X”只查那一个
        m = re.search(r"(?:知识库|资料库(?:「(.+?)」)?)里(.*)", text, re.S)
        lib, q = (m.group(1), m.group(2).strip()) if m else (None, "")
        return call(KB_TOOL, query=q or text, **({"library": lib} if lib else {}))

    @staticmethod
    def _skill(name: str, turn: list[BaseMessage], call, offered: bool) -> tuple[str, list[dict]]:
        """用技能：读完回复读到的开头（测试据此看给模型的是什么）；没读成、没有这个工具的照说。"""
        if not offered:
            return "没有技能可用。", []
        done = next((m for m in reversed(turn) if isinstance(m, ToolMessage) and m.name == SKILL_TOOL), None)
        if done is None:
            return call(SKILL_TOOL, name=name)
        if done.status == "error":
            return f"技能没读成：{str(done.content)[:80]}", []
        return f"技能读到了：{str(done.content)[:60]}", []

    @staticmethod
    def _pages(path: str, pages: str | None, turn: list[BaseMessage], call, usable: bool) -> tuple[str, list[dict]]:
        """看版面：调 view_pages 检查指定文件（可带页码），回工具结果的开头；没看成、没有这个工具的照说。"""
        if not usable:
            return "没有检查版面的工具。", []
        done = next((m for m in reversed(turn) if isinstance(m, ToolMessage) and m.name == PAGES_TOOL), None)
        if done is None:
            return call(PAGES_TOOL, path=path, **({"pages": pages} if pages else {}))
        if done.status == "error":
            return f"版面没看成：{str(done.content)[:100]}", []
        return f"版面看了：{str(done.content)[:240]}", []

    @staticmethod
    def _run(how: str, command: str, turn: list[BaseMessage], n: str, usable: bool) -> tuple[str, list[dict]]:
        """跑命令：跑完回复退出码和这次给了用户哪些文件；没跑成、没有这个工具的照说。"""
        if not usable:
            return "没有跑命令的工具。", []
        done = [m for m in turn if isinstance(m, ToolMessage) and m.name == RUN_TOOL]
        if not done or (how == "跑两次" and len(done) < 2):
            return "", [{"name": RUN_TOOL, "args": {"command": command}, "id": f"call_{RUN_TOOL}_{n}{k}"} for k in ("ab" if how == "一起跑" else "a")]
        if (run := history.run_of(done[-1])) is None:
            return "没跑成。", []
        return f"跑完了，退出码 {run.exit_code}，给了 {len(run.files)} 个文件：" + "、".join(f.name for f in run.files) + "。", []

    @staticmethod
    def _read_file(text: str, messages: list[BaseMessage], turn: list[BaseMessage], call) -> tuple[str, list[dict]]:
        """问“文件里”：“文件里找X”在最近一个文件里找 X，“文件里第N段”读第 N 段（“编号Y”指定文件），读完回复读到的开头；
        别的回复这次收到了哪几个文件、哪几个只给了开头（测试看文件怎么给的模型）。"""
        if done := next((m for m in reversed(turn) if isinstance(m, ToolMessage) and m.name == FILE_TOOL), None):
            return ("没读成。" if done.status == "error" else f"读了：{str(done.content)[:80]}"), []
        ids = [f.id for m in messages for f in history.attached_files(m)]
        wanted = m.group(1) if (m := re.search(r"编号(file-\w+)", text)) else ids[-1] if ids else "none"
        if m := re.search(r"文件里找(\S+)", text):
            return call(FILE_TOOL, file_id=wanted, query=m.group(1))
        if m := re.search(r"文件里第(\S+)段", text):
            return call(FILE_TOOL, file_id=wanted, parts=m.group(1))
        said = "\n".join(history.text_of(m) for m in messages if isinstance(m, HumanMessage))  # 之前几轮发的也算
        tags = re.findall(r'<file id="[^"]*" name="([^"]*)"[^>]*?( shown="[^"]*")?>', said)
        return f"看到了 {len(tags)} 个文件：" + "、".join(name + ("（开头）" if brief else "") for name, brief in tags) + "。", []

    @staticmethod
    def _write(text: str, messages: list[BaseMessage], turn: list[BaseMessage], call) -> tuple[str, list[dict]]:
        """写文件：“写文档《X》”新建（“写网页”“写代码文件”换类型），“改文档把A改成B”按片段改最近写的那份，“重写文档”整篇重写；
        话里有“截断”的，这次输出算到了最长被截断（finish_reason=length）。写完照结果回复。"""
        if done := next((m for m in reversed(turn) if isinstance(m, ToolMessage) and m.name in WRITE_TOOLS), None):
            return ("没写成。" if done.status == "error" else "写好了，在右边。"), []
        cut = {"cut": True} if "截断" in text else {}
        files = list(history.written_files(messages).values())
        if files and "改文档" in text and (m := re.search(r"把(.+?)改成(.+?)(?:$|，|。|\s)", text)):
            return "", [{**call(EDIT_TOOL, file_id=files[-1].series, change_note="按要求改了一处",
                                edits=[{"old_text": m.group(1), "new_text": m.group(2)}])[1][0], **cut}]
        if files and "重写文档" in text:
            return "", [{**call(EDIT_TOOL, file_id=files[-1].series, change_note="整篇重写", content=f"# {files[-1].title}\n\n重写后的内容。\n")[1][0],
                         **cut}]
        title = m.group(1) if (m := re.search(r"《(.+?)》", text)) else "调研报告"
        if "网页" in text:
            kind, body = "html", f"<!doctype html><html><body><h1>{title}</h1><script>document.body.append('ok')</script></body></html>"
        elif "代码文件" in text:
            kind, title, body = "code", "main.py", "def main():\n    print('hello')\n\n\nmain()\n"
        else:
            hits = _hits(messages)
            cite = f" [{hits[0]['id']}]" if hits else ""
            kind, body = "markdown", f"# {title}\n\n## 一、背景\n\n第一段内容{cite}。\n\n## 二、结论\n\n可以用但不稳定。\n"
        return "", [{**call(CREATE_TOOL, title=title, type=kind, content=body)[1][0], **cut}]

    @staticmethod
    def _recall(text: str, messages: list[BaseMessage], turn: list[BaseMessage], call) -> tuple[str, list[dict]]:
        """“取回第N轮”取回那一轮；“取回”取回这段对话里第一次搜索的第一个来源。取到了就回复取到的开头。"""
        if done := next((m for m in reversed(turn) if isinstance(m, ToolMessage) and m.name == RECALL), None):
            return f"取回了：{str(done.content)[:40]}", []
        if m := re.search(r"取回第(\d+)轮", text):
            return call(RECALL, turn=int(m.group(1)))
        first = next((m for m in messages if isinstance(m, ToolMessage) and m.name == "search_web" and m.status != "error"), None)
        sid = re.search(r'"id":\s*"(s[0-9a-f]{6,10})"', str(first.content)) if first else None
        return call(RECALL, source_id=sid.group(1)) if sid else ("没有能取回的。", [])

    @staticmethod
    def _delegate(text: str, turn: list[BaseMessage], n: int) -> tuple[str, list[dict]]:
        reports = [m for m in turn if isinstance(m, ToolMessage) and m.name == "task"]
        if reports:
            ids = list(dict.fromkeys(re.findall(r"\[(s[0-9a-f]{6,10})\]", "\n".join(str(m.content) for m in reports))))
            return "汇总：" + ("".join(f"[{i}]" for i in ids[:2]) if ids else "子任务没查到。"), []
        k = int(m.group(1)) if (m := re.search(r"派(\d+)个", text)) else 2 if "分头" in text else 1
        q = text.splitlines()[0][:12]
        return "", [{"name": "task", "args": {"title": f"查{q}{j + 1}", "prompt": f"查一查 {q} 第{j + 1}方面"}, "id": f"call_task_{n}_{j}"}
                    for j in range(k)]

    def _message(self, messages: list[BaseMessage]) -> AIMessage:
        _fake_review(messages)
        content, calls = self._decide(messages)
        if content and not calls and (said := [history.text_of(m) for m in messages[_turn_start(messages):] if history.is_guide(m)]):
            content = f"收到：{'；'.join(said)}。{content}"
        valid = [{"name": c["name"], "args": c["args"], "id": c["id"], "type": "tool_call"} for c in calls if not c.get("invalid")]
        invalid = [{"name": c["name"], "args": c["args"], "id": c["id"], "error": "bad json", "type": "invalid_tool_call"}
                   for c in calls if c.get("invalid")]
        meta = {"finish_reason": "length"} if any(c.get("cut") for c in calls) else {}  # 到了最长输出被截断（测写文件，见 _write）
        return AIMessage(content=content, tool_calls=valid, invalid_tool_calls=invalid, id=f"{self.prefix}-{len(messages)}-{uuid4().hex[:8]}",
                         additional_kwargs={"reasoning_content": "（假思考）先想一想。"}, usage_metadata=FAKE_USAGE, response_metadata=meta)

    def _ready(self, messages: list[BaseMessage]) -> AIMessage:
        for g in self.gates:
            g.wait(10)  # 10 秒兜底，测试不会永远卡住
        return self._message(messages)

    def _generate(self, messages: list[BaseMessage], stop=None, run_manager=None, **kwargs: Any) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=self._ready(messages))])

    async def _agenerate(self, messages: list[BaseMessage], stop=None, run_manager=None, **kwargs: Any) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=await asyncio.to_thread(self._ready, messages))])

    def _chunks(self, msg: AIMessage) -> list[AIMessageChunk]:
        """流式的片段：先吐思考，再分两段吐正文，最后吐工具调用（参数整段）和用量。"""
        half = len(msg.content) // 2
        chunks = [AIMessageChunk(content="", id=msg.id, additional_kwargs={"reasoning_content": msg.additional_kwargs["reasoning_content"]})]
        chunks += [AIMessageChunk(content=part, id=msg.id) for part in (msg.content[:half], msg.content[half:]) if part]
        tcc = [{"name": tc["name"], "args": json.dumps(tc["args"], ensure_ascii=False), "id": tc["id"], "index": k, "type": "tool_call_chunk"}
               for k, tc in enumerate(msg.tool_calls)]
        tcc += [{"name": tc["name"], "args": tc["args"], "id": tc["id"], "index": len(tcc) + k, "type": "tool_call_chunk"}
                for k, tc in enumerate(msg.invalid_tool_calls)]
        chunks.append(AIMessageChunk(content="", id=msg.id, tool_call_chunks=tcc, usage_metadata=FAKE_USAGE, chunk_position="last",
                                     response_metadata=dict(msg.response_metadata)))
        return chunks

    def _pieces(self, msg: AIMessage, messages: list[BaseMessage]) -> Iterator[ChatGenerationChunk]:
        text = _turn_text(messages)
        cut = bool(msg.content) and not msg.tool_calls and ("一直断" in text or ("中途断" in text and self._first_cut(messages)))
        for k, c in enumerate(self._chunks(msg)):  # 回调（on_llm_new_token）由 BaseChatModel 发
            if k == 1 and "输出拦截" in text:
                raise ContentBlocked(output=True)
            if k == 2 and cut:
                raise Interrupted("模型服务暂时不可用（连接失败），稍后再试", streamed=True)
            yield ChatGenerationChunk(message=c)

    def _first_cut(self, messages: list[BaseMessage]) -> bool:
        """“中途断”：这一轮（按开始这一轮的那条用户消息）这个模型还没断过。"""
        i = _turn_start(messages)
        key = f"{self.prefix}:{messages[i].id if i >= 0 else ''}"
        if key in _CUT:
            return False
        _CUT.add(key)
        return True

    def _stream(self, messages: list[BaseMessage], stop=None, run_manager=None, **kwargs: Any) -> Iterator[ChatGenerationChunk]:
        yield from self._pieces(self._ready(messages), messages)

    async def _astream(self, messages: list[BaseMessage], stop=None, run_manager=None, **kwargs: Any) -> AsyncIterator[ChatGenerationChunk]:
        for c in self._pieces(await asyncio.to_thread(self._ready, messages), messages):
            yield c
            await asyncio.sleep(FAKE_CHUNK_GAP_S)  # 片段之间让出事件循环，像真模型在等网络：点了停止在这里取消得到


class FailingModel(BaseChatModel):
    """一调就抛 error 的模型（测换备用：FakeResearchPlanner.broken）。流式的先吐 chunks 个正文片段再抛（测断在半截）。"""

    error: Any
    chunks: int = 0

    @property
    def _llm_type(self) -> str:
        return "failing"

    def bind_tools(self, tools: Any, **kwargs: Any) -> FailingModel:
        return self

    def _generate(self, messages: list[BaseMessage], stop=None, run_manager=None, **kwargs: Any) -> ChatResult:
        raise self.error

    async def _astream(self, messages: list[BaseMessage], stop=None, run_manager=None, **kwargs: Any) -> AsyncIterator[ChatGenerationChunk]:
        for k in range(self.chunks):
            yield ChatGenerationChunk(message=AIMessageChunk(content=f"半截{k}", id="failing-msg"))
        raise self.error


FAKE_BLOCKED = "【审核不通过】"
# 假模型认得的几句“什么时候跑”（见 FakeResearchPlanner.when）：重复的、只跑一次的、太密的（转出来的不合规矩，由服务拒掉）
FAKE_WHEN = {"每个月 1 号和 15 号早上 9 点半": ("30 9 1,15 * *", ""), "2099 年元旦早上九点": ("", "2099-01-01 09:00"), "每 5 分钟": ("*/5 * * * *", "")}
FAKE_SIMPLE = "简单问题"  # 假模型判断难易：第一句话里有这几个字算简单（只是离线的假实现，真的由模型判断）
_CUT: set[str] = set()  # 假模型“中途断”已经断过的（模型的前缀:这一轮那条用户消息的 id）
FAKE_REMEMBER = "记住："  # 假模型整理记忆时，用户说的这几个字后面那句记成一条


def _turn_text(messages: list[BaseMessage]) -> str:
    i = _turn_start(messages)
    return str(messages[i].content) if i >= 0 else ""


def _fake_review(messages: list[BaseMessage]) -> None:
    if any(FAKE_BLOCKED in str(m.content) for m in messages):
        raise ContentBlocked(output=False)
    if "查完就拦" in _turn_text(messages) and any(isinstance(m, ToolMessage) and m.name in ("search_web", "read_page") for m in messages):
        raise ContentBlocked(output=False)


def _hits(messages: list[BaseMessage]) -> list[dict]:
    """最近一次成功搜索的结果（压缩换成说明的不算）。"""
    for m in reversed(messages):
        if isinstance(m, ToolMessage) and m.name == "search_web" and m.status != "error":
            try:
                data = json.loads(m.content)
            except (TypeError, ValueError):
                continue
            if (hits := search_hits(data)) is not None:
                return hits
    return []


class FakeResearchPlanner:
    def __init__(self, gateway: GatewayClient | None = None, *, page_repeat: int = 5, search: Any = None, read: Any = None,
                 clock: Clock | None = None, wrap_tool: Callable[[BaseTool], BaseTool] | None = None, catalog: Catalog | None = None,
                 usable: Callable[[str], bool] | None = None) -> None:
        """search、read 是搜索、读页的 MCP 地址，默认是进程内的假服务（测试换成出错的）；读到的正文是一句话重复 page_repeat 遍。
        模型选项默认用真的那份（models.toml），都算能用（usable 可以换掉，测没配 key 的）。"""
        self.clock = clock or Clock()
        self.catalog = catalog or model_catalog.load()
        self._usable = usable or (lambda ref: True)
        self.model_uses: list[tuple[ModelUse, bool]] = []  # 每次调模型用的（模型, 是不是子 agent），测试看选对了没有
        self.broken: dict[str, BaseChatModel] = {}  # 这些模型（"厂商:模型"）换成坏的（FailingModel），测换备用
        self.fail_route = False
        self.fail_when = False
        self.calls: list[tuple[str, Any]] = []
        self.fail_title = False
        self.dream_replies: list[str] = []  # 整理记忆时按顺序给这些回答；用完了照 dream 的说明
        self.images = FakeImageService()
        self.sandbox = FakeSandbox()
        self.gateway = gateway or self.images.gateway_client(self.sandbox)
        self._image_uris = ImageUris(self.gateway)
        self.fail_view = False
        self._tools = make_research_tools(self.clock)
        self._mcp = McpTools(search or fake_search_server, read or (lambda: fake_read_server(page_repeat)), fake_weather_server,
                             self.images.server, fake_maps_server, fake_flyai_server, fake_docs_server, wrap=wrap_tool)
        self._model = FakeToolModel()
        self._sub_model = FakeToolModel(prefix="fake-sub")

    def usable(self, ref: str) -> bool:
        return self._usable(ref)

    def chat_model(self, use: ModelUse, *, sub: bool = False) -> BaseChatModel:
        """不管选的是哪个，主 agent 都是 _model、子 agent 都是 _sub_model（测试会换掉它们）；用了哪个记在 model_uses。
        broken 里的模型换成坏的。"""
        self.model_uses.append((use, sub))
        if (bad := self.broken.get(use.ref)) is not None:
            return bad
        return self._sub_model if sub else self._model

    def tools(self) -> list:
        return self._mcp.tools(self._tools)

    async def connect_tools(self) -> None:
        await self._mcp.connect()

    async def title(self, text: str) -> str:
        self.calls.append(("title", text))
        if self.fail_title:
            raise RuntimeError("假模型：起标题失败")
        return f"标题：{text[:8]}"

    async def route(self, text: str) -> bool:
        self.calls.append(("route", text))
        if self.fail_route:
            raise RuntimeError("假模型：判断难易失败")
        return FAKE_SIMPLE in text

    async def when(self, text: str, now: str) -> tuple[str, str]:
        """认得 FAKE_WHEN 里那几句，别的都当看不懂（只是离线的假实现，真的由模型转）。"""
        self.calls.append(("when", text))
        if self.fail_when:
            raise RuntimeError("假模型：认时间失败")
        return FAKE_WHEN.get(text, ("", ""))

    async def suggest(self, question: str, reply: str) -> list[str]:
        self.calls.append(("suggest", question))
        return [f"追问{k}：{question[:6]}" for k in (1, 2, 3)]

    async def blocked(self, texts: Sequence[str]) -> list[bool]:
        self.calls.append(("blocked", list(texts)))
        return [FAKE_BLOCKED in t for t in texts]

    async def summarize(self, prompt: str) -> str:
        """短版：交来的那一轮里引用过的来源 id（最多 3 个）；压用户消息时是它的开头。"""
        self.calls.append(("summarize", prompt))
        if "<message>" in prompt:
            return "（短的用户消息）" + prompt.split("<message>")[-1].strip()[:20]
        ids = list(dict.fromkeys(re.findall(r"\[(s[0-9a-f]{6,10})\]", prompt.split("<turn>")[-1])))[:3]
        return "（短版）这一轮查过了。" + "".join(f"[{i}]" for i in ids)

    async def image_uri(self, image_id: str) -> str | None:
        return await self._image_uris.get(image_id)

    async def view_image(self, uri: str, question: str) -> str:
        """看图：照问题回一句（图的 MIME 类型在里面，测试看拿到的是不是那张图）。fail_view 时出错。"""
        self.calls.append(("view_image", question))
        if self.fail_view:
            raise RuntimeError("假模型：看图失败")
        return f"（看图）{uri.split(';', 1)[0].removeprefix('data:')}：{question}"

    def dream(self, prompt: str) -> str:
        """新的几轮里用户说的 FAKE_REMEMBER 后面那句记成一条（之前整理过的几轮不看）。"""
        self.calls.append(("dream", prompt))
        if self.dream_replies:
            return self.dream_replies.pop(0)
        new = prompt.split("</title>")[-1].split("</earlier_turns>")[-1]  # 标题是假模型照用户的话起的，也不看
        notes = re.findall(FAKE_REMEMBER + r"([^<\n]+)", new)
        return json.dumps({"operations": [{"action": "add", "text": n.strip()} for n in notes]}, ensure_ascii=False)
