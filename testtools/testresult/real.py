# Copyright (c) 2008-2015 testtools developers. See LICENSE for details.

"""Test results and related things."""

__all__ = [
    "ExtendedToOriginalDecorator",
    "ExtendedToStreamDecorator",
    "MultiTestResult",
    "ResourcedToStreamDecorator",
    "StreamFailFast",
    "StreamResult",
    "StreamSummary",
    "StreamTagger",
    "StreamToDict",
    "StreamToExtendedDecorator",
    "StreamToQueue",
    "Tagger",
    "TestControl",
    "TestResult",
    "TestResultDecorator",
    "ThreadsafeForwardingResult",
    "TimestampingStreamResult",
]

import datetime
import email.message
import math
import sys
import threading
import unittest
from collections.abc import Callable, Iterable, Sequence
from operator import methodcaller
from queue import Queue
from typing import (
    IO,
    TYPE_CHECKING,
    ClassVar,
    Protocol,
    TypeAlias,
    TypedDict,
    TypeVar,
)

if TYPE_CHECKING:
    from testtools.testcase import PlaceHolder

from testtools._types import ExcInfo, OptExcInfo
from testtools.content import (
    Content,
    TracebackContent,
    text_content,
)
from testtools.content_type import ContentType
from testtools.tags import TagContext


class _OnTestCallback(Protocol):
    """Protocol for the on_test callback in TestByTestResult."""

    def __call__(
        self,
        *,
        test: unittest.TestCase,
        status: str | None,
        start_time: datetime.datetime,
        stop_time: datetime.datetime | None,
        tags: set[str],
        details: "DetailsDict | None",
    ) -> None: ...


# Type for event dicts that go into the queue
class _StartStopEventDict(TypedDict):
    event: str  # "startTestRun" or "stopTestRun"
    result: "StreamResult"


class _StatusEventDict(TypedDict, total=False):
    event: str  # "status"
    test_id: str | None
    test_status: str | None
    test_tags: set[str] | None
    runnable: bool
    file_name: str | None
    file_bytes: bytes | None
    eof: bool
    mime_type: str | None
    route_code: str | None
    timestamp: datetime.datetime | None


EventDict: TypeAlias = _StartStopEventDict | _StatusEventDict

# Type for details dict (mapping from names to Content objects)
DetailsDict: TypeAlias = dict[str, Content]


# Type for test dict with test information
class TestDict(TypedDict):
    id: str
    tags: set[str]
    details: DetailsDict
    status: str
    timestamps: list[datetime.datetime | None]


# Protocol for test resources with an id() method
class TestResourceProtocol(Protocol):
    def id(self) -> str: ...


# PlaceHolder is imported at runtime in to_test_case() to avoid circular import

# From http://docs.python.org/library/datetime.html
_ZERO = datetime.timedelta(0)


class UTC(datetime.tzinfo):
    """UTC"""

    def utcoffset(self, dt: datetime.datetime | None) -> datetime.timedelta:
        return _ZERO

    def tzname(self, dt: datetime.datetime | None) -> str:
        return "UTC"

    def dst(self, dt: datetime.datetime | None) -> datetime.timedelta:
        return _ZERO


utc = UTC()


class TestResult(unittest.TestResult):
    """Subclass of unittest.TestResult extending the protocol for flexibility.

    This test result supports an experimental protocol for providing additional
    data to in test outcomes. All the outcome methods take an optional dict
    'details'. If supplied any other detail parameters like 'err' or 'reason'
    should not be provided. The details dict is a mapping from names to
    MIME content objects (see testtools.content). This permits attaching
    tracebacks, log files, or even large objects like databases that were
    part of the test fixture. Until this API is accepted into upstream
    Python it is considered experimental: it may be replaced at any point
    by a newer version more in line with upstream Python. Compatibility would
    be aimed for in this case, but may not be possible.

    :ivar skip_reasons: A dict of skip-reasons -> list of tests. See addSkip.
    """

    def __init__(self, failfast: bool = False, tb_locals: bool = False) -> None:
        # startTestRun resets all attributes, and older clients don't know to
        # call startTestRun, so it is called once here.
        # Because subclasses may reasonably not expect this, we call the
        # specific version we want to run.
        self.failfast = failfast
        self.tb_locals = tb_locals
        TestResult.startTestRun(self)

    def addExpectedFailure(
        self,
        test: unittest.TestCase,
        err: OptExcInfo = (None, None, None),
        details: DetailsDict | None = None,
    ) -> None:
        """Called when a test has failed in an expected manner.

        Like with addSuccess and addError, testStopped should still be called.

        :param test: The test that has been skipped.
        :param err: The exc_info of the error that was raised.
        :return: None
        """
        # This is the python 2.7 implementation
        self.expectedFailures.append(
            (test, self._err_details_to_string(test, err, details))
        )

    def addError(
        self,
        test: unittest.TestCase,
        err: OptExcInfo | None = None,
        details: DetailsDict | None = None,
    ) -> None:
        """Called when an error has occurred. 'err' is a tuple of values as
        returned by sys.exc_info().

        :param details: Alternative way to supply details about the outcome.
            see the class docstring for more information.

        Note: This extends unittest.TestResult by making err optional and
            adding details parameter.
        """
        self.errors.append((test, self._err_details_to_string(test, err, details)))  # type: ignore[arg-type]
        if self.failfast:
            self.stop()

    def addFailure(
        self,
        test: unittest.TestCase,
        err: OptExcInfo | None = None,
        details: DetailsDict | None = None,
    ) -> None:
        """Called when an error has occurred. 'err' is a tuple of values as
        returned by sys.exc_info().

        :param details: Alternative way to supply details about the outcome.
            see the class docstring for more information.

        Note: This extends unittest.TestResult by making err optional and
            adding details parameter.
        """
        self.failures.append((test, self._err_details_to_string(test, err, details)))  # type: ignore[arg-type]
        if self.failfast:
            self.stop()

    def addSkip(
        self,
        test: unittest.TestCase,
        reason: str | None = None,
        details: DetailsDict | None = None,
    ) -> None:
        """Called when a test has been skipped rather than running.

        Like with addSuccess and addError, testStopped should still be called.

        This must be called by the TestCase. 'addError' and 'addFailure' will
        not call addSkip, since they have no assumptions about the kind of
        errors that a test can raise.

        :param test: The test that has been skipped.
        :param reason: The reason for the test being skipped. For instance,
            u"pyGL is not available".
        :param details: Alternative way to supply details about the outcome.
            see the class docstring for more information.
        :return: None
        """
        if reason is None:
            assert details is not None
            reason_content = details.get("reason")
            if reason_content is None:
                reason = "No reason given"
            else:
                reason = reason_content.as_text()
        skip_list = self.skip_reasons.setdefault(reason, [])
        skip_list.append(test)

    def addSuccess(
        self, test: unittest.TestCase, details: DetailsDict | None = None
    ) -> None:
        """Called when a test succeeded."""

    def addUnexpectedSuccess(
        self, test: unittest.TestCase, details: DetailsDict | None = None
    ) -> None:
        """Called when a test was expected to fail, but succeed."""
        self.unexpectedSuccesses.append(test)
        if self.failfast:
            self.stop()

    def addDuration(self, test: unittest.TestCase, duration: float) -> None:
        """Called to add a test duration.

        :param test: The test that completed.
        :param duration: The duration of the test as a float in seconds.
        """
        self.collectedDurations.append((test, duration))

    def wasSuccessful(self) -> bool:
        """Has this result been successful so far?

        If there have been any errors, failures or unexpected successes,
        return False.  Otherwise, return True.

        Note: This differs from standard unittest in that we consider
        unexpected successes to be equivalent to failures, rather than
        successes.
        """
        return not (self.errors or self.failures or self.unexpectedSuccesses)

    def _err_details_to_string(
        self,
        test: unittest.TestCase,
        err: OptExcInfo = (None, None, None),
        details: DetailsDict | None = None,
    ) -> str:
        """Convert an error in exc_info form or a contents dict to a string."""
        if err != (None, None, None) and err is not None:
            return TracebackContent(err, test, capture_locals=self.tb_locals).as_text()
        assert details is not None
        return _details_to_str(details, special="traceback")

    def _exc_info_to_unicode(self, err: ExcInfo, test: unittest.TestCase) -> str:
        # Deprecated.  Only present because subunit upcalls to it.  See
        # <https://bugs.launchpad.net/testtools/+bug/929063>.
        return TracebackContent(err, test).as_text()

    def _now(self) -> datetime.datetime:
        """Return the current 'test time'.

        If the time() method has not been called, this is equivalent to
        datetime.now(), otherwise its the last supplied datestamp given to the
        time() method.
        """
        if self.__now is None:
            return datetime.datetime.now(utc)
        else:
            return self.__now

    def startTestRun(self) -> None:
        """Called before a test run starts.

        New in Python 2.7. The testtools version resets the result to a
        pristine condition ready for use in another test run.  Note that this
        is different from Python 2.7's startTestRun, which does nothing.
        """
        # failfast and tb_locals are reset by the super __init__, so save them.
        failfast = self.failfast
        tb_locals = self.tb_locals
        super().__init__()
        self.skip_reasons: dict[str, list[unittest.TestCase]] = {}
        self.__now: datetime.datetime | None = None
        self._tags = TagContext()
        # -- Start: As per python 2.7 --
        self.expectedFailures: list[tuple[unittest.TestCase, str]] = []
        self.unexpectedSuccesses: list[unittest.TestCase] = []
        self.failfast = failfast
        # -- End:   As per python 2.7 --
        self.tb_locals = tb_locals
        # -- Python 3.12
        self.collectedDurations: list[tuple[unittest.TestCase, float]] = []

    def stopTestRun(self) -> None:
        """Called after a test run completes

        New in python 2.7
        """

    def startTest(self, test: unittest.TestCase) -> None:
        super().startTest(test)
        self._tags = TagContext(self._tags)

    def stopTest(self, test: unittest.TestCase) -> None:
        # NOTE: In Python 3.12.1 skipped tests may not call startTest()
        if self._tags is not None and self._tags.parent is not None:
            self._tags = self._tags.parent
        super().stopTest(test)

    @property
    def current_tags(self) -> set[str]:
        """The currently set tags."""
        return self._tags.get_current_tags()

    def tags(self, new_tags: Iterable[str], gone_tags: Iterable[str]) -> None:
        """Add and remove tags from the test.

        :param new_tags: A set of tags to be added to the stream.
        :param gone_tags: A set of tags to be removed from the stream.
        """
        self._tags.change_tags(new_tags, gone_tags)

    def time(self, a_datetime: datetime.datetime | None) -> None:
        """Provide a timestamp to represent the current time.

        This is useful when test activity is time delayed, or happening
        concurrently and getting the system time between API calls will not
        accurately represent the duration of tests (or the whole run).

        Calling time() sets the datetime used by the TestResult object.
        Time is permitted to go backwards when using this call.

        :param a_datetime: A datetime.datetime object with TZ information or
            None to reset the TestResult to gathering time from the system.
        """
        self.__now = a_datetime

    def done(self) -> None:
        """Called when the test runner is done.

        deprecated in favour of stopTestRun.
        """


"""Interim states:

* None - no particular status is being reported, or status being reported is
  not associated with a test (e.g. when reporting on stdout / stderr chatter).

* inprogress - the test is currently running. Emitted by tests when they start
  running and at any intermediary point they might choose to indicate their
  continual operation.
"""
INTERIM_STATES = frozenset([None, "inprogress"])

"""Final states:

* exists - the test exists. This is used when a test is not being executed.
  Typically this is when querying what tests could be run in a test run (which
  is useful for selecting tests to run).

* xfail - the test failed but that was expected. This is purely informative -
  the test is not considered to be a failure.

* uxsuccess - the test passed but was expected to fail. The test will be
  considered a failure.

* success - the test has finished without error.

* fail - the test failed (or errored). The test will be considered a failure.

* skip - the test was selected to run but chose to be skipped. e.g. a test
  dependency was missing. This is purely informative: the test is not
  considered to be a failure.

* unknown - we don't know what state the test is in
"""
FINAL_STATES = frozenset(
    ["exists", "xfail", "uxsuccess", "success", "fail", "skip", "unknown"]
)


STATES = INTERIM_STATES | FINAL_STATES


class StreamResult:
    """A test result for reporting the activity of a test run.

    Typical use

      >>> result = StreamResult()
      >>> result.startTestRun()
      >>> try:
      ...     case.run(result)
      ... finally:
      ...     result.stopTestRun()

    The case object will be either a TestCase or a TestSuite, and
    generally make a sequence of calls like::

      >>> result.status(self.id(), 'inprogress')
      >>> result.status(self.id(), 'success')

    General concepts

    StreamResult is built to process events that are emitted by tests during a
    test run or test enumeration. The test run may be running concurrently, and
    even be spread out across multiple machines.

    All events are timestamped to prevent network buffering or scheduling
    latency causing false timing reports. Timestamps are datetime objects in
    the UTC timezone.

    A route_code is a unicode string that identifies where a particular test
    run. This is optional in the API but very useful when multiplexing multiple
    streams together as it allows identification of interactions between tests
    that were run on the same hardware or in the same test process. Generally
    actual tests never need to bother with this - it is added and processed
    by StreamResult's that do multiplexing / run analysis. route_codes are
    also used to route stdin back to pdb instances.

    The StreamResult base class does no accounting or processing, rather it
    just provides an empty implementation of every method, suitable for use
    as a base class regardless of intent.
    """

    def startTestRun(self) -> None:
        """Start a test run.

        This will prepare the test result to process results (which might imply
        connecting to a database or remote machine).
        """

    def stopTestRun(self) -> None:
        """Stop a test run.

        This informs the result that no more test updates will be received. At
        this point any test ids that have started and not completed can be
        considered failed-or-hung.
        """

    def status(
        self,
        test_id: str | None = None,
        test_status: str | None = None,
        test_tags: set[str] | None = None,
        runnable: bool = True,
        file_name: str | None = None,
        file_bytes: bytes | None = None,
        eof: bool = False,
        mime_type: str | None = None,
        route_code: str | None = None,
        timestamp: datetime.datetime | None = None,
    ) -> None:
        """Inform the result about a test status.

        :param test_id: The test whose status is being reported. None to
            report status about the test run as a whole.
        :param test_status: The status for the test. There are two sorts of
            status - interim and final status events. As many interim events
            can be generated as desired, but only one final event. After a
            final status event any further file or status events from the
            same test_id+route_code may be discarded or associated with a new
            test by the StreamResult. (But no exception will be thrown).

            Interim states:
              * None - no particular status is being reported, or status being
                reported is not associated with a test (e.g. when reporting on
                stdout / stderr chatter).
              * inprogress - the test is currently running. Emitted by tests
                when they start running and at any intermediary point they
                might choose to indicate their continual operation.

            Final states:
              * exists - the test exists. This is used when a test is not being
                executed. Typically this is when querying what tests could be
                run in a test run (which is useful for selecting tests to run).
              * xfail - the test failed but that was expected. This is purely
                informative - the test is not considered to be a failure.
              * uxsuccess - the test passed but was expected to fail. The test
                will be considered a failure.
              * success - the test has finished without error.
              * fail - the test failed (or errored). The test will be
                considered a failure.
              * skip - the test was selected to run but chose to be skipped.
                e.g. a test dependency was missing. This is purely informative-
                the test is not considered to be a failure.

        :param test_tags: Optional set of tags to apply to the test. Tags
            have no intrinsic meaning - that is up to the test author.
        :param runnable: Allows status reports to mark that they are for
            tests which are not able to be explicitly run. For instance,
            subtests will report themselves as non-runnable.
        :param file_name: The name for the file_bytes. Any unicode string may
            be used. While there is no semantic value attached to the name
            of any attachment, the names 'stdout' and 'stderr' and 'traceback'
            are recommended for use only for output sent to stdout, stderr and
            tracebacks of exceptions. When file_name is supplied, file_bytes
            must be a bytes instance.
        :param file_bytes: A bytes object containing content for the named
            file. This can just be a single chunk of the file - emitting
            another file event with more later. Must be None unleses a
            file_name is supplied.
        :param eof: True if this chunk is the last chunk of the file, any
            additional chunks with the same name should be treated as an error
            and discarded. Ignored unless file_name has been supplied.
        :param mime_type: An optional MIME type for the file. stdout and
            stderr will generally be "text/plain; charset=utf8". If None,
            defaults to application/octet-stream. Ignored unless file_name
            has been supplied.
        """


_T = TypeVar("_T")


def _strict_map(function: Callable[..., _T], *sequences: Sequence[object]) -> list[_T]:
    return list(map(function, *sequences))


class CopyStreamResult(StreamResult):
    """Copies all event it receives to multiple results.

    This provides an easy facility for combining multiple StreamResults.

    For TestResult the equivalent class was ``MultiTestResult``.
    """

    def __init__(self, targets: list[StreamResult]) -> None:
        super().__init__()
        self.targets = targets

    def startTestRun(self) -> None:
        super().startTestRun()
        _strict_map(methodcaller("startTestRun"), self.targets)

    def stopTestRun(self) -> None:
        super().stopTestRun()
        _strict_map(methodcaller("stopTestRun"), self.targets)

    def status(
        self,
        test_id: str | None = None,
        test_status: str | None = None,
        test_tags: set[str] | None = None,
        runnable: bool = True,
        file_name: str | None = None,
        file_bytes: bytes | None = None,
        eof: bool = False,
        mime_type: str | None = None,
        route_code: str | None = None,
        timestamp: datetime.datetime | None = None,
    ) -> None:
        super().status(
            test_id=test_id,
            test_status=test_status,
            test_tags=test_tags,
            runnable=runnable,
            file_name=file_name,
            file_bytes=file_bytes,
            eof=eof,
            mime_type=mime_type,
            route_code=route_code,
            timestamp=timestamp,
        )
        _strict_map(
            methodcaller(
                "status",
                test_id=test_id,
                test_status=test_status,
                test_tags=test_tags,
                runnable=runnable,
                file_name=file_name,
                file_bytes=file_bytes,
                eof=eof,
                mime_type=mime_type,
                route_code=route_code,
                timestamp=timestamp,
            ),
            self.targets,
        )


class StreamFailFast(StreamResult):
    """Call the supplied callback if an error is seen in a stream.

    An example callback::

       def do_something():
           pass
    """

    def __init__(self, on_error: Callable[[], None]) -> None:
        self.on_error = on_error

    def status(
        self,
        test_id: str | None = None,
        test_status: str | None = None,
        test_tags: set[str] | None = None,
        runnable: bool = True,
        file_name: str | None = None,
        file_bytes: bytes | None = None,
        eof: bool = False,
        mime_type: str | None = None,
        route_code: str | None = None,
        timestamp: datetime.datetime | None = None,
    ) -> None:
        if test_status in ("uxsuccess", "fail"):
            self.on_error()


class StreamResultRouter(StreamResult):
    """A StreamResult that routes events.

    StreamResultRouter forwards received events to another StreamResult object,
    selected by a dynamic forwarding policy. Events where no destination is
    found are forwarded to the fallback StreamResult, or an error is raised.

    Typical use is to construct a router with a fallback and then either
    create up front mapping rules, or create them as-needed from the fallback
    handler::

      >>> router = StreamResultRouter()
      >>> sink = doubles.StreamResult()
      >>> router.add_rule(sink, 'route_code_prefix', route_prefix='0',
      ...     consume_route=True)
      >>> router.status(
      ...     test_id='foo', route_code='0/1', test_status='uxsuccess')

    StreamResultRouter has no buffering.

    When adding routes (and for the fallback) whether to call startTestRun and
    stopTestRun or to not call them is controllable by passing
    'do_start_stop_run'. The default is to call them for the fallback only.
    If a route is added after startTestRun has been called, and
    do_start_stop_run is True then startTestRun is called immediately on the
    new route sink.

    There is no a-priori defined lookup order for routes: if they are ambiguous
    the behaviour is undefined. Only a single route is chosen for any event.
    """

    _policies: ClassVar[dict[str, Callable[..., None]]] = {}

    def __init__(
        self, fallback: StreamResult | None = None, do_start_stop_run: bool = True
    ) -> None:
        """Construct a StreamResultRouter with optional fallback.

        :param fallback: A StreamResult to forward events to when no route
            exists for them.
        :param do_start_stop_run: If False do not pass startTestRun and
            stopTestRun onto the fallback.
        """
        self.fallback = fallback
        self._route_code_prefixes: dict[str, tuple[StreamResult, bool]] = {}
        self._test_ids: dict[str | None, StreamResult] = {}
        # Records sinks that should have do_start_stop_run called on them.
        self._sinks: list[StreamResult] = []
        if do_start_stop_run and fallback:
            self._sinks.append(fallback)
        self._in_run = False

    def startTestRun(self) -> None:
        super().startTestRun()
        for sink in self._sinks:
            sink.startTestRun()
        self._in_run = True

    def stopTestRun(self) -> None:
        super().stopTestRun()
        for sink in self._sinks:
            sink.stopTestRun()
        self._in_run = False

    def status(
        self,
        test_id: str | None = None,
        test_status: str | None = None,
        test_tags: set[str] | None = None,
        runnable: bool = True,
        file_name: str | None = None,
        file_bytes: bytes | None = None,
        eof: bool = False,
        mime_type: str | None = None,
        route_code: str | None = None,
        timestamp: datetime.datetime | None = None,
    ) -> None:
        # route_code and test_id are already available as parameters
        target: StreamResult | None
        if route_code is not None:
            prefix = route_code.split("/")[0]
        else:
            prefix = None
        if prefix in self._route_code_prefixes:
            target, consume_route = self._route_code_prefixes[prefix]
            if route_code is not None and consume_route:
                route_code = route_code[len(prefix) + 1 :]
                if not route_code:
                    route_code = None
                # Update route_code for forwarding
        elif test_id in self._test_ids:
            target = self._test_ids[test_id]
        else:
            target = self.fallback
        if target is None:
            raise Exception(
                f"No route found for test_id={test_id!r}, route_code={route_code!r}"
            )
        target.status(
            test_id=test_id,
            test_status=test_status,
            test_tags=test_tags,
            runnable=runnable,
            file_name=file_name,
            file_bytes=file_bytes,
            eof=eof,
            mime_type=mime_type,
            route_code=route_code,
            timestamp=timestamp,
        )

    def add_rule(
        self,
        sink: StreamResult,
        policy: str,
        do_start_stop_run: bool = False,
        **policy_args: object,
    ) -> None:
        """Add a rule to route events to sink when they match a given policy.

        :param sink: A StreamResult to receive events.
        :param policy: A routing policy. Valid policies are
            'route_code_prefix' and 'test_id'.
        :param do_start_stop_run: If True then startTestRun and stopTestRun
            events will be passed onto this sink.

        :raises: ValueError if the policy is unknown
        :raises: TypeError if the policy is given arguments it cannot handle.

        ``route_code_prefix`` routes events based on a prefix of the route
        code in the event. It takes a ``route_prefix`` argument to match on
        (e.g. '0') and a ``consume_route`` argument, which, if True, removes
        the prefix from the ``route_code`` when forwarding events.

        ``test_id`` routes events based on the test id.  It takes a single
        argument, ``test_id``.  Use ``None`` to select non-test events.
        """
        policy_method = StreamResultRouter._policies.get(policy, None)
        if not policy_method:
            raise ValueError(f"bad policy {policy!r}")
        policy_method(self, sink, **policy_args)
        if do_start_stop_run:
            self._sinks.append(sink)
        if self._in_run:
            sink.startTestRun()

    def _map_route_code_prefix(
        self, sink: StreamResult, route_prefix: str, consume_route: bool = False
    ) -> None:
        if "/" in route_prefix:
            raise TypeError(f"{route_prefix!r} is more than one route step long")
        self._route_code_prefixes[route_prefix] = (sink, consume_route)

    _policies["route_code_prefix"] = _map_route_code_prefix

    def _map_test_id(self, sink: StreamResult, test_id: str | None) -> None:
        self._test_ids[test_id] = sink

    _policies["test_id"] = _map_test_id


class StreamTagger(CopyStreamResult):
    """Adds or discards tags from StreamResult events."""

    def __init__(
        self,
        targets: list[StreamResult],
        add: Iterable[str] | None = None,
        discard: Iterable[str] | None = None,
    ) -> None:
        """Create a StreamTagger.

        :param targets: A list of targets to forward events onto.
        :param add: Either None or an iterable of tags to add to each event.
        :param discard: Either None or an iterable of tags to discard from each
            event.
        """
        super().__init__(targets)
        self.add = frozenset(add or ())
        self.discard = frozenset(discard or ())

    def status(
        self,
        test_id: str | None = None,
        test_status: str | None = None,
        test_tags: set[str] | None = None,
        runnable: bool = True,
        file_name: str | None = None,
        file_bytes: bytes | None = None,
        eof: bool = False,
        mime_type: str | None = None,
        route_code: str | None = None,
        timestamp: datetime.datetime | None = None,
    ) -> None:
        tags = test_tags or set()
        tags.update(self.add)
        tags.difference_update(self.discard)
        super().status(
            test_id=test_id,
            test_status=test_status,
            test_tags=tags or None,
            runnable=runnable,
            file_name=file_name,
            file_bytes=file_bytes,
            eof=eof,
            mime_type=mime_type,
            route_code=route_code,
            timestamp=timestamp,
        )


class _TestRecord:
    """Representation of a test."""

    def __init__(
        self,
        id: str,
        tags: set[str],
        details: dict[str, Content],
        status: str,
        timestamps: tuple[datetime.datetime | None, datetime.datetime | None],
    ) -> None:
        # The test id.
        self.id = id

        # Tags for the test.
        self.tags = tags

        # File attachments.
        self.details = details

        # One of the StreamResult status codes.
        self.status = status

        # Pair of timestamps (x, y).
        # x is the first timestamp we received for this test, y is the one that
        # triggered the notification. y can be None if the test hanged.
        self.timestamps = timestamps

    @classmethod
    def create(cls, test_id: str, timestamp: datetime.datetime | None) -> "_TestRecord":
        return cls(
            id=test_id,
            tags=set(),
            details={},
            status="unknown",
            timestamps=(timestamp, None),
        )

    def set(
        self,
        attr_name: str | None = None,
        attr_value: (
            str
            | set[str]
            | dict[str, Content]
            | tuple[datetime.datetime | None, datetime.datetime | None]
            | None
        ) = None,
        *,
        timestamps: tuple[datetime.datetime | None, datetime.datetime | None]
        | None = None,
        status: str | None = None,
        tags: set[str] | None = None,
        details: dict[str, Content] | None = None,
    ) -> "_TestRecord":
        if attr_name is not None:
            setattr(self, attr_name, attr_value)
        if timestamps is not None:
            self.timestamps = timestamps
        if status is not None:
            self.status = status
        if tags is not None:
            self.tags = tags
        if details is not None:
            self.details = details
        return self

    def transform(self, data: list[str], value: Content) -> "_TestRecord":
        getattr(self, data[0])[data[1]] = value
        return self

    def to_dict(self) -> TestDict:
        """Convert record into a "test dict".

        A "test dict" is a concept used in other parts of the code-base. It
        has the following keys:

        * id: the test id.
        * tags: The tags for the test. A set of unicode strings.
        * details: A dict of file attachments - ``testtools.content.Content``
          objects.
        * status: One of the StreamResult status codes (including inprogress)
          or 'unknown' (used if only file events for a test were received...)
        * timestamps: A pair of timestamps - the first one received with this
          test id, and the one in the event that triggered the notification.
          Hung tests have a None for the second end event. Timestamps are not
          compared - their ordering is purely order received in the stream.
        """
        return {
            "id": self.id,
            "tags": self.tags,
            "details": self.details,
            "status": self.status,
            "timestamps": list(self.timestamps),
        }

    def got_timestamp(self, timestamp: datetime.datetime | None) -> "_TestRecord":
        """Called when we receive a timestamp.

        This will always update the second element of the 'timestamps' tuple.
        It doesn't compare timestamps at all.
        """
        return self.set(timestamps=(self.timestamps[0], timestamp))

    def got_file(
        self, file_name: str, file_bytes: bytes, mime_type: str | None = None
    ) -> "_TestRecord":
        """Called when we receive file information.

        ``mime_type`` is only used when this is the first time we've seen data
        from this file.
        """
        if file_name in self.details:
            case = self
        else:
            content_type = _make_content_type(mime_type)
            content_bytes: list[bytes] = []
            case = self.transform(
                ["details", file_name], Content(content_type, lambda: content_bytes)
            )

        # _get_bytes() returns the list we created in the lambda above
        bytes_list = case.details[file_name]._get_bytes()
        assert isinstance(bytes_list, list)
        bytes_list.append(file_bytes)
        return case

    def to_test_case(self) -> "PlaceHolder":
        """Convert into a TestCase object.

        :return: A PlaceHolder test object.
        """
        # Circular import.
        from testtools.testcase import PlaceHolder

        outcome = _status_map[self.status]
        return PlaceHolder(
            self.id,
            outcome=outcome,
            details=self.details,
            tags=frozenset(self.tags),
            timestamps=self.timestamps,
        )


def _make_content_type(mime_type: str | None = None) -> ContentType:
    """Return ContentType for a given mime type.

    testtools was emitting a bad encoding, and this works around it.
    Unfortunately, is also loses data - probably want to drop this in a few
    releases.

    Based on mimeparse.py by Joe Gregorio (MIT License).

    https://github.com/conneg/mimeparse/blob/master/mimeparse.py
    """
    # XXX: Not sure what release this was added, so "in a few releases" is
    # unactionable.
    if mime_type is None:
        mime_type = "application/octet-stream"

    msg = email.message.EmailMessage()
    msg["content-type"] = mime_type

    full_type, parameters = msg.get_content_type(), dict(msg["content-type"].params)
    # Ensure any wildcards are valid.
    if full_type == "*":
        full_type = "*/*"

    type_parts = full_type.split("/") if "/" in full_type else None
    if not type_parts or len(type_parts) > 2:
        raise Exception(f"Can't parse type '{full_type}'")

    primary_type, sub_type = type_parts
    primary_type = primary_type.strip()
    sub_type = sub_type.strip()

    if "charset" in parameters:
        if "," in parameters["charset"]:
            parameters["charset"] = parameters["charset"][
                : parameters["charset"].find(",")
            ]

    return ContentType(primary_type, sub_type, parameters)


_status_map = {
    "inprogress": "addFailure",
    "unknown": "addFailure",
    "success": "addSuccess",
    "skip": "addSkip",
    "fail": "addFailure",
    "xfail": "addExpectedFailure",
    "uxsuccess": "addUnexpectedSuccess",
}


class _StreamToTestRecord(StreamResult):
    """A specialised StreamResult that emits a callback as tests complete.

    Top level file attachments are simply discarded. Hung tests are detected
    by stopTestRun and notified there and then.

    The callback is passed a ``_TestRecord`` object.

    Only the most recent tags observed in the stream are reported.
    """

    def __init__(self, on_test: Callable[[_TestRecord], None]) -> None:
        """Create a _StreamToTestRecord calling on_test on test completions.

        :param on_test: A callback that accepts one parameter:
            a ``_TestRecord`` object describing a test.
        """
        super().__init__()
        self.on_test = on_test

    def startTestRun(self) -> None:
        super().startTestRun()
        self._inprogress: dict[tuple[str, str | None], _TestRecord] = {}

    def status(
        self,
        test_id: str | None = None,
        test_status: str | None = None,
        test_tags: set[str] | None = None,
        runnable: bool = True,
        file_name: str | None = None,
        file_bytes: bytes | None = None,
        eof: bool = False,
        mime_type: str | None = None,
        route_code: str | None = None,
        timestamp: datetime.datetime | None = None,
    ) -> None:
        super().status(
            test_id,
            test_status,
            test_tags=test_tags,
            runnable=runnable,
            file_name=file_name,
            file_bytes=file_bytes,
            eof=eof,
            mime_type=mime_type,
            route_code=route_code,
            timestamp=timestamp,
        )

        key = self._ensure_key(test_id, route_code, timestamp)
        if not key:
            return

        # update fields
        self._inprogress[key] = self._update_case(
            self._inprogress[key],
            test_status,
            test_tags,
            file_name,
            file_bytes,
            mime_type,
            timestamp,
        )

        # notify completed tests.
        if test_status not in INTERIM_STATES:
            self.on_test(self._inprogress.pop(key))

    def _update_case(
        self,
        case: _TestRecord,
        test_status: str | None = None,
        test_tags: set[str] | None = None,
        file_name: str | None = None,
        file_bytes: bytes | None = None,
        mime_type: str | None = None,
        timestamp: datetime.datetime | None = None,
    ) -> _TestRecord:
        if test_status is not None:
            case = case.set(status=test_status)

        case = case.got_timestamp(timestamp)

        if file_name is not None and file_bytes:
            case = case.got_file(file_name, file_bytes, mime_type)

        if test_tags is not None:
            case = case.set("tags", test_tags)

        return case

    def stopTestRun(self) -> None:
        super().stopTestRun()
        while self._inprogress:
            case = self._inprogress.popitem()[1]
            self.on_test(case.got_timestamp(None))

    def _ensure_key(
        self,
        test_id: str | None,
        route_code: str | None,
        timestamp: datetime.datetime | None,
    ) -> tuple[str, str | None] | None:
        if test_id is None:
            return None
        key = (test_id, route_code)
        if key not in self._inprogress:
            self._inprogress[key] = _TestRecord.create(test_id, timestamp)
        return key


class StreamToDict(StreamResult):
    """A specialised StreamResult that emits a callback as tests complete.

    Top level file attachments are simply discarded. Hung tests are detected
    by stopTestRun and notified there and then.

    The callback is passed a dict with the following keys:

      * id: the test id.
      * tags: The tags for the test. A set of unicode strings.
      * details: A dict of file attachments - ``testtools.content.Content``
        objects.
      * status: One of the StreamResult status codes (including inprogress) or
        'unknown' (used if only file events for a test were received...)
      * timestamps: A pair of timestamps - the first one received with this
        test id, and the one in the event that triggered the notification.
        Hung tests have a None for the second end event. Timestamps are not
        compared - their ordering is purely order received in the stream.

    Only the most recent tags observed in the stream are reported.
    """

    # XXX: This could actually be replaced by a very simple function.
    # Unfortunately, subclassing is a supported API.

    # XXX: Alternative simplification is to extract a StreamAdapter base
    # class, and have this inherit from that.

    def __init__(self, on_test: Callable[[TestDict], None]) -> None:
        """Create a _StreamToTestRecord calling on_test on test completions.

        :param on_test: A callback that accepts one parameter:
            a dictionary describing a test.
        """
        super().__init__()
        self._hook = _StreamToTestRecord(self._handle_test)
        # XXX: Not clear whether its part of the supported interface for
        # self.on_test to be the passed-in on_test. If not, we could reduce
        # the boilerplate by subclassing _StreamToTestRecord.
        self.on_test = on_test

    def _handle_test(self, test_record: _TestRecord) -> None:
        self.on_test(test_record.to_dict())

    def startTestRun(self) -> None:
        super().startTestRun()
        self._hook.startTestRun()

    def status(
        self,
        test_id: str | None = None,
        test_status: str | None = None,
        test_tags: set[str] | None = None,
        runnable: bool = True,
        file_name: str | None = None,
        file_bytes: bytes | None = None,
        eof: bool = False,
        mime_type: str | None = None,
        route_code: str | None = None,
        timestamp: datetime.datetime | None = None,
    ) -> None:
        super().status(
            test_id=test_id,
            test_status=test_status,
            test_tags=test_tags,
            runnable=runnable,
            file_name=file_name,
            file_bytes=file_bytes,
            eof=eof,
            mime_type=mime_type,
            route_code=route_code,
            timestamp=timestamp,
        )
        self._hook.status(
            test_id=test_id,
            test_status=test_status,
            test_tags=test_tags,
            runnable=runnable,
            file_name=file_name,
            file_bytes=file_bytes,
            eof=eof,
            mime_type=mime_type,
            route_code=route_code,
            timestamp=timestamp,
        )

    def stopTestRun(self) -> None:
        super().stopTestRun()
        self._hook.stopTestRun()


def test_dict_to_case(test_dict: TestDict) -> "PlaceHolder":
    """Convert a test dict into a TestCase object.

    :param test_dict: A test dict as generated by StreamToDict.
    :return: A PlaceHolder test object.
    """
    ts_list = test_dict["timestamps"]
    timestamps: tuple[datetime.datetime | None, datetime.datetime | None] = (
        ts_list[0] if len(ts_list) > 0 else None,
        ts_list[1] if len(ts_list) > 1 else None,
    )
    return _TestRecord(
        id=test_dict["id"],
        tags=test_dict["tags"],
        details=test_dict["details"],
        status=test_dict["status"],
        timestamps=timestamps,
    ).to_test_case()


class StreamSummary(StreamResult):
    """A specialised StreamResult that summarises a stream.

    The summary uses the same representation as the original
    unittest.TestResult contract, allowing it to be consumed by any test
    runner.
    """

    def __init__(self) -> None:
        super().__init__()
        self._hook = _StreamToTestRecord(self._gather_test)
        self._handle_status: dict[str, Callable[[_TestRecord], None]] = {
            "success": self._success,
            "skip": self._skip,
            "exists": self._exists,
            "fail": self._fail,
            "xfail": self._xfail,
            "uxsuccess": self._uxsuccess,
            "unknown": self._incomplete,
            "inprogress": self._incomplete,
        }

    def startTestRun(self) -> None:
        super().startTestRun()
        self.failures: list[tuple[PlaceHolder, str]] = []
        self.errors: list[tuple[PlaceHolder, str]] = []
        self.testsRun: int = 0
        self.skipped: list[tuple[PlaceHolder, str]] = []
        self.expectedFailures: list[tuple[PlaceHolder, str]] = []
        self.unexpectedSuccesses: list[PlaceHolder] = []
        self._hook.startTestRun()

    def status(
        self,
        test_id: str | None = None,
        test_status: str | None = None,
        test_tags: set[str] | None = None,
        runnable: bool = True,
        file_name: str | None = None,
        file_bytes: bytes | None = None,
        eof: bool = False,
        mime_type: str | None = None,
        route_code: str | None = None,
        timestamp: datetime.datetime | None = None,
    ) -> None:
        super().status(
            test_id=test_id,
            test_status=test_status,
            test_tags=test_tags,
            runnable=runnable,
            file_name=file_name,
            file_bytes=file_bytes,
            eof=eof,
            mime_type=mime_type,
            route_code=route_code,
            timestamp=timestamp,
        )
        self._hook.status(
            test_id=test_id,
            test_status=test_status,
            test_tags=test_tags,
            runnable=runnable,
            file_name=file_name,
            file_bytes=file_bytes,
            eof=eof,
            mime_type=mime_type,
            route_code=route_code,
            timestamp=timestamp,
        )

    def stopTestRun(self) -> None:
        super().stopTestRun()
        self._hook.stopTestRun()

    def wasSuccessful(self) -> bool:
        """Return False if any failure has occurred.

        Note that incomplete tests can only be detected when stopTestRun is
        called, so that should be called before checking wasSuccessful.
        """
        return not self.failures and not self.errors

    def _gather_test(self, test_record: _TestRecord) -> None:
        if test_record.status == "exists":
            return
        self.testsRun += 1
        self._handle_status[test_record.status](test_record)

    def _incomplete(self, test_record: _TestRecord) -> None:
        self.errors.append((test_record.to_test_case(), "Test did not complete"))

    def _success(self, test_record: _TestRecord) -> None:
        pass

    def _skip(self, test_record: _TestRecord) -> None:
        case = test_record.to_test_case()
        if "reason" not in case._details:
            reason = "Unknown"
        else:
            reason = case._details["reason"].as_text()
        self.skipped.append((case, reason))

    def _exists(self, test_record: _TestRecord) -> None:
        pass

    def _fail(self, test_record: _TestRecord) -> None:
        case = test_record.to_test_case()
        message = _details_to_str(case._details, special="traceback")
        self.errors.append((case, message))

    def _xfail(self, test_record: _TestRecord) -> None:
        case = test_record.to_test_case()
        message = _details_to_str(case._details, special="traceback")
        self.expectedFailures.append((case, message))

    def _uxsuccess(self, test_record: _TestRecord) -> None:
        case = test_record.to_test_case()
        case._outcome = "addUnexpectedSuccess"
        self.unexpectedSuccesses.append(case)


class TestControl:
    """Controls a running test run, allowing it to be interrupted.

    :ivar shouldStop: If True, tests should not run and should instead
        return immediately. Similarly a TestSuite should check this between
        each test and if set stop dispatching any new tests and return.
    """

    def __init__(self) -> None:
        super().__init__()
        self.shouldStop: bool = False

    def stop(self) -> None:
        """Indicate that tests should stop running."""
        self.shouldStop = True


class MultiTestResult(TestResult):
    """A test result that dispatches to many test results."""

    def __init__(self, *results: TestResult) -> None:
        # Setup _results first, as the base class __init__ assigns to failfast.
        self._results = list(map(ExtendedToOriginalDecorator, results))
        super().__init__()

    def __repr__(self) -> str:
        return "<{} ({})>".format(
            self.__class__.__name__, ", ".join(map(repr, self._results))
        )

    def _dispatch(
        self, message: str, *args: object, **kwargs: object
    ) -> tuple[object, ...]:
        return tuple(
            getattr(result, message)(*args, **kwargs) for result in self._results
        )

    def _get_failfast(self) -> bool:
        return getattr(self._results[0], "failfast", False)

    def _set_failfast(self, value: bool) -> None:
        self._dispatch("__setattr__", "failfast", value)

    failfast = property(_get_failfast, _set_failfast)

    def _get_shouldStop(self) -> bool:
        return any(self._dispatch("__getattr__", "shouldStop"))

    def _set_shouldStop(self, value: bool) -> None:
        # Called because we subclass TestResult. Probably should not do that.
        pass

    shouldStop = property(_get_shouldStop, _set_shouldStop)

    def startTest(self, test: unittest.TestCase) -> None:
        super().startTest(test)
        self._dispatch("startTest", test)

    def stop(self) -> None:
        self._dispatch("stop")

    def stopTest(self, test: unittest.TestCase) -> None:
        super().stopTest(test)
        self._dispatch("stopTest", test)

    def addError(
        self,
        test: unittest.TestCase,
        error: OptExcInfo | None = None,
        details: DetailsDict | None = None,
    ) -> None:
        self._dispatch("addError", test, error, details=details)

    def addExpectedFailure(
        self,
        test: unittest.TestCase,
        err: OptExcInfo | None = None,
        details: DetailsDict | None = None,
    ) -> None:
        self._dispatch("addExpectedFailure", test, err, details=details)

    def addFailure(
        self,
        test: unittest.TestCase,
        err: OptExcInfo | None = None,
        details: DetailsDict | None = None,
    ) -> None:
        self._dispatch("addFailure", test, err, details=details)

    def addSkip(
        self,
        test: unittest.TestCase,
        reason: str | None = None,
        details: DetailsDict | None = None,
    ) -> None:
        self._dispatch("addSkip", test, reason, details=details)

    def addSuccess(
        self, test: unittest.TestCase, details: DetailsDict | None = None
    ) -> None:
        self._dispatch("addSuccess", test, details=details)

    def addUnexpectedSuccess(
        self, test: unittest.TestCase, details: DetailsDict | None = None
    ) -> None:
        self._dispatch("addUnexpectedSuccess", test, details=details)

    def startTestRun(self) -> None:
        super().startTestRun()
        self._dispatch("startTestRun")

    def stopTestRun(self) -> tuple[object, ...]:  # type: ignore[override]
        return self._dispatch("stopTestRun")

    def tags(self, new_tags: Iterable[str], gone_tags: Iterable[str]) -> None:
        super().tags(new_tags, gone_tags)
        self._dispatch("tags", new_tags, gone_tags)

    def time(self, a_datetime: datetime.datetime | None) -> None:
        self._dispatch("time", a_datetime)

    def done(self) -> None:
        self._dispatch("done")

    def wasSuccessful(self) -> bool:
        """Was this result successful?

        Only returns True if every constituent result was successful.
        """
        return all(self._dispatch("wasSuccessful"))


class TextTestResult(TestResult):
    """A TestResult which outputs activity to a text stream."""

    def __init__(
        self,
        stream: IO[str] | None,
        failfast: bool = False,
        tb_locals: bool = False,
        verbosity: int = 1,
    ) -> None:
        """Construct a TextTestResult writing to stream.

        :param stream: A file-like object to write results to.
        :param failfast: Stop after the first failure.
        :param tb_locals: If True include local variables in tracebacks.
        :param verbosity: Verbosity level. 0 for quiet, 1 for normal (dots, default),
            2 for verbose (test names).
        """
        super().__init__(failfast=failfast, tb_locals=tb_locals)
        self.stream = stream
        self.sep1 = "=" * 70 + "\n"
        self.sep2 = "-" * 70 + "\n"
        self.verbosity = verbosity
        self._progress_printed = False

    def _delta_to_float(self, a_timedelta: datetime.timedelta, precision: int) -> float:
        # This calls ceiling to ensure that the most pessimistic view of time
        # taken is shown (rather than leaving it to the Python %f operator
        # to decide whether to round/floor/ceiling. This was added when we
        # had pyp3 test failures that suggest a floor was happening.
        shift = 10**precision
        total_seconds = (
            a_timedelta.days * 86400.0
            + a_timedelta.seconds
            + a_timedelta.microseconds / 1000000.0
        )
        result: float = math.ceil(total_seconds * shift) / shift
        return result

    def _show_list(
        self, label: str, error_list: list[tuple[unittest.TestCase, str]]
    ) -> None:
        if self.stream is None:
            return
        for test, output in error_list:
            self.stream.write(self.sep1)
            self.stream.write(f"{label}: {test.id()}\n")
            self.stream.write(self.sep2)
            self.stream.write(output)

    def startTest(self, test: unittest.TestCase) -> None:
        super().startTest(test)
        if self.stream is not None and self.verbosity >= 2:
            self.stream.write(f"{test.id()} ... ")
            self.stream.flush()

    def addSuccess(
        self, test: unittest.TestCase, details: DetailsDict | None = None
    ) -> None:
        super().addSuccess(test, details=details)
        if self.stream is not None:
            if self.verbosity == 1:
                self.stream.write(".")
                self.stream.flush()
                self._progress_printed = True
            elif self.verbosity >= 2:
                self.stream.write("ok\n")
                self.stream.flush()

    def addError(
        self,
        test: unittest.TestCase,
        err: OptExcInfo | None = None,
        details: DetailsDict | None = None,
    ) -> None:
        """Called when an error has occurred.

        Note: This extends unittest.TestResult by making err optional and
            adding details parameter.
        """
        super().addError(test, err=err, details=details)
        if self.stream is not None:
            if self.verbosity == 1:
                self.stream.write("E")
                self.stream.flush()
            elif self.verbosity >= 2:
                self.stream.write("ERROR\n")
                self.stream.flush()

    def addFailure(
        self,
        test: unittest.TestCase,
        err: OptExcInfo | None = None,
        details: DetailsDict | None = None,
    ) -> None:
        """Called when a failure has occurred.

        Note: This extends unittest.TestResult by making err optional and
            adding details parameter.
        """
        super().addFailure(test, err=err, details=details)
        if self.stream is not None:
            if self.verbosity == 1:
                self.stream.write("F")
                self.stream.flush()
            elif self.verbosity >= 2:
                self.stream.write("FAIL\n")
                self.stream.flush()

    def addSkip(
        self,
        test: unittest.TestCase,
        reason: str | None = None,
        details: DetailsDict | None = None,
    ) -> None:
        super().addSkip(test, reason=reason, details=details)
        if self.stream is not None:
            if self.verbosity == 1:
                self.stream.write("s")
                self.stream.flush()
            elif self.verbosity >= 2:
                self.stream.write(f"skipped {reason!r}\n")
                self.stream.flush()

    def addExpectedFailure(
        self,
        test: unittest.TestCase,
        err: OptExcInfo | None = None,
        details: DetailsDict | None = None,
    ) -> None:
        """Called when an expected failure has occurred.

        Note: This extends unittest.TestResult by making err optional and
            adding details parameter.
        """
        super().addExpectedFailure(test, err=err, details=details)  # type: ignore[arg-type]
        if self.stream is not None:
            if self.verbosity == 1:
                self.stream.write("x")
                self.stream.flush()
            elif self.verbosity >= 2:
                self.stream.write("expected failure\n")
                self.stream.flush()

    def addUnexpectedSuccess(
        self, test: unittest.TestCase, details: DetailsDict | None = None
    ) -> None:
        super().addUnexpectedSuccess(test, details=details)
        if self.stream is not None:
            if self.verbosity == 1:
                self.stream.write("u")
                self.stream.flush()
            elif self.verbosity >= 2:
                self.stream.write("unexpected success\n")
                self.stream.flush()

    def startTestRun(self) -> None:
        super().startTestRun()
        self.__start = self._now()
        if self.stream is not None:
            self.stream.write("Tests running...\n")

    def stopTestRun(self) -> None:
        if self.testsRun != 1:
            plural = "s"
        else:
            plural = ""
        stop = self._now()
        self._show_list("ERROR", self.errors)
        self._show_list("FAIL", self.failures)
        if self.stream is not None:
            for test in self.unexpectedSuccesses:
                self.stream.write(
                    f"{self.sep1}UNEXPECTED SUCCESS: {test.id()}\n{self.sep2}"
                )
            # Add newline(s) before summary
            # If we printed progress indicators (dots), add extra newline
            if self._progress_printed:
                self.stream.write("\n\n")
            else:
                self.stream.write("\n")
            self.stream.write(
                f"Ran {self.testsRun} test{plural} in "
                f"{self._delta_to_float(stop - self.__start, 3):.3f}s\n"
            )
            if self.wasSuccessful():
                self.stream.write("OK\n")
            else:
                self.stream.write("FAILED (")
                details = []
                failure_count = sum(
                    len(x)
                    for x in (self.failures, self.errors, self.unexpectedSuccesses)
                )
                details.append(f"failures={failure_count}")
                self.stream.write(", ".join(details))
                self.stream.write(")\n")
        super().stopTestRun()


class ThreadsafeForwardingResult(TestResult):
    """A TestResult which ensures the target does not receive mixed up calls.

    Multiple ``ThreadsafeForwardingResults`` can forward to the same target
    result, and that target result will only ever receive the complete set of
    events for one test at a time.

    This is enforced using a semaphore, which further guarantees that tests
    will be sent atomically even if the ``ThreadsafeForwardingResults`` are in
    different threads.

    ``ThreadsafeForwardingResult`` is typically used by
    ``ConcurrentTestSuite``, which creates one ``ThreadsafeForwardingResult``
    per thread, each of which wraps of the TestResult that
    ``ConcurrentTestSuite.run()`` is called with.

    target.startTestRun() and target.stopTestRun() are called once for each
    ThreadsafeForwardingResult that forwards to the same target. If the target
    takes special action on these events, it should take care to accommodate
    this.

    time() and tags() calls are batched to be adjacent to the test result and
    in the case of tags() are coerced into test-local scope, avoiding the
    opportunity for bugs around global state in the target.
    """

    def __init__(
        self, target: unittest.TestResult, semaphore: threading.Semaphore
    ) -> None:
        """Create a ThreadsafeForwardingResult forwarding to target.

        :param target: A ``TestResult``.
        :param semaphore: A ``threading.Semaphore`` with limit 1.
        """
        TestResult.__init__(self)
        self.result = ExtendedToOriginalDecorator(target)
        self.semaphore = semaphore
        self._test_start: datetime.datetime | None = None
        self._global_tags: tuple[set[str], set[str]] = set(), set()
        self._test_tags: tuple[set[str], set[str]] = set(), set()

    def __repr__(self) -> str:
        return f"<{self.__class__.__name__} {self.result!r}>"

    def _any_tags(self, tags: tuple[set[str], set[str]]) -> bool:
        return bool(tags[0] or tags[1])

    def _add_result_with_semaphore(
        self,
        method: Callable[..., None],
        test: unittest.TestCase,
        *args: object,
        **kwargs: object,
    ) -> None:
        now = self._now()
        self.semaphore.acquire()
        try:
            self.result.time(self._test_start)
            self.result.startTest(test)
            self.result.time(now)
            if self._any_tags(self._global_tags):
                self.result.tags(*self._global_tags)
            if self._any_tags(self._test_tags):
                self.result.tags(*self._test_tags)
            self._test_tags = set(), set()
            try:
                method(test, *args, **kwargs)
            finally:
                self.result.stopTest(test)
        finally:
            self.semaphore.release()
        self._test_start = None

    def addError(
        self,
        test: unittest.TestCase,
        err: OptExcInfo | None = None,
        details: DetailsDict | None = None,
    ) -> None:
        """Called when an error has occurred.

        Note: This extends unittest.TestResult by making err optional and
            adding details parameter.
        """
        self._add_result_with_semaphore(
            self.result.addError, test, err, details=details
        )

    def addExpectedFailure(
        self,
        test: unittest.TestCase,
        err: OptExcInfo | None = None,
        details: DetailsDict | None = None,
    ) -> None:
        """Called when an expected failure has occurred.

        Note: This extends unittest.TestResult by making err optional and
            adding details parameter.
        """
        self._add_result_with_semaphore(
            self.result.addExpectedFailure, test, err, details=details
        )

    def addFailure(
        self,
        test: unittest.TestCase,
        err: OptExcInfo | None = None,
        details: DetailsDict | None = None,
    ) -> None:
        """Called when a failure has occurred.

        Note: This extends unittest.TestResult by making err optional and
            adding details parameter.
        """
        self._add_result_with_semaphore(
            self.result.addFailure, test, err, details=details
        )

    def addSkip(
        self,
        test: unittest.TestCase,
        reason: str | None = None,
        details: DetailsDict | None = None,
    ) -> None:
        self._add_result_with_semaphore(
            self.result.addSkip, test, reason, details=details
        )

    def addSuccess(
        self, test: unittest.TestCase, details: DetailsDict | None = None
    ) -> None:
        self._add_result_with_semaphore(self.result.addSuccess, test, details=details)

    def addUnexpectedSuccess(
        self, test: unittest.TestCase, details: DetailsDict | None = None
    ) -> None:
        self._add_result_with_semaphore(
            self.result.addUnexpectedSuccess, test, details=details
        )

    def progress(self, offset: int, whence: int) -> None:
        pass

    def startTestRun(self) -> None:
        super().startTestRun()
        self.semaphore.acquire()
        try:
            self.result.startTestRun()
        finally:
            self.semaphore.release()

    def _get_shouldStop(self) -> bool:
        self.semaphore.acquire()
        try:
            result = self.result.shouldStop
            assert isinstance(result, bool)
            return result
        finally:
            self.semaphore.release()

    def _set_shouldStop(self, value: bool) -> None:
        # Another case where we should not subclass TestResult
        pass

    shouldStop = property(_get_shouldStop, _set_shouldStop)

    def stop(self) -> None:
        self.semaphore.acquire()
        try:
            self.result.stop()
        finally:
            self.semaphore.release()

    def stopTestRun(self) -> None:
        self.semaphore.acquire()
        try:
            self.result.stopTestRun()
        finally:
            self.semaphore.release()

    def done(self) -> None:
        self.semaphore.acquire()
        try:
            self.result.done()
        finally:
            self.semaphore.release()

    def startTest(self, test: unittest.TestCase) -> None:
        self._test_start = self._now()
        super().startTest(test)

    def wasSuccessful(self) -> bool:
        return self.result.wasSuccessful()

    def tags(self, new_tags: Iterable[str], gone_tags: Iterable[str]) -> None:
        """See `TestResult`."""
        super().tags(new_tags, gone_tags)
        if self._test_start is not None:
            self._test_tags = _merge_tags(
                self._test_tags, (set(new_tags), set(gone_tags))
            )
        else:
            self._global_tags = _merge_tags(
                self._global_tags, (set(new_tags), set(gone_tags))
            )


def _merge_tags(
    existing: tuple[set[str], set[str]], changed: tuple[set[str], set[str]]
) -> tuple[set[str], set[str]]:
    new_tags, gone_tags = changed
    result_new = set(existing[0])
    result_gone = set(existing[1])
    result_new.update(new_tags)
    result_new.difference_update(gone_tags)
    result_gone.update(gone_tags)
    result_gone.difference_update(new_tags)
    return result_new, result_gone


class ExtendedToOriginalDecorator:
    """Permit new TestResult API code to degrade gracefully with old results.

    This decorates an existing TestResult and converts missing outcomes
    such as addSkip to older outcomes such as addSuccess. It also supports
    the extended details protocol. In all cases the most recent protocol
    is attempted first, and fallbacks only occur when the decorated result
    does not support the newer style of calling.
    """

    def __init__(self, decorated: unittest.TestResult) -> None:
        self.decorated: unittest.TestResult | TestResult = decorated
        self._tags = TagContext()
        # Only used for old TestResults that do not have failfast.
        self._failfast = False
        # Used for old TestResults that do not have stop.
        self._shouldStop = False

    def __repr__(self) -> str:
        return f"<{self.__class__.__name__} {self.decorated!r}>"

    def __getattr__(self, name: str) -> object:
        return getattr(self.decorated, name)

    def addError(
        self,
        test: unittest.TestCase,
        err: OptExcInfo | None = None,
        details: DetailsDict | None = None,
    ) -> None:
        try:
            self._check_args(err, details)
            if details is not None:
                try:
                    self.decorated.addError(test, details=details)  # type: ignore[call-arg]
                except TypeError:
                    # have to convert
                    err = self._details_to_exc_info(details)
                else:
                    return
            self.decorated.addError(test, err)  # type: ignore[arg-type]
        finally:
            if self.failfast:
                self.stop()

    def addExpectedFailure(
        self,
        test: unittest.TestCase,
        err: OptExcInfo | None = None,
        details: DetailsDict | None = None,
    ) -> None:
        self._check_args(err, details)
        addExpectedFailure = getattr(self.decorated, "addExpectedFailure", None)
        if addExpectedFailure is None:
            self.addSuccess(test)
            return
        if details is not None:
            try:
                addExpectedFailure(test, details=details)
            except TypeError:
                # have to convert
                err = self._details_to_exc_info(details)
            else:
                return
        addExpectedFailure(test, err)

    def addFailure(
        self,
        test: unittest.TestCase,
        err: OptExcInfo | None = None,
        details: DetailsDict | None = None,
    ) -> None:
        try:
            self._check_args(err, details)
            if details is not None:
                try:
                    self.decorated.addFailure(test, details=details)  # type: ignore[call-arg]
                except TypeError:
                    # have to convert
                    err = self._details_to_exc_info(details)
                else:
                    return
            self.decorated.addFailure(test, err)  # type: ignore[arg-type]
        finally:
            if self.failfast:
                self.stop()

    def addSkip(
        self,
        test: unittest.TestCase,
        reason: str | None = None,
        details: DetailsDict | None = None,
    ) -> None:
        self._check_args(reason, details)
        addSkip = getattr(self.decorated, "addSkip", None)
        if addSkip is None:
            self.decorated.addSuccess(test)
            return
        if details is not None:
            try:
                addSkip(test, details=details)
            except TypeError:
                # extract the reason if it's available
                try:
                    reason = details["reason"].as_text()
                except KeyError:
                    reason = _details_to_str(details)
            else:
                return
        addSkip(test, reason)

    def addUnexpectedSuccess(
        self, test: unittest.TestCase, details: DetailsDict | None = None
    ) -> None:
        try:
            outcome = getattr(self.decorated, "addUnexpectedSuccess", None)
            if outcome is None:
                try:
                    test.fail("")
                except test.failureException:
                    self.addFailure(test, sys.exc_info())
                    return
            else:
                if details is not None:
                    try:
                        outcome(test, details=details)
                    except TypeError:
                        pass
                    else:
                        return
                outcome(test)
        finally:
            if self.failfast:
                self.stop()

    def addSuccess(
        self, test: unittest.TestCase, details: DetailsDict | None = None
    ) -> None:
        if details is not None:
            try:
                self.decorated.addSuccess(test, details=details)  # type: ignore[call-arg]
            except TypeError:
                pass
            else:
                return
        self.decorated.addSuccess(test)

    def _check_args(self, err: object, details: object) -> None:
        param_count = 0
        if err is not None:
            param_count += 1
        if details is not None:
            param_count += 1
        if param_count != 1:
            raise ValueError(
                f"Must pass only one of err '{err}' and details '{details}"
            )

    def _details_to_exc_info(self, details: DetailsDict) -> ExcInfo:
        """Convert a details dict to an exc_info tuple.

        The returned tuple has ``tb=None`` on purpose: the exception is
        synthesised here, not raised by user code, so attaching a live
        traceback would leak testtools' own internals into the user-visible
        error report emitted by e.g. ``unittest.TestResult._exc_info_to_string``.
        """
        exc = _StringException(_details_to_str(details, special="traceback"))
        return (_StringException, exc, None)

    @property
    def current_tags(self) -> set[str]:
        return getattr(self.decorated, "current_tags", self._tags.get_current_tags())

    def done(self) -> None:
        try:
            self.decorated.done()  # type: ignore[union-attr]
        except AttributeError:
            pass

    def _get_failfast(self) -> bool:
        return getattr(self.decorated, "failfast", self._failfast)

    def _set_failfast(self, value: bool) -> None:
        if hasattr(self.decorated, "failfast"):
            self.decorated.failfast = value
        else:
            self._failfast = value

    failfast = property(_get_failfast, _set_failfast)

    def progress(self, offset: int, whence: int) -> None:
        method = getattr(self.decorated, "progress", None)
        if method is None:
            return
        method(offset, whence)

    def _get_shouldStop(self) -> bool:
        return getattr(self.decorated, "shouldStop", self._shouldStop)

    def _set_shouldStop(self, value: bool) -> None:
        if hasattr(self.decorated, "shouldStop"):
            self.decorated.shouldStop = value
        else:
            self._shouldStop = value

    shouldStop = property(_get_shouldStop, _set_shouldStop)

    def startTest(self, test: unittest.TestCase) -> None:
        self._tags = TagContext(self._tags)
        self.decorated.startTest(test)

    def startTestRun(self) -> None:
        self._tags = TagContext()
        try:
            self.decorated.startTestRun()
        except AttributeError:
            pass

    def stop(self) -> None:
        method = getattr(self.decorated, "stop", None)
        if method:
            method()
        else:
            self.shouldStop = True

    def stopTest(self, test: unittest.TestCase) -> None:
        # NOTE: In Python 3.12.1 skipped tests may not call startTest()
        if self._tags is not None and self._tags.parent is not None:
            self._tags = self._tags.parent
        self.decorated.stopTest(test)

    def stopTestRun(self) -> object:
        try:
            return self.decorated.stopTestRun()
        except AttributeError:
            return None

    def tags(self, new_tags: Iterable[str], gone_tags: Iterable[str]) -> None:
        method = getattr(self.decorated, "tags", None)
        if method is not None:
            method(new_tags, gone_tags)
        else:
            self._tags.change_tags(new_tags, gone_tags)

    def time(self, a_datetime: datetime.datetime | None) -> None:
        method = getattr(self.decorated, "time", None)
        if method is None:
            return
        method(a_datetime)

    def wasSuccessful(self) -> bool:
        return self.decorated.wasSuccessful()


class ExtendedToStreamDecorator(CopyStreamResult, StreamSummary, TestControl):
    """Permit using old TestResult API code with new StreamResult objects.

    This decorates a StreamResult and converts old (Python 2.6 / 2.7 /
    Extended) TestResult API calls into StreamResult calls.

    It also supports regular StreamResult calls, making it safe to wrap around
    any StreamResult.
    """

    def __init__(self, decorated: StreamResult) -> None:
        super().__init__([decorated])
        # Deal with mismatched base class constructors.
        TestControl.__init__(self)
        self._started = False
        self._tags: TagContext | None = None
        self.__now: datetime.datetime | None = None
        self._subtest_failures: list[tuple[unittest.TestCase, OptExcInfo]] = []

    def _get_failfast(self) -> bool:
        return len(self.targets) == 2

    def _set_failfast(self, value: bool) -> None:
        if value:
            if len(self.targets) == 2:
                return
            self.targets.append(StreamFailFast(self.stop))
        else:
            del self.targets[1:]

    failfast = property(_get_failfast, _set_failfast)

    def startTest(self, test: unittest.TestCase) -> None:
        if not self._started:
            self.startTestRun()
        self.status(test_id=test.id(), test_status="inprogress", timestamp=self._now())
        self._tags = TagContext(self._tags)
        self._subtest_failures = []

    def stopTest(self, test: unittest.TestCase) -> None:
        # NOTE: In Python 3.12.1 skipped tests may not call startTest()
        if self._tags is not None:
            self._tags = self._tags.parent
        # If any subtests failed, emit the failure details and a fail status
        # for the parent test. When all subtests pass, unittest calls
        # addSuccess for the parent, so we don't need to emit a status here.
        if self._subtest_failures:
            test_id = test.id()
            now = self._now()
            # Emit traceback for each failed subtest as a file attachment
            for subtest, err in self._subtest_failures:
                # Use subtest description to create unique attachment name
                subtest_desc = subtest._subDescription()  # type: ignore[attr-defined]
                attachment_name = f"traceback {subtest_desc}"
                content = TracebackContent(err, subtest)
                mime_type = repr(content.content_type)
                file_bytes = b"".join(content.iter_bytes())
                self.status(
                    file_name=attachment_name,
                    file_bytes=file_bytes,
                    eof=True,
                    mime_type=mime_type,
                    test_id=test_id,
                    timestamp=now,
                )
            # Emit final fail status for the parent test
            self.status(
                test_id=test_id,
                test_status="fail",
                test_tags=self.current_tags,
                timestamp=now,
            )
        # Clear subtest tracking
        self._subtest_failures = []

    def addError(
        self,
        test: unittest.TestCase,
        err: OptExcInfo | None = None,
        details: DetailsDict | None = None,
    ) -> None:
        self._check_args(err, details)
        self._convert(test, err, details, "fail")

    addFailure = addError

    def _convert(
        self,
        test: unittest.TestCase,
        err: OptExcInfo | None,
        details: DetailsDict | None,
        status: str,
        reason: str | None = None,
    ) -> None:
        # Imported here to avoid a circular import at module load.
        from testtools.testcase import _SubTest

        if not self._started:
            self.startTestRun()
        now = self._now()
        if err is not None:
            if details is None:
                details = {}
            details["traceback"] = TracebackContent(err, test)
        if isinstance(test, _SubTest):
            # A subtest outcome belongs to the test that contains it: attach
            # its details to the parent so that the run counts one test, as
            # unittest does. A skip or expected failure still needs a status
            # of its own, since the parent reports nothing in that case.
            test_id = test.test_case.id()
            label = test._subDescription()
            details = {
                f"{name} {label}": detail for name, detail in (details or {}).items()
            }
            if status not in ("skip", "xfail"):
                status = None  # type: ignore[assignment]
        else:
            test_id = test.id()
        if details is not None:
            self._emit_details(test_id, details, now)
        if reason is not None:
            self.status(
                file_name="reason",
                file_bytes=reason.encode("utf8"),
                eof=True,
                mime_type="text/plain; charset=utf8",
                test_id=test_id,
                timestamp=now,
            )
        if status is not None:
            self.status(
                test_id=test_id,
                test_status=status,
                test_tags=self.current_tags,
                timestamp=now,
            )

    def _emit_details(
        self,
        test_id: str,
        details: DetailsDict,
        timestamp: datetime.datetime,
    ) -> None:
        for name, content in details.items():
            mime_type = repr(content.content_type)
            file_bytes = None
            for next_bytes in content.iter_bytes():
                if file_bytes is not None:
                    self.status(
                        file_name=name,
                        file_bytes=file_bytes,
                        mime_type=mime_type,
                        test_id=test_id,
                        timestamp=timestamp,
                    )
                file_bytes = next_bytes
            if file_bytes is None:
                file_bytes = b""
            self.status(
                file_name=name,
                file_bytes=file_bytes,
                eof=True,
                mime_type=mime_type,
                test_id=test_id,
                timestamp=timestamp,
            )

    def addExpectedFailure(
        self,
        test: unittest.TestCase,
        err: OptExcInfo | None = None,
        details: DetailsDict | None = None,
    ) -> None:
        self._check_args(err, details)
        self._convert(test, err, details, "xfail")

    def addSkip(
        self,
        test: unittest.TestCase,
        reason: str | None = None,
        details: DetailsDict | None = None,
    ) -> None:
        self._convert(test, None, details, "skip", reason)

    def addUnexpectedSuccess(
        self, test: unittest.TestCase, details: DetailsDict | None = None
    ) -> None:
        self._convert(test, None, details, "uxsuccess")

    def addSuccess(
        self, test: unittest.TestCase, details: DetailsDict | None = None
    ) -> None:
        self._convert(test, None, details, "success")

    def addSubTest(
        self,
        test: unittest.TestCase,
        subtest: unittest.TestCase,
        err: OptExcInfo | None,
    ) -> None:
        """Handle a subtest result.

        This is called by unittest when a subtest completes. Subtest failures
        are collected and reported as attachments to the parent test, so the
        test count reflects only the parent test (matching unittest behavior).

        :param test: The original test case.
        :param subtest: The subtest instance (has its own id() method).
        :param err: None if successful, exc_info tuple if failed.
        """
        # Collect failures to report when the parent test completes
        if err is not None:
            self._subtest_failures.append((subtest, err))

    def _check_args(self, err: OptExcInfo | None, details: DetailsDict | None) -> None:
        param_count = 0
        if err is not None:
            param_count += 1
        if details is not None:
            param_count += 1
        if param_count != 1:
            raise ValueError(
                f"Must pass only one of err '{err}' and details '{details}"
            )

    def startTestRun(self) -> None:
        super().startTestRun()
        self._tags = TagContext()
        self.shouldStop = False
        self.__now = None
        self._started = True

    @property
    def current_tags(self) -> set[str]:
        """The currently set tags."""
        if self._tags is None:
            return set()
        return self._tags.get_current_tags()

    def tags(self, new_tags: Iterable[str], gone_tags: Iterable[str]) -> None:
        """Add and remove tags from the test.

        :param new_tags: A set of tags to be added to the stream.
        :param gone_tags: A set of tags to be removed from the stream.
        """
        if self._tags is not None:
            self._tags.change_tags(new_tags, gone_tags)

    def _now(self) -> datetime.datetime:
        """Return the current 'test time'.

        If the time() method has not been called, this is equivalent to
        datetime.now(), otherwise its the last supplied datestamp given to the
        time() method.
        """
        if self.__now is None:
            return datetime.datetime.now(utc)
        else:
            return self.__now

    def time(self, a_datetime: datetime.datetime) -> None:
        self.__now = a_datetime

    def wasSuccessful(self) -> bool:
        if not self._started:
            self.startTestRun()
        return super().wasSuccessful()


class ResourcedToStreamDecorator(ExtendedToStreamDecorator):
    """Report ``testresources``-related activity to StreamResult objects.

    Implement the resource lifecycle TestResult protocol extension supported
    by the ``testresources.TestResourceManager`` class. At each stage of a
    resource's lifecycle, a stream event with relevant details will be
    emitted.

    Each stream event will have its test_id field set to the resource manager's
    identifier (see ``testresources.TestResourceManager.id()``) plus the method
    being executed (either 'make' or 'clean').

    The test_status will be either 'inprogress' or 'success'.

    The runnable flag will be set to False.
    """

    def startMakeResource(self, resource: TestResourceProtocol) -> None:
        self._convertResourceLifecycle(resource, "make", "start")

    def stopMakeResource(self, resource: TestResourceProtocol) -> None:
        self._convertResourceLifecycle(resource, "make", "stop")

    def startCleanResource(self, resource: TestResourceProtocol) -> None:
        self._convertResourceLifecycle(resource, "clean", "start")

    def stopCleanResource(self, resource: TestResourceProtocol) -> None:
        self._convertResourceLifecycle(resource, "clean", "stop")

    def _convertResourceLifecycle(
        self, resource: TestResourceProtocol, method: str, phase: str
    ) -> None:
        """Convert a resource lifecycle report to a stream event."""
        # If the resource implements the TestResourceManager.id() API, let's
        # use it, otherwise fallback to the class name.
        if hasattr(resource, "id"):
            resource_id = resource.id()
        else:
            resource_id = (
                f"{resource.__class__.__module__}.{resource.__class__.__name__}"
            )

        test_id = f"{resource_id}.{method}"

        if phase == "start":
            test_status = "inprogress"
        else:
            test_status = "success"

        self.status(
            test_id=test_id,
            test_status=test_status,
            runnable=False,
            timestamp=self._now(),
        )


class StreamToExtendedDecorator(StreamResult):
    """Convert StreamResult API calls into ExtendedTestResult calls.

    This will buffer all calls for all concurrently active tests, and
    then flush each test as they complete.

    Incomplete tests will be flushed as errors when the test run stops.

    Non test file attachments are accumulated into a test called
    'testtools.extradata' flushed at the end of the run.
    """

    def __init__(self, decorated: unittest.TestResult) -> None:
        # ExtendedToOriginalDecorator takes care of thunking details back to
        # exceptions/reasons etc.
        self.decorated = ExtendedToOriginalDecorator(decorated)
        # _StreamToTestRecord buffers and gives us individual tests.
        self.hook = _StreamToTestRecord(self._handle_tests)

    def status(
        self,
        test_id: str | None = None,
        test_status: str | None = None,
        test_tags: set[str] | None = None,
        runnable: bool = True,
        file_name: str | None = None,
        file_bytes: bytes | None = None,
        eof: bool = False,
        mime_type: str | None = None,
        route_code: str | None = None,
        timestamp: datetime.datetime | None = None,
    ) -> None:
        if test_status == "exists":
            return
        self.hook.status(
            test_id=test_id,
            test_status=test_status,
            test_tags=test_tags,
            runnable=runnable,
            file_name=file_name,
            file_bytes=file_bytes,
            eof=eof,
            mime_type=mime_type,
            route_code=route_code,
            timestamp=timestamp,
        )

    def startTestRun(self) -> None:
        self.decorated.startTestRun()
        self.hook.startTestRun()

    def stopTestRun(self) -> None:
        self.hook.stopTestRun()
        self.decorated.stopTestRun()

    def _handle_tests(self, test_record: _TestRecord) -> None:
        case = test_record.to_test_case()
        case.run(self.decorated)  # type: ignore[arg-type]

    def wasSuccessful(self) -> bool:
        """Return whether this result was successful.

        Delegates to the decorated result object.
        """
        return self.decorated.wasSuccessful()

    @property
    def shouldStop(self) -> bool:
        """Return whether the test run should stop.

        Delegates to the decorated result object.
        """
        result = self.decorated.shouldStop
        assert isinstance(result, bool)
        return result

    def stop(self) -> None:
        """Indicate that the test run should stop.

        Delegates to the decorated result object.
        """
        self.decorated.stop()

    @property
    def testsRun(self) -> int:
        """Return the number of tests run.

        Delegates to the decorated result object.
        """
        result = self.decorated.testsRun
        assert isinstance(result, int)
        return result


class StreamToQueue(StreamResult):
    """A StreamResult which enqueues events as a dict to a queue.Queue.

    Events have their route code updated to include the route code
    StreamToQueue was constructed with before they are submitted. If the event
    route code is None, it is replaced with the StreamToQueue route code,
    otherwise it is prefixed with the supplied code + a hyphen.

    startTestRun and stopTestRun are forwarded to the queue. Implementors that
    dequeue events back into StreamResult calls should take care not to call
    startTestRun / stopTestRun on other StreamResult objects multiple times
    (e.g. by filtering startTestRun and stopTestRun).

    ``StreamToQueue`` is typically used by
    ``ConcurrentStreamTestSuite``, which creates one ``StreamToQueue``
    per thread, forwards status events to the the StreamResult that
    ``ConcurrentStreamTestSuite.run()`` was called with, and uses the
    stopTestRun event to trigger calling join() on the each thread.

    Unlike ThreadsafeForwardingResult which this supercedes, no buffering takes
    place - any event supplied to a StreamToQueue will be inserted into the
    queue immediately.

    Events are forwarded as a dict with a key ``event`` which is one of
    ``startTestRun``, ``stopTestRun`` or ``status``. When ``event`` is
    ``status`` the dict also has keys matching the keyword arguments
    of ``StreamResult.status``, otherwise it has one other key ``result`` which
    is the result that invoked ``startTestRun``.
    """

    def __init__(self, queue: Queue[EventDict], routing_code: str | None) -> None:
        """Create a StreamToQueue forwarding to target.

        :param queue: A ``queue.Queue`` to receive events.
        :param routing_code: The routing code to apply to messages.
        """
        super().__init__()
        self.queue = queue
        self.routing_code = routing_code

    def startTestRun(self) -> None:
        self.queue.put(dict(event="startTestRun", result=self))

    def status(
        self,
        test_id: str | None = None,
        test_status: str | None = None,
        test_tags: set[str] | None = None,
        runnable: bool = True,
        file_name: str | None = None,
        file_bytes: bytes | None = None,
        eof: bool = False,
        mime_type: str | None = None,
        route_code: str | None = None,
        timestamp: datetime.datetime | None = None,
    ) -> None:
        self.queue.put(
            dict(
                event="status",
                test_id=test_id,
                test_status=test_status,
                test_tags=test_tags,
                runnable=runnable,
                file_name=file_name,
                file_bytes=file_bytes,
                eof=eof,
                mime_type=mime_type,
                route_code=self.route_code(route_code),
                timestamp=timestamp,
            )
        )

    def stopTestRun(self) -> None:
        self.queue.put(dict(event="stopTestRun", result=self))

    def route_code(self, route_code: str | None) -> str | None:
        """Adjust route_code on the way through."""
        if route_code is None:
            return self.routing_code
        if self.routing_code is None:
            return route_code
        return self.routing_code + "/" + route_code


class TestResultDecorator:
    """General pass-through decorator.

    This provides a base that other TestResults can inherit from to
    gain basic forwarding functionality.
    """

    def __init__(self, decorated: "TestResult") -> None:
        """Create a TestResultDecorator forwarding to decorated."""
        self.decorated = decorated

    def startTest(self, test: unittest.TestCase) -> None:
        self.decorated.startTest(test)

    def startTestRun(self) -> None:
        self.decorated.startTestRun()

    def stopTest(self, test: unittest.TestCase) -> None:
        self.decorated.stopTest(test)

    def stopTestRun(self) -> None:
        self.decorated.stopTestRun()

    def addError(
        self,
        test: unittest.TestCase,
        err: OptExcInfo | None = None,
        details: DetailsDict | None = None,
    ) -> None:
        self.decorated.addError(test, err, details=details)

    def addFailure(
        self,
        test: unittest.TestCase,
        err: OptExcInfo | None = None,
        details: DetailsDict | None = None,
    ) -> None:
        self.decorated.addFailure(test, err, details=details)

    def addSuccess(
        self, test: unittest.TestCase, details: DetailsDict | None = None
    ) -> None:
        self.decorated.addSuccess(test, details=details)

    def addSkip(
        self,
        test: unittest.TestCase,
        reason: str | None = None,
        details: DetailsDict | None = None,
    ) -> None:
        self.decorated.addSkip(test, reason, details=details)

    def addExpectedFailure(
        self,
        test: unittest.TestCase,
        err: OptExcInfo | None = None,
        details: DetailsDict | None = None,
    ) -> None:
        self.decorated.addExpectedFailure(test, err, details=details)  # type: ignore[arg-type]

    def addUnexpectedSuccess(
        self, test: unittest.TestCase, details: DetailsDict | None = None
    ) -> None:
        self.decorated.addUnexpectedSuccess(test, details=details)

    def addSubTest(
        self,
        test: unittest.TestCase,
        subtest: unittest.TestCase,
        err: OptExcInfo | None,
    ) -> None:
        self.decorated.addSubTest(test, subtest, err)  # type: ignore[arg-type]

    def addDuration(self, test: unittest.TestCase, duration: float) -> None:
        self.decorated.addDuration(test, duration)

    def progress(self, offset: int, whence: int) -> None:
        self.decorated.progress(offset, whence)  # type: ignore[attr-defined]

    def wasSuccessful(self) -> bool:
        return self.decorated.wasSuccessful()

    @property
    def current_tags(self) -> set[str]:
        result = self.decorated.current_tags
        assert isinstance(result, set)
        return result

    @property
    def shouldStop(self) -> bool:
        return self.decorated.shouldStop

    def stop(self) -> None:
        self.decorated.stop()

    @property
    def testsRun(self) -> int:
        return self.decorated.testsRun

    def tags(self, new_tags: Iterable[str], gone_tags: Iterable[str]) -> None:
        self.decorated.tags(new_tags, gone_tags)

    def time(self, a_datetime: datetime.datetime) -> None:
        self.decorated.time(a_datetime)


class Tagger(TestResultDecorator):
    """Tag each test individually."""

    def __init__(
        self,
        decorated: unittest.TestResult,
        new_tags: set[str],
        gone_tags: set[str],
    ) -> None:
        """Wrap 'decorated' such that each test is tagged.

        :param new_tags: Tags to be added for each test.
        :param gone_tags: Tags to be removed for each test.
        """
        super().__init__(decorated)  # type: ignore[arg-type]
        self._new_tags = set(new_tags)
        self._gone_tags = set(gone_tags)

    def startTest(self, test: unittest.TestCase) -> None:
        super().startTest(test)
        self.tags(self._new_tags, self._gone_tags)


class TestByTestResult(TestResult):
    """Call something every time a test completes."""

    def __init__(
        self,
        on_test: _OnTestCallback,
    ) -> None:
        """Construct a ``TestByTestResult``.

        :param on_test: A callable that take a test case, a status (one of
            "success", "failure", "error", "skip", or "xfail"), a start time
            (a ``datetime`` with timezone), a stop time, an iterable of tags,
            and a details dict. Is called at the end of each test (i.e. on
            ``stopTest``) with the accumulated values for that test.
        """
        super().__init__()
        self._on_test = on_test

    def startTest(self, test: unittest.TestCase) -> None:
        super().startTest(test)
        self._start_time = self._now()
        # There's no supported (i.e. tested) behaviour that relies on these
        # being set, but it makes me more comfortable all the same. -- jml
        self._status: str | None = None
        self._details: DetailsDict | None = None
        self._stop_time: datetime.datetime | None = None

    def stopTest(self, test: unittest.TestCase) -> None:
        self._stop_time = self._now()
        tags = set(self.current_tags)
        super().stopTest(test)
        self._on_test(
            test=test,
            status=self._status,
            start_time=self._start_time,
            stop_time=self._stop_time,
            tags=tags,
            details=self._details,
        )

    def _err_to_details(
        self,
        test: unittest.TestCase,
        err: OptExcInfo | None,
        details: DetailsDict | None,
    ) -> DetailsDict:
        if details:
            return details
        assert err is not None, "Either err or details must be provided"
        return {"traceback": TracebackContent(err, test, capture_locals=self.tb_locals)}

    def addSuccess(
        self, test: unittest.TestCase, details: DetailsDict | None = None
    ) -> None:
        super().addSuccess(test)
        self._status = "success"
        self._details = details

    def addFailure(
        self,
        test: unittest.TestCase,
        err: OptExcInfo | None = None,
        details: DetailsDict | None = None,
    ) -> None:
        """Called when a failure has occurred.

        Note: This extends unittest.TestResult by making err optional and
            adding details parameter.
        """
        super().addFailure(test, err, details)
        self._status = "failure"
        self._details = self._err_to_details(test, err, details)

    def addError(
        self,
        test: unittest.TestCase,
        err: OptExcInfo | None = None,
        details: DetailsDict | None = None,
    ) -> None:
        """Called when an error has occurred.

        Note: This extends unittest.TestResult by making err optional and
            adding details parameter.
        """
        super().addError(test, err, details)
        self._status = "error"
        self._details = self._err_to_details(test, err, details)

    def addSkip(
        self,
        test: unittest.TestCase,
        reason: str | None = None,
        details: DetailsDict | None = None,
    ) -> None:
        super().addSkip(test, reason, details)
        self._status = "skip"
        if details is None:
            assert reason is not None, "Either reason or details must be provided"
            details = {"reason": text_content(reason)}
        elif reason:
            # XXX: What if details already has 'reason' key?
            details["reason"] = text_content(reason)
        self._details = details

    def addExpectedFailure(
        self,
        test: unittest.TestCase,
        err: OptExcInfo | None = None,
        details: DetailsDict | None = None,
    ) -> None:
        """Called when an expected failure has occurred.

        Note: This extends unittest.TestResult by making err optional and
            adding details parameter.
        """
        super().addExpectedFailure(test, err, details)  # type: ignore[arg-type]
        self._status = "xfail"
        self._details = self._err_to_details(test, err, details)

    def addUnexpectedSuccess(
        self, test: unittest.TestCase, details: DetailsDict | None = None
    ) -> None:
        super().addUnexpectedSuccess(test, details)
        self._status = "success"
        self._details = details


class TimestampingStreamResult(CopyStreamResult):
    """A StreamResult decorator that assigns a timestamp when none is present.

    This is convenient for ensuring events are timestamped.
    """

    def __init__(self, target: StreamResult) -> None:
        super().__init__([target])

    def status(
        self,
        test_id: str | None = None,
        test_status: str | None = None,
        test_tags: set[str] | None = None,
        runnable: bool = True,
        file_name: str | None = None,
        file_bytes: bytes | None = None,
        eof: bool = False,
        mime_type: str | None = None,
        route_code: str | None = None,
        timestamp: datetime.datetime | None = None,
    ) -> None:
        if timestamp is None:
            timestamp = datetime.datetime.now(utc)
        super().status(
            test_id=test_id,
            test_status=test_status,
            test_tags=test_tags,
            runnable=runnable,
            file_name=file_name,
            file_bytes=file_bytes,
            eof=eof,
            mime_type=mime_type,
            route_code=route_code,
            timestamp=timestamp,
        )


class _StringException(Exception):
    """An exception made from an arbitrary string."""

    def __hash__(self) -> int:
        return id(self)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, BaseException):
            return False
        return self.args == other.args


def _format_text_attachment(name: str, text: str) -> str:
    if "\n" in text:
        return f"{name}: {{{{{{\n{text}\n}}}}}}\n"
    return f"{name}: {{{{{{{text}}}}}}}"


def _details_to_str(details: DetailsDict, special: str | None = None) -> str:
    """Convert a details dict to a string.

    :param details: A dictionary mapping short names to ``Content`` objects.
    :param special: If specified, an attachment that should have special
        attention drawn to it. The primary attachment. Normally it's the
        traceback that caused the test to fail.
    :return: A formatted string that can be included in text test results.
    """
    empty_attachments = []
    binary_attachments = []
    text_attachments = []
    special_content = None
    # sorted is for testing, may want to remove that and use a dict
    # subclass with defined order for items instead.
    for key, content in sorted(details.items()):
        if content.content_type.type != "text":
            binary_attachments.append((key, content.content_type))
            continue
        text = content.as_text().strip()
        if not text:
            empty_attachments.append(key)
            continue
        # We want the 'special' attachment to be at the bottom.
        if key == special:
            special_content = f"{text}\n"
            continue
        text_attachments.append(_format_text_attachment(key, text))
    if text_attachments and not text_attachments[-1].endswith("\n"):
        text_attachments.append("")
    if special_content:
        text_attachments.append(special_content)
    lines = []
    if binary_attachments:
        lines.append("Binary content:\n")
        for name, content_type in binary_attachments:
            lines.append(f"  {name} ({content_type})\n")
    if empty_attachments:
        lines.append("Empty attachments:\n")
        for name in empty_attachments:
            lines.append(f"  {name}\n")
    if (binary_attachments or empty_attachments) and text_attachments:
        lines.append("\n")
    lines.append("\n".join(text_attachments))
    return "".join(lines)
