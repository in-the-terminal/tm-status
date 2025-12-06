# tm-status

A terminal-based dashboard for monitoring macOS Time Machine backups.

![tm-status screenshot](screenshot.png)

## Features

- Live-updating dashboard with progress bar
- Transfer speed calculation (smoothed average)
- ETA estimation
- File and data progress tracking
- Changed files count during scanning phase
- Start/stop backup commands
- First backup indicator

## Installation

### Requirements

- macOS (uses `tmutil`)
- Python 3.8+
- `rich` library

### Quick Install

```bash
# Install dependencies
pip3 install rich

# Clone the repo
git clone https://github.com/yourusername/tm-status.git
cd tm-status

# Install to your bin directory
cp tm-status.py ~/bin/tm-status
chmod +x ~/bin/tm-status
```

### Or install directly

```bash
pip3 install rich
curl -o ~/bin/tm-status https://raw.githubusercontent.com/yourusername/tm-status/main/tm-status.py
chmod +x ~/bin/tm-status
```

## Usage

```bash
# Monitor backup status (default)
tm-status

# Start a backup and monitor progress
tm-status start

# Stop the current backup
tm-status stop

# Show help
tm-status --help
```

## Display

During a backup, you'll see:

```
╭──────────── ⏱ Time Machine Monitor ────────────╮
│                                                │
│     Status  ● Running                          │
│      Phase  Copying                            │
│ Destination  time-machine-backups              │
│              ⚠ First Backup (Full)             │
│                                                │
│   Progress  │████████░░░░░░░░░░░░│ 42.3%      │
│       Data  394.2 GB / 930.5 GB               │
│      Files  3,847,291 / 9,190,691 files       │
│                                                │
│      Speed  85.3 MB/s                         │
│        ETA  1h 45m 23s                        │
│    Elapsed  2h 12m 05s                        │
│                                                │
│    Updated  20:48:32                          │
│                                                │
╰─────────── Press Ctrl+C to exit ───────────────╯
```

During the scanning phase:

```
╭──────────── ⏱ Time Machine Monitor ────────────╮
│                                                │
│         Status  ● Running                      │
│          Phase  FindingChanges                 │
│    Destination  time-machine-backups           │
│                                                │
│  Changes Found  18,642                         │
│                                                │
│        Updated  10:15:32                       │
│                                                │
╰─────────── Press Ctrl+C to exit ───────────────╯
```

## License

MIT

## Last Updated On: 2025-12-06
