# Dashboard design

The design of the dashboard (`src/agency_audit/web/`), made in
[FigCraft](https://github.com/storytold/figcraft) 0.21: `agency-audit.figcraft`
is the source; the PNG files are exports of its frames. Open the source in
FigCraft to read sizes, spacing and colours; edit it there and export the
changed frames again.

| File | Shows |
|---|---|
| `foundations.png` | Text styles |
| `components.png` | Components: score badge, status, platform tag, In Real Estate Radar tag, button, filter trigger, search field, navigation tab, dropdown option, website table header and row, stat card, Audited card, user, user menu, alert, sign-in card, detail row, Real Estate Radar card, Rejected tag, checkbox, text field, earlier review, earlier reviews, rejection form |
| `sign-in.png` | The sign-in page |
| `sign-in-messages.png` | The sign-in card after a sign-out, at the end of a session, after a cancelled and after a failed sign-in |
| `user-menu.png` | The top bar with the user menu open |
| `website.png` | `/website/{id}` of a website in Real Estate Radar, down to its cities |
| `website-radar-states.png` | The Real Estate Radar card: to review, included, included before reviews were recorded, not audited |
| `website-rejecting.png` | `/website/{id}` with the rejection form open and filled in |
| `website-rejected.png` | `/website/{id}` of a rejected website with an earlier review |
| `website-rejection-form.png` | The rejection form: without a reason, "Other" without a text, after a failed save, after "Change" |
| `website-rejection-states.png` | The Real Estate Radar card: rejected before the first audit, rejected by a colleague in the meantime, after "Withdraw" |
| `websites.png` | `/websites` with a filter set |
| `websites-platform-filter.png` | `/websites` with the Platform filter open |
| `websites-in-radar-filter.png` | The In Real Estate Radar filter, open |
| `overview.png` | `/` |
| `overview-no-tick-finished.png` | `/` when no tick has finished for 2 hours |
| `overview-refresh-failed.png` | The alert above the stat cards after a failed places refresh |
| `overview-refresh-retry-queued.png` | The refresh alert after "Retry at the next tick" |

Figures and names in the frames are sample values.

## Colours

The FigCraft variables, one CSS custom property each.

| Variable | Value | Use |
|---|---|---|
| `bg/canvas` | `#F6F7F9` | Page background |
| `bg/surface` | `#FFFFFF` | Cards, tables, the top bar |
| `bg/sunken` | `#F1F3F5` | Table header rows, bar tracks |
| `bg/hover` | `#F3F5F7` | Hovered rows and options |
| `border/default` | `#E3E6EA` | Card and row borders |
| `border/strong` | `#CDD2D8` | Inputs, secondary buttons; websites that wait for their audit |
| `text/primary` | `#111827` | Body text, figures |
| `text/secondary` | `#4B5563` | Labels, subtitles |
| `text/muted` | `#5F6673` | Captions, table header labels |
| `text/on-accent` | `#FFFFFF` | Text on the accent colour |
| `accent/default` | `#0F766E` | Links, primary buttons, set filters, the active tab |
| `accent/hover` | `#115E59` | Hovered primary buttons and links |
| `accent/soft` | `#E6F4F2` | Background of a set filter, supported platform tag |
| `score/high`, `score/high-soft` | `#157A3B`, `#E7F6EC` | Score 50 and above |
| `score/mid`, `score/mid-soft` | `#B45309`, `#FEF3E2` | Score 20 to 49 |
| `score/low`, `score/low-soft` | `#B91C1C`, `#FDECEC` | Score below 20; errors |
| `status/info`, `status/info-soft` | `#1D4ED8`, `#E8EFFD` | Auditing; a queued action |
| `nav/bg`, `nav/text`, `nav/active-bg` | `#FFFFFF`, `#4B5563`, `#EEF1F4` | Top bar |

Every pair of text and background colour in the frames has a contrast of at
least 4.5:1 (FigCraft `design.audit`).

## Type

Inter, in four faces: Regular, Italic, SemiBold, Bold.

| Style | Size / line height in px | Weight |
|---|---|---|
| Title/Page | 24 / 32, letter spacing -0.2 px | SemiBold |
| Title/Section | 16 / 24 | SemiBold |
| Body/Default | 14 / 20 | Regular |
| Body/Strong | 14 / 20 | SemiBold |
| Body/Small | 13 / 18 | Regular |
| Body/Caption | 12 / 16 | Regular |
| Label/Caps | 11 / 16, upper case, letter spacing 0.6 px | SemiBold |
| Figure/Large | 28 / 36, tabular figures, letter spacing -0.4 px | SemiBold |

Spacing is a multiple of 2 px; corner radii are 4, 6, 8 or fully round.

## Rules

- Navigation is a top bar with tabs: Overview, Countries, Websites, Website
  identity; API docs and the name of the signed-in user on the right. The name
  opens the user menu, with "Sign out".
- The sign-in page has no top bar. Its text names no feature of the dashboard,
  so that a new feature does not change it.
- A page is a title, a one-line subtitle, then cards on the canvas colour.
- The dashboard speaks of websites in Real Estate Radar (a website with a Phorge
  task), never of scraping.
- A form opens in the card of its button, in place of the buttons, so that the
  rest of the page stays readable. Its messages stand above its buttons; a
  message about one field stands below that field.
- Rejected is grey, not red: red is for errors and low scores.
- Websites: every filter is a dropdown in one bar above the table; a set filter
  shows its value in the accent colour. The Platform filter is a checkbox list
  grouped by support (supported, detected but not supported, no platform), with
  a search field, a count per platform and "Select all" per group. Every filter
  is in the query string, so a filtered view is a link. A click on a column
  header sorts by it; Score, highest first, is the default.
- Overview: a failed places refresh shows as an alert with a "Retry at the next
  tick" button; progress is the city coverage per country (cities with a website
  in Real Estate Radar) against its target of 20 %.
- Overview: an alert says since when no tick has finished, once that is 2 hours
  ago. The date of the last audit does not trigger it: that date is also old
  when no website is due. The alert has no button, because the dashboard cannot
  start a tick.
- The bar of the Audited card shows the audited, failed and waiting websites as
  parts of the websites discovered. The card leaves out the time of the last
  audit, which "Recently audited websites" shows.
- "Recently audited websites" lists failed audits too, so that a tick whose
  audits all fail does not look like a tick without audits.
