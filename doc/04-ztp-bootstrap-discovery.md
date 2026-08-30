# Elemmire — Polyvendor ZTP Bootstrap & Discovery Pipeline

**Scripts covered:** `bootstrap_discovery.py` (entry point), `bootstrap_core.py` (definitions), `dhcp_ztp_server.py` / `dhcp_ztp_core.py` (jump-host DHCP/TFTP/HTTP service), `vendor_drivers_core.py` (the polyvendor plugin registry), `jump_host_session.py` (SSH execution layer), `lab_wizard_bootstrap.py` (wizard entry point for this pipeline), `cutover.py` / `cutover_core.py` (final addressing cutover). Also touches `network_devices.py` (`SSHShellAdapter`, `open_ssh_shell`) and `wizard_core.py` (the management/SSH device-config block) — both covered fully in [Guide 3](03-device-deployment.md) and [Guide 2](02-configuration-wizard.md) respectively; this guide covers only the additions made for this pipeline.

This guide explains the design behind discovering and bootstrapping a **real, physically-modeled network behind a Unix jump host**, starting from completely unconfigured, factory-default hardware — no EVE-NG API, no known console ports, no prior addressing, and no assumption about which vendor a given device even is. It covers: the plugin/registry pattern that makes the pipeline polyvendor and extensible, the two-phase vendor-identification algorithm, the cascading-DHCP topology-discovery design (and a real correction made mid-implementation), the SSH-tunneling execution model, and the two dead-man's-switch cutover flows.

---

## 1. Why this is seven files, not two

Every prior pipeline in this project is one runner + one definitions module. This one isn't, and the reason is structural, not accidental: the pipeline genuinely has several independent concerns that each deserve their own module, each reusable on its own terms —

- **`vendor_drivers_core.py`** — the polyvendor plugin registry (§2). Every other module in this pipeline consumes it; it consumes nothing pipeline-specific itself.
- **`jump_host_session.py`** — the SSH execution layer (§5). A generic "run commands / write files / tunnel connections on a remote host" capability, useful independent of ZTP specifically.
- **`dhcp_ztp_core.py` / `dhcp_ztp_server.py`** — the DHCP/TFTP/HTTP bootstrap service (§4).
- **`bootstrap_core.py` / `bootstrap_discovery.py`** — the cascading discovery loop (§4) that ties the above two together.
- **`lab_wizard_bootstrap.py`** — a thin adapter that lets the *existing* `lab_wizard.py`/`wizard_core.py` machinery run without an EVE-NG server (§6).
- **`cutover_core.py` / `cutover.py`** — the dead-man's-switch final-addressing step (§7).

Each pair still follows this project's runner/definitions split per `CLAUDE.md`; there are just more *pairs*, because there are more genuinely independent pieces of new functionality than in any prior pipeline.

---

## 2. Polyvendor support: a registry of `VendorDriver` plugins, not a vendor `if`-chain

The starting requirement was explicit: this pipeline had to work across vendors, and adding a new one later shouldn't mean touching the discovery loop, the DHCP config generator, or the cutover logic. The shape that satisfies that is a **plugin registry** — a pattern you'll recognize from things like `pytest` plugins or Flask extensions: a central dict of objects conforming to one interface, and every piece of orchestration code iterates the dict instead of naming vendors directly.

```python
@dataclass
class VendorDriver:
    vendor_key: str
    device_class: type              # a GenericNetworkDevice subclass (see Guide 3 §2a)
    first_touch_protocol: str       # 'ssh' | 'telnet'
    mac_oui_prefixes: list = field(default_factory=list)
    dhcp_vendor_class_patterns: list = field(default_factory=list)

VENDOR_DRIVERS = {}

def register_driver(driver):
    VENDOR_DRIVERS[driver.vendor_key] = driver
    DeviceFactory.add_vendor(driver.device_class)
```

`register_driver()`'s second line is worth pausing on. The plan for this pipeline originally called for refactoring `DeviceFactory` (Guide 3 §2b/§3) to be registry-driven, on the assumption its `SUPPORTED_VENDORS` list was hardcoded. It wasn't — `DeviceFactory.add_vendor()` already existed as a dynamic-extension classmethod, unused by any other pipeline (every other caller passes `manual_vendor` and never needs auto-detection to know about a new class). One line calling that existing method turns registration into the single point that extends *both* DHCP-time matching (§3) *and* active CLI-based detection (§3) — no `DeviceFactory` changes needed at all. This is worth internalizing as a general lesson: before designing a refactor to make something "extensible," check whether an extension point already exists and is simply unused.

Everything vendor-specific in this pipeline hangs off a `VendorDriver` instance, not off scattered `if vendor == 'cisco_ios'` branches:

- `generate_bootstrap_artifact()` — the day-0 ZTP/POAP script/config (§4).
- `build_uplink_relay_removal_commands()` — the vendor-correct command *sequence* for pruning day-0 relay config (§4); Cisco/Arista nest inside `interface X`, Juniper's flat `set`/`delete` hierarchy doesn't.
- `pre_apply_commands()` / `commit_command()` / `confirm_commands()` / `config_session_entry_commands()` — the cutover dead-man's-switch (§7).

Each driver owns its own implementation of these as small module-level functions, assigned onto the dataclass instance after construction (`CISCO_DRIVER._artifact_generator = _cisco_bootstrap_artifact`, etc.) rather than via subclassing — keeping `VendorDriver` itself a plain data-plus-dispatch object, and keeping each vendor's logic co-located as a block of functions in one file rather than scattered across a class hierarchy. Three drivers ship today (`CISCO_DRIVER`, `JUNIPER_DRIVER`, `ARISTA_DRIVER`) — chosen because the project already had working `GenericNetworkDevice` subclasses and LLDP parsers (Guide 1 §2b) for exactly these three, so the new work here is bootstrap identification/provisioning, not CLI automation. See §8 for what adding a fourth actually involves.

---

## 3. Two-phase vendor identification

A device cannot be actively fingerprinted (Guide 3 §3's `show version`/prompt-pattern scoring) before it has *any* CLI access — and which day-0 script to hand it via DHCP has to be decided per-vendor, before that access exists. This is the same "resolve a value that could come from multiple sources, in priority order, without assuming any one is complete" shape as `resolve_icon_path` (Guide 1 §6a) and `find_remote_icons_dir` (Guide 1 §7) — but split across two distinct connection states instead of one function's fallback chain.

**Phase 1 — pre-CLI passive triage**, entirely for the purpose of picking a DHCP bootfile: each driver's `mac_oui_prefixes` and `dhcp_vendor_class_patterns` become `dnsmasq` tag-match rules (§4). `match_by_mac()` normalizes a MAC into a bare 6-hex-digit OUI regardless of which of the four common textual forms it arrived in (`AA:BB:CC:...`, `AA-BB-CC-...`, `AABB.CCDD...`, or no separators at all) before comparing:

```python
def match_by_mac(mac):
    normalized = mac.upper().replace(':', '').replace('.', '').replace('-', '')
    oui = normalized[:6]
    return [driver for driver in VENDOR_DRIVERS.values()
            if any(oui == p.upper().replace(':', '').replace('-', '')
                   for p in driver.mac_oui_prefixes)]
```

This is explicitly a *hint*, not a decision — the OUI tables shipped are a small, honestly-labeled starting set (each driver's `mac_oui_prefixes` comment says exactly which single well-documented block is included and that it needs extending against real hardware inventory), and OUI blocks can legitimately be ambiguous or shared (contract manufacturers).

**Phase 2 — post-CLI active confirmation**: once the matched driver's day-0 artifact has run and first CLI access exists, `bootstrap_core.wait_and_bootstrap_hop()` calls `DeviceFactory.detect_and_create(adapter, {})` with **no** `manual_vendor` — deliberately the opposite of every other pipeline's usage (Guide 3 §2b notes `manual_vendor` is used "in practice on every real deployment" elsewhere, precisely because those pipelines already know the vendor from EVE-NG metadata). Here, nothing is known yet, so the full three-signal scoring engine (Guide 3 §3) actually runs for the first time in this codebase. `vendor_drivers_core.get_driver_for_device()` then maps the resulting instance back to its driver via `isinstance`:

```python
def get_driver_for_device(device_obj):
    for driver in VENDOR_DRIVERS.values():
        if isinstance(device_obj, driver.device_class):
            return driver
    return None
```

If the two phases disagree, Phase 2 wins — it inspected real device output, Phase 1 only guessed from a MAC prefix — and the disagreement is logged rather than silently ignored. If Phase 2 matches no registered driver at all, the device is marked `UNIDENTIFIED` (a sentinel object, not `None` — see §4 for why the distinction matters) and discovery moves on to the next lease rather than aborting.

---

## 4. Cascading discovery: DHCP relay as a fabric-bootstrap mechanism, and a design correction

The core problem this pipeline solves: reach and identify devices that have **no address at all yet**, behind a jump host, with no separate out-of-band management network — bootstrap traffic has to ride the same in-band links whose topology is being discovered, the same way Cisco ACI bootstraps leaf/spine switches over the fabric ports themselves.

### 4a. One DHCP pool per hop-distance (rejected) vs. one pool per parent device (shipped)

The very first version of this design (visible in this file's own plan history) allocated one DHCP pool per **hop-distance** — a single shared subnet for "everything two hops from the jump host," regardless of how many parent devices sit at that depth. It's an intuitive first cut, and it's wrong the moment a topology fans out: two different hop-1 devices relaying their own children into the *same* shared hop-2 subnet would need the jump host to route that one subnet through two different next-hops simultaneously, which isn't something IP routing can express.

The fix keys pools per **discovered non-leaf device** instead, tracked as a breadth-first work queue of `(pool, parent_node)` pairs:

```python
work_queue = deque()
work_queue.append((pool0, None))

while work_queue and next_pool_index <= max_pools:
    pool, parent_node = work_queue.popleft()
    while True:
        result, device_obj, driver, known_leases = wait_and_bootstrap_hop(
            session, pool, known_leases, pool.hop_index, ...)
        if result is None:
            break                      # nothing more behind this parent
        if result is UNIDENTIFIED:
            continue                   # keep waiting on the SAME pool
        ...
        if has_downstream:
            child_pool = _build_child_pool(next_pool_index, base_network, child_prefix_len, node.mgmt_ip)
            pools = dhcp_ztp_core.add_hop_pool(session, pools, child_pool, ...)
            work_queue.append((child_pool, node))
```

This costs nothing extra in complexity — same functions, a queue instead of a counter — and it's worth noticing *why* it's correct: the actual topology graph (`all_nodes`/`lldp_results`, fed straight into `build_graph()` from Guide 1 §4 completely unmodified) is built entirely from **LLDP truth**, never from which DHCP pool a device's lease happened to come from. Reassigning pool structure only changes routing/DHCP bookkeeping, not what the discovered topology *is*. That separation — one data path establishes ground truth, a completely independent bookkeeping structure only has to be *consistent*, not authoritative — is what made this fixable without touching LLDP parsing, graph construction, or classification at all.

`UNIDENTIFIED` as a sentinel rather than reusing `None` matters here too: `None` means "the lease-wait itself timed out, nothing more is coming from this parent, move to the next pool in the queue"; `UNIDENTIFIED` means "a device *did* show up but we couldn't place it, keep polling this same pool for whatever comes next." Collapsing those into one falsy value would make an unidentified device silently truncate discovery of everything behind it.

### 4b. Day-0 config that can't yet know its own topology role

Every driver's `generate_bootstrap_artifact()` applies its DHCP-relay/helper command to **every** interface uniformly (`ip helper-address <jump_host_ip>` on every interface for the IOS-style drivers, `forwarding-options helpers bootp { interface all; }` for Juniper) — deliberately, because at day-0 the device cannot know which of its interfaces faces the jump host versus a future downstream neighbor; that's exactly what LLDP-based discovery determines *after* first CLI access exists. `bootstrap_core.classify_uplink()` (a pure function, extracted specifically to be unit-testable without any device I/O — see §9) then does the actual role assignment once LLDP data is available:

```python
def classify_uplink(neighbors, parent_name):
    uplink_if = None
    if parent_name is not None:
        for local_if, remote_name, _remote_if in neighbors:
            if remote_name == parent_name:
                uplink_if = local_if
                break
    seen = set()
    downstream_ifs = [local_if for local_if, _rn, _ri in neighbors
                       if local_if != uplink_if and not (local_if in seen or seen.add(local_if))]
    return uplink_if, downstream_ifs
```

A hop-0 device's jump-host-facing link needs no special-casing at all: the jump host doesn't speak LLDP, so that interface simply never appears in `neighbors` in the first place — it's neither uplink nor downstream, and is left exactly as the day-0 script configured it. `push_next_hop_relay_config()` then issues each driver's `build_uplink_relay_removal_commands()` only against the confirmed uplink, pruning the day-0 config down to correctness without ever having needed to guess right the first time.

---

## 5. The execution model: everything runs from the workstation, tunneled through one SSH session

The first implementation pass of `dhcp_ztp_core.py`/`bootstrap_core.py` wrote plain local `open()` calls and local `subprocess.run(['systemctl', ...])`/`['ip', 'route', ...]`, on the assumption this pipeline's own Python process would run *on* the jump host. That's inconsistent with every other pipeline in this project — `topology_discovery.py`, `configure_devices.py` (Guide 1, Guide 3) both run from the **operator's own workstation** and reach their target host over one SSH session. It also has a direct, unavoidable consequence once you follow it through: real devices here are reachable only from the jump host's own network, not from the workstation directly — that's the entire reason a jump host exists — so first-touch device probing and cutover SSH sessions can't connect directly from the workstation either.

`jump_host_session.py`'s `JumpHostSession` generalizes the tunnel-through-one-SSH-session idea Guide 3 §7 already documents for `SecureTelnetManager`, but for a broader need: remote command execution and SFTP file transfer, not just a Telnet-shaped tunnel to one fixed host. It's kept as a *separate* class rather than added to `SecureTelnetManager.py`, which stays exactly as it is — a deliberate, previously-made project decision, and accurate to its own narrower purpose (SSH→Telnet-console-tunnel only).

**Tunneling a full SSH session inside another SSH session** — needed so device connections (§3, §7) can reach hosts only the jump host can route to — extends the same `direct-tcpip` primitive Guide 3 §7 explains, but nested one level deeper: instead of wrapping a bare `telnetlib.Telnet()` around the tunneled channel, `network_devices.open_ssh_shell()` gained an optional `sock=` parameter forwarded straight to `paramiko.SSHClient.connect()`:

```python
def open_first_touch_connection(session, ip, protocol, username, password, ...):
    if protocol == "ssh":
        channel = session.open_direct_tcp_channel(ip, ssh_port)
        return open_ssh_shell(ip, ssh_port, username, password=password, sock=channel)
```

`paramiko.SSHClient.connect(sock=...)` accepts anything socket-shaped in place of opening its own TCP connection — the same duck-typing contract Guide 3 §7 describes for `telnetlib.Telnet.sock`, reused here one layer up the stack: a full second SSH handshake runs *inside* the bytes already flowing through the first SSH connection's tunneled channel, with paramiko itself never aware the "socket" it's talking to isn't a real one.

Every jump-host-touching function in `dhcp_ztp_core.py` (`write_and_reload`, `parse_leases`/`wait_for_new_lease`, `start_http_server`/`stop_http_server`, `generate_all_artifacts`) takes a `session` parameter and does its work via `session.write_file()`/`session.read_file()` (SFTP) or `session.run_command()` (SSH exec) instead of local I/O. `start_background_process()` launches the HTTP artifact server as a detached remote process the only way that's possible over a non-interactive SSH exec channel — `nohup <command> > /dev/null 2>&1 & echo $! > <pid_file>` — recording the remote PID in a file specifically because there's no local `subprocess.Popen` handle to hold onto once the command is running on a different machine entirely.

`dnsmasq` is, as a direct consequence, a **jump-host-only** system-package requirement — nothing in `requirements.txt` changed; the workstation running these scripts needs only `paramiko` (already a dependency, per Guide 1 §7) for all of this.

---

## 6. Reusing the wizard without EVE-NG: `lab_wizard_bootstrap.py`

`wizard_core.py`'s `LabWizard` class (Guide 2) turned out to already be fully protocol-agnostic in its per-device/shared-parameter/YAML-generation logic — `_configure_device`, `run_shared_wizard`, `review_and_save_yaml`, all confirmed to touch nothing but local state and `input()`. What isn't reusable as-is is `lab_wizard.py`'s own `main()`, which is hardwired to an EVE-NG server: `wizard.connect()`, `wizard.select_lab()`, `wizard.discover_nodes()` are all live EVE-NG REST calls with no bypass. Discovered only once this pipeline's `bootstrap_discovery.py` had already produced a device list with nowhere to feed it — a good example of why "the class doesn't need to change" and "the pipeline works end-to-end" are different claims that both need checking.

The fix is a second entry point, not a `wizard_core.py` change: `lab_wizard_bootstrap.py` populates `LabWizard.configurable_nodes` directly from `bootstrap_addresses.yaml`, in exactly the dict shape `discover_nodes()` would have produced (`name`/`vendor`/`device_type`, with `node_id`/`telnet_port`/`template`/`image` as inert `None`/`''` placeholders that only ever mattered for EVE-NG-specific display), then calls the same four methods `lab_wizard.py` would have, skipping only the three EVE-NG-only calls:

```python
wizard = LabWizard("real-hardware-bootstrap")
wizard.configurable_nodes = load_bootstrap_nodes(addresses_path)
wizard.run_shared_wizard()
wizard.run_device_wizard()
wizard.review_and_save_yaml()
wizard.review_and_save_template()
```

No network call happens anywhere in this flow — confirmed directly (§9), since `EVENGApiClient.__init__` (constructed internally by `LabWizard.__init__`) only builds a `requests.Session` and a base URL string, doing no I/O until a method that actually calls out is invoked, none of which are on this path.

---

## 7. Dead-man's-switch cutover: two genuinely different flows, one dispatch signal

Moving a device from its temporary bootstrap address to its final operator-assigned one is the one step in this pipeline where a wrong config can strand the device permanently — the new address is being applied over the *same* connection used to apply it. The safety net has to survive exactly the failure mode it exists to catch: losing reachability the instant the address changes.

Two mechanically different vendor mechanisms end up expressing the same idea, and `VendorDriver.commit_command()` returning `None` versus a command string **is** the dispatch signal — no separate boolean flag needed, since the presence of a commit-confirmed command already tells you which flow applies:

```python
if driver.commit_command(revert_minutes) is None:
    rejected = _apply_cisco_style(device_obj, driver, config_lines, revert_minutes)
else:
    rejected = _apply_commit_confirmed_style(device_obj, driver, config_lines, revert_minutes)
```

**Cisco-style** (`_apply_cisco_style`): arm the revert *before* touching anything —

```python
def _apply_cisco_style(device_obj, driver, config_lines, revert_minutes):
    for cmd in driver.pre_apply_commands(revert_minutes):   # save + 'reload in N'
        device_obj.send_command(cmd)
    return device_obj.apply_configuration(config_lines)     # Guide 3 §2a/§4, reused verbatim
```

`pre_apply_commands()` issues `copy running-config startup-config` *before* `reload in <minutes>` — not optional ordering. A scheduled reload restores whatever is currently saved as *startup*-config, not a snapshot of running-config taken at schedule time; skip the save and "last known good" silently means "whatever was saved hours or days ago," not "the state that was actually working a moment ago."

**Commit-confirmed-style** (`_apply_commit_confirmed_style`, Juniper and Arista): these platforms have a *native* mechanism that's architecturally cleaner than Cisco's arm-then-cancel workaround — the candidate config and its own auto-revert timer are committed in one atomic step. This can't reuse `apply_configuration()`/`enter_config_mode()` at all, for two independent reasons the code separates explicitly: it must send its own commit variant as the final command instead of whatever `exit_config_mode()` would send unconditionally (Juniper's default `commit and-quit` would commit permanently with no revert timer at all — exactly the outcome the whole mechanism exists to avoid), and — a correction found only once Arista's real semantics were checked — `AristaDevice.enter_config_mode()` (Guide 3 §2a) issues plain `configure terminal`, but EOS's commit-timer mechanism is **session-based** and simply isn't reachable from that mode. `config_session_entry_commands()` exists so each driver states its own correct entry point instead of this function assuming one shape fits both commit-confirmed vendors:

```python
def _juniper_config_session_entry():
    return ["configure"]

def _arista_config_session_entry():
    return ["configure session {}".format(ARISTA_CUTOVER_SESSION_NAME)]
```

Confirming the change follows the same asymmetry: Junos's second `commit` needs no context (`confirm_commands()` → `["commit"]`), but EOS's confirming `commit` has to **re-enter the same named session** first — a bare top-level `commit` wouldn't reference the pending timed change at all:

```python
def _arista_confirm_commands():
    return ["configure session {}".format(ARISTA_CUTOVER_SESSION_NAME), "commit"]
```

Both flows converge on the same outer contract regardless of mechanism: `confirm_new_address_or_let_revert()` polls for SSH reachability at the new address (tunneled through the jump host, §5) within a budget deliberately kept well inside the armed revert window (90s default confirm timeout vs. a 5-minute revert, tunable independently but meant to be tuned *together*); on success, whichever driver-specific confirm sequence applies is sent over a fresh connection at the new address; on timeout, `cutover_device()` does **nothing further** and returns — the scheduled Cisco reload or the native Junos/EOS auto-revert restores the last-known-good state without any code here needing to detect or drive that recovery itself. There is deliberately no third "stuck" outcome.

---

## 8. Adding a fifth vendor

Every piece of vendor-specific behavior in this pipeline is reachable from one `VendorDriver` instance (§2), so extending coverage means writing one new block of functions in `vendor_drivers_core.py` and one `register_driver()` call — no changes anywhere else in the pipeline:

1. `generate_bootstrap_artifact(jump_host_ip, bootstrap_password, tftp_root, http_doc_root)` — the day-0 script/config for that vendor's actual ZTP/POAP mechanism, returning a `BootstrapArtifact(filename, content, transport)`.
2. `build_uplink_relay_removal_commands(uplink_if, jump_host_ip)` — the correct command *sequence* (not just one command string) for pruning day-0 relay config off a confirmed uplink.
3. Either `pre_apply_commands`/`confirm_commands` (Cisco-style dead-man's-switch) *or* `commit_command`/`config_session_entry_commands`/`confirm_commands` (commit-confirmed-style) — whichever the platform's own config-commit model actually supports natively.
4. `mac_oui_prefixes` / `dhcp_vendor_class_patterns` — best-effort passive-identification hints; leave empty rather than guess if unverified (§3's honesty convention).
5. If the vendor's LLDP output syntax is new (unlikely for the three already covered by Guide 1 §2b's parsers, but real for a genuinely new CLI family), one new parser function added to `topology_core.py`'s existing `parse_lldp()` dispatch — the one place outside `vendor_drivers_core.py` a new vendor might still touch, since LLDP text parsing is inherently CLI-syntax-specific and already lives at exactly that extension point.
6. `register_driver(NEW_DRIVER)` at module load.

Also needs, outside `vendor_drivers_core.py`: a `GenericNetworkDevice` subclass in `network_devices.py` if one doesn't already exist for that CLI family (Guide 3 §2a), and — since `wizard_core.py`'s management/SSH block (Guide 2) is applied per vendor block in `VENDOR_BLOCKS` — a Jinja2 stanza in whichever `VENDOR_BLOCKS` entry covers that vendor.

---

## 9. Testing philosophy for this pipeline

Every function above that doesn't require live network I/O has a direct unit test in `tests.py`: the registry (`TestVendorDriverRegistry`), artifact generation (`TestGenerateBootstrapArtifacts`), the cutover command shapes per vendor (`TestVendorDriverCutoverCommands`, `TestCutoverFlowDispatch`), `dnsmasq` config rendering including a mixed-vendor single pool (`TestRenderDnsmasqConfig`), lease parsing/diffing/pool-scoping (`TestParseLeasesText`/`TestFindNewLeases`/`TestLeaseInPool`), LLDP-based uplink classification (`TestClassifyUplink`), IP planning (`TestBuildChildPool`), and jump-host route idempotency (`TestAddJumpHostRoute`, against a fake session's `run_command`). `TestCutoverFlowDispatch` in particular tests `_apply_cisco_style`/`_apply_commit_confirmed_style` directly against a stub device object — one test (`test_commit_confirmed_style_never_calls_exit_config_mode`) uses a stub that *doesn't even define* `exit_config_mode()`, so the test itself would fail with `AttributeError` if the commit-confirmed path ever regressed into calling it.

What isn't and can't meaningfully be unit-tested, matching the standing philosophy from Guides 1 and 3 (pure logic gets unit tests; I/O-bound behavior gets manual verification): whether real hardware's DHCP client actually sends the option-60 strings assumed, whether classic IOS's Tcl-wrapped POAP can run the same command set as IOS-XE's more native path, Juniper ZTP's and Arista's Aboot's actual file-delivery mechanics, and — the single riskiest untested interaction — whether relay/giaddr behavior, `ip helper-address` scoping, and jump-host static routes actually compound correctly across more than two hops. All of `JumpHostSession`'s methods have likewise only been exercised against fakes in this implementation pass, never a real SSH server. These are the open items to work through against real or virtual (CSR1000v/vMX/cEOS) hardware before trusting this pipeline against physical gear — see the plan document's "Open items" section for the full list.
