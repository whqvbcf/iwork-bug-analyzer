import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from iwork_collector.service import Service


class FailedTaskManagementTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.service = Service(root / 'evidence', downloads_root=root / 'Downloads', auto_wake=False)
        self.addCleanup(self.service.close)

    def capture(self, bug_id='123'):
        return self.service.capture({'bug_id': bug_id, 'title': 'test', 'description': 'test',
            'coverage': {'complete': True, 'gaps': []}, 'attachments': [
                {'id': name, 'name': name, 'url': 'https://example.test/' + name}
                for name in ('first.txt', 'second.txt')]})

    def call(self, method, **params):
        return self.service.dispatch(method, params)

    def test_cancel_wins_and_operation_replay_reads_final_status(self):
        job_id = self.capture()['job_id']
        with self.service._bug_lock('123'):
            self.assertEqual(self.call('cancel', job_id=job_id, operation_id='cancel')['job']['status'], 'cancelling')
            result = self.call('resume', job_id=job_id, operation_id='during-cancel')
            self.assertEqual(result['reason_code'], 'cancel_in_progress')
            self.call('cancel', job_id=job_id, operation_id='repeated-cancel')
        self.assertEqual(self.service.state.queued(), [])
        self.service.run(job_id)
        replay = self.call('cancel', job_id=job_id, operation_id='cancel')
        self.assertEqual(replay['job']['status'], 'cancelled')
        self.assertEqual(replay['outcome'], 'completed')
        self.assertFalse(self.service._pending_request(job_id).exists())
        self.service.resume(job_id)
        self.assertEqual(self.call('operation_status', operation_id='repeated-cancel')['outcome'], 'completed')

    def test_report_write_error_does_not_leave_cancellation_pending(self):
        captured = self.capture()
        before = Path(captured['report_path']).read_bytes()
        with patch('iwork_collector.service.write_report', side_effect=OSError('磁盘空间不足')):
            result = self.call('cancel', job_id=captured['job_id'], operation_id='cancel')
        self.assertEqual((result['outcome'], result['job']['status']), ('completed', 'cancelled'))
        self.assertTrue(any('报告更新失败' in gap for gap in result['job']['gaps']))
        self.assertEqual(Path(captured['report_path']).read_bytes(), before)

    def test_delete_removes_task_queue_and_staging_but_keeps_report(self):
        captured = self.capture()
        job_id = captured['job_id']
        report = Path(captured['report_path'])
        staging = self.service.workspace.staging_dir(job_id, 'fixture')
        (staging / 'temporary.txt').write_text('temporary')
        self.service.run(job_id)
        original = report.read_bytes()
        task = self.service.browser_poll()['tasks'][0]
        result = self.call('delete_job', job_id=job_id, operation_id='delete')
        self.assertEqual((result['outcome'], result['deleted_job_id']), ('completed', job_id))
        self.assertFalse(staging.exists())
        self.assertEqual(self.call('list_jobs')['jobs'], [])
        self.assertEqual(self.service.state.tasks(job_id), [])
        self.assertEqual(self.service.state.queued(), [])
        self.assertIn(task['attempt_id'], [revoked['attempt_id'] for revoked in self.service.browser_poll()['revoked']])
        self.assertEqual(self.call('operation_status', operation_id='delete'), result)
        self.assertEqual(report.read_bytes(), original)
        snapshot = {'bug_id': '123', 'title': 'test', 'description': 'test',
                    'coverage': {'complete': True, 'gaps': []}, 'attachments': [
                        {'id': name, 'name': name, 'url': 'https://example.test/' + name}
                        for name in ('first.txt', 'second.txt')]}
        self.assertIsNone(self.call('capture', snapshot=snapshot, automatic=True))
        replacement = self.call('capture', snapshot=snapshot, automatic=False, prompt_existing=True)
        self.assertNotEqual(replacement['job_id'], job_id)
        self.assertEqual(self.service.state.queued(), [replacement['job_id']])

    def test_delete_during_worker_waits_before_clearing_state(self):
        job_id = self.capture()['job_id']
        with self.service._bug_lock('123'):
            result = self.call('delete_job', job_id=job_id, operation_id='delete')
            self.assertEqual(result['outcome'], 'accepted')
            self.assertEqual(self.call('resume', job_id=job_id, operation_id='retry')['outcome'], 'blocked')
            self.assertEqual(self.service.state.queued(), [])
        self.service.reconcile_cancellations()
        self.assertEqual(self.call('operation_status', operation_id='delete')['outcome'], 'completed')
        self.assertEqual(self.call('list_jobs')['total'], 0)

    def test_capture_prompts_for_same_bug_even_after_page_changes(self):
        snapshot = {'bug_id': '123', 'description': 'new page'}
        original = self.capture()
        report = Path(original['report_path'])
        before = report.read_bytes()
        result = self.call('capture', snapshot=snapshot, prompt_existing=True)
        self.assertEqual((result['outcome'], result['job']['job_id']), ('existing_job', original['job_id']))
        self.assertEqual(self.call('status', job_id=original['job_id'])['job_id'], original['job_id'])
        self.assertEqual(self.call('list_jobs')['total'], 1)
        self.assertEqual(report.read_bytes(), before)

    def test_clear_and_recapture_continues_after_the_old_worker_releases_its_lock(self):
        original = self.capture()
        old_id = original['job_id']
        staging = self.service.workspace.staging_dir(old_id, 'fixture')
        evidence = Path(original['folder']) / 'keep.txt'
        evidence.write_text('saved evidence')
        snapshot = dict(self.service.state.get(old_id)['snapshot'])
        params = {'replace_job_id': old_id, 'operation_id': 'replace', 'snapshot': snapshot}
        with self.service._bug_lock('123'):
            self.assertEqual(self.call('capture', **params)['outcome'], 'accepted')
            self.assertEqual(self.service.state.queued(), [])
        restarted = Service(self.service.root, downloads_root=self.service.downloads_root, auto_wake=False)
        self.addCleanup(restarted.close)
        restarted.reconcile_cancellations()
        result = self.call('operation_status', operation_id='replace')
        self.assertEqual((result['outcome'], result['deleted_job_id']), ('completed', old_id))
        self.assertNotEqual(result['job']['job_id'], old_id)
        self.assertEqual(result['job']['previous_job_id'], old_id)
        self.assertEqual(self.call('list_jobs')['total'], 1)
        self.assertEqual(self.call('capture', **params)['job']['job_id'], result['job']['job_id'])
        self.assertFalse(staging.exists())
        self.assertEqual(evidence.read_text(), 'saved evidence')

    def test_clear_and_recapture_rejects_a_snapshot_for_another_bug(self):
        job_id = self.capture()['job_id']
        with self.assertRaisesRegex(ValueError, '对应工单'):
            self.call('capture', replace_job_id=job_id, operation_id='wrong', snapshot={'bug_id': '456'})
        self.assertEqual(self.call('status', job_id=job_id)['status'], 'captured')
        self.assertEqual(self.service.state.queued(), [job_id])

    def test_retry_resets_only_the_selected_failed_target(self):
        job_id = self.capture()['job_id']
        self.service.run(job_id)
        for task in self.service.browser_poll()['tasks']:
            self.call('browser_result', task_id=task['task_id'], workspace_id=task['workspace_id'],
                      attempt_id=task['attempt_id'], status='failed', error='network interrupted')
        self.service.run(job_id)
        detail = self.call('job_detail', job_id=job_id)
        first = next(item for item in detail['targets'] if item['name'] == 'first.txt')
        self.assertEqual(first['reason_code'], 'network_interrupted')
        result = self.call('resume', job_id=job_id, operation_id='retry', target_ids=[first['target_id']])
        self.assertEqual(result['outcome'], 'accepted')
        tasks = self.service.browser_poll()['tasks']
        self.assertEqual([task['name'] for task in tasks], ['first.txt'])
        self.assertEqual(self.call('resume', job_id=job_id, operation_id='competing-retry')['reason_code'],
                         'retry_pending')
        task = tasks[0]
        self.call('browser_result', task_id=task['task_id'], workspace_id=task['workspace_id'],
                  attempt_id=task['attempt_id'], status='failed', error='network interrupted')
        self.service.run(job_id)
        final = self.call('operation_status', operation_id='retry')
        self.assertEqual(final['outcome'], 'blocked')
        self.assertEqual(final['items'][0]['reason_code'], 'network_interrupted')
        self.assertEqual(self.call('resume', job_id=job_id, operation_id='new-retry')['outcome'], 'accepted')

    def test_archive_is_reversible_and_preserves_report(self):
        first = self.capture()
        active = self.capture('456')
        self.service.cancel(first['job_id'])
        report = Path(first['report_path'])
        original = report.read_bytes()
        result = self.call('archive_jobs', job_ids=[first['job_id'], active['job_id']], operation_id='archive')
        self.assertEqual([item['outcome'] for item in result['items']], ['completed', 'blocked'])
        self.assertEqual([job['job_id'] for job in self.call('list_jobs', view='archived')['jobs']], [first['job_id']])
        self.assertEqual(self.capture()['job_id'], first['job_id'])
        self.assertEqual(report.read_bytes(), original)
        self.call('unarchive_jobs', job_ids=[first['job_id']], operation_id='restore')
        self.assertEqual(self.call('list_jobs', view='archived')['jobs'], [])
        self.assertEqual(report.read_bytes(), original)

    def test_archived_task_can_be_found_beyond_the_first_page(self):
        job_ids = [self.capture(bug_id)['job_id'] for bug_id in ('123', '456')]
        for job_id in job_ids:
            self.service.cancel(job_id)
        self.call('archive_jobs', job_ids=job_ids, operation_id='archive')
        first = self.call('list_jobs', view='archived', limit=1)
        other_id = next(job_id for job_id in job_ids if job_id != first['jobs'][0]['job_id'])
        focused = self.call('list_jobs', view='archived', limit=1, focus_job_id=other_id)
        self.assertEqual((focused['offset'], focused['jobs'][0]['job_id']), (1, other_id))

    def test_insufficient_space_blocks_retry_without_starting_new_attempt(self):
        job_id = self.capture()['job_id']
        self.service.run(job_id)
        tasks = self.service.browser_poll()['tasks']
        for task in tasks:
            self.call('browser_result', task_id=task['task_id'], workspace_id=task['workspace_id'],
                      attempt_id=task['attempt_id'], status='failed', error='磁盘空间不足')
        self.service.run(job_id)
        with patch('iwork_collector.service.check_disk_space', side_effect=ValueError('磁盘空间不足')):
            result = self.call('resume', job_id=job_id, operation_id='retry')
        self.assertEqual((result['outcome'], result['reason_code']), ('blocked', 'insufficient_disk'))
        self.assertEqual(self.service.state.queued(), [])
        self.assertEqual(self.service.browser_poll()['tasks'], [])

    def test_dispatched_attempt_blocks_archive_until_browser_acknowledges(self):
        job_id = self.capture()['job_id']
        self.service.run(job_id)
        tasks = self.service.browser_poll()['tasks']
        self.assertEqual(self.service.cancel(job_id)['status'], 'cancelled')
        before_ack = self.call('status', job_id=job_id)['revision']
        self.assertEqual(self.call('archive_jobs', job_ids=[job_id], operation_id='before-ack')['items'][0]['reason_code'],
                         'browser_cleanup_pending')
        for task in tasks:
            self.call('browser_result', task_id=task['task_id'], attempt_id=task['attempt_id'],
                      workspace_id=task['workspace_id'], status='cancel_ack')
        self.assertGreater(self.call('status', job_id=job_id)['revision'], before_ack)
        self.assertEqual(self.call('archive_jobs', job_ids=[job_id], operation_id='after-ack')['items'][0]['outcome'],
                         'completed')
        late = tasks[0]
        self.assertEqual(self.call('browser_result', task_id=late['task_id'], attempt_id=late['attempt_id'],
                                   workspace_id=late['workspace_id'], status='started')['receipt'], 'revoked')
        self.assertEqual(self.service.state.queued(), [])

    def test_expired_source_waits_for_matching_refresh_and_starts_new_attempt(self):
        job_id = self.capture()['job_id']
        self.service.run(job_id)
        tasks = self.service.browser_poll()['tasks']
        for task in tasks:
            self.call('browser_result', task_id=task['task_id'], attempt_id=task['attempt_id'],
                      workspace_id=task['workspace_id'], status='failed', error='HTTP 403')
        self.service.run(job_id)
        snapshot = self.service.state.get(job_id)['snapshot']
        self.assertEqual(self.call('resume', job_id=job_id, operation_id='blocked')['reason_code'],
                         'authorization_expired')
        self.assertEqual(self.call('refresh_sources', job_id=job_id, operation_id='wrong',
                                   snapshot={**snapshot, 'bug_id': '456'})['reason_code'], 'wrong_ticket')
        self.assertEqual(self.call('refresh_sources', job_id=job_id, operation_id='refresh',
                                   snapshot=snapshot)['outcome'], 'completed')
        self.assertEqual(self.call('resume', job_id=job_id, operation_id='retry')['outcome'], 'accepted')
        new_attempts = {task['attempt_id'] for task in self.service.browser_poll()['tasks']}
        self.assertEqual(len(new_attempts), 2)
        self.assertTrue(new_attempts.isdisjoint(task['attempt_id'] for task in tasks))

    def test_refresh_repairs_a_failed_legacy_attachment_using_the_current_ticket_row(self):
        name = '车机视频.mp4'
        legacy_name = name + ' | tester | 2026-10-28 17:11:20 | 20.10MB'
        url = 'https://iwork.faw.cn/development/project/defect?businessId=1&entityId=123'
        attachment = {'id': 'page-' + legacy_name, 'name': legacy_name, 'url': url, 'page_click': True}
        snapshot = {'bug_id': '123', 'url': url, 'page_tab_id': 7, 'attachments': [attachment]}
        job_id = self.service.capture(snapshot)['job_id']
        self.service.run(job_id)
        task, = self.service.browser_poll()['tasks']
        self.call('browser_result', task_id=task['task_id'], attempt_id=task['attempt_id'],
                  workspace_id=task['workspace_id'], status='failed', error='原工单页面下载回执缺失')
        self.service.run(job_id)
        current = {**snapshot, 'page_tab_id': 8, 'attachments': [dict(attachment, id='page-' + name, name=name)]}
        different_page = url.replace('businessId=1', 'businessId=2')
        other = {**current, 'url': different_page, 'attachments': [dict(current['attachments'][0], url=different_page)]}
        self.assertEqual(self.call('refresh_sources', job_id=job_id, operation_id='different-project',
                                   snapshot=other)['reason_code'], 'snapshot_changed')
        self.assertEqual(self.call('refresh_sources', job_id=job_id, operation_id='ambiguous-filename',
                                   snapshot={**current, 'attachments': current['attachments'] * 2})['reason_code'],
                         'snapshot_changed')
        self.assertEqual(self.call('refresh_sources', job_id=job_id, operation_id='repair',
                                   snapshot=current)['outcome'], 'completed')
        self.assertEqual(self.service.state.task_get(task['task_id'])['relative_path'], task['relative_path'])
        self.assertEqual(self.call('resume', job_id=job_id, operation_id='retry')['outcome'], 'accepted')
        retry, = self.service.browser_poll()['tasks']
        self.assertNotEqual(task['attempt_id'], retry['attempt_id'])
        self.assertEqual((retry['name'], retry['page_tab_id']), (name, 8))
        self.assertTrue(retry['relative_path'].endswith('/' + name))
        path = self.service.downloads_root / retry['relative_path']
        path.parent.mkdir(parents=True)
        path.write_bytes(b'\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom')
        self.call('browser_result', task_id=retry['task_id'], download_id=1, path=str(path),
                  attempt_id=retry['attempt_id'], workspace_id=retry['workspace_id'], status='complete')
        result = self.service.run(job_id)
        self.assertTrue((Path(result['folder']) / 'attachments' / name).is_file())

    def test_attachment_start_timeout_allows_retry_including_previously_misclassified_jobs(self):
        for bug_id, error, legacy in (
            ('124', '浏览器未返回可确认来自原工单页面的下载，请检查 Chrome 下载记录', True),
            ('125', '等待浏览器启动附件下载超时，请检查 Chrome 下载记录后重试', False),
        ):
            with self.subTest(legacy=legacy):
                url = 'https://iwork.faw.cn/development/project/defect?businessId=1&entityId=' + bug_id
                attachment = {'id': 'page-video.mp4', 'name': 'video.mp4', 'url': url, 'page_click': True}
                job_id = self.service.capture({'bug_id': bug_id, 'url': url, 'page_tab_id': 7,
                                               'attachments': [attachment]})['job_id']
                self.service.run(job_id)
                task, = self.service.browser_poll()['tasks']
                self.call('browser_result', task_id=task['task_id'], attempt_id=task['attempt_id'],
                          workspace_id=task['workspace_id'], status='failed', error=error)
                self.service.run(job_id)
                job = self.service.state.get(job_id)
                candidate, = job['candidates']
                self.assertEqual(candidate['reason_code'], 'network_interrupted')
                if legacy:
                    candidate['reason_code'] = 'page_unavailable'
                    self.service.state.put(job)
                target, = self.call('job_detail', job_id=job_id)['targets']
                self.assertEqual((target['reason_code'], target['next_action']), ('network_interrupted', 'resume'))
                result = self.call('resume', job_id=job_id, operation_id='retry-' + bug_id)
                self.assertEqual(result['outcome'], 'accepted')
                retry, = self.service.browser_poll()['tasks']
                self.assertNotEqual(retry['attempt_id'], task['attempt_id'])
                self.service.cancel(job_id)

    def test_refresh_rebinds_same_attachment_after_ticket_content_changes(self):
        url = 'https://iwork.faw.cn/development/project/defect?businessId=1&entityId=123'
        attachment = {'id': 'page-video.mp4', 'name': 'video.mp4', 'url': url, 'page_click': True}
        snapshot = {'bug_id': '123', 'url': url, 'description': '原描述', 'page_tab_id': 7,
                    'attachments': [attachment], 'coverage': {'complete': True, 'gaps': []}}
        job_id = self.service.capture(snapshot)['job_id']
        self.service.run(job_id)
        task, = self.service.browser_poll()['tasks']
        self.call('browser_result', task_id=task['task_id'], attempt_id=task['attempt_id'],
                  workspace_id=task['workspace_id'], status='failed', error='请打开原工单页面后重试附件下载')
        self.service.run(job_id)
        self.assertEqual(self.call('resume', job_id=job_id, operation_id='page-closed')['reason_code'],
                         'page_unavailable')
        current = {**snapshot, 'page_tab_id': 8, 'description': '新描述', 'comments': [{'text': '新评论'}]}
        for operation_id, attachments in (
            ('removed', []), ('changed-id', [dict(attachment, id='other')]),
            ('duplicate', [attachment, attachment]),
        ):
            self.assertEqual(self.call('refresh_sources', job_id=job_id, operation_id=operation_id,
                                       snapshot={**current, 'attachments': attachments})['reason_code'],
                             'snapshot_changed')
        self.assertEqual(self.call('refresh_sources', job_id=job_id, operation_id='refresh-current',
                                   snapshot=current)['outcome'], 'completed')
        self.assertEqual(self.service.state.get(job_id)['snapshot']['description'], '原描述')
        self.assertEqual(self.call('resume', job_id=job_id, operation_id='retry-current')['outcome'], 'accepted')
        retry, = self.service.browser_poll()['tasks']
        self.assertNotEqual(retry['attempt_id'], task['attempt_id'])
        self.assertEqual((retry['name'], retry['page_tab_id']), ('video.mp4', 8))
