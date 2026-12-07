"""The new Status page: the pieces are wired, and it never reads meaning into a VPN client's name."""
from pathlib import Path

HTML = (Path(__file__).resolve().parents[1] / "src" / "vpn_watchdog" / "ui" / "index.html").read_text()


def _overview_js() -> str:
    a = HTML.index("/* ------------------------------------------------------------------ Status: the overview */")
    return HTML[a:HTML.index("function renderEvents(d) {")]


def test_the_page_has_the_overview_and_the_old_map_is_gone():
    for needle in ('id="overview"', 'id="ovtoggle"', 'id="detailsBox"', "ovDetails(d)"):
        assert needle in HTML, needle
    for gone in ('id="map"', "function renderMap", "renderMap(", "drawLinks", 'id="vfilter"'):
        assert gone not in HTML, f"the old map is still there: {gone}"


def test_the_overview_never_parses_a_vpn_clients_name():
    js = _overview_js()
    for bad in ('split("__")', "split('__')", ".match(/[A-Z]{2}", "countryName", "ISO"):
        assert bad not in js, f"the overview must show names exactly as UniFi has them: found {bad}"


def test_the_phone_home_uses_the_same_overview():
    assert "ovHtml(status, true)" in HTML


def test_state_classes_cannot_collide_with_the_global_colour_classes():
    js = _overview_js()
    assert 'class="ov-card ${k}"' not in js and 'class="ov-banner ${kind}"' not in js            # a bare "ok"/"warn"/"bad" on a container recolours all its text
