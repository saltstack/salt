"""
Per-type override probe for the ``dummy`` resource type.

Ships a single ``dummy_probe.whoami`` verb under
``salt/resources/dummy/modules/`` whose only purpose is to be
reachable through the per-type overlay dir but under a module name
that does NOT collide with any common-cross-type module
(``grains`` / ``saltutil`` / ``state`` / ``sys`` / ``test``).

The per-type-override reachability regression test uses this verb:
if a loader change drops the per-type overlay dir from
``_module_dirs``, ``dummy_probe.whoami`` disappears and the test
fails.
"""

import logging

log = logging.getLogger(__name__)


def whoami():
    """
    Return the string ``"dummy-per-type-override"``.

    Pure sentinel; reaching this function is proof the per-type
    overlay dir was walked by :func:`salt.loader.resource_modules`.

    CLI Example:

    .. code-block:: bash

        salt my-dummy-01 dummy_probe.whoami
    """
    return "dummy-per-type-override"
