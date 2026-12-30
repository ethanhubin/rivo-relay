"""Compact mobile transport views; canonical native history stays untouched."""
from __future__ import annotations

import hashlib
import json
import re


def _node_fields(source, keys):
    # Omit oversized metadata rather than truncating an identity or generation.
    result = {}
    for key in keys:
        if key not in source:
            continue
        value = source[key]
        if (value is None or isinstance(value, bool)
                or isinstance(value, int) and value.bit_length() <= 64
                or isinstance(value, str) and len(value) <= 256):
            result[key] = value
    return result


def node_runtime(status: dict) -> dict:
    """Only connection metadata belongs in Android's 64 KiB /v1/node probe."""
    result = _node_fields(status, (
        'runtime', 'displayName', 'connected', 'generation', 'supportedRuntimeVersion',
        'transport', 'runtimeId', 'runtimeMode', 'preferredWriter', 'pinnedWriterCount',
        'desktopShared', 'desktopVerification', 'sessionIsolation', 'metadataConnected',
        'ownedWriter', 'platform', 'version', 'hostCommands', 'workspaceWrites', 'error',
    ))
    if isinstance(status.get('writerGenerations'), dict):
        result['writerGenerations'] = _node_fields(status['writerGenerations'], ('app_server', 'desktop'))
    bridge = status.get('bridge')
    if isinstance(bridge, dict):
        result['bridge'] = _node_fields(bridge, (
            'available', 'writerReady', 'connectionState', 'protocolVersion', 'provenance', 'error',
        ))
        if isinstance(bridge.get('capabilities'), dict):
            result['bridge']['capabilities'] = _node_fields(bridge['capabilities'], (
                'nativeRpc', 'sharedNotifications', 'humanResponses', 'desktopOwnedTools', 'nativeHostProbe',
            ))
    # Legacy backend flags are also merged into top-level capabilities. The
    # versioned operation declaration is produced separately by the adapter.
    flags = status.get('capabilities')
    if isinstance(flags, dict):
        legacy = _node_fields(flags, ('runtime',))
        if len(flags) <= 32:
            legacy.update({key: value for key, value in flags.items()
                           if isinstance(key, str) and len(key) <= 64 and key.isascii()
                           and key.isidentifier() and isinstance(value, bool)})
        result['capabilities'] = legacy
    return result


def _item(item: dict, *, thread_id=None, turn_id=None, compact_images=False, completed=False) -> dict:
    kind = str(item.get("type", "")).replace("_", "").lower()
    result = item.get("result")
    status = str(item.get("status") or "").casefold().replace("_", "").replace("-", "")
    image_complete = (not item.get("failure") and status not in {"failed", "error", "canceled", "cancelled", "inprogress", "running", "interrupted"}
                      and (completed or status in {"completed", "succeeded", "success"}))
    if (compact_images and image_complete and item.get("type") in {"imageGeneration", "ImageGeneration"} and isinstance(result, str) and 0 < len(result) <= 90 * 1024 * 1024 and result.strip()
            and all(isinstance(value, str) and 0 < len(value) <= 256 for value in (thread_id, turn_id, item.get("id")))):
        value = result.strip()
        # Native result is either a source or inline image bytes. Keep existing
        # URLs/paths; media registration has already retained inline bytes.
        if not value.startswith(("http://", "https://", "/", "\\")) and not re.match(r"^[A-Za-z]:[\\/]", value):
            identity = hashlib.sha256(json.dumps([thread_id, turn_id, item["id"]], separators=(",", ":")).encode()).hexdigest()
            return {**item, "result": f"/v1/media/library/{identity}/content", "mediaRef": True}
    if kind != "commandexecution":
        return item
    # Allowlist keeps command text, output, parsed actions and future bulky fields
    # out of the mobile history while preserving identity and execution state.
    return {key: item[key] for key in ("id", "type", "status", "exitCode", "durationMs") if key in item}


def _turn(turn: dict, *, thread_id=None, compact_images=False) -> dict:
    if not isinstance(turn.get("items"), list):
        return turn
    return {**turn, "items": [_item(item, thread_id=thread_id, turn_id=turn.get("id"), compact_images=compact_images, completed=turn.get("status") in {"completed", "interrupted", "failed"}) for item in turn["items"]]}


def client_history(payload: dict, *, compact_images=False) -> dict:
    result = dict(payload)
    if isinstance(payload.get("turns"), list):
        result["turns"] = [_turn(turn, thread_id=payload.get("id") or payload.get("threadId"), compact_images=compact_images) for turn in payload["turns"]]
    if isinstance(payload.get("thread"), dict):
        result["thread"] = client_history(payload["thread"], compact_images=compact_images)
    return result


def notification_view(payload: dict) -> dict:
    """Task observers need identities and outcomes, including on catch-up pages."""
    def fields(source, *names):
        return {name: source[name] for name in names if name in source}

    result = fields(payload, "nativeRevision", "nativeSync", "nextCursor")
    thread = payload.get("thread")
    turns = [fields(turn, "id", "status") for turn in (thread or payload).get("turns", [])]
    if thread is None:
        return {**result, "turns": turns}
    result.update(fields(payload, "activity", "status", "activeTurnId"))
    result["thread"] = {**fields(thread, "id", "name", "preview"), "turns": turns}
    result["requests"] = [fields(request, "key") for request in payload.get("requests", [])]
    result["queue"] = [fields(task, "status") for task in payload.get("queue", [])]
    if isinstance(payload.get("goal"), dict):
        result["goal"] = fields(payload["goal"], "createdAt", "status", "updatedAt")
    return result


def _current_items(result, known_prefix):
    """Reuse only an acknowledged prefix of this exact projected turn.

    Always send the last item, which may still be streaming. Hash after media
    and command projection so the token covers exactly what the app retained.
    """
    sync = result.get("nativeSync", {})
    thread = result["thread"]
    turns = thread.get("turns", [])
    if (len(turns) != 1 or not result.get("nativeRevision")
            or not (sync.get("state") == "ready" or sync.get("historyReady") is True)):
        return
    turn = turns[0]
    items = turn.get("items")
    if not isinstance(items, list) or len(items) < 32:
        return

    def token(count):
        data = [thread.get("id"), result["nativeRevision"], turn["id"], turn["status"], items[:count]]
        encoded = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
        return f"{count}." + hashlib.sha256(encoded).hexdigest()

    count = len(items) - 1
    result["itemPrefix"] = token(count)
    if known_prefix and re.fullmatch(r"[1-9][0-9]{0,7}\.[0-9a-f]{64}", known_prefix):
        previous = int(known_prefix.split(".")[0])
        if previous <= count and known_prefix == (result["itemPrefix"] if previous == count else token(previous)):
            result["reusedItemPrefix"] = known_prefix
            turn["items"] = items[previous:]


def client_session(payload: dict, *, known_head_revision=None, known_item_prefix=None,
                   limit=2, cursor=None, compact_images=False) -> dict:
    """Omit only acknowledged history, always supply fresh control."""
    if (limit == 2 and cursor is None and known_head_revision
            and known_head_revision == payload.get("nativeHeadRevision")
            and payload.get("nativeSync", {}).get("state") == "ready"
            and isinstance(payload.get("thread", {}).get("turns"), list)
            and len(payload["thread"]["turns"]) <= 2):
        return {**payload, "historyUnchanged": True,
                "thread": {key: value for key, value in payload["thread"].items() if key != "turns"}}
    result = client_history(payload, compact_images=compact_images)
    if result.get("historyView") == "current" and cursor is None:
        _current_items(result, known_item_prefix)
    return result


def client_event(event: dict, *, compact_images=False) -> dict | None:
    # RPC requests (especially command approvals) must retain their full context.
    if "id" in event:
        return event
    method = event.get("method")
    if method == "item/commandExecution/outputDelta":
        return None
    params = event.get("params")
    if not isinstance(params, dict):
        return event
    if method in {"item/started", "item/completed"} and isinstance(params.get("item"), dict):
        return {**event, "params": {**params, "item": _item(params["item"], thread_id=params.get("threadId"), turn_id=params.get("turnId"), compact_images=compact_images, completed=method == "item/completed")}}
    if method in {"turn/started", "turn/completed"} and isinstance(params.get("turn"), dict):
        return {**event, "params": {**params, "turn": _turn(params["turn"], thread_id=params.get("threadId"), compact_images=compact_images)}}
    if method == "thread/started" and isinstance(params.get("thread"), dict):
        return {**event, "params": {**params, "thread": client_history(params["thread"], compact_images=compact_images)}}
    return event
