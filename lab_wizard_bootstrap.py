#!/usr/bin/env python3
"""
lab_wizard_bootstrap.py — Entry point for running the shared lab-config
wizard (wizard_core.py's LabWizard) against real hardware discovered by
bootstrap_discovery.py, instead of an EVE-NG lab.

lab_wizard.py's own main() is hardwired to an EVE-NG server (login,
select_lab(), discover_nodes() — all live EVE-NG REST API calls), with no
way to bypass them. This script reuses the exact same LabWizard class and
all of its per-device/shared-parameter/YAML-generation logic UNCHANGED —
it only replaces the EVE-NG-specific discovery steps (connect/select_lab/
discover_nodes) with node population from bootstrap_addresses.yaml
(written by bootstrap_discovery.py). wizard_core.py itself needed no
changes for this beyond the management/SSH additions already made for the
polyvendor pipeline in general.

Usage:
    python3 lab_wizard_bootstrap.py [bootstrap_addresses.yaml]
"""

import os
import sys

import yaml

from wizard_core import LabWizard

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_ADDRESSES_PATH = os.path.join(SCRIPT_DIR, "bootstrap_addresses.yaml")


def load_bootstrap_nodes(addresses_path):
    """Build LabWizard.configurable_nodes-shaped dicts directly from
    bootstrap_discovery.py's output — the real-hardware equivalent of
    LabWizard.discover_nodes()'s EVE-NG API call. Only 'name'/'vendor' are
    strictly required by the wizard's per-device menu; the rest are
    display-only fields kept for parity with the EVE-NG-derived shape."""
    try:
        with open(addresses_path) as f:
            addresses = yaml.safe_load(f) or {}
    except FileNotFoundError:
        print("✗ {} not found — run bootstrap_discovery.py first.".format(addresses_path))
        sys.exit(1)

    nodes = []
    for name, info in sorted(addresses.items()):
        nodes.append({
            "name": name,
            "node_id": None,
            "telnet_port": None,
            "template": "",
            "image": "",
            "vendor": info.get("vendor_key", "unknown"),
            "device_type": "router",
        })
    return nodes


def main():
    print("\n" + "=" * 60)
    print("  Elemmire Lab Configuration Wizard — real-hardware bootstrap mode")
    print("=" * 60)

    addresses_path = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_ADDRESSES_PATH
    nodes = load_bootstrap_nodes(addresses_path)
    if not nodes:
        print("✗ No devices found in {}.".format(addresses_path))
        sys.exit(1)

    print("\n  Loaded {} device(s) from {}:\n".format(len(nodes), addresses_path))
    for n in nodes:
        print("    {:<20}  vendor: {}".format(n["name"], n["vendor"]))

    wizard = LabWizard("real-hardware-bootstrap")
    wizard.lab_path = "(none — real hardware via bootstrap_discovery.py)"
    wizard.configurable_nodes = nodes
    wizard.skipped_nodes = []

    wizard.run_shared_wizard()
    wizard.run_device_wizard()
    wizard.review_and_save_yaml()
    wizard.review_and_save_template()

    print("\n  Wizard complete.\n")


if __name__ == "__main__":
    main()
