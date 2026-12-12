"""看沙箱里排出来的页面（app.tools.pages，view_pages）：PDF 直接按页画成图，PPT 经沙箱 convert-doc 排成临时 PDF 再画（临时文件取完就删，
不进 outputs/）；单页高清，多页排成两列带页码和边框的缩略拼图；统一交给 [roles] 的 vision 检查版面。只在能跑命令的工作任务里给（主 agent
看得见图、看不见图的模型都给）；看成了按次计费，没看成不收钱；上下文压缩第一层换成一句说明。
只用假模型（“看版面：路径 [页码]”）和假沙箱。"""

from __future__ import annotations

import io

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from PIL import Image

from app import costs
from app.api import main as api_main
from app.api.research_runner import ResearchRunner
from app.graph.research import history
from app.graph.research.compaction import compact, turn_order
from app.graph.research.state import Compaction
from app.research_llm import FakeResearchPlanner, _fake_pdf
from app.tools.pages import (
    GRID_LONG_PX,
    MAX_VIEW_PAGES,
    SINGLE_LONG_PX,
    TEMP_PDF,
    PagesProblem,
    clean_workspace_path,
    format_pages,
    render_pages_png,
)
from tests.auth_helpers import USER, bearer, guest_token
from tests.research_helpers import events, last, new, say, wait_until
from tests.test_files import make_pptx


# ---- 路径与按页画图 ----


def test_clean_workspace_path():
    assert clean_workspace_path("preview.pdf") == "preview.pdf"
    assert clean_workspace_path(" /workspace/outputs/汇报.pptx ") == "outputs/汇报.pptx"
    assert clean_workspace_path("./uploads/slides.pptx") == "uploads/slides.pptx"
    for bad in ("", "   ", "/", "/etc/passwd", "../secret.pdf", "outputs/../../a.pdf", "."):
        assert clean_workspace_path(bad) is None, bad


def test_format_pages():
    assert format_pages([]) == ""
    assert format_pages([3]) == "3"
    assert format_pages([1, 2, 3, 5, 7, 8]) == "1-3, 5, 7-8"


def test_render_pages_png_single_and_contact_sheet():
    pdf = _fake_pdf(10)

    # 默认取前 MAX_VIEW_PAGES 页，排成两列缩略拼图，标出后面还有没画的
    png, picked, total, cut = render_pages_png(pdf)
    assert (picked, total, cut) == (list(range(1, MAX_VIEW_PAGES + 1)), 10, True)
    with Image.open(io.BytesIO(png)) as im:
        assert im.format == "PNG" and im.width > GRID_LONG_PX * 2

    # 单页按更高的长边像素画，看清小字
    png_one, picked_one, total_one, cut_one = render_pages_png(pdf, "3")
    assert (picked_one, total_one, cut_one) == ([3], 10, False)
    with Image.open(io.BytesIO(png_one)) as im:
        assert im.width >= SINGLE_LONG_PX

    # 跳页与区间组合
    _, picked_mix, _, cut_mix = render_pages_png(pdf, "2, 5-6, 10")
    assert (picked_mix, cut_mix) == ([2, 5, 6, 10], False)

    # 坏页码、越界、坏文件各自报清原因
    with pytest.raises(PagesProblem) as e1:
        render_pages_png(pdf, "abc")
    assert e1.value.code == "bad_pages"
    with pytest.raises(PagesProblem) as e2:
        render_pages_png(pdf, "11-12")
    assert e2.value.code == "out_of_range"
    with pytest.raises(PagesProblem) as e3:
        render_pages_png(b"not a pdf")
    assert e3.value.code == "bad_file"


# ---- 经接口走完整条链路 ----


@pytest.fixture
def planner():
    return FakeResearchPlanner()


@pytest.fixture
def client(planner):
    api_main.set_research_runner(ResearchRunner(planner=planner))
    return TestClient(api_main.app, headers=USER)


def _steps(turn: dict) -> list[dict]:
    return [i for i in turn["items"] if i["type"] == "step" and i["kind"] == "pages"]


def _reply(turn: dict) -> str:
    return next(i["text"] for i in reversed(turn["items"]) if i["type"] == "text")


def test_work_task_inspects_pdf_pages_without_extra_container(planner, client):
    st = new(client, "跑命令：pdf preview.pdf 10", work=True)
    tid = st["thread_id"]
    runs_before = len(planner.sandbox.runs)

    evs = events(say(client, tid, "看版面：preview.pdf"))
    v = last(evs, "state")
    turn = v["turns"][-1]
    assert len(planner.sandbox.runs) == runs_before  # 直接取 .pdf，没有再起一次沙箱容器
    assert "Visual inspection of preview.pdf (pages 1-8 of 10)" in _reply(turn)
    assert "only the first 8 requested pages were shown" in _reply(turn)
    assert "（看图）image/png：" in _reply(turn)
    (step,) = _steps(turn)
    assert (step["text"], step["parts"], step["ok"], step["message"]) == ("preview.pdf", "1-8", True, "")
    live = [d["step"] for e, d in evs if e == "step" and d["step"]["kind"] == "pages"]
    assert [(s["pending"], s["text"]) for s in live] == [(True, "preview.pdf"), (False, "preview.pdf")]
    assert costs.tool_price(history.PAGES_TOOL) == 0.005

    # 接着看剩下的第 9-10 页；换成看得见图的模型（deepseek-flash）也照样有 view_pages
    rest = last(events(say(client, tid, "看版面：preview.pdf 9-10")), "state")["turns"][-1]
    assert "pages 9-10 of 10" in _reply(rest) and _steps(rest)[0]["parts"] == "9-10"

    flash = new(client, "跑命令：pdf check.pdf 2", work=True, model="deepseek-flash")
    flash_seen = last(events(say(client, flash["thread_id"], "看版面：check.pdf")), "state")["turns"][-1]
    assert "pages 1-2 of 2" in _reply(flash_seen) and _steps(flash_seen)[0]["ok"]


def test_pptx_is_converted_to_scratch_pdf_and_cleaned_up(planner, client):
    deck = make_pptx([("封面", "季度复盘", ""), ("核心结论", "大单带动增长", ""), ("下一步", "排期与负责人", "")])
    up = client.post("/api/files", files={"file": ("季度汇报.pptx", deck, "application/octet-stream")}).json()
    wait_until(lambda: client.get(f"/api/files/{up['id']}").json()["status"] == "ready")

    # 第一轮还没跑过命令，直接检查上传的 PPT：自动同步进 uploads/、用 convert-doc 转临时 PDF、看完删掉临时文件且不进 outputs/
    st = last(events(client.post("/api/research/threads",
                                 json={"text": "看版面：uploads/季度汇报.pptx", "work": True, "files": [up["id"]]})), "state")
    tid, turn = st["thread_id"], st["turns"][-1]
    assert "pages 1-3 of 3" in _reply(turn)
    (step,) = _steps(turn)
    assert (step["text"], step["parts"], step["ok"]) == ("季度汇报.pptx", "1-3", True)
    ws_files = planner.sandbox.workspaces[tid]
    assert TEMP_PDF not in ws_files and not any(p.startswith("outputs/") for p in ws_files)


def test_errors_and_access_gating(planner, client):
    # 普通对话和游客都没有 view_pages
    assert _reply(new(client, "看版面：preview.pdf")["turns"][-1]) == "没有检查版面的工具。"
    guest = TestClient(api_main.app, headers=bearer(guest_token()))
    assert _reply(new(guest, "看版面：preview.pdf", work=True)["turns"][-1]) == "没有检查版面的工具。"

    # 文件不在、格式不支持、看图服务故障：给模型说清原因，页面标对应的中文，不崩
    st = new(client, "看版面：missing.pdf", work=True)
    tid = st["thread_id"]
    (s1,) = _steps(st["turns"][-1])
    assert not s1["ok"] and s1["message"] == "没找到这个文件"

    bad_ext = last(events(say(client, tid, "看版面：notes.txt")), "state")["turns"][-1]
    assert not _steps(bad_ext)[0]["ok"] and _steps(bad_ext)[0]["message"] == "只能检查 PDF 或 PPT 文件"

    say(client, tid, "跑命令：pdf ok.pdf 2")
    planner.fail_view = True
    failed = last(events(say(client, tid, "看版面：ok.pdf")), "state")["turns"][-1]
    assert not _steps(failed)[0]["ok"] and _steps(failed)[0]["message"] == "看图服务暂时不可用"


def test_compaction_clears_earlier_page_inspection():
    msgs = [
        HumanMessage("第一问", id="u1"),
        AIMessage("", id="a-c1", tool_calls=[{"name": history.PAGES_TOOL, "args": {"path": "preview.pdf"}, "id": "c1"}]),
        ToolMessage("Visual inspection of preview.pdf (pages 1-8 of 8):\n\nAll slides clean.",
                    artifact={"name": "preview.pdf", "pages": "1-8", "total": 8}, tool_call_id="c1", name=history.PAGES_TOOL, id="r-c1"),
        AIMessage("改好了", id="a1"),
        HumanMessage("第二问", id="u2"),
    ]
    sent = {m.id: m for m in compact(msgs, Compaction(cleared_through="u1"), turn_order(msgs))}
    assert sent["r-c1"].content.startswith("[Removed to save space]") and "Call view_pages again" in sent["r-c1"].content
