---
name: refine-user-story
description: >-
  Refine a user story of agency-audit until it is ready for planning: settle its
  open points, the user flow, the FigCraft design and the text in Phorge.
---

# Refining a user story

A story is ready when no decision is open, the developer has approved the user
flow and the designs, the designs are on `master`, and Phorge holds the approved
text. Its implementation tasks come later, with the skill `plan-phorge-tasks`.

1. **Collect the open points.** Read the story, its parent with the decisions
   and open remarks, the stories that depend on it, and the code it changes.
   List every point that is open or only assumed.
2. **Settle them** with the skill `grilling:grilling`. Points that an earlier
   decision, a later story or the existing behaviour of the code settles are not
   asked; list them with their outcome for confirmation in step 3.
3. **Write the user flow**: a table of the states with what each shows and
   offers, then every action with what it stores, then every error case with its
   literal message. Include a colleague who acts in the meantime and a session
   that ends. The developer approves it.
4. **Design every state and error case** with the skill `dashboard-design`.
   After approval, open the pull request with the designs and ask the developer
   to merge it.
5. **Update Phorge.** Show the new text of the story, and the changes in every
   other story that a decision affects, before you store them. The story keeps
   the sections of T1560 (`pha_task_get`) and links the PNG files.
