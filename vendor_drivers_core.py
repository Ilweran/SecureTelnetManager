#!/usr/bin/env python3
"""
vendor_drivers_core.py — Polyvendor plugin registry for the real-hardware
ZTP bootstrap pipeline.

Every vendor-specific piece of the bootstrap/discovery/cutover pipeline
(pre-CLI passive identification signals, ZTP/POAP bootstrap-artifact
generation, first-touch protocol, and dead-man's-switch cutover commands)
is expressed as one VendorDriver instance registered here. Adding a new
vendor means writing one driver (plus, if its LLDP output syntax is new,
one parser function in topology_core.py) — no changes are needed to
dhcp_ztp_core.py, bootstrap_core.py, or cutover_core.py, all of which
consume this registry generically.

`vendor_key` uses the project's existing "long form" convention already
established in topology_core.py (VENDOR_NORMALIZE, PAGER_OFF, LLDP_COMMAND,
parse_lldp's dispatch): 'cisco_ios', 'juniper_junos', 'arista_eos', etc. —
not DeviceFactory's short-form manual_vendor keys ('cisco'/'juniper'/
'arista'), which exist purely as that one function's own internal mapping.

Imported by: dhcp_ztp_core.py, bootstrap_core.py, cutover_core.py,
network_devices.py (DeviceFactory registration only, see register_driver).
"""

from dataclasses import dataclass, field

from network_devices import (
    GenericNetworkDevice,
    CiscoIOSDevice,
    JuniperDevice,
    AristaDevice,
    DeviceFactory,
)


@dataclass
class BootstrapArtifact:
    """One vendor's generated day-0 ZTP/POAP bootstrap file."""
    filename: str
    content: str
    transport: str   # 'tftp' | 'http' — which server root it was written to


@dataclass
class VendorDriver:
    vendor_key: str
    device_class: type  # a GenericNetworkDevice subclass, e.g. CiscoIOSDevice
    first_touch_protocol: str   # 'ssh' | 'telnet'

    # Pre-CLI passive identification signals (best-effort — see the
    # per-driver TBD comments below; populate/correct against real DHCP
    # captures and device MAC addresses before trusting in production).
    mac_oui_prefixes: list = field(default_factory=list)
    dhcp_vendor_class_patterns: list = field(default_factory=list)

    # --- Bootstrap artifact generation ------------------------------------

    def generate_bootstrap_artifact(self, jump_host_ip, bootstrap_password,
                                     tftp_root, http_doc_root):
        """Produce this vendor's ZTP/POAP day-0 script/config.

        Returns a BootstrapArtifact. Must be overridden per-instance via
        the `artifact_generator` callable passed at construction (see
        _make_*_driver() factory functions below) rather than subclassed,
        keeping VendorDriver itself a plain data-plus-dispatch object.
        """
        return self._artifact_generator(
            jump_host_ip, bootstrap_password, tftp_root, http_doc_root
        )

    # --- Cascading-discovery relay config (per-vendor command syntax) ----

    def relay_command(self, jump_host_ip):
        """The config-mode command that points a downstream interface's
        DHCP relay/helper at the jump host, so devices at the next hop can
        reach the same central DHCP server."""
        return self._relay_command_fn(jump_host_ip)

    def remove_relay_command(self, jump_host_ip):
        """The negation of relay_command(), issued on a device's confirmed
        uplink interface once its role in the topology is known (see
        bootstrap_core.push_next_hop_relay_config)."""
        return self._remove_relay_command_fn(jump_host_ip)

    def build_uplink_relay_removal_commands(self, uplink_if, jump_host_ip):
        """Full, vendor-correct config-mode command SEQUENCE that removes
        the day-0 relay config from just the confirmed uplink interface
        (Cisco/Arista's IOS-style syntax nests the removal command inside
        an 'interface X' block; Juniper's flat hierarchy does not — each
        driver owns its own correct shape here rather than bootstrap_core.py
        assuming one)."""
        return self._uplink_relay_removal_fn(uplink_if, jump_host_ip)

    # --- Cutover / dead-man's-switch --------------------------------------

    def pre_apply_commands(self, minutes):
        """Commands issued BEFORE cutover config is applied, for
        Cisco-style drivers: arm a scheduled revert against the current,
        known-good config. Empty list for commit-confirmed-style drivers
        (Juniper/Arista) — their revert is armed as part of commit_command()
        instead."""
        return self._pre_apply_commands_fn(minutes)

    def commit_command(self, minutes):
        """For commit-confirmed-style drivers only: the single command
        that both commits the just-applied candidate config and arms its
        native auto-revert-after-N-minutes behavior (Junos 'commit
        confirmed {minutes}', EOS session-based commit-timer). Returns
        None for Cisco-style drivers, which use pre_apply_commands() +
        confirm_commands() instead."""
        return self._commit_command_fn(minutes)

    def config_session_entry_commands(self):
        """For commit-confirmed-style drivers only: the command(s) that
        enter the config-editing context commit_command() expects. Junos:
        plain 'configure'. EOS: a NAMED config session — EOS's commit-timer/
        commit-confirm mechanism is session-based and is NOT available
        under plain 'configure terminal' (which is what AristaDevice.
        enter_config_mode() uses for normal, non-cutover config pushes),
        so cutover_core.py must not reuse that method here. Not called for
        Cisco-style drivers."""
        return self._config_session_entry_fn()

    def confirm_commands(self):
        """Commands issued once the new address is confirmed reachable,
        to make the change permanent. Cisco: cancel the scheduled reload.
        Junos/EOS: issue the second confirming commit."""
        return self._confirm_commands_fn()


VENDOR_DRIVERS = {}


def register_driver(driver):
    """Register a VendorDriver and extend DeviceFactory's own detection
    coverage to match, via its existing add_vendor() classmethod
    (network_devices.py:504-509) — no DeviceFactory refactor needed, it
    was already built to be extended this way."""
    VENDOR_DRIVERS[driver.vendor_key] = driver
    DeviceFactory.add_vendor(driver.device_class)


def all_drivers():
    return list(VENDOR_DRIVERS.values())


def get_driver(vendor_key):
    return VENDOR_DRIVERS.get(vendor_key)


def get_driver_for_device(device_obj):
    """Map a DeviceFactory-detected device instance back to the
    VendorDriver that registered its class — used after active CLI-based
    detection to resume vendor-specific bootstrap/cutover behavior."""
    for driver in VENDOR_DRIVERS.values():
        if isinstance(device_obj, driver.device_class):
            return driver
    return None


def match_by_mac(mac):
    """OUI-prefix match against a MAC address string (any of the common
    'AA:BB:CC:DD:EE:FF' / 'AABB.CCDD.EEFF' / 'AABBCCDDEEFF' forms).

    Returns a list of candidate VendorDriver objects — may be empty
    (unknown OUI) or contain more than one (ambiguous/reused OUI block).
    This is a pre-CLI *hint* only; bootstrap_core.py always confirms via
    active detection once CLI access exists (see module docstring)."""
    normalized = mac.upper().replace(':', '').replace('.', '').replace('-', '')
    oui = normalized[:6]
    candidates = []
    for driver in VENDOR_DRIVERS.values():
        for prefix in driver.mac_oui_prefixes:
            prefix_normalized = prefix.upper().replace(':', '').replace('-', '')
            if oui == prefix_normalized:
                candidates.append(driver)
                break
    return candidates


# ── Cisco (IOS + IOS-XE, POAP-based) ────────────────────────────────────────

def _cisco_bootstrap_artifact(jump_host_ip, bootstrap_password, tftp_root, http_doc_root):
    # Delivery mechanism CONFIRMED against real hardware (a CSR1000v running
    # IOS-XE 16.4.1): this platform does not speak POAP at all — it uses
    # Cisco's classic IOS Auto-Install, which after a DHCP lease probes TFTP
    # for 'network-confg'/'cisconet.cfg' (hostname-mapped config, skipped
    # here — we don't know a hostname yet) and, when those aren't found,
    # falls back to the generic default-config filenames 'router-confg' /
    # 'ciscortr.cfg', fetched and applied directly with no script/API layer
    # involved at all. So this artifact is delivered as a **plain IOS
    # config file over TFTP**, not an HTTP-fetched POAP script — the
    # filename/transport below reflect that; the command payload itself
    # was *already* plain IOS config text even before this was corrected
    # (it was only mislabeled as a "POAP script"). Classic (non-XE) IOS
    # is documented to support the same Auto-Install mechanism, so this
    # is expected to work there too, but has only actually been verified
    # against IOS-XE/CSR1000v so far.
    #
    # ip helper-address is applied to every interface uniformly here,
    # because at day-0 the device cannot yet know which interface is its
    # uplink — bootstrap_core.push_next_hop_relay_config() prunes it back
    # off the confirmed uplink interface once LLDP-based discovery has run.
    #
    # Interface naming genuinely varies by platform (confirmed: CSR1000v
    # uses flat 'GigabitEthernet1'..'GigabitEthernet4', no sub-slot;
    # classic ISR-family IOS commonly uses 'GigabitEthernet0/0' sub-slot
    # style) and this is static, non-introspecting config text — it can't
    # ask the device what its real interface names are.
    #
    # CONFIRMED against real hardware: 'interface range X - Y' rejects the
    # WHOLE command (falls straight back to config-mode, cascading to
    # reject the ip helper-address line right after it too) if the END of
    # the range doesn't exist — even though the START does. A single
    # 'interface <name>' referencing a nonexistent interface, by contrast,
    # fails cleanly on its own with no effect on any other line. So this
    # emits one interface+helper-address PAIR per plausible interface
    # name across both conventions, rather than a range — every name that
    # doesn't exist on the real device is a harmless two-line no-op; every
    # one that does gets configured correctly.
    commands = [
        "crypto key generate rsa modulus 2048 label ZTP-BOOTSTRAP",
        "ip ssh version 2",
        "ip domain-name ztp.bootstrap.local",
        "username ztp-bootstrap privilege 15 secret {}".format(bootstrap_password),
        "line vty 0 4",
        " transport input ssh",
        " login local",
        "lldp run",
    ]
    for n in range(1, 9):
        commands.append("interface GigabitEthernet{}".format(n))
        commands.append(" ip helper-address {}".format(jump_host_ip))
    for n in range(0, 4):
        commands.append("interface GigabitEthernet0/{}".format(n))
        commands.append(" ip helper-address {}".format(jump_host_ip))
    content = "\n".join(commands) + "\n"
    return BootstrapArtifact(
        filename="router-confg",
        content=content,
        transport="tftp",
    )


def _cisco_relay_command(jump_host_ip):
    return "ip helper-address {}".format(jump_host_ip)


def _cisco_remove_relay_command(jump_host_ip):
    return "no ip helper-address {}".format(jump_host_ip)


def _cisco_uplink_relay_removal(uplink_if, jump_host_ip):
    return [
        "interface {}".format(uplink_if),
        " {}".format(_cisco_remove_relay_command(jump_host_ip)),
    ]


def _cisco_pre_apply_commands(minutes):
    # A scheduled 'reload in N' reverts to STARTUP-config, not a
    # running-config snapshot taken at schedule time — the save step is
    # mandatory, not optional, for "last known good" to mean anything.
    return [
        "copy running-config startup-config",
        "reload in {}".format(minutes),
    ]


def _cisco_commit_command(minutes):
    return None  # Cisco uses pre_apply_commands()/confirm_commands(), not a commit-confirmed flow.


def _cisco_confirm_commands():
    return ["reload cancel"]


def _cisco_config_session_entry():
    return ["configure terminal"]   # unused — Cisco doesn't take the commit-confirmed path


CISCO_DRIVER = VendorDriver(
    vendor_key="cisco_ios",
    device_class=CiscoIOSDevice,
    first_touch_protocol="ssh",
    # TBD — 00:00:0C is Cisco's original, widely-cited OUI block; Cisco
    # owns many more (dozens) that are NOT yet in this list. Extend against
    # the actual MAC addresses of the target hardware inventory before
    # relying on this for real triage.
    mac_oui_prefixes=["00:00:0C"],
    # TBD — exact DHCP option-60 (vendor-class-identifier) string(s) real
    # IOS/IOS-XE POAP clients send have not been verified against live
    # hardware in this session. Leave empty rather than guess; populate
    # from a real DHCPDISCOVER capture.
    dhcp_vendor_class_patterns=[],
)
CISCO_DRIVER._artifact_generator = _cisco_bootstrap_artifact
CISCO_DRIVER._relay_command_fn = _cisco_relay_command
CISCO_DRIVER._remove_relay_command_fn = _cisco_remove_relay_command
CISCO_DRIVER._pre_apply_commands_fn = _cisco_pre_apply_commands
CISCO_DRIVER._commit_command_fn = _cisco_commit_command
CISCO_DRIVER._confirm_commands_fn = _cisco_confirm_commands
CISCO_DRIVER._uplink_relay_removal_fn = _cisco_uplink_relay_removal
CISCO_DRIVER._config_session_entry_fn = _cisco_config_session_entry


# ── Juniper (Junos, ZTP-based) ──────────────────────────────────────────────

def _juniper_bootstrap_artifact(jump_host_ip, bootstrap_password, tftp_root, http_doc_root):
    # Junos ZTP most commonly fetches a config file directly (not an
    # executable script) via DHCP options 66/67 — simpler delivery model
    # than Cisco's POAP. Mechanics not verified against real/virtual
    # Junos hardware in this session — flagged as an open item.
    lines = [
        "system {",
        "    services {",
        "        ssh;",
        "    }",
        "    login {",
        "        user ztp-bootstrap {",
        "            class super-user;",
        "            authentication {",
        "                plain-text-password \"{}\";".format(bootstrap_password),
        "            }",
        "        }",
        "    }",
        "}",
        "protocols {",
        "    lldp {",
        "        interface all;",
        "    }",
        "}",
        "forwarding-options {",
        "    helpers {",
        "        bootp {",
        "            server {};".format(jump_host_ip),
        "            interface all;",
        "        }",
        "    }",
        "}",
    ]
    content = "\n".join(lines) + "\n"
    return BootstrapArtifact(
        filename="ztp_juniper_junos.conf",
        content=content,
        transport="tftp",
    )


def _juniper_relay_command(jump_host_ip):
    return "set forwarding-options helpers bootp server {}".format(jump_host_ip)


def _juniper_remove_relay_command(jump_host_ip):
    return "delete forwarding-options helpers bootp server {}".format(jump_host_ip)


def _juniper_uplink_relay_removal(uplink_if, jump_host_ip):
    # Best-effort placeholder: day-0 config applies the bootp helper via
    # "interface all;" (see _juniper_bootstrap_artifact), since the
    # uplink isn't known yet at that point. Removing relay from just the
    # uplink interface once it IS known may need a different statement
    # shape than this (e.g. replacing "interface all" with an explicit
    # list of the remaining downstream interfaces, rather than a
    # per-interface delete under an "all" wildcard). Not verified against
    # real/virtual Junos hardware — flagged in the plan's Open Items.
    return [
        "delete forwarding-options helpers bootp interface {}".format(uplink_if),
    ]


def _juniper_pre_apply_commands(minutes):
    return []  # folded into commit_command()'s native commit-confirmed


def _juniper_commit_command(minutes):
    return "commit confirmed {}".format(minutes)


def _juniper_confirm_commands():
    return ["commit"]


def _juniper_config_session_entry():
    return ["configure"]


JUNIPER_DRIVER = VendorDriver(
    vendor_key="juniper_junos",
    device_class=JuniperDevice,
    first_touch_protocol="ssh",
    # TBD — 00:05:85 is Juniper's original, widely-cited OUI block; extend
    # against the target hardware inventory's actual MAC addresses.
    mac_oui_prefixes=["00:05:85"],
    # TBD — not verified against live Junos ZTP DHCP traffic in this session.
    dhcp_vendor_class_patterns=[],
)
JUNIPER_DRIVER._artifact_generator = _juniper_bootstrap_artifact
JUNIPER_DRIVER._relay_command_fn = _juniper_relay_command
JUNIPER_DRIVER._remove_relay_command_fn = _juniper_remove_relay_command
JUNIPER_DRIVER._pre_apply_commands_fn = _juniper_pre_apply_commands
JUNIPER_DRIVER._commit_command_fn = _juniper_commit_command
JUNIPER_DRIVER._confirm_commands_fn = _juniper_confirm_commands
JUNIPER_DRIVER._uplink_relay_removal_fn = _juniper_uplink_relay_removal
JUNIPER_DRIVER._config_session_entry_fn = _juniper_config_session_entry


# ── Arista (EOS, ZTP-based) ─────────────────────────────────────────────────

def _arista_bootstrap_artifact(jump_host_ip, bootstrap_password, tftp_root, http_doc_root):
    # Aboot-executed bootstrap script. Mechanics not verified against real
    # cEOS/hardware in this session — flagged as an open item.
    commands = [
        "username ztp-bootstrap privilege 15 secret {}".format(bootstrap_password),
        "management ssh",
        " no shutdown",
        "lldp run",
        "interface Ethernet1-48",
        " ip helper-address {}".format(jump_host_ip),
    ]
    content = "\n".join(commands) + "\n"
    return BootstrapArtifact(
        filename="ztp_arista_eos.py",
        content=content,
        transport="http",
    )


def _arista_relay_command(jump_host_ip):
    return "ip helper-address {}".format(jump_host_ip)


def _arista_remove_relay_command(jump_host_ip):
    return "no ip helper-address {}".format(jump_host_ip)


def _arista_uplink_relay_removal(uplink_if, jump_host_ip):
    return [
        "interface {}".format(uplink_if),
        " {}".format(_arista_remove_relay_command(jump_host_ip)),
    ]


def _arista_pre_apply_commands(minutes):
    return []  # folded into commit_command()'s session-based commit-timer


def _arista_commit_command(minutes):
    # EOS session-based config: the actual sequence is
    # 'configure session ztp-cutover' ... config lines ... 'commit timer
    # {minutes}' — modeled here as a single marker command; cutover_core.py
    # is responsible for wrapping config_lines in the session block (see
    # config_session_entry_commands()), since that's a structural
    # difference in how config gets applied, not just a trailing commit
    # command like Junos.
    return "commit timer {}".format(minutes)


def _arista_confirm_commands():
    # Confirming a pending commit-timer session requires re-entering that
    # SAME named session and issuing a plain 'commit' — a top-level commit
    # outside the session would not reference the pending timed change.
    return ["configure session {}".format(ARISTA_CUTOVER_SESSION_NAME), "commit"]


ARISTA_CUTOVER_SESSION_NAME = "ztp-cutover"


def _arista_config_session_entry():
    # EOS's commit-timer/commit-confirm mechanism is session-based and is
    # NOT available under plain 'configure terminal' (which is what
    # AristaDevice.enter_config_mode() uses for normal, non-cutover config
    # pushes) — cutover_core.py must enter this named session instead of
    # calling that method for the commit-confirmed cutover flow.
    return ["configure session {}".format(ARISTA_CUTOVER_SESSION_NAME)]


ARISTA_DRIVER = VendorDriver(
    vendor_key="arista_eos",
    device_class=AristaDevice,
    first_touch_protocol="ssh",
    # TBD — 00:1C:73 is Arista's original, widely-cited OUI block; extend
    # against the target hardware inventory's actual MAC addresses.
    mac_oui_prefixes=["00:1C:73"],
    # TBD — not verified against live EOS ZTP DHCP traffic in this session.
    dhcp_vendor_class_patterns=[],
)
ARISTA_DRIVER._artifact_generator = _arista_bootstrap_artifact
ARISTA_DRIVER._relay_command_fn = _arista_relay_command
ARISTA_DRIVER._remove_relay_command_fn = _arista_remove_relay_command
ARISTA_DRIVER._pre_apply_commands_fn = _arista_pre_apply_commands
ARISTA_DRIVER._commit_command_fn = _arista_commit_command
ARISTA_DRIVER._confirm_commands_fn = _arista_confirm_commands
ARISTA_DRIVER._uplink_relay_removal_fn = _arista_uplink_relay_removal
ARISTA_DRIVER._config_session_entry_fn = _arista_config_session_entry


# ── Registration ─────────────────────────────────────────────────────────────

for _driver in (CISCO_DRIVER, JUNIPER_DRIVER, ARISTA_DRIVER):
    register_driver(_driver)
