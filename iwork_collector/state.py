"""Private SQLite job state, shared safely by native hosts and worker processes."""

import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path


class State:
    def __init__(self, root):
        self.directory = Path(root) / '.iwork'
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.directory, 0o700)
        self.path = self.directory / 'state.sqlite'
        self.db = sqlite3.connect(self.path, timeout=30)
        self._writing = False
        os.chmod(self.path, 0o600)
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, fingerprint TEXT, bug_id TEXT, data TEXT)')
        self.db.execute('CREATE TABLE IF NOT EXISTS browser_tasks (id TEXT PRIMARY KEY, job_id TEXT, data TEXT)')
        self.db.execute('CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, job_id TEXT, data TEXT)')
        self.db.execute('CREATE TABLE IF NOT EXISTS operations (id TEXT PRIMARY KEY, job_id TEXT, data TEXT)')
        self.db.execute('CREATE TABLE IF NOT EXISTS queue (seq INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT UNIQUE)')
        self.db.execute('CREATE TABLE IF NOT EXISTS browser_revocations (attempt_key TEXT PRIMARY KEY, job_id TEXT, data TEXT)')
        self.db.commit()

    def close(self):
        self.db.close()

    @contextmanager
    def write(self):
        if self._writing:
            yield
            return
        self.db.execute('BEGIN IMMEDIATE')
        self._writing = True
        try:
            with self.db:
                yield
        finally:
            self._writing = False

    def _commit(self):
        if not self._writing:
            self.db.commit()

    def put(self, job, control=False):
        with self.write():
            row = self.db.execute('SELECT data FROM jobs WHERE id=?', (job['job_id'],)).fetchone()
            current = json.loads(row[0]) if row else {}
            stored = dict(job)
            if current and not control:
                for field in ('archived_at', 'pending_retry', 'delete_operation_id'):
                    if field in current:
                        stored[field] = current[field]
                    else:
                        stored.pop(field, None)
                if current.get('cancel_requested'):
                    stored.update(status='cancelling', cancel_requested=True,
                                  cancel_operation_id=current.get('cancel_operation_id'),
                                  cancel_requested_at=current.get('cancel_requested_at'))
            revision = current.get('revision', 0)
            if any(stored.get(field) != current.get(field) for field in
                   ('status', 'archived_at', 'blocking_reason', 'blocking_code', 'candidates', 'workspace_deleted')):
                revision += 1
            stored['revision'] = job['revision'] = revision
            self.db.execute('INSERT INTO jobs VALUES (?,?,?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data',
                            (job['job_id'], job['fingerprint'], job['bug_id'], json.dumps(stored, ensure_ascii=False)))

    def get(self, job_id):
        row = self.db.execute('SELECT data FROM jobs WHERE id=?', (job_id,)).fetchone()
        if not row:
            raise ValueError('找不到采集任务')
        return json.loads(row[0])

    def find(self, digest):
        row = self.db.execute("SELECT data FROM jobs WHERE fingerprint=? AND "
                              "COALESCE(json_extract(data,'$.workspace_deleted'),0)=0 "
                              "ORDER BY json_extract(data,'$.archived_at') IS NOT NULL, rowid DESC LIMIT 1",
                              (digest,)).fetchone()
        return json.loads(row[0]) if row else None

    def jobs(self):
        return [json.loads(row[0]) for row in self.db.execute('SELECT data FROM jobs ORDER BY rowid DESC')]

    def latest_for_bug(self, bug_id, digest):
        row = self.db.execute("SELECT data FROM jobs WHERE bug_id=? ORDER BY "
                              "COALESCE(json_extract(data,'$.workspace_deleted'),0), "
                              "json_extract(data,'$.archived_at') IS NOT NULL, fingerprint=? DESC, rowid DESC LIMIT 1",
                              (bug_id, digest)).fetchone()
        return json.loads(row[0]) if row else None

    def delete_job(self, job_id, operation):
        with self.write():
            self.dequeue(job_id)
            self.db.execute('DELETE FROM browser_tasks WHERE job_id=?', (job_id,))
            self.db.execute('DELETE FROM runs WHERE job_id=?', (job_id,))
            self.db.execute("DELETE FROM operations WHERE job_id=? AND json_extract(data,'$.action')!='delete'",
                            (job_id,))
            self.db.execute('DELETE FROM jobs WHERE id=?', (job_id,))
            self.operation_put(operation)

    def was_deleted(self, fingerprint):
        return bool(self.db.execute("SELECT 1 FROM operations WHERE json_extract(data,'$.deleted_fingerprint')=? "
                                    "LIMIT 1", (fingerprint,)).fetchone())

    def deleted_job_ids(self):
        return [row[0] for row in self.db.execute("SELECT json_extract(data,'$.deleted_job_id') FROM operations "
                                                 "WHERE json_extract(data,'$.deleted_job_id') IS NOT NULL")]

    def task_put(self, task):
        self.db.execute('INSERT INTO browser_tasks VALUES (?,?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data',
                        (task['task_id'], task['job_id'], json.dumps(task, ensure_ascii=False)))
        self._commit()

    def task_accept_receipt(self, previous, task, enqueue=False):
        with self.write():
            try:
                job = self.get(task['job_id'])
            except ValueError:
                return False
            if job.get('archived_at') or job.get('cancel_requested') or job['status'] == 'cancelled':
                return False
            changed = self.db.execute('UPDATE browser_tasks SET data=? WHERE id=? AND json(data)=json(?)',
                                      (json.dumps(task, ensure_ascii=False), task['task_id'],
                                       json.dumps(previous, ensure_ascii=False))).rowcount
            if changed and previous['status'] != task['status']:
                self._bump_revision(task['job_id'])
            if changed and enqueue:
                self.db.execute('INSERT OR IGNORE INTO queue (job_id) VALUES (?)', (task['job_id'],))
        return bool(changed)

    def revoke_browser_tasks(self, job_id):
        with self.write():
            for task in self.tasks(job_id):
                if task['status'] in ('pending', 'started') and (task.get('dispatched') or task['status'] == 'started'):
                    self.db.execute('INSERT OR IGNORE INTO browser_revocations VALUES (?,?,?)',
                                    (self.revocation_key(task), job_id, json.dumps({
                                        field: task[field] for field in ('task_id', 'attempt_id', 'workspace_id',
                                                                        'download_id', 'relative_path') if field in task
                                    }, ensure_ascii=False)))
            self.db.execute("UPDATE browser_tasks SET data=json_set(data,'$.status','revoked','$.error',?) "
                            "WHERE job_id=? AND json_extract(data,'$.status') IN ('pending','started')",
                            ('用户取消采集', job_id))

    @staticmethod
    def revocation_key(task):
        return json.dumps([task['task_id'], task.get('attempt_id'), task.get('workspace_id')])

    def revocations(self, job_id=None):
        rows = self.db.execute('SELECT data FROM browser_revocations' + (' WHERE job_id=?' if job_id else ''),
                               (job_id,) if job_id else ())
        return [json.loads(row[0]) for row in rows]

    def revocation(self, task):
        row = self.db.execute('SELECT job_id,data FROM browser_revocations WHERE attempt_key=?',
                              (self.revocation_key(task),)).fetchone()
        return dict(json.loads(row[1]), job_id=row[0]) if row else None

    def acknowledge_revocation(self, task):
        with self.write():
            key = self.revocation_key(task)
            row = self.db.execute('SELECT job_id FROM browser_revocations WHERE attempt_key=?', (key,)).fetchone()
            if row:
                self.db.execute('DELETE FROM browser_revocations WHERE attempt_key=?', (key,))
                self._bump_revision(row[0])

    def _bump_revision(self, job_id):
        self.db.execute("UPDATE jobs SET data=json_set(data,'$.revision',"
                        "COALESCE(json_extract(data,'$.revision'),0)+1) WHERE id=?", (job_id,))

    def task_get(self, task_id):
        row = self.db.execute('SELECT data FROM browser_tasks WHERE id=?', (task_id,)).fetchone()
        if not row:
            raise ValueError('未登记的浏览器下载任务')
        return json.loads(row[0])

    def tasks(self, job_id=None):
        rows = self.db.execute('SELECT data FROM browser_tasks' + (' WHERE job_id=?' if job_id else ''),
                               (job_id,) if job_id else ())
        return [json.loads(row[0]) for row in rows]

    def run_put(self, run):
        self.db.execute('INSERT INTO runs SELECT ?,id,? FROM jobs WHERE id=? '
                        'ON CONFLICT(id) DO UPDATE SET data=excluded.data',
                        (run['run_id'], json.dumps(run, ensure_ascii=False), run['job_id']))
        self._commit()

    def run_get(self, run_id):
        row = self.db.execute('SELECT data FROM runs WHERE id=?', (run_id,)).fetchone()
        if not row:
            raise ValueError('未登记的执行批次')
        return json.loads(row[0])

    def run_register(self, run_id, job_id, pid, now, process_start=None):
        with self.write():
            job = self.get(job_id)
            if (job.get('archived_at') or job.get('cancel_requested') or
                    (job['status'] == 'cancelled' and not job.get('pending_retry'))):
                return False
            changed = self.db.execute("UPDATE runs SET data=json_set(data,'$.state','running','$.pid',?,"
                                      "'$.heartbeat_at',?,'$.process_start',?) WHERE id=? AND job_id=? "
                                      "AND json_extract(data,'$.state')='starting'",
                                      (pid, now, process_start, run_id, job_id)).rowcount
        return bool(changed)

    def run_expire_unregistered(self, run):
        with self.write():
            changed = self.db.execute("UPDATE runs SET data=? WHERE id=? AND json_extract(data,'$.state')='starting' "
                                      "AND json_extract(data,'$.pid') IS NULL",
                                      (json.dumps(run, ensure_ascii=False), run['run_id'])).rowcount
        return bool(changed)

    def runs(self, job_id=None):
        rows = self.db.execute('SELECT data FROM runs' + (' WHERE job_id=?' if job_id else '') + ' ORDER BY rowid',
                               (job_id,) if job_id else ())
        return [json.loads(row[0]) for row in rows]

    def current_runs_for_recovery(self, unregistered_error):
        rows = self.db.execute(
            "SELECT runs.data,jobs.data FROM runs JOIN jobs ON runs.job_id=jobs.id "
            "WHERE runs.id=json_extract(jobs.data,'$.current_run_id') "
            "AND json_extract(jobs.data,'$.archived_at') IS NULL "
            "AND (json_extract(runs.data,'$.state') IN ('starting','running') "
            "OR (json_extract(runs.data,'$.state')='exited' AND json_extract(runs.data,'$.error')=?))",
            (unregistered_error,))
        return [(json.loads(run), json.loads(job)) for run, job in rows]

    def run_heartbeat(self, run_id, progress=False):
        from datetime import datetime
        now = datetime.now().astimezone().isoformat(timespec='seconds')
        if progress:
            self.db.execute("UPDATE runs SET data=json_set(data,'$.heartbeat_at',?,'$.last_progress_at',?) "
                            "WHERE id=? AND json_extract(data,'$.state')='running'", (now, now, run_id))
        else:
            self.db.execute("UPDATE runs SET data=json_set(data,'$.heartbeat_at',?) "
                            "WHERE id=? AND json_extract(data,'$.state')='running'", (now, run_id))
        self.db.commit()

    def operation_put(self, operation):
        self.db.execute('INSERT INTO operations VALUES (?,?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data',
                        (operation['operation_id'], operation['job_id'], json.dumps(operation, ensure_ascii=False)))
        self._commit()

    def operation_get(self, operation_id):
        row = self.db.execute('SELECT data FROM operations WHERE id=?', (operation_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def accepted_operations(self, job_id, action):
        rows = self.db.execute("SELECT data FROM operations WHERE job_id=? AND json_extract(data,'$.action')=? "
                               "AND json_extract(data,'$.outcome')='accepted'", (job_id, action))
        return [json.loads(row[0]) for row in rows]

    def enqueue(self, job_id):
        self.db.execute("INSERT OR IGNORE INTO queue (job_id) SELECT id FROM jobs WHERE id=? AND "
                        "json_extract(data,'$.archived_at') IS NULL AND "
                        "COALESCE(json_extract(data,'$.cancel_requested'),0)=0 AND "
                        "(json_extract(data,'$.status') NOT IN ('cancelled','cancelling') OR "
                        "json_extract(data,'$.pending_retry') IS NOT NULL)", (job_id,))
        self._commit()

    def dequeue(self, job_id):
        self.db.execute('DELETE FROM queue WHERE job_id=?', (job_id,))
        self._commit()

    def claim_job(self, run):
        job_id = run['job_id']
        with self.write():
            if not self.db.execute('DELETE FROM queue WHERE job_id=?', (job_id,)).rowcount:
                return False
            job = self.get(job_id)
            if (job.get('archived_at') or job.get('cancel_requested') or
                    (job['status'] in ('ready', 'partial', 'cancelled', 'cancelling', 'failed') and
                     not job.get('pending_retry'))):
                return False
            self.db.execute('INSERT INTO runs VALUES (?,?,?)',
                            (run['run_id'], job_id, json.dumps(run, ensure_ascii=False)))
            self.db.execute("UPDATE jobs SET data=json_set(data,'$.current_run_id',?,'$.updated_at',?) WHERE id=?",
                            (run['run_id'], run['started_at'], job_id))
        return True

    def queued(self):
        return [row[0] for row in self.db.execute('SELECT job_id FROM queue ORDER BY seq')]
