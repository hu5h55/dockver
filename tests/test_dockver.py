#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Unit test suite for dockver.py.

Verifies Compose discovery, .env expansion, host-wide discovery, Docker Hub and
OCI registry ref parsing, error diagnosis, batch update planning, Docker
storage hygiene parsing, pixel-exact box alignment across widths, adaptive
light/dark theming, Braille spinner execution, and CLI behavior.
"""

import io
import os
import pty
import re
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

import dockver  # noqa: E402


def make_mock_service(
    stack="nextcloud",
    service="nextcloud",
    image="nextcloud:35.0.3-apache",
    state_code="up",
    status_code="update",
    local_short="35.0.2",
    upstream_short="35.0.3",
    compressed_size=492_600_000,
):
    """Build a realistic checked service telemetry dictionary for unit tests."""
    state_map = {"up": "UP", "exited": "EXITED", "none": "NONE"}
    return {
        "id": f"{stack}/{service}",
        "stack": stack,
        "service": service,
        "container_name": f"{stack}_{service}",
        "image": image,
        "compose_file": f"/home/hu5h/docker/{stack}/docker-compose.yml",
        "stack_dir": f"/home/hu5h/docker/{stack}",
        "state_code": state_code,
        "state_text": state_map.get(state_code, "NONE"),
        "status_code": status_code,
        "local_short": local_short,
        "upstream_short": upstream_short,
        "local": {
            "present": True,
            "id": "sha256:" + "a" * 64,
            "created": "2026-11-20",
            "size": 2_000_000_000,
            "version": local_short,
            "digests": ["sha256:" + "a" * 64],
            "labels": {"org.opencontainers.image.version": local_short},
        },
        "upstream": {
            "ok": True,
            "source": "hub_api",
            "created": "2026-11-30",
            "version": upstream_short,
            "top_digest": "sha256:" + "b" * 64,
            "plat_digest": "sha256:" + "b" * 64,
            "compressed_size": compressed_size,
            "digests": {"sha256:" + "b" * 64},
            "labels": {"org.opencontainers.image.version": upstream_short},
        },
    }


class TestComposeDiscovery(unittest.TestCase):
    """Verify Compose variable interpolation, file precedence, parse errors, and host-wide discovery."""

    def test_expand_vars_and_defaults(self):
        """Verify ${VAR}, ${VAR:-default}, empty-string fallback, and unset variable preservation."""
        env = {"TAG": "v2.1.0", "EMPTY": ""}
        self.assertEqual(dockver.expand_vars("ghcr.io/app:${TAG}", env), "ghcr.io/app:v2.1.0")
        self.assertEqual(dockver.expand_vars("ghcr.io/app:${MISSING:-latest}", env), "ghcr.io/app:latest")
        self.assertEqual(dockver.expand_vars("ghcr.io/app:${EMPTY:-fallback}", env), "ghcr.io/app:fallback")
        self.assertEqual(dockver.expand_vars("ghcr.io/app:${UNSET}", env), "ghcr.io/app:${UNSET}")

    def test_discover_services_precedence_and_dotenv(self):
        """Verify compose.yaml takes precedence over docker-compose.yml and expands .env values."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stack = root / "myapp"
            stack.mkdir()
            (stack / ".env").write_text('APP_VER="1.2.3"\n# comment\n', encoding="utf-8")
            # compose.yaml must take precedence over docker-compose.yml
            (stack / "compose.yaml").write_text(
                "services:\n  web:\n    image: nginx:${APP_VER}\n    container_name: web_prod\n",
                encoding="utf-8",
            )
            (stack / "docker-compose.yml").write_text(
                "services:\n  ignored:\n    image: alpine:latest\n",
                encoding="utf-8",
            )
            items = dockver.discover_services(root)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["id"], "myapp/web")
            self.assertEqual(items[0]["image"], "nginx:1.2.3")
            self.assertEqual(items[0]["container_name"], "web_prod")
            self.assertTrue(items[0]["compose_file"].endswith("compose.yaml"))

    def test_discover_services_parse_error_captured(self):
        """Verify malformed YAML is captured as an explicit parse_error item rather than crashing discovery."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad = root / "broken"
            bad.mkdir()
            (bad / "compose.yaml").write_text("services:\n  bad: [\n", encoding="utf-8")
            items = dockver.discover_services(root)
            self.assertEqual(len(items), 1)
            self.assertIsNotNone(items[0]["parse_error"])

    def test_discover_host_services_compose_siblings_and_standalone(self):
        """Verify host-wide discovery finds labeled Compose stacks, sibling down stacks, and standalone containers."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "docker"
            active = root / "jellyfin"
            down_sibling = root / "homeassistant"
            active.mkdir(parents=True)
            down_sibling.mkdir(parents=True)
            (active / "docker-compose.yml").write_text(
                "services:\n  jellyfin:\n    image: lscr.io/linuxserver/jellyfin:latest\n    container_name: jellyfin\n",
                encoding="utf-8",
            )
            (down_sibling / "compose.yaml").write_text(
                "services:\n  homeassistant:\n    image: ghcr.io/home-assistant/home-assistant:stable\n",
                encoding="utf-8",
            )
            c_comp = {
                "id": "aaa111222333",
                "name": "jellyfin",
                "running": True,
                "status": "running",
                "health": "",
                "started_at": "2026-12-01",
                "image_id": "sha256:1",
                "config_image": "lscr.io/linuxserver/jellyfin:latest",
                "compose_project": "jellyfin",
                "compose_service": "jellyfin",
                "compose_working_dir": str(active),
                "compose_config_files": str(active / "docker-compose.yml"),
            }
            c_standalone = {
                "id": "bbb444555666",
                "name": "ad-hoc-redis",
                "running": True,
                "status": "running",
                "health": "",
                "started_at": "2026-12-02",
                "image_id": "sha256:2",
                "config_image": "redis:7-alpine",
                "compose_project": "",
                "compose_service": "",
                "compose_working_dir": "",
                "compose_config_files": "",
            }
            containers = {
                "by_name": {"jellyfin": c_comp, "ad-hoc-redis": c_standalone},
                "by_compose": {("jellyfin", "jellyfin"): c_comp},
                "all": [c_comp, c_standalone],
            }
            items, roots = dockver.discover_host_services(containers, include_siblings=True)
            ids = {it["id"] for it in items}
            self.assertEqual(ids, {"jellyfin/jellyfin", "homeassistant/homeassistant", "(standalone)/ad-hoc-redis"})
            self.assertEqual(roots, [root.resolve()])
            # Standalone container must omit compose pull_up and use docker restart/pull
            sa = next(it for it in items if it["standalone"])
            sa_actions = [k for k, _ in dockver.get_service_actions(sa)]
            self.assertIn("pull", sa_actions)
            self.assertIn("restart", sa_actions)
            self.assertNotIn("pull_up", sa_actions)
            rst_meta = dockver.build_action_steps_and_meta("restart", sa)
            self.assertEqual(rst_meta["steps"][0]["cmd"], ["docker", "restart", "ad-hoc-redis"])
            sa_upd = make_mock_service(stack="(standalone)", service="ad-hoc-redis", image="redis:7-alpine", state_code="up")
            sa_upd["compose_file"] = ""
            batch = dockver.build_action_steps_and_meta("update_all_smart", [sa_upd])
            self.assertEqual([st["kind"] for st in batch["steps"]], ["pull"])
            self.assertEqual(batch["steps"][0]["cmd"], ["docker", "pull", "redis:7-alpine"])


class TestRegistryParsing(unittest.TestCase):
    """Verify Docker Hub reference classification and image:tag splitting across registry host formats."""

    def test_parse_dockerhub_ref(self):
        """Verify official, user, and docker.io refs resolve to (ns, repo, tag) while third-party registries return None."""
        self.assertEqual(dockver.parse_dockerhub_ref("nginx"), ("library", "nginx", "latest"))
        self.assertEqual(dockver.parse_dockerhub_ref("nginx:1.27-alpine"), ("library", "nginx", "1.27-alpine"))
        self.assertEqual(dockver.parse_dockerhub_ref("docker.io/caddy:2"), ("library", "caddy", "2"))
        self.assertEqual(dockver.parse_dockerhub_ref("louislam/uptime-kuma:1"), ("louislam", "uptime-kuma", "1"))
        self.assertEqual(
            dockver.parse_dockerhub_ref("docker.io/vaultwarden/server:latest@sha256:deadbeef"),
            ("vaultwarden", "server", "latest"),
        )
        self.assertIsNone(dockver.parse_dockerhub_ref("ghcr.io/immich-app/immich-server:release"))
        self.assertIsNone(dockver.parse_dockerhub_ref("lscr.io/linuxserver/jellyfin:latest"))
        self.assertIsNone(dockver.parse_dockerhub_ref("localhost:5000/custom:1"))

    def test_split_image_tag(self):
        """Verify split_image_tag preserves registry host port numbers while extracting explicit or default 'latest' tags."""
        self.assertEqual(dockver.split_image_tag("nginx"), ("nginx", "latest"))
        self.assertEqual(dockver.split_image_tag("nginx:1.27"), ("nginx", "1.27"))
        self.assertEqual(dockver.split_image_tag("localhost:5000/app"), ("localhost:5000/app", "latest"))
        self.assertEqual(dockver.split_image_tag("localhost:5000/app:v2"), ("localhost:5000/app", "v2"))


class TestFailureDiagnosis(unittest.TestCase):
    """Verify automatic failure classification into SOLVABLE, COMPOSE MISTAKE, and TRANSIENT categories."""

    def test_429_rate_limit_diagnosis(self):
        """Verify Docker Hub 429 rate-limit errors classify as SOLVABLE and not a Compose bug."""
        diag = dockver.diagnose_error("toomanyrequests: You have reached your pull rate limit", "caddy:latest")
        self.assertEqual(diag["category"], "SOLVABLE")
        self.assertFalse(diag["is_compose_bug"])
        self.assertIn("429", diag["title"])

    def test_404_manifest_unknown_is_compose_mistake(self):
        """Verify 404 / manifest unknown errors classify as COMPOSE MISTAKE with is_compose_bug=True."""
        diag = dockver.diagnose_error("manifest unknown: not found", "nginx:bad-tag", "/docker/app/compose.yaml")
        self.assertEqual(diag["category"], "COMPOSE MISTAKE")
        self.assertTrue(diag["is_compose_bug"])

    def test_transient_timeout(self):
        """Verify TLS handshake timeouts classify as TRANSIENT and not a Compose bug."""
        diag = dockver.diagnose_error("TLS handshake timeout")
        self.assertEqual(diag["category"], "TRANSIENT")
        self.assertFalse(diag["is_compose_bug"])


class TestBatchPlanning(unittest.TestCase):
    """Verify Update All step generation deduplicates shared pulls and honors container state."""

    def test_deduplicates_shared_image_and_respects_stopped_state(self):
        """Verify shared images are pulled once and only running containers schedule a dependent compose up -d step."""
        s_running = make_mock_service(stack="nextcloud", service="nextcloud", image="nextcloud:35", state_code="up")
        s_stopped = make_mock_service(stack="nextcloud", service="cron", image="nextcloud:35", state_code="exited")
        meta = dockver.build_action_steps_and_meta("update_all_smart", [s_running, s_stopped])
        pull_steps = [st for st in meta["steps"] if st["kind"] == "pull"]
        up_steps = [st for st in meta["steps"] if st["kind"] == "compose"]
        # Shared image pulled once; only the running service gets recreated
        self.assertEqual(len(pull_steps), 1)
        self.assertEqual(len(up_steps), 1)
        self.assertEqual(up_steps[0]["depends_on"], pull_steps[0]["key"])
        self.assertIn("nextcloud", up_steps[0]["label"])


class TestDockerHygiene(unittest.TestCase):
    """Verify Docker Engine /system/df parsing (modern and legacy) and cleanup checkpoint metadata."""

    def _sample_df(self):
        """Return a modern Docker Engine /system/df JSON fixture with images, containers, volumes, and build cache."""
        return {
            "LayersSize": 10_000_000_000,
            "ImageUsage": {
                "TotalCount": 3,
                "ActiveCount": 1,
                "TotalSize": 10_000_000_000,
                "Reclaimable": 6_000_000_000,
                "Items": [
                    {"Id": "sha256:" + "1" * 64, "RepoTags": ["caddy:2-alpine"], "Containers": 1, "Size": 100_000_000, "SharedSize": 0, "Created": 1796000000},
                    {"Id": "sha256:" + "2" * 64, "RepoTags": [], "Containers": 0, "Size": 2_500_000_000, "SharedSize": 500_000_000, "Created": 1795000000},
                    {"Id": "sha256:" + "3" * 64, "RepoTags": ["ghcr.io/immich-app/immich-machine-learning:v3-cuda"], "Containers": 0, "Size": 7_500_000_000, "SharedSize": 3_500_000_000, "Created": 1795500000},
                ],
            },
            "ContainerUsage": {
                "TotalCount": 2,
                "TotalSize": 5_000_000,
                "Reclaimable": 2_000_000,
                "Items": [
                    {"State": "running", "SizeRw": 3_000_000},
                    {"State": "exited", "SizeRw": 2_000_000},
                ],
            },
            "VolumeUsage": {
                "TotalCount": 2,
                "ActiveCount": 1,
                "TotalSize": 59_000_000_000,
                "Reclaimable": 1_000_000_000,
                "Items": [
                    {"Name": "orphan_vol", "Labels": {}, "UsageData": {"Size": 1_000_000_000, "RefCount": 0}},
                    {"Name": "romm_romm_resources", "Labels": {}, "UsageData": {"Size": 58_000_000_000, "RefCount": 1}},
                ],
            },
            "BuildCacheUsage": {
                "TotalCount": 2,
                "TotalSize": 500_000_000,
                "Reclaimable": 300_000_000,
                "Items": [
                    {"InUse": False, "Size": 300_000_000},
                    {"InUse": True, "Size": 200_000_000},
                ],
            },
        }

    def test_parse_docker_df_modern_payload(self):
        """Verify modern ImageUsage/ContainerUsage/VolumeUsage/BuildCacheUsage fields parse into exact hygiene totals."""
        hyg = dockver.parse_docker_df(self._sample_df())
        self.assertTrue(hyg["ok"])
        self.assertEqual(hyg["images_total"], 3)
        self.assertEqual(hyg["images_active"], 1)
        self.assertEqual(len(hyg["dangling_images"]), 1)
        self.assertEqual(len(hyg["unused_images"]), 1)
        self.assertEqual(hyg["dangling_bytes"], 2_000_000_000)
        self.assertEqual(hyg["unused_bytes"], 4_000_000_000)
        self.assertEqual(hyg["volumes_unused"], 1)
        self.assertEqual(hyg["top_volumes"][0]["name"], "romm_romm_resources")
        self.assertEqual(hyg["build_cache_reclaimable"], 300_000_000)
        self.assertEqual(hyg["containers_running"], 1)
        self.assertEqual(hyg["containers_stopped"], 1)

    def test_parse_docker_df_legacy_fallback(self):
        """Verify legacy top-level Images/Containers/Volumes/BuildCache payloads parse with accurate dangling image totals."""
        legacy = {
            "LayersSize": 500_000_000,
            "Images": [
                {"Id": "sha256:" + "a" * 64, "RepoTags": ["<none>:<none>"], "Containers": 0, "Size": 200_000_000, "SharedSize": 0, "Created": 1795000000},
            ],
            "Containers": [{"State": "exited", "SizeRw": 1000}],
            "Volumes": [],
            "BuildCache": [],
        }
        hyg = dockver.parse_docker_df(legacy)
        self.assertTrue(hyg["ok"])
        self.assertEqual(len(hyg["dangling_images"]), 1)
        self.assertEqual(hyg["images_reclaimable"], 200_000_000)

    def test_hygiene_action_metas(self):
        """Verify every hygiene cleanup action produces non-empty execution steps and a command preview string."""
        hyg = dockver.parse_docker_df(self._sample_df())
        for act in ("prune_dangling", "prune_unused_images", "prune_build_cache", "prune_safe_all", "prune_volumes"):
            meta = dockver.build_hygiene_action_meta(act, hyg)
            self.assertTrue(meta.get("steps"), f"Expected steps for {act}")
            self.assertIn("cmd_str", meta)


class TestBoxAlignment(unittest.TestCase):
    """Verify pixel-exact box alignment, ncrush marker positioning, and adaptive light/dark palettes."""

    def _assert_aligned(self, lines, expected_outer):
        """Assert every rendered line has visible cell width equal to expected_outer."""
        for line in lines:
            w = dockver.vis_len(line)
            self.assertEqual(w, expected_outer, f"Misaligned line (width {w} != {expected_outer}): {line!r}")

    def test_views_have_zero_misalignment_across_widths(self):
        """Verify all 10 interactive and static views align cleanly with a bottom-right ncrush marker across 84, 108, and 140 cols."""
        svcs = [
            make_mock_service(stack="caddy", service="caddy", image="caddy:2-alpine", state_code="up", status_code="current", local_short="2.11.7", upstream_short="2.11.7"),
            make_mock_service(stack="nextcloud", service="nextcloud", image="nextcloud:35", state_code="up", status_code="update"),
            make_mock_service(stack="nextcloud", service="cron", image="nextcloud:35", state_code="exited", status_code="update"),
            make_mock_service(stack="immich", service="redis", image="redis:7@sha256:" + "c" * 64, state_code="up", status_code="pinned", local_short="7.2", upstream_short="pinned @cccccccccc"),
        ]
        hyg = dockver.parse_docker_df({
            "LayersSize": 24_600_000_000,
            "ImageUsage": {
                "TotalCount": 22,
                "ActiveCount": 19,
                "TotalSize": 24_600_000_000,
                "Reclaimable": 4_400_000_000,
                "Items": [
                    {"Id": "sha256:" + "d" * 64, "RepoTags": [], "Containers": 0, "Size": 1_300_000_000, "SharedSize": 0, "Created": 1795000000},
                    {"Id": "sha256:" + "e" * 64, "RepoTags": ["ghcr.io/immich-app/immich-machine-learning:v3-cuda"], "Containers": 0, "Size": 7_480_000_000, "SharedSize": 5_330_000_000, "Created": 1795500000},
                ],
            },
            "ContainerUsage": {"TotalCount": 19, "TotalSize": 7_000_000, "Reclaimable": 2_000_000, "Items": [{"State": "running", "SizeRw": 5_000_000}, {"State": "exited", "SizeRw": 2_000_000}]},
            "VolumeUsage": {"TotalCount": 2, "ActiveCount": 1, "TotalSize": 1_400_000_000, "Reclaimable": 500_000_000, "Items": [{"Name": "immich_model-cache", "Labels": {}, "UsageData": {"Size": 900_000_000, "RefCount": 1}}, {"Name": "stale_vol", "Labels": {}, "UsageData": {"Size": 500_000_000, "RefCount": 0}}]},
            "BuildCacheUsage": {"TotalCount": 1, "TotalSize": 100_000_000, "Reclaimable": 100_000_000, "Items": [{"InUse": False, "Size": 100_000_000}]},
        })
        telemetry = {
            "root_dir": Path("/home/hu5h/docker"),
            "checked_at": "2026-12-04 16:00:00",
            "platform": "linux/amd64",
            "services": svcs,
            "hygiene": hyg,
        }
        outdated = [s for s in svcs if s["status_code"] == "update"]
        failures = [{
            "label": "nextcloud (pull)",
            "image": "nextcloud:35",
            "compose_file": "/home/hu5h/docker/nextcloud/docker-compose.yml",
            "error": "429 Too Many Requests",
            "diag": dockver.diagnose_error("429 Too Many Requests", "nextcloud:35"),
        }]

        for cols in (84, 108, 140):
            layout = dockver.compute_layout(cols)
            expected_outer = layout["inner_w"] + 2 + 2  # borders + 2-space indent

            ov_lines, _, entries = dockver.render_overview_card(telemetry, layout, interactive=True)
            self._assert_aligned(ov_lines, expected_outer)

            # Overview with cursor selecting the anchored hygiene bar
            ov_hyg_lines, _, _ = dockver.render_overview_card(telemetry, layout, cursor_idx=len(entries) - 1, interactive=True)
            self._assert_aligned(ov_hyg_lines, expected_outer)

            ov_static, _, _ = dockver.render_overview_card(telemetry, layout, interactive=False)
            self._assert_aligned(ov_static, expected_outer)

            svc_lines, _ = dockver.render_focused_service_view(svcs[1], layout)
            self._assert_aligned(svc_lines, expected_outer)

            agg = dockver.stack_aggregate("nextcloud", [svcs[1], svcs[2]])
            stk_lines, _ = dockver.render_focused_stack_view(agg, layout)
            self._assert_aligned(stk_lines, expected_outer)

            upd_lines, _ = dockver.render_update_all_checkpoint_view(outdated, "update_all_smart", layout)
            self._assert_aligned(upd_lines, expected_outer)

            hyg_l1, _ = dockver.render_hygiene_view(hyg, layout, interactive=True)
            self._assert_aligned(hyg_l1, expected_outer)

            hyg_l2, _ = dockver.render_hygiene_view(hyg, layout, l2_act="prune_unused_images", interactive=True)
            self._assert_aligned(hyg_l2, expected_outer)

            hyg_static, _ = dockver.render_hygiene_view(hyg, layout, interactive=False)
            self._assert_aligned(hyg_static, expected_outer)

            fail_lines, _ = dockver.render_failure_report_view(failures, layout)
            self._assert_aligned(fail_lines, expected_outer)

            # Verify ncrush signature marker present in bottom-right corner and discoverable
            for view_lines in (ov_lines, ov_hyg_lines, ov_static, svc_lines, stk_lines, upd_lines, hyg_l1, hyg_l2, hyg_static, fail_lines):
                plain_bot = dockver.ANSI_RE.sub("", view_lines[-1])
                self.assertTrue(
                    plain_bot.endswith("⬡─╯") or plain_bot.endswith("⬢─╯"),
                    f"Missing ncrush signature marker in bottom border: {plain_bot!r}",
                )
                pos = dockver.find_ncrush_marker(view_lines)
                self.assertIsNotNone(pos)
                self.assertEqual(pos[0], len(view_lines))
                self.assertEqual(pos[1], expected_outer - 2)

    def test_adaptive_light_dark_theme_and_border_pulse(self):
        """Verify OSC 11 luminance parsing, NCRUSH_THEME override, Apple_Terminal 256-color fallback, and pulse bounds."""
        self.assertGreater(dockver._parse_osc11_lum("\x1b]11;rgb:ffff/ffff/ffff\x07"), 0.9)
        self.assertLess(dockver._parse_osc11_lum("\x1b]11;rgb:1010/1010/1010\x1b\\"), 0.1)
        orig_env = {k: os.environ.get(k) for k in ("NCRUSH_THEME", "TERM_PROGRAM", "COLORTERM", "STY", "TMUX")}

        try:
            os.environ["NCRUSH_THEME"] = "light"
            self.assertEqual(dockver.detect_terminal_theme(), "light")
            os.environ.pop("NCRUSH_THEME", None)
            os.environ["TERM_PROGRAM"] = "Apple_Terminal"
            os.environ["COLORTERM"] = "truecolor"
            self.assertFalse(dockver.supports_truecolor())

            dockver.apply_ncrush_theme("dark")
            self.assertEqual(dockver.WHITE, "\033[39m")
            for t in (0.0, 1.57, 3.14, 4.71):
                sig = dockver.ncrush_sig(t=t, animated=True, truecolor=True)
                v = int(re.search(r"38;2;(\d+);", sig).group(1))
                self.assertGreaterEqual(v, dockver.THEME_DARK["SIG_LO"])
                self.assertLessEqual(v, dockver.THEME_DARK["SIG_HI"])
                sig256 = dockver.ncrush_sig(t=t, animated=True, truecolor=False)
                idx = int(re.search(r"38;5;(\d+)m", sig256).group(1))
                self.assertGreaterEqual(idx, 234)
                self.assertLessEqual(idx, 239)

            dockver.apply_ncrush_theme("light")
            self.assertEqual(dockver.WHITE, "\033[39m")
            self.assertEqual(dockver.DARK_GRAY, dockver.THEME_LIGHT["DARK_GRAY"])
            for t in (0.0, 1.57, 3.14, 4.71):
                sig = dockver.ncrush_sig(t=t, animated=True, truecolor=True)
                v = int(re.search(r"38;2;(\d+);", sig).group(1))
                self.assertGreaterEqual(v, dockver.THEME_LIGHT["SIG_HI"])
                self.assertLessEqual(v, dockver.THEME_LIGHT["SIG_LO"])
                sig256 = dockver.ncrush_sig(t=t, animated=True, truecolor=False)
                idx = int(re.search(r"38;5;(\d+)m", sig256).group(1))
                self.assertGreaterEqual(idx, 248)
                self.assertLessEqual(idx, 254)
        finally:
            for k, val in orig_env.items():
                if val is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = val
            dockver.apply_ncrush_theme("dark")


class TestCLI(unittest.TestCase):
    """Verify CLI flags, duration formatting, cumulative streaming timers, Braille spinner, and PTY cleanup."""

    def test_version_flag(self):
        """Verify --version prints 'dockver v<VERSION>' and exits 0."""
        res = subprocess.run(
            [sys.executable, str(REPO_ROOT / "dockver.py"), "--version"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(res.stdout.strip(), f"dockver v{dockver.VERSION}")

    def test_fmt_elapsed_formatting(self):
        """Verify fmt_elapsed formats sub-minute, multi-minute, and multi-hour durations consistently."""
        self.assertEqual(dockver.fmt_elapsed(0.0), "00.0s")
        self.assertEqual(dockver.fmt_elapsed(10.4), "10.4s")
        self.assertEqual(dockver.fmt_elapsed(74.2), "1m 14.2s")
        self.assertEqual(dockver.fmt_elapsed(3665.0), "1h 01m 05s")

    def test_execute_live_steps_header_timer_is_cumulative(self):
        """Verify run_streaming_steps emits Braille spinner frames and keeps header elapsed time monotonic across steps."""
        layout = dockver.compute_layout(108)
        steps = [
            {"kind": "compose", "label": "step-one", "note": "first", "cmd": [sys.executable, "-c", "import time; time.sleep(0.35)"]},
            {"kind": "compose", "label": "step-two", "note": "second", "cmd": [sys.executable, "-c", "import time; time.sleep(0.25)"]},
        ]
        buf = io.StringIO()
        with redirect_stdout(buf):
            ok, msg, failures, _ = dockver.run_streaming_steps(steps, "Test Batch", layout)
        self.assertTrue(ok)
        self.assertEqual(failures, [])
        self.assertIn("in ", msg)

        plain = dockver.ANSI_RE.sub("", buf.getvalue())
        self.assertTrue(any(f in plain for f in dockver.SPINNER_FRAMES), f"Expected Braille spinner in output:\n{plain}")
        step1_times = [float(m) for m in re.findall(r"Step 1/2 · (\d+\.\d)s\]", plain)]
        step2_times = [float(m) for m in re.findall(r"Step 2/2 · (\d+\.\d)s\]", plain)]
        self.assertTrue(step1_times and step2_times, f"Missing step timer headers in output:\n{plain}")
        # Header elapsed time at Step 2 start must NEVER reset below Step 1's elapsed time
        self.assertGreaterEqual(step2_times[0], max(step1_times) - 0.1)
        self.assertGreaterEqual(step2_times[-1], 0.5)

    def test_braille_spinner_frames_and_runner(self):
        """Verify SPINNER_FRAMES are 1-cell Braille glyphs and run_with_spinner renders percentage/detail and restores cursor."""
        self.assertEqual(dockver.SPINNER_FRAMES, ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"))
        for ch in dockver.SPINNER_FRAMES:
            self.assertEqual(dockver.char_width(ch), 1)
        self.assertEqual(dockver.run_with_spinner("Test...", lambda x: x * 2, 21, enabled=False), 42)
        with self.assertRaises(RuntimeError):
            dockver.run_with_spinner("Fail...", lambda: (_ for _ in ()).throw(RuntimeError("err")), enabled=False)

        class _FakeTTY(io.StringIO):
            """In-memory StringIO stream that reports isatty() == True for spinner animation tests."""

            def isatty(self):
                """Return True to simulate an interactive TTY stdout."""
                return True

        def _work(on_progress=None):
            """Simulated worker reporting 40% progress and returning 'done' after a short delay."""
            if on_progress:
                on_progress(pct=40, detail='jellyfin (4/10)')
            time.sleep(0.18)
            return "done"

        fake = _FakeTTY()
        orig_stdout = sys.stdout
        try:
            sys.stdout = fake
            val = dockver.run_with_spinner("Scanning Docker stacks", _work, clear_screen=False, progress=True)
        finally:
            sys.stdout = orig_stdout
        self.assertEqual(val, "done")
        out = fake.getvalue()
        plain = dockver.ANSI_RE.sub("", out)
        self.assertIn("⠋", out)
        self.assertIn("⠙", out)
        self.assertIn("40%", plain)
        self.assertIn("jellyfin (4/10)", plain)
        self.assertIn("\033[2K\r\033[?25h", out)

    def test_empty_dir_pty_clears_scanning_banner(self):
        """Verify running dockver on an empty directory inside a PTY wipes the spinner line before printing the warning."""
        with tempfile.TemporaryDirectory() as tmp:
            master_fd, slave_fd = pty.openpty()
            try:
                proc = subprocess.Popen(
                    [sys.executable, str(REPO_ROOT / "dockver.py"), tmp],
                    stdin=slave_fd,
                    stdout=slave_fd,
                    stderr=slave_fd,
                    close_fds=True,
                )
                os.close(slave_fd)
                chunks = []
                while True:
                    try:
                        data = os.read(master_fd, 4096)
                        if not data:
                            break
                        chunks.append(data)
                    except OSError:
                        break
                rc = proc.wait(timeout=15)
            finally:
                os.close(master_fd)
            raw = b"".join(chunks).decode("utf-8", errors="ignore")
            self.assertEqual(rc, 1)
            # Clear-line escape MUST appear before the empty-directory warning so "registries..." is wiped
            idx_clear = raw.find("\033[2K\r")
            idx_warn = raw.find(f"No compose files found in {Path(tmp).resolve()}")
            self.assertNotEqual(idx_clear, -1, f"Expected line-clear escape before error: {raw!r}")
            self.assertNotEqual(idx_warn, -1, f"Expected warning message: {raw!r}")
            self.assertLess(idx_clear, idx_warn, f"Line clear must precede warning: {raw!r}")


if __name__ == "__main__":
    unittest.main()
