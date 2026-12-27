import http.server
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
import uuid

spec = importlib.util.spec_from_file_location("blender_app", Path(__file__).parents[1] / "app/server.py")
app = importlib.util.module_from_spec(spec)
spec.loader.exec_module(app)


class ContentFixture:
    def __init__(self, project):
        self.project, self.revision = project, app.content.uuid7()
        self.denied, self.lose_commit = False, False
        self.commits, self.uploads, self.files = {}, {}, []
        self.initial_digests = {}
        self.projects = {}
        self.write_denied_projects = set()

    def open(self, subject, org, project, revision=None, require_write=False):
        if self.denied or (require_write and project in self.write_denied_projects):
            raise app.content.ContentError("PERMISSION_DENIED", 403)
        if project in self.projects:
            p = self.projects[project]
            return {"project_id": project, "revision_id": revision or p["revision"], "manifest": {"files": p["files"]}}
        return {"project_id": project, "revision_id": revision or self.revision, "manifest": {"files": self.files}}

    def upload(self, subject, org, project, write_id, path, sha256, size, mime="application/x-blender"):
        data = Path(path).read_bytes()
        assert hashlib.sha256(data).hexdigest() == sha256 and len(data) == size
        ref = self.uploads.setdefault(write_id, {k: app.content.uuid7() for k in ("store_id", "artifact_id", "version_id")})
        self.initial_digests.setdefault(ref["version_id"], sha256)
        return ref

    def download(self, subject, org, project, revision, file, path):
        self.downloaded_revision = revision
        data = file.get("_bytes", b"BLENDER-v450-restored")
        Path(path).write_bytes(data)
        return {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}

    def request(self, subject, org, method, path, value):
        assert path == "/project/commit"
        if value["commit_id"] in self.commits:
            return self.commits[value["commit_id"]]
        target = value["project_id"]
        if target in self.projects:
            p = self.projects[target]
            if value["expected_revision_id"] != p["revision"]:
                raise app.content.ContentError("REVISION_CONFLICT", 409)
            existing = {f["path"]: f["file_id"] for f in p["files"]}
            updated_files = []
            for item in value["changes"]["upsert_files"]:
                f = item.copy()
                if f["path"] in existing:
                    assert f.get("file_id") == existing[f["path"]]
                else:
                    f["file_id"] = app.content.uuid7()
                updated_files.append(f)
            p["files"] = updated_files
            p["revision"] = app.content.uuid7()
            result = {"project_id": target, "revision_id": p["revision"], "manifest": {"files": p["files"]}}
            self.commits[value["commit_id"]] = result
            if self.lose_commit:
                self.lose_commit = False
                raise app.content.ContentError("CONTENT_SERVICE_UNAVAILABLE")
            return result
        if value["expected_revision_id"] != self.revision:
            raise app.content.ContentError("REVISION_CONFLICT", 409)
        file = value["changes"]["upsert_files"][0].copy()
        if self.files:
            assert file["file_id"] == self.files[0]["file_id"]
        else:
            assert "file_id" not in file
            file["file_id"] = app.content.uuid7()
        self.files, self.revision = [file], app.content.uuid7()
        result = {"project_id": self.project, "revision_id": self.revision, "manifest": {"files": self.files}}
        self.commits[value["commit_id"]] = result
        if self.lose_commit:
            self.lose_commit = False
            raise app.content.ContentError("CONTENT_SERVICE_UNAVAILABLE")
        return result


class Worker(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/internal/status":
            return self.reply(200, {"status": "ready", "instance_id": self.server.instance,
                "generation": self.server.generation, "gui_held": False})
        if self.path.startswith("/assets/checkpoints/") or self.path.startswith("/assets/exports/"):
            data = b"BLENDER-v450" + bytes(range(256)) * 8000
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Asset-SHA256", hashlib.sha256(data).hexdigest())
            self.end_headers()
            self.wfile.write(data)
            return
        self.reply(200, {"instance_id": self.server.instance, "generation": self.server.generation})

    def do_POST(self):
        if self.path == "/upload":
            data = self.rfile.read(int(self.headers["Content-Length"]))
            name = self.headers.get("X-Asset-Name", "restore.blend")
            return self.reply(201, {"asset_id": "inbox/" + "a" * 16 + "/" + name, "sha256": hashlib.sha256(data).hexdigest()})
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if body["instance_id"] != self.server.instance or body["generation"] != self.server.generation:
            return self.reply(409, {"code": "STALE_GENERATION"})
        if self.path == "/internal/gui":
            return self.reply(200, {"ok": True})
        self.server.requests.append(body)
        if getattr(self.server, "reject_dependencies", False):
            return self.reply(409, {"code": "PROJECT_EXTERNAL_DEPENDENCIES"})
        if self.path == "/internal/batch":
            if getattr(self.server,"legacy_batch",False) and 'timeout_seconds' in body:
                return self.reply(400,{'code':'INVALID_ARGUMENT'})
            if getattr(self.server,"unknown_batch",False):
                return self.reply(503,{'code':'UNAVAILABLE'})
            return self.reply(200, {
                "ok": True,
                "generation": self.server.generation,
                "scene_version": 1,
                "output_subdir": body["output_subdir"],
                "exit_code": 0,
                "log_asset_id": f"exports/{body['output_subdir']}/build.log",
                "log_tail": "DONE\n",
                "files": [
                    {"asset_id": f"exports/{body['output_subdir']}/SAW_bathroom_set_v1.blend", "name": "SAW_bathroom_set_v1.blend", "size": 1024, "sha256": "a" * 64},
                    {"asset_id": f"exports/{body['output_subdir']}/previs_C1_0001-0120.mp4", "name": "previs_C1_0001-0120.mp4", "size": 2048, "sha256": "b" * 64},
                    {"asset_id": f"exports/{body['output_subdir']}/set_v1.json", "name": "set_v1.json", "size": 256, "sha256": "c" * 64},
                ],
            })
        if self.path == "/internal/restore":
            self.server.restore_id = body["restore_id"]
            self.server.generation = str(uuid.uuid4())
            if getattr(self.server, "lose_restore", False):
                return self.reply(503, {"code": "UNAVAILABLE"})
            return self.reply(200, {"ok": True, "generation": self.server.generation, "restore_id": self.server.restore_id})
        if self.server.fail:
            return self.reply(503, {"code": "UNAVAILABLE"})
        self.reply(200, {"ok": True, "generation": self.server.generation, "restore_id": getattr(self.server, "restore_id", None), "scene_version": len(self.server.requests), "asset_id": "checkpoints/checkpoint-1-" + "a" * 32 + ".blend"})


class ApplicationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.subject, self.viewer, self.org, self.project = [str(uuid.uuid4()) for _ in range(4)]
        self.workers = []
        self.instances = {}
        for alias in ("blenderA", "blenderB"):
            worker = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Worker)
            worker.instance, worker.generation = str(uuid.uuid4()), str(uuid.uuid4())
            worker.requests, worker.fail = [], False
            self.workers.append(worker)
            threading.Thread(target=worker.serve_forever, daemon=True).start()
            os.environ["BLENDER_WORKER_TEST"] = "worker-test-only"
            self.instances[alias] = {"id": worker.instance, "organization_id": self.org, "project_id": self.project,
                "endpoint": f"http://127.0.0.1:{worker.server_port}", "token_env": "BLENDER_WORKER_TEST",
                "grants": {self.subject: "edit", self.viewer: "read"}}
        self.config = Path(self.temp.name) / "instances.json"
        self.save_config()
        self.content = ContentFixture(self.project)
        self.application = app.Application(self.config, str(Path(self.temp.name) / "state.db"), "studio-test-only", self.content)
        self.server = app.Server(("127.0.0.1", 0), self.application)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def save_config(self):
        self.config.write_text(json.dumps({"instances": self.instances}), encoding="utf-8")

    def restart_application(self):
        self.application.store.db.close()
        self.application = app.Application(self.config, str(Path(self.temp.name) / "state.db"), "studio-test-only", self.content)
        self.server.app = self.application

    def tearDown(self):
        deadline = time.monotonic() + 5
        while self.application.save_threads and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertFalse(self.application.save_threads)
        for server in [self.server, *self.workers]:
            server.shutdown()
            server.server_close()
        self.application.store.db.close()
        self.temp.cleanup()

    def call(self, name, args, alias="blenderA", subject=None):
        return self.application.call(alias, subject or self.subject, self.org, name, args)

    def open(self, alias="blenderA", subject=None, mode="edit"):
        return self.call("session.open", {"project_id": self.project, "mode": mode}, alias, subject)["editing_session_id"]

    def rpc(self, body, alias="blenderA", token="studio-test-only", subject=None, extra=None):
        headers = {"Authorization": "Bearer " + token, "X-User-Id": subject or self.subject, "X-Organization-Id": self.org, "Content-Type": "application/json"}
        headers.update(extra or {})
        request = urllib.request.Request(self.base + "/internal/mcp/" + alias, data=json.dumps(body).encode(), headers=headers)
        try:
            response = urllib.request.urlopen(request)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else None

    def gui_config(self):
        os.environ["BLENDER_GUI_TEST"] = "fixture-password"
        self.instances["blenderA"].update(gui_endpoint=self.instances["blenderA"]["endpoint"], gui_auth_env="BLENDER_GUI_TEST")
        self.save_config()

    def test_instance_version_matches_release(self):
        status, body = self.rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(status, 200)
        version = (Path(__file__).parents[1] / "VERSION").read_text(encoding="utf-8").strip()
        self.assertEqual(body["result"]["serverInfo"]["version"], version)

    def test_budget_rejects_controls_before_dispatch(self):
        db = self.application.store.db
        before = db.total_changes
        with patch.object(self.application, "worker", side_effect=AssertionError("worker called")):
            for key in ("budget_limit", "budget_unit", "price_ceiling", "budget_per_call",
                        "total_budget", "points", "platform_points", "budget", "quote_id",
                        "approval", "approved", "approval_id", "budget_approved", "budgetApproved"):
                for name, args in (
                    ("session.open", {"mode": "edit", "project_id": self.project, key: None}),
                    ("blender.budget", {"tool": "scene.get", "arguments": {key: None}}),
                    ("blender.budget", {"tool": "scene.get", "arguments": {}, key: None}),
                ):
                    with self.subTest(name=name, key=key, nested=key not in args):
                        status, body = self.rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                                 "params": {"name": name, "arguments": args}})
                        self.assertEqual(status, 200)
                        self.assertTrue(body["result"]["isError"])
                        error = json.loads(body["result"]["content"][0]["text"])
                        self.assertEqual(error["code"], "unsupported_parameter")
                        self.assertEqual(error["field"], key)
                        self.assertIn("update", error["message"].lower())
        self.assertEqual(db.total_changes, before)

    def test_camera_quote_matches_worker_inputs(self):
        def estimate(**args):
            return self.call("blender.budget", {"tool": "scene.export_camera_depth_priors", "arguments": args})

        db = self.application.store.db
        before = db.total_changes
        with patch.object(self.application, "worker", side_effect=AssertionError("worker called")):
            for path in ("", ".", "test", "/exports/x", "exports/../x", "exports\\x", "exports/\x00"):
                with self.subTest(path=path):
                    with self.assertRaises(app.Error) as exc:
                        estimate(output_subdir=path)
                    self.assertEqual(exc.exception.field, "arguments.output_subdir")
            for key, size in (("width", 63), ("height", 4097)):
                with self.subTest(key=key):
                    with self.assertRaises(app.Error) as exc:
                        estimate(output_subdir="exports/sample", **{key: size})
                    self.assertEqual(exc.exception.field, "arguments." + key)
            q = estimate(output_subdir="exports/sample", cameras=["main", "side", "main"])
            self.assertEqual(q["basis"]["camera_count"], 2)
            self.assertEqual((q["basis"]["width"], q["basis"]["height"]), (1280, 720))
            self.assertIsNone(estimate(output_subdir="exports/sample")["basis"]["camera_count"])
            self.assertIsNone(q["items"][0]["amount"])
            self.assertNotIn("main", json.dumps(q))
        self.assertEqual(db.total_changes, before)

    def test_readonly_budget(self):
        def quote(name, args, **kwargs):
            return self.call("blender.budget", {"tool": name, "arguments": args}, **kwargs)

        self.content.files = [{"path": "blender/scripts/example.py"}]
        db = self.application.store.db
        before = db.total_changes
        with patch.object(self.application, "worker", side_effect=AssertionError("worker called")):
            status, response = self.rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": "blender.budget", "arguments": {"tool": "scene.get", "arguments": {}}}})
            self.assertEqual(status, 200)
            self.assertEqual(response["result"]["structuredContent"]["tool"], "scene.get")
            self.assertEqual(quote("session.open", {"project_id": self.project, "mode": "edit"})["status"], "unknown")
            self.assertIsNone(quote("scene.get", {})["points"])
            script = {"script_path": "blender/scripts/example.py", "output_subdir": "sample"}
            q = quote("script.run_project", script)
            self.assertEqual(q["status"], "unknown")
            self.assertIsNone(q["items"][0]["amount"])
            self.assertNotIn("example.py", json.dumps(q))
            files = [{"asset_id": "exports/a.png", "project_path": "a.png"}]
            self.assertEqual(quote("project.export_assets", {"files": files})["basis"]["output_count"], 1)
            self.assertEqual(quote("scene.export_camera_depth_priors", {"output_subdir": "exports/test", "width": 640})["basis"]["width"], 640)
            with self.assertRaisesRegex(app.Error, "READ_ONLY"):
                quote("script.run_project", script, subject=self.viewer)
            with self.assertRaisesRegex(app.Error, "EDITING_SESSION_INVALID"):
                quote("scene.get", {"editing_session_id": "other"})
            with self.assertRaisesRegex(app.Error, "unsupported_parameter"):
                self.call("session.open", {"budget_limit": None})
            with self.assertRaisesRegex(app.Error, "unsupported_parameter"):
                quote("scene.get", {"price_ceiling": 1})
            with self.assertRaisesRegex(app.Error, "tool_not_found"):
                quote("blender.budget", {})
            with self.assertRaisesRegex(app.Error, "invalid_argument"):
                quote("project.export_assets", {"files": []})
            self.content.write_denied_projects.add(self.project)
            with self.assertRaisesRegex(app.Error, "PERMISSION_DENIED"):
                quote("project.export_assets", {"files": files})
        self.assertEqual(db.total_changes, before)

    def test_instance_management_is_read_only_and_defaults_unknown_resources(self):
        self.gui_config()
        response = self.application.instance_views(self.subject, self.org)
        self.assertEqual(response["schema_version"], 1)
        self.assertFalse(response["capabilities"]["create"])
        a = response["instances"][0]
        self.assertEqual(a["status"], "running")
        self.assertEqual(a["allowed_actions"], ["view", "open"])
        self.assertFalse(a["can_manage"])
        self.assertIsNone(a["allocated_gpu_count"])
        self.assertIsNone(a["workspace"]["registered"])
        self.assertEqual(a["save"]["state"], "unknown")
        for metric in a["resources"].values():
            self.assertIsNone(metric["value"])
            self.assertIsNone(metric["sampled_at"])
            self.assertEqual(metric["quality"], "unavailable")
        self.assertEqual(self.application.store.db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 0)
        self.assertEqual(self.workers[0].requests, [])
        self.instances["blenderA"]["managers"] = [self.subject]
        self.save_config()
        self.assertTrue(self.application.instance_view("blenderA", self.subject, self.org)["can_manage"])
        self.assertEqual(self.application.instance_view("blenderA", self.viewer, self.org)["allowed_actions"], ["view"])
        self.assertEqual(self.application.instance_views(self.subject, str(uuid.uuid4()))["instances"], [])
        self.content.denied = True
        self.assertEqual(self.application.instance_views(self.subject, self.org)["instances"], [])

    def test_management_resource_binding_requires_verified_worker_and_whitelists_fields(self):
        binding = {"pod_uid":"pod-uid", "namespace":"namespace", "pod_name":"pod", "container":"blender"}
        probe = {"status":"ready", "instance_id":self.instances["blenderA"]["id"],
                 "generation":self.workers[0].generation, "gui_held":False,
                 "resource_binding":dict(binding, secret="never-forward")}
        with patch.object(self.application, "worker", return_value=probe):
            view = self.application.instance_view("blenderA", self.subject, self.org)
        self.assertEqual(view["_resource_binding"], binding)
        self.assertNotIn("never-forward", app.encode(view))
        for change in [{"instance_id":"wrong"}, {"resource_binding":dict(binding, pod_uid=None)}, {"resource_binding":[]}]:
            with patch.object(self.application, "worker", return_value=dict(probe, **change)):
                view = self.application.instance_view("blenderA", self.subject, self.org)
            self.assertIsNone(view["_resource_binding"])

    def test_dynamic_directory_closes_admission_before_worker_calls(self):
        config = dict(self.instances["blenderA"], id=app.content.uuid7(), grants={self.subject:'edit'}, managers=[self.subject])
        operation = self.application.directory.begin_create(self.org, self.subject, 'create-instance-key',
            {'project_id':self.project}, 'blenderDynamic', config)
        for state in ['creating', 'stopped']:
            if state == 'stopped':
                self.application.directory.advance(operation['id'], 1, 'prepared', {'workspace_verified':True}, 'stopped')
            with patch.object(self.application, 'worker') as worker:
                with self.assertRaisesRegex(app.Error, 'INSTANCE_ADMISSION_CLOSED'):
                    self.open(alias='blenderDynamic')
                worker.assert_not_called()
            view = self.application.instance_view('blenderDynamic', self.subject, self.org)
            self.assertEqual(view['status'], state)
            self.assertEqual(view['status_source'], 'instance_ledger')
            self.assertEqual(view['allowed_actions'], ['view'])

    def test_workspace_measurement_requires_current_pod_and_fresh_sample(self):
        item=self.instances['blenderA']
        item['file_endpoint']=item['endpoint']
        self.save_config()
        binding={'pod_uid':'pod-uid','namespace':'namespace','pod_name':'pod','container':'blender',
                 'gpu_uuid':'GPU-12345678-1234-4234-8234-123456789abc'}
        probe={'status':'ready','instance_id':item['id'],'generation':self.workers[0].generation,
               'gui_held':False,'resource_binding':binding}
        for mode in ('zero','wrong_pod','stale','negative','wrong_scope'):
            metric={'value':0,'unit':'bytes','scope':'workspace_file_bytes','quality':'fresh',
                    'sampled_at':app.datetime.now(app.timezone.utc).isoformat(),'backend_available_bytes':12345}
            remote={'instance_id':item['id'],'pod_uid':'pod-uid','storage':metric}
            if mode=='wrong_pod':remote['pod_uid']='replacement'
            if mode=='stale':metric['sampled_at']='2020-01-01T00:00:00+00:00'
            if mode=='negative':metric['value']=-1
            if mode=='wrong_scope':metric['scope']='node_disk'
            with patch.object(self.application,'worker',return_value=probe),patch.object(self.application.management.client,'agent',return_value=remote):
                view=self.application.instance_view('blenderA',self.subject,self.org)
            self.assertEqual(view['_resource_binding']['gpu_uuid'],binding['gpu_uuid'])
            self.assertEqual(view['resources']['storage']['value'],0 if mode=='zero' else None)
            self.assertNotIn('backend_available_bytes',view['resources']['storage'])

    def test_management_probe_mismatch_failure_and_lease_isolation(self):
        self.gui_config()
        item = self.instances["blenderA"]
        probe = {"status":"ready", "instance_id":item["id"], "generation":self.workers[0].generation, "gui_held":False}
        for result in [dict(probe, instance_id=str(uuid.uuid4())), dict(probe, gui_held=None)]:
            with patch.object(self.application, "worker", return_value=result):
                view = self.application.instance_view("blenderA", self.subject, self.org)
            self.assertEqual(view["status"], "unknown")
            self.assertEqual(view["control"]["state"], "unknown")
            self.assertEqual(view["allowed_actions"], ["view"])
        with patch.object(self.application, "worker", side_effect=app.Error("WORKER_UNAVAILABLE",503)):
            self.assertEqual(self.application.instance_view("blenderA", self.subject, self.org)["status"], "unknown")
        session = self.open()
        view = self.application.instance_view("blenderA", self.subject, self.org)
        self.assertEqual(view["control"], {"state":"busy", "mode":"mcp"})
        self.assertNotIn(session, app.encode(view))
        self.assertNotIn(self.subject, app.encode(view))
        self.assertEqual(view["allowed_actions"], ["view"])
        self.workers[0].generation = str(uuid.uuid4())
        self.assertEqual(self.application.instance_view("blenderA", self.subject, self.org)["control"]["state"], "idle")
        with patch.object(self.application, "worker", return_value=dict(probe, gui_held=True)):
            self.assertEqual(self.application.instance_view("blenderA", self.subject, self.org)["control"]["mode"], "gui")

    def test_management_rechecks_revocation_after_probe(self):
        def revoke(*args, **kwargs):
            del self.instances["blenderA"]["grants"][self.subject]
            self.save_config()
            return {"status":"ready", "instance_id":self.workers[0].instance, "generation":self.workers[0].generation, "gui_held":False}
        with patch.object(self.application, "worker", side_effect=revoke):
            with self.assertRaisesRegex(app.Error, "INSTANCE_NOT_FOUND"):
                self.application.instance_view("blenderA", self.subject, self.org)

    def test_management_http_schema_and_no_internal_credentials(self):
        self.gui_config()
        request = urllib.request.Request(self.base + "/internal/instances", headers={
            "Authorization":"Bearer studio-test-only", "X-User-Id":self.subject, "X-Organization-Id":self.org})
        with urllib.request.urlopen(request) as response:
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            result = json.load(response)
        self.assertEqual(len(result["instances"]), 2)
        self.assertEqual(result["schema_version"], 1)
        raw = app.encode(result)
        for hidden in ["worker-test-only", "fixture-password", "token_env", "gui_endpoint", "endpoint", self.subject]:
            self.assertNotIn(hidden, raw)
        self.instances["blenderA"]["managers"] = [self.viewer]
        self.save_config()
        with self.assertRaisesRegex(app.Error, "INSTANCE_CONFIGURATION_UNAVAILABLE"):
            self.application.instances()

    def test_independent_instances_no_fallback_and_generation(self):
        a, b = self.open(), self.open("blenderB")
        self.call("scene.get", {"editing_session_id": a})
        self.call("scene.get", {"editing_session_id": b}, "blenderB")
        with self.assertRaisesRegex(app.Error, "EDITING_SESSION_INVALID"):
            self.call("scene.get", {"editing_session_id": a}, "blenderB")
        self.workers[0].fail = True
        with self.assertRaisesRegex(app.Error, "WORKER_UNAVAILABLE"):
            self.call("scene.get", {"editing_session_id": a})
        self.assertEqual(len(self.workers[1].requests), 1)
        self.workers[0].generation = str(uuid.uuid4())
        with self.assertRaisesRegex(app.Error, "STALE_GENERATION"):
            self.call("scene.get", {"editing_session_id": a})

    def test_acl_rechecked_after_session_and_per_instance(self):
        a = self.open()
        del self.instances["blenderB"]["grants"][self.subject]
        self.save_config()
        status, _ = self.rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize"}, alias="blenderB")
        self.assertEqual(status, 404)
        del self.instances["blenderA"]["grants"][self.subject]
        self.save_config()
        with self.assertRaisesRegex(app.Error, "INSTANCE_NOT_FOUND"):
            self.call("scene.get", {"editing_session_id": a})
        self.assertEqual(self.workers[0].requests, [])

    def test_wrong_identity_and_token_rejected(self):
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        self.assertEqual(self.rpc(request, token="wrong")[0], 401)
        self.assertEqual(self.rpc(request, subject=str(uuid.uuid4()))[0], 404)
        self.assertEqual(self.rpc(request, extra={"X-Organization-Id": str(uuid.uuid4())})[0], 404)

    def test_single_writer_and_readonly(self):
        self.open()
        with self.assertRaisesRegex(app.Error, "INSTANCE_EDIT_LEASE_HELD"):
            self.open()
        read = self.open(subject=self.viewer, mode="read")
        self.call("scene.get", {"editing_session_id": read}, subject=self.viewer)
        with self.assertRaisesRegex(app.Error, "READ_ONLY"):
            self.call("object.create", {"editing_session_id": read, "idempotency_key": "readonly-001", "scene_version": 0, "object_id": "Cube", "primitive": "cube"}, subject=self.viewer)

    def test_writes_replay_after_gateway_restart_without_reexecution(self):
        sid = self.open()
        args = {"editing_session_id": sid, "idempotency_key": "create-cube-001", "scene_version": 0, "object_id": "Cube", "primitive": "cube"}
        first = self.call("object.create", args)
        self.restart_application()
        self.assertEqual(self.call("object.create", args), first)
        self.assertEqual(len(self.workers[0].requests), 1)
        with self.assertRaisesRegex(app.Error, "IDEMPOTENCY_CONFLICT"):
            self.call("object.create", dict(args, object_id="Other"))

    def test_uncertain_operation_never_retried(self):
        sid = self.open()
        args = {"editing_session_id": sid, "idempotency_key": "save-project-001", "scene_version": 0}
        self.workers[0].fail = True
        first = self.call("scene.save", args)
        self.assertEqual(first["state"], "unknown")
        self.workers[0].fail = False
        retry = self.call("scene.save", args)
        self.assertEqual(retry["state"], "unknown")
        self.assertEqual(len(self.workers[0].requests), 1)
        self.assertEqual(self.call("operation.get", {"operation_id": first["operation_id"]})["state"], "unknown")

    def test_notifications_batches_headers_and_tool_schema(self):
        status, body = self.rpc({"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "object.delete", "arguments": {}}})
        self.assertEqual(status, 400)
        self.assertIsInstance(body["error"]["code"], int)
        self.assertEqual(self.workers[0].requests, [])
        self.assertEqual(self.rpc([{ "jsonrpc": "2.0", "id": 1, "method": "ping"}])[0], 400)
        self.assertEqual(self.rpc({"jsonrpc": "2.0", "id": 1, "method": "ping"}, extra={"Mcp-Session-Id": "other"})[0], 400)
        self.assertEqual(self.rpc({"jsonrpc": "2.0", "method": "notifications/initialized"})[0], 202)
        status, body = self.rpc({"jsonrpc": "2.0", "id": "list", "method": "tools/list"})
        self.assertEqual(status, 200)
        for tool in body["result"]["tools"]:
            self.assertNotIn("instance_id", tool["inputSchema"]["properties"])

    def test_project_revocation_blocks_existing_session_and_discovery(self):
        sid = self.open()
        self.content.denied = True
        with self.assertRaisesRegex(app.Error, "PERMISSION_DENIED"):
            self.call("scene.get", {"editing_session_id": sid})
        self.assertEqual(self.rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})[0], 403)
        self.assertEqual(self.workers[0].requests, [])

    def test_gui_and_mcp_share_lease_and_gui_rechecks_project(self):
        secret = Path(self.temp.name) / 'auth.conf'
        secret.write_text('static-auth-secret=' + 'test-key-' * 8)
        env = patch.dict(os.environ, BLENDER_TURN_HOST='192.0.2.10', BLENDER_TURN_SECRET_FILE=str(secret))
        env.start()
        self.addCleanup(env.stop)
        os.environ["BLENDER_GUI_TEST"] = "fixture-password"
        self.instances["blenderA"].update(gui_endpoint=self.instances["blenderA"]["endpoint"], gui_auth_env="BLENDER_GUI_TEST")
        self.save_config()
        sid = self.open()
        with self.assertRaisesRegex(app.Error, "INSTANCE_EDIT_LEASE_HELD"):
            self.application.gui("blenderA", self.subject, self.org, "open")
        self.call("session.close", {"editing_session_id": sid})
        session = self.application.gui("blenderA", self.subject, self.org, "open")
        with self.assertRaisesRegex(app.Error, "INSTANCE_EDIT_LEASE_HELD"):
            self.open()
        with self.assertRaisesRegex(app.Error, "GUI_RELEASE_REQUIRED"):
            self.call("session.close", {"editing_session_id": session["editing_session_id"]})
        self.content.denied = True
        with self.assertRaisesRegex(app.Error, "PERMISSION_DENIED"):
            self.application.gui("blenderA", self.subject, self.org, "check", session["editing_session_id"])
        self.content.denied = False
        self.application.gui("blenderA", self.subject, self.org, "close", session["editing_session_id"])
        self.open()

    def save(self, sid, key):
        self.instances["blenderA"]["file_endpoint"] = self.instances["blenderA"]["endpoint"]
        self.save_config()
        return self.call("project.save", {"editing_session_id": sid, "scene_version": 0, "idempotency_key": key})

    def wait_save(self, operation):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with self.application.store.transaction() as db:
                row = db.execute("SELECT * FROM operations WHERE id=?", (operation,)).fetchone()
            if row["state"] != "running" and not self.application.save_threads:
                return dict(row)
            time.sleep(0.01)
        self.fail("save did not finish")

    def test_project_save_binary_revision_and_conflict_preservation(self):
        sid = self.open()
        first = self.save(sid, "project-save-first")
        self.assertEqual(first["state"], "running")
        row = self.wait_save(first["operation_id"])
        self.assertEqual(row["state"], "completed", row)
        result = json.loads(row["result"])
        self.assertEqual(result["revision_id"], self.content.revision)
        second = self.save(sid, "project-save-second")
        self.assertEqual(self.wait_save(second["operation_id"])["state"], "completed")
        self.assertEqual(len(self.content.files), 1)
        # An unrelated editor advances the Project. Never rebase silently.
        self.content.revision = app.content.uuid7()
        conflict = self.save(sid, "project-save-conflict")
        row = self.wait_save(conflict["operation_id"])
        self.assertEqual(row["state"], "failed")
        self.assertEqual(json.loads(row["result"])["code"], "REVISION_CONFLICT")
        self.assertTrue((self.application.staging / (conflict["operation_id"] + ".blend")).is_file())

    def test_project_dependency_rejection_is_failed_and_not_replayed(self):
        sid = self.open()
        self.workers[0].reject_dependencies = True
        first = self.save(sid, "external-resource-save")
        self.assertEqual(first["state"], "failed")
        self.assertEqual(first["code"], "PROJECT_EXTERNAL_DEPENDENCIES")
        self.workers[0].reject_dependencies = False
        replay = self.save(sid, "external-resource-save")
        self.assertEqual(replay["operation_id"], first["operation_id"])
        self.assertEqual(replay["state"], "failed")
        queried = self.call("operation.get", {"operation_id": first["operation_id"]})
        self.assertEqual(queried["state"], "failed")
        self.assertEqual(queried["result"]["code"], "PROJECT_EXTERNAL_DEPENDENCIES")
        self.assertEqual(len(self.workers[0].requests), 1)
        self.assertFalse(self.content.uploads)
        self.assertFalse(self.content.commits)
        self.assertEqual(self.application.store.db.execute("SELECT count(*) FROM saves").fetchone()[0], 0)

    def test_rejected_restore_can_select_corrected_revision(self):
        self.existing_project()
        worker = self.application.worker
        def reject(item, payload=None, **kwargs):
            if kwargs.get("path") == "/internal/restore":
                raise app.Error("PROJECT_EXTERNAL_DEPENDENCIES", 409)
            return worker(item, payload, **kwargs)
        with patch.object(self.application, "worker", side_effect=reject):
            with self.assertRaisesRegex(app.Error, "PROJECT_EXTERNAL_DEPENDENCIES"):
                self.open()
        for table in ("restores", "working_copies", "sessions"):
            self.assertEqual(self.application.store.db.execute("SELECT count(*) FROM " + table).fetchone()[0], 0)
        self.content.revision = app.content.uuid7()
        self.open()
        self.assertEqual(self.content.downloaded_revision, self.content.revision)

    def test_project_save_commit_response_loss_recovers_after_restart(self):
        sid = self.open()
        self.content.lose_commit = True
        first = self.save(sid, "project-save-recovery")
        self.assertEqual(self.wait_save(first["operation_id"])["state"], "retryable")
        self.restart_application()
        self.call("operation.get", {"operation_id": first["operation_id"]})
        self.assertEqual(self.wait_save(first["operation_id"])["state"], "completed")
        self.assertEqual(len(self.content.commits), 1)
        self.assertEqual(len(self.content.uploads), 1)
        self.assertEqual(len(self.workers[0].requests), 1)

    def existing_project(self):
        self.content.files = [{"path": "blender/main.blend", "file_id": app.content.uuid7(),
            "content_ref": {k: app.content.uuid7() for k in ("store_id", "artifact_id", "version_id")}}]
        self.instances["blenderA"]["file_endpoint"] = self.instances["blenderA"]["endpoint"]
        self.save_config()

    def test_first_restore_requires_editor_and_saves_using_original_file(self):
        self.existing_project()
        with self.assertRaisesRegex(app.Error, "INITIAL_PROJECT_RESTORE_REQUIRED"):
            self.open(subject=self.viewer, mode="read")
        old_generation = self.workers[0].generation
        sid = self.open()
        self.assertNotEqual(old_generation, self.workers[0].generation)
        self.assertEqual(self.content.downloaded_revision, self.content.revision)
        self.call("scene.get", {"editing_session_id": sid})
        file_id = self.content.files[0]["file_id"]
        saved = self.save(sid, "restored-project-save")
        self.assertEqual(self.wait_save(saved["operation_id"])["state"], "completed")
        self.assertEqual(self.content.files[0]["file_id"], file_id)
        self.open(subject=self.viewer, mode="read")
        self.assertEqual(sum("restore_id" in r for r in self.workers[0].requests), 1)

    def test_restore_response_loss_recovers_pinned_revision_after_app_restart(self):
        self.existing_project()
        initial = self.content.revision
        self.workers[0].lose_restore = True
        with self.assertRaisesRegex(app.Error, "WORKER_UNAVAILABLE"):
            self.open()
        self.restart_application()
        self.content.revision = app.content.uuid7()
        sid = self.open()
        copy = self.application.store.db.execute("SELECT * FROM working_copies").fetchone()
        self.assertEqual(copy["revision"], initial)
        self.assertEqual(sum("restore_id" in r for r in self.workers[0].requests), 1)
        saved = self.save(sid, "restored-stale-project")
        self.assertEqual(self.wait_save(saved["operation_id"])["state"], "failed")

    def test_restore_unknown_generation_never_reloads_or_issues_session(self):
        self.existing_project()
        self.workers[0].lose_restore = True
        with self.assertRaisesRegex(app.Error, "WORKER_UNAVAILABLE"):
            self.open()
        self.workers[0].restore_id = None
        with self.assertRaisesRegex(app.Error, "RESTORE_STATE_UNKNOWN"):
            self.open()
        self.assertEqual(self.application.store.db.execute("SELECT count(*) FROM sessions").fetchone()[0], 0)
        self.assertEqual(sum("restore_id" in r for r in self.workers[0].requests), 1)

    def batch_request(self):
        self.instances['blenderA']['file_endpoint']=self.instances['blenderA']['endpoint'];self.save_config()
        source=app.content.uuid7()
        self.content.projects[source]={'revision':app.content.uuid7(),'files':[{
            'path':'blender/check.py','file_id':app.content.uuid7(),'role':'source',
            'content_ref':{k:app.content.uuid7() for k in ('store_id','artifact_id','version_id')}}]}
        return {'editing_session_id':self.open(),'idempotency_key':'batch-compatibility-test',
                'source_project_id':source,'script_path':'blender/check.py','output_subdir':'compatibility-test'}

    def test_legacy_batch_explicit_worker_timeout_omits_unsupported_field(self):
        args=self.batch_request();args['timeout_seconds']=None;self.workers[0].legacy_batch=True
        operation=self.call('script.run_project',args)
        self.assertIsNone(operation['timeout_seconds'])
        self.assertEqual(self.wait_save(operation['operation_id'])['state'],'completed')
        result=self.call('operation.get',{'operation_id':operation['operation_id']})['result']
        self.assertIsNone(result['timeout_seconds'])
        requests=[r for r in self.workers[0].requests if 'script_asset_id' in r]
        self.assertEqual(len(requests),1);self.assertNotIn('timeout_seconds',requests[0])
        replay=self.call('script.run_project',args)
        self.assertEqual(replay['operation_id'],operation['operation_id'])
        self.assertEqual(len([r for r in self.workers[0].requests if 'script_asset_id' in r]),1)

    def test_batch_default_still_300_and_invalid_argument_does_not_retry_legacy(self):
        args=self.batch_request();self.workers[0].legacy_batch=True
        operation=self.call('script.run_project',args)
        self.assertEqual(operation['timeout_seconds'],300)
        self.assertEqual(self.wait_save(operation['operation_id'])['state'],'failed')
        result=self.call('operation.get',{'operation_id':operation['operation_id']})['result']
        self.assertEqual(result['code'],'INVALID_ARGUMENT')
        requests=[r for r in self.workers[0].requests if 'script_asset_id' in r]
        self.assertEqual(len(requests),1);self.assertEqual(requests[0]['timeout_seconds'],300)

    def test_legacy_batch_unknown_result_never_reexecutes(self):
        args=self.batch_request();args['timeout_seconds']=None;self.workers[0].unknown_batch=True
        operation=self.call('script.run_project',args)
        self.assertEqual(self.wait_save(operation['operation_id'])['state'],'unknown')
        for _ in range(3):self.call('operation.get',{'operation_id':operation['operation_id']})
        self.call('script.run_project',args)
        self.assertEqual(len([r for r in self.workers[0].requests if 'script_asset_id' in r]),1)

    def test_batch_timeout_validation_preserves_bounds(self):
        args=self.batch_request()
        for value in (False,True,0,9,601,'300',300.5):
            with self.assertRaisesRegex(app.Error,'INVALID_TOOL_ARGUMENTS'):
                self.call('script.run_project',dict(args,timeout_seconds=value))
        self.assertEqual([r for r in self.workers[0].requests if 'script_asset_id' in r],[])

    def test_extended_batch_inspect_and_cross_project_export(self):
        self.instances["blenderA"]["file_endpoint"] = self.instances["blenderA"]["endpoint"]
        self.save_config()
        saw_project = app.content.uuid7()
        saw_rev = app.content.uuid7()
        self.content.projects[saw_project] = {
            "revision": saw_rev,
            "files": [
                {
                    "path": "blender/scripts/saw_set_v1.py",
                    "file_id": app.content.uuid7(),
                    "role": "source",
                    "content_ref": {k: app.content.uuid7() for k in ("store_id", "artifact_id", "version_id")},
                    "_bytes": b"import bpy\nprint('DONE')\n",
                }
            ],
        }
        opened = self.application.call("blenderA", self.subject, self.org, "session.open", {"project_id": self.project, "mode": "edit"})
        self.assertEqual(opened["lease_ttl_seconds"], 1800)
        sid = opened["editing_session_id"]

        # 1. workspace.clean (dry_run, allowlist, and invalid stray name rejection)
        with self.assertRaisesRegex(app.Error, "WORKSPACE_CLEAN_PATH_INVALID"):
            self.call("workspace.clean", {"editing_session_id": sid, "idempotency_key": "clean-saw-bad", "stray_home_names": [".config"]})
        cleaned = self.call("workspace.clean", {"editing_session_id": sid, "idempotency_key": "clean-saw-001", "stray_home_names": ["C:"], "dry_run": True})
        self.assertEqual(cleaned["state"], "completed")

        # 2. script.run_project from cross-project saw_project
        batch_op = self.call(
            "script.run_project",
            {
                "editing_session_id": sid,
                "idempotency_key": "batch-saw-001",
                "source_project_id": saw_project,
                "script_path": "blender/scripts/saw_set_v1.py",
                "output_subdir": "saw-bathroom-v1",
                "clean_output_subdir": True,
                "load_blend_as_active": "SAW_bathroom_set_v1.blend",
                "scene_version": 0,
                "timeout_seconds": 120,
            },
        )
        self.assertTrue(batch_op["async"])
        self.assertEqual(batch_op["timeout_seconds"], 120)
        batch_row = self.wait_save(batch_op["operation_id"])
        self.assertEqual(batch_row["state"], "completed", batch_row)
        batch_res = self.call("operation.get", {"operation_id": batch_op["operation_id"]})["result"]
        self.assertEqual(batch_res["output_subdir"], "saw-bathroom-v1")
        self.assertEqual(len(batch_res["files"]), 3)
        self.assertEqual(batch_res["script_sha256"], hashlib.sha256(b"BLENDER-v450-restored").hexdigest())

        # 3. scene.inspect_file
        inspected = self.call("scene.inspect_file", {"editing_session_id": sid, "asset_id": "exports/saw-bathroom-v1/SAW_bathroom_set_v1.blend"})
        self.assertTrue(inspected["ok"])

        # 4. project.export_assets write-permission check on target_project_id
        self.content.write_denied_projects.add(saw_project)
        with self.assertRaisesRegex(app.Error, "PERMISSION_DENIED"):
            self.call(
                "project.export_assets",
                {
                    "editing_session_id": sid,
                    "idempotency_key": "export-saw-denied",
                    "target_project_id": saw_project,
                    "files": [{"asset_id": "exports/saw-bathroom-v1/SAW_bathroom_set_v1.blend", "project_path": "blender/SAW_bathroom_set_v1.blend"}],
                },
            )
        self.content.write_denied_projects.remove(saw_project)

        self.content.lose_commit = True
        export_op = self.call(
            "project.export_assets",
            {
                "editing_session_id": sid,
                "idempotency_key": "export-saw-001",
                "target_project_id": saw_project,
                "batch_operation_id": batch_op["operation_id"],
                "provenance_path": "blender/provenance.json",
                "commit_message": "Archive Saw v1 set and previs",
                "files": [
                    {"asset_id": "exports/saw-bathroom-v1/SAW_bathroom_set_v1.blend", "project_path": "blender/SAW_bathroom_set_v1.blend", "role": "source"},
                    {"asset_id": "exports/saw-bathroom-v1/previs_C1_0001-0120.mp4", "project_path": "previs/previs_C1.mp4", "role": "output"},
                    {"asset_id": "exports/saw-bathroom-v1/set_v1.json", "project_path": "blender/set_v1.json", "role": "doc"},
                ],
            },
        )
        self.assertEqual(self.wait_save(export_op["operation_id"])["state"], "retryable")
        first_uploads = dict(self.content.uploads)
        first_commits = dict(self.content.commits)
        self.assertEqual((len(first_uploads), len(first_commits)), (4, 1))
        self.restart_application()
        self.call("operation.get", {"operation_id": export_op["operation_id"]})
        export_row = self.wait_save(export_op["operation_id"])
        self.assertEqual(self.content.uploads, first_uploads)
        self.assertEqual(self.content.commits, first_commits)
        self.assertEqual(export_row["state"], "completed", export_row)
        export_res = self.call("operation.get", {"operation_id": export_op["operation_id"]})["result"]
        self.assertEqual(export_res["target_project_id"], saw_project)
        self.assertEqual(export_res["revision_id"], self.content.projects[saw_project]["revision"])
        self.assertEqual(len(export_res["files"]), 4)
        for meta in export_res["files"]:
            self.assertEqual(meta["sha256"], self.content.initial_digests[meta["content_ref"]["version_id"]])
        prov = export_res["provenance"]
        self.assertEqual(prov["instance_alias"], "blenderA")
        self.assertEqual(prov["batch_operation_id"], batch_op["operation_id"])
        self.assertEqual(prov["source_project_id"], saw_project)
        self.assertEqual(prov["source_revision_id"], saw_rev)
        self.assertEqual(prov["script_path"], "blender/scripts/saw_set_v1.py")
        self.assertEqual(prov["script_sha256"], batch_res["script_sha256"])
        # Bound project on instance remains unchanged
        self.assertEqual(self.application.instance_view("blenderA", self.subject, self.org)["project_id"], self.project)


if __name__ == "__main__":
    unittest.main()
