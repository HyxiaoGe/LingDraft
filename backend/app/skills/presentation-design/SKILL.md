---
name: presentation-design
description: Design, build, and visually verify PowerPoint presentations (.pptx) with python-pptx in the sandbox. Use when the user asks to create, turn material into, or revise a slide deck, PPT, pitch deck, briefing, or presentation.
license: MIT
metadata:
  title: 演示文稿
  requires: run_command
---

# Presentation Design Skill

End-to-end workflow, slide architecture, `python-pptx` geometry and CJK font rules, and mandatory visual layout verification (`convert-doc` + `view_pages`) for producing executive-ready `.pptx` decks in LingDraft.

## 1. Clarify High-Impact Choices First

When `ask_user` is available and key parameters are open, clarify what would most change the deck before writing slides:

1. **Audience & occasion**: Executive decision briefing, client pitch, project status review, technical sharing, or training/workshop.
2. **Scope & length**: Target slide count or speaking time (default to a crisp 6–10 slides unless the material genuinely requires more), and any facts or metrics only the user has.
3. **Never fabricate facts**: Use only numbers, dates, claims, and commitments from the user's request, attached files, knowledge base, or verified search sources. Never invent revenue figures, growth percentages, customer names, or schedules.

## 2. Narrative & Slide Density Rules

- **Action titles on content slides**: Every content slide's title must state the **conclusion or takeaway** of that slide (for example, `"Enterprise renewals drove 72% of Q3 net expansion"`), not a vague topic label (`"Q3 Revenue Overview"`).
- **One core idea per slide**: Keep each slide to **at most 3–4 visual blocks** (for example: 3 KPI cards + 1 takeaway bar, or a chart on the left + 3 concise insights on the right). Never cram 8+ bullets or a wall of prose onto a slide.
- **Vary layouts deliberately**: Alternate across distinct slide archetypes rather than repeating identical bullet lists:
  - *Cover*: Clear title, subtitle/context line, date/presenter metadata, strong focal accent bar or geometric frame.
  - *Executive Summary / KPI Strip*: 3–4 large tabular numerals (`font.bold = True`) with short labels and 2–3 key takeaways below.
  - *Chart + Insight Split*: High-DPI `matplotlib` chart (`6.5"`–`7.2"` wide) paired with a structured commentary column (`4.2"`–`4.8"` wide).
  - *Structured Comparison / Matrix*: 2–3 side-by-side cards or a clean styled table (4–6 rows max, generous cell padding, highlighted header row).
  - *Process / Roadmap*: 3–5 horizontal stages with numbered headers, dates, and concrete deliverables.
  - *Closing / Next Steps*: Concrete decisions, owners, or timeline table—avoid empty "Thank You!" filler slides unless requested.

## 3. `python-pptx` Geometry & Sandbox Font Rules

`python-pptx` only writes coordinates into XML—it **never** reflows overlapping shapes, **never** clips overflowing text boxes, and defaults to an outdated 4:3 canvas if you do not set dimensions. Follow these rules in every generator script:

### Always Lock 16:9 Widescreen & Blank Layout

```python
from pptx import Presentation
from pptx.util import Inches, Pt
from pptx.dml.color import RGBColor
from pptx.enum.text import PP_ALIGN, MSO_ANCHOR
from pptx.enum.shapes import MSO_SHAPE

SLIDE_W = Inches(13.333)
SLIDE_H = Inches(7.5)
MARGIN_X = Inches(0.75)
CONTENT_W = Inches(11.833)  # 13.333 - 2 * 0.75

prs = Presentation()
prs.slide_width = SLIDE_W
prs.slide_height = SLIDE_H
BLANK = prs.slide_layouts[6]  # Always build on blank layout; built-in placeholders use 4:3 coordinates
```

### Coordinate Zones (in Inches, `13.333" × 7.5"`)

Keep every shape strictly inside these vertical bands so nothing collides or bleeds off the bottom:

| Zone | Vertical Band (`top` .. `top + height`) | Purpose |
|---|---|---|
| **Top Accent / Eyebrow** | `0.42"` .. `0.72"` | Section tag / category eyebrow (`10–11 pt`, muted or accent color) |
| **Action Title** | `0.74"` .. `1.48"` | 1–2 line conclusion title (`22–26 pt` bold; max ~26 CJK chars per line at `24 pt` across `11.8"`) |
| **Main Content Zone** | `1.68"` .. `6.72"` | Cards, columns, tables, or embedded chart (`height <= 5.04"`) |
| **Footer / Source Bar** | `6.92"` .. `7.25"` | Slide number on right, source note / confidentiality on left (`9–10 pt`) |

Leave at least `0.22"`–`0.30"` gutter between adjacent cards/columns, and `0.18"`–`0.24"` internal padding inside every card (`margin_left`, `margin_right`, `margin_top`, `margin_bottom` on `text_frame`).

### Fonts That Render Cleanly in the Sandbox

LibreOffice in the sandbox lays out `.pptx` slides into PDF for both your visual self-check and the user's right-panel slide viewer. Windows/macOS fonts (`Microsoft YaHei`, `PingFang SC`, `SimHei`, `Calibri`) are **not** installed in the sandbox.

- **In `python-pptx`**: Set `run.font.name = "Noto Sans CJK SC"` on **every** text run (use `"Noto Serif CJK SC"` when an editorial serif title is desired). Define a helper `add_run(p, text, size=14, bold=False, color=INK, font="Noto Sans CJK SC")` and route all text through it so no run falls back to an unconfigured font.
- **In `matplotlib` charts**: Keep the sandbox default `WenQuanYi Micro Hei` (if you call `plt.style.use(...)` or `sns.set_theme(...)`, immediately reset `plt.rcParams["font.sans-serif"] = ["WenQuanYi Micro Hei", "DejaVu Sans"]`). Export charts at `dpi=220` with exact `figsize` matching the target slot aspect ratio (for example `figsize=(6.8, 4.4)` placed at `width=Inches(6.8)`) so adding the image with `slide.shapes.add_picture(chart_path, left, top, width=Inches(6.8))` never stretches or overflows `top + height <= Inches(6.72)`.

### Conservative Text-Height Budgeting

Because `python-pptx` does not prevent text from spilling past the bottom of a shape:
- Always set `tf.word_wrap = True`.
- Estimate wrapped line count before committing copy: at width `W` inches and font size `S` pt, one line holds roughly `floor((W * 72) / (S * 1.15))` CJK characters (or ~1.8× that many Latin characters). Each line takes roughly `(S * 1.45) / 72` inches plus `space_after`.
- If estimated text height exceeds `80%` of the card's height, **tighten the wording** or split into two slides—do not shrink body copy below `12 pt` (`10 pt` minimum for captions/footnotes).

### Palette Discipline

Pick one coherent 4-color palette per deck and define it as `RGBColor` constants at the top of your script (for example: Deep Navy `#162447` primary + Slate Ink `#1E293B` text + Soft Mist `#F4F6FA` card surface + Warm Amber/Cobalt accent, on a `#FFFFFF` or `#F8FAFC` slide background). Ensure text-to-background contrast is high on every card; never put mid-gray text on dark or saturated fills.

## 4. Mandatory Visual Self-Check Loop (`convert-doc` + `view_pages`)

**Never deliver a `.pptx` without visually inspecting the rendered slides first.** Even careful coordinate math can produce subtle overlaps, wrapped two-line titles colliding with cards, or chart legends clipped at the edge.

Follow this exact loop:

1. **Write a clean script** in `/workspace` (for example `build_slides.py`, outside `outputs/`).
2. **Generate and lay out in a single command** so both run in one container:
   ```bash
   python build_slides.py && convert-doc outputs/<deck_name>.pptx preview.pdf
   ```
   *(Keep `preview.pdf` outside `outputs/` so only the `.pptx` is delivered to the user, unless the user also asked for a PDF file.)*
3. **Inspect rendered pages with `view_pages`**:
   - Call `view_pages(path="preview.pdf")` (which renders pages 1–8 into a framed sheet; if the deck has more than 8 slides, also call `view_pages(path="preview.pdf", pages="9-16")`).
   - Check every slide for: text overlapping shapes/charts/footers, elements touching or clipped at the slide border, empty glyph boxes (`□`), cramped cards, or low contrast.
4. **Fix and re-verify if needed**:
   - If `view_pages` reports any layout flaw on any slide, edit `build_slides.py` to fix the coordinates, font size, or wording length, re-run `python build_slides.py && convert-doc outputs/<deck_name>.pptx preview.pdf` (writing the same `outputs/<deck_name>.pptx` path in the same turn automatically replaces the earlier draft!), and call `view_pages` on the modified slide numbers (for example `pages="3,5"`) to confirm the fix before replying.

## 5. Iterative Revisions

When the user asks to revise slides in a later turn:
- Keep `build_slides.py` in `/workspace` modular (one function per slide) so you can update only the requested slide(s), re-run `python build_slides.py && convert-doc outputs/<deck_name>.pptx preview.pdf`, and verify the changed slide(s) with `view_pages(path="preview.pdf", pages="...")`.
- Preserve untouched slides verbatim unless the user asks for a deck-wide style or structure change.
