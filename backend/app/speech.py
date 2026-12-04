"""语音输入：豆包流式语音识别 2.0 的流式输入模式（bigmodel_nostream）。

浏览器交来的是 16 kHz、16-bit、单声道、小端 PCM。说完整段再转，不存音频，也不进对话的检查点。
浏览器的 WebSocket 加不了自定义头，密钥留在这边。二进制帧是大端：4 字节头、uint32 长度、gzip 后的内容。
音频中间包不带序号，最后一包的 flags 是 0x2。识别结果在服务端响应的 result.text 里。
"""
from __future__ import annotations

import asyncio
import gzip
import json
import logging
import struct
import uuid

import websockets

from app import config

logger = logging.getLogger(__name__)

URL = "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_nostream"
RATE = 16000
# 一次最多大约一分钟。定时器按 60 秒停，这里留一秒余量，停得稍晚也收得下
MAX_BYTES = RATE * 2 * 61
MIN_BYTES = RATE * 2 * 3 // 10  # 0.3 秒，再短当没听清，不送去识别
CHUNK = 6400  # 200 毫秒
# 空音频。别的错误对用户都是“没转成文字”，只记错误码和 logid
EMPTY_AUDIO = 45000002

_STATUS = {
    "speech_empty": 422,
    "speech_invalid": 422,
    "speech_too_long": 413,
    "speech_unavailable": 503,
    "speech_failed": 502,
}


class SpeechError(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)

    @property
    def status(self) -> int:
        return _STATUS.get(self.code, 502)


def enabled() -> bool:
    """配了豆包语音的 key 才有麦克风。和方舟的 ARK_API_KEY 不是同一把。"""
    return bool((config.DOUBAO_SPEECH_API_KEY or "").strip())


def client_frame(body: dict) -> bytes:
    """完整请求：JSON、gzip、不带序号。"""
    payload = gzip.compress(json.dumps(body, ensure_ascii=False).encode(), compresslevel=1)
    return bytes([0x11, 0x10, 0x11, 0x00]) + struct.pack(">I", len(payload)) + payload


def audio_frame(pcm: bytes, last: bool) -> bytes:
    """一包音频：原始 PCM 再 gzip。最后一包 flags 是 0x2，不带序号。"""
    payload = gzip.compress(pcm, compresslevel=1)
    flags = 0x2 if last else 0x0
    return bytes([0x11, (0x2 << 4) | flags, 0x01, 0x00]) + struct.pack(">I", len(payload)) + payload


def parse_response(data: bytes) -> dict:
    """拆一帧服务端响应。错误帧带错误码；正常帧在 flags 带序号时先跳过 4 字节序号。"""
    if not isinstance(data, (bytes, bytearray)) or len(data) < 4:
        raise SpeechError("speech_failed")
    header = (data[0] & 0x0F) * 4
    if header < 4 or len(data) < header:
        raise SpeechError("speech_failed")
    msg_type = data[1] >> 4
    flags = data[1] & 0x0F
    serial = data[2] >> 4
    compress = data[2] & 0x0F
    rest = memoryview(data)[header:]
    if msg_type == 0xF:
        if len(rest) < 8:
            raise SpeechError("speech_failed")
        code = struct.unpack_from(">I", rest)[0]
        return {"error": code, "last": True, "body": {}}
    if flags & 0x1:
        if len(rest) < 4:
            raise SpeechError("speech_failed")
        rest = rest[4:]
    body: dict = {}
    if len(rest) >= 4:
        size = struct.unpack_from(">I", rest)[0]
        payload = bytes(rest[4:4 + size])
        if compress == 1 and payload:
            try:
                payload = gzip.decompress(payload)
            except OSError:
                raise SpeechError("speech_failed") from None
        if payload and serial == 1:
            try:
                got = json.loads(payload)
            except json.JSONDecodeError:
                raise SpeechError("speech_failed") from None
            if isinstance(got, dict):
                body = got
    return {"error": None, "last": bool(flags & 0x2), "body": body}


def text_of(body: dict) -> str:
    """整段的识别文字。result 文档示例是对象；表里写的是 list，两种都认。"""
    result = body.get("result")
    if isinstance(result, dict):
        return (result.get("text") or "").strip()
    if isinstance(result, list):
        parts = [item.get("text") for item in result if isinstance(item, dict) and item.get("text")]
        return "".join(parts).strip()
    return ""


def _check(pcm: bytes) -> None:
    if not enabled():
        raise SpeechError("speech_unavailable")
    if len(pcm) > MAX_BYTES:
        raise SpeechError("speech_too_long")
    if len(pcm) % 2:
        raise SpeechError("speech_invalid")
    if len(pcm) < MIN_BYTES or not any(pcm):
        raise SpeechError("speech_empty")


def _request() -> dict:
    return {
        "user": {"uid": "lingdraft"},
        "audio": {"format": "pcm", "codec": "raw", "rate": RATE, "bits": 16, "channel": 1},
        "request": {"model_name": "bigmodel", "enable_itn": True, "enable_punc": True},
    }


async def _send_all(ws, pcm: bytes) -> None:
    await ws.send(client_frame(_request()))
    chunks = [pcm[i:i + CHUNK] for i in range(0, len(pcm), CHUNK)]
    for i, chunk in enumerate(chunks):
        await ws.send(audio_frame(chunk, last=i == len(chunks) - 1))


async def _read_result(ws, logid: str, request_id: str) -> str:
    text = ""
    while True:
        msg = parse_response(await ws.recv())
        code = msg["error"]
        if code is None:
            body_code = msg["body"].get("code")
            if isinstance(body_code, int) and body_code not in (0, 20000000):
                code = body_code
        if code is not None:
            logger.warning("语音识别被拒：%s logid=%s request=%s", code, logid, request_id)
            raise SpeechError("speech_empty" if code == EMPTY_AUDIO else "speech_failed")
        got = text_of(msg["body"])
        if got:
            text = got
        if msg["last"]:
            return text


def _logid(ws) -> str:
    try:
        headers = ws.response.headers
    except Exception:
        return ""
    return headers.get("X-Tt-Logid") or headers.get("x-tt-logid") or ""


async def _exchange(ws, pcm: bytes, request_id: str) -> str:
    """边发边收。流式输入是一包对一包，只在最后一包（或超过 15 秒）才有文字；不读的话发到后面会堵住。"""
    logid = _logid(ws)
    sending = asyncio.create_task(_send_all(ws, pcm))
    reading = asyncio.create_task(_read_result(ws, logid, request_id))
    try:
        done, _pending = await asyncio.wait({sending, reading}, return_when=asyncio.FIRST_EXCEPTION)
        if sending in done and not sending.cancelled() and sending.exception():
            reading.cancel()
            raise sending.exception()
        return await reading
    finally:
        for task in (sending, reading):
            if not task.done():
                task.cancel()
        await asyncio.gather(sending, reading, return_exceptions=True)


async def transcribe(pcm: bytes, *, connect=None) -> str:
    """整段转成文字。connect 缺省是连豆包；测试换成不碰网络的。"""
    _check(pcm)
    request_id = str(uuid.uuid4())
    headers = {
        "X-Api-Key": config.DOUBAO_SPEECH_API_KEY.strip(),
        "X-Api-Resource-Id": config.DOUBAO_SPEECH_RESOURCE_ID,
        "X-Api-Request-Id": request_id,
        "X-Api-Connect-Id": str(uuid.uuid4()),
    }
    connect = connect or websockets.connect
    try:
        async with asyncio.timeout(45):
            async with connect(URL, additional_headers=headers, max_size=2**20, max_queue=None, open_timeout=10) as ws:
                text = await _exchange(ws, pcm, request_id)
    except SpeechError:
        raise
    except TimeoutError:
        logger.warning("语音识别超时 request=%s", request_id)
        raise SpeechError("speech_failed") from None
    except Exception as e:
        logger.warning("语音识别没连上：%s request=%s", type(e).__name__, request_id)
        raise SpeechError("speech_failed") from None
    if not text:
        raise SpeechError("speech_empty")
    return text


async def read_pcm(request) -> bytes:
    """读请求体，超过上限就停，不把更大的都放进内存。"""
    declared = request.headers.get("content-length")
    if declared:
        try:
            if int(declared) > MAX_BYTES:
                raise SpeechError("speech_too_long")
        except ValueError:
            pass
    buf = bytearray()
    async for chunk in request.stream():
        if len(buf) + len(chunk) > MAX_BYTES:
            raise SpeechError("speech_too_long")
        buf.extend(chunk)
    return bytes(buf)
