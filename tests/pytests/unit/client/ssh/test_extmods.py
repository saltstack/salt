import copy
import os
import re

import salt.client.ssh
import salt.fileclient
from tests.support.mock import MagicMock, patch

# dynamic module types that were missing from the extension modules tarball
DYNAMIC_MODULE_TYPES = {
    "beacons": "cert_info.py",
    "clouds": "provider.py",
    "engines": "engine.py",
    "executors": "direct_call.py",
    "log_handlers": "log_handler.py",
    "matchers": "cache_match.py",
    "output": "highstate.py",
    "pillar": "saltclass.py",
    "proxy": "deltaproxy.py",
    "resources": "resource.py",
    "sdb": "env.py",
    "serializers": "configparser.py",
    "thorium": "calc.py",
}


def test_internal_modules_are_not_synced_as_extmods(master_opts):
    fsclient = salt.fileclient.FSClient(master_opts)
    tar = MagicMock()
    with patch("tarfile.open", return_value=tar):
        salt.client.ssh.mod_data(fsclient)
    ptrn = re.compile(
        r".*/salt/(modules|states|grains|renderers|returners|utils)/\w+\.py$"
    )
    for call in tar.add.call_args_list:
        assert not ptrn.match(call[0][0])


def test_all_dynamic_module_types_are_synced_as_extmods(tmp_path, master_opts):
    """
    Every dynamic module type placed in the file roots has to end up in the
    extension modules tarball, not just the hardcoded subset.
    """
    roots = tmp_path / "roots"
    for ref, filename in DYNAMIC_MODULE_TYPES.items():
        mod_dir = roots / f"_{ref}"
        mod_dir.mkdir(parents=True)
        (mod_dir / filename).write_text("def __virtual__():\n    return True\n")

    opts = copy.deepcopy(master_opts)
    opts["file_roots"] = {"base": [str(roots)]}
    opts["extension_modules"] = str(tmp_path / "extension_modules")
    opts["cachedir"] = str(tmp_path / "cache")
    fsclient = salt.fileclient.FSClient(opts)
    tar = MagicMock()
    with patch("tarfile.open", return_value=tar):
        salt.client.ssh.mod_data(fsclient)
    synced = {call[0][1] for call in tar.add.call_args_list}
    missing = [
        os.path.join(ref, filename)
        for ref, filename in DYNAMIC_MODULE_TYPES.items()
        if os.path.join(ref, filename) not in synced
    ]
    assert not missing, f"module types missing from ext_mods: {missing}"
