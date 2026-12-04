"""Persistent cancel and attempt-scoped browser receipt validation."""

import tempfile
import unittest
from pathlib import Path

from iwork_collector.service import Service


class CancelTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='iwork-cancel-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'space'
        self.downloads = Path(self.temp.name) / 'Downloads'
        self.downloads.mkdir()
        self.service = Service(self.root, downloads_root=self.downloads, auto_wake=False)
        self.addCleanup(self.service.close)

    def snapshot(self, **values):
        return {'bug_id': '123456', 'title': '测试', 'description': '正文',
                'coverage': {'complete': True, 'gaps': []},
                'attachments': [{'id': 'a1', 'name': '附件.txt', 'url': 'https://example.com/a.txt'}],
                **values}

    def waiting_job(self):
        captured = self.service.capture(self.snapshot())
        self.service.run(captured['job_id'])
        task = self.service.state.tasks(captured['job_id'])[0]
        return captured['job_id'], task

    def stage_download(self, task, text='evidence'):
        target = self.downloads / task['relative_path']
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding='utf-8')
        return target

    def test_browser_task_path_scopes_workspace_job_task_and_attempt(self):
        job_id, task = self.waiting_job()
        self.assertTrue(task['attempt_id'].startswith('att_'))
        self.assertEqual(task['relative_path'], '/'.join([
            'iwork-collector', self.service.workspace_id, job_id, task['task_id'], task['attempt_id'], task['name']]))
        polled = self.service.browser_poll()['tasks'][0]
        self.assertEqual(polled['workspace_id'], self.service.workspace_id)
        self.assertEqual(polled['attempt_id'], task['attempt_id'])

    def test_cancel_while_worker_holds_lock_persists_cancelling_and_revokes_tasks(self):
        job_id, task = self.waiting_job()
        with self.service._bug_lock('123456'):
            result = self.service.cancel(job_id)
        self.assertEqual(result['status'], 'cancelling')
        self.assertEqual(self.service.state.task_get(task['task_id'])['status'], 'revoked')
        self.assertTrue(self.service.state.get(job_id)['cancel_requested'])

    def test_worker_run_finalizes_cancel_at_checkpoint(self):
        job_id, task = self.waiting_job()
        with self.service._bug_lock('123456'):
            self.service.cancel(job_id)
        result = self.service.run(job_id)
        self.assertEqual(result['status'], 'cancelled')
        self.assertEqual(self.service.state.task_get(task['task_id'])['status'], 'revoked')
        self.assertFalse(self.service._cancel_request(job_id).exists())

    def test_cancel_preserves_unregistered_copy_and_resume_issues_new_attempt(self):
        job_id, task = self.waiting_job()
        target = self.stage_download(task)
        self.service.browser_result(task['task_id'], 'started', download_id=1,
                                    attempt_id=task['attempt_id'], workspace_id=task['workspace_id'])
        result = self.service.cancel(job_id)
        self.assertEqual(result['status'], 'cancelled')
        self.assertEqual(target.read_text(), 'evidence')
        self.assertEqual(self.service.capture(self.snapshot(), retry_failed=True)['status'], 'cancelled')
        self.service.resume(job_id)
        self.assertEqual(self.service.run(job_id)['status'], 'waiting_browser')
        fresh = self.service.browser_poll()['tasks'][0]
        self.assertNotEqual(fresh['attempt_id'], task['attempt_id'])
        fresh_target = self.stage_download(fresh, 'retry evidence')
        self.assertEqual(target.read_text(), 'evidence')
        self.service.browser_result(task['task_id'], 'cancel_ack', attempt_id=task['attempt_id'],
                                    workspace_id=task['workspace_id'])
        self.assertFalse(target.exists())
        self.assertEqual(fresh_target.read_text(), 'retry evidence')
        self.service.browser_result(fresh['task_id'], 'complete', download_id=2, path=str(fresh_target),
                                    attempt_id=fresh['attempt_id'], workspace_id=fresh['workspace_id'])
        self.assertEqual(self.service.run(job_id)['status'], 'ready')

    def test_unscoped_started_receipt_cannot_bind_to_a_retried_task(self):
        job_id, task = self.waiting_job()
        self.service.cancel(job_id)
        self.service.resume(job_id)
        fresh = self.service.state.task_get(task['task_id'])
        self.assertNotEqual(task['attempt_id'], fresh['attempt_id'])
        result = self.service.browser_result(task['task_id'], 'started', download_id=1)
        self.assertEqual(result['receipt'], 'stale_attempt')
        self.assertEqual(self.service.state.task_get(task['task_id']), fresh)

    def test_late_complete_receipt_for_revoked_task_is_rejected_not_revived(self):
        job_id, task = self.waiting_job()
        target = self.stage_download(task)
        self.service.cancel(job_id)
        result = self.service.browser_result(task['task_id'], 'complete', download_id=1,
                                             path=str(target), attempt_id=task['attempt_id'], workspace_id=task['workspace_id'])
        self.assertEqual(result['receipt'], 'revoked')
        self.assertEqual(self.service.state.task_get(task['task_id'])['status'], 'revoked')
        self.assertEqual(self.service.state.get(job_id)['status'], 'cancelled')

    def test_cancel_or_delete_cleans_unflushed_completed_copy_after_browser_ack(self):
        for action in ('cancel', 'delete'):
            with self.subTest(action=action):
                snapshot = self.snapshot(bug_id='123456' if action == 'cancel' else '123457')
                job_id = self.service.capture(snapshot)['job_id']
                self.service.run(job_id)
                task, = self.service.browser_poll()['tasks']
                target = self.stage_download(task)
                unrelated = target.with_name('other.txt')
                unrelated.write_text('keep')
                scope = {key: task[key] for key in ('task_id', 'attempt_id', 'workspace_id')}
                if action == 'cancel':
                    self.assertEqual(self.service.cancel(job_id)['status'], 'cancelled')
                else:
                    result = self.service.delete_job(job_id, 'delete-before-flush')
                    self.assertEqual(result['outcome'], 'completed')
                    self.assertTrue(result['browser_cleanup_pending'])
                self.assertTrue(target.exists())
                self.assertEqual(len(self.service.state.revocations(job_id)), 1)

                late = self.service.browser_result(status='complete', path=str(target), download_id=1, **scope)
                self.assertEqual(late['receipt'], 'revoked' if action == 'cancel' else 'unknown_task')
                self.assertEqual(self.service.browser_result(status='cancel_ack', **scope)['receipt'], 'cancel_ack')
                self.assertFalse(target.exists())
                self.assertEqual(unrelated.read_text(), 'keep')
                self.assertEqual(self.service.state.revocations(job_id), [])
                self.assertEqual(self.service.browser_result(status='cancel_ack', **scope)['receipt'], 'cancel_ack')
                if action == 'delete':
                    self.assertFalse(self.service.operation_status('delete-before-flush')['browser_cleanup_pending'])

    def test_ack_keeps_revocation_when_browser_path_uses_a_symlink(self):
        job_id, task = self.waiting_job()
        self.service.browser_poll()
        target = self.downloads / task['relative_path']
        outside = Path(self.temp.name) / 'unrelated'
        outside.mkdir()
        original = outside / task['name']
        original.write_text('keep')
        target.parent.parent.mkdir(parents=True)
        target.parent.symlink_to(outside, target_is_directory=True)
        self.service.cancel(job_id)
        scope = {key: task[key] for key in ('task_id', 'attempt_id', 'workspace_id')}

        self.assertEqual(self.service.browser_result(status='cancel_ack', **scope)['receipt'], 'cleanup_pending')
        self.assertEqual(original.read_text(), 'keep')
        self.assertTrue(self.service.dispatch('status', {'job_id': job_id})['browser_cleanup_pending'])
        target.parent.unlink()
        self.assertEqual(self.service.browser_result(status='cancel_ack', **scope)['receipt'], 'cancel_ack')
        self.assertEqual(self.service.state.revocations(job_id), [])

    def test_stale_attempt_receipt_is_rejected_after_reset(self):
        job_id, task = self.waiting_job()
        old_attempt = task['attempt_id']
        self.service.browser_result(task['task_id'], 'started', download_id=1,
                                    attempt_id=task['attempt_id'], workspace_id=task['workspace_id'])
        self.service.browser_result(task['task_id'], 'failed', download_id=1, error='interrupted',
                                    attempt_id=task['attempt_id'], workspace_id=task['workspace_id'])
        self.service._reset_browser_task(self.service.state.task_get(task['task_id']))
        fresh = self.service.state.task_get(task['task_id'])
        self.assertNotEqual(fresh['attempt_id'], old_attempt)
        target = self.stage_download(fresh)
        result = self.service.browser_result(task['task_id'], 'complete', download_id=2,
                                             path=str(target), attempt_id=old_attempt, workspace_id=task['workspace_id'])
        self.assertEqual(result['receipt'], 'stale_attempt')
        self.assertEqual(self.service.state.task_get(task['task_id'])['status'], 'pending')

    def test_cancel_keeps_registered_handoff_copy_for_the_next_worker(self):
        job_id, task = self.waiting_job()
        target = self.stage_download(task)
        self.service.browser_result(task['task_id'], 'started', download_id=1,
                                    attempt_id=task['attempt_id'], workspace_id=task['workspace_id'])
        self.service.browser_result(task['task_id'], 'complete', download_id=1, path=str(target),
                                    attempt_id=task['attempt_id'], workspace_id=task['workspace_id'])
        result = self.service.cancel(job_id)
        self.assertEqual(result['status'], 'cancelled')
        self.assertTrue(target.exists())
        self.assertEqual(self.service.state.task_get(task['task_id'])['status'], 'handoff_pending')
        resumed = self.service.resume(job_id)
        result = self.service.run(resumed['job_id'])
        self.assertEqual(result['status'], 'ready')
        self.assertFalse(target.exists())
        self.assertEqual((Path(result['folder']) / 'attachments/附件.txt').read_text(), 'evidence')

    def test_cancel_is_idempotent_with_operation_id(self):
        job_id, task = self.waiting_job()
        first = self.service.cancel(job_id, operation_id='op-1')
        second = self.service.cancel(job_id, operation_id='op-1')
        self.assertEqual(first['job']['status'], 'cancelled')
        self.assertEqual(second['job']['status'], 'cancelled')
        self.assertEqual(first['job']['job_id'], second['job']['job_id'])


if __name__ == '__main__':
    unittest.main()
