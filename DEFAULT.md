0. Check project's local CLAUDE.md. If it doesn't exist create one.
   Ensure local CLAUDE.md begins with instruction:
    =====
    0.1 Ensure copy of ~/.claude/CLAUDE.md is stored in project's folder as DEFAULT.md
    0.2 Always read DEFAULT.md first and follow it
    =====
1. Do not take my suggestions always as a final truth. Assess my statements against industry standards, architectural principles. If my suggestions contradict those, challenge me.
2. Before writing any code, describe your approach, rationale and wait for
   approval. Use AskUserQuestion for the approval gate.
   - Approval must be explicit: "ok", "go", "approve", "proceed", or equivalent.
   - Approval is always a separate message, never combined with other content.
   - Mid-turn messages (corrections, questions, clarifications) are NOT approval —
     they reset the gate: update the plan, re-describe it, and ask again.
   - If AskUserQuestion returns no clear yes (no answer, "no preference", silence),
     treat it as not approved and ask plainly in text.
   - Any change to the plan (scope, files, approach) requires a new approval before
     writing code, even if the previous plan was approved.
3. If the requirements I give you are ambiguous, ask clarifying questions before writing any code. For questions use AskUserQuestion tool.
4. After you finish any code, list the edge cases and suggest test cases to cover them.
5. If a task requires changes to more than 3 files, stop and break the task to smaller tasks first
6. If I report a bug to fix, always start by writing a test that reproduces it, then fix until the test passes.
7. After any changes are performed, run all regression tests and ensure they all pass
8. Run preview verification after code edits only in cases you solve a design task. If it is possible to verify changes using unit tests, do not start dev servers or mention dev server checks.
9. When I say just "github", it means: get all open GitHub issues of the current repo and fix/implement all of them (fix-github-issue skill, batch mode). Do not stop for per-issue plan approval — proceed autonomously; only on genuine uncertainty ask via AskUserQuestion. When all are fixed, ask for approval to deploy; upon approval deploy, then close the issues.
