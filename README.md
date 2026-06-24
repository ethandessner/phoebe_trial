# phoebe_trial — iMessage background coding agent

Text a Linq number → a Modal-hosted agent runs OpenCode against a GitHub repo,
drafts a fix, and texts you back the PR link. Coding scope only.

See [`docs/DECISIONS.md`](docs/DECISIONS.md) for architecture and state design.

## Layout

- `app.py` — the Modal app: `webhook_linq` (Linq inbound) + `run_task` (coding worker) + `modal.Dict` state.
- `linq.py` — Linq outbound `send_message` helper.
- `docs/DECISIONS.md` — architecture, state shape, manual wiring, build order.

## Status

Scaffold. Functions are stubs; logic is filled in by the later build prompts
(see the build order in DECISIONS.md).

## Quick start (once secrets exist)

```bash
pip install -r requirements.txt
modal token new                 # one-time auth
modal deploy app.py             # prints the web-endpoint URL for Linq
```
