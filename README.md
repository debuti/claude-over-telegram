# claude-over-telegram

[![check](https://github.com/debuti/claude-over-telegram/actions/workflows/check.yml/badge.svg)](https://github.com/debuti/claude-over-telegram/actions/workflows/check.yml)

Talk to [Claude Code](https://code.claude.com) from Telegram. A small Python bot
drives Claude Code through the
[Claude Agent SDK](https://code.claude.com/docs/en/agent-sdk/python) and relays
its output to a Telegram chat, so you can keep working on your projects from
your phone.

It is a personal tool: it runs on your own machine with your own Claude login,
and only the Telegram users you allow can talk to it.

## Features

- Full Claude Code sessions (same tools, permissions, `CLAUDE.md`, skills and
  MCP servers as in the terminal), resumed across restarts.
- Pick up past conversations, including ones started in the terminal (`/list`, `/resume`).
- Live, compact view of tool calls, todo lists and plans.
- Permission requests as ✅ Allow / ❌ Deny / ♾️ Always buttons.
- Several conversations at once, one per Telegram topic, each in its own project folder.
- Send photos and files to Claude; Claude can send files back.
- Talk instead of typing: voice notes answered with voice, and a hands-free Android app
  for the car, also on Android Auto's screen (see [Voice](#voice)). Speech stays on your machine.
- Writes confined to the workdir (and optionally Bash too, through a sandbox).
- `/usage` shows your plan limits, `/cost` the API-price estimate of a conversation.
  The bot asks the usage endpoint at most every few seconds for all its uses together;
  when it answers 429 the bot waits as told (or backs off from 1 to 15 min), `/usage`
  shows the last reading meanwhile and sends a fresh one once it may ask again.
  Every turn is logged to `state/usage.jsonl` with its cost and the plan limits
  before and after it, and with how the prompt cache stood (idle time, what the
  first call read from the cache and wrote to it, `cache_break` when the cache was
  lost before its TTL); `python -m cot.usagelog` sums it up per conversation.

## Requirements

- Linux (macOS should work but is untested; `install-service.sh` is Linux-only).
- Python 3.11 or newer.
- A Claude subscription (Pro/Max) or an Anthropic API key. The Claude Code CLI
  comes bundled with the SDK, but you need to log in once (see below).
- A Telegram account.
- Docker, usable by the user the bot runs as (or set `SANDBOX_DOCKER=false`).

## Installation

### 1. Get the code

```sh
git clone https://github.com/debuti/claude-over-telegram.git
cd claude-over-telegram
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

### 2. Log in to Claude

If you already use Claude Code on this machine, you are done. Otherwise run
`claude` and then `/login` once (install it with
`curl -fsSL https://claude.ai/install.sh | bash` if you don't have it).

To pay per use instead of a subscription, set `ANTHROPIC_API_KEY` in `.env`
(`/usage` is then not available: API keys have no plan limits).

### 3. Create the Telegram bot

1. Open [@BotFather](https://t.me/BotFather), send `/newbot` and follow the steps.
2. Copy the token it gives you.
3. Optional, for [parallel conversations](#parallel-conversations) in the
   private chat: in BotFather, open your bot's settings and turn on *Threaded Mode*.

### 4. Configure

```sh
cp .env.example .env
```

Edit `.env` and set `TELEGRAM_TOKEN`. Leave `ALLOWED_USER_IDS` empty for now.

### 5. Allow yourself

The bot ignores everyone not in `ALLOWED_USER_IDS`. To find your user id:

```sh
.venv/bin/python -m cot ~/projects
```

Send any message to your bot and look for this line in the output:

```
ignored update from user id=123456789 username=you
```

Stop the bot (Ctrl+C), put the id in `.env` (`ALLOWED_USER_IDS=123456789`;
several ids are comma-separated) and start it again. Send `/help` to check it answers.

### 6. Keep it running

Pick one of the options in [Running](#running). The systemd service is the
recommended one: it starts on boot and restarts after a crash.

## Configuration

Global settings live in `.env` next to the code (see `.env.example`); what each
project folder's containers get, in [`projects.toml`](#per-project-settings-projectstoml):

| Variable           | Default    | What it does                                                    |
|--------------------|------------|-----------------------------------------------------------------|
| `TELEGRAM_TOKEN`   | (required) | Bot token from @BotFather                                       |
| `ALLOWED_USER_IDS` | (empty)    | Comma-separated Telegram user ids allowed to use the bot        |
| `PERMISSION_MODE`  | `auto`     | Initial permission mode: `default`, `acceptEdits`, `plan`, `auto`, `dontAsk`, `bypassPermissions` |
| `AUTO_COMPACT_TOKENS` | `150000` | Context size that compacts a conversation, also in the middle of a task (passed to Claude as `CLAUDE_CODE_AUTO_COMPACT_WINDOW`); `0` turns it off |
| `CACHE_TTL`        | `auto`     | Prompt cache lifetime: `auto` (1 hour on a subscription, 5 minutes with an API key), `5m` or `1h` (passed to Claude too) |
| `WAKE`             | `ask` | Where a message to a conversation whose cache went cold goes: `ask` asks with buttons; `auto` lets Haiku decide (compact and continue, or a new conversation) and explains why |
| `WAKE_SMALL_TOKENS` | `30000` | Below this context size such a message just continues the conversation, without deciding anything |
| `KEEPALIVE_HOURS`  | `1` | Keep a conversation's prompt cache warm until this many hours after its last use, with a tiny hidden turn a few minutes before it expires (each costs a tenth of re-sending the context cold). Only for contexts past `WAKE_SMALL_TOKENS`; the cache alarms wait until the keep-alives stop. `1`, the cache's own life, keeps nothing; `3` covers coming back within a few hours |
| `LIMIT_RESERVE`    | `true` | Near a 5-hour or weekly plan limit, stop real work a little early and spend the rest on keep-alives until it resets, so the big conversations come back warm (what is left of a window when it resets is lost anyway). Only when it pays: the conversations whose keep-alives until then cost less than writing their context again, the biggest first, within 5% of the limit; so in practice the 5-hour limit, and the weekly one only within its last hours. Messages wait with a "Send it anyway" button that spends the reserve until the reset |
| `TOPIC_TITLES`     | `true`     | Keep each topic's name showing its status (see [Using it](#using-it)) |
| `LIVE_USAGE_MINUTES` | `5`      | While General's Claude sleeps, keep one message there with the plan usage, edited every that many minutes (no model call, no tokens); `0` turns it off |
| `EUR_PER_USD`      | `0.87` | Exchange rate for the costs shown in euros (the CLI reports dollars; on a subscription they are what the API would have charged) |
| `CACHE_ALARMS`     | `30,15,10,5,2,1` | Minutes before a conversation's prompt cache expires at which the bot warns in it (with what the next message will cost once it's gone); `off` turns them off. Each alarm deletes the one before and is sent anew, so each one notifies; the last goes once the conversation is used again. When the cache does expire, a message says so, with the plan usage. None are sent (nor keep-alives) while a 5-hour or weekly limit stops Claude |
| `SANDBOX_DOCKER`   | `true`     | Run each conversation's Claude in its own container (see [Confinement](#confinement)) |
| `DOCKER_ANDROID_LIMITS` | `4:8g` | At least these `cpus:memory` for folders on the Android image (/image), for the emulator |
| `SANDBOX_BASH`     | `false`    | Without Docker: confine Bash writes to the workdir too          |
| `CLAUDE_CLI_PATH`  | (bundled)  | Use this `claude` binary instead of the one bundled with the SDK |
| `VOICE_MODEL`      | `small`    | Whisper model that transcribes speech (see [Voice](#voice)) |
| `STATE_DIR`        | `./state`  | Where sessions, lock, pid and log files live                    |
| `PROJECTS_FILE`    | `./projects.toml` | Per-folder settings (below)                              |
| `SECRETS_FILE`     | `~/.config/cot/secrets.env` | Values of the variables `projects.toml` hands to containers |

### Per-project settings (`projects.toml`)

Limits, extra mounts, PATH and environment variables of each folder's containers
(see `projects.toml.example`). `[defaults]` applies to every folder; each
`[projects."<folder>"]` changes the limits and adds its own lists to the defaults'.
Edits apply to each folder's next Claude start, without restarting the bot (a file
that doesn't parse is logged and the last good one kept).

| Key       | Default | What it does |
|-----------|---------|--------------|
| `cpus`, `memory` | `2`, `"4g"` | Container limits; applied to running containers too |
| `mounts`  | `[]` | Extra host paths it sees at the same path, read-only unless `:rw` (e.g. `"~/.config/.wrangler:rw"`); containers are recreated to add them once nothing runs in them |
| `path`    | `[]` | Directories put first on its PATH (the image already has Node, Python, a JDK (Temurin 21), Rust (with the wasm and Android targets), wasm-bindgen, uv, ffmpeg and the Android SDK with its NDK) |
| `app_env` | `[]` | The same for the app appd deploys (see [appd](#apps-next-to-their-agents-appd)) |
| `env`     | `[]` | Names of environment variables Claude and its commands get; their values come from `SECRETS_FILE` (`NAME=value` lines, `chmod 600`), so `projects.toml` holds no secret. A changed value applies on Claude's next start, the container kept |
| `connectors` | `[]` | claude.ai connectors of the bot's login its Claude may use, by name as `claude mcp list` shows them without `claude.ai ` (e.g. `["Google Calendar"]`); with none, they're all off. The CLI loads all of them or none, so the others are listed but every call to them is denied |
| `sandbox` | `true` | `false`: its conversations run on the host, outside Docker (they still get `env`); the workdir's own name is the General chat's |

A Claude can read its own variables, and so can anything it runs: `env` gathers
each secret in one place and says who gets it, it doesn't hide it from them.
A `.env` from before 2.75 with `DOCKER_LIMITS`, `DOCKER_MOUNTS`, `DOCKER_PATH`,
`DOCKER_EXCLUDE`, `DOCKER_CPUS` or `DOCKER_MEMORY` gets its `projects.toml`
written from them on the first start; from then on they don't count.

The **workdir** is given on the command line, not in `.env`: it is the folder
Claude works in and may write to. Point it at your folder of projects to use
topics, each of which works in one project inside it.

## Running

Choose one.

### Foreground (for trying it out)

```sh
.venv/bin/python -m cot /path/to/workdir   # default: current directory
```

### Background, by hand

Keeps running after you close the SSH session, but not across reboots:

```sh
./run.sh /path/to/workdir
tail -f state/cot.log
./stop.sh
```

`run.sh` refuses to start a second instance and rotates the log past 10 MB.

### systemd user service (recommended)

```sh
./install-service.sh /path/to/workdir
```

This writes `~/.config/systemd/user/claude-over-telegram.service`, enables it
and starts it. Run it from the shell you normally work in: it copies its `PATH`
into the service, so Claude finds the same tools (node, git, …) as in your
terminal. Use `./install-service.sh --print /path/to/workdir` to see the unit
without installing anything. Stop `run.sh` first if it is running.

It also installs `claude-over-telegram-restart.timer`, which restarts the bot every
day at 4:00, so it picks up `git pull`s and starts fresh. Messages waiting for Claude
survive the restart; a task Claude is working on at that time is cut short. It doesn't
wait for 4:00 if a new version is committed and everything sleeps: no Claude process
up, no agent container running, no cache left to lose and nothing under way. When it
starts on a new version it says so with a silent message in the latest conversation. Pick
another time with `DAILY_RESTART=05:30 ./install-service.sh …`, or none with
`DAILY_RESTART=off`.

User services only run while you are logged in, unless lingering is on. To
start the bot at boot without logging in, run once:

```sh
sudo loginctl enable-linger $USER
```

Day-to-day commands:

```sh
systemctl --user status claude-over-telegram
systemctl --user restart claude-over-telegram    # e.g. after git pull (or /restart from Telegram)
touch state/restart-when-idle                     # restart once no Claude is working nor used for 10 min (/restart idle)
journalctl --user -u claude-over-telegram -f      # log
```

To change the workdir, run `install-service.sh` again with the new path. To remove it:

```sh
systemctl --user disable --now claude-over-telegram claude-over-telegram-restart.timer
rm ~/.config/systemd/user/claude-over-telegram{.service,-restart.service,-restart.timer}
systemctl --user daemon-reload
```

## Using it

Write to the bot as you would in the terminal. Messages sent a few seconds
apart reach Claude together, as one, so a long text Telegram splits in pieces
isn't answered piece by piece. Those sent while Claude is working reach it in
the middle of its task, merged the same way: Claude Code reads them before its
next step, so you can correct or add to what it's doing without `/stop`. By default you only see Claude's replies; `/tools calls`
shows tool calls as a compact, live-updated list. While Claude works the chat
shows "typing…", also when it picks up something on its own (a background job
finishing). A 👀 reaction marks each message once Claude has it, and goes once Claude
stops working (so Telegram's unread-reactions button doesn't linger); messages still
waiting when the bot restarts are passed on when it is back.

While a 5-hour or weekly plan limit stops Claude, messages wait instead of being
turned down, also those that were queued when it hit, and the one it refused. Once
the limit lifts the bot asks for your OK and sends them all together (or drops them);
if the wait left the cache cold, the usual choice of where they go comes after it.
If the limit cut Claude's work short, the same question offers to carry on with it
(also with nothing waiting), first compacting if the cache went cold and you prefer.
You can answer in advance on the limit's notice: go on by itself when it lifts this time
(also through any further limit, until a turn gets through), or after every limit of that
conversation from now on, either one compacting first if you like (a permission Claude asks
for still waits for you). While it's set, the notice offers to go back to asking.
`/catchup auto|compact|ask` sets the same before any limit, e.g. ahead of a long task that
will use up the 5-hour window.
All this survives a restart too, and `/stop` drops it.

If Claude's login expires and can't be refreshed, it's the same: nothing reaches Claude and
nothing is lost. `/login` renews it from Telegram (open the address it gives, send back the
code that page shows), and what waited goes on by itself; so it does after a login on the machine.
If the login looks fine and the request was turned down anyway (a 403 from Cloudflare in front of
Anthropic's servers, or an outage of their login), the bot tries again by itself for about an hour and
a half (after 2, 5, 10, 15, 30 and 30 minutes), with what was waiting kept, before asking for `/login`.

Each topic's name shows how it stands, e.g. `⚙️·7️⃣·30m·web·🧐·📨2`: ⚙️ working, ❓ waiting for
your permission, 🔑 waiting for `/login`, ⏸ stopped by a plan limit, 🟢 awake and waiting for you or 💤 asleep; tenths of the room left
until it compacts, `7️⃣` being 70%; time until the prompt cache is really lost, counting the keep-alives
that conversation will get (none below `WAKE_SMALL_TOKENS` or during a plan limit), in steps, or
🧊 once gone; its name; the model (😵‍💫 Haiku, 🙂 Sonnet, 🧐 Opus, 🤓 Fable: the one picked
with `/model`, or the one that last answered); and messages waiting. It changes at most every 15 seconds, and the
bot deletes Telegram's rename notices (it needs to be an admin who can manage topics and
delete messages). A topic from before the bot knew names shows this once you write in it:
Telegram can't be asked for the name, and it's taken from the topic's creation, so one
renamed since then needs renaming once more to keep its current name. `TOPIC_TITLES=false`
turns it off.

| Command    | What it does                                         |
|------------|------------------------------------------------------|
| `/menu`    | Settings and commands as buttons, in one message     |
| `/help`    | List commands                                        |
| `/cwd`     | Folder of this topic (a first-level folder)          |
| `/image`   | Image this folder's containers run: basic, or Android (SDK, emulator, KVM, higher limits); asked for a new folder |
| `/new`     | Start a fresh conversation                           |
| `/sleep`   | Done for now: no cache warnings, keep-alives, alarms |
| `/wake`    | Ring the next alarm now, with the messages waiting for it |
| `/restart` | Restart the bot (e.g. after a `git pull`); while Claude works, `/restart idle` waits until none does and none has been used for 10 minutes, `/restart now` doesn't |
| `/alarm`   | `/alarm 09:00 daily <text>`: tell Claude something later, once or again and again |
| `/alarms`  | The alarms set here, to cancel them                  |
| `/list`    | Recent conversations in this folder, to resume       |
| `/older`   | Older conversations in this folder (up to 30)        |
| `/resume`  | `/resume <number or id>`: go back to one of them     |
| `/stop`    | Interrupt Claude and drop queued messages            |
| `/tools`   | Tool activity: hidden, calls, or calls with output   |
| `/mode`    | Permission mode (default, acceptEdits, plan, auto…)  |
| `/model`   | Switch model                                         |
| `/catchup` | Go on by itself when a plan limit lifts: `auto`, `compact` or `ask` (default) |
| `/advanced` | Effort, thinking, fallback model, advisor, limits, blocked tools (also in `/menu`) |
| `/status`  | Workdir, mode, model, activity, context usage        |
| `/cost`    | Estimated cost of the conversation                   |
| `/usage`   | Plan usage: 5-hour and weekly limits                 |
| `/usagechart` | The weekly limits as a chart: x the week from its reset, one line per week of the last month, this one in intense red and the older ones fading. `/usagechart session [days]`: the 5-hour session over the last days (7). Every reading is kept in `state/usage_history.jsonl`, at most one each 4 minutes, and kept for good (~70 KB a day) for later uses |
| `/login`   | Renew Claude's login from Telegram                   |
| `/tldr`    | Shows the project's `TLDR.md`, kept by Claude       |
| `/voice`   | How to talk with Claude by voice, or how to turn it on     |
| `/server`  | Machine health: load, CPU, memory, disk, busiest processes |
| `/…`       | Anything else is passed to Claude (e.g. `/compact`)  |

`/menu` sends a panel to use with your thumb: the model, its advisor, tool activity, permission mode
and what happens after a plan limit, each showing its current value and opening its choices
in the same message, then buttons for the commands above. Close takes the buttons off.

🔧 Advanced (also `/advanced`, or `/advanced <setting> <value>`) holds what is rarely changed,
each kept per conversation and unset by default (Claude Code's own choice):
- `effort`: how hard Claude thinks, `low` to `max`; lower is faster and uses less of the plan.
- `thinking`: `adaptive` or `off`.
- `fallback`: the model to use when the main one is overloaded.
- `advisor`: a stronger model the main one may consult (Claude Code's advisor tool); it's on
  `/menu`'s main page, and in the topic's name after the model, in brackets: 🧐(🤓) is Opus advised by Fable.
- `turns`: at most this many steps (tool calls) per message, then it stops.
- `budget`: Claude stops once its process has spent this many dollars (estimated);
  the process lasts from a message until it goes idle.
- `block`: tools Claude can't use here (WebSearch, WebFetch, Bash, Agent), each toggled on or off.

A change starts Claude again before the next message, resuming the conversation; changing
thinking or the blocked tools also means its cache is written anew.

When Claude needs permission (the same cases where the terminal would ask), you
get the request with ✅ Allow / ❌ Deny / ♾️ Always buttons. "Always" saves the
rule to the project's `.claude/settings.local.json`, like the terminal does.
Unanswered requests are denied after 15 minutes. In plan mode, the plan arrives
with Approve / Keep planning buttons.

Photos, documents, videos and audio you send are saved to `.tg-uploads/` in the
working folder (ignored by git) and Claude is told where they are; it can view
images and read text files with its own tools. Albums arrive as a single
message. The Bot API caps downloads at 20 MB.

Claude can send you files too (images show inline), through a `send_file`
tool the bot gives it. Just ask: "send me the build log".

## Voice

Optional: `.venv/bin/pip install -r requirements-voice.txt` (needs `ffmpeg`) and restart. Whisper
transcribes and Piper speaks, both on the bot's machine and CPU, in Spanish and English; the models
(about 600 MB) are downloaded on first use and leave memory after 15 idle minutes.

- **Voice notes.** Send one to a topic: the bot shows what it understood, Claude works on it, and
  answers in text plus a voice note with a short spoken version. Permission requests are asked aloud:
  answer "yes" or "no" with another note; delicate ones (pushing, deleting…) ask for "confirm".
- **Hands-free app** (`android/`, Android 12+). It listens, notices when you stop talking, sends the
  clip and plays the answer; talk over it to interrupt. It goes on with the screen off, and through
  dead zones: what you said meanwhile is sent later. By voice you can also switch project, ask how it
  is going, stop the task, or say "silence" (then "hey Claude" to go on). It works over Telegram, with
  no server or open port: it logs in with your account and sends and plays the voice messages of your
  group with the bot for you, so all it says and hears is in the topic too.

To set the app up:

1. Build Telegram's library ([TDLib](https://github.com/tdlib/td)) from its source, about an hour with
   Docker, once: `cd android && docker build --output app/src/main/jniLibs tdlib`.
2. Build the app with JDK 17+, the Android SDK and Gradle 9.6: `gradle assembleRelease`. It is signed
   with your debug key (`~/.android/debug.keystore`); install the APK by hand.
3. Get your own api_id and api_hash at [my.telegram.org](https://my.telegram.org) ("API development
   tools"): Telegram asks every app that logs in for them. Type them in the app, then your phone number
   and the code Telegram sends you, and pick the group you share with the bot.

It needs the bot in a group with topics, as an admin that can delete messages: it removes the clips
that turn out to be noise or not meant for it.

On **Android Auto** it shows as a media app: play listens, pause mutes, and the list is your projects.
As it doesn't come from Google Play, turn on Android Auto's developer mode (its settings, ten taps on
the version) and, there, "Unknown sources". Press "Start talking" on the phone before driving off:
Android doesn't let an app turn the microphone on from the car's screen.

The app carries [Silero VAD](https://github.com/snakers4/silero-vad) (MIT) to tell speech from noise.

## Past conversations

Claude can look back at the folder's past conversations when it lacks the
context of something done or agreed before, through `search_history` (messages
holding some words) and `read_history` (a conversation from a message on) tools
the bot gives it. They read only what you and Claude wrote, not tool output, and
only that folder's conversations; the current one counts too, so what compaction
summed up can be read again in full. The bot keeps conversations two years
(`cleanupPeriodDays`), not Claude Code's default 30 days; set it in your own
`~/.claude/settings.json` too, or `claude` run by hand still trims them at 30.

## Agents writing to each other

A conversation that finds something other projects' agents should do can write
to them, through `list_agents` and `send_to_agents` tools the bot gives it. You
get a button with the text and the recipients, in every permission mode; nothing
goes without it, so agents can't chain messages or wake conversations unseen.
The button doesn't expire and survives restarts, and the agent doesn't wait for
it: it carries on, and only hears back if you deny the message or it can't be
delivered.

Once approved, the message shows up in each project's topic as `📨 From <project>`
and reaches its Claude marked as coming from another agent, not from you. A
project without a topic gets one (in the same chat), and a sleeping conversation
goes through the usual wake warning. Answers come back
the same way, with their own button.

## Alarms

Instead of checking on a long test run or build over and over (each check
re-sends the whole conversation), Claude can ask to be woken up later with a
`set_alarm` tool: how many minutes from now (up to three months) and what to do then.
You get a button with both, in every permission mode; nothing is set without it.
Approved, the message shows when it rings and gets a 🔕 Cancel button, and the
bot ends that conversation's Claude process so nothing of it keeps polling: the
turn running gets a minute to end, then it's interrupted (not if you've written
to it meanwhile). Only the process: while an alarm is set its container is
never removed (not when Claude sleeps, nor when the bot restarts), so the tests
it waits for go on, and the topic's name shows ⏰ instead of 💤. Its prompt cache is
kept warm with keep-alives until the alarm rings (whatever `KEEPALIVE_HOURS`
says), when that costs less than re-sending the context cold then: with the
1-hour cache, for alarms up to about 18 hours; each keep-alive brings the
process back for a moment and ends it again. Jobs started
detached (`setsid nohup`) go on. Your messages meanwhile don't wake it: they
wait for the alarm (the topic's name counts them) and go with it when it rings;
`/wake` rings it now, cancelling it lets them go, `/stop` or `/sleep` drops them. Denied,
nothing rings and Claude isn't told (so it costs no turn). The time counts from
when Claude asked, so one approved late rings at once. When it rings the topic
shows `⏰ Alarm` and Claude gets a message with its reason, past the wake warning
(you already approved waking it) but not past a plan limit. Alarms survive
restarts; a topic moved to another folder since isn't woken. At most 30 per
conversation, asked for or set.

An alarm can also recur: after its first ring, again every so often (15 min to three months,
e.g. a daily check), until cancelled or for a number of times you see on the request.
Each ring shows how many so far, when the next one is and a 🔕 Cancel button; rings
missed while the bot was down don't all come at once. Between rings the conversation
is as usual: your messages reach Claude, they don't wait for it.
`/alarms` lists the alarms of a conversation, asked for or set, each with a button to cancel it.
Claude can also list them and cancel the ones it asked for (`list_alarms`, `cancel_alarm`), not
yours; you see a message when it does.

You can set your own too, with no button to approve: `/alarm <when> [every <interval> | daily] <text>`,
where *when* is minutes (`90`), `45m`, `2h`, `1d`, `1h30m` or a time (`09:00`, the next one), e.g.
`/alarm 09:00 daily summarise yesterday's errors in app.log`. When it rings Claude gets the text,
as from you. Up to 10 per conversation, apart from Claude's 30; they don't put Claude to sleep nor
hold your messages, and `/wake` leaves them alone.

## Parallel conversations

Each Telegram topic is an independent conversation, with its own Claude
process, queue, folder, mode and model. Use either:

- **Topics in the private chat with the bot**: turn on *Threaded Mode* for the
  bot in @BotFather, then create topics in the chat.
- **A forum group**: create a group, enable Topics, add the bot as an admin
  (so it sees all messages).

The plain chat (outside any topic) works in the workdir itself. Each topic
works in one first-level folder of it: a topic named like a folder starts
there; otherwise the bot lists the folders and holds your messages until you
pick one. `/cwd` changes it later (and starts a new conversation). Writes are
confined to the topic's folder.

Idle conversations stop their Claude process after 55 minutes, just before the
subscription's 1-hour prompt cache expires (30 minutes with an `ANTHROPIC_API_KEY`,
whose cache lasts 5), or once the background commands Claude is waiting for end
(6 hours at most). The next message
after that doesn't just carry on, since every message to a long conversation
re-sends all of it once its cache is gone. If the context is small
(`WAKE_SMALL_TOKENS`, 30k) it simply continues. Otherwise Haiku reads the
conversation's title, its last exchanges and the new message, and decides: a
message that goes on with the conversation compacts it and continues, one about
something else starts a new conversation (when unsure, it continues). The bot says
which and why, with what each way costs in tokens, euros and share of the 5-hour
window. If Haiku can't answer, or with `WAKE=ask`, the bot holds the message and
asks instead: continue, compact and continue, another conversation from the list,
or a new one. A conversation whose context passes `AUTO_COMPACT_TOKENS` (150k) is compacted
(`/compact`) before its next message. With `WAKE=auto`, one past `WAKE_SMALL_TOKENS`
also compacts before its process stops, a few minutes before the cache really goes (after
the last keep-alive), at about a quarter of what compacting it cold costs. Claude itself compacts at that size too, also in the middle of a long
task: otherwise it would wait until 967k (Opus has a 1M-token window), and each of a
long task's hundreds of calls re-reads the whole context. Conversations survive
restarts (`state/sessions.json`).

### Past conversations

`/list` shows the last 5 conversations of the chat's folder (`/older`, or its
button, shows up to 30), the same ones `claude -r` offers there, whether they were started from Telegram or from the
terminal. Tap a number (or send `/resume 3`, or `/resume <id prefix>`) to switch
to it with its full context; `/new` starts a fresh one. Don't keep the same
conversation open in the terminal and in Telegram at once: both would append to
the same transcript.

## Apps next to their agents (appd)

A project that must keep something running (its own bot, a server) does it as a
compose file in its project's folder (`compose.yaml` or `docker-compose.yml`),
deployed as its own containers next to the agent's, not inside it (no Docker in
Docker): once up, they are plain Docker containers, brought back by their restart
policy (`restart: unless-stopped`) after a crash or a reboot, whether the bot runs or
not; and the same file runs anywhere with `docker compose up -d --build`.

Agents have no Docker, so deploying goes through `appd`, a small daemon on the host,
apart from the bot (`appd/install.sh <the projects' folder>`, a systemd user service).
It gives every project folder a socket, which the bot mounts only in that project's
container, with an `app` command: `app check`, `app deploy` (build and start),
`app status`, `app logs [N]`, `app restart`, `app stop`, and `app exec SERVICE CMD…`
(a command in one of the app's running containers, without TTY or stdin). Nothing else
can be asked, and only about the project's own compose file. Before deploying, the file as Compose
resolves it must pass a check, or nothing runs:

- no `privileged`, `cap_add`, devices, host namespaces (`pid`, `ipc`, `userns_mode`…),
  `container_name`, external volumes or networks, volume `driver_opts`, build `ssh`,
  volumes or networks named outside the project;
- no host path (bind mount, env file, secret, build context) outside the project's
  folder; symlinks are followed, and the mounts are checked again once up;
  other host paths only if you list them in `~/.config/appd/mounts`, out of the
  agents' reach, as `PROJECT PATH` lines (e.g. `telegram-dl-bot /media/hd_media`);
- every service sets CPU and memory limits (`deploy.resources.limits`), adding up to
  at most `APPD_MAX_CPUS` (2) and `APPD_MAX_MEMORY` (2g) per project, or the share you
  give it in `~/.config/appd/limits` as `PROJECT CPUS MEMORY` lines (e.g.
  `crypto-sweep 2 3g`). Services under a
  `profiles:` are checked but neither counted nor deployed.

Variables an app needs that you'd rather keep out of its folder (a token shared by
several projects, say) go in `projects.toml` as `app_env = ["NAME", …]` under the
project (or `[defaults]`), their values in the same secrets file as the agents'
(`APPD_PROJECTS`, `APPD_SECRETS` point elsewhere). appd writes them to a file of its
own and adds it last to each service's `env_file`, so they win over the project's
`.env`; a name without a value refuses the deploy.

What runs is that checked copy, with `no-new-privileges` and a pids limit added. The
network is free (the host's, as for the agents). Agent containers also get
`no-new-privileges`, so a setuid file an app leaves in the folder gives them nothing.

## Confinement

Besides what follows, the system prompt tells Claude to stick to the project in its
folder and ask before going into another. That is a request, not a wall.

By default (`SANDBOX_DOCKER=true`) each conversation's Claude runs in its own
Docker container, together with everything it runs (Bash, builds, tests…). The
container sees only:

- the conversation's folder (the topic's folder, or the whole workdir), at the
  same path and with your uid, so files keep their owner;
- `~/.claude` and `~/.claude.json`, for the login and for `/resume`;
- `~/.gitconfig`, `~/.ssh` and `~/.config/gh`, read-only, so it can push. This
  is a hole in the isolation: whatever your SSH key and `gh` can reach, Claude
  can too;
- a home of its own, `state/homes/<folder>` on the host, shared by the folder's
  conversations. What Claude installs there (`npm i -g`, `~/.local/bin`, which
  is on its PATH), tool settings and caches outlive the container. System
  packages (`apt`) don't: it isn't root; those go in the Dockerfile;
- the paths in `mounts` (`projects.toml`), at the same path. Credentials you want every
  conversation to use go there, once, from your own home: they show up inside
  each folder's home (e.g. `*=~/.config/.wrangler:rw` to deploy to Cloudflare;
  `:rw` because wrangler refreshes its token). Same hole as above.

A conversation's container outlives its Claude: when Claude stops (after 30
minutes without messages, or when the bot restarts) whatever it started
detached, like a long test suite or a dev server, keeps running, and the next
message brings Claude back into the same container. The bot removes containers
with nothing left running in them, on idle and when it starts. Claude is told to
start long jobs detached (`setsid nohup … &`), since commands it runs in the
foreground stop with it, and to wait for them in one background command instead
of checking on them over and over (each check re-sends the whole conversation).

`./containers.sh` lists them with their limits and current use (so does
`/server`, in the chat). Containers are named `cot-<topic or folder>-<topic id>`, so `docker ps` shows
which is which (topics created or renamed before 2.2 show their folder instead).
Claude's commands, and whatever they start, run at a lower CPU priority than
Claude itself (`nice 10`), so a container busy with tests still answers.
Each is capped at its `cpus` and `memory`, so a runaway test suite can't
make the machine (and the bot) unresponsive. It shares the host network, so dev
servers and local services are reachable as usual, but it has no Docker socket:
it can't start containers of its own. The image (`docker/Dockerfile`) is based
on Playwright's, with Node, Python, git, gh and browsers; it is built the first
time the bot starts, and again whenever the Dockerfile changes. Add there
whatever your projects need. The bot user must be able to run `docker`.

Without Docker (`SANDBOX_DOCKER=false`), Claude runs as your user on the host.
It can read anywhere but write only inside the workdir (or the topic's
folder). Its file-writing tools (Write, Edit, NotebookEdit) are denied any path
outside it, whatever the permission mode. Bash is not covered by that check:
set `SANDBOX_BASH=true` so Bash commands can only write inside it too.

The sandbox needs unprivileged [bubblewrap](https://github.com/containers/bubblewrap)
(`sudo apt install bubblewrap`), which Ubuntu 24.04+ blocks through AppArmor.
To allow it for bwrap only:

```sh
sudo tee /etc/apparmor.d/bwrap <<'AA'
abi <abi/4.0>,
include <tunables/global>
profile bwrap /usr/bin/bwrap flags=(unconfined) {
  userns,
  include if exists <local/bwrap>
}
AA
sudo apparmor_parser -r /etc/apparmor.d/bwrap
```

`bypassPermissions` mode skips all of this for Bash: avoid it unless the
sandbox is on.

## Security

Read this before exposing the bot to anyone but yourself.

- **Allowed users run code on your machine.** Anyone in `ALLOWED_USER_IDS`
  can make Claude run commands with your user's rights and spend your Claude
  plan. Only add people you would hand your SSH session to.
- **Keep the token secret.** The bot token in `.env` is enough to impersonate
  the bot (though not to use it: messages from unknown users are ignored).
  If it leaks, revoke it in @BotFather (`/revoke`).
- **What you send goes through Telegram.** Messages, files and Claude's
  replies (code included) are stored on Telegram's servers like any other
  chat. Bot chats are not end-to-end encrypted.
- **The hands-free app holds a session of your whole Telegram account**, not only of the bot's chat.
  It is kept in the app's private storage, out of backups, and only talks to Telegram. If you lose the
  phone, end it from Telegram: Settings, Devices.
- **Permission modes still apply.** In `default` mode every risky action asks
  for your OK; `auto` and `bypassPermissions` don't. With either, keep
  `SANDBOX_DOCKER` on, or turn on `SANDBOX_BASH` (see [Confinement](#confinement)).

## Updating

```sh
git pull
.venv/bin/pip install -r requirements.txt
systemctl --user restart claude-over-telegram   # or ./stop.sh && ./run.sh …
```

When a new version of the bot knows a newer model than the one picked in some conversations
(`/model`, advisor or fallback), it suggests the change once, with a button that makes it in all of them.
The list is `MODELS` in `cot/bot.py`; a test fails when the bundled Claude Code knows a newer one.

## Troubleshooting

- **The bot doesn't answer.** Check the log (`journalctl --user -u
  claude-over-telegram -f` or `state/cot.log`). `ignored update from user id=…`
  means that id is missing from `ALLOWED_USER_IDS`.
- **`409 Conflict` / "another instance is already running".** Only one copy can
  poll a bot token. Stop the other one (`./stop.sh`, or the service).
- **Claude says it is not logged in.** Send `/login` to the bot, or run `claude` on the
  machine and `/login` there.
- **`/usage`: "login expired".** The token is refreshed whenever Claude runs;
  send any message and try again.
- **Commands work in the terminal but not through the bot.** The service has a
  different `PATH`; rerun `install-service.sh` from a shell where they work.
- **Topics don't show up in the private chat.** Turn on *Threaded Mode* for the
  bot in @BotFather.

## Contributing

Issues and pull requests are welcome. The code is small:

| File                 | What it does                                               |
|----------------------|------------------------------------------------------------|
| `cot/bot.py`         | Telegram side: auth, commands, routing chats to sessions  |
| `cot/session.py`     | One Claude conversation through the Agent SDK             |
| `cot/output.py`      | Sends a conversation's output to its chat (live activity) |
| `cot/render.py`      | Markdown to Telegram HTML, one-line tool call summaries   |
| `cot/permissions.py` | Permission prompts as buttons                              |
| `cot/jail.py`        | Hook that keeps file writes inside the working folder     |
| `cot/usage.py`       | Plan usage for `/usage`                                    |
| `cot/login.py`       | Claude's login from Telegram, for `/login`                 |
| `cot/usagelog.py`    | Per-turn log of cost and plan usage (`state/usage.jsonl`) |
| `cot/costguard.py`   | What the next message costs: cache TTL, cold/warm estimates |
| `cot/triage.py`      | Haiku decides where a message to a cold conversation goes |
| `cot/uploads.py`, `cot/tg_tools.py` | Files from and to Telegram                  |
| `cot/voice.py`, `cot/speech.py` | Talking: what is said and understood, the local models |
| `android/`           | The hands-free app, a small Telegram client                |
| `cot/store.py`, `cot/config.py`     | Saved conversations, settings               |
| `claude-for-inner-agents.md` | What every conversation's Claude is told about the bot, added to its system prompt; its Docker section only in a container |

Run `ruff check .` and `pytest` (`pip install pytest pytest-asyncio`) before sending
changes; CI runs both on Python 3.11 and 3.13. `COT_DEBUG_TTL_SECONDS` makes the bot
assume a shorter cache lifetime (Claude's own is untouched), to try out what depends
on it in minutes.

## License

MIT
