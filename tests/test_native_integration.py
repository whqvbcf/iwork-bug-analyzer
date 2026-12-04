"""Run the prepared executable with real Chromium framing, without a browser."""

import json
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path

from iwork_collector.install import EXTENSION_ID, prepare_native


class NativeIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='iwork-native-integration-')
        self.addCleanup(self.temporary.cleanup)
        self.work = Path(self.temporary.name)
        self.root = self.work / 'space'
        self.downloads = self.work / 'Downloads'
        self.downloads.mkdir()
        self.prepared = prepare_native(self.root, self.work / 'native', downloads_root=self.downloads)

    def execute(self, method, params=None, origin=None, prepared=None):
        request = {'id': uuid.uuid4().hex, 'method': method, 'params': params or {}}
        payload = json.dumps(request, ensure_ascii=False).encode()
        command = [(prepared or self.prepared)['wrapper']]
        if origin:
            command.append(origin)
        completed = subprocess.run(command, input=struct.pack('=I', len(payload)) + payload,
                                   capture_output=True, timeout=20)
        return request, completed

    def call(self, method, params=None, origin=None, prepared=None):
        request, completed = self.execute(method, params, origin, prepared)
        self.assertEqual(completed.returncode, 0, completed.stderr.decode())
        self.assertGreaterEqual(len(completed.stdout), 4)
        length = struct.unpack('=I', completed.stdout[:4])[0]
        self.assertEqual(len(completed.stdout), 4 + length)
        response = json.loads(completed.stdout[4:])
        self.assertEqual(response['id'], request['id'])
        self.assertTrue(response['ok'], response.get('error'))
        return response['result']

    def wait_for(self, predicate):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            result = predicate()
            if result:
                return result
            time.sleep(0.02)
        self.fail('Native worker did not reach the expected durable state within 10 seconds')

    def test_cancel_archive_and_recapture_through_native_and_cli(self):
        snapshot = {'bug_id': '123456', 'description': 'task management fixture', 'attachments': [
            {'id': 'fixture', 'name': 'fixture.txt', 'url': 'https://example.test/fixture.txt'}]}
        workspace_id = self.call('ping')['workspace_id']
        original = self.call('capture', {'snapshot': snapshot})
        job_id = original['job_id']
        self.call('cancel', {'job_id': job_id, 'operation_id': 'cancel', 'workspace_id': workspace_id})

        def cancelled():
            operation = self.call('operation_status', {'operation_id': 'cancel'})
            return operation['job']['status'] == 'cancelled' and operation['outcome'] == 'completed'

        self.wait_for(cancelled)
        command = [sys.executable, '-m', 'iwork_collector', '--root', str(self.root),
                   '--downloads-root', str(self.downloads)]
        archived = subprocess.run([*command, 'archive', job_id], capture_output=True, timeout=20, check=True)
        self.assertEqual(json.loads(archived.stdout)['items'][0]['outcome'], 'completed')
        listed = subprocess.run([*command, 'list', '--archived'], capture_output=True, timeout=20, check=True)
        self.assertEqual([job['job_id'] for job in json.loads(listed.stdout)['jobs']], [job_id])
        params = {'workspace_id': workspace_id, 'previous_job_id': job_id,
                  'operation_id': 'recapture', 'snapshot': snapshot}
        replacement = self.call('capture', params)['job']
        self.assertNotEqual(replacement['job_id'], job_id)
        self.assertEqual(replacement['previous_job_id'], job_id)
        self.assertEqual(self.call('capture', params)['job']['job_id'], replacement['job_id'])

    def test_delete_dispatched_task_and_keep_another_task(self):
        snapshot = {'bug_id': '123456', 'description': 'delete fixture', 'attachments': [
            {'id': 'fixture', 'name': 'fixture.txt', 'url': 'https://example.test/fixture.txt'}]}
        first = self.call('capture', {'snapshot': snapshot})
        other = self.call('capture', {'snapshot': {**snapshot, 'bug_id': '456789'}})

        def dispatched():
            return next((task for task in self.call('browser_poll')['tasks'] if task['job_id'] == first['job_id']), None)

        task = self.wait_for(dispatched)
        scope = {field: task[field] for field in ('task_id', 'workspace_id', 'attempt_id')}
        browser_copy = self.downloads / task['relative_path']
        browser_copy.parent.mkdir(parents=True)
        browser_copy.write_text('completed before receipt was sent')
        self.call('delete_job', {'job_id': first['job_id'], 'operation_id': 'delete'})

        def deleted():
            result = self.call('operation_status', {'operation_id': 'delete'})
            return result if result['outcome'] == 'completed' else None

        result = self.wait_for(deleted)
        self.assertEqual(result['deleted_job_id'], first['job_id'])
        self.assertTrue(result['browser_cleanup_pending'])
        self.assertTrue(browser_copy.exists())
        self.assertEqual(self.call('browser_result', {**scope, 'status': 'complete', 'download_id': 1,
                                                      'path': str(browser_copy)})['receipt'], 'unknown_task')
        self.assertIn(task['attempt_id'], [entry['attempt_id'] for entry in self.call('browser_poll')['revoked']])
        self.assertEqual(self.call('browser_result', {**scope, 'status': 'cancel_ack'})['receipt'], 'cancel_ack')
        self.assertFalse(browser_copy.exists())
        self.assertFalse(self.call('operation_status', {'operation_id': 'delete'})['browser_cleanup_pending'])
        self.assertEqual([entry['job_id'] for entry in self.call('list_jobs')['jobs']], [other['job_id']])

    def test_installed_capture_download_resume_and_exact_name_handoff(self):
        manifest = json.loads(Path(self.prepared['manifest']).read_text())
        self.assertEqual(manifest['allowed_origins'], ['chrome-extension://' + EXTENSION_ID + '/'])
        self.assertIn('version', self.call('ping', origin=manifest['allowed_origins'][0]))
        snapshot = {
            'schema_version': 1, 'bug_id': '123456',
            'url': 'https://iwork.example/app#/bug/123456',
            'title': '2026 年启动问题', 'description': '问题正文', 'fields': {}, 'comments': [],
            'attachments': [{'id': 'a', 'name': 'token=diagnostic.log',
                             'url': 'https://iwork.example/a?token=runtime-secret', 'transport': 'browser'}],
            'images': [], 'groups': [], 'file_mentions': [],
            'coverage': {'complete': False, 'gaps': ['仅采集已显示内容']},
        }
        job = self.call('capture', {'snapshot': snapshot})
        tasks = self.wait_for(lambda: self.call('browser_poll')['tasks'])
        self.assertEqual(len(tasks), 1)
        task = tasks[0]
        self.assertEqual(task['name'], 'token=diagnostic.log')
        self.assertTrue(task['relative_path'].endswith('/token=diagnostic.log'))
        self.assertIn('runtime-secret', task['url'])
        scope = {field: task[field] for field in ('task_id', 'workspace_id', 'attempt_id')}
        self.call('browser_result', {**scope, 'download_id': 41, 'status': 'started'})
        self.call('browser_result', {**scope, 'download_id': 41,
                                     'status': 'failed', 'error': 'network interrupted'})
        self.call('resume', {'job_id': job['job_id']})
        task = self.wait_for(lambda: next((t for t in self.call('browser_poll')['tasks']
                                           if t['task_id'] == task['task_id']), None))
        late = self.call('browser_result', {**scope, 'download_id': 41, 'status': 'started'})
        self.assertEqual(late['receipt'], 'stale_attempt')
        missing = self.call('browser_result', {'task_id': task['task_id'], 'download_id': 41, 'status': 'started'})
        self.assertEqual(missing['receipt'], 'stale_attempt')
        scope = {field: task[field] for field in ('task_id', 'workspace_id', 'attempt_id')}
        self.call('browser_result', {**scope, 'download_id': 42, 'status': 'started'})
        path = self.downloads / task['relative_path']
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('exact source payload', encoding='utf-8')
        self.call('browser_result', {**scope, 'download_id': 42,
                                     'status': 'complete', 'path': str(path)})
        published = Path(job['folder']) / 'attachments/token=diagnostic.log'
        self.wait_for(published.is_file)
        self.assertEqual(published.read_text(), 'exact source payload')
        self.assertFalse(path.exists())
        source = Path(job['folder']) / '.iwork/source' / job['job_id'] / 'ticket.json'
        raw = source.read_text()
        self.assertNotIn('runtime-secret', raw)
        self.assertIn('token=diagnostic.log', raw)
        self.assertIn('#/bug/123456', raw)
        self.wait_for(lambda: self.call('status', {'job_id': job['job_id']})['status'] in ('ready', 'partial'))

    def test_custom_origin_is_forwarded_and_mismatched_origin_is_rejected(self):
        custom = 'a' * 32
        prepared = prepare_native(self.root, self.work / 'custom', custom, self.downloads)
        self.assertIn('version', self.call('ping', origin='chrome-extension://' + custom + '/', prepared=prepared))
        _, completed = self.execute('ping', origin='chrome-extension://' + EXTENSION_ID + '/', prepared=prepared)
        self.assertNotEqual(completed.returncode, 0)
        self.assertEqual(completed.stdout, b'')
        self.assertIn('未注册的扩展来源', completed.stderr.decode())


if __name__ == '__main__':
    unittest.main()
