import os
import platform

import pytest

import salt.utils.platform
from tests.support.case import ShellCase, SPMCase

_SKIP_WINDOWS_ARM64 = pytest.mark.skipif(
    salt.utils.platform.is_windows() and platform.machine().upper() == "ARM64",
    reason="Windows ARM64 CI: spm install assertions flaky under IPC/env timeouts",
)


@pytest.mark.windows_whitelisted
class SPMTest(ShellCase, SPMCase):
    """
    Test spm script
    """

    @pytest.mark.slow_test
    def test_spm_help(self):
        """
        test --help argument for spm
        """
        expected_args = ["--version", "--assume-yes", "--help"]
        output = self.run_spm("--help")
        for arg in expected_args:
            self.assertIn(arg, "".join(output))

    @pytest.mark.slow_test
    def test_spm_bad_arg(self):
        """
        test correct output when bad argument passed
        """
        expected_args = ["--version", "--assume-yes", "--help"]
        output = self.run_spm("doesnotexist")
        for arg in expected_args:
            self.assertIn(arg, "".join(output))

    @_SKIP_WINDOWS_ARM64
    @pytest.mark.slow_test
    def test_spm_assume_yes(self):
        """
        test spm install with -y arg
        """
        config = self._spm_config(assume_yes=False)
        self._spm_build_files(config)

        spm_file = os.path.join(config["spm_build_dir"], "apache-201506-2.spm")

        build = self.run_spm(f"build {self.formula_dir} -c {self._tmp_spm}")

        install = self.run_spm(f"install {spm_file} -c {self._tmp_spm} -y")

        self.assertTrue(
            os.path.exists(os.path.join(config["formula_path"], "apache", "apache.sls"))
        )

    @_SKIP_WINDOWS_ARM64
    @pytest.mark.slow_test
    def test_spm_force(self):
        """
        test spm install with -f arg
        """
        config = self._spm_config(assume_yes=False)
        self._spm_build_files(config)

        spm_file = os.path.join(config["spm_build_dir"], "apache-201506-2.spm")

        build = self.run_spm(f"build {self.formula_dir} -c {self._tmp_spm}")

        install = self.run_spm(f"install {spm_file} -c {self._tmp_spm} -y")

        self.assertTrue(
            os.path.exists(os.path.join(config["formula_path"], "apache", "apache.sls"))
        )

        # check if it forces the install after its already been installed it
        install = self.run_spm(f"install {spm_file} -c {self._tmp_spm} -y -f")

        self.assertEqual(["... installing apache"], install)
