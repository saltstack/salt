"""
    :codeauthor: Rupesh Tare <rupesht@saltstack.com>
"""

import pytest

import salt.modules.firewalld as firewalld
from salt.exceptions import CommandExecutionError
from tests.support.helpers import dedent
from tests.support.mock import MagicMock, patch


@pytest.fixture
def configure_loader_modules():
    return {firewalld: {}}


def test_version():
    """
    Test for Return version from firewall-cmd
    """
    with patch.object(firewalld, "__firewall_cmd", return_value=2):
        assert firewalld.version() == 2


def test_default_zone():
    """
    Test for Print default zone for connections and interfaces
    """
    with patch.object(firewalld, "__firewall_cmd", return_value="A"):
        assert firewalld.default_zone() == "A"


def test_list_zones():
    """
    Test for List everything added for or enabled in all zones
    """
    # pylint: disable=trailing-whitespace
    firewall_cmd_ret = dedent(
        """\
            nm-shared
              target: ACCEPT
              icmp-block-inversion: no
              interfaces:
              sources:
              services: dhcp dns ssh
              ports:
              protocols: icmp ipv6-icmp
              masquerade: no
              forward-ports:
              source-ports:
              icmp-blocks:
              rich rules:
            \trule priority="32767" reject

            public
              target: default
              icmp-block-inversion: no
              interfaces:
              sources:
              services: cockpit dhcpv6-client ssh
              ports:
              protocols:
              masquerade: no
              forward-ports:
              source-ports:
              icmp-blocks:
              rich rules:
            """
    )
    # pylint: enable=trailing-whitespace
    ret = {
        "nm-shared": {
            "forward-ports": [""],
            "icmp-block-inversion": ["no"],
            "icmp-blocks": [""],
            "interfaces": [""],
            "masquerade": ["no"],
            "ports": [""],
            "protocols": ["icmp ipv6-icmp"],
            "rich rules": ["", 'rule priority="32767" reject'],
            "services": ["dhcp dns ssh"],
            "source-ports": [""],
            "sources": [""],
            "target": ["ACCEPT"],
        },
        "public": {
            "forward-ports": [""],
            "icmp-block-inversion": ["no"],
            "icmp-blocks": [""],
            "interfaces": [""],
            "masquerade": ["no"],
            "ports": [""],
            "protocols": [""],
            "rich rules": [""],
            "services": ["cockpit dhcpv6-client ssh"],
            "source-ports": [""],
            "sources": [""],
            "target": ["default"],
        },
    }

    with patch.object(firewalld, "__firewall_cmd", return_value=firewall_cmd_ret):
        assert firewalld.list_zones() == ret


def test_list_zones_empty_response():
    """
    Test list_zones if firewall-cmd call returns nothing
    """
    with patch.object(firewalld, "__firewall_cmd", return_value=""):
        assert firewalld.list_zones() == {}


def test_get_zones():
    """
    Test for Print predefined zones
    """
    with patch.object(firewalld, "__firewall_cmd", return_value="A"):
        assert firewalld.get_zones() == ["A"]


def test_get_services():
    """
    Test for Print predefined services
    """
    with patch.object(firewalld, "__firewall_cmd", return_value="A"):
        assert firewalld.get_services() == ["A"]


def test_get_icmp_types():
    """
    Test for Print predefined icmptypes
    """
    with patch.object(firewalld, "__firewall_cmd", return_value="A"):
        assert firewalld.get_icmp_types() == ["A"]


def test_new_zone():
    """
    Test for Add a new zone
    """
    with patch.object(firewalld, "__mgmt", return_value="success"):
        mock = MagicMock(return_value="A")
        with patch.object(firewalld, "__firewall_cmd", mock):
            assert firewalld.new_zone("zone") == "A"

    with patch.object(firewalld, "__mgmt", return_value="A"):
        assert firewalld.new_zone("zone") == "A"

    with patch.object(firewalld, "__mgmt", return_value="A"):
        assert firewalld.new_zone("zone", False) == "A"


def test_delete_zone():
    """
    Test for Delete an existing zone
    """
    with patch.object(firewalld, "__mgmt", return_value="success"):
        with patch.object(firewalld, "__firewall_cmd", return_value="A"):
            assert firewalld.delete_zone("zone") == "A"

    with patch.object(firewalld, "__mgmt", return_value="A"):
        assert firewalld.delete_zone("zone") == "A"

    mock = MagicMock(return_value="A")
    with patch.object(firewalld, "__mgmt", return_value="A"):
        assert firewalld.delete_zone("zone", False) == "A"


def test_set_default_zone():
    """
    Test for Set default zone
    """
    with patch.object(firewalld, "__firewall_cmd", return_value="A"):
        assert firewalld.set_default_zone("zone") == "A"


def test_new_service():
    """
    Test for Add a new service
    """
    with patch.object(firewalld, "__mgmt", return_value="success"):
        mock = MagicMock(return_value="A")
        with patch.object(firewalld, "__firewall_cmd", return_value="A"):
            assert firewalld.new_service("zone") == "A"

    with patch.object(firewalld, "__mgmt", return_value="A"):
        assert firewalld.new_service("zone") == "A"

    with patch.object(firewalld, "__mgmt", return_value="A"):
        assert firewalld.new_service("zone", False) == "A"


def test_delete_service():
    """
    Test for Delete an existing service
    """
    with patch.object(firewalld, "__mgmt", return_value="success"):
        mock = MagicMock(return_value="A")
        with patch.object(firewalld, "__firewall_cmd", return_value="A"):
            assert firewalld.delete_service("name") == "A"

    with patch.object(firewalld, "__mgmt", return_value="A"):
        assert firewalld.delete_service("name") == "A"

    with patch.object(firewalld, "__mgmt", return_value="A"):
        assert firewalld.delete_service("name", False) == "A"


def test_list_all():
    """
    Test for List everything added for or enabled in a zone
    """
    # pylint: disable=trailing-whitespace
    firewall_cmd_ret = dedent(
        """\
        public
          target: default
          icmp-block-inversion: no
          interfaces: eth0
          sources:
          services: cockpit dhcpv6-client ssh
          ports:
          protocols:
          masquerade: no
          forward-ports:
          source-ports:
          icmp-blocks:
          rich rules:
        """
    )
    # pylint: enable=trailing-whitespace
    ret = {
        "public": {
            "forward-ports": [""],
            "icmp-block-inversion": ["no"],
            "icmp-blocks": [""],
            "interfaces": ["eth0"],
            "masquerade": ["no"],
            "ports": [""],
            "protocols": [""],
            "rich rules": [""],
            "services": ["cockpit dhcpv6-client ssh"],
            "source-ports": [""],
            "sources": [""],
            "target": ["default"],
        }
    }
    with patch.object(firewalld, "__firewall_cmd", return_value=firewall_cmd_ret):
        assert firewalld.list_all() == ret


def test_list_all_empty_response():
    """
    Test list_all if firewall-cmd call returns nothing
    """
    with patch.object(firewalld, "__firewall_cmd", return_value=""):
        assert firewalld.list_all() == {}


def test_list_services():
    """
    Test for List services added for zone as a space separated list.
    """
    with patch.object(firewalld, "__firewall_cmd", return_value=""):
        assert firewalld.list_services() == []


def test_add_service():
    """
    Test for Add a service for zone
    """
    with patch.object(firewalld, "__firewall_cmd", return_value=""):
        assert firewalld.add_service("name") == ""


def test_remove_service():
    """
    Test for Remove a service from zone
    """
    with patch.object(firewalld, "__firewall_cmd", return_value=""):
        assert firewalld.remove_service("name") == ""


def test_add_masquerade():
    """
    Test for adding masquerade
    """
    with patch.object(firewalld, "__firewall_cmd", return_value="success"):
        assert firewalld.add_masquerade("name") == "success"


def test_remove_masquerade():
    """
    Test for removing masquerade
    """
    with patch.object(firewalld, "__firewall_cmd", return_value="success"):
        assert firewalld.remove_masquerade("name") == "success"


def test_add_port():
    """
    Test adding a port to a specific zone
    """
    with patch.object(firewalld, "__firewall_cmd", return_value="success"):
        assert firewalld.add_port("zone", "80/tcp") == "success"


def test_remove_port():
    """
    Test removing a port from a specific zone
    """
    with patch.object(firewalld, "__firewall_cmd", return_value="success"):
        assert firewalld.remove_port("zone", "80/tcp") == "success"


def test_list_ports():
    """
    Test listing ports within a zone
    """
    ret = "22/tcp 53/udp 53/tcp"
    exp = ["22/tcp", "53/udp", "53/tcp"]

    with patch.object(firewalld, "__firewall_cmd", return_value=ret):
        assert firewalld.list_ports("zone") == exp


def test_add_port_fwd():
    """
    Test adding port forwarding on a zone
    """
    with patch.object(firewalld, "__firewall_cmd", return_value="success"):
        assert firewalld.add_port_fwd("zone", "22", "2222", "tcp") == "success"


def test_remove_port_fwd():
    """
    Test removing port forwarding on a zone
    """
    with patch.object(firewalld, "__firewall_cmd", return_value="success"):
        assert firewalld.remove_port_fwd("zone", "22", "2222", "tcp") == "success"


def test_list_port_fwd():
    """
    Test listing all port forwarding for a zone
    """
    ret = "port=23:proto=tcp:toport=8080:toaddr=\nport=80:proto=tcp:toport=443:toaddr="
    exp = [
        {
            "Destination address": "",
            "Destination port": "8080",
            "Protocol": "tcp",
            "Source port": "23",
        },
        {
            "Destination address": "",
            "Destination port": "443",
            "Protocol": "tcp",
            "Source port": "80",
        },
    ]

    with patch.object(firewalld, "__firewall_cmd", return_value=ret):
        assert firewalld.list_port_fwd("zone") == exp


def test_block_icmp():
    """
    Test ICMP block
    """
    with patch.object(firewalld, "__firewall_cmd", return_value="success"):
        with patch.object(firewalld, "get_icmp_types", return_value="echo-reply"):
            assert firewalld.block_icmp("zone", "echo-reply") == "success"

    with patch.object(firewalld, "__firewall_cmd"):
        assert not firewalld.block_icmp("zone", "echo-reply")


def test_allow_icmp():
    """
    Test ICMP allow
    """
    with patch.object(firewalld, "__firewall_cmd", return_value="success"):
        with patch.object(firewalld, "get_icmp_types", return_value="echo-reply"):
            assert firewalld.allow_icmp("zone", "echo-reply") == "success"

    with patch.object(firewalld, "__firewall_cmd", return_value="success"):
        assert not firewalld.allow_icmp("zone", "echo-reply")


def test_list_icmp_block():
    """
    Test ICMP block list
    """
    ret = "echo-reply echo-request"
    exp = ["echo-reply", "echo-request"]

    with patch.object(firewalld, "__firewall_cmd", return_value=ret):
        assert firewalld.list_icmp_block("zone") == exp


def test_get_rich_rules():
    """
    Test listing rich rules bound to a zone
    """
    with patch.object(firewalld, "__firewall_cmd", return_value=""):
        assert firewalld.get_rich_rules("zone") == []


def test_add_rich_rule():
    """
    Test adding a rich rule to a zone
    """
    with patch.object(firewalld, "__firewall_cmd", return_value="success"):
        assert (
            firewalld.add_rich_rule(
                "zone", 'rule family="ipv4" source address="1.2.3.4" accept'
            )
            == "success"
        )


def test_remove_rich_rule():
    """
    Test removing a rich rule to a zone
    """
    with patch.object(firewalld, "__firewall_cmd", return_value="success"):
        assert (
            firewalld.remove_rich_rule(
                "zone", 'rule family="ipv4" source address="1.2.3.4" accept'
            )
            == "success"
        )


def test_get_target():
    """
    Test getting a zone's target
    """
    with patch.object(firewalld, "__firewall_cmd", return_value="default"):
        assert firewalld.get_target("public") == "default"


def test_set_target():
    """
    Test setting a zone's target
    """
    with patch.object(firewalld, "__firewall_cmd", return_value="success"):
        assert firewalld.set_target("public", "DROP") == "success"


def test_get_ipsets():
    """
    Test listing predefined ipsets
    """
    with patch.object(firewalld, "__firewall_cmd", return_value="myipset1 myipset2"):
        assert firewalld.get_ipsets() == ["myipset1", "myipset2"]


def test_get_ipsets_empty():
    """
    Test listing ipsets when none exist
    """
    with patch.object(firewalld, "__firewall_cmd", return_value=""):
        assert firewalld.get_ipsets() == []


def test_new_ipset():
    """
    Test creating a new ipset
    """
    with patch.object(firewalld, "__firewall_cmd", return_value="success"):
        assert firewalld.new_ipset("myipset", "hash:net") == "success"


def test_new_ipset_with_reload():
    """
    Test creating a new ipset triggers a reload when restart=True
    """
    with patch.object(firewalld, "__firewall_cmd", side_effect=["success", "success"]):
        result = firewalld.new_ipset("myipset", "hash:net", restart=True)
        assert result == "success"


def test_delete_ipset():
    """
    Test deleting an existing ipset without reload
    """
    with patch.object(firewalld, "__mgmt", return_value="success"):
        with patch.object(firewalld, "__firewall_cmd", return_value="success"):
            assert firewalld.delete_ipset("myipset", restart=True) == "success"

    with patch.object(firewalld, "__mgmt", return_value="A"):
        assert firewalld.delete_ipset("myipset", restart=False) == "A"


def test_add_ipset_entry():
    """
    Test adding an entry to an ipset
    """
    with patch.object(firewalld, "__firewall_cmd", return_value="success"):
        assert firewalld.add_ipset_entry("myipset", "10.0.0.1/32") == "success"


def test_remove_ipset_entry():
    """
    Test removing an entry from an ipset
    """
    with patch.object(firewalld, "__firewall_cmd", return_value="success"):
        assert firewalld.remove_ipset_entry("myipset", "10.0.0.1/32") == "success"


def test_info_ipset():
    """
    Test parsing ipset information
    """
    firewall_cmd_ret = dedent(
        """\
        myipset
          type: hash:net
          options: family=inet
          entries: 1.1.1.1/32 8.8.8.8/32
        """
    )
    expected = {
        "myipset": {
            "type": ["hash:net"],
            "options": {"family": "inet"},
            "entries": ["1.1.1.1/32", "8.8.8.8/32"],
        }
    }
    with patch.object(firewalld, "__firewall_cmd", return_value=firewall_cmd_ret):
        assert firewalld.info_ipset("myipset") == expected


def test_info_ipset_ignores_indented_key_lines_and_flag_options():
    """
    Indented ``type:``/``options:`` lines must not be treated as ipset names
    and options without ``=`` must not raise.
    """
    firewall_cmd_ret = dedent(
        """\
        myipset
          type: hash:net
          options: family=inet timeout
          entries:
        """
    )
    expected = {
        "myipset": {
            "type": ["hash:net"],
            "options": {"family": "inet", "timeout": ""},
            "entries": [],
        }
    }
    with patch.object(firewalld, "__firewall_cmd", return_value=firewall_cmd_ret):
        assert firewalld.info_ipset("myipset") == expected


def test_new_ipset_invalid_family():
    """
    Test that an invalid family raises a CommandExecutionError
    """
    with pytest.raises(CommandExecutionError):
        firewalld.new_ipset("myipset", "hash:net", family="ipv4")


def test_firewall_cmd_uses_offline_cmd_in_transaction(monkeypatch):
    """
    Inside a transaction dbus is unavailable, so firewall-offline-cmd is used
    and --permanent is dropped.
    """
    monkeypatch.setenv("TRANSACTIONAL_UPDATE", "true")
    run_all = MagicMock(return_value={"retcode": 0, "stdout": "ok", "stderr": ""})
    which = {
        "firewall-cmd": "/usr/bin/firewall-cmd",
        "firewall-offline-cmd": "/usr/bin/firewall-offline-cmd",
    }
    with patch.dict(firewalld.__salt__, {"cmd.run_all": run_all}), patch(
        "salt.utils.path.which", side_effect=which.get
    ):
        assert firewalld.__firewall_cmd("--add-port=6443/tcp --permanent") == "ok"
        run_all.assert_called_once_with(
            "/usr/bin/firewall-offline-cmd --add-port=6443/tcp"
        )
        run_all.reset_mock()
        assert firewalld.reload_rules() == "success"
        run_all.assert_not_called()


def test_firewall_cmd_unchanged_outside_transaction(monkeypatch):
    monkeypatch.delenv("TRANSACTIONAL_UPDATE", raising=False)
    run_all = MagicMock(return_value={"retcode": 0, "stdout": "ok", "stderr": ""})
    with patch.dict(firewalld.__salt__, {"cmd.run_all": run_all}), patch(
        "salt.utils.path.which", return_value="/usr/bin/firewall-cmd"
    ):
        firewalld.__firewall_cmd("--add-port=6443/tcp --permanent")
        run_all.assert_called_once_with(
            "/usr/bin/firewall-cmd --add-port=6443/tcp --permanent"
        )
