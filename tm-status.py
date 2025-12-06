#!/usr/bin/env python3
"""
Time Machine Status Monitor
A terminal-based dashboard for monitoring Time Machine backups.

Usage:
    tm-status              - Monitor backup status
    tm-status start        - Start a backup and monitor
    tm-status stop         - Stop the current backup
    tm-status --verbose    - Show log stream alongside dashboard
    tm-status --logs-only  - Show only the log stream

Last Updated On: 2025-12-06

Note: Progress percentage is Apple's weighted calculation, not a simple
bytes/total ratio. It factors in file count, metadata operations, and
other internal metrics for a more accurate estimate.
"""

import argparse
import re
import subprocess
import plistlib
import threading
import time
import sys
from collections import deque
from datetime import datetime, timedelta
from typing import Optional, Dict, Any, List

from rich.console import Console
from rich.live import Live
from rich.table import Table
from rich.panel import Panel
from rich.progress import Progress, BarColumn, TextColumn, TimeElapsedColumn
from rich.layout import Layout
from rich.text import Text
from rich import box


def get_tm_status() -> Optional[Dict[str, Any]]:
    """
    Fetch current Time Machine status using tmutil.
    Returns parsed plist data or None if unavailable.
    """
    try:
        result = subprocess.run(
            ['tmutil', 'status', '-X'],
            capture_output=True,
            timeout=5
        )
        if result.returncode == 0 and result.stdout:
            return plistlib.loads(result.stdout)
    except (subprocess.TimeoutExpired, plistlib.InvalidFileException):
        pass
    return None


def get_destination_info() -> Optional[Dict[str, Any]]:
    """
    Fetch Time Machine destination information.
    Returns parsed plist data or None if unavailable.
    """
    try:
        result = subprocess.run(
            ['tmutil', 'destinationinfo', '-X'],
            capture_output=True,
            timeout=5
        )
        if result.returncode == 0 and result.stdout:
            return plistlib.loads(result.stdout)
    except (subprocess.TimeoutExpired, plistlib.InvalidFileException):
        pass
    return None


class LogStreamer:
    """
    Streams Time Machine logs from macOS unified logging system.
    Runs in a background thread and collects log entries.
    Extracts metrics from CopyProgress logs to supplement tmutil status.
    """

    # Patterns for CopyProgress log parsing
    # Note: Speed/items can be "-" when still calculating, so we use optional groups
    PROGRESS_PATTERN = re.compile(
        r'Progress:\s*(\d+)%\s*done,\s*[-\d.]+%/h,\s*([\d.]+|-)\s*(\w+)?/s,\s*avg:\s*([\d.]+)\s*(\w+)/s'
    )
    ITEMS_PATTERN = re.compile(r'([\d.]+|-)\s*items/s,\s*avg:\s*([\d.]+)\s*items/s')
    # Current file can appear in two formats:
    # 1. Current: "path/to/file"  (frequent updates)
    # 2. Current: Zero KB/(l:10 MB,p:10 MB) - /full/path  (in progress blocks)
    CURRENT_FILE_PATTERN = re.compile(r'Current:\s*(?:"([^"]+)"|.*?-\s*(.+))$', re.MULTILINE)
    COPIED_PATTERN = re.compile(r'Copied:\s*(\d+)\s*\(l:([\d.]+)\s*(\w+)\s*p:([\d.]+)\s*(\w+)\)')
    THINNING_PATTERN = re.compile(r'thinning', re.IGNORECASE)
    LOCK_STATE_PATTERN = re.compile(r'LockState.*Changed from.*to.*"(\w+)"')

    def __init__(self, max_entries: int = 50):
        """
        Initialize the log streamer.

        Args:
            max_entries: Maximum number of log entries to keep in buffer
        """
        self.entries: deque = deque(maxlen=max_entries)
        self.thread: Optional[threading.Thread] = None
        self.running = False
        self.has_access = True
        self._buffer = ""  # Buffer for multiline log entries

        # Extracted metrics from logs (thread-safe via GIL for simple reads)
        self.current_file: Optional[str] = None
        self.current_speed_mbps: float = 0.0
        self.avg_speed_mbps: float = 0.0
        self.items_per_sec: float = 0.0
        self.avg_items_per_sec: float = 0.0
        self.copied_count: int = 0
        self.copied_logical_bytes: int = 0
        self.copied_physical_bytes: int = 0
        self.last_update: Optional[datetime] = None
        self.is_thinning: bool = False

    def start(self):
        """Start streaming logs in background thread."""
        if self.running:
            return

        self.running = True
        self.thread = threading.Thread(target=self._stream_logs, daemon=True)
        self.thread.start()

    def stop(self):
        """Stop the log polling."""
        self.running = False
        if self.thread:
            self.thread.join(timeout=6)  # Allow time for poll loop to exit
            self.thread = None

    def _stream_logs(self):
        """
        Background thread that polls logs using /usr/bin/log show.

        Note: We use 'log show' instead of 'log stream' because CopyProgress
        entries are not streamed in real-time - they're only visible via
        'log show' after being written to persistent storage.
        """
        last_seen_timestamp = None

        while self.running:
            try:
                # Poll recent logs (last 30 seconds to catch updates)
                result = subprocess.run(
                    [
                        '/usr/bin/log', 'show',
                        '--predicate', 'process == "backupd"',
                        '--info',
                        '--last', '30s',
                        '--style', 'syslog'
                    ],
                    capture_output=True,
                    text=True,
                    timeout=10
                )

                if result.returncode == 0 and result.stdout:
                    for line in result.stdout.split('\n'):
                        if not self.running:
                            break
                        self._process_line(line)

            except subprocess.TimeoutExpired:
                pass
            except Exception as e:
                self.has_access = False
                self.entries.append({
                    'timestamp': datetime.now(),
                    'message': f'Log access error: {e}',
                    'type': 'error'
                })

            # Poll every 5 seconds
            for _ in range(5):
                if not self.running:
                    break
                time.sleep(1)

    def _process_line(self, line: str):
        """
        Process a log line, handling multiline CopyProgress entries.

        Args:
            line: Raw log line from unified logging
        """
        line = line.rstrip()
        if not line:
            return

        # CopyProgress logs are multiline - buffer them
        if 'CopyProgress' in line:
            self._buffer = line
            return
        elif self._buffer:
            # Continue buffering until we hit a new timestamp line
            if re.match(r'\d{4}-\d{2}-\d{2}', line):
                # Process the complete buffer
                self._parse_copy_progress(self._buffer)
                self._buffer = ""
                # Process this new line too
                self._process_single_line(line)
            else:
                # Append to buffer (multiline continuation)
                self._buffer += "\n" + line
        else:
            self._process_single_line(line)

    def _process_single_line(self, line: str):
        """Process a single log line."""
        # Skip noisy XPC messages
        if 'connection invalid' in line or 'activating connection' in line:
            return

        # Check for standalone Current: lines to update current file
        if 'Current:' in line:
            file_match = self.CURRENT_FILE_PATTERN.search(line)
            if file_match:
                new_file = (file_match.group(1) or file_match.group(2) or '').strip()
                if new_file:
                    self.current_file = new_file
                    self.last_update = datetime.now()

        entry = self._parse_log_line(line)
        if entry:
            self.entries.append(entry)

    def _parse_copy_progress(self, block: str):
        """
        Parse a CopyProgress log block and extract metrics.

        Args:
            block: Complete multiline CopyProgress log entry
        """
        self.last_update = datetime.now()

        # Extract progress and speed
        progress_match = self.PROGRESS_PATTERN.search(block)
        if progress_match:
            speed_str = progress_match.group(2)
            speed_unit = progress_match.group(3) or 'MB'
            avg_speed_str = progress_match.group(4)
            avg_unit = progress_match.group(5) or 'MB'
            # Handle "-" when still calculating
            if speed_str and speed_str != '-':
                self.current_speed_mbps = self._normalize_to_mb(float(speed_str), speed_unit)
            if avg_speed_str and avg_speed_str != '-':
                self.avg_speed_mbps = self._normalize_to_mb(float(avg_speed_str), avg_unit)

        # Extract items/sec
        items_match = self.ITEMS_PATTERN.search(block)
        if items_match:
            items_str = items_match.group(1)
            avg_items_str = items_match.group(2)
            # Handle "-" when still calculating
            if items_str and items_str != '-':
                self.items_per_sec = float(items_str)
            if avg_items_str and avg_items_str != '-':
                self.avg_items_per_sec = float(avg_items_str)

        # Extract current file (handles both quoted and path formats)
        file_match = self.CURRENT_FILE_PATTERN.search(block)
        if file_match:
            # Group 1 is quoted path, group 2 is full path after dash
            self.current_file = (file_match.group(1) or file_match.group(2) or '').strip()

        # Extract copied count
        copied_match = self.COPIED_PATTERN.search(block)
        if copied_match:
            self.copied_count = int(copied_match.group(1))
            logical = float(copied_match.group(2))
            logical_unit = copied_match.group(3)
            physical = float(copied_match.group(4))
            physical_unit = copied_match.group(5)
            self.copied_logical_bytes = self._normalize_to_bytes(logical, logical_unit)
            self.copied_physical_bytes = self._normalize_to_bytes(physical, physical_unit)

        # Add summarized entry to log display
        summary = f"Progress update: {self.current_speed_mbps:.1f} MB/s, {self.items_per_sec:.0f} items/s"
        self.entries.append({
            'timestamp': self.last_update,
            'message': summary,
            'type': 'progress',
            'raw': block[:200]
        })

    def _normalize_to_mb(self, value: float, unit: str) -> float:
        """Convert speed value to MB/s."""
        unit = unit.upper()
        if unit in ('KB', 'K'):
            return value / 1024
        elif unit in ('GB', 'G'):
            return value * 1024
        elif unit in ('MB', 'M'):
            return value
        elif unit in ('B', 'BYTES'):
            return value / (1024 * 1024)
        return value

    def _normalize_to_bytes(self, value: float, unit: str) -> int:
        """Convert size value to bytes."""
        unit = unit.upper()
        multipliers = {
            'B': 1, 'BYTES': 1,
            'KB': 1024, 'K': 1024,
            'MB': 1024**2, 'M': 1024**2,
            'GB': 1024**3, 'G': 1024**3,
            'TB': 1024**4, 'T': 1024**4,
        }
        return int(value * multipliers.get(unit, 1))

    def _parse_log_line(self, line: str) -> Optional[Dict[str, Any]]:
        """
        Parse a log line and extract structured information.

        Args:
            line: Raw log line from unified logging

        Returns:
            Dictionary with timestamp, message, and type, or None to skip
        """
        entry = {
            'raw': line,
            'timestamp': datetime.now(),
            'message': line,
            'type': 'info'
        }

        # Try to extract timestamp from log line
        ts_match = re.match(r'(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})', line)
        if ts_match:
            try:
                entry['timestamp'] = datetime.strptime(ts_match.group(1), '%Y-%m-%d %H:%M:%S')
            except ValueError:
                pass

        # Classify and extract data
        if self.THINNING_PATTERN.search(line):
            entry['type'] = 'thinning'
            self.is_thinning = True
        elif 'Backup completed' in line:
            entry['type'] = 'completed'
        elif 'error' in line.lower() or 'failed' in line.lower():
            entry['type'] = 'error'
        elif self.LOCK_STATE_PATTERN.search(line):
            entry['type'] = 'lock_state'

        # Clean up message for display
        # Remove timestamp prefix for cleaner display
        msg = re.sub(r'^\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\.\d+[-+]\d+\s+\S+\s+\S+:\s*', '', line)
        msg = re.sub(r'\(TimeMachine\)\s*\[[\w.:]+\]\s*', '', msg)
        entry['message'] = msg.strip()

        return entry

    def get_metrics(self) -> Dict[str, Any]:
        """
        Get current metrics extracted from logs.

        Returns:
            Dictionary with current_file, speeds, etc.
        """
        return {
            'current_file': self.current_file,
            'current_speed_mbps': self.current_speed_mbps,
            'avg_speed_mbps': self.avg_speed_mbps,
            'items_per_sec': self.items_per_sec,
            'avg_items_per_sec': self.avg_items_per_sec,
            'copied_count': self.copied_count,
            'copied_logical_bytes': self.copied_logical_bytes,
            'copied_physical_bytes': self.copied_physical_bytes,
            'last_update': self.last_update,
            'is_thinning': self.is_thinning,
        }

    def get_recent_entries(self, count: int = 10) -> List[Dict[str, Any]]:
        """
        Get the most recent log entries.

        Args:
            count: Number of entries to return

        Returns:
            List of log entry dictionaries
        """
        return list(self.entries)[-count:]

    def get_formatted_entries(self, count: int = 10) -> List[str]:
        """
        Get formatted log entries for display.

        Args:
            count: Number of entries to return

        Returns:
            List of formatted strings
        """
        entries = self.get_recent_entries(count)
        formatted = []

        for entry in entries:
            ts = entry['timestamp'].strftime('%H:%M:%S')
            msg = entry.get('message', entry.get('raw', ''))

            # Truncate long messages
            if len(msg) > 80:
                msg = msg[:77] + '...'

            # Color based on type
            type_colors = {
                'progress': 'cyan',
                'completed': 'bold green',
                'error': 'bold red',
                'thinning': 'yellow',
                'lock_state': 'dim',
            }
            color = type_colors.get(entry['type'], 'dim')

            formatted.append(f"[dim]{ts}[/dim] [{color}]{msg}[/{color}]")

        return formatted


def format_bytes(bytes_val: int) -> str:
    """Convert bytes to human-readable format."""
    for unit in ['B', 'KB', 'MB', 'GB', 'TB']:
        if abs(bytes_val) < 1024.0:
            return f"{bytes_val:.1f} {unit}"
        bytes_val /= 1024.0
    return f"{bytes_val:.1f} PB"


def format_duration(seconds: float) -> str:
    """Convert seconds to human-readable duration."""
    if seconds < 0 or seconds > 86400 * 30:  # Cap at 30 days
        return "--:--:--"

    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    secs = int(seconds % 60)

    if hours > 0:
        return f"{hours}h {minutes}m {secs}s"
    elif minutes > 0:
        return f"{minutes}m {secs}s"
    else:
        return f"{secs}s"


def calculate_speed(bytes_history: list, time_history: list) -> float:
    """
    Calculate transfer speed from recent history.
    Returns bytes per second.
    """
    if len(bytes_history) < 2:
        return 0.0

    # Use last 10 samples for smoother average
    samples = min(10, len(bytes_history))
    bytes_delta = bytes_history[-1] - bytes_history[-samples]
    time_delta = time_history[-1] - time_history[-samples]

    if time_delta > 0:
        return bytes_delta / time_delta
    return 0.0


def create_progress_bar(percent: float, width: int = 40) -> Text:
    """Create a visual progress bar using Unicode blocks."""
    filled = int(percent * width / 100)
    remainder = (percent * width / 100) - filled

    # Use partial block characters for smoother progress
    partial_blocks = [' ', '▏', '▎', '▍', '▌', '▋', '▊', '▉', '█']
    partial_idx = int(remainder * 8)

    bar = '█' * filled
    if filled < width:
        bar += partial_blocks[partial_idx]
        bar += '░' * (width - filled - 1)

    text = Text()
    text.append('│', style='dim')
    text.append(bar[:filled], style='bold green')
    if filled < width:
        text.append(bar[filled:filled+1], style='green')
        text.append(bar[filled+1:], style='dim')
    text.append('│', style='dim')
    text.append(f' {percent:.1f}%', style='bold cyan')

    return text


def truncate_path(path: str, max_length: int = 50) -> str:
    """
    Truncate a file path intelligently, keeping the filename visible.

    Args:
        path: Full file path
        max_length: Maximum length for display

    Returns:
        Truncated path with ellipsis if needed
    """
    if len(path) <= max_length:
        return path

    # Try to keep the filename and some parent context
    parts = path.split('/')
    filename = parts[-1] if parts else path

    if len(filename) >= max_length - 3:
        return '...' + filename[-(max_length - 3):]

    # Build path from end until we hit max length
    result = filename
    for part in reversed(parts[:-1]):
        candidate = part + '/' + result
        if len(candidate) + 3 > max_length:
            return '.../' + result
        result = candidate

    return result


def create_dashboard(
    status: Optional[Dict[str, Any]],
    dest_info: Optional[Dict[str, Any]],
    speed: float,
    eta_seconds: float,
    start_time: Optional[datetime],
    log_metrics: Optional[Dict[str, Any]] = None
) -> Panel:
    """
    Create the main dashboard panel.

    Args:
        status: tmutil status data
        dest_info: tmutil destinationinfo data
        speed: Calculated speed in bytes/sec
        eta_seconds: Calculated ETA in seconds
        start_time: When backup started
        log_metrics: Optional metrics from LogStreamer for enhanced display
    """
    layout = Layout()
    console = Console()

    # Build the content
    content = Table.grid(padding=(0, 2))
    content.add_column(justify="right", style="bold")
    content.add_column(justify="left")

    if not status:
        content.add_row("Status", "[yellow]Unable to fetch Time Machine status[/yellow]")
        return Panel(content, title="[bold blue]⏱ Time Machine Monitor[/bold blue]", box=box.ROUNDED)

    running = status.get('Running', 0)
    phase = status.get('BackupPhase', 'Idle')

    # Status indicator
    if running:
        status_text = Text()
        status_text.append("● ", style="bold green")
        status_text.append("Running", style="green")
    else:
        status_text = Text()
        status_text.append("○ ", style="dim")
        status_text.append("Idle", style="dim")

    content.add_row("Status", status_text)
    content.add_row("Phase", f"[cyan]{phase}[/cyan]")

    # Destination info
    if dest_info and 'Destinations' in dest_info:
        dests = dest_info['Destinations']
        if dests:
            dest = dests[0]
            dest_name = dest.get('Name', 'Unknown')
            content.add_row("Destination", f"[white]{dest_name}[/white]")

    mount_point = status.get('DestinationMountPoint', '')
    if mount_point:
        content.add_row("Mount Point", f"[dim]{mount_point}[/dim]")

    # First backup indicator
    if status.get('FirstBackup'):
        content.add_row("", "[yellow]⚠ First Backup (Full)[/yellow]")

    content.add_row("", "")  # Spacer

    # Progress section
    progress = status.get('Progress', {})
    if progress:
        bytes_done = progress.get('bytes', 0)
        bytes_total = progress.get('totalBytes', 0)
        files_done = progress.get('files', 0)
        files_total = progress.get('totalFiles', 0)
        percent = progress.get('Percent', 0) * 100
        time_remaining = progress.get('TimeRemaining', 0)

        # Progress bar (Apple's weighted percentage)
        content.add_row("Progress", create_progress_bar(percent))

        # Bytes copied (informational, not the basis for percentage)
        bytes_text = f"{format_bytes(bytes_done)} copied of {format_bytes(bytes_total)}"
        content.add_row("Data", f"[white]{bytes_text}[/white]")

        # Files progress
        files_text = f"{files_done:,} / {files_total:,} files"
        content.add_row("Files", f"[white]{files_text}[/white]")

        content.add_row("", "")  # Spacer

        # Speed - prefer log metrics if available (more accurate real-time data)
        if log_metrics and log_metrics.get('current_speed_mbps', 0) > 0:
            current_speed = log_metrics['current_speed_mbps']
            avg_speed = log_metrics.get('avg_speed_mbps', 0)
            speed_text = f"{current_speed:.1f} MB/s"
            if avg_speed > 0:
                speed_text += f" [dim](avg: {avg_speed:.1f} MB/s)[/dim]"
            content.add_row("Speed", f"[bold green]{speed_text}[/bold green]")
        elif speed > 0:
            speed_text = f"{format_bytes(int(speed))}/s"
            content.add_row("Speed", f"[bold green]{speed_text}[/bold green]")
        else:
            content.add_row("Speed", "[dim]Calculating...[/dim]")

        # Items/sec from log metrics
        if log_metrics and log_metrics.get('items_per_sec', 0) > 0:
            items_sec = log_metrics['items_per_sec']
            avg_items = log_metrics.get('avg_items_per_sec', 0)
            items_text = f"{items_sec:.0f} items/s"
            if avg_items > 0:
                items_text += f" [dim](avg: {avg_items:.0f})[/dim]"
            content.add_row("Throughput", f"[green]{items_text}[/green]")

        # ETA (prefer Apple's TimeRemaining, fall back to our calculation)
        if time_remaining > 0:
            eta_text = format_duration(time_remaining)
            content.add_row("ETA", f"[cyan]{eta_text}[/cyan]")
        elif eta_seconds > 0 and eta_seconds < 86400 * 7:  # Less than 7 days
            eta_text = format_duration(eta_seconds)
            content.add_row("ETA", f"[cyan]{eta_text}[/cyan]")
        elif running:
            content.add_row("ETA", "[dim]Calculating...[/dim]")

        # Elapsed time
        if start_time:
            elapsed = (datetime.now() - start_time).total_seconds()
            content.add_row("Elapsed", f"[dim]{format_duration(elapsed)}[/dim]")

        # Current file from log metrics
        if log_metrics and log_metrics.get('current_file'):
            current_file = truncate_path(log_metrics['current_file'], 55)
            content.add_row("", "")  # Spacer
            content.add_row("Current", f"[dim italic]{current_file}[/dim italic]")

    elif running:
        # Show changed item count during FindingChanges phase
        changed_count = status.get('ChangedItemCount', 0)
        if changed_count > 0:
            content.add_row("Changes Found", f"[magenta]{changed_count:,}[/magenta]")
        else:
            content.add_row("Progress", "[dim]Preparing...[/dim]")

    # Timestamp
    content.add_row("", "")
    content.add_row("Updated", f"[dim]{datetime.now().strftime('%H:%M:%S')}[/dim]")

    return Panel(
        content,
        title="[bold blue]⏱ Time Machine Monitor[/bold blue]",
        subtitle="[dim]Press Ctrl+C to exit[/dim]",
        box=box.ROUNDED,
        padding=(1, 2)
    )


def create_log_panel(log_streamer: LogStreamer, max_lines: int = 15) -> Panel:
    """
    Create a panel showing recent Time Machine log entries.

    Args:
        log_streamer: The LogStreamer instance to get entries from
        max_lines: Maximum number of log lines to display

    Returns:
        Rich Panel containing formatted log entries
    """
    entries = log_streamer.get_formatted_entries(max_lines)

    if not entries:
        if not log_streamer.has_access:
            content = Text(
                "Log access denied. Terminal needs Full Disk Access.\n"
                "System Preferences > Privacy & Security > Full Disk Access",
                style="yellow"
            )
        else:
            content = Text("Waiting for Time Machine log events...", style="dim")
    else:
        content = Text()
        for i, entry in enumerate(entries):
            content.append_text(Text.from_markup(entry))
            if i < len(entries) - 1:
                content.append("\n")

    return Panel(
        content,
        title="[bold magenta]📋 Time Machine Logs[/bold magenta]",
        subtitle="[dim]Live streaming[/dim]",
        box=box.ROUNDED,
        padding=(0, 1)
    )


def create_combined_display(
    dashboard: Panel,
    log_panel: Panel
) -> Layout:
    """
    Create a combined display with dashboard and log panel.

    Args:
        dashboard: The main dashboard panel
        log_panel: The log stream panel

    Returns:
        Layout combining both panels
    """
    layout = Layout()
    layout.split_column(
        Layout(dashboard, name="dashboard", size=20),
        Layout(log_panel, name="logs")
    )
    return layout


def start_backup() -> bool:
    """
    Start a Time Machine backup.
    Returns True if backup was started successfully.
    """
    try:
        result = subprocess.run(
            ['tmutil', 'startbackup'],
            capture_output=True,
            timeout=10
        )
        return result.returncode == 0
    except subprocess.TimeoutExpired:
        return False


def stop_backup() -> bool:
    """
    Stop the current Time Machine backup.
    Returns True if backup was stopped successfully.
    """
    try:
        result = subprocess.run(
            ['tmutil', 'stopbackup'],
            capture_output=True,
            timeout=10
        )
        return result.returncode == 0
    except subprocess.TimeoutExpired:
        return False


def parse_args():
    """Parse command line arguments."""
    parser = argparse.ArgumentParser(
        description='Time Machine Status Monitor',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='''
Examples:
    tm-status              Monitor backup status
    tm-status start        Start a backup and monitor progress
    tm-status stop         Stop the current backup
    tm-status --verbose    Show log stream alongside dashboard
    tm-status --logs-only  Show only the log stream
        '''
    )
    parser.add_argument(
        'command',
        nargs='?',
        choices=['start', 'stop'],
        help='Optional command: start or stop a backup'
    )
    parser.add_argument(
        '-v', '--verbose',
        action='store_true',
        help='Show Time Machine log stream alongside the dashboard'
    )
    parser.add_argument(
        '--logs-only',
        action='store_true',
        help='Show only the Time Machine log stream (no dashboard)'
    )
    return parser.parse_args()


def main():
    """Main entry point for the Time Machine status monitor."""
    console = Console()
    args = parse_args()

    # Handle start command
    if args.command == 'start':
        status = get_tm_status()
        if status and status.get('Running', 0):
            console.print("[yellow]Backup already running.[/yellow]\n")
        else:
            console.print("[bold blue]Starting Time Machine backup...[/bold blue]")
            if start_backup():
                console.print("[green]Backup started successfully.[/green]\n")
                time.sleep(2)  # Give it a moment to initialize
            else:
                console.print("[red]Failed to start backup.[/red]")
                sys.exit(1)

    # Handle stop command
    elif args.command == 'stop':
        status = get_tm_status()
        if not status or not status.get('Running', 0):
            console.print("[yellow]No backup is currently running.[/yellow]")
            sys.exit(0)
        else:
            console.print("[bold yellow]Stopping Time Machine backup...[/bold yellow]")
            if stop_backup():
                console.print("[green]Backup stopped.[/green]")
            else:
                console.print("[red]Failed to stop backup.[/red]")
            sys.exit(0)

    # History for speed calculation
    bytes_history = []
    time_history = []
    start_time = None
    was_running = False

    # Initialize log streamer - always start it to get enhanced metrics
    # Even in non-verbose mode, we use log data for speed/current file
    log_streamer = LogStreamer()
    log_streamer.start()

    # Determine display mode
    if args.logs_only:
        mode_text = "Log Stream"
    elif args.verbose:
        mode_text = "Dashboard + Logs"
    else:
        mode_text = "Dashboard (Enhanced)"

    console.print(f"[bold blue]Starting Time Machine Monitor ({mode_text})...[/bold blue]\n")

    if args.verbose or args.logs_only:
        console.print("[dim]Note: Log streaming requires Full Disk Access for Terminal.[/dim]\n")

    try:
        with Live(console=console, refresh_per_second=1, screen=False) as live:
            while True:
                status = get_tm_status()
                dest_info = get_destination_info()

                # Track when backup started
                running = status.get('Running', 0) if status else 0
                if running and not was_running:
                    start_time = datetime.now()
                    bytes_history.clear()
                    time_history.clear()
                elif not running:
                    start_time = None
                was_running = running

                # Update history for speed calculation
                if status and 'Progress' in status:
                    progress = status['Progress']
                    bytes_done = progress.get('bytes', 0)
                    current_time = time.time()

                    bytes_history.append(bytes_done)
                    time_history.append(current_time)

                    # Keep only last 60 samples (1 minute at 1 sample/sec)
                    if len(bytes_history) > 60:
                        bytes_history.pop(0)
                        time_history.pop(0)

                # Calculate speed and ETA
                speed = calculate_speed(bytes_history, time_history)

                eta_seconds = 0
                if status and 'Progress' in status and speed > 0:
                    progress = status['Progress']
                    bytes_remaining = progress.get('totalBytes', 0) - progress.get('bytes', 0)
                    if bytes_remaining > 0:
                        eta_seconds = bytes_remaining / speed

                # Get log metrics for enhanced display
                log_metrics = log_streamer.get_metrics()

                # Create display based on mode
                if args.logs_only:
                    # Show only log panel
                    display = create_log_panel(log_streamer, max_lines=30)
                elif args.verbose:
                    # Show dashboard and log panel combined
                    dashboard = create_dashboard(
                        status, dest_info, speed, eta_seconds, start_time, log_metrics
                    )
                    log_panel = create_log_panel(log_streamer, max_lines=10)
                    display = create_combined_display(dashboard, log_panel)
                else:
                    # Standard dashboard with enhanced metrics from logs
                    display = create_dashboard(
                        status, dest_info, speed, eta_seconds, start_time, log_metrics
                    )

                live.update(display)
                time.sleep(1)

    except KeyboardInterrupt:
        console.print("\n[dim]Monitor stopped.[/dim]")
    finally:
        # Clean up log streamer
        log_streamer.stop()
        sys.exit(0)


if __name__ == '__main__':
    main()
