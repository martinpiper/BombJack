#!/usr/bin/env python3
"""MegaWang SDF checker, v1.0. Python 3.9+, standard library only.

Audit a LOGICAL export (functional pin names), with optional routed Proteus BOM:
  python sdfcheck.py audit APU-Old-logical.SDF --bom "Bill Of Materials APU - Routed.csv"
  python sdfcheck.py audit APU-Old-logical.SDF --switch DSW3=1,7 --all-loads
  python sdfcheck.py audit APU-Old-logical.SDF --json > report.json

Compare either two LOGICAL or two PHYSICAL exports (same mode):
  python sdfcheck.py compare old-physical.SDF new-physical.SDF
  python sdfcheck.py compare old-logical.SDF new-logical.SDF --json

Run built-in tests: python sdfcheck.py selftest

The audit is a static, DC worst-case check and structural timing review, NOT a
simulation or a timing sign-off. Physical exports are supported for revision
comparison, not pin-function audit. Net numbers (#nnnnn) are not identities.
No actual bus contention proof, analogue loading, metastability probability,
clock-skew calculation, timing closure, or logic-family compatibility check.
Unmodelled loads and off-board connections are reported as incomplete budgets.

Current magnitudes are in mA (both high and low). Values are based on TI
commercial SN74LS datasheets at their specified test conditions. The default
LS logic load is 0.4 mA low/0.020 mA high ONLY for supported part profiles.
Check exact vendor suffix, conditions, voltage and operating temperature.
Sources: https://www.ti.com/lit/ds/symlink/sn74ls{part}.pdf
(e.g. sn74ls161a.pdf, sn74ls139.pdf, sn74ls74a.pdf, sn74ls273.pdf).
The 6264FAST model is not treated as a measured TTL load. LS244 high-drive
budget is conservative: 3 mA at specified VOH >= 2.4 V, not 15 mA at 2 V.
Use --input-load/--output-drive to provide verified part- or pin-specific values.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import unittest
from collections import defaultdict, deque
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit

VERSION = "1.0"
# Profiles use low/high current magnitudes. Pattern matches logical pin spelling.
# Source references: TI SN74LS00/04/08/10/11/20/32/74A/85/138/139A/153/157/
# 161A/164/244/251/273/283/373/682, recommended operating and electrical tables.
# LS20 datasheet (not a conflicting product-page summary) specifies 8 mA.
GATES = {"00", "02", "04", "08", "10", "11", "20", "21", "30", "32", "86"}
# Only types present in example or individually checked are budgeted.
STANDARD = {"00", "04", "08", "10", "11", "20", "32", "74", "85", "138",
            "139", "153", "157", "161", "164", "244", "251", "273", "283", "373", "682"}
INPUT_DEFAULT = (.4, .020)
OUTPUT_DEFAULT = (8., .4)
INPUT_SPECIAL = {
    "74": [(r"R|S|CLR|PRE|MR", (.8, .040))],
    "85": [(r"A[<>]B", (.4, .020)), (r".*", (1.2, .060))],
    "138": [(r"A|B|C", (.2, .020))],
    "153": [(r"[12]E|[12]G", (.2, .020))],
    "157": [(r"A/B|E|G|S", (.8, .040))],
    "161": [(r"CLK|LOAD|ENT", (.8, .040))],
    "251": [(r"OE|G|E", (.2, .020))],
    "283": [(r"[AB]\d+", (.8, .040))],
    "682": [(r"P\d+", (.2, .020)), (r"Q\d+", (.4, .020))],
    "244": [(r".*", (.2, .020))],
}
OUTPUT_SPECIAL = {"244": (24., 3.), "251": (8., 2.6), "373": (24., 2.6), "682": (24., .4)}
COUNTERS = {"160", "161", "162", "163", "190", "191", "192", "193"}
DECODERS = {"138", "139"}
COMBINATIONAL = GATES | DECODERS | {"85", "151", "153", "157", "158", "251",
                                   "283", "682", "688", "244", "245", "541"}
CLOCKED = COUNTERS | {"74", "164", "165", "174", "175", "273", "374", "377", "574"}
ASYNC_RESET = {"74", "160", "161", "164", "165", "174", "175", "273"}
# These models have not been fully audited against all source data tables.
# Keep unknowns unknown rather than silently giving them a standard load.
UNVERIFIED = set()
PORT_TYPES = {"IT", "OT", "LBL", "PR", "PT"}
POWER_NAMES = {"GND", "VCC", "VDD", "VCC/VDD", "VSS", "VEE"}
STOCK_RE = re.compile(r"(?<![A-Z0-9])(?:SN|DM|MC|HD|N|CD)?74(LS|ALS|HCT|ACT|HC|F|S)(\d+)", re.I)
GENERIC_RE = re.compile(r"^74(?:LS|ALS|HCT|ACT|HC|F|S)?(\d+)", re.I)


def split_fields(line):
    # Proteus quotes values containing commas, including KEY="a,b".
    return [x.strip().strip('"') for x in re.split(r',(?=(?:[^"]*"[^"]*")*[^"]*$)', line)]


def properties(fields):
    return {k.strip().upper(): v.strip().strip('"')
            for field in fields if "=" in field
            for k, v in [field.split("=", 1)]}


def norm_pin(pin):
    return pin.upper().replace("$", "").replace(" ", "")


def stock_part(value):
    m = STOCK_RE.search(unquote(value or ""))
    return ("74" + m[1].upper() + m[2]) if m else None


def stock_identity(stock):
    """Ignore retailer URL query/session parameters, retain precise part suffix."""
    if not stock:
        return ""
    if "://" in stock:
        return unquote(urlsplit(stock).path).rstrip("/").split("/")[-1].upper()
    return stock.strip().upper()


def generic_number(model):
    m = GENERIC_RE.match(model or "")
    return m[1] if m else None


def part_base(ref):
    return ref.split(":", 1)[0]


def unnamed(name):
    return bool(re.fullmatch(r"#\d+", name))


def is_nc(name):
    return name.upper() in {"{NC}", "NC", "N/C"} and name.startswith("{")


@dataclass(frozen=True, order=True)
class Pin:
    ref: str
    kind: str
    pin: str = ""

    @property
    def label(self):
        return self.ref + ("." + self.pin if self.pin else "")

    @property
    def identity(self):
        return (self.ref, self.pin)


@dataclass
class Part:
    ref: str
    model: str
    value: str
    props: dict
    fitted: str | None = None
    source: str = ""
    stock_code: str = ""

    @property
    def number(self):
        return generic_number(self.fitted or self.model)

    @property
    def virtual(self):
        return self.props.get("PACKAGE", "").upper() == "NULL" or self.props.get("GROUP", "").upper() == "DEBUG"


@dataclass
class SDF:
    path: str
    parts: dict
    nets: dict
    netprops: dict
    mode: str
    warnings: list


def read_sdf(path):
    lines = Path(path).read_text(encoding="utf-8-sig", errors="strict").splitlines()
    if not lines or "SCHEMATIC DESCRIPTION FORMAT" not in lines[0].upper():
        raise ValueError(f"{path}: not an ISIS SDF export")
    headers = {}
    for i, line in enumerate(lines):
        m = re.fullmatch(r"\*([A-Z]+),\s*(\d+)\s*", line.strip())
        if m:
            headers[m[1]] = (i, int(m[2]))
    if not {"PARTLIST", "NETLIST"} <= headers.keys():
        raise ValueError(f"{path}: missing PARTLIST or NETLIST")
    def section(name):
        start, count = headers[name]
        end = min((i for i, _ in headers.values() if i > start), default=len(lines))
        return lines[start+1:end], count
    parts = {}
    rows, count = section("PARTLIST")
    for line in rows:
        if not line.strip():
            continue
        f = split_fields(line)
        if len(f) < 3:
            raise ValueError(f"{path}: bad part record {line!r}")
        ref, model, value = f[:3]
        if ref in parts:
            raise ValueError(f"{path}: duplicate part {ref}")
        parts[ref] = Part(ref, model, value, properties(f[3:]))
    if len(parts) != count:
        raise ValueError(f"{path}: PARTLIST declared {count}, read {len(parts)}")
    nets, netprops = {}, {}
    rows, count = section("NETLIST")
    rows = [x.strip() for x in rows if x.strip()]
    i = 0
    while i < len(rows):
        f = split_fields(rows[i])
        if len(f) < 2 or not f[1].isdigit():
            raise ValueError(f"{path}: invalid net header {rows[i]!r}")
        name, n = f[0], int(f[1])
        i += 1
        if name in nets or i+n > len(rows):
            raise ValueError(f"{path}: duplicate or truncated net {name}")
        pins = []
        for line in rows[i:i+n]:
            p = split_fields(line)
            if len(p) not in (2, 3):
                raise ValueError(f"{path}: invalid connection {line!r}")
            pins.append(Pin(p[0], p[1].upper(), p[2] if len(p) == 3 else ""))
        nets[name], netprops[name] = pins, properties(f[2:])
        i += n
    if len(nets) != count:
        raise ValueError(f"{path}: NETLIST declared {count}, read {len(nets)}")
    logic_pins = [p for pins in nets.values() for p in pins if p.ref in parts
                  and generic_number(parts[p.ref].model) and p.kind in {"IP", "OP", "TS"} and p.pin]
    numeric = sum(p.pin.isdigit() for p in logic_pins)
    mode = ("physical" if numeric > len(logic_pins)/2 else "logical") if logic_pins else "unknown"
    warnings = []
    locations = defaultdict(set)
    unknown = set()
    for n, pins in nets.items():
        for p in pins:
            if p.ref in parts and p.pin:
                locations[p.identity].add(n)
            elif p.kind not in PORT_TYPES and p.ref not in parts:
                unknown.add(p.label)
    for pin, ns in sorted(locations.items()):
        if len(ns) > 1:
            warnings.append(f"Pin {'.'.join(pin)} appears on multiple nets: {', '.join(sorted(ns))}")
    if unknown:
        warnings.append("Endpoints without part records: " + ", ".join(sorted(unknown)))
    return SDF(str(path), parts, nets, netprops, mode, warnings)


def read_bom(path):
    refs = {}
    with open(path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames or not {"References", "Stock Code"} <= set(reader.fieldnames):
            raise ValueError("BOM needs References and Stock Code columns")
        for row in reader:
            for ref in re.split(r"[,;]", (row.get("References") or "").strip()):
                ref = ref.strip()
                if ref:
                    if ref in refs and refs[ref] != row:
                        raise ValueError(f"Duplicate BOM reference: {ref}")
                    refs[ref] = row
    return refs


def assign_parts(sdf, bom, assume_ls=True):
    notes = []
    assumed = []
    for p in sdf.parts.values():
        row = bom.get(part_base(p.ref), {})
        raw_bom = (row.get("Stock Code") or "").strip()
        raw_sdf = p.props.get("CODE", "").strip()
        bstock = stock_part(raw_bom)
        sstock = stock_part(raw_sdf)
        if raw_bom and raw_sdf and stock_identity(raw_bom) != stock_identity(raw_sdf):
            notes.append(f"{p.ref}: BOM stock differs from SDF stock; BOM used")
        p.stock_code = raw_bom or raw_sdf
        if raw_bom:
            p.fitted, p.source = bstock, "BOM"
        elif raw_sdf:
            p.fitted, p.source = sstock, "SDF stock"
        elif stock_part(p.model):
            p.fitted, p.source = stock_part(p.model), "model"
        elif assume_ls and generic_number(p.model):
            p.fitted, p.source = "74LS" + generic_number(p.model), "assumed LS"
            if not p.virtual:
                assumed.append(p.ref)
        else:
            p.fitted, p.source = None, "unknown"
    if bom:
        real = {part_base(p.ref) for p in sdf.parts.values() if not p.virtual}
        missing = sorted(real - bom.keys())
        extra = sorted(bom.keys() - {part_base(p.ref) for p in sdf.parts.values()})
        if missing:
            notes.append("SDF packaged references absent from BOM: " + ", ".join(missing))
        if extra:
            notes.append("BOM references absent from analysed schematic: " + ", ".join(extra))
    if assumed:
        notes.append("Generic model assumed LS (no precise stock): " + ", ".join(assumed))
    return notes


def parse_switch(s):
    ref, sep, values = s.partition("=")
    if not sep or not ref:
        raise ValueError("Use --switch DSW3=1,7 or --switch DSW3= (all open)")
    positions = {int(x) for x in values.split(",") if x.strip()}
    if any(x < 1 for x in positions):
        raise ValueError("DIP positions begin at 1")
    return ref, positions


def effective_nets(sdf, overrides):
    # Union-find. A physical {NC} bucket is not a wire; audit only logical.
    parent = {n: n for n in sdf.nets}
    def root(n):
        while parent[n] != n:
            parent[n] = parent[parent[n]]
            n = parent[n]
        return n
    pin_net = {p.identity: n for n, pins in sdf.nets.items() if not is_nc(n)
               for p in pins if p.ref in sdf.parts and p.pin}
    settings, notes = {}, []
    for ref, p in sdf.parts.items():
        if not p.model.upper().startswith("DIPSW"):
            continue
        n = int(p.props.get("ELEMENTS", re.search(r"(\d+)$", p.model)[1] if re.search(r"(\d+)$", p.model) else "8"))
        if ref in overrides:
            closed = overrides[ref]
        elif "SETPOINT" in p.props:
            mask = int(p.props["SETPOINT"], 0)
            closed = {i for i in range(1, n+1) if mask & (1 << (i-1))}
        else:
            closed = set()
            notes.append(f"{ref}: no SETPOINT; assumed all open, use --switch")
        if any(i > n for i in closed):
            raise ValueError(f"{ref}: invalid switch position")
        settings[ref] = sorted(closed)
        for i in closed:
            a, b = pin_net.get((ref, f"COM{i}")), pin_net.get((ref, f"NO{i}"))
            if a is None or b is None:
                notes.append(f"{ref} position {i}: contact missing from netlist")
            else:
                parent[root(b)] = root(a)
    if overrides.keys() - settings.keys():
        raise ValueError("Unknown DIP: " + ", ".join(sorted(overrides.keys() - settings.keys())))
    groups = defaultdict(list)
    for n in sdf.nets:
        groups[root(n)].append(n)
    nets, aliases = {}, {}
    for names in groups.values():
        names.sort(key=lambda n: (unnamed(n), n.upper()))
        # Prefer a meaningful name; preserve all aliases in reports.
        key = names[0]
        nets[key] = sorted(set(p for n in names for p in sdf.nets[n]))
        aliases[key] = names
    return nets, aliases, settings, notes


def parse_rating(s):
    key, sep, value = s.partition("=")
    if not sep:
        raise ValueError("Rating example: --input-load U71.CLK=0.8,0.04")
    pair = tuple(float(x) for x in value.split(","))
    if len(pair) != 2 or not all(0 <= x < float("inf") for x in pair):
        raise ValueError("Ratings must be nonnegative LOW,HIGH mA")
    return key.upper(), pair


def lookup_override(overrides, part, pin):
    for key in (part.ref+"."+pin, part_base(part.ref)+"."+pin,
                (part.fitted or part.model)+"."+pin, part.ref,
                part_base(part.ref), part.fitted or part.model):
        if key.upper() in overrides:
            return overrides[key.upper()]
    return None


def input_rating(part, pin, overrides):
    v = lookup_override(overrides, part, pin)
    if v is not None:
        return v
    # AS6C6264 leakage is not guessed from its simulation device type.
    if not part.fitted or not part.fitted.startswith("74LS") or part.number not in STANDARD - UNVERIFIED:
        return None
    for pattern, v in INPUT_SPECIAL.get(part.number, []):
        if re.fullmatch(pattern, norm_pin(pin)):
            return v
    return INPUT_DEFAULT


def output_rating(part, pin, overrides):
    v = lookup_override(overrides, part, pin)
    if v is not None:
        return v if all(v) else None
    if not part.fitted or not part.fitted.startswith("74LS") or part.number not in STANDARD - UNVERIFIED:
        return None
    return OUTPUT_SPECIAL.get(part.number, OUTPUT_DEFAULT)


def role(part, pin):
    k, n = part.number, norm_pin(pin)
    if k in CLOCKED and n in {"CLK", "CP", "CLOCK"}:
        return "clock"
    if k in ASYNC_RESET and n in {"MR", "CLR", "R", "S", "PRE", "RESET"}:
        return "async-control"
    if k in {"162", "163"} and n in {"MR", "CLR", "RESET"}:
        return "sync-reset"
    if k == "373" and n == "LE":
        return "latch-enable"
    if n in {"WE", "MEMWRITE", "WRITE", "WR"}:
        return "write-strobe"
    if k in COUNTERS and n in {"LOAD", "ENP", "ENT"}:
        return "counter-control"
    if n in {"OE", "CE", "CS"}:
        return "enable"
    return "input"


def kind_for_pin(part, p):
    # SDF is authoritative for direction; only functional inputs are loads.
    return role(part, p.pin) if p.kind == "IP" else "other"


def audit(sdf, bom=None, switches=None, limit=.8, input_overrides=None,
          output_overrides=None, include_virtual=False, assume_ls=True, extra_clock_threshold=8):
    if sdf.mode != "logical":
        raise ValueError("Audit requires LOGICAL SDF (pin names); PHYSICAL SDF is supported by compare.")
    bom = bom or {}
    notes = sdf.warnings + assign_parts(sdf, bom, assume_ls)
    nets, aliases, settings, sw_notes = effective_nets(sdf, switches or {})
    notes += sw_notes
    parts = {r: p for r, p in sdf.parts.items() if include_virtual or not p.virtual}
    ignored = len(sdf.parts)-len(parts)
    in_over, out_over = input_overrides or {}, output_overrides or {}
    findings, budgets = [], []
    def add(severity, rule, net, message, **kw):
        findings.append(dict(severity=severity, rule=rule, net=net, message=message, **kw))
    def display_net(n):
        return " / ".join(aliases[n])
    by_ref = defaultdict(list)
    roles_by_net, drivers_by_net = {}, {}
    critical_names = re.compile(r"(CLK|CLOCK|PCINCR|LATCHINSTR|USECACHE|RESET|FLUSHCACHE|MEWR|WRITEPULSE|WRITESLOT|MEWRSLOT|NEXTINSTR|INTERCEPTBUS|PASSTHROUGH)", re.I)
    for n, endpoints in nets.items():
        actual = [p for p in endpoints if p.ref in parts and p.pin]
        for p in actual:
            by_ref[p.ref].append((n, p))
        inputs = [p for p in actual if p.kind == "IP"]
        drivers = [p for p in actual if p.kind in {"OP", "TS"}]
        drivers_by_net[n] = drivers
        loads = [(p, input_rating(parts[p.ref], p.pin, in_over)) for p in inputs]
        known = [(p, v) for p, v in loads if v is not None]
        unknown = [p.label for p, v in loads if v is None]
        # Real passive connections and bidirectional pins are potential additional
        # loads. Closed DIP contacts were already collapsed; ignore those pins.
        extra = [p.label for p in actual if p.kind in {"PS", "IO"} and
                 not parts[p.ref].model.upper().startswith("DIPSW")]
        role_pins = [(p, role(parts[p.ref], p.pin)) for p in inputs]
        roles_by_net[n] = role_pins
        kinds = sorted(set(r for p, r in role_pins if r != "input"))
        is_control = bool(kinds or any(critical_names.search(a) for a in aliases[n]))
        power = any(a.upper() in POWER_NAMES or sdf.netprops.get(a, {}).get("CLASS", "").upper()=="POWER" for a in aliases[n])
        if power:
            continue
        if len([p for p in drivers if p.kind == "OP"]) > 1:
            add("review", "MULTIPLE_DRIVERS", n, "Multiple active output pins; check intentional drive topology.",
                pins=[p.label for p in drivers])
        if inputs and not drivers and not extra and not any(p.kind in {"IT", "PR", "PT"} for p in endpoints):
            # One-pin inputs typically unused, but some are logically don't care.
            if len(actual) == 1:
                add("review", "UNDRIVEN_INPUT", n, f"{inputs[0].label} has no connected driver; check intentional unused input.")
        if not inputs and not extra:
            continue
        lo = sum(v[0] for p,v in known)
        hi = sum(v[1] for p,v in known)
        for d in drivers:
            rating = output_rating(parts[d.ref], d.pin, out_over)
            if not rating:
                add("info", "UNKNOWN_DRIVER_RATING", n, f"{d.label}: no output-drive profile; DC budget unavailable.")
                continue
            ilo, ihi = rating
            ratio = max(lo/ilo, hi/ihi)
            budget = dict(net=n, aliases=aliases[n], driver=d.label, fitted=parts[d.ref].fitted,
                          source=parts[d.ref].source, stock_code=parts[d.ref].stock_code, driver_type=d.kind,
                          low_ma=round(lo, 6), high_ma=round(hi, 6),
                          low_limit_ma=ilo, high_limit_ma=ihi, utilization=round(ratio, 6),
                          loads=len(inputs), control=kinds, incomplete=bool(unknown or extra),
                          unknown_inputs=unknown, additional_connections=extra,
                          load_details=[{"pin":p.label,"fitted":parts[p.ref].fitted,
                                         "low_ma":v[0],"high_ma":v[1]} for p,v in known])
            budgets.append(budget)
            if ratio > 1.000001:
                sev, rule = "error", "FANOUT_OVER_LIMIT"
            elif ratio >= limit:
                sev, rule = "warning", "FANOUT_MARGIN"
            elif is_control and len(inputs) >= extra_clock_threshold:
                sev, rule = "review", "HEAVY_CONTROL"
            else:
                continue
            msg = (f"{d.label} ({parts[d.ref].fitted}): {len(inputs)} input pins; "
                   f"low {lo:.2f}/{ilo:g} mA, high {hi:.3f}/{ihi:g} mA "
                   f"({ratio*100:.0f}% worst utilization)")
            if unknown or extra:
                msg += "; additional unbudgeted connections"
            if parts[d.ref].source in {"assumed LS", "model"} or any(parts[p.ref].source=="assumed LS" for p,v in known):
                msg += "; relies on part-family assumptions"
            add(sev, rule, n, msg, driver=d.label)
    # Directed influence graph, NOT Boolean equivalence. Through combinational
    # nets and asynchronous controls only; stop at clocked data paths.
    edges = defaultdict(list)
    for ref, connected in by_ref.items():
        part = parts[ref]
        ins = [(n,p) for n,p in connected if p.kind=="IP"]
        outs = [(n,p) for n,p in connected if p.kind in {"OP","TS"}]
        for ni, pi in ins:
            for no, po in outs:
                if ni == no:
                    continue
                special_async = role(part, pi.pin)=="async-control"
                if part.number not in COMBINATIONAL and not special_async:
                    continue
                # Restrict channel-specific paths in multiplexers.
                if part.number in {"153","157","158"}:
                    mi, mo = re.match(r"([1-4])(?:X|A|B|E|G)", norm_pin(pi.pin)), re.match(r"([1-4])Y", norm_pin(po.pin))
                    if mi and mo and mi[1]!=mo[1]:
                        continue
                if part.number == "244":
                    # Common A/Y channel names: 1A1/1Y1, A1/Y1.
                    mi = re.fullmatch(r"([12]?)A([1-8])", norm_pin(pi.pin))
                    mo = re.fullmatch(r"([12]?)Y([1-8])", norm_pin(po.pin))
                    if mi and mo and mi.groups() != mo.groups():
                        continue
                edges[ni].append((no, f"{ref}.{pi.pin}->{po.pin}" + (" [async]" if special_async else "")))
    def paths(start, depth, allow_async=True):
        q=deque([(start, [])])
        seen={start}
        while q:
            n, trail=q.popleft()
            yield n, trail
            if len(trail)>=depth:
                continue
            for nn, via in sorted(edges[n]):
                if nn not in seen and (allow_async or "[async]" not in via):
                    seen.add(nn)
                    q.append((nn, trail+[via+" -> "+nn]))
    for n, role_pins in roles_by_net.items():
        clock_sinks=[p.label for p,r in role_pins if r=="clock"]
        async_sinks=[p.label for p,r in role_pins if r=="async-control"]
        for d in drivers_by_net[n]:
            part=parts[d.ref]
            if part.number in COMBINATIONAL:
                incoming=[(nn,p) for nn,p in by_ref[d.ref] if p.kind=="IP"]
                if clock_sinks:
                    clockish=[nn for nn,p in incoming if any(r=="clock" for _,r in roles_by_net[nn])
                              or any(re.search(r"CLK|CLOCK|PCINCR",a,re.I) for a in aliases[nn])]
                    other=[nn for nn,p in incoming if nn not in clockish and nn.upper() not in POWER_NAMES]
                    gated=bool(part.number in GATES and clockish and other)
                    add("review", "GATED_CLOCK" if gated else "DERIVED_CLOCK", n,
                        f"{d.label} ({part.fitted or part.model}) drives clocks: {', '.join(clock_sinks)}. "
                        + ("Clock and control combine in ordinary gate; check runt pulses and enable timing."
                           if gated else "Check edge count, pulse widths and combinational glitches."),
                        inputs=[nn for nn,p in incoming])
                if async_sinks:
                    add("review","COMBINATIONAL_ASYNC_CONTROL",n,
                        f"{d.label} drives asynchronous controls: {', '.join(async_sinks)}; check glitch and recovery/removal.")
    # Two or more Q outputs from the same binary counter into decoder select pins.
    for ref, part in sorted(parts.items()):
        if part.number not in DECODERS:
            continue
        groups=defaultdict(list)
        for n,p in by_ref[ref]:
            if p.kind!="IP" or norm_pin(p.pin) not in {"A","B","C"}:
                continue
            for d in drivers_by_net[n]:
                if parts[d.ref].number in COUNTERS and re.fullmatch(r"Q[0-3A-D]",norm_pin(d.pin)):
                    groups[d.ref].append((d.pin,p.pin,n))
        for counter, mapping in sorted(groups.items()):
            if len({p for p,_,_ in mapping}) < 2:
                continue
            vulnerable=[]
            for start,d in by_ref[ref]:
                if d.kind not in {"OP","TS"}:
                    continue
                hits=[]
                for n, trail in paths(start, 3, allow_async=False):
                    important=[p.label+":"+r for p,r in roles_by_net[n]
                               if r in {"clock","async-control","write-strobe","latch-enable"}]
                    if important or any(re.search(r"MEWR|WRITEPULSE|WRITESLOT|MEWRSLOT|PCINCR|LATCHINSTR|NEXTINSTR|USECACHE|FLUSHCACHE",a,re.I) for a in aliases[n]):
                        # Unselected switch outputs are not connected to any load.
                        if not important and not any(p.kind=="IP" for p in nets[n] if p.ref in parts):
                            continue
                        hits.append(dict(net=display_net(n), path=trail, sinks=important))
                if hits:
                    vulnerable.append(dict(output=d.label, net=display_net(start), targets=hits[:12]))
            add("review","COUNTER_DECODER",ref,
                f"{counter} -> {ref}: " + ", ".join(f"{q}->{a}" for q,a,n in mapping)
                + ". Multi-bit transitions or asynchronous clear can transiently decode another state; check real hardware.",
                counter=counter, decoder=ref, mapping=mapping, outputs=vulnerable)
    # Detect Q -> combinational/async influence -> same counter CLR/reset.
    for ref, part in sorted(parts.items()):
        if part.number not in COUNTERS & ASYNC_RESET:
            continue
        reset_nets={n for n,p in by_ref[ref] if p.kind=="IP" and role(part,p.pin)=="async-control"}
        found=None
        for n,p in by_ref[ref]:
            if p.kind!="OP" or not re.fullmatch(r"Q[0-3A-D]",norm_pin(p.pin)):
                continue
            for dest, trail in paths(n, 6):
                if dest in reset_nets and trail:
                    found=(p.label,dest,trail)
                    break
            if found:
                break
        if found:
            pin, n, trail=found
            add("review","ASYNC_RESET_FEEDBACK",n,
                f"{pin} can influence its own asynchronous reset through {len(trail)} stages; check self-terminating reset width.",
                counter=ref, path=trail)
    order={"error":0,"warning":1,"review":2,"info":3}
    findings.sort(key=lambda f:(order[f["severity"]],f["rule"],f["net"],f["message"]))
    budgets.sort(key=lambda b:(-b["utilization"],b["net"],b["driver"]))
    unbudgeted=sorted({p.fitted or p.model for p in parts.values()
                       if p.number and (not p.fitted or not p.fitted.startswith("74LS") or p.number not in STANDARD-UNVERIFIED)})
    if unbudgeted:
        notes.append("Unprofiled TTL parts (no assumed electrical ratings): "+", ".join(unbudgeted))
    return dict(version=VERSION,path=sdf.path,mode=sdf.mode,original_nets=len(sdf.nets),
                effective_nets=len(nets),parts=len(parts),ignored_virtual=ignored,
                switches=settings,notes=notes,findings=findings,budgets=budgets,
                part_inventory=[{"ref": p.ref, "model": p.model, "fitted_profile": p.fitted,
                                 "stock_code": p.stock_code,"source":p.source}
                                for p in sorted(parts.values(),key=lambda p:p.ref)],
                summary={s:sum(f["severity"]==s for f in findings) for s in order})


def compare(a,b,hardware_only=False):
    if a.mode != b.mode and "unknown" not in {a.mode,b.mode}:
        raise ValueError("Compare like with like: two logical or two physical SDF exports.")
    def groups(s):
        result={}
        for name,pins in s.nets.items():
            endpoints = frozenset(p.identity for p in pins if p.ref in s.parts and p.pin and
                         (not hardware_only or not s.parts[p.ref].virtual))
            # Unconnected physical pins in a Proteus {NC} bucket are distinct.
            if is_nc(name):
                for endpoint in endpoints:
                    result[frozenset([endpoint])] = "{NC}"
            elif endpoints:
                if endpoints in result:
                    raise ValueError(f"Ambiguous duplicate endpoint group on {name}")
                result[endpoints]=name
        return result
    ga,gb=groups(a),groups(b)
    def entries(s):
        return {p.ref:p for p in s.parts.values() if not hardware_only or not p.virtual}
    pa,pb=entries(a),entries(b)
    def signature(p):
        return (p.model,p.value,stock_identity(p.props.get("CODE","")),
                p.props.get("PACKAGE",""),p.props.get("SETPOINT",""),p.props.get("PINSWAP",""))
    def group_record(g,n):
        return {"net":n,"pins":[".".join(p) for p in sorted(g)]}
    changes=[]
    for ref in sorted(pa.keys() & pb.keys()):
        if signature(pa[ref])!=signature(pb[ref]):
            changes.append({"ref":ref,"old":signature(pa[ref]),"new":signature(pb[ref])})
    renames=[]
    for group in ga.keys() & gb.keys():
        old,new=ga[group],gb[group]
        if old!=new and not (unnamed(old) and unnamed(new)):
            if (old=="{NC}" and unnamed(new)) or (new=="{NC}" and unnamed(old)):
                continue
            renames.append({"old":old,"new":new,"pins":[".".join(p) for p in sorted(group)]})
    # Group-level add/remove avoids O(n²) adjacency expansion on big power nets.
    gone=[group_record(g,ga[g]) for g in ga.keys()-gb.keys()]
    added=[group_record(g,gb[g]) for g in gb.keys()-ga.keys()]
    # Port labels with no device endpoints are not wires; retain named ones
    # as separate presence/kind evidence. Includes external annotations on nets.
    def labels(s):
        return {(n,p.ref,p.kind) for n,ps in s.nets.items() if not unnamed(n)
                for p in ps if p.ref not in s.parts and p.kind in PORT_TYPES}
    la,lb=labels(a),labels(b)
    result=dict(old=a.path,new=b.path,mode=a.mode,hardware_only=hardware_only,
                part_added=sorted(pb.keys()-pa.keys()),part_removed=sorted(pa.keys()-pb.keys()),
                part_changed=changes,net_renamed=sorted(renames,key=lambda r:(r["old"],r["new"])),
                old_connections=sorted(gone,key=lambda r:(r["net"],r["pins"])),
                new_connections=sorted(added,key=lambda r:(r["net"],r["pins"])),
                label_removed=sorted(la-lb),label_added=sorted(lb-la),
                unchanged_groups=len(ga.keys()&gb.keys()))
    result["changed"]=any(result[k] for k in ("part_added","part_removed","part_changed","net_renamed","old_connections","new_connections","label_removed","label_added"))
    return result


def print_audit(r, all_loads=False):
    print(f"SDF CHECK {r['version']}: {r['path']}")
    print(f"{r['mode']}: {r['parts']} parts ({r['ignored_virtual']} virtual excluded); "
          f"{r['original_nets']} raw / {r['effective_nets']} effective nets")
    print("DIP closed positions: "+", ".join(f"{k}={','.join(map(str,v)) or '(none)'}" for k,v in r["switches"].items()))
    for n in r["notes"]:
        print("NOTE:",n)
    print("SUMMARY:",", ".join(f"{k}={v}" for k,v in r["summary"].items()))
    for f in r["findings"]:
        print(f"[{f['severity'].upper():7}] {f['rule']:28} {f['net']}: {f['message']}")
        for o in f.get("outputs",[]):
            print(f"          {o['output']} ({o['net']})")
            for t in o["targets"]:
                print("            -> "+(" -> ".join(t["path"]) or t["net"])+
                      ("; "+", ".join(t["sinks"]) if t["sinks"] else ""))
        if "path" in f:
            print("          "+" -> ".join(f["path"]))
    print("\nDRIVE BUDGETS (known loads only; * means incomplete)")
    for b in (r["budgets"] if all_loads else r["budgets"][:20]):
        print(f"{b['net']:29} {b['driver']:16} {b['fitted']:10} "
              f"L {b['low_ma']:6.2f}/{b['low_limit_ma']:<4g} H {b['high_ma']:6.3f}/{b['high_limit_ma']:<5g} "
              f"{100*b['utilization']:6.1f}% {'*' if b['incomplete'] else ''}")
        if all_loads:
            for x in b["load_details"]:
                print(f"  {x['pin']:24} {x['fitted'] or '?':9} L {x['low_ma']:.3f} H {x['high_ma']:.3f} mA")
            if b["incomplete"]:
                print("  Unbudgeted: "+", ".join(b["unknown_inputs"]+b["additional_connections"]))
    incomplete=sum(b["incomplete"] for b in r["budgets"])
    print(f"\n{incomplete} of {len(r['budgets'])} drive budgets have unbudgeted input/passive/IO connections.")
    print("Static review only. Unknown, bidirectional, passive and off-board loads are not included in totals.")


def print_compare(r):
    print(f"SDF DIFFERENCE: {r['old']} -> {r['new']} ({r['mode']})")
    print(f"{r['unchanged_groups']} unchanged endpoint groups. "
          +("Changes found." if r["changed"] else "No connectivity/selected part-property changes."))
    for k in ("part_added","part_removed","part_changed","net_renamed",
              "old_connections","new_connections","label_removed","label_added"):
        if r[k]:
            print(f"\n{k.upper()} ({len(r[k])})")
            for x in r[k]:
                if isinstance(x,dict) and "net" in x:
                    print(f"  {x['net']}: "+", ".join(x["pins"]))
                else:
                    print("  "+(x if isinstance(x,str) else json.dumps(x,ensure_ascii=False)))


def selftest():
    import tempfile
    class Tests(unittest.TestCase):
        def test_ratings(self):
            p=Part("U1","74161","",{}, "74LS161","stock")
            self.assertEqual(input_rating(p,"CLK",{}),(.8,.040))
            self.assertEqual(input_rating(p,"D0",{}),(.4,.020))
            p.fitted="74LS85"
            self.assertEqual(input_rating(p,"A0",{}),(1.2,.060))
            self.assertEqual(input_rating(p,"A<B",{}),(.4,.020))
            p.fitted="74LS157"
            self.assertEqual(input_rating(p,"$A$/B",{}),(.8,.040))
            self.assertEqual(input_rating(p,"D0",{}),(.4,.020))
        def test_stock(self):
            self.assertEqual(stock_part("https://mouser/SN74LS161ADR?query=1"),"74LS161")
            self.assertEqual(stock_part("SN74LS138DR"),"74LS138")
        def test_parser_diff_and_fanout(self):
            # synthetic counter and gate loads (10.0 mA, .5 mA)
            parts=["U0,74HC138,74HC138,CODE=SN74LS138DR","D1,DIPSW_8,DIPSW_8,SETPOINT=1,ELEMENTS=8"]
            parts += [f"U{i},7432,7432,CODE=SN74LS32DR" for i in range(1,17)]
            parts += [f"C{i},74161,74161,CODE=SN74LS161ADR" for i in range(1,5)]
            parts += ["F1:A,7474,7474,CODE=SN74LS74ADR"]
            def write(path, net, name="PCINCR"):
                entries=["U0,OP,Y5","D1,PS,COM1"]
                loads=["D1,PS,NO1"]+[f"U{i},IP,A" for i in range(1,17)]+[f"C{i},IP,CLK" for i in range(1,5)]+["F1:A,IP,CLK"]
                content=["ISIS SCHEMATIC DESCRIPTION FORMAT 8.0",f"*PARTLIST,{len(parts)}",*parts,
                         "*NETLIST,2",f"{net},{len(entries)}",*entries,f"{name},{len(loads)}",*loads]
                Path(path).write_text("\n".join(content)+"\n")
            with tempfile.TemporaryDirectory() as td:
                a,b=Path(td)/"a.sdf",Path(td)/"b.sdf"
                write(a,"#00001"); write(b,"#99999")
                aa,bb=read_sdf(a),read_sdf(b)
                self.assertFalse(compare(aa,bb)["changed"])
                r=audit(aa)
                budget=next(x for x in r["budgets"] if x["driver"]=="U0.Y5")
                self.assertAlmostEqual(budget["low_ma"],10)
                self.assertAlmostEqual(budget["high_ma"],.5)
                self.assertEqual(r["summary"]["error"],1)
                self.assertEqual(audit(aa,switches={"D1":set()})["summary"]["error"],0)
                write(b,"#99999","PC_NEXT")
                self.assertTrue(compare(aa,read_sdf(b))["changed"])
        def test_bom_and_hazards(self):
            with tempfile.TemporaryDirectory() as td:
                path=Path(td)/"bom.csv"
                path.write_text('References,Stock Code\n"U70,U145",SN74LS138DR\n"DIGITAL DATA",\n')
                bom=read_bom(path)
                self.assertIn("DIGITAL DATA",bom)
                self.assertNotIn("DIGITAL",bom)
                parts={k:Part(k,m,m,{}) for k,m in
                       [("U71","74161"),("U70","74HC138"),("U37:A","7408"),("U29","74LS273")]}
                nets={"a":[Pin("U71","OP","Q0"),Pin("U70","IP","A")],
                      "b":[Pin("U71","OP","Q1"),Pin("U70","IP","B")],
                      "c":[Pin("U71","OP","Q2"),Pin("U70","IP","C")],
                      "NEXTINSTR":[Pin("U70","OP","Y6"),Pin("U37:A","IP","A")],
                      "reset":[Pin("U37:A","OP","Y"),Pin("U71","IP","MR")],
                      "LATCHINSTR":[Pin("U70","OP","Y1"),Pin("U29","IP","CLK")]}
                sdf=SDF("test",parts,nets,{},"logical",[])
                report=audit(sdf,bom)
                rules={f["rule"] for f in report["findings"]}
                self.assertTrue({"COUNTER_DECODER","ASYNC_RESET_FEEDBACK","DERIVED_CLOCK"}<=rules)
                self.assertEqual(parts["U70"].fitted,"74LS138")
                self.assertEqual(parts["U70"].stock_code,"SN74LS138DR")
                changed=dict(nets)
                changed["LATCHINSTR"]=[Pin("U70","OP","Y1")]
                changed["new"]=[Pin("U29","IP","CLK")]
                diff=compare(sdf,SDF("new",parts,changed,{},"logical",[]))
                self.assertTrue(diff["changed"])
                self.assertEqual(len(diff["old_connections"]),1)
                self.assertEqual(len(diff["new_connections"]),2)
        def test_nc(self):
            p={"X":Part("X","74161","",{})}
            a=SDF("a",p,{"{NC}":[Pin("X","IP","1"),Pin("X","IP","2")]},{},"physical",[])
            b=SDF("b",p,{"#1":[Pin("X","IP","1")],"#2":[Pin("X","IP","2")]},{},"physical",[])
            self.assertFalse(compare(a,b)["changed"])
    suite=unittest.defaultTestLoader.loadTestsFromTestCase(Tests)
    return 0 if unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful() else 1


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__,formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--version",action="version",version=VERSION)
    sub=parser.add_subparsers(dest="command",required=True)
    p=sub.add_parser("audit",help="Audit a logical SDF export")
    p.add_argument("sdf")
    p.add_argument("--bom",help="Proteus BOM CSV with References and Stock Code columns")
    p.add_argument("--switch",action="append",default=[],metavar="REF=1,7",help="Override SETPOINT; positions closed")
    p.add_argument("--input-load",action="append",default=[],metavar="PART.PIN=LOW,HIGH",help="Override input load in mA; part can be reference or fitted type")
    p.add_argument("--output-drive",action="append",default=[],metavar="PART.PIN=LOW,HIGH",help="Override output capability in mA")
    p.add_argument("--threshold",type=float,default=.8,help="Margin report threshold, default 0.8")
    p.add_argument("--clock-load-threshold",type=int,default=8)
    p.add_argument("--all-loads",action="store_true",help="Show every per-pin drive budget")
    p.add_argument("--include-virtual",action="store_true",help="Include DEBUG/PACKAGE=NULL models")
    p.add_argument("--no-assume-ls",action="store_true",help="Do not assume generic 74xx model is a fitted LS part")
    p.add_argument("--json",action="store_true")
    p.add_argument("--fail-on",choices=("error","warning","none"),default="error")
    p=sub.add_parser("compare",help="Compare two exports of the same mode")
    p.add_argument("old"); p.add_argument("new")
    p.add_argument("--hardware-only",action="store_true",help="Exclude PACKAGE=NULL/DEBUG parts")
    p.add_argument("--json",action="store_true")
    p.add_argument("--fail-on-change",action="store_true")
    sub.add_parser("selftest",help="Run built-in tests")
    args=parser.parse_args(argv)
    try:
        if args.command=="selftest":
            return selftest()
        if args.command=="audit":
            if not 0 < args.threshold <= 1 or args.clock_load_threshold < 1:
                raise ValueError("threshold must be in (0,1], clock threshold must be positive")
            r=audit(read_sdf(args.sdf),read_bom(args.bom) if args.bom else None,
                    dict(map(parse_switch,args.switch)),args.threshold,
                    dict(map(parse_rating,args.input_load)),dict(map(parse_rating,args.output_drive)),
                    args.include_virtual,not args.no_assume_ls,args.clock_load_threshold)
            if args.json:
                print(json.dumps(r,indent=2))
            else:
                print_audit(r,args.all_loads)
            return int(args.fail_on!="none" and (r["summary"]["error"]>0 or
                       (args.fail_on=="warning" and r["summary"]["warning"]>0)))
        r=compare(read_sdf(args.old),read_sdf(args.new),args.hardware_only)
        if args.json:
            print(json.dumps(r,indent=2))
        else:
            print_compare(r)
        return int(args.fail_on_change and r["changed"])
    except (ValueError, OSError, UnicodeError) as e:
        print("sdfcheck:",e,file=sys.stderr)
        return 2


if __name__=="__main__":
    sys.exit(main())
