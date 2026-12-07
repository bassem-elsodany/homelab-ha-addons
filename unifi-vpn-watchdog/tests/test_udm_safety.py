"""2026-12-07: a dead VPN made the UDM test slower than its time limit, "no answer" counted as a pass, and a rotation job switched a group onto it."""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import time

import pytest

from conftest import run, tid
from test_udm_gates import DEAD, OK, Gate, engine, enables, gs, rounds
from test_udm_loops import simulate
from test_rotation import hours
from vpn_watchdog.udm import SCRIPT, parse_reading


# ------------------------------------------------------------------ the script tests every tunnel at the same time
def stub(path, body):
    path.write_text("#!/bin/bash\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_the_script_probes_all_tunnels_in_parallel_so_dead_ones_cannot_make_it_slow(tmp_path):
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    stub(bin_ / "ip", 'if [[ "$*" == *link* ]]; then for n in 1 2 3 4 5; do echo "$n: wgclt$n: <POINTOPOINT>"; done; else d=${!#}; echo "9: $d    inet 10.5.${d#wgclt}.2/24 scope global"; fi\n')
    stub(bin_ / "ping", 'if [[ "$*" == *-I* ]]; then sleep 1; echo "3 packets transmitted, 0 received, 100% packet loss, time 2ms"; fi\n')
    stub(bin_ / "curl", 'sleep 1; echo "000 5.0"\n')
    stub(bin_ / "journalctl", "exit 0\n")
    load = tmp_path / "loadavg"
    load.write_text("0.50 0.40 0.30 1/200 1234\n")
    script = SCRIPT.replace("/proc/loadavg", str(load))
    env = dict(os.environ, PATH=f"{bin_}:/usr/bin:/bin")
    started = time.time()
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env, timeout=30).stdout
    took = time.time() - started
    reading = parse_reading(out, 0.0)
    assert len(reading.probes) == 5 and all(p.state == "DEAD" for p in reading.probes.values())
    assert took < 3.5, f"five dead tunnels took {took:.1f}s: they are tested one after the other"          # one after the other would be 10 s here


def test_the_worst_case_of_one_tunnel_fits_well_inside_the_15_second_limit():
    assert "-c3 -W1" in SCRIPT and "-m5" in SCRIPT                             # at most about 3 s of pings + 5 s for the request


# ------------------------------------------------------------------ "no answer" is not a pass
class Unsure(Gate):
    """The UDM test cannot judge a candidate before it gets traffic (timeout, SSH down)."""

    def test(self, tunnel, snap, *, pre, expect=None):
        return None if pre else super().test(tunnel, snap, pre=pre, expect=expect)


def test_a_candidate_the_udm_test_cannot_judge_is_refused_and_not_banned(make_engine):
    eng, un, notes, clock = engine(make_engine, "[Home-Primary, Home-Backup]", Unsure(dead=["Home-Primary"]))
    rounds(eng, clock, 4)
    assert gs(eng).current_id == tid("Home-Primary") and "switch" not in notes.kinds()
    assert eng.store.tunnel(tid("Home-Backup")).fail_streak == 0              # unknown is not a failure of that tunnel
    assert un.enabled == {tid("Home-Primary")}                                # and it was switched off again


def test_a_manual_switch_to_a_tunnel_the_udm_test_cannot_judge_is_refused(make_engine):
    eng, un, notes, clock = engine(make_engine, "[Home-Primary, Home-Backup]", Unsure())
    eng.submit("switch", "g1", "Home-Backup")
    rounds(eng, clock, 1)
    assert gs(eng).current_id == tid("Home-Primary") and "switch" not in notes.kinds()


def test_nothing_is_even_switched_on_while_the_udm_cannot_be_asked(make_engine):
    eng, un, notes, udm, toggles = simulate(make_engine, hours=3, fail=True, dead=lambda n, t: True)
    assert [c for c in un.calls if c[0] == "enable" and c[2] is True] == []   # not one candidate was enabled to be tested
    assert notes.kinds().count("switch") == 0


def test_incident_replay_dead_tunnels_a_failing_test_and_a_due_rotation(make_engine):
    # all VPN clients were off (stopped by hand), the UDM could not be asked, every tunnel was dead and a rotation job was due
    eng, un, _, notes, clock = make_engine(enabled=set())
    from conftest import FakeUniFi  # noqa: F401
    from test_udm_loops import FakeUdm
    from vpn_watchdog.config import DetectionCfg, ProbeCfg, SshCfg, SwitchingCfg
    from vpn_watchdog.probe import UdmTester
    cfg = ProbeCfg(ssh=SshCfg(host="udm.example", user="watchdog", key_file="udm_ssh_key"))
    eng.tester = UdmTester(cfg, FakeUdm(un, clock, dead=lambda n, t: True, fail=True), clock)
    eng.cfg = eng.cfg.model_copy(update={"detection": DetectionCfg(), "switching": SwitchingCfg(), "probe": cfg})
    eng.cfg.jobs.append(hours(1))
    run(eng, clock, 4 * 3600 // 15)                                            # four hours
    assert un.enabled == set() and [c for c in un.calls if c[0] == "enable" and c[2] is True] == []
    assert notes.kinds().count("switch") == 0 and notes.kinds().count("rotation") == 0


# ------------------------------------------------------------------ rotation respects a halted group
def test_rotation_never_runs_for_a_group_you_stopped_by_hand(make_engine):
    eng, un, _, notes, clock = make_engine()
    eng.cfg.jobs.append(hours(1))
    run(eng, clock, 3)
    n = len(un.calls)
    un.enabled.clear()                                                         # you stop every VPN client in UniFi
    run(eng, clock, 4 * 3 * 3600 // 15 // 4)                                   # three hours later the rotation is long due
    assert eng.store.group("g1").paused and eng.store.group("g1").halted
    assert not [c for c in un.calls[n:] if c[0] == "enable" and c[2] is True] and "rotation" not in notes.kinds()


def test_rotation_never_runs_for_a_group_the_watchdog_stopped(make_engine):
    eng, un, notes, clock = engine(make_engine, "[Home-Primary, Home-Backup, Cousin vpn 2]", Gate(dead=["Home-Primary", "Home-Backup", "Cousin vpn 2"]))
    eng.cfg.jobs.append(hours(1))
    rounds(eng, clock, 20)                                                     # attempts run out: stopped
    assert gs(eng).stopped
    n = len(un.calls)
    run(eng, clock, 3 * 3600 // 15)
    assert len(un.calls) == n and "rotation" not in notes.kinds()


def test_resuming_a_halted_group_lets_it_run_again(make_engine):
    eng, un, _, notes, clock = make_engine()
    run(eng, clock, 3)
    un.enabled.clear()
    run(eng, clock, 3)
    assert eng.store.group("g1").halted
    un.enabled.add(tid("Home-Primary"))                                        # you switched a client on yourself, then resume
    eng.submit("resume", "g1")
    run(eng, clock, 3)
    assert not eng.store.group("g1").halted and not eng.store.group("g1").paused
