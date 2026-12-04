"""Browser handoff is registered fast, then verified and cleaned by a worker."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from iwork_collector.service import Service


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='iwork-handoff-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'space'
        self.downloads = Path(self.temp.name) / 'Downloads'
        self.downloads.mkdir()
        self.service = Service(self.root, downloads_root=self.downloads, auto_wake=False)
        self.addCleanup(self.service.close)

    def waiting_job(self):
        captured = self.service.capture({'bug_id': '123456', 'title': '测试', 'description': '正文',
            'coverage': {'complete': True, 'gaps': []},
            'attachments': [{'id': 'a1', 'name': '附件.txt', 'url': 'https://example.com/a.txt'}]})
        self.service.run(captured['job_id'])
        task = self.service.state.tasks(captured['job_id'])[0]
        return captured['job_id'], task

    def register_complete(self, task, text='evidence'):
        target = self.downloads / task['relative_path']
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding='utf-8')
        self.service.browser_result(task['task_id'], 'started', download_id=1,
                                    attempt_id=task['attempt_id'], workspace_id=task['workspace_id'])
        self.service.browser_result(task['task_id'], 'complete', download_id=1, path=str(target),
                                    attempt_id=task['attempt_id'], workspace_id=task['workspace_id'])
        return target

    def test_complete_receipt_registers_handoff_without_copying_or_deleting(self):
        job_id, task = self.waiting_job()
        target = self.register_complete(task)
        registered = self.service.state.task_get(task['task_id'])
        self.assertEqual(registered['status'], 'handoff_pending')
        self.assertNotIn('staged_path', registered)
        self.assertTrue(target.exists())

    def test_worker_verifies_handoff_persists_record_and_cleans_browser_copy(self):
        job_id, task = self.waiting_job()
        target = self.register_complete(task)
        result = self.service.run(job_id)
        self.assertEqual(result['status'], 'ready')
        verified = self.service.state.task_get(task['task_id'])
        self.assertEqual(verified['status'], 'complete')
        self.assertTrue(verified['staged_path'])
        self.assertTrue(verified['handoff_sha256'])
        self.assertFalse(target.exists())
        self.assertEqual((Path(result['folder']) / 'attachments/附件.txt').read_text(), 'evidence')

    def test_handoff_pending_survives_restart_and_is_completed_by_new_worker(self):
        job_id, task = self.waiting_job()
        target = self.register_complete(task)
        self.service.close()
        self.service = Service(self.root, downloads_root=self.downloads, auto_wake=False)
        self.assertEqual(self.service.state.task_get(task['task_id'])['status'], 'handoff_pending')
        result = self.service.run(job_id)
        self.assertEqual(result['status'], 'ready')
        self.assertFalse(target.exists())
        self.assertEqual((Path(result['folder']) / 'attachments/附件.txt').read_text(), 'evidence')

    def test_interrupted_copy_keeps_source_and_next_worker_can_retry(self):
        job_id, task = self.waiting_job()
        target = self.register_complete(task)

        def interrupted_copy(source, destination):
            Path(destination).write_bytes(Path(source).read_bytes()[:2])
            raise KeyboardInterrupt

        with patch('iwork_collector.service.shutil.copy2', side_effect=interrupted_copy):
            with self.assertRaises(KeyboardInterrupt):
                self.service.run(job_id)
        self.assertEqual(target.read_text(), 'evidence')
        self.assertEqual(self.service.state.task_get(task['task_id'])['status'], 'handoff_pending')
        result = self.service.run(job_id)
        self.assertEqual(result['status'], 'ready')
        self.assertEqual((Path(result['folder']) / 'attachments/附件.txt').read_text(), 'evidence')

    def test_late_receipts_cannot_downgrade_a_registered_handoff(self):
        job_id, task = self.waiting_job()
        target = self.register_complete(task)
        self.service.browser_result(task['task_id'], 'failed', download_id=1, error='late interruption',
                                    attempt_id=task['attempt_id'], workspace_id=task['workspace_id'])
        self.service.browser_result(task['task_id'], 'started', download_id=1,
                                    attempt_id=task['attempt_id'], workspace_id=task['workspace_id'])
        self.assertEqual(self.service.state.task_get(task['task_id'])['status'], 'handoff_pending')
        result = self.service.run(job_id)
        self.assertEqual(result['status'], 'ready')
        self.assertFalse(target.exists())

    def test_cleanup_rechecks_source_identity_before_removing_browser_copy(self):
        job_id, task = self.waiting_job()
        target = self.register_complete(task)
        self.service.run(job_id)
        # A browser copy reappears with content that no longer matches the record.
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text('swapped after handoff', encoding='utf-8')
        job = self.service.state.get(job_id)
        self.service._cleanup_browser_copies(job)
        self.assertTrue(target.exists())
        self.assertTrue(any('清理未完成' in gap for gap in job['gaps']))


if __name__ == '__main__':
    unittest.main()
