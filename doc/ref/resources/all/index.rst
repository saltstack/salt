.. _all-salt.resources.types:

==========================
Resource types
==========================

In-tree resource types shipped with Salt. Resource types in extensions
follow the same shape under ``saltext.<ext>.resources.<rtype>``.

.. currentmodule:: salt.resources

.. autosummary::
    :toctree:
    :template: autosummary.rst.tmpl

    dummy
    ssh

Common cross-type modules:

.. toctree::
    :maxdepth: 1

    salt.resources.modules.grains
    salt.resources.modules.pillar
    salt.resources.modules.saltutil
    salt.resources.modules.state
    salt.resources.modules.sys
    salt.resources.modules.test
    salt.resources.states.grains

Per-type submodules:

.. toctree::
    :maxdepth: 1

    salt.resources.dummy.modules.dummy_probe
    salt.resources.ssh.modules.cmd
    salt.resources.ssh.modules.pkg
    salt.resources.ssh.modules.state
    salt.resources.ssh.modules.test
