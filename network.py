from dataclasses import dataclass
import os


@dataclass(frozen=True)
class Network:
    name: str
    p2pkh: int
    p2sh_versions: tuple[int, ...]   # 先頭が出力用、残りは旧形式（入力のみ）
    hrp: str

    def __repr__(self) -> str:
        return self.name


MAINNET = Network("main", 0x32, (0x37, 0x05), "mona")
TESTNET = Network("test", 0x6F, (0x75, 0xC4), "tmona")


def on_load_network() -> Network:
    network_name = os.environ.get('BBS_NETWORK')
    if network_name is None:
        raise EnvironmentError('BBS_NETWORK environment variable not set, "main" or "test".')
    elif network_name == 'main':
        return MAINNET
    elif network_name == 'test':
        return TESTNET
    else:
        raise EnvironmentError(f'BBS_NETWORK is "main" or "test" not {network_name}.')


def get_network() -> Network:
    return _NETWORK


# define network in load
# do not edit after start
_NETWORK = on_load_network()


__all__ = [
    'Network',
    'get_network',
]