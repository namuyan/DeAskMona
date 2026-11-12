"""/user/{address} と /user/{address}/tips のアドレスの形式（WEB_API.md 2.6・4.6）

投稿者になれる形式（P2PKH / P2SH / P2WPKH、仕様 第1章）だけを受け付け、
P2WSH は Address としては読めても 422 にする（投稿者にも投げ銭の受取人にもなれないため）。
"""
import pytest

import webapi_core as core
from address import Address
from database import Database
from lib import b58check_encode
from test_webapi_core import BOSSHI, P2WPKH, make_board_db

P2WSH = Address(b"\x00\x20" + bytes(32))
P2SH = Address(b"\xa9\x14" + bytes(20) + b"\x87")


@pytest.fixture
def db(tmp_path):
    with Database(make_board_db(tmp_path / "bbs.db"), readonly=True) as d:
        yield d


def test_p2wsh_user_is_422(db):
    with pytest.raises(core.ApiError) as e:
        core.get_user(db, P2WSH.encode())
    assert e.value.status == 422


def test_p2wsh_tips_is_422(db):
    with pytest.raises(core.ApiError) as e:
        core.list_user_tips(db, P2WSH.encode(), None, 25)
    assert e.value.status == 422


@pytest.mark.parametrize("addr", [BOSSHI, P2WPKH, P2SH])
def test_author_kinds_are_accepted(db, addr):
    assert core.get_user(db, addr.encode()).address == addr.encode()
    assert core.list_user_tips(db, addr.encode(), None, 25).tips == [] or addr == BOSSHI


def test_legacy_p2sh_version_returns_canonical_address(db):
    """旧形式のバージョンバイト（メインネット 0x05）の P2SH も受け付け、address は新形式（0x37）で返す"""
    old = b58check_encode(bytes([0x05]) + bytes(20))
    assert core.get_user(db, old).address == P2SH.encode()
