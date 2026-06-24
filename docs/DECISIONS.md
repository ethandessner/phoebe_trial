# DECISIONS

A background **coding** agent that lives in iMessage. You text a Linq number, an
agent picks up the work, runs in the background, and texts you back a PR link —
or a question if it's blocked. Inspired by Ramp's background agent (async,
prompt-queued, comes back when it has something) and Poke (the agent lives in
your texts).

**Scope is coding only.** No calendar / email / "book a flight" assistant
features — those are explicitly out.

## Architecture (Modal-only)

```
 iMessage (Linq)                     Single Modal App
┌──────────┐  webhook    ┌───────────────────────────────────────────┐
│ you text │ ──────────► │ webhook_linq  (FastAPI web endpoint)        │
│ the #    │             │   • normalize {handle, text}                │
│          │ ◄────────── │   • route by status, reply via Linq         │
└──────────┘  Linq API   │   • run_task.spawn(...) for new work        │
                         │                                             │
                         │ run_task  (spawned, long-running)           │
                         │   • clone repo + `opencode serve`           │
                         │   • drain promptQueue between turns         │
                         │   • ask_user -> awaiting_input              │
                         │   • commit -> PR -> text the link           │
                         └───────────────────┬─────────────────────────┘
                                             │ reads/writes
                                     ┌────────▼────────┐      git push
                                     │   modal.Dict    │   ────────────► GitHub
                                     │  (all state)    │                 (PR)
                                     └─────────────────┘
```

Two functions in one Modal app, sharing one `modal.Dict`:

- **`webhook_linq`** — a Modal FastAPI endpoint; this is the URL pasted into Linq
  as the inbound webhook. It returns instantly by `.spawn()`-ing the worker, so a
  long coding task never blocks message intake.
- **`run_task`** — a long-running Modal function that runs OpenCode inside its
  container, does the coding, and opens the PR. It reads the `Dict` directly to
  drain queued prompts and to pick up answers.

## Why Modal-only

The earlier sketch had a Cloudflare Worker + Durable Object as the control plane.
We collapsed it into Modal because:

- **One provider, one deploy** — fewer accounts to wire under a sub-day timebox.
- **No inter-service HTTP** — the webhook and the worker share one `modal.Dict`,
  so prompt-queue draining and answer-passing are just reads/writes, not callback
  routes between planes.
- Modal already had to exist (it's where OpenCode runs), so the webhook +
  `modal.Dict` for state come essentially for free via a web endpoint.

Cloudflare Workers/DOs were never required by the spec or the articles — the spec
says "anything goes." DOs were only ever a candidate. Modal-only wins on
simplicity for the timebox.

## State — the `modal.Dict`

One Dict named `phoebe-agent-state`, keyed by iMessage handle:

```python
state[handle] = {
    "status":      "idle" | "running" | "awaiting_input" | "done" | "failed",
    "promptQueue": [str, ...],   # texts that arrived while a task was running
    "answers":     [str, ...],   # replies to ask_user questions
    "repo":        str | None,   # target repo for this conversation
    "history":     [ {role, text}, ... ],
}
```

### Status state machine

| status           | inbound text means…            | action                                                   |
|------------------|--------------------------------|----------------------------------------------------------|
| `idle`           | a new coding task              | status→`running`, reply "on it", `run_task.spawn(...)`    |
| `running`        | steer the in-flight task       | append to `promptQueue`, reply "queued (N pending)"       |
| `awaiting_input` | an answer to the agent's question | push to `answers`, reply "got it, continuing"         |
| `done`/`failed`  | likely a new task              | treated as `idle`                                        |

### Prompt queuing (the Ramp differentiator)

While `run_task` runs, new texts append to `promptQueue`. Between OpenCode turns
the worker drains the queue and injects those prompts into the live session, so
you can steer mid-flight without restarting.

### Interrupts (when to come back to you)

`run_task` only texts mid-task when blocked on a decision only you can make
(ambiguity, irreversible/destructive action, missing detail) — via an `ask_user`
tool. It sets `awaiting_input`, texts the question, and polls `answers` for your
reply. Policy: proceed on reasonable assumptions; interrupt only for genuine
blockers.

## Stubbed vs. real (current state)

| Component | Status |
|-----------|--------|
| App + image skeleton, `modal.Dict`, session helpers | **real (scaffold)** |
| `webhook_linq` endpoint + payload normalization | **stub** — returns echo; no routing yet |
| Status-based routing + replies | **stub** — table above not yet wired |
| `run_task` OpenCode → PR pipeline | **real** — clone → `opencode run` → branch/commit/push → `gh pr create` |
| Prompt-queue draining (Prompt 4) | **real** — between OpenCode turns, drains queue and injects into the same session via `opencode run -s <id>`; verified (PR with both initial + queued edits) |
| `ask_user` interrupts (Prompt 5) | **real** — agent emits `NEED_INPUT:`, worker sets `awaiting_input`, texts the question, polls `answers`, resumes same session; verified (answer landed in file) |
| Inbound webhook parse + status router + my-handle filter | **real** — tested via curl |
| `linq_send` outbound | **real** — Linq Partner API `POST /api/partner/v3/chats` (201 confirmed) |
| Live status dashboard | **real** — Modal ASGI app (`ethan-dashboard`), Tailwind+DaisyUI: status, current task, live file-edit activity (streamed), queue, pending question, last PR, **iMessage-style conversation bubbles** (from `history`) |
| Linq typing indicators | **real** — `POST /api/partner/v3/chats/{id}/typing` (started/stopped), refreshed ~every 8s during a turn so the phone shows "typing…" while the agent works |
| Test-first (TDD) pipeline + self-heal | **real** — write a failing test → implement → run repo tests in the sandbox → on failure feed output back to OpenCode and retry (≤3x) → report pass/fail in the PR + text. `git reset *.pyc` keeps PRs clean. Verified: self-heal recovered a red→green run, PR has test + impl |
| Live dashboard checklist | **real** — the TDD stages render as a ticking checklist (pending/active ○▸/done ✓/failed ✗) driven from the `checklist` Dict field, with the test result line |
| Proactive `scan_and_work` cron | **not built** — stretch |

## Manual wiring (not done by code)

| # | What | How |
|---|------|-----|
| 1 ⚠️ | **OpenCode model auth** | `opencode auth login` with the Claude Max account. Store as `modal.Secret` **`opencode-creds`** via one of the two paths below. *Verify first — biggest risk.* |
| 2 | **Modal** | `modal token new`, then `modal deploy` → gives the web-endpoint URL. |
| 3 | **Linq** | Paste the Modal web-endpoint URL as Linq's inbound webhook; put the outbound API key in `modal.Secret` **`linq-creds`** (`LINQ_API_KEY`). |
| 4 | **GitHub** | Fine-grained PAT (repo + PR scope) in `modal.Secret` **`github-token`** (`GITHUB_TOKEN`); pick a target repo with a planted issue. |

### OpenCode model auth — two supported paths

`run_task._setup_opencode_auth()` accepts either, on the **`opencode-creds`** secret:

- **API key** — set `ANTHROPIC_API_KEY`. OpenCode reads it from the env directly.
  Simplest/most robust in a container, but needs programmatic API access (the
  Claude **Max** subscription does *not* include this — get a key from Trial Buddy
  if so).
- **OAuth blob** — set `OPENCODE_AUTH_JSON` to the full contents of a working
  `~/.local/share/opencode/auth.json` (e.g. a Claude Pro/Max OAuth login). The
  worker writes it to disk before running. Uses the Max subscription, no API key,
  but tokens can expire.

Optionally set `OPENCODE_MODEL` (e.g. `anthropic/claude-sonnet-4-5`) on the same
secret — verify the exact slug for your auth with `opencode models anthropic`.
Local creds (CLI 1.17.9) live at `~/.local/share/opencode/auth.json`;
`opencode run` flags used: `--format json --dangerously-skip-permissions -m <model>`.

**Shared workspace note:** this runs in Phoebe's shared Modal workspace, so all
global names are namespaced (`ethan-` / `phoebe-trial-`) to avoid clobbering
company resources: app `ethan-phoebe-coding-agent`, Dict `ethan-phoebe-agent-state`,
endpoint label `ethan-linq-webhook`, secrets `phoebe-trial-*`.

Create secrets, e.g.:

```bash
modal secret create phoebe-trial-github-token GITHUB_TOKEN=github_pat_...
modal secret create phoebe-trial-linq-creds   LINQ_API_KEY=placeholder

# pick ONE auth path:
modal secret create phoebe-trial-opencode-creds ANTHROPIC_API_KEY=sk-ant-...
#   or
modal secret create phoebe-trial-opencode-creds OPENCODE_AUTH_JSON="$(cat ~/.local/share/opencode/auth.json)"
```

## Build order

1. Verify OpenCode-on-Max auth (manual).
2. `run_task`: clone → code → PR, tested standalone via `modal run`.
3. `webhook_linq` + `linq.send_message`: echo round-trip.
4. State machine: webhook → spawn → text the PR link (full reactive loop).
5. Prompt queuing.
6. Interrupts.
7. Proactive cron (stretch).
