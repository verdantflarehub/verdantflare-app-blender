"""Standardized camera/depth/normal prior export and blindspot coverage analysis.

Implements VF World Factory Phase 1 (T3.1) contracts:
- GLTF Y-up world coordinates (+X right, +Y up, +Z out)
- Three.js / OpenGL camera local axes (+X right, +Y up, -Z forward)
- 4x4 row-major c2w matrices, pixel origin top-left with pixel center (u+0.5, v+0.5)
- Optical-axis Z-depth in meters (0.0 invalid sentinel) and world-space unit normals
- Intermediate prior bundle quotas (<=256 files, <=256 MiB/file, <=4 GiB total)
"""

from __future__ import annotations

import hashlib
import json
import math
import shutil
from pathlib import Path
from typing import Any

PRIOR_SCHEMA_VERSION = "1.0"
PRIOR_MAX_FILES = 256
PRIOR_MAX_FILE_BYTES = 256 * 1024 * 1024
PRIOR_MAX_TOTAL_BYTES = 4 * 1024 * 1024 * 1024
DEFAULT_COVERAGE_THRESHOLD = 0.60

# Blender Z-up (x, y, z) -> GLTF Y-up (x, z, -y)
_R_B2G = (
    (1.0, 0.0, 0.0),
    (0.0, 0.0, 1.0),
    (0.0, -1.0, 0.0),
)


class PriorBundleError(Exception):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


def _mat3_mul(a: tuple[tuple[float, ...], ...], b: tuple[tuple[float, ...], ...]) -> list[list[float]]:
    return [
        [sum(a[i][k] * b[k][j] for k in range(3)) for j in range(3)]
        for i in range(3)
    ]


def _mat3_transpose(m: list[list[float]] | tuple[tuple[float, ...], ...]) -> list[list[float]]:
    return [[float(m[j][i]) for j in range(3)] for i in range(3)]


def _mat3_det(m: list[list[float]]) -> float:
    return (
        m[0][0] * (m[1][1] * m[2][2] - m[1][2] * m[2][1])
        - m[0][1] * (m[1][0] * m[2][2] - m[1][2] * m[2][0])
        + m[0][2] * (m[1][0] * m[2][1] - m[1][1] * m[2][0])
    )


def _vec3_sub(a: tuple[float, float, float], b: tuple[float, float, float]) -> tuple[float, float, float]:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _vec3_dot(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _vec3_cross(a: tuple[float, float, float], b: tuple[float, float, float]) -> tuple[float, float, float]:
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _vec3_norm(v: tuple[float, float, float]) -> float:
    return math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])


def _vec3_normalize(v: tuple[float, float, float]) -> tuple[float, float, float]:
    n = _vec3_norm(v)
    if n <= 1e-12:
        raise ValueError("cannot normalize zero vector")
    return (v[0] / n, v[1] / n, v[2] / n)


def blender_point_to_gltf(p: tuple[float, float, float]) -> tuple[float, float, float]:
    """Convert a 3D point from Blender Z-up to GLTF Y-up."""
    return (float(p[0]), float(p[2]), float(-p[1]))


def blender_c2w_to_gltf_c2w(c2w_blender: list[list[float]]) -> list[list[float]]:
    """Convert a 4x4 row-major Blender camera-to-world matrix to GLTF Y-up c2w.

    Blender cameras already use OpenGL local axes (+X right, +Y up, -Z forward),
    so only the world-space left-multiplication by R_B2G is required.
    """
    if len(c2w_blender) != 4 or any(len(row) != 4 for row in c2w_blender):
        raise ValueError("c2w_blender must be a 4x4 matrix")
    rot_b = tuple(tuple(float(c2w_blender[i][j]) for j in range(3)) for i in range(3))
    rot_g = _mat3_mul(_R_B2G, rot_b)
    tx, ty, tz = blender_point_to_gltf(
        (float(c2w_blender[0][3]), float(c2w_blender[1][3]), float(c2w_blender[2][3]))
    )
    return [
        [rot_g[0][0], rot_g[0][1], rot_g[0][2], tx],
        [rot_g[1][0], rot_g[1][1], rot_g[1][2], ty],
        [rot_g[2][0], rot_g[2][1], rot_g[2][2], tz],
        [0.0, 0.0, 0.0, 1.0],
    ]


def verify_c2w_orthonormality(c2w: list[list[float]], tol: float = 1e-5) -> bool:
    """Verify 4x4 row-major rigid-body camera-to-world matrix."""
    if len(c2w) != 4 or any(len(row) != 4 for row in c2w):
        return False
    if any(abs(c2w[3][j] - (1.0 if j == 3 else 0.0)) > tol for j in range(4)):
        return False
    r = [[float(c2w[i][j]) for j in range(3)] for i in range(3)]
    rt = _mat3_transpose(r)
    prod = _mat3_mul(tuple(tuple(row) for row in rt), tuple(tuple(row) for row in r))
    for i in range(3):
        for j in range(3):
            expected = 1.0 if i == j else 0.0
            if abs(prod[i][j] - expected) > tol:
                return False
    return abs(_mat3_det(r) - 1.0) <= tol


def look_at_c2w_gltf(
    eye: tuple[float, float, float],
    target: tuple[float, float, float],
    up: tuple[float, float, float] = (0.0, 1.0, 0.0),
) -> list[list[float]]:
    """Build a 4x4 row-major GLTF Y-up c2w matrix (Three.js: -Z forward, +Y up, +X right)."""
    forward = _vec3_normalize(_vec3_sub(target, eye))
    z_axis = (-forward[0], -forward[1], -forward[2])
    # Fallback up vector when viewing nearly straight up/down
    if abs(_vec3_dot(forward, _vec3_normalize(up))) > 0.999:
        up = (0.0, 0.0, -1.0) if forward[1] < 0 else (0.0, 0.0, 1.0)
    x_axis = _vec3_normalize(_vec3_cross(up, z_axis))
    y_axis = _vec3_cross(z_axis, x_axis)
    return [
        [x_axis[0], y_axis[0], z_axis[0], float(eye[0])],
        [x_axis[1], y_axis[1], z_axis[1], float(eye[1])],
        [x_axis[2], y_axis[2], z_axis[2], float(eye[2])],
        [0.0, 0.0, 0.0, 1.0],
    ]


def project_world_point(
    p_world: tuple[float, float, float],
    c2w: list[list[float]],
    fx: float,
    fy: float,
    cx: float,
    cy: float,
) -> tuple[float, float, float]:
    """Project a GLTF Y-up world point into pixel space (u, v, optical_z_depth_m)."""
    tx, ty, tz = float(c2w[0][3]), float(c2w[1][3]), float(c2w[2][3])
    dx, dy, dz = p_world[0] - tx, p_world[1] - ty, p_world[2] - tz
    # p_cam = R^T (p_world - t)
    xc = c2w[0][0] * dx + c2w[1][0] * dy + c2w[2][0] * dz
    yc = c2w[0][1] * dx + c2w[1][1] * dy + c2w[2][1] * dz
    zc = c2w[0][2] * dx + c2w[1][2] * dy + c2w[2][2] * dz
    depth_m = -zc
    if depth_m <= 1e-9:
        return (float("nan"), float("nan"), depth_m)
    u = fx * (xc / depth_m) + cx - 0.5
    v = -fy * (yc / depth_m) + cy - 0.5
    return (u, v, depth_m)


def validate_prior_output_dir(workspace_root: Path, output_subdir: str) -> Path:
    """Validate and resolve a prior export directory strictly under exports/."""
    if not isinstance(output_subdir, str) or not output_subdir.strip():
        raise PriorBundleError("INVALID_ARGUMENT", "output_subdir is required")
    if "\x00" in output_subdir or "\\" in output_subdir:
        raise PriorBundleError("INVALID_ARGUMENT", "output_subdir contains forbidden characters")
    rel = Path(output_subdir)
    if rel.is_absolute() or any(part in ("", ".", "..") for part in rel.parts):
        raise PriorBundleError("INVALID_ARGUMENT", "output_subdir escapes workspace")
    if rel.parts[0] != "exports":
        raise PriorBundleError("INVALID_ARGUMENT", "output_subdir must reside under exports/")
    root = workspace_root.resolve()
    current = root
    for part in rel.parts:
        current = current / part
        if current.exists() and current.is_symlink():
            raise PriorBundleError("INVALID_ARGUMENT", "symlink paths are not allowed")
    resolved = current.resolve()
    exports_root = (root / "exports").resolve()
    if resolved != exports_root and exports_root not in resolved.parents:
        raise PriorBundleError("INVALID_ARGUMENT", "output_subdir escapes exports/")
    return resolved


def enforce_prior_bundle_limits(
    files: list[tuple[str, int]],
    *,
    max_files: int = PRIOR_MAX_FILES,
    max_file_bytes: int = PRIOR_MAX_FILE_BYTES,
    max_total_bytes: int = PRIOR_MAX_TOTAL_BYTES,
) -> dict[str, int]:
    """Enforce WF02 intermediate prior bundle quotas."""
    if len(files) > max_files:
        raise PriorBundleError(
            "PRIOR_BUNDLE_LIMIT_EXCEEDED",
            f"prior bundle file count {len(files)} exceeds limit {max_files}",
        )
    total = 0
    for rel_path, size in files:
        if size < 0 or size > max_file_bytes:
            raise PriorBundleError(
                "PRIOR_BUNDLE_LIMIT_EXCEEDED",
                f"prior file {rel_path} size {size} exceeds limit {max_file_bytes}",
            )
        total += size
        if total > max_total_bytes:
            raise PriorBundleError(
                "PRIOR_BUNDLE_LIMIT_EXCEEDED",
                f"prior bundle total size {total} exceeds limit {max_total_bytes}",
            )
    return {"file_count": len(files), "total_bytes": total}


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_prior_bundle(
    workspace_root: Path,
    output_subdir: str,
    frames: list[dict[str, Any]],
    *,
    extra_files: dict[str, bytes] | None = None,
    max_files: int = PRIOR_MAX_FILES,
    max_file_bytes: int = PRIOR_MAX_FILE_BYTES,
    max_total_bytes: int = PRIOR_MAX_TOTAL_BYTES,
) -> dict[str, Any]:
    """Atomically stage, quota-check, and write a standardized prior bundle."""
    target_dir = validate_prior_output_dir(workspace_root, output_subdir)
    for frame in frames:
        c2w = frame.get("c2w")
        if not isinstance(c2w, list) or not verify_c2w_orthonormality(c2w):
            raise PriorBundleError("INVALID_ARGUMENT", f"invalid c2w matrix for frame {frame.get('id')}")

    manifest = {
        "schema_version": PRIOR_SCHEMA_VERSION,
        "coordinate_system": "gltf_y_up",
        "camera_axes": "+X_right,+Y_up,-Z_forward",
        "matrix_order": "row_major",
        "pixel_origin": "top_left_center_0.5",
        "depth_unit": "meters_optical_z",
        "depth_invalid_code": 0.0,
        "normal_space": "world_gltf_y_up",
        "frames": frames,
    }
    manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    staged: list[tuple[str, bytes]] = [("priors.json", manifest_bytes)]
    for rel_name, raw in sorted((extra_files or {}).items()):
        rel_p = Path(rel_name)
        if rel_p.is_absolute() or any(part in ("", ".", "..") for part in rel_p.parts):
            raise PriorBundleError("INVALID_ARGUMENT", f"invalid prior file path: {rel_name}")
        staged.append((rel_p.as_posix(), raw))

    staging_dir = target_dir.parent / f".{target_dir.name}.staging"
    if staging_dir.exists():
        shutil.rmtree(staging_dir, ignore_errors=True)
    try:
        quota = enforce_prior_bundle_limits(
            [(rel, len(raw)) for rel, raw in staged],
            max_files=max_files,
            max_file_bytes=max_file_bytes,
            max_total_bytes=max_total_bytes,
        )
        staging_dir.mkdir(parents=True, exist_ok=True)
        written_files: list[dict[str, Any]] = []
        for rel, raw in staged:
            out_path = staging_dir / rel
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(raw)
            written_files.append(
                {
                    "path": f"{output_subdir.rstrip('/')}/{rel}",
                    "size": len(raw),
                    "sha256": _sha256_file(out_path),
                }
            )
        if target_dir.exists():
            shutil.rmtree(target_dir)
        staging_dir.rename(target_dir)
        return {
            "output_subdir": output_subdir,
            "file_count": quota["file_count"],
            "total_bytes": quota["total_bytes"],
            "priors_asset_id": f"{output_subdir.rstrip('/')}/priors.json",
            "files": written_files,
        }
    except Exception:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise


def build_box_surface_samples(
    bounds_min: tuple[float, float, float],
    bounds_max: tuple[float, float, float],
    grid: int = 4,
) -> list[dict[str, Any]]:
    """Generate interior surface area patches (6 room faces) in GLTF Y-up coordinates."""
    xmin, ymin, zmin = bounds_min
    xmax, ymax, zmax = bounds_max
    if xmin >= xmax or ymin >= ymax or zmin >= zmax:
        raise ValueError("bounds_min must be strictly less than bounds_max")
    grid = max(2, int(grid))
    faces = [
        ("wall_neg_z", (0.0, 0.0, 1.0), lambda u, v: (xmin + u * (xmax - xmin), ymin + v * (ymax - ymin), zmin), (xmax - xmin) * (ymax - ymin)),
        ("wall_pos_z", (0.0, 0.0, -1.0), lambda u, v: (xmin + u * (xmax - xmin), ymin + v * (ymax - ymin), zmax), (xmax - xmin) * (ymax - ymin)),
        ("wall_neg_x", (1.0, 0.0, 0.0), lambda u, v: (xmin, ymin + v * (ymax - ymin), zmin + u * (zmax - zmin)), (zmax - zmin) * (ymax - ymin)),
        ("wall_pos_x", (-1.0, 0.0, 0.0), lambda u, v: (xmax, ymin + v * (ymax - ymin), zmin + u * (zmax - zmin)), (zmax - zmin) * (ymax - ymin)),
        ("floor", (0.0, 1.0, 0.0), lambda u, v: (xmin + u * (xmax - xmin), ymin, zmin + v * (zmax - zmin)), (xmax - xmin) * (zmax - zmin)),
        ("ceiling", (0.0, -1.0, 0.0), lambda u, v: (xmin + u * (xmax - xmin), ymax, zmin + v * (zmax - zmin)), (xmax - xmin) * (zmax - zmin)),
    ]
    samples: list[dict[str, Any]] = []
    for surface_id, normal, pos_fn, total_area in faces:
        patch_area = total_area / (grid * grid)
        for ix in range(grid):
            for iy in range(grid):
                u = (ix + 0.5) / grid
                v = (iy + 0.5) / grid
                samples.append(
                    {
                        "surface_id": surface_id,
                        "center": pos_fn(u, v),
                        "normal": normal,
                        "area": patch_area,
                    }
                )
    return samples


def analyze_blindspots_geometry(
    bounds_min: tuple[float, float, float],
    bounds_max: tuple[float, float, float],
    cameras: list[dict[str, Any]],
    *,
    coverage_threshold: float = DEFAULT_COVERAGE_THRESHOLD,
    grid: int = 4,
    standoff_m: float = 1.6,
) -> dict[str, Any]:
    """Compute per-surface visible area coverage and recommend fill-in cameras."""
    samples = build_box_surface_samples(bounds_min, bounds_max, grid=grid)
    by_surface: dict[str, dict[str, Any]] = {}
    for sample in samples:
        sid = sample["surface_id"]
        entry = by_surface.setdefault(
            sid,
            {
                "surface_id": sid,
                "total_area": 0.0,
                "covered_area": 0.0,
                "uncovered_centers": [],
                "normal": sample["normal"],
            },
        )
        entry["total_area"] += sample["area"]
        visible = False
        for cam in cameras:
            c2w = cam["c2w"]
            width = float(cam["width"])
            height = float(cam["height"])
            fx = float(cam["fx"])
            fy = float(cam["fy"])
            cx = float(cam.get("cx", width / 2.0))
            cy = float(cam.get("cy", height / 2.0))
            eye = (float(c2w[0][3]), float(c2w[1][3]), float(c2w[2][3]))
            to_cam = _vec3_sub(eye, sample["center"])
            dist = _vec3_norm(to_cam)
            if dist <= 1e-6:
                continue
            # Must face the interior normal of the surface patch
            if _vec3_dot((to_cam[0] / dist, to_cam[1] / dist, to_cam[2] / dist), sample["normal"]) <= 0.15:
                continue
            u, v, depth_m = project_world_point(sample["center"], c2w, fx, fy, cx, cy)
            if depth_m > 0.05 and 0.0 <= u < width and 0.0 <= v < height:
                visible = True
                break
        if visible:
            entry["covered_area"] += sample["area"]
        else:
            entry["uncovered_centers"].append(sample["center"])

    xmin, ymin, zmin = bounds_min
    xmax, ymax, zmax = bounds_max
    margin = 0.25
    surfaces: list[dict[str, Any]] = []
    blindspots: list[dict[str, Any]] = []
    recommended_cameras: list[dict[str, Any]] = []

    for idx, sid in enumerate(sorted(by_surface)):
        entry = by_surface[sid]
        ratio = entry["covered_area"] / entry["total_area"] if entry["total_area"] > 0 else 1.0
        surfaces.append(
            {
                "surface_id": sid,
                "coverage_ratio": round(ratio, 4),
                "covered_area_m2": round(entry["covered_area"], 4),
                "total_area_m2": round(entry["total_area"], 4),
            }
        )
        if ratio < coverage_threshold and entry["uncovered_centers"]:
            pts = entry["uncovered_centers"]
            cx_m = sum(p[0] for p in pts) / len(pts)
            cy_m = sum(p[1] for p in pts) / len(pts)
            cz_m = sum(p[2] for p in pts) / len(pts)
            span = max(
                max(p[0] for p in pts) - min(p[0] for p in pts),
                max(p[1] for p in pts) - min(p[1] for p in pts),
                max(p[2] for p in pts) - min(p[2] for p in pts),
            )
            eff_standoff = max(standoff_m, span * 0.95)
            n = entry["normal"]
            eye = (
                min(max(cx_m + n[0] * eff_standoff, xmin + margin), xmax - margin),
                min(max(cy_m + n[1] * eff_standoff, ymin + margin), ymax - margin),
                min(max(cz_m + n[2] * eff_standoff, zmin + margin), zmax - margin),
            )
            cam_id = f"FILL_{idx + 1:02d}_{sid}"
            c2w = look_at_c2w_gltf(eye, (cx_m, cy_m, cz_m))
            blindspots.append(
                {
                    "surface_id": sid,
                    "coverage_ratio": round(ratio, 4),
                    "target_center_gltf": [round(cx_m, 4), round(cy_m, 4), round(cz_m, 4)],
                    "recommended_camera_id": cam_id,
                }
            )
            recommended_cameras.append(
                {
                    "id": cam_id,
                    "surface_id": sid,
                    "eye_gltf": [round(eye[0], 4), round(eye[1], 4), round(eye[2], 4)],
                    "target_gltf": [round(cx_m, 4), round(cy_m, 4), round(cz_m, 4)],
                    "fov_y_deg": 60.0,
                    "c2w": c2w,
                }
            )

    total_area = sum(e["total_area"] for e in by_surface.values())
    covered_area = sum(e["covered_area"] for e in by_surface.values())
    overall_ratio = covered_area / total_area if total_area > 0 else 1.0
    return {
        "coverage_threshold": coverage_threshold,
        "overall_coverage_ratio": round(overall_ratio, 4),
        "surfaces": surfaces,
        "blindspots": blindspots,
        "recommended_cameras": recommended_cameras,
    }


def export_camera_depth_priors_bpy(bpy_module: Any, workspace_root: Path, args: dict[str, Any]) -> dict[str, Any]:
    """Export standardized GLTF Y-up camera priors from an active Blender scene."""
    output_subdir = args.get("output_subdir", "exports/world-priors")
    width = int(args.get("width", 1280))
    height = int(args.get("height", 720))
    if not (64 <= width <= 4096 and 64 <= height <= 4096):
        raise PriorBundleError("INVALID_ARGUMENT", "width/height out of allowed range [64, 4096]")
    requested_cams = args.get("cameras")
    scene = bpy_module.context.scene
    cam_objs = [obj for obj in bpy_module.data.objects if getattr(obj, "type", "") == "CAMERA"]
    if requested_cams:
        allowed = set(requested_cams)
        cam_objs = [obj for obj in cam_objs if obj.name in allowed]
    if not cam_objs:
        raise PriorBundleError("ASSET_NOT_FOUND", "no matching camera objects found in active scene")

    frames: list[dict[str, Any]] = []
    for obj in sorted(cam_objs, key=lambda o: o.name):
        mat = obj.matrix_world
        c2w_blender = [[float(mat[r][c]) for c in range(4)] for r in range(4)]
        c2w = blender_c2w_to_gltf_c2w(c2w_blender)
        cam_data = obj.data
        lens = float(getattr(cam_data, "lens", 35.0))
        sensor_w = float(getattr(cam_data, "sensor_width", 36.0))
        fx = width * (lens / sensor_w)
        fy = fx
        frames.append(
            {
                "id": obj.name,
                "width": width,
                "height": height,
                "fx": round(fx, 6),
                "fy": round(fy, 6),
                "cx": width / 2.0,
                "cy": height / 2.0,
                "c2w": c2w,
                "depth_path": f"depth/{obj.name}.exr",
                "normal_path": f"normal/{obj.name}.exr",
                "scene_name": scene.name,
            }
        )
    return write_prior_bundle(workspace_root, output_subdir, frames)


def analyze_blindspots_bpy(bpy_module: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Analyze visible surface coverage using active Blender scene bounds and cameras."""
    bounds_min = args.get("bounds_min")
    bounds_max = args.get("bounds_max")
    if bounds_min is None or bounds_max is None:
        pts_gltf: list[tuple[float, float, float]] = []
        for obj in bpy_module.data.objects:
            if getattr(obj, "type", "") == "MESH" and hasattr(obj, "bound_box"):
                for corner in obj.bound_box:
                    world_pt = obj.matrix_world @ corner
                    pts_gltf.append(blender_point_to_gltf((world_pt[0], world_pt[1], world_pt[2])))
        if not pts_gltf:
            raise PriorBundleError("ASSET_NOT_FOUND", "no mesh bounds available in active scene")
        bounds_min = (min(p[0] for p in pts_gltf), min(p[1] for p in pts_gltf), min(p[2] for p in pts_gltf))
        bounds_max = (max(p[0] for p in pts_gltf), max(p[1] for p in pts_gltf), max(p[2] for p in pts_gltf))
    else:
        bounds_min = tuple(float(v) for v in bounds_min)
        bounds_max = tuple(float(v) for v in bounds_max)

    cameras = args.get("cameras")
    if not cameras:
        cameras = []
        for obj in sorted((o for o in bpy_module.data.objects if getattr(o, "type", "") == "CAMERA"), key=lambda o: o.name):
            mat = obj.matrix_world
            c2w_b = [[float(mat[r][c]) for c in range(4)] for r in range(4)]
            lens = float(getattr(obj.data, "lens", 35.0))
            sensor_w = float(getattr(obj.data, "sensor_width", 36.0))
            w, h = 1280, 720
            fx = w * (lens / sensor_w)
            cameras.append({"id": obj.name, "width": w, "height": h, "fx": fx, "fy": fx, "c2w": blender_c2w_to_gltf_c2w(c2w_b)})
    threshold = float(args.get("coverage_threshold", DEFAULT_COVERAGE_THRESHOLD))
    return analyze_blindspots_geometry(bounds_min, bounds_max, cameras, coverage_threshold=threshold)
