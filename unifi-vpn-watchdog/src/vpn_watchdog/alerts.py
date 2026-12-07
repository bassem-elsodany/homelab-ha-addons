"""What the watchdog tells you, when, and the default wording. Titles and messages are templates with {placeholders}."""
from __future__ import annotations

import string
from typing import Any

# Placeholders available in every template (empty when not relevant to the event).
PLACEHOLDERS = {
    "group": "VPN group name",
    "tunnel": "active / new tunnel name",
    "previous": "tunnel it moved away from",
    "position": "position of the tunnel in the fallback order, e.g. #2",
    "previous_position": "position of the tunnel it moved away from",
    "reason": "why the decision was taken",
    "tried": "number of candidate tunnels that were tested and failed",
    "groups": "number of groups being watched",
    "mode": "ACTIVE (a fallback order is set) or WATCHING ONLY",
    "error": "error text",
}

EVENTS: dict[str, dict[str, Any]] = {
    "switch": {
        "when": "A tunnel stopped working and traffic was moved to the next tunnel in your fallback order.",
        "level": "warning", "enabled": True,
        "title": "VPN {group}: switched to {tunnel} ({position})",
        "message": "{previous} ({previous_position}) -> {tunnel} ({position}). Reason: {reason}",
    },
    "failback": {
        "when": "A tunnel higher in your fallback order recovered and stayed healthy long enough, so traffic moved back up to it.",
        "level": "info", "enabled": True,
        "title": "VPN {group}: back on {tunnel} ({position})",
        "message": "{previous_position} -> {position}. {reason}",
    },
    "rotation": {
        "when": "The rotation job moved the group to another tunnel on its schedule.",
        "level": "info", "enabled": True,
        "title": "VPN {group}: rotated to {tunnel} ({position})",
        "message": "{previous} ({previous_position}) -> {tunnel} ({position}). {reason}",
    },
    "rotation_failed": {
        "when": "A rotation was due but no other tunnel passed the test, so nothing moved.",
        "level": "warning", "enabled": True,
        "title": "VPN {group}: rotation skipped",
        "message": "{reason}",
    },
    "udm_guard": {
        "when": "The watchdog stopped changing UniFi on purpose: too many routing-policy or VPN-client changes in a short time, or UniFi keeps putting a policy where it cannot work. Every change re-provisions the whole UniFi network (every VLAN slows down).",
        "level": "warning", "enabled": True,
        "title": "VPN watchdog: changes to UniFi paused",
        "message": "{reason}",
    },
    "tunnel_slow": {
        "when": "The tunnel in use passes traffic, but the UDM's own test saw packet loss or a slow response. Nothing is switched; at most one alert per 30 minutes.",
        "level": "warning", "enabled": True,
        "title": "VPN {group}: {tunnel} is slow",
        "message": "{reason}",
    },
    "tunnel_recovered": {
        "when": "The tunnel in use failed at least two tests in a row and then passed, before it was declared down.",
        "level": "info", "enabled": True,
        "title": "VPN {group}: {tunnel} is working again",
        "message": "{reason}",
    },
    "check_hold": {
        "when": "A tunnel failed its test, but the cause is probably not that one tunnel (every VPN failed, the plain internet is down, or the UDM is overloaded), so nothing was changed. At most one alert per 30 minutes.",
        "level": "warning", "enabled": True,
        "title": "VPN {group}: nothing changed",
        "message": "{reason}",
    },
    "check_stopped": {
        "when": "A switching limit was reached (too many switches or attempts in an hour or a day), so the group was paused. It needs you: fix the cause, then resume the group.",
        "level": "critical", "enabled": True,
        "title": "VPN {group}: stopped, needs you",
        "message": "{reason}",
    },
    "udm_busy": {
        "when": "The UDM test saw UniFi reload its whole network again and again for a few minutes: something keeps changing its settings (this add-on or anything else). At most one alert per 30 minutes.",
        "level": "critical", "enabled": True,
        "title": "UniFi keeps reloading its network",
        "message": "{reason}",
    },
    "exhausted": {
        "when": "The active tunnel is down and every candidate failed or is paused after failing. Needs your attention.",
        "level": "critical", "enabled": True,
        "title": "VPN {group}: no working tunnel",
        "message": "{tunnel} is down and {tried} other tunnel(s) failed or are cooling down.",
    },
    "leak": {
        "when": "The exit-IP check found traffic leaving with your real WAN address instead of the VPN.",
        "level": "critical", "enabled": True,
        "title": "VPN LEAK on {group}",
        "message": "Traffic through {tunnel} exits with your real WAN IP.",
    },
    "recovered": {
        "when": "After a 'no working tunnel' alert, a tunnel is healthy again.",
        "level": "info", "enabled": True,
        "title": "VPN {group} recovered",
        "message": "{tunnel} is healthy again.",
    },
    "blocked": {
        "when": "A switch was needed but held back by the anti-flapping limits (too many switches, or too soon).",
        "level": "warning", "enabled": True,
        "title": "VPN {group}: switch held back",
        "message": "{reason}",
    },
    "startup": {
        "when": "The watchdog (re)started.",
        "level": "info", "enabled": False,
        "title": "VPN Watchdog started",
        "message": "{groups} group(s), {mode}.",
    },
    "config_error": {
        "when": "A saved configuration was rejected as invalid; the previous one keeps running.",
        "level": "warning", "enabled": True,
        "title": "VPN Watchdog config rejected",
        "message": "{error}",
    },
}


def unknown_placeholders(template: str) -> list[str]:
    try:
        names = [f for _, f, _, _ in string.Formatter().parse(template) if f]
    except ValueError as e:
        return [f"bad template: {e}"]
    return sorted({n for n in names if n not in PLACEHOLDERS})


class _Blank(dict):
    def __missing__(self, key: str) -> str:
        return ""


def render(template: str, fields: dict[str, Any]) -> str:
    return string.Formatter().vformat(template, (), _Blank({k: ("" if v is None else v) for k, v in fields.items()}))
