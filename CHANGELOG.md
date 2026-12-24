# Changelog

All notable changes to **`dockver`** (`dockver.py`) will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [2.9.1] - 2026-12-25

### Changed
- **Dynamic Full-Width Layout**: Removed hardcoded `108`-column outer cap and `28`-column service column cap in `compute_layout()` so `dockver` scales dynamically across the full terminal width.

---

## [2.9.0] - 2026-12-25

### Added
- **Zero Trust Workload Audit (`-z` / `--zero-trust`)**: Added `collect_docker_zero_trust()` and `render_zero_trust_static()` providing a strictly read-only Docker container isolation audit (zero image pulls, zero mutations) flagging `privileged`, `host-net`, `host-pid`, `/var/run/docker.sock` mounts, `floating-tag`, `wildcard-port`, and `root-user`, with full `--json` and `ncrush` static box support.

---

## [2.8.1] - 2026-12-20

### Added
- **Root Symmetric Bottom Border (`ncrush` v1.5.0 — `╰─⠋───⬡─╯`)**: Permanently anchored a border-toned Braille heartbeat (`⠋..⠏`, static dim `⠋` in `-s` mode) at bottom-left `chars[1]` (`+1` from `╰`) mirrored with the bottom-right `⬡`/`⬢` signature at `chars[-2]` (`-1` from `╯`), pulsing both cells atomically in `read_key_pulsed()`.

---

## [2.8.0] - 2026-12-20

### Added & Fixed
- **`ncrush` v1.4.0 Unix / Emacs / `less` / Vim Navigation**:
  - Viewport-aware full-page (`v`, `Ctrl+V`, `Ctrl+F`, `PgDn` and `V`, `Alt+V`, `Ctrl+B`, `PgUp`) and half-page (`d`/`Ctrl+D`, `Ctrl+U`) scrolling, keeping `u` for Updates-Only toggle.
  - Top/bottom jumps (`g`/`Home`/`<`, `G`/`End`/`>`), Emacs line stepping (`Ctrl+N`/`Ctrl+P`), `Ctrl+L` Emacs recenter-top-bottom (`center → top → bottom`) + full screen redraw (`\033[2J\033[H`), and boxed `?` Keybindings Reference overlay.
- **Border-Suffix Guard in `find_ncrush_marker()`**: Constrained marker detection strictly to trailing box border signatures (`─⬡─╯`, `─⬢─╯`, `-⬡-+`, `-⬢-+`) so body/footer glyphs can never be accidentally pulsed.

---

## [2.7.0] - 2026-12-19

### Changed
- **Audit-Grade Code Clarity & Documentation (`nclear` VISIBILITY Standard)**:
  - Added `# SPDX-License-Identifier: MIT` and a comprehensive plain-text module header contract in `dockver.py` documenting runtime scope, security & trust boundaries (privileges, `shell=False` subprocess safety, read-only filesystem scope vs. Level 2 confirmed mutations, HTTPS/Unix-socket egress, and in-memory secret handling), and exit codes.
  - Upgraded all 78 top-level functions in `dockver.py` with strict zero-markup 7-tag `Input:` (`Parameters:` + `External Sources:`), `Objective:`, `Output:` (`Return:` + `Side Effects:`), and realistic literal `Example Output:` contracts, plus full docstrings on all classes, methods, and inner helpers (`97/97` definitions documented).
  - Added numbered `# Step N:` phase walkthrough headers across all long functions and explicit inline fail-open/fail-closed justification comments inside all 19 broad exception handlers.
  - Upgraded `tests/test_dockver.py` with `# SPDX-License-Identifier: MIT`, expanded module docstring, and 100% class/method/helper docstrings (`33/33` definitions) passing `nclear-check --test-mode` with zero behavioral changes.

---

## [2.6.1] - 2026-12-18

### Fixed
- **macOS `Terminal.app` 256-Color Pulse Fallback (`ncrush` v1.2.0)**: Added `supports_truecolor()` so non-truecolor terminals (`Apple_Terminal`, 256-color TTYs) render the breathing `⬡`/`⬢` signature using exact 256-color grayscale indices (`234..239` dark / `248..254` light) instead of 24-bit `38;2;r;g;b` SGR escapes.
- **`tmux` / GNU `screen` Theme Detection (`ncrush` v1.2.0)**: Added instant `NCRUSH_THEME=light|dark` env override, skipped bare OSC 11 under GNU `screen` (`STY`) to eliminate 120ms stalls, and capped OSC 11 waits to 40ms under `tmux` (`TMUX`) before falling back to `COLORFGBG`.

---

## [2.6.0] - 2026-12-18

### Added
- **Host-Wide Auto-Discovery (Zero-Config, Run From Anywhere)**:
  - Running bare `dockver` outside a compose directory (e.g. from `~` or `/tmp`) now automatically discovers every Docker Compose stack on the host via Docker Engine labels (`com.docker.compose.project.config_files` and `working_dir`), resolves sibling directories of discovered stack roots to catch `docker compose down` stacks as well, and surfaces standalone `docker run` containers under `(standalone)`.
  - Standing inside a single stack directory (e.g. `~/docker/jellyfin`) continues to scope cleanly to that stack; added `-A` / `--all` to force host-wide discovery from any directory, while passing an explicit path (`dockver /path/to/dir`) remains strictly scoped.
  - Added full standalone `docker run` container action support (`docker pull`, `docker restart`, logs, raw OCI labels, and pull-only handling inside `Update All` without invoking `docker compose`).
  - Interactive `r` rescan preserves host-wide mode cleanly and displays the discovered root label in the overview banner.

### Changed
- **Live Braille Progress Spinners Across All Operations (`ncrush` v1.1.0)**:
  - Upgraded `SPINNER_FRAMES` in `run_streaming_steps` (Update All, Pull, Compose Up/Restart, Cleanup) from legacy ASCII `('|', '/', '-', '\\')` to the 10-frame 1-cell Braille spinner (`⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏`) at 80ms cadence (~12.5 fps).
  - Added a thread-safe background ticker inside Docker socket pulls (`run_socket_pull`) so the Braille spinner and cumulative elapsed timer continue animating smoothly while connecting to upstream registries or extracting large layers with no JSON progress events.
  - Replaced all static startup (`collect_all`, `--hygiene`) and interactive (`draw_busy`) scanning/refresh banners with `run_with_spinner(..., progress=True)`, showing a live 10-cell percentage bar and current image/storage target (`jellyfin:latest (5/18)`, `docker storage`), automatically silenced when piped or in `--json` mode.
  - Expanded `tests/test_dockver.py` to 20 tests covering host-wide discovery (compose labels + sibling `down` stacks + standalone `docker run` containers), Braille `SPINNER_FRAMES`, live execution output frames, and `run_with_spinner()` percentage/phase reporting and teardown.

---

## [2.5.0] - 2026-12-18

### Added
- **`ncrush` UI/UX Standard Adoption**:
  - Added automatic light/dark terminal background detection via live OSC 11 queries (`\033]11;?\007` on `stderr`/`/dev/tty`, with `COLORFGBG` fallback) and switched primary text to native terminal foreground (`\033[39m`) so `dockver` renders cleanly on both white and dark terminals without a theme selector.
  - Embedded the signature border-toned `⬡`/`⬢` marker in the bottom-right border (`╰───⬡─╯`) of every view (overview, focused service/stack, batch update checkpoint, hygiene view, failure report, and live pull view), pulsing smoothly at ~16 fps via surgical 1-cell ANSI updates (`read_key_pulsed`) in interactive mode and rendering subtly static in `-s`/piped mode.
  - Expanded unit test suite (`tests/test_dockver.py`) to 18 tests covering OSC 11 luminance parsing, light/dark palette switching, border-toned pulse bounds, and exact `⬡`/`⬢` coordinates across widths `84`, `108`, and `140`.

---

## [2.4.1] - 2026-12-12

### Fixed
- **Cumulative Live Execution Timer**: The top execution header (`[Step X/Y · <elapsed>]`) now tracks cumulative wall-clock duration across the entire multi-step update run (formatting `Xm YY.Zs` once >= 60s) instead of resetting to `0.0s` after each step, while each individual active step row continues to show its own per-step `RUNNING (X.Xs)` duration. Completion summaries also report total elapsed time.
- **Empty-Directory Error Message Overwrite**: Cleared the `\r`-terminated `Scanning Docker stacks & upstream registries...` TTY status line (`\033[2K\r`) before exiting when no compose files are found, preventing leftover `registries...` characters from appending onto `No compose files found in <dir>`.

---

## [2.4.0] - 2026-12-04

### Added
- **Docker Storage & Stale Image/Volume/Cache Hygiene**:
  - Queries Docker Engine `GET /system/df` over `/var/run/docker.sock` concurrently during scans (with automatic timeout fallback skipping slow volume scans so startup never hangs).
  - **Level 0 Overview**: Added selectable `[c] Storage & Cleanup` action bar (hotkey `c`) with total disk usage, reclaimable bytes, dangling/unused image counts, and a 2-row storage preview strip; added a compact storage hygiene footer row to static mode (`-s`).
  - **Level 1 Focused Storage & Cleanup View**: Displays resource breakdown (Images, Volumes, Build Cache, Containers), lists dangling `<none>` and unused tagged images (sorted by unique reclaimable size), spotlights largest local volumes on `/` (flagging >= 10 GB or unattached volumes), and provides guarded cleanup actions (`d` dangling images, `i` all unused images, `b` build cache, `x` safe combo cleanup, `v` unattached volumes, `r` refresh) routed through Level 2 Action Checkpoints and live streaming execution.
  - **Standalone CLI Flag (`--hygiene`)**: Run `dockver --hygiene` (or `dockver --hygiene --json`) for instant storage and stale-image auditing without scanning upstream registries.

---

## [2.3.0] - 2026-11-30

### Added
- **Live Docker Socket Pull Progress (`/var/run/docker.sock`)**:
  - Streams JSON layer download/extraction events directly from Docker Engine (`POST /images/create`), displaying a live progress bar, `cur MB / total MB`, rolling 3s `MB/s` throughput, per-layer state counters, and cumulative session download size.
- **Pre-Pull Download Size Estimates**:
  - Reads compressed platform image sizes from Docker Hub's API and displays per-service and total estimated downloads in the Update All checkpoint.
- **Automatic Failure Diagnosis & Solutions Card**:
  - Classifies pull/compose errors into `[SOLVABLE]`, `[COMPOSE MISTAKE]`, or `[TRANSIENT]` with actionable remediation steps, pauses on failure after execution, and binds `f` on Overview to reopen the report anytime.
- **Deduplicated Pulls & Dependency Skip**:
  - Pulls shared images once per batch and skips dependent `docker compose up -d` steps if the pull fails.

### Changed
- **Zero Pull-Quota Docker Hub Scans**:
  - Stopped calling `docker buildx imagetools inspect` on Docker Hub images during scans so checking versions consumes `0` pulls from Docker Hub's rate limit quota.

---

## [2.2.0] - 2026-11-30

### Added
- **Live Streaming Command Execution**:
  - Replaced blocking `subprocess.run` with non-blocking streaming execution (`Popen` + `select` + `--progress plain`), animated spinner, elapsed timer, step checklist, and rolling output window.
- **Collapsible Multi-Service Stack Trees**:
  - Grouped multi-service compose stacks under collapsible folder rows (`▾ stack/ (N)`) with aggregate state/status badges and stack-level actions.
- **Update All Outdated Batch Workflow**:
  - Added selectable `[a] Update All Outdated` row anchored at the bottom of the Overview card with smart safety (recreates running containers only; stopped containers pull image only) and `m` toggle between Smart Update and Pull Only.

---

## [2.1.0] - 2026-11-30

### Fixed
- **Docker Hub `429 Too Many Requests` Immunity**:
  - Switched Docker Hub version checks from `registry-1.docker.io` to the public metadata endpoint (`hub.docker.com/v2/repositories/{ns}/{repo}/tags/{tag}`).
- **Overview Polish**:
  - Shortened compose paths in the Level 0 preview strip so `[Enter: Details & Actions]` never truncates; added compact status color legend to the TUI footer.

---

## [2.0.0] - 2026-11-30

### Changed
- **Complete Rebuild (`mdamn` Progressive Drill-Down TUI)**:
  - Strictly `<= 108` columns (scaling cleanly down to 84 cols) using strictly 1-cell glyphs (`■`, `●`, `○`, `❯`, `·`) verified with `unicodedata.east_asian_width`.
  - Implemented 3-level drill-down: Level 0 Overview + Preview Strip, Level 1 Focused Service Inspector (OCI metadata, logs toggle `l`, labels toggle `i`, single-service refresh `r`), and Level 2 Action Confirmation Checkpoint (`Pull Image Only`, `Pull & Recreate`, `Restart`).
  - Deduplicated upstream manifest queries by unique image ref and separated manifest check from config fetch.

---

## [1.0.0] - 2026-11-30

### Added
- Initial ad-hoc prototype (`2026-11-30_docker-vercheck`) comparing Docker Compose local vs. upstream image digests and OCI version labels via `docker buildx imagetools inspect`.
