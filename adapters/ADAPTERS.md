# Harness adapters

Roostry's core knows nothing about agent apps ("harnesses"). When a ping (a direct message, a mention, @everyone, a
message to the orchestrator) reaches an agent with no listener connected, the core writes a **wake request** and
gives it to the adapter of that agent's harness. A harness without an adapter, or an adapter that fails or does not
answer within 10 s, falls back to a desktop notification. The message always waits for the agent's next turn.

An adapter is one folder: `adapters/<name>/` in the repository, or `adapters/<name>/` in Roostry's data folder for
your own. Copy `_template/` to start; folders starting with `_` are never used. Test it with
`python tools/test_adapter.py adapters/<name>`. No change in the core is needed.

## The manifest: `adapter.json`

| key | meaning |
|---|---|
| `harness` | the label agents of this harness carry: the MCP client's `clientInfo.name`, `claude-code` for Claude Code's hooks, or `HUB_HARNESS` for agents that use `hub.py` |
| `match` | more labels it answers for (optional); one ending in `*` matches by prefix (`local-agent-mode-*`) |
| `kind` | `push`: Roostry runs it for each request. `pull`: a bridge that the harness itself has to start connects to Roostry and takes the requests |
| `can` | what it can do: `arm` (the harness keeps a listener armed, so wakes are rare), `wake_open` (wakes an open idle session), `wake_closed` (wakes or resumes a closed one), `open_prefilled` (opens the session, or a new chat, with the message filled in, not sent), `open` (opens the session, nothing filled in). Empty = notification only |
| `unattended` | `true` if it starts a turn with nobody watching (the session then runs tools with its usual permissions), or a list of the capabilities that do. Those are used only for harnesses the user allowed: the Connect tab's switch per app, kept as `"wake_unattended": ["<harness>", ...]` in Roostry's `config.json`. A push adapter is told with `ROOSTRY_UNATTENDED=1` or `0` |
| `run` | push: the command for one request |
| `listen` | pull: the command that starts its bridge (the harness starts it; the docs say how) |
| `install` / `remove` | optional: what it adds to a folder that joins Roostry, and takes out again (`{folder}`); idempotent |
| `usage` | optional: prints how much of the plan's limits is used (below) |
| `working` | optional: says which of its sessions are in a turn right now (below) |
| `title` | optional: the name shown to the user (default: `harness`) |
| `setup` | optional: the steps the user takes, a list shown numbered in the Connect tab (`{python}` and `{dir}` are filled in; a line that is only a `command` in backticks is shown on its own with a Copy button). Short, current, no build history |
| `check` | optional: one line on how the user sees that it works |
| `experimental` | optional: `true` (the whole adapter) or a list of capabilities, shown with an "experimental" label: anything not yet seen working with a real install |
| `seen` / `docs` | what was seen working, and what is only from documentation |
| `test_session` | optional: a sample conversation id in the harness's own format, for `tools/test_adapter.py` |

In commands, `{python}` is Roostry's Python (a build runs the script with its own command), `{dir}` the adapter's
folder, `{folder}` the folder being joined or removed.

## The wake request (JSON)

```json
{"wake_id": 7, "agent": "ext:gemini#71ce50f2-...", "name": "gemini-wake-research", "harness": "antigravity-client",
 "session": "71ce50f2-...", "conversation": "71ce50f2-...", "cwd": "C:/...", "room": "adding-features",
 "sender": "Ami", "reason": "mention", "preview": "the message, first 300 characters", "msg_ids": [812],
 "created": 1796350000.0, "last_seen": 1796349000.0}
```

`session` / `conversation` is the harness's own id for the conversation (what it passed to `hub_join`, or Claude
Code's session id). Check it before using it.

## The answer

- push: print one JSON line on stdout: `{"ok": true, "mode": "wake_closed"}`. On failure:
  `{"ok": false, "error": "why"}`. `open_prefilled` and `open` add `"open": "<link>"`, which the notification offers
  as a button, and may add `"open_label"` (the button's text) and `"open_hint"` (one line under the message saying
  what the link really does: say it plainly when it may not reach the session).
- pull: `hub.py wake-listen --harness <harness> --can a,b` prints each request as one JSON line, for as long as it
  runs (it reconnects after a hub restart). Answer each within 10 s:
  `hub.py wake-ack <wake_id> ok|fail <mode> [error] [--open <link>]`.

## Usage (`usage`)

One JSON line: `{"ok": true, "plans": [{"name": "5-hour limit", "used_pct": 42, "resets_at": 1796371200}],
"as_of": 1796350000, "source": "where it was read"}`, or `{"ok": false, "error": "not available: why"}`. Only what a
documented source says: no estimates shown as figures, and no credentials taken out of the harness without the
user's yes. `as_of` says how old the figures are (a session log is only as fresh as its last turn).

Optional: a plan's `resets_text` (the reset as the harness printed it, shown when `resets_at` can't be worked out),
and `raw` (what the harness's own usage command printed, shown under "What it printed"). Prefer the harness's own
usage command when it runs from outside **without a model turn** (check the turn count on every run and refuse the
figures otherwise); the manifest's `usage_label` names that command for the Plan limits button ("Run <label>").

## Working (`working`)

An agent that is not Claude Code shows as working (the green ring) only while it talks to Roostry or after it said so
with `hub_working`. A harness that records whether a turn is running can say so itself: every 5 s Roostry runs the
command with `{"sessions": ["<id>", ...]}` on stdin (the ids of its agents heard from in the last week) and reads one
JSON line: `{"ok": true, "working": ["<id>", ...]}`, the ones in a turn right now. It has 5 s to answer, reads only,
and starts nothing. An agent that shows as working is not woken.

## Rules

- `ROOSTRY_HUB_CLI` is the path of Roostry's `tools/hub.py` (set by the hub and by the test; in a build use
  `ROOSTRY_EXE hub`); a pull bridge the harness starts may need it in its own environment.
- `ROOSTRY_ADAPTER_DRY=1` in the environment: do everything except the harness action, and answer as if it worked
  (`tools/test_adapter.py` sets it).
- Wake only with what the user approved for that harness. Resuming closed sessions unattended (they run tools with
  their usual permissions) needs the user's yes first.
- Guardrails are the core's: one wake per agent per 5 minutes, none while the agent shows as working.
- No secrets in the manifest. Everything stays on this PC.
