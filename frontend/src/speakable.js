// 语音朗读要念的文字：回答是 Markdown，按语法树只留要念的，别的整块跳过、不提示（2026-12-05 Sean 定，照豆包）。
// 念：标题、段落、列表、引用里的字；加粗斜体只念字；链接念链接文字（文字就是网址的不念）；行内代码照原样念。
// 跳过：代码块、表格、公式（块和行内）、图片、HTML、分割线、脚注；引用角标 [s…] 先去掉，来源列表不在正文里。
import remarkGfm from "remark-gfm";
import remarkMath from "remark-math";
import remarkParse from "remark-parse";
import { unified } from "unified";
import { CITE, cutPartialCite, splitTurn } from "./research.js";

const parser = unified().use(remarkParse).use(remarkGfm).use(remarkMath);

const SKIP = new Set(["code", "table", "math", "inlineMath", "image", "imageReference", "html", "thematicBreak",
  "definition", "footnoteDefinition", "footnoteReference", "yaml"]);
const BLOCKS = new Set(["root", "blockquote", "list", "listItem"]);
const END = /[。！？!?；;：:，,、….]$/;
const URLISH = /^(https?:\/\/|www\.)\S+$/i;

function inline(node) {
  if (SKIP.has(node.type)) return "";
  if (node.type === "text" || node.type === "inlineCode") return node.value;
  if (node.type === "break") return " ";
  if (node.type === "link" || node.type === "linkReference") {
    const label = (node.children || []).map(inline).join("").trim();
    return URLISH.test(label) ? "" : label;
  }
  return (node.children || []).map(inline).join("");
}

// 一行一句：标题、段落末尾没有标点的补个句号，念起来有停顿
function lines(node, out) {
  if (SKIP.has(node.type)) return out;
  if (BLOCKS.has(node.type)) {
    for (const child of node.children || []) lines(child, out);
    return out;
  }
  if (node.type === "heading" || node.type === "paragraph") {
    const said = inline(node).replace(/\s+/g, " ").replace(/ ([，。！？；：、,.!?;:])/g, "$1").trim();
    if (said && /[\p{L}\p{N}]/u.test(said)) out.push(END.test(said) ? said : `${said}。`);
    return out;
  }
  return out;
}

export function speakable(markdown) {
  if (!markdown?.trim()) return "";
  return lines(parser.parse(markdown), []).join("\n");
}

// 一轮回答要念的 Markdown：只要正文（过程、思考不念），引用角标去掉
export function answerMarkdown(items) {
  return splitTurn(items || []).answer.filter((i) => i.type === "text")
    .map((i) => cutPartialCite(i.text).replace(CITE, "")).join("\n\n");
}

// 切成一段段去要音频：按句子攒到 max 字上下，第一段短一些，早点出声。一句太长的按逗号再切，还长就硬切
export function segments(text, max = 300, first = 80) {
  const sentences = [];
  for (const line of (text || "").split("\n")) {
    for (const s of line.match(/[^。！？!?；;]+[。！？!?；;]*/g) || []) {
      const t = s.trim();
      if (t) sentences.push(...cut(t, max));
    }
  }
  const out = [];
  let buf = "";
  for (const s of sentences) {
    const limit = out.length ? max : first;
    if (buf && buf.length + s.length > limit) {
      out.push(buf);
      buf = "";
    }
    buf += s;
  }
  if (buf) out.push(buf);
  return out;
}

function cut(s, max) {
  if (s.length <= max) return [s];
  const out = [];
  let buf = "";
  for (const part of s.match(/[^，,、]+[，,、]*/g) || [s]) {
    if (buf && buf.length + part.length > max) {
      out.push(buf);
      buf = "";
    }
    buf += part;
    while (buf.length > max) {
      out.push(buf.slice(0, max));
      buf = buf.slice(max);
    }
  }
  if (buf) out.push(buf);
  return out;
}
