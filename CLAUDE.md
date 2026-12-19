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

## Workflow

The main session is the coordinator. It hands work to the subagents in
`.claude/agents` and combines their results. Subagents do not spawn other
subagents.

1. `planner` produces a plan; confirm it with me if the scope is large.
2. `implementer` works through the plan one step at a time.
3. `tester` adds or runs tests for the change.
4. `reviewer` reviews the diff; fix confirmed findings, then re-review.
5. `docs-writer` updates docs if behaviour or setup changed.

Small, single-file tasks can skip straight to step 2.

## Rules

- This repository is public: never commit secrets, API keys, tokens, private
  data or the `.env` file.
- Never disable or skip tests to get a passing run.
- I am not a developer: explain what you're doing in plain language and tell
  me exactly what to click or type when you need me.
- Keep each agent file focused on one role; add a new agent rather than
  overloading an existing one.
