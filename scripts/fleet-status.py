#!/usr/bin/env python3
"""Administrator fleet monitor and managed Relay restart. Run on VPS or tunnel its HTTPS port over SSH."""
import argparse
import json
import os
import re
import secrets
from pathlib import Path
import ssl
import sys
import time
import urllib.error
import urllib.request


def restart(args, opener, monitor, data):
    slot = args.restart

    def target(snapshot):
        return next((r for r in snapshot['nodes'] if r['slot'] == slot and r['telemetryFresh']), None)

    row = target(data)
    if not row:
        print('找不到在线且有最新状态的目标槽位。', file=sys.stderr)
        return 1
    report = row['report']
    instance = report.get('restartInstance')
    if not instance or not report.get('nodeId'):
        print('该节点尚不支持远程重启。', file=sys.stderr)
        return 1
    command = urllib.request.Request(args.url.rstrip('/') + '/admin/restart/' + slot, method='POST',
        headers={'Authorization': 'Bearer ' + args.restart_token_file.read_text().strip(),
                 'If-Match': f'"{instance}"'})
    try:
        with opener.open(command, timeout=13) as response:
            accepted = response.status == 202 and json.load(response).get('result') == 'accepted'
    except urllib.error.HTTPError as error:
        if error.code == 504:
            accepted = False
        elif error.code in (409, 412):
            print('拒绝重启，未排队。原因为', json.load(error)['result'], file=sys.stderr)
            return 1
        else:
            print('重启请求失败，HTTP', error.code, file=sys.stderr)
            return 1
    except (OSError, ValueError):
        accepted = False
    print('节点已接受重启，等待新实例上线。' if accepted else '未收到确认，仅查询状态，不重发指令。', flush=True)
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        try:
            with opener.open(monitor, timeout=5) as response:
                current = target(json.load(response))
        except (OSError, ValueError):
            current = None
        fresh = current['report'] if current else {}
        if (fresh.get('nodeId') == report['nodeId'] and fresh.get('restartInstance')
                and fresh['restartInstance'] != instance and fresh.get('nativeConnected') is True):
            print('已确认新实例上线并连接原生服务。', slot, fresh.get('name', ''))
            return 0
        time.sleep(2)
    print('未能确认新实例上线，请核对节点状态。', file=sys.stderr)
    return 2


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--url', default='https://127.0.0.1:80')
    parser.add_argument('--token-file', type=Path, default=Path('/var/lib/rivo-gateway/monitor-token'))
    parser.add_argument('--ca-file', default='/var/lib/rivo-gateway/server.pem')
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--restart-token-file', type=Path, default=Path('/var/lib/rivo-gateway/restart-token'))
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument('--restart', metavar='SLOT', help='Restart one idle managed Relay by exact slot ID')
    actions.add_argument('--init-restart-token', action='store_true', help='Create a separate restart credential (0600)')
    actions.add_argument('--init-token', action='store_true', help='Create local admin token once (0600); never overwrite')
    args = parser.parse_args()
    if args.restart is not None and (args.json or not re.fullmatch('[0-9a-f]{32}', args.restart)):
        parser.error('--restart 仅接受一个完整的 32 位小写十六进制槽位 ID，不能与 --json 同用')
    try:
        if args.init_token or args.init_restart_token:
            path = args.restart_token_file if args.init_restart_token else args.token_file
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, 'w') as stream:
                stream.write(secrets.token_hex(32) + '\n')
            print('管理员令牌已创建；请确保网关服务用户可读取。')
            return 0
        from urllib.parse import urlsplit
        if urlsplit(args.url).scheme != 'https':
            raise ValueError('HTTPS required')
        # Trust only the supplied certificate; localhost tunnels need not match its IP SAN.
        context = ssl.create_default_context(cafile=args.ca_file)
        context.check_hostname = False
        request = urllib.request.Request(args.url.rstrip('/') + '/admin/monitor',
                    headers={'Authorization': 'Bearer ' + args.token_file.read_text().strip()})
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                return None
        opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=context), NoRedirect())
        with opener.open(request, timeout=10) as response:
            data = json.load(response)
        if args.restart:
            return restart(args, opener, request, data)
        if args.json:
            print(json.dumps(data, ensure_ascii=False, indent=2))
        else:
            print(f"槽位 {data['registeredSlots']} | 在线 {data['onlineSlots']} | 新鲜节点报告 {data['reportingRelayNodes']}")
            scope = '完整' if data['appCoverageComplete'] else '部分，未上报不计为零'
            print(f"活跃 App 配对 {data['activePairings']}（{scope}；跨节点不按物理设备去重）")
            print('在线\t槽位 ID\t节点名称\t版本码\t活跃配对\t请求/SSE\t数据通道\t更新状态')
            for row in data['nodes']:
                report, apps = row['report'], row['apps']
                update = report.get('update', {})
                print('\t'.join(map(str, [
                    '是' if row['online'] else '否', row['slot'], report.get('name') or report.get('nodeId') or row['slot'],
                    str(report.get('releaseCode', '?')) + ('' if row['telemetryFresh'] else '（过期/未知）'),
                    apps['activePairings'] if apps else '?', apps['inFlightRequests'] if apps else '?',
                    row['dataConnections'], update.get('phase', '?') + ':' + update.get('reason', '')])))
        return 0
    except (OSError, ValueError) as error:
        print('监控查询失败：' + type(error).__name__ + '；检查服务、证书与管理员令牌文件。', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
