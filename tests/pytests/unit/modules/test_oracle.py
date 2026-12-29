"""
    :codeauthor: Rahul Handay <rahulha@saltstack.com>

    Test cases for salt.modules.oracle
"""

import os

import pytest

import salt.modules.oracle as oracle
import salt.utils.data
import salt.utils.secret
from tests.support.mock import MagicMock, patch


@pytest.fixture
def configure_loader_modules():
    return {oracle: {"cx_Oracle": object()}}


def test_run_query():
    """
    Test for Run SQL query and return result
    """
    with patch.object(oracle, "_connect", MagicMock()) as mock_connect:
        mock_connect.cursor.execute.fetchall.return_value = True
        with patch.object(oracle, "show_dbs", MagicMock()):
            assert oracle.run_query("db", "query")


def test_show_dbs():
    """
    Test for Show databases configuration from pillar. Filter by `*args`
    """
    with patch.dict(oracle.__salt__, {"pillar.get": MagicMock(return_value="a")}):
        assert oracle.show_dbs("A", "B") == {"A": "a", "B": "a"}

        assert oracle.show_dbs() == "a"


def test_version():
    """
    Test for Server Version (select banner  from v$version)
    """
    with patch.dict(oracle.__salt__, {"pillar.get": MagicMock(return_value="a")}):
        with patch.object(oracle, "run_query", return_value="A"):
            assert oracle.version() == {}


def test_client_version():
    """
    Test for Oracle Client Version
    """
    with patch.object(oracle, "cx_Oracle", MagicMock(side_effect=MagicMock())):
        assert oracle.client_version() == ""


def test_show_pillar():
    """
    Test for Show Pillar segment oracle.*
    """
    with patch.dict(oracle.__salt__, {"pillar.get": MagicMock(return_value="a")}):
        assert oracle.show_pillar("item") == "a"


def _pillar_get(pillar):
    """
    Build a fake pillar.get that returns real values and asserts that the
    deprecated unmask kwarg is not passed.
    """

    def fake_pillar_get(key, default=None, *args, **kwargs):
        assert "unmask" not in kwargs, (
            "the unmask kwarg is deprecated and must not be passed by"
            " Salt's own call sites"
        )
        return salt.utils.data.traverse_dict_and_list(pillar, key, default)

    return fake_pillar_get


def test_show_dbs_returns_real_uri():
    """
    show_dbs(db) must return the real connection uri because run_query()
    feeds it to _connect(), and it must not pass pillar.get's deprecated
    unmask kwarg.
    """
    real_uri = "scott/tiger@oradb1:1521/orcl"
    fake_get = _pillar_get({"oracle": {"dbs": {"my_db": {"uri": real_uri}}}})
    with patch.dict(oracle.__salt__, {"pillar.get": fake_get}):
        assert oracle.show_dbs("my_db") == {"my_db": {"uri": real_uri}}


def test_run_query_connects_with_real_uri():
    """
    run_query() must pass the real uri to _connect().
    """
    real_uri = "scott/tiger@oradb1:1521/orcl"
    fake_get = _pillar_get({"oracle": {"dbs": {"my_db": {"uri": real_uri}}}})
    with patch.dict(oracle.__salt__, {"pillar.get": fake_get}):
        with patch.object(oracle, "_connect", MagicMock()) as mock_connect:
            oracle.run_query("my_db", "select 1 from dual")
    mock_connect.assert_called_once_with(real_uri)
    assert salt.utils.secret.REDACT_PLACEHOLDER not in mock_connect.call_args.args[0]


def test_show_env():
    """
    Test for Show Environment used by Oracle Client
    """
    with patch.object(
        os,
        "environ",
        return_value={
            "PATH": "PATH",
            "ORACLE_HOME": "ORACLE_HOME",
            "TNS_ADMIN": "TNS_ADMIN",
            "NLS_LANG": "NLS_LANG",
        },
    ):
        assert oracle.show_env() == {}
