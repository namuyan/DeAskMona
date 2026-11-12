"""テスト共通設定

* network.py は import 時に BBS_NETWORK を読むので、どのモジュールより先に設定する。
  テストはメインネット前提（テストネットの確認は各テストで net を差し替える）。
* tests/ の1つ上（ソースのあるディレクトリ）を import パスに入れる。
"""
import os
import sys
from pathlib import Path

os.environ.setdefault("BBS_NETWORK", "main")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def pytest_configure(config):
    config.addinivalue_line("markers", "utxo_check: webapi のテストで UTXO の確認（gettxout）を本物のまま通す")
