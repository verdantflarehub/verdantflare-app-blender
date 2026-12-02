"""Blender-side adapter for the Beagle Blender MCP bridge.

The socket worker never touches ``bpy``.  Requests are queued and drained by a
timer on Blender's main thread, which keeps Blender's data API out of a worker
thread and gives the bridge a small, explicit operation allowlist.
"""

from __future__ import annotations

import json
import hashlib
import importlib.util
import math
import os
import queue
import re
import socketserver
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import bpy  # type: ignore

_dependency_spec = importlib.util.spec_from_file_location("blender_project_dependencies", Path(__file__).parents[1] / "project_dependencies.py")
_dependencies = importlib.util.module_from_spec(_dependency_spec)
_dependency_spec.loader.exec_module(_dependencies)
_drain_spec = importlib.util.spec_from_file_location('blender_instance_drain', Path(__file__).parents[1] / 'instance_drain.py')
_drain = importlib.util.module_from_spec(_drain_spec)
_drain_spec.loader.exec_module(_drain)
_DRAIN = _drain.Journal()
_inspect_spec = importlib.util.spec_from_file_location("blender_scene_inspect", Path(__file__).parents[1] / "scene_inspect.py")
_scene_inspect = importlib.util.module_from_spec(_inspect_spec)
_inspect_spec.loader.exec_module(_scene_inspect)
_priors_spec = importlib.util.spec_from_file_location("blender_world_priors", Path(__file__).parents[1] / "world_priors.py")
_world_priors = importlib.util.module_from_spec(_priors_spec)
_priors_spec.loader.exec_module(_world_priors)


bl_info = {
    "name": "Beagle Blender MCP adapter",
    "author": "Beagle",
    "version": (0, 1, 0),
    "blender": (4, 5, 0),
    "location": "",
    "category": "System",
}


_WORKSPACE = Path(os.environ.get("WORKSPACE_ROOT", "/workspace")).resolve()
_SOCKET_PATH = Path(os.environ.get("BLENDER_MCP_ADAPTER_SOCKET", "/run/user/1000/blender-mcp-adapter.sock"))
_SENTINEL_PATH = Path(os.environ.get("BLENDER_HIBERNATE_SENTINEL", "/tmp/blender-hibernate.sentinel"))
_MAX_HIBERNATE_CHECKPOINTS = max(1, int(os.environ.get("BLENDER_MAX_HIBERNATE_CHECKPOINTS", "5")))
_QUEUE: "queue.Queue[Task]" = queue.Queue()
_SERVER: socketserver.BaseServer | None = None
_THREAD: threading.Thread | None = None
_WAKE_STATE = getattr(sys.modules.get("blender_startup_workspace"), "wake_state", None)
_SCENE_VERSION = int(_WAKE_STATE["scene_version"]) if isinstance(_WAKE_STATE, dict) and type(_WAKE_STATE.get("scene_version")) is int else 0
_GENERATION = str(_WAKE_STATE["generation"]) if isinstance(_WAKE_STATE, dict) and isinstance(_WAKE_STATE.get("generation"), str) else uuid.uuid4().hex
_LOAD_HANDLER = None
_RESTORE_ID = _WAKE_STATE.get("restore_id") if isinstance(_WAKE_STATE, dict) else None
_LOGICAL_FILEPATH = _WAKE_STATE.get("original_filepath") if isinstance(_WAKE_STATE, dict) else None
_IN_MCP_OPEN = False
_STARTUP_PROOF = getattr(sys.modules.get("blender_startup_workspace"), "proof", None)


@dataclass
class Task:
    request: dict[str, Any]
    done: threading.Event
    response: dict[str, Any] | None = None


def _error(code: str, message: str, data: Any = None) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"ok": False, "error": error}


def _ok(**values: Any) -> dict[str, Any]:
    return {"ok": True, "generation": _GENERATION, "scene_version": _SCENE_VERSION, **values}


def _vector(value: Any, name: str) -> tuple[float, float, float]:
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        raise ValueError(f"{name} must contain three numbers")
    result = tuple(float(item) for item in value)
    if not all(math.isfinite(item) for item in result):
        raise ValueError(f"{name} contains a non-finite number")
    return result  # type: ignore[return-value]


def _object_or_error(object_id: Any) -> Any:
    if not isinstance(object_id, str) or not object_id or len(object_id) > 128 or "\x00" in object_id:
        raise ValueError("object_id is invalid")
    obj = bpy.data.objects.get(object_id)
    if obj is None:
        raise KeyError(object_id)
    return obj


def _safe_workspace_file(relative_path: str) -> Path:
    unresolved = _WORKSPACE / relative_path
    current = _WORKSPACE
    for part in Path(relative_path).parts:
        current = current / part
        if current.is_symlink():
            raise ValueError("symlink paths are not allowed")
    candidate = unresolved.resolve()
    if candidate != _WORKSPACE and _WORKSPACE not in candidate.parents:
        raise ValueError("path escapes workspace")
    return candidate


def _save(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    result = bpy.ops.wm.save_as_mainfile(filepath=str(path))
    if result != {'FINISHED'} or not path.is_file() or path.stat().st_size == 0:
        raise OSError("Blender did not produce a valid project file")
    with path.open('r+b') as stream:
        os.fsync(stream.fileno())


def _checkpoint() -> Path:
    target = _safe_workspace_file('project/main.blend')
    _save(target)
    checkpoint = _safe_workspace_file(f'checkpoints/checkpoint-{_SCENE_VERSION}-{uuid.uuid4().hex}.blend')
    checkpoint.parent.mkdir(parents=True, exist_ok=True)
    with target.open('rb') as source, checkpoint.open('xb') as output:
        for chunk in iter(lambda: source.read(1024 * 1024), b''):
            output.write(chunk)
        output.flush();os.fsync(output.fileno())
    if hasattr(os, "O_DIRECTORY"):
        for parent in (target.parent, checkpoint.parent):
            descriptor = os.open(parent, os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
    return checkpoint


def _asset_file(asset_id: Any, *, prefix: str | None = None) -> Path:
    if not isinstance(asset_id, str) or not asset_id or len(asset_id) > 256:
        raise ValueError("asset_id is invalid")
    if prefix and not asset_id.startswith(prefix):
        raise ValueError(f"asset_id must be under {prefix}")
    path = _safe_workspace_file(asset_id)
    if path.suffix.lower() not in {".blend", ".glb", ".gltf", ".png", ".jpg", ".jpeg", ".exr", ".tif", ".tiff"}:
        raise ValueError("asset extension is not allowed")
    return path


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _dirty_unpacked_images(bpy_mod: Any) -> list[str]:
    images = getattr(getattr(bpy_mod, "data", None), "images", None)
    if images is None:
        return []
    dirty: list[str] = []
    for img in images:
        if getattr(img, "is_dirty", False) is True and getattr(img, "packed_file", None) is None:
            dirty.append(str(getattr(img, "name", "<unnamed>")))
    return dirty


def _is_render_active(bpy_mod: Any) -> bool:
    if getattr(bpy_mod, "_vf_render_active", False) is True:
        return True
    app_mod = getattr(bpy_mod, "app", None)
    is_job_running = getattr(app_mod, "is_job_running", None)
    if callable(is_job_running):
        for job_type in ("RENDER", "RENDER_PREVIEW", "COMPOSITE", "SHADER_COMPILATION"):
            try:
                if is_job_running(job_type):
                    return True
            except Exception:
                continue
    return False


def _schedule_quit() -> None:
    def _do_quit():
        try:
            bpy.ops.wm.quit_blender()
        except Exception:
            os._exit(0)
        return None

    timers = getattr(getattr(bpy, "app", None), "timers", None)
    if timers is not None and hasattr(timers, "register"):
        timers.register(_do_quit, first_interval=0.02)
    else:
        _do_quit()


def _hibernate_checkpoint(max_checkpoints: int | None = None) -> dict[str, Any]:
    """Save an isolated copy=True checkpoint without touching project/main.blend."""
    keep = max(1, int(max_checkpoints if max_checkpoints is not None else _MAX_HIBERNATE_CHECKPOINTS))
    checkpoint = _safe_workspace_file(f"checkpoints/auto_hibernate_gen{_GENERATION}_v{_SCENE_VERSION}.blend")
    checkpoint.parent.mkdir(parents=True, exist_ok=True)
    staging = _safe_workspace_file(f"checkpoints/.auto_hibernate_tmp_{uuid.uuid4().hex}.blend")
    try:
        result = bpy.ops.wm.save_as_mainfile(filepath=str(staging), copy=True, relative_remap=False)
        if result != {"FINISHED"} or not staging.is_file() or staging.stat().st_size == 0:
            raise OSError("Blender did not produce a valid hibernate checkpoint")
        with staging.open("r+b") as stream:
            os.fsync(stream.fileno())
        os.replace(staging, checkpoint)
    finally:
        staging.unlink(missing_ok=True)

    size = checkpoint.stat().st_size
    sha = _sha256(checkpoint)
    checkpoint_rel = checkpoint.relative_to(_WORKSPACE).as_posix()

    # Rotate older auto_hibernate_*.blend files, keeping at most ``keep`` newest.
    candidates = [
        p for p in checkpoint.parent.glob("auto_hibernate_gen*_v*.blend")
        if p.is_file() and not p.is_symlink()
    ]
    candidates.sort(key=lambda p: (p.stat().st_mtime_ns, p.name), reverse=True)
    for stale in candidates[keep:]:
        if stale != checkpoint:
            stale.unlink(missing_ok=True)

    effective_fp = _LOGICAL_FILEPATH if _LOGICAL_FILEPATH is not None else str(getattr(bpy.data, "filepath", "") or "")
    manifest = {
        "schema_version": 1,
        "instance_id": os.environ.get("INSTANCE_ID", ""),
        "pod_uid": os.environ.get("BLENDER_POD_UID", ""),
        "generation": _GENERATION,
        "scene_version": _SCENE_VERSION,
        "restore_id": _RESTORE_ID,
        "checkpoint_asset_id": checkpoint_rel,
        "sha256": sha,
        "size": size,
        "original_filepath": effective_fp,
        "startup_proof": _STARTUP_PROOF,
        "hibernated_at": time.time(),
    }
    manifest_path = _safe_workspace_file(".verdantflare/hibernate.json")
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_tmp = manifest_path.with_suffix(".json.partial")
    with manifest_tmp.open("w", encoding="utf-8") as stream:
        json.dump(manifest, stream, sort_keys=True, allow_nan=False)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(manifest_tmp, manifest_path)

    if hasattr(os, "O_DIRECTORY"):
        for parent in (checkpoint.parent, manifest_path.parent):
            descriptor = os.open(parent, os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)

    sentinel_path = Path(os.environ.get("BLENDER_HIBERNATE_SENTINEL", str(_SENTINEL_PATH)))
    sentinel_path.parent.mkdir(parents=True, exist_ok=True)
    sentinel_tmp = sentinel_path.with_name(sentinel_path.name + f".{uuid.uuid4().hex}.tmp")
    with sentinel_tmp.open("w", encoding="utf-8") as stream:
        json.dump({"generation": _GENERATION, "scene_version": _SCENE_VERSION, "checkpoint_asset_id": checkpoint_rel, "sha256": sha, "size": size}, stream)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(sentinel_tmp, sentinel_path)
    return manifest


def _execute(request: dict[str, Any]) -> dict[str, Any]:
    global _SCENE_VERSION, _RESTORE_ID, _LOGICAL_FILEPATH, _IN_MCP_OPEN
    if request.get("protocol_version") != 1:
        return _error("UPSTREAM_UNAVAILABLE", "unsupported adapter protocol")
    deadline = request.get("deadline")
    if type(deadline) is not int or deadline < int(time.time() * 1000):
        return _error("OPERATION_TIMEOUT", "request expired before execution")
    if request.get("operation") != "scene.get" or request.get("generation") is not None:
        if request.get("generation") != _GENERATION:
            return _error("STALE_GENERATION", "Blender process changed; open a new editing session")
    operation = request.get("operation")
    args = request.get("args") or {}
    if not isinstance(operation, str) or not isinstance(args, dict):
        return _error("INVALID_ARGUMENT", "operation and args are required")
    mutating = operation in {"object.create", "object.update_transform", "object.delete", "scene.save", "scene.checkpoint", "asset.import", "scene.open_file"}
    requested_version = request.get("scene_version")
    if mutating and (type(requested_version) is not int or requested_version != _SCENE_VERSION):
        return _error("SCENE_VERSION_CONFLICT", "scene version is stale", {"current": _SCENE_VERSION})
    try:
        if operation == 'instance.resume':
            return _ok(**_DRAIN.resumed(args))
        if operation == 'instance.drain':
            with _DRAIN.locked():
                record = _DRAIN.read()
                _DRAIN.match(args, record)
                if record is None or record['phase'] != 'accepted':
                    raise _drain.DrainError('DRAIN_OPERATION_CONFLICT')
                _drain.idle(bpy)
                if _dependencies.external_dependencies(bpy):
                    return _error('PROJECT_EXTERNAL_DEPENDENCIES', 'Pack external resources before stopping.')
                snapshot = _checkpoint()
                _SCENE_VERSION += 1
                if _drain.idle(bpy):
                    raise _drain.DrainError('DRAIN_CONTENT_CHANGED')
                live = _drain.process(os.getpid())
                record.update(phase='captured', proof={**_drain.content(snapshot), 'asset_id':snapshot.relative_to(_WORKSPACE).as_posix(),
                    'scene_version':_SCENE_VERSION, 'pid':live['pid'], 'start_ticks':live['start_ticks']})
                _DRAIN.write(record)
            # This main thread does not return to Blender's event loop between
            # snapshot and self-STOP. The controller verifies /proc independently.
            os.kill(os.getpid(), _drain.signal.SIGSTOP)
            return _ok(operation_id=record['operation_id'])
        _DRAIN.guard()
        if operation == "instance.hibernate":
            if _is_render_active(bpy):
                return _error("RENDER_IN_PROGRESS", "Active render job prevents GPU hibernate.")
            _drain.idle(bpy)
            dirty_imgs = _dirty_unpacked_images(bpy)
            if dirty_imgs:
                return _error("UNSAVED_EXTERNAL_IMAGES", "Pack or save dirty external images before GPU hibernate.", {"images": dirty_imgs})
            if args.get("preflight_only") is True:
                return _ok(
                    preflight=True,
                    preflight_ok=True,
                    generation=_GENERATION,
                    scene_version=_SCENE_VERSION,
                )
            manifest = _hibernate_checkpoint(args.get("max_checkpoints"))
            if args.get("quit", True) is not False:
                _schedule_quit()
            return _ok(
                checkpoint_asset_id=manifest["checkpoint_asset_id"],
                sha256=manifest["sha256"],
                size=manifest["size"],
                hibernating=True,
            )
        if operation == "scene.get":
            effective_fp = _LOGICAL_FILEPATH if _LOGICAL_FILEPATH is not None else str(getattr(bpy.data, "filepath", "") or "")
            return _ok(scene={"name": bpy.context.scene.name, "filepath": str(Path(effective_fp).name) if effective_fp else ""}, restore_id=_RESTORE_ID, startup=_STARTUP_PROOF)
        if operation == "scene.restore":
            restore_id, asset = args.get("restore_id"), args.get("asset_id")
            if not isinstance(restore_id, str) or str(uuid.UUID(restore_id)) != restore_id:
                raise ValueError("restore_id is invalid")
            if _RESTORE_ID == restore_id:
                return _ok(restore_id=_RESTORE_ID)
            if not isinstance(asset, str) or not re.fullmatch(r"inbox/[A-Za-z0-9_-]{16}/restore\.blend", asset):
                raise ValueError("restore asset is invalid")
            path = _asset_file(asset, prefix="inbox/")
            if type(args.get("size")) is not int or not 0 < args["size"] <= 512 * 1024 * 1024 or path.stat().st_size != args["size"] or _sha256(path) != args.get("sha256"):
                raise ValueError("restore content integrity mismatch")
            # Preserve the entire current scene before any load. Never replace
            # a user's checkpoint, and keep automatic Python execution disabled.
            checkpoint = _safe_workspace_file("checkpoints/pre-restore-" + uuid.uuid4().hex + ".blend")
            checkpoint.parent.mkdir(parents=True, exist_ok=True)
            bpy.ops.wm.save_as_mainfile(filepath=str(checkpoint), copy=True)
            if not checkpoint.is_file() or not checkpoint.stat().st_size:
                raise OSError("pre-restore checkpoint failed")
            bpy.ops.wm.open_mainfile(filepath=str(path), load_ui=False, use_scripts=False)
            target = _safe_workspace_file("project/main.blend")
            _save(target)
            receipt = _safe_workspace_file("project/restore.json")
            temporary = receipt.with_suffix(".partial")
            with temporary.open("w", encoding="utf-8") as stream:
                json.dump({"restore_id": restore_id, "sha256": _sha256(target)}, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, receipt)
            _RESTORE_ID = restore_id
            _LOGICAL_FILEPATH = str(target)
            return _ok(restore_id=_RESTORE_ID)
        if operation == "scene.list_objects":
            return _ok(objects=[{"object_id": obj.name, "type": obj.type} for obj in bpy.context.scene.objects])
        if operation == "object.get":
            obj = _object_or_error(args.get("object_id"))
            return _ok(object={
                "object_id": obj.name,
                "type": obj.type,
                "location": list(obj.location),
                "rotation": list(obj.rotation_euler),
                "scale": list(obj.scale),
            })
        if operation == "object.create":
            name = args.get("object_id")
            if not isinstance(name, str) or not name or len(name) > 128 or "\x00" in name:
                raise ValueError("object_id is invalid")
            if bpy.data.objects.get(name) is not None:
                return _error("INVALID_ARGUMENT", "object_id already exists")
            primitive = args.get("primitive")
            location = _vector(args.get("location", [0, 0, 0]), "location")
            operators = {"cube": bpy.ops.mesh.primitive_cube_add, "sphere": bpy.ops.mesh.primitive_uv_sphere_add, "cylinder": bpy.ops.mesh.primitive_cylinder_add}
            if primitive not in operators:
                return _error("INVALID_ARGUMENT", "primitive is not allowed")
            operators[primitive](location=location)
            obj = bpy.context.object
            obj.name = name
            _SCENE_VERSION += 1
            return _ok(object={"object_id": obj.name, "type": obj.type})
        if operation == "object.update_transform":
            obj = _object_or_error(args.get("object_id"))
            updates = {key: _vector(args[key], key) for key in ("location", "rotation", "scale") if key in args}
            for key, target in (("location", "location"), ("rotation", "rotation_euler"), ("scale", "scale")):
                if key in updates:
                    setattr(obj, target, updates[key])
            _SCENE_VERSION += 1
            return _ok(object={"object_id": obj.name})
        if operation == "object.delete":
            obj = _object_or_error(args.get("object_id"))
            bpy.data.objects.remove(obj, do_unlink=True)
            _SCENE_VERSION += 1
            return _ok(deleted=args["object_id"])
        if operation == "scene.save":
            target = _safe_workspace_file("project/main.blend")
            _save(target)
            _LOGICAL_FILEPATH = str(target)
            _SCENE_VERSION += 1
            return _ok(asset_id="project/main.blend")
        if operation == "scene.checkpoint":
            if _dependencies.external_dependencies(bpy):
                return _error("PROJECT_EXTERNAL_DEPENDENCIES", "Pack external resources before saving a single-file Project.")
            # Save once at the canonical path, then preserve those exact bytes.
            # Two Blender saves can differ and cannot prove that the Project
            # checkpoint and the restart working copy contain identical bytes.
            checkpoint = _checkpoint()
            _LOGICAL_FILEPATH = str(_safe_workspace_file("project/main.blend"))
            _SCENE_VERSION += 1
            return _ok(asset_id=str(checkpoint.relative_to(_WORKSPACE)))
        if operation == "asset.import":
            asset_id = args.get("asset_id")
            path = _asset_file(asset_id)
            if args.get("format") not in {"glb", "gltf"} or path.suffix.lower().lstrip(".") != args["format"]:
                return _error("INVALID_ARGUMENT", "asset format does not match the asset extension")
            before = {obj.name for obj in bpy.context.scene.objects}
            bpy.ops.import_scene.gltf(filepath=str(path))
            imported = sorted(obj.name for obj in bpy.context.scene.objects if obj.name not in before)
            _SCENE_VERSION += 1
            return _ok(asset_id=asset_id, objects=imported)
        if operation == "asset.export":
            asset_id = args.get("asset_id")
            path = _asset_file(asset_id, prefix="exports/")
            if args.get("format") != "glb" or path.suffix.lower() != ".glb":
                return _error("INVALID_ARGUMENT", "only GLB export is supported")
            path.parent.mkdir(parents=True, exist_ok=True)
            bpy.ops.export_scene.gltf(filepath=str(path), export_format="GLB", use_selection=False)
            if not path.is_file() or path.stat().st_size == 0:
                raise OSError("Blender did not produce an export")
            return _ok(asset_id=asset_id, sha256=_sha256(path), size=path.stat().st_size)
        if operation == "scene.inspect_file":
            report = _scene_inspect.inspect_bpy(bpy)
            return _ok(**report)
        if operation == "scene.open_file":
            asset_id = args.get("asset_id")
            save_as_main = args.get("save_as_project_main", True)
            if type(save_as_main) is not bool:
                return _error("INVALID_ARGUMENT", "save_as_project_main must be a boolean")
            if not isinstance(asset_id, str) or not (asset_id.startswith("exports/") or asset_id.startswith("project/")):
                return _error("INVALID_ARGUMENT", "asset_id must be under exports/ or project/")
            path = _asset_file(asset_id)
            if path.suffix.lower() != ".blend":
                return _error("INVALID_ARGUMENT", "only .blend files can be opened")
            if not path.is_file() or path.stat().st_size == 0:
                return _error("ASSET_NOT_FOUND", "blend file does not exist")
            checkpoint = _safe_workspace_file("checkpoints/pre-open-" + uuid.uuid4().hex + ".blend")
            checkpoint.parent.mkdir(parents=True, exist_ok=True)
            bpy.ops.wm.save_as_mainfile(filepath=str(checkpoint), copy=True)
            if not checkpoint.is_file() or not checkpoint.stat().st_size:
                raise OSError("pre-open checkpoint failed")
            prev_version = _SCENE_VERSION
            _IN_MCP_OPEN = True
            try:
                bpy.ops.wm.open_mainfile(filepath=str(path), load_ui=False, use_scripts=False)
            finally:
                _IN_MCP_OPEN = False
            if _dependencies.external_dependencies(bpy):
                return _error("PROJECT_EXTERNAL_DEPENDENCIES", "Pack external resources before loading.")
            if save_as_main:
                target = _safe_workspace_file("project/main.blend")
                _save(target)
                _LOGICAL_FILEPATH = str(target)
            else:
                _LOGICAL_FILEPATH = str(path)
            _SCENE_VERSION = prev_version + 1
            return _ok(
                asset_id=asset_id,
                sha256=_sha256(path),
                size=path.stat().st_size,
                scene={"name": bpy.context.scene.name, "filepath": str(Path(bpy.data.filepath).name)},
            )
        if op == "scene.export_camera_depth_priors":
            return _ok(**_world_priors.export_camera_depth_priors_bpy(bpy, _WORKSPACE, args))
        if op == "scene.analyze_blindspots":
            return _ok(**_world_priors.analyze_blindspots_bpy(bpy, args))
        return _error("POLICY_DENIED", "operation is not in the adapter allowlist")
    except _world_priors.PriorBundleError as exc:
        return _error(exc.code, str(exc))
    except _drain.DrainError as exc:
        return _error(str(exc), 'Instance drain could not be confirmed.')
    except KeyError as exc:
        return _error("ASSET_NOT_FOUND", f"object not found: {exc.args[0]}")
    except (OSError, ValueError, TypeError) as exc:
        return _error("INVALID_ARGUMENT", str(exc))
    except RuntimeError as exc:
        return _error("UPSTREAM_UNAVAILABLE", str(exc))


class _RequestHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        line = self.rfile.readline(4 * 1024 * 1024 + 1)
        if len(line) > 4 * 1024 * 1024:
            self.wfile.write(json.dumps(_error("INVALID_ARGUMENT", "request is too large")).encode() + b"\n")
            return
        try:
            request = json.loads(line.decode("utf-8"))
            if not isinstance(request, dict):
                raise ValueError("request must be an object")
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            self.wfile.write(json.dumps(_error("INVALID_ARGUMENT", str(exc))).encode() + b"\n")
            return
        task = Task(request=request, done=threading.Event())
        _QUEUE.put(task)
        if not task.done.wait(timeout=30):
            response = _error("OPERATION_TIMEOUT", "Blender main thread did not process the request")
        else:
            response = task.response or _error("UPSTREAM_UNAVAILABLE", "adapter returned no response")
        self.wfile.write(json.dumps(response, ensure_ascii=False).encode() + b"\n")


class _UnixServer(socketserver.ThreadingMixIn, getattr(socketserver, "UnixStreamServer", socketserver.TCPServer)):
    daemon_threads = True
    allow_reuse_address = True


def _drain_queue() -> float:
    for _ in range(32):
        try:
            task = _QUEUE.get_nowait()
        except queue.Empty:
            break
        try:
            task.response = _execute(task.request)
        finally:
            task.done.set()
    return 0.05


def register() -> None:
    global _SERVER, _THREAD, _LOAD_HANDLER, _RESTORE_ID
    if _SERVER is not None:
        return
    _SOCKET_PATH.parent.mkdir(parents=True, exist_ok=True)
    try:
        _SOCKET_PATH.unlink()
    except FileNotFoundError:
        pass
    _SERVER = _UnixServer(str(_SOCKET_PATH), _RequestHandler)
    os.chmod(_SOCKET_PATH, 0o600)
    _THREAD = threading.Thread(target=_SERVER.serve_forever, name="blender-mcp-adapter", daemon=True)
    _THREAD.start()
    bpy.app.timers.register(_drain_queue, first_interval=0.05, persistent=True)
    def on_load(_):
        global _GENERATION, _SCENE_VERSION, _RESTORE_ID, _LOGICAL_FILEPATH, _STARTUP_PROOF
        if _IN_MCP_OPEN:
            return
        _GENERATION, _SCENE_VERSION = uuid.uuid4().hex, 0
        _RESTORE_ID = None
        _LOGICAL_FILEPATH = None
        _STARTUP_PROOF = None
    _LOAD_HANDLER = bpy.app.handlers.persistent(on_load)
    bpy.app.handlers.load_post.append(_LOAD_HANDLER)
    try:
        receipt = json.loads(_safe_workspace_file("project/restore.json").read_text(encoding="utf-8"))
        target = _safe_workspace_file("project/main.blend")
        if Path(bpy.data.filepath).resolve() == target and _sha256(target) == receipt["sha256"]:
            _RESTORE_ID = str(uuid.UUID(receipt["restore_id"]))
    except (OSError, ValueError, KeyError, TypeError):
        pass


def unregister() -> None:
    global _SERVER, _THREAD, _LOAD_HANDLER
    if _LOAD_HANDLER is not None and _LOAD_HANDLER in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_LOAD_HANDLER)
    _LOAD_HANDLER = None
    if _SERVER is not None:
        _SERVER.shutdown()
        _SERVER.server_close()
        _SERVER = None
    if _THREAD is not None:
        _THREAD.join(timeout=2)
        _THREAD = None
    try:
        _SOCKET_PATH.unlink()
    except FileNotFoundError:
        pass


if __name__ == "__main__":
    register()
