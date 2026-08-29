#!/usr/bin/env python3
"""
topology_discovery.py — Entry point for EVE-NG lab topology discovery.

All class and function definitions live in topology_core.py.
This file contains only the main() orchestration sequence.

Usage:
    python3 topology_discovery.py
"""

import os
import sys
import logging
from datetime import datetime

from connection_params import ConnectionParameters
from eve_ng_api import EVENGApiClient
from topology_core import (
    select_lab,
    fetch_nodes,
    fetch_interface_topology,
    run_lldp_discovery,
    build_graph,
    classify_layers,
    compute_layout,
    render_diagram,
    LAYER_LABELS,
)

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ICONS_DIR  = os.path.join(SCRIPT_DIR, 'assets', 'eve_icons')


def main():
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s  %(levelname)-8s  %(message)s',
        handlers=[logging.StreamHandler(sys.stdout)],
    )

    print('\n' + '=' * 60)
    print('  EVE-NG Topology Discovery')
    print('=' * 60)

    params = ConnectionParameters()

    # ── Step 1: SSH credentials (for the Telnet tunnel) ───────────────────────
    params.get_ssh_parameters()

    # ── Step 2: EVE-NG API credentials (no lab path yet) ─────────────────────
    params.get_eve_api_credentials()

    # ── Step 3: Login and discover labs via API ───────────────────────────────
    eve_host = params.ssh_host
    client   = EVENGApiClient(eve_host)
    client.login(params.eve_api_user, params.eve_api_password)
    print('\n  + Authenticated to EVE-NG API')

    lab_path = select_lab(client)
    params.set_lab_path(lab_path)

    # ── Step 4: Device CLI credentials (all fields optional) ─────────────────
    device_creds = params.get_cli_credentials_optional()

    # ── Step 5: Fetch template metadata and node list ─────────────────────────
    print('\nFetching template metadata ...')
    try:
        display_names = client.list_templates()
        print('  + {} templates'.format(len(display_names)))
    except Exception:
        display_names = {}

    print("Fetching nodes from '{}' ...".format(lab_path))
    all_nodes, id_to_name = fetch_nodes(client, lab_path, display_names)
    print('  + {} node(s)\n'.format(len(all_nodes)))
    for n in all_nodes:
        print('    {:<14}  vendor: {:<18}  port: {}'.format(
            n['name'], n['vendor'],
            n['telnet_port'] if n['telnet_port'] else '— (lab stopped?)'))

    # ── Step 6: Physical links from EVE-NG API ────────────────────────────────
    print('\nDeriving physical links from node interface data ...')
    api_links = fetch_interface_topology(client, lab_path, all_nodes)
    if api_links:
        print('  + {} link(s):'.format(len(api_links)))
        for lk in api_links:
            print('    {} {} ↔ {} {}'.format(
                lk.get('src_name', '?'), lk.get('src_if', ''),
                lk.get('dst_name', '?'), lk.get('dst_if', '')))
    else:
        print('  - No API links (nodes have no connected interfaces)')

    # ── Step 7: LLDP via SSH → Telnet ────────────────────────────────────────
    print()
    lldp_results = run_lldp_discovery(all_nodes, params, device_creds)

    client.logout()

    # ── Step 8: Build graph and classify layers ───────────────────────────────
    print('\nBuilding topology graph ...')
    G = build_graph(all_nodes, api_links, lldp_results)

    layers_used   = classify_layers(G)
    layer_summary = ', '.join(
        '{}: {}'.format(
            LAYER_LABELS.get(l, l),
            sum(1 for n in G.nodes if G.nodes[n]['layer'] == l))
        for l in ('core', 'distribution', 'access', 'unknown')
        if l in layers_used
    )
    print('  Layers: {}'.format(layer_summary))

    pos = compute_layout(G)

    # ── Step 9: Render and save diagram ──────────────────────────────────────
    lab_name  = os.path.splitext(os.path.basename(lab_path))[0]
    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    out_path  = os.path.join(
        SCRIPT_DIR, 'topology_{}_{}.jpg'.format(lab_name, timestamp)
    )

    print('Rendering diagram ...')
    if not os.path.isdir(ICONS_DIR):
        print('  ! No local icon cache found at {} — rendering with plain '
              'colored markers.  Run `python3 fetch_icons.py` once against '
              'your EVE-NG server to enable per-device icons.'.format(ICONS_DIR))
    render_diagram(G, pos, lab_path, out_path, layers_used, icons_dir=ICONS_DIR)

    print('\n  + Saved: {}'.format(out_path))
    print('=' * 60 + '\n')


if __name__ == '__main__':
    main()
