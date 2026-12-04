"""The helper ranks active/abnormal tasks first and paginates beyond one page."""
import tempfile
import unittest
from pathlib import Path

from iwork_collector.service import Service


class ListJobsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'work'
        self.downloads = Path(self.temp.name) / 'Downloads'
        self.downloads.mkdir()
        self.service = Service(self.root, downloads_root=self.downloads, auto_wake=False)
        self.addCleanup(self.service.close)

    def make_job(self, job_id, status, updated_at):
        self.service.state.put({
            'job_id': job_id, 'fingerprint': job_id, 'bug_id': job_id.replace('job_', ''),
            'status': status, 'folder': str(self.root / ('bug_' + job_id)), 'gaps': [],
            'candidates': [], 'updated_at': updated_at,
            'snapshot': {'coverage': {'complete': True, 'gaps': []}}})

    def list_jobs(self, **params):
        return self.service.dispatch('list_jobs', params)

    def test_old_waiting_and_interrupted_tasks_survive_sixty_recent_completed(self):
        for index in range(60):
            self.make_job('job_done%02d' % index, 'ready', '2026-11-27T16:%02d:00+08:00' % index)
        self.make_job('job_wait', 'waiting_browser', '2026-11-20T10:00:00+08:00')
        self.make_job('job_interrupt', 'interrupted', '2026-11-19T10:00:00+08:00')
        result = self.list_jobs(limit=200)
        ids = [job['job_id'] for job in result['jobs']]
        self.assertEqual(result['total'], 62)
        self.assertIn('job_wait', ids)
        self.assertIn('job_interrupt', ids)
        self.assertLess(ids.index('job_wait'), ids.index('job_done00'))
        self.assertLess(ids.index('job_interrupt'), ids.index('job_done00'))
        default_page = [job['job_id'] for job in self.list_jobs()['jobs']]
        self.assertIn('job_wait', default_page)
        self.assertIn('job_interrupt', default_page)

    def test_active_group_is_ordered_by_recency_before_terminal_group(self):
        self.make_job('job_old_ready', 'ready', '2026-11-27T18:00:00+08:00')
        self.make_job('job_run', 'processing', '2026-11-27T10:00:00+08:00')
        self.make_job('job_queue', 'captured', '2026-11-27T12:00:00+08:00')
        self.make_job('job_new_ready', 'ready', '2026-11-27T17:00:00+08:00')
        ids = [job['job_id'] for job in self.list_jobs()['jobs']]
        self.assertEqual(ids, ['job_queue', 'job_run', 'job_old_ready', 'job_new_ready'])

    def test_pagination_walks_beyond_the_first_page_without_losing_total(self):
        for index in range(62):
            self.make_job('job_%02d' % index, 'ready', '2026-11-27T16:%02d:00+08:00' % index)
        first = self.list_jobs(offset=0, limit=50)
        second = self.list_jobs(offset=50, limit=50)
        self.assertEqual(len(first['jobs']), 50)
        self.assertEqual(len(second['jobs']), 12)
        self.assertEqual(first['total'], 62)
        self.assertEqual(second['total'], 62)
        self.assertEqual(first['offset'], 0)
        self.assertEqual(second['offset'], 50)
        self.assertFalse({j['job_id'] for j in first['jobs']} & {j['job_id'] for j in second['jobs']})


if __name__ == '__main__':
    unittest.main()