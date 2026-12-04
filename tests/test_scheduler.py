"""Unified scheduler, run identity and crash recovery with synthetic local jobs."""

import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from iwork_collector import cli
from iwork_collector.scheduler import Scheduler
from iwork_collector.service import Service

REPO = Path(__file__).resolve().parent.parent


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='iwork-scheduler-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'space'
        self.downloads = Path(self.temp.name) / 'Downloads'
        self.downloads.mkdir()
        self.service = Service(self.root, downloads_root=self.downloads, auto_wake=False)
        self.addCleanup(self.service.close)

    def local_snapshot(self, bug_id, name='日志.txt'):
        source = Path(self.temp.name) / ('src-' + bug_id + '-' + name)
        source.write_text('evidence for ' + bug_id, encoding='utf-8')
        return {'bug_id': bug_id, 'title': '测试', 'description': '正文',
                'coverage': {'complete': True, 'gaps': []},
                'attachments': [{'id': 'a', 'name': name, 'local_path': str(source), 'transport': 'local'}]}

    def slow_dws_snapshot(self, bug_id):
        config = self.root / '.iwork/config.json'
        config.parent.mkdir(parents=True, exist_ok=True)
        fake = Path(self.temp.name) / 'fake-dws'
        fake.write_text('#!/bin/sh\nsleep 30\nexit 1\n')
        fake.chmod(0o755)
        config.write_text(json.dumps({'dws_executable': str(fake)}))
        return {'bug_id': bug_id, 'title': '测试', 'description': '日志见【测试群】钉钉群',
                'coverage': {'complete': True, 'gaps': []}}

    def capture(self, bug_id, **kwargs):
        return self.service.capture(self.local_snapshot(bug_id, **kwargs), trusted=True)

    def scheduler(self, **kwargs):
        scheduler = Scheduler(self.service, **kwargs)
        self.addCleanup(scheduler.stop)
        return scheduler

    def drive(self, scheduler, predicate, timeout=15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            scheduler.tick()
            result = predicate()
            if result:
                return result
            time.sleep(0.05)
        raise AssertionError('condition not reached within %ss' % timeout)

    def test_capture_enqueues_and_one_worker_processes_three_tickets_in_order(self):
        first = self.capture('101')
        second = self.capture('102')
        third = self.capture('103')
        self.assertEqual(self.service.state.queued(), [first['job_id'], second['job_id'], third['job_id']])
        scheduler = self.scheduler()
        self.assertTrue(scheduler.start())
        scheduler.wait_idle(timeout=30)
        for summary in (first, second, third):
            job = self.service.state.get(summary['job_id'])
            self.assertEqual(job['status'], 'ready', job['job_id'])
        self.assertEqual(self.service.state.queued(), [])
        runs = self.service.state.runs()
        self.assertEqual(len(runs), 3)
        self.assertTrue(all(run['state'] == 'exited' and run['exit_code'] == 0 for run in runs))

    def test_second_scheduler_cannot_start_while_first_holds_the_lock(self):
        first = self.scheduler()
        self.assertTrue(first.start())
        second = Scheduler(self.service)
        self.addCleanup(second.stop)
        self.assertFalse(second.start())

    def test_same_bug_serializes_while_other_bug_fills_the_slot(self):
        scheduler = self.scheduler()
        self.assertTrue(scheduler.start())
        slow = self.service.capture(self.slow_dws_snapshot('201'))
        other = self.capture('202')
        same_bug = self.service.capture(self.local_snapshot('201', name='第二份.txt'), trusted=True)
        job = self.drive(scheduler, lambda: (lambda j: j if j['status'] == 'processing' and j.get('current_run_id') else None)(
            self.service.state.get(slow['job_id'])))
        run = self.drive(scheduler, lambda: (lambda r: r if r.get('pid') else None)(
            self.service.state.run_get(job['current_run_id'])))
        # The same-bug follower must not start while the first job holds the bug.
        self.assertIn(self.service.state.get(same_bug['job_id'])['status'], ('captured', 'queued'))
        self.assertIn(self.service.state.get(other['job_id'])['status'], ('captured', 'queued'))
        os.kill(run['pid'], signal.SIGKILL)
        self.drive(scheduler, lambda: self.service.state.get(other['job_id'])['status'] == 'ready', timeout=30)
        self.drive(scheduler, lambda: self.service.state.get(same_bug['job_id'])['status'] == 'ready', timeout=30)
        self.assertEqual(self.service.state.get(slow['job_id'])['status'], 'interrupted')

    def test_worker_registers_pid_heartbeat_and_only_current_run_writes(self):
        scheduler = self.scheduler()
        self.assertTrue(scheduler.start())
        captured = self.service.capture(self.slow_dws_snapshot('301'))
        job = self.drive(scheduler, lambda: (lambda j: j if j['status'] == 'processing' and j.get('current_run_id') else None)(
            self.service.state.get(captured['job_id'])))
        run = self.drive(scheduler, lambda: (lambda r: r if r.get('pid') else None)(
            self.service.state.run_get(job['current_run_id'])))
        self.assertEqual(run['job_id'], job['job_id'])
        self.assertEqual(run['state'], 'running')
        os.kill(run['pid'], 0)
        first_heartbeat = run['heartbeat_at']
        self.drive(scheduler, lambda: self.service.state.run_get(run['run_id'])['heartbeat_at'] != first_heartbeat
                   or self.service.state.run_get(run['run_id']).get('last_progress_at'), timeout=10)
        os.kill(run['pid'], signal.SIGKILL)
        self.drive(scheduler, lambda: self.service.state.get(captured['job_id'])['status'] == 'interrupted', timeout=30)

    def test_killed_worker_marks_interrupted_and_queue_recovers_the_slot(self):
        scheduler = self.scheduler()
        self.assertTrue(scheduler.start())
        slow = self.service.capture(self.slow_dws_snapshot('401'))
        nxt = self.capture('402')
        job = self.drive(scheduler, lambda: (lambda j: j if j['status'] == 'processing' and j.get('current_run_id') else None)(
            self.service.state.get(slow['job_id'])))
        run = self.drive(scheduler, lambda: (lambda r: r if r.get('pid') else None)(
            self.service.state.run_get(job['current_run_id'])))
        os.kill(run['pid'], signal.SIGKILL)
        self.drive(scheduler, lambda: self.service.state.get(nxt['job_id'])['status'] == 'ready', timeout=30)
        interrupted = self.service.state.get(slow['job_id'])
        self.assertEqual(interrupted['status'], 'interrupted')
        self.assertTrue(interrupted['blocking_reason'])
        self.assertIn('resume', self.service.summary(interrupted)['available_actions'])
        exited = self.service.state.run_get(run['run_id'])
        self.assertEqual(exited['state'], 'exited')

    def test_scheduler_exit_before_worker_start_requeues_without_double_execution(self):
        captured = self.capture('501')
        spawned = []
        scheduler = self.scheduler(spawn=lambda command, run: spawned.append(run['run_id']))
        self.assertTrue(scheduler.start())
        scheduler.tick()
        self.assertEqual(len(spawned), 1)
        job = self.service.state.get(captured['job_id'])
        self.assertEqual(job['current_run_id'], spawned[0])
        scheduler.stop()  # scheduler dies after claim, before the worker registers
        replacement = Scheduler(self.service)
        self.addCleanup(replacement.stop)
        self.assertTrue(replacement.start())
        replacement.wait_idle(timeout=30)
        self.assertEqual(self.service.state.get(captured['job_id'])['status'], 'ready')
        successful = [run for run in self.service.state.runs(captured['job_id'])
                      if run['state'] == 'exited' and run.get('exit_code') == 0]
        self.assertEqual(len(successful), 1)

    def test_scheduler_restart_preserves_claimed_browser_receipts(self):
        for bug_id, receipt in (('502', 'complete'), ('503', 'failed')):
            with self.subTest(receipt=receipt):
                captured = self.service.capture({'bug_id': bug_id, 'coverage': {'complete': True, 'gaps': []},
                    'attachments': [{'id': 'attachment', 'name': 'original.txt', 'url': 'https://example.test/a'}]})
                job_id = captured['job_id']
                self.assertEqual(self.service.run(job_id)['status'], 'waiting_browser')
                task, = self.service.browser_poll()['tasks']
                original = self.downloads / task['relative_path']
                original.parent.mkdir(parents=True)
                if receipt == 'complete':
                    original.write_text('browser evidence')
                self.service.browser_result(task['task_id'], receipt, attempt_id=task['attempt_id'],
                                            workspace_id=task['workspace_id'], download_id=1,
                                            path=str(original), error='network interrupted')
                starting = self.scheduler(spawn=lambda command, run: None)
                self.assertTrue(starting.start())
                self.assertEqual(starting.tick(), [job_id])
                self.assertEqual(self.service.state.queued(), [])
                starting.stop()

                replacement = self.scheduler()
                self.assertTrue(replacement.start())
                replacement.wait_idle()
                replacement.stop()
                job = self.service.state.get(job_id)
                self.assertEqual(job['status'], 'ready' if receipt == 'complete' else 'partial')
                self.assertEqual(len(self.service.state.runs(job_id)), 2)
                if receipt == 'complete':
                    self.assertEqual((Path(job['folder']) / 'attachments/original.txt').read_text(),
                                     'browser evidence')
                    self.assertFalse(original.exists())

    def test_scheduler_recovers_retry_after_unregistered_claim_was_marked_exited(self):
        captured = self.capture('504')
        job_id = captured['job_id']
        with patch('iwork_collector.service.shutil.copy2', side_effect=OSError('temporary copy failure')):
            self.assertEqual(self.service.run(job_id)['status'], 'partial')
        with self.service._bug_lock('504'):
            self.assertEqual(self.service.resume(job_id, operation_id='retry-crash')['outcome'], 'accepted')
        run = {'run_id': 'run_expired', 'job_id': job_id, 'state': 'starting', 'started_at': 'start'}
        self.assertTrue(self.service.state.claim_job(run))
        run.update(state='exited', exit_code=None, error='调度器退出，工作进程未启动')
        self.assertTrue(self.service.state.run_expire_unregistered(run))

        scheduler = self.scheduler()
        self.assertTrue(scheduler.start())
        with patch.object(self.service, 'auto_wake', True), \
                patch.object(self.service, 'wake_scheduler', side_effect=scheduler.wait_idle) as wake:
            self.service.dispatch('browser_poll', {})
            self.service.dispatch('browser_poll', {})
        wake.assert_called_once_with()
        self.assertEqual(self.service.state.get(job_id)['status'], 'ready')
        self.assertEqual(self.service.operation_status('retry-crash')['outcome'], 'completed')

    def test_scheduler_exit_after_worker_start_adopts_the_live_run(self):
        first = self.scheduler()
        self.assertTrue(first.start())
        captured = self.service.capture(self.slow_dws_snapshot('601'))
        job = self.drive(first, lambda: (lambda j: j if j['status'] == 'processing' and j.get('current_run_id') else None)(
            self.service.state.get(captured['job_id'])))
        run = self.drive(first, lambda: (lambda r: r if r.get('pid') else None)(
            self.service.state.run_get(job['current_run_id'])))
        first.stop()  # scheduler exits while its worker keeps running
        second = Scheduler(self.service)
        self.addCleanup(second.stop)
        self.assertTrue(second.start())
        second.tick()
        self.assertEqual(len(self.service.state.runs(captured['job_id'])), 1)
        self.assertEqual(self.service.state.get(captured['job_id'])['status'], 'processing')
        os.kill(run['pid'], signal.SIGKILL)
        self.drive(second, lambda: self.service.state.get(captured['job_id'])['status'] == 'interrupted', timeout=15)

    def test_summary_reports_interrupted_for_an_exited_run_without_scheduler(self):
        captured = self.capture('701')
        job = self.service.state.get(captured['job_id'])
        job['status'] = 'processing'
        job['current_run_id'] = 'run_dead'
        self.service.state.put(job)
        self.service.state.run_put({'run_id': 'run_dead', 'job_id': job['job_id'], 'state': 'exited',
                                    'pid': 999999999, 'exit_code': -9, 'started_at': 'x', 'heartbeat_at': 'x'})
        summary = self.service.summary(self.service.state.get(job['job_id']))
        self.assertEqual(summary['status'], 'interrupted')
        self.assertTrue(summary['blocking_reason'])
        self.assertEqual(self.service.state.get(job['job_id'])['status'], 'interrupted')

    def test_worker_records_nonzero_exit_for_unexpected_exception_types(self):
        captured = self.capture('901')
        self.service.state.run_put({'run_id': 'run_crash', 'job_id': captured['job_id'], 'state': 'running',
                                    'pid': os.getpid(), 'started_at': 'x', 'heartbeat_at': 'x'})
        with patch.object(Service, 'run', side_effect=TypeError('unexpected')):
            with self.assertRaises(TypeError):
                cli.main(['--root', str(self.root), '--downloads-root', str(self.downloads),
                          'worker', '--run-id', 'run_crash', captured['job_id']])
        run = self.service.state.run_get('run_crash')
        self.assertEqual(run['state'], 'exited')
        self.assertEqual(run['exit_code'], 1)

    def test_cli_collect_enqueues_and_waits_for_a_stable_result(self):
        snapshot = Path(self.temp.name) / 'snapshot.json'
        snapshot.write_text(json.dumps(self.local_snapshot('801')), encoding='utf-8')
        completed = subprocess.run(
            [sys.executable, '-m', 'iwork_collector', '--root', str(self.root),
             '--downloads-root', str(self.downloads), 'collect', str(snapshot), '--allow-local'],
            cwd=REPO, capture_output=True, text=True, timeout=60)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        result = json.loads(completed.stdout)
        self.assertEqual(result['status'], 'ready')
        self.assertTrue((Path(result['folder']) / 'attachments/日志.txt').is_file())


    def test_claim_rolls_back_queue_and_run_when_job_update_fails(self):
        job_id = self.capture('104')['job_id']
        scheduler = self.scheduler()
        self.assertTrue(scheduler.start())
        self.service.state.db.execute("CREATE TEMP TRIGGER fail_claim BEFORE UPDATE ON jobs "
                                      "BEGIN SELECT RAISE(ABORT, 'interrupted claim'); END")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'interrupted claim'):
            scheduler.tick()
        self.assertEqual(self.service.state.queued(), [job_id])
        self.assertEqual(self.service.state.runs(job_id), [])
        self.assertIsNone(self.service.state.get(job_id).get('current_run_id'))
        self.service.state.db.execute('DROP TRIGGER fail_claim')
        scheduler.wait_idle()
        self.assertEqual(self.service.state.get(job_id)['status'], 'ready')

    def test_scheduler_wakes_again_for_work_enqueued_during_idle_exit(self):
        scheduler = self.scheduler()
        stop = scheduler.stop

        def enqueue_before_unlock():
            self.capture('105')
            stop()

        with patch.object(scheduler, 'stop', side_effect=enqueue_before_unlock), \
                patch.object(self.service, 'wake_scheduler') as wake:
            self.assertTrue(scheduler.run_forever())
        wake.assert_called_once_with()
        scheduler = self.scheduler()
        self.assertTrue(scheduler.start())
        scheduler.wait_idle()
        self.assertEqual(self.service.state.jobs()[0]['status'], 'ready')


if __name__ == '__main__':
    unittest.main()

