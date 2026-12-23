# Plugins

A plugin is one file that is not a part of mote. Nothing here is installed with mote or counted in its 2,700 lines,
and a new home runs none of them.

To load one:

1. Copy its file into `plugins/` of the home: `cp plugins/telegram/telegram.py ~/.mote/plugins/telegram.py`
2. Add its name to `plugins` in `config.json`: `"plugins": ["telegram"]`

Then `mote <name>` runs it: `mote telegram`.

That is all mote does for a plugin: it runs the file that the config names. A plugin imports nothing of mote. It talks
to the agent as any client does, through `mote --json` (README, "For a client"), so a smaller or rewritten mote does not
break it.

| Plugin | What it does |
|---|---|
| [`telegram`](telegram/README.md) | Each Telegram chat is one session of the agent |
| [`webhook`](webhook/README.md) | An event that a service posts starts one run of the agent |
