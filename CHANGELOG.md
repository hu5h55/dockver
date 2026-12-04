# Changelog

All notable changes to **`dockver`** (`dockver.py`) will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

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
