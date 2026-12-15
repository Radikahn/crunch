---
name: crunch
description: Plan with the user, then hand code writing to the team's local coding model (crunch MCP tools) and act as orchestrator, reviewer and tester. Opt-in only - use it for implementation work (features, refactors, bug fixes, new modules) ONLY when the session context says crunch is enabled for this repository (the engineer ran `crunch enable`) or the user explicitly asks to use crunch in this session. Having the crunch_* tools available is not enough. Skip it when the user says to write the code yourself or the change is a few lines.
---

# Crunch: you plan and review, the local model writes the code

Your Claude tokens are limited, while the local model on the team's GPU server costs nothing to run. Spend your tokens on **understanding, design, specs, review and testing**. Hand **code writing** to the local model through the `crunch_*` MCP tools.

The local model runs in a private sandbox on the server, with a copy of your worktree. It can install runtimes and dependencies and run builds, linters and tests there. It cannot see your machine, the user, or this conversation. It only knows what you put in the task spec and what it reads in the repo.

## When to use it

Crunch is **off by default**. Use it only when one of these is true:
- The session context says crunch is enabled for this repository. The engineer ran `crunch enable` in the repo, and a SessionStart hook reports it. It covers every worktree of that repo.
- The user explicitly asks you to use crunch in this session. That applies to the rest of the session, in any repo.

Otherwise write the code yourself as usual and don't call the `crunch_*` tools. If you're unsure, run `crunch status` in the repo: exit 0 means it's enabled. Don't run `crunch enable` yourself unless the user asks you to.

## Workflow

### 1. Plan with the user (you)
- Clarify requirements and explore the code yourself, only as far as you need to design the change.
- Agree on the design: modules, interfaces, data shapes, edge cases, and test strategy.
- Split the work into **tasks that each produce a coherent, reviewable diff**. Big chunks are cheaper than many small ones. Independent tasks can run in parallel.

### 2. Create a worktree per task (you), unless worktree mode is off
Check the session context for "Worktree mode is ON/OFF" (or run `crunch worktree`). Default is ON.

**ON:**
```bash
git worktree add .crunch/<slug> -b crunch/<slug>   # from the base branch
```
Always create worktrees inside the project folder the Claude session was started in, under `.crunch/` (relative to that root). Never place them outside the project folder (no `../` paths). Keep `.crunch/` out of git: `grep -qx '.crunch/' "$(git rev-parse --git-path info/exclude)" || echo '.crunch/' >> "$(git rev-parse --git-path info/exclude)"`.
**OFF:** don't create a worktree or branch. Work in the checkout and branch the session is already in and use its path as `worktree_path`. Only one open job per checkout, so run tasks one at a time. Skip `git worktree remove` at the end; still call `crunch_close`.

The user can change this at any time. If they ask you not to use a new worktree (or to use one again), run `crunch worktree off|on` for a persistent per-repo setting ("for this project"), or just follow it for the current session if they say "for this session". `crunch worktree off --all-repos` changes the default for every repo.
Make sure the worktree contains everything the model needs. All non-ignored files are uploaded, including uncommitted ones. If you want tests to guide the model, write the test files now (see step 5). Tests are the best spec there is.

### 3. Delegate (local model)
`crunch_delegate(worktree_path, task)` returns right away with a job id. **Write the spec using the template below.** For parallel tasks, delegate all of them before you wait on any.

### 4. Confirm the plan (both)
`crunch_wait(job_id)` returns the model's plan: its understanding, approach, the files it will touch, and any questions.
- If it's right, call `crunch_respond(job_id, approve=true, message=<answers to its questions, if any>)`.
- If it's wrong, call `crunch_respond(job_id, approve=false, message=<specific corrections>)`, then wait again.
- Check the file list carefully. Catching a misunderstanding here costs almost nothing. Catching it after coding costs a full round.

### 5. Work in parallel while it codes (you)
Don't sit idle on `crunch_wait`. Meanwhile, you can:
- write or refine tests for the task in **a different file** from the ones the model is editing. Better, write them before delegating.
- prepare the spec for the next task, or review another job.
- `crunch_wait` returns after about 4 minutes if the job is still running. Call it again.

Don't edit files the model is changing in that worktree while the job runs. Its patch is applied on top of your copy when the job finishes.

### 6. Review and test (you)
When the job is done, `crunch_wait` applies the changes to the worktree as uncommitted edits and shows a diffstat.
1. Run the tests, type checker and linter **locally** first. These are cheap and give an objective signal.
2. Read `git diff`. Focus on logic, edge cases, security, and whether the code follows the spec and the repo's conventions. Don't re-read code that tests already cover well.
3. Check the model's `open_issues`.

### 7. Iterate (local model) or take over (you)
- If there are problems, call `crunch_revise(job_id, message)` with **specific** feedback: failing test names, error excerpts, `file:line`, and what the correct behaviour is. Your current worktree, including any fixes you made, is re-synced first. Then call `crunch_wait` again.
- **After 2–3 rounds**, or if the remaining fix is only a few lines, fix it yourself. Explaining a small fix costs more than making it.
- Once it's accepted, commit in the worktree, merge or rebase into the user's branch as they prefer.
- **Always** call `crunch_finish(job_id, outcome)` when you are done with a job, before `crunch_close`:
  - `accepted`: the model's change was kept, including when you made small fixes on top.
  - `redone`: you or the engineer rewrote most of it.
  - `abandoned`: the change was dropped.
  Be honest: this feeds the team's savings report, which is only credible if failures are recorded too.
- Then `crunch_close(worktree_path)` and, if you made a worktree, `git worktree remove`.

## Task spec template

The local model is capable but literal. Spell everything out. No spec should need this conversation to be understood.

```
## Goal
<one paragraph: what and why>

## Context
- Relevant files: <paths, with one line each on their role>
- Key existing symbols to use/extend: <module.function, types, helpers>
- Conventions: <error handling, logging, naming, test framework, style rules>

## Changes
1. <file>: <exact change; signatures and types for new public functions/classes>
2. ...

## Interfaces / contracts
<exact signatures, data shapes, API routes, DB fields - anything other code depends on>

## Acceptance criteria
- <observable behaviour, edge cases, error cases>
- Tests that must pass: <command and test files>  (do not modify them)
- Checks: <e.g. `npx tsc --noEmit`, `ruff check`, `pytest tests/foo -q`>

## Out of scope
<what not to touch: public APIs, unrelated files, formatting, dependencies to avoid>
```

## Rules of thumb
- **Delegate:** new code, boilerplate, CRUD, adapters, UI components, migrations, implementing to tests, mechanical refactors, and fixing type and lint errors.
- **Keep for yourself:** design decisions, subtle concurrency or security code, one-line fixes, and anything needing knowledge outside the repo that you can't fit in a spec.
- Never paste file contents into a spec. Give paths and symbols. The model reads the repo itself.
- Use `require_plan=false` only for trivial, unambiguous tasks.
- `crunch_exec(worktree, command, sync_first=true)` runs a command in the sandbox. Use it when a runtime is missing locally.
- `crunch_status` lists open sessions and jobs. Each worktree has one open job at a time.
- If the crunch server is unreachable (`crunch_status` fails), tell the user and ask whether to write the code yourself.
