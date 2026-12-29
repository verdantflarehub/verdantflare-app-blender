"""Durable instance management coordinator; no worker credentials are persisted."""
from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor
import importlib.util
from pathlib import Path
import re
import threading
import time
import uuid

_stopping_spec = importlib.util.spec_from_file_location('blender_stopping',Path(__file__).with_name('stopping.py'))
_stopping = importlib.util.module_from_spec(_stopping_spec)
_stopping_spec.loader.exec_module(_stopping)


class ManagementError(Exception):
    def __init__(self, code, status=503):
        self.code, self.status = code, status
        super().__init__(code)


LABEL = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z')
KEY = re.compile(r'[A-Za-z0-9_-]{8,128}\Z')
CODES = frozenset({
    'PERMISSION_DENIED', 'NOT_FOUND', 'CONTENT_SERVICE_UNAVAILABLE', 'PROJECT_RESPONSE_INVALID',
    'PROJECT_SOURCE_MISMATCH', 'ARTIFACT_RESPONSE_INVALID', 'ARTIFACT_CONTENT_INVALID',
    'RUNTIME_RESPONSE_INVALID', 'WORKSPACE_PREPARATION_UNAVAILABLE', 'WORKSPACE_PREPARATION_CONFLICT',
    'WORKSPACE_BINDING_CONFLICT', 'STORAGE_CAPACITY_UNAVAILABLE', 'WORKSPACE_IN_USE',
    'OPERATION_OUTCOME_UNKNOWN', 'OPERATION_CONFLICT', 'INSTANCE_BUSY', 'PROFILE_UNAVAILABLE',
    'MANAGEMENT_UNAVAILABLE', 'INSTANCE_CONFIGURATION_UNAVAILABLE',
    'COMPUTE_CAPACITY_UNAVAILABLE', 'COMPUTE_CAPACITY_UNKNOWN', 'WORKER_LOAD_UNVERIFIED', 'WORKER_EXITED',
    'WORKER_DRAIN_UNVERIFIED', 'REVISION_CONFLICT', 'PROJECT_EXTERNAL_DEPENDENCIES',
    'WORKER_BUSY', 'WORKER_ACTIVITY_UNKNOWN', 'DRAIN_BUSY', 'DRAIN_ALREADY_STOPPING',
    'DRAIN_CONTENT_CHANGED', 'DRAIN_STATE_UNKNOWN', 'DRAIN_PROCESS_CHANGED', 'CHECKPOINT_HASH_MISMATCH',
    'INSTANCE_EDIT_LEASE_HELD', 'SAVE_IN_PROGRESS',
})


def identity(value):
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value and uuid.UUID(value).int != 0
    except ValueError:
        return False


class Coordinator:
    def __init__(self, app, client, new_id, errors, enabled=False):
        self.app, self.client, self.new_id = app, client, new_id
        self.errors, self.enabled = errors + (ManagementError,), enabled
        self.stop_event = threading.Event()
        self.thread = None
        self.observe_enabled = os.getenv('BLENDER_OBSERVE_INSTANCES') == 'true'
        self.writeback = set(os.getenv('BLENDER_RECONCILE_IDS', '').split(',')) - {''}
        self.retry = {}
        self.stopping = _stopping.Stopping(self,ManagementError,identity,KEY)

    def stop_instance(self, subject, org, alias, request):
        return self.stopping.admit(subject,org,alias,request)

    def stop_error(self, command, version, code):
        self.app.directory.advance(command['id'],version,command['phase'],{'code':code if code in CODES else 'MANAGEMENT_UNAVAILABLE'})

    def destroy_instance(self, subject, org, alias, request):
        if (not isinstance(request,dict) or set(request) != {'expected_version','idempotency_key','confirm_name'}
                or type(request['expected_version']) is not int or request['expected_version'] < 1
                or not isinstance(request['idempotency_key'],str) or not KEY.fullmatch(request['idempotency_key'])
                or not isinstance(request['confirm_name'],str)):
            raise ManagementError('INVALID_ARGUMENT',400)
        options = self.options(subject,org)
        prior = self.app.directory.keyed_operation(org,subject,request['idempotency_key'])
        if prior:
            old_alias,item = self.authorize(prior)
            if prior['action'] != 'destroy' or old_alias != alias or json.loads(prior['input']).get('request') != request:
                raise ManagementError('IDEMPOTENCY_CONFLICT',409)
            self.app.content.open(subject,org,item['project_id'],require_write=True)
            return self.view(prior)
        item = self.app.instances().get(alias)
        if item is None:
            raise ManagementError('NOT_FOUND',404)
        with self.app.lock(item['id']):
            _,item = self.authorize({'instance':item['id'],'subject':subject,'org':org})
            self.app.content.open(subject,org,item['project_id'],require_write=True)
            if request['confirm_name'] != item.get('name',alias.replace('blender','Blender ',1)):
                raise ManagementError('INSTANCE_NAME_MISMATCH',409)
            record = item['_directory']
            starting = record['state'] == 'starting'
            if (record['source'] != 'dynamic' or record['state'] not in {'stopped','starting'}
                    or (record['operation_id'] and not starting) or record['version'] != request['expected_version']):
                raise ManagementError('INSTANCE_STATE_CONFLICT',409)
            workspace = item.get('runtime_binding')
            if not isinstance(workspace,dict) or workspace.get('station_id') != options['station_id'] or workspace.get('retained') is not False:
                raise ManagementError('WORKSPACE_BINDING_CONFLICT',409)
            previous = (self.app.directory.last_command(item['id'],'start') if starting else
                        self.app.directory.last_command(item['id'],'stop') or self.app.directory.last_command(item['id'],'create'))
            orphan_candidate = (starting and previous and previous['id'] == record['operation_id']
                                and previous['state'] == 'running' and time.time() - previous['created'] >= 600)
            if not starting and self.observe_enabled and item['id'] in self.writeback:
                self.check_workspace(item, subject)
            if not orphan_candidate and (starting or not previous or previous['state'] != 'completed' or previous['phase'] != 'stopped'):
                raise ManagementError('OPERATION_CONFLICT',409)
            payload = {'request':request,'station_id':options['station_id'],'workspace':workspace,'previous_operation_id':record['evidence'].get('stop_operation_id', previous['id'])}
            if orphan_candidate:
                # Runtime must atomically fence the original start and verify no Pod.
                # This only admits a reconciliation command, not a completed stop.
                payload['reconcile_start'] = True
            return self.view(self.app.directory.begin_command(item['id'],org,subject,request['idempotency_key'],'destroy',request['expected_version'],payload))

    def advance_destroy(self, command):
        _,item = self.authorize(command)
        version = item['_directory']['version']
        try:
            subject,org = command['subject'],command['org']
            options = self.options(subject,org)
            payload = json.loads(command['input'])
            if options['station_id'] != payload['station_id'] or item.get('runtime_binding') != payload['workspace']:
                raise ManagementError('WORKSPACE_BINDING_CONFLICT',409)
            self.app.content.open(subject,org,item['project_id'],require_write=True)
            request = {'operation_id':command['id'],'previous_operation_id':payload['previous_operation_id'],
                       'station_id':payload['station_id'],'organization_id':org,'user_id':subject,'project_id':item['project_id'],'instance_id':item['id']}
            result = self.app.content.request(subject,org,'POST','/runtime/instances/destroy',request)
            final = result.get('status') == 'succeeded'
            if (result.get('operation_id') != command['id'] or result.get('instance_id') != item['id']
                    or result.get('status') not in {'running','succeeded'} or result.get('phase') not in {'accepted','revoking','deleted'}
                    or final != (result['phase'] == 'deleted') or result.get('workspace') != dict(payload['workspace'],retained=final)):
                raise ManagementError('RUNTIME_RESPONSE_INVALID',502)
            _,current = self.authorize(command)
            if current['_directory']['version'] != version:
                raise ManagementError('OPERATION_CONFLICT',409)
            self.app.content.open(subject,org,item['project_id'],require_write=True)
            retained = dict(result['workspace'],workspace_id=item['id']) if final else None
            self.app.directory.advance(command['id'],version,result['phase'],{},'deleted' if final else None,
                retained=retained,binding={'runtime_binding':result['workspace']} if final else None)
        except self.errors as exc:
            code = getattr(exc,'code','MANAGEMENT_UNAVAILABLE')
            self.app.directory.advance(command['id'],version,command['phase'],{'code':code if code in CODES else 'MANAGEMENT_UNAVAILABLE'})

    def options(self, subject, org):
        if not self.enabled:
            raise ManagementError('MANAGEMENT_UNAVAILABLE')
        value = self.app.content.request(subject, org, 'POST', '/runtime/options', {})
        if (not identity(value.get('station_id')) or value.get('user_id') != subject
                or value.get('organization_id') != org or value.get('can_manage') is not True
                or not isinstance(value.get('profiles'), list)):
            raise ManagementError('RUNTIME_RESPONSE_INVALID', 502)
        profiles, seen = [], set()
        for profile in value['profiles']:
            if (not isinstance(profile, dict) or not isinstance(profile.get('profile_id'), str)
                    or not LABEL.fullmatch(profile['profile_id']) or profile['profile_id'] in seen
                    or type(profile.get('storage_reserved_bytes')) is not int or profile['storage_reserved_bytes'] < 1
                    or type(profile.get('max_file_bytes')) is not int
                    or not 0 < profile['max_file_bytes'] <= profile['storage_reserved_bytes']):
                raise ManagementError('RUNTIME_RESPONSE_INVALID', 502)
            seen.add(profile['profile_id'])
            profiles.append({k: profile[k] for k in ('profile_id', 'storage_reserved_bytes', 'max_file_bytes')})
        return {'station_id': value['station_id'], 'user_id': subject, 'organization_id': org, 'can_manage': True, 'profiles': profiles}

    def create(self, subject, org, request, *, adoption=None):
        # Only the offline operator entrypoint supplies adoption. HTTP retains its
        # exact request whitelist and cannot select or replace an existing identity.
        if adoption is not None:
            fields = {'instance_id','alias','expected_version','config_sha256','old_pvc_uid','old_pv_uid','old_workload_uid','manifest_sha256'}
            if (not isinstance(adoption,dict) or set(adoption)!=fields
                    or not all(identity(adoption[k]) for k in ('instance_id','old_pvc_uid','old_pv_uid','old_workload_uid'))
                    or not isinstance(adoption['alias'],str) or not re.fullmatch(r'blender[A-Za-z0-9_-]{1,57}',adoption['alias'])
                    or type(adoption['expected_version']) is not int or adoption['expected_version']<1
                    or not all(isinstance(adoption[k],str) and re.fullmatch(r'[a-f0-9]{64}',adoption[k]) for k in ('config_sha256','manifest_sha256'))):
                raise ManagementError('INVALID_ARGUMENT',400)
        if (not isinstance(request, dict) or set(request) != {'name', 'project_id', 'source_revision_id', 'profile_id', 'idempotency_key'}
                or not isinstance(request['name'], str) or not 1 <= len(request['name'].strip()) <= 40
                or any(ord(c) < 32 or ord(c) == 127 for c in request['name'])
                or not identity(request['project_id']) or not identity(request['source_revision_id'])
                or not isinstance(request['profile_id'], str) or not LABEL.fullmatch(request['profile_id'])
                or not isinstance(request['idempotency_key'], str) or not KEY.fullmatch(request['idempotency_key'])):
            raise ManagementError('INVALID_ARGUMENT', 400)
        request = dict(request, name=request['name'].strip())
        options = self.options(subject, org)  # Current manager check before directory admission.
        project = self.app.content.open(subject, org, request['project_id'], revision=request['source_revision_id'], require_write=True)
        prior = self.app.directory.keyed_operation(org, subject, request['idempotency_key'])
        if prior:
            if (prior['action'] != 'create' or json.loads(prior['input']).get('request') != request
                    or json.loads(prior['input']).get('adoption') != adoption):
                raise ManagementError('IDEMPOTENCY_CONFLICT', 409)
            self.authorize(prior)
            return self.view(prior)
        profiles = [p for p in options['profiles'] if p['profile_id'] == request['profile_id']]
        if not profiles:
            raise ManagementError('PROFILE_UNAVAILABLE', 409)
        profile = profiles[0]
        files = project.get('manifest', {}).get('files')
        if not isinstance(files, list) or any(not isinstance(f, dict) for f in files):
            raise ManagementError('PROJECT_RESPONSE_INVALID', 502)
        sources = [f for f in files if f.get('path') == 'blender/main.blend']
        if len(sources) > 1:
            raise ManagementError('PROJECT_SOURCE_MISMATCH', 409)
        source = sources[0] if sources else None
        info = self.app.content.describe(subject, org, request['project_id'], request['source_revision_id'], source) if source else {'sha256': '', 'size': 0}
        if info['size'] > profile['max_file_bytes']:
            raise ManagementError('CONTENT_TOO_LARGE', 413)
        payload = {'request': request, 'station_id': options['station_id'], 'file': source,
                   'source_sha256': info['sha256'], 'source_size': info['size'], 'storage_reserved_bytes': profile['storage_reserved_bytes']}
        if adoption is not None:
            payload['adoption'] = adoption
            command = self.app.directory.begin_adoption(org,subject,request['idempotency_key'],payload,adoption)
            return self.view(command)
        instance = self.new_id()
        config = {'id': instance, 'organization_id': org, 'project_id': request['project_id'], 'name': request['name'],
                  'grants': {subject: 'edit'}, 'managers': [subject], 'profile_id': request['profile_id']}
        command = self.app.directory.begin_create(org, subject, request['idempotency_key'], payload, 'blender' + instance.replace('-', ''), config)
        return self.view(command)

    def projects(self, subject, org, request):
        if not isinstance(request, dict) or set(request) - {'cursor'} or ('cursor' in request and not identity(request['cursor'])):
            raise ManagementError('INVALID_ARGUMENT', 400)
        self.options(subject, org)
        result = self.app.content.request(subject, org, 'POST', '/project/list', dict(request, require_write=True, limit=50))
        if not isinstance(result.get('items'), list) or len(result['items']) > 50 or (result.get('next_cursor') != '' and not identity(result.get('next_cursor'))):
            raise ManagementError('PROJECT_RESPONSE_INVALID', 502)
        items = []
        for item in result['items']:
            if (not isinstance(item, dict) or not identity(item.get('project_id')) or not identity(item.get('head_revision_id'))
                    or not isinstance(item.get('name'), str) or not item['name'].strip()):
                raise ManagementError('PROJECT_RESPONSE_INVALID', 502)
            items.append({k:item[k] for k in ('project_id', 'head_revision_id', 'name')})
        return {'items':items, 'next_cursor':result['next_cursor']}

    def start_instance(self, subject, org, alias, request):
        if (not isinstance(request, dict) or set(request) != {'expected_version', 'idempotency_key'}
                or type(request['expected_version']) is not int or request['expected_version'] < 1
                or not isinstance(request['idempotency_key'], str) or not KEY.fullmatch(request['idempotency_key'])):
            raise ManagementError('INVALID_ARGUMENT', 400)
        options = self.options(subject, org)
        item = self.app.instances().get(alias)
        if item is None:
            raise ManagementError('NOT_FOUND', 404)
        with self.app.lock(item['id']):
            _, item = self.authorize({'instance': item['id'], 'subject': subject, 'org': org})
            self.app.content.open(subject, org, item['project_id'], require_write=True)
            prior = self.app.directory.keyed_operation(org, subject, request['idempotency_key'])
            if prior:
                if prior['action'] != 'start' or prior['instance'] != item['id'] or json.loads(prior['input']).get('request') != request:
                    raise ManagementError('IDEMPOTENCY_CONFLICT', 409)
                return self.view(prior)
            created = self.app.directory.last_command(item['id'], 'create')
            if item['_directory']['source'] != 'dynamic' or not created or created['state'] != 'completed' or created['phase'] != 'stopped':
                raise ManagementError('WORKSPACE_BINDING_CONFLICT', 409)
            if not isinstance(item.get('runtime_binding'), dict):
                raise ManagementError('WORKSPACE_BINDING_CONFLICT', 409)
            original = json.loads(created['input'])
            if options['station_id'] != original['station_id']:
                raise ManagementError('WORKSPACE_BINDING_CONFLICT', 409)
            source = {'source_revision_id': original['request']['source_revision_id'], 'sha256': original['source_sha256'],
                      'size': original['source_size'], 'empty': original['file'] is None}
            recovering = item['_directory']['state'] == 'running'
            if not recovering and self.observe_enabled and item['id'] in self.writeback:
                self.check_workspace(item, subject)
            stopped = self.app.directory.last_command(item['id'], 'stop')
            if recovering and item['id'] in self.writeback and self.observe_enabled:
                raise ManagementError('INSTANCE_BUSY', 409)
            if recovering:
                execution = item.get('execution_binding', {})
                previous = self.app.directory.last_command(item['id'], 'start')
                if (not previous or previous['state'] != 'completed' or previous['phase'] != 'running'
                        or previous['id'] != execution.get('start_operation_id')
                        or not isinstance(execution.get('proof', {}).get('startup'), dict)):
                    raise ManagementError('WORKSPACE_BINDING_CONFLICT', 409)
                with self.app.store.transaction() as db:
                    held = db.execute("SELECT 1 FROM sessions WHERE instance=? AND expires>? AND mode IN ('edit','gui')",
                                      (item['id'], time.time())).fetchone()
                    saving = db.execute("SELECT 1 FROM operations o JOIN saves s ON s.operation=o.id WHERE o.instance=? AND o.state IN ('running','unknown','retryable')",
                                        (item['id'],)).fetchone()
                if held or saving:
                    raise ManagementError('INSTANCE_BUSY', 409)
                try:
                    self.app.worker(self.app.authorize(alias, subject, org), path='/internal/status')
                except self.errors as exc:
                    if getattr(exc, 'code', '') not in {'WORKSPACE_BINDING_CONFLICT', 'WORKER_EXITED'}:
                        raise
                else:
                    raise ManagementError('INSTANCE_BUSY', 409)
                previous_input = json.loads(previous['input'])
                source = previous_input.get('source')
                if execution.get('source_recovery'):
                    source = execution['source_recovery'].get('source')
                if (previous_input.get('workspace') != item['runtime_binding']
                        or not isinstance(source, dict)
                        or set(source) != {'source_revision_id','sha256','size','empty'}
                        or any(execution['proof']['startup'].get(k) != v for k, v in source.items())):
                    raise ManagementError('WORKSPACE_BINDING_CONFLICT', 409)
            elif item['_directory']['evidence'].get('interrupted'):
                source = item['_directory']['evidence']['source']
            elif stopped:
                if stopped['state'] != 'completed' or stopped['phase'] != 'stopped':
                    raise ManagementError('OPERATION_CONFLICT', 409)
                source = json.loads(stopped['result']).get('evidence', {}).get('source')
                if not isinstance(source, dict) or set(source) != {'source_revision_id','sha256','size','empty'}:
                    raise ManagementError('WORKSPACE_BINDING_CONFLICT', 409)
            payload = {'request': request, 'station_id': original['station_id'], 'create_operation_id': created['id'],
                       'profile_id': original['request']['profile_id'], 'source': source, 'workspace': item.get('runtime_binding')}
            if recovering:
                payload['recover_execution'] = True
            command = self.app.directory.begin_command(item['id'], org, subject, request['idempotency_key'], 'start', request['expected_version'], payload)
            return self.view(command)

    def source(self, subject, org, request):
        if not isinstance(request, dict) or set(request) != {'project_id','source_revision_id'} or not all(identity(v) for v in request.values()):
            raise ManagementError('INVALID_ARGUMENT', 400)
        self.options(subject, org)
        project = self.app.content.open(subject, org, request['project_id'], revision=request['source_revision_id'], require_write=True)
        files = project.get('manifest', {}).get('files')
        if not isinstance(files, list) or any(not isinstance(f, dict) for f in files):
            raise ManagementError('PROJECT_RESPONSE_INVALID', 502)
        sources = [f for f in files if f.get('path') == 'blender/main.blend']
        if len(sources) > 1:
            raise ManagementError('PROJECT_SOURCE_MISMATCH', 409)
        info = self.app.content.describe(subject, org, request['project_id'], request['source_revision_id'], sources[0]) if sources else {'size':0, 'sha256':None}
        return dict(request, kind='restore' if sources else 'empty', size=info['size'], sha256=info['sha256'])

    def new_project(self, subject, org, request):
        if (not isinstance(request, dict) or set(request) != {'name','commit_id'} or not isinstance(request['name'], str)
                or not 1 <= len(request['name'].strip()) <= 256 or any(ord(c) < 32 for c in request['name'])
                or not identity(request['commit_id']) or uuid.UUID(request['commit_id']).version != 7):
            raise ManagementError('INVALID_ARGUMENT', 400)
        self.options(subject, org)
        result = self.app.content.request(subject, org, 'POST', '/project/create',
            {'name':request['name'].strip(), 'commit_id':request['commit_id'], 'category':'blender', 'entry_path':'README.md',
             'entry_text':'# Blender 项目\n\nBlender 工程保存于 blender/main.blend。\n'})
        if not identity(result.get('project_id')) or not identity(result.get('revision_id')):
            raise ManagementError('PROJECT_RESPONSE_INVALID', 502)
        return self.source(subject, org, {'project_id':result['project_id'],'source_revision_id':result['revision_id']})

    def authorize(self, command):
        entries = self.app.instances()
        if command.get('action') == 'destroy' and command.get('state') == 'completed':
            tombstone = self.app.directory.tombstone(command['instance'])
            if tombstone:
                entries[tombstone[0]] = tombstone[1]
        for alias, item in entries.items():
            if item['id'] == command['instance']:
                if (item['organization_id'] != command['org'] or command['subject'] not in item.get('managers', [])
                        or item['grants'].get(command['subject']) != 'edit'):
                    raise ManagementError('PERMISSION_DENIED', 403)
                return alias, item
        raise ManagementError('NOT_FOUND', 404)

    def operation(self, subject, org, operation):
        if not self.enabled:
            raise ManagementError('MANAGEMENT_UNAVAILABLE')
        if not identity(operation):
            raise ManagementError('NOT_FOUND', 404)
        command = self.app.directory.operation(operation, org, subject)
        self.options(subject, org)
        _, item = self.authorize(command)
        self.app.content.open(subject, org, item['project_id'], require_write=True)
        return self.view(command)

    def view(self, command):
        alias, item = self.authorize(command)
        evidence = json.loads(command['result']).get('evidence', {})
        return {'operation_id': command['id'], 'instance_id': command['instance'], 'alias': alias,
                'action': command['action'], 'state': command['state'], 'phase': command['phase'],
                'instance_state': item['_directory']['state'], 'version': item['_directory']['version'],
                'code': evidence.get('code') if evidence.get('code') in CODES else None}

    def workspace(self, result, request, payload, previous=None):
        binding = result.get('workspace')
        if binding is None and result['phase'] == 'accepted' and previous is None:
            return None
        expected = {k: request[k] for k in ('instance_id', 'station_id', 'organization_id', 'project_id', 'profile_id')}
        expected.update(create_operation_id=request['operation_id'], retained=False, reserved_bytes=payload['storage_reserved_bytes'])
        if (not isinstance(binding, dict) or any(type(binding.get(k)) is not type(v) or binding[k] != v for k, v in expected.items())
                or any(not isinstance(binding.get(k), str) or not binding[k] or len(binding[k]) > 253 for k in
                       ('namespace', 'pool', 'pvc_name', 'pvc_uid', 'pv_name', 'pv_uid', 'node_name'))):
            raise ManagementError('WORKSPACE_BINDING_CONFLICT', 409)
        if previous is not None and previous != binding:
            raise ManagementError('WORKSPACE_BINDING_CONFLICT', 409)
        return binding

    def advance(self, operation, org, subject):
        if not self.enabled:
            return
        command = self.app.directory.operation(operation, org, subject)
        with self.app.lock(command['instance']):
            command = self.app.directory.operation(operation, org, subject)
            if command['state'] != 'running':
                return
            if command['action'] == 'start':
                return self.advance_start(command)
            if command['action'] == 'stop':
                return self.stopping.advance(command)
            if command['action'] == 'destroy':
                return self.advance_destroy(command)
            if command['action'] != 'create':
                return
            # Reload and authorize each time; no cached session or prior approval.
            item = next((item for item in self.app.instances().values() if item['id'] == command['instance']), None)
            if item is None:
                raise ManagementError('NOT_FOUND', 404)
            version = item['_directory']['version']
            try:
                self.authorize(command)
                payload = json.loads(command['input'])
                fixed = payload['request']
                options = self.options(subject, org)
                if options['station_id'] != payload['station_id']:
                    raise ManagementError('WORKSPACE_BINDING_CONFLICT', 409)
                request = {k: fixed[k] for k in ('project_id', 'source_revision_id', 'profile_id')}
                request.update(operation_id=operation, instance_id=command['instance'], station_id=payload['station_id'],
                               organization_id=org, user_id=subject, source_sha256=payload['source_sha256'],
                               source_size=payload['source_size'], empty_source=payload['file'] is None)
                result = self.client.advance(subject, org, request, payload['file'], self.app.directory.upload_receipt(operation),
                                             lambda receipt: self.app.directory.upload_receipt(operation, receipt),
                                             validate_progress=lambda result: self.workspace(result, request, payload, item.get('runtime_binding')))
                binding = self.workspace(result, request, payload, item.get('runtime_binding'))
                if result['status'] == 'failed' or (result['phase'] == 'stopped') != (result['status'] == 'succeeded'):
                    raise ManagementError('RUNTIME_RESPONSE_INVALID', 502)
                _, current = self.authorize(command)
                if current['_directory']['version'] != version:
                    raise ManagementError('OPERATION_CONFLICT', 409)
                evidence = {'code': result.get('code') if result.get('code') in CODES else None}
                copy = None
                final = None
                if result['status'] == 'succeeded':
                    # Preparation may have taken time; recheck before publishing the usable baseline.
                    self.app.content.open(subject, org, fixed['project_id'], revision=fixed['source_revision_id'], require_write=True)
                    final = 'stopped'
                    copy = {'project': fixed['project_id'], 'revision': fixed['source_revision_id'],
                            'file_id': payload['file']['file_id'] if payload['file'] else ''}
                self.app.directory.advance(operation, version, result['phase'], evidence, final,
                                           binding={'runtime_binding': binding} if binding else None, working_copy=copy)
            except self.errors as exc:
                # Unknown outcomes remain pending. Only bounded codes may reach storage/UI.
                code = getattr(exc, 'code', '')
                code = code if code in CODES else 'MANAGEMENT_UNAVAILABLE'
                self.app.directory.advance(operation, version, command['phase'], {'code': code})

    def advance_start(self, command):
        # Called under the same per-instance lock used by edit and save admission.
        _, item = self.authorize(command)
        version = item['_directory']['version']
        try:
            subject, org = command['subject'], command['org']
            options = self.options(subject, org)
            payload = json.loads(command['input'])
            if options['station_id'] != payload['station_id'] or item.get('runtime_binding') != payload['workspace']:
                raise ManagementError('WORKSPACE_BINDING_CONFLICT', 409)
            self.app.content.open(subject, org, item['project_id'], require_write=True)
            request = dict(payload['source'], operation_id=command['id'], create_operation_id=payload['create_operation_id'],
                           station_id=payload['station_id'], organization_id=org, user_id=subject,
                           project_id=item['project_id'], instance_id=item['id'], profile_id=payload['profile_id'])
            result = self.app.content.request(subject, org, 'POST', '/runtime/instances/start', request)
            if (not isinstance(result, dict) or result.get('operation_id') != command['id']
                    or result.get('instance_id') != item['id']):
                raise ManagementError('RUNTIME_RESPONSE_INVALID', 502)
            failed = result.get('status') == 'failed'
            if failed:
                if (set(result) != {'operation_id','instance_id','workspace','worker','status','phase','error_code'}
                        or result.get('phase') != 'failed' or result.get('error_code') != 'WORKER_EXITED'
                        or not isinstance(result.get('worker'), dict) or result['worker'].get('pod_ready') is not False):
                    raise ManagementError('RUNTIME_RESPONSE_INVALID', 502)
            elif ('error_code' in result or result.get('status') not in ('running','succeeded')
                    or result.get('phase') not in ('accepted','launching','loading','recovering','running')
                    or (result['status'] == 'succeeded') != (result['phase'] == 'running')):
                raise ManagementError('RUNTIME_RESPONSE_INVALID', 502)
            if not isinstance(payload['workspace'], dict) or result.get('workspace') != payload['workspace']:
                raise ManagementError('WORKSPACE_BINDING_CONFLICT', 409)
            binding = self.start_binding(request, result, item.get('execution_binding'), payload.get('recover_execution') is True)
            if failed:
                self.verify_first_exit(command, item, payload)
                if self.options(subject, org)['station_id'] != payload['station_id']:
                    raise ManagementError('WORKSPACE_BINDING_CONFLICT', 409)
                self.app.content.open(subject, org, item['project_id'], require_write=True)
            _, current = self.authorize(command)
            if current['_directory']['version'] != version:
                raise ManagementError('OPERATION_CONFLICT', 409)
            if failed:
                self.app.directory.advance(command['id'], version, 'failed', {'code':'WORKER_EXITED'},
                                           'failed', binding=binding)
                return
            if result['status'] == 'succeeded':
                self.app.content.open(subject, org, item['project_id'], require_write=True)
            self.app.directory.advance(command['id'], version, result['phase'], {},
                'running' if result['status'] == 'succeeded' else None, binding=binding)
        except self.errors as exc:
            code = getattr(exc, 'code', '')
            self.app.directory.advance(command['id'], version, command['phase'], {'code': code if code in CODES else 'MANAGEMENT_UNAVAILABLE'})

    def verify_first_exit(self, command, item, payload):
        previous = item.get('execution_binding')
        if (not self.observe_enabled or self.writeback != {item['id']}
                or command['action'] != 'start' or command['state'] != 'running'
                or item['_directory']['state'] != 'starting' or 'recover_execution' in payload
                or previous and (previous.get('start_operation_id') != command['id']
                                 or 'proof' in previous or 'source_recovery' in previous)):
            raise ManagementError('WORKSPACE_BINDING_CONFLICT', 409)
        with self.app.store.transaction() as db:
            other = db.execute("SELECT 1 FROM instance_commands WHERE instance=? AND action!='create' AND id!=?",
                               (item['id'], command['id'])).fetchone()
        created = self.app.directory.last_command(item['id'], 'create')
        if (other or not created or created['state'] != 'completed'
                or created['id'] != payload['create_operation_id']):
            raise ManagementError('WORKSPACE_BINDING_CONFLICT', 409)
        original = json.loads(created['input'])
        source = {'source_revision_id': original['request']['source_revision_id'],
                  'sha256': original['source_sha256'], 'size': original['source_size'], 'empty': original['file'] is None}
        if (payload['source'] != source or original['station_id'] != payload['station_id']
                or original['request']['profile_id'] != payload['profile_id']):
            raise ManagementError('WORKSPACE_BINDING_CONFLICT', 409)

    def start_binding(self, request, result, previous, allow_source_recovery=False):
        worker, proof = result.get('worker'), result.get('proof')
        namespace = result['workspace']['namespace']
        name = 'blender-run-' + request['operation_id'].replace('-', '')
        base = 'http://' + name + '.' + namespace + '.svc.cluster.local:'
        expected = {'pod_name':name, 'namespace':namespace, 'control_endpoint':base+'48084', 'file_endpoint':base+'48085', 'gui_endpoint':base+'48083'}
        recovery = result.get('source_recovery')
        effective = request
        if recovery is not None:
            if not allow_source_recovery or not isinstance(recovery, dict) or set(recovery) - {'previous_worker', 'source'} or 'previous_worker' not in recovery:
                raise ManagementError('RUNTIME_RESPONSE_INVALID', 502)
            old = recovery['previous_worker']
            if (not isinstance(old, dict) or any(old.get(k) != v for k, v in expected.items())
                    or not all(identity(old.get(k)) for k in ('pod_uid','service_uid')) or type(old.get('pod_ready')) is not bool):
                raise ManagementError('WORKSPACE_BINDING_CONFLICT', 409)
            if previous and previous.get('start_operation_id') == request['operation_id']:
                if previous.get('source_recovery') is not None:
                    if previous['source_recovery'] != recovery:
                        raise ManagementError('WORKSPACE_BINDING_CONFLICT', 409)
                elif any(previous.get('worker',{}).get(k) != old[k] for k in ('pod_uid','service_uid')):
                    raise ManagementError('WORKSPACE_BINDING_CONFLICT', 409)
            source = recovery.get('source')
            if source is not None:
                if (not isinstance(source, dict) or set(source) != {'source_revision_id','sha256','size','empty'}
                        or source['source_revision_id'] != request['source_revision_id'] or source['empty'] is not False
                        or type(source['size']) is not int or source['size'] <= 0
                        or not isinstance(source['sha256'],str) or not re.fullmatch(r'[0-9a-f]{64}',source['sha256'])
                        or all(source[k] == request[k] for k in source)):
                    raise ManagementError('RUNTIME_RESPONSE_INVALID', 502)
                effective = {**request, **source}
            elif worker is not None or result['phase'] != 'recovering':
                raise ManagementError('RUNTIME_RESPONSE_INVALID', 502)
        elif previous and previous.get('start_operation_id') == request['operation_id'] and previous.get('source_recovery'):
            raise ManagementError('WORKSPACE_BINDING_CONFLICT', 409)
        if worker is None:
            if proof is not None or (result['phase'] != 'accepted' and not (result['phase'] == 'recovering' and recovery is not None)):
                raise ManagementError('RUNTIME_RESPONSE_INVALID', 502)
            if result['phase'] == 'accepted' and previous and previous.get('start_operation_id') == request['operation_id']:
                raise ManagementError('RUNTIME_RESPONSE_INVALID', 502)
            return None
        if (not isinstance(worker, dict) or any(worker.get(k) != v for k,v in expected.items())
                or not all(identity(worker.get(k)) for k in ('pod_uid','service_uid')) or type(worker.get('pod_ready')) is not bool):
            raise ManagementError('WORKSPACE_BINDING_CONFLICT', 409)
        observed = {**expected, 'pod_uid':worker['pod_uid'], 'service_uid':worker['service_uid'], 'pod_ready':worker['pod_ready']}
        if previous and previous.get('start_operation_id') == request['operation_id']:
            if (recovery is None or previous.get('source_recovery') is not None) and any(previous.get('worker',{}).get(k) != observed[k] for k in ('pod_uid','service_uid')):
                raise ManagementError('WORKSPACE_BINDING_CONFLICT', 409)
        execution = {'start_operation_id':request['operation_id'], 'worker':observed}
        if recovery is not None:
            if observed['pod_uid'] == recovery['previous_worker']['pod_uid'] or observed['service_uid'] == recovery['previous_worker']['service_uid']:
                raise ManagementError('WORKSPACE_BINDING_CONFLICT', 409)
            execution['source_recovery'] = recovery
        if result['status'] == 'succeeded':
            startup = {k:effective[k] for k in ('source_revision_id','sha256','size','empty','create_operation_id','instance_id','project_id')}
            startup.update(start_operation_id=request['operation_id'], pod_uid=observed['pod_uid'])
            if (not observed['pod_ready'] or not isinstance(proof, dict) or not isinstance(proof.get('startup'), dict)
                    or set(proof['startup']) != set(startup) or any(type(proof['startup'][k]) is not type(v) or proof['startup'][k] != v for k,v in startup.items())
                    or not isinstance(proof.get('generation'), str) or not re.fullmatch(r'[0-9a-f]{32}', proof['generation'])
                    or not isinstance(proof.get('gpu_uuid'), str) or not re.fullmatch(r'GPU-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}', proof['gpu_uuid'])):
                raise ManagementError('RUNTIME_RESPONSE_INVALID', 502)
            execution['proof'] = {'startup':startup, 'generation':proof['generation'], 'gpu_uuid':proof['gpu_uuid']}
        elif proof is not None:
            raise ManagementError('RUNTIME_RESPONSE_INVALID', 502)
        binding = {'execution_binding':execution}
        if result['status'] == 'succeeded':
            binding.update(endpoint=observed['control_endpoint'], file_endpoint=observed['file_endpoint'], gui_endpoint=observed['gui_endpoint'])
        return binding

    def observation(self, item):
        record = item['_directory']
        if not self.observe_enabled or record['source'] != 'dynamic':
            return None
        with self.app.store.transaction() as db:
            row = db.execute('SELECT * FROM instance_observations WHERE instance=? AND version=?',
                             (item['id'], record['version'])).fetchone()
        return dict(row) if row else None

    def check_workspace(self, item, subject):
        """A stopped volume must still belong to the exact create/stop receipt."""
        volume = item['runtime_binding']
        record = item['_directory']
        last = self.app.directory.last_command(item['id'], 'stop')
        operation = record['evidence'].get('stop_operation_id') or (
            last['id'] if last else volume['create_operation_id'])
        req = dict(instance_id=item['id'], organization_id=item['organization_id'],
                   user_id=subject, station_id=volume['station_id'], project_id=item['project_id'],
                   start_operation_id=operation, kind='workspace')
        result = self.app.content.request(subject, item['organization_id'], 'POST',
                                          '/runtime/instances/reconcile', req)
        if (not isinstance(result, dict) or result.get('phase') != 'bound'
                or result.get('start_operation_id') != operation
                or any(result.get(k) != volume[k] for k in ('instance_id','pvc_uid','pv_uid','node_name'))):
            raise ManagementError('WORKSPACE_BINDING_CONFLICT', 409)

    def reconcile_one(self, item):
        instance = item['id']
        record = item['_directory']
        if (record['source'] != 'dynamic' or record['operation_id']
                or not isinstance(item.get('runtime_binding'), dict)):
            return
        if record['state'] == 'stopped':
            created = self.app.directory.last_command(instance, 'create')
            if not created:
                return
            self.authorize(created)
            self.check_workspace(item, created['subject'])
            self.record_check(item, 'bound')
            return
        if record['state'] != 'running':
            return
        command = self.app.directory.last_command(instance, 'start')
        binding = item.get('execution_binding')
        if not isinstance(binding, dict):
            return
        if not command or command['state'] != 'completed' or command['id'] != binding['start_operation_id']:
            return
        subject, org = command['subject'], command['org']
        _, current = self.authorize(command)
        if current['_directory']['version'] != record['version']:
            return
        volume, worker = item['runtime_binding'], binding['worker']
        request = dict(instance_id=instance, start_operation_id=command['id'], station_id=volume['station_id'],
                       user_id=subject, organization_id=org, project_id=item['project_id'])
        expected = {k: volume[k] for k in ('pvc_uid','pv_uid','node_name')}
        expected.update(instance_id=instance, start_operation_id=command['id'],
                        pod_uid=worker['pod_uid'], service_uid=worker['service_uid'])
        source = {k: binding['proof']['startup'][k] for k in ('source_revision_id','sha256','size','empty')}

        def probe(kind):
            result = self.app.content.request(subject, org, 'POST', '/runtime/instances/reconcile',
                                              dict(request, kind=kind))
            if (not isinstance(result, dict) or any(result.get(k) != v for k,v in expected.items())
                    or result.get('source') != source
                    or result.get('phase') not in ('checking','present','exited','removing','released')):
                raise ManagementError('RUNTIME_RESPONSE_INVALID', 502)
            if result['phase'] == 'released':
                if not identity(result.get('stop_operation_id')):
                    raise ManagementError('RUNTIME_RESPONSE_INVALID', 502)
                receipt.update(stop_operation_id=result['stop_operation_id'])
            return result['phase']

        receipt = {}
        phase = probe('observe')
        with self.app.lock(instance):
            _, current = self.authorize(command)
            if current['_directory']['version'] != record['version']:
                return
            apply = instance in self.writeback and phase in ('exited', 'released')
            if apply:
                with self.app.store.transaction() as db:
                    busy = db.execute("SELECT 1 FROM sessions WHERE instance=? AND expires>? AND mode IN ('edit','gui')",
                                      (instance,time.time())).fetchone()
                    saving = db.execute("SELECT 1 FROM operations o JOIN saves s ON s.operation=o.id WHERE o.instance=? AND o.state IN ('running','unknown','retryable')", (instance,)).fetchone()
                if busy or saving:
                    apply = False
                else:
                    self.app.content.open(subject, org, item['project_id'], require_write=True)
                    if phase == 'exited':
                        phase = probe('settle')
            final = apply and phase == 'released'
            with self.app.store.transaction() as db:
                now = time.time()
                version = record['version']
                if final:
                    evidence = json.dumps(dict(interrupted=True, source=source, start_operation_id=command['id'], **receipt))
                    changed = db.execute("UPDATE instance_directory SET state='stopped',version=version+1,evidence=?,updated=? WHERE id=? AND version=? AND state='running' AND operation IS NULL AND enabled=1",
                                         (evidence,now,instance,version))
                    if changed.rowcount != 1:
                        return
                    version += 1
                    db.execute('DELETE FROM sessions WHERE instance=?', (instance,))
                    db.execute("INSERT INTO instance_events(instance,operation,phase,state,details,created) VALUES (?,?,'interrupted','stopped',?,?)",
                               (instance,command['id'],evidence,now))
                db.execute('INSERT OR REPLACE INTO instance_observations VALUES (?,?,?,?,?,?)',
                           (instance, version, command['id'], 'stopped' if final else 'running', phase, now))

    def record_check(self, item, phase):
        record = item['_directory']
        start = (item.get('execution_binding') or {}).get('start_operation_id', '')
        with self.app.store.transaction() as db:
            db.execute("INSERT OR REPLACE INTO instance_observations SELECT id, version, ?, state, ?, ? "
                       "FROM instance_directory WHERE id=? AND version=? AND operation IS NULL",
                       (start,phase,time.time(),item['id'],record['version']))

    def scan_once(self):
        if not self.enabled or not self.observe_enabled:
            return

        def check(item):
            if self.stop_event.is_set():
                return
            instance = item['id']
            due, delay = self.retry.get(instance, (0, 0))
            if time.monotonic() < due:
                return
            try:
                self.reconcile_one(item)
                self.retry.pop(instance, None)
            except self.errors as exc:
                phase = 'conflict' if getattr(exc, 'code', '') == 'WORKSPACE_BINDING_CONFLICT' else 'unavailable'
                self.record_check(item, phase)
                delay = min(60, delay * 2 or 15)
                self.retry[instance] = (time.monotonic() + delay, delay)

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(check, self.app.instances().values()))

    def recover_once(self):
        for command in self.app.directory.pending():
            if self.stop_event.is_set():
                break
            try:
                self.advance(command['id'], command['org'], command['subject'])
            except self.errors:
                # A conflict/revocation cannot stop recovery of other instances.
                continue

    def start(self):
        if not self.enabled or self.thread is not None:
            return
        def run():
            while not self.stop_event.is_set():
                try:
                    self.recover_once()
                except self.errors:
                    # A transient directory/config read failure must not kill recovery.
                    pass
                self.stop_event.wait(2)
        self.thread = threading.Thread(target=run, name='blender-management', daemon=True)
        self.thread.start()
        if self.observe_enabled:
            def monitor():
                while not self.stop_event.is_set():
                    try:
                        started = time.monotonic()
                        self.scan_once()
                    except self.errors:
                        pass
                    self.stop_event.wait(max(1, 15 - (time.monotonic() - started)))
            self.monitor = threading.Thread(target=monitor, name='blender-observe', daemon=True)
            self.monitor.start()
