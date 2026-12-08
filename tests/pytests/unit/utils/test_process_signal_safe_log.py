"""
Tests for :py:func:`salt.utils.process.signal_safe_log`

See https://github.com/saltstack/salt/issues/67735
"""

import io
import logging

import pytest

import salt.utils.process


@pytest.fixture
def stream():
    return io.StringIO()


@pytest.fixture
def handler(stream):
    root = logging.getLogger()
    handler = logging.StreamHandler(stream)
    handler.setLevel(logging.DEBUG)
    old_level = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    try:
        yield handler
    finally:
        root.removeHandler(handler)
        root.setLevel(old_level)


@pytest.fixture
def logger():
    return logging.getLogger("tests.signal_safe_log")


def test_signal_safe_log_logs_when_no_write_in_progress(handler, stream, logger):
    salt.utils.process.signal_safe_log(logger, logging.INFO, "hello %s", "world")
    assert "hello world" in stream.getvalue()


def test_signal_safe_log_drops_message_when_write_in_progress(handler, stream, logger):
    """
    A signal handler interrupting the main thread while it holds a handler's
    lock (i.e. mid-write) must not log, otherwise the nested write to stderr
    raises "reentrant call inside <_io.BufferedWriter>".
    """
    with handler.lock:
        salt.utils.process.signal_safe_log(logger, logging.INFO, "should be dropped")
    assert stream.getvalue() == ""
    # Once the lock is released, logging works again
    salt.utils.process.signal_safe_log(logger, logging.INFO, "logged afterwards")
    assert "logged afterwards" in stream.getvalue()


def test_signal_safe_log_ignores_handlers_without_a_lock(handler, stream, logger):
    """
    ``_log_write_in_progress`` must tolerate handlers whose ``lock`` is not an
    ``RLock`` (and therefore has no ``_is_owned`` method), or whose ``lock``
    attribute is missing entirely. In that case the handler is treated as "not
    writing", so ``signal_safe_log`` logs normally via other handlers.
    """

    class _NoLockHandler(logging.Handler):
        """A handler whose ``lock`` is not an ``RLock`` (has no ``_is_owned``)."""

        def __init__(self):
            super().__init__(level=logging.DEBUG)
            # Overwrite the ``RLock`` that ``Handler.__init__`` installed with a
            # plain object. ``_log_write_in_progress`` must treat this as "not
            # currently writing" instead of raising.
            self.lock = object()

        def handle(self, record):  # bypass stdlib's ``with self.lock:``
            self.emit(record)
            return record

        def emit(self, record):
            # Don't write anywhere; this handler exists solely to exercise the
            # "unusual lock" code path in ``_log_write_in_progress``.
            pass

    extra_handler = _NoLockHandler()
    root = logging.getLogger()
    root.addHandler(extra_handler)
    try:
        salt.utils.process.signal_safe_log(logger, logging.INFO, "no lock")
        assert "no lock" in stream.getvalue()
    finally:
        root.removeHandler(extra_handler)
