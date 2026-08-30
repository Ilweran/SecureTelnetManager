#!/usr/bin/env python3
"""
cutover.py — Entry point for the polyvendor ZTP bootstrap pipeline's
final cutover step: pushes each device's final operator-assigned config
(from lab_wizard_bootstrap.py's lab_config.yaml + lab_template.j2) while
it's still reachable at its temporary ZTP-bootstrap address, protected by
a vendor-appropriate dead-man's-switch (cutover_core.py).

All class and function definitions live in cutover_core.py and
vendor_drivers_core.py. This file contains only the main() orchestration
sequence.

Runs from the operator's own workstation; every device connection tunnels
through a JumpHostSession (jump_host_session.py) SSH session to the jump
host, since real devices in this pipeline are reachable only from the jump
host's own network — the same convention every other pipeline in this
project uses.

Usage:
    python3 cutover.py <device-limit> [yaml-file] [addresses-file] [template-file]

Arguments:
    device-limit    Comma-separated device names to cut over, or 'all'.
    yaml-file       Path to lab_config.yaml (default: next to this script)
    addresses-file  Path to bootstrap_addresses.yaml (default: next to this script)
    template-file   Path to lab_template.j2 (default: next to this script)
"""

import getpass
import os
import sys

import yaml

import cutover_core
import vendor_drivers_core
from configure_devices import apply_limit
from connection_params import ConnectionParameters
from jump_host_session import JumpHostSession

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_YAML = os.path.join(SCRIPT_DIR, "lab_config.yaml")
DEFAULT_ADDRESSES = os.path.join(SCRIPT_DIR, "bootstrap_addresses.yaml")
DEFAULT_TEMPLATE = os.path.join(SCRIPT_DIR, "lab_template.j2")


def usage_and_exit():
    print(__doc__)
    sys.exit(2)


def load_lab_config(yaml_path):
    """Parse lab_config.yaml. Unlike configure_devices.load_wizard_config,
    this does NOT require lab.path/lab.eve_host — those are EVE-NG-specific
    and meaningless for real hardware (lab_wizard_bootstrap.py fills them
    with placeholders rather than leaving them unset)."""
    try:
        with open(yaml_path) as f:
            doc = yaml.safe_load(f)
    except FileNotFoundError:
        print("✗ YAML file not found: {}".format(yaml_path))
        sys.exit(1)
    except yaml.YAMLError as e:
        print("✗ YAML parse error in {}: {}".format(yaml_path, e))
        sys.exit(1)

    shared = doc.get("shared", {})
    devices = doc.get("devices", [])
    if not devices:
        print("✗ {} contains no devices".format(yaml_path))
        sys.exit(1)
    return shared, devices


def load_addresses(addresses_path):
    try:
        with open(addresses_path) as f:
            return yaml.safe_load(f) or {}
    except FileNotFoundError:
        print("✗ Addresses file not found: {} — run bootstrap_discovery.py "
              "first.".format(addresses_path))
        sys.exit(1)


def ask_credentials(label):
    print("\n=== {} credentials ===".format(label))
    username = input("  Username: ").strip()
    password = getpass.getpass("  Password: ")
    return {"username": username, "password": password}


def main():
    if len(sys.argv) < 2:
        usage_and_exit()

    limit_str = sys.argv[1]
    yaml_path = sys.argv[2] if len(sys.argv) > 2 else DEFAULT_YAML
    addresses_path = sys.argv[3] if len(sys.argv) > 3 else DEFAULT_ADDRESSES
    template_path = sys.argv[4] if len(sys.argv) > 4 else DEFAULT_TEMPLATE

    print("\n" + "=" * 60)
    print("  Elemmire — Final Cutover (dead-man's-switch protected)")
    print("=" * 60)

    shared, devices = load_lab_config(yaml_path)
    addresses = load_addresses(addresses_path)
    selected = apply_limit(devices, limit_str)

    params = ConnectionParameters()
    params.get_ssh_parameters()   # jump-host SSH credentials (for tunneling)
    session = JumpHostSession(params.ssh_host, params.ssh_port,
                               params.ssh_user, params.ssh_password)
    session.connect()

    bootstrap_creds = ask_credentials("Bootstrap (temporary ztp-bootstrap)")
    final_creds = ask_credentials("Final operator")

    revert_minutes = cutover_core.DEFAULT_REVERT_TIMEOUT_MINUTES
    confirm_timeout = cutover_core.DEFAULT_CONFIRM_TIMEOUT_SECONDS
    raw = input("\n  Revert timeout in minutes [{}]: ".format(revert_minutes)).strip()
    if raw:
        revert_minutes = int(raw)
    raw = input("  Confirm-reachability timeout in seconds [{}]: ".format(
        confirm_timeout)).strip()
    if raw:
        confirm_timeout = int(raw)

    try:
        results = []
        for device in selected:
            name = device["name"]
            addr_info = addresses.get(name)
            if not addr_info:
                print("\n  x {}: not found in {} — skipping (was it discovered "
                      "by bootstrap_discovery.py?)".format(name, addresses_path))
                results.append((name, False, "no bootstrap address on record"))
                continue

            driver = vendor_drivers_core.get_driver(addr_info.get("vendor_key", ""))
            if driver is None:
                print("\n  x {}: no registered vendor driver for '{}'".format(
                    name, addr_info.get("vendor_key", "")))
                results.append((name, False, "unknown vendor"))
                continue

            print("\n  → Cutting over {} ({} @ {})...".format(
                name, addr_info.get("vendor_key"), addr_info.get("temp_ip")))
            ok, message = cutover_core.cutover_device(
                session, device, driver, template_path, shared,
                bootstrap_ip=addr_info["temp_ip"],
                bootstrap_creds=bootstrap_creds, final_creds=final_creds,
                revert_minutes=revert_minutes, confirm_timeout=confirm_timeout,
            )
            print("    {} {}".format("✓" if ok else "✗", message))
            results.append((name, ok, message))
    finally:
        session.close()

    print("\n" + "=" * 60)
    print("  Cutover Summary")
    print("=" * 60)
    succeeded = [n for n, ok, m in results if ok]
    failed = [(n, m) for n, ok, m in results if not ok]
    print("  Total:     {}".format(len(results)))
    print("  Confirmed: {}".format(len(succeeded)))
    print("  Failed:    {}".format(len(failed)))
    if failed:
        print("\n  Failed / reverted devices:")
        for name, message in failed:
            print("    x {}: {}".format(name, message))
    print("=" * 60 + "\n")

    sys.exit(0 if not failed else 1)


if __name__ == "__main__":
    main()
