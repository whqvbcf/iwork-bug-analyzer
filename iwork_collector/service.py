"""Durable collection orchestration; native hosts can reconnect without a socket."""

import contextlib
import errno
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, time as dtime
from pathlib import Path
from urllib.parse import urlsplit

from . import __version__
from .archives import process_file, check_disk_space
from .discovery import LOG_ID, discover, key, ordered_targets
from .downloads import download_http
from .dws import DwsClient
from .images import inspect_image
from .layout import compact_single_files, cleanup_single_files, update_paths
from .models import fingerprint, normalize_snapshot, redact
from .report import write_report
from .recovery import recover_archive
from .scheduler import UNREGISTERED_WORKER, pid_alive, process_start
from .state import State
from .storage import Workspace, atomic_json, sha256_file, validate_name
from .vehiclelogs import collect_vehicle_logs


def timestamp():
    return datetime.now().astimezone().isoformat(timespec='seconds')


class WorkerCancelled(Exception):
    """Raised inside a worker when its job has a persisted cancel request."""


class BrowserHandoffRejected(ValueError):
    """The receipt names a file that cannot be accepted as evidence."""


LEGACY_RECOVERY_CATALOG = Path(__file__).resolve().parent.parent / '.iwork/recovery-cache.json'
LEGACY_ATTACHMENT_LABEL = re.compile(
    r'(?P<name>.+?)\s+\|\s+[^|]+?\s+\|\s+\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}'
    r'\s+\|\s+\d+(?:\.\d+)?\s*(?:B|[KMGT]i?B)', re.I)
LEGACY_ATTACHMENT_TIMEOUT = '浏览器未返回可确认来自原工单页面的下载'
TITLE_URL = re.compile(r'https?://[^\s<>"]+', re.IGNORECASE)

ACTIVE_JOB_STATUSES = {'processing', 'captured', 'queued', 'waiting_browser',
                       'interrupted', 'blocked', 'cancelling'}


class Service:
    def __init__(self, root=None, downloads_root=None, auto_wake=True):
        self.root = Path(root or Path.home() / 'iwork_space').expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.auto_wake = auto_wake
        self.workspace = Workspace(self.root)
        self.state = State(self.root)
        identity_path = self.root / '.iwork/workspace.json'
        if identity_path.exists():
            self.workspace_id = json.loads(identity_path.read_text())['workspace_id']
        else:
            self.workspace_id = uuid.uuid4().hex
            atomic_json(identity_path, {'schema_version': 1, 'workspace_id': self.workspace_id})
        config_path = self.root / '.iwork/config.json'
        self.config = json.loads(config_path.read_text()) if config_path.exists() else {}
        self.recovery_catalog = Path(self.config.get('recovery_catalog') or
            self.root / '.iwork/recovery/catalog.json').expanduser()
        if not self.config.get('recovery_catalog'):
            self._import_legacy_recovery_catalog()
        self.downloads_root = Path(downloads_root or self.config.get('downloads_root') or Path.home() / 'Downloads').expanduser().resolve()
        self.dws = DwsClient(executable=self.config.get('dws_executable', 'dws'),
                             profile=self.config.get('dws_profile'))
        self._migrate_bug_folders()
        try:
            self._prune_browser_directories()
        except (OSError, ValueError):
            # A later worker retries cleanup and reports permission/path failures.
            pass

    def close(self):
        self.state.close()

    def _import_legacy_recovery_catalog(self):
        """Upgrade: reuse the old source-checkout index without deleting it.

        Only the schema-validated reference document is copied into the evidence
        root; each entry's source, size and hash are still verified at reuse time.
        The legacy file is preserved until the new index is confirmed.
        """
        if self.recovery_catalog.exists() or not LEGACY_RECOVERY_CATALOG.is_file():
            return
        try:
            document = json.loads(LEGACY_RECOVERY_CATALOG.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return
        if document.get('schema_version') != 1 or not isinstance(document.get('entries'), list):
            return
        self.recovery_catalog.parent.mkdir(parents=True, exist_ok=True)
        atomic_json(self.recovery_catalog, document)

    def _migrate_bug_folders(self):
        legacy_ids = {job['bug_id'] for job in self.state.jobs()
                      if re.fullmatch(r'bug_' + re.escape(job['bug_id']) + r'_[0-9]{6}',
                                      Path(job['folder']).name)}
        for bug_id in legacy_ids:
            with self._bug_lock(bug_id):
                jobs = [job for job in self.state.jobs() if job['bug_id'] == bug_id]
                if any(Path(job['folder']).parent != self.root for job in jobs):
                    raise ValueError('Bug folder migration must remain inside the workspace')
                folder = self.workspace.bug_dir(bug_id)
                for job in jobs:
                    if job['folder'] != str(folder):
                        job['folder'] = str(folder)
                        self.state.put(job)

    def _prune_browser_directories(self):
        """Only remove empty collector directories; leave downloads and user files alone."""
        managed = self.downloads_root / 'iwork-collector'
        if managed.is_symlink() or any(parent.is_symlink() for parent in managed.parents):
            raise ValueError('浏览器中转目录不接受符号链接')
        if not managed.is_dir():
            return
        active = {self.downloads_root / task['relative_path'] for task in self.state.tasks()
                  if task['status'] in ('pending', 'started')}
        active_dirs = {path.parent for path in active}
        def prune(path):
            if path.is_symlink() or not path.is_dir():
                return
            for child in list(path.iterdir()):
                prune(child)
            # Keep the directory a pending/started download will land in; its
            # ancestors stay non-empty so they survive the empty-dir sweep.
            if path in active_dirs:
                return
            try:
                path.rmdir()
            except OSError as exc:
                if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST, errno.ENOENT):
                    raise
        prune(managed)

    def summary(self, job):
        run = None
        if job.get('current_run_id'):
            try:
                run = self.state.run_get(job['current_run_id'])
            except ValueError:
                run = None
            if run and job['status'] == 'processing':
                self.reconcile_run(run)
                job = self.state.get(job['job_id'])
        targets = list(ordered_targets(job.get('candidates', [])).values())
        progress = {'phase': {'ready': 'complete', 'captured': 'queued', 'interrupted': 'interrupted',
                              'cancelling': 'cancelling', 'blocked': 'blocked'}.get(job['status'], job['status']),
                    'total': len(targets),
                    'completed': sum(any(c['state'] == 'done' for c in group) for group in targets),
                    'failed': sum(all(c['state'] in ('failed', 'skipped') for c in group) for group in targets)}
        if job['status'] == 'processing':
            path = self.workspace._safe(self.root / '.iwork/progress' / (job['job_id'] + '.json'))
            if path.is_file():
                activity = json.loads(path.read_text())
                progress.update(activity)
        blocking = job.get('blocking_reason', '')
        if job['status'] == 'processing' and run and run.get('pid') and pid_alive(run['pid']):
            last = run.get('last_progress_at') or run.get('heartbeat_at')
            budget = {'searching': 600, 'downloading': 1800, 'extracting': 1800, 'verifying': 900}.get(progress.get('phase'), 900)
            if last:
                try:
                    elapsed = (datetime.now().astimezone() - datetime.fromisoformat(last)).total_seconds()
                    if elapsed > budget:
                        blocking = '长时间无进展：%s 阶段已超过 %d 秒' % (progress.get('phase'), budget)
                except ValueError:
                    pass
        title = job.get('snapshot', {}).get('title', '')
        return {'job_id': job['job_id'], 'bug_id': job['bug_id'], 'status': job['status'],
                'title': redact(TITLE_URL.sub('[链接]', title))[:160],
                'folder': job['folder'], 'report_path': str(Path(job['folder']) / 'bugreport.md'),
                'gaps': redact(list(dict.fromkeys(job['gaps']))),
                'waiting_count': sum(t['status'] in ('pending', 'started') for t in self.state.tasks(job['job_id'])),
                'updated_at': job['updated_at'], 'revision': job.get('revision', 0), 'progress': progress,
                'last_progress_at': (run or {}).get('last_progress_at') or job.get('last_progress_at', ''),
                'blocking_reason': blocking, 'available_actions': self._actions(job),
                'archived_at': job.get('archived_at'), 'workspace_deleted': bool(job.get('workspace_deleted')),
                'previous_job_id': job.get('previous_job_id'),
                'delete_pending': bool(job.get('delete_operation_id')),
                'browser_cleanup_pending': bool(self.state.revocations(job['job_id']))}

    def _actions(self, job):
        status = job['status']
        if job.get('delete_operation_id'):
            return []
        if job.get('archived_at'):
            return ['unarchive']
        if status == 'cancelling' or job.get('cancel_requested'):
            return []
        active = self._archive_blocker(job)
        if job.get('workspace_deleted'):
            return ['recapture'] + ([] if active else ['archive'])
        if status in ('captured', 'queued', 'processing', 'waiting_browser') or active in ('active_work', 'retry_pending'):
            return ['cancel']
        actions = [] if status == 'ready' else ['resume']
        if not active:
            actions.append('archive')
        return actions

    def reconcile_run(self, run):
        """Only the current run may decide the job's fate; live workers are left alone."""
        try:
            job = self.state.get(run['job_id'])
        except ValueError:
            return
        if job.get('current_run_id') != run['run_id']:
            return
        cancel_pending = self._cancel_pending(job)
        if cancel_pending:
            if run['state'] == 'exited' and not job.get('delete_operation_id'):
                self._finish_cancel_if_idle(job['job_id'])
            return
        if job.get('archived_at'):
            return
        with self.state.write():
            job = self.state.get(job['job_id'])
            if (job.get('current_run_id') != run['run_id'] or job.get('archived_at') or
                    self._cancel_pending(job)):
                return
            run = self.state.run_get(run['run_id'])
            status = job['status']
            orphaned = run['state'] == 'exited' and run.get('error') == UNREGISTERED_WORKER
            if status != 'processing':
                if run['state'] != 'exited':
                    return
                if (status in ('captured', 'queued') or
                        (orphaned and self._unregistered_run_has_work(job))):
                    self.state.enqueue(job['job_id'])
                return
            if run['state'] in ('starting', 'running'):
                pid = run.get('pid')
                if not pid or (pid_alive(pid) and (not run.get('process_start') or
                                                  process_start(pid) == run['process_start'])):
                    return
                run.update(state='exited', exit_code=None, ended_at=timestamp(), error='工作进程退出')
                self.state.run_put(run)
            crashes = [entry for entry in self.state.runs(job['job_id']) if entry['state'] == 'exited' and
                       (entry.get('error') == '工作进程退出' or (entry.get('exit_code') or 0) != 0)]
            should_requeue = False
            if len(crashes) >= 3:
                job['status'] = 'blocked'
                job['blocking_reason'] = '工作进程连续多次异常退出，请检查环境后重试'
            else:
                job['status'] = 'interrupted'
                recoverable = self._recoverable(job)
                job['blocking_reason'] = ('工作进程退出，已校验材料可恢复' if recoverable
                                          else '工作进程退出，未完成材料需要重试')
                should_requeue = orphaned or recoverable
            job['updated_at'] = timestamp()
            self.state.put(job)
            if should_requeue:
                self.state.enqueue(job['job_id'])
            elif job.get('retry_operation_id'):
                self._complete_retry_operation(job['job_id'], job['retry_operation_id'], 'worker_interrupted')

    def _unregistered_run_has_work(self, job):
        return (job['status'] in ('captured', 'queued', 'interrupted', 'processing') or
                bool(job.get('pending_retry')) or
                (job['status'] == 'waiting_browser' and self._has_browser_receipt(job)))

    def _has_browser_receipt(self, job):
        waiting = {candidate['id'] for candidate in job['candidates']
                   if candidate['state'] == 'waiting' and self._in_retry_scope(job, candidate)}
        return any(task['candidate_id'] in waiting and task['status'] in ('handoff_pending', 'complete', 'failed')
                   for task in self.state.tasks(job['job_id']))

    def _recoverable(self, job):
        if job.get('ingestions'):
            return True
        return any((t['status'] == 'complete' and t.get('staged_path')) or t['status'] == 'handoff_pending'
                   for t in self.state.tasks(job['job_id']))

    def _finalize_cancel(self, job):
        job['status'] = 'cancelled'
        job['cancel_requested'] = False
        job['gaps'] = list(dict.fromkeys([*job['gaps'], '用户取消采集，以上为已取得的材料']))
        job['updated_at'] = timestamp()
        if not job.get('workspace_deleted') and not job.get('delete_operation_id'):
            if self.workspace._safe(Path(job['folder'])).is_dir():
                try:
                    self._save(job, persist=False)
                except (ValueError, OSError) as error:
                    job['gaps'].append('取消后报告更新失败：' + str(redact(str(error))))
            else:
                job['workspace_deleted'] = True
        with self.state.write():
            self.state.revoke_browser_tasks(job['job_id'])
            if job.get('workspace_deleted'):
                for task in self.state.tasks(job['job_id']):
                    if task['status'] == 'handoff_pending':
                        task.update(status='handoff_failed', error='工单目录已删除，原件待核对')
                        self.state.task_put(task)
            self.state.dequeue(job['job_id'])
            self.state.put(job, control=True)
            for operation in self.state.accepted_operations(job['job_id'], 'cancel'):
                operation.update(outcome='completed', reason_code=None)
                self.state.operation_put(operation)
        self._cancel_request(job['job_id']).unlink(missing_ok=True)
        self._pending_request(job['job_id']).unlink(missing_ok=True)
        return self.summary(job)

    def _cancel_pending(self, job):
        return (job.get('cancel_requested') or (job['status'] != 'cancelled' and
                self._cancel_request(job['job_id']).exists()))

    def _finish_cancel_if_idle(self, job_id):
        job = self.state.get(job_id)
        with self._bug_lock(job['bug_id'], blocking=False) as acquired:
            if acquired:
                job = self.state.get(job_id)
                if self._cancel_pending(job) and not self._active_run(job):
                    self._finalize_cancel(job)
        return self.state.get(job_id)

    def reconcile_cancellations(self, timeout=10):
        now = datetime.now().astimezone()
        for job in self.state.jobs():
            if not (self._cancel_pending(job) or job.get('delete_operation_id')):
                continue
            run = self._active_run(job)
            requested_at = job.get('cancel_requested_at')
            if not run:
                if job.get('delete_operation_id'):
                    self._finish_delete(job['job_id'], job['delete_operation_id'])
                else:
                    self._finish_cancel_if_idle(job['job_id'])
            elif requested_at and run.get('process_start') and run.get('pid'):
                elapsed = (now - datetime.fromisoformat(requested_at)).total_seconds()
                if elapsed >= timeout and process_start(run['pid']) == run['process_start']:
                    with self.state.write():
                        current = self.state.get(job['job_id'])
                        if self._cancel_pending(current) and current.get('current_run_id') == run['run_id']:
                            try:
                                os.kill(run['pid'], signal.SIGKILL if elapsed >= 2 * timeout else signal.SIGTERM)
                            except ProcessLookupError:
                                pass

    def pending_cancellations(self):
        return any(self._cancel_pending(job) or job.get('delete_operation_id') for job in self.state.jobs())

    def _cancel_request(self, job_id):
        return self.root / '.iwork/requests' / (job_id + '.cancel.json')

    def _check_cancel(self, job_id):
        if self._cancel_pending(self.state.get(job_id)):
            raise WorkerCancelled()

    def wait_stable(self, job_id, timeout=120):
        deadline = time.monotonic() + timeout
        stable = ('ready', 'partial', 'waiting_browser', 'interrupted', 'blocked', 'cancelled', 'failed')
        while time.monotonic() < deadline:
            job = self.state.get(job_id)
            if job['status'] in stable:
                return self.summary(job)
            time.sleep(0.2)
        return self.summary(self.state.get(job_id))

    def _progress(self, job, phase, name='', **details):
        path = self.workspace._safe(self.root / '.iwork/progress' / (job['job_id'] + '.json'))
        previous = json.loads(path.read_text()) if path.exists() else {}
        started = previous.get('started_at') if (previous.get('phase'), previous.get('name')) == (phase, name) else None
        atomic_json(path, redact({'phase': phase, 'name': name, 'started_at': started or timestamp(),
                                  'updated_at': timestamp(), **details}))
        if job.get('current_run_id'):
            self.state.run_heartbeat(job['current_run_id'], progress=True)

    @contextlib.contextmanager
    def _bug_lock(self, bug_id, blocking=True):
        lock_dir = self.root / '.iwork/locks'
        lock_dir.mkdir(exist_ok=True)
        with (lock_dir / ('bug-' + str(bug_id) + '.lock')).open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            except BlockingIOError:
                yield False
                return
            try:
                yield True
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def _merge_current(self, job):
        current = Path(job['folder']) / '.iwork/manifest.json'
        manifest = json.loads(current.read_text()) if current.exists() else {}
        moves = {**manifest.get('path_moves', {}), **job.get('path_moves', {})}
        job['path_moves'] = moves
        job['layout_cleanup'] = {**manifest.get('layout_cleanup', {}), **job.get('layout_cleanup', {})}
        update_paths(manifest, moves)
        update_paths(job, moves)
        for field, identity in (
                ('artifacts', lambda item: item['path']),
                ('images', lambda item: item['sha256']),
                ('archives', lambda item: (item['sha256'], item['name'], item.get('parent')))):
            merged = {}
            for item in [*manifest.get(field, []), *job.get(field, [])]:
                previous = merged.get(identity(item))
                if field == 'artifacts' and previous and previous.get('sha256') == item.get('sha256'):
                    keys = list(dict.fromkeys(k for record in (previous, item)
                        for k in [record.get('source_key'), *record.get('additional_source_keys', [])] if k))
                    sources = []
                    for record in (previous, item):
                        for source in [record.get('source'), *record.get('additional_sources', [])]:
                            if source and source not in sources:
                                sources.append(source)
                    previous['additional_source_keys'] = keys
                    previous['additional_sources'] = sources
                else:
                    merged[identity(item)] = item
            job[field] = list(merged.values())

    def _processing_gaps(self, job):
        gaps = [gap for image in job.get('images', []) for gap in image.get('gaps', [])]
        for archive in job.get('archives', []):
            if archive.get('fallback_path'):
                gaps.append(f"解压失败，已保存原包：{archive['fallback_path']}（{archive['extraction_error']}）")
            elif not archive.get('deleted'):
                gaps.append('原包清理或解压尚未完成：' + archive['name'])
        return list(dict.fromkeys(gaps))

    def _check_evidence(self, job):
        self._merge_current(job)
        valid = []
        for artifact in job['artifacts']:
            try:
                path = self.workspace._safe(Path(job['folder']) / artifact['path'])
                if (not path.is_relative_to(Path(job['folder'])) or not path.is_file()
                        or sha256_file(path) != artifact['sha256']):
                    raise ValueError('Evidence cache is missing or changed')
                valid.append(artifact)
            except (ValueError, OSError):
                gap = '证据缺失或已被修改：' + artifact['path'] + '；请重新采集，用户修改不会被覆盖'
                job.setdefault('evidence_gaps', []).append(gap)
                job.setdefault('invalid_artifact_paths', []).append(artifact['path'])
        job['artifacts'] = valid
        job['gaps'].extend(job.get('evidence_gaps', []))
        if job['status'] == 'ready' and job['gaps']:
            job['status'] = 'partial'

    def _save(self, job, persist=True):
        if not self.workspace._safe(Path(job['folder'])).is_dir():
            raise ValueError('工单目录已删除，请重新采集以建立新任务')
        self._merge_current(job)
        # Invalid cache entries are never reintroduced by a stale shared manifest.
        invalid_paths = set(job.get('invalid_artifact_paths', []))
        job['artifacts'] = [a for a in job['artifacts'] if a['path'] not in invalid_paths]
        old_processing = job.get('processing_gaps', [])
        job['gaps'] = [gap for gap in job['gaps'] if gap not in old_processing]
        job['processing_gaps'] = self._processing_gaps(job)
        job['gaps'].extend(job['processing_gaps'])
        job['gaps'] = list(dict.fromkeys(job['gaps']))
        if job['status'] == 'ready' and job['gaps']:
            job['status'] = 'partial'
        job['updated_at'] = timestamp()
        write_report(job)
        if persist:
            self.state.put(job)

    def _restore_workspace_metadata(self, job):
        """Repair only a recorded workspace with its own matching manifest."""
        folder = self.workspace._safe(Path(job['folder']))
        if not folder.exists():
            return False
        if (not folder.is_dir() or folder.parent != self.root or
                not re.fullmatch(r'bug_[0-9]{6}_' + re.escape(job['bug_id']), folder.name)):
            raise ValueError('工单目录身份无效')
        metadata = self.workspace._safe(folder / '.iwork/workspace.json')
        identity = {'bug_id': job['bug_id'], 'source': 'iwork'}
        if metadata.exists():
            if json.loads(metadata.read_text()) != identity:
                raise ValueError('工单目录身份不匹配')
        else:
            manifest_path = self.workspace._safe(folder / '.iwork/manifest.json')
            manifest = json.loads(manifest_path.read_text()) if manifest_path.is_file() else {}
            if (not isinstance(manifest, dict) or manifest.get('schema_version') != 1
                    or manifest.get('bug_id') != job['bug_id']):
                raise ValueError('工单目录身份缺失，现有清单不能确认所属工单')
            atomic_json(metadata, identity)
        source = self.workspace._safe(folder / '.iwork/source' / job['job_id'])
        ticket = self.workspace._safe(source / 'ticket.json')
        markdown = self.workspace._safe(source / 'ticket.md')
        source.mkdir(parents=True, exist_ok=True)
        if not ticket.exists():
            atomic_json(ticket, redact(job['snapshot']))
        if not markdown.exists():
            markdown.write_text(redact(job['snapshot'].get('description', '')), encoding='utf-8')
        return True

    def _retire_deleted_workspace(self, job):
        # Do not write a report into the deleted folder or reuse old receipts.
        job['status'] = 'cancelled'
        job['workspace_deleted'] = True
        job['updated_at'] = timestamp()
        job['gaps'] = list(dict.fromkeys([*job['gaps'], '工单目录已删除，旧任务已停止；重新采集将创建新任务']))
        with self.state.write():
            for task in self.state.tasks(job['job_id']):
                if task['status'] == 'handoff_pending':
                    task.update(status='handoff_failed', error='工单目录已删除，原件待核对')
                    self.state.task_put(task)
            self.state.revoke_browser_tasks(job['job_id'])
            for task in self.state.tasks(job['job_id']):
                if task['status'] == 'revoked':
                    task.update(status='failed', error='工单目录已删除')
                    self.state.task_put(task)
            self.state.dequeue(job['job_id'])
            self.state.put(job)

    def capture(self, snapshot, trusted=False, retry_failed=False, automatic=False, prompt_existing=False):
        if not isinstance(retry_failed, bool):
            raise ValueError('retry_failed 必须为布尔值')
        snapshot = normalize_snapshot(snapshot, trusted=trusted)
        with self._bug_lock(snapshot['bug_id'], blocking=False) as acquired:
            if prompt_existing:
                existing = self.state.latest_for_bug(snapshot['bug_id'], fingerprint(snapshot))
                if existing:
                    return {'outcome': 'existing_job', 'job': self.summary(existing), 'workspace_id': self.workspace_id}
            if automatic:
                digest = fingerprint(snapshot)
                existing = self.state.find(digest)
                if (not existing and self.state.was_deleted(digest)) or (existing and existing.get('delete_operation_id')):
                    return None
            if not acquired:
                with self.state.write():
                    existing = self.state.find(fingerprint(snapshot)) or next((job for job in self.state.jobs()
                        if job['bug_id'] == snapshot['bug_id'] and not job.get('workspace_deleted')
                        and not job.get('archived_at')), None)
                    if (retry_failed and existing and not existing.get('archived_at') and
                            not existing.get('retry_operation_id') and not existing.get('pending_retry') and
                            existing['status'] != 'cancelled' and not self._cancel_pending(existing)):
                        atomic_json(self._pending_request(existing['job_id']), {'resume': True})
                if existing:
                    return self.summary(existing)
                raise ValueError('该工单正在处理中，请稍后再试')
            return self._capture(snapshot, retry_failed=retry_failed)

    def _capture(self, snapshot, retry_failed=False, previous_job_id=None, new_job_id=None, replacement=None):
        digest = fingerprint(snapshot)
        existing = None if replacement else self.state.find(digest)
        if existing and existing.get('workspace_deleted'):
            existing = None
        # Retire all old snapshots before a same-day folder can be recreated;
        # late browser receipts must never publish into the new workspace.
        for previous_job in self.state.jobs():
            if (previous_job['bug_id'] == snapshot['bug_id'] and not previous_job.get('workspace_deleted') and
                    not previous_job.get('delete_operation_id')):
                if not self._restore_workspace_metadata(previous_job):
                    self._retire_deleted_workspace(previous_job)
                    if existing and existing['job_id'] == previous_job['job_id']:
                        existing = None
        if existing:
            if existing.get('archived_at') and previous_job_id:
                existing = None
            elif (existing.get('archived_at') or existing['status'] in ('cancelled', 'cancelling')
                  or self._cancel_pending(existing)):
                return self.summary(existing)
        if existing:
            if existing.get('retry_operation_id') or existing.get('pending_retry'):
                return self.summary(existing)
            repaired = self._repair_log_sources(existing)
            self._refresh_runtime_sources(existing, snapshot)
            self._check_evidence(existing)
            self._save(existing)
            failed_waiting = {t['candidate_id'] for t in self.state.tasks(existing['job_id'])
                              if t['status'] == 'failed'}
            should_retry = repaired or (retry_failed and any(c['state'] == 'failed' or
                (c['state'] == 'waiting' and c['id'] in failed_waiting) for c in existing['candidates']))
            if should_retry and not self._cancel_request(existing['job_id']).exists():
                return self._resume(existing['job_id'])
            return self.summary(existing)
        folder = self.workspace.bug_dir(snapshot['bug_id'])
        job_id = new_job_id or 'job_' + uuid.uuid4().hex
        source = folder / '.iwork/source' / job_id
        source.mkdir(parents=True, exist_ok=True)
        atomic_json(source / 'ticket.json', redact(snapshot))
        (source / 'ticket.md').write_text(redact(snapshot['description']), encoding='utf-8')
        previous_path = folder / '.iwork/manifest.json'
        previous = json.loads(previous_path.read_text()) if previous_path.exists() else {}
        candidates, gaps = discover(snapshot)
        gaps += snapshot['coverage']['gaps']
        if snapshot['coverage'].get('complete') is not True and not snapshot['coverage']['gaps']:
            gaps.append('页面采集完整性未证实')
        job = {'job_id': job_id, 'bug_id': snapshot['bug_id'], 'fingerprint': digest,
               'snapshot': snapshot, 'folder': str(folder), 'status': 'captured',
               'candidates': [dict(c, state='pending') for c in candidates],
               'source_candidate_ids': [c['id'] for c in candidates],
               'gaps': gaps, 'attempts': [], 'searches': [],
               'artifacts': previous.get('artifacts', []), 'archives': previous.get('archives', []),
               'images': previous.get('images', []), 'created_at': timestamp(), 'updated_at': timestamp()}
        if previous_job_id:
            job['previous_job_id'] = previous_job_id
        self._check_evidence(job)
        self._save(job, persist=False)
        with self.state.write():
            self.state.put(job)
            self.state.enqueue(job_id)
            if replacement:
                operation = {field: value for field, value in replacement.items() if field != 'replacement_snapshot'}
                self.state.delete_job(previous_job_id, operation)
        self.kick(job_id)
        return self.summary(job)

    def _repair_log_sources(self, job):
        """Repair obsolete DWS tasks after filename clue rules have changed."""
        old = [candidate for candidate in job['candidates'] if candidate['transport'] == 'dws']
        fresh, _ = discover(job['snapshot'])
        replacement = [candidate for candidate in fresh if candidate['transport'] == 'dws']
        changed = False
        fresh_url_ids = {candidate['id'] for candidate in fresh if candidate.get('source', {}).get('kind') == 'text_url'}
        retired_url_candidates = [candidate for candidate in job['candidates']
                        if candidate.get('transport') == 'http'
                        and candidate.get('source', {}).get('kind') == 'text_url'
                        and candidate['state'] in ('failed', 'pending')
                        and candidate['id'] not in fresh_url_ids]
        retired_urls = {candidate['id']: candidate.get('url') for candidate in retired_url_candidates}
        if retired_urls:
            job['candidates'] = [candidate for candidate in job['candidates'] if candidate['id'] not in retired_urls]
            job['attempts'] = [attempt for attempt in job.get('attempts', [])
                               if attempt.get('candidate') not in retired_urls]
            failure_texts = {candidate.get('failure_message', '') for candidate in retired_url_candidates}
            job['gaps'] = [gap for gap in job.get('gaps', []) if
                           not any(url and url in gap for url in retired_urls.values())
                           and not any(error and (gap == ':' + error or gap.endswith('：' + error))
                                       for error in failure_texts)]
            changed = True
        if not old:
            if changed:
                job['source_candidate_ids'] = [candidate['id'] for candidate in fresh]
            return changed or None
        legacy_group_ids = {candidate['id'] for candidate in old if
            not candidate.get('name') and isinstance(candidate.get('group'), dict) and
            LOG_ID.fullmatch(candidate['group'].get('name', ''))}
        if (legacy_group_ids and all(not candidate.get('name') and candidate['state'] in ('failed', 'pending')
                                     for candidate in old)
                and any(candidate.get('name') for candidate in replacement)):
            retired = {candidate['id'] for candidate in old}
            job['candidates'] = [candidate for candidate in job['candidates'] if candidate['id'] not in retired]
            job['candidates'].extend(dict(candidate, state='pending') for candidate in replacement)
            job['attempts'] = [attempt for attempt in job['attempts'] if attempt['candidate'] not in retired]
            job['source_candidate_ids'] = [candidate['id'] for candidate in fresh]
            return True

        fresh_targets = {candidate['target_id'] for candidate in replacement}
        completed_targets = {candidate['target_id'] for candidate in job['candidates']
                             if candidate['state'] == 'done'}
        retired = {candidate['id'] for candidate in old if candidate['state'] in ('failed', 'pending') and
                   (candidate['target_id'] not in fresh_targets or candidate['target_id'] in completed_targets)}
        if not retired:
            if changed:
                job['source_candidate_ids'] = [candidate['id'] for candidate in fresh]
            return changed or None
        retired_names = {candidate.get('name') for candidate in old if candidate['id'] in retired and candidate.get('name')}
        job['candidates'] = [candidate for candidate in job['candidates'] if candidate['id'] not in retired]
        job['source_candidate_ids'] = [candidate['id'] for candidate in fresh]
        job['gaps'] = [gap for gap in job.get('gaps', []) if not any(name in gap for name in retired_names)
                       or not any(reason in gap for reason in ('群消息路径尚未取得原文件', '钉钉来源未取得可核验文件'))]
        return True

    def _refresh_runtime_sources(self, job, snapshot, unfinished_only=False):
        if 'page_tab_id' in snapshot:
            job['snapshot']['page_tab_id'] = snapshot['page_tab_id']
        fresh, _ = discover(snapshot)
        # Fingerprint equality guarantees the same ordered source structure. Keep
        # persistent candidate IDs even when a fallback ID hashed the old signature.
        slots = job.setdefault('source_candidate_ids', [c['id'] for c in job['candidates'][:len(fresh)]])
        candidates = {candidate['id']: candidate for candidate in job['candidates']}
        completed = {candidate['target_id'] for candidate in job['candidates'] if candidate['state'] == 'done'}
        changed = {}
        for identity, source in zip(slots, fresh):
            candidate = candidates.get(identity)
            if (candidate is not None and source.get('url') and
                    (not unfinished_only or candidate['target_id'] not in completed)):
                candidate['url'] = source['url']
                candidate['source'] = source.get('source', {})
                changed[identity] = source['url']
        for task in self.state.tasks(job['job_id']):
            if task['candidate_id'] in changed and task['status'] not in ('complete', 'handoff_pending'):
                previous = dict(task)
                task['url'] = changed[task['candidate_id']]
                if task.get('page_fetch') or task.get('page_click'):
                    task['page_tab_id'] = snapshot.get('page_tab_id')
                    task['page_url'] = snapshot.get('url', '')
                if unfinished_only:
                    if self._failure_code(task.get('error', '')) in ('page_unavailable', 'authorization_expired'):
                        task.pop('error', None)
                    self.state.task_put(task)
                else:
                    self.state.task_accept_receipt(previous, task)
        return set(changed)

    def _refresh_page_attachment_sources(self, job, snapshot):
        tab_id = snapshot.get('page_tab_id')
        if snapshot['url'] != job['snapshot']['url'] or type(tab_id) is not int or tab_id < 0:
            return set()
        names, duplicates = set(), set()
        for attachment in snapshot['attachments']:
            name = attachment.get('name')
            if not isinstance(name, str) or not name or attachment.get('page_click') is not True:
                continue
            if attachment.get('id') != 'page-' + name or name in names:
                duplicates.add(name)
            else:
                names.add(name)

        changed = set()
        prefix = 'attachments-page-'
        tasks = {task['candidate_id']: task for task in self.state.tasks(job['job_id'])
                 if task.get('page_click') and task['status'] == 'failed'}
        completed = {candidate['target_id'] for candidate in job['candidates'] if candidate['state'] == 'done'}
        for candidate in job['candidates']:
            identity = candidate['id']
            if (identity not in tasks or not identity.startswith(prefix) or candidate['state'] != 'failed' or
                    candidate['target_id'] in completed):
                continue
            captured_name = identity[len(prefix):]
            label = LEGACY_ATTACHMENT_LABEL.fullmatch(captured_name)
            name = label['name'].strip() if label and captured_name not in names else captured_name
            if name not in names or name in duplicates or candidate['name'] not in (captured_name, name):
                continue
            try:
                validate_name(name)
            except ValueError:
                continue
            candidate.update(name=name, url=snapshot['url'])
            task = tasks[identity]
            task.update(url=snapshot['url'], page_tab_id=tab_id, page_url=snapshot['url'])
            task.pop('error', None)
            self.state.task_put(task)
            changed.add(identity)
        if changed:
            job['snapshot']['page_tab_id'] = tab_id
        return changed

    def _stage(self, job, candidate):
        return self.workspace.staging_dir(job['job_id'], key(candidate['id']))

    def _validate_payload(self, path):
        with Path(path).open('rb') as stream:
            prefix = stream.read(65536).lstrip(b'\xef\xbb\xbf \t\r\n').lower()
        if prefix.startswith((b'<!doctype html', b'<html', b'<head', b'<body', b'<form')):
            raise ValueError('下载内容为登录或错误网页，需要重新登录或专用适配器')
        if prefix.startswith(b'{'):
            try:
                payload = json.loads(prefix)
            except (ValueError, UnicodeError):
                payload = None
            if isinstance(payload, dict) and (payload.get('error') or payload.get('errors')
                    or str(payload.get('status', '')).lower() in ('error', 'failed', '401', '403', '404', '500')):
                raise ValueError('下载内容为 JSON 错误响应，未作为文件证据发布')

    def _cleanup_browser_copies(self, job):
        old = job.get('browser_cleanup_gaps', [])
        job['gaps'] = [gap for gap in job['gaps'] if gap not in old]
        gaps = []
        for task in self.state.tasks(job['job_id']):
            expected_hash = task.get('handoff_sha256')
            if task['status'] != 'complete' or not expected_hash:
                continue
            path = self.downloads_root / task['relative_path']
            if not path.exists() and not path.is_symlink():
                continue
            try:
                source_stat = task.get('source_stat')
                if (path.is_symlink() or not path.resolve().is_relative_to(self.downloads_root)
                        or any(parent.is_symlink() for parent in path.parents)
                        or sha256_file(path) != expected_hash
                        or (source_stat and self._handoff_stat(path) != source_stat)):
                    raise ValueError('交接后的浏览器副本路径或内容已改变')
                path.unlink()
            except (OSError, ValueError):
                gaps.append('浏览器下载副本清理未完成：' + task['name'] + '；请检查路径、权限或内容变化后重试')
        job['browser_cleanup_gaps'] = gaps
        try:
            self._prune_browser_directories()
        except (OSError, ValueError):
            gaps.append('浏览器中转空目录清理未完成；请检查下载目录权限或符号链接后重试')
        job['gaps'].extend(gaps)

    def _cleanup_revoked_browser_copy(self, task):
        relative = task.get('relative_path', '')
        name = validate_name(relative.rsplit('/', 1)[-1])
        job_id, task_id = task['job_id'], task['task_id']
        attempt_id, workspace_id = task.get('attempt_id'), task.get('workspace_id')
        if not all(re.fullmatch(r'[A-Za-z0-9_-]+', identity) for identity in (job_id, task_id)):
            raise ValueError('无效的浏览器下载撤销记录')
        if attempt_id and workspace_id == self.workspace_id and re.fullmatch(r'[A-Za-z0-9_-]+', attempt_id):
            expected = self._task_relative_path(job_id, task_id, attempt_id, name)
        elif attempt_id is None and workspace_id is None:
            expected = '/'.join(('iwork-collector', job_id, task_id, name))
        else:
            raise ValueError('无效的浏览器下载尝试')
        if relative != expected:
            raise ValueError('下载副本路径与撤销记录不符')
        path = self.downloads_root / relative
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        with contextlib.suppress(FileNotFoundError), contextlib.ExitStack() as directories:
            parent_fd = os.open(path.anchor, flags)
            directories.callback(os.close, parent_fd)
            for directory in path.parts[1:-1]:
                parent_fd = os.open(directory, flags, dir_fd=parent_fd)
                directories.callback(os.close, parent_fd)
            if not stat.S_ISREG(os.stat(name, dir_fd=parent_fd, follow_symlinks=False).st_mode):
                raise ValueError('下载副本不是普通文件')
            os.unlink(name, dir_fd=parent_fd)

    def _cleanup_ingestions(self, job):
        for identity, entry in list(job.get('ingestions', {}).items()):
            if entry.get('state') != 'done':
                continue
            failed = False
            for value in (entry['path'], entry['processing_path']):
                path = self.workspace._safe(Path(value))
                if not path.is_relative_to(self.root / '.iwork/staging'):
                    raise ValueError('Invalid managed ingestion cleanup path')
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    failed = True
            for archive in job['archives']:
                if archive['sha256'] in entry.get('archive_hashes', []):
                    archive['deleted'] = not failed and not archive.get('fallback_path')
            if not failed:
                del job['ingestions'][identity]

    def _ingest(self, job, candidate, path, name, *, keep_failed_archive=False):
        self._check_cancel(job['job_id'])
        path, name = Path(path), validate_name(name)
        self._progress(job, phase='verifying', name=name)
        self._validate_payload(path)
        # Keep the durable incoming file until candidate/artifact state is committed.
        # Archive processing may delete its working copy without losing replay input.
        processing = self.workspace.staging_dir(job['job_id'], 'processing-' + key(candidate['id'])) / name
        if path.is_symlink() or not path.is_file():
            raise ValueError('Evidence input must be a regular file')
        self.workspace._safe(processing)
        check_disk_space(processing.parent)
        processing.unlink(missing_ok=True)
        try:
            # Two durable names, one data allocation; deleting the processing
            # name after extraction cannot remove the incoming replay input.
            os.link(path, processing)
        except OSError as error:
            if error.errno not in (errno.EXDEV, errno.EPERM, errno.EOPNOTSUPP):
                raise
            check_disk_space(processing.parent, path.stat().st_size)
            with path.open('rb') as source, processing.open('xb') as output:
                for chunk in iter(lambda: source.read(1024 * 1024), b''):
                    check_disk_space(processing.parent, len(chunk))
                    output.write(chunk)
        digest = sha256_file(path)
        if digest != sha256_file(processing):
            raise ValueError('证据处理副本校验失败')
        source = candidate.get('source', {})
        parent_text = str(candidate.get('relative_parent') or '')
        if source.get('kind') == 'attachments' and not parent_text:
            parent_text = 'attachments'
        entry = {'path': str(path), 'processing_path': str(processing), 'name': name,
                 'state': 'processing', 'archive_hashes': [], 'sha256': digest,
                 'size': path.stat().st_size, 'source': source,
                 'relative_parent': parent_text,
                 'parent_candidate_id': candidate.get('parent_candidate_id')}
        job.setdefault('ingestions', {})[candidate['id']] = entry
        with self.state.write():
            self._check_cancel(job['job_id'])
            self.state.put(job)
        parent = Path(parent_text)
        if parent_text and (parent.is_absolute() or any(part in ('', '.', '..') for part in parent_text.split('/'))):
            raise ValueError('证据目录路径无效')
        for part in parent.parts:
            validate_name(part)
        folder = self.workspace._safe(Path(job['folder']) / parent)
        folder.mkdir(parents=True, exist_ok=True)
        result = recover_archive(self.workspace, folder, name, digest, key(candidate['id']),
                                 job['bug_id'], self.recovery_catalog)
        if result is None:
            result = process_file(self.workspace, folder, processing, name, key(candidate['id']),
                                  limits=self.config.get('archive_limits'),
                                  progress=lambda data: self._progress(job, name=name, **data))
        log_archive = source.get('mode') != 'parsed-member' and (
            keep_failed_archive or re.match(r'^log[_.-]', name, re.I))
        if result.get('extraction_error') and log_archive:
            self._check_cancel(job['job_id'])
            try:
                artifact = self.workspace.publish(Path(job['folder']), processing, name, key(candidate['id']),
                                                  staged_sha256=digest)
            except (OSError, ValueError) as error:
                result['gaps'].append(f'原包入库失败，仍保留在暂存区：{name}（{error}）')
            else:
                message = str(redact(result['extraction_error']))
                result['archives'][0].update(fallback_path=artifact['path'], extraction_error=message)
                result['artifacts'] = [artifact]
                result['gaps'] = [f"解压失败，已保存原包：{artifact['path']}（{message}）"]
                parent_text = ''
        for artifact in result['artifacts']:
            if parent_text:
                artifact['path'] = (parent / artifact['path']).as_posix()
            artifact['source_key'] = candidate['id']
            artifact['source'] = redact(source)
            previous = next((a for a in job['artifacts'] if a['path'] == artifact['path']), None)
            if previous:
                previous.setdefault('additional_sources', []).append(artifact['source'])
            else:
                job['artifacts'].append(artifact)
            if Path(artifact['name']).suffix.lower() in ('.png', '.jpg', '.jpeg', '.webp', '.bmp', '.gif'):
                self._image(job, artifact)
        entry['archive_hashes'] = [archive['sha256'] for archive in result['archives']]
        for archive in result['archives']:
            # The incoming copy still exists until the durable checkpoint below.
            archive['deleted'] = False
            old = next((a for a in job['archives'] if a['sha256'] == archive['sha256']
                        and a['name'] == archive['name'] and a.get('parent') == archive.get('parent')), None)
            if old:
                old.update(archive)
            else:
                job['archives'].append(archive)
        job['gaps'].extend(result['gaps'])
        if not result['artifacts'] and result['gaps']:
            raise ValueError('证据处理未完成：' + '; '.join(result['gaps']))
        candidate['state'] = 'done'
        entry['state'] = 'done'
        self._save(job)
        self._cleanup_ingestions(job)
        self._save(job)

    def _image(self, job, artifact):
        if any(x.get('sha256') == artifact['sha256'] for x in job['images']):
            return
        destination = Path(job['folder']) / '.iwork/derived/images' / artifact['sha256'][:20]
        result = inspect_image(Path(job['folder']) / artifact['path'], destination,
                               languages=self.config.get('ocr_languages', 'eng'),
                               observation_command=self.config.get('image_command'))
        job['images'].append(dict(redact(result), name=artifact['name'], sha256=artifact['sha256'], path=artifact['path']))
        job['gaps'].extend(result['gaps'])
        # Only follow exact URLs and explicit filenames from OCR, and cap at two rounds.
        generation = job.get('current_generation', 0)
        for url in result['clues']['urls']:
            identity = 'ocr-' + key(url)
            if any(c['id'] == identity or c.get('url') == url for c in job['candidates']):
                continue
            if generation >= 2:
                job['gaps'].append('图片线索回流已达两轮预算，仍有未处理链接')
                continue
            job['candidates'].append({'id': identity, 'target_id': identity, 'priority': 4,
                                      'name': '', 'url': url, 'transport': 'http', 'state': 'pending',
                                      'generation': generation + 1,
                                      'source': {'kind': 'ocr', 'image': artifact['path']}})
        for filename in result['clues']['files']:
            for group in job['snapshot'].get('groups', []):
                identity = 'ocr-file-' + key(filename + json.dumps(group, sort_keys=True))
                if generation < 2 and not any(c['id'] == identity for c in job['candidates']):
                    job['candidates'].append({'id': identity, 'target_id': identity, 'priority': 1,
                                              'name': filename, 'group': group, 'transport': 'dws',
                                              'state': 'pending', 'generation': generation + 1,
                                              'source': {'kind': 'ocr', 'image': artifact['path']}})

    def _browser_task(self, job, candidate):
        with self.state.write():
            self._check_cancel(job['job_id'])
            return self._issue_browser_task(job, candidate)

    def _issue_browser_task(self, job, candidate):
        existing = next((t for t in self.state.tasks(job['job_id']) if t['candidate_id'] == candidate['id']), None)
        if existing:
            if existing['status'] in ('failed', 'revoked'):
                self._reset_browser_task(existing, candidate.get('name'))
            candidate['state'] = 'waiting'
            return existing
        name = validate_name(candidate.get('name') or Path(urlsplit(candidate['url']).path).name or 'unnamed-download')
        task_id = 'task_' + uuid.uuid4().hex
        attempt_id = 'att_' + uuid.uuid4().hex
        task = {'task_id': task_id, 'job_id': job['job_id'], 'candidate_id': candidate['id'],
                'url': candidate['url'], 'name': name, 'status': 'pending',
                'workspace_id': self.workspace_id, 'attempt_id': attempt_id,
                'relative_path': self._task_relative_path(job['job_id'], task_id, attempt_id, name)}
        if candidate.get('page_fetch') or candidate.get('page_click'):
            tab_id = job['snapshot'].get('page_tab_id')
            if not isinstance(tab_id, int) or isinstance(tab_id, bool) or tab_id < 0:
                raise ValueError('页面附件或图片需要原工单页面，请通过浏览器扩展重新采集')
            task.update(page_tab_id=tab_id, page_url=job['snapshot'].get('url', ''))
            task['page_click' if candidate.get('page_click') else 'page_fetch'] = True
        self.state.task_put(task)
        candidate['state'] = 'waiting'
        return task

    def _task_relative_path(self, job_id, task_id, attempt_id, name):
        return '/'.join(('iwork-collector', self.workspace_id, job_id, task_id, attempt_id, name))

    def _reset_browser_task(self, task, name=None):
        # A retry is a new attempt: late receipts for the old attempt must not revive it.
        task['attempt_id'] = 'att_' + uuid.uuid4().hex
        task['workspace_id'] = self.workspace_id
        task['status'] = 'pending'
        task['name'] = validate_name(name or task['name'])
        task['relative_path'] = self._task_relative_path(task['job_id'], task['task_id'], task['attempt_id'], task['name'])
        for field in ('download_id', 'error', 'staged_path', 'handoff_sha256', 'source_stat', 'dispatched'):
            task.pop(field, None)
        self.state.task_put(task)

    def _retained_dws_files(self, job, candidate):
        if candidate.get('downloaded_files'):
            return True
        # Older releases checkpointed only the child ingestion. Recover only an
        # exact original archive; a partial set of parsed members is insufficient.
        identity = candidate['id'] + '-0'
        entry = job.get('ingestions', {}).get(identity)
        if not entry or entry.get('name') != candidate.get('name') or not entry.get('archive_hashes'):
            return False
        path = self.workspace._safe(Path(entry['path']))
        if not path.is_relative_to(self._stage(job, candidate)) or not path.is_file():
            return False
        expected = entry.get('sha256') or entry['archive_hashes'][0]
        if sha256_file(path) != expected:
            raise ValueError('已下载原包校验失败，保留暂存文件供核对')
        candidate['downloaded_files'] = [{'id': identity, 'local_path': str(path),
            'name': entry['name'], 'source': entry.get('source') or candidate.get('source', {}),
            'sha256': expected, 'parent_candidate_id': candidate['id']}]
        self._save(job)
        return True

    def _ingest_dws_files(self, job, candidate):
        job['gaps'].extend(candidate.get('acquisition_gaps', []))
        parsed_members = any(child.get('source', {}).get('mode') == 'parsed-member'
                             for child in candidate['downloaded_files'])
        if parsed_members:
            job['gaps'].append('已取得平台解析文件，未取得原始压缩包，材料完整性未证实')
        for child in candidate['downloaded_files']:
            if child.get('state') == 'done':
                continue
            path = self.workspace._safe(Path(child['local_path']))
            if not path.is_relative_to(self.root / '.iwork/staging'):
                raise ValueError('Invalid retained DWS file path')
            if child.get('sha256') and sha256_file(path) != child['sha256']:
                raise ValueError('已下载文件内容已改变，保留暂存文件供核对')
            self._ingest(job, child, path, child['name'], keep_failed_archive=True)
        if parsed_members:
            candidate['acquisition_mode'] = 'parsed-members'
        candidate['state'] = 'done'

    def _cleanup_redundant_downloads(self, job, completed):
        changed = False
        published = {item['sha256'] for item in job['artifacts']}
        published.update(item['sha256'] for item in job['archives'] if item.get('deleted'))
        for other in job['candidates']:
            if other['id'] == completed['id'] or other['target_id'] != completed['target_id']:
                continue
            children = other.get('downloaded_files', [])
            legacy_id = other['id'] + '-0'
            legacy = job.get('ingestions', {}).get(legacy_id)
            if not children and legacy and legacy.get('name') == other.get('name'):
                children = [{'id': legacy_id, 'local_path': legacy['path']}]
            for child in children:
                if child.get('state') == 'done':
                    continue
                path = self.workspace._safe(Path(child['local_path']))
                if not path.is_relative_to(self.root / '.iwork/staging') or not path.is_file():
                    job['gaps'].append('重复来源暂存文件无法核验：' + str(child.get('name', path.name)))
                    continue
                if sha256_file(path) not in published:
                    job['gaps'].append('重复来源内容不同，暂存文件保留：' + path.name)
                    continue
                entry = job.get('ingestions', {}).get(child['id'])
                if entry:
                    processing = self.workspace._safe(Path(entry['processing_path']))
                    if (not processing.is_relative_to(self.root / '.iwork/staging') or
                            (processing.exists() and sha256_file(processing) not in published)):
                        job['gaps'].append('重复来源处理副本无法核验，文件保留：' + path.name)
                        continue
                    entry['state'] = 'done'
                else:
                    job.setdefault('ingestions', {})[child['id']] = {
                        'path': str(path), 'processing_path': str(path), 'name': path.name,
                        'state': 'done', 'archive_hashes': []}
                child['state'] = 'done'
                changed = True
            if other['state'] == 'pending':
                other['state'] = 'skipped'
        if changed:
            # Persist done before unlinking, so missing files after a crash are
            # replayed as completed cleanup rather than lost evidence.
            self._save(job)
        self._cleanup_ingestions(job)

    def _dws_sources(self, job, candidate):
        if self._retained_dws_files(job, candidate):
            self._ingest_dws_files(job, candidate)
            return
        gap_start = len(job['gaps'])
        snapshot = job['snapshot']
        captured = snapshot.get('captured_at', timestamp())
        end = datetime.fromisoformat(captured.replace('Z', '+00:00')).replace(microsecond=0)
        if end.tzinfo is None:
            end = end.astimezone()
        start, end_text, basis = self._dws_window(job, candidate, end)
        if basis == '文件名日期前后 3 天':
            job['gaps'].append('钉钉时间范围缺少工单创建时间，本次根据日志文件名日期查询前后 3 天，覆盖有界')
        elif basis == '采集前七天':
            job['gaps'].append('钉钉时间范围缺少工单创建时间和文件日期，本次仅查询采集前七天，覆盖有界')
        self._progress(job, phase='searching', name=candidate.get('name', ''))
        old_progress = self.dws.progress
        self.dws.progress = lambda **data: self._progress(job, name=candidate.get('name', ''), **data)
        try:
            result = self.dws.search_files(candidate['group'], candidate.get('name', ''), start,
                                           end_text, self._stage(job, candidate),
                                           query=job['bug_id'] if not candidate.get('name') else None,
                                           prefer_chat=candidate.get('source', {}).get('kind') == 'group_mention')
        finally:
            self.dws.progress = old_progress
        coverage = redact(result['coverage'])
        coverage['window_basis'] = basis
        job['searches'].append(coverage)
        job['gaps'].extend(result['gaps'])
        atomic_json(Path(job['folder']) / '.iwork/collection' / (key(candidate['id']) + '-dws.json'), result['ledger'])
        if not result['candidates']:
            candidate['log_links'] = redact(result.get('log_links', []))
            remaining_originals = [other for other in job['candidates']
                if other['target_id'] == candidate['target_id'] and other['id'] != candidate['id']
                and other['transport'] == 'dws' and other['priority'] > candidate['priority']
                and other['state'] == 'pending']
            if remaining_originals:
                raise ValueError('群消息路径尚未取得原文件；继续检索该群文件，之后再尝试日志平台副本')
            links = list({link['url']: link for other in job['candidates']
                if other['target_id'] == candidate['target_id']
                for link in other.get('log_links', []) if link.get('url')}.values())
            if len(links) == 1:
                self._progress(job, phase='downloading', name=candidate.get('name', ''))
                portal = collect_vehicle_logs(links[0], candidate.get('name', ''), self._stage(job, candidate) / 'vehiclelogs')
                portal_coverage = redact(portal['coverage'])
                portal_coverage['log_links'] = redact(links)
                job['searches'].append(portal_coverage)
                job['gaps'].extend(portal['gaps'])
                atomic_json(Path(job['folder']) / '.iwork/collection' / (key(candidate['id']) + '-vehiclelogs.json'), portal['ledger'])
                result['candidates'] = portal['candidates']
            elif len(links) > 1:
                job['gaps'].append('命中多条日志平台记录，未自动选择；请核对消息来源')
            if not result['candidates']:
                raise ValueError('钉钉来源未取得可核验文件')
        candidate['downloaded_files'] = [dict(found, id=candidate['id'] + '-' + str(index),
            parent_candidate_id=candidate['id'], sha256=sha256_file(Path(found['local_path'])),
            size=Path(found['local_path']).stat().st_size)
            for index, found in enumerate(result['candidates'])]
        candidate['acquisition_gaps'] = list(dict.fromkeys(job['gaps'][gap_start:]))
        self._save(job)
        self._ingest_dws_files(job, candidate)

    def _dws_window(self, job, candidate, captured):
        """Bound DWS history around the explicit log date when the ticket has no creation date."""
        fields = job.get('snapshot', {}).get('fields', {})
        created = fields.get('created_at') or fields.get('创建时间') or fields.get('创建日期')
        if created:
            try:
                value = datetime.fromisoformat(str(created).replace('Z', '+00:00'))
                if value.tzinfo is None:
                    value = value.replace(tzinfo=captured.tzinfo)
                return str(created), captured.isoformat(), '工单创建时间'
            except ValueError:
                pass
        name = str(candidate.get('name') or '')
        text = name + '\n' + str(job.get('snapshot', {}).get('description') or '')
        dates = re.findall(r'(?<!\d)(20\d{6})(?!\d)', text)
        if dates:
            try:
                day = datetime.strptime(dates[0], '%Y%m%d').date()
                zone = captured.tzinfo
                start = datetime.combine(day - timedelta(days=3), dtime.min, tzinfo=zone)
                finish = datetime.combine(day + timedelta(days=4), dtime.min, tzinfo=zone)
                return start.isoformat(), finish.isoformat(), '文件名日期前后 3 天'
            except ValueError:
                pass
        return (captured - timedelta(days=7)).isoformat(), captured.isoformat(), '采集前七天'

    def _heartbeat_loop(self, run_id, stop):
        state = State(self.root)
        try:
            while not stop.wait(2.0):
                state.run_heartbeat(run_id)
        finally:
            state.close()

    def run(self, job_id, wait_for_lock=False, run_id=None):
        job = self.state.get(job_id)
        # Kicked workers wait for the lock so a completion receipt arriving
        # mid-run is never lost; request paths stay non-blocking.
        with self._bug_lock(job['bug_id'], blocking=wait_for_lock) as acquired:
            if not acquired:
                return self.summary(self.state.get(job_id))
            job = self.state.get(job_id)
            if not run_id:
                self.state.dequeue(job_id)
            if run_id:
                # A superseded claim never executes: the scheduler may have
                # requeued this job after a scheduler restart.
                if job.get('current_run_id') not in (None, run_id):
                    return self.summary(job)
                if not self.state.run_register(run_id, job_id, os.getpid(), timestamp(), process_start(os.getpid())):
                    return self.summary(job)
                job['current_run_id'] = run_id
            stop = threading.Event()
            heartbeat = None
            if run_id:
                heartbeat = threading.Thread(target=self._heartbeat_loop, args=(run_id, stop), daemon=True)
                heartbeat.start()
            try:
                self._check_cancel(job_id)
                if job.get('archived_at') or (job['status'] == 'cancelled' and not job.get('pending_retry')):
                    return self.summary(job)
                request = self._pending_request(job_id)
                if job.get('pending_retry') or request.exists():
                    pending = job.get('pending_retry') or {}
                    job_id = self._resume(job_id, pending.get('target_ids'), pending.get('operation_id'),
                                          enqueue=False)['job_id']
                    job = self.state.get(job_id)
                    if pending and job['status'] != 'captured':
                        return self.summary(job)
                if not self._restore_workspace_metadata(job):
                    self._retire_deleted_workspace(job)
                    replacement = self._capture(job['snapshot'], retry_failed=True)
                    job_id = replacement['job_id']
                    job = self.state.get(job_id)
                self._check_evidence(job)
                self._cleanup_browser_copies(job)
                self._cleanup_ingestions(job)
                job['status'] = 'processing'
                self._progress(job, phase='preparing')
                self._save(job)
                while True:
                    self._check_cancel(job_id)
                    candidates_before = len(job['candidates'])
                    for target, candidates in ordered_targets(job['candidates']).items():
                        self._check_cancel(job_id)
                        if job.get('retry_targets') is not None and not any(
                                self._in_retry_scope(job, candidate) for candidate in candidates):
                            continue
                        if any(c['state'] == 'done' for c in candidates):
                            self._cleanup_redundant_downloads(job, next(c for c in candidates if c['state'] == 'done'))
                            for candidate in candidates:
                                if candidate['state'] == 'pending':
                                    candidate['state'] = 'skipped'
                            continue
                        if any(c['state'] == 'failed' and (c.get('downloaded_files') or
                               job.get('ingestions', {}).get(c['id'] + '-0')) for c in candidates):
                            continue
                        # Prefer the durable local download over a new P1/P2 request.
                        retained = [c for c in candidates if c['transport'] == 'dws'
                                    and c['state'] not in ('failed', 'skipped')
                                    and (c.get('downloaded_files') or job.get('ingestions', {}).get(c['id'] + '-0'))]
                        candidates = retained + [c for c in candidates if c not in retained]
                        for candidate in candidates:
                            if candidate['state'] == 'failed' and candidate['transport'] == 'browser':
                                task = next((t for t in self.state.tasks(job_id)
                                             if t['candidate_id'] == candidate['id']), None)
                                if task and task['status'] in ('complete', 'handoff_pending'):
                                    candidate['state'] = 'waiting'
                            if candidate['state'] in ('failed', 'skipped'):
                                continue
                            job['current_generation'] = candidate.get('generation', 0)
                            try:
                                recovery = job.get('ingestions', {}).get(candidate['id'])
                                if recovery and Path(recovery['path']).is_file():
                                    self._ingest(job, candidate, recovery['path'], recovery['name'])
                                elif candidate['state'] == 'waiting':
                                    task = next(t for t in self.state.tasks(job_id) if t['candidate_id'] == candidate['id'])
                                    if task['status'] in ('pending', 'started', 'revoked'):
                                        break
                                    if task['status'] == 'handoff_pending':
                                        self._complete_handoff(job, task)
                                    if task['status'] == 'failed':
                                        raise ValueError('浏览器下载失败：' + task.get('error', '未知原因'))
                                    self._ingest(job, candidate, task['staged_path'], task['name'])
                                elif candidate['transport'] == 'browser':
                                    self._browser_task(job, candidate)
                                    task = next(t for t in self.state.tasks(job_id) if t['candidate_id'] == candidate['id'])
                                    if task['status'] in ('pending', 'started', 'revoked'):
                                        break
                                    if task['status'] == 'handoff_pending':
                                        self._complete_handoff(job, task)
                                    if task['status'] == 'failed':
                                        raise ValueError('浏览器下载失败：' + task.get('error', '未知原因'))
                                    self._ingest(job, candidate, task['staged_path'], task['name'])
                                elif candidate['transport'] == 'local':
                                    original = Path(candidate['local_path'])
                                    name = validate_name(candidate.get('name') or original.name)
                                    staged = self._stage(job, candidate) / name
                                    if not staged.exists():
                                        shutil.copy2(original, staged)
                                    self._ingest(job, candidate, staged, name)
                                elif candidate['transport'] == 'http':
                                    self._progress(job, phase='downloading', name=candidate.get('name', ''))
                                    result = download_http(candidate['url'], self._stage(job, candidate), candidate.get('name', ''))
                                    self._ingest(job, candidate, result['path'], result['name'])
                                elif candidate['transport'] == 'dws':
                                    self._dws_sources(job, candidate)
                                else:
                                    raise ValueError('尚未支持的证据传输方式')
                                self._cleanup_redundant_downloads(job, candidate)
                                job['attempts'].append({'candidate': candidate['id'], 'status': 'done'})
                                break
                            except (ValueError, OSError, KeyError) as exc:
                                candidate['state'] = 'failed'
                                message = str(redact(str(exc)))
                                candidate.update(reason_code=self._failure_code(exc), failure_message=message)
                                job['attempts'].append({'candidate': candidate['id'], 'status': 'failed', 'error': message})
                                job['gaps'].append(candidate.get('name', '') + '：' + message)
                                # Acquisition succeeded: another source cannot fix a
                                # local extraction/disk failure. Keep the original.
                                if candidate.get('downloaded_files'):
                                    self._save(job)
                                    break
                            self._save(job)
                    if len(job['candidates']) == candidates_before:
                        break
                waiting = any(c['state'] == 'waiting' and self._in_retry_scope(job, c) for c in job['candidates'])
                unfinished = any(not any(c['state'] == 'done' for c in candidates) for candidates in
                                 ordered_targets(job['candidates']).values())
                self._check_cancel(job_id)
                job['status'] = 'waiting_browser' if waiting else ('partial' if job['gaps'] or unfinished else 'ready')
                if not waiting:
                    job.pop('retry_targets', None)
                self._save(job, persist=False)
                with self.state.write():
                    self.state.put(job)
                    if not waiting and job.get('retry_operation_id'):
                        self._complete_retry_operation(job_id, job['retry_operation_id'])
                return self.summary(self.state.get(job_id))
            except WorkerCancelled:
                job = self.state.get(job_id)
                return self.summary(job) if run_id else self._finalize_cancel(job)
            finally:
                stop.set()
                if heartbeat:
                    heartbeat.join(timeout=3)

    def browser_poll(self):
        if self.auto_wake and (self.state.queued() or any(
                run['state'] != 'exited' or self._cancel_pending(job) or self._unregistered_run_has_work(job)
                for run, job in self.state.current_runs_for_recovery(UNREGISTERED_WORKER))):
            self.wake_scheduler()
        with self.state.write():
            tasks = []
            for task in self.state.tasks():
                if task['status'] != 'pending':
                    continue
                job = self.state.get(task['job_id'])
                if job.get('archived_at') or self._cancel_pending(job) or job['status'] == 'cancelled':
                    continue
                if not task.get('dispatched'):
                    task['dispatched'] = True
                    self.state.task_put(task)
                tasks.append(task)
                if len(tasks) >= 20:
                    break
        return {'tasks': [{k: t[k] for k in ('task_id','job_id','url','name','relative_path',
                                           'workspace_id','attempt_id','page_fetch', 'page_click', 'page_tab_id', 'page_url') if k in t}
                          for t in tasks], 'revoked': self.state.revocations()}

    def browser_result(self, task_id, status, download_id=None, path=None, error=None,
                       attempt_id=None, workspace_id=None):
        while True:
            result = self._browser_result(task_id, status, download_id, path, error, attempt_id, workspace_id)
            if result is not None:
                return result

    def _browser_result(self, task_id, status, download_id=None, path=None, error=None,
                        attempt_id=None, workspace_id=None):
        if status not in ('started', 'complete', 'failed', 'cancel_ack'):
            raise ValueError('无效的浏览器下载状态')
        if workspace_id and workspace_id != self.workspace_id:
            return {'receipt': 'workspace_mismatch', 'task_id': task_id}
        if status == 'cancel_ack':
            scope = {'task_id': task_id, 'attempt_id': attempt_id, 'workspace_id': workspace_id}
            revoked = self.state.revocation(scope)
            if revoked:
                try:
                    self._cleanup_revoked_browser_copy(revoked)
                except (OSError, ValueError):
                    return {'receipt': 'cleanup_pending', 'task_id': task_id}
                self.state.acknowledge_revocation(scope)
            return {'receipt': 'cancel_ack', 'task_id': task_id}
        try:
            previous = self.state.task_get(task_id)
        except ValueError:
            return {'receipt': 'unknown_task', 'task_id': task_id}
        task = dict(previous)
        if attempt_id != task.get('attempt_id'):
            return {'receipt': 'stale_attempt', 'job_id': task['job_id'], 'task_id': task_id}
        if workspace_id != task.get('workspace_id'):
            return {'receipt': 'workspace_mismatch', 'job_id': task['job_id'], 'task_id': task_id}
        if task['status'] == 'revoked':
            return {'receipt': 'revoked', 'job_id': task['job_id'], 'task_id': task_id}
        try:
            job = self.state.get(task['job_id'])
        except ValueError:
            return {'receipt': 'unknown_task', 'task_id': task_id}
        if self._cancel_pending(job) or job['status'] == 'cancelled' or job.get('archived_at'):
            return {'receipt': 'revoked', 'job_id': task['job_id'], 'task_id': task_id}
        if task['status'] in ('complete', 'failed', 'handoff_pending'):
            return self.summary(self.state.get(task['job_id']))
        if task.get('download_id') is not None and download_id != task['download_id']:
            return {'receipt': 'download_mismatch', 'job_id': task['job_id'], 'task_id': task_id}
        if status == 'complete':
            expected = self.downloads_root / task['relative_path']
            actual = Path(path or '').resolve()
            if actual != expected.resolve() or not actual.is_relative_to(self.downloads_root) or not actual.is_file():
                raise BrowserHandoffRejected('文件不属于本任务已登记的浏览器下载路径')
            if expected.is_symlink() or any(p.is_symlink() for p in expected.parents if p != self.downloads_root.parent):
                raise BrowserHandoffRejected('不接受符号链接下载路径')
            task['source_stat'] = self._handoff_stat(actual)
        task.update(status='handoff_pending' if status == 'complete' else status, download_id=download_id)
        if error:
            task['error'] = str(redact(str(error)))
        if self.state.task_accept_receipt(previous, task, enqueue=status != 'started'):
            return self.summary(self.state.get(task['job_id']))
        return None

    @staticmethod
    def _handoff_stat(path):
        stat = path.stat()
        return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns]

    def _complete_handoff(self, job, task):
        try:
            self._stage_handoff(job, task)
        except (ValueError, OSError) as error:
            task.update(status='handoff_failed', error='文件交接失败：' + str(redact(str(error))))
            self.state.task_put(task)
            raise

    def _stage_handoff(self, job, task):
        actual = self.downloads_root / task['relative_path']
        if not actual.is_relative_to(self.downloads_root) or actual.resolve() != actual or not actual.is_file():
            raise ValueError('浏览器下载副本路径或内容已改变')
        source_stat = task.get('source_stat') or self._handoff_stat(actual)
        if self._handoff_stat(actual) != source_stat:
            raise ValueError('浏览器下载副本路径或内容已改变')
        area = self.workspace.staging_dir(task['job_id'], 'handoff-' + (task.get('attempt_id') or task['task_id']))
        staged = self.workspace._safe(area / 'payload' / validate_name(task['name']))
        staged.parent.mkdir(exist_ok=True)
        if staged.exists():
            if sha256_file(staged) != sha256_file(actual):
                raise ValueError('下载暂存路径已有不同内容')
        else:
            partial = self.workspace._safe(area / 'partial')
            partial.unlink(missing_ok=True)
            shutil.copy2(actual, partial)
            if sha256_file(actual) != sha256_file(partial) or self._handoff_stat(actual) != source_stat:
                raise ValueError('浏览器文件交接校验失败')
            with partial.open('rb') as stream:
                os.fsync(stream.fileno())
            partial.replace(staged)
        directory = os.open(staged.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        task['staged_path'] = str(staged)
        task['handoff_sha256'] = sha256_file(staged)
        task['status'] = 'complete'
        self.state.task_put(task)
        # Recheck source identity before removing the browser copy.
        self._cleanup_browser_copies(job)

    def _active_run(self, job):
        if not job.get('current_run_id'):
            return None
        try:
            run = self.state.run_get(job['current_run_id'])
        except ValueError:
            return None
        return run if run['state'] in ('starting', 'running') else None

    def _archive_blocker(self, job):
        job_id = job['job_id']
        if job.get('delete_operation_id') or self._cancel_pending(job) or self._active_run(job) or job_id in self.state.queued():
            return 'active_work'
        if job.get('pending_retry') or self._pending_request(job_id).exists():
            return 'retry_pending'
        states = {task['status'] for task in self.state.tasks(job_id)}
        if states & {'pending', 'started'}:
            return 'active_work'
        if 'handoff_pending' in states:
            return 'handoff_pending'
        if job['status'] in ('captured', 'queued', 'processing', 'waiting_browser'):
            return 'active_work'
        if self.state.revocations(job_id):
            return 'browser_cleanup_pending'
        return None

    def _operation(self, operation_id, action, scope, job_id=None):
        if not isinstance(operation_id, str) or not operation_id or len(operation_id) > 128:
            raise ValueError('无效的操作 ID')
        digest = hashlib.sha256(json.dumps(scope, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        current = self.state.operation_get(operation_id)
        if current:
            if current.get('action') != action or current.get('scope') != digest:
                raise ValueError('操作 ID 已用于其他请求')
            return current, True
        return {'operation_id': operation_id, 'job_id': job_id, 'action': action, 'scope': digest,
                'outcome': 'accepted', 'reason_code': None}, False

    def _operation_result(self, record):
        result = {field: record[field] for field in ('operation_id', 'outcome', 'reason_code')}
        if record.get('deleted_job_id'):
            deleted_job_id = record['deleted_job_id']
            result.update(deleted_job_id=deleted_job_id, workspace_id=self.workspace_id,
                          browser_cleanup_pending=bool(self.state.revocations(deleted_job_id)))
        if record.get('result_job_id') or (record.get('job_id') and not record.get('deleted_job_id')):
            with contextlib.suppress(ValueError):
                result['job'] = self.summary(self.state.get(record.get('result_job_id') or record['job_id']))
        if 'items' in record:
            result['items'] = []
            for item in record['items']:
                result_item = dict(item)
                if item.get('reason_code') != 'job_not_found' and 'job_id' in item:
                    with contextlib.suppress(ValueError):
                        result_item['job'] = self.summary(self.state.get(item['job_id']))
                result['items'].append(result_item)
        return result

    def _request_cancellation(self, job, operation_id=None):
        pending = job.pop('pending_retry', {})
        for retry_id in (pending.get('operation_id'), job.pop('retry_operation_id', None)):
            previous = self.state.operation_get(retry_id)
            if previous and previous['outcome'] == 'accepted':
                previous.update(outcome='blocked', reason_code='cancel_in_progress')
                self.state.operation_put(previous)
        job.update(status='cancelling', cancel_requested=True, cancel_requested_at=timestamp(),
                   cancel_operation_id=operation_id, updated_at=timestamp())
        self.state.dequeue(job['job_id'])
        self.state.revoke_browser_tasks(job['job_id'])
        self.state.put(job, control=True)

    def cancel(self, job_id, operation_id=None):
        with self.state.write():
            job = self.state.get(job_id)
            operation, replay = self._operation(operation_id, 'cancel', job_id, job_id) if operation_id else (None, False)
            if not replay:
                if job.get('archived_at'):
                    if operation:
                        operation.update(outcome='conflict', reason_code='archived')
                elif self._cancel_pending(job):
                    if operation:
                        operation['reason_code'] = 'cancel_in_progress'
                elif (job['status'] == 'cancelled' and not job.get('pending_retry')) or (
                        job['status'] == 'ready' and not self._archive_blocker(job) and
                        Path(job['folder']).is_dir()):
                    if operation:
                        operation['outcome'] = 'completed'
                else:
                    self._request_cancellation(job, operation_id)
                if operation:
                    self.state.operation_put(operation)
        if self._cancel_pending(job):
            self._pending_request(job_id).unlink(missing_ok=True)
            job = self._finish_cancel_if_idle(job_id)
            if self._cancel_pending(job):
                self.kick(job_id)
        if operation_id:
            return self.operation_status(operation_id)
        return self.summary(job)

    def operation_status(self, operation_id):
        operation = self.state.operation_get(operation_id)
        if not operation:
            raise ValueError('找不到该操作')
        if operation['action'] == 'delete' and operation['outcome'] == 'accepted':
            self._finish_delete(operation['job_id'], operation_id)
            operation = self.state.operation_get(operation_id)
        elif operation['action'] == 'cancel' and operation['outcome'] == 'accepted':
            job = self._finish_cancel_if_idle(operation['job_id'])
            operation = self.state.operation_get(operation_id)
            if job['status'] == 'cancelled':
                operation.update(outcome='completed', reason_code=None)
                self.state.operation_put(operation)
        return self._operation_result(operation)

    def delete_job(self, job_id, operation_id, replacement_snapshot=None):
        if not isinstance(job_id, str) or not re.fullmatch(r'job_[a-zA-Z0-9_-]+', job_id):
            raise ValueError('无效的任务 ID')
        scope = job_id if replacement_snapshot is None else [job_id, replacement_snapshot]
        with self.state.write():
            operation, replay = self._operation(operation_id, 'delete', scope, job_id)
            if not replay:
                job = self.state.get(job_id)
                if replacement_snapshot is not None:
                    snapshot = normalize_snapshot(replacement_snapshot)
                    if snapshot['bug_id'] != job['bug_id']:
                        raise ValueError('请打开对应工单重新采集')
                if job.get('delete_operation_id'):
                    operation.update(outcome='blocked', reason_code='delete_pending')
                else:
                    if replacement_snapshot is not None:
                        operation.update(replacement_snapshot=snapshot, new_job_id='job_' + uuid.uuid4().hex)
                    job['delete_operation_id'] = operation_id
                    self._request_cancellation(job)
                self.state.operation_put(operation)
        result = self.operation_status(operation_id)
        if result['outcome'] == 'accepted':
            self.kick(job_id)
        return result

    def _finish_delete(self, job_id, operation_id):
        operation = self.state.operation_get(operation_id)
        if not operation or operation['outcome'] != 'accepted':
            return
        try:
            job = self.state.get(job_id)
        except ValueError:
            return
        with self._bug_lock(job['bug_id'], blocking=False) as acquired:
            if not acquired or self.state.operation_get(operation_id)['outcome'] != 'accepted':
                return
            job = self.state.get(job_id)
            if job.get('delete_operation_id') != operation_id or self._active_run(job):
                return
            try:
                staging = self.workspace._safe(self.root / '.iwork/staging' / job_id)
                if staging.exists():
                    shutil.rmtree(staging)
                for path in (self.root / '.iwork/progress' / (job_id + '.json'),
                             self._cancel_request(job_id), self._pending_request(job_id)):
                    self.workspace._safe(path).unlink(missing_ok=True)
                completed = dict(operation, outcome='completed', deleted_job_id=job_id,
                                 deleted_fingerprint=job['fingerprint'])
                if 'replacement_snapshot' in operation:
                    completed['result_job_id'] = operation['new_job_id']
                    self._capture(operation['replacement_snapshot'], previous_job_id=job_id,
                                  new_job_id=operation['new_job_id'], replacement=completed)
                else:
                    self.state.delete_job(job_id, completed)
            except (ValueError, OSError) as error:
                if self.state.operation_get(operation_id)['outcome'] == 'completed':
                    return
                job.pop('delete_operation_id')
                job.update(status='cancelled', cancel_requested=False, updated_at=timestamp(),
                           blocking_reason='任务清理失败：' + str(redact(str(error))))
                operation.update(outcome='blocked', reason_code='cleanup_failed')
                operation.pop('replacement_snapshot', None)
                with self.state.write():
                    self.state.put(job, control=True)
                    self.state.operation_put(operation)

    def resume(self, job_id, operation_id=None, target_ids=None):
        if target_ids is not None and (not isinstance(target_ids, list) or not target_ids or
                                      any(not isinstance(target, str) for target in target_ids)):
            raise ValueError('请选择有效的重试材料')
        target_ids = sorted(set(target_ids)) if target_ids is not None else None
        with self.state.write():
            job = self.state.get(job_id)
            if target_ids and not set(target_ids) <= set(ordered_targets(job['candidates'])):
                raise ValueError('材料不属于当前任务')
            operation, replay = self._operation(operation_id, 'resume', [job_id, target_ids], job_id) if operation_id else (None, False)
            reason = None
            if self._cancel_pending(job) or job.get('delete_operation_id'):
                reason = 'cancel_in_progress'
            elif job.get('archived_at'):
                reason = 'archived'
            elif operation_id and job.get('workspace_deleted'):
                reason = 'recapture_required'
            elif job.get('pending_retry') or job.get('retry_operation_id'):
                reason = 'retry_pending'
            elif operation_id and (self._active_run(job) or
                                   job['status'] in ('captured', 'queued', 'processing', 'waiting_browser')):
                reason = 'active_work'
            if not replay and operation:
                if reason:
                    operation.update(outcome='blocked', reason_code=reason)
                self.state.operation_put(operation)
            if not replay and not reason:
                job['pending_retry'] = {'operation_id': operation_id, 'target_ids': target_ids}
                self.state.put(job, control=True)
                self.state.enqueue(job_id)
        if replay or reason:
            return self.operation_status(operation_id) if operation_id else self.summary(job)
        with self._bug_lock(job['bug_id'], blocking=False) as acquired:
            if acquired:
                result = self._resume(job_id, target_ids, operation_id)
            else:
                if not operation_id:
                    with self.state.write():
                        if not self._cancel_pending(self.state.get(job_id)):
                            atomic_json(self._pending_request(job_id), {'resume': True})
                result = self.summary(self.state.get(job_id))
        self.kick(job_id)
        return self.operation_status(operation_id) if operation_id else result

    def _pending_request(self, job_id):
        return self.root / '.iwork/requests' / (job_id + '.json')

    @staticmethod
    def _failure_code(error):
        message = str(error).lower()
        if getattr(error, 'errno', None) == errno.ENOSPC or '磁盘空间不足' in message or 'no space left' in message:
            return 'insufficient_disk'
        if any(term in message for term in ('401', '403', '授权', '登录', 'expired', 'unauthorized', 'forbidden')):
            return 'authorization_expired'
        if LEGACY_ATTACHMENT_TIMEOUT in message or '等待浏览器启动附件下载超时' in message:
            return 'network_interrupted'
        if any(term in message for term in ('原工单页面', '原页面', 'no tab', 'tab was closed')):
            return 'page_unavailable'
        if any(term in message for term in ('网络', 'network', 'interrupted', 'timeout', '下载中断', 'timed out')):
            return 'network_interrupted'
        if any(term in message for term in ('校验', '交接', '副本路径', 'evidence cache')):
            return 'evidence_needs_review'
        return 'unknown'

    @staticmethod
    def _in_retry_scope(job, candidate):
        targets = job.get('retry_targets')
        return targets is None or candidate['target_id'] in targets

    def _material_targets(self, job):
        tasks = {task['candidate_id']: task for task in self.state.tasks(job['job_id'])}
        result = []
        previous_errors = {attempt['candidate']: attempt.get('error') for attempt in job['attempts']
                           if attempt.get('status') == 'failed'}
        for target, group in ordered_targets(job['candidates']).items():
            candidate = next((item for item in group if item['state'] == 'done'), None)
            if candidate:
                result.append({'target_id': target, 'name': candidate.get('name') or target, 'status': 'done'})
                continue
            candidate = next((item for item in group if item['state'] == 'waiting'), None) or group[-1]
            task = tasks.get(candidate['id'], {})
            failure = task.get('error') or candidate.get('failure_message') or previous_errors.get(candidate['id'])
            code = candidate.get('reason_code') or (self._failure_code(failure) if failure else None)
            if code == 'page_unavailable' and task.get('page_click') and LEGACY_ATTACHMENT_TIMEOUT in (failure or ''):
                code = 'network_interrupted'
            stage = ('handoff' if task.get('status') in ('handoff_pending', 'handoff_failed', 'complete') else
                     'download' if task or candidate['transport'] == 'http' else
                     'search' if candidate['transport'] == 'dws' else 'processing')
            action = ('refresh_sources' if code in ('page_unavailable', 'authorization_expired') else
                      'free_disk' if code == 'insufficient_disk' else
                      'review_evidence' if code == 'evidence_needs_review' else 'resume')
            result.append({'target_id': target, 'name': candidate.get('name') or target, 'status': candidate['state'],
                           'failure_stage': stage, 'reason_code': code, 'message': str(redact(failure or '')),
                           'next_action': action})
        return result

    def _retry_selection(self, job, target_ids):
        selection = set(target_ids) if target_ids is not None else None
        items = [target for target in self._material_targets(job)
                 if target['status'] != 'done' and (selection is None or target['target_id'] in selection)]
        blocked = {}
        for target in items:
            if target['next_action'] == 'refresh_sources':
                blocked[target['target_id']] = target['reason_code']
            elif target['next_action'] == 'free_disk':
                try:
                    check_disk_space(self.root)
                except (ValueError, OSError):
                    blocked[target['target_id']] = 'insufficient_disk'
        return items, blocked

    def _resume(self, job_id, target_ids=None, operation_id=None, enqueue=True):
        job = self.state.get(job_id)
        if self._cancel_pending(job) or job.get('archived_at'):
            return self.summary(job)
        if job.get('workspace_deleted'):
            if operation_id:
                return self._finish_retry(job, operation_id, 'blocked', 'recapture_required')
            return self._capture(job['snapshot'], retry_failed=True, previous_job_id=job_id)
        try:
            restored = self._restore_workspace_metadata(job)
            if restored:
                self._repair_log_sources(job)
                self._check_evidence(job)
                self._cleanup_browser_copies(job)
                self._cleanup_ingestions(job)
        except (ValueError, OSError) as error:
            if not operation_id:
                raise
            reason = self._failure_code(error)
            if reason == 'unknown':
                reason = 'evidence_needs_review'
            job.update(status='blocked', blocking_code=reason, blocking_reason=str(redact(str(error))))
            return self._finish_retry(job, operation_id, 'blocked', reason)
        if not restored:
            self._retire_deleted_workspace(job)
            if operation_id:
                return self._finish_retry(self.state.get(job_id), operation_id, 'blocked', 'recapture_required')
            return self._capture(job['snapshot'], retry_failed=True, previous_job_id=job_id)
        items, blocked = self._retry_selection(job, target_ids) if operation_id else ([], {})
        if operation_id:
            selected = [target['target_id'] for target in items if target['target_id'] not in blocked]
            results = [{'target_id': target['target_id'], 'outcome': 'blocked' if target['target_id'] in blocked else 'accepted',
                        'reason_code': blocked.get(target['target_id'])} for target in items]
            if not selected:
                reason = next(iter(blocked.values()), 'no_retryable_targets')
                if blocked:
                    job.update(blocking_code=reason, blocking_reason=next(
                        (target['message'] for target in items if target['reason_code'] == reason), reason))
                    if not job.get('artifacts'):
                        job['status'] = 'blocked'
                return self._finish_retry(job, operation_id, 'blocked', reason, results)
            job['retry_targets'] = selected
        elif target_ids is not None:
            job['retry_targets'] = target_ids
        else:
            job.pop('retry_targets', None)
        with self.state.write():
            if self._cancel_pending(self.state.get(job_id)):
                return self.summary(self.state.get(job_id))
            self._reset_retry_candidates(job)
            job['status'] = 'captured'
            job.pop('pending_retry', None)
            job.pop('blocking_code', None)
            job.pop('blocking_reason', None)
            job['gaps'] = (list(job['snapshot']['coverage']['gaps']) + job.get('evidence_gaps', []) +
                           job.get('browser_cleanup_gaps', []) + self._processing_gaps(job))
            if job['snapshot']['coverage'].get('complete') is not True and not job['snapshot']['coverage']['gaps']:
                job['gaps'].append('页面采集完整性未证实')
            if operation_id:
                operation = self.state.operation_get(operation_id)
                operation['items'] = results
                self.state.operation_put(operation)
                job['retry_operation_id'] = operation_id
            self.state.put(job, control=True)
            if enqueue:
                self.state.enqueue(job_id)
        self._pending_request(job_id).unlink(missing_ok=True)
        self.kick(job_id)
        return self.summary(job)

    def _finish_retry(self, job, operation_id, outcome, reason, items=()):
        with self.state.write():
            if self._cancel_pending(self.state.get(job['job_id'])):
                return self.summary(self.state.get(job['job_id']))
            job.pop('pending_retry', None)
            self.state.dequeue(job['job_id'])
            self.state.put(job, control=True)
            operation = self.state.operation_get(operation_id)
            operation.update(outcome=outcome, reason_code=reason, items=list(items))
            self.state.operation_put(operation)
        return self.summary(job)

    def _complete_retry_operation(self, job_id, operation_id, reason=None):
        with self.state.write():
            job = self.state.get(job_id)
            record = self.state.operation_get(operation_id)
            if (self._cancel_pending(job) or job.get('retry_operation_id') != operation_id or
                    not record or record['outcome'] != 'accepted'):
                return
            targets = {item['target_id']: item for item in self._material_targets(job)}
            for item in record['items']:
                if item['outcome'] == 'accepted':
                    target = targets.get(item['target_id'], {})
                    if target.get('status') == 'done':
                        item['outcome'] = 'completed'
                    else:
                        item.update(outcome='blocked', reason_code=reason or target.get('reason_code') or 'unknown')
            if any(item['outcome'] == 'completed' for item in record['items']):
                record['outcome'] = 'completed'
            else:
                record.update(outcome='blocked', reason_code=reason or next(
                    (item['reason_code'] for item in record['items'] if item.get('reason_code')), 'unknown'))
            self.state.operation_put(record)
            job.pop('retry_operation_id', None)
            job.pop('retry_targets', None)
            self.state.put(job, control=True)

    def _reset_retry_candidates(self, job):
        job_id = job['job_id']
        tasks = self.state.tasks(job_id)
        active_candidates = {t['candidate_id'] for t in tasks
                             if t['status'] in ('pending', 'started', 'complete', 'handoff_pending')}
        active_targets = {c['target_id'] for c in job['candidates']
                          if c['state'] == 'waiting' and c['id'] in active_candidates}
        for candidate in job['candidates']:
            if (self._in_retry_scope(job, candidate) and candidate['state'] == 'failed' and
                    candidate['target_id'] not in active_targets):
                candidate['state'] = 'pending'
        for task in tasks:
            if task['status'] in ('failed', 'revoked', 'handoff_failed'):
                for candidate in job['candidates']:
                    if candidate['id'] == task['candidate_id']:
                        if not self._in_retry_scope(job, candidate) or candidate['state'] in ('done', 'skipped'):
                            continue
                        # Let preferred sources run before re-enqueuing the browser
                        # fallback; a recovered group file may satisfy this target.
                        preferred = any(other['target_id'] == candidate['target_id'] and
                            other['priority'] < candidate['priority'] and other['state'] == 'pending'
                            for other in job['candidates'])
                        if preferred:
                            candidate['state'] = 'pending'
                        else:
                            self._reset_browser_task(task, candidate.get('name'))
                            candidate['state'] = 'waiting'

    def archive_jobs(self, job_ids, operation_id, restore=False):
        if (not isinstance(job_ids, list) or not 0 < len(job_ids) <= 200 or
                any(not isinstance(job_id, str) for job_id in job_ids)):
            raise ValueError('请选择 1 至 200 个任务')
        job_ids = list(dict.fromkeys(job_ids))
        with self.state.write():
            operation, replay = self._operation(operation_id, 'unarchive' if restore else 'archive', sorted(job_ids))
            if not replay:
                operation['items'] = []
                self.state.operation_put(operation)
        for job_id in job_ids:
            job = next((entry for entry in self.state.jobs() if entry['job_id'] == job_id), None)
            lock = self._bug_lock(job['bug_id'], blocking=False) if (job and not restore) else contextlib.nullcontext(True)
            with lock as acquired, self.state.write():
                operation = self.state.operation_get(operation_id)
                if any(item['job_id'] == job_id for item in operation['items']):
                    continue
                reason = self._archive_one(job_id, restore) if acquired else 'active_work'
                operation['items'].append({'job_id': job_id, 'outcome': 'blocked' if reason else 'completed',
                                           'reason_code': reason})
                if len(operation['items']) == len(job_ids):
                    operation['outcome'] = 'completed'
                self.state.operation_put(operation)
        return self._operation_result(self.state.operation_get(operation_id))

    def _archive_one(self, job_id, restore):
        try:
            job = self.state.get(job_id)
        except ValueError:
            return 'job_not_found'
        if job.get('delete_operation_id'):
            return 'delete_pending'
        if bool(job.get('archived_at')) == (not restore):
            return None
        if not restore:
            blocker = self._archive_blocker(job)
            if blocker:
                return blocker
        job['archived_at'] = None if restore else timestamp()
        self.state.put(job, control=True)
        return None

    def refresh_sources(self, job_id, operation_id, snapshot):
        scope = [job_id, snapshot]
        snapshot = normalize_snapshot(snapshot)
        job = self.state.get(job_id)
        with self._bug_lock(job['bug_id'], blocking=False) as acquired, self.state.write():
            operation, replay = self._operation(operation_id, 'refresh_sources', scope, job_id)
            if not replay:
                job = self.state.get(job_id)
                reason = None
                if snapshot['bug_id'] != job['bug_id']:
                    reason = 'wrong_ticket'
                elif job.get('workspace_deleted'):
                    reason = 'recapture_required'
                elif job.get('archived_at'):
                    reason = 'archived'
                elif not acquired or self._archive_blocker(job) not in (None, 'browser_cleanup_pending'):
                    reason = 'active_work'
                elif fingerprint(snapshot) == job['fingerprint']:
                    changed = self._refresh_runtime_sources(job, snapshot, unfinished_only=True)
                else:
                    changed = self._refresh_page_attachment_sources(job, snapshot)
                    if not changed:
                        reason = 'snapshot_changed'
                if reason:
                    operation.update(outcome='blocked', reason_code=reason)
                else:
                    for candidate in job['candidates']:
                        if candidate['id'] in changed and candidate.get('reason_code') in (
                                None, 'page_unavailable', 'authorization_expired'):
                            candidate.update(reason_code='unknown', failure_message='')
                    job.pop('blocking_code', None)
                    job.pop('blocking_reason', None)
                    self.state.put(job, control=True)
                    operation['outcome'] = 'completed'
                self.state.operation_put(operation)
        return self._operation_result(operation)

    def recapture(self, previous_job_id, operation_id, snapshot):
        scope = [previous_job_id, snapshot]
        snapshot = normalize_snapshot(snapshot)
        job = self.state.get(previous_job_id)
        if snapshot['bug_id'] != job['bug_id']:
            raise ValueError('请打开对应工单重新采集')
        record, replay = self._operation(operation_id, 'recapture', scope, previous_job_id)
        if replay and record['outcome'] != 'accepted':
            return self._operation_result(record)
        with self._bug_lock(job['bug_id'], blocking=False) as acquired:
            if not acquired:
                if replay:
                    return self._operation_result(self.state.operation_get(operation_id))
                raise ValueError('该工单正在处理中，请稍后再试')
            with self.state.write():
                record, replay = self._operation(operation_id, 'recapture', scope, previous_job_id)
                if not replay:
                    record['new_job_id'] = 'job_' + uuid.uuid4().hex
                    self.state.operation_put(record)
            if record['outcome'] == 'accepted':
                existing = self.state.find(fingerprint(snapshot))
                result = self.summary(existing) if existing and not existing.get('archived_at') and \
                    existing['job_id'] == record['new_job_id'] else self._capture(
                        snapshot, previous_job_id=previous_job_id, new_job_id=record['new_job_id'])
                record.update(result_job_id=result['job_id'], outcome='completed')
                self.state.operation_put(record)
        return self._operation_result(record)

    def dispatch(self, method, params):
        if params.get('workspace_id') and params['workspace_id'] != self.workspace_id and method != 'browser_result':
            raise ValueError('工作区已切换，请刷新后重试')
        if method in ('ping', 'list_jobs', 'browser_poll', 'status', 'operation_status') and self.auto_wake:
            if self.state.queued() or self.pending_cancellations():
                self.wake_scheduler()
        if method == 'ping':
            archives = ['zip', 'tar', 'gzip']
            if shutil.which('7z'):
                archives.append('7z')
                if shutil.which('unrar'):
                    archives.append('rar')
            return {'version': __version__, 'capabilities': {'dws': self.dws.available(), 'failed_task_management': True,
                    'ocr': bool(shutil.which('tesseract')), 'archives': archives},
                    'workspace_root': str(self.root), 'workspace_id': self.workspace_id,
                    'staging_root': str(self.root / '.iwork/staging'),
                    'recovery_catalog': str(self.recovery_catalog),
                    'disk_free': shutil.disk_usage(self.root).free}
        if method == 'capture':
            if 'replace_job_id' in params:
                return self.delete_job(params['replace_job_id'], params['operation_id'], params['snapshot'])
            if 'previous_job_id' in params:
                return self.recapture(params['previous_job_id'], params['operation_id'], params['snapshot'])
            return self.capture(params['snapshot'], retry_failed=params.get('retry_failed', False),
                                automatic=params.get('automatic', False), prompt_existing=params.get('prompt_existing', False))
        if method == 'status':
            return self.summary(self.state.get(params['job_id']))
        if method == 'list_jobs':
            view = params.get('view', 'default')
            if view not in ('default', 'archived'):
                raise ValueError('未知任务视图')
            def sort_key(job):
                try:
                    when = datetime.fromisoformat(job['updated_at']).timestamp()
                except (ValueError, KeyError, TypeError):
                    when = float('-inf')
                return (0 if job['status'] in ACTIVE_JOB_STATUSES else 1, -when)
            jobs = self.state.jobs()
            ordered = sorted((job for job in jobs if bool(job.get('archived_at')) == (view == 'archived')),
                             key=sort_key)
            total = len(ordered)
            offset = max(0, int(params.get('offset', 0) or 0))
            limit = max(1, min(int(params.get('limit', 50) or 50), 200))
            if params.get('focus_job_id'):
                for index, job in enumerate(ordered):
                    if job['job_id'] == params['focus_job_id']:
                        offset = index // limit * limit
                        break
            page = ordered[offset:offset + limit]
            return {'jobs': [self.summary(job) for job in page], 'total': total,
                    'deleted_job_ids': self.state.deleted_job_ids(),
                    'offset': offset, 'limit': limit, 'view': view, 'workspace_id': self.workspace_id}
        if method == 'job_detail':
            summary = self.summary(self.state.get(params['job_id']))
            return {'job': summary, 'targets': self._material_targets(self.state.get(params['job_id']))}
        if method == 'operation_status':
            return self.operation_status(params['operation_id'])
        if method == 'delete_job':
            return self.delete_job(params['job_id'], params['operation_id'])
        if method in ('archive_jobs', 'unarchive_jobs'):
            return self.archive_jobs(params['job_ids'], params['operation_id'], restore=method == 'unarchive_jobs')
        if method == 'refresh_sources':
            return self.refresh_sources(params['job_id'], params['operation_id'], params['snapshot'])
        if method == 'browser_poll':
            return self.browser_poll()
        if method == 'browser_result':
            return self.browser_result(**params)
        if method == 'resume':
            return self.resume(params['job_id'], params.get('operation_id'), params.get('target_ids'))
        if method == 'cancel':
            return self.cancel(params['job_id'], operation_id=params.get('operation_id'))
        if method == 'open':
            job = self.state.get(params['job_id'])
            if params['kind'] not in ('folder', 'report'):
                raise ValueError('不支持的打开类型')
            if params['kind'] == 'report':
                self.refresh_report(job['job_id'])
            path = job['folder'] if params['kind'] == 'folder' else str(Path(job['folder']) / 'bugreport.md')
            subprocess.Popen(['xdg-open', path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return {'opened': True}
        raise ValueError('未知操作：' + str(method))

    def refresh_report(self, job_id):
        job = self.state.get(job_id)
        with self._bug_lock(job['bug_id'], blocking=False) as acquired:
            if not acquired:
                return
            job = self.state.get(job_id)
            if job.get('workspace_deleted'):
                raise ValueError('旧任务的目录已删除，请选择重新采集的新任务')
            if not self._restore_workspace_metadata(job):
                raise ValueError('工单目录已删除，请点击采集当前工单或重试')
            self._merge_current(job)
            compact_single_files(self.workspace, job)
            self._save(job)
            cleanup_single_files(self.workspace, job)
            current = Path(job['folder']) / '.iwork/manifest.json'
            manifest = json.loads(current.read_text())
            manifest['layout_cleanup'] = job.get('layout_cleanup', {})
            atomic_json(current, manifest)
            self.state.put(job)

    def kick(self, job_id):
        if self.auto_wake:
            self.wake_scheduler()

    def wake_scheduler(self):
        lock_dir = self.root / '.iwork/locks'
        lock_dir.mkdir(parents=True, exist_ok=True)
        with (lock_dir / 'scheduler.lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                # A live scheduler rechecks the committed queue before idle exit.
                return
            fcntl.flock(lock, fcntl.LOCK_UN)
        subprocess.Popen([sys.executable, '-m', 'iwork_collector', '--root', str(self.root),
                          '--downloads-root', str(self.downloads_root), 'scheduler'],
                         cwd=Path(__file__).resolve().parent.parent,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
