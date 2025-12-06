#!/usr/bin/env python3
"""
Time Machine Status Monitor
A terminal-based dashboard for monitoring Time Machine backups.

Usage:
    tm-status          - Monitor backup status
    tm-status start    - Start a backup and monitor
    tm-status stop     - Stop the current backup

Last Updated On: 2025-12-06

Note: Progress percentage is Apple's weighted calculation, not a simple
bytes/total ratio. It factors in file count, metadata operations, and
other internal metrics for a more accurate estimate.
"""

import argparse
import subprocess
import plistlib
import time
import sys
from datetime import datetime, timedelta
from typing import Optional, Dict, Any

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


def create_dashboard(
    status: Optional[Dict[str, Any]],
    dest_info: Optional[Dict[str, Any]],
    speed: float,
    eta_seconds: float,
    start_time: Optional[datetime]
) -> Panel:
    """Create the main dashboard panel."""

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

        # Speed (our calculation)
        if speed > 0:
            speed_text = f"{format_bytes(int(speed))}/s"
            content.add_row("Speed", f"[bold green]{speed_text}[/bold green]")
        else:
            content.add_row("Speed", "[dim]Calculating...[/dim]")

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
    tm-status          Monitor backup status
    tm-status start    Start a backup and monitor progress
    tm-status stop     Stop the current backup
        '''
    )
    parser.add_argument(
        'command',
        nargs='?',
        choices=['start', 'stop'],
        help='Optional command: start or stop a backup'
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

    console.print("[bold blue]Starting Time Machine Monitor...[/bold blue]\n")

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

                # Create and display dashboard
                dashboard = create_dashboard(status, dest_info, speed, eta_seconds, start_time)
                live.update(dashboard)

                time.sleep(1)

    except KeyboardInterrupt:
        console.print("\n[dim]Monitor stopped.[/dim]")
        sys.exit(0)


if __name__ == '__main__':
    main()
