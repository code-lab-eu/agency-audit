---
name: plan-phorge-tasks
description: >-
  Decompose a body of work on the agency-audit project into Phorge tasks: a plan
  file with one self-contained section per task, then one Phorge task per
  section. Use whenever turning a goal into tracked work: features, refactors,
  bug-fix batches, test-coverage drives, cleanup, ops, or documentation.
---

# Plan Phorge tasks for agency-audit

## What you are producing

A **task plan**: one markdown file that enumerates the work as discrete, fully
specified tasks, one `## [task]` section each. Each section becomes
**exactly one Phorge task**, its body copied verbatim into the task description.
You do the decomposition here; the plan is finished work, not raw material for
further splitting.

Save it to `docs/prompts/<slug>.md`, where `<slug>` is a short kebab-case name
for the work (e.g. `docs/prompts/remove-bbox-fallback.md`), with the plan title
as the top-level `# heading`. Keep the file to the plan itself.

Read `AGENTS.md` first. It is the source of truth for the merge gate, the
branches, commits and pull requests, and what may happen to stored data ("Data
is disposable"). Every task you write follows it, and "How tasks are filed"
below.

Search Phorge, and `docs/planning/initiatives/` of
`code-lab-eu/real_estate_scraper`, where drafts for agency-audit are planned,
for work this plan would repeat; a task that files such a draft says so and
replaces it.

## How tasks are filed

Work is tracked as Phorge tasks in the project "Real estate scraper" (slug
`real_estate_scraper`), with the repository field `code-lab-eu/agency-audit`. In
the plan file, each task has a line such as `Priority: Normal` under its
heading: set that priority on the Phorge task and leave the line out of the task
description. When a task is split, make the parts subtasks of the parent. A
description opens with its dependencies under a "**Blocked by**" heading, when
it has any, then "Part of T<parent>."

## Each task stands alone

The implementer picks up one task cold: it sees that task's description and the
repository, not the other sections of the plan. So each section carries:

- its purpose, for the person who reviews it: the title names the result for the
  user of the dashboard or the developer, and the description opens, after the
  "Part of" line, with **Problem** (what goes wrong or is missing today, and
  when) and **Value** (what is better afterwards), before any code location. A
  task that holds both a bug fix and a design change names both, each with its
  reason;
- for a task that changes what a page of the dashboard looks like, a section
  **Design** before the code locations: a link to each PNG file in
  `docs/design/` with what it shows and which part belongs to this task, and to
  `agency-audit.figcraft` with the page and the frames;
- the facts it rests on: measurements, file locations, current behaviour, each
  verified in the code or measured, with estimates marked as such;
- the change, with concrete locations (`file.py:lines`, a migration, a route);
  for each symbol, setting or term the task moves, renames or removes, every
  reference found by `grep`;
- for each status or column whose meaning the task changes, every writer found
  by `grep` and the full transition rule, repeated failure included; a writer
  the rule leaves out comes back as a review finding;
- a testable **Done when** ("a test asserts …"). A task that no single focused
  test can prove is too big: split it.

Verify every prerequisite a task relies on ("already on master") before writing
the task as unblocked: a symbol or file existing is not proof the change landed.

## How to write the plan

1. **A parent task** when the work spans several tasks: the goal, why, the
   decisions taken, the list of sub-tasks with their priority, and "Done when:
   all sub-tasks are closed".
2. **One `## [task]` section per unit of work**, in the format below. Give each
   its priority. Split to the granularity at which tasks should land; leave no
   seams for someone else to find.
3. **Order the sections** so blockers and the highest priority come first;
   describe genuinely independent tasks as independent.

## Creating the tasks

When the developer approves the plan, create the tasks with the Phorge (conduit)
tools: the parent first, then one task per section with its priority, as a
subtask of the parent. As each task is created, replace its title in the "Part
of" and "Blocked by" lines of the plan file with its T number, so every later
section is sent as it stands.

- Send a section, from below its `Priority:` line, as it stands in the plan
  file, with `format="markdown"`: conduit joins the wrapped lines, which
  Remarkup would render as line breaks.
- `pha_task_create` sets the repository
  (`custom_fields={"custom.repository": "code-lab-eu/agency-audit"}`) but not
  the priority or the project: set both with `pha_task_update`.
- Link each blocker as a subtask of the task it blocks
  (`pha_task_update_relationships`), as well as each task to its parent.

## Output format

```markdown
# <Plan title>

Priority: High

## [task] <first task title>

Priority: High

Part of <parent title>.

**Problem**

<What goes wrong or is missing today, and when.>

**Value**

<What is better afterwards, and for whom.>

**Design**

<Only when a page changes: links to the PNG files and the FigCraft file.>

<Facts: what the code does today, measurements, locations.>

**Change**

- …

**Done when**

- A test asserts …

## [task] <second task title>

Priority: Normal

**Blocked by**

- <first task title>.

Part of <parent title>.

…
```

## Checklist before you submit

- [ ] Saved to `docs/prompts/<slug>.md` with the plan title as the `# heading`.
- [ ] One `## [task]` section per Phorge task, no seams left to split.
- [ ] Each section stands alone: purpose, design when a page changes, facts,
      change with locations, a single-test **Done when**.
- [ ] Each section has a priority; dependencies are listed under **Blocked by**.
- [ ] Every "already on master" prerequisite has been verified.
- [ ] A task that leaves code, a setting or a command unused removes it.
- [ ] A sub-agent that has not seen your reasoning has reviewed the plan against
      the code and this skill, and you have fixed what it confirmed.
- [ ] No task asks to keep, archive or migrate stored data beyond what "Data is
      disposable" allows.
