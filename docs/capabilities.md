# Z01 capability manifest

Static lower bound. Read files under the three supplied roots, following directory
links once per real directory and file links on read. Excluded VCS internals,
bytecode, virtual environments and PKI. Read 108 state-tree files, 37 pillar-tree
files and 1,048 checkout files including non-template assets. Checked readable
master, minion and fragment configuration separately. No rendering, importing
extensions, executing setup scripts or resolving live targets. Python AST imports
and subscripts, literal calls, top and requisite patterns and metadata distinguish
the following evidence. Templates may generate more calls.

## Core

* Single master, persistent minion, signed key exchange, publisher ACLs, PAM
  external auth, local job cache, event bus, remote execution and state compiler.
  Configured mine.update schedule needs mine, network.fqdns and scheduler support.
  No active beacon, reactor, engine or custom returner identified in readable
  configuration. No demonstrated active orchestration runner. Keep state runner
  and saltutil.cmd for orchestration and extension dispatch.
* Local roots, base, salt://, cp.hash_file, includes, Jinja imports and macros,
  jinja|yaml, pillar.get, indexed pillar, grains.get/item/filter_by, slsutil.merge,
  renderer and serialize. Glob, compound and grain matching include G@ and P@.
  Grain keys include id, master, init, kernel, os, os_family, osarch, oscodename,
  cpuarch, virtual, pythonexecutable, ipv4, domain, osmajorrelease, osrelease_info,
  lvm and virtual_subtype. Platform branches include Debian, Ubuntu, Raspbian
  and Windows. No private grain values recorded.
* require, require_in, watch, watch_in, onchanges, onchanges_in, order, onlyif,
  unless, creates, use and module.run/wait. Failure must block dependents.

## Compatibility

* State tree calls archive.extracted, cmd.run, file.absent/directory/exists/managed/
  replace/serialize/symlink, group.present, user.present, mount.fstab_present/
  mounted, pkg.installed/latest/uptodate, pkgrepo.managed, service.dead/running,
  chocolatey.installed/uninstalled, test.fail_without_changes/nop, hassio.present,
  hermes.present and uv_tool_pkg.install.
* pkg.installed → virtual pkg → aptpkg on Debian → pkg_resource.parse_targets,
  lowpkg via dpkg_lowpkg, cmdmod as cmd, file, salt.utils.pkg.deb and apt/dpkg
  programs. pkgrepo uses aptpkg helpers directly. systemd_service and Debian
  fallback providers implement service. useradd/groupadd and linux_shadow
  provide accounts. Windows routes through win_pkg, win_file, win_service,
  win_useradd, registry helpers and Chocolatey. Retain chocolatey.list and
  chocolatey.chocolatey_version. Linux Homebrew explicitly loads mac_brew_pkg.
* Additional checkout candidates include file.append/blockreplace/line/prepend/
  recurse/rename, git.latest/config_set/checkout/current_branch, cron.present/absent,
  debconf.set, grains.present, host.present/absent, ini.options_present,
  kmod.present, locale.present/system, lvm.lv_present/pv_present/vg_present,
  mount.swap/unmounted/rm_fstab, network.managed/routes/system, pip.installed,
  pkg.purged/removed/refresh_db/mod_repo, pkgrepo.absent, ssh_auth.present/absent,
  sysctl.present, sysfs.write, timezone.system, partition.mklabel/mkpart/probe,
  xfs.mkfs, user.absent/chshell, reg.present, system.reboot/set_computer_name,
  dsc and wua. These include conditional branches in reusable formulas.
* Injected calls include cmd.retcode/run/run_all/shell/powershell, config.get,
  defaults.merge, dig.A/AAAA, environ.get/setenv, file.contains_regex/
  directory_exists/dirname/file_exists/get_user/gid_to_group, hashutil.base64_b64encode,
  hosts.list_hosts, log.debug/error/warning, mine.get, pkg.version,
  saltutil.refresh_grains, service.available/status/restart/systemctl_reload,
  sys.list_functions, user.info/primary_group. Preserve virtual names, aliases
  and injected __salt__, __utils__, __opts__, __context__ and __resource__.
* External code includes APK, Chocolatey, container, Homebrew, npm, Steam and uv
  tool package adapters, WSL, Linux host and netlink helpers, MooseFS, OVS,
  network checks and Tailscale. Calls include docker_container_pkg.filter_names/
  list_actionable, uv_tool_pkg.version, linux_netlink.ls, ovs_config.list/remove/set,
  tailscale.dns_diff/enroll/policy_reconcile/serve_diff/status. No live tests.
  Direct imports include salt.defaults.exitcodes, exceptions, loader.raw_mod,
  loader.states, state.HighState and utils.path/platform/resources/versions/yaml.
  One pyproject declares salt.loader and no project dependencies. Also found
  setup.py and requirements.txt. Imports include requests, Jinja2, YAML and
  evaluation code referencing gepa. Documentation tooling includes Sphinx.

## Remove

REST by maintainer decision, cloud deployment, unrelated OS providers,
database integrations, proxy examples and upstream publishing and test machinery.

## Unresolved

Verify generated Jinja dispatch, legacy aliases, Python-rendered SLS, conditional
checkout includes and module.run targets against sanitized fixtures. Confirm
sources for hassio, hermes, openwrt.run, alternatives states, Open vSwitch and
pdbedit before certification. Stock availability varies even at the reference
revision. Three checkout Python files outside the usual provider directories have
Python 2 print syntax. One computed template subscript needs runtime evidence.
The configuration walk encountered two permission errors. The 13 readable
configuration files establish positive requirements only. No directories
were probed with elevated privileges for discovery. Confirm actual
Windows update and winrepo paths offline. No endpoint census was attempted.
