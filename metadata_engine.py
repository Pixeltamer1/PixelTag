"""PixelTag metadata engine.

Writes and reads ownership / anti-AI metadata in PNG, JPEG and WebP files.

Files are edited at the container level: the metadata blocks are swapped and
every byte of compressed image data is copied across untouched. Nothing is ever
decoded or re-encoded, so there is no quality loss by construction, and each
output is checked against its source before it is saved.
"""

from __future__ import annotations

import hashlib
import os
import re
import struct
import uuid
import xml.etree.ElementTree as ET
import zlib
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path

import piexif

VERSION = "1.0"
TOOLKIT = f"PixelTag {VERSION}"
SUPPORTED_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp")
OUTPUT_SUFFIX = "_protected"

# The published PLUS / IPTC vocabulary term for "no generative-AI training".
# For a wider ban on all AI/ML training use ".../DMI-PROHIBITED-AIMLTRAINING".
DATA_MINING_VALUE = "http://ns.useplus.org/ldf/vocab/DMI-PROHIBITED-GENAIMLTRAINING"
AI_NOTICE = (
    "Use of this image for AI or machine learning training, text and data mining, "
    "or dataset creation is prohibited. noai, noimageai"
)

DATA_MINING_TERMS = {
    "DMI-UNSPECIFIED": "Unspecified",
    "DMI-ALLOWED": "Allowed",
    "DMI-PROHIBITED-AIMLTRAINING": "Prohibited for AI/ML training",
    "DMI-PROHIBITED-GENAIMLTRAINING": "Prohibited for generative AI/ML training",
    "DMI-PROHIBITED-EXCEPTSEARCHENGINEINDEXING": "Prohibited except for search engine indexing",
    "DMI-PROHIBITED": "Prohibited",
    "DMI-PROHIBITED-SEECONSTRAINT": "Prohibited, see Other Constraints",
    "DMI-PROHIBITED-SEEEMBEDDEDRIGHTSEXPR": "Prohibited, see embedded rights expression",
    "DMI-PROHIBITED-SEELINKEDRIGHTSEXPR": "Prohibited, see linked rights expression",
}


class MetadataError(Exception):
    """The file cannot be tagged or read; the message is safe to show to users."""


@dataclass
class Ownership:
    creator: str = ""
    copyright: str = ""
    website: str = ""
    ai_opt_out: bool = True
    strip_camera: bool = True

    def cleaned(self) -> "Ownership":
        return Ownership(
            _clean(self.creator), _clean(self.copyright), _clean(self.website),
            self.ai_opt_out, self.strip_camera,
        )

    def is_empty(self) -> bool:
        c = self.cleaned()
        return not (c.creator or c.copyright or c.website or c.ai_opt_out)


@dataclass
class ProtectResult:
    source: Path
    output: Path
    warnings: list = field(default_factory=list)


@dataclass
class Report:
    path: Path
    format: str
    creator: str = ""
    copyright: str = ""
    website: str = ""
    ai_signals: list = field(default_factory=list)
    has_gps: bool = False
    has_c2pa: bool = False
    sections: list = field(default_factory=list)  # [(title, [(name, value), ...]), ...]

    def to_text(self) -> str:
        def rows(items):
            width = max(len(name) for name, _ in items)
            pad = "\n" + " " * (width + 4)
            return ["  " + name.ljust(width) + "  " + value.replace("\n", pad)
                    for name, value in items]

        lines = [f"{self.path.name}  ({self.format})", ""]
        lines += ["SUMMARY"] + rows([
            ("Creator", self.creator or "not set"),
            ("Copyright", self.copyright or "not set"),
            ("Website", self.website or "not set"),
            ("AI opt-out", "YES" if self.ai_signals else "no signal found"),
            ("GPS location", "PRESENT" if self.has_gps else "none"),
        ])
        if self.ai_signals:
            lines += ["", "ANTI-AI SIGNALS"] + ["  " + s for s in self.ai_signals]
        if self.has_c2pa:
            lines += ["", "CONTENT CREDENTIALS", "  A C2PA manifest is embedded in this file."]
        for title, items in self.sections:
            if items:
                lines += ["", title.upper()] + rows(items)
        if not any(items for _, items in self.sections):
            lines += ["", "No embedded metadata was found in this file."]
        return "\n".join(lines) + "\n"


def _clean(text: str) -> str:
    """Collapse whitespace and drop characters that XML 1.0 cannot carry."""
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff\ufffe\uffff]", "", text or "")
    return " ".join(text.split())[:2000]


# --------------------------------------------------------------------------
# XMP
# --------------------------------------------------------------------------

NS = {
    "x": "adobe:ns:meta/",
    "rdf": "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
    "dc": "http://purl.org/dc/elements/1.1/",
    "xmp": "http://ns.adobe.com/xap/1.0/",
    "xmpRights": "http://ns.adobe.com/xap/1.0/rights/",
    "xmpMM": "http://ns.adobe.com/xap/1.0/mm/",
    "xmpNote": "http://ns.adobe.com/xmp/note/",
    "plus": "http://ns.useplus.org/ldf/xmp/1.0/",
    "photoshop": "http://ns.adobe.com/photoshop/1.0/",
    "Iptc4xmpCore": "http://iptc.org/std/Iptc4xmpCore/1.0/xmlns/",
    "Iptc4xmpExt": "http://iptc.org/std/Iptc4xmpExt/2008-02-29/",
    "tiff": "http://ns.adobe.com/tiff/1.0/",
    "exif": "http://ns.adobe.com/exif/1.0/",
    "exifEX": "http://cipa.jp/exif/1.0/",
    "aux": "http://ns.adobe.com/exif/1.0/aux/",
    "stEvt": "http://ns.adobe.com/xap/1.0/sType/ResourceEvent#",
    "stRef": "http://ns.adobe.com/xap/1.0/sType/ResourceRef#",
    "lr": "http://ns.adobe.com/lightroom/1.0/",
    "cc": "http://creativecommons.org/ns#",
    "GPano": "http://ns.google.com/photos/1.0/panorama/",
    "pixeltag": "urn:pixeltag:provenance:1.0/",
}
XML_LANG = "{http://www.w3.org/XML/1998/namespace}lang"

# With "Strip GPS/Camera" on, only descriptive and rights namespaces survive.
# An allow-list also catches vendor GPS fields (drones, phones) nobody listed.
_KEEP_ON_STRIP = {NS[p] for p in (
    "rdf", "dc", "xmp", "xmpRights", "xmpMM", "plus", "photoshop",
    "Iptc4xmpCore", "Iptc4xmpExt", "lr", "cc", "GPano")}
_KEEP_TIFF = {"Orientation", "XResolution", "YResolution", "ResolutionUnit"}


def _q(name: str) -> str:
    prefix, local = name.split(":")
    return "{%s}%s" % (NS[prefix], local)


_LOCATION_PROPS = {_q(n) for n in (
    "photoshop:City", "photoshop:State", "photoshop:Country",
    "Iptc4xmpCore:Location", "Iptc4xmpCore:CountryCode",
    "Iptc4xmpExt:LocationCreated", "Iptc4xmpExt:LocationShown")}


def _split(tag: str) -> tuple:
    return tuple(tag[1:].split("}", 1)) if tag.startswith("{") else ("", tag)


def _parse_xmp(packet: bytes) -> ET.Element:
    """Return the rdf:RDF element of an XMP packet, or raise ValueError."""
    packet = packet.strip(b"\x00 \r\n\t")
    if b"<!DOCTYPE" in packet or b"<!ENTITY" in packet:
        raise ValueError("XMP contains a DTD")
    try:
        parser = ET.iterparse(BytesIO(packet), events=("start-ns",))
        for _, (prefix, uri) in parser:
            if prefix and uri not in NS.values():
                try:
                    ET.register_namespace(prefix, uri)
                except ValueError:
                    pass
        root = parser.root
    except (ET.ParseError, LookupError, UnicodeError) as exc:
        raise ValueError(str(exc)) from exc
    finally:
        for prefix, uri in NS.items():
            ET.register_namespace(prefix, uri)
    rdf = root if root.tag == _q("rdf:RDF") else root.find(_q("rdf:RDF"))
    if rdf is None:
        raise ValueError("no rdf:RDF element")
    return rdf


def _is_camera_property(tag: str) -> bool:
    uri, local = _split(tag)
    if uri == NS["tiff"]:
        return local not in _KEEP_TIFF
    return tag in _LOCATION_PROPS or (uri != "" and uri not in _KEEP_ON_STRIP)


def build_xmp(existing: bytes | None, own: Ownership, warnings: list, manifest: str | None = None) -> bytes:
    """Merge the ownership properties into an XMP packet (or start a new one)."""
    rdf = None
    if existing:
        try:
            rdf = _parse_xmp(existing)
        except ValueError:
            warnings.append("Existing XMP was damaged and has been replaced.")
    if rdf is None:
        rdf = ET.Element(_q("rdf:RDF"))

    ours = ET.Element(_q("rdf:Description"))

    def simple(name, value):
        ET.SubElement(ours, _q(name)).text = value

    def array(name, kind, value):
        item = ET.SubElement(ET.SubElement(ET.SubElement(ours, _q(name)), _q("rdf:" + kind)),
                             _q("rdf:li"))
        if kind == "Alt":
            item.set(XML_LANG, "x-default")
        item.text = value

    if own.creator:
        array("dc:creator", "Seq", own.creator)
        array("xmpRights:Owner", "Bag", own.creator)
    if own.copyright:
        array("dc:rights", "Alt", own.copyright)
    if own.creator or own.copyright:
        simple("xmpRights:Marked", "True")
    if own.website:
        contact = ET.SubElement(ours, _q("Iptc4xmpCore:CreatorContactInfo"))
        contact.set(_q("rdf:parseType"), "Resource")
        ET.SubElement(contact, _q("Iptc4xmpCore:CiUrlWork")).text = own.website
        if re.match(r"https?://", own.website, re.I):
            simple("xmpRights:WebStatement", own.website)
    if own.ai_opt_out:
        simple("plus:DataMining", DATA_MINING_VALUE)
        array("xmpRights:UsageTerms", "Alt", AI_NOTICE)
    if manifest:
        simple("pixeltag:Manifest", manifest)

    # An older signature describes older tags, so it never outlives a rewrite.
    replaced = {child.tag for child in ours} | {_q("pixeltag:Manifest")}
    about = ""
    for desc in rdf.findall(_q("rdf:Description")):
        about = about or desc.get(_q("rdf:about"), "")
        for child in list(desc):
            if child.tag in replaced or (own.strip_camera and _is_camera_property(child.tag)):
                desc.remove(child)
        for name in list(desc.attrib):
            if name in replaced or (own.strip_camera and _is_camera_property(name)):
                del desc.attrib[name]
        if len(desc) == 0 and set(desc.attrib) <= {_q("rdf:about")}:
            rdf.remove(desc)
    ours.set(_q("rdf:about"), about)
    rdf.append(ours)

    meta = ET.Element(_q("x:xmpmeta"))
    meta.set(_q("x:xmptk"), TOOLKIT)
    meta.append(rdf)
    body = ET.tostring(meta, encoding="unicode")
    return ('<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?>\n'
            + body + '\n<?xpacket end="w"?>').encode("utf-8")


def _read_xmp(packet: bytes) -> list:
    """Flatten an XMP packet to [(name, value), ...] for display."""
    rdf = _parse_xmp(packet)
    prefixes = {uri: prefix for prefix, uri in NS.items()}
    try:
        for _, (prefix, uri) in ET.iterparse(BytesIO(packet.strip(b"\x00 \r\n\t")), events=("start-ns",)):
            prefixes.setdefault(uri, prefix)
    except ET.ParseError:
        pass

    def name(tag):
        uri, local = _split(tag)
        return f"{prefixes.get(uri, uri)}:{local}" if uri else local

    def fields(el):
        found = [f"{name(k)}={v}" for k, v in el.attrib.items()
                 if _split(k)[0] not in (NS["rdf"], _split(XML_LANG)[0])]
        for child in el:
            found.append(value(child) if child.tag == _q("rdf:Description")
                         else f"{name(child.tag)}={value(child)}")
        return "; ".join(f for f in found if f)

    def value(el):
        if el.get(_q("rdf:resource")):
            return el.get(_q("rdf:resource"))
        for kind in ("Seq", "Bag", "Alt"):
            box = el.find(_q("rdf:" + kind))
            if box is not None:
                return "\n".join(value(li) for li in box)
        return fields(el) or (el.text or "").strip()

    out = []
    for desc in rdf.findall(_q("rdf:Description")):
        out += [(name(k), v) for k, v in desc.attrib.items() if _split(k)[0] != NS["rdf"]]
        out += [(name(child.tag), value(child)) for child in desc]
    return out


# --------------------------------------------------------------------------
# EXIF
# --------------------------------------------------------------------------

_ORIENTATION, _ARTIST, _COPYRIGHT, _XP_AUTHOR = 0x0112, 0x013B, 0x8298, 0x9C9D
_EXIF_HEADER = b"Exif\x00\x00"


_TIFF_FORMATS = {3: "H", 4: "I", 5: "II", 8: "h", 9: "i", 10: "ii"}
_TIFF_SIZES = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8}


def _load_exif(tiff: bytes) -> dict:
    """Read the EXIF directories, skipping any entry that points outside the block.

    piexif.load trusts the sizes a file declares, so one corrupt byte can make it
    allocate gigabytes. Here every size is checked against the real data first.
    """
    e = {b"II*\x00": "<", b"MM\x00*": ">"}.get(tiff[:4])
    if e is None or len(tiff) < 8:
        raise ValueError("not a TIFF block")

    def directory(start) -> dict:
        tags = {}
        if not isinstance(start, int) or start + 2 > len(tiff):
            return tags
        count = min(struct.unpack_from(e + "H", tiff, start)[0], 1000)
        for pos in range(start + 2, start + 2 + count * 12, 12):
            if pos + 12 > len(tiff):
                break
            tag, kind, number = struct.unpack_from(e + "HHI", tiff, pos)
            size = _TIFF_SIZES.get(kind, 0) * number
            offset = pos + 8 if size <= 4 else struct.unpack_from(e + "I", tiff, pos + 8)[0]
            if not size or offset + size > len(tiff):
                continue
            raw = tiff[offset:offset + min(size, 65536)]
            if kind not in _TIFF_FORMATS or size > 65536:
                tags[tag] = raw
                continue
            fmt = _TIFF_FORMATS[kind]
            values = struct.unpack(e + fmt * number, raw)
            if len(fmt) == 2:
                values = tuple(zip(values[::2], values[1::2]))
            tags[tag] = values[0] if number == 1 else values
        return tags

    image = directory(struct.unpack_from(e + "I", tiff, 4)[0])
    photo = directory(image.get(0x8769))
    return {"0th": image, "Exif": photo, "GPS": directory(image.get(0x8825)),
            "Interop": directory(photo.get(0xA005))}


def _patch_exif(tiff: bytes, tags: dict) -> bytes:
    """Set IFD0 tags in an existing EXIF block without moving anything in it.

    A new IFD0 is appended and the header pointed at it. All other offsets stay
    valid, so maker notes and unknown tags survive exactly.
    """
    e = {b"II*\x00": "<", b"MM\x00*": ">"}.get(tiff[:4])
    if e is None:
        raise ValueError("not a TIFF block")
    try:
        start = struct.unpack_from(e + "I", tiff, 4)[0]
        count = struct.unpack_from(e + "H", tiff, start)[0]
        entries = {}
        for i in range(count):
            raw = tiff[start + 2 + i * 12: start + 14 + i * 12]
            entries[struct.unpack(e + "H", raw[:2])[0]] = raw
        next_ifd = tiff[start + 2 + count * 12: start + 6 + count * 12].ljust(4, b"\x00")
    except struct.error as exc:
        raise ValueError("truncated EXIF") from exc

    out = bytearray(tiff)
    for tag, (kind, data) in tags.items():
        if len(data) <= 4:
            value = data.ljust(4, b"\x00")
        else:
            out += b"\x00" * (len(out) % 2)
            value = struct.pack(e + "I", len(out))
            out += data
        entries[tag] = struct.pack(e + "HHI", tag, kind, len(data)) + value
    out += b"\x00" * (len(out) % 2)
    struct.pack_into(e + "I", out, 4, len(out))
    out += struct.pack(e + "H", len(entries))
    for tag in sorted(entries):
        out += entries[tag]
    return bytes(out + next_ifd)


def build_exif(existing: bytes | None, own: Ownership, warnings: list) -> bytes | None:
    """Return a TIFF-structured EXIF block, or None when there is nothing to store."""
    if existing and existing.startswith(_EXIF_HEADER):
        existing = existing[6:]

    tags = {}
    if own.creator:
        tags[_ARTIST] = (2, own.creator.encode("utf-8") + b"\x00")
        tags[_XP_AUTHOR] = (1, own.creator.encode("utf-16-le") + b"\x00\x00")
    if own.copyright:
        tags[_COPYRIGHT] = (2, own.copyright.encode("utf-8") + b"\x00")

    if existing and not own.strip_camera:
        if not tags:
            return existing
        try:
            return _patch_exif(existing, tags)
        except ValueError:
            warnings.append("Existing EXIF was damaged and has been replaced.")
            existing = None

    # Fresh block. Keep only what affects how the image is displayed.
    fresh = {"0th": {}, "Exif": {}, "Interop": {}}
    if existing:
        try:
            old = _load_exif(existing)
        except ValueError:
            old = {}
        for ifd, keep in (("0th", (_ORIENTATION, 0x011A, 0x011B, 0x0128)),
                          ("Exif", (0xA001,)), ("Interop", (1,))):
            for tag in keep:
                if tag in (old.get(ifd) or {}):
                    fresh[ifd][tag] = old[ifd][tag]
    if own.creator:
        fresh["0th"][_ARTIST] = own.creator.encode("utf-8")
        fresh["0th"][_XP_AUTHOR] = own.creator.encode("utf-16-le") + b"\x00\x00"
    if own.copyright:
        fresh["0th"][_COPYRIGHT] = own.copyright.encode("utf-8")
    if not any(fresh.values()):
        return None
    try:
        return piexif.dump(fresh)[6:]
    except Exception:  # an odd-typed legacy value; keep only orientation
        orientation = fresh["0th"].get(_ORIENTATION)
        base = {k: v for k, v in fresh["0th"].items() if k in (_ARTIST, _XP_AUTHOR, _COPYRIGHT)}
        if isinstance(orientation, int):
            base[_ORIENTATION] = orientation
        return piexif.dump({"0th": base})[6:] if base else None


def _read_exif(tiff: bytes) -> tuple:
    """Return (rows, has_gps) for display."""
    if tiff.startswith(_EXIF_HEADER):
        tiff = tiff[6:]
    exif = _load_exif(tiff)
    rows = []
    for ifd, group in (("0th", "Image"), ("Exif", "Exif"), ("GPS", "GPS")):
        for tag, value in (exif.get(ifd) or {}).items():
            name = piexif.TAGS[group].get(tag, {}).get("name", f"0x{tag:04X}")
            if name in ("ExifTag", "GPSTag", "InteroperabilityTag"):
                continue
            rows.append((name, _exif_value(name, value)))
    gps = exif.get("GPS") or {}
    return rows, piexif.GPSIFD.GPSLatitude in gps or piexif.GPSIFD.GPSLongitude in gps


def _exif_value(name: str, value) -> str:
    if name.startswith("XP") and isinstance(value, (tuple, list, bytes)):
        return bytes(value).decode("utf-16-le", "replace").rstrip("\x00")
    if isinstance(value, bytes):
        raw = value.rstrip(b"\x00 ")
        if name == "UserComment" and raw[:8] in (b"ASCII\x00\x00\x00", b"UNICODE\x00"):
            raw = raw[8:]
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = raw.decode("cp1252", "replace")
        if len(value) <= 2000 and text.isprintable():
            return text
        return f"({len(value)} bytes of binary data)"
    if isinstance(value, tuple) and len(value) == 2 and all(isinstance(v, int) for v in value):
        return f"{value[0]}/{value[1]}" if value[1] != 1 else str(value[0])
    if isinstance(value, tuple) and value and all(isinstance(v, tuple) for v in value):
        return ", ".join(f"{a / b:.6g}" if b else "0" for a, b in value)
    return str(value)[:500]


# --------------------------------------------------------------------------
# IPTC-IIM (stored inside JPEG "Photoshop" APP13 blocks)
# --------------------------------------------------------------------------

_PS_HEADER = b"Photoshop 3.0\x00"
_UTF8_MARK = b"\x1b%G"
_IPTC_NAMES = {5: "Title", 15: "Category", 25: "Keywords", 40: "Special Instructions",
               55: "Date Created", 80: "By-line (Creator)", 85: "By-line Title", 90: "City",
               92: "Sub-location", 95: "State", 101: "Country", 105: "Headline",
               110: "Credit", 115: "Source", 116: "Copyright Notice", 118: "Contact",
               120: "Caption", 122: "Caption Writer"}
_IPTC_LOCATION = {26, 27, 90, 92, 95, 100, 101}


def _parse_8bim(data: bytes) -> list:
    out, pos = [], 0
    while data[pos:pos + 4] in (b"8BIM", b"MeSa", b"AgHg", b"PHUT", b"DCSR") and pos + 12 <= len(data):
        sig, rid, name_len = data[pos:pos + 4], *struct.unpack_from(">HB", data, pos + 4)
        name_end = pos + 6 + ((name_len + 2) & ~1)
        if name_end + 4 > len(data):
            break
        size = struct.unpack_from(">I", data, name_end)[0]
        body = data[name_end + 4: name_end + 4 + size]
        if len(body) != size:
            break
        out.append((sig, rid, data[pos + 6:name_end], body))
        pos = name_end + 4 + size + (size & 1)
    return out


def _parse_iim(data: bytes) -> list:
    out, pos = [], 0
    while pos + 5 <= len(data) and data[pos] == 0x1C:
        record, dataset, size = struct.unpack_from(">BBH", data, pos + 1)
        pos += 5
        if size & 0x8000:
            extra = size & 0x7FFF
            size = int.from_bytes(data[pos:pos + extra], "big")
            pos += extra
        if pos + size > len(data):
            break
        out.append((record, dataset, data[pos:pos + size]))
        pos += size
    return out


def _iim_decoder(datasets: list):
    utf8 = any(r == 1 and d == 90 and v == _UTF8_MARK for r, d, v in datasets)

    def decode(raw: bytes) -> str:
        if not utf8:
            try:
                return raw.decode("ascii")
            except UnicodeDecodeError:
                return raw.decode("cp1252", "replace")
        return raw.decode("utf-8", "replace")
    return decode


def build_photoshop(existing: bytes, own: Ownership) -> bytes:
    """Merge IPTC fields and the Photoshop copyright flag into an APP13 payload."""
    resources = _parse_8bim(existing)
    old_iim = _parse_iim(b"".join(body for _, rid, _, body in resources if rid == 0x0404))
    decode = _iim_decoder(old_iim)

    new = {}
    if own.creator:
        new[80] = own.creator
    if own.copyright:
        new[116] = own.copyright
    if own.ai_opt_out:
        current = [decode(v) for r, d, v in old_iim if (r, d) == (2, 40)]
        if not current or "noai" in current[0]:
            new[40] = AI_NOTICE

    datasets = [(1, 90, _UTF8_MARK), (2, 0, b"\x00\x04")]
    for record, dataset, raw in old_iim:
        if (record, dataset) in ((1, 90), (2, 0)) or (record == 2 and dataset in new):
            continue
        if own.strip_camera and record == 2 and dataset in _IPTC_LOCATION:
            continue
        if record == 2 and dataset < 200:
            raw = decode(raw).encode("utf-8")
        datasets.append((record, dataset, raw))
    datasets += [(2, d, text.encode("utf-8")) for d, text in new.items()]
    datasets.sort(key=lambda item: item[0])  # stable: keeps order inside a record

    iim = b""
    for record, dataset, raw in datasets:
        size = (struct.pack(">H", len(raw)) if len(raw) < 0x8000
                else b"\x80\x04" + struct.pack(">I", len(raw)))
        iim += bytes((0x1C, record, dataset)) + size + raw

    fresh = {0x0404: iim, 0x0425: hashlib.md5(iim).digest()}
    if own.creator or own.copyright:
        fresh[0x040A] = b"\x01"
    if own.website:
        fresh[0x040B] = own.website.encode("utf-8")
    drop = set(fresh)
    if own.strip_camera:
        drop |= {0x0409, 0x040C, 0x0422, 0x0423, 0x0424}  # thumbnails, embedded EXIF/XMP copies
    kept = [r for r in resources if r[1] not in drop]
    out = b""
    for sig, rid, name, body in kept + [(b"8BIM", rid, b"\x00\x00", b) for rid, b in fresh.items()]:
        out += sig + struct.pack(">H", rid) + name + struct.pack(">I", len(body)) + body
        out += b"\x00" * (len(body) & 1)
    return out


# --------------------------------------------------------------------------
# JPEG
# --------------------------------------------------------------------------

_XMP_HEADER = b"http://ns.adobe.com/xap/1.0/\x00"
_XMP_EXT_HEADER = b"http://ns.adobe.com/xmp/extension/\x00"
_ICC_HEADER = b"ICC_PROFILE\x00"
_MAX_SEGMENT = 65533
_SCAN_MARKER = re.compile(rb"\xff[^\x00\xd0-\xd7\xff]")


def _parse_jpeg(data: bytes) -> tuple:
    """Return ([(marker, payload), ...], scan_start, image_end)."""
    segments, pos = [], 2
    while True:
        if pos + 4 > len(data) or data[pos] != 0xFF:
            raise MetadataError("This JPEG file is damaged.")
        while data[pos + 1] == 0xFF:  # legal fill bytes
            pos += 1
            if pos + 4 > len(data):
                raise MetadataError("This JPEG file is damaged.")
        marker = data[pos + 1]
        if marker == 0xDA:
            break
        size = struct.unpack_from(">H", data, pos + 2)[0]
        if marker == 0xD9 or size < 2 or pos + 2 + size > len(data):
            raise MetadataError("This JPEG file is damaged.")
        segments.append((marker, data[pos + 4: pos + 2 + size]))
        pos += 2 + size

    scan_start = pos
    while True:  # walk the scans to find the real end-of-image marker
        if pos + 4 > len(data):
            return segments, scan_start, len(data)
        pos += 2 + struct.unpack_from(">H", data, pos + 2)[0]
        match = _SCAN_MARKER.search(data, pos)
        if not match:
            return segments, scan_start, len(data)
        pos = match.start()
        if data[pos + 1] == 0xD9:
            return segments, scan_start, pos + 2


def _shift_mpf(payload: bytes, delta: int) -> bytes:
    """Correct Multi-Picture offsets after bytes between the index and image end moved."""
    tiff = payload[4:]
    e = {b"II*\x00": "<", b"MM\x00*": ">"}.get(tiff[:4])
    if e is None or not delta:
        return payload
    out = bytearray(tiff)
    try:
        ifd = struct.unpack_from(e + "I", tiff, 4)[0]
        for i in range(struct.unpack_from(e + "H", tiff, ifd)[0]):
            tag, _, count, offset = struct.unpack_from(e + "HHII", tiff, ifd + 2 + i * 12)
            if tag == 0xB002:
                for pos in range(offset, offset + count, 16):
                    old = struct.unpack_from(e + "I", tiff, pos + 8)[0]
                    if old:
                        struct.pack_into(e + "I", out, pos + 8, old + delta)
    except struct.error:
        return payload
    return payload[:4] + bytes(out)


def _tag_jpeg(data: bytes, own: Ownership, warnings: list, manifest: str | None) -> bytes:
    segments, scan_start, image_end = _parse_jpeg(data)
    exif = xmp = None
    photoshop = b""
    leading, others = [], []
    for marker, payload in segments:
        if marker == 0xE1 and payload.startswith(_EXIF_HEADER):
            exif = exif or payload[6:]
        elif marker == 0xE1 and payload.startswith(_XMP_HEADER):
            xmp = xmp or payload[len(_XMP_HEADER):]
        elif marker == 0xED and payload.startswith(_PS_HEADER):
            photoshop += payload[len(_PS_HEADER):]
        elif marker == 0xE0 and not others:
            leading.append((marker, payload))
        elif own.strip_camera and not _keep_app_segment(marker, payload):
            continue
        else:
            others.append((marker, payload))

    tail = data[scan_start:image_end] if own.strip_camera else data[scan_start:]
    if own.strip_camera and len(data) - image_end > 64:
        warnings.append("Extra data after the main image (HDR gain map, motion clip or preview) "
                        "was removed because it can carry its own GPS/camera tags.")

    ownership = []
    new_exif = build_exif(exif, own, warnings)
    if new_exif and len(new_exif) + 6 > _MAX_SEGMENT:
        warnings.append("EXIF block is full; it was kept as is and ownership went to XMP and IPTC.")
        new_exif = exif
    if new_exif:
        ownership.append((0xE1, _EXIF_HEADER + new_exif))
    new_xmp = build_xmp(xmp, own, warnings, manifest)
    if len(new_xmp) + len(_XMP_HEADER) > _MAX_SEGMENT:
        warnings.append("Existing XMP was too large to extend and has been replaced.")
        new_xmp = build_xmp(None, own, warnings, manifest)
    ownership.append((0xE1, _XMP_HEADER + new_xmp))
    block = build_photoshop(photoshop, own)
    room = _MAX_SEGMENT - len(_PS_HEADER)
    ownership += [(0xED, _PS_HEADER + block[i:i + room]) for i in range(0, len(block), room)]

    # Everything PixelTag removes or adds sits before an MPF index in the output, but a
    # source may have had metadata after it, which shifts the secondary images.
    for i, (marker, payload) in enumerate(others):
        if marker == 0xE2 and payload.startswith(b"MPF\x00"):
            source_index = next(n for n, s in enumerate(segments) if s[1] is payload)
            before = sum(len(p) + 4 for _, p in segments[source_index + 1:])
            after = sum(len(p) + 4 for _, p in others[i + 1:])
            others[i] = (marker, _shift_mpf(payload, after - before))

    out = [b"\xff\xd8"]
    for marker, payload in leading + ownership + others:
        out += [struct.pack(">BBH", 0xFF, marker, len(payload) + 2), payload]
    return b"".join(out + [tail])


def _keep_app_segment(marker: int, payload: bytes) -> bool:
    if not 0xE1 <= marker <= 0xEF:
        return True
    # Colour profile, Adobe colour transform, and JUMBF (HDR / content credentials).
    return (marker == 0xE2 and payload.startswith(_ICC_HEADER)) or marker in (0xEB, 0xEE)


def _core_jpeg(data: bytes) -> list:
    segments, scan_start, image_end = _parse_jpeg(data)
    return [bytes((m,)) + p for m, p in segments
            if not 0xE0 <= m <= 0xEF and m != 0xFE
            or m == 0xEE or p.startswith(_ICC_HEADER)] + [data[scan_start:image_end]]


# --------------------------------------------------------------------------
# PNG
# --------------------------------------------------------------------------

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_PNG_XMP = "XML:com.adobe.xmp"
_PNG_MANIFEST = "PixelTag:Manifest"
_PNG_TEXT = (b"tEXt", b"zTXt", b"iTXt")
# Text keys other tools use to copy camera details into PNGs.
_PNG_CAMERA_KEY = re.compile(r"raw profile type |exif:|gps|(make|model|camera|lens|location)\b", re.I)


def _parse_png(data: bytes) -> tuple:
    """Return ([(type, body, raw_chunk), ...], trailing_bytes)."""
    chunks, pos = [], 8
    while pos + 12 <= len(data):
        size, kind = struct.unpack_from(">I4s", data, pos)
        end = pos + 12 + size
        if end > len(data):
            break
        chunks.append((kind, data[pos + 8:end - 4], data[pos:end]))
        pos = end
        if kind == b"IEND":
            if any(c[0] == b"IHDR" for c in chunks):
                return chunks, data[pos:]
            break
    raise MetadataError("This PNG file is damaged.")


def _png_chunk(kind: bytes, body: bytes) -> bytes:
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))


def _inflate(data: bytes) -> bytes:
    try:
        return zlib.decompressobj().decompress(data, 16 * 1024 * 1024)
    except zlib.error:
        return b""


def _png_text(kind: bytes, body: bytes) -> tuple:
    """Return (keyword, text) for any PNG text chunk."""
    keyword, _, rest = body.partition(b"\x00")
    key = keyword.decode("latin-1")
    if kind == b"tEXt":
        return key, rest.decode("latin-1")
    if kind == b"zTXt":
        return key, _inflate(rest[1:]).decode("latin-1")
    compressed = rest[:1] == b"\x01"
    text = (rest[2:].split(b"\x00", 2) + [b"", b""])[2]
    return key, (_inflate(text) if compressed else text).decode("utf-8", "replace")


def _png_itxt(key: str, data: bytes) -> bytes:
    return _png_chunk(b"iTXt", key.encode("latin-1") + b"\x00\x00\x00\x00\x00" + data)


def _png_text_chunk(key: str, text: str) -> bytes:
    try:
        return _png_chunk(b"tEXt", key.encode("latin-1") + b"\x00" + text.encode("latin-1"))
    except UnicodeEncodeError:  # names outside Western European scripts need UTF-8
        return _png_itxt(key, text.encode("utf-8"))


def _tag_png(data: bytes, own: Ownership, warnings: list, manifest: str | None) -> bytes:
    chunks, trailing = _parse_png(data)
    text = {}
    if own.copyright:
        text["Copyright"] = own.copyright
    if own.creator:
        text["Author"] = own.creator
    if own.website:
        text["Website"] = own.website
    if own.ai_opt_out:
        text["AI-Training"] = "Prohibited"
        text["Robots"] = "noai, noimageai"
    replaced = {key.lower() for key in text} | {_PNG_MANIFEST.lower()}

    exif = xmp = None
    header, kept = [], []
    for kind, body, raw in chunks:
        if kind == b"eXIf":
            exif = exif or body
            continue
        if kind in _PNG_TEXT:
            key = body.partition(b"\x00")[0].decode("latin-1")
            if key == _PNG_XMP:
                xmp = xmp or _png_text(kind, body)[1].encode("utf-8")
                continue
            if key.lower() in replaced or (own.strip_camera and _PNG_CAMERA_KEY.match(key)):
                continue
        (kept if any(c[4:8] == b"IHDR" for c in header) else header).append(raw)

    # Right after IHDR, so readers that only fetch the start of a file still see it.
    tags = [_png_text_chunk(k, v) for k, v in text.items()]
    packet = build_xmp(xmp, own, warnings, manifest)
    tags.append(_png_itxt(_PNG_XMP, packet))
    if manifest:
        tags.append(_png_itxt(_PNG_MANIFEST, manifest.encode("utf-8")))
    new_exif = build_exif(exif, own, warnings)
    if new_exif:
        tags.append(_png_chunk(b"eXIf", new_exif))
    return b"".join([_PNG_SIGNATURE] + header + tags + kept + ([] if own.strip_camera else [trailing]))


def _core_png(data: bytes) -> list:
    return [raw for kind, _, raw in _parse_png(data)[0] if kind not in _PNG_TEXT + (b"eXIf", b"tIME")]


# --------------------------------------------------------------------------
# WebP
# --------------------------------------------------------------------------

_F_ANIM, _F_XMP, _F_EXIF, _F_ALPHA, _F_ICC = 0x02, 0x04, 0x08, 0x10, 0x20


def _parse_webp(data: bytes) -> list:
    chunks, pos = [], 12
    end = min(len(data), 8 + struct.unpack_from("<I", data, 4)[0])
    while pos + 8 <= end:
        kind, size = struct.unpack_from("<4sI", data, pos)
        if pos + 8 + size > len(data):
            raise MetadataError("This WebP file is damaged.")
        chunks.append((kind, data[pos + 8: pos + 8 + size]))
        pos += 8 + size + (size & 1)
    if not any(kind in (b"VP8 ", b"VP8L", b"ANMF") for kind, _ in chunks):
        raise MetadataError("This WebP file is damaged.")
    return chunks


def _webp_header(chunks: list) -> bytes:
    """Build the extended (VP8X) header a simple WebP needs before it can hold metadata."""
    kind, body = next((c for c in chunks if c[0] in (b"VP8 ", b"VP8L")), (b"", b""))
    flags = 0
    try:
        if kind == b"VP8L":
            if body[0] != 0x2F:
                raise MetadataError("This WebP file is damaged.")
            bits = struct.unpack_from("<I", body, 1)[0]
            width, height = (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
            flags = _F_ALPHA if (bits >> 28) & 1 else 0
        else:
            if body[3:6] != b"\x9d\x01\x2a":
                raise MetadataError("This WebP file is damaged.")
            width, height = (v & 0x3FFF for v in struct.unpack_from("<HH", body, 6))
    except (struct.error, IndexError) as exc:
        raise MetadataError("This WebP file is damaged.") from exc
    return (bytes((flags, 0, 0, 0)) + (width - 1).to_bytes(3, "little")
            + (height - 1).to_bytes(3, "little"))


def _tag_webp(data: bytes, own: Ownership, warnings: list, manifest: str | None) -> bytes:
    chunks = _parse_webp(data)
    found = {}
    for kind, body in chunks:
        found.setdefault(kind, body)
    vp8x = found.get(b"VP8X")
    if vp8x is None:
        vp8x = _webp_header(chunks)
    elif len(vp8x) < 10:
        raise MetadataError("This WebP file is damaged.")

    exif = build_exif(found.get(b"EXIF"), own, warnings)
    xmp = build_xmp(found.get(b"XMP "), own, warnings, manifest)
    flags = (vp8x[0] & ~(_F_EXIF | _F_XMP)) | _F_XMP | (_F_EXIF if exif else 0)
    out = [(b"VP8X", bytes((flags,)) + vp8x[1:])]
    out += [c for c in chunks if c[0] not in (b"VP8X", b"EXIF", b"XMP ")]
    if exif:
        out.append((b"EXIF", exif))
    out.append((b"XMP ", xmp))
    body = b"WEBP" + b"".join(
        kind + struct.pack("<I", len(b)) + b + b"\x00" * (len(b) & 1) for kind, b in out)
    return b"RIFF" + struct.pack("<I", len(body)) + body


def _core_webp(data: bytes) -> list:
    return [kind + body for kind, body in _parse_webp(data)
            if kind in (b"ICCP", b"ANIM", b"ANMF", b"ALPH", b"VP8 ", b"VP8L")]


# --------------------------------------------------------------------------
# Public API
# --------------------------------------------------------------------------

_HANDLERS = {"PNG": (_tag_png, _core_png), "JPEG": (_tag_jpeg, _core_jpeg),
             "WebP": (_tag_webp, _core_webp)}


def detect_format(data: bytes) -> str:
    """Identify the format from its signature; file extensions are often wrong."""
    if data.startswith(_PNG_SIGNATURE):
        return "PNG"
    if data.startswith(b"\xff\xd8\xff"):
        return "JPEG"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "WebP"
    raise MetadataError("Not a PNG, JPEG or WebP image.")


def image_fingerprint(data: bytes) -> str:
    """SHA-256 of the compressed picture data and colour information only."""
    digest = hashlib.sha256()
    for part in _HANDLERS[detect_format(data)][1](data):
        digest.update(struct.pack(">Q", len(part)))
        digest.update(part)
    return digest.hexdigest()


def tag_bytes(data: bytes, own: Ownership, sign=None) -> tuple:
    """Return (tagged_file_bytes, warnings). Raises MetadataError if it cannot be done safely.

    `sign(own, image_fingerprint)` may return a signed manifest to embed with the tags.
    """
    own = own.cleaned()
    if own.is_empty():
        raise MetadataError("Nothing to embed: fill in a field or enable the AI opt-out.")
    warnings = []
    fmt = detect_format(data)
    fingerprint = image_fingerprint(data)
    manifest = sign(own, fingerprint) if sign else None
    if not manifest and read_manifests(data):
        warnings.append("The earlier signature was removed because this copy was saved without signing.")
    tagged = _HANDLERS[fmt][0](data, own, warnings, manifest)
    if image_fingerprint(tagged) != fingerprint:
        raise MetadataError("Safety check failed: image data would change. Nothing was saved.")
    if _has_c2pa(data, fmt):
        warnings.append("This file carries signed Content Credentials (C2PA). They were kept, but "
                        "any edit to a file makes that signature read as invalid.")
    return tagged, warnings


def _output_path(source: Path, folder: Path, own_folder: bool, fingerprint: str) -> Path:
    """Pick a path that never overwrites anything except PixelTag's own earlier output."""
    stem = source.stem if own_folder else source.stem + OUTPUT_SUFFIX
    number = 1
    while True:
        name = stem if number == 1 else f"{stem} ({number})"
        target = folder / (name + source.suffix)
        if not target.exists():
            return target
        if target.resolve() != source.resolve():
            try:
                data = target.read_bytes()
                if b'xmptk="PixelTag ' in data and image_fingerprint(data) == fingerprint:
                    return target
            except (OSError, MetadataError):
                pass
        number += 1


def protect_file(source, own: Ownership, output_folder=None, sign=None) -> ProtectResult:
    """Write a tagged copy of `source`; the original is never modified.

    Without `output_folder` the copy goes next to the original with a "_protected"
    suffix. With one, the copy keeps its original file name. `sign` is passed to tag_bytes().
    """
    source = Path(source)
    data = source.read_bytes()
    tagged, warnings = tag_bytes(data, own, sign)

    folder = Path(output_folder) if output_folder else source.parent
    own_folder = folder.resolve() != source.parent.resolve()
    folder.mkdir(parents=True, exist_ok=True)
    target = _output_path(source, folder, own_folder, image_fingerprint(data))

    # Write beside the target, then rename, so a crash can never leave a half-written image.
    temp = folder / f".pixeltag-{uuid.uuid4().hex}.tmp"
    try:
        temp.write_bytes(tagged)
        os.replace(temp, target)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    return ProtectResult(source, target, warnings)


def collect_images(folder, recursive: bool = False, exclude=None) -> list:
    """List taggable images in a folder, skipping PixelTag's own "_protected" copies."""
    folder = Path(folder)
    exclude = Path(exclude).resolve() if exclude else None
    if exclude == folder.resolve():
        exclude = None
    found = []
    for root, dirs, files in os.walk(folder):
        if not recursive:
            dirs.clear()
        elif exclude:
            dirs[:] = [d for d in dirs if (Path(root) / d).resolve() != exclude]
        for name in files:
            path = Path(root) / name
            if (path.suffix.lower() in SUPPORTED_EXTENSIONS
                    and not re.search(re.escape(OUTPUT_SUFFIX) + r"( \(\d+\))?$", path.stem)):
                found.append(path)
    return sorted(found, key=lambda p: str(p).lower())


def _has_c2pa(data: bytes, fmt: str) -> bool:
    if fmt == "PNG":
        return any(kind == b"caBX" for kind, _, _ in _parse_png(data)[0])
    if fmt == "WebP":
        return any(kind == b"C2PA" for kind, _ in _parse_webp(data))
    return any(m == 0xEB and b"c2pa" in p for m, p in _parse_jpeg(data)[0])


def read_manifests(data: bytes) -> list:
    """Return every embedded provenance manifest as text (a PNG normally holds two copies)."""
    fmt = detect_format(data)
    found, packets = [], []
    if fmt == "PNG":
        for kind, body, _ in _parse_png(data)[0]:
            if kind in _PNG_TEXT:
                key, text = _png_text(kind, body)
                if key == _PNG_MANIFEST:
                    found.append(text)
                elif key == _PNG_XMP:
                    packets.append(text.encode("utf-8"))
    elif fmt == "JPEG":
        packets = [p[len(_XMP_HEADER):] for m, p in _parse_jpeg(data)[0]
                   if m == 0xE1 and p.startswith(_XMP_HEADER)]
    else:
        packets = [body for kind, body in _parse_webp(data) if kind == b"XMP "]
    for packet in packets[:1]:  # readers use the first packet
        if NS["pixeltag"].encode() in packet:
            try:
                found += [value for name, value in _read_xmp(packet) if name == "pixeltag:Manifest"]
            except ValueError:
                pass
    return found


def inspect_file(path) -> Report:
    """Read every ownership-related block back from the file on disk."""
    path = Path(path)
    data = path.read_bytes()
    fmt = detect_format(data)
    report = Report(path, fmt, has_c2pa=_has_c2pa(data, fmt))
    exif = xmp = None
    text, iptc = [], []

    if fmt == "PNG":
        for kind, body, _ in _parse_png(data)[0]:
            if kind == b"eXIf":
                exif = exif or body
            elif kind in _PNG_TEXT:
                key, value = _png_text(kind, body)
                if key == _PNG_XMP:
                    xmp = xmp or value.encode("utf-8")
                else:
                    text.append((key, value if len(value) <= 2000 else value[:2000] + " ..."))
    elif fmt == "JPEG":
        photoshop = b""
        for marker, payload in _parse_jpeg(data)[0]:
            if marker == 0xE1 and payload.startswith(_EXIF_HEADER):
                exif = exif or payload[6:]
            elif marker == 0xE1 and payload.startswith(_XMP_HEADER):
                xmp = xmp or payload[len(_XMP_HEADER):]
            elif marker == 0xED and payload.startswith(_PS_HEADER):
                photoshop += payload[len(_PS_HEADER):]
            elif marker == 0xFE:
                text.append(("Comment", payload.decode("utf-8", "replace").strip("\x00")[:2000]))
        resources = _parse_8bim(photoshop)
        datasets = _parse_iim(b"".join(b for _, rid, _, b in resources if rid == 0x0404))
        decode = _iim_decoder(datasets)
        iptc = [(_IPTC_NAMES.get(d, f"2:{d:03d}"), decode(v))
                for r, d, v in datasets if r == 2 and 0 < d < 200]
        for _, rid, _, body in resources:
            if rid == 0x040A and body:
                iptc.append(("Copyright Flag", str(bool(body[0]))))
            elif rid == 0x040B and body:
                iptc.append(("Copyright URL", body.decode("utf-8", "replace")))
    else:
        for kind, body in _parse_webp(data):
            if kind == b"EXIF":
                exif = exif or body
            elif kind == b"XMP ":
                xmp = xmp or body

    xmp_rows, exif_rows = [], []
    if xmp:
        try:
            xmp_rows = _read_xmp(xmp)
        except ValueError:
            xmp_rows = [("Unreadable", "The XMP block is damaged.")]
    if exif:
        try:
            exif_rows, report.has_gps = _read_exif(exif)
        except ValueError:
            exif_rows = [("Unreadable", "The EXIF block is damaged.")]

    x, e, i = dict(xmp_rows), dict(exif_rows), dict(iptc)
    t = {key.lower(): value for key, value in text}
    contact = re.search(r"CiUrlWork=([^;]+)", x.get("Iptc4xmpCore:CreatorContactInfo", ""))
    report.creator = (x.get("dc:creator") or e.get("Artist") or i.get("By-line (Creator)")
                      or t.get("author") or "")
    report.copyright = (x.get("dc:rights") or e.get("Copyright") or i.get("Copyright Notice")
                        or t.get("copyright") or "")
    report.website = ((contact and contact.group(1)) or x.get("xmpRights:WebStatement")
                      or i.get("Copyright URL") or t.get("website") or "")
    report.has_gps = report.has_gps or any("GPSLatitude" in name for name in x)

    term = x.get("plus:DataMining", "").rsplit("/", 1)[-1]
    if term.startswith("DMI-PROHIBITED"):
        label = DATA_MINING_TERMS.get(term, "non-standard value, may be ignored by readers")
        report.ai_signals.append(f"XMP plus:DataMining = {term} ({label})")
    if re.search(r"\bnoai\b", x.get("xmpRights:UsageTerms", "")):
        report.ai_signals.append("XMP xmpRights:UsageTerms contains noai, noimageai")
    if re.search(r"\bnoai\b", i.get("Special Instructions", "")):
        report.ai_signals.append("IPTC Special Instructions contains noai, noimageai")
    if t.get("ai-training", "").lower() == "prohibited":
        report.ai_signals.append("PNG text AI-Training = Prohibited")
    if "noai" in t.get("robots", "").lower():
        report.ai_signals.append(f"PNG text Robots = {t['robots']}")

    report.sections = [("XMP", xmp_rows), ("IPTC", iptc), ("EXIF", exif_rows),
                       ("PNG text chunks" if fmt == "PNG" else "Comments", text)]
    return report
