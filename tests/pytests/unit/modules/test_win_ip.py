"""
    :codeauthor: Jayesh Kariya <jayeshk@saltstack.com>

    Test cases for salt.modules.win_ip
"""

import pytest

import salt.modules.win_ip as win_ip
from salt.exceptions import SaltInvocationError
from tests.support.mock import patch


def test_virtual_when_clr_does_not_load():
    """
    Test that the reason names both requirements. pythonnet is part of the
    Windows packages, but it does not load with an old .NET Framework.
    """
    with patch("salt.utils.platform.is_windows", return_value=True), patch(
        "salt.utils.win_pwsh.HAS_CLR", False
    ):
        loaded, reason = win_ip.__virtual__()
    assert loaded is False
    assert "pythonnet" in reason
    assert ".NET Framework 4.7.2" in reason


def test_get_subnet_length():
    """
    Test get subnet length is correct.
    """
    assert win_ip.get_subnet_length("255.255.255.0") == 24
    pytest.raises(SaltInvocationError, win_ip.get_subnet_length, "255.255.0")
