# Elemmire — Configuration Wizard Pipeline

**Scripts covered:** `lab_wizard.py` (entry point), `wizard_core.py` (definitions — the `LabWizard` class and its supporting constants/functions).

This guide explains the design of the interactive configuration wizard: why it's built as a class rather than free functions (contrast this with [Guide 1](01-topology-discovery.md)), the validation and inference algorithms underneath it, and the Python constructs that make a long, stateful, menu-driven CLI session manageable.

---

## 1. Why this pipeline is a class, not free functions

`topology_core.py` (Guide 1) is written as a sequence of pure(ish) functions because each stage receives everything it needs as arguments and hands off a new value — there's no long-lived session state to carry. The wizard is the opposite: it's a **single, long interactive conversation** spanning dozens of user prompts, several nested menus, and accumulating configuration that must remain consistent and inspectable *throughout* the session (e.g. "is this VLAN already declared globally?" has to be answerable at any point, for any device, using state built up over the entire run so far).

That's exactly the situation object-oriented design is for: `LabWizard`'s `__init__` sets up the session's persistent memory as instance attributes —

```python
self.client               = EVENGApiClient(eve_host)
self.display_names        = {}
self.lab_path              = None
self.configurable_nodes    = []
self.skipped_nodes         = []
self.yaml_entries          = []
self.shared_params         = { ... }   # nested dict — see §5
```

— and each method (`connect`, `discover_nodes`, `run_shared_wizard`, `run_device_wizard`, `generate_yaml_doc`, ...) is a **step in a fixed sequence**, mutating or reading that shared state rather than passing a growing pile of arguments from function to function. `lab_wizard.py`'s `main()` is consequently just a readable list of method calls in order:

```python
wizard = LabWizard(EVE_HOST)
wizard.connect(username, password)
wizard.fetch_template_metadata()
wizard.select_lab()
wizard.discover_nodes()
wizard.run_shared_wizard()
wizard.run_device_wizard()
wizard.review_and_save_yaml()
wizard.review_and_save_template()
wizard.disconnect()
```

Note what's *not* a method: `_validate_vlan_id`, `infer_vendor_type`, `build_yaml_entry`, and the five routing-protocol collectors are all declared `@staticmethod`. This is a deliberate signal in the code itself — these functions don't touch `self` because their inputs and outputs are fully self-contained (a VLAN ID and a vendor string in, a validity verdict out; a template ID and image string in, a `(vendor, device_type)` tuple out). Marking them static tells a reader "this doesn't depend on wizard session state, you can reason about it in isolation" without having to trace through `__init__` to check. It's the same instinct as Guide 1's preference for pure functions, applied *within* a class instead of at module level.

---

## 2. The menu-driven REPL pattern

Both the shared-parameters phase and the per-device phase are built from the same recurring shape: a numbered menu, an input loop, and a dispatch chain. The **menu itself is data**, decoupled from the dispatch logic:

```python
SHARED_MENU = [
    ('1', 'Set IP domain name'),
    ('2', 'Toggle IP domain lookup (no ip domain-lookup)  [Cisco only]'),
    ('3', 'Configure NTP servers'),
    ...
    ('0', 'Done — proceed to device configuration'),
]
```

`run_shared_wizard()` prints this list, reads a choice, and dispatches with a plain `if/elif` chain keyed on the same strings used as menu keys. Keeping the menu as an ordered list of `(key, label)` tuples — rather than, say, inferring menu text from method names via reflection — means you can reorder, rename, or add a menu item by editing one line near the top of the file, without touching the dispatch logic below, and the two are never at risk of silently drifting out of sync in a way that's hard to spot (a stray `elif` for a key that doesn't appear in the printed menu would be an obvious, greppable mismatch).

`DEVICE_MENU` follows the identical shape for the per-device menu, with one addition worth noting — **conditional menu items**:

```python
for key, label in DEVICE_MENU:
    if key == '6' and not is_nxos:
        continue
    print("  [{}] {}".format(key, label))
```

The vPC menu option is simply skipped in the printed list (and its dispatch branch checks `in_vpc_domain` again defensively) for any non-NX-OS device — the UI itself reflects a real domain constraint (vPC is a Cisco NX-OS-specific feature) rather than showing an option that would just error out if chosen.

**Nesting:** the full interactive structure is three loops deep — `run_device_wizard()`'s `for node in selected:` loop calls `_configure_device(node)`, which runs its own `while True:` menu loop, and *inside* that, several menu branches (VLANs, port-channels) run their own `while True:` micro-loops for "keep adding entries until you enter a blank line." Each level exits independently: the innermost loops exit via `break` on blank input, `_configure_device`'s menu loop exits via `return cfg` / `return None` / `return _QUIT` (see §4), and the outer `for` loop reacts to whichever of those three it got back. Keeping each loop's exit condition local and explicit (rather than, say, a shared "should I stop" flag threaded through all three levels) is what keeps this nesting readable instead of tangled.

---

## 3. Validated-input helpers: the "loop until valid" idiom

Every prompt in the wizard funnels through one of a small set of module-level helpers — `ask`, `ask_optional`, `ask_ip`, `ask_int`, `ask_choice` — instead of raw `input()` calls scattered through the file. Each implements the same idiom: **loop forever, validate, only return on success**:

```python
def ask_ip(prompt, default='', required=True):
    while True:
        val = ask(prompt, default) if required else ask_optional(prompt, default)
        if not val and not required:
            return ''
        if re.match(r'^\d{1,3}(\.\d{1,3}){3}$', val):
            return val
        print("    x '{}' is not a valid IPv4 address.".format(val))
```

This is the standard shape for CLI input validation: there is no way to escape the loop with an invalid value, and the function's return type contract is simple (a caller never has to handle "the input might be malformed" — by the time `ask_ip` returns, the string is guaranteed to look like an IPv4 address; note this is a *syntactic* check only, via regex, not a semantic one — it doesn't verify each octet is `<= 255`). `ask_choice` applies the same loop to a *menu selection* rather than free text, printing a numbered list from an ordered `{key: label}` dict and looping until the input parses as an in-range integer.

Centralizing these five helpers means every prompt in the wizard — whether it's asking for a hostname, a VLAN ID, or a BGP neighbor's remote AS — gets the same validation discipline and the same error-message style for free, rather than each menu branch reinventing (and potentially getting subtly wrong) its own input loop.

---

## 4. The sentinel-object pattern: `_QUIT`

`_configure_device()` can end in three genuinely different ways: the user finished this device's config (`return cfg`, a dict), the user chose to skip this device entirely (`return None`), or the user chose to quit the *whole wizard* from inside a single device's menu (`return _QUIT`). Three distinct outcomes need three distinguishable return values — but `None` is already taken (it means "skip"), and there's no natural dict value that couldn't theoretically collide with a real config dict.

The fix is a **sentinel object**:

```python
_QUIT = object()
```

A bare `object()` call creates a new instance with no attributes and no behavior — its only useful property is that it is `is`-comparable and guaranteed unique: no other value in the program, by construction, can ever be `_QUIT` except `_QUIT` itself. `run_device_wizard()` then checks for it explicitly:

```python
cfg = self._configure_device(node)
if cfg is _QUIT:
    print("Stopping at {} ...".format(node['name']))
    break
if cfg is not None:
    self.yaml_entries.append(self.build_yaml_entry(node, cfg))
```

This is the idiomatic Python way to create a unique "signal" value when `None`, `False`, `-1`, or a special string might plausibly collide with real data — you'll also see it in the standard library (e.g. historically for default-argument sentinels distinguishing "no argument passed" from "`None` was explicitly passed").

---

## 5. Vendor/device-type inference: a three-tier fallback cascade

`infer_vendor_type(template, image, display_names)` (also reused directly by `topology_core.fetch_nodes()` — see Guide 1 §2) solves a real constraint: **the EVE-NG API exposes no explicit "vendor" field anywhere**. Every node has to be classified from indirect evidence, and no single piece of evidence is reliably present for every template. The function layers three independent signals, each only filling in whatever the previous signal left unknown:

```python
vendor, dtype = None, None

key = template.lower().strip()
if key in TEMPLATE_VENDOR_MAP:
    vendor, dtype = TEMPLATE_VENDOR_MAP[key]          # tier 1: template ID lookup

for pattern, v_hint, t_hint in IMAGE_REFINEMENT:
    if re.search(pattern, image):
        if vendor is None and v_hint:
            vendor = v_hint                            # tier 2: only fills gaps
        if dtype is None and t_hint:
            dtype = t_hint
        if vendor and dtype:
            break

if vendor is None and template in display_names:
    for keyword, v in DISPLAY_NAME_KEYWORDS:
        if keyword.lower() in display_names[template].lower():
            vendor = v                                 # tier 3: last resort
            break

return vendor or 'unknown', dtype or 'unknown'
```

The critical detail is the `if vendor is None and v_hint:` guard in tier 2 — it never *overwrites* a value tier 1 already determined, it only fills in what's still blank. This is what makes the cascade a genuine **prioritized-fallback merge** rather than a simple "try each tier, use the last one that worked" override chain — a template like `iol` maps to `('cisco_ios', None)` in `TEMPLATE_VENDOR_MAP` (the *type* genuinely depends on the specific image, e.g. an L2-switch IOL image vs. a router IOL image, so it's deliberately left unset), and tier 2's image-filename regex (`i86bi.*l2` → `l2_switch`) fills in exactly the piece tier 1 couldn't determine, without touching the vendor tier 1 already got right. Tier 3 only ever runs at all if tier 1's lookup table had no entry for this template ID and tier 2's regexes found nothing in the image filename either — it's a genuine last resort, scanning EVE-NG's own human-readable template *display name* (fetched separately via the API) for a vendor keyword substring.

---

## 6. VLAN validation and cross-scope conflict detection

### 6a. Per-vendor reserved ranges

`_validate_vlan_id(vid, vendor=None)` is a small, table-driven rule validator:

```python
if vid < 1 or vid > 4094:
    return False, "VLAN ID must be in 1-4094 (got {}).".format(vid)
if vendor in ('cisco_ios', 'cisco_nxos'):
    if vid == 1:
        return False, "VLAN 1 is the default VLAN and cannot be reconfigured."
    if 1002 <= vid <= 1005:
        return False, "VLANs 1002-1005 are reserved for FDDI/Token Ring (legacy)."
return True, ""
```

Cisco reserves VLAN 1 (the default VLAN) and 1002–1005 (legacy FDDI/Token Ring); Arista, Juniper, and unrecognized vendors accept the full 1–4094 range. When a *mixed-vendor* distribution block is being validated (see §6b), the wizard deliberately applies the **strictest applicable ruleset** — if any device in the block is Cisco, the whole block is validated under Cisco's rules, even for the non-Cisco members — because a VLAN ID that's fine on Arista but rejected by IOS would otherwise silently break config push for just the Cisco devices in that block later.

### 6b. Global vs. block-scoped vs. device-specific VLANs, and set-based conflict checks

VLANs in this wizard exist in three overlapping scopes: **global** (`shared_params['vlans']`, applied to every device), **block-scoped** (`shared_params['vlan_groups']`, a named list of `{name, devices, vlans}` applied only to a specific device subset — a "distribution block"), and **device-specific** (`cfg['extra_vlans']`, one device only). Before accepting a new VLAN into any of these, the wizard performs a handful of Python `set`-based checks to prevent the same VLAN ID being declared twice for the same device (which most vendor CLIs would either reject or silently accept as a harmless no-op redeclaration, but which the wizard treats as a real usability problem worth catching early):

```python
_overlap_block = next(
    (g for g in sp['vlan_groups']
     if set(block_devices) & set(g['devices'])          # do these two blocks share a device?
     and any(v['id'] == vid for v in g['vlans'])),        # and does that other block already have this VLAN?
    None
)
```

`set(block_devices) & set(g['devices'])` is a plain set intersection — non-empty if the new block and an existing block share at least one device. Combined with the membership check on VLAN IDs, this is a lightweight **constraint check**: "would adding this VLAN to this block cause some device to see the same VLAN declared twice, once from each of two blocks it belongs to?" The `next(..., None)` idiom here is a concise way to find the *first* matching item in a generator expression (or `None` if nothing matches) without writing an explicit loop-and-break — a common Python pattern for "find one thing satisfying a condition, if any."

---

## 7. Two independent representations of the same intent: YAML data vs. Jinja2 templates

The wizard's end product is genuinely two separate artifacts, generated by two separate methods, that must stay conceptually in sync but are structurally very different:

- **`generate_yaml_doc()`** serializes `self.shared_params` and `self.yaml_entries` (a plain nested dict/list structure) via `yaml.dump(doc, default_flow_style=False, allow_unicode=True, sort_keys=False)`. `default_flow_style=False` forces YAML's readable block style (`key:\n  value`) instead of the compact-but-harder-to-diff inline `{key: value}` flow style; `sort_keys=False` preserves the dict's *insertion* order (lab → shared → devices, and within each, the logical field order the code builds them in) rather than PyYAML's default alphabetical re-sort, which would scramble a hand-reviewable document into alphabetical soup.

- **`generate_template()`** doesn't serialize any wizard state directly — it selects and concatenates hardcoded Jinja2 template-block **strings** (`CISCO_IOS_BLOCK`, `CISCO_NXOS_BLOCK`, `ARISTA_EOS_BLOCK`, `JUNIPER_JUNOS_BLOCK`, each a large triple-quoted Python string literal defined near the top of `wizard_core.py`), filtered to only the vendors actually present among the configured devices:

  ```python
  vendors = {e.get('vendor') for e in self.yaml_entries} & set(VENDOR_BLOCKS)
  for vendor in sorted(vendors):
      lines.append(VENDOR_BLOCKS[vendor])
  ```

  This is a **set intersection** again, this time between "vendors actually configured in this session" and "vendors we have a template block for" — so a lab with only Arista and Juniper devices gets a template file with only those two blocks, not four, keeping the generated file focused on what's actually relevant.

It's worth being explicit about the two different roles Jinja2 plays in this codebase, because they're easy to conflate: the `CISCO_IOS_BLOCK`-style strings here are **Python source code** — a fixed skeleton proposed by the wizard as a reasonable starting point, hardcoded at development time. The `lab_template.j2` file this method writes to disk is a **separate, user-editable artifact** — once saved, a user can hand-edit it (add a company-specific banner, tweak an ACL, whatever), and it's *that* saved file, not the in-memory Python string, which `configure_devices.py` actually loads and renders against live device data later (see [Guide 3](03-device-deployment.md) §2). The wizard's template blocks and the deployment pipeline's template rendering are deliberately decoupled by that save-to-disk step — the wizard proposes, the file (once saved) is the actual contract.

---

## 8. Running-lab auto-detection: a name-based join between two API results

`select_lab()` tries to save the user a step when there's exactly one unambiguous choice. `_get_running_lab_paths()` queries EVE-NG's `/Running` pseudo-folder (a virtual folder the API exposes listing currently-active labs) and matches its entries against the full lab list *by basename*, since the Running folder's entries lack the `.unl` suffix and full path that the regular folder listing returns:

```python
running_names = {lab.get('file', '') for lab in data.get('data', {}).get('labs', [])}
for path in all_labs:
    basename = os.path.splitext(os.path.basename(path))[0]
    if basename in running_names:
        result.append(path)
```

This is effectively a **join** between two separately-fetched result sets on a derived key (basename-without-extension) rather than the full path, because the two API endpoints don't return the same path format for the same lab. If exactly one lab comes back running, it's auto-selected with no prompt; otherwise the full list is shown with running labs marked and sorted first — the auto-detection is a convenience, never a hard requirement, and always falls through cleanly to manual selection.

---

## 9. Testing philosophy for this pipeline

`tests.py` covers this module's **pure logic** directly: `TestValidateVlanId` (12 cases covering both the universal 1–4094 bound and the Cisco-specific reserved ranges) and `TestVlanGroups` (13 cases covering the global/block/device-specific VLAN rendering across all four vendor Jinja2 blocks, verifying a VLAN declared in a block only appears in the rendered config of devices that are actually members of that block). Consistent with Guide 1's testing philosophy, nothing here mocks or drives the interactive menu loops themselves (`run_shared_wizard`, `_configure_device`) — those are verified by actually running the wizard end-to-end and reviewing the generated YAML/template output, since their correctness is really about the *interactive experience*, which isn't meaningfully expressible as a unit-test assertion.
