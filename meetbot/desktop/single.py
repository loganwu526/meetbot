"""Only one desktop recorder per Windows user: a second launch asks the first to show its window and exits."""

import socket
import threading
from typing import Callable

PORT = 47615  # loopback only
_HELLO = b"meetbot-show\n"


def claim(on_show: Callable[[], None]) -> bool:
    """True if this process is now the only instance. False if another one is running (it was asked to show itself)."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        srv.bind(("127.0.0.1", PORT))
    except OSError:
        srv.close()
        try:
            with socket.create_connection(("127.0.0.1", PORT), timeout=3) as c:
                c.sendall(_HELLO)
        except OSError:
            pass
        return False
    srv.listen(5)

    def serve() -> None:
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            with conn:
                try:
                    conn.settimeout(2)
                    if conn.recv(64).startswith(_HELLO[:-1]):
                        on_show()
                except OSError:
                    pass

    threading.Thread(target=serve, name="single-instance", daemon=True).start()
    claim.keep = srv  # keep the socket alive for the life of the process
    return True
