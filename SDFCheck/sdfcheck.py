#!/usr/bin/env python3
"""MegaWang SDF checker, v2.0. Python 3.10+, standard library only.

Audit a LOGICAL export or native Proteus project, with optional routed BOM:
  python sdfcheck.py audit APU.pdsprj
  python sdfcheck.py audit APU.pdsprj --board-group APU --json
  python sdfcheck.py audit APU.pdsprj --bom "Bill Of Materials APU V14.2 Routed.csv"
  python sdfcheck.py audit APU-Old-logical.SDF --bom "Bill Of Materials APU - Routed.csv"
  python sdfcheck.py audit APU-Old-logical.SDF --switch DSW3=1,7 --all-loads
  python sdfcheck.py audit APU-Old-logical.SDF --json > report.json

Compare native projects and/or logical exports; two physical exports still supported:
  python sdfcheck.py compare old.pdsprj new.pdsprj --hardware-only
  python sdfcheck.py compare old-logical.SDF new.pdsprj --hardware-only
  python sdfcheck.py compare old-physical.SDF new-physical.SDF
  python sdfcheck.py compare old-logical.SDF new-logical.SDF --json

Run built-in tests: python sdfcheck.py selftest
Validate native parsing against matching exports:
  python sdfcheck.py selftest --project APU.pdsprj --logical-sdf APU-logical.SDF --physical-sdf APU-physical.SDF

Native format support: Proteus RELEASE 902 / FILEVER 917 (CDB version 9).
Read-only, version-gated. Logical rather than routed-track connectivity.
Native project input obtains direction from embedded device definitions,
stock codes from component properties, and placed package references from
validated ROOT.LYT package ID/footprint/reference records. Debug/virtual
groups are excluded by default. With one named non-debug board group,
the group is inferred and unexpected placed components are flagged;
--board-group can override (use '*' to include all non-debug groups). Intended but not yet placed packages remain part of the audit.
Unsupported format, ambiguous directions or unmatched component records
fail closed: fall back to the original SDF reader. Native bus expansions
and implicit multi-unit supply pins are not reconstructed; mixed-format
comparisons report coverage omissions explicitly.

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
import struct
import zipfile
from xml.etree import ElementTree as ET
import unittest
from collections import defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlsplit

VERSION = "2.0"
# Profiles use low/high current magnitudes. Pattern matches logical pin spelling.
# Source references: TI SN74LS00/04/08/10/11/20/32/74A/85/138/139A/153/157/
# 161A/164/244/251/273/283/373/682, recommended operating and electrical tables.
# LS20 datasheet (not a conflicting product-page summary) specifies 8 mA.
GATES = {"00", "02", "04", "08", "10", "11", "20", "21", "30", "32", "86"}
# Only types present in example or individually checked are budgeted.
STANDARD = {"00", "04", "08", "10", "11", "20", "32", "74", "85", "138",
            "139", "153", "157", "161", "164", "244", "251", "273", "283", "373", "374", "682"}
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
OUTPUT_SPECIAL = {"244": (24., 3.), "251": (8., 2.6), "373": (24., 2.6), "374": (24., 2.6), "682": (24., .4)}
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
        if "NATIVE_HARDWARE" in self.props:
            return self.props["NATIVE_HARDWARE"] != "1"
        return self.props.get("PACKAGE", "").upper() == "NULL" or self.props.get("GROUP", "").upper() == "DEBUG"


@dataclass
class SDF:
    path: str
    parts: dict
    nets: dict
    netprops: dict
    mode: str
    warnings: list
    source_format: str = "sdf"
    native_info: dict = field(default_factory=dict)
    net_aliases: dict = field(default_factory=dict)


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


# Native decoder: format details based on our APU tests and public 8.6 notes:
# https://github.com/Xedygen/proteus-mcp/blob/main/docs/FORMAT.md
class FormatError(ValueError):
    pass


def require(ok, message):
    if not ok:
        raise FormatError(message)


class Reader:
    def __init__(self, data):
        self.data = data
        self.pos = 0

    def take(self, n):
        require(0 <= n <= len(self.data)-self.pos,
                f"Truncated record at 0x{self.pos:x}")
        a = self.data[self.pos:self.pos+n]
        self.pos += n
        return a

    def u32(self):
        return struct.unpack("<I", self.take(4))[0]

    def string(self):
        n = struct.unpack("<H", self.take(2))[0]
        return self.take(n).decode("cp1252")

    def ints(self, n):
        return [self.u32() for _ in range(n)]


def parse_native_cdb(data):
    r = Reader(data)
    require(r.u32() == 9, "Unsupported CDB version")
    # Root hierarchy and sheet table: observed in CDB v9 with one root.
    require(r.u32() == 1, "Only single root supported")
    r.ints(2)
    require(r.string() == "ROOT", "Unexpected CDB root")
    require(r.take(1) == b"\0", "Unexpected root delimiter")
    r.ints(2)
    require(r.u32() == 1, "Unexpected sheet-table marker")
    sheet_count = r.u32()
    require(0 < sheet_count < 1000, "Invalid sheet count")
    sheets = []
    for _ in range(sheet_count):
        h = r.ints(3)
        name = r.string()
        tail = r.ints(2)
        sheets.append({"header": h, "name": name, "tail": tail})
    entities = {}
    count = r.u32()
    require(0 < count < 100000, "Invalid entity count")
    for _ in range(count):
        h = r.ints(4)
        ref = r.string()
        n = r.u32()
        require(n < 10000, f"Invalid pin count for {ref}")
        pinmap = [tuple((r.string(), r.string())) for _ in range(n)]
        tail = r.ints(3)
        key = ref if ref not in entities else f"{ref}#eid{h[0]}"
        require(key not in entities, f"Duplicate entity identity {key}")
        entities[key] = {"ref": ref, "id": h[0], "header": h, "pins": pinmap,
                         "package_id": tail[1], "tail": tail}
    require(r.take(15) == bytes.fromhex("010000000100000000000001000000"),
            "Unexpected package-table prefix")
    packages = {}
    count = r.u32()
    require(0 < count < 100000, "Invalid package count")
    for _ in range(count):
        h = r.ints(5)
        ref, model, value, footprint = [r.string() for _ in range(4)]
        n = r.u32()
        require(n >= 4, "Invalid property length")
        raw = r.take(n-4).decode("cp1252")
        props = dict(re.findall(r"\{([^=\n{}]+)=([^}]*)\}", raw))
        require(ref not in packages, f"Duplicate package {ref}")
        packages[ref] = {"id": h[0], "model": model, "value": value,
                         "footprint": footprint, "properties": props}
    require(r.take(4) == b"\0"*4 and r.pos == len(data),
            "Unexpected bytes after package table")
    return sheets, entities, packages


def parse_native_dsn(b, entities):
    def u32(p):
        return struct.unpack_from("<I", b, p)[0]

    def u16(p):
        return struct.unpack_from("<H", b, p)[0]

    def xy(p):
        return struct.unpack_from("<ii", b, p)

    def read_text(p):
        require(b[p] == 255, "Not a text record")
        n = u32(p+1)
        require(n <= 8000, "Unreasonable text length")
        value = b[p+5:p+5+n].decode("cp1252")
        q = p+5+n+14
        size = u32(q)
        require(20 <= size <= 512, "Unknown style size")
        style = b[q+4:q+size]
        require(b"Default Font\0" in style, "Unknown style")
        style = style.split(b"Default Font\0")[1].split(b"\0")[0].decode()
        return q+size, value, style

    recoverable = (ValueError, UnicodeError, struct.error, IndexError)
    texts = {}
    for match in re.finditer(b"\xff", b):
        p = match.start()
        try:
            texts[p] = read_text(p)
        except recoverable:
            pass

    def read_wire(p):
        flag = b[p]
        size = u32(p+1)
        require(flag in (0, 1) and size in (29, 33), "Not a wire")
        require(b[p+1:p+1+size].endswith(b"WIRE\0"), "Unknown wire style")
        q = p+1+size
        count = u16(q)
        q += 2
        require(count <= 100, "Invalid wire label count")
        labels = []
        for _ in range(count):
            q, value, style = read_text(q)
            require(style == "WIRE LABEL", "Unknown wire label")
            labels.append(value)
        count = u16(q)
        q += 2
        require(2 <= count <= 500, "Invalid wire point count")
        points = [xy(q+i*8) for i in range(count)]
        return flag, labels, points

    wires = {}
    for match in re.finditer(b"\x00\x1d\x00\x00\x00|\x01\x21\x00\x00\x00", b):
        p = match.start()
        try:
            wires[p] = read_wire(p)
        except recoverable:
            pass

    components = {}
    errors = []
    for p, (q, ref, style) in texts.items():
        if style != "COMPONENT ID":
            continue
        try:
            require(ref in entities, "Missing CDB entity")
            fields = {}
            for expected in ("COMPONENT VALUE", "SUBCKT NAME", "PROPERTIES"):
                q, value, style = read_text(q)
                require(style == expected, f"Expected {expected}")
                fields[expected] = value
            props = dict(re.findall(r"\{([^=\n{}]+)=([^}]*)\}", fields["PROPERTIES"]))
            count = u16(q)
            n = u16(q+2)
            q += 4
            model = b[q:q+n].decode("cp1252")
            q += n
            origin = xy(q)
            transform = u32(q+8)
            eid = u32(q+12)
            q += 25
            pins = entities[ref]["pins"]
            require(eid == entities[ref]["id"], "CDB/DSN identity mismatch")
            require(count == len(pins), "CDB/DSN pin count mismatch")
            ptrs = [u32(q+4*i) for i in range(count)]
            require(all(x == 0 or x in wires for x in ptrs),
                    "Unrecognised wire pointer")
            require(ref not in components, "Duplicate schematic reference")
            components[ref] = {"model": model, "value": fields["COMPONENT VALUE"],
                               "properties": props, "origin": origin,
                               "transform": transform, "id": eid,
                               "pin_wires": dict(zip((x[0] for x in pins), ptrs))}
        except recoverable as error:
            errors.append(f"{ref}: {error}")

    parent = {p: p for p in wires}
    wire_holders=defaultdict(int)
    for c in components.values():
        for ptr in c["pin_wires"].values():
            if ptr: wire_holders[ptr]+=1

    def root(p):
        while parent[p] != p:
            parent[p] = parent[parent[p]]
            p = parent[p]
        return p

    def join(a, c):
        a, c = root(a), root(c)
        if a != c:
            parent[max(a, c)] = min(a, c)

    junctions = 0
    for match in re.finditer(b"\x01", b):
        p = match.start()
        if p+25 > len(b):
            continue
        pointers = struct.unpack_from("<4I", b, p+9)
        if not pointers[0] or any(x not in wires for x in pointers if x):
            continue
        point = xy(p+1)
        active = [x for x in pointers if x]
        if not all(point in (wires[x][2][0], wires[x][2][-1]) for x in active):
            continue
        junctions += 1
        for x in active: wire_holders[x]+=1
        for x in active[1:]:
            join(active[0], x)

    # Proteus 9.02 probes/generators can carry TWO wire pointers after
    # their property text and a 16-bit flags field. Both may be nonzero.
    instrument_links = 0
    for p, (q, value, style) in texts.items():
        if style not in ("VPROBE LABEL", "GENERATOR LABEL"):
            continue
        try:
            q, _, style = read_text(q)
            if style != "PROPERTIES":
                continue
            a, c = u32(q+2), u32(q+6)
            if a in wires: wire_holders[a]+=1
            if c in wires: wire_holders[c]+=1
            if a in wires and c in wires:
                join(a, c)
                instrument_links += 1
        except recoverable:
            pass

    raw_labels = defaultdict(set)
    for ptr, (_, labels, _) in wires.items():
        raw_labels[ptr].update(v.upper() for v in labels if v)
    unattached_terminals = []
    terminals = []
    for p, (q, value, style) in texts.items():
        if style != "TERMINAL LABEL":
            continue
        ptr = u32(q)
        if ptr not in wires:
            if ptr:
                errors.append(f"Terminal {value!r}: unrecognised nonzero wire pointer 0x{ptr:x}")
            elif value:
                unattached_terminals.append(value)
            continue
        wire_holders[ptr]+=1
        m = list(re.finditer(rb"\$TER[A-Z0-9]+", b[max(0,p-100):p]))
        device = m[-1][0] if m else b""
        if not value:
            value = {b"$TERPOWER": "VCC/VDD", b"$TERGROUND": "GND"}.get(device, "")
        if value:
            raw_labels[ptr].add(value.upper())
            terminals.append((ptr,value.upper(),device.decode("ascii")))

    # Join equivalently named terminals/labels, after local wire joins.
    label_wires = {}
    for p, labels in raw_labels.items():
        for label in labels:
            if label in label_wires:
                join(p, label_wires[label])
            else:
                label_wires[label] = p

    group_labels = defaultdict(set)
    for p, labels in raw_labels.items():
        group_labels[root(p)].update(labels)
    pin_groups = {}
    for ref, c in components.items():
        for pin, p in c["pin_wires"].items():
            if p:
                group = f"wire:{root(p):x}"
            elif pin in ("VCC", "GND"):
                # Explicitly listed power pins with no DSN wire; inferred
                # from their conventional names, not from library pin types.
                label = "VCC/VDD" if pin == "VCC" else "GND"
                group = f"wire:{root(label_wires[label]):x}" if label in label_wires else f"implicit:{label}"
            else:
                group = f"unconnected:{ref}:{pin}"
            pin_groups[(ref,pin)] = group

    return {"components": components, "errors": errors, "pin_groups": pin_groups,
            "labels": {f"wire:{p:x}": sorted(v) for p,v in group_labels.items()},
            "wire_count": len(wires), "junction_count": junctions,
            "instrument_links": instrument_links, "unattached_terminals": unattached_terminals,
            "terminals": [(f"wire:{root(p):x}",name,kind) for p,name,kind in terminals],
            "wire_holder_counts": {str(n):sum(wire_holders[p]==n for p in wires) for n in sorted({wire_holders[p] for p in wires})}}



# Codes verified against the APU logical SDF for all matching model pins.
NATIVE_PIN_KINDS = {0: "PS", 1: "IP", 2: "OP", 3: "IO", 4: "TS", 7: "PP"}
NATIVE_BUS = re.compile(r".*\[\d+\.\.\d+\]$")
NATIVE_BOUNDARIES = {"EXPANSIONBUSH1", "EXPANSIONBUSP1", "VIDEOP1"}


def native_pin_kinds(data, components):
    """Read each used device's own length-delimited library record.
    A pin glyph contains a 16-byte prefix, whose first byte is its
    electrical type, followed by NUL-terminated glyph/name/pad strings.
    Do not infer direction from part or signal names.
    """
    limit = data.find(b"ISIS CIRCUIT FILE\x1a")
    require(limit > 0, "No schematic sheet header")
    library = data[:limit]
    kinds = {}
    for model in sorted({c["model"] for c in components.values()}):
        name = model.encode("cp1252")
        marker = struct.pack("<H", len(name)) + name
        hits = list(re.finditer(re.escape(marker), library))
        require(len(hits) == 1, f"{model}: missing/ambiguous embedded device definition")
        # Device-name record, 13-byte header, length including itself.
        h = hits[0].end()+13
        size = struct.unpack_from("<I", library, h)[0]
        end = h+size
        require(20 <= size and end <= limit, f"{model}: unsupported device record size")
        table = defaultdict(set)
        for match in re.finditer(rb"\$PIN[A-Z0-9_]*\x00", library[h:end]):
            p, q = h+match.start(), h+match.end()
            require(p >= h+16, f"{model}: invalid pin glyph")
            n = library.find(b"\0", q, end)
            require(n >= q, f"{model}: incomplete pin glyph")
            k = library.find(b"\0", n+1, end)
            require(k > n, f"{model}: incomplete pad string")
            pin = library[q:n].decode("cp1252")
            if pin:
                table[pin].add(library[p-16])
        kinds[model] = table
    result = {}
    for ref, component in components.items():
        table = kinds[component["model"]]
        for pin in component["pin_wires"]:
            flags = table.get(pin, set())
            require(len(flags) == 1 and next(iter(flags)) in NATIVE_PIN_KINDS,
                    f"{ref}.{pin}: unsupported or ambiguous electrical type {sorted(flags)}")
            result[(ref,pin)] = NATIVE_PIN_KINDS[next(iter(flags))]
    return result


def native_placements(data, packages):
    """Scan version-917 layout package records for CDB id, footprint and
    length-prefixed reference together, rather than searching bare strings.
    Does not decode routing, or identify layout-only objects absent from CDB.
    """
    require(data.startswith(b"PCB LAYOUT FILE\x1a"), "Unsupported layout signature")
    placed = set()
    for ref, package in packages.items():
        footprint = package["footprint"].encode("cp1252")
        if not footprint or footprint.upper() == b"NULL":
            continue
        refbytes = ref.encode("cp1252")
        marker = (struct.pack("<IH",package["id"],len(footprint)) + footprint
                  + b"\xff" + struct.pack("<I",len(refbytes)) + refbytes)
        count = data.count(marker)
        require(count <= 1, f"{ref}: ambiguous placed package records")
        if count:
            placed.add(ref)
    return placed


def native_select_packages(packages, placed, board_group=None):
    nondebug = {r for r,p in packages.items()
                if p["footprint"].upper() not in ("","NULL")
                and p["properties"].get("GROUP","").upper() != "DEBUG"}
    groups = {packages[r]["properties"].get("GROUP","") for r in nondebug} - {""}
    inferred = False
    if board_group is None and len(groups) == 1:
        board_group, inferred = next(iter(groups)), True
    if board_group is not None and board_group != "*":
        require(board_group in groups, f"No native board group {board_group!r}; available: {sorted(groups)}")
        intended = {r for r in nondebug if packages[r]["properties"].get("GROUP","") == board_group}
    else:
        intended = nondebug
    # Unexpectedly placed simulation/non-selected packages are still actual
    # hardware and must not silently disappear from the electrical audit.
    return intended, board_group, inferred


def read_project(path, board_group=None, mode="logical"):
    path = Path(path)
    try:
        with zipfile.ZipFile(path) as z:
            require(len(z.namelist()) == len(set(z.namelist())), "Duplicate project archive member")
            stamp = ET.fromstring(z.read("PROJECT.XML")).find("TIMESTAMP")
            require(stamp is not None and stamp.get("RELEASE") == "902" and
                    stamp.get("FILEVER") == "917",
                    "Unsupported Proteus project (tested RELEASE=902 FILEVER=917); export SDF instead")
            _, entities, packages = parse_native_cdb(z.read("ROOT.CDB"))
            data = z.read("ROOT.DSN")
            d = parse_native_dsn(data, entities)
            kinds = native_pin_kinds(data, d["components"])
            if "ROOT.LYT" in z.namelist():
                placed = native_placements(z.read("ROOT.LYT"), packages)
                layout_available = True
            else:
                placed, layout_available = set(), False
    except (KeyError, zipfile.BadZipFile, ET.ParseError, struct.error, IndexError) as ex:
        raise FormatError(f"{path}: cannot decode native project: {ex}; use SDF export") from ex
    require(not d["errors"], "Native schematic decode incomplete: " + "; ".join(d["errors"][:10]))
    require(set(d["wire_holder_counts"]) <= {"2"},
            f"Unsupported native wire-holder structure {d['wire_holder_counts']}; use SDF export")
    expected={ref for ref,e in entities.items() if e["package_id"]}
    require(bool(d["components"]) and expected==set(d["components"]),
            "Native DSN/CDB component coverage incomplete; use SDF export. "
            f"Missing: {sorted(expected-set(d['components']))[:12]}")
    pkg_by_id = {p["id"]:r for r,p in packages.items()}
    require(len(pkg_by_id)==len(packages), "Ambiguous CDB package IDs")
    intended, board_group, inferred = native_select_packages(packages,placed,board_group)
    hardware = intended | placed
    info = dict(release=902,filever=917,cdb_entities=len(entities),component_records=len(d["components"]),
                package_records=len(packages),wire_records=d["wire_count"],junctions=d["junction_count"],
                probe_links=d["instrument_links"],board_group=board_group,board_group_inferred=inferred,
                layout_available=layout_available,placed_packages=sorted(placed),
                intended_packages=sorted(intended),simulation_packages=sorted(packages.keys()-hardware),
                unexpected_placed=sorted(placed-intended),intended_unplaced=sorted(intended-placed),
                unplaced_terminals=d["unattached_terminals"],wire_holder_counts=d["wire_holder_counts"])
    notes = ["Native Proteus 9.02/917 input: read-only binary decoding; use SDF for unsupported versions.",
             "Native bus-expanded instrument pins and hidden multi-unit power pins are not reconstructed. "
             "Native placement is based on matched CDB package records, not a routing/DRC audit."]
    if inferred:
        notes.append(f"Native board group inferred as {board_group}; use --board-group to override.")
    elif board_group is None:
        notes.append("No unique board group inferred; non-debug packages with a footprint are treated as intended hardware.")
    if not layout_available:
        notes.append("No ROOT.LYT; PCB placement cannot be checked.")
    elif info["intended_unplaced"]:
        notes.append(f"{len(info['intended_unplaced'])} intended board packages are not placed yet; "
                     "included in electrical audit.")
    parts = {}
    ref_packages = {}
    for ref,c in d["components"].items():
        pkg = pkg_by_id.get(entities[ref]["package_id"])
        require(pkg is not None, f"{ref}: schematic component without package record")
        ref_packages[ref] = pkg
        package = packages[pkg]
        props = dict(c["properties"])
        # CDB holds the compiled package's stock and footprint. Keep
        # individual logical-element settings from DSN when present.
        for k,v in package["properties"].items():
            props.setdefault(k,v)
        if "CODE" in package["properties"]:
            props["CODE"] = package["properties"]["CODE"]
        props["NATIVE_HARDWARE"] = "1" if pkg in hardware else "0"
        props["NATIVE_PLACED"] = "1" if pkg in placed else "0"
        # Match SDF's virtual-package semantics for comparisons.
        props["PACKAGE"] = package["footprint"] if pkg in hardware else "NULL"
        if mode=="logical":
            parts[ref] = Part(ref,c["model"],c["value"],props)
        else:
            if props.get("PINSWAP"):
                swap=props["PINSWAP"].split(",")
                pads=dict(entities[ref]["pins"])
                require(all(x.strip() in pads for x in swap),
                        f"{ref}: unrecognised physical pin swap {props['PINSWAP']}")
                props["PINSWAP"]=",".join(pads[x.strip()] for x in swap)
            m=package["model"] or c["model"]
            value=package["value"] if package["model"] else c["value"]
            parts[pkg] = Part(pkg,m,value,props)
    info["ref_packages"]=ref_packages
    # Logical pin to native connected group; the CDB records supply pad
    # mapping for a physical view. Do not treat bus symbols as scalar pins.
    groups = defaultdict(list)
    skipped_bus = []
    physical_seen = {}
    for (ref,pin),group in d["pin_groups"].items():
        if NATIVE_BUS.fullmatch(pin):
            skipped_bus.append(f"{ref}.{pin}")
            continue
        kind = kinds[(ref,pin)]
        if mode=="logical":
            pp = Pin(ref,kind,pin)
        else:
            pad = dict(entities[ref]["pins"]).get(pin,"")
            if not pad:
                continue
            pp=Pin(ref_packages[ref],kind,pad)
            require(pp.identity not in physical_seen or physical_seen[pp.identity]==group,
                    f"Conflicting physical pad mapping: {pp.label}")
            physical_seen[pp.identity]=group
        groups[group].append(pp)
    info["skipped_bus_symbols"]=skipped_bus
    # Choose descriptive primary aliases deterministically, preferring
    # power and non-numeric/non-DG names; preserve every alias in reports.
    names_used=set()
    nets,netprops,aliases = {},{},{}
    terminal_map=defaultdict(set)
    for g,name,kind in d["terminals"]:
        k={"$TERINPUT":"IT","$TEROUTPUT":"OT"}.get(kind)
        if k:
            terminal_map[g].add(Pin(name,k))
    for n,g in enumerate(sorted(groups),1):
        raw=d["labels"].get(g,[])
        def rank(name):
            return (name not in POWER_NAMES, bool(re.match(r"^\d|^DG\d+$",name)), name)
        ordered=sorted(raw,key=rank)
        base=ordered[0] if ordered else f"#{n:05d}"
        name=base
        while name in names_used:
            name=f"#{n:05d}-{len(names_used)}"
            if name in names_used:
                raise FormatError(f"Ambiguous native net name {base}")
        names_used.add(name)
        nets[name]=sorted(set(groups[g]) | terminal_map.get(g,set()))
        netprops[name]={}
        aliases[name]=ordered or [name]
        if any(x in POWER_NAMES for x in ordered):
            netprops[name]["CLASS"]="POWER"
    info["decoded_pin_count"]=sum(len([p for p in pins if p.ref in parts and p.pin]) for pins in nets.values())
    if mode=="physical":
        notes.append("Native physical view uses schematic-to-pad mappings; it does not decode PCB traces.")
    return SDF(str(path),parts,nets,netprops,mode,notes,"pdsprj",info,aliases)


def read_input(path, board_group=None, mode="logical"):
    if Path(path).suffix.lower()==".pdsprj":
        return read_project(path,board_group,mode)
    return read_sdf(path)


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
            p.fitted, p.source = sstock, ("PDSPRJ stock" if sdf.source_format=="pdsprj" else "SDF stock")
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
        aliases[key] = list(dict.fromkeys(a for n in names for a in sdf.net_aliases.get(n,[n])))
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


def placement_review(sdf,bom,headers):
    """Identify simulation taps and possible dependence on non-hardware
    drivers. A connector is a boundary, not proof of a valid external driver.
    """
    native=sdf.native_info
    intended=({part_base(p.ref) for p in sdf.parts.values() if not p.virtual}
              if not native else set(native["intended_packages"]))
    actual=(set(native["placed_packages"]) if native else
            {r for r,row in bom.items() if row.get("Placed") in ("Top Copper","Bottom Copper")})
    bom_actual={r for r,row in bom.items() if row.get("Placed") in ("Top Copper","Bottom Copper")}
    bom_status=any(row.get("Placed") in ("Top Copper","Bottom Copper","Not placed") for row in bom.values())
    unexpected=sorted(actual-intended)
    info={"intended_package_count":len(intended),"placed_package_count":len(actual),
          "unexpected_placed":unexpected,"intended_unplaced":sorted(intended-actual),
          "external_headers":sorted(headers),"mixed_nets":[],"potential_dependencies":[],
          "shared_driver_review":[],"bom_placement_differences":[]}
    if native and bom_status:
        info["bom_placement_differences"]=sorted(actual^bom_actual)
    driver_types={"OP","TS","IO","OC","OD"}
    counts=defaultdict(int)
    for name,pins in sdf.nets.items():
        if any(n in POWER_NAMES for n in sdf.net_aliases.get(name,[name])) or is_nc(name):
            continue
        fitted=[p for p in pins if p.ref in sdf.parts and not sdf.parts[p.ref].virtual and p.pin]
        sim=[p for p in pins if p.ref in sdf.parts and sdf.parts[p.ref].virtual and p.pin]
        if sim and not fitted:
            counts["simulation_only"]+=1
        if not fitted or not sim:
            continue
        sim_drivers=[p for p in sim if p.kind in driver_types]
        hw_drivers=[p for p in fitted if p.kind in driver_types]
        boundary=[p for p in fitted if part_base(p.ref) in headers]
        if not sim_drivers:
            category="simulation_taps"
        elif boundary:
            category="external_boundary"
        elif hw_drivers:
            category="shared_driver_review"
            info["shared_driver_review"].append(name)
        else:
            category="potential_dependencies"
            info["potential_dependencies"].append(name)
        counts[category]+=1
        info["mixed_nets"].append({"net":name,"aliases":sdf.net_aliases.get(name,[name]),
            "category":category,"unplaced_possible_drivers":[p.label for p in sim_drivers],
            "fitted_possible_drivers":[p.label for p in hw_drivers],
            "boundary_pins":[p.label for p in boundary]})
    info["mixed_net_count"]=len(info["mixed_nets"])
    info["counts"]={k:counts[k] for k in ("simulation_taps","external_boundary",
                                         "shared_driver_review","potential_dependencies","simulation_only")}
    return info


def audit(sdf, bom=None, switches=None, limit=.8, input_overrides=None,
          output_overrides=None, include_virtual=False, assume_ls=True, extra_clock_threshold=8, external_headers=None):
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
    placement={}
    if sdf.source_format=="pdsprj" or any(row.get("Placed") in ("Top Copper","Bottom Copper","Not placed") for row in bom.values()):
        headers=(NATIVE_BOUNDARIES & {part_base(p.ref) for p in sdf.parts.values()}) | set(external_headers or [])
        placement=placement_review(sdf,bom,headers)
        for ref in placement["unexpected_placed"]:
            add("error","UNEXPECTED_PLACED_COMPONENT",ref,
                "Package appears placed outside intended hardware selection; verify simulation/debug exclusion.")
        for net in placement["potential_dependencies"]:
            add("warning","UNPLACED_DRIVER_DEPENDENCY",net,
                "Net has simulation-only possible driver(s), fitted loads, but no fitted driver or declared external boundary; review.")
        for net in placement["shared_driver_review"]:
            add("review","SIMULATION_SHARED_DRIVER",net,
                "Simulation-only and fitted possible drivers share a net without a declared external boundary; verify simulation drive conditions.")
        if placement["bom_placement_differences"]:
            notes.append("BOM/project placement differs for: "+", ".join(placement["bom_placement_differences"]))
    order={"error":0,"warning":1,"review":2,"info":3}
    findings.sort(key=lambda f:(order[f["severity"]],f["rule"],f["net"],f["message"]))
    budgets.sort(key=lambda b:(-b["utilization"],b["net"],b["driver"]))
    unbudgeted=sorted({p.fitted or p.model for p in parts.values()
                       if p.number and (not p.fitted or not p.fitted.startswith("74LS") or p.number not in STANDARD-UNVERIFIED)})
    if unbudgeted:
        notes.append("Unprofiled TTL parts (no assumed electrical ratings): "+", ".join(unbudgeted))
    return dict(version=VERSION,path=sdf.path,mode=sdf.mode,source_format=sdf.source_format,
                native=sdf.native_info,placement=placement,original_nets=len(sdf.nets),
                effective_nets=len(nets),parts=len(parts),ignored_virtual=ignored,
                switches=settings,notes=notes,findings=findings,budgets=budgets,
                part_inventory=[{"ref": p.ref, "model": p.model, "fitted_profile": p.fitted,
                                 "stock_code": p.stock_code,"source":p.source}
                                for p in sorted(parts.values(),key=lambda p:p.ref)],
                summary={s:sum(f["severity"]==s for f in findings) for s in order})


def compare(a,b,hardware_only=False):
    if a.mode != b.mode and "unknown" not in {a.mode,b.mode}:
        raise ValueError("Compare matching logical or physical views.")
    mixed=a.source_format!=b.source_format
    omitted=set()
    notes=[]
    if mixed:
        native,other=(a,b) if a.source_format=="pdsprj" else (b,a)
        native_pins={p.identity for pins in native.nets.values() for p in pins if p.ref in native.parts and p.pin}
        # Exclude only known, unmatched format artifacts on corresponding
        # components, not arbitrary absent pins or newly added components.
        for n,pins in other.nets.items():
            for p in pins:
                if p.ref not in native.parts or p.ref not in other.parts or not p.pin:
                    continue
                if p.identity in native_pins:
                    continue
                if hardware_only and other.parts[p.ref].virtual:
                    continue
                if p.kind=="PP" or (native.mode=="physical" and is_nc(n)) or other.parts[p.ref].virtual:
                    omitted.add(p.identity)
        notes.append("Mixed SDF/PDSPRJ comparison excludes unmatched implicit supply, unmapped simulation and "
                     "physical NC pins on corresponding components; named port-label differences are not compared.")
    def groups(s):
        result={}
        for name,pins in s.nets.items():
            endpoints = frozenset(p.identity for p in pins if p.ref in s.parts and p.pin and
                         (not hardware_only or not s.parts[p.ref].virtual) and p.identity not in omitted)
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
        aliases_a=set(a.net_aliases.get(old,[old]))
        aliases_b=set(b.net_aliases.get(new,[new]))
        if old!=new and not (unnamed(old) and unnamed(new)) and not (aliases_a&aliases_b):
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
    if mixed:
        la,lb=set(),set()
    placement_delta={}
    if a.source_format==b.source_format=="pdsprj" and a.native_info["layout_available"] and b.native_info["layout_available"]:
        oldplaced,newplaced=set(a.native_info["placed_packages"]),set(b.native_info["placed_packages"])
        placement_delta={"newly_placed":sorted(newplaced-oldplaced),"no_longer_placed":sorted(oldplaced-newplaced)}
    result=dict(old=a.path,new=b.path,mode=a.mode,hardware_only=hardware_only,
                old_format=a.source_format,new_format=b.source_format,comparison_notes=notes,
                omitted_format_pins=[".".join(x) for x in sorted(omitted)],placement_delta=placement_delta,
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
    if r.get("placement"):
        pl=r["placement"]
        print(f"PCB: {pl['placed_package_count']} placed / {pl['intended_package_count']} intended packages; "
              f"{pl['mixed_net_count']} mixed simulation/hardware nets.")
        print("Placement review: "+", ".join(f"{k}={v}" for k,v in pl["counts"].items()))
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
    for note in r.get("comparison_notes",[]):
        print("NOTE:",note)
    if r.get("omitted_format_pins"):
        print(f"Omitted {len(r['omitted_format_pins'])} known unmatched format-artifact pins (see JSON).")
    if r.get("placement_delta") and any(r["placement_delta"].values()):
        print("Separate placement changes: "+", ".join(f"{k}={len(v)}" for k,v in r["placement_delta"].items()))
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
        def test_native_pin_flags_and_placement(self):
            # A deliberately tiny synthetic FORMAT 917 library record.
            model=b"TEST"
            glyphs=(bytes([1])+bytes(15)+b"$PINDEFAULT\0A\0"+"1".encode()+b"\0"
                    +bytes([4])+bytes(15)+b"$PINDEFAULT\0Y\0"+"2".encode()+b"\0")
            ds=(struct.pack("<H",len(model))+model+bytes(13)+
                struct.pack("<I",4+len(glyphs))+glyphs+b"ISIS CIRCUIT FILE\x1a")
            self.assertEqual(native_pin_kinds(ds,{"U1":{"model":"TEST","pin_wires":{"A":1,"Y":2}}}),
                             {("U1","A"):"IP",("U1","Y"):"TS"})
            packs={"U1":{"id":7,"footprint":"SOIC","properties":{"GROUP":"APU"}},
                   "DU1":{"id":8,"footprint":"DIL","properties":{"GROUP":"DEBUG"}}}
            marker=struct.pack("<IH",7,4)+b"SOIC\xff"+struct.pack("<I",2)+b"U1"
            lay=b"PCB LAYOUT FILE\x1a"+marker
            self.assertEqual(native_placements(lay,packs),{"U1"})
            self.assertEqual(native_select_packages(packs,{"U1","DU1"}),({"U1"},"APU",True))
            with self.assertRaises(FormatError):
                native_placements(lay+marker,packs)
        def test_reject_unknown_native_version(self):
            with tempfile.TemporaryDirectory() as td:
                path=Path(td)/"future.pdsprj"
                with zipfile.ZipFile(path,"w") as z:
                    z.writestr("PROJECT.XML",'<PROJECT><TIMESTAMP RELEASE="999" FILEVER="999"/></PROJECT>')
                with self.assertRaisesRegex(FormatError,"Unsupported Proteus project"):
                    read_input(path)
        def test_mixed_format_coverage(self):
            p={"U1":Part("U1","7404","7404",{})}
            native=SDF("native",p,{"N":[Pin("U1","IP","A")]},{},"logical",[],"pdsprj")
            reference=SDF("sdf",p,{"N":[Pin("U1","IP","A")],"GND":[Pin("U1","PP","GND")]},{},"logical",[])
            diff=compare(native,reference)
            self.assertFalse(diff["changed"])
            self.assertEqual(diff["omitted_format_pins"],["U1.GND"])
            reference.nets["M"]=[Pin("U1","IP","B")]
            self.assertTrue(compare(native,reference)["changed"])
        def test_nc(self):
            p={"X":Part("X","74161","",{})}
            a=SDF("a",p,{"{NC}":[Pin("X","IP","1"),Pin("X","IP","2")]},{},"physical",[])
            b=SDF("b",p,{"#1":[Pin("X","IP","1")],"#2":[Pin("X","IP","2")]},{},"physical",[])
            self.assertFalse(compare(a,b)["changed"])
    suite=unittest.defaultTestLoader.loadTestsFromTestCase(Tests)
    return 0 if unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful() else 1


def validate_native_fixture(project, logical=None, physical=None, bom_path=None, board_group=None):
    """Optional real-design regression fixture supplied by the caller."""
    bom=read_bom(bom_path) if bom_path else {}
    native=read_project(project,board_group)
    print(f"Native fixture: {project}; {len(native.parts)} logical devices; "
          f"{native.native_info['decoded_pin_count']} scalar pins")
    ok=True
    if logical:
        sdf=read_sdf(logical)
        require(sdf.mode=="logical","Fixture --logical-sdf must be a logical export")
        diff=compare(sdf,native)
        a={p.identity:p.kind for pins in sdf.nets.values() for p in pins if p.ref in sdf.parts and p.pin}
        b={p.identity:p.kind for pins in native.nets.values() for p in pins if p.ref in native.parts and p.pin}
        common=a.keys()&b.keys()
        direction_ok=bool(common) and all(a[p]==b[p] for p in common)
        print(f"  logical connectivity/properties: {'PASS' if not diff['changed'] else 'FAIL'}; "
              f"pin types: {'PASS' if direction_ok else 'FAIL'} ({len(common)} comparable)")
        ra,rb=audit(sdf,bom),audit(native,bom)
        def budget_signature(report):
            return sorted((x["driver"],x["driver_type"],x["low_ma"],x["high_ma"],
                           x["low_limit_ma"],x["high_limit_ma"],x["loads"],x["incomplete"],
                           tuple(sorted(x["unknown_inputs"])),tuple(sorted(x["additional_connections"])),
                           tuple(sorted((v["pin"],v["low_ma"],v["high_ma"]) for v in x["load_details"])))
                          for x in report["budgets"])
        def rule_counts(report):
            out=defaultdict(int)
            for f in report["findings"]:
                out[(f["severity"],f["rule"])]+=1
            return dict(out)
        budgets_ok=budget_signature(ra)==budget_signature(rb)
        audit_ok=budgets_ok and rule_counts(ra)==rule_counts(rb) and ra["switches"]==rb["switches"]
        print(f"  audit budgets, rule counts, DIP settings: {'PASS' if audit_ok else 'FAIL'} "
              f"({len(rb['budgets'])} native budgets)")
        ok &= not diff["changed"] and direction_ok and audit_ok
    if physical:
        sdf=read_sdf(physical)
        require(sdf.mode=="physical","Fixture --physical-sdf must be a physical export")
        diff=compare(sdf,read_project(project,board_group,"physical"))
        print(f"  physical connectivity/properties: {'PASS' if not diff['changed'] else 'FAIL'}")
        ok &= not diff["changed"]
    if bom:
        native_refs={part_base(p.ref) for p in native.parts.values()}
        same_refs=native_refs==set(bom)
        by_ref=defaultdict(set)
        for p in native.parts.values():
            by_ref[part_base(p.ref)].add(stock_identity(p.props.get("CODE","")))
        same_stocks=same_refs and all(by_ref[r]=={stock_identity(row.get("Stock Code",""))} for r,row in bom.items())
        print(f"  BOM references and stock codes: {'PASS' if same_stocks else 'FAIL'} ({len(bom)} entries)")
        ok &= same_stocks
        if any(row.get("Placed") in ("Top Copper","Bottom Copper","Not placed") for row in bom.values()):
            actual={r for r,row in bom.items() if row.get("Placed") in ("Top Copper","Bottom Copper")}
            layout_ok=native.native_info["layout_available"] and actual==set(native.native_info["placed_packages"])
            print(f"  BOM versus layout placement: {'PASS' if layout_ok else 'FAIL'} ({len(actual)} placed)")
            ok &= layout_ok
    return 0 if ok else 1


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__,formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--version",action="version",version=VERSION)
    sub=parser.add_subparsers(dest="command",required=True)
    p=sub.add_parser("audit",help="Audit a logical SDF export or native Proteus project")
    p.add_argument("sdf",help="Logical SDF or .pdsprj")
    p.add_argument("--board-group",help="Intended board GROUP for native project input")
    p.add_argument("--external-header",action="append",default=[],metavar="REF",
                   help="Possible external signal source connector (repeatable)")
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
    p=sub.add_parser("compare",help="Compare projects and/or matching SDF exports")
    p.add_argument("old"); p.add_argument("new")
    p.add_argument("--board-group",help="Native intended board GROUP (applies to both projects)")
    p.add_argument("--physical",action="store_true",help="Use native physical pad view, not logical pin names")
    p.add_argument("--hardware-only",action="store_true",help="Exclude PACKAGE=NULL/DEBUG parts")
    p.add_argument("--json",action="store_true")
    p.add_argument("--fail-on-change",action="store_true")
    p=sub.add_parser("selftest",help="Run built-in tests and optionally validate a real native fixture")
    p.add_argument("--project")
    p.add_argument("--logical-sdf")
    p.add_argument("--physical-sdf")
    p.add_argument("--bom")
    p.add_argument("--board-group")
    args=parser.parse_args(argv)
    try:
        if args.command=="selftest":
            if not args.project and any((args.logical_sdf,args.physical_sdf,args.bom,args.board_group)):
                raise ValueError("Fixture options require --project")
            result=selftest()
            if result or not args.project:
                return result
            return validate_native_fixture(args.project,args.logical_sdf,args.physical_sdf,args.bom,args.board_group)
        if args.command=="audit":
            if not 0 < args.threshold <= 1 or args.clock_load_threshold < 1:
                raise ValueError("threshold must be in (0,1], clock threshold must be positive")
            r=audit(read_input(args.sdf,args.board_group),read_bom(args.bom) if args.bom else None,
                    dict(map(parse_switch,args.switch)),args.threshold,
                    dict(map(parse_rating,args.input_load)),dict(map(parse_rating,args.output_drive)),
                    args.include_virtual,not args.no_assume_ls,args.clock_load_threshold,args.external_header)
            if args.json:
                print(json.dumps(r,indent=2))
            else:
                print_audit(r,args.all_loads)
            return int(args.fail_on!="none" and (r["summary"]["error"]>0 or
                       (args.fail_on=="warning" and r["summary"]["warning"]>0)))
        path_a,path_b=Path(args.old),Path(args.new)
        a=None if path_a.suffix.lower()==".pdsprj" else read_sdf(path_a)
        b=None if path_b.suffix.lower()==".pdsprj" else read_sdf(path_b)
        mode=("physical" if args.physical or (a is not None and a.mode=="physical") or
              (b is not None and b.mode=="physical") else "logical")
        if args.physical and any(x is not None and x.mode!="physical" for x in (a,b)):
            raise ValueError("--physical requires physical SDF inputs or PDSPRJ")
        a=a if a is not None else read_project(path_a,args.board_group,mode)
        b=b if b is not None else read_project(path_b,args.board_group,mode)
        r=compare(a,b,args.hardware_only)
        if args.json:
            print(json.dumps(r,indent=2))
        else:
            print_compare(r)
        return int(args.fail_on_change and r["changed"])
    except (ValueError, OSError, UnicodeError, zipfile.BadZipFile, struct.error, ET.ParseError) as e:
        print("sdfcheck:",e,file=sys.stderr)
        return 2


if __name__=="__main__":
    sys.exit(main())
