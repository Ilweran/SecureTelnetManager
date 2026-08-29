# Elemmire — Device Deployment Pipeline

**Scripts covered:** `configure_devices.py` (entry point *and* definitions — see §1 on why), `network_devices.py` (`GenericNetworkDevice`, its vendor subclasses, and `DeviceFactory`), `SecureTelnetManager.py` (the SSH→Telnet tunnel). Also touches `eve_ng_api.py` (live port resolution) and `connection_params.py` (credential collection) — both are explained in full in [Guide 1](01-topology-discovery.md) §§2b/&nbsp;— this guide covers only how *this* pipeline uses them.

This guide explains the design behind pushing configuration to real device consoles: the two classic OOP patterns (Template Method + Factory) that make the multi-vendor deployment possible, the hand-built vendor-detection scoring algorithm, the SSH-tunneling trick that makes "secure Telnet" a coherent idea at all, and the error-isolation strategy that lets a batch deployment survive one device's failure.

---

## 1. Why `configure_devices.py` breaks the runner/definitions split

Every other pipeline in this project splits cleanly into a thin entry point and a definitions module (`topology_discovery.py`/`topology_core.py`, `lab_wizard.py`/`wizard_core.py`, `fetch_icons.py`/`icon_fetch_core.py`). `configure_devices.py` doesn't — it's a single ~330-line file containing both `main()` *and* all of its own helper functions (`load_wizard_config`, `apply_limit`, `enrich_ports`, `render_template`, `configure_single_device`, `print_summary`).

This isn't an oversight; the project's README calls it out explicitly as "self-contained by design," and the reasoning is worth understanding rather than just accepting: the runner/definitions split exists (per this project's `CLAUDE.md`) for **new, reusable functionality** — logic that has an identity independent of the one script that happens to invoke it first. `configure_devices.py`'s helpers don't meet that bar. They're thin, single-purpose glue that only makes sense in the context of *this specific* orchestration (parse this specific CLI's arguments, filter *this* device list, render *this* template against *this* device dict) — the actual reusable abstractions it depends on (`SecureTelnetManager` for the tunnel, `DeviceFactory`/`GenericNetworkDevice` for vendor handling, `EVENGApiClient` for port resolution, `ConnectionParameters` for credentials) all already live in their own modules, imported here. `configure_devices.py` is best understood as a **composition root** — the one place that wires already-modular pieces together into a working program — rather than a place where new domain logic gets defined. Recognizing when a convention's underlying *reason* doesn't apply, rather than following it mechanically, is itself part of what this file demonstrates.

---

## 2. Two OOP patterns doing the heavy lifting: Template Method + Factory

### 2a. Template Method: `GenericNetworkDevice`

```python
class GenericNetworkDevice(ABC):
    @abstractmethod
    def authenticate(self, creds): pass
    @abstractmethod
    def enter_config_mode(self): pass
    @abstractmethod
    def exit_config_mode(self): pass
    @abstractmethod
    def detect_version_info(self): pass

    def apply_configuration(self, config_lines):
        rejected = 0
        self.enter_config_mode()
        for line in config_lines:
            if line.strip():
                response = self.send_command(line)
                if "error" in response.lower() or "invalid" in response.lower():
                    rejected += 1
        self.exit_config_mode()
        return rejected
```

`abc.ABC` + `@abstractmethod` is Python's formal interface-enforcement mechanism: `GenericNetworkDevice` **cannot be instantiated directly** — attempting `GenericNetworkDevice(conn, info)` raises `TypeError` at object-creation time, before any bug born from an incomplete implementation could surface later, mid-deployment, as a confusing `AttributeError`. Every vendor subclass (`CiscoIOSDevice`, `JuniperDevice`, `AristaDevice`) *must* provide all four abstract methods or Python refuses to construct it.

`apply_configuration()` itself, though, is implemented exactly **once**, on the base class — this is the [Template Method pattern](https://en.wikipedia.org/wiki/Template_method_pattern): the *algorithm's shape* (enter config mode → push every line, watching for rejection → exit config mode → return a count) is fixed and shared across every vendor, while the vendor-specific *steps* inside that shape (what "enter config mode" and "exit config mode" actually mean on the wire) are deferred to whichever subclass is instantiated. Compare the three vendors' `enter_config_mode`/`exit_config_mode` pairs — they're genuinely different CLI sequences (Cisco: `terminal length 0` + `configure terminal` / `end` + `write memory`; Juniper: `configure` + `set cli pager off` / `commit and-quit`; Arista: `terminal length 0` + `configure terminal` / `end` + `copy running-config startup-config`) — yet `apply_configuration()`'s loop, the rejection-detection heuristic, and the return contract are identical for all three, written and tested once.

### 2b. Factory with confidence scoring: `DeviceFactory`

Given an open Telnet connection to a device of *unknown* vendor, `DeviceFactory.detect_and_create()` has to pick which `GenericNetworkDevice` subclass to instantiate — this is the [Factory pattern](https://en.wikipedia.org/wiki/Factory_method_pattern), but with a twist: a plain factory usually dispatches on an explicit type tag (`"cisco"` → `CiscoIOSDevice`), and this one *can* do exactly that via the `manual_vendor` fast path (used in practice on every real deployment, since the wizard already recorded each device's vendor in the YAML — see §5). The interesting code path is what happens when no vendor is given, and the factory has to *infer* one from the live device itself — see §3.

---

## 3. Multi-signal vendor detection: a hand-built weighted classifier

When `manual_vendor` isn't supplied, `detect_and_create()` runs three independent scoring passes and sums their results per vendor class — a small, transparent illustration of ensemble/weighted-voting classification, built entirely from `if`/`+=` rather than any ML library:

**Signal 1 — prompt pattern matching** (`_score_by_prompt`): reads whatever text is already sitting in the Telnet buffer (no command sent yet) and checks it against each vendor class's `PROMPT_PATTERNS` — a list of compiled-at-use-time byte regexes like `rb"[\w-]+#"` (privileged EXEC) or `rb"\([\w-]+\)#"` (config mode). Each pattern match adds a flat `+20` to that vendor's score.

**Signal 2 — command-response scoring** (`_score_by_commands`): sends three generic commands (`show version`, `show inventory`, `show running-config`) — generic enough to at least partially work on any of the supported vendors — and, for each vendor class, calls its `get_detection_score(output)` **classmethod** against the response text. Each vendor implements its own scoring rubric with explicitly tiered point values, e.g. Cisco's:

```python
@classmethod
def get_detection_score(cls, output):
    score = 0
    if re.search(r"cisco ios", output_lower):                score += 50   # strong
    if re.search(r"internetwork operating system", output_lower): score += 50   # strong
    if re.search(r"ios xe|ios-xe", output_lower):             score += 25   # medium
    if re.search(r"catalyst|nexus|asr", output_lower):        score += 25   # medium
    if re.search(r"configuration register", output_lower):    score += 10   # weak
    if "invalid input detected" in output_lower:               score += 5    # style tell
    return min(score, 100)
```

Note `get_detection_score` is a `@classmethod`, not an instance method — `DeviceFactory` calls it directly on the *class* (`vendor_class.get_detection_score(output)`), with no `CiscoIOSDevice` instance in existence yet, because at this point in the flow the factory doesn't know *which* class to instantiate — that's precisely the question being answered. A classmethod is exactly the right tool when a function needs the class's identity/behavior (here: each vendor's own rubric) but not any particular instance's state.

**Signal 3 — error-message style** (`_score_by_errors`): different vendors phrase a rejected command differently — Cisco says "Invalid input detected", Juniper says "unknown command", Arista says "% Incomplete command" — and a match on the vendor-specific phrasing adds `+15`. Worth being precise about how this signal is actually invoked in `detect_and_create()`:

```python
error_scores = cls._score_by_errors(initial_output + str(command_scores))
```

The second argument concatenates the initial prompt text with `str(command_scores)` — the *stringified score dict from Signal 2* (something like `{<class 'CiscoIOSDevice'>: 45, ...}`), not the raw command-response text itself. In practice this means Signal 3 mostly only fires when the initial-prompt text alone happens to contain one of the three error phrases, since the dict's string form won't contain "invalid input detected" or similar. It's a real detail worth knowing if you're extending this scoring system — the *intent* (a third independent signal from error-message phrasing) is sound, but the current wiring means it contributes far less in practice than Signals 1 and 2.

**Combining and deciding:**

```python
total_scores = {vc: prompt_scores.get(vc,0) + command_scores.get(vc,0) + error_scores.get(vc,0)
                for vc in cls.SUPPORTED_VENDORS}
best_vendor = max(total_scores, key=total_scores.get)
best_score  = total_scores[best_vendor]

if best_score >= 50:      # confident
    ...
elif best_score >= 25:    # accepted, flagged as low-confidence
    ...
else:                      # fall back to Cisco (most common in practice)
    device = CiscoIOSDevice(telnet_conn, device_info)
```

`max(dict, key=dict.get)` is the idiomatic way to find the key with the highest value in a dict — it's doing the same job a `sorted(...)[-1]` or manual loop would, more directly. The two thresholds (50, 25) turn a continuous score into three discrete outcomes (confident / low-confidence-but-accepted / give up and default), each logged distinctly so an operator reviewing the deployment log can tell which devices' vendor was *known for certain* (the manual-override path, used whenever the wizard already recorded a vendor) versus *inferred*, and how confidently.

---

## 4. Pushing configuration: the per-line rejection-detection algorithm

`apply_configuration()` (§2a) doesn't validate a config line before sending it, and doesn't parse the device's response as structured data — it sends every line, sleeps briefly for the device to echo a response, reads whatever's available, and applies one crude but effective heuristic:

```python
response = self.send_command(line)
if "error" in response.lower() or "invalid" in response.lower():
    rejected += 1
```

A case-insensitive substring search for `"error"` or `"invalid"` anywhere in the response. This is deliberately not a precise parser of vendor-specific error syntax — it's a pragmatic choice given that the whole point of this class hierarchy is to work across genuinely different CLI dialects, and "the response mentions an error" is one of the few signals that generalizes across all of them without vendor-specific parsing. The trade-off is real: a config line whose *value* happens to contain the word "invalid" (unlikely, but possible in a description string) would be misdetected as rejected. The design accepts that risk in exchange for simplicity and vendor-independence.

Critically, a rejected line does **not** abort the loop — `rejected += 1` and the loop continues to the next line. This means one bad line (a typo, an unsupported feature on this specific image) doesn't prevent the rest of a device's configuration from being attempted. The function's contract (`return rejected`) pushes the *decision* of what "partial success" means up to the caller — see §6.

---

## 5. Wiring device state through the vendor layer: `dev_data`

Every `GenericNetworkDevice` instance carries a `dev_data` dict (`vendor`, `swversion`, `firmware`, `hostname`, `model`, `detection_confidence`), initialized in `__init__` and populated by each vendor's `detect_version_info()` (parsing `show version` output with vendor-specific regexes — e.g. Cisco's `r"Version (\S+)"` vs. Juniper's `r"JUNOS Software Release, Version (\S+)"`). `configure_single_device()` in `configure_devices.py` reads this back after authentication purely for **operator-facing logging** — `logger.info("[{}] Vendor: {} (confidence: {}%)"...)` — it plays no role in the actual configuration push. This is a small but useful pattern in its own right: a piece of state that exists *entirely* to make the system's behavior legible to a human operator watching the log, decoupled from anything the program itself branches on.

---

## 6. Fail-soft batch deployment: error isolation and structured outcomes

`configure_single_device()`'s docstring states its return contract precisely, and the contract is the whole design:

```python
def configure_single_device(session, device, device_creds, template_path, shared_dict):
    """
    Returns (ok: bool, rejected: int).
      ok=True, rejected=0  — fully successful
      ok=True, rejected>0  — connected and applied, but N lines were rejected by the device
      ok=False, rejected=0 — connection / auth / render failure (no commands sent)
    """
    ...
    try:
        ...
        return True, rejected
    except Exception as e:
        print("  x [{}] Failed: {}".format(name, e))
        logger.error("[{}] Failed: {}".format(name, e), exc_info=True)
        return False, 0
```

A single `try/except Exception` wraps the *entire* per-device flow — connecting the tunnel, vendor detection, authentication, template rendering, and config push. Any failure at any of those stages is caught, logged with a full traceback (`exc_info=True`, which captures the stack trace into the log file even though only a one-line summary prints to the console), and turned into the uniform `(False, 0)` outcome — never a raised exception escaping to the caller. This is what makes the **batch** in "batch deployment" meaningful: `main()`'s loop over `devices` never needs its own per-iteration `try/except`, because the function it calls has already absorbed every failure mode into a plain return value:

```python
for i, device in enumerate(devices, 1):
    ok, rejected = configure_single_device(session, device, device_creds, template_path, shared)
    results.append((device['name'], ok, rejected))
```

`results` accumulates a `(name, ok, rejected)` tuple per device regardless of outcome, and `print_summary()` partitions that list into three buckets (`success`, `partial`, `failed`) via list-comprehension filters, so a deployment against 20 devices where one has a bad password still reports the other 19 accurately rather than aborting the whole run. This "isolate each unit of work, collect outcomes, summarize at the end" shape is the standard structure for any bulk/batch operation where partial success is a meaningful, expected outcome rather than a total-failure condition — worth recognizing as a reusable shape beyond this specific script.

The `finally` block around the loop guarantees tunnel cleanup regardless of how the loop ends:

```python
try:
    for i, device in enumerate(devices, 1):
        ...
finally:
    session.close_connections()
```

`SecureTelnetManager` isn't implemented as a Python context manager (no `__enter__`/`__exit__`), so this `try/finally` is the manual equivalent of a `with` block — it exists specifically so that an unexpected exception mid-loop (something `configure_single_device`'s own `try/except` didn't anticipate — e.g. a `KeyboardInterrupt`) still closes every open SSH channel before the process exits, rather than leaking connections.

---

## 7. The SSH→Telnet tunnel: a duck-typing trick, not a protocol translator

`SecureTelnetManager` is the mechanism that makes "secure Telnet" a coherent phrase for this project — Telnet itself is never encrypted, so instead of connecting Telnet directly to the EVE-NG host, every Telnet session is tunneled *inside* one already-authenticated SSH connection:

```python
def get_telnet_connection(self, tcp_port):
    if tcp_port not in self.tunnels:
        tunnel = self.ssh_client.get_transport().open_channel(
            "direct-tcpip", ("127.0.0.1", tcp_port), ("127.0.0.1", 0)
        )
        self.tunnels[tcp_port] = tunnel
    telnet_conn = telnetlib.Telnet()
    telnet_conn.sock = tunnel
    return telnet_conn
```

Two things are happening here, and both are worth understanding precisely:

**The tunnel itself** is paramiko's `Transport.open_channel("direct-tcpip", ...)` — this is SSH's standard local-port-forwarding primitive, asking the *remote* SSH server (the EVE-NG host) to open a TCP connection from *its own* perspective to `127.0.0.1:<tcp_port>` (i.e. the EVE-NG host's own loopback interface, where its Telnet console server listens — Telnet consoles in EVE-NG are only ever exposed on `localhost` for exactly this reason) and then relay bytes between that connection and this SSH channel. No Telnet traffic ever touches the network outside the SSH-encrypted tunnel; the destination `127.0.0.1` is resolved *on the far side* of the SSH connection, not locally.

**Attaching Telnet to it** is a duck-typing trick: `telnetlib.Telnet.sock` is normally a real `socket.socket` object, but Python's `telnetlib` implementation only ever calls `.send()` and `.recv()` (and a couple of related methods) on whatever object is assigned to `.sock` — it never checks the object's actual type. A paramiko `Channel` object implements that same `send`/`recv` interface (because it's designed to be usable as a socket substitute), so assigning it directly to `telnet_conn.sock = tunnel` makes every subsequent `telnet_conn.write(...)` / `telnet_conn.read_very_eager()` call transparently flow through the SSH channel, with `telnetlib` itself never aware it isn't talking to a real TCP socket. This is a clean, minimal illustration of duck typing's practical value: two unrelated libraries (`telnetlib` and `paramiko`) can be composed without either one knowing about the other, purely because one's expected interface happens to be satisfied by the other's object.

**Tunnel caching:** `self.tunnels` is a `dict` keyed by TCP port, checked with `if tcp_port not in self.tunnels` before opening a new channel — a lightweight memoized connection pool. In this project's actual usage, each port is only ever connected to once per run (one device, one port), so the cache's practical effect is more about *keeping every open channel tracked* for the `close_connections()` cleanup pass than about avoiding redundant reconnects — but the pattern (dict-keyed cache, check-then-create) is the standard shape for any resource pool.

---

## 8. Live port resolution: why the deployment never trusts a stored port number

`enrich_ports()` in `configure_devices.py` re-fetches every device's Telnet port from the EVE-NG API — via `EVENGApiClient.get_lab_nodes()` (see [Guide 1](01-topology-discovery.md) for the full REST client internals, including its redirect-safe login workaround) — immediately before connecting, overwriting whatever `tcpport` value the wizard-generated YAML might contain:

```python
port_map = api_client.get_lab_nodes(lab_path)
for dev in devices:
    if dev['name'] in port_map:
        dev['tcpport'] = port_map[dev['name']]
```

This is a **just-in-time resolution** strategy, and it exists for a specific, hard operational constraint: EVE-NG re-randomizes every node's Telnet port on each lab (re)start. A port number saved in `lab_config.yaml` yesterday is very likely wrong today. Trusting a cached value here wouldn't just be occasionally stale — it would be wrong on almost every run, so the code doesn't try to be clever about caching or invalidation; it simply never treats the stored value as authoritative, refetching unconditionally every time (with a graceful `try/except` around the whole enrichment step, so a temporary API hiccup only *warns* and falls back to whatever static ports the YAML happens to have, rather than aborting the whole deployment).

---

## 9. CLI argument handling: deliberate simplicity

`configure_devices.py` parses its command line with plain `sys.argv` indexing rather than `argparse`:

```python
limit_str     = sys.argv[1]
yaml_path     = sys.argv[2] if len(sys.argv) > 2 else DEFAULT_YAML
template_path = sys.argv[3] if len(sys.argv) > 3 else DEFAULT_TEMPLATE
```

This is a deliberate proportionality choice, not an oversight: the script takes at most three positional arguments, none of which need flags, type coercion, or `--help` generation beyond what the module docstring (printed verbatim by `usage_and_exit()`) already provides. Reaching for `argparse` here would add machinery (a parser object, `add_argument()` calls, an `ArgumentParser`-generated help format to keep in sync with the docstring) to solve a problem three lines of indexing already solve cleanly. `apply_limit()` then does the actual semantic parsing — splitting the comma-separated device-name list and matching it against the loaded YAML's device names, with `'all'` as a case-insensitive special case — which is where any real complexity in argument *interpretation* (as opposed to raw parsing) actually lives.

---

## 10. Testing philosophy for this pipeline

`tests.py` covers the two genuinely pure functions in `configure_devices.py`: `apply_limit()` (device-name filtering logic, including the `'all'` case and unknown-name warnings) and `render_template()` (Jinja2 rendering against a device/shared dict, including the multi-vendor VLAN-scoping tests shared with [Guide 2](02-configuration-wizard.md)'s `TestVlanGroups`). Nothing in `network_devices.py` or `SecureTelnetManager.py` is unit-tested directly, for the same reason Guides 1 and 2 give: both are fundamentally about driving a real Telnet/SSH session against a real device, which isn't something a fast, deterministic unit test can meaningfully fake without mocking away the exact behavior (CLI prompt timing, vendor-specific response text) that these modules exist to handle correctly. That correctness is verified by running the pipeline against a real lab and reviewing the deployment log and the resulting `show running-config` on the devices themselves.
