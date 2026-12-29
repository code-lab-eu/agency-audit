---
name: implement-dashboard-page
description: >-
  Implement a page of the agency-audit dashboard from its design: change a
  template in src/agency_audit/web/templates/ or dashboard.css, and compare the
  rendered page with its PNG file in docs/design/.
---

# Implementing a dashboard page

The page is done when it matches its PNG file in `docs/design/`, side by side.
Tests assert the content of the HTML; only this comparison shows a missing logo,
a wrong colour or 24 px where the design has 32 px.

## Steps

1. **Find the design.** The file table of `docs/design/README.md` names the PNG
   file of each page and state; its other sections hold the colours, type,
   spacing and rules. A change without a design gets one first, with the skill
   `dashboard-design`.

2. **Implement the page** with the custom properties of `dashboard.css`, one for
   each FigCraft variable.

3. **Render each state that the change touches**, with the sample values of its
   PNG file as `context`, so that a difference is a difference in the design:

   ```sh
   uv run --extra dev python .agents/skills/implement-dashboard-page/render.py \
     overview.html /tmp/overview_context.py /tmp/overview.png
   ```

   `overview_context.py` defines the dict `context`: the values that the route
   passes to the template.

4. **Compare the two images** part by part: top bar, title, each card, each
   table. Look at position, size, spacing, type and colour. Both have 2 image
   pixels per CSS pixel; measure a doubtful distance in crops of both, made with
   `magick <file> -crop <width>x<height>+<x>+<y> +repage <crop>`.

5. **Correct each difference**, render again, and repeat until every remaining
   difference has a reason, such as a sample value. Name the remaining ones, and
   the differences found outside the change, in the pull request.
