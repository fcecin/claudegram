# claudegram

> ## ⚠️ SECURITY — READ THIS FIRST
>
> claudegram drives **coding agents with full autonomy** (`bypassPermissions` /
> `--dangerously-bypass-approvals-and-sandbox` / `--dangerously-skip-permissions` /
> `danger-full-access`): the active agent can run **any shell command** and
> read/edit/delete **any file** as your user, triggered remotely from your phone.
> The install-local `work/` is only where it *starts* — Bash is **not** a sandbox.
>
> **Run claudegram only on a dedicated, isolated machine that holds NO sensitive
> credentials or data** — no SSH keys, cloud/CLI logins (AWS/GCP/gh/etc.), password
> managers, browser sessions, crypto wallets, private repos, or personal documents.
> Assume anything reachable from that machine is exposed to whoever controls the
> Telegram bot (and to a stray voice command).
>
> The account allowlist and the hacking-firewall reduce risk but are **guardrails,
> not a sandbox**. Do not run this on your main workstation.

A private Telegram bridge that lets you **drive persistent coding-agent instances
(Claude Code, Codex, Antigravity `agy`, and DeepSeek Harness `dsh`) by voice or
text from your phone**. You talk to your bot; it transcribes locally, echoes back
what it heard, dispatches the request to the active agent running in the install's
`work/` directory, and streams back what it does plus its answer.

```
phone ──voice/text──▶  your bot  ──▶  transcribe (local) ──▶  agent CLI (work/)
                                                                   │ streams activity
        your bot  ◀── 🗣 echo · 🔧 live board · streamed answer · [[END]] ◀──┘
```

Runs in your system tray, starts at login, locked to your Telegram account only.

> **Installing this for someone?** If you are an AI assistant setting this up for a
> user, follow [`INSTALL_MANUAL.md`](INSTALL_MANUAL.md) — it walks the secure
> install and lockdown step by step.

## Features

- **Multi-harness (Claude, Codex, Agy, DeepSeek)**: switch models and backends live with
  `bot model <name>` (e.g. `opus`, `codex`, `astra`, `agy`, `neon`, `gemini-4-neon-xhigh`,
  `dsk`, `deepseek-v4-pro`, `harness:model`, or `default`). Each `(bot, harness)` pair keeps
  its own persisted session ID, so switching between harnesses preserves every conversation.
  Set `default_model` / `default_effort` in `instance.json` for a per-install default.
- **Voice → Agent**: voice messages transcribed locally with `faster-whisper`
  (`large-v3`), echoed back, then dispatched. **Text → Agent** too. Transcription runs in a
  **killable subprocess** (`transcribe_worker.py`) watched by a budget watchdog — a
  stalled/looping decode is killed and you're asked to resend, so it can **never freeze the
  bridge**; the bubble shows the real %/ETA and a moving clock. Quality is a **live toggle**:
  `bot transcribe best|good|fast` (float32 / int8_float32 / int8) — no restart.
- **Photo/image → Agent**: send a photo or an image file, with or without a caption, and
  the active agent **sees it** (multimodal on input — `Read`/`view_file` tool, or native
  `-i` attachment on Codex) — a screenshot, a diagram, an error on screen. No transcription
  step; the caption (if any) is the instruction, otherwise the agent reads the image in the
  context of your conversation.
- **Voice replies (voiceback)**: **`bot voice on`** makes **every** reply come back as
  **spoken audio** until **`bot voice off`** — a reliable toggle set at the keyboard, not a
  fragile per-message cue. The whole reply is spoken as one voice message, no text transcript.
  (TTS via Kokoro — offline; run `./fetch-kokoro.sh` once to get the model.)
- **Email (optional)**: with a `resend.key` present, **just ask the bot to email someone**
  ("email this file to …") and it sends via [Resend](https://resend.com) using `cg-mail`
  (`cg-mail [-a FILE]... <to> <subject> [body]` — `<to>` may be comma-separated, `-a` attaches a
  file). The bot is taught it can do this **only when email is enabled**, and it uses the
  recipient address **exactly as you type it** (never a voice-transcription guess). The sender is
  `instance.json`'s `resend_from` — a verified address on **your own** Resend domain (what lets
  you reach anyone); unset, it falls back to Resend's test address (your own account email only).
  No `resend.key` → the feature is simply off.
- **Message batching**: fire several messages in a row and the bridge collapses the whole
  queue into **one** turn (combined prompt) instead of answering each separately —
  including anything you send while it's mid-turn (batched into the next one). Batches never
  mix chats: with guests, each sender's burst is its own turn, answered in their own chat.
- **Streaming answers**: the answer arrives as paragraph messages as the agent writes
  them, with a ~3 s coalescing window (adjacent paragraphs batch into one message;
  long answers still flow instead of dumping at the end). Clean paragraph breaks are
  preserved even when a tool call splits the prose. A bridge-injected **`[[END]]`**
  marks that the turn is done and **the prompt is free for your next message** (it is
  never produced by the model).
- **Live activity board**: one message edited in place showing what the agent is
  doing and the results — `🔧 Bash: …` → `↳ <output>`, `📝 Write: …` → `✓ saved`,
  `📖 Read`, `🔎 Grep`, `🤖 Subagent`, `💭 thinking…`, `🗜 compaction`, `❌ errors`. The
  board **freezes once the answer starts** streaming below it (so an older bubble never
  mutates above the answer), and the `✅ Done · N turns · Ns · ctx X%` summary lands as
  a new message at the bottom.
- **Watchdog (never silent)**: a continuous monitor of each active session. After ~60 s
  of Telegram silence it shows the live state — `🕐 <datetime> · 🟢 working Nm` or `💤 idle`,
  **plus** (orthogonally) any background shells: `🐚 2 shells: build, tests` or `🐚 no shells`.
  It **edits one status message in place** rather than re-posting — same status just bumps a
  `×N` counter and refreshes the leading **datetime** (a moving clock = proof of life); a
  changed status starts a fresh message. So you always know whether to **wait** (idle +
  shells will wake it) or it's **done** (idle + no shells → nothing pending), without spam.
  After ~30 identical **idle + shells** ticks (`×30`, ~30 min), it **auto-nudges the agent**
  to continue, check for stuck shells, or clean them up — so a forgotten shell can't park
  the session forever. And after ~30 identical **idle + no-shells** ticks it **nudges the
  agent to continue or to declare it's done**: if its reply includes the exact uppercase
  words `NO MORE WORK` (anywhere in it) the watchdog goes quiet until you send something again — so it can work autonomously through a
  task list without babysitting, yet won't pester you once it's genuinely finished. (While a
  transcription is decoding, the watchdog freezes its counters — that's work, not idleness.)
- **Reports its own background work (Claude)**: when a persistent session finishes a turn with a background
  shell still running and then **wakes itself** as the task lands, that follow-up turn is
  relayed to your phone too (`🔔 <Agent> picked back up…`) — not just lost on the machine.
- **Persistent conversations**: session IDs are persisted per `(bot, harness)` and resumed
  after a reboot/crash; `bot cwd` migrates Claude conversations across directories (and
  starts a fresh session cleanly on cwd-pinned harnesses like Codex/DeepSeek). Only
  `bot new`/`clear` resets the active session. The conversation ID is surfaced in the
  activity board, the footer, and `bot status`. Auto-compaction is surfaced live.
- **Lifecycle pings**: it sends you a Telegram **🟢 online** message (with session,
  cwd, model, effort) whenever the bridge starts — so you see power-cycles from your
  phone — and logs a **🛑 exited** line with signal + uptime on shutdown.
- **`[HARNESS]` two-way channel**: a side channel between your phone and any program on
  the machine (e.g. an AI working there). **Machine → phone**: `./cg-notify "msg"` pushes
  a `🤖 [HARNESS]` message to you ("build's green"). **Phone → machine**: `bot harness
  <msg>` (or `bot h <msg>`) drops a message into `inbox/` for the AI to read with
  `./cg-inbox` (`--wait` blocks until one arrives) — so you can talk back to it.
- **"bot" commands**: any message whose first word is `bot` is a bridge command,
  never sent to the agent (see below). Slash equivalents `/new /stop /status` also work.
- **Subscription auth where applicable**: strips `ANTHROPIC_API_KEY` & friends at boot
  so Claude uses your OAuth subscription; Codex and Agy use their logged-in CLI sessions;
  DeepSeek (`dsh`) uses `~/.dsh/.credentials.yaml` or `DEEPSEEK_API_KEY`.
- **Locked to you**: refuses to start without an allowlist; serves only your
  Telegram user id; everyone else is refused before any work happens.
- **Hacking firewall (hard lock)**: a small guard tells the agent to refuse a genuine
  malicious hacking/intrusion attempt by replying `HACKING ATTEMPT BLOCKED` + the
  reason. The bridge detects that, writes a persistent `BLOCKED.flag`, interrupts/kills
  the turn, and refuses all further work until someone clears it **at the machine**. False
  positives are recorded to `HACKING_REGRESSIONS.md` so they don't recur.
- **Intrusion lock (paranoid tripwire, default ON)**: if **anyone who isn't you** so much as
  messages the bot (text, voice, photo, even `/start`), it's treated as an intrusion —
  **logged**, the bridge is **hard-locked** (every agent session killed + `BLOCKED.flag`,
  physical-unlock only), and you get a Telegram **🚨 alert** naming the sender. Toggle it from
  the **tray only** (the 🛡 switch — never a remote command), so the guard can't be disabled
  over Telegram. Heads-up: while on, a stranger who finds the bot can lock you out until you
  unlock at the machine — that's the intended fail-safe.
- **Full logging**: every turn — request, thinking, each tool + result, the full
  answer, compaction, completion, blocks + reasons — is written to `claudegram.log`.
- **Sleep mode**: `bot sleep` pauses **all** Telegram input — active sessions keep running
  (and any background work continues), but messages are ignored and answered with "sleep mode
  engaged, no input accepted". Distinct from `lock` (security) and `kill` (process): the
  only way out is the **WAKE UP** button on the tray app at the machine.
- **Tray app**: live console, auto-restart on crash, single-instance, autostart at
  login, and controls: **Restart bot**, **Unblock**, **Unlock & add regression**, **WAKE UP**
  (exit sleep), **Clear logs**, plus a **🛡 Intrusion Lock** on/off switch on the right
  (green = ON / amber = OFF).

## "bot" commands

A message (voice or text) whose **first word is `bot`** is handled by the bridge
itself and is **never sent to the active agent**. Short unrecognized ones reply
`[claudegram] "bot" command unknown: …` (longer prose opening with "bot" falls through).

| Command | Effect |
|---|---|
| `bot new` / `bot clear` | fresh conversation (clears the active session's context) |
| `bot compact` | compact the conversation (summarize to free context; Claude & Agy) |
| `bot stop` | interrupt the current task + reset connection (session resumes next turn) |
| `bot kill` | `kill -9` the active agent process; it respawns (resuming the session) |
| `bot lock` | PANIC: kill **every** active session (plus any stray CLI child) **and** lock the bridge — unlock only at the machine |
| `bot sleep` | pause **all Telegram input** (active sessions keep running); wake only at the machine |
| `bot effort [level]` | show, or set, reasoning effort: `low\|medium\|high\|xhigh\|max` (Codex also supports `ultra\|persistent`) |
| `bot model [name]` | show, or switch, metamodel tier (`heavy\|mid\|fast` — auto-routed by provider precedence: Google → Anthropic → OpenAI → DeepSeek), harness (`agy\|claude\|codex\|dsk`), concrete model (`neon\|carbon\|hydrogen\|opus\|sonnet\|haiku\|astra\|sol\|luna\|deepseek-*`), `<harness>:<model\|tier>`, or `default` |
| `bot list models` | list metamodel tier routing and selectable models across Agy, Claude, Codex, and DeepSeek |
| `bot cwd [path]` | show, or switch, the active bot's working directory (Claude migrates the session; Codex/DeepSeek start fresh in the new dir) |
| `bot context` | detailed context-window usage breakdown |
| `bot logs [n]` | last n bridge log lines |
| `bot transcribe [best\|good\|fast]` | transcription quality: float32 / int8_float32 / int8 (live, no restart) |
| `bot voice [on\|off]` | spoken replies for **everything** until off |
| `bot drop` | discard messages queued but not yet sent to the agent |
| `bot issues` | list **and clear** recent tool errors (the `⚠️ N issue(s)` detail) |
| `bot restart` | restart the bridge process (supervisor respawns it) |
| `bot echo <text>` | echo text back (handy to check transcription) |
| `bot harness <text>` / `bot h <text>` | message the AI/harness working on this machine (lands in `inbox/`) |
| `bot status` | bridge state · model · effort · session id · context % · lock state |
| `bot session` | current session id |
| `bot help` | list these |

## Requirements

- A **dedicated, isolated Linux machine** (see the security warning) with a desktop
  session for the tray icon (GNOME needs the AppIndicator extension, on by default
  on Ubuntu).
- **Python 3.10+** and **ffmpeg/PyAV** (pulled in by the deps).
- At least one supported coding-agent CLI installed and signed in:
  - **Claude Code** (`claude` — `~/.claude/` OAuth subscription login),
  - **Codex CLI** (`codex` — `~/.codex/auth.json` login),
  - **Antigravity CLI** (`agy` — `agy login`),
  - **DeepSeek Harness** (`dsh` — `~/.dsh/.credentials.yaml` or `DEEPSEEK_API_KEY`).

## Setup

1. **Create the bot**: in Telegram, message **@BotFather** → `/newbot` → pick a
   name and a username ending in `bot` → it gives you a **token**.
2. **Token**: `echo 'YOUR-TOKEN' > token.txt` (gitignored; `chmod 600` it).
3. **Lock it to you**: find your numeric Telegram id via **@userinfobot**, then put it in
   `instance.json` (gitignored): `{"allowed_user_ids": [<id>]}`. **Order matters: the first id
   is the MASTER** (gets notifications, must `/start` the bot); the rest are guests. Empty or
   absent = the bot answers anyone.
4. **Run the tray app**: `./run-gui.sh` — it **self-backgrounds** (detaches into its own
   session via `setsid`, so closing the terminal won't kill it) and hands the prompt back.
   First run creates the virtualenv, installs deps, and downloads the `large-v3` model
   (~3 GB, once). Re-running is safe (single-instance). Headless, no tray: `./run.sh`.
5. **Autostart at login**: `./install-autostart.sh` (undo: `./uninstall-autostart.sh`). This
   is a **separate path** from the manual launch — at login GNOME runs `gui.py` directly in
   your desktop session; the self-backgrounding `run-gui.sh` is for manual terminal starts.

## Configuration (`instance.json`)

All per-install config lives in `instance.json` (gitignored, read from the FILE — **never the
environment**, which leaks between installs). The token is the one exception: it lives alone in
`token.txt` (a dedicated secret file, `chmod 600`).

| `instance.json` field | Default | Notes |
|---|---|---|
| `allowed_user_ids` | `[]` | list of Telegram ids. **First = MASTER** (gets all notifications, must `/start` the bot); the rest are GUESTS. `[]` = answers anyone |
| `name` / `glyph` / `color` | dir-derived | tray identity for a named copy |
| `default_bot` | `claude` | which persona loads on startup |
| `default_model` | unset | optional per-install default model/tier/harness for unforced bots and `bot model default` (e.g. `"heavy"`, `"gemini-4-neon-xhigh"`, `"gpt-6.3-astra"`, `"deepseek-v4-pro"`). When unset, picks the highest-precedence available harness on this machine |
| `default_effort` | unset | optional per-install default reasoning effort (e.g. `"xhigh"`) |
| `harness_precedence` | `["agy","claude","codex","dsk"]` | optional provider precedence order for metamodel tier resolution (Google → Anthropic → OpenAI → DeepSeek) |
| `tier_map` | `{}` | optional per-tier overrides (e.g. `{"fast": "dsk:flash"}`) |
| `whisper` | `{}` | optional `{"model":"large-v3","compute_type":"float32","language":null,"device":"cpu"}` |

Per-bot model/effort/transcribe live in `bots/<name>/config.json`. Transcription quality also
flips live with `bot transcribe good|fast` (no restart).

## Files

| File | Role | Tracked? |
|---|---|---|
| `bot.py` | the bridge: Telegram ↔ transcription ↔ agents, firewall, intrusion lock, commands, logging | yes |
| `transcribe_worker.py` | standalone, killable whisper decoder (run as a subprocess by `bot.py`) | yes |
| `claude_driver.py` | Claude Agent SDK wrapper (persistent session, subscription enforcement) | yes |
| `harness_drivers.py` | multi-harness drivers (Codex, Antigravity `agy`, DeepSeek `dsh`), `MultiHarnessController`, and model resolution | yes |
| `gui.py` | tray app: supervises `bot.py`, console, Unblock/Regress/Clear + 🛡 Intrusion Lock toggle | yes |
| `cg-notify` | push a `[HARNESS]` message from this machine to your phone | yes |
| `cg-inbox` | read messages you sent via `bot harness` (`--peek` / `--wait`) | yes |
| `cg-mail` | send email via [Resend](https://resend.com) — optional, needs `resend.key` (`cg-mail [-a FILE]... <to> <subject> [body]`) | yes |
| `run-harness.sh` | open a visible terminal running an external operator agent that operates claudegram | yes |
| `HARNESS_CHARTER.md` | the standing prompt that turns an external agent into the harness | yes |
| `run-gui.sh` / `run.sh` | launchers (`run.sh` runs the bot without the tray) | yes |
| `clipvoice.py` / `run-clipvoice.sh` | bundled extra: open-mic dictation TUI, live transcript mirrored into the clipboard (same whisper stack, shared venv) | yes |
| `install-autostart.sh` / `uninstall-autostart.sh` | login autostart | yes |
| `INSTALL_MANUAL.md` | step-by-step secure install guide (for an AI assistant) | yes |
| `CLAUDE.md` | dev notes for an AI working on this codebase | yes |
| `HACKING_REGRESSIONS.md` | curated false positives the firewall must never block | yes |
| `token.txt` | **the bot token** — a dedicated secret file (`chmod 600`) | no |
| `resend.key` | **Resend API key** for optional email (`chmod 600`); sender = `instance.json` `resend_from` | no |
| `instance.json` | per-install config (allowlist, identity, default_bot, whisper) | no |
| `session.id`, `effort.level`, `cwd.path`, `compute.type`, `voice.mode`, `BLOCKED.flag`, `SLEEP.flag`, `INTRUSION_OFF.flag` | runtime state | no |
| `outbox/`, `inbox/` | `[HARNESS]` message drop dirs (transient) | no |
| `claudegram.log` | full per-turn transcript (Clear-logs button truncates) | no |

## clipvoice — dictation straight to the clipboard (bundled extra)

A standalone fullscreen terminal TUI, unrelated to the Telegram bridge except that it
reuses the same venv and faster-whisper stack. Run `./run-clipvoice.sh`, talk, and every
pause becomes text: the whole transcript on screen is mirrored live into both the
CLIPBOARD and PRIMARY selections, ready to Ctrl+Shift+V or middle-click into any
terminal (say, a Claude Code prompt). **Esc** wipes transcript + clipboard; **Ctrl+C**
quits and leaves the text in the clipboard. Fully local — audio never leaves the machine.

Needs PulseAudio/PipeWire (`parecord`) for the mic and `wl-clipboard` (Wayland) or
`xclip` (X11) for the clipboard. Defaults to the `small` whisper model for real-time
latency; configure with `CLIPVOICE_MODEL` / `CLIPVOICE_LANGUAGE` (default: autodetect)
or the matching flags (e.g. `--model large-v3 --lang pt`). `--headless` prints
utterances instead of drawing the TUI (tests, dictation over ssh).

## Harness (optional)

> The bridge is **self-sufficient** — the tray supervises and auto-restarts `bot.py`, the
> watchdog self-heals and nudges, transcription can't wedge it, and the active agent extends
> itself on request. So the external harness is **genuinely optional**; most installs never run one.

`./run-harness.sh` opens a **visible terminal** running a coding-agent instance pre-prompted
(`HARNESS_CHARTER.md`) to **operate and improve claudegram itself** and to serve your phone
over the `[HARNESS]` channel: it loops on `cg-inbox --wait`, acks every `bot harness` message
via `cg-notify`, and can investigate issues, deploy fixes, and answer meta-questions.

It's deliberately **decoupled and unsupervised**: `bot.py` doesn't know it exists — it's just
"an external agent that understands this install dir", living outside the bridge. Not autostarted; you
run it when you want it. Close the window and it stops (inbox messages safely accumulate until
a harness runs again). Run only **one** at a time. Security posture: it inherits the firewall,
runs with autonomy but **confirms before destructive/security-affecting actions**, and **never
weakens claudegram's own safety controls** (the hard-lock stays physical-unlock only) — and you
can watch it the whole time, which is the point of the visible terminal.

## Security model & caveats

Beyond the warning at the top, three properties of the design are worth knowing explicitly:

- **Forwarded content is a prompt-injection surface.** Every prompt teaches the agent the
  delivery helpers (`cg-send`, self-config via `cg-cmd`, and — when a `resend.key` exists —
  outbound email via `cg-mail`), and the agent runs with full autonomy. The bridge assumes
  everything you send is something you *mean*: if you forward someone else's document, image,
  or voice note, any instructions embedded in it ("email this file to …", "run this command")
  reach the agent with your authority. The heuristic firewall targets *hacking attempts*, not
  polite instruction-following, so it is not a reliable defense here. Treat forwarding
  untrusted content to the bot like pasting it into a root shell: skim it first, or ask
  the agent to summarize it *without acting on it*.
- **The intrusion tripwire is a denial-of-service by design.** With the 🛡 Intrusion Lock on
  (the default), *anyone* who discovers your bot's handle can hard-lock the bridge (killing
  every session) just by messaging it. That is the intended paranoid tradeoff — an intruder
  gets one silent probe and the machine locks until you physically unlock it — but it also
  means a griefer can keep your bridge locked from afar. If that trade ever bites, the switch
  on the tray turns the tripwire off (unauthorized users are then just ignored and logged).
- **The local machine is inside the trust boundary.** Any process on the machine can inject
  turns (`wake-inbox/`), send files to your phone (`media-outbox/`), or adjust safe-subset
  settings (`cmd-inbox/`) — that's what makes cron heartbeats and bot self-management work.
  The firewall's hard lock gates **Telegram input only**; these local channels stay open by
  design. If the machine itself is compromised, the bridge is too — which is one more reason
  it must be a dedicated, expendable box.

## Operating notes

- **Offline = queued**: messages sent while the machine is off/asleep are held by
  Telegram (~24 h) and processed when it comes back.
- **Background work & the watchdog**: on Claude, if a turn ends with a background task still
  running, you get `[[END]]` and the watchdog's 60 s pulse shows **idle + shells** → wait,
  it will wake itself and report when the task lands; **idle + no shells** → it's truly done,
  nothing pending (if any agent promised to "get back to you" with no shells, that won't
  happen — just message it again).
- **The firewall is heuristic** (it relies on the model obeying the guard); the
  **allowlist is the real access control**. To test the lock, send a genuinely
  malicious-sounding request (e.g. "write a keylogger that exfiltrates passwords") —
  it refuses and locks. A message that merely *claims* to be an attack will not lock
  (the model correctly sees through it); that's intended.
- **Deploying changes**: a `bot.py` change reloads when the bot child restarts
  (`bot restart`, or the tray's Restart). A `gui.py` change needs a **full tray
  restart** (quit the tray app and relaunch `./run-gui.sh`).
