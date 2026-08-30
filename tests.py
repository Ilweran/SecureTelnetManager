#!/usr/bin/env python3
"""
tests.py — Unit tests for SecureTelnetManager project.

Run with:
    python3 tests.py
    python3 -m unittest tests
"""

import os
import sys
import textwrap
import tempfile
import unittest

# Ensure the project root is on the path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from eve_ng_api import EVENGApiClient
from topology_core import (
    _parse_lldp_cisco,
    _parse_lldp_arista,
    _parse_lldp_juniper,
    parse_lldp,
    build_api_topology,
    classify_layers,
    compute_layout,
    resolve_icon_path,
    ICON_FALLBACK_MAP,
    GENERIC_ICON_FILENAME,
    _GENERIC_HOSTNAMES,
    LAYER_Y,
)
from configure_devices import apply_limit, render_template
from wizard_core import LabWizard, VENDOR_BLOCKS

import bootstrap_core
import cutover_core
import dhcp_ztp_core
import vendor_drivers_core
from network_devices import CiscoIOSDevice, DeviceFactory, GenericNetworkDevice


# ── EVENGApiClient ────────────────────────────────────────────────────────────

class TestExtractTelnetPort(unittest.TestCase):
    def test_standard_url(self):
        self.assertEqual(
            EVENGApiClient._extract_telnet_port('telnet://192.168.0.55:58309'),
            58309,
        )

    def test_localhost_url(self):
        self.assertEqual(
            EVENGApiClient._extract_telnet_port('telnet://127.0.0.1:32770'),
            32770,
        )

    def test_empty_string(self):
        self.assertIsNone(EVENGApiClient._extract_telnet_port(''))

    def test_non_telnet_url(self):
        self.assertIsNone(EVENGApiClient._extract_telnet_port('vnc://192.168.0.55:5900'))

    def test_missing_port(self):
        self.assertIsNone(EVENGApiClient._extract_telnet_port('telnet://192.168.0.55'))


# ── LLDP parsers ──────────────────────────────────────────────────────────────

CISCO_SAMPLE = textwrap.dedent("""\
    SW1#show lldp neighbors detail
    ------------------------------------------------
    Local Intf: Gi0/1
    Chassis id: aabb.cc00.0200
    Port id: Gi0/0
    Port Description: GigabitEthernet0/0
    System Name: SW2

    System Description:
    Cisco IOS Software

    Time remaining: 110 seconds
    System Capabilities: B, R
    Enabled Capabilities: B, R
    Management Addresses:
        IP: 10.0.0.2

    Device ID: SW2
    Interface:  Gi0/1,  Port ID (outgoing port): Gi0/0

    Device ID: SW3
    Interface:  Gi0/2,  Port ID (outgoing port): Gi0/1
    """)

ARISTA_SAMPLE = textwrap.dedent("""\
    LEAF1#show lldp neighbors detail
    Interface Ethernet1 detected 1 LLDP neighbors:

      Neighbor 50:00:00:d7:ee:0b/Ethernet1, TTL 120 seconds
        Chassis ID     (MAC address): 50:00:00:d7:ee:0b
        Port ID        (interface name): "Ethernet1"
        Port description: Ethernet1
        System Name: "SPINE1"
        System Description: "Arista Networks EOS"
        Time To Live: 120 seconds

    Interface Ethernet2 detected 1 LLDP neighbors:

      Neighbor 50:00:00:d8:ee:0b/Ethernet1, TTL 120 seconds
        Chassis ID     (MAC address): 50:00:00:d8:ee:0b
        Port ID        (interface name): "Ethernet2"
        Port description: Ethernet2
        System Name: "SPINE2"

    LEAF1#
    """)

JUNIPER_SAMPLE = textwrap.dedent("""\
    Local Interface    Parent Interface  Chassis Id          Port info       System Name
    ge-0/0/0           -                 00:01:02:03:04:05   ge-0/0/1        SPINE1
    ge-0/0/1           -                 00:01:02:03:04:06   ge-0/0/0        SPINE2
    """)


class TestParseLLDPCisco(unittest.TestCase):
    def setUp(self):
        self.result = _parse_lldp_cisco(CISCO_SAMPLE)

    def test_neighbour_count(self):
        self.assertEqual(len(self.result), 2)

    def test_first_neighbour(self):
        local_if, remote, remote_if = self.result[0]
        self.assertEqual(local_if, 'Gi0/1')
        self.assertEqual(remote, 'SW2')
        self.assertEqual(remote_if, 'Gi0/0')

    def test_second_neighbour(self):
        local_if, remote, remote_if = self.result[1]
        self.assertEqual(local_if, 'Gi0/2')
        self.assertEqual(remote, 'SW3')
        self.assertEqual(remote_if, 'Gi0/1')

    def test_empty_input(self):
        self.assertEqual(_parse_lldp_cisco(''), [])

    def test_no_device_id_marker(self):
        self.assertEqual(_parse_lldp_cisco('show lldp neighbors\nTotal entries: 0'), [])


class TestParseLLDPArista(unittest.TestCase):
    def setUp(self):
        self.result = _parse_lldp_arista(ARISTA_SAMPLE)

    def test_neighbour_count(self):
        self.assertEqual(len(self.result), 2)

    def test_first_neighbour(self):
        local_if, remote, remote_if = self.result[0]
        self.assertEqual(local_if, 'Ethernet1')
        self.assertEqual(remote, 'SPINE1')
        self.assertEqual(remote_if, 'Ethernet1')

    def test_second_neighbour(self):
        local_if, remote, remote_if = self.result[1]
        self.assertEqual(local_if, 'Ethernet2')
        self.assertEqual(remote, 'SPINE2')
        self.assertEqual(remote_if, 'Ethernet2')

    def test_empty_input(self):
        self.assertEqual(_parse_lldp_arista(''), [])

    def test_generic_hostname_format(self):
        # Devices not yet configured report 'localhost'
        sample = textwrap.dedent("""\
            Interface Ethernet1 detected 1 LLDP neighbors:

              Neighbor 50:00:00:aa:bb:cc/Ethernet1, TTL 120 seconds
                System Name: "localhost"
                Port ID        (interface name): "Ethernet1"
            """)
        result = _parse_lldp_arista(sample)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0][1], 'localhost')


class TestParseLLDPJuniper(unittest.TestCase):
    def setUp(self):
        self.result = _parse_lldp_juniper(JUNIPER_SAMPLE)

    def test_neighbour_count(self):
        self.assertEqual(len(self.result), 2)

    def test_first_neighbour(self):
        local_if, remote, remote_if = self.result[0]
        self.assertEqual(local_if, 'ge-0/0/0')
        self.assertEqual(remote, 'SPINE1')

    def test_second_neighbour(self):
        local_if, remote, remote_if = self.result[1]
        self.assertEqual(local_if, 'ge-0/0/1')
        self.assertEqual(remote, 'SPINE2')

    def test_empty_input(self):
        self.assertEqual(_parse_lldp_juniper(''), [])


class TestParseLLDPDispatch(unittest.TestCase):
    def test_routes_arista(self):
        result = parse_lldp('arista_eos', ARISTA_SAMPLE)
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0][1], 'SPINE1')

    def test_routes_cisco_ios(self):
        result = parse_lldp('cisco_ios', CISCO_SAMPLE)
        self.assertEqual(len(result), 2)

    def test_routes_cisco_nxos(self):
        result = parse_lldp('cisco_nxos', CISCO_SAMPLE)
        self.assertEqual(len(result), 2)

    def test_routes_juniper(self):
        result = parse_lldp('juniper_junos', JUNIPER_SAMPLE)
        self.assertEqual(len(result), 2)

    def test_empty_text_returns_empty(self):
        self.assertEqual(parse_lldp('arista_eos', ''), [])
        self.assertEqual(parse_lldp('cisco_ios', '   '), [])


# ── build_api_topology ────────────────────────────────────────────────────────

class TestBuildApiTopology(unittest.TestCase):
    def _make_nodes(self, spec):
        """spec: {name: {iface_name: net_id, ...}, ...}"""
        nodes = []
        for name, ifaces in spec.items():
            interfaces = [
                {'name': ifname, 'network_id': nid}
                for ifname, nid in ifaces.items()
            ]
            nodes.append({'name': name, 'interfaces': interfaces})
        return nodes

    def test_simple_p2p(self):
        nodes = self._make_nodes({
            'SPINE1': {'Ethernet1': 1},
            'LEAF1':  {'Ethernet1': 1},
        })
        links = build_api_topology(nodes)
        self.assertEqual(len(links), 1)
        names = {links[0]['src_name'], links[0]['dst_name']}
        self.assertEqual(names, {'SPINE1', 'LEAF1'})

    def test_full_leaf_spine(self):
        # 2 spines × 4 leaves = 8 links
        nodes = self._make_nodes({
            'SPINE1': {'Eth1': 1, 'Eth2': 3, 'Eth3': 5, 'Eth4': 7},
            'SPINE2': {'Eth1': 2, 'Eth2': 4, 'Eth3': 6, 'Eth4': 8},
            'LEAF1':  {'Eth1': 1, 'Eth2': 2},
            'LEAF2':  {'Eth1': 3, 'Eth2': 4},
            'LEAF3':  {'Eth1': 5, 'Eth2': 6},
            'LEAF4':  {'Eth1': 7, 'Eth2': 8},
        })
        links = build_api_topology(nodes)
        self.assertEqual(len(links), 8)

    def test_unconnected_interfaces_ignored(self):
        # network_id == 0 means unconnected
        nodes = self._make_nodes({
            'SW1': {'Eth1': 1, 'Eth2': 0},
            'SW2': {'Eth1': 1, 'Eth2': 0},
        })
        links = build_api_topology(nodes)
        self.assertEqual(len(links), 1)

    def test_no_interfaces(self):
        nodes = [{'name': 'SW1', 'interfaces': []},
                 {'name': 'SW2', 'interfaces': []}]
        self.assertEqual(build_api_topology(nodes), [])

    def test_interface_names_preserved(self):
        nodes = self._make_nodes({
            'A': {'Ethernet3': 99},
            'B': {'Ethernet7': 99},
        })
        links = build_api_topology(nodes)
        self.assertEqual(len(links), 1)
        src_if = links[0]['src_if'] if links[0]['src_name'] == 'A' else links[0]['dst_if']
        self.assertEqual(src_if, 'Ethernet3')


# ── classify_layers ───────────────────────────────────────────────────────────

class TestClassifyLayers(unittest.TestCase):
    def _make_graph(self, node_names, edges=None):
        import networkx as nx
        G = nx.Graph()
        for n in node_names:
            G.add_node(n, layer='unknown')
        for u, v in (edges or []):
            G.add_edge(u, v)
        return G

    def test_spine_pattern(self):
        G = self._make_graph(['SPINE1', 'SPINE2', 'LEAF1'])
        classify_layers(G)
        self.assertEqual(G.nodes['SPINE1']['layer'], 'core')
        self.assertEqual(G.nodes['SPINE2']['layer'], 'core')

    def test_leaf_pattern(self):
        G = self._make_graph(['LEAF1', 'LEAF2'])
        classify_layers(G)
        self.assertEqual(G.nodes['LEAF1']['layer'], 'access')
        self.assertEqual(G.nodes['LEAF2']['layer'], 'access')

    def test_core_pattern(self):
        G = self._make_graph(['CR1', 'CORE-SW'])
        classify_layers(G)
        self.assertEqual(G.nodes['CR1']['layer'], 'core')
        self.assertEqual(G.nodes['CORE-SW']['layer'], 'core')

    def test_distribution_pattern(self):
        G = self._make_graph(['DS1', 'DIST-SW'])
        classify_layers(G)
        self.assertEqual(G.nodes['DS1']['layer'], 'distribution')
        self.assertEqual(G.nodes['DIST-SW']['layer'], 'distribution')

    def test_degree_heuristic_fallback(self):
        # No name patterns → degree heuristic. Core threshold requires max_degree >= 4.
        # A and B each connect to 4 leaves → degree 4 (max); leaves have degree 2.
        G = self._make_graph(
            ['A', 'B', 'C', 'D', 'E', 'F'],
            edges=[('A', 'C'), ('A', 'D'), ('A', 'E'), ('A', 'F'),
                   ('B', 'C'), ('B', 'D'), ('B', 'E'), ('B', 'F')],
        )
        classify_layers(G)
        # max_degree == 4 → threshold == 3; A and B (degree 4) → core
        self.assertEqual(G.nodes['A']['layer'], 'core')
        self.assertEqual(G.nodes['B']['layer'], 'core')
        # C/D/E/F have degree 2 → distribution
        self.assertEqual(G.nodes['C']['layer'], 'distribution')

    def test_returns_layer_set(self):
        G = self._make_graph(['SPINE1', 'LEAF1'])
        layers = classify_layers(G)
        self.assertIn('core', layers)
        self.assertIn('access', layers)


# ── compute_layout ────────────────────────────────────────────────────────────

class TestComputeLayout(unittest.TestCase):
    def _make_classified_graph(self):
        import networkx as nx
        G = nx.Graph()
        G.add_node('SPINE1', layer='core')
        G.add_node('SPINE2', layer='core')
        G.add_node('LEAF1',  layer='access')
        G.add_node('LEAF2',  layer='access')
        G.add_edge('SPINE1', 'LEAF1')
        G.add_edge('SPINE1', 'LEAF2')
        G.add_edge('SPINE2', 'LEAF1')
        G.add_edge('SPINE2', 'LEAF2')
        return G

    def test_all_nodes_have_positions(self):
        G = self._make_classified_graph()
        pos = compute_layout(G)
        for node in G.nodes:
            self.assertIn(node, pos)
            x, y = pos[node]
            self.assertIsInstance(x, float)
            self.assertIsInstance(y, float)

    def test_spine_above_leaf(self):
        G = self._make_classified_graph()
        pos = compute_layout(G)
        spine_y = pos['SPINE1'][1]
        leaf_y  = pos['LEAF1'][1]
        self.assertGreater(spine_y, leaf_y)

    def test_x_positions_in_unit_interval(self):
        G = self._make_classified_graph()
        pos = compute_layout(G)
        for node, (x, y) in pos.items():
            self.assertGreater(x, 0.0)
            self.assertLess(x, 1.0)

    def test_same_layer_nodes_different_x(self):
        G = self._make_classified_graph()
        pos = compute_layout(G)
        self.assertNotEqual(pos['SPINE1'][0], pos['SPINE2'][0])
        self.assertNotEqual(pos['LEAF1'][0],  pos['LEAF2'][0])


# ── Icon resolution ────────────────────────────────────────────────────────────

class TestResolveIconPath(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()

    def _touch(self, filename):
        path = os.path.join(self.tmpdir, filename)
        with open(path, 'w') as f:
            f.write('')
        return path

    def test_no_icons_dir_returns_none(self):
        result = resolve_icon_path(
            {'icon': 'Router.png', 'vendor': 'cisco_ios', 'device_type': 'router'},
            os.path.join(self.tmpdir, 'does-not-exist'))
        self.assertIsNone(result)

    def test_prefers_eve_icon_field(self):
        self._touch('Router.png')
        result = resolve_icon_path(
            {'icon': 'Router.png', 'vendor': 'cisco_ios', 'device_type': 'router'},
            self.tmpdir)
        self.assertEqual(result, os.path.join(self.tmpdir, 'Router.png'))

    def test_falls_back_to_vendor_device_type_map(self):
        fallback_name = ICON_FALLBACK_MAP[('arista_eos', 'switch')]
        self._touch(fallback_name)
        result = resolve_icon_path(
            {'icon': 'Nonexistent.png', 'vendor': 'arista_eos', 'device_type': 'switch'},
            self.tmpdir)
        self.assertEqual(result, os.path.join(self.tmpdir, fallback_name))

    def test_falls_back_to_generic_when_nothing_else_matches(self):
        self._touch(GENERIC_ICON_FILENAME)
        result = resolve_icon_path(
            {'icon': '', 'vendor': 'unknown', 'device_type': 'unknown'},
            self.tmpdir)
        self.assertEqual(result, os.path.join(self.tmpdir, GENERIC_ICON_FILENAME))

    def test_returns_none_when_no_icon_resolves_at_all(self):
        result = resolve_icon_path(
            {'icon': '', 'vendor': 'unknown', 'device_type': 'unknown'},
            self.tmpdir)
        self.assertIsNone(result)

    def test_blank_icon_field_does_not_raise(self):
        result = resolve_icon_path({'vendor': 'unknown', 'device_type': 'unknown'},
                                    self.tmpdir)
        self.assertIsNone(result)


# ── Generic hostname filter ───────────────────────────────────────────────────

class TestGenericHostnames(unittest.TestCase):
    def test_localhost_is_generic(self):
        self.assertIn('localhost', _GENERIC_HOSTNAMES)

    def test_real_names_not_generic(self):
        for name in ('SPINE1', 'LEAF2', 'SW-CORE-01', 'R1'):
            self.assertNotIn(name.lower(), _GENERIC_HOSTNAMES)


# ── configure_devices helpers ─────────────────────────────────────────────────

DEVICES = [
    {'name': 'SW1', 'vendor': 'cisco_ios'},
    {'name': 'SW2', 'vendor': 'cisco_ios'},
    {'name': 'R1',  'vendor': 'cisco_ios'},
]


class TestApplyLimit(unittest.TestCase):
    def test_all_returns_all(self):
        result = apply_limit(DEVICES, 'all')
        self.assertEqual(len(result), 3)

    def test_all_case_insensitive(self):
        self.assertEqual(len(apply_limit(DEVICES, 'ALL')), 3)
        self.assertEqual(len(apply_limit(DEVICES, 'All')), 3)

    def test_single_device(self):
        result = apply_limit(DEVICES, 'SW1')
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['name'], 'SW1')

    def test_multiple_devices(self):
        result = apply_limit(DEVICES, 'SW1,R1')
        names = {d['name'] for d in result}
        self.assertEqual(names, {'SW1', 'R1'})

    def test_whitespace_ignored(self):
        result = apply_limit(DEVICES, ' SW1 , SW2 ')
        self.assertEqual(len(result), 2)

    def test_unknown_name_warned_skipped(self):
        # Unknown name is skipped; known names still returned
        result = apply_limit(DEVICES, 'SW1,NONEXISTENT')
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['name'], 'SW1')

    def test_order_preserved(self):
        result = apply_limit(DEVICES, 'R1,SW1')
        self.assertEqual(result[0]['name'], 'R1')
        self.assertEqual(result[1]['name'], 'SW1')


class TestRenderTemplate(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()

    def _write_template(self, content):
        path = os.path.join(self.tmpdir, 'test.j2')
        with open(path, 'w') as f:
            f.write(content)
        return path

    def test_basic_substitution(self):
        tmpl = self._write_template('hostname {{ device.hostname }}')
        result = render_template(tmpl, {'hostname': 'SW1'}, {})
        self.assertEqual(result, ['hostname SW1'])

    def test_blank_lines_stripped(self):
        tmpl = self._write_template('line1\n\n\nline2\n\n')
        result = render_template(tmpl, {}, {})
        self.assertEqual(result, ['line1', 'line2'])

    def test_loop_rendering(self):
        tmpl = self._write_template(
            '{% for v in device.vlans %}vlan {{ v }}{% endfor %}'
        )
        result = render_template(tmpl, {'vlans': [10, 20, 30]}, {})
        self.assertEqual(result, ['vlan 10vlan 20vlan 30'])

    def test_file_not_found_raises(self):
        with self.assertRaises(FileNotFoundError):
            render_template('/nonexistent/path.j2', {}, {})


# ── LabWizard._validate_vlan_id ───────────────────────────────────────────────

class TestValidateVlanId(unittest.TestCase):

    def _ok(self, vid, vendor=None):
        valid, _ = LabWizard._validate_vlan_id(vid, vendor)
        return valid

    def _msg(self, vid, vendor=None):
        _, reason = LabWizard._validate_vlan_id(vid, vendor)
        return reason

    # ── Boundary checks (vendor-agnostic) ──────────────────────────────────

    def test_below_range_rejected(self):
        self.assertFalse(self._ok(0))

    def test_above_range_rejected(self):
        self.assertFalse(self._ok(4095))

    def test_min_valid_no_vendor(self):
        self.assertTrue(self._ok(1))

    def test_max_valid_no_vendor(self):
        self.assertTrue(self._ok(4094))

    # ── Cisco IOS / NX-OS rules ────────────────────────────────────────────

    def test_cisco_vlan1_rejected(self):
        self.assertFalse(self._ok(1, 'cisco_ios'))
        self.assertFalse(self._ok(1, 'cisco_nxos'))

    def test_cisco_reserved_1002_rejected(self):
        for vid in (1002, 1003, 1004, 1005):
            with self.subTest(vid=vid):
                self.assertFalse(self._ok(vid, 'cisco_ios'))

    def test_cisco_normal_range_valid(self):
        for vid in (2, 100, 1001):
            with self.subTest(vid=vid):
                self.assertTrue(self._ok(vid, 'cisco_ios'))

    def test_cisco_extended_range_valid(self):
        for vid in (1006, 2000, 4094):
            with self.subTest(vid=vid):
                self.assertTrue(self._ok(vid, 'cisco_ios'))

    def test_cisco_reason_message_populated(self):
        _, reason = LabWizard._validate_vlan_id(1003, 'cisco_ios')
        self.assertIn('1002', reason)

    # ── Arista / Juniper: no extra restrictions ─────────────────────────────

    def test_arista_vlan1_allowed(self):
        self.assertTrue(self._ok(1, 'arista_eos'))

    def test_arista_reserved_range_allowed(self):
        self.assertTrue(self._ok(1003, 'arista_eos'))

    def test_juniper_full_range_valid(self):
        self.assertTrue(self._ok(1, 'juniper_junos'))
        self.assertTrue(self._ok(4094, 'juniper_junos'))


# ── vlan_groups template rendering ───────────────────────────────────────────

class TestVlanGroups(unittest.TestCase):
    """Verify that shared.vlan_groups scopes VLANs to the correct devices."""

    def _render(self, vendor, device_name, global_vlans, vlan_groups, extra_vlans=None):
        import jinja2
        tmpl = jinja2.Template(VENDOR_BLOCKS[vendor])
        device = {
            'vendor':      vendor,
            'hostname':    device_name,
            'name':        device_name,
            'device_type': 'switch',
            'loopback0':   {'ip': '', 'mask': '255.255.255.255'},
            'routing':     {'protocol': 'none'},
            'extra_vlans': extra_vlans or [],
            'port_channels': [],
            'vpc':         {'role_priority': 10, 'keepalive_source': '',
                            'keepalive_destination': '', 'peer_link_interfaces': []},
            'management':  {'ip': '', 'mask': '255.255.255.255', 'prefixlen': 32,
                            'interface': '', 'ssh_enabled': False,
                            'ssh_key_label': '', 'vty_transport': 'ssh',
                            'aaa_local_login': True},
        }
        shared = {
            'ip_domain_name':   '',
            'ip_domain_lookup': False,
            'ntp':              {'servers': []},
            'vlans':            global_vlans,
            'vlan_groups':      vlan_groups,
            'spanning_tree':    {'mode': 'none'},
            'vtp':              {'mode': 'off', 'domain': ''},
            'vpc_domains':      [],
            'unused_ports':     {'access_port_range': '', 'parking_vlan': 999,
                                 'shutdown': True, 'description': ''},
        }
        rendered = tmpl.render(device=device, shared=shared)
        return [l.strip() for l in rendered.split('\n') if l.strip()]

    def _vlan_lines(self, lines):
        """Return the set of 'vlan N' lines from rendered output."""
        return {l for l in lines if l.startswith('vlan ')}

    # ── Cisco IOS ─────────────────────────────────────────────────────────────

    def test_ios_global_vlan_rendered_for_all(self):
        lines = self._render('cisco_ios', 'SW1',
                             global_vlans=[{'id': 10, 'name': 'MGMT'}],
                             vlan_groups=[])
        self.assertIn('vlan 10', self._vlan_lines(lines))

    def test_ios_group_vlan_rendered_for_member(self):
        groups = [{'name': 'Block1', 'devices': ['SW1'], 'vlans': [{'id': 20, 'name': 'DATA'}]}]
        lines = self._render('cisco_ios', 'SW1', global_vlans=[], vlan_groups=groups)
        self.assertIn('vlan 20', self._vlan_lines(lines))

    def test_ios_group_vlan_not_rendered_for_nonmember(self):
        groups = [{'name': 'Block1', 'devices': ['SW1'], 'vlans': [{'id': 20, 'name': 'DATA'}]}]
        lines = self._render('cisco_ios', 'SW2', global_vlans=[], vlan_groups=groups)
        self.assertNotIn('vlan 20', self._vlan_lines(lines))

    def test_ios_global_and_group_both_rendered(self):
        groups = [{'name': 'Block1', 'devices': ['SW1'], 'vlans': [{'id': 30, 'name': 'VOICE'}]}]
        lines = self._render('cisco_ios', 'SW1',
                             global_vlans=[{'id': 10, 'name': 'MGMT'}],
                             vlan_groups=groups)
        vlan_lines = self._vlan_lines(lines)
        self.assertIn('vlan 10', vlan_lines)
        self.assertIn('vlan 30', vlan_lines)

    # ── Cisco NX-OS ───────────────────────────────────────────────────────────

    def test_nxos_group_vlan_rendered_for_member(self):
        groups = [{'name': 'Block1', 'devices': ['LEAF1'], 'vlans': [{'id': 100, 'name': 'SERVERS'}]}]
        lines = self._render('cisco_nxos', 'LEAF1', global_vlans=[], vlan_groups=groups)
        self.assertIn('vlan 100', self._vlan_lines(lines))

    def test_nxos_group_vlan_not_rendered_for_nonmember(self):
        groups = [{'name': 'Block1', 'devices': ['LEAF1'], 'vlans': [{'id': 100, 'name': 'SERVERS'}]}]
        lines = self._render('cisco_nxos', 'LEAF2', global_vlans=[], vlan_groups=groups)
        self.assertNotIn('vlan 100', self._vlan_lines(lines))

    # ── Arista EOS ────────────────────────────────────────────────────────────

    def test_arista_group_vlan_rendered_for_member(self):
        groups = [{'name': 'Block1', 'devices': ['LEAF1'], 'vlans': [{'id': 200, 'name': 'PROD'}]}]
        lines = self._render('arista_eos', 'LEAF1', global_vlans=[], vlan_groups=groups)
        self.assertIn('vlan 200', self._vlan_lines(lines))

    def test_arista_group_vlan_not_rendered_for_nonmember(self):
        groups = [{'name': 'Block1', 'devices': ['LEAF1'], 'vlans': [{'id': 200, 'name': 'PROD'}]}]
        lines = self._render('arista_eos', 'LEAF2', global_vlans=[], vlan_groups=groups)
        self.assertNotIn('vlan 200', self._vlan_lines(lines))

    # ── Juniper JunOS ─────────────────────────────────────────────────────────

    def test_juniper_group_vlan_rendered_for_member(self):
        groups = [{'name': 'Block1', 'devices': ['QFX1'], 'vlans': [{'id': 50, 'name': 'DMZ'}]}]
        lines = self._render('juniper_junos', 'QFX1', global_vlans=[], vlan_groups=groups)
        self.assertTrue(any('set vlans DMZ vlan-id 50' in l for l in lines))

    def test_juniper_group_vlan_not_rendered_for_nonmember(self):
        groups = [{'name': 'Block1', 'devices': ['QFX1'], 'vlans': [{'id': 50, 'name': 'DMZ'}]}]
        lines = self._render('juniper_junos', 'QFX2', global_vlans=[], vlan_groups=groups)
        self.assertFalse(any('set vlans DMZ vlan-id 50' in l for l in lines))

    def test_juniper_global_and_group_both_rendered(self):
        groups = [{'name': 'Block1', 'devices': ['QFX1'], 'vlans': [{'id': 50, 'name': 'DMZ'}]}]
        lines = self._render('juniper_junos', 'QFX1',
                             global_vlans=[{'id': 10, 'name': 'MGMT'}],
                             vlan_groups=groups)
        self.assertTrue(any('set vlans MGMT vlan-id 10' in l for l in lines))
        self.assertTrue(any('set vlans DMZ vlan-id 50' in l for l in lines))

    # ── Multiple groups ───────────────────────────────────────────────────────

    def test_device_in_multiple_groups_sees_all_vlans(self):
        groups = [
            {'name': 'BlockA', 'devices': ['SW1', 'SW2'], 'vlans': [{'id': 10, 'name': 'VLAN10'}]},
            {'name': 'BlockB', 'devices': ['SW1'],        'vlans': [{'id': 20, 'name': 'VLAN20'}]},
        ]
        lines = self._render('cisco_ios', 'SW1', global_vlans=[], vlan_groups=groups)
        vlan_lines = self._vlan_lines(lines)
        self.assertIn('vlan 10', vlan_lines)
        self.assertIn('vlan 20', vlan_lines)

    def test_other_device_only_sees_its_group_vlan(self):
        groups = [
            {'name': 'BlockA', 'devices': ['SW1', 'SW2'], 'vlans': [{'id': 10, 'name': 'VLAN10'}]},
            {'name': 'BlockB', 'devices': ['SW1'],        'vlans': [{'id': 20, 'name': 'VLAN20'}]},
        ]
        lines = self._render('cisco_ios', 'SW2', global_vlans=[], vlan_groups=groups)
        vlan_lines = self._vlan_lines(lines)
        self.assertIn('vlan 10', vlan_lines)
        self.assertNotIn('vlan 20', vlan_lines)


# ── vendor_drivers_core: registry ───────────────────────────────────────────

class _FakeTestDevice(GenericNetworkDevice):
    """Minimal concrete GenericNetworkDevice subclass, used only to prove
    register_driver() extends DeviceFactory.SUPPORTED_VENDORS without
    depending on any of the three real vendor classes."""
    VENDOR_NAME = "FakeTestVendor"

    def authenticate(self, creds):
        pass

    def enter_config_mode(self):
        pass

    def exit_config_mode(self):
        pass

    def detect_version_info(self):
        pass


class TestVendorDriverRegistry(unittest.TestCase):
    def test_all_drivers_includes_the_three_registered(self):
        keys = {d.vendor_key for d in vendor_drivers_core.all_drivers()}
        self.assertTrue({'cisco_ios', 'juniper_junos', 'arista_eos'}.issubset(keys))

    def test_get_driver_known_and_unknown(self):
        self.assertIs(vendor_drivers_core.get_driver('cisco_ios'), vendor_drivers_core.CISCO_DRIVER)
        self.assertIsNone(vendor_drivers_core.get_driver('nonexistent_vendor'))

    def test_get_driver_for_device_maps_instance_to_driver(self):
        device = CiscoIOSDevice(telnet_conn=None, device_info={})
        driver = vendor_drivers_core.get_driver_for_device(device)
        self.assertIs(driver, vendor_drivers_core.CISCO_DRIVER)

    def test_match_by_mac_known_oui_various_formats(self):
        for mac in ('00:00:0C:AA:BB:CC', '00-00-0C-AA-BB-CC',
                    '0000.0CAA.BBCC', '00000CAABBCC'):
            drivers = vendor_drivers_core.match_by_mac(mac)
            self.assertIn(vendor_drivers_core.CISCO_DRIVER, drivers,
                           "MAC format {!r} did not match".format(mac))

    def test_match_by_mac_unknown_oui_returns_empty(self):
        self.assertEqual(vendor_drivers_core.match_by_mac('FF:FF:FF:00:00:00'), [])

    def test_register_driver_extends_device_factory_supported_vendors(self):
        test_driver = vendor_drivers_core.VendorDriver(
            vendor_key='test_fake_vendor', device_class=_FakeTestDevice,
            first_touch_protocol='ssh',
        )
        self.assertNotIn(_FakeTestDevice, DeviceFactory.SUPPORTED_VENDORS)
        try:
            vendor_drivers_core.register_driver(test_driver)
            self.assertIn(_FakeTestDevice, DeviceFactory.SUPPORTED_VENDORS)
            self.assertIs(vendor_drivers_core.get_driver('test_fake_vendor'), test_driver)
        finally:
            del vendor_drivers_core.VENDOR_DRIVERS['test_fake_vendor']
            if _FakeTestDevice in DeviceFactory.SUPPORTED_VENDORS:
                DeviceFactory.SUPPORTED_VENDORS.remove(_FakeTestDevice)


# ── vendor_drivers_core: bootstrap artifact generation ──────────────────────

class TestGenerateBootstrapArtifacts(unittest.TestCase):
    def test_cisco_artifact_contains_expected_commands(self):
        artifact = vendor_drivers_core.CISCO_DRIVER.generate_bootstrap_artifact(
            '10.99.0.1', 'S3cr3t', '/tftp', '/http')
        self.assertIn('crypto key generate rsa', artifact.content)
        self.assertIn('ip ssh version 2', artifact.content)
        self.assertIn('ip helper-address 10.99.0.1', artifact.content)
        self.assertIn('secret S3cr3t', artifact.content)
        # Delivered via TFTP as a plain IOS config (Cisco Auto-Install),
        # confirmed against real hardware — not an HTTP-fetched POAP
        # script, which real IOS-XE/CSR1000v never actually requests.
        self.assertEqual(artifact.filename, 'router-confg')
        self.assertEqual(artifact.transport, 'tftp')
        # Per-interface commands, not a range — a range command rejects
        # its whole self (cascading to reject the next line too) if the
        # range's upper bound doesn't exist on the real device, confirmed
        # against real hardware; individual 'interface X' lines fail
        # independently instead.
        self.assertNotIn('interface range', artifact.content)
        self.assertIn('interface GigabitEthernet1\n', artifact.content)
        self.assertIn('interface GigabitEthernet0/0\n', artifact.content)

    def test_juniper_artifact_contains_expected_config(self):
        artifact = vendor_drivers_core.JUNIPER_DRIVER.generate_bootstrap_artifact(
            '10.99.0.1', 'S3cr3t', '/tftp', '/http')
        self.assertIn('services', artifact.content)
        self.assertIn('ssh;', artifact.content)
        self.assertIn('server 10.99.0.1', artifact.content)
        self.assertEqual(artifact.transport, 'tftp')

    def test_arista_artifact_contains_expected_commands(self):
        artifact = vendor_drivers_core.ARISTA_DRIVER.generate_bootstrap_artifact(
            '10.99.0.1', 'S3cr3t', '/tftp', '/http')
        self.assertIn('management ssh', artifact.content)
        self.assertIn('ip helper-address 10.99.0.1', artifact.content)
        self.assertEqual(artifact.transport, 'http')


# ── vendor_drivers_core: cutover command dispatch ───────────────────────────

class TestVendorDriverCutoverCommands(unittest.TestCase):
    def test_cisco_is_not_commit_confirmed_style(self):
        self.assertIsNone(vendor_drivers_core.CISCO_DRIVER.commit_command(5))
        self.assertIn('reload in 5', vendor_drivers_core.CISCO_DRIVER.pre_apply_commands(5))
        self.assertIn('reload cancel', vendor_drivers_core.CISCO_DRIVER.confirm_commands())

    def test_juniper_is_commit_confirmed_style(self):
        self.assertEqual(vendor_drivers_core.JUNIPER_DRIVER.commit_command(5), 'commit confirmed 5')
        self.assertEqual(vendor_drivers_core.JUNIPER_DRIVER.pre_apply_commands(5), [])
        self.assertEqual(vendor_drivers_core.JUNIPER_DRIVER.config_session_entry_commands(), ['configure'])
        self.assertEqual(vendor_drivers_core.JUNIPER_DRIVER.confirm_commands(), ['commit'])

    def test_arista_confirm_reenters_the_same_named_session(self):
        self.assertEqual(vendor_drivers_core.ARISTA_DRIVER.commit_command(5), 'commit timer 5')
        entry = vendor_drivers_core.ARISTA_DRIVER.config_session_entry_commands()
        self.assertEqual(len(entry), 1)
        self.assertTrue(entry[0].startswith('configure session '))
        confirm = vendor_drivers_core.ARISTA_DRIVER.confirm_commands()
        self.assertEqual(confirm[0], entry[0])
        self.assertEqual(confirm[1], 'commit')

    def test_uplink_relay_removal_shapes_differ_by_vendor(self):
        cisco_cmds = vendor_drivers_core.CISCO_DRIVER.build_uplink_relay_removal_commands(
            'GigabitEthernet0/1', '10.99.0.1')
        self.assertEqual(cisco_cmds[0], 'interface GigabitEthernet0/1')

        juniper_cmds = vendor_drivers_core.JUNIPER_DRIVER.build_uplink_relay_removal_commands(
            'ge-0/0/0', '10.99.0.1')
        self.assertTrue(all(not c.startswith('interface ') for c in juniper_cmds))


# ── dhcp_ztp_core: dnsmasq config rendering ─────────────────────────────────

class TestRenderDnsmasqConfig(unittest.TestCase):
    def _pool(self, hop_index=0, gateway='10.99.0.1'):
        return dhcp_ztp_core.HopPool(
            hop_index=hop_index, subnet='10.99.0.0/24',
            range_start='10.99.0.10', range_end='10.99.0.200',
            netmask='255.255.255.0', gateway=gateway,
        )

    def test_single_pool_single_vendor(self):
        artifact = vendor_drivers_core.BootstrapArtifact(
            filename='poap.py', content='x', transport='http')
        config = dhcp_ztp_core.render_dnsmasq_config(
            [self._pool()], {'cisco_ios': artifact}, '10.99.0.1', '/opt/tftp')
        self.assertIn(
            'dhcp-range=set:hop0,10.99.0.10,10.99.0.200,255.255.255.0,12h', config)
        self.assertIn('dhcp-option=tag:hop0,3,10.99.0.1', config)
        self.assertIn('dhcp-mac=set:cisco_ios,00:00:0C:*', config)
        self.assertIn('dhcp-option=tag:cisco_ios,67,http://10.99.0.1:8080/poap.py', config)
        self.assertIn('tftp-root=/opt/tftp', config)

    def test_two_vendors_coexist_within_one_pool(self):
        artifacts = {
            'cisco_ios': vendor_drivers_core.BootstrapArtifact('poap.py', 'x', 'http'),
            'juniper_junos': vendor_drivers_core.BootstrapArtifact('ztp.conf', 'y', 'tftp'),
        }
        config = dhcp_ztp_core.render_dnsmasq_config(
            [self._pool()], artifacts, '10.99.0.1', '/opt/tftp')
        self.assertIn('dhcp-option=tag:cisco_ios,67,http://10.99.0.1:8080/poap.py', config)
        self.assertIn('dhcp-option=tag:juniper_junos,67,ztp.conf', config)
        self.assertIn('dhcp-mac=set:cisco_ios,00:00:0C:*', config)
        self.assertIn('dhcp-mac=set:juniper_junos,00:05:85:*', config)

    def test_multiple_hop_pools_each_get_their_own_range(self):
        pool0 = self._pool(hop_index=0, gateway='10.99.0.1')
        pool1 = dhcp_ztp_core.HopPool(
            hop_index=1, subnet='10.99.1.0/24',
            range_start='10.99.1.2', range_end='10.99.1.253',
            netmask='255.255.255.0', gateway='10.99.0.5',
        )
        config = dhcp_ztp_core.render_dnsmasq_config([pool0, pool1], {}, '10.99.0.1', '/opt/tftp')
        self.assertIn('dhcp-range=set:hop0,10.99.0.10,10.99.0.200,255.255.255.0,12h', config)
        self.assertIn('dhcp-range=set:hop1,10.99.1.2,10.99.1.253,255.255.255.0,12h', config)
        self.assertIn('dhcp-option=tag:hop1,3,10.99.0.5', config)


# ── dhcp_ztp_core: lease parsing/diffing/scoping ─────────────────────────────

class TestParseLeasesText(unittest.TestCase):
    def test_parses_valid_lines(self):
        text = "1234567890 00:00:0c:aa:bb:cc 10.99.0.10 devicename01 *\n"
        leases = dhcp_ztp_core.parse_leases_text(text)
        self.assertEqual(len(leases), 1)
        self.assertEqual(leases[0].mac, '00:00:0c:aa:bb:cc')
        self.assertEqual(leases[0].ip, '10.99.0.10')
        self.assertEqual(leases[0].expiry, 1234567890)

    def test_empty_text_returns_empty_list(self):
        self.assertEqual(dhcp_ztp_core.parse_leases_text(''), [])

    def test_malformed_epoch_line_skipped(self):
        text = "not-an-epoch aa:bb:cc:dd:ee:ff 10.0.0.1 host *\n"
        self.assertEqual(dhcp_ztp_core.parse_leases_text(text), [])

    def test_short_line_skipped(self):
        self.assertEqual(dhcp_ztp_core.parse_leases_text("123 aa:bb:cc\n"), [])


class TestFindNewLeases(unittest.TestCase):
    def test_set_difference_by_mac(self):
        l1 = dhcp_ztp_core.Lease(mac='aa', ip='1.1.1.1', hostname='h1', expiry=1)
        l2 = dhcp_ztp_core.Lease(mac='bb', ip='2.2.2.2', hostname='h2', expiry=2)
        self.assertEqual(dhcp_ztp_core.find_new_leases([l1], [l1, l2]), [l2])

    def test_no_new_leases(self):
        l1 = dhcp_ztp_core.Lease(mac='aa', ip='1.1.1.1', hostname='h1', expiry=1)
        self.assertEqual(dhcp_ztp_core.find_new_leases([l1], [l1]), [])


class TestLeaseInPool(unittest.TestCase):
    def setUp(self):
        self.pool = dhcp_ztp_core.HopPool(
            hop_index=0, subnet='10.99.0.0/24',
            range_start='10.99.0.10', range_end='10.99.0.200',
            netmask='255.255.255.0', gateway='10.99.0.1',
        )

    def test_lease_within_range(self):
        lease = dhcp_ztp_core.Lease(mac='aa', ip='10.99.0.50', hostname='h', expiry=1)
        self.assertTrue(dhcp_ztp_core.lease_in_pool(lease, self.pool))

    def test_lease_outside_range(self):
        lease = dhcp_ztp_core.Lease(mac='aa', ip='10.99.1.50', hostname='h', expiry=1)
        self.assertFalse(dhcp_ztp_core.lease_in_pool(lease, self.pool))

    def test_lease_at_range_boundary(self):
        lease = dhcp_ztp_core.Lease(mac='aa', ip='10.99.0.200', hostname='h', expiry=1)
        self.assertTrue(dhcp_ztp_core.lease_in_pool(lease, self.pool))


# ── bootstrap_core: node naming ──────────────────────────────────────────────

class TestDeriveNodeName(unittest.TestCase):
    def test_uses_hostname_when_present(self):
        self.assertEqual(
            bootstrap_core._derive_node_name('SW-A', 0, 'aa:bb:cc:dd:ee:ff'), 'SW-A')

    def test_falls_back_to_hop_and_mac_suffix_when_hostname_blank(self):
        name = bootstrap_core._derive_node_name('', 2, 'aa:bb:cc:dd:ee:ff')
        self.assertEqual(name, 'hop2-DDEEFF')


# ── bootstrap_core: LLDP-based uplink/downstream classification ─────────────

class TestClassifyUplink(unittest.TestCase):
    def test_hop0_device_has_no_uplink(self):
        neighbors = [('Gi0/1', 'SW-B', 'Gi0/0'), ('Gi0/2', 'SW-C', 'Gi0/0')]
        uplink, downstream = bootstrap_core.classify_uplink(neighbors, None)
        self.assertIsNone(uplink)
        self.assertEqual(downstream, ['Gi0/1', 'Gi0/2'])

    def test_uplink_matches_parent_name(self):
        neighbors = [('Gi0/0', 'SW-A', 'Gi0/1'), ('Gi0/1', 'SW-C', 'Gi0/0')]
        uplink, downstream = bootstrap_core.classify_uplink(neighbors, 'SW-A')
        self.assertEqual(uplink, 'Gi0/0')
        self.assertEqual(downstream, ['Gi0/1'])

    def test_leaf_device_has_no_downstream(self):
        neighbors = [('Gi0/0', 'SW-A', 'Gi0/1')]
        uplink, downstream = bootstrap_core.classify_uplink(neighbors, 'SW-A')
        self.assertEqual(uplink, 'Gi0/0')
        self.assertEqual(downstream, [])

    def test_duplicate_local_interfaces_deduped(self):
        neighbors = [('Gi0/1', 'SW-B', 'Gi0/0'), ('Gi0/1', 'SW-B', 'Gi0/1')]
        uplink, downstream = bootstrap_core.classify_uplink(neighbors, None)
        self.assertEqual(downstream, ['Gi0/1'])

    def test_no_neighbor_matches_parent(self):
        neighbors = [('Gi0/1', 'SW-B', 'Gi0/0')]
        uplink, downstream = bootstrap_core.classify_uplink(neighbors, 'SW-NOT-PRESENT')
        self.assertIsNone(uplink)
        self.assertEqual(downstream, ['Gi0/1'])


# ── bootstrap_core: IP planning ──────────────────────────────────────────────

class TestBuildChildPool(unittest.TestCase):
    def test_deterministic_subnet_allocation(self):
        pool1 = bootstrap_core._build_child_pool(1, '10.99.0.0/16', 24, '10.99.0.5')
        self.assertEqual(pool1.subnet, '10.99.1.0/24')
        self.assertEqual(pool1.gateway, '10.99.0.5')
        # .1 is deliberately left free (e.g. for gateway/router use) —
        # the DHCP range starts at the second usable host.
        self.assertEqual(pool1.range_start, '10.99.1.2')
        self.assertEqual(pool1.range_end, '10.99.1.253')

    def test_different_pool_indices_get_different_subnets(self):
        pool1 = bootstrap_core._build_child_pool(1, '10.99.0.0/16', 24, '10.99.0.5')
        pool2 = bootstrap_core._build_child_pool(2, '10.99.0.0/16', 24, '10.99.1.5')
        self.assertNotEqual(pool1.subnet, pool2.subnet)


# ── bootstrap_core: jump-host route injection ────────────────────────────────

class _FakeRouteSession:
    """Fake JumpHostSession exposing only run_command(), for testing
    add_jump_host_route()'s idempotency without a real SSH session."""

    def __init__(self, existing_routes=None):
        self.existing_routes = existing_routes or set()
        self.commands = []

    def run_command(self, command, timeout=30):
        self.commands.append(command)
        if command.startswith('ip route show'):
            subnet = command.split()[-1]
            return (0, subnet if subnet in self.existing_routes else '', '')
        return (0, '', '')


class TestAddJumpHostRoute(unittest.TestCase):
    def test_adds_route_when_absent(self):
        session = _FakeRouteSession()
        added = bootstrap_core.add_jump_host_route(session, '10.99.1.0/24', '10.99.0.5')
        self.assertTrue(added)
        self.assertIn('ip route add 10.99.1.0/24 via 10.99.0.5', session.commands)

    def test_skips_when_already_present(self):
        session = _FakeRouteSession(existing_routes={'10.99.1.0/24'})
        added = bootstrap_core.add_jump_host_route(session, '10.99.1.0/24', '10.99.0.5')
        self.assertFalse(added)
        self.assertNotIn('ip route add 10.99.1.0/24 via 10.99.0.5', session.commands)


# ── cutover_core: dead-man's-switch flow dispatch ───────────────────────────

class _FakeCutoverDevice:
    """Stub device object recording every command sent — enough to verify
    cutover_core's command SEQUENCING without any real device/SSH I/O."""

    def __init__(self, responses=None):
        self.sent = []
        self._responses = responses or {}

    def send_command(self, cmd, wait_time=0.5):
        self.sent.append(cmd)
        return self._responses.get(cmd, '')

    def apply_configuration(self, lines):
        self.sent.append(('apply_configuration', tuple(lines)))
        return 0


class TestCutoverFlowDispatch(unittest.TestCase):
    def test_cisco_style_arms_revert_before_applying_config(self):
        device_obj = _FakeCutoverDevice()
        cutover_core._apply_cisco_style(
            device_obj, vendor_drivers_core.CISCO_DRIVER, ['line1'], 5)
        self.assertEqual(device_obj.sent[0], 'copy running-config startup-config')
        self.assertEqual(device_obj.sent[1], 'reload in 5')
        self.assertEqual(device_obj.sent[2], ('apply_configuration', ('line1',)))

    def test_commit_confirmed_style_enters_context_then_commits_last(self):
        device_obj = _FakeCutoverDevice()
        rejected = cutover_core._apply_commit_confirmed_style(
            device_obj, vendor_drivers_core.JUNIPER_DRIVER, ['set x'], 5)
        self.assertEqual(device_obj.sent[0], 'configure')
        self.assertEqual(device_obj.sent[1], 'set x')
        self.assertEqual(device_obj.sent[-1], 'commit confirmed 5')
        self.assertEqual(rejected, 0)

    def test_commit_confirmed_style_never_calls_exit_config_mode(self):
        # exit_config_mode() isn't even defined on the stub — if
        # _apply_commit_confirmed_style tried to call it, this would raise
        # AttributeError instead of completing normally.
        device_obj = _FakeCutoverDevice()
        cutover_core._apply_commit_confirmed_style(
            device_obj, vendor_drivers_core.JUNIPER_DRIVER, ['set x'], 5)

    def test_commit_confirmed_style_counts_rejections(self):
        device_obj = _FakeCutoverDevice(responses={'bad line': 'error: invalid input'})
        rejected = cutover_core._apply_commit_confirmed_style(
            device_obj, vendor_drivers_core.JUNIPER_DRIVER, ['bad line', 'good line'], 5)
        self.assertEqual(rejected, 1)

    def test_arista_enters_named_session_and_commits_with_timer(self):
        device_obj = _FakeCutoverDevice()
        cutover_core._apply_commit_confirmed_style(
            device_obj, vendor_drivers_core.ARISTA_DRIVER, ['interface Eth1'], 5)
        self.assertTrue(device_obj.sent[0].startswith('configure session '))
        self.assertEqual(device_obj.sent[-1], 'commit timer 5')


# ── Main ──────────────────────────────────────────────────────────────────────

if __name__ == '__main__':
    unittest.main(verbosity=2)
