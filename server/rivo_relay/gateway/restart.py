"""Single-node restart over the existing authenticated control socket."""
import asyncio
import hmac
import os
import re
import secrets
import time

import aiohttp
from aiohttp import web

from .monitor import snapshot
from ..observability import event
from ..update_gate import NATIVE_UPDATE_BLOCKERS

RESULTS = NATIVE_UPDATE_BLOCKERS | {
    'accepted', 'unknown', 'node_busy', 'stale_command', 'update_in_progress',
    'active_requests', 'queue_check_busy', 'database_busy',
    'queue_pending_or_unknown', 'submission_pending_or_unknown',
}


def managed_idle(update, code):
    return (update.get('phase') == 'idle' and update.get('stale') is False
            and type(code) is int and code > 0
            and update.get('activeCode') == code == update.get('latestCode'))


def valid_deadline(value):
    return type(value) is int and 0 < value - time.time() <= 12


async def handle(request):
    gateway = request.app['fleet_gateway']
    try:
        token = (gateway.keys_file.parent / 'restart-token').read_text().strip()
    except OSError:
        token = ''
    supplied = request.headers.get('Authorization', '').encode()
    if len(token) < 32 or not hmac.compare_digest(supplied, ('Bearer ' + token).encode()):
        raise web.HTTPForbidden()
    slot = request.match_info['slot']
    row = next((r for r in snapshot(gateway)['nodes'] if r['slot'] == slot), None)

    def result(reason, status=409):
        event('gateway_restart', node=slot, outcome=reason)
        return web.json_response({'result': reason}, status=status, headers={'Cache-Control': 'no-store'})

    if row is None:
        raise web.HTTPNotFound()
    if not row['telemetryFresh']:
        return result('offline_or_stale')
    report = row['report']
    instance = report.get('restartInstance')
    if report['kind'] != 'relay' or not instance or not report.get('nodeId'):
        return result('unsupported')
    if request.headers.get('If-Match') != f'"{instance}"':
        return result('instance_changed', 412)
    if slot in gateway.restarts:
        return result('already_pending')
    if not managed_idle(report.get('update', {}), report.get('releaseCode')):
        return result('update_in_progress')
    if report.get('nativeConnected') is not True:
        return result('native_state_unknown')

    ws = gateway.nodes[slot]
    command_id = secrets.token_hex(16)
    reply = asyncio.get_running_loop().create_future()
    gateway.restarts[slot] = (ws, command_id, reply)
    event('gateway_restart_requested', node=slot, request_id=command_id)
    try:
        async with asyncio.timeout(10):
            await ws.send_json({'restart': command_id, 'instance': instance,
                                'nodeId': report['nodeId'], 'expires': int(time.time()) + 9})
            reason = await reply
    except (TimeoutError, OSError, RuntimeError):
        reason = 'unknown'
    finally:
        gateway.restarts.pop(slot, None)
    return result(reason, {'accepted': 202, 'unknown': 504}.get(reason, 409))


def acknowledge(gateway, slot, ws, message):
    pending = gateway.restarts.get(slot)
    if not pending or pending[0] is not ws or pending[2].done():
        return
    if message is None:
        pending[2].set_result('unknown')
    elif isinstance(message, dict) and message.get('restartId') == pending[1]:
        result = message.get('result')
        pending[2].set_result(result if isinstance(result, str) and result in RESULTS else 'unknown')


async def dispatch(local, ws, message):
    """Only a fixed, loopback operation. The agent credential never crosses the tunnel."""
    command_id = message.get('restart')
    if not isinstance(command_id, str) or not re.fullmatch('[0-9a-f]{32}', command_id):
        return
    result = 'stale_command'
    token = os.environ.get('RIVO_UPDATE_TOKEN')
    if token and os.environ.get('RIVO_MANAGED_NODE') == '1' and valid_deadline(message.get('expires')):
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=7)) as client:
                async with client.post(local + '/internal/restart', json=message, allow_redirects=False,
                                       headers={'Authorization': 'Bearer ' + token}) as response:
                    body = await response.json()
                    result = body.get('result')
                    if result not in RESULTS or (result == 'accepted') != (response.status == 202):
                        result = 'unknown'
        except (OSError, TimeoutError, aiohttp.ClientError, ValueError, TypeError, AttributeError):
            result = 'unknown'
    await ws.send_json({'restartId': command_id, 'result': result})
