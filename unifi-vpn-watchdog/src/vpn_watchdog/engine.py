"""Failover engine: health evaluation, quarantine with backoff, ordered switching, failback.

It changes two things in UniFi: whether a VPN client is switched on or off, and, only for a group that has routing management switched
on, the watchdog's own routing policies (named `vpnwd: ...`, see routing.py). Every other routing policy is only read."""
from __future__ import annotations

import logging
import queue
import random
import threading
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from . import __version__
from .clock import Clock
from .config import Config, GroupCfg, GroupSettings, JobCfg
from .ladder import candidates, expected_country, failback_targets, missing, position_label, position_of, resolve_order
from .models import ProbeResult, Route, Snapshot, Tunnel
from .notify import Notifier
from .probe import TunnelTester
from . import routing
from .refs import item_for, normalize
from .schedule import next_run, signature, summary
from .state import GroupState, StateStore
from .unifi import UniFiClient, UniFiError

log = logging.getLogger("vpn_watchdog.engine")


@dataclass
class Health:
    ok: bool
    hard: bool = False
    reasons: list[str] = field(default_factory=list)


class Engine:
    # UniFi re-provisions the whole network (every VLAN, VPN or not) for each routing-policy write, so the watchdog is bounded:
    ROUTE_WRITES_MAX = 20            # routing-policy writes allowed per window, over all groups
    ROUTE_WRITES_WINDOW = 600.0
    ROUTE_GUARD_PAUSE = 1800.0       # after the budget is spent, no routing writes for this long
    TUNNEL_TOGGLES_MAX = 12          # VPN clients switched on or off per window (each one also re-provisions UniFi)
    TUNNEL_TOGGLES_WINDOW = 600.0
    ORDER_TRIES_MAX = 2              # times one policy is re-created to get it below the device policies, before giving up

    def __init__(
        self,
        cfg: Config,
        unifi: UniFiClient,
        tester: TunnelTester,
        notifier: Notifier,
        store: StateStore,
        clock: Clock,
    ):
        self.cfg = cfg
        self.unifi = unifi
        self.tester = tester
        self.notifier = notifier
        self.store = store
        self.clock = clock
        self.wake = threading.Event()
        self.last_tick: float | None = None
        self._snap: Snapshot | None = None
        self.last_error: str | None = None
        self._commands: queue.Queue[tuple] = queue.Queue()
        self._samples: dict[str, deque[tuple[int, int]]] = {}
        self._lock = threading.RLock()
        self._rng = random.Random()
        self.refs_changed = False        # ids or labels in the config were brought in line with UniFi: the app writes them back to config.yaml
        self._status: dict[str, Any] = {}
        self._overlap_warned: set[str] = set()
        self._owners: dict[str, str] = {}           # VPN client id -> the group it belongs to (a client belongs to one group)
        self._noted: dict[str, str] = {}
        self._warm: dict[str, set[str]] = {}         # group -> the standby VPN clients kept on and connected (keep_ready)
        self._warm_since: dict[str, float] = {}      # standby id -> when it was switched on as a standby (to give up on one that never connects)
        self._hold: dict[str, float] = {}           # VPN client id -> until when it is left switched on (a speed test is using it)
        self._dev_owners: dict[str, str] = {}       # device MAC -> the group that routes it (a device belongs to one group)
        self._orphan_seen: dict[str, int] = {}       # policy id -> consecutive cycles its group has been missing from the config
        self._route_fail: dict[str, float] = {}     # group -> when its routing last failed to apply (retried after a pause, not every cycle)
        self._route_writes: deque[float] = deque()        # when the last routing-policy writes happened (the write budget)
        self._route_guard_until = 0.0
        self._attempt_counted: set[str] = set()            # groups whose current attempt already counts as a switch (UDM test), so _commit does not count it twice
        self._hold_notified: dict[str, float] = {}        # group -> when check_hold was last sent (one alert per 30 minutes)
        self._slow_notified: dict[str, float] = {}        # VPN client id -> when it was last reported slow (one alert per 30 minutes)
        self._tunnel_toggles: deque[float] = deque()
        self._toggle_guard_until = 0.0
        self._disabled_by_me: set[str] = set()            # VPN clients the watchdog switched off itself (any other client that is off was stopped by you)
        self._order_tries: dict[str, int] = {}            # policy name -> times it was re-created to move it below the device policies
        self._order_blocked: set[str] = set()             # policies given up on (UniFi does not put the copy where the watchdog needs it)
        self._busy = False
        self._blocked_notified: dict[str, float] = {}
        self.listeners: list = []   # callables(status_dict) invoked after each tick (MQTT publisher)

    # ------------------------------------------------------------------ public API
    def submit(self, *command: Any) -> None:
        self._commands.put(command)
        self.wake.set()

    def last_snapshot(self) -> Snapshot | None:
        return self._snap

    def status(self) -> dict[str, Any]:
        with self._lock:
            st = dict(self._status)
        st["loading"] = self._busy or self.last_tick is None      # reading UniFi right now, or nothing read yet
        return st

    def set_config(self, cfg: Config) -> None:
        self.cfg = cfg

    def tick(self) -> None:
        self._busy = True
        try:
            self._tick()
        finally:
            self._busy = False

    def _log_check(self, snap: Snapshot) -> None:
        parts = [f"read UniFi: {len(snap.tunnels)} VPN clients, {len(snap.routes)} policies, {len(snap.clients)} devices"]
        for g in self.cfg.groups:
            gs = self.store.group(g.name)
            cur = snap.tunnels.get(gs.current_id or "")
            parts.append(f"{g.name}: {gs.last_decision or 'no decision yet'}" + (f" (active {cur.name})" if cur else ""))
        msg = "; ".join(parts)
        log.debug("check: %s", msg)
        self.notifier.record_check(msg)

    def _tick(self) -> None:
        try:
            snap = self.unifi.snapshot()
        except UniFiError as e:
            self.last_error = str(e)
            log.error("cannot read UniFi state, skipping cycle: %s", e)
            self._publish(None)
            return
        self.last_error = None
        self._snap = snap
        if normalize(self.cfg, snap):                     # a rename in UniFi, or a config that only had names: follow the ids
            self.refs_changed = True
        self._owners = self._claims(snap)
        self._dev_owners = {}
        for g in self.cfg.groups:
            for d in g.devices:
                self._dev_owners.setdefault(d.mac, g.name)
        if self._drain_commands(snap):                     # a command switched clients on or off: look again before deciding anything
            snap = self.unifi.snapshot()
            self._snap = snap
        for g in self.cfg.groups:
            try:
                self._tick_group(g, snap)
            except UniFiError as e:
                self.last_error = str(e)
                log.error("group %s: UniFi error: %s", g.name, e)
            except Exception:  # noqa: BLE001 - one broken group must not stop the others
                log.exception("group %s: unexpected error", g.name)
        try:
            after = self.unifi.snapshot()
            for g in self.cfg.groups:
                self._maintain_warm(g, after)
            self._disconnect_unused(after)
            if self._reconcile_routing(after):
                self._snap = snap = self.unifi.snapshot()
        except UniFiError as e:
            log.warning("disconnecting unused tunnels / routing skipped: %s", e)
        if log.isEnabledFor(logging.DEBUG):       # DEBUG log level: every check cycle also shows up in the Events tab
            self._log_check(snap)
        self.last_tick = self.clock.now()
        self.store.save()
        self._publish(snap)

    # ------------------------------------------------------------------ per-group loop
    def _group_devices(self, g: GroupCfg) -> list[str]:
        """The devices this group routes: those that no earlier group has already claimed."""
        return [d.mac for d in g.devices if self._dev_owners.get(d.mac) in (None, g.name)]

    def _routing_plan(self, g: GroupCfg, snap: Snapshot) -> list[routing.Action]:
        """What the watchdog would change so the group's picked VLANs go through its active client."""
        gs = self.store.group(g.name)
        t = snap.tunnels.get(gs.current_id or "")
        if t is None or not t.enabled or t.id not in {x.id for x in self._pool(g, snap)}:
            return []
        lans = {nid for nid, i in snap.network_info.items() if i.get("purpose") in ("corporate", "guest")}
        vlans = [n.id for n in g.networks if n.id in lans]
        return routing.plan(g.name, vlans, self._group_devices(g), t, snap)

    def _maintain_warm(self, g: GroupCfg, snap: Snapshot) -> None:
        """keep_ready > 1: keep the next (keep_ready - 1) VPN clients of the fallback order switched on and connected, so a failover to
        one of them needs no waiting. They carry no traffic of the group: the routing policy decides that, and it points at the active one."""
        self._warm[g.name] = set()
        gs = self.store.group(g.name)
        cur = snap.tunnels.get(gs.current_id or "")
        if g.keep_ready <= 1 or cur is None or not cur.enabled:
            return
        if gs.paused:                                        # failover is paused: leave the standbys as they are
            self._warm[g.name] = {t.id for t in self._pool(g, snap) if t.enabled and t.id != cur.id}
            return
        st, now, keep = self.cfg.settings_for(g), self.clock.now(), set()
        for t in candidates(g, list(snap.tunnels.values()), cur):
            if len(keep) >= g.keep_ready - 1:
                break
            if self._owners.get(t.id) not in (None, g.name) or self.store.tunnel(t.id).quarantined_until > now:
                continue
            conn = snap.connections.get(t.id)
            if t.enabled and conn and conn.connected:
                self._warm_since.pop(t.id, None)
                keep.add(t.id)
                continue
            since = self._warm_since.setdefault(t.id, now)
            if not t.enabled:
                if not self._may_toggle_tunnels():
                    break
                self._toggle_tunnel(t.id, True)
                self._warm_since[t.id] = now
            elif now - since > st.switching.connect_timeout_seconds * 3:
                self._quarantine(t, "did not connect as a standby", st)       # left out of `keep`: it is switched off and the next one takes its place
                self._warm_since.pop(t.id, None)
                continue
            keep.add(t.id)
        self._warm[g.name] = keep

    def _blockers(self, g: GroupCfg, snap: Snapshot) -> list[dict[str, Any]]:
        """Your own policies that stop the group's picked VLANs from using the watchdog's policy (groups with routing management on)."""
        if not g.manage_routing:
            return []
        gs = self.store.group(g.name)
        t = snap.tunnels.get(gs.current_id or "")
        if t is None or not t.enabled:
            return []
        lans = {nid for nid, i in snap.network_info.items() if i.get("purpose") in ("corporate", "guest")}
        return routing.blockers([n.id for n in g.networks if n.id in lans], self._group_devices(g), t, snap)

    def _blocker_command(self, kind: str, g: GroupCfg, gs: GroupState, route_id: str, snap: Snapshot) -> None:
        """The user pressed Switch off / Switch back on and confirmed in the web UI. Checked again here: only a policy that really blocks
        this group's VLAN can be switched off, and only a policy the watchdog switched off can be switched back on."""
        try:
            if kind == "blocker-off":
                b = next((x for x in self._blockers(g, snap) if x["id"] == route_id), None)
                if b is None:
                    self._record("routing_refused", f"group {g.name}: that policy does not block this group's VLANs any more, so it was left alone", "warning")
                    return
                name = self.unifi.set_route_enabled(route_id, False)
                gs.switched_off = [x for x in gs.switched_off if x["id"] != route_id] + [{"id": route_id, "description": name}]
                self._record("routing_blocker_off", f"group {g.name}: you switched off your policy \"{name}\" (it sent {', '.join(b['vlans'])} through {b['goes_to']})")
            else:
                item = next((x for x in gs.switched_off if x["id"] == route_id), None)
                if item is None:
                    self._record("routing_refused", f"group {g.name}: the watchdog did not switch that policy off, so it was left alone", "warning")
                    return
                name = self.unifi.set_route_enabled(route_id, True)
                gs.switched_off = [x for x in gs.switched_off if x["id"] != route_id]
                self._record("routing_blocker_on", f"group {g.name}: you switched your policy \"{name}\" back on")
            self.store.touch()
        except UniFiError as e:
            self._record("routing_failed", f"group {g.name}: could not change the policy: {e}", "warning")

    def _budget(self, what: str, writes: deque, window: float, maximum: int, pause: float, until_attr: str) -> bool:
        """Every write to UniFi (a routing policy, a VPN client on/off) makes it re-provision its whole network, so a burst of them (a loop, a
        flapping tunnel) is stopped, reported, and left alone for a while instead of being repeated every cycle."""
        now = self.clock.now()
        if now < getattr(self, until_attr):
            return False
        while writes and now - writes[0] > window:
            writes.popleft()
        if len(writes) >= maximum:
            setattr(self, until_attr, now + pause)
            msg = (f"{len(writes)} {what} in {int(window // 60)} minutes: the watchdog stops making them for {int(pause // 60)} minutes "
                   f"so UniFi is not re-provisioned over and over (every VLAN slows down while it is)")
            log.error("write budget spent: %s", msg)
            self.notifier.emit("udm_guard", "VPN watchdog: changes to UniFi paused", msg, level="critical", key=f"udm_guard:{what}", reason=msg)
            return False
        return True

    def _may_write_routes(self) -> bool:
        return self._budget("routing-policy writes", self._route_writes, self.ROUTE_WRITES_WINDOW, self.ROUTE_WRITES_MAX,
                            self.ROUTE_GUARD_PAUSE, "_route_guard_until")

    def _may_toggle_tunnels(self) -> bool:
        return self._budget("VPN client switches", self._tunnel_toggles, self.TUNNEL_TOGGLES_WINDOW, self.TUNNEL_TOGGLES_MAX,
                            self.ROUTE_GUARD_PAUSE, "_toggle_guard_until")

    def _toggle_tunnel(self, tunnel_id: str, enabled: bool) -> None:
        """The only place the engine switches a VPN client on or off (counted against the budget, and remembered so a client you stopped
        yourself is not mistaken for one the watchdog stopped)."""
        self.unifi.set_tunnel_enabled(tunnel_id, enabled)
        self._tunnel_toggles.append(self.clock.now())
        (self._disabled_by_me.discard if enabled else self._disabled_by_me.add)(tunnel_id)

    def _udm_status(self, now: float) -> dict[str, Any] | None:
        """The last reading of the UDM test (None when the UDM test is not on or has not read anything yet)."""
        last = getattr(self.tester, "last_reading", None)
        r = last() if callable(last) else None
        return None if r is None else {"age": int(now - r.at), "load": r.load, "wan_ok": r.wan_ok, "tunnels": len(r.probes)}

    def _guard_status(self, now: float) -> dict[str, Any]:
        """How much the watchdog has written to UniFi lately (each write re-provisions the UDM) and whether a budget has paused it."""
        def n(writes: deque, window: float) -> int:
            return sum(1 for t in writes if now - t <= window)
        return {"route_writes": n(self._route_writes, self.ROUTE_WRITES_WINDOW), "route_writes_max": self.ROUTE_WRITES_MAX,
                "tunnel_switches": n(self._tunnel_toggles, self.TUNNEL_TOGGLES_WINDOW), "tunnel_switches_max": self.TUNNEL_TOGGLES_MAX,
                "window_seconds": int(self.ROUTE_WRITES_WINDOW),
                "paused_routing": now < self._route_guard_until, "paused_tunnels": now < self._toggle_guard_until}

    def _count_route_write(self) -> None:
        self._route_writes.append(self.clock.now())

    def _reconcile_routing(self, snap: Snapshot) -> bool:
        """Groups with routing management on: keep the watchdog's own policies pointed at the active client. True when it wrote."""
        wrote = False
        for g in self.cfg.groups:
            if not g.manage_routing or self.store.group(g.name).paused:
                continue
            if self.clock.now() - self._route_fail.get(g.name, -1e9) < 300:
                continue
            for a in self._routing_plan(g, snap):
                if not self._may_write_routes():
                    return wrote
                try:
                    if a.kind == "create":
                        self.unifi.create_own_route(routing.new_route_body(a))
                    elif a.kind == "update":
                        self.unifi.update_own_route(a.route_id, a.tunnel_id, True, routing.device_target(a.macs) if a.macs else None, a.description)
                    else:
                        self.unifi.delete_own_route(a.route_id)
                    self._count_route_write()
                except UniFiError as e:
                    self._route_fail[g.name] = self.clock.now()
                    self._record("routing_failed", f"group {g.name}: could not {a.text}: {e}", "warning")
                    log.error("group %s: routing change failed: %s", g.name, e)
                    break
                wrote = True
                self._record("routing_changed", f"group {g.name}: {a.text}")
                log.info("group %s: %s", g.name, a.text)
        fixed = self._fix_order(self.unifi.snapshot() if wrote else snap)
        return self._clean_orphans(snap) or wrote or fixed

    def _fix_order(self, snap: Snapshot) -> bool:
        """Device policies must come before VLAN policies (UniFi uses the first live one). A new policy lands at the end of UniFi's list, so the
        watchdog's VLAN policies that sit above a device policy are created again (they land below it) and the old ones are deleted afterwards:
        the VLAN always has a policy, and only the watchdog's own policies are touched."""
        if self.clock.now() - self._route_fail.get("*order", -1e9) < 300:
            return False
        wrote = False
        bad = routing.order_fix(snap)
        gave_up: list[str] = []
        names = {routing.key(r.description) for r in bad}
        self._order_tries = {k: n for k, n in self._order_tries.items() if k in names}        # a policy that is in order now starts fresh
        self._order_blocked &= names
        for r in bad:
            name = routing.key(r.description)
            if name in self._order_blocked:
                continue
            if self._order_tries.get(name, 0) >= self.ORDER_TRIES_MAX:
                # UniFi, not the watchdog, picks where a new policy lands in its list (it is not always the end), so re-creating a policy
                # cannot be forced to work. Every copy re-provisions the whole network: stop, say so, and leave the order to the user.
                self._order_blocked.add(name)
                gave_up.append(name)
                continue
            if not self._may_write_routes():
                break
            try:
                if not routing.has_twin_below(snap, r):
                    self.unifi.create_own_route(routing.clone_body(r))
                    self._count_route_write()
                self.unifi.delete_own_route(r.id)
                self._count_route_write()
                self._order_tries[name] = self._order_tries.get(name, 0) + 1
            except UniFiError as e:
                self._route_fail["*order"] = self.clock.now()
                self._record("routing_failed", f"could not move the policy \"{r.description}\" below the device policies: {e}", "warning")
                break
            wrote = True
            self._record("routing_changed", f"moved the policy \"{r.description}\" below the device policies (a device policy must come first in UniFi's list)")
        if gave_up:
            msg = ("UniFi keeps putting the new copy of " + ", ".join(f"\"{n}\"" for n in gave_up) + " above the device policies, and the watchdog cannot "
                   "choose where UniFi puts a policy. It stopped re-creating them so UniFi is not re-provisioned over and over: in UniFi's policy table "
                   "move them below the device policy (or remove the group's devices)")
            log.error("%s", msg)
            self.notifier.emit("udm_guard", "VPN watchdog: policy order not fixable", msg, level="warning", key="order", reason=msg)
        return wrote

    def _clean_orphans(self, snap: Snapshot) -> bool:
        """A deleted group takes its own policies with it. Only after its group has been missing for 3 cycles in a row, and never when
        no group is configured at all (a config that failed to load must not wipe the policies)."""
        names = {g.name for g in self.cfg.groups}
        found = {r.id: r for r in routing.orphans(snap, names)} if names else {}
        self._orphan_seen = {i: self._orphan_seen.get(i, 0) + 1 for i in found}
        wrote = False
        for i, r in found.items():
            if self._orphan_seen[i] < 3 or self.clock.now() - self._route_fail.get("*orphans", -1e9) < 300:
                continue
            if not self._may_write_routes():
                break
            try:
                self.unifi.delete_own_route(i)
                self._count_route_write()
            except UniFiError as e:
                self._route_fail["*orphans"] = self.clock.now()
                self._record("routing_failed", f"could not delete the orphaned policy \"{r.description}\": {e}", "warning")
                break
            wrote = True
            self._record("routing_changed", f"deleted the watchdog's policy \"{r.description}\" (its group no longer exists)")
        return wrote

    def _claims(self, snap: Snapshot) -> dict[str, str]:
        """A VPN client can sit in several groups: a group is only a set of routing policies, and several policies may use one tunnel.
        Nothing is claimed exclusively. A shared tunnel stays up while any group uses it (see _disconnect_unused)."""
        return {}

    def _pool(self, g: GroupCfg, snap: Snapshot) -> list[Tunnel]:
        """The group's VPN clients in order, minus any that another group already owns."""
        return [t for t in resolve_order(g, list(snap.tunnels.values())) if self._owners.get(t.id) in (None, g.name)]

    def _tick_group(self, g: GroupCfg, snap: Snapshot) -> None:
        st = self.cfg.settings_for(g)
        gs = self.store.group(g.name)
        ladder = self._pool(g, snap)
        watch_only = not ladder
        note = ""
        if watch_only:
            gone = missing(g, list(snap.tunnels.values()))
            note = ("no fallback order set: choose the tunnels and their order in Settings > Fallback order" if not g.order
                    else f"none of the tunnels in the fallback order exist in UniFi: {', '.join(gone)}")
            if self._noted.get(g.name) != note:       # say it once, not every cycle
                self._noted[g.name] = note
                log.warning("group %s: %s", g.name, note)

        on = [t for t in ladder if t.enabled]                        # the group's VPN clients that are switched on in UniFi
        if not on:
            if gs.paused:
                if not (gs.stopped or gs.last_decision.startswith("paused")):       # keep the reason a group was stopped or paused for
                    gs.last_decision = "paused"
                return
            if watch_only:
                gs.last_decision, gs.healthy = f"no VPN client is switched on; {note}", None
                return
            if gs.current_id and gs.current_id in snap.tunnels and gs.current_id not in self._disabled_by_me:
                # the client in use was switched off, and not by the watchdog: you stopped it. Switching one back on would fight you
                # (and every switch re-provisions the whole UniFi network), so the group pauses until you resume it.
                gs.paused = gs.halted = True
                gs.last_decision = "paused: every VPN client was switched off outside the watchdog (resume the group to let it choose one again)"
                self._record("paused", f"group {g.name}: {gs.last_decision}", "warning")
                log.warning("group %s: %s", g.name, gs.last_decision)
                self.store.touch()
                return
            gs.last_decision = "none of this group's VPN clients is switched on; choosing one"
            self._provision(g, st, gs, ladder, snap)
            return
        # the one in use: the one this group chose last if it is still on, otherwise the highest one in the order
        cur = next((t for t in on if t.id == gs.current_id), None) or on[0]
        cur_id = cur.id
        if gs.current_id != cur_id:
            if gs.current_id is not None:
                log.warning("group %s: the VPN client in use changed outside the watchdog (%s -> %s); adopting", g.name, gs.current_id, cur_id)
            self._set_current(gs, cur_id)
        if gs.paused:
            if not gs.stopped:        # a group the watchdog stopped keeps saying why
                gs.last_decision = "paused"
            self._maybe_rotate(g, st, gs, cur, ladder, None)       # the rotation job is its own job: it does not depend on failover being on
            return

        health = self._evaluate(g, st, gs, cur, snap)
        gs.healthy = health.ok
        now = self.clock.now()
        if health.ok:
            if gs.exhausted:
                gs.exhausted = False
                self.notifier.emit("recovered", f"VPN {g.name} recovered", f"{cur.name if cur else '?'} is healthy again", key=g.name,
                                   group=g.name, tunnel=cur.name if cur else "")
            ts = self.store.tunnel(cur_id) if cur_id else None
            if ts:
                ts.last_ok_ts = now
                if gs.since and now - gs.since >= st.failback.stable_seconds and ts.fail_streak:
                    ts.fail_streak = 0
                    self.store.touch()
            gs.last_decision = "healthy" if not watch_only else f"healthy (watching only) - {note}"
            if not watch_only:
                if not self._maybe_rotate(g, st, gs, cur, ladder, True):
                    self._maybe_failback(g, st, gs, cur, snap)
            return

        gs.last_decision = "unhealthy: " + "; ".join(health.reasons)
        down = (
            gs.status_failures >= st.detection.failure_threshold
            or gs.probe_failures >= st.detection.probe_failure_threshold
        )
        if not down:
            log.info("group %s: %s (status %d/%d, probe %d/%d)", g.name, gs.last_decision,
                     gs.status_failures, st.detection.failure_threshold,
                     gs.probe_failures, st.detection.probe_failure_threshold)
            return
        hard = gs.status_failures >= st.detection.failure_threshold
        log.warning("group %s: %s is DOWN: %s", g.name, cur.name if cur else "?", "; ".join(health.reasons))
        if watch_only:
            gs.last_decision = f"{cur.name if cur else 'the active tunnel'} is DOWN ({'; '.join(health.reasons)}) but nothing was switched - {note}"
            if not gs.exhausted:
                gs.exhausted = True
                self.notifier.emit("exhausted", f"VPN {g.name}: no working tunnel", gs.last_decision, level="critical", key=g.name,
                                   group=g.name, tunnel=cur.name if cur else "", tried=0)
            return
        self._failover(g, st, gs, cur, hard, "; ".join(health.reasons))

    # ------------------------------------------------------------------ health
    def _evaluate(self, g: GroupCfg, st: GroupSettings, gs: GroupState, cur: Tunnel | None, snap: Snapshot) -> Health:
        reasons: list[str] = []
        conn = snap.connections.get(cur.id)
        if not cur.enabled:
            reasons.append("tunnel disabled")
        elif conn is None or not conn.connected:
            reasons.append(f"status={conn.status if conn else 'missing'}" + (f" {conn.notes}" if conn and conn.notes else ""))
        bh = st.detection.blackhole
        if not reasons and bh.enabled and conn is not None:
            dq = self._samples.setdefault(cur.id, deque(maxlen=bh.samples))
            dq.append((conn.rx_bps or 0, conn.tx_bps or 0))
            if dq.maxlen == len(dq) and all(rx == 0 and tx >= bh.min_tx_bps for rx, tx in dq):
                reasons.append(f"black hole: tx>={bh.min_tx_bps}bps but rx=0 for {bh.samples} polls")
        fc = st.detection.exit_flows
        fs = snap.flows.get(cur.id)
        if not reasons and fc.enabled and fs is not None and not getattr(self.tester, "one_candidate_per_attempt", False) and fs.flows >= fc.min_flows and fs.tx >= fc.min_tx_bytes:   # with the UDM test on, that test is the judge: the flow log only guesses
            if fs.zero_rx / fs.flows >= fc.unanswered_share and fs.rx < fc.max_rx_tx_ratio * fs.tx:
                reasons.append(f"dead exit: {fs.zero_rx} of {fs.flows} flows got no answer, {fs.rx} bytes in for {fs.tx} out (last 5 minutes)")
        if reasons:
            gs.status_failures += 1
            return Health(False, False, reasons)
        gs.status_failures = 0

        now = self.clock.now()
        if self.tester.enabled and now - gs.last_probe_ts >= st.detection.probe_interval_seconds:
            gs.last_probe_ts = now
            res = self.tester.test(cur, snap, pre=False, expect=self._expect(g, snap, cur))
            if res is not None:
                gs.last_probe = res.as_dict()
                if res.ok:
                    if gs.probe_failures >= 2:
                        self.notifier.emit("tunnel_recovered", f"VPN {g.name}: {cur.name} is working again", f"it failed {gs.probe_failures} tests in a row and then passed",
                                           key=f"{g.name}:recovered", group=g.name, tunnel=cur.name,
                                           reason=f"it failed {gs.probe_failures} tests in a row and then passed")
                    gs.probe_failures = 0
                    if res.reason.startswith("slow:") and now - self._slow_notified.get(cur.id, -1e12) >= 1800:
                        self._slow_notified[cur.id] = now
                        self.notifier.emit("tunnel_slow", f"VPN {g.name}: {cur.name} is slow", res.reason, level="warning", key=f"{g.name}:slow",
                                           group=g.name, tunnel=cur.name, reason=res.reason)
                else:
                    gs.probe_failures += 1
                    if res.leak:
                        gs.probe_failures = max(gs.probe_failures, st.detection.probe_failure_threshold)
                        self.notifier.emit("leak", f"VPN LEAK on {g.name}", f"exit IP equals the WAN IP through {cur.name}", level="critical", key=g.name,
                                       group=g.name, tunnel=cur.name)
        if gs.probe_failures:
            last = (gs.last_probe or {}).get("reason", "probe failed")
            return Health(False, False, [f"probe: {last}"])
        return Health(True)

    # ------------------------------------------------------------------ switching
    def _failover(self, g: GroupCfg, st: GroupSettings, gs: GroupState, cur: Tunnel | None,
                  hard: bool, why: str) -> None:
        udm = bool(getattr(self.tester, "one_candidate_per_attempt", False))
        if udm:
            held = None if hard else self.tester.context()
            if held:
                self._hold_off(g, gs, held)
                return
            if not self.tester.settled():
                gs.last_decision = "waiting: UniFi re-provisioned its network in the last minute"
                return
            if self.clock.now() - gs.last_attempt_ts < st.switching.attempt_gap_seconds:
                gs.last_decision = f"waiting {st.switching.attempt_gap_seconds}s between attempts"
                return
        dead = udm and gs.probe_failures >= st.detection.probe_failure_threshold      # the UDM test itself says this tunnel passes nothing:
        if not self._rate_ok(g, st, gs, hard or dead, stop_on_cap=True):                # the minimum hold must not keep the group offline on it
            return                                                                      # (the hourly and daily limits still apply)
        now = self.clock.now()
        if udm:
            gs.last_attempt_ts = now
            gs.switches = [t for t in gs.switches if now - t < 86400] + [now]       # an attempt costs the UDM what a switch costs it
            self._attempt_counted.add(g.name)
        if cur:
            ts = self.store.tunnel(cur.id)
            if ts.quarantined_until <= now:
                self._quarantine(cur, why, st)
        snap = self.unifi.snapshot()
        cands = candidates(g, list(snap.tunnels.values()), cur)
        tried = 0
        for cand in cands:
            if self.store.tunnel(cand.id).quarantined_until > now:
                continue
            tried += 1
            ok, reason = self._try(g, cand, st)
            if ok:
                self._commit(g, st, gs, cand, f"failover from {cur.name if cur else 'unknown'}: {why}", "switch")
                return
            self._quarantine(cand, reason, st)
            log.warning("group %s: candidate %s rejected: %s", g.name, cand.name, reason)
            if udm:       # one candidate per attempt: the next one is tried at the next attempt, not now
                gs.last_decision = f"{cand.name} failed its test ({reason}); the next attempt is in {st.switching.attempt_gap_seconds}s"
                if any(c.id != cand.id and self.store.tunnel(c.id).quarantined_until <= now for c in cands):
                    return
                break
        if not gs.exhausted:
            gs.exhausted = True
            self.notifier.emit("exhausted", f"VPN {g.name}: no healthy tunnel",
                               f"{cur.name if cur else 'current'} is down and {tried} candidate(s) failed or are quarantined",
                               level="critical", key=g.name, group=g.name, tunnel=cur.name if cur else "", tried=tried)
        gs.last_decision = f"exhausted: {why}"

    def _stop_and_ask(self, g: GroupCfg, gs: GroupState, reason: str) -> None:
        """A switching limit was reached with the UDM test active: pause the group, say so once, and wait for you. With `probe.on_stop: direct` the group's
        VPN clients are switched off too, so its VLANs use the normal internet; with `keep` (default) they stay as they are. Nothing repeats until you resume."""
        gs.paused = gs.stopped = gs.halted = True
        gs.last_decision = f"stopped: {reason}. Resume the group in the add-on to let it choose again."
        self.store.touch()
        msg = f"{reason}. Switching more will not fix it and keeps the UDM busy, so the group is paused until you resume it."
        log.error("group %s: %s", g.name, msg)
        self.notifier.emit("check_stopped", f"VPN {g.name}: stopped, needs you", msg, level="critical", key=f"{g.name}:stopped", group=g.name, reason=msg)
        if self.cfg.probe.on_stop == "direct":
            for t in self._pool(g, self.unifi.snapshot()):
                if t.enabled and self._may_toggle_tunnels():
                    self._toggle_tunnel(t.id, False)

    def _hold_off(self, g: GroupCfg, gs: GroupState, reason: str) -> None:
        """The cause is probably not one VPN (every VPN failed, the internet is down, the UDM is overloaded): change nothing and say so, at most every 30 minutes."""
        gs.last_decision = f"holding: {reason}"
        now = self.clock.now()
        if now - self._hold_notified.get(g.name, -1e12) >= 1800:
            self._hold_notified[g.name] = now
            self.notifier.emit("check_hold", f"VPN {g.name}: nothing changed", reason, level="warning", key=f"{g.name}:hold", group=g.name, reason=reason)

    def _position(self, g: GroupCfg, t: Tunnel | None) -> str:
        return position_label(g, t)

    def _expect(self, g: GroupCfg, snap: Snapshot, t: Tunnel) -> str | None:
        return expected_country(g, t)

    def _try(self, g: GroupCfg, cand: Tunnel, st: GroupSettings) -> tuple[bool, str]:
        udm = bool(getattr(self.tester, "one_candidate_per_attempt", False))
        if udm:        # nothing is switched on to be tested unless the UDM can be asked, and a candidate the test cannot judge never gets traffic
            held = self.tester.context()
            if held or self.tester.reading() is None:
                return False, f"unverified: {held or 'the UDM could not be asked (SSH down or too busy)'}; nothing was switched on"
        ok, why = self._prepare(cand, st)
        if not ok:
            return False, why
        if self.tester.can_pretest:
            snap = self.unifi.snapshot()
            res = self.tester.test(cand, snap, pre=True, expect=self._expect(g, snap, cand))
            if res is not None and not res.ok:
                return False, f"pre-test failed: {res.reason}"
            if res is None and udm:
                return False, "unverified: the UDM test could not judge it, so it gets no traffic"
        return True, "ok"

    def _prepare(self, cand: Tunnel, st: GroupSettings) -> tuple[bool, str]:
        snap = self.unifi.snapshot()
        t = snap.tunnels.get(cand.id)
        if t is None:
            return False, "tunnel vanished"
        if not t.enabled:
            if not self._may_toggle_tunnels():
                return False, "paused: too many VPN client switches, waiting before trying another"
            self._toggle_tunnel(cand.id, True)
        waited = 0.0
        while waited <= st.switching.connect_timeout_seconds:
            conn = self.unifi.snapshot().connections.get(cand.id)
            if conn and conn.connected:
                return True, "connected"
            self.clock.sleep(2)
            waited += 2
        return False, f"did not connect within {st.switching.connect_timeout_seconds:.0f}s"

    def _commit(self, g: GroupCfg, st: GroupSettings, gs: GroupState, cand: Tunnel,
                reason: str, event: str) -> None:
        """Make `cand` the group's VPN client in use. `cand` is already switched on and connected (_try did that); the client it
        replaces is switched off at the end of the cycle. No routing policy is touched: UniFi's own policies send the traffic
        through whichever client is up."""
        now = self.clock.now()
        prev = gs.current_id
        self._set_current(gs, cand.id)
        gs.last_switch_ts = now
        if g.name in self._attempt_counted:
            self._attempt_counted.discard(g.name)
        else:
            gs.switches = [t for t in gs.switches if now - t < 86400] + [now]
        self.store.tunnel(cand.id).fail_streak = 0
        gs.exhausted = False
        gs.last_decision = f"switched to {cand.name}: {reason}"
        self.store.touch()
        old = self._snap.tunnels.get(prev or "") if self._snap else None
        self.notifier.emit(event, f"VPN {g.name} -> {cand.name}", reason, key=f"{g.name}:{cand.name}",
                           group=g.name, tunnel=cand.name, previous=old.name if old else (prev or ""),
                           position=self._position(g, cand), previous_position=self._position(g, old) if old else "", reason=reason)

    def _provision(self, g: GroupCfg, st: GroupSettings, gs: GroupState, ladder: list[Tunnel], snap: Snapshot) -> None:
        for cand in ladder:
            if self.store.tunnel(cand.id).quarantined_until > self.clock.now():
                continue
            ok, why = self._try(g, cand, st)
            if ok:
                self._commit(g, st, gs, cand, "initial choice: none of the group's VPN clients was switched on", "switch")
                return
            self._quarantine(cand, why, st)

    # ------------------------------------------------------------------ rotation job
    def _rotation_on(self, g: GroupCfg) -> bool:
        job = self.cfg.job_for(g.name)
        return bool(job and job.enabled and not self.store.group(g.name).rotation_paused)

    def _maybe_rotate(self, g: GroupCfg, st: GroupSettings, gs: GroupState, cur: Tunnel | None, ladder: list[Tunnel],
                      healthy: bool | None) -> bool:
        """Run the group's rotation job when it is due. Returns True when a rotation was attempted this cycle."""
        job = self.cfg.job_for(g.name)
        if job is None or not job.enabled:
            if gs.rotation_next_ts:
                gs.rotation_next_ts, gs.rotation_sig = 0.0, ""
                self.store.touch()
            return False
        now = self.clock.now()
        if gs.rotation_sig != signature(job) or not gs.rotation_next_ts:
            gs.rotation_sig, gs.rotation_next_ts = signature(job), next_run(job, gs.rotation_last_ts, now)
            self.store.touch()
        if gs.rotation_paused or gs.halted or cur is None or not ladder or healthy is False or now < gs.rotation_next_ts:
            return False        # (a halted group is one you stopped by hand or the watchdog stopped: rotating would switch a VPN on against that)
        self._rotate(g, st, gs, job, cur, ladder, "scheduled rotation")
        return True

    def _rotate(self, g: GroupCfg, st: GroupSettings, gs: GroupState, job: JobCfg, cur: Tunnel, ladder: list[Tunnel], why: str) -> bool:
        """Move to another tunnel of the group's order: the next one after the active tunnel, or a random one. Each candidate
        is connected and tested first; one that fails is skipped. If none passes, nothing moves."""
        now = self.clock.now()
        ids = [t.id for t in ladder]
        others = ladder[ids.index(cur.id) + 1:] + ladder[:ids.index(cur.id)] if cur.id in ids else list(ladder)
        if job.go_to == "random":
            self._rng.shuffle(others)
        skipped: list[str] = []
        for cand in others:
            if self.store.tunnel(cand.id).quarantined_until > now:
                skipped.append(f"{cand.name} (cooling down)")
                continue
            ok, reason = self._try(g, cand, st)
            if ok:
                msg = f"{why}, {summary(job).lower()}" + (f"; skipped {', '.join(skipped)}" if skipped else "")
                self._commit(g, st, gs, cand, msg, "rotation")
                self._rotation_done(gs, job, f"moved to {cand.name}")
                return True
            self._quarantine(cand, reason, st)
            skipped.append(f"{cand.name} ({reason})")
        reason = ("no other tunnel in the order: " + ("; ".join(skipped) if skipped else "the order has only this tunnel")) + "; nothing was moved"
        self.notifier.emit("rotation_failed", f"VPN {g.name}: rotation skipped", reason, key=f"{g.name}:rotation", group=g.name,
                           tunnel=cur.name, reason=reason)
        gs.last_decision = f"rotation skipped: {reason}"
        self._rotation_done(gs, job, "nothing moved: " + reason)
        return False

    def _rotation_done(self, gs: GroupState, job: JobCfg, result: str) -> None:
        now = self.clock.now()
        gs.rotation_last_ts, gs.rotation_last = now, result
        gs.rotation_next_ts = next_run(job, now, now)
        self.store.touch()

    def _rotation_info(self, g: GroupCfg, gs: GroupState, snap: Snapshot) -> dict[str, Any] | None:
        job = self.cfg.job_for(g.name)
        if job is None:
            return None
        now = self.clock.now()
        ladder = resolve_order(g, list(snap.tunnels.values()))
        cur = snap.tunnels.get(gs.current_id or "")
        nxt = None
        if job.go_to == "random":
            nxt = "a random one from the order"
        elif ladder:
            ids = [t.id for t in ladder]
            i = ids.index(cur.id) if cur and cur.id in ids else -1
            t = ladder[(i + 1) % len(ladder)]
            nxt = f"{position_label(g, t)} {t.name}"
        return {"enabled": job.enabled, "paused": gs.rotation_paused, "summary": summary(job), "go_to": job.go_to,
                "next_in": max(0, int(gs.rotation_next_ts - now)) if gs.rotation_next_ts else None, "next_ts": gs.rotation_next_ts or None,
                "next_to": nxt, "last_ts": gs.rotation_last_ts or None, "last": gs.rotation_last}

    # ------------------------------------------------------------------ failback
    def _maybe_failback(self, g: GroupCfg, st: GroupSettings, gs: GroupState, cur: Tunnel | None,
                        snap: Snapshot) -> None:
        if not st.failback.enabled or cur is None or self._rotation_on(g):      # while a rotation job is on, it decides when to move
            return
        now = self.clock.now()
        better = [t for t in failback_targets(g, list(snap.tunnels.values()), cur)
                  if self.store.tunnel(t.id).quarantined_until <= now]
        if not better:
            gs.failback_target = None
            gs.failback_stable_since = None
            return
        if now - gs.last_failback_check < st.failback.check_interval_seconds:
            return
        gs.last_failback_check = now
        target = better[0]
        if gs.failback_target != target.id:
            gs.failback_target, gs.failback_stable_since = target.id, None
        ok, why = self._try(g, target, st)
        if not ok:
            gs.failback_stable_since = None
            self._quarantine(target, f"failback test: {why}", st)
            return
        if gs.failback_stable_since is None:
            gs.failback_stable_since = now
        if now - gs.failback_stable_since >= st.failback.stable_seconds and self._rate_ok(g, st, gs, hard=False):
            self._commit(g, st, gs, target, f"failback to a higher position after {st.failback.stable_seconds}s stable", "failback")

    # ------------------------------------------------------------------ one connected tunnel
    def _disconnect_unused(self, snap: Snapshot) -> None:
        """Only the tunnel in use stays connected, plus the warm standbys of a group that asked for them (keep_ready > 1). Every other
        tunnel in a fallback order is disconnected, because several tunnels up at once for the same VLAN can let traffic leave through
        a different exit IP when your own routing policies are in play. The only other exception is the higher-up tunnel being tested
        for failback, for as long as that test runs."""
        keep: set[str] = set()
        managed: set[str] = set()
        for g in self.cfg.groups:
            managed.update(t.id for t in self._pool(g, snap))
            gs = self.store.group(g.name)
            if gs.current_id:
                keep.add(gs.current_id)
            if gs.failback_target:
                keep.add(gs.failback_target)
            keep.update(self._warm.get(g.name, ()))              # the warm standbys of a group with keep_ready > 1
        now = self.clock.now()
        self._hold = {i: t for i, t in self._hold.items() if t > now}
        keep.update(self._hold)                                  # a client a speed test is using
        in_use = {r.network_id for r in snap.routes if r.enabled and r.target_macs and r.network_id}   # clients that carry a device's own route (and the exit-IP test device)
        for tid in managed:
            t = snap.tunnels[tid]
            if t.enabled and tid not in keep and tid not in in_use:
                if not self._may_toggle_tunnels():
                    break
                self._toggle_tunnel(tid, False)

    # ------------------------------------------------------------------ helpers
    def _quarantine(self, t: Tunnel, reason: str, st: GroupSettings) -> None:
        if "paused: too many" in reason or reason.startswith("unverified:"):    # the write budget stopped the attempt, or it could not be judged: nothing is known against the tunnel
            return
        ts = self.store.tunnel(t.id)
        ts.fail_streak += 1
        q = st.switching.quarantine
        secs = min(q.max_seconds, q.base_seconds * (q.factor ** (ts.fail_streak - 1)))
        ts.quarantined_until = self.clock.now() + secs
        ts.last_reason = reason[:200]
        self.store.touch()
        log.info("tunnel %s quarantined for %ds: %s", t.name, secs, reason)

    def _rate_ok(self, g: GroupCfg, st: GroupSettings, gs: GroupState, hard: bool, stop_on_cap: bool = False) -> bool:
        now = self.clock.now()
        recent = [t for t in gs.switches if now - t < 3600]
        day = [t for t in gs.switches if now - t < 86400]
        reason, cap = None, False
        if len(recent) >= st.switching.max_switches_per_hour:
            reason, cap = f"already switched {len(recent)}x in the last hour", True
        elif len(day) >= st.switching.max_switches_per_day:
            reason, cap = f"already switched {len(day)}x in the last day (limit {st.switching.max_switches_per_day})", True
        elif not hard and now - gs.last_switch_ts < st.switching.min_hold_seconds:
            reason = f"last switch was {now - gs.last_switch_ts:.0f}s ago (min hold {st.switching.min_hold_seconds}s)"
        if reason and cap and stop_on_cap and getattr(self.tester, "one_candidate_per_attempt", False):
            self._stop_and_ask(g, gs, reason)           # a limit was reached: switching more will not fix it and keeps the UDM busy
            return False
        if reason:
            gs.last_decision = f"switch blocked: {reason}"
            if now - self._blocked_notified.get(g.name, -1e12) > 600:
                self._blocked_notified[g.name] = now
                self.notifier.emit("blocked", f"VPN {g.name}: switch blocked", reason, level="warning", key=g.name,
                                   group=g.name, reason=reason)
            return False
        return True

    def _set_current(self, gs: GroupState, tid: str | None) -> None:
        gs.current_id = tid
        gs.since = self.clock.now()
        gs.status_failures = 0
        gs.probe_failures = 0
        gs.last_probe = None
        gs.last_probe_ts = 0.0
        gs.failback_stable_since = None
        self.store.touch()

    def _drain_commands(self, snap: Snapshot) -> bool:
        did = False
        while True:
            try:
                cmd = self._commands.get_nowait()
            except queue.Empty:
                return did
            did = True
            try:
                self._handle(cmd, snap)
            except Exception:  # noqa: BLE001
                log.exception("command %s failed", cmd)

    def _handle(self, cmd: tuple, snap: Snapshot) -> None:
        kind, group = cmd[0], cmd[1] if len(cmd) > 1 else None
        if kind == "hold":                                   # ("hold", client id, seconds): do not switch this client off for a while
            self._hold[str(cmd[1])] = self.clock.now() + max(10.0, min(float(cmd[2]), 600.0))
            return
        if group == "*" and kind in ("pause", "resume"):
            for x in self.cfg.groups:
                self._handle((kind, x.name), snap)
                self.store.group(x.name).rotation_paused = kind == "pause"       # "all" stops and starts every job
            return
        g = next((x for x in self.cfg.groups if x.name == group), None)
        if g is None:
            log.warning("command %s: unknown group %r", kind, group)
            return
        gs = self.store.group(g.name)
        if kind == "pause":
            gs.paused = True
            self.store.touch()
            log.info("group %s paused", g.name)
        elif kind == "resume":
            gs.paused = gs.halted = False
            if gs.stopped:          # you say it is fixed: start clean (the limits and bans came from the failure)
                gs.stopped, gs.switches, gs.last_attempt_ts = False, [], 0.0
                for t in self._pool(g, snap):
                    ts = self.store.tunnel(t.id)
                    ts.quarantined_until, ts.fail_streak = 0.0, 0
            self.store.touch()
            log.info("group %s resumed", g.name)
        elif kind in ("rotation-pause", "rotation-resume"):
            gs.rotation_paused = kind == "rotation-pause"
            self.store.touch()
            log.info("group %s: rotation %s", g.name, "paused" if gs.rotation_paused else "resumed")
        elif kind in ("blocker-off", "blocker-on"):
            self._blocker_command(kind, g, gs, cmd[2], snap)
        elif kind == "rotate":
            job, cur = self.cfg.job_for(g.name), snap.tunnels.get(gs.current_id or "")
            ladder = resolve_order(g, list(snap.tunnels.values()))
            if job is None or cur is None or not ladder:
                log.warning("group %s: rotate now needs a rotation job, an active tunnel and a fallback order", g.name)
                return
            self._rotate(g, self.cfg.settings_for(g), gs, job, cur, ladder, "rotate now")
        elif kind == "test":
            t = snap.tunnel_by_ref(cmd[2])
            if t is None:
                return
            ok, why = self._try(g, t, self.cfg.settings_for(g))
            self._record("test", f"{t.name}: {'OK' if ok else 'FAILED - ' + why}", "info" if ok else "warning")
        elif kind == "switch":
            name = cmd[2]
            target = snap.tunnel_by_ref(name)
            if target is None:
                log.warning("manual switch: tunnel %r not found", name)
                return
            st = self.cfg.settings_for(g)
            ok, why = self._try(g, target, st)
            if not ok:
                log.warning("manual switch to %s refused: %s", name, why)
                return
            self._commit(g, st, gs, target, "manual switch", "switch")

    # ------------------------------------------------------------------ status export
    def _map(self, snap: Snapshot, groups: dict[str, Any]) -> dict[str, Any]:
        """What the Status page draws: per group its VLANs (with their devices), the fallback lane (the user's order, with
        live status), the tunnels not in the order, and the VPN exit; plus the VLANs that have no VPN policy."""
        vpn_ids = set(snap.tunnels)
        lans = {nid for nid, i in snap.network_info.items() if i.get("purpose") in ("corporate", "guest")}      # UniFi's own type: LANs/VLANs only, never WAN, VPN or remote-user networks
        now = self.clock.now()
        # Which policy applies to a device: UniFi reads its policy list from the top and the first enabled one that catches
        # all of the device's internet traffic wins, whether it targets the device or the device's VLAN.
        total = len(snap.routes)

        def covers(r: Route, nid: str | None) -> bool:
            return nid is not None and (nid in r.target_networks or (r.all_clients and nid in lans))

        def dest(r: Route) -> dict[str, Any]:
            tun = snap.tunnels.get(r.network_id or "")
            return {"kind": "vpn" if tun else "normal", "tunnel": tun.name if tun else None, "tunnel_id": tun.id if tun else None, "policy": r.description,
                    "goes_to": snap.networks.get(r.network_id or "", "the normal internet connection")}

        def live(r: Route) -> bool:
            """A policy UniFi really applies: switched on, catching all internet traffic, and (if it goes to a VPN client) that client is on."""
            t = snap.tunnels.get(r.network_id or "")
            return r.enabled and r.matching == "INTERNET" and (t is None or t.enabled)

        def winner(mac: str, nid: str | None) -> int | None:
            return next((i for i, r in enumerate(snap.routes) if live(r) and (mac in r.target_macs or covers(r, nid))), None)

        eff: dict[str, dict[str, Any]] = {}          # per device that has its own policy: what applies, and whether its own policy is the one
        for mac in sorted({m for r in snap.routes if live(r) for m in r.target_macs}):
            c = snap.clients.get(mac, {})
            win = winner(mac, snap.client_network(c))
            mine = next(i for i, r in enumerate(snap.routes) if live(r) and mac in r.target_macs)
            eff[mac] = {"own": mine, "win": win, "applied": win == mine}
        devs: dict[str, list[dict[str, Any]]] = {}
        for mac, c in snap.clients.items():
            e = eff.get(mac)
            b = dest(snap.routes[e["win"]]) | {"position": e["win"] + 1, "total": total} if e and e["applied"] else None
            devs.setdefault(snap.client_network(c) or "", []).append({
                "mac": mac, "name": c.get("name") or "", "ip": c.get("ip"), "rate_bps": c.get("rate_bps"),
                "active": (c.get("rate_bps") or 0) > 800, "wired": c.get("wired", False),
                "bypass": b, "overridden": bool(e and not e["applied"]),
            })

        own: list[dict[str, Any]] = []
        own_off: list[dict[str, Any]] = []
        carriers: dict[str, list[str]] = {}
        for mac, e in eff.items():
            c = snap.clients.get(mac, {})
            r = snap.routes[e["own"]]
            if routing.owned(r) or (e["win"] is not None and routing.owned(snap.routes[e["win"]])):
                continue                       # a device routed by one of the watchdog's groups is shown with its group, not as an "own route"
            row = {"mac": mac, "name": c.get("name") or "", "ip": c.get("ip"), "network": snap.networks.get(snap.client_network(c) or "", c.get("network") or ""),
                   "position": e["own"] + 1, "total": total, **dest(r)}
            if e["applied"]:
                own.append(row)
                if row["tunnel"]:
                    carriers.setdefault(row["tunnel"], []).append(row["name"] or mac)
            else:
                w = snap.routes[e["win"]]
                own_off.append(row | {"applied": dest(w) | {"position": e["win"] + 1}})
        own_off.sort(key=lambda d: (d["name"] or d["mac"]).lower())
        own.sort(key=lambda d: (d["kind"] != "vpn", d["tunnel"] or "", (d["name"] or d["mac"]).lower()))

        def card(nid: str) -> dict[str, Any]:
            name = snap.networks.get(nid, nid)
            info = snap.network_info.get(nid, {})
            lst = sorted(devs.get(nid, []), key=lambda d: (d["bypass"] is None, -(d["rate_bps"] or 0), (d["name"] or d["ip"] or d["mac"]).lower()))
            return {"id": nid, "name": name, "vlan": info.get("vlan"), "subnet": info.get("subnet"), "count": len(lst),
                    "bypass_count": sum(1 for d in lst if d["bypass"]), "devices": lst}

        def tinfo(g: GroupCfg | None, t: Tunnel, active_id: str | None, policies: dict[str, Route]) -> dict[str, Any]:
            c = snap.connections.get(t.id)
            ts = self.store.tunnels.get(t.id)
            pol = policies.get(t.id)
            item = item_for(g, t.id, t.name) if g else None
            return {"id": t.id, "name": t.name, "position": position_of(g, t) if g else None, "active": t.id == active_id, "enabled": t.enabled,
                    "status": c.status if c else None, "rx_bps": c.rx_bps if c else None, "tx_bps": c.tx_bps if c else None,
                    "server": c.remote_ip if c else None, "has_policy": pol is not None, "policy_on": bool(pol and pol.enabled),
                    "policy": pol.description if pol else None,
                    "quarantined_for": max(0, int((ts.quarantined_until if ts else 0) - now)),
                    "last_reason": ts.last_reason if ts else "", "expect_country": item.expect_country if item else None,
                    "carries": carriers.get(t.name, []),
                    "standby": bool(g and t.id in self._warm.get(g.name, ())), "standby_ready": bool(c and c.connected)}

        used: set[str] = set()
        out_groups: list[dict[str, Any]] = []
        whole = [r for r in snap.routes if live(r) and not r.target_macs]      # in UniFi's list order

        def applied(n: str) -> Route | None:
            """The policy UniFi applies to a VLAN: the first live one in its list that covers it."""
            return next((r for r in whole if covers(r, n)), None)

        vpn_pols = [r for r in snap.routes if not r.target_macs and r.network_id in snap.tunnels]
        pol_of: dict[str, Route] = {}                                          # a routing policy of each VPN client (a switched-on one first)
        for r in sorted(vpn_pols, key=lambda r: not r.enabled):
            pol_of.setdefault(r.network_id or "", r)
        by_tunnel: dict[str | None, list[str]] = {}                            # VLANs grouped by the VPN client UniFi sends them through
        for n in lans:
            w = applied(n)
            if w is not None and w.network_id in snap.tunnels:
                by_tunnel.setdefault(w.network_id, []).append(n)
            elif w is None and any(covers(r, n) for r in vpn_pols):
                by_tunnel.setdefault(None, []).append(n)           # VPN policies exist for it, but none of them is live
        vlan_of = lambda n: (snap.network_info.get(n, {}).get("vlan") is None, snap.network_info.get(n, {}).get("vlan") or 0, snap.networks[n].lower())

        declared: dict[str, list[str]] = {}          # the VLANs each group is for, as picked in Settings (a VLAN belongs to the first group that picked it)
        claimed: set[str] = set()
        for g in self.cfg.groups:
            ids = [n.id for n in g.networks if n.id in lans and n.id not in claimed]
            declared[g.name] = sorted(ids, key=vlan_of)
            claimed.update(ids)
        for lst in by_tunnel.values():
            lst[:] = [n for n in lst if n not in claimed]
        used.update(claimed)
        plan: dict[str, tuple[list[Tunnel], Tunnel | None, list[str], list[str]]] = {}
        for g in self.cfg.groups:                                              # the VLANs UniFi really sends through each group's switched-on client
            order = self._pool(g, snap)
            gs = self.store.group(g.name)
            act = snap.tunnels.get(gs.current_id or "")
            if act is not None and (not act.enabled or act.id not in {t.id for t in order}):
                act = None
            decl = declared[g.name]
            if decl:
                live_nets = [n for n in decl if act and (w := applied(n)) is not None and w.network_id == act.id]
                plan[g.name] = (order, act, live_nets, [n for n in decl if n not in live_nets])
                continue
            live_nets = sorted(by_tunnel.pop(act.id, []), key=vlan_of) if act else []
            plan[g.name] = (order, act, live_nets, [])
            used.update(live_nets)
        for g in self.cfg.groups:                                              # a group that picked no VLAN: the VLANs only a policy of one of its clients names
            order, act, live_nets, _ = plan[g.name]
            if declared[g.name]:
                continue
            ids = {t.id for t in order}
            elsewhere = {n for k, v in by_tunnel.items() if k is not None for n in v}      # UniFi really sends these through another client
            extra = [n for n in lans if n not in used and n not in elsewhere and any(r.network_id in ids and covers(r, n) for r in vpn_pols)]
            for n in extra:
                for lst in by_tunnel.values():
                    if n in lst:
                        lst.remove(n)
            used.update(extra)
            plan[g.name] = (order, act, live_nets, sorted(extra, key=vlan_of))
        for g in self.cfg.groups:                                              # a group is drawn around its VLANs
            order, act, live_nets, extra_nets = plan[g.name]
            in_order = {t.id for t in order}
            gs = self.store.group(g.name)
            active_id = act.id if act else None
            nets = live_nets + extra_nets
            pool = sorted((t for t in snap.tunnels.values() if t.id not in in_order and self._owners.get(t.id) in (None, g.name)), key=lambda t: t.name.lower())
            gstat = groups.get(g.name, {})
            ac = snap.connections.get(active_id or "")
            probe = gstat.get("last_probe") or {}
            gaps = []
            for n in declared[g.name]:
                w = applied(n)
                if w is None or w.network_id not in snap.tunnels:
                    gaps.append(f"{snap.networks[n]} is not routed through any VPN client right now, so it goes straight to the internet")
                elif w.network_id not in in_order:
                    gaps.append(f"{snap.networks[n]} is routed through {snap.tunnels[w.network_id].name}, which is not in this group")
            if not g.manage_routing:           # you manage the policies: a client without one for the VLAN would leave it on the normal internet after a failover
                gaps += [f"{t.name} has no routing policy for {snap.networks[n]}, so a failover to it would leave that VLAN on the normal internet"
                         for t in order for n in nets if not any(r.network_id == t.id and covers(r, n) for r in vpn_pols)]

            owner_of_vlan = {n: gn for gn, lst in declared.items() for n in lst}
            notes: list[str] = []                 # facts worth knowing that are not a problem (shown, never counted as a warning)
            dev_rows: list[dict[str, Any]] = []
            for d in g.devices:
                c, k = snap.clients.get(d.mac) or {}, snap.known.get(d.mac) or {}
                label = c.get("name") or k.get("name") or d.name or d.mac
                if self._dev_owners.get(d.mac) not in (None, g.name):
                    gaps.append(f"{label} is already in group {self._dev_owners[d.mac]}, so this group does not route it")
                    continue
                dn = snap.client_network(c or k) if (c or k) else None
                if dn and owner_of_vlan.get(dn) not in (None, g.name) and g.manage_routing:
                    notes.append(f"{label} is in {snap.networks.get(dn, dn)}, which group {owner_of_vlan[dn]} routes; this group's policy takes priority for {label}")
                dev_rows.append({"mac": d.mac, "name": label if label != d.mac else "", "ip": c.get("ip") or k.get("ip"), "rate_bps": c.get("rate_bps"),
                                 "active": (c.get("rate_bps") or 0) > 800, "wired": c.get("wired", False), "bypass": None, "overridden": False,
                                 "online": d.mac in snap.clients})
            gdevs = set(self._group_devices(g))
            dev_live = bool(act and any(routing.owned_dev(r) and r.enabled and r.network_id == act.id and (set(r.target_macs) & gdevs) for r in snap.routes))
            if g.devices and not g.manage_routing:
                gaps.append("this group has devices but Routing is off: the watchdog only routes devices (or VLANs) when Routing is on")
            device_net = {"id": f"grp-dev:{g.name}", "name": f"{g.name} · devices", "vlan": None, "subnet": None, "count": len(dev_rows),
                          "bypass_count": 0, "devices": dev_rows} if dev_rows else None
            out_groups.append({
                "keep_ready": g.keep_ready,
                "warm": [{"name": snap.tunnels[i].name, "connected": bool(snap.connections.get(i) and snap.connections[i].connected)}
                         for i in sorted(self._warm.get(g.name, ()), key=lambda i: next((k for k, t in enumerate(order) if t.id == i), 99)) if i in snap.tunnels],
                "routing": {"manage": g.manage_routing, "plan": [a.text for a in self._routing_plan(g, snap)], "blockers": self._blockers(g, snap),
                            "switched_off": [x for x in gs.switched_off if any(r.id == x["id"] and not r.enabled for r in snap.routes)]},
                "device_net": device_net, "gaps": gaps, "declared": bool(declared[g.name]), "name": g.name, "paused": gstat.get("paused", False), "healthy": gstat.get("healthy"), "decision": gstat.get("decision", ""),
                "exhausted": gstat.get("exhausted", False), "jobs": gstat.get("jobs", {}), "has_order": bool(order), "rotation": gstat.get("rotation"),
                "conflict": "No routing policy in UniFi sends traffic through this VPN client right now, so nothing is using it" if act and not live_nets and not dev_live else None,
                "notes": notes,
                "active": act.name if act else None, "networks": [card(n) for n in nets],
                "lane": [tinfo(g, t, active_id, pol_of) for t in order],
                "pool": [{"id": t.id, "name": t.name, "status": (snap.connections.get(t.id).status if snap.connections.get(t.id) else None),
                          "enabled": t.enabled} for t in pool],
                "exit": {"ip": probe.get("ip") if probe.get("ok") else None, "country": probe.get("country") if probe.get("ok") else None,
                         "server": ac.remote_ip if ac else None, "age": gstat.get("last_probe_age") if probe.get("ok") else None},
            })
        # Every other VLAN that a VPN client carries is drawn the same way, whether or not a group manages that client.
        for key, nets in sorted(((k, v) for k, v in by_tunnel.items() if v), key=lambda kv: (kv[0] is None, min(vlan_of(n) for n in kv[1]))):
            nets.sort(key=vlan_of)
            used.update(nets)
            rs = [r for r in vpn_pols if any(covers(r, n) for n in nets)]
            policies = {r.network_id: r for r in rs}
            act = snap.tunnels.get(key or "")
            ac = snap.connections.get(act.id) if act else None
            rest = sorted((snap.tunnels[r.network_id] for r in rs if r.network_id and (not act or r.network_id != act.id)), key=lambda t: t.name.lower())
            out_groups.append({
                "name": " + ".join(snap.networks[n] for n in nets), "unmanaged": True, "paused": False,
                "healthy": bool(ac and ac.connected) if act else None, "decision": "", "exhausted": act is None, "jobs": {}, "has_order": False,
                "active": act.name if act else None, "networks": [card(n) for n in nets],
                "lane": [tinfo(None, act, act.id, policies)] if act else [],
                "pool": [{"id": t.id, "name": t.name, "status": (snap.connections.get(t.id).status if snap.connections.get(t.id) else None), "enabled": t.enabled} for t in rest],
                "exit": {"ip": None, "country": None, "server": ac.remote_ip if ac else None, "age": None},
            })
        if out_groups:                       # a tunnel that only carries devices with their own route still needs a card to draw the line to
            lane = out_groups[-1]["lane"]
            for name in carriers:
                tun = snap.tunnel_by_name(name)
                if tun and all(t["name"] != name for t in lane):
                    lane.append(tinfo(None, tun, None, pol_of))
        direct = [card(nid) for nid, name in snap.networks.items()
                  if nid in lans and nid not in used]
        direct.sort(key=lambda n: (n["vlan"] is None, n["vlan"] if n["vlan"] is not None else 0, n["name"].lower()))
        return {"groups": out_groups, "direct": direct, "own": own, "own_off": own_off, "wan_ip": snap.wan_ip}

    def _record(self, event: str, message: str, level: str = "info") -> None:
        rec = getattr(self.notifier, "record", None)
        if rec:
            rec(event, message, level)

    def _publish(self, snap: Snapshot | None) -> None:
        now = self.clock.now()
        groups: dict[str, Any] = {}
        tunnels: dict[str, Any] = {}
        direct: list[dict[str, Any]] = []
        if snap is not None:
            canary = self.cfg.probe.canary.route_description

            def describe(r) -> dict[str, Any]:
                return {"description": r.description, "enabled": r.enabled, "kill_switch": r.kill_switch,
                        "networks": sorted(snap.networks.get(n, n) for n in r.target_networks),
                        "clients": sorted(r.target_macs), "managed_by": None,
                        "canary": r.description == canary}

            by_tunnel: dict[str, list[dict[str, Any]]] = {}
            for r in snap.routes:
                if r.network_id in snap.tunnels:
                    by_tunnel.setdefault(r.network_id, []).append(describe(r))
                else:
                    d = describe(r)
                    d["goes_to"] = snap.networks.get(r.network_id or "", r.network_id or "unknown")
                    direct.append(d)
            for t in snap.tunnels.values():
                c = snap.connections.get(t.id)
                ts = self.store.tunnels.get(t.id)
                tunnels[t.name] = {"routes": by_tunnel.get(t.id, []),
                    "enabled": t.enabled,
                    "status": c.status if c else None, "rx_bps": c.rx_bps if c else None, "tx_bps": c.tx_bps if c else None,
                    "quarantined_for": max(0, int((ts.quarantined_until if ts else 0) - now)),
                    "last_reason": ts.last_reason if ts else "",
                }
            for g in self.cfg.groups:
                gs = self.store.group(g.name)
                cur = snap.tunnels.get(gs.current_id or "")
                groups[g.name] = {
                    "active": cur.name if cur else None,
                    "position": self._position(g, cur),
                    "healthy": gs.healthy is True,
                    "decision": gs.last_decision,
                    "paused": gs.paused,
                    "rotation": self._rotation_info(g, gs, snap),
                    "exhausted": gs.exhausted,
                    "status_failures": gs.status_failures,
                    "probe_failures": gs.probe_failures,
                    "last_probe": gs.last_probe,
                    "last_probe_age": int(now - gs.last_probe_ts) if gs.last_probe_ts else None,
                    "switches_last_hour": len([t for t in gs.switches if now - t < 3600]),
                    "stopped": gs.stopped,
                    "halted": gs.halted,
                    "limits": {"switches_hour": len([t for t in gs.switches if now - t < 3600]), "switches_hour_max": self.cfg.settings_for(g).switching.max_switches_per_hour,
                               "switches_day": len([t for t in gs.switches if now - t < 86400]), "switches_day_max": self.cfg.settings_for(g).switching.max_switches_per_day,
                               "tests_to_fail": self.cfg.settings_for(g).detection.probe_failure_threshold},
                    "order": [t.name for t in resolve_order(g, list(snap.tunnels.values()))],
                    "jobs": {
                        "next_probe_in": max(0, int(gs.last_probe_ts + self.cfg.settings_for(g).detection.probe_interval_seconds - now)) if self.tester.enabled else None,
                        "next_failback_check_in": max(0, int(gs.last_failback_check + self.cfg.settings_for(g).failback.check_interval_seconds - now)) if (self.cfg.settings_for(g).failback.enabled and g.order) else None,
                        "failback_target": (snap.tunnels[gs.failback_target].name if gs.failback_target in snap.tunnels else None),
                        "failback_stable_for": int(now - gs.failback_stable_since) if gs.failback_stable_since else None,
                    },
                }
        status = {
            "last_tick": self.last_tick, "error": self.last_error,
            "groups": groups, "tunnels": tunnels, "direct_routes": direct,
            "map": self._map(snap, groups) if snap is not None else {"groups": [], "direct": [], "own": [], "own_off": [], "wan_ip": None},
            "events": sorted(list(getattr(self.notifier, "history", []))[:60] + list(getattr(self.notifier, "checks", [])), key=lambda e: -e["ts"])[:100],
            "interval_seconds": self.cfg.interval_seconds,
            "version": __version__,
            "guard": self._guard_status(now),
            "udm": self._udm_status(now),
        }
        with self._lock:
            self._status = status
        for fn in self.listeners:
            try:
                fn(status)
            except Exception:  # noqa: BLE001
                log.exception("status listener failed")
