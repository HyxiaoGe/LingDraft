"""语音朗读：豆包语音合成 2.0 的 HTTP 单向流式接口（/api/v3/tts/unidirectional）。

和语音输入用同一把豆包语音的 key（DOUBAO_SPEECH_API_KEY），资源是 seed-tts-2.0。
页面把回答整理成要念的文字（跳过代码块、表格、公式这些），切成一段段来要；这里一段文字换一段 mp3，不存。
豆包回的是一行一个 JSON：data 是 base64 的音频片段，最后一行 code 是 20000000；别的非零 code 是出错。
"""
from __future__ import annotations

import base64
import json
import logging
import uuid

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
    """一段文字念成 mp3。client 缺省是连豆包的；测试换成 MockTransport 的。"""
    text = _check(text)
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
