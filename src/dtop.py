#!/usr/bin/env python3
"""
dtop - a lightweight, interactive process monitor inspired by btop.

Key ideas:
- No external dependencies; uses /proc and ps for data.
- Double-buffered, asymmetric diff renderer to reduce terminal churn.
- Fast keyboard toggles for sort modes and pausing.
"""

from __future__ import annotations

import argparse
import curses
import os
import subprocess
import time
from dataclasses import dataclass
from typing import Iterable, List, Optional, Tuple


@dataclass
class CpuTimes:
    user: int
    nice: int
    system: int
    idle: int
    iowait: int
    irq: int
    softirq: int
    steal: int

    @property
    def total(self) -> int:
        return (
            self.user
            + self.nice
            + self.system
            + self.idle
            + self.iowait
            + self.irq
            + self.softirq
            + self.steal
        )


@dataclass
class ProcessRow:
    pid: int
    name: str
    command: str
    cpu: float
    mem: float
    state: str
    priority: int
    nice: int


class DiffBuffer:
    """
    Tracks the previous frame and only redraws changed rows.
    This asymmetric flip mirrors btop's idea of comparing front/back buffers
    to keep the terminal from flickering while still being fast.
    """

    def __init__(self, window: curses.window):
        self.window = window
        self.previous: List[str] = []

    def reset(self, window: curses.window) -> None:
        self.window = window
        self.previous = []

    def render(self, lines: Iterable[str]) -> None:
        height, width = self.window.getmaxyx()
        width = max(1, width - 1)
        normalized: List[str] = []

        for idx, line in enumerate(lines):
            if idx >= height:
                break
            normalized.append(line[:width].ljust(width))

        # Clear remaining rows from the old frame to avoid stale text.
        while len(normalized) < height:
            normalized.append(" " * width)

        for row, text in enumerate(normalized):
            if row >= len(self.previous) or self.previous[row] != text:
                try:
                    self.window.addstr(row, 0, text)
                except curses.error:
                    # Ignore writes that race with terminal resizes.
                    pass

        self.window.refresh()
        self.previous = normalized


def parse_cpu_line(line: str) -> CpuTimes:
    parts = line.split()
    fields = list(map(int, parts[1:9]))  # user nice system idle iowait irq softirq steal
    return CpuTimes(*fields)


def read_cpu_times() -> CpuTimes:
    with open("/proc/stat", "r", encoding="utf-8") as handle:
        first = handle.readline()
    if not first.startswith("cpu"):
        raise RuntimeError("Unexpected /proc/stat format")
    return parse_cpu_line(first)


def cpu_usage(prev: Optional[CpuTimes], curr: CpuTimes) -> float:
    if prev is None:
        return 0.0
    delta_total = curr.total - prev.total
    delta_idle = curr.idle - prev.idle
    if delta_total <= 0:
        return 0.0
    return max(0.0, min(100.0, (1.0 - (delta_idle / delta_total)) * 100.0))


def read_meminfo() -> Tuple[int, int]:
    total = 0
    available = 0
    with open("/proc/meminfo", "r", encoding="utf-8") as handle:
        for line in handle:
            if line.startswith("MemTotal:"):
                total = int(line.split()[1]) * 1024
            elif line.startswith("MemAvailable:"):
                available = int(line.split()[1]) * 1024
            if total and available:
                break
    if not total:
        raise RuntimeError("Unable to read MemTotal")
    used = max(0, total - available)
    return total, used


def read_loadavg() -> Tuple[float, float, float]:
    with open("/proc/loadavg", "r", encoding="utf-8") as handle:
        parts = handle.readline().split()
    return float(parts[0]), float(parts[1]), float(parts[2])


def read_uptime_seconds() -> float:
    with open("/proc/uptime", "r", encoding="utf-8") as handle:
        return float(handle.readline().split()[0])


def read_net_bytes() -> Tuple[int, int]:
    """
    Returns (rx_bytes, tx_bytes) summed across interfaces except loopback.
    """
    rx = 0
    tx = 0
    with open("/proc/net/dev", "r", encoding="utf-8") as handle:
        for line in handle:
            if ":" not in line:
                continue
            iface, data = line.split(":", 1)
            iface = iface.strip()
            if iface == "lo":
                continue
            fields = data.split()
            if len(fields) < 9:
                continue
            rx += int(fields[0])
            tx += int(fields[8])
    return rx, tx


def read_disk_bytes() -> Tuple[int, int]:
    """
    Rough disk bytes (read, write) aggregated from /proc/diskstats.
    Uses 512-byte sectors as kernel default.
    """
    read_bytes = 0
    write_bytes = 0
    with open("/proc/diskstats", "r", encoding="utf-8") as handle:
        for line in handle:
            parts = line.split()
            if len(parts) < 14:
                continue
            name = parts[2]
            # Skip loop and ram devices.
            if name.startswith("loop") or name.startswith("ram"):
                continue
            sectors_read = int(parts[5])
            sectors_written = int(parts[9])
            read_bytes += sectors_read * 512
            write_bytes += sectors_written * 512
    return read_bytes, write_bytes


def read_swapinfo() -> Tuple[int, int]:
    total = 0
    free = 0
    with open("/proc/meminfo", "r", encoding="utf-8") as handle:
        for line in handle:
            if line.startswith("SwapTotal:"):
                total = int(line.split()[1]) * 1024
            elif line.startswith("SwapFree:"):
                free = int(line.split()[1]) * 1024
            if total and free:
                break
    used = max(0, total - free)
    return total, used


def format_bytes(num: int) -> str:
    suffixes = ["B", "K", "M", "G", "T"]
    value = float(num)
    for suffix in suffixes:
        if abs(value) < 1024.0 or suffix == suffixes[-1]:
            return f"{value:0.1f}{suffix}"
        value /= 1024.0
    return f"{value:0.1f}T"


def format_seconds(seconds: float) -> str:
    minutes, sec = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    if days:
        return f"{days}d {hours:02d}:{minutes:02d}:{sec:02d}"
    return f"{hours:02d}:{minutes:02d}:{sec:02d}"


def parse_process_line(line: str) -> Optional[ProcessRow]:
    # Allow an optional command column at the end (args may include spaces).
    parts = line.strip().split(None, 7)
    if len(parts) < 7:
        return None
    try:
        pid = int(parts[0])
        name = parts[1]
        cpu = float(parts[2])
        mem = float(parts[3])
        state = parts[4]
        priority = int(parts[5])
        nice = int(parts[6])
        command = parts[7] if len(parts) >= 8 else name
        return ProcessRow(pid, name, command, cpu, mem, state, priority, nice)
    except ValueError:
        return None


def collect_processes(
    sort_by: str,
    descending: bool,
    state_filter: Optional[str],
) -> List[ProcessRow]:
    cmd = ["ps", "-eo", "pid,comm,pcpu,pmem,state,pri,nice,args", "--no-headers"]
    output = subprocess.check_output(cmd, text=True, stderr=subprocess.DEVNULL)
    processes: List[ProcessRow] = []
    for line in output.splitlines():
        row = parse_process_line(line)
        if not row:
            continue
        if state_filter and row.state != state_filter:
            continue
        processes.append(row)

    key_map = {
        "cpu": lambda p: p.cpu,
        "mem": lambda p: p.mem,
        "pid": lambda p: p.pid,
    }
    key = key_map.get(sort_by, key_map["cpu"])
    processes.sort(key=key, reverse=descending)
    return processes


def cpu_bar(percent: float, width: int) -> str:
    width = max(1, width)
    filled = int((percent / 100.0) * width)
    filled = max(0, min(width, filled))
    return "[" + "#" * filled + "-" * (width - filled) + "]"


def summary_lines(
    cpu_percent: float,
    mem_total: int,
    mem_used: int,
    loadavg: Tuple[float, float, float],
    proc_count: int,
    sort_by: str,
    descending: bool,
    paused: bool,
    interval: float,
    width: int,
) -> List[str]:
    mem_percent = (mem_used / mem_total * 100.0) if mem_total else 0.0
    lines: List[str] = []
    lines.append(
        f"dtop | CPU {cpu_percent:5.1f}% {cpu_bar(cpu_percent, 18)} "
        f"| MEM {format_bytes(mem_used)}/{format_bytes(mem_total)} ({mem_percent:4.1f}%) "
        f"| Procs {proc_count} | {'PAUSED' if paused else 'LIVE'}"
    )
    lines.append(
        f"Load {loadavg[0]:.2f} {loadavg[1]:.2f} {loadavg[2]:.2f} "
        f"| sort={sort_by} {'desc' if descending else 'asc'} "
        f"| interval {interval:0.1f}s"
    )
    return [line[: max(1, width - 1)] for line in lines]


def system_lines(
    uptime_seconds: float,
    mem_total: int,
    mem_used: int,
    swap_total: int,
    swap_used: int,
    net_rate: Tuple[float, float],
    disk_rate: Tuple[float, float],
    state_counts: dict,
    width: int,
) -> List[str]:
    lines: List[str] = []
    mem_percent = (mem_used / mem_total * 100.0) if mem_total else 0.0
    swap_percent = (swap_used / swap_total * 100.0) if swap_total else 0.0
    lines.append(
        f"Uptime {format_seconds(uptime_seconds)} | Mem {mem_percent:4.1f}% Swap {swap_percent:4.1f}%"
    )
    lines.append(
        f"Net rx {format_bytes(int(net_rate[0]))}/s tx {format_bytes(int(net_rate[1]))}/s "
        f"| Disk r {format_bytes(int(disk_rate[0]))}/s w {format_bytes(int(disk_rate[1]))}/s"
    )
    # Show a compact state histogram.
    state_bits = []
    for key in ("R", "S", "D", "T", "Z", "I"):
        count = state_counts.get(key, 0)
        state_bits.append(f"{key}:{count}")
    lines.append("States " + " ".join(state_bits))
    return [line[: max(1, width - 1)] for line in lines]


def process_lines(
    processes: List[ProcessRow],
    show_command: bool,
    width: int,
    height: int,
) -> List[str]:
    name_width = max(8, width - 36)
    header = (
        f"{'PID':>6} {'CPU%':>6} {'MEM%':>6} {'ST':<3} "
        f"{'PRI':>4} {'NI':>4} {'NAME/CMD':<{name_width}}"
    )
    lines: List[str] = [header[: max(1, width - 1)]]

    available_rows = max(0, height - len(lines))
    for row in processes[:available_rows]:
        label = row.command if show_command and row.command else row.name
        if len(label) > name_width:
            label = label[: max(0, name_width - 3)] + "..."
        lines.append(
            f"{row.pid:>6} {row.cpu:>6.1f} {row.mem:>6.1f} {row.state:<3} "
            f"{row.priority:>4} {row.nice:>4} {label:<{name_width}}"
        )
    # Ensure the lines do not exceed width for the diff buffer.
    return [line[: max(1, width - 1)] for line in lines]


def footer_lines(width: int) -> List[str]:
    help_line = (
        "[q]quit [space]pause [c/m/p]sort [d]toggle order "
        "[a]cmd/name [f]state filter [i/o]-interval"
    )
    extras = "[h]refresh diff reset"
    return [
        help_line[: max(1, width - 1)],
        extras[: max(1, width - 1)],
    ]


def apply_sort_and_filter(
    processes: List[ProcessRow],
    sort_by: str,
    descending: bool,
    state_filter: Optional[str],
) -> List[ProcessRow]:
    key_map = {
        "cpu": lambda p: p.cpu,
        "mem": lambda p: p.mem,
        "pid": lambda p: p.pid,
    }
    key = key_map.get(sort_by, key_map["cpu"])
    filtered = [p for p in processes if not state_filter or p.state == state_filter]
    return sorted(filtered, key=key, reverse=descending)


def event_loop(stdscr: curses.window, interval: float) -> None:
    curses.curs_set(0)
    curses.start_color()
    curses.use_default_colors()
    curses.init_pair(1, curses.COLOR_CYAN, -1)
    curses.init_pair(2, curses.COLOR_YELLOW, -1)
    curses.init_pair(3, curses.COLOR_GREEN, -1)
    curses.init_pair(4, curses.COLOR_MAGENTA, -1)
    stdscr.nodelay(True)

    # Window bookkeeping for the asymmetric diff buffers.
    def make_layout(height: int, width: int):
        footer_h = 2 if height >= 10 else (1 if height >= 6 else 0)
        available = height - footer_h
        summary_h = 3 if available >= 10 else (2 if available >= 6 else 1)
        available -= summary_h
        system_h = 3 if available >= 7 else (2 if available >= 4 else 1)
        available -= system_h
        process_h = max(1, available)

        summary_win = curses.newwin(summary_h, width, 0, 0)
        system_win = curses.newwin(system_h, width, summary_h, 0)
        process_win = curses.newwin(process_h, width, summary_h + system_h, 0)
        windows = {
            "summary": summary_win,
            "system": system_win,
            "process": process_win,
        }
        if footer_h > 0:
            footer_y = summary_h + system_h + process_h
            footer_h = min(footer_h, max(0, height - footer_y))
            if footer_h > 0:
                windows["footer"] = curses.newwin(footer_h, width, footer_y, 0)
        return windows

    height, width = stdscr.getmaxyx()
    windows = make_layout(height, width)
    diffs = {name: DiffBuffer(win) for name, win in windows.items()}

    prev_cpu: Optional[CpuTimes] = None
    prev_net: Optional[Tuple[int, int]] = None
    prev_disk: Optional[Tuple[int, int]] = None
    last_sample_time: Optional[float] = None

    cpu_percent = 0.0
    mem_total, mem_used = read_meminfo()
    swap_total, swap_used = read_swapinfo()
    loadavg = read_loadavg()
    uptime_seconds = read_uptime_seconds()
    net_rate = (0.0, 0.0)
    disk_rate = (0.0, 0.0)

    sort_by = "cpu"
    descending = True
    paused = False
    show_command = False
    state_filter: Optional[str] = None

    processes_raw = collect_processes(sort_by, descending, None)
    processes_view = apply_sort_and_filter(processes_raw, sort_by, descending, state_filter)

    while True:
        start = time.time()
        new_height, new_width = stdscr.getmaxyx()
        if (new_height, new_width) != (height, width):
            curses.resizeterm(new_height, new_width)
            height, width = new_height, new_width
            windows = make_layout(height, width)
            for name, win in windows.items():
                diffs.setdefault(name, DiffBuffer(win)).reset(win)

        key = stdscr.getch()
        if key != -1:
            ch = chr(key) if 0 <= key <= 255 else ""
            if ch in ("q", "Q"):
                break
            if ch in (" ",):
                paused = not paused
            elif ch in ("c", "C"):
                sort_by, descending = "cpu", True
            elif ch in ("m", "M"):
                sort_by, descending = "mem", True
            elif ch in ("p", "P"):
                sort_by, descending = "pid", False
            elif ch in ("d", "D"):
                descending = not descending
            elif ch in ("a", "A"):
                show_command = not show_command
            elif ch in ("f", "F"):
                cycle = [None, "R", "S", "D", "Z"]
                idx = cycle.index(state_filter) if state_filter in cycle else 0
                state_filter = cycle[(idx + 1) % len(cycle)]
            elif ch in ("i", "I"):
                interval = max(0.1, interval - 0.1)
            elif ch in ("o", "O"):
                interval = min(5.0, interval + 0.1)
            elif ch in ("h", "H"):
                for buffer in diffs.values():
                    buffer.previous = []

        if not paused:
            curr_time = time.time()
            curr_cpu = read_cpu_times()
            cpu_percent = cpu_usage(prev_cpu, curr_cpu)
            prev_cpu = curr_cpu
            mem_total, mem_used = read_meminfo()
            swap_total, swap_used = read_swapinfo()
            loadavg = read_loadavg()
            uptime_seconds = read_uptime_seconds()

            net_bytes = read_net_bytes()
            disk_bytes = read_disk_bytes()
            if prev_net is not None and prev_disk is not None and last_sample_time:
                elapsed = max(0.001, curr_time - last_sample_time)
                net_rate = (
                    max(0.0, (net_bytes[0] - prev_net[0]) / elapsed),
                    max(0.0, (net_bytes[1] - prev_net[1]) / elapsed),
                )
                disk_rate = (
                    max(0.0, (disk_bytes[0] - prev_disk[0]) / elapsed),
                    max(0.0, (disk_bytes[1] - prev_disk[1]) / elapsed),
                )
            prev_net = net_bytes
            prev_disk = disk_bytes
            last_sample_time = curr_time

            processes_raw = collect_processes(sort_by, descending, None)
            processes_view = apply_sort_and_filter(processes_raw, sort_by, descending, state_filter)
        else:
            # Allow re-sorting and re-filtering of the frozen snapshot without re-sampling.
            processes_view = apply_sort_and_filter(processes_raw, sort_by, descending, state_filter)

        state_counts = {}
        for proc in processes_raw:
            state_counts[proc.state] = state_counts.get(proc.state, 0) + 1

        # Render windows with a little color separation.
        windows["summary"].attrset(curses.color_pair(1) | curses.A_BOLD)
        windows["system"].attrset(curses.color_pair(2))
        windows["process"].attrset(curses.color_pair(3))
        if "footer" in windows:
            windows["footer"].attrset(curses.color_pair(4))

        diffs["summary"].render(
            summary_lines(
                cpu_percent,
                mem_total,
                mem_used,
                loadavg,
                len(processes_raw),
                sort_by,
                descending,
                paused,
                interval,
                windows["summary"].getmaxyx()[1],
            )
        )
        diffs["system"].render(
            system_lines(
                uptime_seconds,
                mem_total,
                mem_used,
                swap_total,
                swap_used,
                net_rate,
                disk_rate,
                state_counts,
                windows["system"].getmaxyx()[1],
            )
        )
        proc_height, proc_width = windows["process"].getmaxyx()
        diffs["process"].render(
            process_lines(
                processes_view,
                show_command,
                proc_width,
                proc_height,
            )
        )
        if "footer" in windows:
            diffs["footer"].render(footer_lines(windows["footer"].getmaxyx()[1]))

        elapsed = time.time() - start
        sleep_time = max(0.05, interval - elapsed)
        time.sleep(sleep_time)


def main() -> None:
    parser = argparse.ArgumentParser(description="dtop - interactive process monitor")
    parser.add_argument(
        "--interval",
        "-i",
        type=float,
        default=1.0,
        help="refresh interval in seconds (default: 1.0)",
    )
    args = parser.parse_args()

    if not os.path.exists("/proc/stat"):
        raise SystemExit("This tool requires /proc (Linux).")

    curses.wrapper(lambda stdscr: event_loop(stdscr, interval=max(0.1, args.interval)))


if __name__ == "__main__":
    main()
