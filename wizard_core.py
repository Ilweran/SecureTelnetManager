#!/usr/bin/env python3
"""
wizard_core.py — LabWizard class and all supporting helpers.

Imported by lab_wizard.py (main entry point).
"""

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

DEVICE_MENU = [
    ('1', 'Set / change hostname'),
    ('2', 'Set IP domain name'),
    ('3', 'Set Loopback0 IP address'),
    ('4', 'Configure routing protocol'),
    ('5', 'Add VLANs'),
    ('6', 'Review current configuration'),
    ('7', 'Done — move to next device'),
    ('8', 'Skip this device (no config generated)'),
    ('q', 'Quit wizard entirely'),
]

# ── Jinja2 template skeleton strings ─────────────────────────────────────────
#
# Jinja2 comment syntax: {# this is a comment #}
# Block tags: {% ... %}    Expressions: {{ ... }}    Comments: {# ... #}

CISCO_IOS_BLOCK = """\
{% if device.vendor == 'cisco_ios' %}
hostname {{ device.hostname }}
{% if device.ip_domain_name %}
ip domain-name {{ device.ip_domain_name }}
{% endif %}
!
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
{% for vlan in device.vlans %}
vlan {{ vlan.id }}
 name {{ vlan.name }}
!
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

ARISTA_EOS_BLOCK = """\
{% if device.vendor == 'arista_eos' %}
hostname {{ device.hostname }}
{% if device.ip_domain_name %}
dns domain {{ device.ip_domain_name }}
{% endif %}
!
{% for vlan in device.vlans %}
vlan {{ vlan.id }}
   name {{ vlan.name }}
!
{% endfor %}
{% if device.loopback0.ip %}
interface Loopback0
   ip address {{ device.loopback0.ip }}/32
!
{% endif %}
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
{% if device.ip_domain_name %}
set system domain-name {{ device.ip_domain_name }}
{% endif %}
{% if device.loopback0.ip %}
set interfaces lo0 unit 0 family inet address {{ device.loopback0.ip }}/32
{% endif %}
{% if device.routing.protocol == 'ospf' %}
{% for net in device.routing.ospf.networks %}
set protocols ospf area {{ net.area }} interface <your-interface>
{% endfor %}
{% elif device.routing.protocol == 'isis' %}
set protocols isis net {{ device.routing.isis.net }}
set protocols isis interface lo0.0 passive
{% elif device.routing.protocol == 'bgp' %}
{% for nbr in device.routing.bgp.neighbors %}
set protocols bgp group PEERS neighbor {{ nbr.ip }} peer-as {{ nbr.remote_as }}
{% endfor %}
{% endif %}
{% endif %}
{# end juniper_junos #}
"""

VENDOR_BLOCKS = {
    'cisco_ios':     CISCO_IOS_BLOCK,
    'cisco_nxos':    CISCO_IOS_BLOCK,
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

    def select_lab(self):
        """Discover available labs and prompt the user to choose one.
        Sets self.lab_path."""
        print("\nDiscovering labs ...")
        labs = self.discover_labs()
        if not labs:
            self.lab_path = input(
                "  No labs found automatically. Enter path manually: "
            ).strip()
        elif len(labs) == 1:
            self.lab_path = labs[0]
            print("  Using lab: {}".format(self.lab_path))
        else:
            print("\nAvailable labs:")
            for i, lp in enumerate(labs, 1):
                print("  [{}] {}".format(i, lp))
            while True:
                raw = input("Select lab number: ").strip()
                try:
                    self.lab_path = labs[int(raw) - 1]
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
            if vendor in CONFIGURABLE_VENDORS and port is not None:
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
            print("\n  Skipped nodes — VNC / unknown / no telnet port ({}):\n".format(
                len(self.skipped_nodes)))
            for node in self.skipped_nodes:
                print("    {:<14}  template: {:<12}  vendor: {:<18}  type: {}".format(
                    node['name'], node['template'], node['vendor'], node['device_type']))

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
        print("  Select [7] to move to the next device when done with it.")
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
        if cfg:
            print("  Hostname    : {}".format(cfg.get('hostname') or '—'))
            print("  Domain name : {}".format(cfg.get('ip_domain_name') or '—'))
            lo = cfg.get('loopback0', {})
            lo_ip = lo.get('ip', '')
            lo_str = '{} {}'.format(lo_ip, lo.get('mask', '')).strip() if lo_ip else '—'
            print("  Loopback0   : {}".format(lo_str))
            print("  Routing     : {}".format(cfg.get('routing', {}).get('protocol') or '—'))
            vlans = cfg.get('vlans', [])
            if vlans:
                print("  VLANs       : {}".format(', '.join(str(v['id']) for v in vlans)))
        hr('.')

    def _configure_device(self, node):
        """Interactive menu loop for a single node.
        Returns a config dict or None if the user skips the device."""
        cfg = {
            'hostname':       node['name'],
            'ip_domain_name': '',
            'loopback0':      {'ip': '', 'mask': '255.255.255.255'},
            'routing':        {'protocol': 'none'},
            'vlans':          [],
        }
        while True:
            self._show_device_header(node, cfg)
            print()
            for key, label in DEVICE_MENU:
                print("  [{}] {}".format(key, label))
            print()
            choice = input("  Select option: ").strip().lower()

            if choice == '1':
                cfg['hostname'] = ask("Hostname", default=cfg['hostname'])

            elif choice == '2':
                cfg['ip_domain_name'] = ask_optional(
                    "IP domain name", default=cfg.get('ip_domain_name', ''))

            elif choice == '3':
                ip = ask_ip("Loopback0 IP",
                            default=cfg['loopback0'].get('ip', ''), required=False)
                if ip:
                    mask = ask("Subnet mask",
                               default=cfg['loopback0'].get('mask', '255.255.255.255'))
                    cfg['loopback0'] = {'ip': ip, 'mask': mask}

            elif choice == '4':
                print("\n  Select routing protocol:")
                proto = ask_choice("Protocol", ROUTING_PROTOCOL_LABELS)
                if proto == 'none':
                    cfg['routing'] = {'protocol': 'none'}
                else:
                    lo_ip = cfg['loopback0'].get('ip', '')
                    params = self._collect_routing_params(proto, lo_ip)
                    cfg['routing'] = {'protocol': proto, proto: params}

            elif choice == '5':
                print("\n  Add VLANs — leave ID blank to finish:")
                while True:
                    vid_raw = input("  VLAN ID: ").strip()
                    if not vid_raw:
                        break
                    try:
                        vid = int(vid_raw)
                    except ValueError:
                        print("    x VLAN ID must be a number.")
                        continue
                    vname = ask("  VLAN name", default="VLAN{}".format(vid))
                    cfg['vlans'].append({'id': vid, 'name': vname})
                    print("    + VLAN {} ({})".format(vid, vname))

            elif choice == '6':
                print("\n  Current configuration:\n")
                print(yaml.dump({'device': cfg}, default_flow_style=False, indent=2))
                input("  (press Enter to continue)")

            elif choice == '7':
                return cfg

            elif choice == '8':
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
            "{# use.  Render with: template.render(device=<device_dict>)     #}",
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
            'tcpport':     None,   # resolved from EVE-NG API at runtime by main.py
        }
        entry.update(cfg)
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
