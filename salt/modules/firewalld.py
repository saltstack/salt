"""
Support for firewalld.

.. versionadded:: 2015.2.0
"""

import logging
import os
import re

import salt.utils.path
from salt.exceptions import CommandExecutionError

log = logging.getLogger(__name__)


def __virtual__():
    """
    Check to see if firewall-cmd exists
    """
    if salt.utils.path.which("firewall-cmd"):
        return True

    return (
        False,
        "The firewalld execution module cannot be loaded: the firewall-cmd binary is"
        " not in the path.",
    )


def __in_transaction():
    """
    Return True when running inside a transactional-update snapshot, where
    the firewalld daemon (and dbus) are not reachable.
    """
    return bool(os.environ.get("TRANSACTIONAL_UPDATE"))


def __firewall_cmd(cmd):
    """
    Return the firewall-cmd location

    Inside a transaction (transactional systems such as openSUSE MicroOS)
    dbus is not available, so ``firewall-offline-cmd`` is used instead. It
    edits the permanent configuration directly, so ``--permanent`` is not
    accepted and runtime-only operations (``--reload``) are no-ops.
    """
    binary = salt.utils.path.which("firewall-cmd")
    if __in_transaction():
        offline = salt.utils.path.which("firewall-offline-cmd")
        if offline:
            args = [a for a in cmd.split() if a != "--permanent"]
            if "--reload" in args:
                return "success"
            binary = offline
            cmd = " ".join(args)
        else:
            log.debug(
                "firewall-offline-cmd not found, falling back to firewall-cmd "
                "inside the transaction"
            )
    firewall_cmd = f"{binary} {cmd}"
    out = __salt__["cmd.run_all"](firewall_cmd)

    if out["retcode"] != 0:
        if not out["stderr"]:
            msg = out["stdout"]
        else:
            msg = out["stderr"]
        raise CommandExecutionError(f"firewall-cmd failed: {msg}")
    return out["stdout"]


def __mgmt(name, _type, action):
    """
    Perform zone management
    """
    # It's permanent because the 4 concerned functions need the permanent option, it's wrong without
    cmd = f"--{action}-{_type}={name} --permanent"

    return __firewall_cmd(cmd)


def __parse_zone(cmd):
    """
    Return zone information in a dictionary
    """
    _zone = {}
    id_ = ""

    for i in __firewall_cmd(cmd).splitlines():
        if i.strip():
            if re.match("^[a-z0-9]", i, re.I):
                zone_name = i.rstrip()
            else:
                if i.startswith("\t"):
                    _zone[zone_name][id_].append(i.strip())
                    continue

                (id_, val) = i.split(":", 1)

                id_ = id_.strip()

                if _zone.get(zone_name, None):
                    _zone[zone_name].update({id_: [val.strip()]})
                else:
                    _zone[zone_name] = {id_: [val.strip()]}
    return _zone


def version():
    """
    Return version from firewall-cmd

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.version
    """
    return __firewall_cmd("--version")


def reload_rules():
    """
    Reload the firewall rules, which makes the permanent configuration the new
    runtime configuration without losing state information.

    .. versionadded:: 2016.11.0

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.reload_rules
    """
    return __firewall_cmd("--reload")


def default_zone():
    """
    Print default zone for connections and interfaces

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.default_zone
    """
    return __firewall_cmd("--get-default-zone")


def list_zones(permanent=True):
    """
    List everything added for or enabled in all zones

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.list_zones
    """
    cmd = "--list-all-zones"

    if permanent:
        cmd += " --permanent"

    return __parse_zone(cmd)


def get_zones(permanent=True):
    """
    Print predefined zones

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.get_zones
    """
    cmd = "--get-zones"

    if permanent:
        cmd += " --permanent"

    return __firewall_cmd(cmd).split()


def get_services(permanent=True):
    """
    Print predefined services

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.get_services
    """
    cmd = "--get-services"

    if permanent:
        cmd += " --permanent"

    return __firewall_cmd(cmd).split()


def get_icmp_types(permanent=True):
    """
    Print predefined icmptypes

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.get_icmp_types
    """
    cmd = "--get-icmptypes"

    if permanent:
        cmd += " --permanent"

    return __firewall_cmd(cmd).split()


def new_zone(zone, restart=True):
    """
    Add a new zone

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.new_zone my_zone

    By default firewalld will be reloaded. However, to avoid reloading
    you need to specify the restart as False

    .. code-block:: bash

        salt '*' firewalld.new_zone my_zone False
    """
    out = __mgmt(zone, "zone", "new")

    if restart:

        if out == "success":
            return __firewall_cmd("--reload")

    return out


def delete_zone(zone, restart=True):
    """
    Delete an existing zone

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.delete_zone my_zone

    By default firewalld will be reloaded. However, to avoid reloading
    you need to specify the restart as False

    .. code-block:: bash

        salt '*' firewalld.delete_zone my_zone False
    """
    out = __mgmt(zone, "zone", "delete")

    if restart:

        if out == "success":
            return __firewall_cmd("--reload")

    return out


def set_default_zone(zone):
    """
    Set default zone

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.set_default_zone damian
    """
    return __firewall_cmd(f"--set-default-zone={zone}")


def new_service(name, restart=True):
    """
    Add a new service

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.new_service my_service

    By default firewalld will be reloaded. However, to avoid reloading
    you need to specify the restart as False

    .. code-block:: bash

        salt '*' firewalld.new_service my_service False
    """
    out = __mgmt(name, "service", "new")

    if restart:

        if out == "success":
            return __firewall_cmd("--reload")

    return out


def delete_service(name, restart=True):
    """
    Delete an existing service

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.delete_service my_service

    By default firewalld will be reloaded. However, to avoid reloading
    you need to specify the restart as False

    .. code-block:: bash

        salt '*' firewalld.delete_service my_service False
    """
    out = __mgmt(name, "service", "delete")

    if restart:

        if out == "success":
            return __firewall_cmd("--reload")

    return out


def list_all(zone=None, permanent=True):
    """
    List everything added for or enabled in a zone

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.list_all

    List a specific zone

    .. code-block:: bash

        salt '*' firewalld.list_all my_zone
    """
    if zone:
        cmd = f"--zone={zone} --list-all"
    else:
        cmd = "--list-all"

    if permanent:
        cmd += " --permanent"

    return __parse_zone(cmd)


def list_services(zone=None, permanent=True):
    """
    List services added for zone as a space separated list.
    If zone is omitted, default zone will be used.

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.list_services

    List a specific zone

    .. code-block:: bash

        salt '*' firewalld.list_services my_zone
    """
    if zone:
        cmd = f"--zone={zone} --list-services"
    else:
        cmd = "--list-services"

    if permanent:
        cmd += " --permanent"

    return __firewall_cmd(cmd).split()


def add_service(service, zone=None, permanent=True):
    """
    Add a service for zone. If zone is omitted, default zone will be used.

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.add_service ssh

    To assign a service to a specific zone:

    .. code-block:: bash

        salt '*' firewalld.add_service ssh my_zone
    """
    if zone:
        cmd = f"--zone={zone} --add-service={service}"
    else:
        cmd = f"--add-service={service}"

    if permanent:
        cmd += " --permanent"

    return __firewall_cmd(cmd)


def remove_service(service, zone=None, permanent=True):
    """
    Remove a service from zone. This option can be specified multiple times.
    If zone is omitted, default zone will be used.

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.remove_service ssh

    To remove a service from a specific zone

    .. code-block:: bash

        salt '*' firewalld.remove_service ssh dmz
    """
    if zone:
        cmd = f"--zone={zone} --remove-service={service}"
    else:
        cmd = f"--remove-service={service}"

    if permanent:
        cmd += " --permanent"

    return __firewall_cmd(cmd)


def add_service_port(service, port, check_service=True):
    """
    Add a new port to the specified service.

    .. versionadded:: 2016.11.0

    service
        The name of the service.

    port
        The port to add, e.g. ``80/tcp``.

    check_service
        Check that the service exists first. Set to ``False`` to skip the
        check. Default ``True``.

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.add_service_port zone 80
    """
    if check_service and service not in get_services(permanent=True):
        raise CommandExecutionError("The service does not exist.")

    cmd = f"--permanent --service={service} --add-port={port}"
    return __firewall_cmd(cmd)


def remove_service_port(service, port, check_service=True):
    """
    Remove a port from the specified service.

    .. versionadded:: 2016.11.0

    service
        The name of the service.

    port
        The port to remove, e.g. ``80/tcp``.

    check_service
        Check that the service exists first. Set to ``False`` to skip the
        check. Default ``True``.

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.remove_service_port zone 80
    """
    if check_service and service not in get_services(permanent=True):
        raise CommandExecutionError("The service does not exist.")

    cmd = f"--permanent --service={service} --remove-port={port}"
    return __firewall_cmd(cmd)


def get_service_ports(service):
    """
    List ports of a service.

    .. versionadded:: 2016.11.0

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.get_service_ports zone
    """
    cmd = f"--permanent --service={service} --get-ports"
    return __firewall_cmd(cmd).split()


def add_service_protocol(service, protocol):
    """
    Add a new protocol to the specified service.

    .. versionadded:: 2016.11.0

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.add_service_protocol zone ssh
    """
    cmd = f"--permanent --service={service} --add-protocol={protocol}"
    return __firewall_cmd(cmd)


def remove_service_protocol(service, protocol):
    """
    Remove a protocol from the specified service.

    .. versionadded:: 2016.11.0

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.remove_service_protocol zone ssh
    """
    cmd = f"--permanent --service={service} --remove-protocol={protocol}"
    return __firewall_cmd(cmd)


def get_service_protocols(service):
    """
    List protocols of a service.

    .. versionadded:: 2016.11.0

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.get_service_protocols zone
    """
    cmd = f"--permanent --service={service} --get-protocols"
    return __firewall_cmd(cmd).split()


def get_masquerade(zone=None, permanent=True):
    """
    Show if masquerading is enabled on a zone.
    If zone is omitted, default zone will be used.

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.get_masquerade zone
    """
    zone_info = list_all(zone, permanent)

    if "no" in [zone_info[i]["masquerade"][0] for i in zone_info]:
        return False

    return True


def add_masquerade(zone=None, permanent=True):
    """
    Enable masquerade on a zone.
    If zone is omitted, default zone will be used.

    .. versionadded:: 2015.8.0

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.add_masquerade

    To enable masquerade on a specific zone

    .. code-block:: bash

        salt '*' firewalld.add_masquerade dmz
    """
    if zone:
        cmd = f"--zone={zone} --add-masquerade"
    else:
        cmd = "--add-masquerade"

    if permanent:
        cmd += " --permanent"

    return __firewall_cmd(cmd)


def remove_masquerade(zone=None, permanent=True):
    """
    Remove masquerade on a zone.
    If zone is omitted, default zone will be used.

    .. versionadded:: 2015.8.0

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.remove_masquerade

    To remove masquerade on a specific zone

    .. code-block:: bash

        salt '*' firewalld.remove_masquerade dmz
    """
    if zone:
        cmd = f"--zone={zone} --remove-masquerade"
    else:
        cmd = "--remove-masquerade"

    if permanent:
        cmd += " --permanent"

    return __firewall_cmd(cmd)


def add_port(zone, port, permanent=True, force_masquerade=False):
    """
    Allow specific ports in a zone.

    .. versionadded:: 2015.8.0

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.add_port internal 443/tcp

    force_masquerade
        when a zone is created ensure masquerade is also enabled
        on that zone.
    """
    if force_masquerade and not get_masquerade(zone):
        add_masquerade(zone)

    cmd = f"--zone={zone} --add-port={port}"

    if permanent:
        cmd += " --permanent"

    return __firewall_cmd(cmd)


def remove_port(zone, port, permanent=True):
    """
    Remove a specific port from a zone.

    .. versionadded:: 2015.8.0

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.remove_port internal 443/tcp
    """
    cmd = f"--zone={zone} --remove-port={port}"

    if permanent:
        cmd += " --permanent"

    return __firewall_cmd(cmd)


def list_ports(zone, permanent=True):
    """
    List all ports in a zone.

    .. versionadded:: 2015.8.0

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.list_ports
    """
    cmd = f"--zone={zone} --list-ports"

    if permanent:
        cmd += " --permanent"

    return __firewall_cmd(cmd).split()


def add_port_fwd(
    zone, src, dest, proto="tcp", dstaddr="", permanent=True, force_masquerade=False
):
    """
    Add port forwarding.

    .. versionadded:: 2015.8.0

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.add_port_fwd public 80 443 tcp

    force_masquerade
        when a zone is created ensure masquerade is also enabled
        on that zone.
    """
    if force_masquerade and not get_masquerade(zone):
        add_masquerade(zone)

    cmd = "--zone={} --add-forward-port=port={}:proto={}:toport={}:toaddr={}".format(
        zone, src, proto, dest, dstaddr
    )

    if permanent:
        cmd += " --permanent"

    return __firewall_cmd(cmd)


def remove_port_fwd(zone, src, dest, proto="tcp", dstaddr="", permanent=True):
    """
    Remove Port Forwarding.

    .. versionadded:: 2015.8.0

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.remove_port_fwd public 80 443 tcp
    """
    cmd = "--zone={} --remove-forward-port=port={}:proto={}:toport={}:toaddr={}".format(
        zone, src, proto, dest, dstaddr
    )

    if permanent:
        cmd += " --permanent"

    return __firewall_cmd(cmd)


def list_port_fwd(zone, permanent=True):
    """
    List port forwarding

    .. versionadded:: 2015.8.0

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.list_port_fwd public
    """
    ret = []

    cmd = f"--zone={zone} --list-forward-ports"

    if permanent:
        cmd += " --permanent"

    for i in __firewall_cmd(cmd).splitlines():
        (src, proto, dest, addr) = i.split(":")

        ret.append(
            {
                "Source port": src.split("=")[1],
                "Protocol": proto.split("=")[1],
                "Destination port": dest.split("=")[1],
                "Destination address": addr.split("=")[1],
            }
        )

    return ret


def block_icmp(zone, icmp, permanent=True):
    """
    Block a specific ICMP type on a zone

    .. versionadded:: 2015.8.0

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.block_icmp zone echo-reply
    """
    if icmp not in get_icmp_types(permanent):
        log.error("Invalid ICMP type")
        return False

    if icmp in list_icmp_block(zone, permanent):
        log.info("ICMP block already exists")
        return "success"

    cmd = f"--zone={zone} --add-icmp-block={icmp}"

    if permanent:
        cmd += " --permanent"

    return __firewall_cmd(cmd)


def allow_icmp(zone, icmp, permanent=True):
    """
    Allow a specific ICMP type on a zone

    .. versionadded:: 2015.8.0

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.allow_icmp zone echo-reply
    """
    if icmp not in get_icmp_types(permanent):
        log.error("Invalid ICMP type")
        return False

    if icmp not in list_icmp_block(zone, permanent):
        log.info("ICMP Type is already permitted")
        return "success"

    cmd = f"--zone={zone} --remove-icmp-block={icmp}"

    if permanent:
        cmd += " --permanent"

    return __firewall_cmd(cmd)


def list_icmp_block(zone, permanent=True):
    """
    List ICMP blocks on a zone

    .. versionadded:: 2015.8.0

    CLI Example:

    .. code-block:: bash

        salt '*' firewlld.list_icmp_block zone
    """
    cmd = f"--zone={zone} --list-icmp-blocks"

    if permanent:
        cmd += " --permanent"

    return __firewall_cmd(cmd).split()


def make_permanent():
    """
    Make current runtime configuration permanent.

    .. versionadded:: 2016.3.0

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.make_permanent
    """
    return __firewall_cmd("--runtime-to-permanent")


def get_interfaces(zone, permanent=True):
    """
    List interfaces bound to a zone

    .. versionadded:: 2016.3.0

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.get_interfaces zone
    """
    cmd = f"--zone={zone} --list-interfaces"

    if permanent:
        cmd += " --permanent"

    return __firewall_cmd(cmd).split()


def add_interface(zone, interface, permanent=True):
    """
    Bind an interface to a zone

    .. versionadded:: 2016.3.0

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.add_interface zone eth0
    """
    if interface in get_interfaces(zone, permanent):
        log.info("Interface is already bound to zone.")

    cmd = f"--zone={zone} --add-interface={interface}"

    if permanent:
        cmd += " --permanent"

    return __firewall_cmd(cmd)


def remove_interface(zone, interface, permanent=True):
    """
    Remove an interface bound to a zone

    .. versionadded:: 2016.3.0

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.remove_interface zone eth0
    """
    if interface not in get_interfaces(zone, permanent):
        log.info("Interface is not bound to zone.")

    cmd = f"--zone={zone} --remove-interface={interface}"

    if permanent:
        cmd += " --permanent"

    return __firewall_cmd(cmd)


def get_sources(zone, permanent=True):
    """
    List sources bound to a zone

    .. versionadded:: 2016.3.0

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.get_sources zone
    """
    cmd = f"--zone={zone} --list-sources"

    if permanent:
        cmd += " --permanent"

    return __firewall_cmd(cmd).split()


def add_source(zone, source, permanent=True):
    """
    Bind a source to a zone

    .. versionadded:: 2016.3.0

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.add_source zone 192.168.1.0/24
    """
    if source in get_sources(zone, permanent):
        log.info("Source is already bound to zone.")

    cmd = f"--zone={zone} --add-source={source}"

    if permanent:
        cmd += " --permanent"

    return __firewall_cmd(cmd)


def remove_source(zone, source, permanent=True):
    """
    Remove a source bound to a zone

    .. versionadded:: 2016.3.0

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.remove_source zone 192.168.1.0/24
    """
    if source not in get_sources(zone, permanent):
        log.info("Source is not bound to zone.")

    cmd = f"--zone={zone} --remove-source={source}"

    if permanent:
        cmd += " --permanent"

    return __firewall_cmd(cmd)


def get_rich_rules(zone, permanent=True):
    """
    List rich rules bound to a zone

    .. versionadded:: 2016.11.0

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.get_rich_rules zone
    """
    cmd = f"--zone={zone} --list-rich-rules"

    if permanent:
        cmd += " --permanent"

    return __firewall_cmd(cmd).splitlines()


def add_rich_rule(zone, rule, permanent=True):
    """
    Add a rich rule to a zone

    .. versionadded:: 2016.11.0

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.add_rich_rule zone 'rule'
    """
    cmd = f"--zone={zone} --add-rich-rule='{rule}'"

    if permanent:
        cmd += " --permanent"

    return __firewall_cmd(cmd)


def remove_rich_rule(zone, rule, permanent=True):
    """
    Add a rich rule to a zone

    .. versionadded:: 2016.11.0

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.remove_rich_rule zone 'rule'
    """
    cmd = f"--zone={zone} --remove-rich-rule='{rule}'"

    if permanent:
        cmd += " --permanent"

    return __firewall_cmd(cmd)


def get_target(zone):
    """
    Get zone's target

    zone
        The zone to query.

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.get_target zone
    """
    cmd = f"--zone={zone} --get-target --permanent"

    return __firewall_cmd(cmd)


def set_target(zone, target, permanent=True):
    """
    Set zone's target

    zone
        The zone to modify.

    target
        ``default``, ``ACCEPT``, ``DROP`` or ``REJECT``.

    permanent
        Make the change permanent. Default ``True``.

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.set_target zone 'DROP'
    """
    cmd = f"--zone={zone} --set-target='{target}'"

    if permanent:
        cmd += " --permanent"

    return __firewall_cmd(cmd)


def __parse_ipset(cmd):
    """
    Return ipset information in a dictionary
    """
    _ipset = {}
    id_ = ""

    for i in __firewall_cmd(cmd).splitlines():
        if i.strip():
            if not i[0].isspace():
                # Header line: the ipset name, not indented and without a colon
                ipset_name = i.rstrip()
            else:
                if i.startswith("\t"):
                    _ipset[ipset_name][id_].append(i.strip())
                    continue

                (id_, val) = i.split(":", 1)

                id_ = id_.strip()
                if _ipset.get(ipset_name, None):
                    if id_ == "entries":
                        if val == "":
                            _ipset[ipset_name].update({id_: []})
                        else:
                            _ipset[ipset_name].update({id_: val.strip().split(" ")})
                    elif id_ == "options":
                        _ipset[ipset_name].update(
                            {
                                # options without "=" get an empty value
                                id_: {
                                    k: v
                                    for k, _, v in (
                                        item.partition("=") for item in val.split()
                                    )
                                }
                            }
                        )
                    else:
                        _ipset[ipset_name].update({id_: [val.strip()]})
                else:
                    _ipset[ipset_name] = {id_: [val.strip()]}
    return _ipset


def get_ipsets(permanent=True):
    """
    Print predefined ipsets

    permanent
        List permanent ipsets. Default ``True``.

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.get_ipsets
    """
    cmd = "--get-ipsets"

    if permanent:
        cmd += " --permanent"

    return __firewall_cmd(cmd).split()


def info_ipset(ipset):
    """
    Print ipset info

    ipset
        The name of the ipset to query.

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.info_ipset my_ipset
    """
    cmd = f"--info-ipset={ipset} --permanent"

    return __parse_ipset(cmd)


def new_ipset(ipset, ipset_type, family="inet", options=None, restart=False):
    """
    Add a new ipset

    ipset
        The name of the ipset to create.

    ipset_type
        Ipset type, e.g. ``hash:net``. See ``firewall-cmd --get-ipset-types``.

    family
        ``inet`` or ``inet6``. Default is firewalld's default (``inet``).

    options
        Dict of options: ``timeout``, ``maxelem`` or ``hashsize``.

    restart
        Reload firewalld afterwards. Default ``False``.

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.new_ipset my_ipset hash:net family=inet

    To reload firewalld afterwards:

    .. code-block:: bash

        salt '*' firewalld.new_ipset my_ipset hash:net restart=True
    """
    if family and family not in ("inet", "inet6"):
        raise CommandExecutionError(
            f"Invalid family '{family}', must be 'inet' or 'inet6'"
        )

    cmd = f"--permanent --new-ipset={ipset} --type={ipset_type}"

    if family:
        cmd += f" --family={family}"

    if options:
        for k, v in options.items():
            cmd += f" --option={k}={v}"

    out = __firewall_cmd(cmd)

    if restart:
        if out == "success":
            return __firewall_cmd("--reload")

    return out


def delete_ipset(ipset, permanent=True, restart=True):
    """
    Delete an existing ipset

    ipset
        The name of the ipset to delete.

    permanent
        Unused; ipsets are always deleted permanently. Default ``True``.

    restart
        Reload firewalld afterwards. Default ``True``.

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.delete_ipset my_ipset

    By default firewalld will be reloaded. However, to avoid reloading
    you need to specify the restart as False

    .. code-block:: bash

        salt '*' firewalld.delete_ipset my_ipset restart=False
    """
    out = __mgmt(ipset, "ipset", "delete")

    if restart:
        if out == "success":
            return __firewall_cmd("--reload")

    return out


def add_ipset_entry(ipset, entry):
    """
    Add an new entry to the specified ipset.

    ipset
        The name of the ipset.

    entry
        The entry to add.

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.add_ipset_entry ipset1 10.0.0.1/32
    """
    cmd = f"--permanent --ipset={ipset} --add-entry={entry}"
    return __firewall_cmd(cmd)


def remove_ipset_entry(ipset, entry):
    """
    Remove an entry from the specified ipset.

    ipset
        The name of the ipset.

    entry
        The entry to remove.

    CLI Example:

    .. code-block:: bash

        salt '*' firewalld.remove_ipset_entry ipset1 10.0.0.1/32
    """
    cmd = f"--permanent --ipset={ipset} --remove-entry={entry}"
    return __firewall_cmd(cmd)
