"""One scheduler per evidence root: claims queued jobs, supervises workers, reclaims slots."""

import fcntl
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
UNREGISTERED_WORKER = '调度器退出，工作进程未启动'


def timestamp():
    from datetime import datetime
    return datetime.now().astimezone().isoformat(timespec='seconds')


def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        # A killed child stays visible as a zombie until its parent reaps it.
        state = Path('/proc/%d/stat' % pid).read_text().rsplit(')', 1)[1].split()[0]
        return state != 'Z'
    except (OSError, IndexError):
        return True


def process_start(pid):
    try:
        return Path('/proc/%d/stat' % pid).read_text().rsplit(')', 1)[1].split()[19]
    except (OSError, IndexError):
        return None


class Scheduler:
    def __init__(self, service, max_workers=1, spawn=None):
        self.service = service
        self.state = service.state
        self.max_workers = max_workers
        self._spawn = spawn or self._default_spawn
        self._children = {}
        self._lock_file = None
        self._held = False
        self._running = False

    def _default_spawn(self, command, run):
        return subprocess.Popen(command, cwd=REPO, stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True)

    def worker_command(self, job_id, run_id):
        return [sys.executable, '-m', 'iwork_collector', '--root', str(self.service.root),
                '--downloads-root', str(self.service.downloads_root),
                'worker', '--run-id', run_id, job_id]

    def start(self):
        if self._held:
            return True
        lock_dir = self.service.root / '.iwork/locks'
        lock_dir.mkdir(parents=True, exist_ok=True)
        self._lock_file = (lock_dir / 'scheduler.lock').open('a')
        try:
            fcntl.flock(self._lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self._lock_file.close()
            self._lock_file = None
            return False
        self._held = True
        self._running = True
        return True

    def stop(self):
        # Workers are detached and keep running; only the scheduler lock is handed back.
        self._running = False
        for child in self._children.values():
            child.poll()
        if self._held:
            fcntl.flock(self._lock_file, fcntl.LOCK_UN)
            self._lock_file.close()
            self._lock_file = None
            self._held = False

    def _active_runs(self):
        return [run for run in self.state.runs() if run['state'] in ('starting', 'running')]

    def tick(self):
        self._reconcile()
        self.service.reconcile_cancellations()
        active = self._active_runs()
        active_bugs = set()
        for run in active:
            try:
                active_bugs.add(self.state.get(run['job_id'])['bug_id'])
            except ValueError:
                pass
        slots = self.max_workers - len(active)
        claimed = []
        for job_id in self.state.queued():
            if slots <= 0:
                break
            try:
                job = self.state.get(job_id)
            except ValueError:
                continue
            if job['bug_id'] in active_bugs:
                continue
            run = {'run_id': 'run_' + uuid.uuid4().hex, 'job_id': job_id, 'state': 'starting',
                   'started_at': timestamp(), 'heartbeat_at': timestamp()}
            with self.service._bug_lock(job['bug_id'], blocking=False) as free:
                if not free or not self.state.claim_job(run):
                    continue
            child = self._spawn(self.worker_command(job_id, run['run_id']), run)
            if child is not None:
                self._children[run['run_id']] = child
            active_bugs.add(job['bug_id'])
            slots -= 1
            claimed.append(job_id)
        return claimed

    def _reconcile(self):
        for run in self.state.runs():
            child = self._children.get(run['run_id'])
            if child is not None:
                code = child.poll()
                if code is None:
                    continue
                del self._children[run['run_id']]
                if run['state'] in ('starting', 'running'):
                    run.update(state='exited', exit_code=code, ended_at=timestamp(),
                               error=None if code == 0 else '工作进程退出')
                    self.state.run_put(run)
            if run['state'] in ('starting', 'running'):
                pid = run.get('pid')
                if pid and pid_alive(pid) and (not run.get('process_start') or
                                               process_start(pid) == run['process_start']):
                    continue
                if not pid and run['state'] == 'starting' and run['run_id'] not in self._children:
                    # Orphaned claim: the scheduler that claimed it exited before the
                    # worker registered. The current-run guard prevents double execution.
                    run.update(state='exited', exit_code=None, ended_at=timestamp(),
                               error=UNREGISTERED_WORKER)
                    if self.state.run_expire_unregistered(run):
                        self.service.reconcile_run(run)
                    continue
                if pid:
                    run.update(state='exited', exit_code=None, ended_at=timestamp(), error='工作进程退出')
                    self.state.run_put(run)
            self.service.reconcile_run(run)

    def wait_idle(self, timeout=30):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.tick()
            if (not self.state.queued() and not self._active_runs() and not self._children and
                    not self.service.pending_cancellations()):
                return True
            time.sleep(0.05)
        raise AssertionError('scheduler did not reach idle within %ss' % timeout)

    def run_forever(self):
        if not self.start():
            return False
        idle_exit = False
        try:
            while self._running:
                self.tick()
                if (self._children or self._active_runs() or self.state.queued() or
                        self.service.pending_cancellations()):
                    time.sleep(0.1)
                    continue
                self.tick()
                if (not self._children and not self._active_runs() and not self.state.queued() and
                        not self.service.pending_cancellations()):
                    idle_exit = True
                    return True
                time.sleep(0.1)
        finally:
            self.stop()
            if idle_exit and (self.state.queued() or self.service.pending_cancellations()):
                self.service.wake_scheduler()
