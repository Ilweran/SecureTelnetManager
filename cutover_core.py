#!/usr/bin/env python3
"""
cutover_core.py — Dead-man's-switch cutover for the polyvendor ZTP
bootstrap pipeline: applies a device's final operator-assigned config
(from lab_wizard.py's lab_config.yaml + lab_template.j2) while it's still
reachable only at its temporary ZTP-bootstrap address, with a
vendor-appropriate safety net that automatically reverts the device if
its new address doesn't come up reachable within a timeout.

Two cutover flows, dispatched per VendorDriver (see vendor_drivers_core.py):

  - Cisco-style (VendorDriver.commit_command() returns None): arm a
    scheduled 'reload in N' against the currently-saved startup-config
    BEFORE applying anything (via pre_apply_commands()), then either
    cancel it (device reachable at its new address, via confirm_commands())
    or do nothing (device unreachable — the scheduled reload fires on its
    own and restores the last-known-good state).

  - Commit-confirmed-style (Juniper/Arista, commit_command() returns a
    command): apply candidate config inside the driver's own
    config-editing context (config_session_entry_commands() — NOT the
    device class's own enter_config_mode(), which for Arista uses plain
    'configure terminal' rather than the named session EOS's commit-timer
    mechanism requires), commit it with the native auto-revert-after-N-
    minutes command in one step, then either issue the second confirming
    commit (confirm_commands()) or do nothing (native auto-revert handles
    the rest).

Both flows end with either a confirmed cutover or an automatic revert —
there is no third "stuck" outcome by design.

Every device connection here tunnels through a JumpHostSession
(jump_host_session.py) — real devices in this pipeline are reachable only
from the jump host's own network, not from the operator's workstation
directly, the same reason bootstrap_core.py's first-touch/LLDP connections
tunnel through it too (see that module's docstring).

Imported by: cutover.py (entry point).
"""

import logging
import time

from network_devices import open_ssh_shell
from configure_devices import render_template

logger = logging.getLogger(__name__)

DEFAULT_REVERT_TIMEOUT_MINUTES = 5
DEFAULT_CONFIRM_TIMEOUT_SECONDS = 90


def _open_tunneled_shell(session, ip, port, username, password, timeout):
    channel = session.open_direct_tcp_channel(ip, port)
    return open_ssh_shell(ip, port, username, password=password,
                           timeout=timeout, sock=channel)


def confirm_new_address_or_let_revert(session, new_ip, ssh_username, ssh_password,
                                       timeout_seconds=DEFAULT_CONFIRM_TIMEOUT_SECONDS,
                                       poll_interval=5, ssh_port=22):
    """Poll for SSH reachability at new_ip (tunneled through the jump
    host) until success or timeout.

    Returns True if the device became reachable at its new address within
    budget (caller should confirm/cancel the pending revert); False on
    timeout (caller must do nothing further and let the vendor's
    dead-man's-switch restore the last-known-good state on its own).

    timeout_seconds must leave comfortable margin inside the scheduled
    revert window the caller armed (e.g. 90s here vs. a 5-minute
    'reload in'/'commit confirmed') — the default here is intentionally
    conservative; tune both together, never just one.
    """
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        try:
            adapter = _open_tunneled_shell(session, new_ip, ssh_port,
                                            ssh_username, ssh_password, timeout=5)
            adapter.close()
            return True
        except Exception:
            time.sleep(poll_interval)
    return False


def _apply_cisco_style(device_obj, driver, config_lines, revert_minutes):
    """Arm the revert first (against the currently-saved state), then
    apply config via the device class's own apply_configuration() —
    Cisco's reload-in mechanism doesn't care what config-editing context
    was used, unlike the commit-confirmed vendors."""
    for cmd in driver.pre_apply_commands(revert_minutes):
        device_obj.send_command(cmd)
    return device_obj.apply_configuration(config_lines)


def _apply_commit_confirmed_style(device_obj, driver, config_lines, revert_minutes):
    """Enter this driver's own config-editing context (NOT
    device_obj.enter_config_mode(), which may not match — see module
    docstring), apply config lines directly, then commit with the native
    auto-revert timer as the very last command. Does not call
    device_obj.exit_config_mode(), since that would issue the wrong
    (unconditional) commit variant for these vendors."""
    rejected = 0
    for cmd in driver.config_session_entry_commands():
        device_obj.send_command(cmd)
    for line in config_lines:
        if line.strip():
            response = device_obj.send_command(line)
            if "error" in response.lower() or "invalid" in response.lower():
                rejected += 1
    device_obj.send_command(driver.commit_command(revert_minutes))
    return rejected


def cutover_device(session, node_yaml_entry, driver, template_path, shared_dict,
                    bootstrap_ip, bootstrap_creds, final_creds,
                    revert_minutes=DEFAULT_REVERT_TIMEOUT_MINUTES,
                    confirm_timeout=DEFAULT_CONFIRM_TIMEOUT_SECONDS,
                    ssh_port=22):
    """Full per-device cutover sequence, tunneled through the jump host's
    SSH session. Returns (ok, message)."""
    name = node_yaml_entry.get("name", "?")
    new_ip = node_yaml_entry.get("management", {}).get("ip", "")
    if not new_ip:
        return False, "{}: no management.ip set in lab_config.yaml — skipped".format(name)

    try:
        adapter = _open_tunneled_shell(session, bootstrap_ip, ssh_port,
                                        bootstrap_creds["username"],
                                        bootstrap_creds["password"], timeout=10)
    except Exception as e:
        return False, "{}: could not reach bootstrap address {}: {}".format(
            name, bootstrap_ip, e)

    device_obj = driver.device_class(adapter, node_yaml_entry)
    device_obj.authenticate(bootstrap_creds)

    config_lines = render_template(template_path, node_yaml_entry, shared_dict)

    if driver.commit_command(revert_minutes) is None:
        rejected = _apply_cisco_style(device_obj, driver, config_lines, revert_minutes)
    else:
        rejected = _apply_commit_confirmed_style(device_obj, driver, config_lines, revert_minutes)

    logger.info("[{}] Applied {} line(s), {} rejected".format(name, len(config_lines), rejected))
    adapter.close()

    reachable = confirm_new_address_or_let_revert(
        session, new_ip, final_creds["username"], final_creds["password"],
        timeout_seconds=confirm_timeout, ssh_port=ssh_port)

    if not reachable:
        return False, (
            "{}: new address {} unreachable within {}s — the scheduled "
            "revert will restore the bootstrap-reachable state on its "
            "own; no further action taken".format(name, new_ip, confirm_timeout)
        )

    try:
        new_adapter = _open_tunneled_shell(session, new_ip, ssh_port,
                                            final_creds["username"],
                                            final_creds["password"], timeout=10)
    except Exception as e:
        return False, "{}: reachable during confirm poll but reconnect failed: {}".format(name, e)

    new_device_obj = driver.device_class(new_adapter, node_yaml_entry)
    new_device_obj.authenticate(final_creds)
    for cmd in driver.confirm_commands():
        new_device_obj.send_command(cmd)
    new_adapter.close()

    return True, "{}: cutover confirmed at {} ({} config line(s) rejected)".format(
        name, new_ip, rejected)
