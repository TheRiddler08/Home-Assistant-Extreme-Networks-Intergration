"""The diagnostics page: what the gatekeeper is doing, for its owner. Read only, no buttons.

It is served on 127.0.0.1 only; Caddy puts it on one address of this machine and asks for a user
name and password, which are set over SSH with ``aerohive-gatekeeper web-user``.
"""

from __future__ import annotations

from html import escape
from typing import Any


def _e(value: Any) -> str:
    return escape("" if value is None else str(value))


def _row(*cells: Any, head: bool = False) -> str:
    tag = "th" if head else "td"
    return "<tr>" + "".join(f"<{tag}>{_e(c)}</{tag}>" for c in cells) + "</tr>"


def render(status: dict[str, Any]) -> str:
    limits = status["limits"]
    parts = [
        "<!doctype html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width'>",
        "<meta http-equiv='refresh' content='15'><title>Gatekeeper</title><style>",
        "body{font:14px system-ui,sans-serif;margin:1.5em;max-width:70em}table{border-collapse:collapse;margin:.5em 0 1.5em}",
        "td,th{border:1px solid #ccc;padding:.3em .6em;text-align:left;vertical-align:top}th{background:#f0f0f0}",
        ".no{color:#b00020}.ok{color:#1b5e20}.wait{color:#8a5a00}code{font-size:12px}</style></head><body>",
        f"<h1>Gatekeeper {_e(status['version'])}</h1>",
        f"<p>Running since {_e(status['up_since'])}. Home Assistant may connect from {_e(', '.join(status['home_assistant']))}. "
        f"{_e('Read only: ' + ', '.join(status.get('readers', [])) + '. ') if status.get('readers') else ''}"
        f"{_e(status['requests_in_last_minute'])} requests in the last minute (at most {_e(limits['requests_per_minute'])}); "
        f"{_e(status['running_now'])} running now (at most {_e(limits['requests_at_once'])}). This page refreshes every 15 seconds.</p>",
        "<h2>Devices</h2><table>",
        _row("Device", "Address", "CLI", "Connected", "Allowed changes", "Need your approval", "Changes last minute / hour", "Limits a minute / hour", head=True),
    ]
    for dev in status["devices"]:
        state = dev.get("state", {})
        allowed = "nothing (read only)" if dev["read_only"] else (", ".join(dev["allow"]) or "nothing")
        parts.append(_row(
            dev["name"], dev["host"], dev["dialect"], "yes" if state.get("connected") else "no", allowed,
            ", ".join(dev["approve"]) or "none",
            f"{state.get('changes_in_last_minute', 0)} / {state.get('changes_in_last_hour', 0)}",
            f"{dev['max_changes_per_minute'] or 'no limit'} / {dev['max_changes_per_hour'] or 'no limit'}",
        ))  # fmt: skip
    parts.append("</table><h2>Waiting for your approval</h2>")
    waiting = status["waiting_for_approval"]
    if waiting:
        parts.append("<table>" + _row("Id", "Device", "Kinds", "Commands", "Approve over SSH", head=True))
        for item in waiting:
            parts.append(
                f"<tr><td class='wait'>{_e(item['id'])}</td><td>{_e(item['device_name'])}</td><td>{_e(', '.join(item['kinds']))}</td>"
                f"<td><code>{'<br>'.join(_e(c) for c in item['commands'][:30])}</code></td>"
                f"<td><code>sudo aerohive-gatekeeper approve {_e(item['id'])}</code></td></tr>"
            )
        parts.append("</table>")
    else:
        parts.append("<p>Nothing is waiting.</p>")
    alerts = status["alerts"]
    parts.append("<h2>Alerts</h2><p>")
    if alerts["to"]:
        parts.append(f"Sent to {_e(alerts['to'])} for: {_e(', '.join(alerts['events']))}. {_e(alerts['sent'])} sent, {_e(alerts['failed'])} failed.")
        if alerts["last_error"]:
            parts.append(f" <span class='no'>Last problem: {_e(alerts['last_error'])}</span>")
    else:
        parts.append("No alert device is set ([alerts] url in config.toml).")
    parts.append("</p><h2>Recent requests</h2><table>" + _row("Time", "From", "Device", "What", "Result", "Commands", head=True))
    for entry in reversed(status["recent"]):
        allowed = entry.get("allowed")
        result, css = ("passed on", "ok") if allowed else ("waiting for approval", "wait") if allowed is None and entry.get("waiting_for_approval") else ("refused", "no")
        if allowed is False and entry.get("reason"):
            result = f"refused: {entry['reason']}"
        cmds = entry.get("commands") or []
        parts.append(
            f"<tr><td>{_e(entry.get('time'))}</td><td>{_e(entry.get('client'))}</td><td>{_e(entry.get('device', ''))}</td>"
            f"<td>{_e(entry.get('action', entry.get('path', '')))}</td><td class='{css}'>{_e(result)}</td>"
            f"<td><code>{'<br>'.join(_e(c) for c in cmds[:10])}{'<br>…' if len(cmds) > 10 else ''}</code></td></tr>"
        )
    parts.append("</table></body></html>")
    return "".join(parts)
