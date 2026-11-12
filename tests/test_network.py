"""network.py のテスト"""
import pytest

import network
from network import MAINNET, TESTNET, on_load_network, get_network


def test_constants():
    assert (MAINNET.name, MAINNET.p2pkh, MAINNET.p2sh_versions, MAINNET.hrp) == \
        ("main", 0x32, (0x37, 0x05), "mona")
    assert (TESTNET.name, TESTNET.p2pkh, TESTNET.p2sh_versions, TESTNET.hrp) == \
        ("test", 0x6F, (0x75, 0xC4), "tmona")


def test_repr_is_name():
    assert repr(MAINNET) == "main"
    assert repr(TESTNET) == "test"


def test_frozen():
    with pytest.raises(Exception):
        MAINNET.name = "x"      # type: ignore[misc]


@pytest.mark.parametrize("value, expected", [("main", MAINNET), ("test", TESTNET)])
def test_on_load_network(monkeypatch, value, expected):
    monkeypatch.setenv("BBS_NETWORK", value)
    assert on_load_network() is expected


def test_on_load_network_unset(monkeypatch):
    monkeypatch.delenv("BBS_NETWORK", raising=False)
    with pytest.raises(EnvironmentError):
        on_load_network()


@pytest.mark.parametrize("value", ["", "Main", "mainnet", "regtest"])
def test_on_load_network_invalid(monkeypatch, value):
    monkeypatch.setenv("BBS_NETWORK", value)
    with pytest.raises(EnvironmentError):
        on_load_network()


def test_get_network_is_fixed_at_load():
    # 起動時に1回だけ決まり、その後は環境変数を見ない
    assert get_network() is network._NETWORK
    assert get_network() in (MAINNET, TESTNET)
