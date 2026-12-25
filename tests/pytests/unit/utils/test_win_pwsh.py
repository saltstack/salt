"""
Test cases for salt.utils.win_pwsh
"""

import importlib.util
import sys

import pytest

import salt.utils.win_pwsh as win_pwsh
from tests.support.mock import patch

pytestmark = [
    pytest.mark.windows_whitelisted,
    pytest.mark.skip_unless_on_windows,
]


@pytest.mark.parametrize(
    "error",
    [
        "ImportError('No module named clr')",
        # This is what pythonnet raises with .NET Framework older than 4.7.2
        "RuntimeError('Failed to resolve Python.Runtime.Loader.Initialize')",
    ],
)
def test_import_when_clr_does_not_load(error, tmp_path):
    """
    Test that the module can be imported when pythonnet is missing or broken.
    The firewall and lgpo modules only need run_dict, which works without it.
    """
    (tmp_path / "clr.py").write_text(f"raise {error}\n")
    spec = importlib.util.spec_from_file_location("win_pwsh_test", win_pwsh.__file__)
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules), patch("sys.path", [str(tmp_path), *sys.path]):
        sys.modules.pop("clr", None)
        spec.loader.exec_module(module)

    assert module.HAS_CLR is False
    assert module.HAS_PWSH_SDK is False
    assert module.run_dict("@{ foo = 'bar' }") == {"foo": "bar"}
