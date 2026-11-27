"""
Unit coverage for the common ``salt.resources.modules.test`` module.

Mirrors stock :mod:`salt.modules.test` surface in salt resource dispatch
context. Tests exercise each verb in isolation with ``__resource__``
patched manually -- no minion, no loader.
"""

import pytest

import salt.resources.modules.test as test_mod
import salt.version
from tests.support.mock import patch

pytestmark = []


@pytest.fixture
def resource_ctx():
    """
    ``__resource__`` dunder stub with a valid id + type pair, mimicking
    what the resource loader packs into the module globals at dispatch
    time.
    """
    with patch.object(
        test_mod,
        "__resource__",
        {"id": "dummy-01", "type": "dummy"},
        create=True,
    ):
        yield


def test_module_has_no_virtual_gate():
    """
    The common ``test`` module lives under
    ``salt/resources/modules/`` which is probed only by
    :func:`salt.loader.resource_modules`; it is never reachable from
    the managing minion's own loader. Deny-by-default comes from the
    probed-directory list, not a runtime gate.
    """
    assert not hasattr(test_mod, "__virtual__")


def test_ping_returns_true(resource_ctx):
    """
    ``ping()`` returns the Python literal ``True`` when the resource
    plugin does not expose a ``<rtype>.ping`` -- the fallback path.
    """
    with patch.object(test_mod, "__resource_funcs__", {}, create=True):
        assert test_mod.ping() is True


def test_ping_delegates_to_plugin_when_present(resource_ctx):
    """
    ``ping()`` delegates to ``__resource_funcs__["<rtype>.ping"]`` when
    the resource plugin exposes it, returning the plugin's return value
    verbatim. Lets operators probe the actual managed device's liveness
    rather than just "dispatch reached the module".
    """

    def plugin_ping():
        return "plugin-returned-this"

    with patch.object(
        test_mod,
        "__resource_funcs__",
        {"dummy.ping": plugin_ping},
        create=True,
    ):
        result = test_mod.ping()
    assert result == "plugin-returned-this"


def test_ping_falls_back_when_no_resource_funcs(resource_ctx):
    """
    If ``__resource_funcs__`` is missing from the module globals
    entirely (rather than being an empty dict), ``ping()`` still returns
    ``True`` -- the probe must never raise.
    """
    # Patch to None to simulate "attribute not set at all"
    with patch.object(test_mod, "__resource_funcs__", None, create=True):
        assert test_mod.ping() is True


def test_echo_returns_input_unchanged(resource_ctx):
    """
    ``echo(text)`` returns ``text`` byte-for-byte.
    """
    assert test_mod.echo("Hello, world.") == "Hello, world."
    assert test_mod.echo("") == ""
    assert test_mod.echo(42) == 42  # non-str inputs round-trip too


def test_version_returns_salt_version(resource_ctx):
    """
    ``version()`` returns :data:`salt.version.__version__` unchanged.
    """
    assert test_mod.version() == salt.version.__version__


def test_sleep_blocks_and_returns_true(resource_ctx):
    """
    ``sleep(length)`` blocks for approximately ``length`` seconds and
    then returns ``True``.
    """
    import time

    start = time.monotonic()
    result = test_mod.sleep(0.05)
    elapsed = time.monotonic() - start
    assert result is True
    assert elapsed >= 0.04  # small jitter tolerance


def test_sleep_zero_returns_true(resource_ctx):
    """
    ``sleep(0)`` returns immediately with ``True``.
    """
    assert test_mod.sleep(0) is True


def test_nop_accepts_arbitrary_args(resource_ctx):
    """
    ``nop(*args, **kwargs)`` returns ``True`` regardless of what is
    passed in.
    """
    assert test_mod.nop() is True
    assert test_mod.nop("foo", "bar", baz="qux") is True


def test_true_returns_true(resource_ctx):
    """
    ``true_()`` returns the Python literal ``True``.
    """
    assert test_mod.true_() is True


def test_false_returns_false(resource_ctx):
    """
    ``false_()`` returns the Python literal ``False``.
    """
    assert test_mod.false_() is False
