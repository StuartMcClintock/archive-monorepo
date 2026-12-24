"""Offline tests. Importing this package blocks internet sockets for the whole test process."""

from tests.support.guard import install

install()
