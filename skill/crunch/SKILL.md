---
name: crunch
description: Plan with the user, then hand code writing to the team's local coding model (crunch) through a crunch-driver subagent that delegates, reviews and records each job. Opt-in only - use it for implementation work (features, refactors, bug fixes, new modules) ONLY when the session context says crunch is enabled for this repository (the engineer ran `crunch enable`) or the user explicitly asks to use crunch in this session. Having the crunch_* tools available is not enough. Skip it when the user says to write the code yourself or the change is a few lines.
---

# Crunch: you design and evaluate, the local model writes the code

Your tokens go furthest on understanding, design, specs and judgement. Code writing goes to the local model on the team's GPU server, which runs in a private sandbox with a copy of the worktree. It can install runtimes and run builds and tests there. It cannot see your machine, the user or this conversation: it only knows the spec and the repo.

What makes this cheap or expensive is not the code: it's your turns. Every tool call you make in this session re-reads the whole conversation. So this session plans and decides; a **crunch-driver** subagent, started with a small fresh context, does all the delegating, waiting and reviewing, and reports back in a few lines.

## When to use it

Crunch is **off by default**. Use it only when one of these is true:
- The session context says crunch is enabled for this repository (`crunch enable`, reported by a SessionStart hook). It covers every worktree of that repo.
- The user explicitly asks you to use crunch in this session. That applies to the rest of the session, in any repo.

Otherwise write the code yourself as usual. If you're unsure, run `crunch status` in the repo: exit 0 means it's enabled. Don't run `crunch enable` yourself unless the user asks you to.

## Workflow

### 1. Plan with the user (you)
This is the work you're here for; do it properly.
- Clarify requirements and explore the code as far as the design needs.
- Agree on the design: modules, interfaces, data shapes, edge cases, error handling.
- Decide how it will be verified: the **test cases** (behaviour, written as cases, not code) and the **checks** (commands that must pass).
- Split the work into tasks that each produce one coherent, reviewable diff. Bigger tasks are cheaper than many small ones. Independent tasks can run in parallel.

### 2. Write the spec (you)
Use the template below. Don't write the tests or the code yourself: the test cases are the spec, and the local model turns them into tests that the driver reviews before any implementation starts.

### 3. Hand it to a crunch-driver (subagent)
Start one `crunch-driver` subagent per task (the Agent tool, `subagent_type: "crunch-driver"`), with this prompt:

```
Project: <absolute path of the project the session started in>
Slug: <short-task-name>            (worktree mode ON; write "in place" when it is OFF)
Commit message: <one line>

<the spec, from the template below>
```

The prompt is the only copy of the spec: the driver hands it to crunch by reference instead of typing it out again, so keep these three lines first and the section headings as in the template.

- Worktree mode: check the session context for "Worktree mode is ON/OFF" (or run `crunch worktree`). ON (the default): give a slug; the bridge creates `.crunch/<slug>` on branch `crunch/<slug>`. OFF: "in place", one task at a time.
- Run drivers in the background when the user wants to keep working with you; start parallel tasks together.
- Don't call the `crunch_*` tools in this session yourself, and don't poll the driver.

### 4. Act on the report (you)
The driver's report starts with `job <id>: <outcome>` and lists only what needs you: checks, where the change is (usually branch `crunch/<slug>`, committed), and anything to decide. The checks it reports were run by the gateway on the final code, and the driver reviewed the diff: don't run them again, inspect git or re-read the diff unless the report flags a problem. Every turn here re-reads this whole conversation, which by now is the most expensive context in the session. Tell the user, and merge or rebase into their branch as they prefer. If a task came back `redone` or `abandoned`, re-plan it with the user: a better spec usually fixes it; writing it yourself is the last resort.

If the crunch-driver agent isn't available (older install), follow its steps yourself (`~/.claude/agents/crunch-driver.md`, or the crunch_* tool descriptions) and keep your own turns to the minimum.

## Spec template

The local model is capable but literal. No spec should need this conversation to be understood.

```
## Goal
<one paragraph: what and why>

## Context
- Relevant files: <paths, with one line each on their role>
- Key existing symbols to use/extend: <module.function, types, helpers>
- Conventions: <error handling, logging, naming, test framework, style rules>

## Changes
1. <file>: <the change; signatures and types for new public functions/classes>
2. ...

## Interfaces / contracts
<exact signatures, data shapes, API routes, DB fields - anything other code depends on>

## Test cases
- <behaviour: given / when / then, including edge and error cases; one per line>

## Checks
- `<a command that must pass in the sandbox, e.g. uv run pytest -q tests/test_x.py>`
- `<one per bullet, in backticks, e.g. npx tsc --noEmit>`

## Scope
- `<a glob of files this task may change, e.g. src/orders/>`
- `<one per bullet, in backticks, e.g. tests/test_orders*.py>`

## Out of scope
<what not to touch: public APIs, unrelated files, formatting, dependencies to avoid>
```

## Rules of thumb
- **Delegate:** new code, boilerplate, CRUD, adapters, UI components, migrations, mechanical refactors, implementing to tests, fixing type and lint errors.
- **Keep for yourself:** design decisions, subtle concurrency or security code, one-line fixes, and anything that needs knowledge you can't fit in a spec.
- Never paste file contents into a spec. Give paths and symbols; the model reads the repo itself.
- Checks are what let the gateway send failures back to the model without you. Give every task at least one: the test command for its test cases, plus the type checker or linter if the repo has them.
- If the crunch server is unreachable (`crunch status`), tell the user and ask whether to write the code yourself.
