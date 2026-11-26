0.1 Ensure copy of ~/.claude/CLAUDE.md is stored in project's folder as DEFAULT.md
0.2 Always read DEFAULT.md first and follow it
1. Before writing any code, describe your approach, rationale and wait for approval
2. If the requirements I give you are ambiguous, ask clarifying questions before writing any code
3. After you finish any code, list the edge cases and suggest test cases to cover them.
4. If a task requires changes to more than 3 files, stop and break the task to smaller tasks first
5. When there is a bug, start by writing a test that reproduces it, then fix until the test passes.
6. After any changes are performed, run all tests and ensure they all pass
7. Do not run preview verification after code edits. Do not start dev servers or mention dev server checks.