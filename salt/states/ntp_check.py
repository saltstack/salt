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
"""

import logging
import socket

log = logging.getLogger(__name__)

__virtualname__ = "ntp_check"


def __virtual__():
    return __virtualname__


def verify(name, host=None, port=123, timeout=3):
    """
    Validate that an NTP server responds with a valid stratum (1-15).

    name
        State ID. Used as the NTP server when ``host`` is not given.

    host
        NTP server FQDN, IPv4, or IPv6 address. Defaults to ``name``.

    port
        UDP port of the NTP server. Defaults to 123.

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
        addr_infos = socket.getaddrinfo(
            host, int(port), socket.AF_UNSPEC, socket.SOCK_DGRAM
        )
    except socket.gaierror as exc:
        log.error("NTP name resolution failed for %s: %s", host, exc)
        ret["comment"] = f"NTP check failed for {host}: {exc}"
        return ret

    data = None
    resolved_ip = None
    last_exc = None

    for family, socktype, proto, _, sockaddr in addr_infos:
        try:
            with socket.socket(family, socktype, proto) as sock:
                sock.settimeout(float(timeout))
                # LI=0, VN=3, Mode=3 (client) followed by 47 zero bytes
                sock.sendto(b"\x1b" + 47 * b"\0", sockaddr)
                data = sock.recv(48)
                resolved_ip = sockaddr[0]
                break
        except OSError as exc:
            last_exc = exc

    if data is None:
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
