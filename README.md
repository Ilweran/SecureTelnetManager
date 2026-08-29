# Elemmire

*(from Quenya* Elemmírë*, "star-jewel")*

Automated, **multi-vendor** network lab tooling for [EVE-NG](https://www.eve-ng.net/). It discovers the live topology of an EVE-NG lab, walks you through building a configuration for every device via an interactive wizard, and pushes that configuration to real device consoles over a secure SSH-tunneled Telnet session — no direct Telnet exposure required.

Cisco IOS/IOS-XE, Cisco NX-OS, Juniper Junos, and Arista EOS are all supported by the same pipeline: one topology map, one YAML config, one Jinja2 template, one deployment run, across every vendor in the lab.

---

## Table of contents

- [Why this exists](#why-this-exists)
- [Architecture](#architecture)
- [Multi-vendor support](#multi-vendor-support)
- [Requirements](#requirements)
- [Installation](#installation)
- [The three pipelines](#the-three-pipelines)
  - [1. Topology discovery](#1-topology-discovery)
    - [Syncing EVE-NG icons](#syncing-eve-ng-icons)
  - [2. Configuration wizard](#2-configuration-wizard)
  - [3. Device deployment](#3-device-deployment)
- [End-to-end walkthrough](#end-to-end-walkthrough)
- [File reference](#file-reference)
- [Security model](#security-model)
- [Testing](#testing)
- [Extending vendor support](#extending-vendor-support)

---

## Why this exists

EVE-NG labs expose each node's console as a raw Telnet port on the EVE-NG host, normally reachable only from inside the management network. Rather than opening unencrypted Telnet connections to every virtual device's CLI in the lab, this project tunnels all Telnet connections through a single SSH hop (e.g. a jump host or the EVE-NG host itself) and layers three purpose-built pipelines on top of that secure channel:

1. **See** the lab — pull real topology (API-reported links + LLDP) and render a layered diagram.
2. **Describe** the lab — an interactive wizard turns operator answers into a reusable YAML config and Jinja2 template, per vendor.
3. **Deploy** to the lab — render the template per device and push it over the secure tunnel, with per-vendor authentication, config-mode handling, and save.

Each stage is a standalone script; you can run discovery without configuring anything, or hand-write a YAML/template pair and skip the wizard entirely.

## Architecture

The project is split into three **runner scripts** (entry points) and a set of **definition modules** they import — a pattern used consistently across all three pipelines:

```
┌─────────────────────┐   ┌──────────────────────┐   ┌───────────────────────┐
│ topology_discovery.py│   │    lab_wizard.py      │   │  configure_devices.py │
│   (entry point)      │   │   (entry point)       │   │    (entry point)      │
└──────────┬───────────┘   └──────────┬────────────┘   └───────────┬────────────┘
           │ imports                  │ imports                    │ imports
           ▼                          ▼                             ▼
   topology_core.py             wizard_core.py              (uses shared modules
   (discovery, LLDP,          (LabWizard class,              below directly)
   layering, diagram)         menus, YAML/Jinja2 gen)

                    ┌─────────────────────────────────────────┐
                    │            Shared modules                │
                    │  eve_ng_api.py        — EVE-NG REST client│
                    │  SecureTelnetManager.py — SSH→Telnet tunnel│
                    │  network_devices.py   — vendor device classes│
                    │  connection_params.py — credential prompts│
                    └─────────────────────────────────────────┘
```

This split (definitions in a `*_core.py` module, orchestration in a thin runner with `main()`) is a deliberate project convention — see `CLAUDE.md` — and makes each pipeline independently testable and independently runnable.

**Shared building blocks used by all three pipelines:**

| Module | Responsibility |
|---|---|
| `eve_ng_api.py` | `EVENGApiClient` — REST client for EVE-NG: login/logout, template metadata, folder/lab listing, live node→telnet-port map, physical link topology. |
| `SecureTelnetManager.py` | `SecureTelnetManager` — opens one SSH connection to the console/jump host, then multiplexes per-device Telnet sessions over `direct-tcpip` SSH channels (no raw Telnet ever leaves the tunnel). |
| `network_devices.py` | `DeviceFactory` and per-vendor device classes (`CiscoIOSDevice`, `JuniperDevice`, `AristaDevice`) — vendor detection, authentication, config-mode handling, command application. |
| `connection_params.py` | `ConnectionParameters` — interactive, validated prompting for SSH console-server credentials, EVE-NG API credentials, and device CLI credentials (with support for blank/default creds on freshly-booted devices). |

## Multi-vendor support

Vendor awareness is threaded through every stage of the pipeline, not bolted on at the end:

- **Discovery** classifies each node's vendor from its EVE-NG template ID (`TEMPLATE_VENDOR_MAP` in `wizard_core.py`) and image filename, and parses LLDP neighbor output with a **vendor-specific parser** (`_parse_lldp_cisco`, `_parse_lldp_arista`, `_parse_lldp_juniper` in `topology_core.py`), selected automatically per device.
- **The wizard** generates vendor-appropriate config blocks — VLANs, spanning-tree, NTP, port-channels/LACP, vPC, routing (OSPF/OSPFv3/IS-IS/EIGRP/BGP) — rendered differently per vendor into a single shared Jinja2 template (`lab_template.j2`), gated by `{% if device.vendor == '...' %}` blocks per vendor.
- **Deployment** connects to each device without assuming its vendor: `DeviceFactory.detect_and_create()` scores the device against prompt patterns, `show version`/`show inventory` output, and vendor-specific error message styles, picking the best-confidence match (or honoring a manual override derived from the wizard's own YAML).
- **Per-vendor device classes** encapsulate the differences that make Telnet automation fragile — Cisco's `enable` + `configure terminal` + `write memory`, Juniper's `configure` + `commit and-quit`, Arista's `enable` + `configure terminal` + `copy running-config startup-config` — behind one common interface (`authenticate`, `enter_config_mode`, `apply_configuration`, `exit_config_mode`).

Currently supported vendors: **Cisco IOS / IOS-XE / NX-OS**, **Juniper Junos**, **Arista EOS**. New vendors are added by subclassing `GenericNetworkDevice` (see [Extending vendor support](#extending-vendor-support)) — no changes to the discovery or deployment runners are required.

## Requirements

- Python 3.7+
- SSH access to a console/jump host that can reach each device's Telnet console port (typically the EVE-NG host itself, since EVE-NG exposes node consoles as local Telnet ports)
- REST API access to the EVE-NG server (used to resolve live per-node Telnet ports and — for discovery — physical link topology)
- Python packages (see `requirements.txt`):

  ```
  paramiko>=3.0.0
  jinja2>=3.1.0
  pyyaml>=6.0
  requests>=2.31.0
  networkx>=2.6,<3.0
  matplotlib>=3.5.0,<3.6.0
  svglib>=1.5.0
  reportlab>=3.6.0,<4.0.0
  ```

  The `networkx`/`matplotlib`/`reportlab` upper bounds keep this installable on Python 3.7 — `networkx>=3.0`, `matplotlib>=3.6`, and `reportlab>=4.0` all require Python 3.8+. On Python 3.8+ these caps can be relaxed. `svglib`/`reportlab` rasterize EVE-NG's SVG-format device icons (many EVE-NG servers assign SVG as the default per-node icon) for the topology diagram.

## Installation

```bash
git clone <repo-url>
cd Elemmire
pip3 install -r requirements.txt
```

> Always use `pip3` (not `pip`) in this project — see `CLAUDE.md`.

## The three pipelines

### 1. Topology discovery

**Script:** `topology_discovery.py` (entry point) → `topology_core.py` (logic)

Produces a rendered diagram of the actual lab topology using two independent evidence sources, merged into one graph:

1. **EVE-NG API links** — the physical cabling as drawn in the EVE-NG topology editor (`fetch_interface_topology`, backed by `EVENGApiClient.get_lab_links` / node interface data).
2. **Live LLDP discovery** — for every configurable node, the script connects over the SSH→Telnet tunnel, disables paging, runs the vendor-appropriate LLDP command (`show lldp neighbors detail` for Cisco/Arista, `show lldp neighbors` for Junos), and parses the neighbor table with the matching vendor parser.

The merged graph is then:

- **Layer-classified** (`classify_layers`) — nodes are labeled `core`/`distribution`/`access` by hostname pattern first (e.g. `sp1`, `spine`, `core`, `ds1`, `dist`, `agg`, `leaf`, `access`, `sw1`), falling back to a node-degree heuristic when no names match, so the diagram still produces a sensible hierarchy for arbitrarily-named labs.
- **Laid out** (`compute_layout`) into horizontal rows — Core/Spine at the top, Access/Leaf at the bottom — and evenly spaced within each row.
- **Rendered** (`render_diagram`) to a timestamped JPEG (`topology_<lab-name>_<timestamp>.jpg`) using `networkx` + `matplotlib`, with each device drawn as its EVE-NG device icon (vendor + type specific) on a colored layer halo. The graph is a `MultiGraph` so parallel links between the same two devices (e.g. a port-channel's member links) each render as their own straight line, offset slightly apart rather than collapsing into one; each link's two interface labels are anchored to their own endpoint (not centered on the line), so which interface belongs to which device stays unambiguous even on steep diagonal links.

**Run it:**

```bash
python3 topology_discovery.py
```

You'll be prompted for:
1. SSH console-server credentials (host/port/user/password)
2. EVE-NG API credentials
3. The target lab, chosen from a live-fetched list of labs on the server
4. Device CLI credentials (optional — blank is valid for freshly-booted devices)

Output: a JPEG diagram in the project root plus a full run log to stdout (link sources, LLDP results per device, detected layers).

**Device icons:** the diagram uses EVE-NG's own per-device icons (PNG or SVG — many EVE-NG servers default newer templates to their SVG "2D" icon set, e.g. Arista/Linux nodes) — matched first by EVE-NG's own `icon` field for that node, then by vendor/device-type (see `ICON_FALLBACK_MAP` in `topology_core.py`) — whenever a local icon cache exists at `assets/eve_icons/`. SVG icons are rasterized on the fly via `svglib`/`reportlab` (`rasterize_svg` in `topology_core.py`) and cached per render — including icons that embed a *nested* SVG image (e.g. the Tux badge on `Server-2D-Linux-S.svg`), which `svglib` can't rasterize directly; `_inline_nested_svg_data_uris` pre-converts each such embed to a plain PNG data URI first so it renders correctly instead of silently vanishing. Run `python3 fetch_icons.py` once per EVE-NG server to populate the cache (see [Syncing EVE-NG icons](#syncing-eve-ng-icons) below). If the cache is missing, a specific node's icon can't be resolved, or its file can't be read (unsupported format, missing `svglib`/`reportlab` for an SVG), that node falls back cleanly to the original colored-dot rendering — topology discovery works fine even before icons are synced.

#### Syncing EVE-NG icons

**Script:** `fetch_icons.py` (entry point) → `icon_fetch_core.py` (logic)

Mirrors EVE-NG's built-in device icon set into `assets/eve_icons/` locally, over SFTP (via the `paramiko` dependency already required by this project — no new package). It confirms the remote icons directory by listing the host rather than assuming a path (tries `/opt/unetlab/html/images/icons`, then `/opt/ovf/html/images/icons`, then prompts for a manual path if neither exists).

```bash
python3 fetch_icons.py
```

You'll be prompted once for SSH credentials to the EVE-NG server — the same prompts as topology discovery's step 1 (`ConnectionParameters.get_ssh_parameters()`). Re-run it any time the EVE-NG server's icon set changes, or after a fresh clone of this repo — `assets/eve_icons/` is gitignored, since it mirrors third-party EVE-NG UI assets rather than project source.

### 2. Configuration wizard

**Script:** `lab_wizard.py` (entry point) → `wizard_core.py` (`LabWizard` class and helpers)

An interactive, menu-driven wizard that turns operator input into two reusable artifacts:

- **`lab_config.yaml`** — structured data: the lab path, group-wide *shared* parameters, and a per-device list of parameters.
- **`lab_template.j2`** — a single Jinja2 template containing one `{% if device.vendor == ... %}` block per vendor present in the lab, rendered later as `template.render(device=<device_dict>, shared=<shared_dict>)`.

**Wizard flow** (`main()` in `lab_wizard.py`):

```
connect → fetch_template_metadata → select_lab → discover_nodes
   → run_shared_wizard   (group-wide settings)
   → run_device_wizard   (per-device settings)
   → review_and_save_yaml
   → review_and_save_template
   → disconnect
```

**Shared parameters** (apply to every device, or to a named subset via *VLAN groups*):
- IP domain name / `ip domain-lookup` toggle
- NTP servers + source interface
- VLANs — global, or scoped to a "distribution block" (a named group of devices)
- Spanning-tree mode
- VTP mode/domain
- vPC domains (Cisco NX-OS)
- Unused-port parking (access VLAN, port range, shutdown, description)

**Per-device parameters** (`_configure_device`):
- Hostname, Loopback0 address
- Extra (device-specific) VLANs
- Port-channels with LACP member interfaces
- vPC role priority / peer-link / keepalive interfaces
- Routing protocol — OSPF, OSPFv3, IS-IS, EIGRP, or BGP, each with protocol-specific prompts (`_collect_ospf`, `_collect_ospfv3`, `_collect_isis`, `_collect_eigrp`, `_collect_bgp`)

Vendor for each node is inferred automatically (`infer_vendor_type`) from the EVE-NG template ID and image filename, so the wizard only prompts for options that are actually valid for that device.

**Run it:**

```bash
python3 lab_wizard.py
```

You'll be prompted for the EVE-NG API username/password, then walked through lab selection, node discovery, the shared-parameter menu, and a per-device menu for every configurable node. At the end you review and confirm before `lab_config.yaml` and `lab_template.j2` are written to disk (and can optionally be reviewed/edited before use — both are plain text).

### 3. Device deployment

**Script:** `configure_devices.py`

Reads the wizard's YAML + template pair, resolves each device's **live** Telnet port from the EVE-NG API (labs get new ports on every start), renders the template per device, and pushes the result over the SSH-tunneled Telnet session — sequentially, one device at a time, with a short delay between devices.

**Run it:**

```bash
python3 configure_devices.py <device-limit> [yaml-file] [template-file]
```

| Argument | Meaning |
|---|---|
| `device-limit` | `all`, or a comma-separated list of device names (e.g. `SW1,SW2,SW3`) — matched against the `name` field in the YAML |
| `yaml-file` | Optional path to the config YAML. Default: `lab_config.yaml` next to the script |
| `template-file` | Optional path to the Jinja2 template. Default: `lab_template.j2` next to the script |

Examples:

```bash
# Configure every device in lab_config.yaml
python3 configure_devices.py all

# Configure only two devices
python3 configure_devices.py SPINE1,SPINE2

# Use an alternate YAML/template pair
python3 configure_devices.py all my_lab.yaml my_template.j2
```

**What happens per device** (`configure_single_device`):
1. Open a Telnet channel over the existing SSH tunnel for the device's resolved TCP port.
2. Detect (or apply the wizard-known) vendor via `DeviceFactory.detect_and_create`.
3. Authenticate, then read version/hostname/model info.
4. Render the Jinja2 template with that device's dict + the shared dict, dropping blank lines.
5. Enter config mode, send each line, watch the response for `error`/`invalid` (vendor-dependent CLI error phrasing), exit config mode, and save (`write memory` / `commit and-quit` / `copy running-config startup-config`, per vendor).

**Output:** a per-device pass/fail/partial summary table, plus a full timestamped log under `logs/configure_<timestamp>.log` (also mirrored to stdout) recording every command sent and every rejection.

Exit code is `0` only if every device configured cleanly with zero rejected lines — convenient for CI/scripted runs.

## End-to-end walkthrough

```bash
# 1. See what's actually in the lab
python3 topology_discovery.py
#   -> topology_<lab>_<timestamp>.jpg

# 2. Describe the desired configuration
python3 lab_wizard.py
#   -> lab_config.yaml, lab_template.j2

# 3. Push it to the devices
python3 configure_devices.py all
#   -> logs/configure_<timestamp>.log, pass/fail summary
```

Because the wizard's output is plain YAML + Jinja2, you can also hand-edit `lab_config.yaml` (e.g. bulk-adjust an IP range) or `lab_template.j2` (e.g. add a config line for every device of a vendor) between steps 2 and 3 without re-running the wizard.

## File reference

| File | Role |
|---|---|
| `topology_discovery.py` | Entry point — topology discovery pipeline |
| `topology_core.py` | Definitions — lab/node/link fetch, LLDP parsing, layer classification, icon resolution, diagram rendering |
| `fetch_icons.py` | Entry point — mirrors EVE-NG's device icon set locally |
| `icon_fetch_core.py` | Definitions — remote icons directory discovery, recursive SFTP download |
| `lab_wizard.py` | Entry point — configuration wizard |
| `wizard_core.py` | Definitions — `LabWizard` class, vendor inference, YAML/Jinja2 generation, all interactive menus |
| `configure_devices.py` | Entry point *and* definitions — device deployment pipeline (self-contained by design) |
| `eve_ng_api.py` | `EVENGApiClient` — EVE-NG REST API wrapper |
| `SecureTelnetManager.py` | `SecureTelnetManager` — SSH-tunneled Telnet session manager |
| `network_devices.py` | `DeviceFactory` + vendor device classes (Cisco IOS, Juniper Junos, Arista EOS) |
| `connection_params.py` | `ConnectionParameters` — credential collection and validation |
| `lab_config.yaml` | Wizard-generated device/shared configuration data (example/working copy; gitignored) |
| `lab_template.j2` | Wizard-generated multi-vendor Jinja2 config template (example/working copy; gitignored) |
| `config_templates/` | Reference/legacy template and host-data examples (`template_R.j2`, `hosts.csv`) |
| `tests.py` | Unit test suite |
| `logs/` | Per-run deployment logs (gitignored) |
| `assets/eve_icons/` | Local mirror of EVE-NG's device icon PNGs (gitignored; populate via `fetch_icons.py`) |

## Security model

- **No direct Telnet exposure.** Every device console session is a `direct-tcpip` channel opened inside one authenticated SSH connection (`SecureTelnetManager.connect_via_ssh` / `get_telnet_connection`) — Telnet traffic never touches the network outside that tunnel.
- **Passwords are never echoed or persisted** — all credential prompts use `getpass` (`ConnectionParameters`), with a visible-input fallback only if the terminal doesn't support hidden input, and nothing is written to disk by the credential layer.
- **TLS verification is intentionally relaxed for the EVE-NG API client** (`session.verify = False` in `eve_ng_api.py`) to accommodate EVE-NG's typical self-signed certificate on a lab/management network; do not point this client at an EVE-NG instance over an untrusted network path.
- `lab_config.yaml` and `lab_template.j2` are gitignored by default since they can encode lab-specific IP plans and routing details — treat generated copies as working files, not something to commit, unless you've deliberately reviewed and sanitized them as reference material (as `config_templates/` does).

## Testing

```bash
python3 tests.py
# or
python3 -m unittest tests -v
```

The suite covers Telnet-port URL parsing, all three vendor LLDP parsers and their dispatch, API-topology graph building, layer classification (including the degree-heuristic fallback), layout computation, device-limit filtering, multi-vendor VLAN/VLAN-group template rendering, and icon-resolution priority logic (EVE-NG-provided icon vs. vendor/device-type fallback vs. graceful no-icon degradation).

## Extending vendor support

To add a new vendor to the deployment pipeline:

1. In `network_devices.py`, subclass `GenericNetworkDevice` and implement `authenticate`, `enter_config_mode`, `exit_config_mode`, `detect_version_info`, and `get_detection_score` (used by `DeviceFactory`'s confidence-scoring auto-detection).
2. Register the class in `DeviceFactory.SUPPORTED_VENDORS` (or call `DeviceFactory.add_vendor(...)` at runtime).
3. Add the vendor to `VENDOR_NORMALIZE` in `configure_devices.py` and `topology_core.py` so wizard vendor strings map to the new `DeviceFactory` keyword.

To add wizard/template support for that vendor:

1. Add its EVE-NG template IDs to `TEMPLATE_VENDOR_MAP` in `wizard_core.py`.
2. Add a `{% if device.vendor == '...' %} ... {% endif %}` block to `lab_template.j2` covering the config lines the wizard should be able to generate for it.
3. If LLDP-based topology discovery should work for it too, add a vendor-specific parser in `topology_core.py` (see `_parse_lldp_cisco` / `_parse_lldp_arista` / `_parse_lldp_juniper`) and register it in `parse_lldp`'s dispatch and `LLDP_COMMAND` / `PAGER_OFF`.
