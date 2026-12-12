"""看沙箱里排出来的页面（view_pages）：把 PDF（或 PPT 经沙箱 convert-doc 排出的 PDF）按页画成图，交给看图模型检查版面。

python-pptx 只管把形状写进文件、不会自动排版，文字压住图表、框伸出页面、字号太挤或中文变方框，只抽文字看不出来，必须排成页面看一眼。
- 只在能跑命令的工作任务里给（见 agent.can_run，和 run_command 一样）；主 agent 是不是看得见图的模型都给——沙箱里的 .pptx / .pdf
  不在消息的图片附件里，统一由 [roles] 的 vision（Flash，开思考，先走免费额度）看完回答，不把几百 KB 的页面截图塞进检查点和每轮上下文。
- 给的是 .pdf（比如模型跑命令时顺手 `convert-doc outputs/汇报.pptx preview.pdf`）就直接从沙箱取字节，不另起容器、不占沙箱每日次数；
  给的是 .pptx 就先在工作区里跑一次 `convert-doc` 转成临时 PDF，取回来马上删掉临时文件，不碰 outputs/。
- 单页按高清长边（1280 px）画；多页（一次最多 MAX_VIEW_PAGES 页）排成两列带细边框和页码眉标的缩略拼图，哪一页越界、压字一眼能对上页号。
  每画完一页立刻关掉 pypdfium2 的句柄，峰值内存十几 MB，在 512 MB 容器里安全。
- 按次计价（models.toml 的 [tools].view_pages，和 view_image 同价），没看成（status=error）不收钱。
"""

from __future__ import annotations

import asyncio
import base64
import io
import logging
import shlex
from pathlib import PurePosixPath

from langchain.tools import ToolRuntime
from langchain_core.messages import ToolMessage
from langchain_core.tools import tool
from PIL import Image, ImageDraw
from pydantic import BaseModel, Field

from app.graph.research import prompts
from app.graph.research.history import PAGES_TOOL
from app.tools.files import _wanted
from app.tools.gateway import SANDBOX_MAX_UPLOAD_BYTES, GatewayClient, GatewayLimitError, SandboxError
from app.tools.run_command import (
    BUSY,
    MAX_TIMEOUT_S,
    RESET,
    WORKSPACE,
    _stop_later,
    restore_outputs,
    sync_documents,
    sync_uploads,
)

log = logging.getLogger(__name__)

MAX_VIEW_PAGES = 8  # 一次最多拼几页：多了字太小看不清，分两次看（1-8、9-16）
SINGLE_LONG_PX = 1280  # 只看一页时的长边像素
GRID_LONG_PX = 760  # 多页拼图时每页的长边像素
GRID_COLS = 2
PAD = 18
LABEL_H = 24
TEMP_PDF = ".lingdraft_view_pages.pdf"
SUPPORTED_EXTS = (".pdf", ".pptx")
MAT_RGB = (223, 227, 234)
BORDER_RGB = (100, 116, 139)
INK_RGB = (30, 41, 59)


class ViewPagesArgs(BaseModel):
    path: str = Field(description=prompts.render("tools.view_pages.path"))
    pages: str | None = Field(default=None, description=prompts.render("tools.view_pages.pages", max_pages=MAX_VIEW_PAGES))
    question: str | None = Field(default=None, description=prompts.render("tools.view_pages.question"))


class PagesProblem(Exception):
    """可预期的失败：code 给页面的简短提示，key 和 kw 渲染给模型看的英文说明。"""

    def __init__(self, code: str, key: str | None = None, **kw) -> None:
        super().__init__(code)
        self.code = code
        self.key = key or code
        self.kw = kw


def clean_workspace_path(raw: str) -> str | None:
    """整理成沙箱工作区下的相对路径；越界、空的、根目录返回 None。"""
    s = raw.strip().replace("\\", "/")
    if s.startswith("/workspace/"):
        s = s.removeprefix("/workspace/")
    while s.startswith("./"):
        s = s[2:]
    if not s or s.startswith("/"):
        return None
    p = PurePosixPath(s)
    if not p.parts or any(part in ("", ".", "..") for part in p.parts):
        return None
    return p.as_posix()


def format_pages(nums: list[int]) -> str:
    """[1, 2, 3, 5, 7, 8] → '1-3, 5, 7-8'。"""
    if not nums:
        return ""
    spans: list[str] = []
    start = prev = nums[0]
    for n in nums[1:]:
        if n == prev + 1:
            prev = n
        else:
            spans.append(f"{start}" if start == prev else f"{start}-{prev}")
            start = prev = n
    spans.append(f"{start}" if start == prev else f"{start}-{prev}")
    return ", ".join(spans)


def pick_pages(spec: str | None, total: int, limit: int = MAX_VIEW_PAGES) -> tuple[list[int], bool]:
    """挑出这次要画的页号（1 起），返回（页号列表，是不是因为超过上限截掉了后面的）。"""
    if not spec or not spec.strip():
        return list(range(1, min(total, limit) + 1)), total > limit
    wanted = _wanted(spec, total)
    if wanted is None:
        raise PagesProblem("bad_pages")
    if not wanted:
        raise PagesProblem("out_of_range", total=total)
    return wanted[:limit], len(wanted) > limit


def render_pages_png(pdf_bytes: bytes, pages_spec: str | None = None) -> tuple[bytes, list[int], int, bool]:
    """把 PDF 指定的几页画成一张 PNG（单页高清，多页两列带页码和页框）。返回 (png_bytes, 画了哪几页, 总页数, 是否截断)。"""
    import pypdfium2 as pdfium

    try:
        pdf = pdfium.PdfDocument(pdf_bytes)
    except Exception as e:  # noqa: BLE001
        raise PagesProblem("bad_file") from e
    tiles: list[tuple[int, Image.Image]] = []
    try:
        total = len(pdf)
        if total <= 0:
            raise PagesProblem("bad_file")
        picked, cut = pick_pages(pages_spec, total)
        target = SINGLE_LONG_PX if len(picked) == 1 else GRID_LONG_PX
        for p in picked:
            page = pdf[p - 1]
            bmp = None
            try:
                w, h = page.get_size()
                scale = min(4.0, max(0.2, target / max(w, h, 1.0)))
                bmp = page.render(scale=scale)
                tiles.append((p, bmp.to_pil().convert("RGB")))
            finally:
                if bmp is not None:
                    bmp.close()
                page.close()
    finally:
        pdf.close()

    try:
        cols = 1 if len(tiles) == 1 else GRID_COLS
        rows = (len(tiles) + cols - 1) // cols
        cell_w = max(im.width for _, im in tiles)
        cell_h = max(im.height for _, im in tiles)
        sheet_w = PAD + cols * (cell_w + PAD)
        sheet_h = PAD + rows * (LABEL_H + cell_h + PAD)
        sheet = Image.new("RGB", (sheet_w, sheet_h), MAT_RGB)
        try:
            draw = ImageDraw.Draw(sheet)
            for idx, (p, im) in enumerate(tiles):
                r, c = divmod(idx, cols)
                x = PAD + c * (cell_w + PAD) + (cell_w - im.width) // 2
                y = PAD + r * (LABEL_H + cell_h + PAD)
                draw.text((x, y + 4), f"Page {p} / {total}", fill=INK_RGB)
                top = y + LABEL_H
                sheet.paste(im, (x, top))
                draw.rectangle([x - 1, top - 1, x + im.width, top + im.height], outline=BORDER_RGB, width=1)
            buf = io.BytesIO()
            sheet.save(buf, format="PNG")
            return buf.getvalue(), [p for p, _ in tiles], total, cut
        finally:
            sheet.close()
    finally:
        for _, im in tiles:
            im.close()


def _fail(runtime: ToolRuntime, code: str, key: str | None = None, **kw) -> ToolMessage:
    return ToolMessage(
        content=prompts.render(f"tools.view_pages.{key or code}", max_pages=MAX_VIEW_PAGES, **kw),
        name=PAGES_TOOL,
        tool_call_id=runtime.tool_call_id or "",
        status="error",
        artifact={"failure": code},
    )


async def _fetch_pdf(sandbox, files, workspace: str, messages: list, path: str) -> bytes:
    gateway: GatewayClient = sandbox.gateway
    found = await gateway.sandbox_files(workspace)
    have = found or {}
    if found is None or (path.startswith("uploads/") and path not in have):
        await restore_outputs(sandbox, files, workspace, have, gone=found is None)
        await sync_uploads(gateway, files, workspace, messages, have)
        await sync_documents(sandbox, files, workspace, messages, have)
        have = (await gateway.sandbox_files(workspace)) or {}
    if path not in have:
        raise PagesProblem("not_found", path=path)
    if have[path] > SANDBOX_MAX_UPLOAD_BYTES:
        raise PagesProblem("too_big", path=path, max_mb=SANDBOX_MAX_UPLOAD_BYTES // (1024 * 1024))
    if path.lower().endswith(".pdf"):
        return await gateway.sandbox_get(workspace, path)

    # .pptx：在工作区里转一份临时 PDF，取完就删，不进 outputs/
    cmd = f"convert-doc {shlex.quote(path)} {TEMP_PDF}"
    try:
        try:
            run = await gateway.sandbox_run(workspace, cmd, MAX_TIMEOUT_S)
        except asyncio.CancelledError:
            _stop_later(gateway, workspace)
            raise
        if run.get("killed") == "timeout":
            raise PagesProblem("timeout", path=path)
        if run.get("killed") or run.get("exit_code") != 0:
            raise PagesProblem("convert_failed", path=path)
        return await gateway.sandbox_get(workspace, TEMP_PDF)
    finally:
        try:
            await gateway.sandbox_remove(workspace, TEMP_PDF)
        except Exception:  # noqa: BLE001  清不掉不影响这次检查
            pass


def make_view_pages_tool(planner):
    from app.graph.research.agent import can_run

    @tool(PAGES_TOOL, description=prompts.render("tools.view_pages.description", max_pages=MAX_VIEW_PAGES), args_schema=ViewPagesArgs)
    async def view_pages(runtime: ToolRuntime, path: str, pages: str | None = None, question: str | None = None) -> ToolMessage:
        ctx = runtime.context
        sandbox, files = getattr(ctx, "sandbox", None), getattr(ctx, "files", None)
        workspace = getattr(ctx, "thread_id", None) or ((runtime.config or {}).get("configurable") or {}).get("thread_id") or ""
        if not can_run(runtime.state, runtime) or sandbox is None or files is None or not WORKSPACE.fullmatch(workspace):
            return _fail(runtime, "unavailable")
        clean = clean_workspace_path(path)
        if not clean or not clean.lower().endswith(SUPPORTED_EXTS):
            return _fail(runtime, "unsupported", path=path.strip() or "(empty)")

        messages = runtime.state.get("messages", [])
        gateway: GatewayClient = sandbox.gateway
        try:
            async with sandbox.lock(workspace):
                pdf_bytes = await _fetch_pdf(sandbox, files, workspace, messages, clean)
            png_bytes, picked, total, cut = await asyncio.to_thread(render_pages_png, pdf_bytes, pages)
        except PagesProblem as e:
            return _fail(runtime, e.code, e.key, **e.kw)
        except GatewayLimitError:
            return _fail(runtime, "limit")
        except SandboxError as e:
            if e.kind in RESET:
                log.warning("看页面时沙箱工作区%s，删掉重来：%s", "写满了" if e.kind == "workspace_over_quota" else "坏了", workspace)
                await gateway.sandbox_delete(workspace)
                return _fail(runtime, "reset")
            log.warning("看页面时沙箱出错：%s %s", workspace, e)
            return _fail(runtime, "busy" if e.kind in BUSY else "unavailable")

        shown = format_pages(picked)
        ask = (question or "").strip() or prompts.render("tools.view_pages.default_question")
        viewer_q = prompts.render("tools.view_pages.viewer_question", name=PurePosixPath(clean).name, shown=shown, total=total, question=ask)
        uri = f"data:image/png;base64,{base64.b64encode(png_bytes).decode()}"
        try:
            report = await planner.view_image(uri, viewer_q)
        except Exception as e:  # noqa: BLE001  取消是 BaseException，不进这里
            log.warning("看页面：看图模型没看成：%s: %s", type(e).__name__, str(e)[:200])
            return _fail(runtime, "failed")

        text = prompts.render("tools.view_pages.result", path=clean, shown=shown, total=total, cut=cut, max_pages=MAX_VIEW_PAGES, report=report)
        return ToolMessage(
            content=text,
            name=PAGES_TOOL,
            tool_call_id=runtime.tool_call_id or "",
            artifact={"name": PurePosixPath(clean).name, "pages": shown, "total": total},
        )

    view_pages.handle_tool_error = True
    return view_pages
