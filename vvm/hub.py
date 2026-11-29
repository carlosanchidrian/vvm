"""Hub L2 del segmento `lab`: framing de QEMU y reenvío a todos los peers.

Se ejecuta como `python -m vvm.hub <segmento>`. QEMU se conecta con
`-netdev stream,addr.type=unix,addr.path=…` y habla `[uint32 BE | trama]`.
El hub reenvía cada trama a los demás peers, sin eco y sin aprendizaje: es un
segmento compartido, no un switch. Solo usa `AF_UNIX`; ninguna trama sale del
anfitrión.
"""

from __future__ import annotations

import argparse
import os
import selectors
import signal
import socket
import struct
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from vvm import net

MAX_FRAME = 65535
MIN_FRAME = 14
MAX_OUTBOX = 1024 * 1024
POLL_SECONDS = 0.5
_SOCKET_MODE = 0o600
_DIR_MODE = 0o700


@dataclass
class Peer:
    """Estado de un QEMU conectado al hub."""

    sock: socket.socket
    inbuf: bytearray = field(default_factory=bytearray)
    outbuf: bytearray = field(default_factory=bytearray)
    dropped: int = 0
    checked: bool = False


def _accepts(path: Path) -> bool:
    """True si ya hay un hub vivo en `path` (sonda con respuesta)."""
    return net.hub_alive(path)


class Hub:
    """Bucle del hub. `run()` bloquea hasta que se va el último peer."""

    def __init__(
        self,
        path: Path | str,
        *,
        log_path: Path | str | None = None,
        idle_timeout: float = net.HUB_IDLE_SECONDS,
        max_outbox: int = MAX_OUTBOX,
        selector_factory=selectors.DefaultSelector,
    ) -> None:
        self.path = Path(path)
        self.log_path = (
            Path(log_path)
            if log_path is not None
            else self.path.parent / "hub.log"
        )
        self.idle_timeout = idle_timeout
        self.max_outbox = max_outbox
        self.selector_factory = selector_factory
        self.peers: dict[socket.socket, Peer] = {}
        self._selector = None
        self._server: socket.socket | None = None
        self._log_handle = None
        self._ever_peer = False
        self._ever_real_peer = False

    # -- registro ---------------------------------------------------------

    def _log(self, message: str) -> None:
        if self._log_handle is None:
            return
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
        try:
            self._log_handle.write(f"{stamp} {message}\n")
            self._log_handle.flush()
        except OSError:
            pass

    def open_log(self) -> None:
        """Abre `hub.log`; si no se puede, el hub sigue sin registro."""
        try:
            self.log_path.parent.mkdir(
                parents=True, exist_ok=True, mode=_DIR_MODE
            )
            self._log_handle = self.log_path.open("a", encoding="utf-8")
        except OSError:
            self._log_handle = None

    # -- peers ------------------------------------------------------------

    def _want_write(self, peer: Peer) -> None:
        events = selectors.EVENT_READ
        if peer.outbuf:
            events |= selectors.EVENT_WRITE
        try:
            self._selector.modify(peer.sock, events, peer)
        except (KeyError, ValueError, OSError):
            pass

    def _drop(self, peer: Peer, reason: str = "") -> None:
        try:
            self._selector.unregister(peer.sock)
        except (KeyError, ValueError, OSError):
            pass
        self.peers.pop(peer.sock, None)
        try:
            peer.sock.close()
        except OSError:
            pass
        suffix = f": {reason}" if reason else ""
        self._log(
            f"peer fuera ({len(self.peers)}){suffix}"
        )

    def _accept_all(self) -> None:
        assert self._server is not None
        while True:
            try:
                conn, _ = self._server.accept()
            except BlockingIOError:
                return
            except OSError:
                return
            conn.setblocking(False)
            peer = Peer(conn)
            self.peers[conn] = peer
            self._selector.register(conn, selectors.EVENT_READ, peer)
            self._ever_peer = True
            self._log(f"peer conectado ({len(self.peers)})")

    def _broadcast(self, source: Peer, frame: bytes) -> None:
        payload = struct.pack("!L", len(frame)) + frame
        for other in list(self.peers.values()):
            if other is source:
                continue
            if len(other.outbuf) + len(payload) > self.max_outbox:
                other.dropped += 1
                self._log(
                    f"outbox lleno: trama descartada "
                    f"(peer con {other.dropped} descartes)"
                )
                continue
            other.outbuf += payload
            self._want_write(other)

    def _read(self, peer: Peer) -> None:
        try:
            data = peer.sock.recv(65536)
        except BlockingIOError:
            return
        except OSError as exc:
            self._drop(peer, str(exc))
            return
        if not data:
            self._drop(peer)
            return

        peer.inbuf += data
        if not peer.checked:
            raw = bytes(peer.inbuf)
            if len(raw) < len(net.PROBE_MAGIC) and net.PROBE_MAGIC.startswith(raw):
                return
            peer.checked = True
            if raw.startswith(net.PROBE_MAGIC):
                try:
                    peer.sock.sendall(net.PROBE_REPLY)
                except OSError:
                    pass
                self._drop(peer, "sonda")
                return
            self._ever_real_peer = True
        while len(peer.inbuf) >= 4:
            length = struct.unpack("!L", peer.inbuf[:4])[0]
            if not MIN_FRAME <= length <= MAX_FRAME:
                self._log(f"trama inválida {length}: peer desconectado")
                self._drop(peer, f"trama inválida {length}")
                return
            if len(peer.inbuf) < 4 + length:
                return
            frame = bytes(peer.inbuf[4:4 + length])
            del peer.inbuf[:4 + length]
            self._broadcast(peer, frame)

    def _write(self, peer: Peer) -> None:
        try:
            sent = peer.sock.send(peer.outbuf)
        except BlockingIOError:
            return
        except OSError as exc:
            self._drop(peer, str(exc))
            return
        if sent <= 0:
            return
        del peer.outbuf[:sent]
        self._want_write(peer)

    # -- bucle ------------------------------------------------------------

    def run(self) -> int:
        """Escucha hasta que no queden peers (o 10 s si nunca llegó ninguno)."""
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=_DIR_MODE)
        try:
            os.chmod(self.path.parent, _DIR_MODE)
        except OSError:
            pass
        if self.path.exists():
            if _accepts(self.path):
                print(
                    f"Error: ya hay un hub escuchando en {self.path}",
                    file=sys.stderr,
                )
                return 1
            try:
                self.path.unlink()
            except OSError as exc:
                print(
                    f"Error: no se pudo borrar el socket viejo {self.path}: "
                    f"{exc}",
                    file=sys.stderr,
                )
                return 1

        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(self.path))
        os.chmod(self.path, _SOCKET_MODE)
        server.listen(8)
        server.setblocking(False)
        self._server = server
        self.open_log()
        self._log(f"hub de {self.path.name} escuchando")

        self._selector = self.selector_factory()
        self._selector.register(server, selectors.EVENT_READ, None)
        started = time.monotonic()
        try:
            while True:
                now = time.monotonic()
                if not self.peers:
                    if self._ever_real_peer:
                        break
                    remaining = self.idle_timeout - (now - started)
                    if remaining <= 0:
                        self._log("sin peers: el hub se cierra")
                        break
                    timeout = min(POLL_SECONDS, remaining)
                else:
                    timeout = POLL_SECONDS
                for key, mask in self._selector.select(timeout=timeout):
                    if key.data is None:
                        self._accept_all()
                        continue
                    peer = key.data
                    if peer.sock not in self.peers:
                        continue
                    if mask & selectors.EVENT_READ:
                        self._read(peer)
                    if mask & selectors.EVENT_WRITE and peer.sock in self.peers:
                        self._write(peer)
        finally:
            for peer in list(self.peers.values()):
                self._drop(peer)
            try:
                self._selector.unregister(server)
            except (KeyError, ValueError, OSError):
                pass
            try:
                server.close()
            except OSError:
                pass
            try:
                self.path.unlink(missing_ok=True)
            except OSError:
                pass
            if self._log_handle is not None:
                try:
                    self._log_handle.close()
                except OSError:
                    pass
                self._log_handle = None
        return 0


def _raise_exit(_signum: int, _frame: object) -> None:
    raise SystemExit(0)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="vvm.hub", description="Hub L2 de un segmento VVM"
    )
    parser.add_argument("segment", help="segmento, p. ej. red1")
    args = parser.parse_args(argv)

    try:
        net.parse_net(f"lab:{args.segment}")
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    path = net.hub_socket_path(args.segment)
    if len(str(path)) > net.UNIX_SOCKET_MAX:
        print(
            "Error: el socket del segmento no cabe en un socket Unix "
            f"({len(str(path))} caracteres, máximo {net.UNIX_SOCKET_MAX})",
            file=sys.stderr,
        )
        return 2

    signal.signal(signal.SIGTERM, _raise_exit)
    signal.signal(signal.SIGINT, _raise_exit)
    return Hub(path).run()


if __name__ == "__main__":
    raise SystemExit(main())
