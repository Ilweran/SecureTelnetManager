#!/usr/bin/env python3
"""
bootstrap_core.py — Cascading discovery for the polyvendor ZTP bootstrap
pipeline: bootstraps and identifies real devices behind a jump host, hop
by hop, with no EVE-NG API and no prior addressing.

Design note — one DHCP pool per discovered non-leaf device, not one pool
per hop-distance: an earlier version of this plan assumed a single shared
pool per hop-distance, but that breaks as soon as more than one device
exists at the same hop depth (a fan-out topology, not a pure chain) —
several parent devices would relay into one shared subnet, and the jump
host cannot route one subnet to more than one next-hop gateway. Keying
pools per PARENT device (via a BFS work queue) fixes this at no real cost:
the topology graph itself is still built from LLDP truth regardless of
which pool a device's lease came from, so this only changes DHCP/routing
bookkeeping, not discovery correctness.

Imports topology_core.py for LLDP parsing/command tables (PAGER_OFF,
LLDP_COMMAND, parse_lldp) — all pure, protocol-generic and reused
unmodified; this module adds no new LLDP parsing of its own.

Every jump-host-side action (DHCP/dnsmasq management, route injection) and
every device connection (first-touch probing, LLDP collection) goes
through a JumpHostSession (jump_host_session.py) — an SSH session from the
operator's own workstation, matching the rest of this project's
convention. Real devices in this pipeline are reachable only from the
jump host's own network, not from the operator's workstation directly, so
device connections tunnel through the same SSH session via
JumpHostSession.open_direct_tcp_channel() (the same pattern
SecureTelnetManager.get_telnet_connection() already uses to reach EVE-NG
Telnet consoles, generalized here to SSH-speaking devices too).

Imported by: bootstrap_discovery.py (entry point).
"""

import ipaddress
import logging
import telnetlib
import time
from collections import deque
from dataclasses import dataclass

import dhcp_ztp_core
import vendor_drivers_core
import topology_core
from network_devices import DeviceFactory, open_ssh_shell

logger = logging.getLogger(__name__)

# Sentinel distinguishing "a lease appeared but we couldn't identify the
# device" from "no lease appeared at all" (None) — see wait_and_bootstrap_hop.
UNIDENTIFIED = object()


@dataclass
class DiscoveredNode:
    """Mirrors the node-dict shape topology_core.build_graph() expects,
    plus bootstrap-only bookkeeping fields."""
    name: str
    vendor: str            # long-form key, e.g. 'cisco_ios' — matches
                            # topology_core.py's VENDOR_NORMALIZE/parse_lldp
                            # convention, NOT DeviceFactory's short-form keys
    device_type: str
    mgmt_ip: str
    hop_index: int
    mac: str
    telnet_port: object = None
    icon: str = ""

    def as_dict(self):
        return {
            "name": self.name,
            "vendor": self.vendor,
            "device_type": self.device_type,
            "telnet_port": self.telnet_port,
            "icon": self.icon,
        }


def _derive_node_name(detected_hostname, hop_index, mac):
    """A freshly-bootstrapped factory-default device usually has no
    configured hostname yet (detect_version_info() finds nothing to
    extract) — fall back to a deterministic, still-human-readable name so
    build_graph() always has a usable dict key."""
    if detected_hostname:
        return detected_hostname
    mac_suffix = mac.replace(":", "").replace(".", "").replace("-", "")[-6:].upper()
    return "hop{}-{}".format(hop_index, mac_suffix)


# ── IP planning for the temporary bootstrap addressing scheme ──────────────

def _build_child_pool(pool_index, base_network, prefix_len, gateway):
    """Deterministically carve out the pool_index'th /prefix_len subnet
    from base_network for a newly-discovered non-leaf device's downstream
    pool — simple, fully reproducible IP planning, avoiding the need for
    dynamic IPAM. pool_index 0 is reserved for the jump host's own hop-0
    segment, supplied directly by the operator instead (see
    discover_all_hops)."""
    subnet = list(ipaddress.IPv4Network(base_network).subnets(new_prefix=prefix_len))[pool_index]
    hosts = list(subnet.hosts())
    return dhcp_ztp_core.HopPool(
        hop_index=pool_index, subnet=str(subnet),
        range_start=str(hosts[1]), range_end=str(hosts[-2]),
        netmask=str(subnet.netmask), gateway=gateway,
    )


# ── First-touch connection (whichever protocol the matched driver enables) ──
#
# All of these tunnel through the jump host's SSH session (session.
# open_direct_tcp_channel) rather than connecting directly from the
# operator's workstation — see module docstring.

def open_first_touch_connection(session, ip, protocol, username, password,
                                 ssh_port=22, telnet_port=23, timeout=8):
    if protocol == "ssh":
        channel = session.open_direct_tcp_channel(ip, ssh_port)
        return open_ssh_shell(ip, ssh_port, username, password=password,
                               timeout=timeout, sock=channel)
    if protocol == "telnet":
        channel = session.open_direct_tcp_channel(ip, telnet_port)
        telnet_conn = telnetlib.Telnet()
        telnet_conn.sock = channel
        return telnet_conn
    raise ValueError("Unknown first-touch protocol: {}".format(protocol))


def probe_first_touch(session, ip, candidates, username, password, timeout=8):
    """Try to open a CLI channel to a freshly-leased device, tunneled
    through the jump host.

    If passive MAC-OUI matching (§ vendor_drivers_core.match_by_mac)
    returned exactly one confident candidate, try its declared
    first_touch_protocol first. Otherwise (no candidate, or an ambiguous
    match), probe ssh then telnet in sequence. Returns the connection
    object on success, or None if nothing answered within budget — this
    is only a *connection* attempt; vendor confirmation happens
    separately via DeviceFactory once a channel is open (see module
    docstring / wait_and_bootstrap_hop)."""
    protocols_to_try = []
    if len(candidates) == 1:
        protocols_to_try.append(candidates[0].first_touch_protocol)
    for p in ("ssh", "telnet"):
        if p not in protocols_to_try:
            protocols_to_try.append(p)

    for protocol in protocols_to_try:
        try:
            return open_first_touch_connection(session, ip, protocol, username,
                                                password, timeout=timeout)
        except Exception as e:
            logger.debug("First-touch {} to {} failed: {}".format(protocol, ip, e))
            continue
    return None


# ── Per-lease bootstrap + active vendor confirmation ────────────────────────

def wait_and_bootstrap_hop(session, pool, known_leases, hop_index, bootstrap_username,
                            bootstrap_password, lease_poll_timeout=600,
                            settle_time=8, connect_timeout=8):
    """Wait for one new DHCP lease within `pool`'s range, then attempt to
    bring up CLI access (tunneled through the jump host) and confirm the
    device's vendor via active detection.

    Returns (result, device_obj, driver, updated_leases):
      - (DiscoveredNode, device_obj, driver, leases) on success.
      - (UNIDENTIFIED, None, None, leases) if a lease appeared but no CLI
        access could be established, or active detection matched no
        registered driver — caller should keep waiting for more leases
        in the same pool rather than treating this as "pool exhausted".
      - (None, None, None, leases) if no new lease appeared within
        lease_poll_timeout — signals "nothing more behind this parent".
    """
    lease = dhcp_ztp_core.wait_for_new_lease(
        session, known_leases, poll_interval=5, timeout=lease_poll_timeout,
        predicate=lambda l: dhcp_ztp_core.lease_in_pool(l, pool),
    )
    if lease is None:
        return None, None, None, known_leases

    updated_leases = known_leases + [lease]
    logger.info("[pool {}] New lease: {} -> {}".format(pool.hop_index, lease.mac, lease.ip))

    candidates = vendor_drivers_core.match_by_mac(lease.mac)
    if candidates:
        logger.info("  Passive MAC-OUI hint: {}".format([d.vendor_key for d in candidates]))
    else:
        logger.info("  No MAC-OUI match — relying on active detection")

    # Give the bootstrap artifact time to finish applying before probing.
    time.sleep(settle_time)

    adapter = probe_first_touch(session, lease.ip, candidates, bootstrap_username,
                                 bootstrap_password, timeout=connect_timeout)
    if adapter is None:
        logger.warning("  ✗ No CLI access at {} — unidentified".format(lease.ip))
        return UNIDENTIFIED, None, None, updated_leases

    device_obj = DeviceFactory.detect_and_create(adapter, {})
    driver = vendor_drivers_core.get_driver_for_device(device_obj)
    if driver is None:
        logger.warning(
            "  ✗ No registered driver matched active detection for {} — "
            "unidentified".format(lease.ip))
        return UNIDENTIFIED, None, None, updated_leases

    matched_keys = {d.vendor_key for d in candidates}
    if candidates and driver.vendor_key not in matched_keys:
        logger.warning(
            "  ⚠ Passive OUI hint ({}) disagreed with active detection ({}) "
            "at {} — trusting active detection".format(
                matched_keys, driver.vendor_key, lease.ip))

    creds = {
        "username": bootstrap_username,
        "password": bootstrap_password,
        "enable_secret": bootstrap_password,
    }
    device_obj.authenticate(creds)
    device_obj.detect_version_info()

    hostname = device_obj.dev_data.get("hostname", "")
    name = _derive_node_name(hostname, hop_index, lease.mac)

    node = DiscoveredNode(
        name=name, vendor=driver.vendor_key, device_type="router",
        mgmt_ip=lease.ip, hop_index=hop_index, mac=lease.mac,
    )
    logger.info("  ✓ Confirmed {} as {} ({})".format(name, driver.vendor_key, lease.ip))
    return node, device_obj, driver, updated_leases


# ── LLDP-based uplink/downstream classification ─────────────────────────────

def classify_uplink(neighbors, parent_name):
    """Pure classification: given LLDP neighbor tuples [(local_if,
    remote_name, remote_if), ...] and the name of the already-discovered
    parent node (None for a hop-0 device), return (uplink_if,
    downstream_ifs).

    The uplink interface is the local interface whose LLDP neighbor
    matches parent_name (a hop-0 device's jump-host-facing link has no
    LLDP neighbor at all, since the jump host isn't an LLDP speaker — so
    it never needs pruning; that interface simply never appears in
    `neighbors`). All other distinct local interfaces are downstream
    candidates, in first-seen order.

    No I/O — safe to unit-test directly against synthetic neighbor tuples.
    """
    uplink_if = None
    if parent_name is not None:
        for local_if, remote_name, _remote_if in neighbors:
            if remote_name == parent_name:
                uplink_if = local_if
                break

    seen = set()
    downstream_ifs = []
    for local_if, _remote_name, _remote_if in neighbors:
        if local_if == uplink_if or local_if in seen:
            continue
        seen.add(local_if)
        downstream_ifs.append(local_if)

    return uplink_if, downstream_ifs


def collect_lldp_and_classify_uplink(device_obj, node, parent_node):
    """Runs the LLDP-neighbor command for node.vendor and parses it via
    topology_core.parse_lldp() (reused unmodified — already covers
    cisco_ios/cisco_nxos, juniper_junos, arista_eos), then delegates
    classification to the pure classify_uplink().

    Returns (uplink_if, downstream_ifs, neighbors).
    """
    pager_cmd = topology_core.PAGER_OFF.get(node.vendor, "terminal length 0")
    device_obj.send_command(pager_cmd, wait_time=0.5)

    lldp_cmd = topology_core.LLDP_COMMAND.get(node.vendor, "show lldp neighbors detail")
    raw = device_obj.send_command(lldp_cmd, wait_time=3.0)
    neighbors = topology_core.parse_lldp(node.vendor, raw)

    parent_name = parent_node.name if parent_node is not None else None
    uplink_if, downstream_ifs = classify_uplink(neighbors, parent_name)

    return uplink_if, downstream_ifs, neighbors


def push_next_hop_relay_config(device_obj, driver, jump_host_ip, uplink_if, downstream_ifs):
    """Prune the day-0 relay/helper config down to just the confirmed
    downstream interfaces, removing it from the uplink (the bootstrap
    artifact applied it uniformly at day-0 since it couldn't yet know the
    topology — see vendor_drivers_core's per-driver artifact generators).

    Returns True if this device has downstream neighbors (needs a child
    pool so the next hop can bootstrap), False if it's a leaf."""
    if uplink_if:
        commands = driver.build_uplink_relay_removal_commands(uplink_if, jump_host_ip)
        device_obj.apply_configuration(commands)
    return bool(downstream_ifs)


# ── Jump-host routing ────────────────────────────────────────────────────────

def add_jump_host_route(session, subnet_cidr, via_gateway):
    """Idempotent `ip route add` on the jump host (over the given
    JumpHostSession), making a newly activated child pool's subnet
    reachable via the device that relays for it."""
    _exit_status, out, _err = session.run_command("ip route show {}".format(subnet_cidr))
    if out.strip():
        return False
    exit_status, _out, err = session.run_command(
        "ip route add {} via {}".format(subnet_cidr, via_gateway))
    if exit_status != 0:
        logger.warning("Failed to add route {} via {} on the jump host: {}".format(
            subnet_cidr, via_gateway, err.strip()))
        return False
    logger.info("Route added on jump host: {} via {}".format(subnet_cidr, via_gateway))
    return True


# ── Main cascading loop ──────────────────────────────────────────────────────

def discover_all_hops(session, jump_host_ip, hop0_range_start, hop0_range_end, hop0_netmask,
                       bootstrap_username, bootstrap_password,
                       tftp_root, http_doc_root,
                       base_network="10.99.0.0/16", child_prefix_len=24,
                       max_pools=20, lease_poll_timeout=600,
                       dnsmasq_conf_path=dhcp_ztp_core.DNSMASQ_CONF_PATH,
                       bootstrap_interface=None):
    """Cascading discovery: bootstrap and identify devices behind the
    jump host, breadth-first, one DHCP pool per discovered non-leaf
    device (see module docstring for why pools are keyed per-parent
    rather than per-hop-distance).

    `session` is a connected JumpHostSession — every jump-host-side action
    and every device connection goes through it (see module docstring).

    Returns (all_nodes, lldp_results, unidentified_count, discovered_nodes):
      - all_nodes/lldp_results are exactly the shape
        topology_core.build_graph() already consumes; callers pass
        api_links=[] alongside them.
      - discovered_nodes is the full list of DiscoveredNode objects
        (carrying mgmt_ip, hop_index, mac — dropped from the plain
        all_nodes dicts) for callers that need each device's current
        temporary address, e.g. to write bootstrap_addresses.yaml.
    """
    drivers = vendor_drivers_core.all_drivers()
    artifacts = dhcp_ztp_core.generate_all_artifacts(
        session, drivers, jump_host_ip, bootstrap_password, tftp_root, http_doc_root)

    pool0 = dhcp_ztp_core.HopPool(
        hop_index=0, subnet="{}/{}".format(hop0_range_start, hop0_netmask),
        range_start=hop0_range_start, range_end=hop0_range_end,
        netmask=hop0_netmask, gateway=jump_host_ip,
    )
    pools = [pool0]
    config_text = dhcp_ztp_core.render_dnsmasq_config(
        pools, artifacts, jump_host_ip, tftp_root, bootstrap_interface=bootstrap_interface)
    dhcp_ztp_core.write_and_reload(session, config_text, dnsmasq_conf_path)

    all_nodes = []
    discovered_nodes = []
    lldp_results = {}
    known_leases = []
    unidentified_count = 0
    next_pool_index = 1   # pool 0 is hop0_pool, already active

    # BFS queue of (pool, parent_node_or_None) still awaiting leases.
    work_queue = deque()
    work_queue.append((pool0, None))

    while work_queue and next_pool_index <= max_pools:
        pool, parent_node = work_queue.popleft()

        while True:
            result, device_obj, driver, known_leases = wait_and_bootstrap_hop(
                session, pool, known_leases, pool.hop_index, bootstrap_username,
                bootstrap_password, lease_poll_timeout=lease_poll_timeout,
            )

            if result is None:
                # No more devices appeared behind this parent within the
                # timeout — move on to the next pending pool, if any.
                break

            if result is UNIDENTIFIED:
                unidentified_count += 1
                continue   # keep waiting for another lease in this pool

            node = result
            uplink_if, downstream_ifs, neighbors = collect_lldp_and_classify_uplink(
                device_obj, node, parent_node)
            lldp_results[node.name] = neighbors
            all_nodes.append(node.as_dict())
            discovered_nodes.append(node)

            if parent_node is not None:
                add_jump_host_route(session, pool.subnet, parent_node.mgmt_ip)

            has_downstream = push_next_hop_relay_config(
                device_obj, driver, jump_host_ip, uplink_if, downstream_ifs)

            if has_downstream and next_pool_index <= max_pools:
                child_pool = _build_child_pool(
                    next_pool_index, base_network, child_prefix_len, node.mgmt_ip)
                pools = dhcp_ztp_core.add_hop_pool(
                    session, pools, child_pool, artifacts, jump_host_ip, tftp_root, dnsmasq_conf_path,
                    bootstrap_interface=bootstrap_interface)
                work_queue.append((child_pool, node))
                next_pool_index += 1
            elif not has_downstream:
                logger.info("  Leaf device — nothing further behind {}.".format(node.name))

    if unidentified_count:
        logger.warning("{} device(s) could not be identified and were skipped.".format(
            unidentified_count))

    return all_nodes, lldp_results, unidentified_count, discovered_nodes
