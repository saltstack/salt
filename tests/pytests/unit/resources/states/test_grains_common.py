"""
Unit coverage for the common ``salt.resources.states.grains`` state module.

Exercises each verb's state-return shape, test-mode handling, and
error-propagation path in isolation -- with ``__salt__`` + ``__opts__``
patched directly on the module, no state engine, no real overlay file.
The overlay's wire-correctness lives in the execution module's tests
(``test_grains_common.py``) and in the end-to-end ``state.apply``
integration test.
"""

import salt.resources.states.grains as grains_state
from salt.exceptions import SaltInvocationError
from tests.support.mock import MagicMock, patch

pytestmark = []


_SENTINEL = grains_state._NOT_SET


class _StubSalt(dict):
    """Minimal ``__salt__`` stub that exposes ``grains.*`` verbs by key."""


def _stub_salt(get_map=None, setval=None, delval=None, append=None):
    """
    Build a ``__salt__`` stub keyed by function name.

    ``get_map``: dict(name -> returned value) consulted by ``grains.get``;
      names absent from the map return the ``default`` kwarg.
    """
    get_map = get_map or {}

    def _get(name, default=None, delimiter=":"):
        return get_map.get(name, default)

    return _StubSalt(
        {
            "grains.get": _get,
            "grains.setval": setval or MagicMock(return_value={}),
            "grains.delval": delval or MagicMock(return_value={}),
            "grains.append": append or MagicMock(return_value={}),
        }
    )


# ---------------------------------------------------------------------------
# exists
# ---------------------------------------------------------------------------


def test_exists_returns_true_when_grain_present():
    """``exists`` returns ``result=True`` + comment ``"Grain exists"``."""
    salt_stub = _stub_salt(get_map={"owner": "alice"})
    with patch.object(grains_state, "__salt__", salt_stub, create=True):
        ret = grains_state.exists("owner")
    assert ret == {
        "name": "owner",
        "result": True,
        "changes": {},
        "comment": "Grain exists",
    }


def test_exists_returns_true_for_none_value():
    """
    A grain explicitly set to ``None`` still exists -- only an absent
    key returns ``result=False``.  Mirrors stock
    :func:`salt.states.grains.exists`.
    """
    salt_stub = _stub_salt(get_map={"owner": None})
    with patch.object(grains_state, "__salt__", salt_stub, create=True):
        ret = grains_state.exists("owner")
    assert ret["result"] is True
    assert ret["comment"] == "Grain exists"


def test_exists_returns_false_when_grain_missing():
    """``exists`` returns ``result=False`` + stock parity comment."""
    salt_stub = _stub_salt(get_map={})  # grains.get returns the sentinel
    with patch.object(grains_state, "__salt__", salt_stub, create=True):
        ret = grains_state.exists("missing-key")
    assert ret == {
        "name": "missing-key",
        "result": False,
        "changes": {},
        "comment": "Grain does not exist",
    }


# ---------------------------------------------------------------------------
# present
# ---------------------------------------------------------------------------


def test_present_no_op_when_value_matches():
    """
    ``present`` returns ``result=True`` + no changes when the overlay
    already carries ``name=value``.
    """
    salt_stub = _stub_salt(get_map={"owner": "alice"})
    with patch.object(grains_state, "__salt__", salt_stub, create=True), patch.object(
        grains_state, "__opts__", {"test": False}, create=True
    ):
        ret = grains_state.present("owner", "alice")
    assert ret == {
        "name": "owner",
        "result": True,
        "changes": {},
        "comment": "Grain 'owner' is already set to the requested value.",
    }
    salt_stub["grains.setval"].assert_not_called()


def test_present_writes_when_overlay_disagrees():
    """
    ``present`` delegates to ``grains.setval`` when the overlay's
    value differs, and reports the change dict.
    """
    setval = MagicMock(return_value={"owner": "alice"})
    salt_stub = _stub_salt(get_map={"owner": "bob"}, setval=setval)
    with patch.object(grains_state, "__salt__", salt_stub, create=True), patch.object(
        grains_state, "__opts__", {"test": False}, create=True
    ):
        ret = grains_state.present("owner", "alice")
    assert ret["result"] is True
    assert ret["changes"] == {"old": "bob", "new": "alice"}
    assert "Set grain 'owner'" in ret["comment"]
    setval.assert_called_once_with("owner", "alice")


def test_present_test_mode_reports_proposed_change():
    """
    Under ``__opts__['test']`` ``present`` returns ``result=None``
    with the proposed change dict and makes no call to setval.
    """
    setval = MagicMock()
    salt_stub = _stub_salt(get_map={"owner": "bob"}, setval=setval)
    with patch.object(grains_state, "__salt__", salt_stub, create=True), patch.object(
        grains_state, "__opts__", {"test": True}, create=True
    ):
        ret = grains_state.present("owner", "alice")
    assert ret["result"] is None
    assert ret["changes"] == {"old": "bob", "new": "alice"}
    setval.assert_not_called()


def test_present_surfaces_reserved_key_error():
    """
    Reserved keys raise ``SaltInvocationError`` from the common
    execution module's ``_reject_reserved`` guard; ``present``
    surfaces that as ``result=False`` instead of propagating.
    """
    setval = MagicMock(
        side_effect=SaltInvocationError("Grain 'resource_id' is reserved")
    )
    salt_stub = _stub_salt(setval=setval)
    with patch.object(grains_state, "__salt__", salt_stub, create=True), patch.object(
        grains_state, "__opts__", {"test": False}, create=True
    ):
        ret = grains_state.present("resource_id", "attacker-chosen")
    assert ret["result"] is False
    assert "Unable to set grain" in ret["comment"]
    assert "reserved" in ret["comment"]


# ---------------------------------------------------------------------------
# absent
# ---------------------------------------------------------------------------


def test_absent_no_op_when_already_absent():
    """``absent`` short-circuits when the grain is not in the overlay."""
    salt_stub = _stub_salt()  # no entries
    with patch.object(grains_state, "__salt__", salt_stub, create=True), patch.object(
        grains_state, "__opts__", {"test": False}, create=True
    ):
        ret = grains_state.absent("deprecated")
    assert ret["result"] is True
    assert ret["changes"] == {}
    salt_stub["grains.delval"].assert_not_called()


def test_absent_sets_none_when_non_destructive():
    """Non-destructive ``absent`` calls ``delval(destructive=False)``."""
    delval = MagicMock()
    salt_stub = _stub_salt(get_map={"deprecated": "old"}, delval=delval)
    with patch.object(grains_state, "__salt__", salt_stub, create=True), patch.object(
        grains_state, "__opts__", {"test": False}, create=True
    ):
        ret = grains_state.absent("deprecated")
    assert ret["result"] is True
    assert ret["changes"] == {"old": "old", "new": None}
    delval.assert_called_once_with("deprecated", destructive=False)


def test_absent_destructive_removes_key():
    """Destructive ``absent`` calls ``delval(destructive=True)``."""
    delval = MagicMock()
    salt_stub = _stub_salt(get_map={"deprecated": "old"}, delval=delval)
    with patch.object(grains_state, "__salt__", salt_stub, create=True), patch.object(
        grains_state, "__opts__", {"test": False}, create=True
    ):
        ret = grains_state.absent("deprecated", destructive=True)
    assert ret["result"] is True
    assert ret["changes"] == {"old": "old", "new": None}
    delval.assert_called_once_with("deprecated", destructive=True)


# ---------------------------------------------------------------------------
# list_present / list_absent
# ---------------------------------------------------------------------------


def test_list_present_appends_when_value_missing():
    """``list_present`` appends when the value is not in the list."""
    append = MagicMock()
    salt_stub = _stub_salt(get_map={"roles": ["web"]}, append=append)
    # Second call to grains.get after the append returns the new list
    salt_stub["grains.get"] = MagicMock(side_effect=[["web"], ["web", "db"]])
    with patch.object(grains_state, "__salt__", salt_stub, create=True), patch.object(
        grains_state, "__opts__", {"test": False}, create=True
    ):
        ret = grains_state.list_present("roles", "db")
    assert ret["result"] is True
    assert ret["changes"] == {"old": ["web"], "new": ["web", "db"]}
    append.assert_called_once_with("roles", "db", delimiter=":")


def test_list_present_no_op_when_value_present():
    """``list_present`` is a no-op when ``value in current``."""
    append = MagicMock()
    salt_stub = _stub_salt(get_map={"roles": ["web", "db"]}, append=append)
    with patch.object(grains_state, "__salt__", salt_stub, create=True), patch.object(
        grains_state, "__opts__", {"test": False}, create=True
    ):
        ret = grains_state.list_present("roles", "db")
    assert ret["result"] is True
    assert ret["changes"] == {}
    append.assert_not_called()


def test_list_present_refuses_scalar_target():
    """
    ``list_present`` against a scalar grain returns ``result=False``
    with a clear comment pointing to ``grains.append convert=True``.
    """
    salt_stub = _stub_salt(get_map={"owner": "alice"})
    with patch.object(grains_state, "__salt__", salt_stub, create=True), patch.object(
        grains_state, "__opts__", {"test": False}, create=True
    ):
        ret = grains_state.list_present("owner", "bob")
    assert ret["result"] is False
    assert "not a list" in ret["comment"]


def test_list_absent_removes_value_from_list():
    """``list_absent`` writes the pruned list via ``setval``."""
    setval = MagicMock()
    salt_stub = _stub_salt(get_map={"roles": ["web", "db"]}, setval=setval)
    with patch.object(grains_state, "__salt__", salt_stub, create=True), patch.object(
        grains_state, "__opts__", {"test": False}, create=True
    ):
        ret = grains_state.list_absent("roles", "db")
    assert ret["result"] is True
    assert ret["changes"] == {"old": ["web", "db"], "new": ["web"]}
    setval.assert_called_once_with("roles", ["web"])


def test_list_absent_no_op_when_value_already_absent():
    """``list_absent`` is a no-op when the value isn't in the list."""
    setval = MagicMock()
    salt_stub = _stub_salt(get_map={"roles": ["web"]}, setval=setval)
    with patch.object(grains_state, "__salt__", salt_stub, create=True), patch.object(
        grains_state, "__opts__", {"test": False}, create=True
    ):
        ret = grains_state.list_absent("roles", "db")
    assert ret["result"] is True
    assert ret["changes"] == {}
    setval.assert_not_called()


# ---------------------------------------------------------------------------
# append
# ---------------------------------------------------------------------------


def test_append_dedups_against_existing_list():
    """``append`` is a no-op when the value is already in the list."""
    exec_append = MagicMock()
    salt_stub = _stub_salt(get_map={"roles": ["web"]}, append=exec_append)
    with patch.object(grains_state, "__salt__", salt_stub, create=True), patch.object(
        grains_state, "__opts__", {"test": False}, create=True
    ):
        ret = grains_state.append("roles", "web")
    assert ret["result"] is True
    assert ret["changes"] == {}
    exec_append.assert_not_called()


def test_append_calls_execution_append_otherwise():
    """``append`` delegates to the common ``grains.append`` verb."""
    exec_append = MagicMock()
    salt_stub = _stub_salt(get_map={"roles": ["web"]}, append=exec_append)
    salt_stub["grains.get"] = MagicMock(side_effect=[["web"], ["web", "db"]])
    with patch.object(grains_state, "__salt__", salt_stub, create=True), patch.object(
        grains_state, "__opts__", {"test": False}, create=True
    ):
        ret = grains_state.append("roles", "db")
    assert ret["result"] is True
    exec_append.assert_called_once_with("roles", "db", convert=False, delimiter=":")
