"""
NTP server reachability validation
==================================

.. versionadded:: 3008.7

This state sends an NTP client request to a server over UDP and verifies that
it answers with a valid stratum (1-15). It works on any platform and supports
FQDNs, IPv4 and IPv6 addresses. It never makes changes, so it is useful as a
``require`` prerequisite before configuring NTP servers.

.. code-block:: yaml

    check_ntp_server:
      ntp_check.verify:
        - host: ntp.example.com

    configure_ntp:
      ntp.managed:
        - servers:
          - ntp.example.com
        - require:
          - ntp_check: check_ntp_server

.. seealso::

   For NTP server configuration management, see:

   - :py:func:`ntp.managed <salt.states.ntp.managed>` for Windows W32Time
   - :py:func:`netntp.managed <salt.states.netntp.managed>` for NAPALM-managed
     network devices

   This state only probes reachability; it does not configure NTP.
"""

import ipaddress
import logging
import socket

log = logging.getLogger(__name__)

__virtualname__ = "ntp_check"


def __virtual__():
    return __virtualname__


def _is_special_use(ip_str):
    """
    Return a short category string if ``ip_str`` is in a special-use range
    that should not be probed by default, else ``None``.

    Covered:

    - loopback (``127.0.0.0/8``, ``::1``)
    - link-local (``169.254.0.0/16``, ``fe80::/10``)
    - multicast (``224.0.0.0/4``, ``ff00::/8``)
    - IPv4 limited broadcast (``255.255.255.255``)
    - unspecified (``0.0.0.0``, ``::``)
    """
    try:
        ip_obj = ipaddress.ip_address(ip_str)
    except ValueError:
        return None
    if ip_obj.is_loopback:
        return "loopback"
    if ip_obj.is_link_local:
        return "link-local"
    if ip_obj.is_multicast:
        return "multicast"
    if ip_obj.is_unspecified:
        return "unspecified"
    # ipaddress.IPv4Address exposes ``.is_global`` but not a direct
    # "limited broadcast" predicate; compare explicitly.
    if isinstance(ip_obj, ipaddress.IPv4Address) and int(ip_obj) == 0xFFFFFFFF:
        return "broadcast"
    return None


def verify(name, host=None, port=123, timeout=3):
    """
    Validate that an NTP server responds with a valid stratum (1-15).

    name
        State ID. Used as the NTP server when ``host`` is not given.

    host
        NTP server FQDN, IPv4, or IPv6 address. Defaults to ``name``.

    port
        UDP port of the NTP server. Defaults to 123. The port must appear in
        the minion config option :conf_minion:`ntp_check_allowed_ports`
        (default ``[123]``) or the state will refuse to probe it.

    timeout
        Seconds to wait for a response from each resolved address.
        Defaults to 3.
    """
    host = host or name
    ret = {"name": name, "changes": {}, "result": False, "comment": ""}

    if not host:
        ret["comment"] = "NTP server value is missing"
        return ret

    try:
        port_int = int(port)
    except (TypeError, ValueError):
        ret["comment"] = f"NTP check refused: port {port!r} is not an integer"
        return ret

    allowed_ports = __opts__.get("ntp_check_allowed_ports", [123])
    if port_int not in allowed_ports:
        ret["comment"] = (
            f"NTP check refused: port {port_int} is not in "
            f"ntp_check_allowed_ports (configured: {list(allowed_ports)})"
        )
        return ret

    allow_private = __opts__.get("ntp_check_allow_private", False)

    if __opts__.get("test"):
        ret["result"] = None
        ret["comment"] = f"Would probe NTP server {host}:{port_int}/UDP"
        return ret

    try:
        addr_infos = socket.getaddrinfo(
            host, port_int, socket.AF_UNSPEC, socket.SOCK_DGRAM
        )
    except socket.gaierror as exc:
        log.error("NTP name resolution failed for %s: %s", host, exc)
        ret["comment"] = f"NTP check failed for {host}: {exc}"
        return ret

    data = None
    resolved_ip = None
    last_exc = None
    rejected = []

    for family, socktype, proto, _, sockaddr in addr_infos:
        candidate_ip = sockaddr[0]
        category = _is_special_use(candidate_ip)
        if category and not allow_private:
            rejected.append((candidate_ip, category))
            log.debug(
                "NTP check skipping %s special-use address %s (set "
                "ntp_check_allow_private=True to probe)",
                category,
                candidate_ip,
            )
            continue
        try:
            with socket.socket(family, socktype, proto) as sock:
                sock.settimeout(float(timeout))
                # connect() so the kernel drops responses from any source
                # other than the configured peer; recv() on an unconnected
                # UDP socket would accept forged replies from on-path
                # attackers claiming any stratum.
                sock.connect(sockaddr)
                # LI=0, VN=3, Mode=3 (client) followed by 47 zero bytes
                sock.send(b"\x1b" + 47 * b"\0")
                data = sock.recv(48)
                resolved_ip = candidate_ip
                break
        except OSError as exc:
            last_exc = exc

    if data is None:
        if rejected and last_exc is None:
            rejects = ", ".join(f"{ip} ({cat})" for ip, cat in rejected)
            ret["comment"] = (
                f"NTP check refused for {host}: all resolved addresses are in "
                f"special-use ranges ({rejects}); set ntp_check_allow_private "
                f"to opt in"
            )
            return ret
        log.error("NTP check failed for %s: %s", host, last_exc)
        ret["comment"] = f"NTP check failed for {host}: {last_exc}"
        return ret

    stratum = data[1] if len(data) > 1 else None
    if stratum is not None and 1 <= stratum <= 15:
        ret["result"] = True
        ret["comment"] = (
            f"NTP server {host} ({resolved_ip}) is reachable (Stratum {stratum})"
        )
    else:
        ret["comment"] = (
            f"NTP server {host} ({resolved_ip}) returned invalid Stratum {stratum}"
        )
    return ret
