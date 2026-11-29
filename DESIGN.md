---
name: SetuHaul Dock Desk
description: Delay reporting for drivers and dock decisions for coordinators, drawn as a coach reservation chart.
colors:
  railway-maroon: "#7a1f2b"
  railway-maroon-deep: "#5e1620"
  railway-maroon-tint: "#f3e5e6"
  pencil-blue: "#4a5e8a"
  pencil-blue-deep: "#2f3d5c"
  pencil-blue-tint: "#e8ecf4"
  maroon-disabled: "#b98f95"
  hatch-a: "#f1ede3"
  hatch-b: "#faf8f2"
  rule-dotted: "#cfc6b2"
  chart-paper: "#ffffff"
  parchment: "#f6f2e8"
  chart-rule: "#e4ddcc"
  chart-rule-soft: "#efeadf"
  ink: "#1a1a1a"
  ink-2: "#4a4740"
  ink-3: "#6e6a60"
  warn-red: "#9a2a1f"
  ok-green: "#2f6b3a"
typography:
  display:
    fontFamily: "Barlow Condensed, system-ui, sans-serif"
    fontSize: "1.375rem"
    fontWeight: 700
    lineHeight: 1
    letterSpacing: "0.04em"
  headline:
    fontFamily: "Barlow Condensed, system-ui, sans-serif"
    fontSize: "1.25rem"
    fontWeight: 600
    lineHeight: 1.1
    letterSpacing: "0.04em"
  headline-panel:
    fontFamily: "Barlow Condensed, system-ui, sans-serif"
    fontSize: "1.5rem"
    fontWeight: 600
    lineHeight: 1.15
    letterSpacing: "0.01em"
  dock:
    fontFamily: "Barlow Condensed, system-ui, sans-serif"
    fontSize: "1.125rem"
    fontWeight: 700
    lineHeight: 1
  title:
    fontFamily: "Barlow, system-ui, sans-serif"
    fontSize: "1.0625rem"
    fontWeight: 600
    lineHeight: 1.25
  body:
    fontFamily: "Barlow, system-ui, sans-serif"
    fontSize: "0.9375rem"
    fontWeight: 400
    lineHeight: 1.45
  body-small:
    fontFamily: "Barlow, system-ui, sans-serif"
    fontSize: "0.8125rem"
    fontWeight: 400
    lineHeight: 1.5
  label:
    fontFamily: "Barlow Condensed, system-ui, sans-serif"
    fontSize: "0.75rem"
    fontWeight: 600
    lineHeight: 1
    letterSpacing: "0.06em"
  data:
    fontFamily: "Cousine, ui-monospace, monospace"
    fontSize: "0.75rem"
    fontWeight: 700
    lineHeight: 1
rounded:
  holder: "2px"
  sm: "4px"
  bubble: "8px"
  pill: "24px"
spacing:
  xs: "4px"
  sm: "8px"
  md: "12px"
  lg: "16px"
  xl: "24px"
  xxl: "32px"
components:
  button-primary:
    backgroundColor: "{colors.railway-maroon}"
    textColor: "{colors.chart-paper}"
    rounded: "{rounded.sm}"
    padding: "0 14px"
    height: "40px"
  button-primary-hover:
    backgroundColor: "{colors.railway-maroon-deep}"
  button-secondary:
    backgroundColor: "{colors.chart-paper}"
    textColor: "{colors.ink}"
    rounded: "{rounded.sm}"
    padding: "0 14px"
    height: "40px"
  button-simulation:
    backgroundColor: "{colors.chart-paper}"
    textColor: "{colors.pencil-blue}"
    rounded: "{rounded.sm}"
    padding: "0 12px"
    height: "36px"
  button-simulation-on:
    backgroundColor: "{colors.pencil-blue}"
    textColor: "{colors.chart-paper}"
  holder-confirmed:
    backgroundColor: "{colors.chart-paper}"
    textColor: "{colors.ink}"
    typography: "{typography.data}"
    rounded: "{rounded.holder}"
    padding: "3px 6px"
  holder-pending:
    backgroundColor: "{colors.pencil-blue-tint}"
    textColor: "{colors.pencil-blue}"
    typography: "{typography.data}"
    rounded: "{rounded.holder}"
    padding: "3px 6px"
  holder-at-dock:
    backgroundColor: "{colors.parchment}"
    textColor: "{colors.ink}"
    typography: "{typography.data}"
    rounded: "{rounded.holder}"
    padding: "3px 6px"
  holder-cancelled:
    backgroundColor: "{colors.chart-paper}"
    textColor: "{colors.ink-3}"
    typography: "{typography.data}"
    rounded: "{rounded.holder}"
    padding: "3px 6px"
  priority-critical:
    backgroundColor: "{colors.railway-maroon}"
    textColor: "{colors.chart-paper}"
    rounded: "{rounded.holder}"
    padding: "4px 7px"
  flag:
    backgroundColor: "{colors.parchment}"
    textColor: "{colors.ink-2}"
    rounded: "{rounded.holder}"
    padding: "3px 8px"
  flag-warn:
    backgroundColor: "{colors.chart-paper}"
    textColor: "{colors.warn-red}"
    rounded: "{rounded.holder}"
    padding: "3px 8px"
  amendment-card:
    backgroundColor: "{colors.chart-paper}"
    rounded: "{rounded.sm}"
    padding: "14px 16px 16px"
  input-field:
    backgroundColor: "{colors.chart-paper}"
    textColor: "{colors.ink}"
    rounded: "{rounded.sm}"
    padding: "0 14px"
    height: "48px"
  nav-tab-active:
    textColor: "{colors.railway-maroon}"
    padding: "0 12px"
    height: "56px"
  chat-bubble-agent:
    backgroundColor: "{colors.chart-paper}"
    textColor: "{colors.ink}"
    rounded: "{rounded.bubble}"
    padding: "10px 13px"
  chat-bubble-driver:
    backgroundColor: "{colors.railway-maroon}"
    textColor: "{colors.chart-paper}"
    rounded: "{rounded.bubble}"
    padding: "10px 13px"
  reply-chip:
    backgroundColor: "{colors.pencil-blue-tint}"
    textColor: "{colors.pencil-blue-deep}"
    rounded: "{rounded.pill}"
    padding: "6px 12px"
    height: "40px"
---

# Design System: SetuHaul Dock Desk

## Overview

**Creative North Star: "The Coach Reservation Chart"**

The dock day is drawn the way Indian Railways draws a coach chart: a white sheet headed by a heavy maroon rule, docks down the side, hours across the top, and every booked dock-hour holding a boxed number. Changes are not live-edited into the sheet. They arrive as pencilled amendments, in a separate pencil-blue hand, and a person approves them before they are inked. The chart is the source of truth; pencil is a proposal; ink is a commitment.

The system is light, flat and dense in the way a printed form is dense: thin rules, condensed caps for headings and dock names, a monospace face for every ID, time and slot code, and almost no fill. Colour is functional and rationed. Maroon heads the sheet and marks the one action that commits. Pencil-blue appears only where something is not yet true. Everything else is ink on paper or parchment. It is built for office fluorescent light at a desk and for a driver's phone in daylight; there is no dark theme.

The world rejects the dark Gantt dashboard with KPI tiles: no stat cards, no glowing bars, no gradient fills, no status colours carrying meaning alone.

**Key Characteristics:**
- White chart paper over a parchment second layer, ruled with warm hairlines.
- A 4px maroon rule heads every screen.
- Holders are boxed IDs whose border style, not colour alone, carries state.
- Pencil-blue is reserved for amendments, proposals and the truck under decision.
- Condensed caps for chart furniture, Barlow for prose, Cousine for data.
- The signature move: a dashed pencil holder inks to solid in 200ms when the database commits it, never before.

## Colors

A printed-form palette: ink and two warm papers, one institutional maroon, one pencil-blue for the provisional.

### Primary
- **Railway Maroon** (railway-maroon): the top rule under every bar, the wordmark, chart and section headings, the active nav tab, the now-line, the driver's own chat bubbles, and every committing action (Approve swap, Book, Continue, Send). Hover deepens to **Railway Maroon Deep**. **Maroon Tint** backs count badges only.

### Secondary
- **Pencil Blue** (pencil-blue): the amendment hand. Pending holders, amendment slip numbers, the outline around the truck under decision, the focused amendment card's border, the simulation button and banner, the SIM tag in the log, the global focus ring. **Pencil Blue Tint** fills pending holders, race cells, reply chips and the simulation banner; **Pencil Blue Deep** is the text colour on those tints.

### Neutral
- **Chart Paper** (chart-paper): the chart, cards, bars, input fields and holders.
- **Parchment** (parchment): the second layer. The amendments column, the sign-in and driver backgrounds, flags, the phone prefix, at-dock holders.
- **Chart Rule** (chart-rule) and **Chart Rule Soft** (chart-rule-soft): row rules and card borders, and the faint vertical hour lines.
- **Ink** (ink): data, holder borders, the heavy 2px rule over the chart and options table. **Ink 2** for secondary prose and facts; **Ink 3** for captions, struck holders, input borders and placeholders.

### Status
- **Warn Red** (warn-red): warning flags (bordered, bold, with an alert icon), invalid input borders, error text. Never a fill.
- **OK Green** (ok-green): the icon in the empty "no amendments" state only.

### Named Rules
**The Pencil Means Not Yet Rule.** Pencil-blue marks only what is proposed, pending or under decision. A confirmed thing is never pencil-blue; a pending thing is never ink.

**The One Committing Colour Rule.** Maroon fill is for the single action that commits on a card or row. The alternative sits beside it as a white button with an ink-3 border, at the far end of the row.

## Typography

**Display Font:** Barlow Condensed (with system-ui)
**Body Font:** Barlow (with system-ui)
**Label/Mono Font:** Cousine (with ui-monospace)

**Character:** Condensed caps give the chart its railway-timetable furniture; plain Barlow keeps the prose readable; Cousine makes every ID, time and slot code line up like a printed manifest. Tabular numerals are on globally.

### Hierarchy
- **Display** (700, 1.375rem, uppercase, 0.04em): the SETUHAUL wordmark in maroon. Drops to 1.125rem below 640px, 1.25rem in the driver bar.
- **Headline** (600, 1.25rem, uppercase, 0.04em, maroon): chart headings such as DOCK ALLOTMENT CHART and AMENDMENTS TO APPROVE. Sub-sections step down to 1.0625rem with the same treatment.
- **Headline Panel** (600, 1.5rem, sentence case): the sign-in panel title, balanced.
- **Dock** (700, 1.125rem; 1.25rem in driver option rows): dock codes D1 to D6.
- **Title** (600, 1.0625rem, Barlow): amendment card titles, balanced.
- **Body** (400, 0.9375rem, 1.45): default prose. Chat bubbles run at 1rem.
- **Body Small** (0.8125rem, 1.5): facts, flags, captions, the clock, the key.
- **Label** (600, 0.75rem, uppercase, 0.06em): chart column heads, BLOCKED and MAINT (0.68rem, 0.08em, ink-3), priority badges (700, 0.6875rem, 0.08em), OPTIONS table head (0.78rem, maroon).
- **Data** (Cousine 700, 0.75rem): holder IDs, slip numbers, times, shipment IDs. Hour columns use Cousine 400. The phone and OTP inputs are Cousine at 1.0625rem; the OTP spaces at 0.4em.

### Named Rules
**The Machine Text Is Mono Rule.** Anything a system generated (shipment IDs, slip numbers, clock times, slot windows, phone numbers) is set in Cousine. Anything a person reads as a sentence is Barlow.

## Layout

Coordinator, desktop: a 56px top bar, then a two-column grid with a fixed 440px parchment amendments column (scrolls independently) and the allotment chart filling the rest. The chart is a grid of a 96px dock column plus 14 equal hour columns (08 to 21); row height is clamped between 64px and 112px so six docks fill the viewport. A 2px maroon now-line is absolutely positioned by fraction of the day. Below 1100px the columns stack, the chart keeps a 900px minimum width and scrolls horizontally inside its wrapper, and the clock hides. Below 640px gutters drop from 24px to 12px and nav labels switch to short forms.

Driver: a single phone column capped at 520px, full height, rows of bar, shipment strip, scrolling thread (anchored to the bottom), composer with safe-area padding. On a screen at least 700px in both dimensions it keeps phone proportions, max 860px tall, centred, bordered.

Sign-in: a 440px white panel centred on parchment, 16px side gutters on phones.

Spacing rhythm runs in small steps (4, 8, 12, 16, 24, 32px): 12px between amendment cards, 14 to 16px card padding, 24px page gutters on desktop, 28px before a sub-section heading.

## Elevation & Depth

Flat. Depth comes from layering paper on parchment and from rule weight: hairline warm rules between rows, a 2px ink rule over a table, a 4px maroon rule under a bar. Blocked and maintenance hours are a 135deg hatch of two paper tones, not a fill colour.

### Shadow Vocabulary
- **Decision lift** (`box-shadow: 0 2px 10px rgba(74, 94, 138, 0.14)`): only on the amendment card under decision, paired with its pencil-blue border. The one shadow in the system.

### Named Rules
**The Paper Not Glass Rule.** No surface floats. A shadow appears only to mark the single amendment currently under decision.

## Shapes

Nearly square. Holders, flags and priority badges have 2px corners, buttons, cards, inputs and panels 4px. The driver chat is the deliberate exception: bubbles at 8px with a 2px tail corner, the composer input and reply chips as pills, the send button a circle. Borders do the work fills would do elsewhere: 1.5px on holders, buttons and inputs, 1px on flags and cards, dashed for pencil, line-through for cancelled.

## Components

### Buttons
Plain, rectangular, confident.
- **Shape:** gently squared (4px).
- **Primary:** maroon fill, white 600 text, 40px tall in cards, 44px in driver option rows, 48px full-width on sign-in. Hover deepens to maroon-deep over 150ms.
- **Secondary:** white with a 1.5px ink-3 border, ink text; hover darkens the border to ink. Sits at the left of the action row; the primary is pushed to the far right.
- **Simulation:** white with a 1.5px dashed pencil border and pencil text plus a flask icon; hover fills pencil-tint. When running it becomes solid pencil with white text.
- **Icon button (sign out):** 36 to 40px square, 1px rule border, ink-2 icon; hover turns maroon.
- **Disabled:** opacity 0.5 in cards; in driver Book rows it turns white with ink-3 text and a rule border.

### Holder (signature component)
The chart's one shared vocabulary for who holds a berth, used in chart cells, the chart key and the driver's shipment strip.
- A boxed Cousine ID, 1.5px border, 2px corners.
- **Confirmed:** solid ink border on paper.
- **Pending:** dashed pencil border, pencil text on pencil tint.
- **At dock:** solid ink on parchment with a truck icon.
- **Done:** rule border, ink-3 text, check icon.
- **Cancelled:** rule border, ink-3 text, struck through.
- **Ink-in:** on database commit only, a pending holder animates dashed pencil to solid ink in 200ms on the standard ease. Border, colour and background also transition at 200ms.
- **Race (simulation):** race cells fill pencil tint and their holders pulse in scale.

### Amendment Card
- White, 1.5px rule border, 4px corners, 14px 16px 16px padding.
- Top line: Cousine slip number in pencil, then a priority badge (bordered caps; CRITICAL is maroon-filled).
- Title (Barlow 600), facts in ink-2 body-small, flags row, action row.
- Under decision: pencil border plus the decision lift shadow.

### Flags
- **Style:** small bordered tags, 2px corners, parchment fill, ink-2 text.
- **Warn:** warn-red border and text on paper, weight 600, leading alert icon.

### Inputs / Fields
- **Style:** 48px tall, 1.5px ink-3 border, white, 4px corners. Phone uses a parchment +91 prefix joined to the field.
- **Hover:** border darkens to ink.
- **Focus:** the global 2px pencil outline at 2px offset; caret is maroon.
- **Error:** warn-red border with warn-red message below.

### Navigation
- Tabs sit in the bar at full height, ink-2 at 500. Active tab is maroon, 600, with a 3px maroon underline that overlaps the bar's 4px rule. A maroon-tint pill carries counts.

### Chat (driver)
- Agent bubbles white with rule border, tail at bottom-left; driver bubbles maroon with white text, tail at bottom-right; max 86% width.
- Options render as a mini chart table: 2px ink top rule, condensed maroon OPTIONS head with a Cousine as-of time, rows of dock code, Cousine window plus reason, and Book.
- Reply chips are pencil-tint pills with a pencil border: they are suggestions, so they speak in pencil.

## Do's and Don'ts

### Do:
- **Do** head every screen with the 4px maroon rule under a white bar.
- **Do** show every booking as a holder box and carry its state in border style (solid, dashed, struck) plus text or icon, never colour alone.
- **Do** keep pencil-blue for what is pending, proposed, simulated or under decision.
- **Do** ink a pending holder only when the backend confirms the commit, with the 200ms ink-in.
- **Do** set IDs, times and slot codes in Cousine and chart furniture in Barlow Condensed caps.
- **Do** isolate the committing maroon action at the far end of an action row, away from the alternative.
- **Do** label simulated data and simulated actions in pencil (banner, SIM tag).

### Don't:
- **Don't** build KPI tiles, stat cards or a dark Gantt dashboard.
- **Don't** use pencil-blue for confirmed state or maroon for pending state.
- **Don't** use maroon fill for more than the committing action on a card or row.
- **Don't** add shadows beyond the single decision lift on the amendment under decision.
- **Don't** introduce gradients or fill colours for dock events; blocked and maintenance hours are hatched and labelled in grey caps.
