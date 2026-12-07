"""Which Wi-Fi each network and device is on, so you can tell what a VPN group affects (UniFi's Wi-Fi records hold the passwords)."""
from __future__ import annotations

import dataclasses
import json

import httpx

from conftest import run
from test_device_groups import TV, setup
from vpn_watchdog.config import UnifiCfg
from vpn_watchdog.unifi import UniFiClient

WLANS = [
    {"_id": "w1", "name": "home-wifi", "networkconf_id": "n20", "enabled": True, "x_passphrase": "WIFI-SECRET"},
    {"_id": "w2", "name": "home-wifi-24", "networkconf_id": "n20", "enabled": True, "x_passphrase": "WIFI-SECRET-2"},
    {"_id": "w3", "name": "old-one", "networkconf_id": "n20", "enabled": False},
    {"_id": "w4", "name": "Hub-hidden", "networkconf_id": "n20", "enabled": True, "hide_ssid": True},
]


def client(sent):
    def handler(req: httpx.Request) -> httpx.Response:
        sent.append(req.url.path)
        p = req.url.path
        if p.endswith("/rest/wlanconf"):
            return httpx.Response(200, json={"data": WLANS})
        if p.endswith("/stat/sta"):
            return httpx.Response(200, json={"data": [{"mac": "AA:BB", "name": "TV", "ip": "10.0.0.5", "essid": "home-wifi"},
                                                      {"mac": "CC:DD", "name": "box", "ip": "10.0.0.6", "is_wired": True}]})
        if p.endswith("/trafficroutes"):
            return httpx.Response(200, json=[])
        return httpx.Response(200, json={"data": [], "connections": []})
    return UniFiClient(UnifiCfg(api_key="k", retries=0), transport=httpx.MockTransport(handler))


def test_wifi_names_are_listed_per_network_without_switched_off_or_hidden_ones_and_never_keep_the_password():
    sent = []
    snap = client(sent).snapshot()
    assert snap.wlans == {"n20": ["home-wifi", "home-wifi-24"]}
    dump = json.dumps(dataclasses.asdict(snap), default=str)
    assert "WIFI-SECRET" not in dump
    assert snap.clients["aa:bb"]["wifi"] == "home-wifi" and snap.clients["cc:dd"]["wifi"] is None


def test_the_wifi_list_is_read_at_most_every_five_minutes():
    sent = []
    c = client(sent)
    c.snapshot(); c.snapshot(); c.snapshot()
    assert len([p for p in sent if p.endswith("/rest/wlanconf")]) == 1


def test_the_status_says_which_wifi_a_network_and_a_device_are_on(make_engine):
    eng, un, _, _, clock = make_engine()
    setup(eng, un, devices=(TV,), routing=False)
    un.clients[TV]["wifi"] = "home-wifi"
    un.wlans = {"net-iot": ["home-wifi-24"]}
    run(eng, clock, 2)
    g = eng.status()["map"]["groups"][0]
    nets = {n["name"]: n["wifi"] for n in g["networks"]}
    assert nets == {"vlan20-iot": ["home-wifi-24"], "vlan50-vpn": []}
    assert g["device_net"]["devices"][0]["wifi"] == "home-wifi"
