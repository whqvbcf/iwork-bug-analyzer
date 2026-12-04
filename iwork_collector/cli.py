"""CLI entry points for collection, native host installation and offline verification."""

import argparse
import json
import os
import sys
import time
import uuid
from pathlib import Path

from .demo import demo
from .install import EXTENSION_ID, install_native
from .models import redact
from .native import serve
from .scheduler import Scheduler
from .service import Service, timestamp


def main(argv=None):
    parser = argparse.ArgumentParser(description='iWork 工单证据采集与报告')
    parser.add_argument('--root', default=str(Path.home() / 'iwork_space'))
    parser.add_argument('--downloads-root', help='浏览器实际下载目录，默认 ~/Downloads')
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('doctor')
    commands.add_parser('demo')
    collect = commands.add_parser('collect')
    collect.add_argument('snapshot', type=Path)
    collect.add_argument('--allow-local', action='store_true', help='信任本机快照中的本地文件引用')
    for name in ('status', 'resume', 'cancel', 'detail', 'refresh-sources', 'recapture'):
        command = commands.add_parser(name)
        command.add_argument('job_id')
        if name in ('refresh-sources', 'recapture'):
            command.add_argument('snapshot', type=Path)
        if name in ('resume', 'cancel', 'refresh-sources', 'recapture'):
            command.add_argument('--operation-id')
        if name == 'resume':
            command.add_argument('--target', action='append')
    worker = commands.add_parser('worker')
    worker.add_argument('--wait-lock', action='store_true')
    worker.add_argument('--run-id')
    worker.add_argument('job_id')
    listing = commands.add_parser('list')
    listing.add_argument('--archived', action='store_true')
    listing.add_argument('--offset', type=int, default=0)
    listing.add_argument('--limit', type=int, default=50)
    for name in ('archive', 'unarchive'):
        command = commands.add_parser(name)
        command.add_argument('job_ids', nargs='+')
        command.add_argument('--operation-id')
    commands.add_parser('operation-status').add_argument('operation_id')
    commands.add_parser('daemon')
    commands.add_parser('scheduler')
    native = commands.add_parser('native')
    native.add_argument('origin', nargs='?')
    native.add_argument('--extension-id', default=EXTENSION_ID)
    installer = commands.add_parser('install-native')
    installer.add_argument('--output', type=Path, help='仅准备注册文件，不写入浏览器配置')
    installer.add_argument('--extension-id', default=EXTENSION_ID)
    args = parser.parse_args(argv)
    service = None
    try:
        if args.command == 'install-native':
            result = install_native(args.root, args.output, args.extension_id, args.downloads_root)
        else:
            service = Service(args.root, downloads_root=args.downloads_root)
            if args.command == 'doctor':
                result = service.dispatch('ping', {})
                result.update(extension_id=EXTENSION_ID,
                              setup=['加载 extension/ 未打包扩展', '执行 install-native 完成用户级注册',
                                     '在真实工单验证选择器和附件下载'])
            elif args.command == 'demo':
                result = demo(service)
            elif args.command == 'collect':
                summary = service.capture(json.loads(args.snapshot.read_text()), trusted=args.allow_local,
                                          retry_failed=True)
                result = service.wait_stable(summary['job_id'])
            elif args.command == 'status':
                result = service.dispatch('status', {'job_id': args.job_id})
            elif args.command == 'resume':
                if args.operation_id or args.target:
                    result = service.resume(args.job_id, args.operation_id or uuid.uuid4().hex, args.target)
                else:
                    summary = service.resume(args.job_id)
                    result = service.wait_stable(summary['job_id'])
            elif args.command == 'cancel':
                result = service.cancel(args.job_id, args.operation_id)
            elif args.command == 'list':
                result = service.dispatch('list_jobs', {'view': 'archived' if args.archived else 'default',
                                                        'offset': args.offset, 'limit': args.limit})
            elif args.command == 'detail':
                result = service.dispatch('job_detail', {'job_id': args.job_id})
            elif args.command in ('archive', 'unarchive'):
                result = service.archive_jobs(args.job_ids, args.operation_id or uuid.uuid4().hex,
                                              restore=args.command == 'unarchive')
            elif args.command == 'operation-status':
                result = service.dispatch('operation_status', {'operation_id': args.operation_id})
            elif args.command in ('refresh-sources', 'recapture'):
                snapshot = json.loads(args.snapshot.read_text())
                operation_id = args.operation_id or uuid.uuid4().hex
                action = service.refresh_sources if args.command == 'refresh-sources' else service.recapture
                result = action(args.job_id, operation_id, snapshot)
            elif args.command == 'worker':
                code = 1
                try:
                    service.run(args.job_id, wait_for_lock=args.wait_lock, run_id=args.run_id)
                    code = 0
                finally:
                    if args.run_id:
                        try:
                            run = service.state.run_get(args.run_id)
                            if run['state'] == 'running' and run.get('pid') == os.getpid():
                                run.update(state='exited', exit_code=code, ended_at=timestamp())
                                service.state.run_put(run)
                        except ValueError:
                            pass
                return 0
            elif args.command == 'native':
                if args.origin and args.origin != 'chrome-extension://' + args.extension_id + '/':
                    raise ValueError('未注册的扩展来源')
                serve(service)
                return 0
            elif args.command in ('daemon', 'scheduler'):
                Scheduler(service).run_forever()
                result = {'scheduler': 'idle'}
            else:
                raise ValueError('未支持的操作')
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (ValueError, OSError, KeyError) as exc:
        print(json.dumps({'error': str(redact(str(exc)))}, ensure_ascii=False), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    finally:
        if service:
            service.close()
