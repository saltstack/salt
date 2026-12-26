"""
    tests.integration.shell.master_tops
    ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
"""

import platform

import pytest

import salt.utils.platform
from tests.support.case import ShellCase


@pytest.mark.windows_whitelisted
class MasterTopsTest(ShellCase):

    _call_binary_ = "salt"

    @pytest.mark.skipif(
        salt.utils.platform.is_windows() and platform.machine().upper() == "ARM64",
        reason="Windows ARM64 CI: master_tops show_top unreliable under IPC timeouts",
    )
    @pytest.mark.slow_test
    def test_custom_tops_gets_utilized(self):
        resp = self.run_call("state.show_top")
        self.assertTrue(any("master_tops_test" in _x for _x in resp))
