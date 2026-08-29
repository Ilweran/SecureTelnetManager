#!/usr/bin/env python3
"""
topology_core.py — Definitions for EVE-NG lab topology discovery.

Imported by topology_discovery.py (entry point).
"""

import os
import re
import io
import sys
import base64
import logging
from datetime import datetime

try:
    import networkx as nx
except ImportError:
    print("ERROR: networkx is required.  Run: pip3 install networkx")
    sys.exit(1)

try:
    import matplotlib
    matplotlib.use('Agg')       # headless — works without a display
    import matplotlib.pyplot as plt
    import matplotlib.patches as mpatches
    import matplotlib.image as mpimg
    from matplotlib.offsetbox import OffsetImage, AnnotationBbox
except ImportError:
    print("ERROR: matplotlib is required.  Run: pip3 install matplotlib")
    sys.exit(1)

from eve_ng_api import EVENGApiClient
from SecureTelnetManager import SecureTelnetManager
from network_devices import DeviceFactory
from wizard_core import LabWizard, CONFIGURABLE_VENDORS

logger = logging.getLogger(__name__)

# ── Constants ─────────────────────────────────────────────────────────────────

# Vendor string (from wizard inference) → DeviceFactory keyword
VENDOR_NORMALIZE = {
    'cisco_ios':     'cisco',
    'cisco_nxos':    'cisco',
    'juniper_junos': 'juniper',
    'arista_eos':    'arista',
}

# Command to disable paging before issuing LLDP command
PAGER_OFF = {
    'cisco_ios':     'terminal length 0',
    'cisco_nxos':    'terminal length 0',
    'arista_eos':    'terminal length 0',
    'juniper_junos': 'set cli pager off',
}

# LLDP query command per vendor
LLDP_COMMAND = {
    'cisco_ios':     'show lldp neighbors detail',
    'cisco_nxos':    'show lldp neighbors detail',
    'arista_eos':    'show lldp neighbors detail',
    'juniper_junos': 'show lldp neighbors',
}

# Layer name-pattern rules — checked in order; first match wins
LAYER_PATTERNS = [
    ('core',         re.compile(r'(?i)(^cr\d|[-_]cr\d|core|backbone|^sp\d|[-_]sp\d|spine)')),
    ('distribution', re.compile(r'(?i)(^ds\d|[-_]ds\d|dist|distribution|^agg\d|[-_]agg|aggregat)')),
    ('access',       re.compile(r'(?i)(^as\d|[-_]as\d|acc|access|leaf|edge|sw\d+$)')),
]

LAYER_COLOURS = {
    'core':         '#e74c3c',
    'distribution': '#f39c12',
    'access':       '#2ecc71',
    'unknown':      '#95a7aa',
}

# Vertical positions in the diagram (top = high value)
LAYER_Y = {
    'core':         3.0,
    'distribution': 2.0,
    'access':       1.0,
    'unknown':      0.0,
}

LAYER_LABELS = {
    'core':         'Core / Spine',
    'distribution': 'Distribution / Aggregation',
    'access':       'Access / Leaf',
    'unknown':      'Unknown',
}

# Fallback icon filename keyed by (vendor, device_type), used only when
# EVE-NG's own 'icon' field is missing or names a file we don't have locally.
# Verified against a real assets/eve_icons/ mirror (fetch_icons.py) pulled
# from a live EVE-NG server — these are actual filenames from that server's
# icon set, preferring vendor-specific icons over generic ones where available.
ICON_FALLBACK_MAP = {
    ('cisco_ios',     'router'):    'Router.png',
    ('cisco_ios',     'l2_switch'): 'Switch.png',
    ('cisco_ios',     'l3_switch'): 'Switch L3.png',
    ('cisco_ios',     'switch'):    'Switch.png',
    ('cisco_nxos',    'switch'):    'Nexus7K.png',
    ('cisco_asa',     'firewall'):  'ASA.png',
    ('juniper_junos', 'router'):    'JuniperMX.png',
    ('juniper_junos', 'switch'):    'JunipervQFXre.png',
    ('juniper_junos', 'firewall'):  'JuniperSRX.png',
    ('arista_eos',    'switch'):    'AristaSW.png',
    ('paloalto',      'firewall'):  'PaloAlto.png',
    ('fortinet',      'firewall'):  'Forti_FGT.png',
    ('linux',         'server'):    'Server_Linux.png',
    ('linux',         'container'): 'Linux.png',   # no dedicated Docker PNG on this server
    ('linux',         'pc'):        'Desktop_linux.png',
    ('windows',       'server'):    'Winserver.png',
}

# Last-resort fallback icon, tried when nothing else resolves. This EVE-NG
# server's icon set has no plain "Generic.png" — Router.png is the closest
# neutral "network device" icon and is present on every EVE-NG install.
GENERIC_ICON_FILENAME = 'Router.png'


def resolve_icon_path(node_attrs, icons_dir):
    """Resolve the local PNG icon file for one node.

    Priority:
      1. EVE-NG's own 'icon' field, if icons_dir/<icon> exists.
      2. ICON_FALLBACK_MAP[(vendor, device_type)], if that file exists.
      3. GENERIC_ICON_FILENAME, if it exists.
      4. None — caller falls back to the legacy colored-dot rendering for
         this node only.

    node_attrs: dict-like with optional 'icon', 'vendor', 'device_type' keys.
    icons_dir:  local directory path (may not exist at all — handled).
    """
    if not icons_dir or not os.path.isdir(icons_dir):
        return None

    icon_name = (node_attrs.get('icon') or '').strip()
    if icon_name:
        candidate = os.path.join(icons_dir, icon_name)
        if os.path.isfile(candidate):
            return candidate

    key = (node_attrs.get('vendor', 'unknown'), node_attrs.get('device_type', 'unknown'))
    fallback_name = ICON_FALLBACK_MAP.get(key)
    if fallback_name:
        candidate = os.path.join(icons_dir, fallback_name)
        if os.path.isfile(candidate):
            return candidate

    generic = os.path.join(icons_dir, GENERIC_ICON_FILENAME)
    return generic if os.path.isfile(generic) else None


_NESTED_SVG_IMAGE_RE = re.compile(
    r'((?:xlink:)?href)="data:image/svg\+xml;base64,([^"]+)"')


def _svg_bytes_to_png_bytes(svg_bytes, target_px=160):
    """Rasterize raw SVG bytes to PNG bytes via svglib+reportlab."""
    from svglib.svglib import svg2rlg
    from reportlab.graphics import renderPM

    drawing = svg2rlg(io.BytesIO(svg_bytes))
    if not drawing.width or not drawing.height:
        raise ValueError("SVG has no intrinsic size")

    scale = target_px / max(drawing.width, drawing.height)
    drawing.width  *= scale
    drawing.height *= scale
    drawing.scale(scale, scale)

    buf = io.BytesIO()
    renderPM.drawToFile(drawing, buf, fmt='PNG')
    return buf.getvalue()


def _inline_nested_svg_data_uris(svg_text):
    """Replace any <image href="data:image/svg+xml;base64,..."> with an
    equivalent rasterized PNG data URI.

    svglib can rasterize an <image> that embeds a raster format (PNG/JPEG)
    but not one that embeds another *SVG document* — a real pattern in
    EVE-NG's icon set (e.g. the Tux penguin badge on Server-2D-Linux-S.svg
    is a nested SVG, not a raster image), which otherwise silently
    disappears from the rendered icon while the rest of the artwork (plain
    vector paths) still draws fine.
    """
    def _replace(match):
        attr, b64_data = match.group(1), match.group(2)
        try:
            nested_svg_bytes = base64.b64decode(b64_data)
            png_bytes = _svg_bytes_to_png_bytes(nested_svg_bytes)
        except Exception:
            return match.group(0)  # leave this <image> untouched on failure
        png_b64 = base64.b64encode(png_bytes).decode('ascii')
        return '{}="data:image/png;base64,{}"'.format(attr, png_b64)

    return _NESTED_SVG_IMAGE_RE.sub(_replace, svg_text)


def rasterize_svg(path, target_px=160):
    """Rasterize an SVG icon file to an RGBA numpy array via svglib+reportlab.

    EVE-NG's newer "2D" icon set (and several default per-node 'icon' values,
    e.g. Arista/Linux templates) are SVG, which matplotlib's imread cannot
    read directly. Raises ImportError if svglib/reportlab aren't installed
    (caller should catch this and fall back gracefully), or any other
    exception on a malformed SVG.
    """
    with open(path, 'rb') as f:
        raw = f.read()
    text = _inline_nested_svg_data_uris(raw.decode('utf-8', errors='ignore'))
    png_bytes = _svg_bytes_to_png_bytes(text.encode('utf-8'), target_px=target_px)
    return mpimg.imread(io.BytesIO(png_bytes), format='png')

# ── Lab discovery ────────────────────────────────────────────────────────────

SKIP_FOLDERS = {'Running'}   # EVE-NG pseudo-folder; entries lack .unl suffix


def discover_labs(client):
    """Return a sorted list of lab path strings available on the server.

    Walks the folder tree via the EVE-NG API, skipping the 'Running' system
    folder and any entries that don't end with '.unl'.
    """
    root = client.list_folders('/')
    labs = []

    for folder in root.get('data', {}).get('folders', []):
        fname = folder.get('name', '')
        if not fname or fname in SKIP_FOLDERS:
            continue
        try:
            sub = client.list_folders('/{}'.format(fname))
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

    return sorted(labs)


def select_lab(client):
    """Discover available labs and present a numbered menu.

    Returns the chosen lab path string.
    If only one lab exists it is selected automatically.
    If none are found, prompts for manual entry.
    """
    print("Discovering labs ...")
    labs = discover_labs(client)

    if not labs:
        print("  No labs found automatically.")
        while True:
            path = input("  Enter lab path manually (e.g. admin/mylab.unl): ").strip()
            if path:
                return path
            print("  Lab path cannot be empty.")

    if len(labs) == 1:
        print("  Using lab: {}".format(labs[0]))
        return labs[0]

    print("\n  Available labs:")
    for i, lp in enumerate(labs, 1):
        print("  [{}] {}".format(i, lp))

    while True:
        raw = input("\n  Select lab number: ").strip()
        try:
            idx = int(raw) - 1
            if 0 <= idx < len(labs):
                return labs[idx]
        except ValueError:
            pass
        print("  Invalid selection — enter a number between 1 and {}.".format(len(labs)))


# ── Node discovery ────────────────────────────────────────────────────────────

def fetch_nodes(client, lab_path, display_names):
    """Query /labs/{path}/nodes and return full node metadata.

    Returns:
        all_nodes   — list of dicts: {name, node_id, vendor, device_type,
                                       telnet_port, template, image, interfaces,
                                       icon}
        id_to_name  — {str(node_id): node_name}
    """
    path = lab_path.lstrip('/')
    resp = client.session.get(
        '{}/labs/{}/nodes'.format(client.base_url, path), timeout=10
    )
    if not resp.ok:
        logger.error("Nodes API {}: {}".format(resp.status_code, resp.text[:200]))
        sys.exit(1)

    raw        = resp.json().get('data', {})
    all_nodes  = []
    id_to_name = {}

    for raw_node in raw.values():
        nid      = str(raw_node.get('id', ''))
        name     = raw_node.get('name', '')
        template = raw_node.get('template', '')
        image    = raw_node.get('image', '')
        icon     = raw_node.get('icon', '')
        url      = raw_node.get('url', '')
        port     = EVENGApiClient._extract_telnet_port(url)

        # ethernet is a list of {id, name, network_id} — network_id > 0 means
        # the interface is patched into a virtual bridge (shared with another node).
        eth_raw    = raw_node.get('ethernet', [])
        interfaces = []
        if isinstance(eth_raw, list):
            for iface in eth_raw:
                if isinstance(iface, dict):
                    net_id = iface.get('network_id', 0)
                    interfaces.append({
                        'id':         iface.get('id', 0),
                        'name':       iface.get('name', ''),
                        'network_id': net_id,
                    })
        elif isinstance(eth_raw, dict):
            for iface in eth_raw.values():
                if isinstance(iface, dict):
                    net_id = iface.get('network_id', 0)
                    interfaces.append({
                        'id':         iface.get('id', 0),
                        'name':       iface.get('name', ''),
                        'network_id': net_id,
                    })

        vendor, dtype = LabWizard.infer_vendor_type(template, image, display_names)

        if name:
            id_to_name[nid] = name

        all_nodes.append({
            'name':        name,
            'node_id':     nid,
            'vendor':      vendor,
            'device_type': dtype,
            'telnet_port': port,
            'template':    template,
            'image':       image,
            'interfaces':  interfaces,
            'icon':        icon,
        })

    all_nodes.sort(key=lambda n: n['name'])
    return all_nodes, id_to_name


def build_api_topology(all_nodes):
    """Derive point-to-point links from shared EVE-NG virtual bridge IDs.

    Each node has a list of interfaces with a network_id field.  When exactly
    two interfaces (on different nodes) share the same network_id (> 0) they
    are connected via a p2p virtual bridge.

    Returns a list of dicts: [{src_name, src_if, dst_name, dst_if}, ...]
    """
    # network_id → [(node_name, interface_name), ...]
    net_map = {}
    for node in all_nodes:
        for iface in node.get('interfaces', []):
            net_id = iface.get('network_id', 0)
            if net_id <= 0:
                continue
            net_map.setdefault(net_id, []).append(
                (node['name'], iface.get('name', ''))
            )

    links = []
    for net_id, endpoints in net_map.items():
        if len(endpoints) == 2:
            (src_name, src_if), (dst_name, dst_if) = endpoints
            links.append({
                'src_name': src_name,
                'src_if':   src_if,
                'dst_name': dst_name,
                'dst_if':   dst_if,
            })
        elif len(endpoints) > 2:
            # Multi-access segment — log it; still emit all pairs
            logger.info(
                'API topology: network_id {} is a multi-access segment '
                'with {} endpoints — treating as bus'.format(net_id, len(endpoints))
            )
            for i, (sn, si) in enumerate(endpoints):
                for dn, di in endpoints[i + 1:]:
                    links.append({'src_name': sn, 'src_if': si,
                                  'dst_name': dn, 'dst_if': di})

    logger.info('API topology: {} link(s) derived from interface network_ids'.format(
        len(links)))
    return links


def fetch_interface_topology(client, lab_path, all_nodes):
    """Query per-node interface endpoints to learn actual network_id assignments.

    The main /nodes endpoint returns only an integer for 'ethernet' (the count),
    not per-interface network_id data.  This function calls:
        GET /api/labs/{path}/nodes/{id}/interfaces
    for every node, extracts the ethernet interface-to-network_id mapping, and
    overwrites each node's 'interfaces' list with real data before calling
    build_api_topology() to produce the final link list.

    Returns a list of dicts: [{src_name, src_if, dst_name, dst_if}, ...]
    """
    lab = lab_path.lstrip('/')
    for node in all_nodes:
        nid = node.get('node_id', '')
        if not nid:
            continue
        try:
            resp = client.session.get(
                '{}/labs/{}/nodes/{}/interfaces'.format(client.base_url, lab, nid),
                timeout=10,
            )
            if not resp.ok:
                logger.warning('Interface query HTTP {} for node {}'.format(
                    resp.status_code, node['name']))
                continue
            eth = resp.json().get('data', {}).get('ethernet', {})
            ifaces = []
            items = eth.values() if isinstance(eth, dict) else (eth if isinstance(eth, list) else [])
            for iface_data in items:
                if not isinstance(iface_data, dict):
                    continue
                net_id = iface_data.get('network_id', 0)
                try:
                    net_id = int(net_id)
                except (TypeError, ValueError):
                    net_id = 0
                alias = (iface_data.get('alias') or
                         iface_data.get('name') or
                         iface_data.get('shortname') or '')
                ifaces.append({'name': alias, 'network_id': net_id})
            node['interfaces'] = ifaces
            logger.debug('Node {} interfaces: {}'.format(node['name'], ifaces))
        except Exception as exc:
            logger.warning('Interface query failed for {}: {}'.format(node['name'], exc))

    return build_api_topology(all_nodes)

# ── LLDP collection ───────────────────────────────────────────────────────────

def collect_lldp_for_node(session, node, device_creds):
    """Open a Telnet tunnel to one device, authenticate, and fetch LLDP output.

    Returns the raw text string, or '' if the device is unreachable or LLDP
    is not enabled.
    """
    name   = node['name']
    port   = node.get('telnet_port')
    vendor = node.get('vendor', 'unknown')

    if not port:
        logger.warning("[{}] No live Telnet port — LLDP skipped".format(name))
        return ''

    logger.info("[{}] Connecting on port {} ...".format(name, port))
    try:
        telnet_conn = session.get_telnet_connection(port)
        vendor_key  = VENDOR_NORMALIZE.get(vendor, 'cisco')

        device_obj = DeviceFactory.detect_and_create(
            telnet_conn, node, manual_vendor=vendor_key
        )
        device_obj.authenticate(device_creds)

        pager_cmd = PAGER_OFF.get(vendor, 'terminal length 0')
        device_obj.send_command(pager_cmd, wait_time=0.5)

        lldp_cmd = LLDP_COMMAND.get(vendor, 'show lldp neighbors detail')
        # Longer wait — full detail output can be several KB
        raw = device_obj.send_command(lldp_cmd, wait_time=3.0)

        if ('not enabled' in raw.lower() or
                'lldp is not running' in raw.lower() or
                '% lldp' in raw.lower()):
            logger.warning(
                "[{}] LLDP is not enabled — enable it with 'lldp run'".format(name)
            )
            return ''

        logger.info("[{}] LLDP: {} chars received".format(name, len(raw)))
        logger.debug("[{}] LLDP sample: {}".format(name, raw[:400]))
        return raw

    except Exception as e:
        logger.error("[{}] LLDP collection failed: {}".format(name, e))
        return ''

# ── LLDP parsers ─────────────────────────────────────────────────────────────

def _parse_lldp_cisco(text):
    """Parse 'show lldp neighbors detail' for Cisco IOS and Arista EOS.

    Each neighbour block starts immediately after a 'Device ID:' token.
    Returns list of (local_interface, remote_hostname, remote_interface).
    """
    neighbors = []
    # Split at every "Device ID:" marker; element [0] is the preamble.
    blocks = text.split('Device ID:')
    for block in blocks[1:]:
        lines = block.splitlines()
        if not lines:
            continue
        # First non-empty word on the first line is the remote device name.
        tokens = lines[0].strip().split()
        remote_name = tokens[0] if tokens else ''
        local_if    = ''
        remote_if   = ''
        for line in lines[1:]:
            if not local_if:
                m = re.search(r'Interface:\s*(\S+?)(?:,|\s|$)', line)
                if m:
                    local_if = m.group(1).rstrip(',')
            if not remote_if:
                # "Port ID (outgoing port): Gi0/1"  or plain "Port ID: Et1"
                m = re.search(r'Port ID(?:\s*\(outgoing port\))?:\s*(\S+)', line)
                if m:
                    remote_if = m.group(1).rstrip(',')
        if remote_name and local_if:
            neighbors.append((local_if, remote_name, remote_if))
    return neighbors


def _parse_lldp_arista(text):
    """Parse 'show lldp neighbors detail' for Arista EOS.

    Arista groups entries per local interface:
        Interface EthernetN detected M LLDP neighbors:
          Neighbor <chassis/port>, TTL ...
            System Name: "HOSTNAME"
            Port ID (interface name): "EthernetN"

    Returns list of (local_interface, remote_hostname, remote_interface).
    """
    neighbors   = []
    local_if    = ''
    remote_name = ''
    remote_if   = ''

    def _flush():
        if local_if and remote_name:
            neighbors.append((local_if, remote_name, remote_if))

    for line in text.splitlines():
        # New local-interface block
        m = re.match(r'^Interface\s+(\S+)\s+detected\s+\d+\s+LLDP', line)
        if m:
            _flush()
            local_if    = m.group(1)
            remote_name = ''
            remote_if   = ''
            continue

        # "Neighbor …" line — start of a new neighbour within the same local IF
        if re.match(r'^\s+Neighbor\s+', line):
            _flush()
            remote_name = ''
            remote_if   = ''
            continue

        # System Name — strip surrounding quotes
        if not remote_name:
            m = re.search(r'System Name\s*:\s*["\']?([^"\']+)["\']?', line)
            if m:
                remote_name = m.group(1).strip()
                continue

        # Port ID — strip surrounding quotes
        if not remote_if:
            m = re.search(r'Port ID\s*(?:\([^)]+\))?\s*:\s*["\']?([^\s"\']+)["\']?', line)
            if m:
                remote_if = m.group(1).strip()
                continue

    _flush()
    return neighbors


def _parse_lldp_juniper(text):
    """Parse 'show lldp neighbors' tabular output for Juniper JunOS.

    Expected columns (whitespace-separated after the header line):
        Local Interface  Parent Interface  Chassis Id  Port info  System Name

    Returns list of (local_interface, remote_hostname, remote_interface).
    """
    neighbors   = []
    header_seen = False
    for line in text.splitlines():
        stripped = line.strip()
        if re.match(r'(?i)local\s+interface', stripped):
            header_seen = True
            continue
        if not header_seen or not stripped:
            continue
        if re.match(r'^[-\s]+$', stripped):
            continue
        parts = stripped.split()
        # Full row: local_if  parent  chassis_id  port_info  system_name
        if len(parts) >= 5:
            neighbors.append((parts[0], parts[4], parts[3]))
        elif len(parts) == 4:
            # Parent '-' omitted in some JunOS versions
            neighbors.append((parts[0], parts[3], parts[2]))
    return neighbors


def parse_lldp(vendor, raw_text):
    """Dispatch raw LLDP text to the right vendor parser.

    Returns list of (local_interface, remote_hostname, remote_interface).
    """
    if not raw_text.strip():
        return []
    if vendor == 'juniper_junos':
        return _parse_lldp_juniper(raw_text)
    if vendor == 'arista_eos':
        return _parse_lldp_arista(raw_text)
    return _parse_lldp_cisco(raw_text)   # Cisco IOS / NX-OS

# Hostnames that indicate the remote device has no configured hostname yet.
# LLDP edges pointing to these are skipped so API-topology edges prevail.
_GENERIC_HOSTNAMES = frozenset({
    'localhost', 'switch', 'router', 'firewall',
    'host', 'arista', 'veos',
})

# ── Graph construction ────────────────────────────────────────────────────────

def build_graph(all_nodes, api_links, lldp_results):
    """Build a networkx MultiGraph from both topology data sources.

    A MultiGraph (not a plain Graph) is required because two nodes can be
    connected by more than one physical link (e.g. a port-channel's member
    links) — each becomes its own edge instead of collapsing into one.

    LLDP data (Source B) is added first as the more accurate source.
    API links (Source A) fill in any node pair with no LLDP edge at all.

    Every edge carries explicit src_name/src_if/dst_name/dst_if attributes
    (in addition to the display 'label') so rendering can anchor each
    interface's label to its own endpoint rather than guessing from the
    node order networkx happens to store internally.

    lldp_results: {node_name: [(local_if, remote_hostname, remote_if), ...]}
    api_links:    [{src_name, src_if, dst_name, dst_if}, ...]
    """
    G = nx.MultiGraph()

    for node in all_nodes:
        G.add_node(
            node['name'],
            vendor=node['vendor'],
            device_type=node['device_type'],
            telnet_port=node.get('telnet_port'),
            icon=node.get('icon', ''),
            layer='unknown',
        )

    def _has_reciprocal_report(remote_name, src_name):
        """True if remote_name's own LLDP report also lists src_name.

        Used instead of matching interface-name strings across the two
        sides: the same physical port is routinely reported in different
        textual forms depending on who's describing it (e.g. Arista's
        'show lldp neighbors' lists the LOCAL port abbreviated, 'Et3', but
        the REMOTE port in its full canonical form, 'Ethernet3' — so a
        naive (node, interface)-keyed dedup silently fails to recognise
        the two sides' reports of one physical link as the same link).
        """
        return any(neighbor == src_name for _, neighbor, _ in lldp_results.get(remote_name, []))

    # Source B — LLDP (primary). Every physical link between two queried
    # devices is normally reported twice, once from each end. Rather than
    # matching those two reports by interface name (unreliable — see
    # above), only the report from the lexicographically-smaller node name
    # is trusted whenever the other side actually reported the reciprocal
    # link too; if it didn't (an asymmetric/one-sided LLDP capture), the
    # single report we do have is kept rather than dropped. This dedupes
    # reciprocal reports of the *same* link while still preserving genuine
    # *parallel* links (distinct local ports to the same neighbor never
    # collide with this rule, since it only ever compares node names).
    for src_name, neighbors in lldp_results.items():
        for local_if, remote_name, remote_if in neighbors:
            if remote_name.lower() in _GENERIC_HOSTNAMES:
                logger.debug(
                    "LLDP: skipping generic hostname '{}' seen from {}".format(
                        remote_name, src_name)
                )
                continue
            if remote_name < src_name and _has_reciprocal_report(remote_name, src_name):
                continue
            if remote_name not in G:
                G.add_node(remote_name, vendor='unknown', device_type='unknown',
                           telnet_port=None, icon='', layer='unknown')
            G.add_edge(src_name, remote_name,
                       label='{} ↔ {}'.format(local_if, remote_if),
                       source='lldp',
                       src_name=src_name, src_if=local_if,
                       dst_name=remote_name, dst_if=remote_if)

    # Source A — EVE-NG API links (fill gaps only — skip any node pair that
    # already has at least one LLDP edge, trusting LLDP fully for that pair).
    for link in api_links:
        src = link.get('src_name', '')
        dst = link.get('dst_name', '')
        if not src or not dst or src == dst:
            continue
        for node_name in (src, dst):
            if node_name not in G:
                G.add_node(node_name, vendor='unknown', device_type='unknown',
                           telnet_port=None, icon='', layer='unknown')
        if G.has_edge(src, dst):
            continue
        src_if = link.get('src_if', '')
        dst_if = link.get('dst_if', '')
        label  = '{} ↔ {}'.format(src_if, dst_if) if (src_if or dst_if) else ''
        G.add_edge(src, dst, label=label, source='api',
                   src_name=src, src_if=src_if, dst_name=dst, dst_if=dst_if)

    lldp_edges = sum(1 for _, _, d in G.edges(data=True) if d.get('source') == 'lldp')
    api_edges  = sum(1 for _, _, d in G.edges(data=True) if d.get('source') == 'api')
    logger.info("Graph: {} nodes, {} edges ({} LLDP, {} API)".format(
        G.number_of_nodes(), G.number_of_edges(), lldp_edges, api_edges))
    return G

# ── Layer classification ──────────────────────────────────────────────────────

def classify_layers(G):
    """Assign a 'layer' attribute to every node in G (modifies G in-place).

    Priority:
      1. Name-pattern regex (LAYER_PATTERNS, checked in order).
      2. Degree heuristic — only when no node matched any pattern and
         the graph has at least one edge.
      3. Fallback — all nodes become 'access' if isolated and unnamed.

    Returns the set of layer names actually assigned.
    """
    # Pass 1 — name patterns
    for node in G.nodes:
        for layer, pattern in LAYER_PATTERNS:
            if pattern.search(node):
                G.nodes[node]['layer'] = layer
                break

    named = sum(1 for n in G.nodes if G.nodes[n]['layer'] != 'unknown')

    # Pass 2 — degree heuristic
    if named == 0 and G.number_of_edges() > 0:
        degrees    = dict(G.degree())
        max_degree = max(degrees.values()) if degrees else 0
        for node in G.nodes:
            d = degrees[node]
            if max_degree >= 4 and d >= max(3, int(max_degree * 0.75)):
                G.nodes[node]['layer'] = 'core'
            elif d >= 2:
                G.nodes[node]['layer'] = 'distribution'
            else:
                G.nodes[node]['layer'] = 'access'
    elif named == 0:
        for node in G.nodes:
            G.nodes[node]['layer'] = 'access'

    return {G.nodes[n]['layer'] for n in G.nodes}

# ── Hierarchical layout ───────────────────────────────────────────────────────

def compute_layout(G):
    """Return {node_name: (x, y)} with nodes arranged in horizontal rows by layer.

    Core/Spine sits at the top; Access/Leaf at the bottom.
    Nodes within the same layer are spread evenly across x in (0, 1).
    """
    layer_groups = {}
    for node in G.nodes:
        layer = G.nodes[node].get('layer', 'unknown')
        layer_groups.setdefault(layer, []).append(node)
    for group in layer_groups.values():
        group.sort()

    pos = {}
    for layer, nodes in layer_groups.items():
        y = LAYER_Y.get(layer, 0.0)
        n = len(nodes)
        for i, node in enumerate(nodes):
            pos[node] = ((i + 1) / (n + 1), y)
    return pos

# ── Diagram rendering ─────────────────────────────────────────────────────────

def _perp_offset(p0, p1, offset):
    """Shift both p0 and p1 by `offset` along the unit normal to the p0->p1
    line, returning the two shifted points. offset=0 returns p0, p1
    unchanged. Used to fan out parallel edges as separate straight lines
    (rather than curves) that stay parallel to the true node-to-node line."""
    dx = p1[0] - p0[0]
    dy = p1[1] - p0[1]
    length = (dx ** 2 + dy ** 2) ** 0.5
    if length == 0 or offset == 0:
        return p0, p1
    nx_, ny_ = -dy / length, dx / length   # unit normal
    return ((p0[0] + nx_ * offset, p0[1] + ny_ * offset),
            (p1[0] + nx_ * offset, p1[1] + ny_ * offset))


def render_diagram(G, pos, lab_path, output_path, layers_used, icons_dir=None):
    """Render the topology graph to a JPEG file at output_path.

    When icons_dir is given, each node is drawn with its resolved EVE-NG
    device icon (see resolve_icon_path) on a colored layer halo. Any node
    whose icon can't be resolved (including every node when icons_dir is
    None/missing) falls back to the legacy plain colored-dot rendering.
    """
    n_nodes = max(G.number_of_nodes(), 1)
    fig_w   = max(14, n_nodes * 1.8)
    fig, ax = plt.subplots(figsize=(fig_w, 8))
    ax.set_axis_off()

    # Axis limits — extra margin on the right for layer labels
    all_y = [LAYER_Y[l] for l in layers_used if l in LAYER_Y]
    y_min = (min(all_y) if all_y else 0.0) - 0.6
    y_max = (max(all_y) if all_y else 1.0) + 0.6
    ax.set_xlim(-0.05, 1.30)
    ax.set_ylim(y_min, y_max)

    # Faint horizontal bands and right-margin labels per layer
    for layer in sorted(layers_used):
        if layer not in LAYER_Y:
            continue
        y = LAYER_Y[layer]
        ax.axhspan(y - 0.45, y + 0.45,
                   color=LAYER_COLOURS.get(layer, '#cccccc'),
                   alpha=0.06, zorder=0)
        ax.text(1.22, y,
                LAYER_LABELS.get(layer, layer),
                ha='center', va='center',
                fontsize=8, color=LAYER_COLOURS.get(layer, '#555555'),
                style='italic', rotation=90)

    # Edges — plain straight lines. Parallel links between the same two
    # nodes (e.g. a port-channel's member links) are fanned out as separate
    # straight lines offset perpendicular to the true node-to-node line,
    # rather than overlapping into one — a single link between a pair gets
    # offset=0, i.e. exactly the direct line.
    OFFSET_SPACING = 0.05
    edges_data  = list(G.edges(keys=True, data=True))
    pair_edges  = {}
    for u, v, key, data in edges_data:
        pair_edges.setdefault(frozenset((u, v)), []).append((u, v, key))
    edge_offset = {}
    for items in pair_edges.values():
        n = len(items)
        for i, (u, v, key) in enumerate(items):
            edge_offset[(u, v, key)] = (i - (n - 1) / 2.0) * OFFSET_SPACING

    label_bbox = dict(boxstyle='round,pad=0.12', fc='white', ec='none', alpha=0.75)

    for u, v, key, data in edges_data:
        # Explicit src_name/dst_name (set by build_graph) rather than the
        # raw u/v networkx happens to store — guarantees each interface
        # label anchors to its own real endpoint regardless of internal
        # edge-tuple ordering.
        src_name = data.get('src_name', u)
        dst_name = data.get('dst_name', v)
        if src_name not in pos or dst_name not in pos:
            continue
        offset  = edge_offset.get((u, v, key), 0.0)
        p0, p1  = _perp_offset(pos[src_name], pos[dst_name], offset)

        ax.plot([p0[0], p1[0]], [p0[1], p1[1]],
               color='#666666', linewidth=1.8, alpha=0.65, zorder=1)

        # Interface labels — LLDP edges only for readability — each placed
        # near its OWN endpoint along the same (possibly offset) straight
        # line, so which interface belongs to which device is never
        # ambiguous regardless of the edge's angle on screen.
        if data.get('source') == 'lldp':
            src_if = data.get('src_if', '')
            dst_if = data.get('dst_if', '')
            if src_if:
                lx = p0[0] + (p1[0] - p0[0]) * 0.20
                ly = p0[1] + (p1[1] - p0[1]) * 0.20
                ax.text(lx, ly, src_if, fontsize=6, color='#333333',
                       ha='center', va='center', zorder=4, bbox=label_bbox)
            if dst_if:
                lx = p0[0] + (p1[0] - p0[0]) * 0.80
                ly = p0[1] + (p1[1] - p0[1]) * 0.80
                ax.text(lx, ly, dst_if, fontsize=6, color='#333333',
                       ha='center', va='center', zorder=4, bbox=label_bbox)

    # Nodes — per-node icon (with colored layer halo) or fallback colored dot
    icon_cache = {}   # local path -> imread array, avoids re-reading same file

    def _load_icon(path):
        if path not in icon_cache:
            try:
                if path.lower().endswith('.svg'):
                    icon_cache[path] = rasterize_svg(path)
                else:
                    icon_cache[path] = mpimg.imread(path)
            except ImportError:
                logger.warning(
                    "SVG icon '{}' needs svglib+reportlab to render — run "
                    "`pip3 install svglib reportlab`.  Falling back to "
                    "colored dot for affected node(s).".format(path))
                icon_cache[path] = None
            except Exception:
                logger.warning(
                    "Could not read icon file '{}' — falling back to "
                    "colored dot for affected node(s)".format(path))
                icon_cache[path] = None
        return icon_cache[path]

    # Target on-page icon size, in OffsetImage 'zoom' units — independent of
    # each icon file's native pixel resolution (PNGs here are ~32-65px,
    # rasterized SVGs are 160px; using a flat zoom for both would render them
    # at wildly different sizes). Shrinks as node count grows, mirroring the
    # fig_w sizing intent.
    target_icon_px = 40 * max(0.5, min(1.0, 12.0 / n_nodes))
    halo_radius    = 900   # matplotlib scatter s= units, ~ same footprint as old dot

    dot_nodes = []   # nodes rendered with the legacy colored dot (no usable icon)
    for n in G.nodes:
        attrs  = G.nodes[n]
        layer  = attrs.get('layer', 'unknown')
        colour = LAYER_COLOURS.get(layer, LAYER_COLOURS['unknown'])
        x, y   = pos[n]

        icon_path = resolve_icon_path(attrs, icons_dir) if icons_dir else None
        icon_img  = _load_icon(icon_path) if icon_path else None

        if icon_img is not None:
            # Colored halo behind the icon — keeps the layer color cue.
            ax.scatter([x], [y], s=halo_radius, color=colour, alpha=0.35,
                      zorder=2, linewidths=0)
            icon_zoom = target_icon_px / max(icon_img.shape[0], icon_img.shape[1])
            imagebox  = OffsetImage(icon_img, zoom=icon_zoom)
            ab = AnnotationBbox(imagebox, (x, y), frameon=False, zorder=3, pad=0)
            ax.add_artist(ab)
            # Name label below the icon (nx.draw_networkx_labels would
            # center it on the node position, colliding with the image).
            ax.annotate(n, (x, y), xytext=(0, -18), textcoords='offset points',
                       ha='center', va='top', fontsize=8, fontweight='bold',
                       color='#222222')
        else:
            dot_nodes.append(n)

    if dot_nodes:
        dot_colours = [
            LAYER_COLOURS.get(G.nodes[n].get('layer', 'unknown'), LAYER_COLOURS['unknown'])
            for n in dot_nodes
        ]
        dot_pos = {n: pos[n] for n in dot_nodes}
        nx.draw_networkx_nodes(G, dot_pos, nodelist=dot_nodes, ax=ax,
                               node_color=dot_colours, node_size=2000,
                               alpha=0.92, linewidths=1.5, edgecolors='white')
        nx.draw_networkx_labels(G, dot_pos, ax=ax,
                                labels={n: n for n in dot_nodes},
                                font_size=8, font_weight='bold', font_color='white')

    # Legend
    legend_handles = [
        mpatches.Patch(color=LAYER_COLOURS[layer], label=LAYER_LABELS[layer])
        for layer in ('core', 'distribution', 'access', 'unknown')
        if layer in layers_used
    ]
    if legend_handles:
        ax.legend(handles=legend_handles, loc='lower left',
                  fontsize=8, framealpha=0.85)

    # Title
    lab_name   = os.path.splitext(os.path.basename(lab_path))[0]
    timestamp  = datetime.now().strftime('%Y-%m-%d %H:%M')
    lldp_count = sum(1 for _, _, d in G.edges(data=True) if d.get('source') == 'lldp')
    api_count  = sum(1 for _, _, d in G.edges(data=True) if d.get('source') == 'api')
    ax.set_title(
        'Lab: {}   |   {} LLDP edge(s), {} API-only edge(s)   |   {}'.format(
            lab_name, lldp_count, api_count, timestamp),
        fontsize=10, pad=14)

    plt.tight_layout()
    plt.savefig(output_path, format='jpeg', dpi=150,
                bbox_inches='tight', pil_kwargs={'quality': 90})
    plt.close(fig)

# ── LLDP collection orchestrator ──────────────────────────────────────────────

def run_lldp_discovery(all_nodes, params, device_creds):
    """Connect via SSH to all live configurable nodes and collect LLDP output.

    params:       ConnectionParameters instance (ssh_host/port/user/password).
    device_creds: dict with 'username', 'password', 'enable_secret' — may
                  contain empty strings for unconfigured devices.

    Returns {node_name: [(local_if, remote_hostname, remote_if), ...]}
    """
    live_nodes = [
        n for n in all_nodes
        if n.get('telnet_port') and n['vendor'] in CONFIGURABLE_VENDORS
    ]

    if not live_nodes:
        logger.info("No live nodes with a known vendor — LLDP skipped")
        return {}

    print('Connecting via SSH for LLDP discovery ({} nodes) ...'.format(
        len(live_nodes)))

    session = SecureTelnetManager(
        ssh_host=params.ssh_host,
        ssh_port=params.ssh_port,
        ssh_user=params.ssh_user,
        ssh_password=params.ssh_password,
    )

    lldp_results = {}
    try:
        session.connect_via_ssh()
        for node in live_nodes:
            raw       = collect_lldp_for_node(session, node, device_creds)
            neighbors = parse_lldp(node['vendor'], raw)
            lldp_results[node['name']] = neighbors
            if neighbors:
                print('  + [{}] {} neighbour(s): {}'.format(
                    node['name'], len(neighbors),
                    ', '.join(r for _, r, _ in neighbors)))
            else:
                print('  - [{}] no LLDP neighbours'.format(node['name']))
    finally:
        session.close_connections()

    return lldp_results
