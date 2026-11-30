# Copyright (c) 2010, 2016 testtools developers. See LICENSE for details.

__all__ = [
    "NeedsTwistedTestCase",
]

from typing import TYPE_CHECKING

from testtools import TestCase

if TYPE_CHECKING:
    from types import ModuleType

    defer: ModuleType | None
else:
    try:
        from twisted.internet import defer
    except ImportError:
        defer = None


class NeedsTwistedTestCase(TestCase):
    def setUp(self):
        super().setUp()
        if defer is None:
            self.skipTest("Need Twisted to run")

    def make_listening_port(self, reactor):
        """Create reactor junk, closing its socket after the test finishes."""
        from twisted.internet.protocol import ServerFactory

        from testtools.twistedsupport._spinner import Spinner

        port = reactor.listenTCP(0, ServerFactory(), interface="127.0.0.1")
        # Removing a port from the reactor does not close it. Use a fresh
        # spinner so recorded junk cannot prevent this asynchronous cleanup.
        self.addCleanup(Spinner(reactor).run, 1, port.stopListening)
        return port
