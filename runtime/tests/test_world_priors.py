"""Unit and regression tests for VF World Factory T3.1 (Blender MCP priors & blindspots)."""

from __future__ import annotations

import importlib.util
import json
import math
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RUNTIME = ROOT / "runtime"
sys.path.insert(0, str(RUNTIME))
sys.path.insert(0, str(RUNTIME / "file-agent"))

import world_priors  # type: ignore  # noqa: E402
import workspace as fa_workspace  # type: ignore  # noqa: E402


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class TestWorldPriors(unittest.TestCase):
    def test_off_axis_worked_example_from_design(self) -> None:
        """Exact numerical check against world-reconstruct-service.md Section 1.1."""
        c = math.cos(math.radians(30.0))
        s = math.sin(math.radians(30.0))
        c2w = [
            [c, 0.0, s, 2.0],
            [0.0, 1.0, 0.0, 1.5],
            [-s, 0.0, c, 4.0],
            [0.0, 0.0, 0.0, 1.0],
        ]
        self.assertTrue(world_priors.verify_c2w_orthonormality(c2w))
        u, v, depth_m = world_priors.project_world_point(
            (1.0, 2.0, 0.0), c2w, fx=1000.0, fy=1000.0, cx=640.0, cy=360.0
        )
        self.assertAlmostEqual(depth_m, 3.9641016, places=4)
        self.assertAlmostEqual(u, 925.56, delta=0.05)
        self.assertAlmostEqual(v, 233.37, delta=0.05)

    def test_three_views_four_non_coplanar_anchors_reprojection(self) -> None:
        """S1 quantitative check: front, off-axis, top-down views x 4 non-coplanar anchors <= 1 px."""
        anchors = [
            (-1.2, 0.5, -2.0),
            (1.4, 0.8, -1.5),
            (0.2, 2.1, -2.4),
            (-0.6, 1.3, 0.2),
        ]
        views = [
            ("front", world_priors.look_at_c2w_gltf((0.0, 1.5, 3.5), (0.0, 1.2, -1.5))),
            ("off_axis", world_priors.look_at_c2w_gltf((2.5, 1.8, 2.8), (0.0, 1.1, -1.5))),
            ("top_down", world_priors.look_at_c2w_gltf((0.0, 5.5, -1.0), (0.0, 1.0, -1.5))),
        ]
        for name, c2w in views:
            self.assertTrue(world_priors.verify_c2w_orthonormality(c2w), f"{name} c2w invalid")
            for pt in anchors:
                u, v, d = world_priors.project_world_point(pt, c2w, fx=900.0, fy=900.0, cx=640.0, cy=360.0)
                self.assertGreater(d, 0.1)
                # Back-project pixel center + optical depth to world and verify round-trip <= 1e-6 m
                xc = ((u + 0.5) - 640.0) * d / 900.0
                yc = -((v + 0.5) - 360.0) * d / 900.0
                zc = -d
                wx = c2w[0][0] * xc + c2w[0][1] * yc + c2w[0][2] * zc + c2w[0][3]
                wy = c2w[1][0] * xc + c2w[1][1] * yc + c2w[1][2] * zc + c2w[1][3]
                wz = c2w[2][0] * xc + c2w[2][1] * yc + c2w[2][2] * zc + c2w[2][3]
                self.assertAlmostEqual(wx, pt[0], places=6)
                self.assertAlmostEqual(wy, pt[1], places=6)
                self.assertAlmostEqual(wz, pt[2], places=6)

    def test_blender_zup_to_gltf_yup_conversion(self) -> None:
        # Blender camera at (2, -4, 1.5) looking along +Y_blender (= -Z_gltf), rotated 90 deg around X_blender
        c2w_blender = [
            [1.0, 0.0, 0.0, 2.0],
            [0.0, 0.0, -1.0, -4.0],
            [0.0, 1.0, 0.0, 1.5],
            [0.0, 0.0, 0.0, 1.0],
        ]
        c2w_gltf = world_priors.blender_c2w_to_gltf_c2w(c2w_blender)
        self.assertTrue(world_priors.verify_c2w_orthonormality(c2w_gltf))
        self.assertEqual([c2w_gltf[0][3], c2w_gltf[1][3], c2w_gltf[2][3]], [2.0, 1.5, 4.0])
        # Identity rotation in GLTF (looking down -Z_gltf, +Y_gltf up)
        self.assertAlmostEqual(c2w_gltf[0][0], 1.0)
        self.assertAlmostEqual(c2w_gltf[1][1], 1.0)
        self.assertAlmostEqual(c2w_gltf[2][2], 1.0)

    def test_blindspot_detection_and_fill_in_lifts_coverage(self) -> None:
        """S1 quantitative check: occluded back wall <60% -> recommended fill-in lifts to >=60%."""
        bmin, bmax = (-3.0, 0.0, -3.0), (3.0, 3.0, 3.0)
        # Single camera looking only at -Z wall; +Z back wall is completely unseen (0%)
        cam_front = {
            "id": "C1",
            "width": 1280,
            "height": 720,
            "fx": 700.0,
            "fy": 700.0,
            "c2w": world_priors.look_at_c2w_gltf((0.0, 1.5, 2.5), (0.0, 1.5, -3.0)),
        }
        before = world_priors.analyze_blindspots_geometry(bmin, bmax, [cam_front], coverage_threshold=0.60)
        back_before = next(s for s in before["surfaces"] if s["surface_id"] == "wall_pos_z")
        self.assertLess(back_before["coverage_ratio"], 0.60)
        self.assertTrue(any(b["surface_id"] == "wall_pos_z" for b in before["blindspots"]))

        # Add recommended fill-in cameras and re-evaluate
        augmented = [cam_front]
        for rec in before["recommended_cameras"]:
            augmented.append(
                {
                    "id": rec["id"],
                    "width": 1280,
                    "height": 720,
                    "fx": 600.0,
                    "fy": 600.0,
                    "c2w": rec["c2w"],
                }
            )
        after = world_priors.analyze_blindspots_geometry(bmin, bmax, augmented, coverage_threshold=0.60)
        back_after = next(s for s in after["surfaces"] if s["surface_id"] == "wall_pos_z")
        self.assertGreaterEqual(back_after["coverage_ratio"], 0.60)

    def test_prior_bundle_write_read_and_quota_enforcement(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "exports").mkdir()
            c2w = world_priors.look_at_c2w_gltf((0.0, 1.5, 3.0), (0.0, 1.5, 0.0))
            frames = [{"id": "C1", "width": 1280, "height": 720, "fx": 900.0, "fy": 900.0, "cx": 640.0, "cy": 360.0, "c2w": c2w}]
            res = world_priors.write_prior_bundle(
                root,
                "exports/priors-e1",
                frames,
                extra_files={"depth/C1.exr": b"EXR_DUMMY_BYTES"},
            )
            self.assertEqual(res["file_count"], 2)
            # File-agent asset_path resolves exported priors.json and depth EXR cleanly
            p_json = fa_workspace.asset_path(root, "exports/priors-e1/priors.json")
            p_exr = fa_workspace.asset_path(root, "exports/priors-e1/depth/C1.exr")
            self.assertEqual(json.loads(p_json.read_text(encoding="utf-8"))["coordinate_system"], "gltf_y_up")
            self.assertEqual(p_exr.read_bytes(), b"EXR_DUMMY_BYTES")

            # Quota exceeded: file count > limit cleans staging and raises PRIOR_BUNDLE_LIMIT_EXCEEDED
            with self.assertRaises(world_priors.PriorBundleError) as ctx:
                world_priors.write_prior_bundle(
                    root,
                    "exports/priors-over-count",
                    frames,
                    extra_files={f"depth/f{i}.exr": b"x" for i in range(3)},
                    max_files=2,
                )
            self.assertEqual(ctx.exception.code, "PRIOR_BUNDLE_LIMIT_EXCEEDED")
            self.assertFalse((root / "exports" / ".priors-over-count.staging").exists())
            self.assertFalse((root / "exports" / "priors-over-count").exists())

            # Out-of-bounds paths rejected
            for bad in ("../escape", "project/priors", "/abs/path", "exports/../escape"):
                with self.assertRaises(world_priors.PriorBundleError):
                    world_priors.validate_prior_output_dir(root, bad)
            for bad_fa in ("../escape", "/abs/path", "exports/../escape"):
                with self.assertRaises(fa_workspace.WorkspaceError):
                    fa_workspace.asset_path(root, bad_fa)

    def test_public_bridge_and_app_server_wiring(self) -> None:
        bridge = _load_module("test_blender_bridge_t31", RUNTIME / "mcp-bridge" / "bridge.py")
        file_agent = _load_module("test_blender_fa_t31", RUNTIME / "file-agent" / "server.py")
        app_server = _load_module("test_blender_app_t31", ROOT / "app" / "server.py")

        for tool_name in ("scene.export_camera_depth_priors", "scene.analyze_blindspots"):
            self.assertIn(tool_name, bridge.TOOLS)
            self.assertIn(tool_name, app_server.TOOLS)
        self.assertIn(".exr", file_agent.ALLOWED_EXTENSIONS)
        self.assertIn(".json", file_agent.ALLOWED_EXTENSIONS)
        self.assertTrue(app_server.EXPORT_ASSET_RE.fullmatch("exports/priors-e1/priors.json"))
        self.assertTrue(app_server.EXPORT_ASSET_RE.fullmatch("exports/priors-e1/depth/C1.exr"))
        self.assertIsNone(app_server.EXPORT_ASSET_RE.fullmatch("../escape/priors.json"))
        self.assertEqual(app_server.ASSET_MIME[".exr"], "image/x-exr")
        self.assertEqual(app_server.ASSET_MIME[".json"], "application/json")


if __name__ == "__main__":
    unittest.main()
