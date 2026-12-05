"""语音朗读：豆包语音合成 2.0 的 HTTP 单向流式接口（/api/v3/tts/unidirectional）。

和语音输入用同一把豆包语音的 key（DOUBAO_SPEECH_API_KEY），资源是 seed-tts-2.0。
页面把回答整理成要念的文字（跳过代码块、表格、公式这些），切成一段段来要；这里一段文字换一段 mp3。
豆包回的是一行一个 JSON：data 是 base64 的音频片段，最后一行 code 是 20000000；别的非零 code 是出错。

按字计费，回答写完就不变，所以念过的段存成文件（TTS_CACHE_DIR，文件名是资源、音色、文字的哈希）：
同样的字再念直接给文件，刷新、换设备、别人念同一条都不再找豆包。总量超过 TTS_CACHE_MAX_BYTES 删最久没念过的。
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import uuid
from pathlib import Path

import httpx

from app import config

logger = logging.getLogger(__name__)

URL = "https://openspeech.bytedance.com/api/v3/tts/unidirectional"
# 一段最多多少字。页面按句子切到 300 字上下，这里留余量；再长的拒掉，不替页面切
MAX_CHARS = 1000
DONE = 20000000

_STATUS = {
    "tts_empty": 422,
    "tts_too_long": 413,
    "tts_login": 403,
    "tts_unavailable": 503,
    "tts_failed": 502,
}


class TtsError(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)

    @property
    def status(self) -> int:
        return _STATUS.get(self.code, 502)


def enabled() -> bool:
    """配了豆包语音的 key 就能朗读（和语音输入同一把）。"""
    return bool((config.DOUBAO_SPEECH_API_KEY or "").strip())


def _check(text: str) -> str:
    if not enabled():
        raise TtsError("tts_unavailable")
    text = (text or "").strip()
    if not text:
        raise TtsError("tts_empty")
    if len(text) > MAX_CHARS:
        raise TtsError("tts_too_long")
    return text


def _request(text: str) -> dict:
    return {
        "user": {"uid": "lingdraft"},
        "req_params": {
            "text": text,
            "speaker": config.DOUBAO_TTS_SPEAKER,
            "audio_params": {"format": "mp3", "sample_rate": 24000},
        },
    }


def collect(lines, request_id: str = "", logid: str = "") -> bytes:
    """把豆包回的一行行 JSON 拼成整段 mp3。出错码、看不懂的行、没有音频都算没念成。"""
    audio = bytearray()
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            raise TtsError("tts_failed") from None
        if not isinstance(msg, dict):
            raise TtsError("tts_failed")
        code = msg.get("code")
        if isinstance(code, int) and code not in (0, DONE):
            logger.warning("语音合成被拒：%s %s logid=%s request=%s", code, msg.get("message", ""), logid, request_id)
            raise TtsError("tts_failed")
        data = msg.get("data")
        if data:
            try:
                audio.extend(base64.b64decode(data))
            except (ValueError, TypeError):
                raise TtsError("tts_failed") from None
        if code == DONE:
            break
    if not audio:
        raise TtsError("tts_failed")
    return bytes(audio)


async def synthesize(text: str, *, client: httpx.AsyncClient | None = None) -> bytes:
    """一段文字念成 mp3：念过的直接给缓存，没念过的找豆包、念成了存下来。client 缺省是连豆包的；测试换成 MockTransport 的。"""
    text = _check(text)
    hit = await asyncio.to_thread(cache_get, text)  # 读写文件、清理不占着事件循环
    if hit is not None:
        return hit
    audio = await _synthesize(text, client)
    await asyncio.to_thread(cache_put, text, audio)
    return audio


def _cache_path(text: str) -> Path:
    key = hashlib.sha256(f"{config.DOUBAO_TTS_RESOURCE_ID}\n{config.DOUBAO_TTS_SPEAKER}\n{text}".encode()).hexdigest()
    return Path(config.TTS_CACHE_DIR) / f"{key}.mp3"


def cache_get(text: str) -> bytes | None:
    """念过的这段的 mp3；顺手把修改时间改成现在，清理时按它算谁最久没念过。读不到当没念过。"""
    path = _cache_path(text)
    try:
        audio = path.read_bytes()
    except OSError:
        return None
    if not audio:
        return None
    try:
        os.utime(path)
    except OSError:
        pass
    return audio


def cache_put(text: str, audio: bytes) -> None:
    """存下来（先写临时文件再改名，念到一半的请求读不到半个文件），超过上限删最久没念过的。存不下不影响这次念。"""
    path = _cache_path(text)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
        tmp.write_bytes(audio)
        os.replace(tmp, path)
        _prune(path.parent, config.TTS_CACHE_MAX_BYTES)
    except OSError as e:
        logger.warning("朗读缓存没存上：%s", e)


def _prune(folder: Path, limit: int) -> None:
    """总量超过 limit 时，从最久没念过的删起，删到上限的九成（不至于每存一段都删一次）。"""
    files = []
    total = 0
    with os.scandir(folder) as it:
        for entry in it:
            if entry.is_file() and entry.name.endswith(".mp3"):
                st = entry.stat()
                files.append((st.st_mtime, st.st_size, entry.path))
                total += st.st_size
    if total <= limit:
        return
    target = limit * 9 // 10
    for _mtime, size, p in sorted(files):
        if total <= target:
            break
        try:
            os.remove(p)
            total -= size
        except OSError:
            pass


async def _synthesize(text: str, client: httpx.AsyncClient | None) -> bytes:
    request_id = str(uuid.uuid4())
    headers = {
        "X-Api-Key": config.DOUBAO_SPEECH_API_KEY.strip(),
        "X-Api-Resource-Id": config.DOUBAO_TTS_RESOURCE_ID,
        "X-Api-Request-Id": request_id,
    }
    own = client is None
    client = client or httpx.AsyncClient(timeout=httpx.Timeout(30, connect=10))
    try:
        async with client.stream("POST", URL, headers=headers, json=_request(text)) as resp:
            logid = resp.headers.get("x-tt-logid", "")
            if resp.status_code != 200:
                body = (await resp.aread())[:200]
                logger.warning("语音合成 HTTP %s：%r logid=%s request=%s", resp.status_code, body, logid, request_id)
                raise TtsError("tts_failed")
            lines = [line async for line in resp.aiter_lines()]
        return collect(lines, request_id, logid)
    except TtsError:
        raise
    except Exception as e:
        logger.warning("语音合成没连上：%s request=%s", type(e).__name__, request_id)
        raise TtsError("tts_failed") from None
    finally:
        if own:
            await client.aclose()
