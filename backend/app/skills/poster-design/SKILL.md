---
name: poster-design
description: Design and revise promotional posters, event flyers, social media graphics, banners, and visual cards. Use when the user asks to create or edit a poster, flyer, invitation, campaign banner, product promo graphic, or shareable card.
license: MIT
metadata:
  title: 海报设计
  requires: work
---

# Poster Design Skill

Workflow, factual discipline, layout engineering, and typography rules for creating publication-ready posters and promotional graphics that users can preview and iteratively revise in LingDraft.

## 1. Choose the Right Delivery Mode

Pick the delivery mode that matches what the user actually needs:

| Request Type | Delivery Mode | Why |
|---|---|---|
| **Default: Any poster with text, offers, dates, schedule, specs, or brand copy** (product promos, event posters, recruitment flyers, social media 3:4 / 9:16 cards, banners) | **Self-contained HTML poster (`create_file` / `edit_file` with `type="html"`)**, optionally paired with `generate_image` (or an attached user image) for the hero/background visual | Exact CJK/Latin typography, zero garbled text, instant live preview in the side panel, and surgical partial edits (`edit_file`) without redrawing everything |
| **Pure illustration / artistic key visual with no structured copy** (or when the user explicitly asks for an AI-drawn picture rather than an HTML file) | **Image generation (`generate_image`)**, using `source_image_id` for follow-up visual edits | Best when artistic painting or photography is the entire deliverable |

When combining `generate_image` with an HTML poster:
- Ask `generate_image` for a **clean, text-free** visual (`no text, no letters, no watermark, clean negative space for typography`) in a matching `aspect_ratio`, then place all headlines, badges, prices, and details in HTML/CSS on top or alongside it using `images/<image_id>`.
- If the user attached product photos or brand images, inspect them first (call `view_image` if you cannot see images directly so you know the subject, colors, crop, and background) and embed them via `images/<image_id>`.

## 2. Factual Integrity & Clarifying Before You Design

Promotional graphics carry real business commitments. Never invent facts:

- **Never fabricate**: prices, original prices, discount rates, coupon codes, date ranges, times, venues, URLs, QR targets, phone numbers, sales volume, rankings, awards, or product specifications that the user did not provide or confirm.
- **Clarify high-rework gaps first**: When `ask_user` is available and key inputs are missing, ask before building:
  1. If essential facts are missing (for example, the user says "make a Black Friday poster for our headphones" without the offer or dates), ask for the missing facts first.
  2. If the facts are clear but visual direction or format/channel is wide open, offer 3–4 concrete visual style options (with palette and mood described plainly) or channel aspect ratios so the user can pick in one click.
- **When you cannot ask** (`ask_user` is turned off, the user skipped the question, or told you to decide): omit optional modules you have no facts for (do not invent a fake address or fake "50% OFF"), or use a clearly bracketed placeholder such as `[活动日期]` and tell the user in your reply what placeholder to replace.

## 3. Artboard Sizing for the Side-Panel Preview

HTML posters open in a resizable side-panel `<iframe>`. Never hard-code fixed pixel dimensions like `width: 1080px; height: 1440px` on the artboard—that causes horizontal scrollbars in narrow panels. Never let the poster stretch freely to `width: 100%` without locking its aspect ratio—that ruins composition.

Use a **centered artboard with CSS `aspect-ratio` and container query units (`cqi`)** so the entire poster fits inside the viewport at any panel size while keeping exact proportions and line breaks:

| Channel / Format | `aspect-ratio` | `--ratio` (width / height) |
|---|---|---|
| Standard vertical poster / Xiaohongshu | `3 / 4` | `0.75` |
| Mobile full-screen / Story / WeChat Moment poster | `9 / 16` | `0.5625` |
| Print A-series / Formal flyer | `1 / 1.414` | `0.7072` |
| Square social post | `1 / 1` | `1` |
| Landscape banner / Slide hero | `16 / 9` | `1.7778` |

### Reference Artboard Skeleton

```html
<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>海报标题</title>
<style>
  :root {
    --ratio: 0.75; /* 3:4 vertical poster */
    --bg: #0f1115;
    --surface: #181c24;
    --ink: #f7f5f0;
    --muted: rgba(247, 245, 240, 0.72);
    --accent: #ff5a36;
    --accent-ink: #ffffff;
    --line: rgba(247, 245, 240, 0.16);
    --sans: "PingFang SC", "Hiragino Sans GB", "Noto Sans CJK SC", "Source Han Sans SC", "Microsoft YaHei", system-ui, sans-serif;
    --serif: "Songti SC", "Noto Serif CJK SC", "Source Han Serif SC", "STSong", Georgia, serif;
  }
  *, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }
  html, body { min-height: 100%; }
  body {
    min-height: 100dvh;
    display: grid;
    place-items: center;
    padding: 20px;
    background: #e8eaef;
    font-family: var(--sans);
    -webkit-font-smoothing: antialiased;
  }
  .poster {
    aspect-ratio: 3 / 4;
    width: min(100%, calc((100dvh - 40px) * var(--ratio)), 720px);
    container-type: inline-size;
    position: relative;
    overflow: hidden;
    background: var(--bg);
    color: var(--ink);
    border-radius: 4px;
    box-shadow: 0 20px 60px rgba(15, 23, 42, 0.22);
    display: flex;
    flex-direction: column;
    justify-content: space-between;
    padding: 7cqi;
  }
  @media print {
    body { padding: 0; background: none; }
    .poster { width: 100%; box-shadow: none; border-radius: 0; }
  }
</style>
</head>
<body>
  <article class="poster">
    <!-- Poster layers and content sized in cqi -->
  </article>
</body>
</html>
```

Key rules for the artboard:
- **Size everything inside `.poster` with `cqi`** (`1cqi` = 1% of the poster's width): outer safe padding `6cqi`–`8cqi`, display headline `9cqi`–`14cqi`, offer/price callout `10cqi`–`18cqi`, subheadline `3.6cqi`–`4.5cqi`, body/details `2.6cqi`–`3.2cqi`, fine print/tags `2.2cqi`–`2.5cqi`. Never use viewport units (`vw`/`vh`) for font sizes inside the poster.
- **Put theme colors in `:root` custom properties**: when the user later says "switch to a minimalist cream-and-forest palette", you only update `:root` with `edit_file`.

## 4. Composition Archetypes & Visual Craft

Avoid generic "AI SaaS card" clichés (purple-to-blue gradient backgrounds with centered white rounded cards and emoji bullets). Choose a deliberate graphic design archetype that fits the subject:

1. **Bold Retail / Campaign Impact** (sales, Black Friday, product launches):
   - High-contrast ground (obsidian `#0d0f12` + vermilion `#ff4d26` / gold `#e6c17a`, or crisp bone `#f6f3ec` + ink `#121316` + crimson).
   - Dominant typographic focal point or oversized tabular numerals (`font-variant-numeric: tabular-nums; letter-spacing: -0.03em; line-height: 0.95`) for the core offer, paired with a clean product cutout/photo frame and a structured bottom bar for dates and CTA.
2. **Full-Bleed Editorial Photography / Key Visual** (lifestyle, travel, food, cultural events):
   - Background layer `<img class="bg" src="images/<image_id>" alt="">` with `position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover;`.
   - Always place a directional scrim (`linear-gradient`) or solid editorial band between photography and text so contrast exceeds 4.5:1 across every character.
3. **Swiss Grid / Asymmetric Event Flyer** (talks, conferences, exhibitions, hiring):
   - Hairline rules (`1px solid var(--line)`), strict modular columns, strong serif/sans contrast, clear metadata blocks (Date / Time / Venue / Speakers), and generous negative space (at least 30% open breathing room).
4. **Product Showcase Split** (e-commerce hero, hardware, cosmetics, beverages):
   - Dedicated hero zone (50%–60% of canvas) framing `images/<image_id>` (`object-fit: contain` or `cover` with subtle radial spotlight/shadow), paired with 2–3 concise selling-point callouts (never a wall of paragraph text).

## 5. Typography & Layout Quality Checklist

Before calling `create_file` or `edit_file`, verify every item:

- **Maximum 3 visual levels**: (1) Primary hook (headline or hero offer + visual), (2) Supporting value proposition / 2–3 key highlights, (3) Action & metadata footer (date, venue/channel, CTA). Cut verbose sentences into punchy poster copy.
- **Clean CJK line breaks**: Never let a key unit, discount, or date split awkwardly across lines—wrap inseparable tokens like `<span style="white-space: nowrap">5 折</span>` or `<span style="white-space: nowrap">11.20–11.27</span>`, and apply `text-wrap: balance` on headlines.
- **No overflow or overlap**: Total vertical content plus gaps must comfortably fit inside the `aspect-ratio` box at `7cqi` padding. Keep headlines to 1–3 short lines; never stack 6+ cards inside one poster.
- **No external broken assets**: Do not link random Unsplash/external image URLs that may 404 or fail to load. Use `images/<image_id>` (for images from this conversation), inline SVG geometric/illustrative accents, and pure CSS textures/gradients.
- **No emoji clutter**: Use clean inline SVG icons, geometric badges, typographic rules, or numbering (`01 / 02 / 03`) instead of emojis unless the user asks for emojis.

## 6. Iterative Revision Rules

When the user asks for changes to an existing poster:

- **Preserve confirmed content**: Use `edit_file` with targeted `edits` on the existing file rather than creating a brand-new file or rewriting untouched copy. Change only what the user asked to change (for instance, updating only the headline, only `:root` palette variables, or only the date badge).
- **Never overwrite user-specified wording**: If the user gave exact wording for a title, slogan, or price, keep it verbatim during subsequent style or layout adjustments.
- **Keep your reply brief**: The poster in the side panel is the deliverable. In your reply, summarize in 2–3 sentences the visual direction or changes made and point out any assumptions or options they can tweak next.
