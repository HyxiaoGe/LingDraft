// 模型写的文件（Artifact，2026-11-08 Sean 定，方案见 docs/工作区和Artifact方案.md）：
// - 正文下面的文件卡片（FileCards）：一份文件在一轮里一张，写成了的是这一轮最后那一版（第 N 版 · 这版改了什么），正在写的跟着出字数，没写成的照实写；
// - 右栏看文件（FilePanel）：桌面和对话分栏（窄的桌面盖在对话上），手机全屏、左上角返回。顶上是标题、版本切换、复制、下载、关闭；
//   文档的下载是个菜单：Markdown、PDF、Word（后两种后端现转，不经过模型，2026-11-12 Sean 定；游客看到的是锁着的，点了去登录）；
//   文档和正文一样渲染（来源角标能点），网页在隔离的 iframe 里预览、能切到源码，代码带行号和高亮；选中一段能引用到输入框，接着说怎么改。
// 边写边出现：用户在桌面上看着这一轮生成时自动打开、跟着出字（见 workspace.jsx 的 onEvent，判断记在那里，不跟着组件切换丢掉）；
// 翻历史、刷新以后不自动打开。只能看：不能直接改、不能恢复旧版、不做对比（2026-11-08 Sean 定第一批先不做）
import { memo, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { exportThreadFile, threadFileText } from "./api.js";
import { CodeBlock } from "./code-block.jsx";
import { IconBack, IconCheck, IconChevron, IconClose, IconCopy, IconDownload, IconLock, IconQuote, IconWarn, Spinner } from "./icons.jsx";
import { useLayer } from "./layers.js";
import { Markdown } from "./markdown.jsx";
import { NavContext } from "./nav.jsx";
import { previewDoc } from "./preview.js";
import { CITE, citeNumbers, copyText, itemKey, num, sourceLine, tidyTyping } from "./research.js";
import { Sheet } from "./sheet.jsx";
import { AnswerSources, Mark } from "./sources.jsx";
import styles from "./artifact.module.css";

const ext = (name) => (/\.([A-Za-z0-9]{1,8})$/.exec(name || "")?.[1] || "").toLowerCase();
// 角标上的字：文档 MD、网页 HTML，代码写扩展名（最多 4 个字母）
const badgeText = (type, name) => (type === "markdown" ? "MD" : type === "html" ? "HTML" : (ext(name) || "code").slice(0, 4).toUpperCase());
export function Badge({ type, name, busy }) {
  if (busy) return <span className={styles.badge} data-kind="busy" aria-hidden="true"><Spinner size={14} /></span>;
  return <span className={styles.badge} data-kind={type || "markdown"} aria-hidden="true">{badgeText(type, name)}</span>;
}

const isWrite = (i) => i.type === "step" && i.kind === "write";

// 这段对话里写成了的各版：第一版的编号 → 各版（按第几版从小到大）。重新回答时旧回答的那几步不算（live.hidden，后端已经删了）。
// 一轮里一份文件只出一版：同一轮里又改了的，后写的顶替先写的、版本号一样（先写的那版后端已经删了，见 app/tools/write_file.py），按版本号留后面那个
export function fileVersions(st, live) {
  const out = new Map();
  const add = (it) => {
    if (!isWrite(it) || !it.file || live?.hidden?.has(itemKey(it))) return;
    if (!out.has(it.file.series)) out.set(it.file.series, new Map());
    out.get(it.file.series).set(it.file.version, it.file);
  };
  for (const t of st?.turns || []) t.items.forEach(add);
  live?.items?.forEach(add);
  return new Map([...out].map(([series, byVersion]) => [series, [...byVersion.values()].sort((a, b) => a.version - b.version)]));
}

// 写文件的那一步（按调用 id）：实时收到的比存下来的新
function findStep(st, live, id) {
  const hit = (items) => items?.find((i) => isWrite(i) && i.id === id);
  const l = hit(live?.items);
  if (l) return l;
  for (const t of st?.turns || []) {
    const s = hit(t.items);
    if (s) return s;
  }
  return null;
}

// 一份文件的标题、类型：写成的那版有；还没写成的，改文件的按改的那份（最新一版），新建的按收到的参数
const latestOf = (versions, series) => (series && versions.get(series)?.at(-1)) || null;

// 这一轮的卡片：每份文件一张，按第一次出现的先后。key 是那份文件（第一版的编号）；新建的还没写成时用调用 id。
// 一份文件这一轮写成了的，后面没写成的那次不盖住它（卡片还是写成的那一版）；还在写的盖住（看得到在改）
export function turnCards(items, drafts, versions) {
  const cards = new Map();
  const put = (key, card) => {
    const prev = cards.get(key);
    if (prev?.file && !card.file && !card.busy) return;
    cards.set(key, { ...card, file: card.file || (card.busy ? prev?.file : null) });
  };
  for (const s of items) {
    if (!isWrite(s)) continue;
    const key = s.file?.series || s.target || s.id;
    const base = latestOf(versions, s.target);
    put(key, { key, call: s.id, step: s, file: s.file || null, busy: !!s.pending, edit: s.edit,
      title: s.file?.title || s.text || base?.title || "", type: s.file?.type || base?.type || "", name: s.file?.name || base?.name || "" });
  }
  for (const d of Object.values(drafts || {})) {
    if (items.some((i) => isWrite(i) && i.id === d.id)) continue; // 已经有那一步了：以它为准
    const key = d.file_id || d.id;
    const base = latestOf(versions, d.file_id);
    put(key, { key, call: d.id, draft: d, busy: true, edit: d.name === "edit_file",
      title: d.title || base?.title || "", type: d.type || base?.type || "", name: base?.name || "" });
  }
  return [...cards.values()];
}

// 正文下面的文件卡片。open(目标)：在右栏打开；current：右栏正开着的（那张标出来）；wide：右栏文件列表里的（铺满那一栏）
export function FileCards({ cards, running, open, current, wide = false }) {
  if (!cards.length) return null;
  return <div className={styles.cards + (wide ? " " + styles.wide : "")}>{cards.map((c) => <Card key={c.key} c={c} running={running} open={open} current={current} />)}</div>;
}

function Card({ c, running, open, current }) {
  const busy = running && c.busy;
  const failed = !c.file && !c.busy && c.step && !c.step.ok;
  const title = c.title || (c.edit ? "文件" : "新文件");
  let sub;
  if (c.file) sub = `第 ${c.file.version} 版${c.file.note ? ` · ${c.file.note}` : ""}`;
  else if (busy && c.draft) sub = c.edit ? (c.draft.text ? `正在重写 · ${num(c.draft.text.length)} 字` : "正在修改…") : `正在写${c.draft.text ? ` · ${num(c.draft.text.length)} 字` : "…"}`;
  else if (busy) sub = "正在保存…";
  else if (c.busy) sub = "没有完成";
  else sub = c.step?.message || "没写成";
  // 点开：写成的看那一版；还在写的看正在写的；没写成的改文件看那份文件现在的样子，新建的没东西可看
  const target = c.file ? { series: c.file.series, id: c.file.id } : busy ? { call: c.call } : c.edit && c.step?.target ? { series: c.step.target } : null;
  const on = !!current && !!target && (current.call ? current.call === c.call : c.file ? current.id === c.file.id || (!current.id && current.series === c.file.series) : current.series === target.series);
  const body = (
    <>
      <Badge type={c.type} name={c.name} busy={busy} />
      <span className={styles.cardText}>
        <span className={styles.cardTitle}>{title}</span>
        <span className={styles.cardSub + (failed ? " " + styles.bad : "")}>{failed && <IconWarn size={12} />}{sub}</span>
      </span>
    </>
  );
  return (
    <div className={styles.card + (on ? " " + styles.on : "") + (failed ? " " + styles.failed : "")} title={title}>
      {target ? <button className={styles.cardInner} aria-label={`打开 ${title}`} aria-pressed={on} onClick={() => open(target)}>{body}</button>
        : <div className={styles.cardInner}>{body}</div>}
    </div>
  );
}

// 一版的全文：从后端取，各版内容不会变，取过的记着（这次打开的页面里）
const texts = new Map();
function useFileText(tid, id) {
  const [, bump] = useState(0);
  const [error, setError] = useState(null);
  const [tries, setTries] = useState(0);
  useEffect(() => {
    setError(null);
    if (!tid || !id || texts.has(id)) return undefined;
    const ctl = new AbortController();
    threadFileText(tid, id, ctl.signal).then((t) => { texts.set(id, t); bump((n) => n + 1); })
      .catch((e) => { if (!ctl.signal.aborted) setError(e.status === 404 ? "gone" : "failed"); });
    return () => ctl.abort();
  }, [tid, id, tries]);
  return { text: id ? texts.get(id) ?? null : null, error, retry: () => setTries((n) => n + 1) };
}

// 右栏要显示什么：target 是 {call}（正在写的、刚写完的那次调用）或 {series, id}（某份文件的某一版，没给 id 是最新一版）
function resolve(target, st, live, versions) {
  const step = target.call ? findStep(st, live, target.call) : null;
  const draft = target.call ? live?.drafts?.[target.call] || null : null;
  const series = target.series || step?.file?.series || step?.target || draft?.file_id || null;
  const list = (series && versions.get(series)) || [];
  // 写成了：这一轮后面又改了的，看顶替它的那版（同一版本号）
  if (step?.file) return { mode: "file", file: list.find((f) => f.id === step.file.id) || list.find((f) => f.version === step.file.version) || step.file, list, series };
  // 没写成（收到的草稿一轮结束才清，不能再当在写），或者这一轮已经结束、那一步还挂着（停下了、断了）
  if (step && (!step.pending || !live)) return { mode: "failed", step, base: list.at(-1) || null, list, series };
  if (target.call && (draft || step)) return { mode: "draft", draft, step, base: list.at(-1) || null, list, series };
  if (target.call) return { mode: "gone", list, series };
  const file = target.id ? list.find((f) => f.id === target.id) : list.at(-1);
  return file ? { mode: "file", file, list, series } : { mode: "gone", list, series };
}

// 下载、复制的文字：文档里的来源 id 换成编号，文末附“参考来源”（和导出对话一样写成 Markdown 链接）；网页、代码原样
export function fileExport(file, text, sources) {
  if (file.type !== "markdown") return text;
  const nums = citeNumbers([text], sources);
  const body = text.replace(CITE, (_, sid) => (nums[sid] ? `[${nums[sid]}]` : "")).trimEnd();
  const used = Object.entries(nums).map(([sid, n]) => `${n}. ${sourceLine(sources[sid], true)}`);
  return used.length ? `${body}\n\n## 参考来源\n\n${used.join("\n")}\n` : `${body}\n`;
}

const MIME = { markdown: "text/markdown", html: "text/html" };
function save(file, text) {
  const url = URL.createObjectURL(new Blob([text], { type: `${MIME[file.type] || "text/plain"};charset=utf-8` }));
  const a = Object.assign(document.createElement("a"), { href: url, download: file.name });
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

// 选中的一段引用到输入框：“《标题》里的这段：”下面一段引用，空一行接着写怎么改。太长的只引开头（模型凭开头找得到是哪段）
const QUOTE_MAX = 1500;
export function quoteText(title, text) {
  const cut = text.length > QUOTE_MAX ? `${text.slice(0, QUOTE_MAX)}…` : text;
  const lines = cut.split("\n").map((l) => l.trimEnd());
  while (lines.length && !lines.at(-1)) lines.pop();
  return `《${title}》里的这段：\n${lines.map((l) => (l ? `> ${l}` : ">")).join("\n")}\n\n`;
}

// 右栏里选中的字（只认正文区里的，网页预览在 iframe 里选不到）：{text, top, left}，位置是相对正文区内容的
export function useSelected(ref, enabled) {
  const [sel, setSel] = useState(null);
  useEffect(() => {
    setSel(null);
    if (!enabled) return undefined;
    const on = () => {
      const s = getSelection();
      const el = ref.current;
      if (!el || !s || s.isCollapsed || !s.rangeCount) return setSel(null);
      const r = s.getRangeAt(0);
      if (!el.contains(r.commonAncestorContainer)) return setSel(null);
      const text = s.toString().trim();
      if (!text) return setSel(null);
      const box = r.getBoundingClientRect();
      const host = el.getBoundingClientRect();
      setSel({ text, top: box.bottom - host.top + el.scrollTop + 8, left: Math.max(8, Math.min(box.left - host.left, host.width - 96)) });
    };
    document.addEventListener("selectionchange", on);
    return () => document.removeEventListener("selectionchange", on);
  }, [ref, enabled]);
  return sel;
}

const TYPE_LABEL = { markdown: "文档", html: "网页", code: "代码" };

// 右栏的外框和顶上一条（模型写的文件、用户发的文件、文件列表都用）：左边返回（手机上总有，回对话；从文件列表点开的回列表，桌面上也有），
// 角标、标题和第二行（facts），右边是各自的按钮（acts）和关闭（桌面）。focus：用户点开的每次加一，光标挪到标题上，键盘、读屏接着从这里读
export function PanelShell({ label, title, badge, facts, acts, onBack, onClose, focus, children }) {
  const mobile = !!useContext(NavContext)?.mobile;
  const titleRef = useRef(null);
  useEffect(() => { if (focus) titleRef.current?.focus({ preventScroll: true }); }, [focus]);
  // Esc：桌面上收起右栏；手机全屏时（外接键盘）退一步。右栏算一层（见 layers.js）：开着时 Esc 先收它，收了再按才停止回答
  useLayer(true, mobile ? onBack || onClose : onClose);
  return (
    <aside className={styles.panel} aria-label={label} data-mobile={mobile || undefined}>
      <header className={styles.head}>
        {(mobile || onBack) && (
          <button className="ws-icon-btn" aria-label={onBack ? "返回文件列表" : "返回对话"} title={onBack ? "返回文件列表" : undefined} onClick={onBack || onClose}>
            <IconBack size={mobile ? 20 : 18} />
          </button>
        )}
        {badge}
        <div className={styles.headText}>
          <h2 ref={titleRef} tabIndex={-1} className={styles.title} title={title}>{title}</h2>
          {facts && <div className={styles.facts}>{facts}</div>}
        </div>
        <div className={styles.acts}>
          {acts}
          {!mobile && <button className="ws-icon-btn" aria-label="关闭" title="关闭" onClick={onClose}><IconClose size={17} /></button>}
        </div>
      </header>
      {children}
    </aside>
  );
}

// 复制按钮：点了两秒内说复制成了没有。text 为空（还没写完、没取到）时点不了
export function CopyAll({ text, reset }) {
  const [copied, setCopied] = useState(null);
  useEffect(() => setCopied(null), [reset]);
  const copy = async () => {
    try {
      await copyText(text);
      setCopied("ok");
    } catch {
      setCopied("fail");
    }
    setTimeout(() => setCopied(null), 2000);
  };
  const label = copied === "ok" ? "已复制" : copied === "fail" ? "没复制成" : "复制全文";
  return (
    <button className="ws-icon-btn" aria-label={label} title={label} disabled={!text} onClick={copy}>
      {copied === "ok" ? <IconCheck size={17} /> : <IconCopy size={17} />}
    </button>
  );
}

// 选中一段后的“引用到输入框”：桌面上在选区下面，手机上是底部一条（引用完收起右栏，接着在输入框里写）
export function QuoteButton({ sel, title, onDone }) {
  const mobile = !!useContext(NavContext)?.mobile;
  if (!sel) return null;
  const quote = () => {
    dispatchEvent(new CustomEvent("ws-quote", { detail: quoteText(title, sel.text) }));
    getSelection()?.removeAllRanges();
    if (mobile) onDone();
  };
  return (
    <button className={styles.quote + (mobile ? " " + styles.quoteBar : "")} style={mobile ? undefined : { top: sel.top, left: sel.left }}
      onPointerDown={(e) => e.preventDefault()} onClick={quote}>
      <IconQuote size={14} />引用到输入框
    </button>
  );
}

// 换一版：顶上第二行一个按钮（第几版 · 这版改了什么），点开列出各版（新的在上），当前那版打勾。
// 桌面是按钮下面的小浮层（上下键走、回车选、Esc 收起回到按钮）；手机是底部弹层，一行够高
// brief：只写第几版，不带这版改了什么（旁边要放别的话时）
function VersionPick({ list, current, onPick, brief }) {
  const mobile = !!useContext(NavContext)?.mobile;
  const [open, setOpen] = useState(false);
  const btn = useRef(null);
  const newest = list.at(-1);
  const label = `第 ${current.version} 版${current.id === newest.id ? "（最新）" : ""}`;
  const close = (refocus) => {
    setOpen(false);
    if (refocus) btn.current?.focus({ preventScroll: true });
  };
  const pick = (f) => {
    close(!mobile); // 手机上弹层收起时自己把焦点还给按钮
    if (f.id !== current.id) onPick(f);
  };
  const rows = (
    <div className={styles.verList} role="menu" aria-label="看哪一版" onKeyDown={arrows}>
      {[...list].reverse().map((f) => (
        <button key={f.id} role="menuitemradio" aria-checked={f.id === current.id} className={styles.verRow} onClick={() => pick(f)}>
          <span className={styles.verMain}>
            <span className={styles.verName}>第 {f.version} 版{f.id === newest.id && <span className={styles.newest}>最新</span>}</span>
            {f.note && <small className={styles.verNote}>{f.note}</small>}
          </span>
          {f.id === current.id && <IconCheck size={15} />}
        </button>
      ))}
    </div>
  );
  return (
    <>
      <button ref={btn} className={styles.verBtn + (brief ? " " + styles.brief : "")} aria-haspopup={mobile ? "dialog" : "menu"} aria-expanded={open} title={current.note || undefined}
        onClick={() => setOpen(!open)}>
        <span className={styles.verText}>{label}{current.note && !brief ? ` · ${current.note}` : ""}</span>
        <IconChevron size={13} />
      </button>
      {open && (mobile
        ? createPortal(<Sheet title="看哪一版" onClose={() => close(false)}>{rows}</Sheet>, document.querySelector(".ws") || document.body)
        : <Popover anchor={btn} onClose={close}>{rows}</Popover>)}
    </>
  );
}

// 下载成什么：文档能存成 Markdown（页面自己拼，和复制的一样）、PDF、Word（后端现转，见 api.js 的 exportThreadFile）；
// PPT 能存原件、PDF（排出来的页面，一张一页）。头一种是本来的样子，不用转
const FORMATS = [{ id: "md", name: "Markdown" }, { id: "pdf", name: "PDF" }, { id: "docx", name: "Word" }];
export const SLIDE_FORMATS = [{ id: "pptx", name: "PPT" }, { id: "pdf", name: "PDF" }];
// 没转成时说的话，按后端给的原因（app/api/export.py）；没列的、网络断了的说最后一句。own：这种文件自己的说法（PPT 的见 workspace-files.jsx）
const EXPORT_ERRORS = {
  not_ready: "这一轮答完才能导出",
  not_found: "这一版已经不在了",
  daily_limit: "今天导出的次数用完了，明天再来",
  busy: "现在导出的人多，过一会儿再点",
  too_big: "这份文档太大，没转成",
  failed: "这份文档没转成",
  unavailable: "现在导出不了，过一会儿再点",
  login_required: "登录后才能导出",
};
const exportError = (e, own) => own?.[e?.detail?.code] || EXPORT_ERRORS[e?.detail?.code] || "没导出成，再点一次";

// 存成别的格式：记着是哪个文件（哪一版）在转、哪个没转成，换到别的不跟着显示；转好了浏览器自己存，换没换都存。
// exporting：{id, name}，failed：{id, text}；own：见 exportError
export function useExport(tid, own) {
  const [exporting, setExporting] = useState(null);
  const [failed, setFailed] = useState(null);
  const exportAs = async (file, f) => {
    const mine = { id: file.id, name: f.name };
    setExporting(mine);
    setFailed(null);
    try {
      await exportThreadFile(tid, file, f.id);
    } catch (e) {
      setFailed({ id: mine.id, text: exportError(e, own) });
    }
    setExporting((cur) => (cur === mine ? null : cur));
  };
  return { exporting, failed, exportAs, clear: () => setFailed(null) };
}

// 下载按钮：点开是几种格式（formats，头一种是本来的样子）。桌面是按钮下面的小浮层，手机是底部弹层（和换一版一样）。
// busy：正在做什么（“正在导出 PDF…”，按钮转圈、点不开）；locked：游客，要转的几种锁着，点了去登录（onLogin）；onOpen：点开时（上次没转成的话收掉）
export function SaveMenu({ file, formats = FORMATS, busy, locked, onOpen, onSave, onExport, onLogin }) {
  const mobile = !!useContext(NavContext)?.mobile;
  const [open, setOpen] = useState(false);
  const btn = useRef(null);
  const close = (refocus) => {
    setOpen(false);
    if (refocus) btn.current?.focus({ preventScroll: true });
  };
  const pick = (f) => {
    close(!mobile); // 手机上弹层收起时自己把焦点还给按钮
    if (f.id === formats[0].id) onSave();
    else if (locked) onLogin();
    else onExport(f);
  };
  const rows = (
    <div className={styles.verList} role="menu" aria-label="下载成哪种格式" onKeyDown={arrows}>
      {formats.map((f) => {
        const shut = locked && f.id !== formats[0].id;
        return (
          <button key={f.id} role="menuitem" className={styles.verRow + (shut ? " " + styles.shut : "")} aria-label={shut ? `${f.name}（登录后可用）` : undefined}
            onClick={() => pick(f)}>
            <span className={styles.verMain}><span className={styles.verName}>{f.name}</span></span>
            {shut && <IconLock size={13} />}
          </button>
        );
      })}
    </div>
  );
  const label = busy || `下载 ${file.name}`;
  return (
    <>
      <button ref={btn} className="ws-icon-btn" aria-label={label} title={open ? undefined : label} aria-haspopup={mobile ? "dialog" : "menu"} aria-expanded={open}
        aria-busy={busy ? true : undefined} onClick={() => { if (busy) return; if (!open) onOpen(); setOpen(!open); }}>
        {busy ? <Spinner size={15} /> : <IconDownload size={17} />}
      </button>
      {open && (mobile
        ? createPortal(<Sheet title="下载成哪种格式" onClose={() => close(false)}>{rows}</Sheet>, document.querySelector(".ws") || document.body)
        : <Popover anchor={btn} onClose={close} width={180} end>{rows}</Popover>)}
    </>
  );
}

// 上下键在各行之间走，Home、End 到头尾
function arrows(e) {
  if (!["ArrowDown", "ArrowUp", "Home", "End"].includes(e.key)) return;
  const els = [...e.currentTarget.querySelectorAll("button")];
  const i = els.indexOf(document.activeElement);
  const n = els.length;
  e.preventDefault();
  els[e.key === "Home" ? 0 : e.key === "End" ? n - 1 : (i + (e.key === "ArrowDown" ? 1 : n - 1)) % n]?.focus();
}

// 桌面上的小浮层（换一版、下载成什么）：挂在页面最外层（右栏的头一条 overflow 是藏起来的），按按钮的位置放在它下面，
// 左边和按钮对齐（end：右边对齐）；放不下往里挪，太长里面滚。点别处、窗口变了收起；Esc 收起、光标回到按钮；Tab 走出去也收起
function Popover({ anchor, onClose, width: want = 320, end, children }) {
  const box = useRef(null);
  const closing = useRef(onClose);
  closing.current = onClose;
  const [pos, setPos] = useState(null);
  useLayoutEffect(() => {
    const r = anchor.current.getBoundingClientRect();
    const width = Math.min(want, innerWidth - 16);
    const left = end ? r.right - width : r.left;
    setPos({ top: r.bottom + 6, left: Math.max(8, Math.min(left, innerWidth - width - 8)), width, maxHeight: Math.max(160, Math.min(420, innerHeight - r.bottom - 20)) });
  }, [anchor, want, end]);
  const placed = !!pos;
  useEffect(() => {
    if (placed) (box.current.querySelector('[aria-checked="true"]') || box.current.querySelector("button"))?.focus({ preventScroll: true });
  }, [placed]);
  useEffect(() => {
    const down = (e) => !box.current?.contains(e.target) && !anchor.current?.contains(e.target) && closing.current(false);
    const resize = () => closing.current(false);
    addEventListener("mousedown", down);
    addEventListener("resize", resize);
    return () => {
      removeEventListener("mousedown", down);
      removeEventListener("resize", resize);
    };
  }, [anchor]);
  useLayer(true, () => closing.current(true));
  return createPortal(
    <div ref={box} className={styles.verMenu} style={pos || { visibility: "hidden" }}
      onBlur={(e) => { if (e.relatedTarget && !box.current?.contains(e.relatedTarget) && !anchor.current?.contains(e.relatedTarget)) closing.current(false); }}>
      {children}
    </div>,
    document.querySelector(".ws") || document.body,
  );
}

// 右栏看模型写的文件。target：开着的是什么（见 resolve；back：从文件列表点开的）；onTarget：换一版；onNav：换到别的（回文件列表）；
// onClose：关上。tid、st、live 是这段对话的；focus 见 PanelShell。
// canExport：登录了，文档能存成 PDF / Word；onLogin：游客开登录弹窗（没有就是登录不了，PDF、Word 不列）
export function FilePanel({ tid, st, live, target, onTarget, onNav, onClose, focus, canExport, onLogin }) {
  const mobile = !!useContext(NavContext)?.mobile;
  const versions = fileVersions(st, live);
  const r = resolve(target, st, live, versions);
  const base = r.file || r.base || null;
  const draft = r.draft;
  const shownId = r.mode === "file" ? r.file.id : r.mode === "draft" && draft?.text ? null : base?.id;
  const { text: fetched, error, retry } = useFileText(tid, shownId);
  const streaming = r.mode === "draft" && !!draft?.text; // 新建、整篇重写：内容边收边显示
  // 刚写完、这一版还没取回来：先接着显示刚才写的那些，不闪一下转圈
  const written = target.call && r.mode === "file" ? live?.drafts?.[target.call]?.text : null;
  const type = r.mode === "draft" ? draft?.type || base?.type || "markdown" : base?.type || "markdown";
  const text = useSpaced(streaming ? draft.text : fetched ?? (written || null), streaming && type === "markdown");
  const title = (r.mode === "draft" ? draft?.title : "") || base?.title || r.step?.text || (r.mode === "draft" && draft?.name === "create_file" ? "新文件" : "文件");
  const sources = st?.sources;
  const [view, setView] = useState("preview"); // 网页：预览 / 源码
  const bodyRef = useRef(null);
  const stick = useRef(true); // 正在写：贴着底的跟着往下走，往上翻着看的不动
  const framed = type === "html" && view === "preview" && !streaming; // 网页当页面看（写着的时候看源码）
  const sel = useSelected(bodyRef, !framed && text != null);
  const page = useMemo(() => (framed && text != null ? previewDoc(text, tid) : null), [framed, text, tid]); // 预览用的那份：带上内存里的 localStorage 和对话图片地址（见 preview.js）

  // 换了文件、换了一版：回到顶上；正在写的从底下跟着
  const shownKey = target.call || `${r.series}:${target.id || ""}`;
  useLayoutEffect(() => {
    stick.current = true;
    const el = bodyRef.current;
    if (el) el.scrollTop = streaming ? el.scrollHeight : 0;
    // 只在换了文件、换了一版时跑：写着写着 streaming 变了不重新滚
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [shownKey]);
  useLayoutEffect(() => {
    const el = bodyRef.current;
    if (streaming && stick.current && el) el.scrollTop = el.scrollHeight;
  }, [text, streaming]);

  const done = r.mode === "file" && fetched != null;
  const doneFile = done ? r.file : null;
  const out = useMemo(() => (doneFile ? fileExport(doneFile, fetched, sources) : null), [doneFile, fetched, sources]); // 整篇过一遍正则：对话那边出字时不用每次重算

  // 存成 PDF / Word（见 useExport）
  const { exporting, failed: exportFail, exportAs, clear: clearExportFail } = useExport(tid);
  const failed = done && exportFail?.id === r.file.id && <span className={styles.bad} role="status"><IconWarn size={12} />{exportFail.text}</span>;

  // 顶上第二行：第几版、这版改了什么（几版的能换着看）；正在写的说在写；没导出成的说没成（换一版的按钮留着，只写第几版）
  let facts;
  if (r.mode === "draft") {
    const editing = draft ? draft.name === "edit_file" : r.step?.edit;
    const doing = !draft ? "正在保存…" : editing ? (draft.text ? "正在重写" : `正在修改${draft.change_note ? `：${draft.change_note}` : "…"}`) : "正在写";
    facts = <span className={styles.live}><Spinner size={12} />{doing}{draft?.text ? ` · ${num(draft.text.length)} 字` : ""}</span>;
  } else if (r.mode === "failed") {
    facts = <span className={styles.bad}><IconWarn size={12} />{r.step.pending ? "没有完成" : r.step.message || "没写成"}{r.base ? `，下面是第 ${r.base.version} 版` : ""}</span>;
  } else if (r.mode === "file" && r.list.length > 1) {
    facts = <><VersionPick list={r.list} current={r.file} brief={!!failed} onPick={(f) => onTarget({ series: r.series, id: f.id, back: target.back })} />{failed}</>;
  } else if (failed) {
    facts = failed;
  } else if (r.mode === "file") {
    facts = <span>第 {r.file.version} 版{r.file.note ? ` · ${r.file.note}` : ""}</span>;
  } else {
    facts = <span>{TYPE_LABEL[type]}</span>;
  }

  let body;
  if (r.mode === "gone") body = <p className={styles.note}>这份文件已经不在了（重新回答时那一轮写的会一起删掉）。</p>;
  else if (r.mode === "failed" && !r.base) body = <p className={styles.note}>这次没有写成，可以让模型再写一次。</p>;
  else if (error && !streaming) body = (
    <div className={styles.note}>
      {error === "gone" ? "这一版已经不在了。" : "内容没取到。"}
      {error !== "gone" && <button className="ws-btn sm" onClick={retry}>再试一次</button>}
    </div>
  );
  else if (text == null) body = r.mode === "draft" && !draft?.text && draft?.name !== "edit_file"
    ? <p className={styles.note}>正在写…</p> : <div className={styles.loading} role="status" aria-label="正在打开"><Spinner size={16} /></div>;
  else if (type === "markdown") body = <Doc text={text} sources={sources} done={!streaming} />;
  else if (framed) body = <iframe className={styles.frame} title={`${title}（网页预览）`} sandbox="allow-scripts allow-popups" referrerPolicy="no-referrer" srcDoc={page} />;
  else body = <CodeBlock lang={type === "html" ? "html" : base?.lang || ""} text={text} bare still={streaming} />;

  const pad = type === "markdown" || r.mode === "gone" || (r.mode === "failed" && !r.base) || error || text == null;
  const acts = (
    <>
      {type === "html" && !streaming && text != null && (
        <div className={styles.seg} role="group" aria-label="网页怎么看">
          <button aria-pressed={view === "preview"} onClick={() => setView("preview")}>预览</button>
          <button aria-pressed={view === "source"} onClick={() => setView("source")}>源码</button>
        </div>
      )}
      <CopyAll text={out} reset={shownId} />
      {done && type === "markdown" && (canExport || onLogin) ? (
        <SaveMenu file={r.file} busy={exporting?.id === r.file.id ? `正在导出 ${exporting.name}…` : null} locked={!canExport}
          onOpen={clearExportFail} onSave={() => save(r.file, out)} onExport={(f) => exportAs(r.file, f)} onLogin={onLogin} />
      ) : (
        <button className="ws-icon-btn" aria-label={`下载 ${r.file?.name || ""}`} title={r.file ? `下载 ${r.file.name}` : "写完后可以下载"} disabled={!out}
          onClick={() => save(r.file, out)}><IconDownload size={17} /></button>
      )}
    </>
  );
  return (
    <PanelShell label={`文件：${title}`} title={title} badge={!mobile && <Badge type={type} name={base?.name} />} facts={facts} acts={acts}
      onBack={target.back ? () => onNav({ list: true }) : null} onClose={onClose} focus={focus}>
      <div ref={bodyRef} className={styles.body + (pad ? " " + styles.padded : "") + (framed && text != null ? " " + styles.framed : "")}
        onScroll={(e) => { const el = e.currentTarget; stick.current = el.scrollHeight - el.scrollTop - el.clientHeight < 60; }}>
        {body}
        <QuoteButton sel={sel} title={title} onDone={onClose} />
      </div>
    </PanelShell>
  );
}

// 正在写的文档显示到哪。每显示一次都要把整篇重新解析、渲染、排版一遍，花的时间跟着篇幅涨（2026-11-13 本机开发版在右栏里量的：
// 6 千字 7 ms、1 万字 10 ms、2 万字 17 ms、3 万字 25 ms），而内容每 80 ms 来一截（见后端 research_runner 的 DELTA_S）：
// 每一截都显示的话，三万字的文档写着的时候三分之一的时间在重排。所以长了就隔一会儿才跟上一次：间隔按篇幅算（每 125 字 1 ms），
// 重排占的时间在一成上下。1 万字以内间隔不到 80 ms，每一截都显示；5 万字往上最慢，0.4 秒一次。
// on 是 false（没在写、写完了）就是给的那份，不等。
// 不照搬正文的做法（timeline.jsx 的 useTyped，最慢一秒 15 次）：正文是每一帧都要显示，这里是每 80 ms 才来一截，一秒 15 次等于没限
function useSpaced(text, on) {
  const shown = useRef(text);
  const at = useRef(0); // 上一次跟上是什么时候
  const [, redraw] = useState(0);
  const gap = on ? Math.min(400, (text?.length || 0) / 125) : 0;
  const wait = on ? at.current + gap - performance.now() : 0;
  if (wait <= 0 && shown.current !== text) {
    shown.current = text;
    at.current = performance.now();
  }
  useEffect(() => {
    if (shown.current === text) return undefined;
    const t = setTimeout(() => redraw((n) => n + 1), wait); // 之后没再来新的一截：到点把剩下的显示出来
    return () => clearTimeout(t);
  });
  return shown.current;
}

// 文档：和正文一样渲染，来源角标能点（只认这段对话里真有的来源），文末是这份文档用到的来源。done：写完了（没写完的末尾半截记号先不显示，见 tidyTyping）
// 记着渲染结果（memo）：内容没变就不重新解析。右栏开着时对话那边出字，这里不用跟着
const Doc = memo(function Doc({ text: raw, sources, done }) {
  const text = done ? raw : tidyTyping(raw);
  const nums = citeNumbers([text], sources);
  const cite = (sid) => <Mark n={nums[sid]} s={sources?.[sid]} nums={nums} sources={sources} />;
  return (
    <div className={styles.doc}>
      <Markdown text={text} cite={cite} download={done} ready={done} />
      {done && <AnswerSources nums={nums} sources={sources} />}
    </div>
  );
});
