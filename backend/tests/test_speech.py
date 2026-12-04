"""语音输入：二进制帧自己能来回拆开；接口不存音频，没配 key 就当没有这个功能。"""
from __future__ import annotations

import gzip
import json
import struct

from fastapi.testclient import TestClient

from app import config
from app.api import main as api_main
from app.speech import MAX_BYTES, SpeechError, audio_frame, client_frame, parse_response, text_of, transcribe
from tests.auth_helpers import USER, bearer, guest_token
from tests.research_helpers import run_async

PCM = b"\x01\x00" * 8000  # 0.5 秒，不是全零


class _Socket:
    def __init__(self, replies):
        self.replies = list(replies)
        self.sent = []
        self.response = type("R", (), {"headers": {"X-Tt-Logid": "log-1"}})()

    async def send(self, data: bytes) -> None:
        self.sent.append(data)

    async def recv(self) -> bytes:
        if not self.replies:
            raise RuntimeError("没有更多响应")
        return self.replies.pop(0)


class _Conn:
    def __init__(self, ws):
        self.ws = ws

    async def __aenter__(self):
        return self.ws

    async def __aexit__(self, *args):
        return None


def _connect(ws):
    def connect(url, **kwargs):
        connect.url = url
        connect.headers = kwargs["additional_headers"]
        return _Conn(ws)
    return connect


def _server(body: dict, *, seq: int, last: bool) -> bytes:
    flags = 0x3 if last else 0x1
    payload = gzip.compress(json.dumps(body).encode())
    header = bytes([0x11, (0x9 << 4) | flags, 0x11, 0x00])
    number = -abs(seq) if last else seq
    return header + struct.pack(">i", number) + struct.pack(">I", len(payload)) + payload


def _error(code: int) -> bytes:
    payload = json.dumps({"message": "vendor"}).encode()
    return bytes([0x11, 0xF0, 0x10, 0x00]) + struct.pack(">II", code, len(payload)) + payload


def _frames(ws: _Socket):
    """发出去的每一帧：是不是最后一包，解压后的内容。"""
    out = []
    for raw in ws.sent:
        flags = raw[1] & 0x0F
        size = struct.unpack_from(">I", raw, 4)[0]
        out.append((raw[:4], flags, gzip.decompress(raw[8:8 + size])))
    return out


def test_frames_roundtrip_and_text():
    frame = client_frame({"request": {"model_name": "bigmodel"}})
    assert frame[:4] == bytes([0x11, 0x10, 0x11, 0x00])
    assert audio_frame(b"\x00\x01", last=False)[:4] == bytes([0x11, 0x20, 0x01, 0x00])
    assert audio_frame(b"\x00\x01", last=True)[:4] == bytes([0x11, 0x22, 0x01, 0x00])
    got = parse_response(_server({"result": {"text": " 你好 "}}, seq=3, last=True))
    assert got["last"] and text_of(got["body"]) == "你好"
    listed = parse_response(_server({"result": [{"text": "你"}, {"text": "好"}]}, seq=1, last=True))
    assert text_of(listed["body"]) == "你好"
    assert parse_response(_error(45000002))["error"] == 45000002


def test_transcribe_sends_pcm_in_order_and_reads_the_last_text(monkeypatch):
    monkeypatch.setattr(config, "DOUBAO_SPEECH_API_KEY", "speech-key")
    monkeypatch.setattr(config, "DOUBAO_SPEECH_RESOURCE_ID", "volc.seedasr.sauc.duration")
    pcm = b"\x10\x20" * 5000  # 超过一包（6400 字节），最后一包带着剩下的
    ws = _Socket([
        _server({"result": {}}, seq=1, last=False),
        _server({"result": {"text": "半截"}}, seq=2, last=False),
        _server({"result": {"text": "你好"}}, seq=3, last=True),
    ])
    connect = _connect(ws)
    assert run_async(transcribe(pcm, connect=connect)) == "你好"
    assert connect.url.endswith("/api/v3/sauc/bigmodel_nostream")
    assert connect.headers["X-Api-Key"] == "speech-key"
    assert connect.headers["X-Api-Resource-Id"] == "volc.seedasr.sauc.duration"
    frames = _frames(ws)
    assert json.loads(frames[0][2])["request"]["model_name"] == "bigmodel"
    audio = frames[1:]
    assert audio[-1][1] & 0x2 and not any(f[1] & 0x2 for f in audio[:-1])
    assert b"".join(f[2] for f in audio) == pcm


def test_empty_audio_code_is_speech_empty(monkeypatch):
    monkeypatch.setattr(config, "DOUBAO_SPEECH_API_KEY", "speech-key")
    ws = _Socket([_error(45000002)])
    try:
        run_async(transcribe(PCM, connect=_connect(ws)))
    except SpeechError as e:
        assert e.code == "speech_empty"
    else:
        raise AssertionError("该报没听清")


def test_rejects_before_connecting(monkeypatch):
    monkeypatch.setattr(config, "DOUBAO_SPEECH_API_KEY", None)
    try:
        run_async(transcribe(PCM))
    except SpeechError as e:
        assert e.code == "speech_unavailable"
    else:
        raise AssertionError("没配 key 不该去连")
    monkeypatch.setattr(config, "DOUBAO_SPEECH_API_KEY", "speech-key")
    for pcm, code in ((b"\x01", "speech_invalid"), (b"\x00" * 16000, "speech_empty"), (b"\x01\x00" * 100, "speech_empty"), (b"\x01" * (MAX_BYTES + 1), "speech_too_long")):
        try:
            run_async(transcribe(pcm, connect=lambda *a, **k: (_ for _ in ()).throw(AssertionError("不该去连"))))
        except SpeechError as e:
            assert e.code == code
        else:
            raise AssertionError(code)


def _client(headers=None):
    return TestClient(api_main.app, headers=headers if headers is not None else USER)


def test_speech_http(monkeypatch):
    c = _client()
    assert c.post("/api/speech", content=PCM).status_code == 503  # 测试不带语音 key
    monkeypatch.setattr(config, "DOUBAO_SPEECH_API_KEY", "speech-key")

    async def ok(pcm):
        assert pcm == PCM
        return "你好"

    monkeypatch.setattr(api_main, "transcribe", ok)
    got = c.post("/api/speech", content=PCM)
    assert got.status_code == 200 and got.json() == {"text": "你好"}

    async def empty(pcm):
        raise SpeechError("speech_empty")

    monkeypatch.setattr(api_main, "transcribe", empty)
    denied = c.post("/api/speech", content=PCM)
    assert denied.status_code == 422 and denied.json()["detail"] == {"code": "speech_empty"}

    guest = _client(bearer(guest_token()))
    assert guest.post("/api/speech", content=PCM).status_code == 422  # 游客和登录的一样能用
    assert _client({}).post("/api/speech", content=b"\x00\x00").status_code == 401
    assert c.post("/api/speech", content=b"\x01" * (MAX_BYTES + 1)).status_code == 413
