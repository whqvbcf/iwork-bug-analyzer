"""The helper ranks active/abnormal tasks first and paginates beyond one page."""
import io
import tempfile
import unittest
from pathlib import Path

from iwork_collector.native import read_message, serve, write_message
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

    def test_task_title_is_bounded_and_redacted_before_sending_to_extension(self):
        self.make_job('job_a', 'ready', '2026-11-27T10:00:00+08:00')
        job = self.service.state.get('job_a')
        self.assertEqual(self.list_jobs()['jobs'][0]['title'], '')
        urls = [f'{scheme}://example.test/log?token=demo' for scheme in ('https', 'HTTPS', 'HtTpS', 'HTTP')]
        urls.extend(('HtTpS://[2001:db8::1]/log?X-Amz-Signature=demo',
                     'https://example.test/log?items[]=archive&X-Amz-Signature=demo'))
        for url in urls:
            with self.subTest(url=url):
                job['snapshot']['title'] = f'测试 {url} ' + '长标题' * 100
                self.service.state.put(job)
                listed = self.list_jobs()['jobs'][0]['title']
                status = self.service.dispatch('status', {'job_id': 'job_a'})['title']
                self.assertEqual(listed, ('测试 [链接] ' + '长标题' * 100)[:160])
                self.assertEqual(status, listed)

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
        self.assertNotIn('job_00', {job['job_id'] for job in first['jobs']})

    def test_native_large_list_retains_page_and_serves_gaps_in_a_separate_status_reply(self):
        gaps = [f'材料 {index} 未完成：' + '来源暂时不可用' * 12 for index in range(180)]
        for index in range(26):
            job_id = 'job_%02d' % index
            self.make_job(job_id, 'partial', '2026-11-27T16:%02d:00+08:00' % index)
            job = self.service.state.get(job_id)
            job['gaps'] = gaps
            self.service.state.put(job)
        source, output = io.BytesIO(), io.BytesIO()
        write_message(source, {'id': 'list', 'method': 'list_jobs', 'params': {'limit': 25}})
        write_message(source, {'id': 'detail', 'method': 'status', 'params': {'job_id': 'job_00'}})
        source.seek(0)
        serve(self.service, source, output)
        output.seek(0)
        listed, detail = read_message(output), read_message(output)
        self.assertTrue(listed['ok'])
        self.assertEqual(listed['result']['total'], 26)
        self.assertEqual(len(listed['result']['jobs']), 25)
        self.assertNotIn('gaps', listed['result']['jobs'][0])
        self.assertTrue(detail['ok'])
        self.assertEqual(detail['result']['gaps'], gaps)


if __name__ == '__main__':
    unittest.main()
