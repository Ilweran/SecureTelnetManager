#!/usr/bin/env python3
"""
dhcp_ztp_server.py — Standalone/manual entry point to stand up the
jump-host DHCP/TFTP/HTTP bootstrap services for hop 0 of the polyvendor
ZTP bootstrap pipeline.

Runs from the operator's own workstation and reaches the jump host over
SSH (JumpHostSession), the same convention every other pipeline in this
project uses (SecureTelnetManager/ConnectionParameters) — it does not run
its own Python process on the jump host. `dnsmasq` (and Python 3, for the
HTTP artifact server) are therefore jump-host-only system requirements,
never installed on the workstation running this script.

This is a debug/manual-control utility, not on the critical path of
bootstrap_discovery.py — that script manages the same dhcp_ztp_core
functions inline as part of its own cascading discovery loop. Run this
script when you want the DHCP/TFTP/HTTP services running independently of
a discovery attempt (e.g. to inspect the generated dnsmasq config, or
leave services up across multiple discovery runs).

The SSH account used must have privileges sufficient to write
/etc/dnsmasq.d/ and reload/restart the dnsmasq service on the jump host
(typically root/sudo there).
"""

import ipaddress
import sys

import dhcp_ztp_core
import vendor_drivers_core
from connection_params import ConnectionParameters
from jump_host_session import JumpHostSession

TFTP_ROOT = "/opt/elemmire-ztp/tftp"
HTTP_ROOT = "/opt/elemmire-ztp/http"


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
    print("=" * 70)
    print("  Elemmire — ZTP bootstrap DHCP/TFTP/HTTP service (hop 0)")
    print("=" * 70)

    params = ConnectionParameters()
    params.get_ssh_parameters()   # jump-host SSH credentials

    session = JumpHostSession(params.ssh_host, params.ssh_port,
                               params.ssh_user, params.ssh_password)
    session.connect()

    try:
        jump_host_ip = _ask_ipv4(
            "Jump host IP (as reachable from bootstrapping devices — may "
            "differ from the SSH address above, e.g. a different NIC on "
            "the bootstrap segment)",
            default=params.ssh_host)
        bootstrap_interface = _ask(
            "Jump host NIC name facing the bootstrap network (e.g. ens4) "
            "— strongly recommended, otherwise dnsmasq's DHCP server binds "
            "to every interface on the jump host, including its own "
            "unrelated LAN")

        subnet = _ask("Hop-0 bootstrap subnet CIDR", default="10.99.0.0/24")
        range_start = _ask_ipv4("DHCP range start", default="10.99.0.10")
        range_end = _ask_ipv4("DHCP range end", default="10.99.0.200")
        netmask = _ask("Netmask", default="255.255.255.0")

        bootstrap_password = _ask("Bootstrap credential (ztp-bootstrap password)")
        if not bootstrap_password:
            print("✗ A bootstrap password is required.")
            sys.exit(1)

        pools = [dhcp_ztp_core.HopPool(
            hop_index=0, subnet=subnet, range_start=range_start,
            range_end=range_end, netmask=netmask, gateway=jump_host_ip,
        )]

        print("\nGenerating per-vendor bootstrap artifacts on the jump host...")
        artifacts = dhcp_ztp_core.generate_all_artifacts(
            session, vendor_drivers_core.all_drivers(), jump_host_ip,
            bootstrap_password, TFTP_ROOT, HTTP_ROOT,
        )

        print("\nRendering dnsmasq configuration...")
        config_text = dhcp_ztp_core.render_dnsmasq_config(
            pools, artifacts, jump_host_ip, TFTP_ROOT, bootstrap_interface=bootstrap_interface)
        dhcp_ztp_core.write_and_reload(session, config_text)

        print("\nStarting HTTP server for artifact delivery on the jump host...")
        dhcp_ztp_core.start_http_server(session, HTTP_ROOT)
        print("  ✓ HTTP server running on the jump host, port 8080, serving {}".format(
            HTTP_ROOT))

        print("\n✓ DHCP/TFTP/HTTP services are up on the jump host for hop 0.")
        print("  Run bootstrap_discovery.py to begin cascading discovery, or")
        print("  leave these services running for manual inspection.")
    finally:
        session.close()


if __name__ == "__main__":
    main()
