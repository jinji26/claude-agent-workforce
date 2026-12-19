# CLAUDE.md

Guidance for Claude Code working in this repository.

## What this is

A workforce of Claude Code subagents, defined in `.claude/agents/`. The main
session acts as the coordinator: it hands work to the agents below and
combines their results. Subagents do not spawn other subagents.

## Agents

| Agent | Role | Edits files? |
|---|---|---|
| `planner` | Turns a request into an ordered plan | No |
| `implementer` | Makes the change for one plan step | Yes |
| `reviewer` | Checks the diff for bugs and rule breaks | No |
| `tester` | Writes and runs tests | Yes |
| `docs-writer` | Keeps docs in step with changes | Yes |

## Default workflow

1. `planner` produces a plan; confirm it with the user if the scope is large.
2. `implementer` works through the plan one step at a time.
3. `tester` adds or runs tests for the change.
4. `reviewer` reviews the diff; fix confirmed findings, then re-review.
5. `docs-writer` updates docs if behaviour or setup changed.

Small, single-file tasks can skip straight to step 2.

## Rules

- This repository is public: never commit secrets, tokens or private data.
- Never disable or skip tests to get a green run.
- Keep each agent file focused on one role; add a new agent rather than
  overloading an existing one.
