# `dockver`

![Version](https://img.shields.io/badge/version-2.9.0-blue.svg)
![Platform](https://img.shields.io/badge/platform-Linux-lightgrey.svg)
![License](https://img.shields.io/badge/license-MIT-green.svg)

**`dockver`** is a single-file Docker Compose local vs. upstream image version checker and interactive TUI/CLI powered by the [`ncrush`](https://github.com/hu5h55/ncrush) terminal UI/UX standard (alongside [`mdamn`](https://github.com/hu5h55/mdamn) and [`nbom`](https://github.com/hu5h55/nbom)).

It scans a directory of Docker Compose stacks, inspects local images and running containers, queries upstream registries **without pulling image layers or consuming Docker Hub pull quota**, and provides progressive drill-down actions with live byte-level pull telemetry.

---

## Features

- **Host-Wide Auto-Discovery (Run From Anywhere)**:
  - Run bare `dockver` from any directory — if the current directory contains no compose files, `dockver` automatically discovers every Compose stack on the host via Docker Engine container labels (`com.docker.compose.project.config_files` / `working_dir`), scans sibling folders of discovered stack roots to catch `docker compose down` stacks too, and includes standalone `docker run` containers.
  - Standing inside a single stack directory scopes cleanly to that stack; pass `-A` / `--all` to force host-wide discovery from anywhere, or pass an explicit directory path (`dockver /path/to/stacks`).
- **Zero-Pull-Quota Upstream Checks**:
  - Docker Hub images query the public Hub metadata API (`hub.docker.com/v2/...`), consuming **0 pull quota** and remaining immune to anonymous `429 Too Many Requests` limits.
  - Non-Docker-Hub registries (`ghcr.io`, `lscr.io`, `quay.io`, etc.) inspect manifests via `docker buildx imagetools inspect` without pulling layers.
  - Respects `.env` variable expansion (`${VAR}`, `${VAR:-default}`), Docker Compose file precedence (`compose.yaml` > `compose.yml` > `docker-compose.yml` > `docker-compose.yaml`), and `@sha256:` pinned images.
- **Progressive Drill-Down TUI (Strict 1-Cell Glyph Discipline)**:
  - **Level 0 Overview**: Compact rounded-box table (`<= 108` columns, scaling smoothly to 84 cols) with collapsible multi-service stack trees (`▾ stack/ (N)`), a 2-row selected preview strip, and an anchored `[a] Update All Outdated` action row.
  - **Level 1 Focused Deep-Dive (`Enter` / `→`)**: Service or stack details comparing local vs. upstream version, build dates, digests, compressed/uncompressed sizes, OCI labels (`i`), inline container logs (`l`), and targeted re-checks (`r`).
  - **Level 2 Action Checkpoint (`[y] Yes` / `[n] No` / `[i] Info`)**: Confirmation modal displaying exact commands, risk level, pre-pull compressed download estimates, and smart update safety (recreates running containers only; stopped containers pull only and remain stopped).
- **Live Docker Socket Pull Progress & Automatic Failure Diagnosis**:
  - Streams JSON layer events directly from `/var/run/docker.sock` (`POST /images/create`) with real-time progress bar, `MB / total MB`, rolling 3-second `MB/s` rate, and per-layer status counts.
  - Deduplicates pulls across services sharing an image and skips dependent `up -d` steps when a pull fails.
  - Automatically classifies failures into **`[SOLVABLE]`**, **`[COMPOSE MISTAKE]`**, or **`[TRANSIENT]`** with concrete remediation steps (reopenable anytime via `f`).
- **Docker Storage & Stale Image/Volume/Cache Hygiene**:
  - Audits Docker Engine `/system/df` via `/var/run/docker.sock` concurrently during scans (zero extra scan latency, with timeout fallback if a huge volume slows volume `du`).
  - Anchored `[c] Storage & Cleanup` bar on Overview (hotkey `c`) + compact storage strip in static mode (`-s`), plus standalone `dockver --hygiene [--json]`.
  - Drill-down view spotlights dangling `<none>` images, unused tagged images, build cache, and oversized local volumes on `/`, with Level 2 checkpointed cleanup actions (`docker image prune`, `docker image prune -a`, `docker builder prune`, `docker volume prune`).
- **Static CLI, JSON & Adaptive Light/Dark Terminal Modes (`ncrush`)**:
  - Auto-detects light vs. dark terminal backgrounds via live OSC 11 queries (with `COLORFGBG` fallback and native `\033[39m` foreground) — zero theme selector required.
  - Embeds the subtle border-toned breathing `⬡`/`⬢` [`ncrush`](https://github.com/hu5h55/ncrush) signature in the bottom-right box border (static dim `⬡` when piped/`-s`).
  - Automatically falls back to static color output when piped or run non-interactively (`-s` / `--static`), or emits machine-readable JSON (`--json`).

---

## Requirements

- **OS**: Linux with Docker Engine (`/var/run/docker.sock`)
- **Python**: Python 3.8+ with `PyYAML` (`python3-yaml`)
- **Docker CLI**: `docker`, `docker compose`, and `docker buildx` (for non-Docker-Hub manifest inspection)

```bash
sudo apt update && sudo apt install -y python3-yaml
```

---

## Installation & Usage

### Symlink (recommended, zero build step)

```bash
chmod +x dockver.py
ln -sfn "$(pwd)/dockver.py" ~/.local/bin/dockver
```

### Editable / Pip Install

```bash
pip install -e .
```

### Commands

```bash
dockver                       # Auto-discover current dir or host-wide stacks & containers (TUI)
dockver -A                    # Force host-wide discovery even from inside a single stack dir
dockver /home/hu5h/docker     # Scan a specific Docker stacks directory
dockver -s                    # Print static overview table and exit
dockver -u                    # Show only outdated / restart-needed / error services
dockver --hygiene             # Inspect Docker storage, stale images, volumes & build cache only
dockver --hygiene --json      # Emit raw Docker storage hygiene JSON
dockver --json                # Emit raw JSON telemetry
dockver -w 12                 # Override parallel registry query workers (default: 8)
dockver --version             # Print version
dockver --help                # Print help
```

### Interactive Hotkeys

| Key | Action |
| :--- | :--- |
| `↑` / `↓` or `k` / `j` | Move selection |
| `Enter` / `→` | Drill down into service/stack details & actions |
| `Space` / `←` | Collapse or expand multi-service stack folder |
| `a` | Open Update All Outdated batch checkpoint |
| `c` | Open Docker Storage & Cleanup view (stale images, volumes, build cache) |
| `u` | Toggle updates-only filter |
| `r` | Re-scan selected service or all stacks |
| `l` / `i` | Toggle container logs / full OCI labels (in detail view) |
| `f` | Reopen latest Failure Diagnosis Report |
| `Esc` / `b` / `q` | Back up one level / quit |

---

## Testing

```bash
python3 -m unittest discover -s tests -v
```
