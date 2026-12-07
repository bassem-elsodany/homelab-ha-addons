"""What the Status page is told: the UDM test numbers and whether a limit stopped a group."""
from __future__ import annotations

from test_udm_breaker import stopped
from test_udm_tester import BAD, OK, SLOW, SNAP, make, out, tun
from vpn_watchdog.models import ProbeResult


def test_a_udm_test_result_carries_loss_and_reply_time():
    t, _ = make(__import__("test_udm_tester").FakeSsh(out(("10.5.23.2", SLOW, "200 3.8"))))
    r = t.test(tun("10.5.23.2"), SNAP, pre=False)
    assert (r.loss, r.seconds) == (25.0, 3.8)
    d = r.as_dict()
    assert d["loss"] == 25.0 and d["seconds"] == 3.8 and d["ok"] is True


def test_a_result_without_numbers_still_serialises():
    d = ProbeResult(True, "ok").as_dict()
    assert d["loss"] is None and d["seconds"] is None


def test_the_status_says_when_a_limit_stopped_a_group_and_what_the_limits_are(make_engine):
    eng, un, notes, clock, _ = stopped(make_engine)
    g = eng.status()["groups"]["g1"]
    assert g["stopped"] is True and g["paused"] is True
    assert g["limits"] == {"switches_hour": 3, "switches_hour_max": 3, "switches_day": 3, "switches_day_max": 6, "tests_to_fail": 3}


def test_a_normal_group_is_not_stopped(make_engine):
    eng, un, _, notes, clock = make_engine()
    eng.tick()
    g = eng.status()["groups"]["g1"]
    assert g["stopped"] is False and g["limits"]["switches_hour"] == 0


def test_the_status_carries_the_last_udm_reading_only_when_the_udm_test_is_on(make_engine):
    eng, un, _, notes, clock = make_engine()
    assert eng.status().get("udm") is None                        # no UDM test: nothing to show
    from test_udm_tester import FakeSsh, ROME
    t, c = make(FakeSsh(out(ROME, load=2.4)))
    eng.tester = t
    eng.cfg = eng.cfg.model_copy(update={"probe": t.cfg})
    t.test(tun("10.5.13.2"), SNAP, pre=False)
    c.t += 38
    eng.clock = c
    eng.tick()
    u = eng.status()["udm"]
    assert u["load"] == 2.4 and u["wan_ok"] is True and 30 <= u["age"] <= 60
