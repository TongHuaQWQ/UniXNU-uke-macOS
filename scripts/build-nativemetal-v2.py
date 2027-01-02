#!/usr/bin/env python3
"""Build NativeAdrenoMetalV2.bundle (arm64e-apple-macos15.0) from
TongHuaQWQ/NativeMetal + pinned Mesa (manifests/mesa_pin.json).

Supports Apple macOS hosts (via xcrun + codesign) and Linux cross-builds
(with an extracted macOS SDK, clang, cctools-port ld64 and ldid).
"""

from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import hashlib
import json
import os
import plistlib
import re
import shutil
import struct
import subprocess
import sys
from pathlib import Path

BUNDLE = 'NativeAdrenoMetalV2'
IDENTIFIER = 'org.unixnu.NativeAdrenoMetalV2'
TARGET_TRIPLE = 'arm64e-apple-macos15.0'

MESA_LIBS = (
    'freedreno/ir3/libfreedreno_ir3.a',
    'freedreno/isa/libir3encode.a',
    'freedreno/isa/libir3decode.a',
    'freedreno/common/libfreedreno_common.a',
    'compiler/nir/libnir.a',
    'compiler/isaspec/libisaspec.a',
    'compiler/libcompiler.a',
    'util/libmesa_util.a',
    'c11/impl/libmesa_util_c11.a',
    'util/libmesa_util_simd.a',
    'util/blake3/libblake3.a',
)

PAC_SYMBOLS = (
    'pthread_create', '_tlv_atexit', 'atexit', '__cxa_atexit',
    '_dyld_register_func_for_add_image', '_Unwind_Backtrace', 'dlsym',
)


OBJC_IMAGE_SIGNED_CLASS_RO = 0x10
OBJC_PTRAUTH_KEY_PROCESS_INDEPENDENT_DATA = 2
OBJC_ISA_DIVERSITY = 0x6AE1
OBJC_SUPERCLASS_DIVERSITY = 0xB5AB
OBJC_CLASS_RO_DIVERSITY = 0x61F8
OBJC_BASE_METHODS_DIVERSITY = 0xC310
ARM64E_CHAINED_POINTER_FORMATS = (1, 9, 12)  # ARM64E, ARM64E_USERLAND, ARM64E_USERLAND24


class MachOError(Exception):
    """Raised when the Mach-O bundle cannot be parsed or fails verification."""


@dataclass(frozen=True)
class MachOSegment:
    name: str
    vmaddr: int
    vmsize: int
    fileoff: int
    filesize: int


@dataclass(frozen=True)
class MachOSection:
    segname: str
    name: str
    addr: int
    size: int
    offset: int
    flags: int


@dataclass(frozen=True)
class MachOImage:
    path: Path
    data: bytes
    segments: tuple[MachOSegment, ...]
    sections: tuple[MachOSection, ...]
    chained: tuple[int, int] | None


@dataclass(frozen=True)
class ChainedFixup:
    kind: str  # rebase, bind, auth_rebase, auth_bind
    raw: int
    next: int = 0
    key: int | None = None
    diversity: int | None = None
    addr_div: int | None = None
    target: int | None = None
    ordinal: int | None = None

    @property
    def auth(self) -> bool:
        return self.kind in ('auth_rebase', 'auth_bind')


def _unpack_from(fmt: str, data: bytes, off: int, what: str):
    need = struct.calcsize(fmt)
    if off < 0 or off + need > len(data):
        raise MachOError(
            f'{what}: offset 0x{off:x} (+{need}) is outside the {len(data)}-byte image')
    return struct.unpack_from(fmt, data, off)


def parse_macho(path: Path) -> MachOImage:
    data = path.read_bytes()
    if len(data) < 32:
        raise MachOError(f'{path}: too small to be a Mach-O file ({len(data)} bytes)')
    magic, cputype, cpusubtype, filetype, ncmds, sizeofcmds, flags, reserved = \
        _unpack_from('<IiiIIIII', data, 0, f'{path}: mach_header_64')
    if magic != 0xfeedfacf:
        raise MachOError(f'{path}: expected 64-bit little-endian Mach-O magic 0xfeedfacf, got 0x{magic:x}')
    segments: list[MachOSegment] = []
    sections: list[MachOSection] = []
    chained: tuple[int, int] | None = None
    off = 32
    for index in range(ncmds):
        cmd, cmdsize = _unpack_from('<II', data, off, f'{path}: load command #{index}')
        if cmdsize < 8 or off + cmdsize > len(data):
            raise MachOError(
                f'{path}: invalid load command #{index} (cmd=0x{cmd:x}, size={cmdsize})')
        if cmd == 0x19:  # LC_SEGMENT_64
            if cmdsize < 72:
                raise MachOError(f'{path}: LC_SEGMENT_64 #{index} is too small ({cmdsize} bytes)')
            segname = data[off + 8:off + 24].split(b'\0', 1)[0].decode('ascii', 'replace')
            vmaddr, vmsize, fileoff, filesize = _unpack_from(
                '<QQQQ', data, off + 24, f'{path}: segment {segname}')
            nsects = _unpack_from('<I', data, off + 64, f'{path}: segment {segname} nsects')[0]
            if 72 + nsects * 80 > cmdsize:
                raise MachOError(
                    f'{path}: segment {segname} claims {nsects} sections but cmdsize is {cmdsize}')
            segments.append(MachOSegment(segname, vmaddr, vmsize, fileoff, filesize))
            for sidx in range(nsects):
                so = off + 72 + sidx * 80
                sectname = data[so:so + 16].split(b'\0', 1)[0].decode('ascii', 'replace')
                ssegname = data[so + 16:so + 32].split(b'\0', 1)[0].decode('ascii', 'replace')
                addr, size = _unpack_from('<QQ', data, so + 32, f'{path}: section {sectname}')
                offset = _unpack_from('<I', data, so + 48, f'{path}: section {sectname} offset')[0]
                sflags = _unpack_from('<I', data, so + 64, f'{path}: section {sectname} flags')[0]
                sections.append(MachOSection(ssegname, sectname, addr, size, offset, sflags))
        elif cmd == 0x80000034:  # LC_DYLD_CHAINED_FIXUPS
            if cmdsize < 16:
                raise MachOError(f'{path}: LC_DYLD_CHAINED_FIXUPS is too small ({cmdsize} bytes)')
            dataoff, datasize = _unpack_from(
                '<II', data, off + 8, f'{path}: LC_DYLD_CHAINED_FIXUPS')
            if dataoff + datasize > len(data):
                raise MachOError(
                    f'{path}: chained fixups payload 0x{dataoff:x}+0x{datasize:x} is out of bounds')
            chained = (dataoff, datasize)
        off += cmdsize
    return MachOImage(path, data, tuple(segments), tuple(sections), chained)


def image_base_for(image: MachOImage) -> int:
    for seg in image.segments:
        if seg.name == '__TEXT':
            return seg.vmaddr
    return image.segments[0].vmaddr if image.segments else 0


def section_by_name(image: MachOImage, name: str, segname: str | None = None) -> MachOSection:
    matches = [s for s in image.sections
               if s.name == name and (segname is None or s.segname == segname)]
    if not matches:
        where = f'{segname},' if segname else ''
        raise MachOError(f'{image.path}: missing Mach-O section ({where}{name})')
    if len(matches) > 1:
        raise MachOError(f'{image.path}: ambiguous Mach-O section {name}: {len(matches)} found')
    return matches[0]


def va_to_file_offset(image: MachOImage, va: int, size: int = 1) -> int:
    for seg in image.segments:
        if seg.vmaddr <= va and va + size <= seg.vmaddr + seg.vmsize:
            rel = va - seg.vmaddr
            if rel + size > seg.filesize:
                raise MachOError(
                    f'{image.path}: address 0x{va:x} (+{size}) lies in zero-fill of {seg.name}')
            off = seg.fileoff + rel
            if off + size > len(image.data):
                raise MachOError(
                    f'{image.path}: address 0x{va:x} maps past end of file (off=0x{off:x})')
            return off
    raise MachOError(f'{image.path}: address 0x{va:x} (+{size}) is not mapped by any segment')


def read_va(image: MachOImage, va: int, size: int) -> bytes:
    off = va_to_file_offset(image, va, size)
    return image.data[off:off + size]


def section_at_va(image: MachOImage, va: int, size: int = 1) -> MachOSection | None:
    for sec in image.sections:
        if sec.addr <= va and va + size <= sec.addr + sec.size:
            return sec
    return None


def decode_chained_fixup(val: int, ptrfmt: int, image_base: int) -> ChainedFixup:
    auth = (val >> 63) & 1
    bind = (val >> 62) & 1
    nxt = (val >> 51) & 0x7FF
    if auth:
        key = (val >> 49) & 3
        diversity = (val >> 32) & 0xFFFF
        addr_div = (val >> 48) & 1
        if bind:
            return ChainedFixup('auth_bind', val, next=nxt, key=key,
                                diversity=diversity, addr_div=addr_div,
                                ordinal=val & 0xFFFF)
        target = image_base + (val & 0xFFFFFFFF)
        return ChainedFixup('auth_rebase', val, next=nxt, key=key,
                            diversity=diversity, addr_div=addr_div, target=target)
    if bind:
        ordinal = val & (0xFFFFFF if ptrfmt == 12 else 0xFFFF)
        return ChainedFixup('bind', val, next=nxt, ordinal=ordinal)
    target_bits = val & ((1 << 43) - 1)
    high8 = (val >> 43) & 0xFF
    if ptrfmt in (9, 12):  # DYLD_CHAINED_PTR_ARM64E_USERLAND*
        target = image_base + target_bits
    else:  # DYLD_CHAINED_PTR_ARM64E stores a vmaddr
        target = target_bits
    if high8:
        target |= high8 << 56
    return ChainedFixup('rebase', val, next=nxt, target=target)


def parse_chained_fixups(image: MachOImage) -> dict[int, ChainedFixup]:
    if image.chained is None:
        raise MachOError(
            f'{image.path}: missing LC_DYLD_CHAINED_FIXUPS (link with -Wl,-fixup_chains on arm64e)')
    data = image.data
    base, size = image.chained
    if size < 28:
        raise MachOError(f'{image.path}: LC_DYLD_CHAINED_FIXUPS payload is too small ({size} bytes)')
    ver, starts, imports, symbols, imports_count, imports_format, symbols_format = \
        _unpack_from('<IIIIIII', data, base, f'{image.path}: dyld_chained_fixups_header')
    if ver != 0:
        raise MachOError(f'{image.path}: unsupported chained fixups version {ver}')
    end = base + size
    if starts < 28 or base + starts + 4 > end:
        raise MachOError(
            f'{image.path}: chained starts_offset 0x{starts:x} is outside the fixups payload')
    imgbase = base + starts
    seg_count = _unpack_from('<I', data, imgbase, f'{image.path}: chained starts seg_count')[0]
    if seg_count > len(image.segments):
        raise MachOError(
            f'{image.path}: chained starts describe {seg_count} segments, image has {len(image.segments)}')
    if imgbase + 4 + seg_count * 4 > end:
        raise MachOError(f'{image.path}: chained starts_in_image table is truncated')
    image_base = image_base_for(image)
    fixups: dict[int, ChainedFixup] = {}
    for si in range(seg_count):
        so = _unpack_from('<I', data, imgbase + 4 + si * 4,
                          f'{image.path}: seg_info_offset[{si}]')[0]
        if so == 0:
            continue
        sbase = imgbase + so
        if sbase + 22 > end:
            raise MachOError(
                f'{image.path}: chained starts for segment #{si} is outside payload')
        ssize, page_size, ptrfmt, seg_offset, max_valid, page_count = _unpack_from(
            '<IHHQIH', data, sbase, f'{image.path}: chained starts segment #{si}')
        if ptrfmt not in ARM64E_CHAINED_POINTER_FORMATS:
            raise MachOError(
                f'{image.path}: unsupported chained fixup pointer_format {ptrtfmt} '
                f'for segment #{si} (expected one of {ARM64E_CHAINED_POINTER_FORMATS})')
        if page_size == 0:
            raise MachOError(f'{image.path}: chained starts segment #{si} has page_size=0')
        if sbase + 22 + page_count * 2 > end:
            raise MachOError(
                f'{image.path}: chained page_start table for segment #{si} is truncated')
        page_start = struct.unpack_from(f'<{page_count}H', data, sbase + 22)
        seg = image.segments[si]
        for pi, ps in enumerate(page_start):
            if ps == 0xFFFF:
                continue
            if ps & 0x8000:
                raise MachOError(
                    f'{image.path}: segment #{si} page {pi} uses unsupported multi-start chain')
            if ps >= page_size:
                raise MachOError(
                    f'{image.path}: segment #{si} page {pi} start 0x{ps:x} exceeds page_size 0x{page_size:x}')
            p_vm = seg.vmaddr + pi * page_size + ps
            steps = 0
            while True:
                if not (seg.vmaddr <= p_vm < seg.vmaddr + seg.vmsize):
                    raise MachOError(
                        f'{image.path}: chained fixup 0x{p_vm:x} leaves segment {seg.name}')
                rel = p_vm - seg.vmaddr
                if rel + 8 > seg.filesize:
                    raise MachOError(
                        f'{image.path}: chained fixup 0x{p_vm:x} is in zero-fill of {seg.name}')
                p_off = seg.fileoff + rel
                val = _unpack_from('<Q', data, p_off, f'{image.path}: chained fixup at 0x{p_vm:x}')[0]
                if p_vm in fixups:
                    raise MachOError(
                        f'{image.path}: chained fixup chain visits 0x{p_vm:x} twice')
                fx = decode_chained_fixup(val, ptrfmt, image_base)
                fixups[p_vm] = fx
                if fx.next == 0:
                    break
                p_vm += fx.next * 8
                steps += 1
                if steps > seg.vmsize // 8 + 1:
                    raise MachOError(
                        f'{image.path}: chained fixup chain in segment {seg.name} does not terminate')
    return fixups


def _fixup_desc(fx: ChainedFixup | None) -> str:
    if fx is None:
        return 'missing'
    if fx.kind in ('auth_rebase', 'auth_bind'):
        return (f'{fx.kind} key={fx.key} diversity=0x{fx.diversity:04x} '
                f'addrDiv={fx.addr_div}')
    if fx.kind == 'rebase':
        return f'rebase target=0x{fx.target:x}'
    return f'bind ordinal={fx.ordinal}'


def _observed_desc(fx: ChainedFixup | None) -> str:
    if fx is None:
        return 'missing'
    if fx.kind in ('auth_rebase', 'auth_bind'):
        return f'{fx.kind} key={fx.key} diversity=0x{fx.diversity:04x} addrDiv={fx.addr_div}'
    return fx.kind


def _require_objc_auth(role: str, va: int, expected_diversity: int,
                       fixups: dict[int, ChainedFixup],
                       errors: list[str], stats: Counter, observed: Counter,
                       allow_bind: bool = True) -> ChainedFixup | None:
    fx = fixups.get(va)
    desc = _fixup_desc(fx)
    observed[(role, _observed_desc(fx))] += 1
    allowed = ('auth_rebase', 'auth_bind') if allow_bind else ('auth_rebase',)
    ok = (fx is not None and fx.kind in allowed
          and fx.key == OBJC_PTRAUTH_KEY_PROCESS_INDEPENDENT_DATA
          and fx.diversity == expected_diversity
          and fx.addr_div == 1)
    if not ok:
        errors.append(
            f'{role} at 0x{va:x}: expected authenticated pointer '
            f'({"|".join(allowed)}) key={OBJC_PTRAUTH_KEY_PROCESS_INDEPENDENT_DATA} '
            f'diversity=0x{expected_diversity:04x} addrDiv=1, got {desc}')
        return None
    stats[role] += 1
    return fx


def _verify_method_list(image: MachOImage, ml_va: int, role: str,
                        fixups: dict[int, ChainedFixup],
                        errors: list[str], stats: Counter) -> None:
    sec = section_at_va(image, ml_va, 8)
    if sec is None:
        errors.append(f'{role}: method list 0x{ml_va:x} is outside any Mach-O section')
        return
    header, count = struct.unpack('<II', read_va(image, ml_va, 8))
    if header & 0x80000000:
        relative = True
        entsize = header & 0x7FFFFFFC
        minimum = 12
    else:
        relative = False
        entsize = header & 0xFFFFFFFC
        minimum = 24
    if entsize < minimum or entsize % 4:
        errors.append(f'{role}: invalid method list header 0x{header:x} (entsize={entsize})')
        return
    if count > 100000:
        errors.append(f'{role}: implausible method count {count} at 0x{ml_va:x}')
        return
    if ml_va + 8 + count * entsize > sec.addr + sec.size:
        errors.append(
            f'{role}: method list 0x{ml_va:x} (count={count}, entsize={entsize}) '
            f'exceeds section {sec.segname},{sec.name}')
        return
    for i in range(count):
        entry = ml_va + 8 + i * entsize
        if relative:
            for field_index, field_name in enumerate(('name', 'types', 'imp')):
                fva = entry + field_index * 4
                off = struct.unpack('<i', read_va(image, fva, 4))[0]
                target = fva + off
                target_sec = section_at_va(image, target, 1)
                if target_sec is None:
                    errors.append(
                        f'{role}: relative method #{i} {field_name} 0x{fva:x}{off:+#x} '
                        f'-> 0x{target:x} is outside all sections')
                elif field_name == 'imp':
                    executable = bool(target_sec.flags & 0x80000400) or \
                        target_sec.segname in ('__TEXT', '__TEXT_EXEC')
                    if not executable:
                        errors.append(
                            f'{role}: relative method #{i} IMP 0x{target:x} is not executable '
                            f'({target_sec.segname},{target_sec.name} flags=0x{target_sec.flags:x})')
            stats['relative_methods'] += 1
        else:
            for field_index, field_name in enumerate(('name', 'types', 'imp')):
                fva = entry + field_index * 8
                raw = struct.unpack('<Q', read_va(image, fva, 8))[0]
                fx = fixups.get(fva)
                if fx is None:
                    if raw != 0:
                        errors.append(
                            f'{role}: method #{i} {field_name} at 0x{fva:x} has non-null raw '
                            f'value 0x{raw:x} without a chained fixup')
                elif field_name == 'imp':
                    if not fx.auth:
                        errors.append(
                            f'{role}: method #{i} IMP at 0x{fva:x} is unauthenticated '
                            f'({_fixup_desc(fx)})')
                    else:
                        stats['authenticated_method_imps'] += 1
            stats['nonrelative_methods'] += 1
    stats['method_lists'] += 1


def _verify_class_ro(image: MachOImage, ro_va: int, role: str,
                     fixups: dict[int, ChainedFixup],
                     errors: list[str], stats: Counter, observed: Counter,
                     visited_ro: set[int]) -> None:
    try:
        read_va(image, ro_va, 72)
    except MachOError as exc:
        errors.append(f'{role} at 0x{ro_va:x}: {exc}')
        return
    if ro_va in visited_ro:
        return
    visited_ro.add(ro_va)
    bm_va = ro_va + 32
    fx = fixups.get(bm_va)
    raw = struct.unpack('<Q', read_va(image, bm_va, 8))[0]
    if fx is None:
        if raw != 0:
            errors.append(
                f'{role}.baseMethods at 0x{bm_va:x}: non-null raw value 0x{raw:x} '
                f'without a chained fixup')
        return
    desc = _fixup_desc(fx)
    observed[(f'{role}.baseMethods', _observed_desc(fx))] += 1
    ok = (fx.kind == 'auth_rebase'
          and fx.key == OBJC_PTRAUTH_KEY_PROCESS_INDEPENDENT_DATA
          and fx.diversity == OBJC_BASE_METHODS_DIVERSITY
          and fx.addr_div == 1)
    if not ok:
        errors.append(
            f'{role}.baseMethods at 0x{bm_va:x}: expected auth_rebase key=2 '
            f'diversity=0x{OBJC_BASE_METHODS_DIVERSITY:04x} addrDiv=1, got {desc}')
        return
    stats['class_ro_baseMethods_auth'] += 1
    if fx.target is not None:
        _verify_method_list(image, fx.target, f'{role}.baseMethods', fixups, errors, stats)


def _verify_class_struct(image: MachOImage, cls_va: int, role: str,
                         fixups: dict[int, ChainedFixup],
                         errors: list[str], stats: Counter, observed: Counter,
                         visited_ro: set[int]) -> ChainedFixup | None:
    try:
        read_va(image, cls_va, 40)
    except MachOError as exc:
        errors.append(f'{role} struct at 0x{cls_va:x}: {exc}')
        return None
    isa = _require_objc_auth(
        f'{role}.isa', cls_va, OBJC_ISA_DIVERSITY, fixups, errors, stats, observed)
    super_va = cls_va + 8
    super_fx = fixups.get(super_va)
    if super_fx is None:
        raw = struct.unpack('<Q', read_va(image, super_va, 8))[0]
        if raw != 0:
            errors.append(
                f'{role}.superclass at 0x{super_va:x}: non-null raw value 0x{raw:x} '
                f'without a chained fixup')
        else:
            stats[f'{role}.superclass_null'] += 1
    else:
        _require_objc_auth(
            f'{role}.superclass', super_va, OBJC_SUPERCLASS_DIVERSITY,
            fixups, errors, stats, observed)
    bits = _require_objc_auth(
        f'{role}.bits', cls_va + 32, OBJC_CLASS_RO_DIVERSITY,
        fixups, errors, stats, observed, allow_bind=False)
    if bits is not None and bits.target is not None:
        _verify_class_ro(image, bits.target, f'{role}.class_ro',
                         fixups, errors, stats, observed, visited_ro)
    return isa


def patch_objc_imageinfo_signed_class_ro(executable: Path) -> int:
    image = parse_macho(executable)
    sec = section_by_name(image, '__objc_imageinfo')
    if sec.size < 8:
        raise MachOError(
            f'{executable}: __objc_imageinfo is too small ({sec.size} bytes)')
    if sec.offset + 8 > len(image.data):
        raise MachOError(f'{executable}: __objc_imageinfo section extends past EOF')
    version, flags = struct.unpack_from('<II', image.data, sec.offset)
    if version != 0:
        raise MachOError(f'{executable}: unsupported __objc_imageinfo version {version}')
    new_flags = flags | OBJC_IMAGE_SIGNED_CLASS_RO
    if new_flags == flags:
        print(f'[OK] __objc_imageinfo flags=0x{flags:x} already sets '
              f'OBJC_IMAGE_SIGNED_CLASS_RO (0x{OBJC_IMAGE_SIGNED_CLASS_RO:x})', flush=True)
        return flags
    with executable.open('r+b') as fh:
        fh.seek(sec.offset + 4)
        fh.write(struct.pack('<I', new_flags))
    print(f'[OK] patched __objc_imageinfo flags 0x{flags:x} -> 0x{new_flags:x} '
          f'(OBJC_IMAGE_SIGNED_CLASS_RO)', flush=True)
    return new_flags


def verify_objc_arm64e_ptrauth(executable: Path) -> dict[str, object]:
    image = parse_macho(executable)
    magic, cputype, cpusubtype, filetype, ncmds, sizeofcmds, flags, reserved = \
        struct.unpack_from('<IiiIIIII', image.data, 0)
    if cputype != 0x100000c or (cpusubtype & 0xFFFFFF) != 2 or filetype != 8:
        raise MachOError(
            f'{executable}: expected arm64e MH_BUNDLE, got cputype=0x{cputype:x} '
            f'subtype=0x{cpusubtype:x} filetype={filetype}')

    errors: list[str] = []
    stats: Counter = Counter()
    observed: Counter = Counter()
    fixups = parse_chained_fixups(image)

    info_sec = section_by_name(image, '__objc_imageinfo')
    if info_sec.size < 8 or info_sec.offset + 8 > len(image.data):
        raise MachOError(f'{executable}: invalid __objc_imageinfo section')
    info_version, info_flags = struct.unpack_from('<II', image.data, info_sec.offset)
    if info_version != 0:
        errors.append(f'__objc_imageinfo version is {info_version}, expected 0')
    if not (info_flags & OBJC_IMAGE_SIGNED_CLASS_RO):
        errors.append(
            f'__objc_imageinfo flags=0x{info_flags:x} is missing '
            f'OBJC_IMAGE_SIGNED_CLASS_RO (0x{OBJC_IMAGE_SIGNED_CLASS_RO:x})')

    classlist = section_by_name(image, '__objc_classlist')
    if classlist.size % 8:
        raise MachOError(f'{executable}: __objc_classlist size {classlist.size} is not a multiple of 8')
    if classlist.size == 0:
        raise MachOError(f'{executable}: __objc_classlist is empty')
    visited_classes: set[int] = set()
    visited_metaclasses: set[int] = set()
    visited_ro: set[int] = set()
    class_entries = classlist.size // 8
    for i in range(class_entries):
        slot_va = classlist.addr + i * 8
        slot_fx = fixups.get(slot_va)
        if slot_fx is None:
            errors.append(f'__objc_classlist[{i}] at 0x{slot_va:x}: missing chained fixup')
            continue
        if slot_fx.kind not in ('rebase', 'auth_rebase') or slot_fx.target is None:
            errors.append(
                f'__objc_classlist[{i}] at 0x{slot_va:x}: expected local rebase pointer, '
                f'got {_fixup_desc(slot_fx)}')
            continue
        cls_va = slot_fx.target
        if cls_va not in visited_classes:
            visited_classes.add(cls_va)
            isa_fx = _verify_class_struct(
                image, cls_va, 'class', fixups, errors, stats, observed, visited_ro)
            if isa_fx is not None and isa_fx.kind == 'auth_rebase' and isa_fx.target is not None:
                meta_va = isa_fx.target
                if meta_va not in visited_metaclasses:
                    visited_metaclasses.add(meta_va)
                    _verify_class_struct(
                        image, meta_va, 'metaclass', fixups, errors, stats, observed, visited_ro)

    auth_hist = Counter(
        (fx.kind, fx.key, fx.diversity, fx.addr_div)
        for fx in fixups.values() if fx.auth)
    stats['class_entries'] = class_entries
    stats['classes_verified'] = len(visited_classes)
    stats['metaclasses_verified'] = len(visited_metaclasses)
    stats['chained_fixups'] = len(fixups)
    stats['auth_fixups'] = sum(auth_hist.values())
    stats['auth_rebase_fixups'] = sum(v for (k, _, _, _), v in auth_hist.items() if k == 'auth_rebase')
    stats['auth_bind_fixups'] = sum(v for (k, _, _, _), v in auth_hist.items() if k == 'auth_bind')
    stats['info_flags'] = info_flags

    if errors:
        shown = '\n  '.join(errors[:20])
        more = f'\n  ... and {len(errors) - 20} more error(s)' if len(errors) > 20 else ''
        obs = ', '.join(f'{role}: {desc} x{count}'
                        for (role, desc), count in observed.most_common())
        raise MachOError(
            f'ObjC arm64e PAC verification failed for {executable} '
            f'({len(errors)} error(s)):\n  {shown}{more}\nObserved field fixups: {obs}')

    print(
        f'[OK] ObjC arm64e PAC verification: {executable}\n'
        f'     __objc_imageinfo flags=0x{info_flags:x} (SignedClassRO)\n'
        f'     chained fixups={stats["chained_fixups"]} '
        f'(auth_rebase={stats["auth_rebase_fixups"]}, auth_bind={stats["auth_bind_fixups"]})\n'
        f'     classes={stats["classes_verified"]} metaclasses={stats["metaclasses_verified"]} '
        f'class isa/super/bits={stats["class.isa"]}/{stats["class.superclass"]}/'
        f'{stats["class.bits"]} (super_null={stats["class.superclass_null"]}), '
        f'metaclass isa/super/bits={stats["metaclass.isa"]}/{stats["metaclass.superclass"]}/'
        f'{stats["metaclass.bits"]} (super_null={stats["metaclass.superclass_null"]})\n'
        f'     class_ro baseMethods auth={stats["class_ro_baseMethods_auth"]}, '
        f'method lists={stats["method_lists"]} '
        f'(relative={stats["relative_methods"]}, nonrelative={stats["nonrelative_methods"]}, '
        f'auth IMPs={stats["authenticated_method_imps"]})', flush=True)
    return dict(stats)


def run(*args, **kwargs):
    cmd = [str(a) for a in args]
    print('+', ' '.join(cmd), flush=True)
    subprocess.run(cmd, check=True, **kwargs)


def read(*args):
    return subprocess.check_output([str(a) for a in args], text=True).strip()


def find_tool(name: str, fallback: str | None = None) -> str:
    p = shutil.which(name)
    if p:
        return p
    if fallback:
        p = shutil.which(fallback)
        if p:
            return p
    raise SystemExit(f'Missing required tool: {name}')


def resolve_tool(explicit: Path | None, env_name: str, name: str) -> str:
    if explicit is not None:
        return str(explicit.resolve())
    value = os.environ.get(env_name)
    if value:
        path = Path(value).expanduser()
        return str(path.resolve()) if path.exists() or os.sep in value else find_tool(value)
    if sys.platform == 'darwin' or shutil.which('xcrun'):
        try:
            return read('xcrun', '--find', name)
        except subprocess.CalledProcessError:
            pass
    return find_tool(name)


def resolve_sdk(explicit: Path | None) -> Path:
    if explicit is not None:
        return explicit.resolve()
    for env_name in ('NATIVEMETAL_SDK', 'MACOSX_SDK', 'SDKROOT'):
        value = os.environ.get(env_name)
        if value:
            return Path(value).expanduser().resolve()
    return Path(read('xcrun', '--sdk', 'macosx', '--show-sdk-path')).resolve()


def sign_bundle(executable: Path, ldid_arg: Path | None) -> str:
    if sys.platform == 'darwin':
        run('codesign', '--force', '--sign', '-', '--identifier', IDENTIFIER, str(executable))
        return ''
    ldid = str(ldid_arg.resolve()) if ldid_arg is not None else (
        os.environ.get('LDID') or find_tool('ldid'))
    run(ldid, '-S', f'-I{IDENTIFIER}', str(executable))
    result = subprocess.run([ldid, '-h', str(executable)], check=True,
                            capture_output=True, text=True)
    detail = result.stdout + result.stderr
    match = re.search(r'^CDHash=([0-9a-f]{40})$', detail, re.M)
    if not match:
        raise SystemExit(f'ldid did not report a CodeDirectory CDHash for {executable}')
    print(f'[OK] ldid signed {executable} (CDHash={match[1]})', flush=True)
    return match[1]


def verify_macho_bundle(executable: Path) -> None:
    header = executable.read_bytes()[:16]
    if len(header) < 16:
        raise SystemExit(f'Not a Mach-O file: {executable}')
    magic, cputype, subtype, filetype = struct.unpack_from('<IiiI', header, 0)
    if magic != 0xfeedfacf or cputype != 0x100000c or (subtype & 0xffffff) != 2 or filetype != 8:
        raise SystemExit(
            f'Expected arm64e MH_BUNDLE Mach-O at {executable}, got '
            f'magic=0x{magic:x} cpu=0x{cputype:x} subtype=0x{subtype:x} filetype={filetype}')


def main() -> None:
    ap = argparse.ArgumentParser(description='Build NativeAdrenoMetalV2.bundle for macOS')
    ap.add_argument('--source', type=Path, help='NativeMetal checkout directory')
    ap.add_argument('--mesa', type=Path, help='Pinned Mesa checkout directory')
    ap.add_argument('--mesa-build', type=Path, help='Mesa meson build directory')
    ap.add_argument('--output', type=Path, help='Output directory')
    ap.add_argument('--verify-existing', type=Path, default=None, metavar='EXECUTABLE',
                    help='Verify an existing arm64e bundle executable for ObjC ptrauth metadata and exit')
    ap.add_argument('--pac-rewriter', type=Path, default=Path(__file__).resolve().parent / 'rust-pac-rewrite.py')
    ap.add_argument('--sdk', type=Path, default=None,
                    help='macOS SDK path (default: NATIVEMETAL_SDK/MACOSX_SDK/SDKROOT or xcrun)')
    ap.add_argument('--cc', type=Path, default=None, help='Target clang executable override')
    ap.add_argument('--cxx', type=Path, default=None, help='Target clang++ executable override')
    ap.add_argument('--ar', type=Path, default=None, help='Target ar executable override')
    ap.add_argument('--strip', type=Path, default=None, help='Target strip executable override')
    ap.add_argument('--ldid', type=Path, default=None,
                    help='ldid executable for Linux ad-hoc signing (default: $LDID or PATH)')
    args = ap.parse_args()

    if args.verify_existing is not None:
        try:
            verify_macho_bundle(args.verify_existing)
            verify_objc_arm64e_ptrauth(args.verify_existing)
        except MachOError as exc:
            raise SystemExit(f'[FAIL] {exc}')
        return

    missing = [name for name in ('source', 'mesa', 'mesa_build', 'output')
               if getattr(args, name) is None]
    if missing:
        ap.error('missing required argument(s): ' + ', '.join('--' + m.replace('_', '-') for m in missing))

    source = args.source.resolve()
    mesa_src = args.mesa.resolve()
    mesa_build = args.mesa_build.resolve()
    output = args.output.resolve()
    pac_py = args.pac_rewriter.resolve()
    sdk = resolve_sdk(args.sdk)

    assert source.is_dir(), f'Missing NativeMetal source: {source}'
    assert mesa_src.is_dir(), f'Missing Mesa source: {mesa_src}'
    assert pac_py.is_file(), f'Missing PAC rewriter: {pac_py}'
    assert sdk.is_dir(), f'Missing macOS SDK: {sdk}'

    clang = resolve_tool(args.cc, 'NATIVEMETAL_CC', 'clang')
    clangxx = resolve_tool(args.cxx, 'NATIVEMETAL_CXX', 'clang++')
    ar = resolve_tool(args.ar, 'NATIVEMETAL_AR', 'ar')
    strip = resolve_tool(args.strip, 'NATIVEMETAL_STRIP', 'strip')
    objcopy = find_tool('llvm-objcopy')
    meson = find_tool('meson')
    ninja = find_tool('ninja')

    # 1. Ensure ir3_sched_set_tight_sy_cap hook is present in pinned Mesa
    sched_c = mesa_src / 'src/freedreno/ir3/ir3_sched.c'
    sc = sched_c.read_text(encoding='utf-8')
    if 'ir3_sched_set_tight_sy_cap' not in sc:
        hook = (
            'static _Thread_local int nm_tight_sy_cap = 0;\n'
            'void ir3_sched_set_tight_sy_cap(int cap);\n'
            'void ir3_sched_set_tight_sy_cap(int cap) { nm_tight_sy_cap = cap; }\n'
        )
        assert '#include "ir3.h"' in sc, 'ir3.h anchor missing in ir3_sched.c'
        sc = sc.replace('#include "ir3.h"', '#include "ir3.h"\n' + hook, 1)
        sched_c.write_text(sc, encoding='utf-8')
        print('Patched mesa src/freedreno/ir3/ir3_sched.c', flush=True)

    # 2. Configure & build 11 Mesa static libraries
    flags = ['-target', TARGET_TRIPLE, '-isysroot', str(sdk), '-fstack-protector-strong']
    cross = mesa_build.with_suffix('.cross')
    cross.parent.mkdir(parents=True, exist_ok=True)
    cross.write_text(
        f"[binaries]\nc = {clang!r}\ncpp = {clangxx!r}\nobjc = {clang!r}\n"
        f"ar = {ar!r}\nstrip = {strip!r}\npkg-config = '/usr/bin/false'\n"
        "[host_machine]\nsystem = 'darwin'\ncpu_family = 'aarch64'\ncpu = 'arm64'\nendian = 'little'\n"
        "[properties]\nneeds_exe_wrapper = true\n[built-in options]\n"
        f"c_args = {[*flags, '-D_DARWIN_C_SOURCE', '-DHAVE_DLFCN_H=1']!r}\n"
        f"cpp_args = {flags!r}\nobjc_args = {flags!r}\n"
        + ''.join(f"{lang}_link_args = {[*flags, '-Wl,-fixup_chains']!r}\n" for lang in ('c', 'cpp', 'objc')),
        encoding='utf-8',
    )
    if not (mesa_build / 'build.ninja').exists():
        run(
            meson, 'setup', mesa_build, mesa_src, '--wrap-mode=nodownload',
            '--cross-file', cross, '-Db_ndebug=true',
            '-Dgallium-drivers=', '-Dvulkan-drivers=freedreno', '-Dfreedreno-kmds=kgsl', '-Dtools=freedreno',
            '-Dplatforms=macos', '-Dglx=disabled', '-Degl=disabled', '-Dgbm=disabled',
            '-Dopengl=false', '-Dgles1=disabled', '-Dgles2=disabled', '-Dllvm=disabled',
            '-Dlibunwind=disabled', '-Dshared-glapi=disabled', '-Dxmlconfig=disabled',
            '-Dshader-cache=disabled', '-Dbuild-tests=false', '-Dvideo-codecs=', '-Dvulkan-layers=',
        )
    run(ninja, '-C', mesa_build, *(f'src/{name}' for name in MESA_LIBS))
    libs = [mesa_build / 'src' / name for name in MESA_LIBS]

    # 3. Compile NativeMetal C++ & ObjC++ sources
    output.mkdir(parents=True, exist_ok=True)
    bundle = output / f'{BUNDLE}.bundle'
    contents = bundle / 'Contents'
    macos_dir = contents / 'MacOS'
    res_dir = contents / 'Resources'
    macos_dir.mkdir(parents=True, exist_ok=True)
    res_dir.mkdir(parents=True, exist_ok=True)

    compiler = source / 'cpp/air-to-nir'
    pm4 = source / 'cpp/pm4-a740'
    frontend = source / 'objc' / BUNDLE
    target = ['-target', TARGET_TRIPLE]
    base = [*target, '-isysroot', str(sdk), '-O2', '-fstack-protector-strong']
    local_includes = [
        '-I', source / 'schema/include', '-I', compiler / 'include', '-I', pm4 / 'include',
        '-I', pm4 / 'third_party/mesa-registers/generated',
    ]
    mesa_includes = []
    for parent, paths in (
        (mesa_src, ('include', 'src', 'src/compiler', 'src/compiler/nir', 'src/freedreno',
                    'src/freedreno/common', 'src/freedreno/ir3')),
        (mesa_build, ('src', 'src/compiler', 'src/compiler/nir', 'src/freedreno/ir3', 'src/freedreno/isa')),
    ):
        for path in paths:
            mesa_includes.extend(('-isystem', parent / path))
    air_flags = [
        '-DNM_AIR_HAS_MESA=1', '-DNDEBUG', '-DUTIL_ARCH_LITTLE_ENDIAN=1', '-DUTIL_ARCH_BIG_ENDIAN=0',
        '-DHAVE_PTHREAD=1', '-DHAVE_TIMESPEC_GET=1', '-DHAVE_STRUCT_TIMESPEC=1', *mesa_includes,
    ]
    frontend_flags = ['-fobjc-arc', '-Wno-deprecated-declarations']
    files = [
        *((path, air_flags) for path in sorted((compiler / 'src').glob('*.cpp'))),
        *((path, []) for path in sorted((pm4 / 'src').glob('*.cpp'))),
        *((path, frontend_flags) for path in sorted(frontend.glob('*.mm'))),
        *((path, []) for path in sorted(frontend.glob('*.cpp'))),
    ]

    def compile_source(entry):
        path, fl = entry
        obj = output / f'{path.stem}.o'
        run(clangxx, *base, '-std=c++20', *local_includes, *fl, '-c', path, '-o', obj)
        return obj

    with ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 1)) as ex:
        objects = list(ex.map(compile_source, files))

    boundary = output / 'RustPacBoundary.o'
    run(clang, *base, '-std=c11', '-c', frontend / 'RustPacBoundary.c', '-o', boundary)

    # 4. Build Rust native-metal-v2-ffi staticlib for arm64e-apple-darwin
    target_dir = output / 'cargo'
    rust_env = dict(
        os.environ,
        RUSTC_BOOTSTRAP='1',
        MACOSX_DEPLOYMENT_TARGET='15.0',
        SDKROOT=str(sdk),
        CC_arm64e_apple_darwin=clang,
        CFLAGS_arm64e_apple_darwin=f'-target {TARGET_TRIPLE} -isysroot {sdk}',
        AR_arm64e_apple_darwin=ar,
    )
    run(
        'cargo', '-Z', 'build-std=std,panic_unwind', 'build', '--locked',
        '--target', 'arm64e-apple-darwin', '--target-dir', target_dir, '--release',
        '-p', 'native-metal-v2-ffi', cwd=source, env=rust_env,
    )
    raw_archive = target_dir / 'arm64e-apple-darwin/release/libnative_metal_v2_ffi.a'
    archive = output / 'libnative_metal_v2_ffi_pac.a'
    renames = [f'--redefine-sym=_{s}=_nmb_pac_{s.lstrip("_")}' for s in PAC_SYMBOLS]
    run(objcopy, *renames, raw_archive, archive)

    # 5. Link arm64e Mach-O bundle with native Apple ld
    executable = macos_dir / BUNDLE
    linkmap = output / f'{BUNDLE}.map'
    iogpu = ('-framework', 'IOGPU') if (sdk / 'System/Library/PrivateFrameworks/IOGPU.framework').exists() else ()
    run(
        clangxx, *target, '-isysroot', str(sdk), '-bundle',
        *objects, boundary, archive, *libs,
        '-Wl,-dead_strip', '-Wl,-fixup_chains', f'-Wl,-map,{linkmap}', '-lobjc', '-lz',
        '-F', sdk / 'System/Library/PrivateFrameworks',
        '-framework', 'Foundation', '-framework', 'Metal', '-framework', 'IOSurface',
        '-framework', 'IOKit', *iogpu, '-o', executable,
    )

    # 6. Rewrite Rust PAC indirect calls + strip + ad-hoc sign
    run(sys.executable, pac_py, executable, linkmap, archive.name)
    run(strip, '-x', executable)
    verify_macho_bundle(executable)
    try:
        patch_objc_imageinfo_signed_class_ro(executable)
        verify_objc_arm64e_ptrauth(executable)
    except MachOError as exc:
        raise SystemExit(f'[FAIL] {exc}')
    sign_bundle(executable, args.ldid)

    # 7. Bundle metadata
    pin = json.loads((source / 'manifests/mesa_pin.json').read_text(encoding='utf-8'))
    (contents / 'Info.plist').write_bytes(plistlib.dumps({
        'CFBundleIdentifier': IDENTIFIER,
        'CFBundleExecutable': BUNDLE,
        'CFBundlePackageType': 'BNDL',
        'CFBundleVersion': '1',
        'CFBundleShortVersionString': '1',
        'LSMinimumSystemVersion': '15.0',
        'NSPrincipalClass': 'NativeAdrenoMetalDevice',
    }))
    identity = {
        'native_metal_commit': read('git', '-C', source, 'rev-parse', 'HEAD'),
        'mesa_commit': pin['mesa_commit'],
        'chip_id': '0x43030b00',
        'target': TARGET_TRIPLE,
        'rust_toolchain': read('rustc', '--version'),
    }
    (res_dir / 'gpu-build.json').write_text(json.dumps(identity, indent=2) + '\n', encoding='utf-8')
    digest = hashlib.sha256(executable.read_bytes()).hexdigest()
    (output / f'{BUNDLE}.sha256').write_text(f'{digest}  {BUNDLE}.bundle/Contents/MacOS/{BUNDLE}\n', encoding='utf-8')
    print(f'\n[OK] Built {executable} ({executable.stat().st_size} B) sha256={digest}', flush=True)


if __name__ == '__main__':
    main()
