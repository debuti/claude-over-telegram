claude-over-telegram: a Telegram bot to talk to Claude Code from the phone. Each topic is one conversation about one project folder, each in its own Docker container.

- cot/bot.py: the bot itself: commands (/menu, /model, /catchup, /advanced, /tldr…), buttons, and messages that wait for plan limits, the login or your OK
- cot/session.py: one Claude Code session per topic, and what it streams back
- cot/output.py, render.py: turn Claude's replies and tool activity into Telegram messages
- cot/presses.py: button presses that hold when Telegram limits the chat: the message's buttons go once it lets them
- cot/costguard.py, usage.py, usagehist.py, triage.py: cache cost warnings, plan usage (kept live in General while Claude sleeps, and its charts with /usagechart: week by week, or the 5-hour session, coloured asterisks marking the heavy bursts and which conversation spent them) and its reserve, and a small model that picks where a message to a cold conversation goes
- cot/tg_tools.py, permissions.py, uploads.py: what Claude gets from the bot (send_file, agents, alarms, searching its folder's past conversations), permission buttons, files you send
- cot/jail.py: keeps Claude's writes inside the workdir
- cot/container.py, server.py: the per-project containers (basic image, or the Android one with SDK, emulator, KVM and higher limits, picked per folder with /image) and the machine's load
- cot/projects.py: projects.toml, what each folder's containers get (limits, mounts, PATH, environment variables, their values in a secrets file, which claude.ai connectors, e.g. Google Calendar)
- cot/history.py, store.py, titles.py: past conversations, saved state, topic names
- cot/voice.py, speech.py: talking to Claude by voice: voice notes answered with voice, by hand or through the hands-free app; speech is recognised and spoken locally
- android/: the hands-free app for the car (Bluetooth, and Android Auto's screen): it logs in with the user's Telegram account and sends and plays the voice messages by itself
- appd/: a host daemon, apart from the bot, through which each agent deploys its project's app (its compose file, checked first) as containers next to its own, with the `app` command, with the variables projects.toml gives it
- claude-for-inner-agents.md: what every agent is told about the bot
