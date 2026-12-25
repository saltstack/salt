"""
Unit tests for salt.config.syndic_config
"""

import salt.config


def _syndic_opts(tmp_path, master="", minion=""):
    master_conf = tmp_path / "master"
    master_conf.write_text(
        f"root_dir: {tmp_path}\nsyndic_master: 127.0.0.1\n{master}", encoding="utf-8"
    )
    minion_conf = tmp_path / "minion"
    minion_conf.write_text(
        f"root_dir: {tmp_path}\nid: syndic\n{minion}", encoding="utf-8"
    )
    return salt.config.syndic_config(str(master_conf), str(minion_conf))


def test_syndic_retries_is_read_from_the_master_config(tmp_path):
    """
    syndic_retries is a master option. The minion defaults, which are merged
    over the master options, must not replace it.
    """
    assert _syndic_opts(tmp_path)["syndic_retries"] == 3
    assert _syndic_opts(tmp_path, master="syndic_retries: 20\n")["syndic_retries"] == 20


def test_syndic_retries_in_the_minion_config_takes_precedence(tmp_path):
    """
    The minion config was the only place where the option had an effect, so a
    value set there keeps working.
    """
    opts = _syndic_opts(
        tmp_path, master="syndic_retries: 20\n", minion="syndic_retries: 7\n"
    )
    assert opts["syndic_retries"] == 7
