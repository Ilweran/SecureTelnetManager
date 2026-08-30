#!/usr/bin/env python3
"""
wizard_core.py — LabWizard class and all supporting helpers.

Imported by lab_wizard.py (main entry point).
"""

import ipaddress
import os
import re
import sys
import yaml

from eve_ng_api import EVENGApiClient

# ── Constants ─────────────────────────────────────────────────────────────────

CONFIGURABLE_VENDORS = {'cisco_ios', 'cisco_nxos', 'arista_eos', 'juniper_junos'}

TEMPLATE_VENDOR_MAP = {
    'iol':          ('cisco_ios',     None),        # L2 vs L3 resolved from image
    'iosv':         ('cisco_ios',     'router'),
    'iosvl2':       ('cisco_ios',     'l2_switch'),
    'csr1000v':     ('cisco_ios',     'router'),
    'csr1000vng':   ('cisco_ios',     'router'),
    'nxosv':        ('cisco_nxos',    'switch'),
    'nxosv9000':    ('cisco_nxos',    'switch'),
    'asav':         ('cisco_asa',     'firewall'),
    'cat9kv':       ('cisco_ios',     'l3_switch'),
    'vmx':          ('juniper_junos', 'router'),
    'vsrx':         ('juniper_junos', 'firewall'),
    'vsrxng':       ('juniper_junos', 'firewall'),
    'vqfx':         ('juniper_junos', 'switch'),
    'vqfx-re':      ('juniper_junos', 'switch'),
    'veos':         ('arista_eos',    'switch'),
    'veos-lab':     ('arista_eos',    'switch'),
    'ceos':         ('arista_eos',    'switch'),
    'paloalto':     ('paloalto',      'firewall'),
    'pan':          ('paloalto',      'firewall'),
    'fortigate':    ('fortinet',      'firewall'),
    'linux':        ('linux',         'server'),
    'docker':       ('linux',         'container'),
    'qemu':         (None,            None),        # determined from image
}

# Regex patterns matched against the image filename. Applied after template lookup.
# Tuple: (pattern, vendor_if_currently_none, dtype_if_currently_none)
IMAGE_REFINEMENT = [
    (r'(?i)LinuxL2',                    None,            'l2_switch'),
    (r'(?i)LinuxL3',                    None,            'router'),
    (r'(?i)tinycore|tiny_core',         'linux',         'pc'),
    (r'(?i)ubuntu|debian|centos|rhel',  'linux',         'server'),
    (r'(?i)windows|win20',              'windows',       'server'),
    (r'(?i)palo.?alto|pan-os',          'paloalto',      'firewall'),
    (r'(?i)fortigate|fortios',          'fortinet',      'firewall'),
    (r'(?i)veos|ceos',                  'arista_eos',    'switch'),
    (r'(?i)vmx|vsrx|vqfx|junos',       'juniper_junos', 'router'),
    (r'(?i)i86bi.*l2',                  'cisco_ios',     'l2_switch'),
    (r'(?i)i86bi.*l3',                  'cisco_ios',     'router'),
    (r'(?i)i86bi',                      'cisco_ios',     'router'),
]

# Vendor keywords parsed from GET /api/list/templates/ display names (last resort).
DISPLAY_NAME_KEYWORDS = [
    ('Cisco',      'cisco_ios'),
    ('Juniper',    'juniper_junos'),
    ('Arista',     'arista_eos'),
    ('Palo Alto',  'paloalto'),
    ('Fortinet',   'fortinet'),
    ('Linux',      'linux'),
    ('Windows',    'windows'),
    ('A10',        'a10'),
    ('F5',         'f5'),
    ('CheckPoint', 'checkpoint'),
]

ROUTING_PROTOCOL_LABELS = {
    'ospf':   'OSPF (OSPFv2, IPv4)',
    'ospfv3': 'OSPFv3 (IPv6)',
    'isis':   'IS-IS',
    'eigrp':  'EIGRP',
    'bgp':    'BGP',
    'none':   'No routing protocol',
}

SHARED_MENU = [
    ('1', 'Set IP domain name'),
    ('2', 'Toggle IP domain lookup (no ip domain-lookup)  [Cisco only]'),
    ('3', 'Configure NTP servers'),
    ('4', 'Add VLANs (global or per distribution block)'),
    ('5', 'Configure spanning-tree mode'),
    ('6', 'Configure VTP mode / domain  [Cisco only]'),
    ('7', 'Configure vPC domain pairs  [NX-OS only]'),
    ('8', 'Configure unused port policy'),
    ('9', 'Review shared configuration'),
    ('0', 'Done — proceed to device configuration'),
]

DEVICE_MENU = [
    ('1', 'Set / change hostname'),
    ('2', 'Set Loopback0 IP address'),
    ('3', 'Configure routing protocol'),
    ('4', 'Add device-specific VLANs'),
    ('5', 'Configure port-channels  (LACP / vPC member / uplink)'),
    ('6', 'Configure vPC device parameters  [NX-OS only]'),
    ('m', 'Configure management IP + SSH hardening'),
    ('7', 'Review current configuration'),
    ('8', 'Done — move to next device'),
    ('9', 'Skip this device (no config generated)'),
    ('q', 'Quit wizard entirely'),
]

STP_MODES = {
    'rapid-pvst': 'Rapid PVST+ (recommended for Cisco/Arista)',
    'mstp':       'MSTP / MST (Cisco: mst, Arista: mstp, Juniper: mstp)',
    'pvst':       'PVST+ (Cisco/Juniper only; not supported on Arista)',
    'none':       'No spanning-tree configuration',
}

VTP_MODES = {
    'off':         'Off (no VTP — recommended)',
    'transparent': 'Transparent',
    'client':      'Client',
    'server':      'Server',
}

PC_MODES = {
    'trunk':  'Trunk (carries multiple VLANs)',
    'access': 'Access (single VLAN)',
}

LACP_MODES = {
    'active':  'Active (preferred — initiates LACP)',
    'passive': 'Passive',
    'on':      'Static (no LACP negotiation)',
}

# ── Jinja2 template skeleton strings ─────────────────────────────────────────
#
# Jinja2 comment syntax: {# this is a comment #}
# Block tags: {% ... %}    Expressions: {{ ... }}    Comments: {# ... #}

CISCO_IOS_BLOCK = """\
{% if device.vendor == 'cisco_ios' %}
hostname {{ device.hostname }}
{% if shared.ip_domain_name %}
ip domain-name {{ shared.ip_domain_name }}
{% endif %}
{% if not shared.ip_domain_lookup %}
no ip domain-lookup
{% endif %}
!
{% for server in shared.ntp.servers %}
ntp server {{ server }}{% if shared.ntp.source_interface %} source {{ shared.ntp.source_interface }}{% endif %}
{% endfor %}
{% if shared.spanning_tree.mode != 'none' %}
spanning-tree mode {{ 'mst' if shared.spanning_tree.mode == 'mstp' else shared.spanning_tree.mode }}
{% endif %}
{% if shared.vtp.mode %}
vtp mode {{ shared.vtp.mode }}
{% if shared.vtp.domain %}
vtp domain {{ shared.vtp.domain }}
{% endif %}
{% endif %}
!
{% for vlan in shared.vlans %}
vlan {{ vlan.id }}
 name {{ vlan.name }}
!
{% endfor %}
{% for group in shared.vlan_groups %}
{% if device.name in group.devices %}
{% for vlan in group.vlans %}
vlan {{ vlan.id }}
 name {{ vlan.name }}
!
{% endfor %}
{% endif %}
{% endfor %}
{% for vlan in device.extra_vlans %}
vlan {{ vlan.id }}
 name {{ vlan.name }}
!
{% endfor %}
{% if shared.unused_ports.access_port_range %}
interface range {{ shared.unused_ports.access_port_range }}
{% if shared.unused_ports.description %}
 description {{ shared.unused_ports.description }}
{% endif %}
 switchport mode access
 switchport access vlan {{ shared.unused_ports.parking_vlan }}
{% if shared.unused_ports.shutdown %}
 shutdown
{% endif %}
!
{% endif %}
{% if device.loopback0.ip %}
interface Loopback0
 ip address {{ device.loopback0.ip }} {{ device.loopback0.mask }}
{% if device.routing.protocol == 'ospf' %}
 ip ospf {{ device.routing.ospf.process_id }} area 0
{% elif device.routing.protocol == 'isis' %}
 ip router isis
{% endif %}
 no shutdown
!
{% endif %}
{% if device.management.ip %}
interface {{ device.management.interface }}
 ip address {{ device.management.ip }} {{ device.management.mask }}
 no shutdown
!
{% endif %}
{% if device.management.ssh_enabled %}
{% if not shared.ip_domain_name %}
{# crypto key generate rsa requires a domain-name to already be set —
   fall back to a placeholder if the operator didn't set one in the
   shared wizard, so key generation (and therefore SSH itself) doesn't
   silently fail. #}
ip domain-name ssh-mgmt.local
{% endif %}
crypto key generate rsa modulus 2048 label {{ device.management.ssh_key_label }}
ip ssh version 2
line vty 0 4
 transport input {{ device.management.vty_transport }}
{% if device.management.aaa_local_login %}
 login local
{% endif %}
!
{% endif %}
{% for pc in device.port_channels %}
interface port-channel{{ pc.id }}
{% if pc.description %}
 description {{ pc.description }}
{% endif %}
{% if pc.mode == 'trunk' %}
 switchport mode trunk
 switchport trunk allowed vlan {{ pc.allowed_vlans if pc.allowed_vlans else 'all' }}
{% else %}
 switchport mode access
 switchport access vlan {{ pc.access_vlan }}
{% endif %}
 no shutdown
!
{% for m in pc.members %}
interface {{ m.interface }}
 channel-group {{ pc.id }} mode {{ m.lacp_mode }}
 no shutdown
!
{% endfor %}
{% endfor %}
{% if device.routing.protocol == 'ospf' %}
router ospf {{ device.routing.ospf.process_id }}
 router-id {{ device.routing.ospf.router_id }}
{% for net in device.routing.ospf.networks %}
 network {{ net.ip }} {{ net.wildcard }} area {{ net.area }}
{% endfor %}
!
{% elif device.routing.protocol == 'isis' %}
router isis
 net {{ device.routing.isis.net }}
 is-type {{ device.routing.isis.is_type }}
 metric-style {{ device.routing.isis.metric_style }}
!
{% elif device.routing.protocol == 'eigrp' %}
router eigrp {{ device.routing.eigrp.as_number }}
{% for net in device.routing.eigrp.networks %}
 network {{ net.ip }} {{ net.wildcard }}
{% endfor %}
!
{% elif device.routing.protocol == 'bgp' %}
router bgp {{ device.routing.bgp.local_as }}
 bgp router-id {{ device.routing.bgp.router_id }}
{% for nbr in device.routing.bgp.neighbors %}
 neighbor {{ nbr.ip }} remote-as {{ nbr.remote_as }}
{% if nbr.description %}
 neighbor {{ nbr.ip }} description {{ nbr.description }}
{% endif %}
{% endfor %}
{% for net in device.routing.bgp.networks %}
 network {{ net }}
{% endfor %}
!
{% endif %}
{% endif %}
{# end cisco_ios #}
"""

CISCO_NXOS_BLOCK = """\
{% if device.vendor == 'cisco_nxos' %}
{# ── Feature enablement (must precede any config that requires it) ── #}
feature lldp
{% if (shared.vlans or device.extra_vlans) and device.device_type in ('switch', 'l2_switch', 'l3_switch') %}
feature interface-vlan
{% endif %}
{% set ns = namespace(in_vpc=false) %}
{% for d in shared.vpc_domains %}{% if device.name in d.devices %}{% set ns.in_vpc = true %}{% endif %}{% endfor %}
{% if ns.in_vpc %}
feature vpc
feature lacp
{% elif device.port_channels %}
feature lacp
{% endif %}
{% if device.routing.protocol == 'ospf' %}
feature ospf
{% elif device.routing.protocol == 'bgp' %}
feature bgp
{% elif device.routing.protocol == 'eigrp' %}
feature eigrp
{% elif device.routing.protocol == 'isis' %}
feature isis
{% endif %}
!
hostname {{ device.hostname }}
{% if shared.ip_domain_name %}
ip domain-name {{ shared.ip_domain_name }}
{% endif %}
{% if not shared.ip_domain_lookup %}
no ip domain-lookup
{% endif %}
!
{% for server in shared.ntp.servers %}
ntp server {{ server }}{% if shared.ntp.source_interface %} source {{ shared.ntp.source_interface }}{% endif %}
{% endfor %}
{% if shared.spanning_tree.mode not in ('none', 'pvst') %}
spanning-tree mode {{ 'mst' if shared.spanning_tree.mode == 'mstp' else shared.spanning_tree.mode }}
{% endif %}
{% if shared.vtp.mode %}
vtp mode {{ shared.vtp.mode }}
{% if shared.vtp.domain %}
vtp domain {{ shared.vtp.domain }}
{% endif %}
{% endif %}
!
{% for vlan in shared.vlans %}
vlan {{ vlan.id }}
 name {{ vlan.name }}
!
{% endfor %}
{% for group in shared.vlan_groups %}
{% if device.name in group.devices %}
{% for vlan in group.vlans %}
vlan {{ vlan.id }}
 name {{ vlan.name }}
!
{% endfor %}
{% endif %}
{% endfor %}
{% for vlan in device.extra_vlans %}
vlan {{ vlan.id }}
 name {{ vlan.name }}
!
{% endfor %}
{% if shared.unused_ports.access_port_range %}
interface {{ shared.unused_ports.access_port_range }}
{% if shared.unused_ports.description %}
 description {{ shared.unused_ports.description }}
{% endif %}
 switchport mode access
 switchport access vlan {{ shared.unused_ports.parking_vlan }}
{% if shared.unused_ports.shutdown %}
 shutdown
{% endif %}
!
{% endif %}
{% if device.loopback0.ip %}
interface Loopback0
 ip address {{ device.loopback0.ip }}/32
 no shutdown
!
{% endif %}
{% if device.management.ip %}
interface {{ device.management.interface }}
  ip address {{ device.management.ip }} {{ device.management.mask }}
  no shutdown
!
{% endif %}
{% if device.management.ssh_enabled %}
{# NX-OS auto-generates a default RSA key the moment 'feature ssh' is
   enabled if none exists yet, but an explicit, named key is generated
   here anyway for determinism/consistency with the other Cisco block. #}
feature ssh
crypto key generate rsa modulus 2048 label {{ device.management.ssh_key_label }}
line vty
  transport input {{ device.management.vty_transport }}
!
{% endif %}
{% set vpc_dom = namespace(found=none) %}
{% for d in shared.vpc_domains %}{% if device.name in d.devices %}{% set vpc_dom.found = d %}{% endif %}{% endfor %}
{% if vpc_dom.found %}
vpc domain {{ vpc_dom.found.domain_id }}
  role priority {{ device.vpc.role_priority }}
{% if device.vpc.keepalive_source and device.vpc.keepalive_destination %}
  peer-keepalive destination {{ device.vpc.keepalive_destination }} source {{ device.vpc.keepalive_source }}
{% endif %}
{% if vpc_dom.found.peer_gateway %}
  peer-gateway
{% endif %}
{% if vpc_dom.found.auto_recovery %}
  auto-recovery
{% endif %}
{% if vpc_dom.found.arp_synchronize %}
  ip arp synchronize
{% endif %}
!
{% if device.vpc.peer_link_interfaces %}
interface port-channel{{ vpc_dom.found.peer_link_port_channel }}
  description vPC Peer-Link
  switchport mode trunk
  vpc peer-link
  no shutdown
!
{% for iface in device.vpc.peer_link_interfaces %}
interface {{ iface }}
  description vPC Peer-Link member
  switchport mode trunk
  channel-group {{ vpc_dom.found.peer_link_port_channel }} mode active
  no shutdown
!
{% endfor %}
{% endif %}
{% endif %}
{% for pc in device.port_channels %}
interface port-channel{{ pc.id }}
{% if pc.description %}
  description {{ pc.description }}
{% endif %}
{% if pc.mode == 'trunk' %}
  switchport mode trunk
  switchport trunk allowed vlan {{ pc.allowed_vlans if pc.allowed_vlans else 'all' }}
{% else %}
  switchport mode access
  switchport access vlan {{ pc.access_vlan }}
{% endif %}
{% if pc.vpc_id is not none %}
  vpc {{ pc.vpc_id }}
{% endif %}
  no shutdown
!
{% for m in pc.members %}
interface {{ m.interface }}
  channel-group {{ pc.id }} mode {{ m.lacp_mode }}
  no shutdown
!
{% endfor %}
{% endfor %}
{% if device.routing.protocol == 'ospf' %}
router ospf {{ device.routing.ospf.process_id }}
  router-id {{ device.routing.ospf.router_id }}
{% for net in device.routing.ospf.networks %}
  network {{ net.ip }}/{{ net.wildcard }} area {{ net.area }}
{% endfor %}
!
{% elif device.routing.protocol == 'bgp' %}
router bgp {{ device.routing.bgp.local_as }}
  router-id {{ device.routing.bgp.router_id }}
{% for nbr in device.routing.bgp.neighbors %}
  neighbor {{ nbr.ip }} remote-as {{ nbr.remote_as }}
{% if nbr.description %}
  neighbor {{ nbr.ip }} description {{ nbr.description }}
{% endif %}
{% endfor %}
!
{% elif device.routing.protocol == 'eigrp' %}
router eigrp {{ device.routing.eigrp.as_number }}
{% for net in device.routing.eigrp.networks %}
  network {{ net.ip }} {{ net.wildcard }}
{% endfor %}
!
{% endif %}
{% endif %}
{# end cisco_nxos #}
"""

ARISTA_EOS_BLOCK = """\
{% if device.vendor == 'arista_eos' %}
hostname {{ device.hostname }}
{% if shared.ip_domain_name %}
dns domain {{ shared.ip_domain_name }}
{% endif %}
!
{% for server in shared.ntp.servers %}
ntp server {{ server }}
{% endfor %}
{% if shared.ntp.source_interface %}
ntp local-interface {{ shared.ntp.source_interface }}
{% endif %}
{% if shared.spanning_tree.mode not in ('none', 'pvst') %}
spanning-tree mode {{ shared.spanning_tree.mode }}
{% endif %}
!
{% for vlan in shared.vlans %}
vlan {{ vlan.id }}
   name {{ vlan.name }}
!
{% endfor %}
{% for group in shared.vlan_groups %}
{% if device.name in group.devices %}
{% for vlan in group.vlans %}
vlan {{ vlan.id }}
   name {{ vlan.name }}
!
{% endfor %}
{% endif %}
{% endfor %}
{% for vlan in device.extra_vlans %}
vlan {{ vlan.id }}
   name {{ vlan.name }}
!
{% endfor %}
{% if shared.unused_ports.access_port_range %}
interface {{ shared.unused_ports.access_port_range }}
{% if shared.unused_ports.description %}
   description {{ shared.unused_ports.description }}
{% endif %}
   switchport mode access
   switchport access vlan {{ shared.unused_ports.parking_vlan }}
{% if shared.unused_ports.shutdown %}
   shutdown
{% endif %}
!
{% endif %}
{% if device.loopback0.ip %}
interface Loopback0
   ip address {{ device.loopback0.ip }}/32
!
{% endif %}
{% if device.management.ip %}
interface {{ device.management.interface }}
   ip address {{ device.management.ip }} {{ device.management.mask }}
   no shutdown
!
{% endif %}
{% if device.management.ssh_enabled %}
management ssh
   no shutdown
!
{% endif %}
{% for pc in device.port_channels %}
interface port-channel{{ pc.id }}
{% if pc.description %}
   description {{ pc.description }}
{% endif %}
{% if pc.mode == 'trunk' %}
   switchport mode trunk
   switchport trunk allowed vlan {{ pc.allowed_vlans if pc.allowed_vlans else 'all' }}
{% else %}
   switchport mode access
   switchport access vlan {{ pc.access_vlan }}
{% endif %}
   no shutdown
!
{% for m in pc.members %}
interface {{ m.interface }}
   channel-group {{ pc.id }} mode {{ m.lacp_mode }}
!
{% endfor %}
{% endfor %}
{% if device.routing.protocol == 'ospf' %}
router ospf {{ device.routing.ospf.process_id }}
   router-id {{ device.routing.ospf.router_id }}
{% for net in device.routing.ospf.networks %}
   network {{ net.ip }}/{{ net.wildcard }} area {{ net.area }}
{% endfor %}
!
{% elif device.routing.protocol == 'bgp' %}
router bgp {{ device.routing.bgp.local_as }}
   router-id {{ device.routing.bgp.router_id }}
{% for nbr in device.routing.bgp.neighbors %}
   neighbor {{ nbr.ip }} remote-as {{ nbr.remote_as }}
{% endfor %}
!
{% endif %}
{% endif %}
{# end arista_eos #}
"""

JUNIPER_JUNOS_BLOCK = """\
{% if device.vendor == 'juniper_junos' %}
set system host-name {{ device.hostname }}
{% if shared.ip_domain_name %}
set system domain-name {{ shared.ip_domain_name }}
{% endif %}
{% for server in shared.ntp.servers %}
set system ntp server {{ server }}
{% endfor %}
{% if shared.ntp.source_interface %}
{# NTP source: JunOS uses a source address, not interface name.              #}
{# Add manually: set system ntp source-address <mgmt-IP-of-{{ shared.ntp.source_interface }}> #}
{% endif %}
{% if shared.spanning_tree.mode == 'rapid-pvst' %}
set protocols rstp
{% elif shared.spanning_tree.mode == 'mstp' %}
set protocols mstp
{% elif shared.spanning_tree.mode == 'pvst' %}
set protocols vstp
{% endif %}
{% for vlan in shared.vlans %}
set vlans {{ vlan.name }} vlan-id {{ vlan.id }}
{% endfor %}
{% for group in shared.vlan_groups %}
{% if device.name in group.devices %}
{% for vlan in group.vlans %}
set vlans {{ vlan.name }} vlan-id {{ vlan.id }}
{% endfor %}
{% endif %}
{% endfor %}
{% for vlan in device.extra_vlans %}
set vlans {{ vlan.name }} vlan-id {{ vlan.id }}
{% endfor %}
{% if shared.unused_ports.access_port_range %}
{% set parking_name = shared.vlans | selectattr('id', 'equalto', shared.unused_ports.parking_vlan) | map(attribute='name') | first | default('PARKING') %}
{% for iface in shared.unused_ports.access_port_range.split() %}
set interfaces {{ iface }} unit 0 family ethernet-switching interface-mode access
set interfaces {{ iface }} unit 0 family ethernet-switching vlan members {{ parking_name }}
{% if shared.unused_ports.description %}
set interfaces {{ iface }} description "{{ shared.unused_ports.description }}"
{% endif %}
{% if shared.unused_ports.shutdown %}
set interfaces {{ iface }} disable
{% endif %}
{% endfor %}
{% endif %}
{% if device.loopback0.ip %}
set interfaces lo0 unit 0 family inet address {{ device.loopback0.ip }}/32
{% endif %}
{% if device.management.ip %}
set interfaces {{ device.management.interface }} unit 0 family inet address {{ device.management.ip }}/{{ device.management.prefixlen }}
{% endif %}
{% if device.management.ssh_enabled %}
set system services ssh
{% endif %}
{% if device.port_channels %}
set chassis aggregated-devices ethernet device-count {{ device.port_channels | length }}
{% for pc in device.port_channels %}
set interfaces ae{{ pc.id }} description "{{ pc.description }}"
set interfaces ae{{ pc.id }} aggregated-ether-options lacp active
{% if pc.mode == 'trunk' %}
set interfaces ae{{ pc.id }} unit 0 family ethernet-switching interface-mode trunk
set interfaces ae{{ pc.id }} unit 0 family ethernet-switching vlan members {{ pc.allowed_vlans if pc.allowed_vlans else 'all' }}
{% else %}
set interfaces ae{{ pc.id }} unit 0 family ethernet-switching interface-mode access
set interfaces ae{{ pc.id }} unit 0 family ethernet-switching vlan members {{ pc.access_vlan }}
{% endif %}
{% for m in pc.members %}
set interfaces {{ m.interface }} ether-options 802.3ad ae{{ pc.id }}
{% endfor %}
{% endfor %}
{% endif %}
{% if device.routing.protocol == 'ospf' %}
{# OSPF on JunOS is interface-based; add physical interfaces manually.       #}
{% if device.loopback0.ip %}
set protocols ospf area {{ device.routing.ospf.networks[0].area if device.routing.ospf.networks else 0 }} interface lo0.0 passive
{% endif %}
{% for net in device.routing.ospf.networks %}
{# set protocols ospf area {{ net.area }} interface <interface>.0           #}
{% endfor %}
{% elif device.routing.protocol == 'isis' %}
set protocols isis net {{ device.routing.isis.net }}
set protocols isis interface lo0.0 passive
{% elif device.routing.protocol == 'bgp' %}
set routing-options router-id {{ device.routing.bgp.router_id }}
set routing-options autonomous-system {{ device.routing.bgp.local_as }}
{% for nbr in device.routing.bgp.neighbors %}
set protocols bgp group PEERS neighbor {{ nbr.ip }} peer-as {{ nbr.remote_as }}
{% if nbr.description %}
set protocols bgp group PEERS neighbor {{ nbr.ip }} description "{{ nbr.description }}"
{% endif %}
{% endfor %}
{% for net in device.routing.bgp.networks %}
set policy-options policy-statement EXPORT-BGP term {{ loop.index }} from route-filter {{ net }} exact
set policy-options policy-statement EXPORT-BGP term {{ loop.index }} then accept
{% endfor %}
{% endif %}
{% endif %}
{# end juniper_junos #}
"""

VENDOR_BLOCKS = {
    'cisco_ios':     CISCO_IOS_BLOCK,
    'cisco_nxos':    CISCO_NXOS_BLOCK,
    'arista_eos':    ARISTA_EOS_BLOCK,
    'juniper_junos': JUNIPER_JUNOS_BLOCK,
}

# Sentinel returned by _configure_device when the user presses 'q' and chooses
# to save collected configs rather than exit immediately.
_QUIT = object()

# ── Module-level UI helpers ───────────────────────────────────────────────────

def hr(char='─', width=60):
    print(char * width)


def ask(prompt, default=''):
    if default:
        result = input("  {} [{}]: ".format(prompt, default)).strip()
        return result if result else default
    return input("  {}: ".format(prompt)).strip()


def ask_optional(prompt, default=''):
    suffix = " [{}] (Enter to keep): ".format(default) if default else " (Enter to skip): "
    result = input("  {}{}".format(prompt, suffix)).strip()
    return result if result else default


def ask_ip(prompt, default='', required=True):
    while True:
        val = ask(prompt, default) if required else ask_optional(prompt, default)
        if not val and not required:
            return ''
        if re.match(r'^\d{1,3}(\.\d{1,3}){3}$', val):
            return val
        print("    x '{}' is not a valid IPv4 address.".format(val))


def ask_int(prompt, default=None, min_val=None, max_val=None):
    default_s = str(default) if default is not None else ''
    while True:
        raw = ask(prompt, default_s)
        try:
            val = int(raw)
        except ValueError:
            print("    x Please enter a whole number.")
            continue
        if min_val is not None and val < min_val:
            print("    x Value must be >= {}.".format(min_val))
            continue
        if max_val is not None and val > max_val:
            print("    x Value must be <= {}.".format(max_val))
            continue
        return val


def ask_choice(prompt, choices):
    """choices: ordered dict {key: label}. Returns the selected key."""
    keys = list(choices.keys())
    for i, k in enumerate(keys, 1):
        print("  [{}] {}".format(i, choices[k]))
    while True:
        raw = input("  {} (1-{}): ".format(prompt, len(keys))).strip()
        try:
            idx = int(raw) - 1
            if 0 <= idx < len(keys):
                return keys[idx]
        except ValueError:
            pass
        print("    x Enter a number between 1 and {}.".format(len(keys)))


def ip_to_wildcard(mask):
    return '.'.join(str(255 - int(p)) for p in mask.split('.'))


# ── LabWizard class ───────────────────────────────────────────────────────────

class LabWizard:
    """
    Orchestrates the full lab configuration workflow:
      connect -> fetch metadata -> select lab -> discover nodes ->
      per-device wizard -> generate YAML + Jinja2 template -> save.
    """

    def __init__(self, eve_host):
        self.eve_host = eve_host
        self.client = EVENGApiClient(eve_host)
        self.display_names = {}     # template_id -> display name (from API)
        self.lab_path = None
        self.configurable_nodes = []
        self.skipped_nodes = []
        self.yaml_entries = []
        self._yaml_saved_path = None
        self._tmpl_saved_path = None
        self.shared_params = {
            'ip_domain_name':   '',
            'ip_domain_lookup': False,
            'ntp':              {'servers': [], 'source_interface': ''},
            'vlans':            [],         # global: applied to every selected device
            'vlan_groups':      [],         # scoped: [{name, devices, vlans}] per distribution block
            'spanning_tree':    {'mode': 'rapid-pvst'},
            'vtp':              {'mode': 'off', 'domain': ''},
            'vpc_domains':      [],
            'unused_ports': {
                'parking_vlan':      999,
                'access_port_range': '',
                'shutdown':          True,
                'description':       '-- UNUSED --',
            },
        }

    # ── Connection ────────────────────────────────────────────────────────────

    def connect(self, username, password):
        """Authenticate against the EVE-NG REST API."""
        print("\nLogging in to {} ...".format(self.eve_host))
        self.client.login(username, password)
        print("  + Authenticated")

    def disconnect(self):
        self.client.logout()
        print("\n  Wizard complete.\n")

    # ── Metadata + discovery ──────────────────────────────────────────────────

    def fetch_template_metadata(self):
        """Populate self.display_names from GET /api/list/templates/."""
        print("Fetching template metadata ...")
        try:
            self.display_names = self.client.list_templates()
            print("  + {} templates known to this server".format(len(self.display_names)))
        except Exception as e:
            print("  ! Could not fetch templates ({}); vendor inference may be limited.".format(e))
            self.display_names = {}

    def discover_labs(self):
        """Return a list of valid lab path strings found on the server.

        The 'Running' folder is a read-only EVE-NG system view of currently
        active labs; its entries lack .unl suffixes and fail the nodes API,
        so it is skipped.  Only entries whose filename ends with '.unl' are
        included, which excludes any other malformed pseudo-entries.
        """
        # System folders that must not be treated as real lab directories.
        SKIP_FOLDERS = {'Running'}

        root = self.client.list_folders('/')
        labs = []
        for folder in root.get('data', {}).get('folders', []):
            fname = folder.get('name', '')
            if not fname or fname in SKIP_FOLDERS:
                continue
            try:
                sub = self.client.list_folders('/{}'.format(fname))
                for lab in sub.get('data', {}).get('labs', []):
                    lfile = lab.get('file', '')
                    if lfile and lfile.endswith('.unl'):
                        labs.append('{}/{}'.format(fname, lfile))
            except Exception:
                pass
        for lab in root.get('data', {}).get('labs', []):
            lfile = lab.get('file', '')
            if lfile and lfile.endswith('.unl'):
                labs.append(lfile)
        return labs

    def _get_running_lab_paths(self, all_labs):
        """Return the subset of all_labs that are currently active.

        Queries the EVE-NG Running pseudo-folder.  Its entries lack the .unl
        extension, so we match by basename.  Returns [] on any API failure.
        """
        try:
            data = self.client.list_folders('/Running')
            running_names = {
                lab.get('file', '')
                for lab in data.get('data', {}).get('labs', [])
                if lab.get('file', '')
            }
        except Exception:
            return []

        result = []
        for path in all_labs:
            basename = os.path.splitext(os.path.basename(path))[0]
            if basename in running_names:
                result.append(path)
        return result

    def select_lab(self):
        """Discover available labs, auto-select the running one if unambiguous.
        Sets self.lab_path."""
        print("\nDiscovering labs ...")
        all_labs = self.discover_labs()

        if not all_labs:
            self.lab_path = input(
                "  No labs found automatically. Enter path manually: "
            ).strip()
            return

        running = self._get_running_lab_paths(all_labs)

        if len(running) == 1:
            self.lab_path = running[0]
            print("  Auto-detected running lab: {}".format(self.lab_path))
            return

        # Build display list: running labs first, then the rest
        ordered = running + [l for l in all_labs if l not in running]
        print("\n  Available labs (* = currently running):\n")
        for i, lp in enumerate(ordered, 1):
            marker = '*' if lp in running else ' '
            print("  [{}]{} {}".format(i, marker, lp))

        while True:
            raw = input("\nSelect lab number: ").strip()
            try:
                self.lab_path = ordered[int(raw) - 1]
                break
            except (ValueError, IndexError):
                print("  x Invalid selection.")

    def discover_nodes(self):
        """Fetch nodes for self.lab_path and populate self.configurable_nodes
        and self.skipped_nodes."""
        print("\nDiscovering nodes in '{}' ...".format(self.lab_path))
        path = self.lab_path.lstrip('/')
        resp = self.client.session.get(
            '{}/labs/{}/nodes'.format(self.client.base_url, path), timeout=10
        )
        if not resp.ok:
            print("  x API error {}: {}".format(resp.status_code, resp.text[:200]))
            print("  x Could not load nodes for '{}'.".format(self.lab_path))
            print("    Check that the lab path is correct and the lab is running.")
            sys.exit(1)
        raw_nodes = resp.json().get('data', {})

        self.configurable_nodes, self.skipped_nodes = [], []
        for n in raw_nodes.values():
            template = n.get('template', '')
            image    = n.get('image', '')
            vendor, dtype = self.infer_vendor_type(template, image, self.display_names)
            port = EVENGApiClient._extract_telnet_port(n.get('url', ''))
            node = {
                'name':        n['name'],
                'node_id':     n['id'],
                'telnet_port': port,
                'template':    template,
                'image':       image,
                'vendor':      vendor,
                'device_type': dtype,
            }
            # port=None → no telnet URL; port=0 → node exists but lab not started
            if vendor in CONFIGURABLE_VENDORS and port:
                self.configurable_nodes.append(node)
            else:
                self.skipped_nodes.append(node)

        self.configurable_nodes.sort(key=lambda n: n['name'])

        print("\n  Configurable nodes ({}):\n".format(len(self.configurable_nodes)))
        for node in self.configurable_nodes:
            print("    {:<14}  template: {:<12}  vendor: {:<18}  type: {:<12}  port: {}".format(
                node['name'], node['template'], node['vendor'],
                node['device_type'], node['telnet_port']))
        if self.skipped_nodes:
            not_running = [n for n in self.skipped_nodes if n['telnet_port'] == 0]
            other = [n for n in self.skipped_nodes if n['telnet_port'] != 0]
            if not_running:
                print("\n  Nodes not running (port=0) — start the lab to configure them ({}):\n".format(
                    len(not_running)))
                for node in not_running:
                    print("    {:<14}  template: {:<12}  vendor: {:<18}  type: {}".format(
                        node['name'], node['template'], node['vendor'], node['device_type']))
            if other:
                print("\n  Skipped nodes — VNC / unknown vendor / no telnet port ({}):\n".format(
                    len(other)))
                for node in other:
                    print("    {:<14}  template: {:<12}  vendor: {:<18}  type: {}".format(
                        node['name'], node['template'], node['vendor'], node['device_type']))

    # ── Shared parameters wizard ──────────────────────────────────────────────

    def run_shared_wizard(self):
        """Interactive menu for group-wide parameters.
        Populates self.shared_params. Must be called after discover_nodes()."""
        sp = self.shared_params
        nxos_nodes = [n for n in self.configurable_nodes if n['vendor'] == 'cisco_nxos']

        print("\n" + "=" * 60)
        print("  Shared Parameter Collection")
        print("  These settings apply to every device in the group.")
        print("=" * 60)

        while True:
            hr('.')
            state_parts = []
            if sp['ip_domain_name']:
                state_parts.append("domain: {}".format(sp['ip_domain_name']))
            if sp['ntp']['servers']:
                state_parts.append("ntp: {}".format(', '.join(sp['ntp']['servers'])))
            total_vlans = len(sp['vlans']) + sum(len(g['vlans']) for g in sp['vlan_groups'])
            if total_vlans:
                groups_note = " +{} block(s)".format(len(sp['vlan_groups'])) if sp['vlan_groups'] else ""
                state_parts.append("{} vlan(s){}".format(total_vlans, groups_note))
            state_parts.append("stp: {}".format(sp['spanning_tree']['mode']))
            if sp['vpc_domains']:
                state_parts.append("{} vPC pair(s)".format(len(sp['vpc_domains'])))
            print("  " + "  |  ".join(state_parts) if state_parts else "  (nothing configured yet)")
            hr('.')
            print()
            for key, label in SHARED_MENU:
                print("  [{}] {}".format(key, label))
            print()
            choice = input("  Select option: ").strip()

            if choice == '1':
                sp['ip_domain_name'] = ask_optional(
                    "IP domain name", default=sp['ip_domain_name'])

            elif choice == '2':
                sp['ip_domain_lookup'] = not sp['ip_domain_lookup']
                state = "enabled (no ip domain-lookup will NOT be applied)" \
                    if sp['ip_domain_lookup'] else \
                    "disabled (no ip domain-lookup WILL be applied)"
                print("  IP domain lookup is now: {}".format(state))

            elif choice == '3':
                print("\n  NTP servers — blank to finish:")
                while True:
                    srv = ask_optional("  NTP server IP")
                    if not srv:
                        break
                    if srv in sp['ntp']['servers']:
                        print("    ! {} already configured — skipping.".format(srv))
                        continue
                    sp['ntp']['servers'].append(srv)
                    print("    + {}".format(srv))
                src = ask_optional(
                    "Source interface (e.g. Loopback0, blank to skip)",
                    default=sp['ntp']['source_interface'])
                sp['ntp']['source_interface'] = src

            elif choice == '4':
                cisco_vendors = {'cisco_ios', 'cisco_nxos'}
                vlan_vendor = (
                    'cisco_ios'
                    if any(n['vendor'] in cisco_vendors for n in self.configurable_nodes)
                    else None
                )
                print("\n  VLAN scope:")
                print("  [1] Global — apply to every device in this lab")
                print("  [2] Distribution block — apply to a specific subset of devices")
                print("  [3] List current VLANs")
                sub = input("  Select option (1-3): ").strip()

                if sub == '1':
                    print("\n  Add global VLANs — blank VLAN ID to finish:")
                    while True:
                        vid_raw = input("  VLAN ID: ").strip()
                        if not vid_raw:
                            break
                        try:
                            vid = int(vid_raw)
                        except ValueError:
                            print("    x VLAN ID must be an integer — '{}' is not valid.".format(vid_raw))
                            continue
                        ok, reason = LabWizard._validate_vlan_id(vid, vlan_vendor)
                        if not ok:
                            print("    x {}".format(reason))
                            continue
                        if any(v['id'] == vid for v in sp['vlans']):
                            print("    ! VLAN {} already in global list — skipping.".format(vid))
                            continue
                        _in_group = next(
                            (g for g in sp['vlan_groups']
                             if any(v['id'] == vid for v in g['vlans'])),
                            None
                        )
                        if _in_group:
                            print("    ! VLAN {} already in block '{}' — adding globally will cause double declaration on its member devices.".format(
                                vid, _in_group['name']))
                            if input("    Continue anyway? [y/N]: ").strip().lower() not in ('y', 'yes'):
                                continue
                        vname = ask("  VLAN name", default="VLAN{}".format(vid))
                        sp['vlans'].append({'id': vid, 'name': vname})
                        print("    + VLAN {} ({})".format(vid, vname))

                elif sub == '2':
                    print("\n  Select devices for this distribution block:")
                    for i, n in enumerate(self.configurable_nodes, 1):
                        print("    [{}] {}".format(i, n['name']))
                    raw_sel = input("  Enter device numbers (e.g. 1,3,5): ").strip()
                    try:
                        indices = [int(x.strip()) - 1 for x in raw_sel.split(',') if x.strip()]
                        block_devices = [
                            self.configurable_nodes[i]['name']
                            for i in indices if 0 <= i < len(self.configurable_nodes)
                        ]
                    except (ValueError, IndexError):
                        block_devices = []
                    if not block_devices:
                        print("  x No valid devices selected — skipping.")
                    else:
                        block_name = ask(
                            "  Block name",
                            default="Block{}".format(len(sp['vlan_groups']) + 1))
                        # Use vendor of first selected device for VLAN validation
                        # Apply strictest rules: if any block device is Cisco, use Cisco rules
                        block_cisco = any(
                            n['vendor'] in {'cisco_ios', 'cisco_nxos'}
                            for n in self.configurable_nodes if n['name'] in block_devices
                        )
                        block_vlan_vendor = 'cisco_ios' if block_cisco else None
                        print("\n  Add VLANs for '{}' — blank VLAN ID to finish:".format(block_name))
                        block_vlans = []
                        while True:
                            vid_raw = input("  VLAN ID: ").strip()
                            if not vid_raw:
                                break
                            try:
                                vid = int(vid_raw)
                            except ValueError:
                                print("    x VLAN ID must be an integer — '{}' is not valid.".format(vid_raw))
                                continue
                            ok, reason = LabWizard._validate_vlan_id(vid, block_vlan_vendor)
                            if not ok:
                                print("    x {}".format(reason))
                                continue
                            if any(v['id'] == vid for v in block_vlans):
                                print("    ! VLAN {} already in this block — skipping.".format(vid))
                                continue
                            if any(v['id'] == vid for v in sp['vlans']):
                                print("    ! VLAN {} is already in the global list — skipping.".format(vid))
                                continue
                            # Warn if any existing block shares a device with this block and already has this VLAN
                            _overlap_block = next(
                                (g for g in sp['vlan_groups']
                                 if set(block_devices) & set(g['devices'])
                                 and any(v['id'] == vid for v in g['vlans'])),
                                None
                            )
                            if _overlap_block:
                                print("    ! VLAN {} already in block '{}' which shares device(s) with this block — skipping.".format(
                                    vid, _overlap_block['name']))
                                continue
                            vname = ask("  VLAN name", default="VLAN{}".format(vid))
                            block_vlans.append({'id': vid, 'name': vname})
                            print("    + VLAN {} ({})".format(vid, vname))
                        if block_vlans:
                            sp['vlan_groups'].append({
                                'name':    block_name,
                                'devices': block_devices,
                                'vlans':   block_vlans,
                            })
                            print("  + Block '{}': {} VLAN(s) for {} device(s): {}".format(
                                block_name, len(block_vlans), len(block_devices),
                                ', '.join(block_devices)))
                        else:
                            print("  ! No VLANs entered — block not saved.")

                elif sub == '3':
                    print("\n  Global VLANs:")
                    if sp['vlans']:
                        for v in sp['vlans']:
                            print("    VLAN {} ({})".format(v['id'], v['name']))
                    else:
                        print("    (none)")
                    if sp['vlan_groups']:
                        for g in sp['vlan_groups']:
                            print("\n  Block '{}' — devices: {}".format(
                                g['name'], ', '.join(g['devices'])))
                            for v in g['vlans']:
                                print("    VLAN {} ({})".format(v['id'], v['name']))
                    else:
                        print("  (no distribution blocks)")
                else:
                    print("  x Invalid option.")

            elif choice == '5':
                print("\n  Spanning-tree mode:")
                sp['spanning_tree']['mode'] = ask_choice("STP mode", STP_MODES)

            elif choice == '6':
                print("\n  VTP mode:")
                sp['vtp']['mode'] = ask_choice("VTP mode", VTP_MODES)
                if sp['vtp']['mode'] not in ('off',):
                    sp['vtp']['domain'] = ask_optional(
                        "VTP domain name", default=sp['vtp']['domain'])

            elif choice == '7':
                if not nxos_nodes:
                    print("  ! No NX-OS nodes discovered — vPC not applicable.")
                    continue
                print("\n  NX-OS nodes available for vPC pairing:")
                for i, n in enumerate(nxos_nodes, 1):
                    print("    [{}] {}".format(i, n['name']))
                while True:
                    try:
                        a = int(input("  Select first device (number): ").strip()) - 1
                        b = int(input("  Select second device (number): ").strip()) - 1
                        if a == b:
                            print("    x Must select two different devices.")
                            continue
                        dev_a = nxos_nodes[a]['name']
                        dev_b = nxos_nodes[b]['name']
                        break
                    except (ValueError, IndexError):
                        print("    x Invalid selection.")
                domain_id = ask_int("vPC domain ID", default=1, min_val=1, max_val=1000)
                pl_pc = ask_int("Peer-link Port-Channel number", default=1, min_val=1)
                peer_gw = input("  Enable peer-gateway? [Y/n]: ").strip().lower()
                peer_gw = peer_gw not in ('n', 'no')
                auto_rec = input("  Enable auto-recovery? [Y/n]: ").strip().lower()
                auto_rec = auto_rec not in ('n', 'no')
                arp_sync = input("  Enable IP ARP synchronize? [Y/n]: ").strip().lower()
                arp_sync = arp_sync not in ('n', 'no')
                sp['vpc_domains'].append({
                    'domain_id':            domain_id,
                    'devices':              [dev_a, dev_b],
                    'peer_link_port_channel': pl_pc,
                    'peer_gateway':         peer_gw,
                    'auto_recovery':        auto_rec,
                    'arp_synchronize':      arp_sync,
                })
                print("  + vPC domain {} — pair: {} ↔ {}".format(domain_id, dev_a, dev_b))
                while input("  Add another vPC domain? [y/N]: ").strip().lower() in ('y', 'yes'):
                    print("\n  NX-OS nodes:")
                    for i, n in enumerate(nxos_nodes, 1):
                        print("    [{}] {}".format(i, n['name']))
                    try:
                        a = int(input("  Select first device: ").strip()) - 1
                        b = int(input("  Select second device: ").strip()) - 1
                        dev_a = nxos_nodes[a]['name']
                        dev_b = nxos_nodes[b]['name']
                        domain_id = ask_int("vPC domain ID", default=2, min_val=1, max_val=1000)
                        pl_pc = ask_int("Peer-link Port-Channel number", default=1, min_val=1)
                        peer_gw  = input("  peer-gateway? [Y/n]: ").strip().lower() not in ('n', 'no')
                        auto_rec = input("  auto-recovery? [Y/n]: ").strip().lower() not in ('n', 'no')
                        arp_sync = input("  arp synchronize? [Y/n]: ").strip().lower() not in ('n', 'no')
                        sp['vpc_domains'].append({
                            'domain_id':            domain_id,
                            'devices':              [dev_a, dev_b],
                            'peer_link_port_channel': pl_pc,
                            'peer_gateway':         peer_gw,
                            'auto_recovery':        auto_rec,
                            'arp_synchronize':      arp_sync,
                        })
                        print("  + vPC domain {} — pair: {} ↔ {}".format(domain_id, dev_a, dev_b))
                    except (ValueError, IndexError):
                        print("    x Invalid selection — skipping.")

            elif choice == '8':
                up = sp['unused_ports']
                up['parking_vlan'] = ask_int(
                    "Parking VLAN ID", default=up['parking_vlan'],
                    min_val=1, max_val=4094)
                up['access_port_range'] = ask_optional(
                    "Access port range (blank = skip feature)",
                    default=up['access_port_range'])
                if up['access_port_range']:
                    shut = input("  Shutdown unused ports? [Y/n]: ").strip().lower()
                    up['shutdown'] = shut not in ('n', 'no')
                    up['description'] = ask_optional(
                        "Port description", default=up['description'])

            elif choice == '9':
                print("\n  Shared configuration:\n")
                print(yaml.dump({'shared': sp}, default_flow_style=False, indent=2))
                input("  (press Enter to continue)")

            elif choice == '0':
                return

            else:
                print("  x Invalid choice.")

    # ── Device wizard ─────────────────────────────────────────────────────────

    def run_device_wizard(self):
        """Interactive wizard loop over all configurable nodes.
        Populates self.yaml_entries."""
        if not self.configurable_nodes:
            print("\n  No configurable nodes found. Exiting.")
            self.disconnect()
            sys.exit(0)

        print("\n" + "=" * 60)
        print("  Device Parameter Collection")
        print("  Use the numbered menu to build each device's configuration.")
        print("  Select [8] to move to the next device when done with it.")
        print("=" * 60)

        # ── Node selection ────────────────────────────────────────────────────
        print("\n  Which nodes do you want to configure?")
        for i, node in enumerate(self.configurable_nodes, 1):
            print("    [{}] {}".format(i, node['name']))
        print()
        while True:
            raw = input(
                "  Enter numbers (e.g. 1,3) or 'all' [all]: "
            ).strip().lower() or 'all'
            if raw == 'all':
                selected = list(self.configurable_nodes)
                break
            try:
                indices = [int(x.strip()) - 1 for x in raw.split(',') if x.strip()]
                selected = [self.configurable_nodes[i] for i in indices
                            if 0 <= i < len(self.configurable_nodes)]
                if selected:
                    break
            except (ValueError, IndexError):
                pass
            print("  x Invalid selection — enter numbers from the list above, or 'all'.")

        print("\n  Configuring: {}".format(', '.join(n['name'] for n in selected)))
        input("\nPress Enter to begin ...")

        self.yaml_entries = []
        total = len(selected)
        for i, node in enumerate(selected, 1):
            print("\n\n  [ Device {}/{} ]".format(i, total))
            cfg = self._configure_device(node)
            if cfg is _QUIT:
                print("\n  Stopping at {} — proceeding with configurations collected so far.".format(
                    node['name']))
                break
            if cfg is not None:
                self.yaml_entries.append(self.build_yaml_entry(node, cfg))

        if not self.yaml_entries:
            print("\n  No devices configured. Exiting.")
            self.disconnect()
            sys.exit(0)

    def _show_device_header(self, node, cfg):
        hr()
        print("  Device : {:<14}  vendor: {:<18}  type: {:<12}  port: {}".format(
            node['name'], node['vendor'], node['device_type'],
            node['telnet_port'] if node['telnet_port'] else '?'))
        print("  Image  : {}".format(node['image']))
        hr('.')
        sp = self.shared_params
        group_vlan_count = sum(
            len(g['vlans']) for g in sp['vlan_groups'] if node['name'] in g['devices']
        )
        total_vlans = len(sp['vlans']) + group_vlan_count
        if total_vlans == 0:
            vlan_display = '—'
        elif group_vlan_count:
            vlan_display = "{} ({} global + {} block)".format(
                total_vlans, len(sp['vlans']), group_vlan_count)
        else:
            vlan_display = str(len(sp['vlans']))
        shared_summary = "domain: {}  vlans: {}  stp: {}".format(
            sp['ip_domain_name'] or '—',
            vlan_display,
            sp['spanning_tree']['mode'],
        )
        print("  Shared : {}".format(shared_summary))
        hr('.')
        if cfg:
            print("  Hostname    : {}".format(cfg.get('hostname') or '—'))
            lo = cfg.get('loopback0', {})
            lo_ip = lo.get('ip', '')
            lo_str = '{} {}'.format(lo_ip, lo.get('mask', '')).strip() if lo_ip else '—'
            print("  Loopback0   : {}".format(lo_str))
            print("  Routing     : {}".format(cfg.get('routing', {}).get('protocol') or '—'))
            extra_vlans = cfg.get('extra_vlans', [])
            if extra_vlans:
                print("  Extra VLANs : {}".format(', '.join(str(v['id']) for v in extra_vlans)))
            pcs = cfg.get('port_channels', [])
            if pcs:
                print("  Port-Ch     : {}".format(', '.join('Po{}'.format(p['id']) for p in pcs)))
        hr('.')

    def _configure_device(self, node):
        """Interactive menu loop for a single node.
        Returns a config dict or None if the user skips the device."""
        in_vpc_domain = any(
            node['name'] in d['devices']
            for d in self.shared_params['vpc_domains']
        )
        cfg = {
            'hostname':      node['name'],
            'loopback0':     {'ip': '', 'mask': '255.255.255.255'},
            'routing':       {'protocol': 'none'},
            'extra_vlans':   [],
            'port_channels': [],
            'vpc': {
                'role_priority':         10,
                'keepalive_source':      '',
                'keepalive_destination': '',
                'peer_link_interfaces':  [],
            },
            'management': {
                'ip':              '',
                'mask':            '255.255.255.255',
                'prefixlen':       32,
                'interface':       '',
                'ssh_enabled':     True,
                'ssh_key_label':   'ZTP-BOOTSTRAP',
                'vty_transport':   'ssh',
                'aaa_local_login': True,
            },
        }
        is_nxos = node['vendor'] == 'cisco_nxos'
        while True:
            self._show_device_header(node, cfg)
            print()
            for key, label in DEVICE_MENU:
                if key == '6' and not is_nxos:
                    continue
                print("  [{}] {}".format(key, label))
            print()
            choice = input("  Select option: ").strip().lower()

            if choice == '1':
                cfg['hostname'] = ask("Hostname", default=cfg['hostname'])

            elif choice == '2':
                ip = ask_ip("Loopback0 IP",
                            default=cfg['loopback0'].get('ip', ''), required=False)
                if ip:
                    mask = ask("Subnet mask",
                               default=cfg['loopback0'].get('mask', '255.255.255.255'))
                    cfg['loopback0'] = {'ip': ip, 'mask': mask}

            elif choice == '3':
                print("\n  Select routing protocol:")
                proto = ask_choice("Protocol", ROUTING_PROTOCOL_LABELS)
                if proto == 'none':
                    cfg['routing'] = {'protocol': 'none'}
                else:
                    lo_ip = cfg['loopback0'].get('ip', '')
                    params = self._collect_routing_params(proto, lo_ip)
                    cfg['routing'] = {'protocol': proto, proto: params}

            elif choice == '4':
                print("\n  Add device-specific VLANs — blank ID to finish:")
                while True:
                    vid_raw = input("  VLAN ID: ").strip()
                    if not vid_raw:
                        break
                    try:
                        vid = int(vid_raw)
                    except ValueError:
                        print("    x VLAN ID must be an integer — '{}' is not valid.".format(vid_raw))
                        continue
                    ok, reason = LabWizard._validate_vlan_id(vid, node['vendor'])
                    if not ok:
                        print("    x {}".format(reason))
                        continue
                    shared_ids = {v['id'] for v in self.shared_params['vlans']}
                    if any(v['id'] == vid for v in cfg['extra_vlans']):
                        print("    ! VLAN {} already in device list — skipping.".format(vid))
                        continue
                    if vid in shared_ids:
                        print("    ! VLAN {} is already in the shared VLAN list — skipping.".format(vid))
                        continue
                    vname = ask("  VLAN name", default="VLAN{}".format(vid))
                    cfg['extra_vlans'].append({'id': vid, 'name': vname})
                    print("    + VLAN {} ({})".format(vid, vname))

            elif choice == '5':
                print("\n  Add port-channels — blank Port-Channel ID to finish:")
                while True:
                    pc_id_raw = input("  Port-Channel ID (blank to finish): ").strip()
                    if not pc_id_raw:
                        break
                    try:
                        pc_id = int(pc_id_raw)
                    except ValueError:
                        print("    x Port-Channel ID must be a number.")
                        continue
                    if any(p['id'] == pc_id for p in cfg['port_channels']):
                        print("    ! Port-Channel {} already configured — skipping.".format(pc_id))
                        continue
                    pc = {
                        'id':           pc_id,
                        'description':  ask_optional("  Description"),
                        'mode':         ask_choice("  L2 mode", PC_MODES),
                        'allowed_vlans': '',
                        'access_vlan':   1,
                        'vpc_id':        None,
                        'members':       [],
                    }
                    if pc['mode'] == 'trunk':
                        pc['allowed_vlans'] = ask_optional(
                            "  Allowed VLANs (e.g. 10,20,100-200)", default='all')
                    else:
                        pc['access_vlan'] = ask_int(
                            "  Access VLAN", default=1, min_val=1, max_val=4094)
                    if node['vendor'] == 'cisco_nxos' and in_vpc_domain:
                        vpc_raw = input("  vPC downstream ID (blank for none): ").strip()
                        pc['vpc_id'] = int(vpc_raw) if vpc_raw.isdigit() else None
                    print("    Add member interfaces — blank to finish:")
                    while True:
                        iface = ask_optional("    Interface (e.g. Ethernet1/1)")
                        if not iface:
                            break
                        existing = {m['interface'] for m in pc['members']}
                        if iface in existing:
                            print("    ! {} is already a member — skipping.".format(iface))
                            continue
                        lacp = ask_choice("    LACP mode", LACP_MODES)
                        pc['members'].append({'interface': iface, 'lacp_mode': lacp})
                    cfg['port_channels'].append(pc)
                    print("    + Port-Channel {} ({} member(s))".format(pc_id, len(pc['members'])))

            elif choice == '6':
                if not in_vpc_domain:
                    print("  ! This device is not in any vPC domain configured in shared params.")
                    print("    Add a vPC domain pair in the shared wizard first.")
                    continue
                cfg['vpc']['role_priority'] = ask_int(
                    "Role priority (lower = primary)", default=cfg['vpc']['role_priority'],
                    min_val=1, max_val=65535)
                cfg['vpc']['keepalive_source'] = ask_ip(
                    "Keepalive source IP (this switch mgmt)", required=False)
                cfg['vpc']['keepalive_destination'] = ask_ip(
                    "Keepalive destination IP (peer switch mgmt)", required=False)
                print("  Peer-link physical interfaces — blank to finish:")
                cfg['vpc']['peer_link_interfaces'] = []
                while True:
                    iface = ask_optional("  Interface (e.g. Ethernet1/49)")
                    if not iface:
                        break
                    if iface in cfg['vpc']['peer_link_interfaces']:
                        print("    ! {} already added — skipping.".format(iface))
                        continue
                    cfg['vpc']['peer_link_interfaces'].append(iface)

            elif choice == 'm':
                cfg['management']['interface'] = ask(
                    "Management interface (e.g. GigabitEthernet0/0, "
                    "ge-0/0/0, Management1)",
                    default=cfg['management'].get('interface', ''))
                ip = ask_ip("Management IP",
                            default=cfg['management'].get('ip', ''), required=False)
                if ip:
                    mask = ask("Subnet mask",
                               default=cfg['management'].get('mask', '255.255.255.255'))
                    cfg['management']['ip'] = ip
                    cfg['management']['mask'] = mask
                    # Junos's 'family inet address' directive requires
                    # CIDR prefix-length notation only (no dotted-mask
                    # form exists in that syntax) — computed once here so
                    # JUNIPER_JUNOS_BLOCK doesn't need a Jinja2 filter.
                    try:
                        prefixlen = ipaddress.IPv4Network(
                            '0.0.0.0/{}'.format(mask), strict=False).prefixlen
                    except ValueError:
                        prefixlen = 32
                    cfg['management']['prefixlen'] = prefixlen
                ssh_raw = input("  Enable SSH hardening on this device? [Y/n]: ").strip().lower()
                cfg['management']['ssh_enabled'] = ssh_raw not in ('n', 'no')

            elif choice == '7':
                print("\n  Current device configuration:\n")
                print(yaml.dump({'device': cfg}, default_flow_style=False, indent=2))
                input("  (press Enter to continue)")

            elif choice == '8':
                return cfg

            elif choice == '9':
                print("\n  Skipping {}.".format(node['name']))
                return None

            elif choice == 'q':
                ans = input("\n  Save configurations collected so far? [y/N]: ").strip().lower()
                if ans in ('y', 'yes'):
                    return _QUIT
                print("  Quitting wizard.")
                self.disconnect()
                sys.exit(0)

            else:
                print("  x Invalid choice.")

    def _collect_routing_params(self, proto, lo_ip=''):
        """Dispatch to the appropriate protocol collector and return params dict."""
        if proto == 'ospf':
            return self._collect_ospf(router_id_hint=lo_ip)
        elif proto == 'ospfv3':
            return self._collect_ospfv3(router_id_hint=lo_ip)
        elif proto == 'isis':
            return self._collect_isis()
        elif proto == 'eigrp':
            return self._collect_eigrp()
        elif proto == 'bgp':
            return self._collect_bgp()
        return {}

    # ── Output generation ─────────────────────────────────────────────────────

    def generate_yaml_doc(self):
        """Return the YAML string for all configured devices."""
        doc = {
            'lab':     {'path': self.lab_path, 'eve_host': self.eve_host},
            'shared':  self.shared_params,
            'devices': self.yaml_entries,
        }
        return yaml.dump(doc, default_flow_style=False, allow_unicode=True, sort_keys=False)

    def generate_template(self):
        """Return a Jinja2 template skeleton string covering all vendors in use."""
        vendors = {e.get('vendor') for e in self.yaml_entries} & set(VENDOR_BLOCKS)
        unknown = (
            {e.get('vendor') for e in self.yaml_entries}
            - set(VENDOR_BLOCKS)
            - {'unknown', 'linux', 'pc', 'container', None}
        )
        lines = [
            "{# ============================================================ #}",
            "{# Auto-generated Jinja2 template — review and adjust before    #}",
            "{# use.  Render with:                                           #}",
            "{#   template.render(device=<device_dict>, shared=<shared_dict>) #}",
            "{# ============================================================ #}",
            "",
        ]
        for vendor in sorted(vendors):
            lines.append("{# ── " + vendor + " ── #}")
            lines.append(VENDOR_BLOCKS[vendor])
        for v in sorted(unknown):
            lines.append("{# " + v + ": no built-in template block — add manually #}")
        return '\n'.join(lines)

    def review_and_save_yaml(self):
        """Print, seek approval, and optionally save the generated YAML."""
        yaml_str = self.generate_yaml_doc()
        hr('=')
        print("  Generated YAML configuration\n")
        print(yaml_str)
        hr('=')
        if input("Save this YAML? [Y/n]: ").strip().lower() in ('', 'y', 'yes'):
            default_dir = os.path.dirname(os.path.abspath(__file__))
            out_dir = input(
                "  Output directory [{}]: ".format(default_dir)
            ).strip() or default_dir
            self._yaml_saved_path = os.path.join(out_dir, 'lab_config.yaml')
            with open(self._yaml_saved_path, 'w') as f:
                f.write(yaml_str)
            print("  + Saved: {}".format(self._yaml_saved_path))
        else:
            print("  YAML not saved.")

    def review_and_save_template(self):
        """Print, seek approval, and optionally save the Jinja2 template."""
        tmpl_str = self.generate_template()
        hr('=')
        print("  Proposed Jinja2 template skeleton\n")
        print(tmpl_str)
        hr('=')
        if input("Save this template? [Y/n]: ").strip().lower() in ('', 'y', 'yes'):
            default_dir = os.path.dirname(os.path.abspath(__file__))
            out_dir = input(
                "  Output directory [{}]: ".format(default_dir)
            ).strip() or default_dir
            self._tmpl_saved_path = os.path.join(out_dir, 'lab_template.j2')
            with open(self._tmpl_saved_path, 'w') as f:
                f.write(tmpl_str)
            print("  + Saved: {}".format(self._tmpl_saved_path))
        else:
            print("  Template not saved.")

    def prompt_deploy(self):
        """Ask whether to proceed with automated device configuration."""
        hr('=')
        if input(
            "Proceed with automated device configuration now? [y/N]: "
        ).strip().lower() in ('y', 'yes'):
            if self._yaml_saved_path and self._tmpl_saved_path:
                print(
                    "\n  Next step — run main.py and point it at:\n"
                    "    YAML     : {}\n"
                    "    Template : {}".format(
                        self._yaml_saved_path, self._tmpl_saved_path)
                )
            else:
                print("\n  Save the YAML and template first, then run main.py.")

    # ── Static helpers ────────────────────────────────────────────────────────

    @staticmethod
    def _validate_vlan_id(vid, vendor=None):
        """Return (valid: bool, reason: str) for a VLAN ID.

        Enforces platform-specific reserved ranges:
        - Cisco IOS / NX-OS: 1 (default), 1002-1005 (legacy) are forbidden;
          valid user range is 2-1001 and 1006-4094.
        - Arista EOS / Juniper JunOS / unknown: 1-4094 (all valid).
        """
        if vid < 1 or vid > 4094:
            return False, "VLAN ID must be in 1-4094 (got {}).".format(vid)
        if vendor in ('cisco_ios', 'cisco_nxos'):
            if vid == 1:
                return False, "VLAN 1 is the default VLAN and cannot be reconfigured."
            if 1002 <= vid <= 1005:
                return False, "VLANs 1002-1005 are reserved for FDDI/Token Ring (legacy)."
        return True, ""

    @staticmethod
    def infer_vendor_type(template, image, display_names):
        """Return (vendor, device_type) using template -> image -> display-name priority.

        The EVE-NG API exposes no explicit 'vendor' field; inference relies solely
        on the 'template' ID and the OS 'image' filename.
        """
        vendor, dtype = None, None

        key = template.lower().strip()
        if key in TEMPLATE_VENDOR_MAP:
            vendor, dtype = TEMPLATE_VENDOR_MAP[key]

        for pattern, v_hint, t_hint in IMAGE_REFINEMENT:
            if re.search(pattern, image):
                if vendor is None and v_hint:
                    vendor = v_hint
                if dtype is None and t_hint:
                    dtype = t_hint
                if vendor and dtype:
                    break

        if vendor is None and template in display_names:
            display = display_names[template]
            for keyword, v in DISPLAY_NAME_KEYWORDS:
                if keyword.lower() in display.lower():
                    vendor = v
                    break

        return vendor or 'unknown', dtype or 'unknown'

    @staticmethod
    def build_yaml_entry(node, cfg):
        """Merge node metadata and wizard config into a single YAML-ready dict."""
        entry = {
            'name':        node['name'],
            'vendor':      node['vendor'],
            'device_type': node['device_type'],
            'tcpport':     None,   # resolved from EVE-NG API at runtime
        }
        entry.update(cfg)   # cfg: hostname, loopback0, routing, extra_vlans, port_channels, vpc
        return entry

    # ── Routing protocol collectors (static) ──────────────────────────────────

    @staticmethod
    def _collect_ospf(router_id_hint=''):
        print("\n  --- OSPF Parameters ---")
        pid = ask_int("Process ID", default=1, min_val=1, max_val=65535)
        rid = ask_ip("Router ID", default=router_id_hint)
        networks = []
        print("\n  Networks to advertise — leave Network IP blank to finish:")
        while True:
            net_ip = ask_optional("  Network IP")
            if not net_ip:
                break
            net_mask = ask_ip("  Subnet mask", default="255.255.255.0")
            wildcard = ip_to_wildcard(net_mask)
            area = ask_int("  Area", default=0, min_val=0)
            networks.append({'ip': net_ip, 'wildcard': wildcard, 'area': area})
            print("    + network {} {} area {}".format(net_ip, wildcard, area))
        return {'process_id': pid, 'router_id': rid, 'networks': networks}

    @staticmethod
    def _collect_ospfv3(router_id_hint=''):
        print("\n  --- OSPFv3 Parameters ---")
        pid = ask_int("Process ID", default=1, min_val=1, max_val=65535)
        rid = ask_ip("Router ID", default=router_id_hint)
        return {'process_id': pid, 'router_id': rid}

    @staticmethod
    def _collect_isis():
        print("\n  --- IS-IS Parameters ---")
        net = ask("NET address (e.g. 49.0001.0000.0000.0001.00)")
        is_type = ask_choice("IS type", {
            'level-1':      'Level-1 only',
            'level-2-only': 'Level-2 only',
            'level-1-2':    'Level-1-2 (both)',
        })
        metric = ask_choice("Metric style", {
            'wide':       'Wide (extended metrics)',
            'narrow':     'Narrow (legacy)',
            'transition': 'Transition (accept both)',
        })
        return {'net': net, 'is_type': is_type, 'metric_style': metric}

    @staticmethod
    def _collect_eigrp():
        print("\n  --- EIGRP Parameters ---")
        asn = ask_int("AS number", min_val=1, max_val=65535)
        networks = []
        print("\n  Networks to advertise — leave blank to finish:")
        while True:
            net_ip = ask_optional("  Network IP")
            if not net_ip:
                break
            wildcard = ask("  Wildcard mask", default="0.0.0.0")
            networks.append({'ip': net_ip, 'wildcard': wildcard})
            print("    + network {} {}".format(net_ip, wildcard))
        return {'as_number': asn, 'networks': networks}

    @staticmethod
    def _collect_bgp():
        print("\n  --- BGP Parameters ---")
        local_as = ask_int("Local AS number", min_val=1, max_val=4294967295)
        router_id = ask_ip("Router ID")
        neighbors = []
        print("\n  BGP neighbors — leave Neighbor IP blank to finish:")
        while True:
            nbr_ip = ask_optional("  Neighbor IP")
            if not nbr_ip:
                break
            nbr_as = ask_int("  Remote AS", min_val=1, max_val=4294967295)
            desc = ask_optional("  Description")
            neighbors.append({'ip': nbr_ip, 'remote_as': nbr_as, 'description': desc})
            print("    + neighbor {} remote-as {}".format(nbr_ip, nbr_as))
        networks = []
        print("\n  Networks to advertise into BGP — leave blank to finish:")
        while True:
            pfx = ask_optional("  Network")
            if not pfx:
                break
            networks.append(pfx)
            print("    + {}".format(pfx))
        return {
            'local_as':  local_as,
            'router_id': router_id,
            'neighbors': neighbors,
            'networks':  networks,
        }
