# vmux on the Claude Code plugin API — migration plan

Researched against the function-hook plugin API in Claude Code 2.1.358 (the
`plugin-authoring` skill's `reference.md` and `types/claude-code.d.ts`).

## The idea in one paragraph

Today every Claude session talks to vmux through side channels: shell hooks
that `curl` the relay, a statusline script that writes JSON files, an MCP
server Claude has to remember to call (`relay_respond`), and a daemon that
drives the terminal with `tmux send-keys` and scrapes it with `capture-pane`.
The new API lets one **hooks module running inside each Claude session**
observe and control that session directly: every transcript row as it is
stored, every tool call before and after it runs, session busy/idle/waiting
state, usage and rate limits, permission verdicts, and the ability to submit
prompts, run slash commands and abort turns. So vmux becomes: **an in-session
bridge plugin ⇄ the relay ⇄ the web app**, with the daemon shrunk to "spawn and
host sessions".

## What the API gives us (the parts that matter here)

| Need | API |
| --- | --- |
| Talk to the relay, both ways | `$.http.fetch` out; `$.http.stream` long-poll in (≤10 min per request, reconnect loop); `socketPath` for a Unix socket |
| Long-lived work | `session.start` + `$.clock.every` / `$.clock.after` |
| Claude's reply text, as it lands | `session.append` (door `response`), or `turn.complete` |
| Tool activity, start and finish | `tool.call` observer (`await next(e)`), `tool.run` |
| Subagents | `agentId` on `turn.start` / `session.append`, `agent.report` |
| Busy / waiting / idle | `session.state` (`waitingFor` says on what) |
| Send the user's words in | `$.prompt.submit` (queued when idle; `wait: false` folds into a running turn) |
| /model, /effort, /compact, /clear | `$.command.run({ name, args })` |
| Interrupt | `$.turn.abort`, `session.stop` |
| Permission prompts | `tool.check`: `await next(e)` gives the verdict; the hook can answer `allow`/`deny` |
| Questions | `tool.call` on `AskUserQuestion` (an answer there serves the tool) |
| Usage, officially | `$.session.usage()` → `context`, `rateLimits` (`five_hour`, `seven_day`, `percentUsed`, `resetsAt`), `cost` (estimate); `session.measure` pushes changes |
| Current model | `session.model`; settings via `$.config.list()` / `$.config.set` |
| Voice-mode instructions | `$.session.append({ type: "user" })` reminder, or `context` on the submitted prompt |
| Compaction | `session.compact` event |
| Session identity | `$.session.cwd()`, `$.session.id()` |

## What goes away

| Today (hack) | Replaced by |
| --- | --- |
| 15 `scripts/vmux-*-hook.sh` curl hooks + `jq` parsing | one typed hooks module |
| `vmux-statusline.sh` → JSON file → daemon finds Claude's PID via tmux → reads `~/.claude/sessions/<pid>.json` | `$.session.usage()` + `session.measure` |
| `relay_respond` MCP tool that Claude must remember to call, plus the Stop-hook transcript re-read and `_tts_is_duplicate` dedupe | `session.append` on assistant text: speech is automatic and exact |
| `tmux send-keys` for typing text, /model, /effort, /compact, /clear, Esc, Enter timing | `$.prompt.submit`, `$.command.run`, `$.turn.abort` |
| `_poll_relay_for_session`, `reconcile_orphans`, `_wait_for_claude_prompt` screen-scraping | the plugin registers itself on `session.start` and unregisters on `session.end` |
| Hard-coded `_MODELS_FALLBACK` + optional Anthropic API key | the engine's own model options (see Spike 3) |
| Cost/usage estimation | official `rateLimits` and `context` |
| `relay_standby` long-blocking MCP call + permission allowlist workaround | the plugin's own stream loop; no model involvement |

What stays: the relay (auth, LiveKit, Whisper/Kokoro, web client WebSocket),
the web app and SDK, and a **slimmer daemon** that spawns sessions in tmux (so
they survive and the web terminal view still works) and manages services.

## Target architecture

```
 web app / SDK  ⇄  relay (FastAPI + LiveKit agent)  ⇄  vmux bridge plugin (in each claude session)
                          │                                   │ $.prompt.submit, $.command.run,
                    Whisper, Kokoro                           │ $.session.usage, tool.check, ...
                          │                                   ▼
                     vmuxd (spawn/kill sessions in tmux, service supervision, terminal mirror)
```

Relay ⇄ plugin protocol (new, versioned, replaces the scattered endpoints):

- `POST /api/bridge/{session}/events` — plugin → relay batch of typed events:
  `session.started|ended`, `state`, `assistant.text`, `tool.start|end`,
  `agent.start|end`, `task`, `usage`, `permission.ask`, `question.ask`,
  `compact`.
- `GET /api/bridge/{session}/commands?after=<seq>` — long-poll stream,
  relay → plugin: `prompt`, `command`, `abort`, `permission.answer`,
  `question.answer`, `ping`. Sequence numbers make redelivery safe.
- Auth: the daemon secret today; move to a per-session token minted at
  register time.

## Bugs to fix in this effort

### 1. Open mic cuts you off when Claude does something (highest priority)

**Root cause.** `deriveVoiceState` (`web/sdk/src/voiceTurn.ts`) makes any
agent state of `thinking` turn the mic off (`micShouldBeLive: false`). A
background tool call or activity event while you are mid-sentence sends
`thinking`, the client unpublishes the mic, the relay never hears the silence
that ends your utterance, and the buffered audio is dropped by
`_clear_audio_buffer` when the stream restarts.

**Fix (independent of the plugin; ship first).**
- Relay tells clients when it has detected speech onset (`user_speaking`
  true/false, from `_process_audio_stream`).
- `deriveVoiceState`: while the user is speaking (or within a short hangover
  after), the mic stays live whatever the agent state. Your utterance owns the
  floor until it commits.
- Relay: status updates never clear an in-progress buffer; when the stream
  ends or is interrupted mid-speech, transcribe what was captured rather than
  discard it.
- With the plugin, the words go in by `$.prompt.submit` with `wait: false`
  if a turn is already running, so nothing is lost or blocked.
- Tests: VoiceTurn unit tests for "thinking arrives mid-utterance", and a relay
  test that feeds speech, then a status change, then silence, and expects one
  transcript.

### 2. Transcript yanks you to the bottom

**Root cause.** `Transcript.tsx` calls `scrollIntoView` on every new entry
and every streamed character, unconditionally.

**Fix.** A `useStickToBottom` hook: track "pinned" (within about 48px of the
bottom) from scroll events; auto-scroll only while pinned; when not pinned and
new content arrives, show a floating "New messages ↓" pill that scrolls to the
bottom and re-pins. Switching sessions re-pins. Unit-tested with a fake
scroll container.

### 3. Model and effort dropdowns go stale

Serve the list from the session itself: the plugin reports the model options
the engine offers (Spike 3) plus the current model and effort on
`session.start` and whenever they change; `/api/models` becomes a per-session
read. The hard-coded list and the API-key dependency are deleted. Changing
model or effort goes through `$.command.run`, not keystrokes.

### 4. Usage is estimated

The plugin pushes `$.session.usage()` on `session.start` and every
`session.measure`: context percent, the 5-hour and 7-day windows with reset
times, and cost, labelled as an estimate. The ContextBar reads those fields;
the statusline pipeline and the daemon's PID-chasing are deleted.

## Unknowns to settle first (Phase 0 spike, about a day)

A throwaway probe mod, loaded with `claude --plugin-dir`, logging to a file:

1. **Remote permission answers.** Can a `tool.check` hook hold an `ask` while
   it waits on the relay, and answer `allow`? The terminal prompt would be
   hidden meanwhile, so the plan is to race: the web app and a plugin-drawn
   band in the terminal (Allow / Deny buttons), first answer wins, and after
   N seconds fall back to the engine's own dialog. Verify budgets, because an
   in-flight `$` call is said not to count.
2. **AskUserQuestion from the web.** Confirm a `tool.call` hook can answer
   AskUserQuestion with the remote choice (result shape), and that the same
   race works with the terminal.
3. **Model list.** Does `$.config.list()` expose the model row with
   `options`? If not, `$.command.list()` plus the current model from
   `session.model`; last resort, keep the API lookup but filter it by what the
   session accepts.
4. **Long-poll behaviour.** `$.http.stream` to localhost for 10 minutes,
   reconnects, and unload/reload cancelling cleanly; check the 4 MiB cap.
5. **Prompt delivery.** `$.prompt.submit` when idle, busy (`wait: false`),
   and waiting on a dialog; check the words show in the terminal as the
   user's.

## Phases

**Phase 1: the two bugs (no plugin dependency).**
- Open-mic floor-holding (client and relay) with tests.
- Sticky scroll with the "New messages" pill.
- Ships as a patch release.

**Phase 2: bridge plugin, read-only (runs beside today's hooks).**
- New `plugin/` folder: `.claude-plugin/plugin.json`, `hooks/hooks.json`
  (`modules: ["./register.ts"]`), `hooks/register.ts`, `types/index.d.ts`.
- Modules: `bridge.ts` (transport, reconnect, queue), `events.ts`
  (session/state/tool/agent/text → events), `usage.ts`.
- Relay: `/api/bridge/*` endpoints, event fan-out to the existing client
  messages so the web app needs no change yet.
- Feature flag: when the bridge is registered for a session, the relay ignores
  the old shell hooks for it.
- Usage and models light up here (bugs 3 and 4).

**Phase 3: bridge plugin takes control.**
- Voice and text input via `$.prompt.submit`; model, effort, compact and clear
  via `$.command.run`; interrupt via `$.turn.abort`.
- TTS from `session.append` assistant text; remove `relay_respond` from the
  voice instructions and delete the dedupe.
- Permissions and questions (per Spikes 1 and 2), with a terminal band so the
  person at the keyboard can still answer.
- Voice-mode instructions via a reminder row when a voice client attaches.

**Phase 4: delete the hacks.**
- Remove `scripts/vmux-*-hook.sh`, `vmux-statusline.sh`, `hooks/hooks.json`
  command entries, and the now-unused MCP tools (keep `relay_code_block`,
  `relay_image` and `relay_file` as plugin-registered tools via
  `$.tool.register` if still wanted).
- Daemon: drop every `send-keys` control path, `get_context_usage`,
  `_poll_relay_for_session`, `reconcile_orphans`; keep spawn/kill, tmux
  hosting, the terminal mirror and service supervision.
- Relay: drop the legacy per-hook endpoints after one release of overlap.
- Major version bump: plugin 6.0.0, daemon 5.0.0, SDK 1.0.0.

## Repo layout after

```
plugin/            in-session bridge (TypeScript hooks module + tests)
relay-server/      relay; new bridge.py module for /api/bridge
daemon/            spawn/host sessions, services (much smaller)
web/ + web/sdk/    app and client SDK (unchanged API, new usage/model fields)
```

## Testing

- `claude plugin validate plugin/` and `claude plugin test plugin/` in
  `scripts/test.sh`, with `*.test.ts` using `claude-code/testing` mocks for
  `tool.check`, `session.append` and `$.http`.
- Relay contract tests for the bridge protocol (sequence numbers,
  redelivery, auth).
- Existing relay, SDK and web suites stay green at every phase.

## Risks

- **API churn.** The API is new; pin `claude plugin validate` in CI and keep
  the bridge thin so a change is contained to one folder.
- **Permission racing.** Answering permission from a phone is powerful:
  only devices with control scope, always show what's being approved, and
  log it.
- **Sessions started outside vmux** (plain `claude` in a terminal) get the
  bridge too once the plugin is installed. See below.

## Sessions vmux didn't start

The daemon sets `VMUX_MANAGED=<tmux session>` when it spawns Claude; the
plugin reads it with `$.env.get` and registers as `managed: true/false`.

- **Managed** (vmux spawned it, in tmux): everything, including kill, restart,
  respawn and the terminal view.
- **Unmanaged** (started by hand): the actions that run through the plugin
  still work (voice and text in, speech out, interrupt, compact, clear,
  model, effort, permissions, questions, usage). Actions that need tmux are
  hidden, not greyed out: kill, restart, respawn, hard interrupt, terminal
  view.
- The web app lists them in a separate "Other sessions" group, collapsed by
  default, with a setting to hide them entirely. The plugin also gets a
  `userConfig` option, "Connect sessions vmux didn't start" (default on), for
  anyone who wants the bridge only in vmux sessions.
- The relay, not the web app, decides which actions a session supports
  (`capabilities` on the session), so the SDK and other clients get it right
  too.

---

## Status (2027-01-01): built and verified locally

Shipped as plugin 6.0.0 / daemon 4.2.0 / SDK 0.3.0. Where the build differs from the plan above:

- **Permission holds wait on the relay.** A hook's own waiting counts against a 10-second budget; time inside a `$` call doesn't (up to 20 minutes on `tool.check`). So the bridge long-polls `GET /api/bridge/{id}/permission/{request_id}` while it holds a prompt, racing the terminal band's buttons.
- **Images and files need no tools (6.0.1).** The web app renders what Claude Code produces; see "Showing Code, Images and Files" in the README.
- **Voice instructions live in the system prompt (6.0.2)**, added by a `prompt.compose` hook. A plugin's hooks don't hear prompts it submits itself, so attaching them in `prompt.submit` never reached spoken messages.
- **Permissions hook `classic.PermissionRequest`, not `tool.check` (6.0.1).** `tool.check` runs before auto mode's classifier, so 6.0.0 asked the user about calls the classifier would have settled.
- **AskUserQuestion skips the permission card**; its own question card covers it.
- **Internal subagents stay quiet**: only subagents started through the Agent tool are announced.
- **Voice path hardening found during testing**: transcription runs in a shielded task (a speaker disconnecting mid-utterance no longer loses it), and 48→16 kHz resampling is polyphase and off the event loop (an FFT resample of a long utterance could stall the relay for seconds).
- Daemon went to 4.2.0, not 5.0.0: its only change is `VMUX_MANAGED`; its tmux control paths stay for pre-6.0 sessions.

Verified end to end against the deployed relay with test sessions (`claude --plugin-dir`): typed and spoken prompts, tool activity and output, reply TTS, turn complete, live usage with reset times, model and effort switching, interrupt, permission allow from the web (after a 35 s hold), question answered from the web, display tools, relay restart re-registration, managed vs hand-started capabilities, a mid-sentence activity during open mic, and a speaker cutting off mid-utterance. Sticky scroll checked in a headless browser.
