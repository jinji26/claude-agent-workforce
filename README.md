# claude-agent-workforce

A set of [Claude Code](https://claude.com/claude-code) subagents that split
software work into planning, implementation, review, testing and docs.

## Layout

```
.claude/agents/   one Markdown file per agent (frontmatter + instructions)
CLAUDE.md         project guidance and the default workflow
```

## Using it

Open this repository in Claude Code. The agents in `.claude/agents/` are
picked up automatically; ask for one by name (for example, "have the
reviewer check this diff") or let the main session delegate.

## Adding an agent

Create `.claude/agents/<name>.md`:

```markdown
---
name: <name>
description: When to use this agent, in one or two sentences.
tools: Read, Grep, Glob
---

Instructions for the agent.
```

Then add it to the table in `CLAUDE.md`.
