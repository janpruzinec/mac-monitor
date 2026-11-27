# Mac monitor

A small local dashboard for your Mac's performance and your Claude Code activity, served from your
own machine and viewed in the browser.

![Screenshot](docs/screenshot.png)

> Screenshot placeholder: add your own image at `docs/screenshot.png` (not included).

## What it shows

- **System:** CPU usage, GPU utilization (Apple Silicon), memory pressure (100 minus the free
  percentage reported by `memory_pressure`), used / cached / swap memory, load average (1 / 5 / 15
  min compared with the number of cores), thermal state (Normal / Elevated / High, from
  `pmset -g therm`) and battery (temperature when macOS exposes it, otherwise charge).
- **Charts** for the last 10 minutes (one sample every 2 s, kept in memory only).
- **Top 8 processes** by CPU.
- **Claude Code:** sessions from the last 24 hours grouped by project (status working / idle /
  asleep, last activity, the first line of the latest reply, tokens used today), total tokens today
  and the number of running `claude` processes. Session files under `~/.claude/projects` are read
  incrementally from where the last read stopped; nothing is stored or sent anywhere.
- **Optimize** button: lists development leftovers (headless Chrome, `chromedriver`, Playwright)
  and stops them with SIGTERM only after you confirm the exact list. It never touches any other
  process.

## Requirements

- macOS (uses `top`, `vm_stat`, `memory_pressure`, `ioreg`, `pmset`, `sysctl`, `ps`)
- Python 3 (standard library only, nothing to install)
- No sudo, no passwords, no network access, no API keys

## Run

```
cd path/to/mac-monitor
python3 server.py
```

Then open **http://localhost:8790/** in your browser.

Tip: in Safari, **File > Add to Dock** turns the page into a standalone app window.

Configuration (all optional, via environment variables):

| Variable | Default | Meaning |
| --- | --- | --- |
| `MACMON_PORT` | `8790` | Port to listen on (always `127.0.0.1`) |
| `CLAUDE_CONFIG_DIR` | `~/.claude` | Claude Code config directory |
| `MACMON_PROJECTS_DIR` | `$CLAUDE_CONFIG_DIR/projects` | Where Claude Code session files live |
| `MACMON_MAX_SESSIONS` | `30` | Maximum number of recent sessions to show |

Example: `MACMON_PORT=8791 python3 server.py`

Stop it with **Ctrl+C** in the terminal, or `pkill -f mac-monitor/server.py` if it runs in the
background.

## Optional: start automatically at login (launchd)

The repository includes `com.example.macmonitor.plist`. Before installing it:

1. Replace both `/ABSOLUTE/PATH/TO/mac-monitor` placeholders with the absolute path of the folder
   that contains `server.py` (for example the output of `pwd` inside that folder).
2. Optionally change the label `com.example.macmonitor` to your own reverse-DNS name (and rename
   the file to match).

Install:

```
cp com.example.macmonitor.plist ~/Library/LaunchAgents/
launchctl load ~/Library/LaunchAgents/com.example.macmonitor.plist
```

Uninstall:

```
launchctl unload ~/Library/LaunchAgents/com.example.macmonitor.plist
rm ~/Library/LaunchAgents/com.example.macmonitor.plist
```

Server output then goes to `/tmp/macmonitor.log`.

## Privacy

- The server binds to `127.0.0.1` only, so it cannot be reached from other devices or networks.
- Requests whose `Host` header is not local are rejected (DNS rebinding protection), and the one
  write action (Optimize) requires a custom header that other websites cannot send.
- It only reads local system tools' output and local Claude Code session files. It makes no
  network requests and stores nothing on disk.

## License

MIT, see [LICENSE](LICENSE).
