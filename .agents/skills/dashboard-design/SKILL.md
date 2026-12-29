---
name: dashboard-design
description: >-
  Design or change a page of the agency-audit dashboard in FigCraft: the design
  file, its components, the design audit, the copy and the export into
  docs/design/.
---

# Designing the dashboard in FigCraft

The design is `docs/design/agency-audit.figcraft`. `docs/design/README.md` holds
its colours, type, spacing and rules; read it first. A new page reuses them and
the components of the page Components.

## Steps

1. **Open the file.** The FigCraft MCP server reads and writes only under its
   automation roots
   (`figcraft-cli mcp --automation-read-root … --automation-write-root …`);
   `agent_folders` names them. Copy `docs/design/agency-audit.figcraft` into the
   write root and open it there.
2. **Take the figures from production.** Sample values come from the
   agency-audit MCP server (`get_country_progress`, `get_stats`), so the frames
   show realistic counts and lengths.
3. **Build from components.** Place every repeated element with
   `instance.create` from the page Components, and bind every colour to a
   variable (`fill: {"$var": "accent/default"}`). A new repeated element becomes
   a component on that page first. `create_node` with nested `children` builds a
   whole card in one call.
4. **Check the copy against AGENTS.md.** The dashboard speaks of websites in
   Real Estate Radar, never of the mechanism that brings their listings there
   (scrapers, feeds). Every label, menu group and message follows this; a
   promise of time names no clock time ("within the hour"). A text tells the
   reader something that the controls and the other cards of the page do not
   show; leave out every other text.
5. **Audit.** `design.audit` on the page reports no high finding and no contrast
   finding. The file is configured for a 2 px grid and radii 4, 6, 8 and 999.
6. **Export.** `file.export {ids, format: "png", scale: 2, path}` for each
   changed frame and each state shown on its own (an open menu, an alert after
   its action); the target folder must exist. Copy the PNG files and the saved
   `.figcraft` file into `docs/design/`, and give each new PNG a row in the file
   table of `docs/design/README.md`, with any new colour, style or rule.

The page is done when the developer has approved it; its implementation is
planned with the skill `plan-phorge-tasks`.

## FigCraft gotchas

- The built-in Inter has Regular, Italic, SemiBold and Bold; no Medium.
- Delete a layer with `edit.delete`.
- A border on one side: `strokeTopWeight` (and Right, Bottom, Left);
  `strokeSides` alone changes nothing.
- A page from a copy: `edit.duplicate {map: true}` the frame, `page.add`, then
  `node.reparent` the copy to the new page.
- `instance.setProperties` sets a component property, such as the variant of a
  nested tab (`State`).
