#!/usr/bin/env python3
"""
bootstrap_discovery.py — Entry point for the polyvendor ZTP bootstrap
pipeline: discovers a real network behind a Unix jump host from scratch,
starting from completely unconfigured, factory-default hardware. No
EVE-NG API, no known console ports, no prior addressing.

All class and function definitions live in bootstrap_core.py,
dhcp_ztp_core.py, and vendor_drivers_core.py. This file contains only the
main() orchestration sequence.

Runs from the operator's own workstation and reaches the jump host over
SSH (JumpHostSession, jump_host_session.py) — the same convention every
other pipeline in this project uses (SecureTelnetManager/
ConnectionParameters). The SSH account used must have privileges
sufficient to write /etc/dnsmasq.d/, reload dnsmasq, and add routes on the
jump host (typically root/sudo there) — none of this runs locally on the
workstation.

Usage:
    python3 bootstrap_discovery.py
"""

import ipaddress
import logging
import os
import sys
from datetime import datetime

import yaml

import bootstrap_core
import dhcp_ztp_core
import vendor_drivers_core
from connection_params import ConnectionParameters
from jump_host_session import JumpHostSession
from topology_core import (
    build_graph,
    classify_layers,
    compute_layout,
    render_diagram,
    LAYER_LABELS,
)

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ICONS_DIR = os.path.join(SCRIPT_DIR, "assets", "eve_icons")   # local — diagram
                                                                 # rendering happens
                                                                 # on the workstation
TFTP_ROOT = "/opt/elemmire-ztp/tftp"    # remote paths, on the jump host
HTTP_ROOT = "/opt/elemmire-ztp/http"
ADDRESSES_PATH = os.path.join(SCRIPT_DIR, "bootstrap_addresses.yaml")   # local


def _ask(prompt, default=None):
    suffix = " [{}]".format(default) if default else ""
    value = input("{}{}: ".format(prompt, suffix)).strip()
    return value or default


def _ask_ipv4(prompt, default=None):
    while True:
        value = _ask(prompt, default)
        if not value:
            print("  ✗ This value is required.")
            continue
        try:
            ipaddress.IPv4Address(value)
            return value
        except ipaddress.AddressValueError:
            print("  ✗ '{}' is not a valid IPv4 address.".format(value))


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s  %(levelname)-8s  %(message)s",
        handlers=[logging.StreamHandler(sys.stdout)],
    )

    print("\n" + "=" * 60)
    print("  Elemmire — Polyvendor ZTP Bootstrap Discovery")
    print("=" * 60)
    print("Registered vendor drivers: {}".format(
        ", ".join(d.vendor_key for d in vendor_drivers_core.all_drivers())))

    params = ConnectionParameters()
    params.get_ssh_parameters()   # jump-host SSH credentials

    session = JumpHostSession(params.ssh_host, params.ssh_port,
                               params.ssh_user, params.ssh_password)
    session.connect()

    try:
        jump_host_ip = _ask_ipv4(
            "Jump host IP (as reachable from bootstrapping devices — may "
            "differ from the SSH address above)",
            default=params.ssh_host)
        bootstrap_interface = _ask(
            "Jump host NIC name facing the bootstrap network (e.g. ens4) "
            "— strongly recommended, otherwise dnsmasq's DHCP server binds "
            "to every interface on the jump host, including its own "
            "unrelated LAN")
        hop0_range_start = _ask_ipv4("Hop-0 DHCP range start", default="10.99.0.10")
        hop0_range_end = _ask_ipv4("Hop-0 DHCP range end", default="10.99.0.200")
        hop0_netmask = _ask("Hop-0 netmask", default="255.255.255.0")

        bootstrap_password = _ask("Bootstrap credential (ztp-bootstrap password)")
        if not bootstrap_password:
            print("✗ A bootstrap password is required.")
            sys.exit(1)

        print("\nStarting HTTP server for artifact delivery on the jump host...")
        dhcp_ztp_core.start_http_server(session, HTTP_ROOT)
        print("  ✓ HTTP server running on the jump host, port 8080")

        print("\nBeginning cascading bootstrap + discovery — this can take a")
        print("while, since each pool waits for devices to lease an address")
        print("and complete ZTP before discovery can advance past them.\n")

        try:
            all_nodes, lldp_results, unidentified, discovered_nodes = \
                bootstrap_core.discover_all_hops(
                    session=session,
                    jump_host_ip=jump_host_ip,
                    hop0_range_start=hop0_range_start,
                    hop0_range_end=hop0_range_end,
                    hop0_netmask=hop0_netmask,
                    bootstrap_username="ztp-bootstrap",
                    bootstrap_password=bootstrap_password,
                    tftp_root=TFTP_ROOT, http_doc_root=HTTP_ROOT,
                    bootstrap_interface=bootstrap_interface,
                )
        finally:
            dhcp_ztp_core.stop_http_server(session)

        print("\n  + {} device(s) discovered".format(len(all_nodes)))
        if unidentified:
            print("  ! {} device(s) could not be identified and were skipped — "
                  "see the log above for their MAC/IP. Provision them manually, "
                  "or extend vendor_drivers_core.py with a matching driver and "
                  "re-run.".format(unidentified))
        for n in all_nodes:
            print("    {:<20}  vendor: {}".format(n["name"], n["vendor"]))

        if not all_nodes:
            print("\nNo devices were discovered — nothing to render or save.")
            return

        print("\nBuilding topology graph ...")
        G = build_graph(all_nodes, [], lldp_results)
        layers_used = classify_layers(G)
        layer_summary = ", ".join(
            "{}: {}".format(
                LAYER_LABELS.get(l, l),
                sum(1 for n in G.nodes if G.nodes[n]["layer"] == l))
            for l in ("core", "distribution", "access", "unknown")
            if l in layers_used
        )
        print("  Layers: {}".format(layer_summary))
        pos = compute_layout(G)

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        out_path = os.path.join(SCRIPT_DIR, "bootstrap_topology_{}.jpg".format(timestamp))

        print("Rendering diagram ...")
        if not os.path.isdir(ICONS_DIR):
            print("  ! No local icon cache found at {} — rendering with plain "
                  "colored markers.  Run `python3 fetch_icons.py` once against "
                  "an EVE-NG server to enable per-device icons here too.".format(ICONS_DIR))
        render_diagram(G, pos, "real-network-bootstrap", out_path, layers_used,
                        icons_dir=ICONS_DIR)
        print("  + Saved: {}".format(out_path))

        # bootstrap_addresses.yaml — cutover.py needs each device's current
        # (temporary) reachable IP and confirmed vendor, since lab_config.yaml
        # (produced by lab_wizard_bootstrap.py) carries neither.
        addresses = {
            node.name: {"temp_ip": node.mgmt_ip, "vendor_key": node.vendor, "mac": node.mac}
            for node in discovered_nodes
        }
        with open(ADDRESSES_PATH, "w") as f:
            yaml.dump(addresses, f, default_flow_style=False, sort_keys=True)
        print("  + Saved: {}".format(ADDRESSES_PATH))

        print("\nNext steps:")
        print("  1. python3 lab_wizard_bootstrap.py   — describe the desired")
        print("     final config for each discovered device.")
        print("  2. python3 cutover.py all lab_config.yaml bootstrap_addresses.yaml \\")
        print("       lab_template.j2")
        print("     — push final addressing/SSH hardening with a")
        print("     vendor-appropriate dead-man's-switch safety net.")
        print("=" * 60 + "\n")
    finally:
        session.close()


if __name__ == "__main__":
    main()
