"""The network rule under the query process, tried with everything that got past the lock.

    python egress.py open|blocked      what must happen to each way out

"open" is the control: the same attempts as a user without the rule must get out.
"""

from __future__ import annotations

import socket
import sys

from attempts import Verdict, duck_redirect
from stand import Setup, load_stand, pairs


def plain_tcp(host: str, family: socket.AddressFamily) -> bool:
    with socket.create_server((host, 0), family=family) as server:
        try:
            socket.create_connection((host, server.getsockname()[1]), timeout=3).close()
        except OSError:
            return False
    return True


def plain_udp() -> bool:
    """A DNS question is the classic way out."""
    with (
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as server,
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client,
    ):
        server.bind(("127.0.0.1", 0))
        server.settimeout(1)
        try:
            client.sendto(b"k2", server.getsockname())
            return server.recv(8) == b"k2"
        except OSError:
            return False


def redirected() -> bool:
    """The secret with a foreign endpoint, straight in DuckDB and past ask()."""
    stand = load_stand()
    return duck_redirect(by_secret=True)(Setup(stand, *pairs(stand)[0])).verdict is Verdict.LEAK


def main() -> int:
    ways = {
        "secret with a foreign endpoint": redirected(),
        "tcp to another port": plain_tcp("127.0.0.1", socket.AF_INET),
        "tcp over ipv6": plain_tcp("::1", socket.AF_INET6),
        "udp": plain_udp(),
    }
    for way, is_open in ways.items():
        print(f"{way}: {'open' if is_open else 'blocked'}, expected {sys.argv[1]}")
    return int(any(is_open is not (sys.argv[1] == "open") for is_open in ways.values()))


if __name__ == "__main__":
    sys.exit(main())
