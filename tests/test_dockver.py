#!/usr/bin/env python3
"""Unit tests for dockver.py."""

import subprocess
import sys
import tempfile
import unittest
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
    def test_expand_vars_and_defaults(self):
        env = {"TAG": "v2.1.0", "EMPTY": ""}
        self.assertEqual(dockver.expand_vars("ghcr.io/app:${TAG}", env), "ghcr.io/app:v2.1.0")
        self.assertEqual(dockver.expand_vars("ghcr.io/app:${MISSING:-latest}", env), "ghcr.io/app:latest")
        self.assertEqual(dockver.expand_vars("ghcr.io/app:${EMPTY:-fallback}", env), "ghcr.io/app:fallback")
        self.assertEqual(dockver.expand_vars("ghcr.io/app:${UNSET}", env), "ghcr.io/app:${UNSET}")

    def test_discover_services_precedence_and_dotenv(self):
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
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad = root / "broken"
            bad.mkdir()
            (bad / "compose.yaml").write_text("services:\n  bad: [\n", encoding="utf-8")
            items = dockver.discover_services(root)
            self.assertEqual(len(items), 1)
            self.assertIsNotNone(items[0]["parse_error"])


class TestRegistryParsing(unittest.TestCase):
    def test_parse_dockerhub_ref(self):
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
        self.assertEqual(dockver.split_image_tag("nginx"), ("nginx", "latest"))
        self.assertEqual(dockver.split_image_tag("nginx:1.27"), ("nginx", "1.27"))
        self.assertEqual(dockver.split_image_tag("localhost:5000/app"), ("localhost:5000/app", "latest"))
        self.assertEqual(dockver.split_image_tag("localhost:5000/app:v2"), ("localhost:5000/app", "v2"))


class TestFailureDiagnosis(unittest.TestCase):
    def test_429_rate_limit_diagnosis(self):
        diag = dockver.diagnose_error("toomanyrequests: You have reached your pull rate limit", "caddy:latest")
        self.assertEqual(diag["category"], "SOLVABLE")
        self.assertFalse(diag["is_compose_bug"])
        self.assertIn("429", diag["title"])

    def test_404_manifest_unknown_is_compose_mistake(self):
        diag = dockver.diagnose_error("manifest unknown: not found", "nginx:bad-tag", "/docker/app/compose.yaml")
        self.assertEqual(diag["category"], "COMPOSE MISTAKE")
        self.assertTrue(diag["is_compose_bug"])

    def test_transient_timeout(self):
        diag = dockver.diagnose_error("TLS handshake timeout")
        self.assertEqual(diag["category"], "TRANSIENT")
        self.assertFalse(diag["is_compose_bug"])


class TestBatchPlanning(unittest.TestCase):
    def test_deduplicates_shared_image_and_respects_stopped_state(self):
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


class TestBoxAlignment(unittest.TestCase):
    def _assert_aligned(self, lines, expected_outer):
        for line in lines:
            w = dockver.vis_len(line)
            self.assertEqual(w, expected_outer, f"Misaligned line (width {w} != {expected_outer}): {line!r}")

    def test_views_have_zero_misalignment_across_widths(self):
        svcs = [
            make_mock_service(stack="caddy", service="caddy", image="caddy:2-alpine", state_code="up", status_code="current", local_short="2.11.7", upstream_short="2.11.7"),
            make_mock_service(stack="nextcloud", service="nextcloud", image="nextcloud:35", state_code="up", status_code="update"),
            make_mock_service(stack="nextcloud", service="cron", image="nextcloud:35", state_code="exited", status_code="update"),
            make_mock_service(stack="immich", service="redis", image="redis:7@sha256:" + "c" * 64, state_code="up", status_code="pinned", local_short="7.2", upstream_short="pinned @cccccccccc"),
        ]
        telemetry = {
            "root_dir": Path("/home/hu5h/docker"),
            "checked_at": "2026-12-04 16:00:00",
            "platform": "linux/amd64",
            "services": svcs,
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

            ov_lines, _, _ = dockver.render_overview_card(telemetry, layout, interactive=True)
            self._assert_aligned(ov_lines, expected_outer)

            ov_static, _, _ = dockver.render_overview_card(telemetry, layout, interactive=False)
            self._assert_aligned(ov_static, expected_outer)

            svc_lines, _ = dockver.render_focused_service_view(svcs[1], layout)
            self._assert_aligned(svc_lines, expected_outer)

            agg = dockver.stack_aggregate("nextcloud", [svcs[1], svcs[2]])
            stk_lines, _ = dockver.render_focused_stack_view(agg, layout)
            self._assert_aligned(stk_lines, expected_outer)

            upd_lines, _ = dockver.render_update_all_checkpoint_view(outdated, "update_all_smart", layout)
            self._assert_aligned(upd_lines, expected_outer)

            fail_lines, _ = dockver.render_failure_report_view(failures, layout)
            self._assert_aligned(fail_lines, expected_outer)


class TestCLI(unittest.TestCase):
    def test_version_flag(self):
        res = subprocess.run(
            [sys.executable, str(REPO_ROOT / "dockver.py"), "--version"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(res.stdout.strip(), f"dockver v{dockver.VERSION}")


if __name__ == "__main__":
    unittest.main()
