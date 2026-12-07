import json

import httpx
import pytest

from vpn_watchdog.config import UnifiCfg
from vpn_watchdog.unifi import UniFiClient, UniFiError

SECRET_KEY = "PRIVATE-KEY-DO-NOT-LEAK"
API_KEY = "SECRETAPIKEY123"
NETCONF = [
    {"_id": "t1", "name": "My Tunnel #1", "purpose": "vpn-client", "enabled": True, "ip_subnet": "10.5.22.2/24",
     "wireguard_client_configuration_file": f"[Interface]\nPrivateKey={SECRET_KEY}\n"},
    {"_id": "n20", "name": "vlan20-iot", "purpose": "corporate"},
]
ROUTES = [{"_id": "r1", "description": "My Tunnel #1", "network_id": "t1", "enabled": True,
           "kill_switch_enabled": False, "target_devices": [{"network_id": "n20", "type": "NETWORK"}, {"client_mac": "AA:BB", "type": "CLIENT"}]}]


def make(fail=None):
    sent = []

    def handler(req: httpx.Request) -> httpx.Response:
        sent.append((req.method, req.url.path, json.loads(req.content) if req.content else None, req.headers.get("x-api-key")))
        if fail:
            return httpx.Response(fail)
        p = req.url.path
        if p.endswith("/rest/networkconf") and req.method == "GET":
            return httpx.Response(200, json={"data": NETCONF})
        if "/rest/networkconf/" in p and req.method == "GET":
            return httpx.Response(200, json={"data": [dict(NETCONF[0], enabled=False)]})
        if p.endswith("/vpn/connections"):
            return httpx.Response(200, json={"connections": [{"network_id": "t1", "status": "CONNECTED", "remote_ip": "1.2.3.4", "rx_rate_bps": 10, "tx_rate_bps": 20}]})
        if p.endswith("/trafficroutes"):
            return httpx.Response(200, json=ROUTES)
        if p.endswith("/stat/sta"):
            return httpx.Response(200, json={"data": [{"mac": "AA:BB", "name": "TV", "ip": "10.0.50.5", "network": "vlan50", "tx_bytes-r": 1000, "rx_bytes-r": 24000, "is_wired": True},
                                                      {"mac": "CC:DD", "hostname": "phone", "ip": "10.0.50.6", "network": "vlan50"}]})
        if p.endswith("/traffic-flows"):
            f = lambda out, tx, rx: {"out": {"network_id": out}, "traffic_data": {"bytes_tx": tx, "bytes_rx": rx}}      # noqa: E731
            return httpx.Response(200, json={"data": [f("t1", 100, 0), f("t1", 50, 900), f("t1", 10, 0), f("n20", 5, 5), {"out": None}, {}]})
        if p.endswith("/stat/health"):
            return httpx.Response(200, json={"data": [{"subsystem": "wan", "wan_ip": "92.0.0.1"}]})
        return httpx.Response(200, json={})

    c = UniFiClient(UnifiCfg(api_key=API_KEY, retries=0), transport=httpx.MockTransport(handler))
    return c, sent


def test_snapshot_parses_and_never_keeps_the_private_key():
    c, sent = make()
    snap = c.snapshot()
    t = snap.tunnels["t1"]
    assert (t.name, t.enabled, t.subnet) == ("My Tunnel #1", True, "10.5.22.2/24")
    assert SECRET_KEY not in repr(snap)
    assert snap.connections["t1"].connected and snap.wan_ip == "92.0.0.1"
    r = snap.routes[0]
    assert r.target_networks == {"n20"} and r.target_macs == {"aa:bb"}
    assert all(h == API_KEY for *_, h in sent)
    assert API_KEY not in repr(snap)






def test_set_tunnel_enabled_does_get_then_put():
    c, sent = make()
    c.set_tunnel_enabled("t1", True)
    assert [m for m, *_ in sent[-2:]] == ["GET", "PUT"]
    assert sent[-1][2]["enabled"] is True


def test_http_errors_raise_without_leaking_the_key():
    c, _ = make(fail=403)
    with pytest.raises(UniFiError) as e:
        c.snapshot()
    assert API_KEY not in str(e.value)
    c2, _ = make(fail=503)
    with pytest.raises(UniFiError):
        c2.snapshot()


def test_snapshot_reads_devices_with_a_bit_rate():
    c, _ = make()
    cl = c.snapshot().clients
    assert cl["aa:bb"] == {"name": "TV", "ip": "10.0.50.5", "network": "vlan50", "network_id": None, "rate_bps": 200_000, "wired": True, "wifi": None}    # (1000+24000) bytes/s * 8
    assert cl["cc:dd"]["name"] == "phone" and cl["cc:dd"]["rate_bps"] is None


def test_the_app_never_creates_or_deletes_a_unifi_network():
    """The watchdog switches existing VPN clients and manages its own routing policies. It must never create or delete a network/VLAN."""
    import re
    from pathlib import Path
    src = (Path(__file__).resolve().parents[1] / "src" / "vpn_watchdog" / "unifi.py").read_text()
    calls = re.findall(r'_request\(\s*"(\w+)",\s*self\.\w+\(f?"([^"]+)"', src)
    assert calls, "found no UniFi requests to check"
    for method, path in calls:
        if "trafficroutes" not in path:
            assert method != "DELETE", f"{method} {path}"          # only the watchdog's own routing policies can be deleted
        if "networkconf" in path:
            assert method in ("GET", "PUT"), f"{method} {path} would create a network"


def test_it_refuses_to_change_a_routing_policy_that_is_not_its_own():
    c, sent = make()
    for call in (lambda: c.update_own_route("r1", "t1"), lambda: c.delete_own_route("r1"),
                 lambda: c.create_own_route({"description": "mine", "network_id": "t1"})):
        with pytest.raises(UniFiError):
            call()
    assert not any(m in ("PUT", "POST", "DELETE") and "trafficroutes" in path for m, path, *_ in sent)


def test_it_changes_only_policies_named_like_its_own():
    c, sent = make()
    c.create_own_route({"description": "vpnwd: g › vlan20-iot", "network_id": "t1", "target_devices": []})
    assert sent[-1][0] == "POST" and sent[-1][1].endswith("/trafficroutes")
    ROUTES.append({"_id": "own1", "description": "vpnwd: g › vlan20-iot", "network_id": "t1", "enabled": False, "target_devices": []})
    try:
        c.update_own_route("own1", "t2", True)
        assert sent[-1][0] == "PUT" and sent[-1][2]["network_id"] == "t2" and sent[-1][2]["enabled"] is True
        c.delete_own_route("own1")
        assert sent[-1][0] == "DELETE" and sent[-1][1].endswith("/trafficroutes/own1")
    finally:
        ROUTES.pop()


def test_flows_are_summed_per_vpn_client_only_and_read_at_most_every_30_seconds():
    c, sent = make()
    flows = c.snapshot().flows
    assert set(flows) == {"t1"}                                       # flows to the LAN or with no exit are ignored
    st = flows["t1"]
    assert (st.flows, st.zero_rx, st.tx, st.rx) == (3, 2, 160, 900)
    c.snapshot()
    assert len([x for x in sent if x[1].endswith("/traffic-flows")]) == 1       # cached: the engine takes several snapshots per cycle
    body = next(x[2] for x in sent if x[1].endswith("/traffic-flows"))
    assert body["pageSize"] == 1000 and body["timestampTo"] - body["timestampFrom"] == 300_000


def test_a_failing_flow_log_is_not_fatal_and_judges_nothing():
    c, sent = make()
    c._request_real = c._request

    def request(method, path, json=None):
        if path.endswith("/traffic-flows"):
            raise UniFiError("boom")
        return c._request_real(method, path, json)

    c._request = request
    assert c.snapshot().flows == {}


def test_the_flow_log_is_not_read_when_nothing_uses_it():
    c, sent = make()
    c.read_flows = False
    assert c.snapshot().flows == {}
    assert not [x for x in sent if x[1].endswith("/traffic-flows")]       # one heavy query less every cycle


def test_with_the_udm_test_on_the_client_stops_reading_the_flow_log():
    from vpn_watchdog.clock import Clock
    from vpn_watchdog.config import ProbeCfg, SshCfg
    from vpn_watchdog.probe import make_tester
    c, _ = make()
    make_tester(ProbeCfg(), c, Clock(), None)
    assert c.read_flows is True                                           # no UDM test: the flow check needs it
    make_tester(ProbeCfg(ssh=SshCfg(host="udm.example", user="u", key_file="k")), c, Clock(), None)
    assert c.read_flows is False


def test_the_ssh_library_does_not_fill_the_log_every_minute():
    import logging
    import vpn_watchdog.udm  # noqa: F401
    assert logging.getLogger("paramiko").getEffectiveLevel() >= logging.WARNING
