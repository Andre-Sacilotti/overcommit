---
name: orquestrator
description: A graphical railway timetable for one GPU, set on white paper with ink rules.
colors:
  paper: "#FFFFFF"
  paper-2: "#F5F6F8"
  ink: "#1B1E23"
  ink-2: "#5B636E"
  ink-3: "#6B737D"
  grid: "#E3E7EB"
  rule: "#C9D0D7"
  selection-wash: "#D5E1F2"
  edited-wash: "#F1F5FB"
  occupancy-wash: "#FBE9E1"
  failure-wash: "#FBEDF1"
  ink-hover: "#33373E"
  occupancy-vermilion: "#C8431A"
  input-prussian: "#2F66B3"
  output-olive: "#5E8A1C"
  queue-ochre: "#C99117"
  cache-rose: "#C2577A"
  failure-crimson: "#B3123B"
  caution-ink: "#7A5200"
  heat-0: "#EEF0F3"
  heat-1: "#FBE2D4"
  heat-2: "#F4BB9C"
  heat-3: "#E78E66"
  heat-4: "#CF5E33"
  heat-5: "#9C3410"
typography:
  display:
    fontFamily: "Barlow Condensed, Arial Narrow, sans-serif"
    fontSize: "64px"
    fontWeight: 600
    lineHeight: 0.95
    letterSpacing: "-0.01em"
  figure-lead:
    fontFamily: "Barlow Condensed, Arial Narrow, sans-serif"
    fontSize: "44px"
    fontWeight: 600
    lineHeight: 1
    letterSpacing: "-0.01em"
  figure:
    fontFamily: "Barlow Condensed, Arial Narrow, sans-serif"
    fontSize: "28px"
    fontWeight: 600
    lineHeight: 1.05
  brand:
    fontFamily: "Barlow Condensed, Arial Narrow, sans-serif"
    fontSize: "24px"
    fontWeight: 700
    lineHeight: 1
    letterSpacing: "0.01em"
  headline:
    fontFamily: "Barlow Condensed, Arial Narrow, sans-serif"
    fontSize: "21px"
    fontWeight: 600
    lineHeight: 1.15
    letterSpacing: "0.005em"
  title:
    fontFamily: "Barlow Condensed, Arial Narrow, sans-serif"
    fontSize: "16px"
    fontWeight: 600
    lineHeight: 1.2
  body:
    fontFamily: "Barlow, system-ui, sans-serif"
    fontSize: "15px"
    fontWeight: 400
    lineHeight: 1.45
    fontFeature: "pnum"
  table:
    fontFamily: "Barlow, system-ui, sans-serif"
    fontSize: "14px"
    fontWeight: 400
    fontFeature: "tnum"
  label:
    fontFamily: "Barlow, system-ui, sans-serif"
    fontSize: "13px"
    fontWeight: 400
  caption:
    fontFamily: "Barlow, system-ui, sans-serif"
    fontSize: "12px"
    fontWeight: 400
  mono:
    fontFamily: "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace"
    fontSize: "12.5px"
    lineHeight: 1.5
rounded:
  none: "0px"
  hair: "2px"
  track: "10px"
spacing:
  hair: "2px"
  xs: "8px"
  sm: "14px"
  md: "22px"
  lg: "32px"
  section: "36px"
  column: "48px"
  gutter-mobile: "16px"
components:
  tab:
    textColor: "{colors.ink-2}"
    typography: "{typography.body}"
    padding: "16px 0 12px"
  tab-active:
    textColor: "{colors.ink}"
  segment:
    backgroundColor: "{colors.paper}"
    textColor: "{colors.ink-2}"
    rounded: "{rounded.hair}"
    padding: "7px 12px"
  segment-active:
    backgroundColor: "{colors.ink}"
    textColor: "{colors.paper}"
  button:
    backgroundColor: "{colors.paper}"
    textColor: "{colors.ink}"
    rounded: "{rounded.hair}"
    padding: "8px 14px"
  button-hover:
    backgroundColor: "{colors.paper-2}"
  button-primary:
    backgroundColor: "{colors.ink}"
    textColor: "{colors.paper}"
    rounded: "{rounded.hair}"
    padding: "8px 14px"
  button-primary-hover:
    backgroundColor: "{colors.ink-hover}"
  button-danger:
    backgroundColor: "{colors.paper}"
    textColor: "{colors.failure-crimson}"
    rounded: "{rounded.hair}"
    padding: "8px 14px"
  button-danger-hover:
    backgroundColor: "{colors.failure-wash}"
  link-button:
    textColor: "{colors.ink-2}"
    typography: "{typography.label}"
    padding: "10px 0 0"
  table-row-compact:
    typography: "{typography.table}"
    padding: "6px 14px 6px 0"
  input:
    backgroundColor: "{colors.paper}"
    textColor: "{colors.ink}"
    rounded: "{rounded.hair}"
    padding: "6px 8px"
  heat-cell:
    backgroundColor: "{colors.heat-0}"
    rounded: "{rounded.hair}"
    height: "28px"
  stacked-bar:
    rounded: "{rounded.hair}"
    height: "12px"
  row-chart-track:
    typography: "{typography.table}"
    height: "14px"
    padding: "8px 0"
  row-chart-dot:
    size: "10px"
    rounded: "50%"
  tooltip:
    backgroundColor: "{colors.paper}"
    textColor: "{colors.ink}"
    rounded: "{rounded.none}"
    padding: "8px 10px"
---

# Design System: orquestrator

## Overview

**Creative North Star: "The Timetable Sheet"**

The dashboard is set like a graphical railway timetable for one GPU: white paper, black ink, ruled sections, hours as columns. The resident model is the headline and every figure is a measured time with its window. Nothing floats. There are no cards, no tiles, no elevation; structure comes from a 2px ink rule over each section and 1px hairlines between rows, the way a printed timetable separates its blocks. Colour is reserved for data, and each hue carries exactly one meaning across the whole panel, so the eye can read a stacked bar or a legend without decoding it twice.

Density is that of an operator's instrument used beside an editor all day: compact rows, condensed figures, small grey labels, generous column gaps (48px) instead of boxes. Restraint is part of the density: each section shows the recent few and the exceptional, and folds the rest behind an underlined disclosure, so the page below the first viewport reads as three ruled blocks rather than a wall of charts. Métricas goes the other way on purpose: it is chart-first, with every table drawn as a chart and the table itself one "ver como tabela" click away. Light only (`color-scheme: light`); there is no dark variant. Copy is pt-BR with correct accents; engineering terms (TTFT, tok/s, KV, prefill, decode, park, cache hit) stay as engineers write them. The rejected look is the grid of equal dark KPI cards and its light twin of white KPI tiles.

The system is code-led. Type is Barlow and Barlow Condensed (SIL OFL 1.1), latin subsets embedded as data URIs in the stylesheet because there is no CDN; latin-ext files sit beside them in `orquestrator/orq/web/fonts/`. Charts are inline SVG and CSS. No image generation was used and no raster assets ship.

**Key Characteristics:**
- White paper, ink text, 2px ink section rules, 1px hairlines; no cards, shadows or rounded panels.
- One colour, one meaning, everywhere: vermilion occupancy, prussian input/prefill (and focus), olive output/decode, ochre queue, rose cache, crimson failure.
- Barlow Condensed for headings, model names and figures; Barlow for UI text.
- One large figure leads each figure row; the resident model is set at 64px.
- The week drawn as a 7×24 timetable of hours, current hour ringed in prussian.
- Gaps in data render as gaps; tooltips never hold the only copy of a value.
- Show the recent and the exceptional; fold the rest. Status appears only when it is not ok.
- In Métricas, charts before text: one row per model, each column its own small chart with its own axis, the table folded beneath.

## Colors

A neutral paper-and-ink sheet with six categorical data hues and one sequential vermilion ramp; colour appears only where data or state lives.

### Primary
- **Ink** (ink): body text, headings, the 2px section rules, table header rules, active tab underline, active segment fill, primary button fill, tooltip border. In charts, ink marks what has no data hue: the local-electricity cost bar, swap lollipop heads, the 2px p95 peak tick, the dashed p50 reference line and the 2px hover ring on the nearest point.
- **Paper** (paper): the page and every surface. There is no second surface colour for panels.

### Secondary (data series: one meaning each)
- **Occupancy Vermilion** (occupancy-vermilion): GPU usage and occupancy only. GPU uso and VRAM strips (over an occupancy-wash area), "no ar" residence bars, the engine's busy blocks in the motor row, the "no modelo" park location.
- **Input Prussian** (input-prussian): input tokens, prefill and TTFT (dots and stacked segments; input price in the price dumbbell), and interaction focus and selection (focus outline, current-hour ring, checked switch, checkbox accent, edited-row underline and "dirty" pill, links). Never a status.
- **Output Olive** (output-olive): output tokens and decode (decode tok/s dots and bars, output price). Never a status; "ok" and "no ar" dots are ink.
- **Queue Ochre** (queue-ochre): queue wait, and nothing else. It sits under 3:1 on paper, so it always ships with a legend key and the same wait printed as text: "fila 1,2 s" (ink 600) beside a request bar when a segment is drawn (at least 0.05 s), the right-aligned value beside a fila dot in a row chart.
- **Cache Rose** (cache-rose): tokens read from cache (stacked segments, cache-read cost, the cache-read capacity column) and cache hit rate bars.
- **Failure Crimson** (failure-crimson): failure, always paired with an inline SVG glyph (the X mark): status cells, the failed header state, the offline connection, the toast "Erro", the X plus error count beside a model name, the X in the falhas lane and on a failed swap. Also the danger button stroke and the Descarregar section rule.

### Tertiary (sequential)
- **Heat ramp** (heat-0 to heat-5): the hourly-usage heatmap. heat-0 is a near-neutral "sem uso" step; heat-1 to heat-5 are one vermilion hue running light to dark, with OKLab L strictly decreasing from 0.954 (heat-0) to 0.473 (heat-5). Classes are quintiles of the week's active hours, not linear bins. heat-2 doubles as the "carregando" (model loading) segment beside vermilion occupancy, since loading is a lighter state of the same occupancy.

### Neutral
- **Secondary Ink** (ink-2): labels, notes, units, axis ticks, inactive tabs (6.1:1 on paper).
- **Tertiary Ink** (ink-3): idle model name, dimmed rows, run-time key, p50→p95 range lines and swap lollipop stems (4.8:1 on paper).
- **Rule** (rule): 1px rules above figures, input borders, 6-hour column rules in the heatmap, scrollbar.
- **Grid** (grid): 1px row hairlines in tables and lists, chart gridlines, future-hour cell outline.
- **Paper 2** (paper-2): row hover, neutral chart area wash, log block, button hover.
- **Selection Wash** (selection-wash): `::selection`.
- **Edited Wash** (edited-wash): background of a parameter row edited but not yet applied.
- **Occupancy Wash** (occupancy-wash): the area under GPU uso and VRAM lines.
- **Failure Wash** (failure-wash): hover fill of the danger button.
- **Ink Hover** (ink-hover): hover fill of the primary button.
- Status without failure is ink: a filled ink dot for "no ar" and "ao vivo", a hollow ink-2 dot for "em andamento", an ink square for park "RAM" and an ink-3 square for "disco".
- **Caution Ink** (caution-ink): the warning glyph, "warn" status text and the hollow 1.5px triangle for a client_gone request in the falhas lane; a dark ochre for text and strokes, never a fill.

### Named Rules
**The One Meaning Rule.** Every hue means one thing across all six tabs. Before colouring a mark, name its meaning; if that meaning already owns a hue, use it; if not, use ink. Health and status are not a data meaning: they are ink, and only failure takes crimson.

**The Ink Text Rule.** Text never wears a data-series colour. Labels next to coloured marks stay ink or ink-2; the colour lives in the 12px key square, the bar, the line. Failure crimson (with its glyph), caution ink (with its glyph) and prussian interaction states are the only coloured text.

**The Separation Rule.** Vermilion and olive fail deutan separation, so they never share a chart. The validated categorical sets are fila/prefill/decode (ochre, prussian, olive) and cache/novos/saída (rose, prussian, olive).

## Typography

**Display Font:** Barlow Condensed (with Arial Narrow, sans-serif)
**Body Font:** Barlow (with system-ui, sans-serif)
**Label/Mono Font:** system monospace stack, for paths, flags and logs only

**Character:** A timetable pairing: the condensed cut sets model names and figures tall and narrow so long numbers fit columns, while the regular cut keeps small UI text readable at 12-15px.

### Hierarchy
- **Display** (600, 64px, 0.95): the resident model name in the Agora column; 48px under 720px. Idle state drops to ink-3.
- **Figure lead** (600, 44px, 1): the top-3 token totals. The leading figure in a figure row is 40px.
- **Figure** (600, 28px, 1.05): standard figures; 30px in the Agora stack, 22px for secondary figures in a lead row.
- **Brand** (700, 24px, 1, 0.01em): the lowercase "orquestrator" wordmark only.
- **Headline** (600, 21px, 1.15): section headings (h2) under the 2px rule.
- **Title** (600, 16px, 1.2): sub-headings, model names in table cells, figcaptions at 15px.
- **Body** (400, 15px, 1.45): UI text; lead paragraphs capped at 66ch.
- **Table** (400, 14px): table cells; header cells 600 at 12px in ink-2.
- **Label** (400, 13px): figure labels, notes, legends. **Caption** (400, 12px): hints, axis-adjacent text, scale ticks, row-chart column titles (600, ink-2) and group labels; chart ticks, row-chart axis labels and narrow-screen heatmap labels are 11px, the floor.

### Named Rules
**The Condensed Figure Rule.** Headings, model names and every displayed figure are Barlow Condensed; prose, labels and controls are Barlow. Units after a figure drop to Barlow 500 at 15px in ink-2.

**The Numeral Rule.** Numbers in columns, axes, clocks and heatmap totals use tabular figures; big standalone figures keep the body's proportional figures.

## Layout

A single page column, max 1480px, with 32px side padding (16px under 720px) under a sticky header. The header is a three-part grid (wordmark, underlined tabs, live state and clock) sitting on a 2px ink rule.

The Ao vivo first viewport is a two-column grid: a 300px Agora column (model, state line, stacked figures each over a 1px rule) and a fluid right column holding the 7×24 heatmap (76px day label, 24 hour columns, 64px day total, 2px cell gap, heavier rule every 6 hours) and the top-3 models in three columns split by 1px rules. Below it, three full-width sections stack at 36px intervals: Pedidos (the 8 most recent rows, a "mostrar os 20 pedidos" link-button for the rest), GPU e motor (a full-width 30px motor row, then one column per card with two 46px strips each: VRAM and uso), and park (summary figures, the slot table, then folded sessions table and folded reading notes). Strip rows share one grid: 92px label, fluid plot, 112px value.

Métricas has three sub-tabs (Visão geral, Custo, Capacidade) under one window and family filter row. Visão geral: a lead figure row (the tokens figure carries its stacked bar; units sit in the labels), then the Por modelo row chart, the three aligned panels of Cada pedido no tempo on a shared local-time axis, and Residência na GPU beside Trocas de modelo. Custo: the US$ row chart, the log-scale price dumbbell, a folded electricity section. Capacidade: the monthly stacked row chart, then three small-multiple columns of the token ceiling. Row charts use a 150px label column and 32px column gaps; each column reserves a fixed value width on its right.

Columns are separated by gaps (48px), never by boxes. Figure rows use `auto-fit` columns of at least 190px with 32px gaps; a lead row gives its first figure 1.6fr. Breakpoints: 1180px moves the live state above the tabs; 980px collapses the first viewport and all two-column sections to one column; 720px drops to 16px gutters, puts the Agora figures in two columns, stacks the top-3, narrows heatmap labels to 11px and cells to 22px, and turns each row-chart row into a stack of captioned cells (header and gridlines hidden, the value still printed).

## Elevation & Depth

The sheet is flat. No surface is raised and nothing casts a shadow; hierarchy is carried by rule weight (2px ink over sections, 1px ink under table headers, 1px rule and grid hairlines between rows) and by type size. Floating layers (tooltip, toast) are paper with a 1px ink border, no shadow. `box-shadow` appears only as a drawing tool for rings and insets that would otherwise shift layout: the prussian current-hour ring, the ink hover inset on heatmap cells, the hairline outline of future hours, the hollow "em andamento" dot, the invalid-input inset.

### Named Rules
**The Rule-Not-Box Rule.** Group with a rule above, never a border around. If a block needs separating, give it a 2px ink top rule and a heading, or a 1px hairline.

## Shapes

Square by default. Small marks take a 2px corner (heat cells, legend keys, stacked-bar ends, buttons, inputs, segments, pills); panels, tables, tooltips and toasts take none. Circles are reserved for status dots (8-9px) and chart points (10px median dots with a 2px paper ring, r=3 per-request points); park locations use 8px squares. The switch track is the one rounded form (10px), as a recognizable toggle. Stacked segments are separated by a 2px paper gap, and only the final segment rounds its right end.

## Components

### Buttons
- **Shape:** squared, 2px corner; 1px ink border, 8px 14px padding, Barlow 500 14px.
- **Default:** paper with ink text; hover fills paper-2.
- **Primary:** ink fill, paper text (Aplicar); hover ink-hover.
- **Danger:** crimson text and border on paper (Resetar, Descarregar); hover failure-wash.
- **Disabled:** 40% opacity, no hover change.
- **Link-button:** for expanding a list in place ("mostrar os 20 pedidos"): no border or fill, Barlow 500 13px in ink-2, underlined with a 3px offset, ink on hover, `aria-expanded` kept in sync.

### Chips
- **Pills and tags:** 12px text, 1px rule border, 2px corner, ink-2 text. A warning pill borders in ink-2; an edited ("dirty") pill borders and writes in prussian.

### Inputs / Fields
- **Style:** paper, 1px rule border, 2px corner, 6px 8px padding, Barlow 14px. Hover darkens the border to ink-2.
- **Focus:** 2px prussian outline, 2px offset (global `:focus-visible`).
- **Error:** crimson border plus a 1px crimson inset.
- **Checkbox and switch:** prussian when on; the switch is a 36×20 track with a 16px paper knob.

### Navigation
- **Tabs:** six (Ao vivo, Métricas, Consultores, Parâmetros, Logs, Controles), Barlow 500 15px in ink-2, no background, a 3px ink underline on the active tab that sits on the header's 2px rule; active weight 600. Sub-tabs repeat the pattern at 14px over a 1px rule.
- **Segmented control:** 1px rule-bordered buttons joined edge to edge; the active segment fills with ink and paper text.

### Tables
- Header cells 12px 600 ink-2 over a 1px ink rule; rows on 1px grid hairlines, 8px vertical padding, 6px in the Pedidos table; hover fills paper-2.
- Numeric columns right-aligned with tabular figures; model names in Barlow Condensed 600 16px.
- A column whose value is the same on every row is hidden (the model column when one model served every request).
- The status column stays empty while a row is ok and shows only a failure (crimson X) or a caution (caution glyph), so exceptions stand out.
- Two values that describe one thing share a column ("posições · KV").

### Disclosures
- Secondary detail folds behind a summary with a 6px chevron that turns on open: "ver como tabela" and "como ler esta seção" (13px ink-2), sub-tables as a Barlow Condensed 16px summary with a count note (Sessões desde que o motor subiu), whole sections as a 2px-ruled summary (Eletricidade do uso local). A chart's table twin is a full-width "ver como tabela" disclosure directly under it; long twins scroll inside a 420px box.

### Figure rows
- One large figure leads each row (40px), secondary figures follow at 22px; each figure sits under a 1px rule with a 13px ink-2 label above (units go in the label: "decode p50 / p95 · tok/s") and, only where it adds something, a 12px hint below. The lead tokens figure in Métricas carries its cache/novos/saída stacked bar (max 280px) instead of a text hint. Secondary pairs set inline as label over value in a ruled line.

### Row chart (signature)
- One row per model (Barlow Condensed 16px label, 150px column), several columns to its right; every column is its own small chart: a 12px 600 ink-2 title, 11px tick labels at 0, half and max, 1px grid gridlines through the rows, a 14px track and a right-aligned 14px tabular value.
- Marks inside a track: a 12px bar with a 2px right corner; a stacked bar with 2px paper gaps that collapses to a 2px mark in its largest part's colour below 1.5% of the scale; a 10px median dot with a 2px paper ring in the series colour, joined to the p95 by a 2px ink-3 range line with a 10px end cap; a 2px ink peak tick; a dumbbell of two dots joined by an ink-3 line.
- Group rows ("local · só eletricidade", "nuvem · preço de lista") are 12px 600 ink-2 labels over a 1px rule. Rows with too little data dim: label and value to ink-3, marks to 45% opacity. Errors show as a crimson X and count beside the model name. The best value in a column is underlined 2px. A hover tooltip works per cell.
- Keys extend the square key: a 10px dot (median), an 18×2px ink-3 line (to p95), a 2×12px ink tick (peak), an ink square (local).
- Below 720px the header and gridlines hide and each cell stacks as caption, track and value.

### Per-request panels
- "Cada pedido no tempo": three SVG panels sharing one local-time axis, in the strip grid (92px label). TTFT as prussian points on a log scale from 0.1 s to the next power of ten; decode tok/s as olive points on a linear scale; a 38px falhas lane with a crimson X per error and a caution-ink triangle per client_gone. Points r=3 at 50% opacity; a dashed 1px ink p50 line labelled in the right margin; the nearest point to the pointer gets a 2px ink ring and the tooltip. The note states the sample (the latest 500) when the window holds more.

### Swap lollipops
- "Trocas de modelo": x is the time of each swap, y the stop plus start seconds; a 2px ink-3 stem, an ink head with a 2px paper ring, a crimson X for a failed swap. A one-line summary sits in the section note; the table is the twin.

### Hourly heatmap (signature)
- Seven day rows by 24 hour columns of 28px cells with 2px gaps, coloured by quintile class; a 2px rule every six hours; today's label in ink 600; future hours are hairline outlines. The current hour carries a 2px paper gap and a 2px prussian ring. Arrow keys move cell to cell. A scale legend shows the class edges, and a "ver como tabela" disclosure gives every value as a table.

### Duration and token bars
- 12px stacked bars with 2px paper gaps: fila/prefill/decode in request rows, cache/novos/saída for token totals. Segments under 0.05 s are not drawn. Request rows print the exact duration beside the bar and, when queued, "fila" plus the wait in 12px ink 600; TTFT, tok/s and cache stay as columns. Every segment value is also printed, in a column, or in a table view.

### Line strips
- 2px lines over a wash (vermilion over occupancy-wash for GPU VRAM and uso), 1px grid lines, 11px ticks, an ink crosshair on hover whose tooltip lists all four GPU readings. Temperature and power are not strips: they sit as plain ink-2 text at the right of each GPU sub-head. Samples missing for longer than the gap threshold break the line; they never drop to zero.
- **Motor row:** one 30px full-width strip above the GPU columns. The ik2 engine never reports `n_prompt_tokens`, so it draws vermilion blocks for each continuous run of "processando" (a gap of more than 10 s ends a block), valued as "ativo N %"; when an engine does report KV occupancy, it draws a 2px ink line instead. A one-line note below names the model, context size and current state.

### Tooltip
- Paper, 1px ink border, 13px text, 10px legend squares; it repeats values already on the page and never gates them.

### Callout
- A ruled line, not a box: 1px rule above and below, a caution-ink warning glyph, ink text, no fill.

### Named Rules
**The Own Axis Rule.** Each column of a row chart is its own chart with its own axis; never two scales on one track.

**The Log Scale Rule.** When values span decades (TTFT, price per 1M tokens), use a log scale and say "escala log" in the note.

**The Chart-First Rule.** In Métricas, a table becomes a chart and the table stays one "ver como tabela" click away.

**The Readable Axis Rule.** Axis maxima round to readable steps: durations switch to minutes above 60 s and round in minutes; token axes drop trailing zeros ("15 B", not "15,00 B").

## Do's and Don'ts

### Do:
- **Do** separate every section with a 2px ink top rule and a Barlow Condensed headline; separate rows with 1px rule or grid hairlines.
- **Do** give each value a single hue by meaning: vermilion occupancy, prussian input/prefill/focus, olive output/decode, ochre queue, rose cache, crimson failure.
- **Do** ship ochre queue marks with a legend key and the wait printed as text, since ochre sits under 3:1 on paper.
- **Do** give every column of a row chart its own axis with 0, half and max labels.
- **Do** use a log scale for values that span decades, and say "escala log" in the note.
- **Do** draw Métricas tables as charts and keep each table one "ver como tabela" click away.
- **Do** pair every crimson failure state with the inline SVG X glyph and a text label.
- **Do** lead each figure row with one large figure and set the rest smaller.
- **Do** break lines and leave blanks where samples are missing; unknown is not zero.
- **Do** put every tooltip value somewhere visible too: a column, a printed label, or a "ver como tabela" view.
- **Do** keep a metrics refetch on screen at 50% opacity until the new render lands.
- **Do** show the most recent few rows and fold the rest behind a link-button or disclosure.
- **Do** keep status cells empty while ok; show only failures and cautions.
- **Do** draw health and status in ink; only failure takes a colour.
- **Do** show the GPU clock cap and power limit as read-only text.
- **Do** embed fonts locally; the dashboard loads nothing from a CDN.

### Don't:
- **Don't** use cards, tiles, drop shadows or rounded panels.
- **Don't** colour text with a data-series hue; keep labels in ink or ink-2 beside a coloured key.
- **Don't** put vermilion and olive in the same chart.
- **Don't** use ochre for anything but queue wait.
- **Don't** use olive or prussian for status, health or location.
- **Don't** chart a value that a visible column on the same page already shows; the per-request cache chart was removed for duplicating the Pedidos cache column. A folded table twin is not a duplicate.
- **Don't** put two scales on one track.
- **Don't** add a text hint under a figure when its label already carries the unit and nothing else needs saying.
- **Don't** render a missing sample as zero.
- **Don't** add a control for GPU clock or power limit.
- **Don't** show conversation content; telemetry is metadata only.
- **Don't** add a dark theme.
