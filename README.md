# dtop

An interactive, curses-based process monitor inspired by btop. It reads Linux `/proc` data and `ps` output, then renders across multiple panes (summary, system metrics, process table, footer/help) with a diff buffer that only updates changed rows to keep the terminal stable and colorful.

## Features
- Live CPU/memory/load plus network and disk throughput, swap, uptime, and process state histogram.
- Sorted process table (`cpu`, `mem`, `pid`) with ascending/descending toggle and command/name toggle.
- Pause to freeze the snapshot while still re-sorting and filtering locally.
- Multi-window layout (summary, system info, process list, footer/help) with simple color accents.
- No external dependencies; works anywhere `/proc` and `ps` are available.

## Usage
```bash
python src/dtop.py            # default 1s interval
python src/dtop.py -i 0.5     # faster refresh
```

Controls inside dtop:
- `q` quit
- `space` pause/resume
- `c` sort by CPU
- `m` sort by memory
- `p` sort by PID
- `d` toggle ascending/descending
- `a` toggle command vs. short name
- `f` cycle state filter (all/R/S/D/Z)
- `i` / `o` decrease/increase refresh interval
- `h` reset the diff buffers (force repaint)

## Implementation notes
- CPU percent is computed from `/proc/stat` deltas for a smooth current reading.
- Memory uses MemTotal and MemAvailable to match what the kernel would report to top.
- Rendering uses a double-buffer diff so only changed lines are redrawn (asymmetric flip) per window, mirroring the feel of tools like btop without heavy dependencies.
- Network throughput uses `/proc/net/dev` (excluding loopback) and disk throughput uses `/proc/diskstats` sector deltas.
