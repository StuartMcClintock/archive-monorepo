"""Refuse DNS lookups and IP connections so no test can reach a network by accident."""

from __future__ import annotations

import socket


class NetworkBlocked(BaseException):
    """BaseException, so production error handling cannot swallow an attempted connection."""


def _blocked(*args: object, **kwargs: object) -> None:
    raise NetworkBlocked("tests must not use the network")


def install() -> None:
    original = socket.socket.connect

    def connect(self: socket.socket, address: object) -> None:
        if self.family != socket.AF_UNIX:
            _blocked()
        original(self, address)  # type: ignore[arg-type]

    socket.socket.connect = connect  # type: ignore[method-assign,assignment]
    socket.socket.connect_ex = _blocked  # type: ignore[method-assign,assignment]
    socket.getaddrinfo = _blocked  # type: ignore[assignment]
    socket.create_connection = _blocked  # type: ignore[assignment]
