#!/usr/bin/env python3
"""MegaWang SDF checker, v2.9. Python 3.10+, standard library only.

Audit a LOGICAL export or native Proteus project, with optional routed BOM:
  python sdfcheck.py audit APU.pdsprj
  python sdfcheck.py audit APU.pdsprj --board-group APU --json
  python sdfcheck.py audit APU.pdsprj --bom "Bill Of Materials APU V14.2 Routed.csv"
  python sdfcheck.py audit APU-Old-logical.SDF --bom "Bill Of Materials APU - Routed.csv"
  python sdfcheck.py audit APU-Old-logical.SDF --switch DSW3=1,7 --all-loads
  python sdfcheck.py audit APU-Old-logical.SDF --json > report.json

Routed timing (experimental native layout parser):
  python sdfcheck.py timing "APU V14.2 Routed.pdsprj"
  python sdfcheck.py timing "APU V14.2 Routed.pdsprj" --all-paths
  python sdfcheck.py timing "APU V14.2 Routed.pdsprj" --sort skew --all-paths
  python sdfcheck.py timing "APU V14.2 Routed.pdsprj" --sort max --ascending
  python sdfcheck.py timing "Audio3 routed.pdsprj" --pin-type 'U492.$RESET$=OP'
  python sdfcheck.py timing "APU V14.2 Routed.pdsprj" --json > timing.json
  python sdfcheck.py timing new.pdsprj --compare old.pdsprj

Compare native projects and/or logical exports; two physical exports still supported:
  python sdfcheck.py compare old.pdsprj new.pdsprj --hardware-only
  python sdfcheck.py compare old-logical.SDF new.pdsprj --hardware-only
  python sdfcheck.py compare old-physical.SDF new-physical.SDF
  python sdfcheck.py compare old-logical.SDF new-logical.SDF --json

Run built-in tests: python sdfcheck.py selftest
Validate native parsing against matching exports:
  python sdfcheck.py selftest --project APU.pdsprj --logical-sdf APU-logical.SDF --physical-sdf APU-physical.SDF

Native format support: Proteus RELEASE 902 / FILEVER 917 (CDB version 9).
Read-only, version-gated. Logical audit; optional layout track timing report.
Native project input obtains direction from embedded device definitions,
stock codes from component properties, and placed package references from
validated ROOT.LYT package ID/footprint/reference records. Debug/virtual
groups are excluded by default. With one named non-debug board group,
the group is inferred (or from a unique group among placed packages)
and unexpected placed components are flagged; explicitly PCB-excluded
schematic packages are not intended hardware.
--board-group can override (use '*' to include all non-debug groups). Intended but not yet placed packages remain part of the audit.
Hierarchy support: one level of translated instances of a repeated
template per parent sheet; resolves CDB source identities, compiled
references, exact translated child-port coordinates, and shared root/child
physical multi-unit packages. Unused child ports are listed without joining
other signals. Embedded CDB memory images are skipped by length. Bus taps
keep scalar wires electrically separate from the bus bundle. Unknown or
ambiguous hierarchy layouts, including nesting, are rejected.
Unsupported format, ambiguous directions or unmatched component records
fail closed: fall back to the original SDF reader. Native bus expansions
and implicit multi-unit supply pins are not reconstructed; mixed-format
comparisons report coverage omissions explicitly.

The audit is a static, DC worst-case check and structural timing review, NOT a
simulation or a timing sign-off. Physical exports are supported for revision
comparison, not pin-function audit. Net numbers (#nnnnn) are not identities. Native schematic-generated
IDs are internal; routed timing reports exact PCB layout net names.
No actual bus contention proof, analogue loading, metastability probability,
timing closure, or logic-family compatibility check. Optional routed timing is
a geometric shortest-path estimate, not a static timing sign-off.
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
Use repeatable --pin-type REF.LOGICAL_PIN=TYPE to override an electrical
pin classification for analysis only (IP, OP, IO, TS, PS, PP). No current
rating is inferred from a type override. Timing --compare applies the same
overrides to both revisions; unknown or ambiguous pins are rejected.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import heapq
import re
import sys
import struct
import zipfile
from xml.etree import ElementTree as ET
import unittest
from collections import defaultdict, deque
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import unquote, urlsplit

VERSION = "2.9"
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
PORT_TYPES = {"IT", "OT", "BT", "LBL", "PR", "PT"}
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
    return bool(re.fullmatch(r"#-?\d+(?:-\d+)?", name))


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
        if i+n > len(rows):
            raise ValueError(f"{path}: truncated net {name}")
        if name in nets:
            # Proteus physical exports may repeat #-0001 for individual
            # unconnected virtual connector pins. Keep each singleton
            # separate; never accept duplicate named/multi-pin nets.
            if name=="#-0001" and n==1 and len(nets[name])==1:
                seq=2
                while f"{name}-{seq}" in nets:seq+=1
                name=f"{name}-{seq}"
            else:
                raise ValueError(f"{path}: duplicate net {name}")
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
    # A logical export can contain no typed TTL pins at all. Anonymous,
    # PACKAGE=NULL simulation components are absent from physical exports.
    if mode=="unknown" and any(
        p.props.get("PACKAGE","").upper()=="NULL" and
        (p.model=="BUTTON" or p.model.startswith("$I")) and
        re.fullmatch(re.escape(p.model)+r"#[0-9A-Fa-f]+",p.ref)
        for p in parts.values()):
        mode="logical"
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
    # Root instance directory: one record per compiled hierarchy instance.
    root_count=r.u32()
    require(0 < root_count < 10000, "Invalid hierarchy instance count")
    roots=[]
    for _ in range(root_count):
        h=r.ints(2)
        name=r.string()
        require(r.take(1)==b"\0","Unexpected root delimiter")
        tail=r.ints(2)
        roots.append(dict(header=h,name=name,tail=tail))
    require(roots[0]["name"]=="ROOT" and [r["header"][0] for r in roots]==list(range(1,root_count+1)),
            "Unexpected CDB hierarchy directory")
    require(len({r["name"] for r in roots})==root_count,"Duplicate hierarchy instance name")
    require(r.u32() == 1, "Unexpected sheet-table marker")
    sheet_count = r.u32()
    require(0 < sheet_count < 1000, "Invalid sheet count")
    sheets = []
    for _ in range(sheet_count):
        h = r.ints(3)
        name = r.string()
        tail = r.ints(2)
        require(0<=h[2]<=root_count,"Invalid compiled sheet instance")
        sheets.append({"header": h, "name": name, "tail": tail, "root": roots[h[2]-1] if h[2] else roots[0]})
    sheet_by_id={x["header"][0]:x for x in sheets}
    require(len(sheet_by_id)==len(sheets),"Duplicate compiled sheet ID")
    entities = {}
    count = r.u32()
    require(0 < count < 100000, "Invalid entity count")
    for _ in range(count):
        offset=r.pos
        h = r.ints(4)
        require(h[1] in sheet_by_id and 0<h[0]<0xffffffff,
                f"Invalid CDB entity header at 0x{offset:x}")
        ref = r.string()
        n = r.u32()
        require(n < 10000, f"Invalid pin count for {ref[:80]!r} at 0x{offset:x}")
        pinmap = [tuple((r.string(), r.string())) for _ in range(n)]
        # The first tail field is the size of an optional embedded
        # simulation initialisation payload (e.g. SRAM image).
        # Skip exactly that many bytes before reading package ID/flags.
        size=r.u32()
        r.take(size)
        tail = [size]+r.ints(2)
        require(h[1] in sheet_by_id,"Entity on unknown compiled sheet")
        instance=sheet_by_id[h[1]]["root"]["name"]
        prefix="" if instance=="ROOT" else instance+"_"
        key = prefix+ref
        if key in entities or not ref:
            key=f"{key}#eid{h[0]}"
        require(key not in entities, f"Duplicate entity identity {key}")
        entities[key] = {"ref": ref, "instance":instance, "id": h[0], "header": h, "pins": pinmap,
                         "package_id": tail[1], "tail": tail}
    require(r.take(15) == bytes.fromhex("010000000100000000000001000000"),
            "Unexpected package-table prefix")
    package_instances=defaultdict(set)
    for e in entities.values():
        if e["package_id"]:
            package_instances[e["package_id"]].add(e["instance"])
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
        instances=package_instances.get(h[0],{"ROOT"})
        if len(instances)>1:
            # Proteus permits gates of one physical multi-unit package
            # to be used in both ROOT and a child sheet. A ROOT unit
            # makes the physical part unqualified (logical units keep
            # their own scoped names). Validate pad ownership.
            units=[e for e in entities.values() if e["package_id"]==h[0]]
            pads=[pad for e in units for pin,pad in e["pins"] if pad and pin not in ("VCC","VDD","GND")]
            require("ROOT" in instances and all(e["ref"].startswith(ref+":") for e in units)
                    and len(pads)==len(set(pads)),f"Ambiguous shared package {ref}")
            instance="ROOT"
        else:
            instance=next(iter(instances))
        key=ref if instance=="ROOT" else instance+"_"+ref
        require(key not in packages, f"Duplicate package {key}")
        packages[key] = {"id": h[0], "layout_ref":ref, "instance":instance, "model": model, "value": value,
                         "footprint": footprint, "properties": props}
    require(r.take(4) == b"\0"*4 and r.pos == len(data),
            "Unexpected bytes after package table")
    # Verified with BombJack logical/physical exports: this legacy
    # interactive potentiometer has an empty CDB pad map despite a
    # fitted package. Only recover the observed device/footprint pair,
    # with exactly the known three numeric logical pins.
    by_id={p["id"]:p for p in packages.values()}
    for e in entities.values():
        p=by_id.get(e["package_id"])
        if (p and p["value"]=="3005P-1-101" and p["footprint"]=="PRE-MT0.75"
                and set(e["pins"])=={("1",""),("2",""),("3","")}):
            e["pins"]=[(pin,pin) for pin,_ in e["pins"]]
            e["pad_mapping_source"]="verified legacy potentiometer mapping"
    return sheets, entities, packages


def resolve_native_subports(blocks, ports):
    """Associate each child port with its translated template instance.
    Some port records are stored after all instance records, rather
    than within their owning block. Require an exact coordinate
    translation and a unique bijection across the repeated blocks.
    """
    result=[]
    by_sheet=defaultdict(list)
    for sheet,instance,template,origin in blocks:
        by_sheet[sheet].append((instance,template,origin))
    port_groups=defaultdict(list)
    for sheet,label,kind,position,ptr in ports:
        port_groups[sheet,label,kind].append((position,ptr))
    for (sheet,label,kind),rows in port_groups.items():
        bs=by_sheet[sheet]
        require(bs and len({t for _,t,_ in bs})==1 and len(rows)==len(bs),
                f"Unsupported subcircuit port layout for {label}; use SDF export")
        points=dict(rows)
        require(len(points)==len(rows),"Duplicate child port coordinates")
        x,y=bs[0][2]
        candidates=[]
        for px,py in points:
            dx,dy=px-x,py-y
            translated=[(ox+dx,oy+dy) for _,_,(ox,oy) in bs]
            if len(set(translated))==len(bs) and set(translated)==points.keys():
                candidates.append(translated)
        require(len(candidates)==1,f"Ambiguous subcircuit ownership for {label}; use SDF export")
        for (instance,template,_),point in zip(bs,candidates[0]):
            result.append((instance,template,label,points[point]))
    return result


def parse_native_dsn(b, entities, sheet_spans=None, source_entities=None):
    def sheet_at(p):
        if sheet_spans is None:return 0
        return next((sid for sid,start,end in sheet_spans if start<=p<end),None)
    def in_scope(p):
        return sheet_at(p) is not None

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
        raw=b[p+5:p+5+n]
        require(len(raw)==n and b"\0" not in raw,"Invalid text payload")
        value=raw.decode("cp1252")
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
        if not in_scope(p):continue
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
        if not in_scope(p):continue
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
            flags = u32(q+20)
            q += 25
            if source_entities is not None:
                key=(sheet_at(p),eid)
                require(key in source_entities,"Missing source entity")
                ref=source_entities[key]
                entity=entities[ref]
                # For repeated sheets compiled references can differ.
                require(eid==entity["header"][3],"CDB/DSN source identity mismatch")
            else:
                require(ref in entities,"Missing CDB entity")
                entity=entities[ref]
                require(eid==entity["id"],"CDB/DSN identity mismatch")
            pins = entity["pins"]
            require(count == len(pins), "CDB/DSN pin count mismatch")
            ptrs = [u32(q+4*i) for i in range(count)]
            require(all(x == 0 or x in wires for x in ptrs),
                    "Unrecognised wire pointer")
            require(ref not in components, "Duplicate schematic reference")
            components[ref] = {"model": model, "value": fields["COMPONENT VALUE"],
                               "properties": props, "origin": origin,
                               "transform": transform, "id": eid, "flags": flags,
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
        if not in_scope(p) or p+25 > len(b):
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
        # A bus tap can share a junction with a scalar wire, but the
        # bundle is not an electrical short between its members.
        for flag in (0,1):
            same=[x for x in active if wires[x][0]==flag]
            for x in same[1:]:join(same[0],x)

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
    subports=[]
    port_records=[]
    subblocks=[]
    for p,(q,value,style) in texts.items():
        if style=="SUBCKT ID":
            end,template,sty=read_text(q)
            require(sty=="SUBCKT NAME","Unknown subcircuit name record")
            end,_,sty=read_text(end)
            require(sty=="PROPERTIES" and b[end:end+5]==bytes(4)+b"\x10",
                    "Unknown subcircuit position record")
            subblocks.append((sheet_at(p),value,template,xy(end+5)))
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
        m = list(re.finditer(rb"\$(?:TER|SCP)[A-Z0-9]+", b[max(0,p-100):p]))
        device = m[-1][0] if m else b""
        if device.startswith(b"$SCP"):
            require(value and m[-1].end()+max(0,p-100)+6==p,
                    "Unknown child-facing port record")
            port_records.append((sheet_at(p),value.upper(),device,xy(max(0,p-100)+m[-1].start()-14),ptr))
            continue
        if not value:
            value = {b"$TERPOWER": "VCC/VDD", b"$TERGROUND": "GND"}.get(device, "")
        if value:
            raw_labels[ptr].add(value.upper())
            terminals.append((ptr,value.upper(),device.decode("ascii")))

    subports=resolve_native_subports(subblocks,port_records)

    # Join equivalently named terminals/labels, after local wire joins.
    label_wires = {}
    for p, labels in raw_labels.items():
        if wires[p][0]:continue
        for label in labels:
            if label in label_wires:
                join(p, label_wires[label])
            else:
                label_wires[label] = p

    group_labels = defaultdict(set)
    for p, labels in raw_labels.items():
        if not wires[p][0]:group_labels[root(p)].update(labels)
    pin_groups = {}
    for ref, c in components.items():
        for pin, p in c["pin_wires"].items():
            if p:
                group = f"wire:{root(p):x}"
            elif pin in ("VCC", "VDD", "GND"):
                # Explicitly listed power pins with no DSN wire; inferred
                # from their conventional names, not from library pin types.
                label = "VCC/VDD" if pin in ("VCC", "VDD") else "GND"
                group = f"wire:{root(label_wires[label]):x}" if label in label_wires else f"implicit:{label}"
            else:
                group = f"unconnected:{ref}:{pin}"
            pin_groups[(ref,pin)] = group

    return {"components": components, "errors": errors, "pin_groups": pin_groups,
            "labels": {f"wire:{p:x}": sorted(v) for p,v in group_labels.items()},
            "wire_count": len(wires), "junction_count": junctions,
            "instrument_links": instrument_links, "unattached_terminals": unattached_terminals,
            "terminals": [(f"wire:{root(p):x}",name,kind) for p,name,kind in terminals],
            "subports": [(instance,template,name,f"wire:{root(p):x}") for instance,template,name,p in subports],
            "wire_holder_counts": {str(n):sum(wire_holders[p]==n for p in wires) for n in sorted({wire_holders[p] for p in wires})}}



def native_sheet_directory(data):
    """Version-917 DSN footer directory: source sheet ID, length-prefixed
    name, flags and absolute offset of each ISIS CIRCUIT FILE record."""
    signature=b"ISIS CIRCUIT FILE\x1a"
    headers=[m.start() for m in re.finditer(re.escape(signature),data)]
    require(len(headers)>=2,"Missing native schematic sheet directory")
    p=headers[-1]
    obj=data.index(b"OBJECT DATA\0",p)
    r=Reader(data)
    r.pos=obj+len(b"OBJECT DATA\0")
    require(r.take(9)==bytes.fromhex("0000000001000000ff"),"Unknown DSN directory marker")
    count=struct.unpack("<H",r.take(2))[0]
    require(count==len(headers),"DSN directory/header count mismatch")
    entries={}
    for _ in range(count):
        sid=r.u32()
        name=r.string()
        flags=struct.unpack("<H",r.take(2))[0]
        start=r.u32()
        require(sid not in entries and start in headers,"Invalid DSN sheet entry")
        end=next((x for x in headers if x>start),len(data))
        entries[sid]=dict(id=sid,name=name,flags=flags,start=start,end=end)
    require({x["start"] for x in entries.values()}==set(headers),"Missing or duplicate DSN sheet offset")
    return entries


def native_unpacked_ref(entity,component,scope):
    """Known anonymous, simulation-only schematic symbols.
    Preserve their source identity, but never create a physical package."""
    model=component["model"]
    button=(model=="BUTTON" and component["properties"].get("PRIMITIVE")=="PASSIVE,RTSWITCH"
            and set(entity["pins"])=={("1",""),("2","")})
    require(not entity["ref"] and (model.startswith("$I") or button),
            f"Unknown unpackaged schematic component #{entity['id']} ({model})")
    ref=f"{model}#{entity['header'][3]:04X}"
    return ref if scope=="ROOT" else scope+"_"+ref


def parse_native_hierarchy(data,sheets,entities):
    """Flatten the compiled CDB instance directory. DSN wire addresses
    belong to a source sheet, not a compiled instance, so resolve each
    instance separately and only join across explicit hierarchy ports
    or global power rails. Never merge repeated local labels by name."""
    directory=native_sheet_directory(data)
    instances=defaultdict(list)
    for sh in sheets:
        instances[sh["root"]["name"]].append(sh)
    decoded={}
    for instance,ss in instances.items():
        by_id={sh["header"][0]:sh["header"][1] for sh in ss}
        require(set(by_id.values())<=directory.keys(),"CDB sheet missing from DSN directory")
        source={}
        for ref,e in entities.items():
            if e["header"][1] not in by_id or not e["pins"] and not e["package_id"]:
                continue
            key=(by_id[e["header"][1]],e["header"][3])
            require(key not in source,"Ambiguous source sheet/entity mapping")
            source[key]=ref
        spans=[(i,directory[i]["start"],directory[i]["end"]) for i in sorted(set(by_id.values()))]
        decoded[instance]=parse_native_dsn(data,entities,spans,source)
    # Flatten with a union-find over (instance, local connected group).
    parent={}
    def node(instance,group):
        t=instance,group
        parent.setdefault(t,t)
        return t
    def root(v):
        while parent[v]!=v:
            parent[v]=parent[parent[v]]
            v=parent[v]
        return v
    def join(a,b):
        a,b=root(a),root(b)
        if a!=b:parent[max(a,b)]=min(a,b)
    bylabel={}
    global_power={}
    for scope,d in decoded.items():
        for g in d["pin_groups"].values():node(scope,g)
        for g,labels in d["labels"].items():
            v=node(scope,g)
            for label in labels:
                require((scope,label) not in bylabel or bylabel[scope,label]==v,
                        f"Duplicate scoped label {scope}:{label}")
                bylabel[scope,label]=v
                if label in POWER_NAMES:
                    if label in global_power:join(v,global_power[label])
                    else:global_power[label]=v
        for g in d["pin_groups"].values():
            if g.startswith("implicit:"):
                label=g.split(":",1)[1]
                v=node(scope,g)
                if label in global_power:join(v,global_power[label])
                else:global_power[label]=v
    links=[]
    unused_ports=[]
    for scope,d in decoded.items():
        # All observed child IDs are direct children of ROOT. Nested
        # hierarchies are deliberately rejected rather than guessed.
        for child,template,label,g in d["subports"]:
            require(scope=="ROOT" and child in decoded,f"Unsupported nested/unmatched instance {scope}/{child}")
            require(any(directory[sh["header"][1]]["name"]==template for sh in instances[child]),
                    f"Subcircuit {child} references unexpected template {template}")
            if (child,label) not in bylabel:
                # The parent may expose an input which the child does
                # not use. No child wire exists to connect; record this
                # explicitly rather than joining an arbitrary net.
                unused_ports.append((scope,child,label))
                continue
            join(node(scope,g),bylabel[child,label])
            links.append((scope,child,label))
    require(set(decoded)-{"ROOT"}=={x[1] for x in links},"Missing subcircuit instance port links")
    # Parent signal names take precedence. For truly local nets, keep a
    # scoped alias; this must not match another instance's unqualified name.
    all_labels=defaultdict(set)
    child_labels=defaultdict(set)
    for scope,d in decoded.items():
        for g,labels in d["labels"].items():
            v=root(node(scope,g))
            for label in labels:
                if scope=="ROOT" or label in POWER_NAMES:all_labels[v].add(label)
                else:child_labels[v].add(scope+"_"+label)
    for label,v in global_power.items():
        all_labels[root(v)].add(label)
    for v,labels in child_labels.items():
        if not all_labels[v]:all_labels[v].update(labels)
    def group(scope,g):return repr(root(node(scope,g)))
    components={};pin_groups={};terminals=[];errors=[];holders=defaultdict(int)
    for scope,d in decoded.items():
        errors.extend(f"{scope}: {x}" for x in d["errors"])
        for ref,c in d["components"].items():
            entity=entities[ref]
            newref=ref
            if not entity["package_id"]:
                newref=native_unpacked_ref(entity,c,scope)
                require(newref not in entities,"Duplicate synthetic simulation reference")
                entities[newref]=entities.pop(ref)
            require(newref not in components,"Duplicate flattened component")
            components[newref]=c
            for pin in c["pin_wires"]:
                pin_groups[newref,pin]=group(scope,d["pin_groups"][ref,pin])
        if scope=="ROOT":
            terminals.extend((group(scope,g),name,kind) for g,name,kind in d["terminals"])
        for k,n in d["wire_holder_counts"].items():holders[k]+=n
    return dict(components=components,pin_groups=pin_groups,labels={repr(v):sorted(labels) for v,labels in all_labels.items()},
                errors=errors,terminals=terminals,wire_count=sum(d["wire_count"] for d in decoded.values()),
                junction_count=sum(d["junction_count"] for d in decoded.values()),
                instrument_links=sum(d["instrument_links"] for d in decoded.values()),
                unattached_terminals=[f"{scope}:{v}" for scope,d in decoded.items() for v in d["unattached_terminals"]],
                wire_holder_counts=dict(holders),hierarchy_instances=sorted(decoded),hierarchy_port_links=links, unused_hierarchy_ports=unused_ports)


# Codes verified against the APU logical SDF for all matching model pins.
NATIVE_PIN_KINDS = {0: "PS", 1: "IP", 2: "OP", 3: "IO", 4: "TS", 7: "PP"}
NATIVE_BUS = re.compile(r".*\[\d+\.\.\d+\]$")
NATIVE_BOUNDARIES = {"EXPANSIONBUSH1", "EXPANSIONBUSP1", "VIDEOP1"}


def native_header_guid_size(data,q):
    """Both device and footprint names can be followed by a 12-byte
    header containing a length-prefixed UUID in braces and a NUL."""
    if q+13>len(data):
        return None
    n=struct.unpack_from("<H",data,q+10)[0]
    if n not in (0,38) or data[q+12+n:q+13+n]!=b"\0":
        return None
    if n and not re.fullmatch(rb"\{[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\}",data[q+12:q+12+n]):
        return None
    return n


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
        # Device-name record, 13-byte header plus optional GUID,
        # followed by record length (including the length field).
        q=hits[0].end()
        extra=native_header_guid_size(library,q)
        require(extra is not None,f"{model}: unsupported device GUID header")
        h=q+13+extra
        require(h+4<=limit,f"{model}: truncated device record header")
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


def native_layout_markers(ref, package):
    footprint=package["footprint"].encode("cp1252")
    for name in sorted({ref,package.get("layout_ref",ref)}):
        r=name.encode("cp1252")
        yield struct.pack("<IH",package["id"],len(footprint))+footprint+b"\xff"+struct.pack("<I",len(r))+r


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
        count=sum(data.count(marker) for marker in native_layout_markers(ref,package))
        require(count <= 1, f"{ref}: ambiguous placed package records")
        if count:
            placed.add(ref)
    return placed


def native_select_packages(packages, placed, board_group=None):
    nondebug = {r for r,p in packages.items()
                if p["footprint"].upper() not in ("","NULL")
                and p["properties"].get("GROUP","").upper() != "DEBUG"
                and not p.get("excluded_from_pcb",False)}
    groups = {packages[r]["properties"].get("GROUP","") for r in nondebug} - {""}
    inferred = False
    placed_groups={packages[r]["properties"].get("GROUP","") for r in placed & nondebug}-{""}
    if board_group is None and len(groups) == 1:
        board_group, inferred = next(iter(groups)), True
    elif board_group is None and len(placed_groups)==1:
        board_group, inferred = next(iter(placed_groups)), True
    if board_group is not None and board_group != "*":
        require(board_group in groups, f"No native board group {board_group!r}; available: {sorted(groups)}")
        intended = {r for r in nondebug if packages[r]["properties"].get("GROUP","") == board_group}
    else:
        intended = nondebug
    # Unexpectedly placed simulation/non-selected packages are still actual
    # hardware and must not silently disappear from the electrical audit.
    return intended, board_group, inferred


def native_pad_names(pad):
    """CDB stores ganged physical pads as e.g. 11/33."""
    if not pad:
        return ()
    names=tuple(pad.split("/"))
    require(all(names) and len(set(names))==len(names) and
            (len(names)==1 or all(x.isdecimal() for x in names)),
            f"Unsupported CDB pad map {pad!r}")
    return names


def native_needs_source_mapping(sheets,entities):
    # A single compiled root can still have renumbered source IDs
    # (e.g. when sheets have been removed) or pin-bearing instruments
    # without a package/ref. Resolve through the sheet directory then.
    return len({sh["root"]["name"] for sh in sheets})>1 or any(
        (e["pins"] or e["package_id"]) and
        (e["id"]!=e["header"][3] or not e["package_id"])
        for e in entities.values())


def read_project(path, board_group=None, mode="logical"):
    path = Path(path)
    try:
        with zipfile.ZipFile(path) as z:
            require(len(z.namelist()) == len(set(z.namelist())), "Duplicate project archive member")
            stamp = ET.fromstring(z.read("PROJECT.XML")).find("TIMESTAMP")
            require(stamp is not None and stamp.get("RELEASE") == "902" and
                    stamp.get("FILEVER") == "917",
                    "Unsupported Proteus project (tested RELEASE=902 FILEVER=917); export SDF instead")
            sheets, entities, packages = parse_native_cdb(z.read("ROOT.CDB"))
            data = z.read("ROOT.DSN")
            hierarchical=len({sh["root"]["name"] for sh in sheets})>1
            source_mapped=native_needs_source_mapping(sheets,entities)
            d = parse_native_hierarchy(data,sheets,entities) if source_mapped else parse_native_dsn(data,entities)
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
    expected={ref for ref,e in entities.items() if e["package_id"] or (source_mapped and e["pins"] and not e["ref"])}
    require(bool(d["components"]) and expected==set(d["components"]),
            "Native DSN/CDB component coverage incomplete; use SDF export. "
            f"Missing: {sorted(expected-set(d['components']))[:12]}")
    pkg_by_id = {p["id"]:r for r,p in packages.items()}
    require(len(pkg_by_id)==len(packages), "Ambiguous CDB package IDs")
    # DSN component flag 0x10 is "Exclude from PCB Layout". Every
    # unit of a multi-unit package must be excluded before marking it
    # excluded at package level (unused units can be excluded alone).
    unit_exclusions=defaultdict(list)
    for ref,c in d["components"].items():
        if entities[ref]["package_id"]:
            unit_exclusions[pkg_by_id[entities[ref]["package_id"]]].append(bool(c["flags"]&0x10))
    for ref,flags in unit_exclusions.items():
        packages[ref]["excluded_from_pcb"]=all(flags)
    intended, board_group, inferred = native_select_packages(packages,placed,board_group)
    hardware = intended | placed
    info = dict(release=902,filever=917,cdb_entities=len(entities),component_records=len(d["components"]),
                embedded_initialisation_bytes=sum(e["tail"][0] for e in entities.values()),
                excluded_from_pcb=sorted(r for r,p in packages.items() if p.get("excluded_from_pcb")),
                recovered_pad_maps=sorted(ref for ref,e in entities.items() if e.get("pad_mapping_source")),
                board_groups={g:dict(intended=sum(r in intended for r in packages if packages[r]["properties"].get("GROUP","")==g),
                                     placed=sum(r in placed for r in packages if packages[r]["properties"].get("GROUP","")==g))
                              for g in sorted({p["properties"].get("GROUP","") for p in packages.values()}-{""})},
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
        if pkg is None and source_mapped and not entities[ref]["package_id"]:
            if mode=="logical":
                props=dict(c["properties"],PACKAGE="NULL",NATIVE_HARDWARE="0",NATIVE_PLACED="0")
                parts[ref]=Part(ref,c["model"],c["value"],props)
            continue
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
            if m==c["value"] and value==c["model"]:
                m,value=c["model"],c["value"]
            parts[pkg] = Part(pkg,m,value,props)
    info["ref_packages"]=ref_packages
    if source_mapped:
        notes.append("Native schematic reconstructed using compiled-to-source sheet and entity identities.")
    if hierarchical:
        notes.append("Native hierarchy expanded using exact translated subcircuit port coordinates.")
        info["hierarchy_instances"]=d["hierarchy_instances"]
        info["hierarchy_port_links"]=d["hierarchy_port_links"]
        info["unused_hierarchy_ports"]=d["unused_hierarchy_ports"]
        if d["unused_hierarchy_ports"]:
            notes.append("Parent ports with no matching child wire: "+", ".join(child+":"+label for _,child,label in d["unused_hierarchy_ports"]))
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
            if not pad or ref not in ref_packages:
                continue
            for name in native_pad_names(pad):
                pp=Pin(ref_packages[ref],kind,name)
                require(pp.identity not in physical_seen or physical_seen[pp.identity]==group,
                        f"Conflicting physical pad mapping: {pp.label}")
                physical_seen[pp.identity]=group
                groups[group].append(pp)
            continue
        groups[group].append(pp)
    info["skipped_bus_symbols"]=skipped_bus
    # Choose descriptive primary aliases deterministically, preferring
    # power and non-numeric/non-DG names; preserve every alias in reports.
    names_used=set()
    nets,netprops,aliases = {},{},{}
    terminal_map=defaultdict(set)
    for g,name,kind in d["terminals"]:
        k={"$TERINPUT":"IT","$TEROUTPUT":"OT","$TERBIDIR":"BT"}.get(kind)
        if k:
            terminal_map[g].add(Pin(name,k))
    # An explicit bidirectional terminal supersedes the same-named
    # input/output declarations, as in the MegaCart logical export.
    for g,pins in terminal_map.items():
        bidir={p.ref for p in pins if p.kind=="BT"}
        terminal_map[g]={p for p in pins if p.kind=="BT" or p.ref not in bidir}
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


PIN_TYPE_CHOICES = frozenset(NATIVE_PIN_KINDS.values())


def parse_pin_type_overrides(values):
    """Exact reference and logical pin label; preserve punctuation and
    split at the last '=' because some Proteus pin names contain '='."""
    overrides={}
    for value in values:
        label,sep,kind=value.rpartition("=")
        label,kind=label.strip().upper(),kind.strip().upper()
        if not sep or "." not in label or label.startswith(".") or label.endswith(".") or kind not in PIN_TYPE_CHOICES:
            raise ValueError(f"Invalid pin type override {value!r}; use REF.LOGICAL_PIN=TYPE "
                             f"({', '.join(sorted(PIN_TYPE_CHOICES))})")
        if label in overrides and overrides[label]!=kind:
            raise ValueError(f"Conflicting pin type overrides for {label}")
        overrides[label]=kind
    return overrides


def apply_pin_type_overrides(sdf, overrides):
    """Copy net rows, apply exact overrides, and return an audit trail.
    The original imported pin objects and all project files are unchanged."""
    if not overrides:return sdf,[]
    overrides=parse_pin_type_overrides(f"{label}={kind}" for label,kind in overrides.items())
    matches=defaultdict(list)
    for n,pins in sdf.nets.items():
        for index,p in enumerate(pins):
            if p.ref in sdf.parts and p.pin and p.label.upper() in overrides:
                matches[p.label.upper()].append((n,index,p))
    applied=[]
    # Validate all targets before making any changes.
    for label in sorted(overrides):
        candidates=matches[label]
        if len(candidates)!=1:
            raise ValueError(f"Pin type override {label}: "
                             +("no matching component pin" if not candidates else "ambiguous component pin")
                             +"; use the exact logical reference and pin name")
        n,_,p=candidates[0]
        applied.append(dict(pin=p.label,old_type=p.kind,new_type=overrides[label],logical_net=n))
    nets={n:list(pins) for n,pins in sdf.nets.items()}
    for label,kind in overrides.items():
        n,index,p=matches[label][0]
        nets[n][index]=replace(p,kind=kind)
    return replace(sdf,nets=nets),applied


def pin_type_notes(applied):
    return [f"Pin type override: {x['pin']} {x['old_type']} -> {x['new_type']} (analysis only)."
            for x in applied]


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
          output_overrides=None, include_virtual=False, assume_ls=True, extra_clock_threshold=8, external_headers=None,
          pin_type_overrides=None):
    if sdf.mode != "logical":
        raise ValueError("Audit requires LOGICAL SDF (pin names); PHYSICAL SDF is supported by compare.")
    sdf,applied_pin_types=apply_pin_type_overrides(sdf,pin_type_overrides)
    bom = bom or {}
    notes = sdf.warnings + pin_type_notes(applied_pin_types) + assign_parts(sdf, bom, assume_ls)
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
        if inputs and not drivers and not extra and not any(p.kind in {"IT", "BT", "PR", "PT"} for p in endpoints):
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
                summary={s:sum(f["severity"]==s for f in findings) for s in order},
                **({"pin_type_overrides":applied_pin_types} if applied_pin_types else {}))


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
    if r.get("native",{}).get("hierarchy_instances"):
        print(f"Hierarchy: {', '.join(r['native']['hierarchy_instances'])}; "
              f"{len(r['native']['hierarchy_port_links'])} parent-to-child port links.")
    if len(r.get("native",{}).get("board_groups",{}))>1:
        print("Board groups (placed/intended): "+", ".join(f"{g}={v['placed']}/{v['intended']}" for g,v in r["native"]["board_groups"].items()))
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
        def test_passive_logical_sdf_and_bidir_terminal(self):
            with tempfile.TemporaryDirectory() as td:
                f=Path(td)/"button.SDF"
                f.write_text("ISIS SCHEMATIC DESCRIPTION FORMAT 8.0\n"
                             "*PARTLIST,1\nBUTTON#0019,BUTTON,,EID=19,PACKAGE=NULL\n"
                             "*NETLIST,2\nSIGNAL,2\nSIGNAL,BT\nBUTTON#0019,PS,2\n"
                             "GND,1,CLASS=POWER\nBUTTON#0019,PS,1\n")
                sdf=read_sdf(f)
                self.assertEqual(sdf.mode,"logical")
                self.assertFalse(sdf.warnings)
                self.assertTrue(sdf.parts["BUTTON#0019"].virtual)
        def test_native_unpacked_button(self):
            entity={"ref":"","id":25,"header":[25,1,0,25],"pins":[("1",""),("2","")]}
            button={"model":"BUTTON","properties":{"PRIMITIVE":"PASSIVE,RTSWITCH"}}
            self.assertEqual(native_unpacked_ref(entity,button,"ROOT"),"BUTTON#0019")
            self.assertEqual(native_unpacked_ref(entity,button,"SUB1"),"SUB1_BUTTON#0019")
            with self.assertRaises(FormatError):
                native_unpacked_ref(dict(entity,pins=[("1","1"),("2","2")]),button,"ROOT")
            with self.assertRaises(FormatError):
                native_unpacked_ref(entity,dict(button,properties={}),"ROOT")
        def test_native_cdb_payload_and_shared_package(self):
            def ints(*values):return struct.pack("<"+"I"*len(values),*values)
            def string(value):
                raw=value.encode("ascii")
                return struct.pack("<H",len(raw))+raw
            def root(i,name):return ints(i,0)+string(name)+b"\0"+ints(0,0)
            def sheet(i,instance):return ints(i,i,instance)+string("S")+ints(10,0)
            def entity(i,sh,ref,pin,pad,payload=b""):
                return (ints(i,sh,0,i)+string(ref)+ints(1)+string(pin)+string(pad)
                        +ints(len(payload))+payload+ints(7,0))
            def package():
                return (ints(7,1,0,0,0)+b"".join(map(string,("U1","7408","7408","DIL14")))
                        +ints(4))
            prefix=(ints(9,2)+root(1,"ROOT")+root(2,"SUB1")+ints(1,2)
                    +sheet(1,1)+sheet(2,2)+ints(2))
            suffix=bytes.fromhex("010000000100000000000001000000")+ints(1)+package()+ints(0)
            image=bytes([255])*256+b"\0\xff"
            first=entity(1,1,"U1:A","A","1",image)
            data=prefix+first+entity(3,2,"U1:B","A","4")+suffix
            _,entities,packages=parse_native_cdb(data)
            self.assertEqual(set(entities),{"U1:A","SUB1_U1:B"})
            self.assertEqual(entities["U1:A"]["tail"],[len(image),7,0])
            self.assertEqual(entities["SUB1_U1:B"]["id"],3)
            self.assertEqual(set(packages),{"U1"})
            with self.assertRaises(FormatError):
                parse_native_cdb(prefix+first+entity(3,2,"U1:B","A","1")+suffix)
            with self.assertRaises(FormatError):
                parse_native_cdb(data[:-5])
        def test_native_scalar_bus_taps(self):
            def wire(flag,points,label=""):
                size=33 if flag else 29
                raw=(bytes([flag])+struct.pack("<I",size)+bytes(size-9)+b"WIRE\0")
                style=b"Default Font\0WIRE LABEL\0"+bytes(4)
                if label:
                    label=label.encode("ascii")
                    raw+=struct.pack("<H",1)+b"\xff"+struct.pack("<I",len(label))+label+bytes(14)+struct.pack("<I",len(style)+4)+style
                else:raw+=bytes(2)
                return raw+struct.pack("<H",len(points))+b"".join(struct.pack("<ii",*p) for p in points)
            data=bytes(8)
            a=len(data);data+=wire(0,[(0,0),(10,0)],"BIT0")
            b=len(data);data+=wire(1,[(10,0),(20,0)],"BIT[0..1]")
            c=len(data);data+=wire(0,[(20,0),(30,0)],"BIT1")
            def junction(x,ptr1,ptr2):
                return b"\x01"+struct.pack("<ii4I",x,0,ptr1,ptr2,0,0)
            data+=junction(10,a,b)+junction(20,b,c)
            result=parse_native_dsn(data,{})
            self.assertEqual(result["wire_count"],3)
            self.assertEqual(result["junction_count"],2)
            self.assertEqual(set(tuple(x) for x in result["labels"].values()),{("BIT0",),("BIT1",)})
        def test_duplicate_anonymous_physical_net(self):
            with tempfile.TemporaryDirectory() as td:
                f=Path(td)/"anonymous.SDF"
                head=("ISIS SCHEMATIC DESCRIPTION FORMAT 8.0\n*PARTLIST,1\n"
                      "X,TEST,TEST,PACKAGE=NULL\n*NETLIST,2\n")
                f.write_text(head+"#-0001,1\nX,PS,1\n#-0001,1\nX,PS,2\n")
                netlist=read_sdf(f)
                self.assertEqual(len(netlist.nets),2)
                self.assertTrue(all(unnamed(n) for n in netlist.nets))
                self.assertEqual({p.pin for pins in netlist.nets.values() for p in pins},{"1","2"})
                f.write_text(head+"DATA,1\nX,PS,1\nDATA,1\nX,PS,2\n")
                with self.assertRaises(ValueError):read_sdf(f)
        def test_native_device_optional_guid(self):
            name=b"TEST"
            glyph=bytes([1])+bytes(15)+b"$PINDEFAULT\0A\0"+"1".encode()+b"\0"
            def record(guid):
                h=struct.pack("<H",len(name))+name+bytes(10)+struct.pack("<H",len(guid))+guid+b"\0"
                return h+struct.pack("<I",4+len(glyph))+glyph+b"ISIS CIRCUIT FILE\x1a"
            comp={"U1":{"model":"TEST","pin_wires":{"A":1}}}
            self.assertEqual(native_pin_kinds(record(b""),comp),{("U1","A"):"IP"})
            self.assertEqual(native_pin_kinds(record(b"{0142dd5a-7f8a-46cd-a2bd-6b24a3fc8290}"),comp),{("U1","A"):"IP"})
            with self.assertRaises(FormatError):
                native_pin_kinds(record(b"invalid"),comp)
        def test_single_root_source_mapping(self):
            sheets=[{"root":{"name":"ROOT"}}]
            entry={"pins":[("A","1")],"package_id":1,"id":1,"header":[1,2,0,1]}
            self.assertFalse(native_needs_source_mapping(sheets,{"U1":entry}))
            self.assertTrue(native_needs_source_mapping(sheets,{"U1":dict(entry,header=[1,2,0,70])}))
            self.assertTrue(native_needs_source_mapping(sheets,{"":dict(entry,package_id=0)}))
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
        def test_translated_hierarchy_ports(self):
            # Port records may be stored after all SUBCKT IDs. Record
            # order is deliberately permuted; only geometry determines
            # the instance. Named ports in one shared template.
            blocks=[(1,"SUB1","CHAN",(100,100)),(1,"SUB2","CHAN",(400,170)),
                    (1,"SUB3","CHAN",(800,230))]
            ports=[(1,"VOLUME",b"$SCPINPUT",(805,250),30),
                   (1,"VOLUME",b"$SCPINPUT",(105,120),10),
                   (1,"VOLUME",b"$SCPINPUT",(405,190),20),
                   (1,"POSITION",b"$SCPOUTPUT",(490,200),21),
                   (1,"POSITION",b"$SCPOUTPUT",(890,260),31),
                   (1,"POSITION",b"$SCPOUTPUT",(190,130),11)]
            self.assertEqual(set(resolve_native_subports(blocks,ports)),
                             {("SUB1","CHAN","VOLUME",10),("SUB2","CHAN","VOLUME",20),
                              ("SUB3","CHAN","VOLUME",30),("SUB1","CHAN","POSITION",11),
                              ("SUB2","CHAN","POSITION",21),("SUB3","CHAN","POSITION",31)})
            with self.assertRaises(FormatError):
                resolve_native_subports(blocks,ports[:-1])
            ports[-1]=(1,"POSITION",b"$SCPOUTPUT",(191,130),11)
            with self.assertRaises(FormatError):
                resolve_native_subports(blocks,ports)
        def test_native_ganged_pads_and_board_group(self):
            self.assertEqual(native_pad_names("11/33"),("11","33"))
            with self.assertRaises(FormatError):
                native_pad_names("11/11")
            packs={"U1":{"id":1,"footprint":"DIL","properties":{"GROUP":"Audio"}},
                   "U2":{"id":2,"footprint":"DIL","properties":{"GROUP":"Video"}},
                   "SUB1_U3":{"id":3,"layout_ref":"U3","footprint":"DIL","properties":{"GROUP":"Audio"}}}
            self.assertEqual(native_select_packages(packs,{"U1"}),({"U1","SUB1_U3"},"Audio",True))
            raw=list(native_layout_markers("SUB1_U3",packs["SUB1_U3"]))
            self.assertEqual(len(raw),2)
            self.assertEqual(native_placements(b"PCB LAYOUT FILE\x1a"+raw[0],packs),{"SUB1_U3"})
            self.assertEqual(native_placements(b"PCB LAYOUT FILE\x1a"+raw[1],packs),{"SUB1_U3"})
            with self.assertRaises(FormatError):
                native_placements(b"PCB LAYOUT FILE\x1a"+b"".join(raw),packs)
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
        def test_routed_branch_via_and_layer_isolation(self):
            p=lambda ref,xy,through=False:dict(ref=ref,pin="1",xy=xy,through=through)
            # 10 mm top, branching at 4 mm; 4 mm on inner layer via.
            # A crossing 4 mm track on another layer must remain isolated.
            u=LAYOUT_UNITS_PER_MM
            tracks=[(0,[(0,0),(10*u,0)]),(0,[(4*u,0),(4*u,3*u)]),
                    (2,[(10*u,0),(10*u,4*u)]),(3,[(2*u,1*u),(6*u,1*u)])]
            pads=[p("A",(0,0)),p("B",(4*u,3*u)),p("C",(10*u,4*u),True),
                  p("D",(6*u,1*u),True)]
            g,e,total,stubs=route_graph("N",tracks,[(10*u,0)],pads)
            d=route_distances(g,e["A","1"][0],150.,.01)
            self.assertAlmostEqual(total,21.)
            self.assertAlmostEqual(d[e["B","1"][0]][1],7.)
            self.assertAlmostEqual(d[e["C","1"][0]][1],14.)
            self.assertEqual(d[e["C","1"][0]][2],2)
            self.assertNotIn(e["D","1"][0],d)
            # An exact mid-segment termination is split into two paths.
            route_add(g,e["B","1"][0],e["D","1"][0],contacts=1)
            d=route_distances(g,e["A","1"][0],150.,.01)
            self.assertEqual(d[e["D","1"][0]][3],1)
        def test_routed_track_record_names_and_format(self):
            def via(name,xy,flag=2):
                n=name.encode()
                return (b"\xff\xff"+bytes(5)+b"\x80"+struct.pack("<HBii",76,flag,*xy)+
                        bytes(11)+b"\xff"*4+struct.pack("<IH",1,len(n))+n)
            def track(name,layer,pts,flags=bytes.fromhex("0001000000010000")):
                n=name.encode()
                h=struct.pack("<IB",len(pts)-1,layer)+bytes(14)+flags
                return h+b"".join(struct.pack("<ii",*p) for p in pts)+b"\xff"*4+b"\0"+struct.pack("<H",len(n))+n
            b=b"PCB LAYOUT FILE\x1a"+bytes(8)+via("V",(1,2))+track("A",0,[(0,0),(1,2)])+bytes(4)+track("B",2,[(1,2),(4,5)])+bytes(20)
            v,t=layout_routes(b)
            self.assertEqual(v,[("V",(1,2))])
            self.assertEqual(t,[("A",0,[(0,0),(1,2)]),("B",2,[(1,2),(4,5)])])
            with self.assertRaises(FormatError):layout_routes(b[:-25]+b"broken")
            prefix=b"PCB LAYOUT FILE\x1a"+bytes(8)+via("V",(1,2))
            variant=bytes.fromhex("0001000000000000")
            points=[(0,0),(1,2)]
            self.assertEqual(layout_routes(prefix+track("GND=POWER",0,points,variant))[1],
                             [("GND=POWER",0,points)])
            self.assertEqual(layout_routes(prefix+track("SIGNAL",1,points,variant))[1],
                             [("SIGNAL",1,points)])
            self.assertEqual(layout_routes(prefix+track("GND=POWER",2,points,variant))[1],
                             [("GND=POWER",2,points)])
            # Mixed via record types share the all-layer mask and record delimiter.
            prefix=b"PCB LAYOUT FILE\x1a"+bytes(8)+via("V",(1,2))+bytes(4)+via("W",(3,4),0)
            self.assertEqual(layout_routes(prefix+track("SIGNAL",1,points,variant))[0],
                             [("V",(1,2)),("W",(3,4))])
            with self.assertRaises(FormatError):
                layout_routes(prefix+track("SIGNAL",1,points,bytes(8)))
        def test_native_footprint_optional_guid(self):
            def definition(guid):
                name=b"TEST"
                h=struct.pack("<H",len(name))+name+bytes(10)+struct.pack("<H",len(guid))+guid
                h+=bytes(9)+b"\x01\x00\x95\x03"+struct.pack("<I",2)
                def pad(label,x,y):
                    return struct.pack("<ii",x,y)+bytes(16)+label.ljust(8,b"\0")+b"PADSTYLE\0"
                return h+pad(b"1",0,0)+pad(b"2",127000,0)+b";PAD STYLES\nPADSTYLE,1\n;TRACE STYLES"
            expected=[("1",(0,0)),("2",(127000,0))]
            self.assertEqual(layout_footprint(definition(b""),"TEST"),expected)
            self.assertEqual(layout_footprint(definition(b"{3ba19804-9902-4947-8e12-1a56b14ef014}"),"TEST"),expected)
            with self.assertRaises(FormatError):
                layout_footprint(definition(b"not-a-valid-guid"),"TEST")
        def test_native_mechanical_pad(self):
            package={"id":7,"footprint":"TEST"}
            prefix=next(native_layout_markers("J3",package))+b"PART VALUE\0"+bytes(4)+struct.pack("<I",2)
            def pad(flags,point,net=b""):
                record=flags+bytes(3)+struct.pack("<ii",*point)+bytes(15)+struct.pack("<I",bool(net))
                return record+(struct.pack("<H",len(net))+net if net else b"")
            mask=b"\x3d"+bytes(7)
            base=pad(bytes(8),(100,200),b"SIGNAL")
            definition=[("1",(0,0)),("MH1",(1000,0))]
            result=layout_package_pads(prefix+base+pad(mask,(1100,200)),"J3",package,definition)
            self.assertEqual(result[0]["net"],"SIGNAL")
            self.assertEqual(result[1]["net"],"")
            self.assertFalse(result[1]["through"])
            with self.assertRaises(FormatError):
                layout_package_pads(prefix+base+pad(mask,(1100,200),b"SIGNAL"),"J3",package,definition)
            with self.assertRaises(FormatError):
                layout_package_pads(prefix+base+pad(mask,(1100,200)),"J3",package,[("1",(0,0)),("2",(1000,0))])
        def test_pin_type_overrides(self):
            parts={"U1":Part("U1","SUPERVISOR","",{}),"U2":Part("U2","74161","",{})}
            nets={"RESET":[Pin("U1","PS","$RESET$"),Pin("U2","IP","MR")],
                  "EQUALITY":[Pin("U1","PS","A=B")]}
            sdf=SDF("test",parts,nets,{},"logical",[])
            mapping=parse_pin_type_overrides(["u1.$reset$=op","U1.A=B=TS"])
            self.assertEqual(mapping,{"U1.$RESET$":"OP","U1.A=B":"TS"})
            changed,applied=apply_pin_type_overrides(sdf,mapping)
            self.assertEqual(changed.nets["RESET"][0],Pin("U1","OP","$RESET$"))
            self.assertEqual(changed.nets["EQUALITY"][0],Pin("U1","TS","A=B"))
            self.assertEqual(sdf.nets["RESET"][0],Pin("U1","PS","$RESET$"))
            self.assertEqual(applied[0]["old_type"],"PS")
            report=audit(sdf,pin_type_overrides={"U1.$RESET$":"OP"})
            self.assertEqual(report["pin_type_overrides"][0]["new_type"],"OP")
            self.assertTrue(any(f["rule"]=="UNKNOWN_DRIVER_RATING" and f["net"]=="RESET" for f in report["findings"]))
            self.assertFalse(report["budgets"])
            for invalid in (["U1.$RESET$=WRONG"],["U1=OP"],["U1.P=OP","u1.p=PS"]):
                with self.assertRaises(ValueError):parse_pin_type_overrides(invalid)
            with self.assertRaises(ValueError):apply_pin_type_overrides(sdf,{"U99.X":"OP"})
            ambiguous=replace(sdf,nets=dict(nets,OTHER=[Pin("U1","PS","$RESET$")]))
            with self.assertRaises(ValueError):apply_pin_type_overrides(ambiguous,{"U1.$RESET$":"OP"})
        def test_timing_sort(self):
            # Net A has independent drivers; B falls between them.
            # No-source and no-measurement rows must sort last.
            a=dict(net="A",drivers=[dict(source="U1.1",min_delay_ns=1.,max_delay_ns=4.,skew_ns=3.,slow_skew_ns=3.5),
                                   dict(source="U2.1",min_delay_ns=2.,max_delay_ns=2.1,skew_ns=.1,slow_skew_ns=.2)])
            b=dict(net="B",drivers=[dict(source="U3.1",min_delay_ns=3.,max_delay_ns=3.5,skew_ns=.5,slow_skew_ns=.6)])
            c=dict(net="C",drivers=[dict(source="U4.1")])
            d=dict(net="D",drivers=[])
            rows=[a,b,c,d]
            def order(metric=None,ascending=False):
                return [(r["net"],e["source"] if e else "") for r,e in timing_driver_rows(rows,metric,ascending)]
            self.assertEqual(order(),[("A","U1.1"),("A","U2.1"),("B","U3.1"),("C","U4.1"),("D","")])
            self.assertEqual(order("max"),[("A","U1.1"),("B","U3.1"),("A","U2.1"),("C","U4.1"),("D","")])
            self.assertEqual(order("min")[:3],[("B","U3.1"),("A","U2.1"),("A","U1.1")])
            self.assertEqual(order("skew",True)[:3],[("A","U2.1"),("B","U3.1"),("A","U1.1")])
            self.assertEqual(order("slow-skew")[:3],[("A","U1.1"),("B","U3.1"),("A","U2.1")])
            self.assertEqual(order("max",True)[-2:],[("C","U4.1"),("D","")])
            sorted_report=sort_timing_json({"nets":rows},"min")
            self.assertEqual([r["net"] for r in sorted_report["nets"]],["B","A","C","D"])
            self.assertEqual([e["source"] for e in a["drivers"]],["U2.1","U1.1"])
        def test_routed_net_labels(self):
            self.assertEqual(routed_net_labels("#00448",{"#00455"}),
                             dict(net="#00455",internal_net="#00448",layout_nets=["#00455"]))
            self.assertEqual(routed_net_labels("#00418",{"#00448"})["net"],"#00448")
            self.assertEqual(routed_net_labels("REGSEL",{"REGSEL","_CS"})["net"],"REGSEL + _CS")
            with self.assertRaises(FormatError):routed_net_labels("#00001",set())
        def test_routed_revision_diff(self):
            def r(mm):
                return dict(project=str(mm),nets=[dict(drivers=[dict(paths=[dict(source="A.1",receiver="B.2",
                    net="N",length_mm=mm,delay_ns=mm/150,layer_transitions=0,switch_contacts=0)])])])
            self.assertEqual(compare_routed_timing(r(10),r(10))["changed_paths"],[])
            self.assertEqual(compare_routed_timing(r(10),r(160))["changed_paths"][0]["delta_ns"],1.)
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
        require(sdf.mode in ("logical","unknown"),"Fixture --logical-sdf must be a logical export")
        # Caller explicitly identifies the export kind when no logic
        # pin evidence is present (e.g. all-passive symbols).
        if sdf.mode=="unknown":sdf.mode="logical"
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
        # SDF without a placement BOM cannot run native placement rules.
        # Compare only common checks; report the native-only review separately.
        placement_rules={"UNEXPECTED_PLACED_COMPONENT","UNPLACED_DRIVER_DEPENDENCY","SIMULATION_SHARED_DRIVER"}
        comparable_placement=bool(ra["placement"] and rb["placement"])
        def rule_counts(report):
            out=defaultdict(int)
            for f in report["findings"]:
                if comparable_placement or f["rule"] not in placement_rules:
                    out[(f["severity"],f["rule"])]+=1
            return dict(out)
        if not comparable_placement:
            native_only=sum(f["rule"] in placement_rules for f in rb["findings"])
            if native_only:
                print(f"  {native_only} native-only placement findings (no placement BOM supplied)")
        budgets_ok=budget_signature(ra)==budget_signature(rb)
        audit_ok=budgets_ok and rule_counts(ra)==rule_counts(rb) and ra["switches"]==rb["switches"]
        print(f"  audit budgets, rule counts, DIP settings: {'PASS' if audit_ok else 'FAIL'} "
              f"({len(rb['budgets'])} native budgets)")
        ok &= not diff["changed"] and direction_ok and audit_ok
    if physical:
        sdf=read_sdf(physical)
        require(sdf.mode in ("physical","unknown"),"Fixture --physical-sdf must be a physical export")
        if sdf.mode=="unknown":sdf.mode="physical"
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


# The layout reader below is intentionally restricted to the observed
# Proteus 9.02 / 917 layout structure. Coordinates are in 10 nm units
# (127000 units = 1.27 mm, checked against SOIC127 footprint pitch).
LAYOUT_UNITS_PER_MM = 100000
LAYOUT_LAYERS = (0, 1, 2, 3, 4, 5, 6, 15)
ROUTE_CONTROL = re.compile(r"CLK|CLOCK|PCINCR|LATCHINSTR|RESET|FLUSHCACHE|MEWR|MEMWRITE|WRITEPULSE|WRITESLOT|NEXTINSTR|INTERCEPTBUS|PASSTHROUGH|LATCHEDWRITEDESIRED", re.I)


def layout_u16(data, pos):
    return struct.unpack_from("<H", data, pos)[0]


def layout_u32(data, pos):
    return struct.unpack_from("<I", data, pos)[0]


def layout_xy(data, pos):
    return struct.unpack_from("<ii", data, pos)


def layout_footprint(data, footprint):
    """Read ordered footprint pad labels and reference coordinates."""
    f = footprint.encode("cp1252")
    ends=[]
    for m in re.finditer(re.escape(struct.pack("<H",len(f))+f),data):
        q=m.end()
        if q+25>len(data):continue
        n=native_header_guid_size(data,q)
        if n is None:continue
        if data[q+21+n:q+25+n]==b"\x01\x00\x95\x03":
            ends.append(q+n)
    require(len(ends) == 1, f"Layout: cannot uniquely locate {footprint} definition")
    q = ends[0]
    count = layout_u32(data,q+25)
    end = data.index(b";PAD STYLES\n",q)
    end2 = data.index(b";TRACE STYLES",end)
    styles = [x.split(b",")[0] for x in data[end+12:end2].splitlines() if b"," in x]
    require(0 < count < 10000 and styles and end-q < 1000000,
            f"Layout: unsupported footprint definition {footprint}")
    # Pin label is a fixed eight-byte field immediately before the style
    # name; previous 24 bytes hold position and other pad attributes.
    pattern = rb"(?:" + b"|".join(map(re.escape, sorted(styles,key=len,reverse=True))) + rb")\x00"
    pads = []
    for m in re.finditer(pattern,data[q:end]):
        off = q+m.start()
        label = data[off-8:off].split(b"\0")[0]
        if re.fullmatch(rb"[A-Za-z0-9_+.-]+",label):
            pads.append((label.decode("ascii"),layout_xy(data,off-32)))
    require(len(pads)==count,f"Layout: {footprint} expected {count} pads, decoded {len(pads)}")
    return pads


def layout_package_pads(data, ref, package, definition):
    markers=[m for m in native_layout_markers(ref,package) if m in data]
    require(sum(data.count(m) for m in markers)==1,f"Layout: missing or ambiguous {ref}")
    marker=markers[0]
    a=data.index(marker)+len(marker)
    q=data.index(b"PART VALUE\0",a)+11
    require(q-a < 4096, f"Layout: unsupported component text record {ref}")
    count=layout_u32(data,q+4)
    require(data[q:q+4]==bytes(4) and count==len(definition),f"Layout: inconsistent pad count for {ref}")
    i=q+8
    pads=[]
    for label,_ in definition:
        flags=data[i:i+8]
        n=layout_u32(data,i+34)
        # The stereo jack has unconnected mechanical mounting holes.
        # Retain geometry for the rigid-transform check, but never
        # treat these as plated electrical pad connections.
        mechanical=flags==b"\x3d"+bytes(7) and n==0 and re.fullmatch(r"MH\d+",label)
        require(flags in (bytes(8),b"\xff\xff"+bytes(5)+b"\x80") or mechanical,
                f"Layout: unsupported pad layer mask for {ref}.{label}")
        require(n in (0,1),f"Layout: unsupported pad net count for {ref}.{label}")
        if n:
            l=layout_u16(data,i+38)
            require(0<l<1024 and i+40+l<=len(data), "Layout: invalid pad net name length")
            name=data[i+40:i+40+l].decode("cp1252")
            end=i+40+l
        else:
            name=""
            end=i+38
        pads.append(dict(ref=ref,pin=label,net=name,xy=layout_xy(data,i+11),
                         through=flags[:2]==b"\xff\xff"))
        i=end
    # Rigid transform check independent of rotation, including repeated
    # pad numbers for built-in decoupling capacitors. Reject wrong order.
    for j,p in enumerate(pads):
        for k in range(j):
            require(abs(math.dist(p["xy"],pads[k]["xy"])-
                        math.dist(definition[j][1],definition[k][1])) <= 5,
                    f"Layout: footprint/placed pad geometry mismatch for {ref}")
    return pads


def layout_routes(data):
    """Recover the via block followed by layer-ordered track polylines.
    The net name follows (not precedes) the point array of each track.
    For the observed version, vias have an explicit all-layer mask;
    the byte at offset 10 can be 0 or 2 (both have the same geometry).
    Fail closed if there is no recognisable via/route table.
    """
    require(data.startswith(b"PCB LAYOUT FILE\x1a"),"Unsupported layout signature")
    vias=[]
    for m in re.finditer(rb"\xff\xff\x00{5}\x80..[\x00\x02]",data,re.S):
        i=m.start()
        if data[i+30:i+38]!=b"\xff"*4+b"\x01\0\0\0":
            continue
        l=layout_u16(data,i+38)
        n=data[i+40:i+40+l]
        if 0<l<1024 and len(n)==l and re.fullmatch(rb"[ -~]+",n):
            vias.append((n.decode("ascii"),layout_xy(data,i+11),i,i+40+l))
    require(vias,"No supported routed via/track table (unrouted or unsupported layout); no timing estimate")
    prefix=data[vias[0][2]-4:vias[0][2]]
    require(all(a[3]+4==b[2] and data[a[3]:b[2]]==prefix for a,b in zip(vias,vias[1:])),
            "Layout: non-contiguous/unsupported via table")
    i=vias[-1][3]
    # trailing zeros are format layer terminators. Limit nonterminal
    # skipped words; all other bytes must decode as track records.
    records=[]
    last_nonzero=len(data.rstrip(b"\0"))
    skipped=0
    while i<last_nonzero:
        n=layout_u32(data,i)
        if n==0:
            i+=4
            skipped+=1
            require(skipped<=32,"Layout: unsupported inter-layer delimiter")
            continue
        skipped=0
        h=data[i:i+27]
        require(len(h)==27,"Layout: truncated track header")
        layer=h[4]
        end=i+27+8*(n+1)
        require(0<n<100000 and layer in LAYOUT_LAYERS and
                h[19:] in (bytes.fromhex("0001000000010000"),bytes.fromhex("0001000000000000")) and
                data[end:end+5]==b"\xff"*4+b"\0",
                f"Layout: unknown track record at 0x{i:x}; no timing estimate")
        l=layout_u16(data,end+5)
        name=data[end+7:end+7+l]
        require(0<l<1024 and len(name)==l and re.fullmatch(rb"[ -~]+",name),
                "Layout: invalid track net name")
        # Both track flag variants occur on geometrically identical
        # records. MegaCart V6 also uses the cleared word on signal
        # tracks; the subsequent pad/net reconciliation verifies them.
        pts=list(struct.iter_unpack("<ii",data[i+27:end]))
        records.append((name.decode("ascii"),layer,pts))
        i=end+7+l
    require(records and all(LAYOUT_LAYERS.index(a[1])<=LAYOUT_LAYERS.index(b[1])
                           for a,b in zip(records,records[1:])),
            "Layout: no tracks or unexpected layer order")
    return [(n,p) for n,p,_,_ in vias],records


def route_add(graph,a,b,length=0.0,vertical=0,contacts=0):
    if a==b:
        return
    w=(length,vertical,contacts)
    graph[a].append((b,w))
    graph[b].append((a,w))


def route_on_segment(p,a,b):
    # Exact integer coordinates: no tolerance-based accidental shorts.
    x,y=p; ax,ay=a; bx,by=b
    return ((x-ax)*(by-ay)==(y-ay)*(bx-ax) and
            min(ax,bx)<=x<=max(ax,bx) and min(ay,by)<=y<=max(ay,by))


def route_graph(net,tracks,vias,pads):
    """A layer-aware graph for one net. Split traces at all exact vertices,
    pads and via centres lying on the segment; do not join crossings on
    different layers absent an explicit plated hole. No plane/pour model.
    """
    graph=defaultdict(list)
    layers=defaultdict(set)
    points=defaultdict(set)
    for layer,pts in tracks:
        for p in pts:
            points[layer].add(p)
            layers[p].add(layer)
    through=set(vias) | {p["xy"] for p in pads if p["through"]}
    # Include candidate junctions on every routed layer for a plated hole,
    # and on top only for surface-mount component pads.
    common=through
    for layer in LAYOUT_LAYERS:
        points[layer].update(common)
    points[0].update(p["xy"] for p in pads if not p["through"])
    def vertex(layer,p):
        return (net,layer,*p)
    edges=set()
    for layer,pts in tracks:
        for a,b in zip(pts,pts[1:]):
            if a==b:
                continue
            split=sorted((p for p in points[layer] if route_on_segment(p,a,b)),
                         key=lambda p:(p[0]-a[0])**2+(p[1]-a[1])**2)
            for p,q in zip(split,split[1:]):
                x,y=vertex(layer,p),vertex(layer,q)
                e=tuple(sorted((x,y)))
                if e not in edges:
                    route_add(graph,x,y,math.dist(p,q)/LAYOUT_UNITS_PER_MM)
                    edges.add(e)
                layers[p].add(layer); layers[q].add(layer)
    for p in through:
        # Direct barrel connections between incident layers. Model a
        # transition as one optional configured delay; not a measured z.
        ls=sorted(layers.get(p,set()) | ({0} if any(x["xy"]==p and x["through"] for x in pads) else set()))
        for j,l in enumerate(ls):
            for k in ls[:j]:
                route_add(graph,vertex(l,p),vertex(k,p),vertical=1)
    endpoints=defaultdict(list)
    for p in pads:
        v=vertex(0,p["xy"])
        graph[v]  # isolated pad remains an explicit unreachable endpoint
        endpoints[(p["ref"],p["pin"])].append(v)
    # Detect simple open-ended centreline branches. Do not call loaded
    # receiver branches "open stubs"; their terminations are not modelled.
    terminal={v for vv in endpoints.values() for v in vv}
    stubs=[]
    for v,adj in graph.items():
        if len(adj)!=1 or v in terminal or v[2:] in through:
            continue
        start=v; previous=None; current=v; length=0.
        while True:
            choices=[(w,cost) for w,cost in graph[current] if w!=previous]
            if len(choices)!=1:break
            nxt,(ll,vertical,contacts)=choices[0]
            if vertical or contacts:break
            length+=ll
            previous,current=current,nxt
            if current in terminal or current[2:] in through or len(graph[current])!=2:break
        if length>=0.5:
            stubs.append(dict(layer=start[1],end_xy_mm=[x/LAYOUT_UNITS_PER_MM for x in start[2:]],
                              length_mm=round(length,4)))
    total=sum(math.dist(a[2:],b[2:])/LAYOUT_UNITS_PER_MM for a,b in edges)
    return graph,endpoints,total,stubs


def route_distances(graph,source,velocity,via_delay):
    """Shortest nominal-delay path; track distance, layer transitions and
    switch contacts carried alongside the delay for reproducible reporting."""
    best={source:(0.0,0.0,0,0)}
    queue=[(best[source],source)]
    while queue:
        cost,u=heapq.heappop(queue)
        if cost!=best[u]:
            continue
        for v,(length,vertical,contact) in graph[u]:
            dist=cost[1]+length
            vias=cost[2]+vertical
            contacts=cost[3]+contact
            nxt=(dist/velocity+vias*via_delay,dist,vias,contacts)
            if v not in best or nxt<best[v]:
                best[v]=nxt
                heapq.heappush(queue,(nxt,v))
    return best


def routed_net_labels(internal_net, layout_nets):
    """Display verified PCB names, never the independently generated DSN ID."""
    names=sorted(set(layout_nets))
    require(bool(names),"No verified layout net names")
    return dict(net=" + ".join(names),internal_net=internal_net,layout_nets=names)


def routed_timing(sdf, switches=None, bom=None, velocity=150., slow=140., fast=172.,
                  via_delay=0., clock_mhz=12., review_skew=1., warning_skew=2.,
                  edge_ns=None, headers=None, pin_type_overrides=None):
    sdf,applied_pin_types=apply_pin_type_overrides(sdf,pin_type_overrides)
    require(sdf.source_format=="pdsprj","Routed timing needs a placed/routed .pdsprj, not SDF")
    require(all(math.isfinite(x) for x in (velocity,slow,fast,via_delay,clock_mhz,review_skew,warning_skew))
            and 0<slow<=velocity<=fast and via_delay>=0 and clock_mhz>0
            and 0<review_skew<=warning_skew and
            (edge_ns is None or math.isfinite(edge_ns) and edge_ns>0),
            "Invalid routed timing settings")
    with zipfile.ZipFile(sdf.path) as z:
        require("ROOT.LYT" in z.namelist(),"Project has no layout")
        data=z.read("ROOT.LYT")
        _,entities,packages=parse_native_cdb(z.read("ROOT.CDB"))
    placed=set(sdf.native_info["placed_packages"])
    require(bool(placed),"Project has no placed components")
    vias,records=layout_routes(data)
    defs={}; pads=[]
    for ref in sorted(placed):
        p=packages[ref]; f=p["footprint"]
        if f not in defs:
            defs[f]=layout_footprint(data,f)
        pads.extend(layout_package_pads(data,ref,p,defs[f]))
    padmap=defaultdict(list); bynet=defaultdict(list)
    for p in pads:
        padmap[p["ref"],p["pin"]].append(p)
        if p["net"] not in ("","{NC}"):
            bynet[p["net"]].append(p)
    # Reconcile every placed logical pin to the layout net using CDB pad
    # identities rather than relying on autogenerated net numbers.
    refs=sdf.native_info["ref_packages"]
    def pad_ids(pin):
        if pin.ref not in entities or pin.ref not in refs:
            return ()
        pad=dict(entities[pin.ref]["pins"]).get(pin.pin)
        return tuple((refs[pin.ref],name) for name in native_pad_names(pad))
    logical_to_layout={}; layout_to_logical={}; omissions=[]
    for n,pins in sdf.nets.items():
        ids={k for p in pins if p.ref in refs and refs[p.ref] in placed and p.pin for k in pad_ids(p)}
        sources=set()
        for key in ids:
            if key not in padmap:
                omissions.append(".".join(key)); continue
            sources.update(p["net"] for p in padmap[key] if p["net"] not in ("","{NC}"))
        require(len(sources)<=1,f"Layout/schematic net mismatch: {n} -> {sorted(sources)}")
        if sources:
            val=next(iter(sources))
            require(val not in layout_to_logical or layout_to_logical[val]==n,
                    f"Layout merges independent schematic nets: {val}")
            layout_to_logical[val]=n
            logical_to_layout[n]=val
            missing=[key for key in ids if key not in padmap or
                     not any(p["net"]==val for p in padmap[key])]
            require(not missing,f"Layout: {n} has unmatched placed pad(s): {missing[:8]}")
        elif len(ids)>1:
            require(False,f"Layout: connected schematic net {n} has no matched routed pad net")
    # Use real switch settings and preserve logical pin names/functions.
    assign_parts(sdf,bom or {})
    effective,aliases,settings,notes=effective_nets(sdf,switches or {})
    raw_net={p.identity:n for n,ps in sdf.nets.items() for p in ps if p.ref in refs and p.pin}
    trackmap=defaultdict(list); viamap=defaultdict(list)
    for n,l,pts in records:trackmap[n].append((l,pts))
    for n,pos in vias:viamap[n].append(pos)
    headers=set(headers or ())|{"EXPANSIONBUSH1","EXPANSIONBUSP1","VIDEOP1"}
    rows=[]; all_paths=[]; controls=[]; skipped_power=0; no_source=0
    for name,pins in sorted(effective.items()):
        if any(a.upper() in POWER_NAMES for a in aliases[name]):
            skipped_power+=1; continue
        expected={raw_net[p.identity] for p in pins if p.identity in raw_net}
        ns={logical_to_layout[n] for n in expected if n in logical_to_layout}
        if not ns:continue
        # The native schematic reader generates its own anonymous net
        # numbers. They must NEVER be presented as Proteus net names.
        # Use the pad-verified ROOT.LYT names, keeping the internal
        # group identifier separately for diagnostic correlation.
        net_labels=routed_net_labels(name,ns)
        # Ignore single physically unconnected NC pads (no matched layout net).
        graph=defaultdict(list); ends=defaultdict(list); total=0.; stubs=[]
        for n in sorted(ns):
            if n.endswith("=POWER"):continue
            g,e,length,open_stubs=route_graph(n,trackmap[n],viamap[n],bynet[n])
            stubs.extend(open_stubs)
            graph.update(g)
            for k,v in e.items():ends[k].extend(v)
            total+=length
        # A closed contact is a separate connection across two copper nets.
        # Its internal length/delay is unknown; only the PCB length is counted.
        for ref,positions in settings.items():
            for i in positions:
                for a in pad_ids(Pin(ref,"PS",f"COM{i}")):
                    for b in pad_ids(Pin(ref,"PS",f"NO{i}")):
                        if a in ends and b in ends:
                            for x in ends[a]:
                                for y in ends[b]:
                                    route_add(graph,x,y,contacts=1)
        # Deduplicate physical pins and never invent sources for passive nets.
        actual={}
        for p in pins:
            if p.ref not in refs or refs[p.ref] not in placed or not p.pin:
                continue
            for k in pad_ids(p):
                actual[k]=p
        logical_roles={k:role(sdf.parts[p.ref],p.pin) for k,p in actual.items() if p.kind=="IP"}
        critical=bool(any(ROUTE_CONTROL.search(a) for a in aliases[name]) or
                      any(v!="input" for v in logical_roles.values()))
        sources=[k for k,p in actual.items() if p.kind in ("OP","TS","IO")]
        external=[k for k,p in actual.items() if k[0] in headers and p.kind in ("PS","IO")]
        if not sources:sources=external
        if not sources:no_source+=1
        receivers=[k for k,p in actual.items() if p.kind in ("IP","IO","TS") or k[0] in headers]
        # Include switch/passive endpoints in topology coverage, not skew.
        connected=set()
        if graph:
            start=next((v[0] for k,v in ends.items() if k in actual and len(v)==1),None)
            if start is not None:
                reach=route_distances(graph,start,velocity,via_delay)
                connected={k for k in actual if len(ends.get(k,[]))==1 and ends[k][0] in reach}
        topology_missing=sorted(".".join(k) for k in actual if k not in connected)
        row=dict(**net_labels,aliases=aliases[name],critical=critical,
                 logical_receivers=len(receivers),placed_pins=len(actual),
                 total_copper_mm=round(total,4),vias=sum(len(viamap[n]) for n in ns),
                 open_stub_candidates=sorted(stubs,key=lambda p:-p["length_mm"]),
                 topology_unreachable=topology_missing,drivers=[])
        for k in sorted(sources):
            sp=actual[k]; driver=".".join(k)
            source_kind="external-header" if k in external and sp.kind=="PS" else sp.kind
            entry=dict(source=driver,logical_source=sp.label,source_kind=source_kind,
                       conditional=source_kind!="OP" or len(sources)>1,
                       paths=[],unreachable=[])
            dist=route_distances(graph,ends[k][0],velocity,via_delay) if len(ends.get(k,[]))==1 else {}
            for dest in sorted(set(receivers)-{k}):
                dp=actual[dest]; target=".".join(dest)
                vv=ends.get(dest,[])
                if len(vv)!=1 or vv[0] not in dist:
                    entry["unreachable"].append(target);continue
                t,length,v,c=dist[vv[0]]
                path=dict(source=driver,receiver=target,logical_source=sp.label,logical_receiver=dp.label,
                          **net_labels,source_layout_net=ends[k][0][0],receiver_layout_net=vv[0][0],
                          length_mm=round(length,4),delay_ns=round(t,6),
                          fast_ns=round(length/fast+v*via_delay,6),slow_ns=round(length/slow+v*via_delay,6),
                          layer_transitions=v,switch_contacts=c,receiver_role=logical_roles.get(dest,"bus/connector"),
                          source_part=sp.ref,receiver_part=dp.ref)
                entry["paths"].append(path)
                all_paths.append(path)
            paths=entry["paths"]
            # Only compare paths launched at the SAME source. Use the
            # slow velocity for review threshold; no common-clock proof.
            if paths:
                furthest=max(paths,key=lambda p:p["delay_ns"]); nearest=min(paths,key=lambda p:p["delay_ns"])
                skew=furthest["delay_ns"]-nearest["delay_ns"]
                slow_skew=max(p["slow_ns"] for p in paths)-min(p["slow_ns"] for p in paths)
                severity=("warning" if slow_skew>=warning_skew else "review" if slow_skew>=review_skew
                          else "info" if slow_skew>=.5 else "normal")
                if entry["unreachable"] or topology_missing:
                    severity="incomplete"
                entry.update(nearest=nearest["receiver"],furthest=furthest["receiver"],
                             min_delay_ns=nearest["delay_ns"],max_delay_ns=furthest["delay_ns"],
                             skew_ns=round(skew,6),slow_skew_ns=round(slow_skew,6),
                             level=severity if len(paths)>1 or severity=="incomplete" else "single-receiver",
                             edge_screen=bool(edge_ns and furthest["slow_ns"]>=edge_ns/2))
            else:
                entry.update(level="incomplete" if entry["unreachable"] else "no-receivers")
            row["drivers"].append(entry)
            if critical:controls.append((row,entry))
        rows.append(row)
    # Route-only spread across separate counter outputs into a decoder, or
    # across multi-bit candidates sharing driver and receiver packages.
    groups=defaultdict(list)
    for p in all_paths:
        a,b=p["source_part"],p["receiver_part"]
        if a!=b and p["receiver_role"]=="input" and a in sdf.parts and b in sdf.parts:
            groups[a,b].append(p)
    comparisons=[]
    for (a,b),ps in sorted(groups.items()):
        if len({p["net"] for p in ps})<2 or len({p["source"] for p in ps})<2:continue
        spread=max(p["slow_ns"] for p in ps)-min(p["slow_ns"] for p in ps)
        typ="counter-decoder" if sdf.parts[a].number in COUNTERS and sdf.parts[b].number in DECODERS else "parallel-path-candidate"
        comparisons.append(dict(source=a,receiver=b,kind=typ,paths=len(ps),
                                slow_skew_ns=round(spread,6),members=ps))
    comparisons.sort(key=lambda p:(p["kind"]!="counter-decoder",-p["slow_skew_ns"],p["source"],p["receiver"]))
    levels=defaultdict(int)
    for row in rows:
        for e in row["drivers"]: levels[e["level"]]+=1
    return dict(version=VERSION,project=sdf.path,
                assumptions=dict(velocity_mm_ns=velocity,slow_mm_ns=slow,fast_mm_ns=fast,
                                 via_transition_ns=via_delay,clock_mhz=clock_mhz,period_ns=1000/clock_mhz,
                                 review_skew_ns=review_skew,warning_skew_ns=warning_skew,edge_ns=edge_ns),
                coverage=dict(placed_packages=len(placed),intended_unplaced=len(sdf.native_info["intended_unplaced"]),
                              pad_records=len(pads),unique_pad_ids=len(padmap),layout_vias=len(vias),
                              track_records=len(records),layers=sorted({l for _,l,_ in records}),
                              matched_layout_nets=len(layout_to_logical),unmapped_pads=sorted(set(omissions)),
                              unmatched_signal_track_nets=sorted(set(trackmap)-set(layout_to_logical)-{"GND=POWER","VCC/VDD=POWER"}),
                              analysed_nets=len(rows),power_groups_skipped=skipped_power,no_source=no_source,
                              incomplete_topology=sum(bool(r["topology_unreachable"]) for r in rows),
                              driver_receiver_paths=len(all_paths),levels=dict(levels)),
                switch_settings=settings,notes=pin_type_notes(applied_pin_types)+notes+[
                   "NET is the pad-verified Proteus PCB net name, not the native parser's internally generated group ID. A + separates copper nets joined by configured switches. JSON internal_net and aliases retain internal schematic identifiers.",
                   "Copper centreline shortest paths only. Delays ignore device/gate propagation, setup/hold, capacitive load, reflection/return paths, and off-board wiring.",
                   "Layer IDs 0 (top), 15 (bottom) and observed inner layers; full-layer plated vias. Per layer transition delay is user-configured (default zero). Via stubs, planes/pours and unmodelled layers are not analysed. Layouts with no recognised via table are unsupported.",
                   "Closed DIP contacts join layout nets with zero estimated internal delay. External/header and three-state/bidirectional sources are candidates, not guaranteed active drivers.",
                   "Only connected placed pad centres on exact trace segments are joined. Missing paths mean incomplete data or routing, not a pass. Skew thresholds are screening values, not timing closure.",
                   "Parallel path comparisons assume simultaneous launches only for geometric comparison; not a bus timing or glitch-width prediction."],
                nets=rows,parallel_paths=comparisons,
                **({"pin_type_overrides":applied_pin_types} if applied_pin_types else {}))


TIMING_SORT_FIELDS = {"min": "min_delay_ns", "max": "max_delay_ns",
                      "skew": "skew_ns", "slow-skew": "slow_skew_ns"}


def timing_metric_key(value, ascending):
    """Missing timing values sort last in either direction."""
    return (value is None, 0 if value is None else value if ascending else -value)


def timing_driver_rows(rows, sort_by=None, ascending=False):
    """Flatten for a genuinely sorted text table, not one row per net."""
    entries=[(row,e) for row in rows for e in (row["drivers"] or [None])]
    if sort_by:
        field=TIMING_SORT_FIELDS[sort_by]
        entries.sort(key=lambda pair:(*timing_metric_key((pair[1] or {}).get(field),ascending),
                                      pair[0]["net"],(pair[1] or {}).get("source","")))
    return entries


def sort_timing_json(r, sort_by, ascending=False):
    """Retain the existing grouped JSON schema; sort groups by their
    first (best-ranked) driver, and the drivers within each group."""
    if not sort_by:return r
    field=TIMING_SORT_FIELDS[sort_by]
    for row in r["nets"]:
        row["drivers"].sort(key=lambda e:(*timing_metric_key(e.get(field),ascending),e["source"]))
    r["nets"].sort(key=lambda row:(*timing_metric_key(
        row["drivers"][0].get(field) if row["drivers"] else None,ascending),row["net"]))
    r["sort"]=dict(by=sort_by,field=field,ascending=ascending,
                   grouping="net ordered by first ranked driver; drivers sorted within net; missing values last")
    return r


def print_routed_timing(r,all_paths=False,sort_by=None,ascending=False):
    a,c=r["assumptions"],r["coverage"]
    print(f"\nROUTED TIMING (estimated copper flight time): {r['project']}")
    print(f"  {a['clock_mhz']:g} MHz, period {a['period_ns']:.3f} ns; velocity {a['velocity_mm_ns']:g} mm/ns "
          f"({a['slow_mm_ns']:g}..{a['fast_mm_ns']:g}); layer transition {a['via_transition_ns']:g} ns")
    print(f"  {c['placed_packages']} packages, {c['pad_records']} pads, {c['track_records']} track records, "
          f"{c['layout_vias']} vias, layers {c['layers']}")
    print(f"  {c['analysed_nets']} signal groups, {c['driver_receiver_paths']} driver/receiver paths; "
          f"{c['incomplete_topology']} incomplete groups, {c['no_source']} without identified source")
    print(f"  Unplaced intended packages: {c['intended_unplaced']}; unmapped placed pins: {len(c['unmapped_pads'])}; "
          f"unmatched signal track nets: {len(c['unmatched_signal_track_nets'])}")
    print("  Source levels:",", ".join(f"{k}={v}" for k,v in sorted(c["levels"].items())))
    print("\n  Critical nets and skew/edge reviews (ns; nearest/farthest from same source):")
    print("  PCB NET uses Proteus layout names; + denotes switch-connected copper nets.")
    if sort_by:
        print(f"  Sort: {sort_by} ({'ascending' if ascending else 'descending'}); missing timing last.")
    print("  PCB NET                 SOURCE          PATHS    MIN     MAX    SKEW   LEVEL")
    # Repeat topology warnings once per net even when different drivers
    # are spread through a globally sorted table.
    entries=timing_driver_rows(r["nets"],sort_by,ascending)
    remaining={id(row):max(1,len(row["drivers"])) for row in r["nets"]}
    for row,e in entries:
        if e is not None:
            show=all_paths or row["critical"] or e["level"] in ("warning","review","incomplete") or e.get("edge_screen")
            if show:
                if "skew_ns" in e:
                    print(f"  {row['net']:23s} {e['source']:15s} {len(e['paths']):5d} "
                          f"{e['min_delay_ns']:7.3f} {e['max_delay_ns']:7.3f} {e['skew_ns']:7.3f}  "
                          f"{e['level']}{' conditional' if e['conditional'] else ''}{' edge-review' if e.get('edge_screen') else ''}")
                    print(f"    nearest {e['nearest']}; farthest {e['furthest']}; slow-velocity skew {e['slow_skew_ns']:.3f} ns")
                else:
                    print(f"  {row['net']:23s} {e['source']:15s} {0:5d}     n/a     n/a     n/a  {e['level']}")
                if e["unreachable"]:print("    Unreachable receivers:",", ".join(e["unreachable"]))
                if all_paths:
                    for p in e["paths"]:
                        print(f"    {p['receiver']:15s} {p['length_mm']:9.3f} mm {p['delay_ns']:7.3f} ns "
                              f"[{p['fast_ns']:.3f}..{p['slow_ns']:.3f}]  {p['layer_transitions']} layer transitions")
        remaining[id(row)]-=1
        if remaining[id(row)]==0:
            if row["topology_unreachable"]:
                print(f"    {row['net']}: incomplete placed topology: {', '.join(row['topology_unreachable'])}")
            if not row["drivers"]:
                print(f"  {row['net']:23s} no identified source")
    print("\n  Open-ended centreline branch candidates (>=0.5 mm; excludes loaded branches):")
    branch_count=0
    for row in r["nets"]:
        for p in row["open_stub_candidates"]:
            branch_count+=1
            if all_paths or row["critical"] or p["length_mm"]>=15:
                print(f"    {row['net']}: {p['length_mm']:.3f} mm open branch on layer {p['layer']} at {p['end_xy_mm']} mm")
    print(f"    {branch_count} candidates total")
    print("\n  Counter-to-decoder and parallel path geometry (slow-velocity spread):")
    for g in r["parallel_paths"]:
        if all_paths or g["kind"]=="counter-decoder" or g["slow_skew_ns"]>=a["review_skew_ns"]:
            print(f"    {g['source']} -> {g['receiver']}: {g['kind']}, {g['paths']} paths, {g['slow_skew_ns']:.3f} ns")
    print("\n  Limitations:")
    for n in r["notes"]:print("   -",n)



def compare_routed_timing(old,new):
    def paths(r):
        return {(p["source"],p["receiver"]):p for n in r["nets"] for d in n["drivers"] for p in d["paths"]}
    a,b=paths(old),paths(new)
    changed=[]
    for k in sorted(a.keys() & b.keys()):
        x,y=a[k],b[k]
        diff=y["length_mm"]-x["length_mm"]
        delay=y["delay_ns"]-x["delay_ns"]
        if abs(diff)>=0.001 or x["layer_transitions"]!=y["layer_transitions"] or x["switch_contacts"]!=y["switch_contacts"]:
            changed.append(dict(source=k[0],receiver=k[1],old_net=x["net"],new_net=y["net"],
                                old_mm=x["length_mm"],new_mm=y["length_mm"],delta_mm=round(diff,4),
                                delta_ns=round(delay,6),old_layer_transitions=x["layer_transitions"],
                                new_layer_transitions=y["layer_transitions"],
                                old_switch_contacts=x["switch_contacts"],new_switch_contacts=y["switch_contacts"]))
    changed.sort(key=lambda x:(-abs(x["delta_ns"]),-abs(x["delta_mm"]),x["source"],x["receiver"]))
    return dict(old=old["project"],new=new["project"],matched_paths=len(a.keys() & b.keys()),
                changed_paths=changed,old_only_paths=[a[k] for k in sorted(a.keys()-b.keys())],
                new_only_paths=[b[k] for k in sorted(b.keys()-a.keys())])


def print_routed_comparison(r,all_paths=False):
    print(f"\nROUTED PATH REVISION COMPARISON: {r['old']} -> {r['new']}")
    print(f"  {r['matched_paths']} matched physical driver/receiver pairs; "
          f"{len(r['changed_paths'])} changed; {len(r['old_only_paths'])} old-only; "
          f"{len(r['new_only_paths'])} new-only")
    for x in r["changed_paths"] if all_paths else r["changed_paths"][:20]:
        print(f"  {x['source']} -> {x['receiver']}: {x['old_mm']:.3f} -> {x['new_mm']:.3f} mm "
              f"({x['delta_mm']:+.3f} mm, {x['delta_ns']:+.3f} ns), layer transitions "
              f"{x['old_layer_transitions']} -> {x['new_layer_transitions']}")
    if not all_paths and len(r["changed_paths"])>20:
        print("  Use --all-paths or --json for the complete comparison.")
    print("  Matches physical pin identities only; changed logic or reference designators need a connectivity comparison.")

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
    p.add_argument("--pin-type",action="append",default=[],metavar="REF.LOGICAL_PIN=TYPE",
                   help="Override exact pin electrical type (IP, OP, IO, TS, PS, PP); repeatable, analysis only")
    p.add_argument("--input-load",action="append",default=[],metavar="PART.PIN=LOW,HIGH",help="Override input load in mA; part can be reference or fitted type")
    p.add_argument("--output-drive",action="append",default=[],metavar="PART.PIN=LOW,HIGH",help="Override output capability in mA")
    p.add_argument("--threshold",type=float,default=.8,help="Margin report threshold, default 0.8")
    p.add_argument("--clock-load-threshold",type=int,default=8)
    p.add_argument("--all-loads",action="store_true",help="Show every per-pin drive budget")
    p.add_argument("--include-virtual",action="store_true",help="Include DEBUG/PACKAGE=NULL models")
    p.add_argument("--no-assume-ls",action="store_true",help="Do not assume generic 74xx model is a fitted LS part")
    p.add_argument("--json",action="store_true")
    p.add_argument("--fail-on",choices=("error","warning","none"),default="error")
    p=sub.add_parser("timing",help="Estimate copper flight time and routed skew from a PDSPRJ layout")
    p.add_argument("project",help="Placed and routed .pdsprj")
    p.add_argument("--board-group")
    p.add_argument("--bom")
    p.add_argument("--switch",action="append",default=[],metavar="REF=1,7")
    p.add_argument("--pin-type",action="append",default=[],metavar="REF.LOGICAL_PIN=TYPE",
                   help="Override exact pin electrical type (IP, OP, IO, TS, PS, PP); repeatable, analysis only")
    p.add_argument("--external-header",action="append",default=[],metavar="REF")
    p.add_argument("--velocity",type=float,default=150.,help="Nominal PCB propagation velocity, mm/ns")
    p.add_argument("--slow-velocity",type=float,default=140.,help="Slow PCB velocity, mm/ns")
    p.add_argument("--fast-velocity",type=float,default=172.,help="Fast PCB velocity, mm/ns")
    p.add_argument("--via-delay-ns",type=float,default=0.,help="Assumed delay per layer transition, ns; default copper-only")
    p.add_argument("--clock-mhz",type=float,default=12.)
    p.add_argument("--compare",metavar="OLD.pdsprj",help="Compare routed paths against an older routed project")
    p.add_argument("--review-skew-ns",type=float,default=1.)
    p.add_argument("--warning-skew-ns",type=float,default=2.)
    p.add_argument("--edge-ns",type=float,help="Optional fastest rise/fall time for one-way delay >= half-edge screen")
    p.add_argument("--all-paths",action="store_true",help="Display all paths rather than critical/review summary")
    p.add_argument("--sort","--sort-by",choices=tuple(TIMING_SORT_FIELDS),
                   help="Sort driver rows by timing metric (largest first); JSON retains grouped nets")
    p.add_argument("--ascending",action="store_true",help="Sort smallest first (requires --sort)")
    p.add_argument("--json",action="store_true",help="Complete machine-readable path report")
    p.add_argument("--fail-on",choices=("warning","review","incomplete","none"),default="none")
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
        if args.command=="timing":
            if args.ascending and not args.sort:
                raise ValueError("--ascending requires --sort")
            sdf=read_input(args.project,args.board_group)
            pin_types=parse_pin_type_overrides(args.pin_type)
            r=routed_timing(sdf,dict(map(parse_switch,args.switch)),read_bom(args.bom) if args.bom else None,
                            args.velocity,args.slow_velocity,args.fast_velocity,args.via_delay_ns,
                            args.clock_mhz,args.review_skew_ns,args.warning_skew_ns,args.edge_ns,args.external_header,
                            pin_type_overrides=pin_types)
            if args.compare:
                old=read_input(args.compare,args.board_group)
                prev=routed_timing(old,dict(map(parse_switch,args.switch)),None,
                                   args.velocity,args.slow_velocity,args.fast_velocity,args.via_delay_ns,
                                   args.clock_mhz,args.review_skew_ns,args.warning_skew_ns,args.edge_ns,args.external_header,
                            pin_type_overrides=pin_types)
                r["revision_comparison"]=compare_routed_timing(prev,r)
            if args.json:print(json.dumps(sort_timing_json(r,args.sort,args.ascending),indent=2))
            else:
                print_routed_timing(r,args.all_paths,args.sort,args.ascending)
                if args.compare:print_routed_comparison(r["revision_comparison"],args.all_paths)
            c=r["coverage"]; levels=c["levels"]
            return int((args.fail_on in ("warning","review") and levels.get("warning",0)>0) or
                       (args.fail_on=="review" and levels.get("review",0)>0) or
                       (args.fail_on=="incomplete" and (c["incomplete_topology"] or c["intended_unplaced"] or
                        c["unmapped_pads"] or c["unmatched_signal_track_nets"] or levels.get("incomplete",0))))
        if args.command=="audit":
            if not 0 < args.threshold <= 1 or args.clock_load_threshold < 1:
                raise ValueError("threshold must be in (0,1], clock threshold must be positive")
            r=audit(read_input(args.sdf,args.board_group),read_bom(args.bom) if args.bom else None,
                    dict(map(parse_switch,args.switch)),args.threshold,
                    dict(map(parse_rating,args.input_load)),dict(map(parse_rating,args.output_drive)),
                    args.include_virtual,not args.no_assume_ls,args.clock_load_threshold,args.external_header,
                    pin_type_overrides=parse_pin_type_overrides(args.pin_type))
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
