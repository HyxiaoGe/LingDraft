"""语音朗读：豆包一行行的 JSON 拼成 mp3，出错码、空音频算没念成；接口只给登录用户，没配 key 就当没有这个功能。"""
from __future__ import annotations

import base64
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app import config
from app.api import main as api_main
from app.tts import DONE, MAX_CHARS, TtsError, collect, synthesize
from tests.auth_helpers import USER, bearer, guest_token
from tests.research_helpers import run_async


def _line(**kw) -> str:
    return json.dumps(kw)


def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


def test_collect_joins_audio_until_done():
    lines = [_line(code=0, data=_b64(b"ID3")), "", _line(code=0, data=_b64(b"abc")), _line(code=DONE, message="OK", data=None),
             _line(code=0, data=_b64(b"after"))]
    assert collect(lines) == b"ID3abc"


@pytest.mark.parametrize("lines", [
    [_line(code=45000000, message="quota")],
    [_line(code=DONE, data=None)],  # 没有音频
    ["not json"],
    [_line(code=0, data="%%%")],
])
def test_collect_failures(lines):
    with pytest.raises(TtsError) as e:
        collect(lines)
    assert e.value.code == "tts_failed"


def _client_with(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_synthesize_sends_key_speaker_and_text(monkeypatch):
    monkeypatch.setattr(config, "DOUBAO_SPEECH_API_KEY", " speech-key ")
    seen = {}

    def handler(req: httpx.Request):
        seen["headers"] = req.headers
        seen["body"] = json.loads(req.content)
        body = "\n".join([_line(code=0, data=_b64(b"mp3")), _line(code=DONE, message="OK")])
        return httpx.Response(200, text=body, headers={"x-tt-logid": "log-1"})

    got = run_async(synthesize("  你好。 ", client=_client_with(handler)))
    assert got == b"mp3"
    assert seen["headers"]["X-Api-Key"] == "speech-key"
    assert seen["headers"]["X-Api-Resource-Id"] == config.DOUBAO_TTS_RESOURCE_ID
    assert seen["body"]["req_params"]["text"] == "你好。"
    assert seen["body"]["req_params"]["speaker"] == config.DOUBAO_TTS_SPEAKER
    assert seen["body"]["req_params"]["audio_params"]["format"] == "mp3"


def test_synthesize_http_error_and_network_error(monkeypatch):
    monkeypatch.setattr(config, "DOUBAO_SPEECH_API_KEY", "speech-key")
    denied = _client_with(lambda req: httpx.Response(401, json={"error": "Invalid X-Api-Key"}))
    with pytest.raises(TtsError) as e:
        run_async(synthesize("你好", client=denied))
    assert e.value.code == "tts_failed"

    def boom(req):
        raise httpx.ConnectError("down")

    with pytest.raises(TtsError) as e:
        run_async(synthesize("你好", client=_client_with(boom)))
    assert e.value.code == "tts_failed"


def test_synthesize_checks_before_calling(monkeypatch):
    def never(req):
        raise AssertionError("不该连豆包")

    with pytest.raises(TtsError) as e:
        run_async(synthesize("你好", client=_client_with(never)))
    assert e.value.code == "tts_unavailable"  # 测试不带语音 key
    monkeypatch.setattr(config, "DOUBAO_SPEECH_API_KEY", "speech-key")
    for text, code in (("   ", "tts_empty"), ("字" * (MAX_CHARS + 1), "tts_too_long")):
        with pytest.raises(TtsError) as e:
            run_async(synthesize(text, client=_client_with(never)))
        assert e.value.code == code


def _client(headers=None):
    return TestClient(api_main.app, headers=headers if headers is not None else USER)


def _ok_handler(calls, audio=b"mp3"):
    def handler(req: httpx.Request):
        calls.append(json.loads(req.content)["req_params"]["text"])
        return httpx.Response(200, text="\n".join([_line(code=0, data=_b64(audio)), _line(code=DONE, message="OK")]))
    return handler


def test_same_text_is_synthesized_once(monkeypatch):
    monkeypatch.setattr(config, "DOUBAO_SPEECH_API_KEY", "speech-key")
    calls = []
    handler = _ok_handler(calls)
    assert run_async(synthesize("你好。", client=_client_with(handler))) == b"mp3"
    assert run_async(synthesize(" 你好。 ", client=_client_with(handler))) == b"mp3"  # 前后空白不算不同
    assert calls == ["你好。"]
    run_async(synthesize("再见。", client=_client_with(handler)))
    assert calls == ["你好。", "再见。"]
    # 换了音色是另一份
    monkeypatch.setattr(config, "DOUBAO_TTS_SPEAKER", "zh_male_other")
    run_async(synthesize("你好。", client=_client_with(handler)))
    assert calls == ["你好。", "再见。", "你好。"]
    assert len(list(config.TTS_CACHE_DIR.glob("*.mp3"))) == 3
    assert not list(config.TTS_CACHE_DIR.glob("*.tmp"))


def test_failed_synthesis_is_not_cached(monkeypatch):
    monkeypatch.setattr(config, "DOUBAO_SPEECH_API_KEY", "speech-key")
    with pytest.raises(TtsError):
        run_async(synthesize("你好", client=_client_with(lambda req: httpx.Response(500))))
    assert not config.TTS_CACHE_DIR.exists() or not list(config.TTS_CACHE_DIR.iterdir())
    calls = []
    assert run_async(synthesize("你好", client=_client_with(_ok_handler(calls)))) == b"mp3"
    assert calls == ["你好"]


def test_cache_prunes_least_recently_read(monkeypatch):
    import os
    import time
    monkeypatch.setattr(config, "DOUBAO_SPEECH_API_KEY", "speech-key")
    monkeypatch.setattr(config, "TTS_CACHE_MAX_BYTES", 250)
    calls = []
    handler = _ok_handler(calls, audio=b"x" * 100)
    for i, word in enumerate(["一", "二"]):
        run_async(synthesize(word, client=_client_with(handler)))
        for p in config.TTS_CACHE_DIR.glob("*.mp3"):  # 让先存的显得更旧
            if p.stat().st_mtime > time.time() - 1:
                os.utime(p, (time.time() - 100 + i * 10,) * 2)
    run_async(synthesize("一", client=_client_with(handler)))  # 又念了“一”：它变成最近的
    assert calls == ["一", "二"]
    run_async(synthesize("三", client=_client_with(handler)))  # 300 > 250：删到 225 以下，先删最久没念过的“二”
    assert len(list(config.TTS_CACHE_DIR.glob("*.mp3"))) == 2
    run_async(synthesize("一", client=_client_with(handler)))
    run_async(synthesize("三", client=_client_with(handler)))
    assert calls == ["一", "二", "三"]
    run_async(synthesize("二", client=_client_with(handler)))
    assert calls == ["一", "二", "三", "二"]


def test_tts_http(monkeypatch):
    c = _client()
    assert c.post("/api/tts", json={"text": "你好"}).status_code == 503  # 测试不带语音 key
    assert c.get("/api/auth/config").json()["tts"] is False
    monkeypatch.setattr(config, "DOUBAO_SPEECH_API_KEY", "speech-key")
    assert c.get("/api/auth/config").json()["tts"] is True

    async def ok(text):
        assert text == "你好"
        return b"ID3mp3"

    monkeypatch.setattr(api_main, "synthesize", ok)
    got = c.post("/api/tts", json={"text": "你好"})
    assert got.status_code == 200 and got.content == b"ID3mp3"
    assert got.headers["content-type"] == "audio/mpeg"

    guest = _client(bearer(guest_token())).post("/api/tts", json={"text": "你好"})
    assert guest.status_code == 403 and guest.json()["detail"] == {"code": "tts_login"}  # 游客不能用
    assert _client({}).post("/api/tts", json={"text": "你好"}).status_code == 401

    async def failed(text):
        raise TtsError("tts_failed")

    monkeypatch.setattr(api_main, "synthesize", failed)
    bad = c.post("/api/tts", json={"text": "你好"})
    assert bad.status_code == 502 and bad.json()["detail"] == {"code": "tts_failed"}
