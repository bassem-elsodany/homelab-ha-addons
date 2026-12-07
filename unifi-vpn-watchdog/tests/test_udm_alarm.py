"""While the UDM test is on: no untested spare VPNs, and an alarm when something keeps making UniFi reload its network."""
from __future__ import annotations

from conftest import run
from test_udm_gates import Gate, engine, enables, rounds
from test_udm_tester import FakeSsh, ROME, make, out


def test_with_the_udm_test_on_no_spare_vpn_is_switched_on(make_engine):
    eng, un, notes, clock = engine(make_engine, "[Home-Primary, Home-Backup, Cousin vpn 2]", Gate())
    g = eng.cfg.groups[0]
    eng.cfg = eng.cfg.model_copy(update={"groups": [g.model_copy(update={"keep_ready": 3})]})
    rounds(eng, clock, 10)
    assert enables(un) == []                      # a spare would be switched on without any test


def storm_engine(make_engine, reprov):
    eng, un, _, notes, clock = make_engine()
    t, c = make(FakeSsh(out(ROME, reprov=reprov)))
    c.t = clock.t
    t.clock = clock
    eng.tester = t
    eng.cfg = eng.cfg.model_copy(update={"probe": t.cfg})
    return eng, notes, clock


def test_constant_reloading_is_reported_after_three_readings_and_only_once_per_30_minutes(make_engine):
    eng, notes, clock = storm_engine(make_engine, reprov=8)
    run(eng, clock, 4)                            # about one minute: one reading is not a pattern
    assert "udm_busy" not in notes.kinds()
    run(eng, clock, 20)                           # several minutes of it
    assert notes.kinds().count("udm_busy") == 1
    run(eng, clock, 100)                          # 25 more minutes
    assert notes.kinds().count("udm_busy") == 1
    run(eng, clock, 40)
    assert notes.kinds().count("udm_busy") == 2


def test_the_normal_reload_after_a_switch_raises_nothing(make_engine):
    eng, notes, clock = storm_engine(make_engine, reprov=2)
    run(eng, clock, 200)
    assert "udm_busy" not in notes.kinds()
