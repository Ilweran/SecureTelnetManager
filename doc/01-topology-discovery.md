# Elemmire — Topology Discovery Pipeline

**Scripts covered:** `topology_discovery.py` (entry point), `topology_core.py` (definitions), and the icon-sync sub-pipeline `fetch_icons.py` / `icon_fetch_core.py`.

This guide explains *how* the topology-discovery pipeline is built, not just what it does: the coding principles behind its structure, the algorithms underneath each stage, and the specific Python constructs used to implement them. It assumes you've read [Elemmire's README](../README.md) for the high-level picture.

---

## 1. Pipeline shape and the principle behind it

`topology_discovery.py` is deliberately thin. Its `main()` function is a straight-line script — connect, discover, merge, render — with no branching logic of its own:

```python
params = ConnectionParameters()
params.get_ssh_parameters()
params.get_eve_api_credentials()
client = EVENGApiClient(eve_host)
client.login(...)
lab_path = select_lab(client)
...
all_nodes, id_to_name = fetch_nodes(client, lab_path, display_names)
api_links = fetch_interface_topology(client, lab_path, all_nodes)
lldp_results = run_lldp_discovery(all_nodes, params, device_creds)
G = build_graph(all_nodes, api_links, lldp_results)
layers_used = classify_layers(G)
pos = compute_layout(G)
render_diagram(G, pos, lab_path, out_path, layers_used, icons_dir=ICONS_DIR)
```

Every noun in that flow (`all_nodes`, `api_links`, `lldp_results`, `G`, `layers_used`, `pos`) is the **output of one pure-ish transformation feeding the next**. This is a conscious design choice, and it's why `topology_core.py` is written as a collection of free functions rather than a class (contrast this with `wizard_core.py`'s `LabWizard` class — see [Guide 2](02-configuration-wizard.md) §2 for why that pipeline needed an object instead). There is no state that needs to persist *across* an interactive session here — each function receives everything it needs as arguments and returns a new value. That property is what makes `classify_layers`, `compute_layout`, and `resolve_icon_path` straightforward to unit-test in isolation (see `tests.py`) without mocking a class instance.

The runner/definitions split itself (`topology_discovery.py` vs `topology_core.py`) is mandated by this project's `CLAUDE.md` for any new functionality, but it also happens to reinforce the same principle: the entry point contains *only* orchestration and I/O sequencing (`print()` progress messages, `sys.exit()` on fatal errors), while every piece of actual logic — parsing, graph construction, layout math, rendering — lives in the importable, testable module.

---

## 2. Two independent evidence sources, merged

The core algorithmic idea of this pipeline is **triangulation**: EVE-NG's own topology data (Source A) and live LLDP discovery (Source B) are collected *independently* and only combined at the very end, in `build_graph()`. Neither source is assumed complete or authoritative on its own — LLDP is treated as more accurate when both report a link, but Source A fills in anything LLDP missed.

### 2a. Source A — deriving links from shared virtual bridges

EVE-NG's node API doesn't return a link list directly on most builds; instead each node's interfaces carry a `network_id`. Two interfaces on *different* nodes that share the same non-zero `network_id` are patched into the same virtual wire in the EVE-NG canvas. `build_api_topology()` implements this as a **grouping algorithm**:

1. Build `network_id -> [(node, interface), ...]` by scanning every node's interface list.
2. Any group with **exactly two** members is a genuine point-to-point link; emit it. Groups of one (patched to nothing) or more than two (a shared segment/bridge, not a direct link) are skipped.

This is the same shape as a classic "group by key, then filter by group size" pattern you'd use for deduplication — here used to recover pairwise structure from a flat interface list.

### 2b. Source B — LLDP text parsing per vendor

`run_lldp_discovery()` connects to every configurable node over the SSH→Telnet tunnel (see [Guide 3](03-device-deployment.md) §3 for the tunnel mechanics — the same `SecureTelnetManager` class is reused here), disables paging, and issues the vendor-appropriate LLDP command:

```python
LLDP_COMMAND = {
    'cisco_ios':     'show lldp neighbors detail',
    'cisco_nxos':    'show lldp neighbors detail',
    'arista_eos':    'show lldp neighbors detail',
    'juniper_junos': 'show lldp neighbors',
}
```

The raw CLI text then goes through a **vendor-specific text parser** — `_parse_lldp_cisco`, `_parse_lldp_arista`, `_parse_lldp_juniper` — dispatched by `parse_lldp(vendor, raw_text)`, a simple dict-lookup dispatcher:

```python
_LLDP_PARSERS = {
    'cisco_ios': _parse_lldp_cisco, 'cisco_nxos': _parse_lldp_cisco,
    'arista_eos': _parse_lldp_arista, 'juniper_junos': _parse_lldp_juniper,
}
```

Each parser is a **line-oriented mini state machine**: CLI output doesn't come as structured data, so the parser walks the text line-by-line, uses a regex to recognize the start of a new neighbor record (e.g. a line beginning with `Local Intf:` or `Chassis id:`), and accumulates fields into a dict until the next record-start line (or end of text) triggers a "flush" of the completed record into the results list. This *accumulate-then-flush* pattern is the standard technique for parsing any semi-structured, record-oriented text where records are visually separated but not machine-delimited — you'll see the same shape in log parsers, `/proc` file parsers, and INI-like config readers.

Arista's parser (`_parse_lldp_arista`) is the clearest example — it defines an explicit local `_flush()` closure that's called both mid-loop (when a new record starts) and once more after the loop ends (to catch the final record, a detail that's easy to forget and a common source of off-by-one parsing bugs):

```python
def _flush():
    if current.get('local_if') and current.get('remote_name'):
        results.append((current['local_if'], current['remote_name'], current.get('remote_if', '')))
...
for line in text.splitlines():
    if line.startswith('Interface'):
        _flush()
        current = {}
    ...
_flush()   # catch the last record after the loop
```

### 2c. Merging: LLDP first, API fills gaps

`build_graph()` (see §4 below for the full dedup algorithm) adds every LLDP-derived edge first, then walks the API links and **only** adds one if no LLDP edge already exists for that exact node pair. This ordering encodes the project's trust model directly in code structure: LLDP reflects what the devices themselves currently observe on the wire (accurate, but requires every device to be up and LLDP-enabled), while the API reflects the EVE-NG canvas's static cabling (always available, but doesn't know if a cable is actually passing traffic).

---

## 3. Layer classification: a two-tier heuristic

`classify_layers(G)` assigns every node a `core` / `distribution` / `access` / `unknown` layer so the diagram can be drawn as a hierarchy. It's a genuinely interesting small algorithm because it has to work whether or not the lab follows any naming convention at all:

**Tier 1 — name-pattern regex**, checked in priority order:

```python
LAYER_PATTERNS = [
    ('core',         re.compile(r'(?i)(^cr\d|[-_]cr\d|core|backbone|^sp\d|[-_]sp\d|spine)')),
    ('distribution', re.compile(r'(?i)(^ds\d|[-_]ds\d|dist|distribution|^agg\d|[-_]agg|aggregat)')),
    ('access',       re.compile(r'(?i)(^as\d|[-_]as\d|acc|access|leaf|edge|sw\d+$)')),
]
```

Each pattern is tried against every node name, first match wins (this is why the list order matters — `core` is checked before `access`, so a node named `core-sw1` doesn't get mis-classified by the trailing `sw\d+$` rule in the access pattern).

**Tier 2 — degree-heuristic fallback**, used *only* when Tier 1 classified nothing (i.e. the lab uses no recognizable naming convention) and the graph has at least one edge:

```python
if named == 0 and G.number_of_edges() > 0:
    degrees    = dict(G.degree())
    max_degree = max(degrees.values())
    for node in G.nodes:
        d = degrees[node]
        if max_degree >= 4 and d >= max(3, int(max_degree * 0.75)):
            G.nodes[node]['layer'] = 'core'
        elif d >= 2:
            G.nodes[node]['layer'] = 'distribution'
        else:
            G.nodes[node]['layer'] = 'access'
```

This is a graph-theoretic proxy: in a spine-leaf or core-distribution-access fabric, the nodes with the *highest degree* (most connections) are structurally the aggregation points, purely by the topology's shape, independent of what anyone named them. `MultiGraph.degree()` (see §4) counts parallel edges too, which is arguably *more* correct here — a spine with two cables to every leaf is more "core-like" than one with a single cable each, and the degree heuristic now reflects that.

**Tier 3** is a trivial fallback: if nothing matched and there are no edges at all (an isolated single-node "lab"), every node just becomes `access`.

---

## 4. Building the graph as a `MultiGraph`, and a lesson in text-based deduplication

`build_graph()` returns an `nx.MultiGraph`, not a plain `nx.Graph`. This matters because two devices can legitimately be connected by more than one physical cable (e.g. port-channel members) — a plain `Graph` can only ever hold one edge between a given pair of nodes, so a second parallel link would either be silently dropped or overwrite the first one's data.

The harder problem this function solves is **deduplicating reciprocal LLDP reports** without over-merging genuine parallel links. Every physical link between two LLDP-queried devices is normally reported *twice* — once from each end — and those two reports must collapse into a single edge. The naive approach is to build a key from `(local_interface, remote_interface)` and dedupe on that. **This fails in practice**, because the same physical port is described in different textual forms depending on who's talking about it: Arista's `show lldp neighbors` abbreviates the *local* port (`Et3`) but reports the *remote* port in its full canonical form (`Ethernet3`), and the EVE-NG API uses yet a third abbreviation (`Eth3`). A key built from those strings never matches across the two sides' reports, so a naive dedup silently produces a duplicate edge for nearly every link in the lab.

The fix here uses a **canonical-representative** pattern instead of string matching — the same idea used in distributed systems to avoid double-processing a symmetric relationship (e.g. "only the node with the smaller ID initiates"):

```python
def _has_reciprocal_report(remote_name, src_name):
    return any(neighbor == src_name for _, neighbor, _ in lldp_results.get(remote_name, []))

for src_name, neighbors in lldp_results.items():
    for local_if, remote_name, remote_if in neighbors:
        if remote_name < src_name and _has_reciprocal_report(remote_name, src_name):
            continue   # trust only the lexicographically-smaller side's report
        G.add_edge(src_name, remote_name, ...)
```

Only the report from the **alphabetically-smaller node name** is trusted, and *only* when the other side actually confirms the link back (checked by node name, never by interface text). If a device didn't report the reciprocal link — an asymmetric or one-sided LLDP capture, which does happen in practice — its one-sided report is kept rather than silently dropped. Because this rule only ever compares *node names*, never interface strings, it's completely immune to the abbreviated-vs-canonical naming mismatch, and because it operates per *(local port, neighbor)* entry rather than per *node pair*, it naturally leaves genuine parallel links (two different local ports to the same neighbor) untouched — they're just two different entries in the same node's own report, never subject to the reciprocity check against each other.

The API-link merge step, by contrast, deliberately stays coarse: `if G.has_edge(src, dst): continue` skips *any* API link for a pair that already has at least one LLDP edge, trusting LLDP fully for that pair rather than trying to reconcile interface-level detail against a second unreliable naming scheme.

Every edge also carries explicit `src_name` / `src_if` / `dst_name` / `dst_if` attributes, set once at creation time — this is what lets the rendering code (§6) anchor each interface label to its true endpoint later, rather than trying to reverse-engineer "which side was which" from `networkx`'s internal edge-tuple ordering (which is not guaranteed to match the order you called `add_edge()` in).

---

## 5. Hierarchical layout: a small, deterministic geometry algorithm

`compute_layout(G)` positions every node in a `(x, y)` unit-square-ish coordinate space, with no external graph-layout library (no `spring_layout`, no Graphviz) — because a spine-leaf/core-access diagram should look like a *hierarchy*, not an organically force-settled blob.

```python
for layer, nodes in layer_groups.items():
    y = LAYER_Y.get(layer, 0.0)
    n = len(nodes)
    for i, node in enumerate(nodes):
        pos[node] = ((i + 1) / (n + 1), y)
```

- **Y** is a fixed constant per layer (`LAYER_Y = {'core': 3.0, 'distribution': 2.0, 'access': 1.0, 'unknown': 0.0}`), so rows never overlap and core always renders above access.
- **X** uses the `(i + 1) / (n + 1)` formula rather than the more obvious `i / (n - 1)`. The difference matters: `i / (n-1)` places the first and last node exactly at `x=0` and `x=1` (the plot edges, and undefined for `n=1`), while `(i+1)/(n+1)` insets every node from both edges *and* centers a single node at exactly `x=0.5` with no division-by-zero risk. This is a one-line fix for a real edge case (a layer with exactly one node) that would otherwise crash or look wrong.

Nodes are `sorted()` within each layer before assigning `x`, so re-running discovery on an unchanged lab produces a stable, reproducible layout rather than one that shuffles based on dict/set iteration order.

---

## 6. Rendering: icons, per-node fallback, and the parallel-edge geometry

`render_diagram()` is the pipeline's most visually complex stage, and it's built around one governing principle: **every node and every edge degrades independently and gracefully**. There is no single "if icons are available, use the icon renderer; otherwise use the dot renderer" branch at the top of the function — instead, each node is resolved individually, so a lab with 9 nodes that have valid icons and 1 that doesn't still renders 9 icons and exactly 1 dot, rather than falling back to 10 dots because of that one node.

### 6a. Icon resolution as a priority chain

```python
def resolve_icon_path(node_attrs, icons_dir):
    if not icons_dir or not os.path.isdir(icons_dir):
        return None
    icon_name = (node_attrs.get('icon') or '').strip()
    if icon_name:
        candidate = os.path.join(icons_dir, icon_name)
        if os.path.isfile(candidate):
            return candidate
    key = (node_attrs.get('vendor', 'unknown'), node_attrs.get('device_type', 'unknown'))
    fallback_name = ICON_FALLBACK_MAP.get(key)
    if fallback_name and os.path.isfile(os.path.join(icons_dir, fallback_name)):
        return os.path.join(icons_dir, fallback_name)
    generic = os.path.join(icons_dir, GENERIC_ICON_FILENAME)
    return generic if os.path.isfile(generic) else None
```

This is a **chain-of-responsibility** pattern (each tier either resolves the request or passes it to the next, more general tier) applied to icon lookup: EVE-NG's own per-node `icon` field (the most authoritative — EVE-NG itself already decided which icon matches this exact template) is tried first, then a `(vendor, device_type)` lookup table, then one hardcoded generic icon, then `None` — which the caller interprets as "draw the legacy colored dot for this node instead." Because it's a pure function of a dict and a directory path (no I/O side effects beyond `os.path` checks, no network calls), it's directly unit-testable with `tempfile.mkdtemp()` fixtures — see `TestResolveIconPath` in `tests.py`.

### 6b. SVG icons: rasterizing, and a text-preprocessing workaround

Many EVE-NG servers assign SVG (not PNG) as the default icon for newer templates. `matplotlib.image.imread` can't read SVG at all, so `rasterize_svg()` converts it to a raster array via `svglib` + `reportlab` (chosen specifically because both install via `pip3` with no system library dependency, unlike `cairosvg`, which needs `libcairo` present on the host):

```python
drawing = svg2rlg(io.BytesIO(svg_bytes))
scale = target_px / max(drawing.width, drawing.height)
drawing.width  *= scale
drawing.height *= scale
drawing.scale(scale, scale)
renderPM.drawToFile(drawing, buf, fmt='PNG')
```

Sizing is normalized to a **target pixel size independent of the source's native resolution** — this matters because `matplotlib`'s `OffsetImage(zoom=...)` scales relative to an image's *own* pixel dimensions, and the raster PNG icons in EVE-NG's set are tiny (32–65px) while SVGs rasterize much larger by default; without this normalization, SVG and PNG icons would render at wildly different on-page sizes side by side (this was an actual bug caught during development — see the git history for `topology_core.py`).

A more interesting problem: some SVG icons embed *another SVG document* inside an `<image>` tag via a base64 data URI (e.g. the Tux penguin badge on `Server-2D-Linux-S.svg`). `svglib` can rasterize an embedded raster image (PNG/JPEG) but has no support for a nested SVG-in-SVG embed — it silently drops it, leaving the rest of the icon's vector artwork intact but missing the badge. `_inline_nested_svg_data_uris()` works around this with a **text-level preprocessing pass**, executed *before* the SVG is ever parsed as XML:

```python
_NESTED_SVG_IMAGE_RE = re.compile(r'((?:xlink:)?href)="data:image/svg\+xml;base64,([^"]+)"')

def _replace(match):
    attr, b64_data = match.group(1), match.group(2)
    nested_svg_bytes = base64.b64decode(b64_data)
    png_bytes = _svg_bytes_to_png_bytes(nested_svg_bytes)   # rasterize the nested SVG on its own
    png_b64 = base64.b64encode(png_bytes).decode('ascii')
    return '{}="data:image/png;base64,{}"'.format(attr, png_b64)

svg_text = _NESTED_SVG_IMAGE_RE.sub(_replace, svg_text)
```

This is a general-purpose technique worth internalizing: when a downstream parser/renderer has a known gap in what it understands, sometimes the pragmatic fix is a regex-based **text substitution pass that transforms the input into a form the existing tool already handles**, rather than replacing the tool or hand-writing a parser for the missing feature. It's less "correct" than fixing `svglib` itself, but it's a handful of lines, has no new dependency, and directly solves the observed problem.

### 6c. Parallel edges: perpendicular offset, not curves

An earlier version of this renderer drew parallel links (e.g. two port-channel members between the same pair of switches) as curved Bezier arcs. That was replaced with straight, perpendicular-offset lines after real-world testing showed the curves made a dense, multi-node lab diagram hard to read. The current geometry is a small, self-contained vector-math function:

```python
def _perp_offset(p0, p1, offset):
    dx, dy = p1[0] - p0[0], p1[1] - p0[1]
    length = (dx ** 2 + dy ** 2) ** 0.5
    if length == 0 or offset == 0:
        return p0, p1
    nx_, ny_ = -dy / length, dx / length   # unit normal to the p0->p1 line
    return ((p0[0] + nx_ * offset, p0[1] + ny_ * offset),
            (p1[0] + nx_ * offset, p1[1] + ny_ * offset))
```

The unit normal to a 2D vector `(dx, dy)` is `(-dy, dx)` (rotate 90°), normalized by dividing by the vector's length. Multiple parallel edges between the same node pair are assigned symmetric offsets around zero — `(i - (n-1)/2) * OFFSET_SPACING` for `i` in `0..n-1` — so a single edge (`n=1`) always gets `offset=0`, i.e. exactly the direct line, and two edges get `-spacing/2` and `+spacing/2`. Interface labels are placed by simple linear interpolation along the *already-offset* line (`p0 + (p1-p0) * 0.20` and `* 0.80`), so a label always sits near its own real endpoint regardless of the line's on-screen angle — this directly fixed a real bug where a single label centered on a diagonal edge's midpoint read backwards to a viewer, because there was no visual tie between "which half of the label text" and "which end of the line."

### 6d. Per-node fallback and z-order

Nodes that don't resolve an icon are collected into a `dot_nodes` list during the main loop and drawn in **one batched call** at the end via `nx.draw_networkx_nodes(..., nodelist=dot_nodes, ...)` rather than one `scatter()` call per node — a small but deliberate efficiency choice (`matplotlib`'s collection-based drawing is much cheaper than many individual patches for anything beyond a handful of nodes). Layering is controlled explicitly via `zorder`: layer bands at `zorder=0`, edges at `zorder=1`, colored halos at `zorder=2`, icons at `zorder=3`, interface labels at `zorder=4` — so labels are always readable on top, and icons always sit above the lines terminating at them.

---

## 7. The icon-sync sub-pipeline (`fetch_icons.py` / `icon_fetch_core.py`)

This is a small, standalone runner+definitions pair, structurally identical in spirit to the main pipeline, that populates `assets/eve_icons/` from the EVE-NG server over SFTP.

**Path discovery as another chain-of-responsibility:** `find_remote_icons_dir()` doesn't assume a path — it *confirms* one by SFTP-`stat`-ing each candidate in priority order (`/opt/unetlab/html/images/icons`, then an OVF/Pro variant), raising `FileNotFoundError` only if none exist, at which point the runner asks the user for a manual path. This is the same "try things in priority order, fall through" shape as icon resolution in §6a — a recurring idiom in this codebase whenever a value can be resolved multiple ways but shouldn't be blindly assumed.

**Recursive directory mirroring** (`list_remote_tree`) is a straightforward depth-first recursion over `sftp.listdir_attr()` results, using `stat.S_ISDIR(entry.st_mode)` to distinguish files from subdirectories — it also explicitly skips any entry whose name starts with `.`, because the real EVE-NG icons directory turned out to be under its own local `.git` (version-controlled by EVE-NG's maintainers on the server itself), and a naive full mirror pulled ~180 unrelated git-internal files.

**No new dependency for file transfer:** `paramiko.SFTPClient.from_transport(ssh_client.get_transport())` reuses the *same* authenticated SSH connection object the rest of the project already knows how to open (mirroring `SecureTelnetManager.connect_via_ssh()`'s exact `paramiko.SSHClient()` + `AutoAddPolicy()` pattern), rather than pulling in the separate `scp` PyPI package — `paramiko` already provides everything needed.

---

## 8. Testing philosophy for this pipeline

`tests.py` only unit-tests the **pure** functions from this module: the three LLDP parsers and their dispatch, `build_api_topology`, `classify_layers` (including the degree-heuristic fallback path), `compute_layout`, and `resolve_icon_path`. It deliberately does *not* test `render_diagram` itself (no pixel-level assertions on the output JPEG) or anything that requires a live SSH/Telnet/API connection — those are verified manually by actually running the pipeline against a lab and inspecting the output image, which is a judgment call this project makes consistently: **pure logic gets unit tests; I/O-bound and visual output get manual verification**.
