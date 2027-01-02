#!/usr/bin/env python3
"""Cross-build UniXNU/AppleAuthStore for macOS on Linux.

Reuses the shared Ubuntu Darwin toolchain (macOS SDK + cctools-port + ldid) and
the AppleAuthStore build scripts adapted for the macOS 27.3 SDK.  On Linux:
  * ar/ranlib resolve to llvm-ar/llvm-ranlib (cctools ar expects a non-existent
    arm64-apple-darwin-ranlib helper in the cross toolchain);
  * codesign is a small shim over ldid using a 16 KiB CodeDirectory build for
    --pagesize 16384 (or the stock 4 KiB ldid for --pagesize 4096).  It emits
    device-runnable ad-hoc signatures: CS_ADHOC (flags=0x2) with a single
    SHA-256 CodeDirectory, matching macOS `codesign --sign -`, and drops
    restricted private entitlements that AMFI rejects on ad-hoc code;
  * xcrun maps the few SDK/tool lookups made by the upstream build scripts;
  * unixnu-anisetted is built as non-PAC arm64 (UniXNU's dyld crashes loading
    arm64e main executables), while the injected compat dylib stays arm64e.
"""
import argparse
import os
import plistlib
import shutil
import stat
import struct
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
CLANG_WRAPPER = HERE / 'nativemetal-clang'
ADAPTER = HERE / 'apple-auth-store-adapt.py'


def require_file(path: Path, label: str) -> Path:
    path = path.expanduser().resolve()
    if not path.is_file():
        raise SystemExit(f'{label} not found: {path}')
    return path


def require_dir(path: Path, label: str) -> Path:
    path = path.expanduser().resolve()
    if not path.is_dir():
        raise SystemExit(f'{label} not found: {path}')
    return path


def which(name: str, fallback: list[str]) -> Path:
    found = shutil.which(name)
    if found:
        return Path(found)
    for candidate in fallback:
        p = Path(candidate)
        if p.is_file():
            return p
    raise SystemExit(f'required host tool not found: {name}')


def install_executable(path: Path, text: str) -> None:
    path.write_text(text, encoding='utf-8')
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def make_shims(shim: Path, sdk: Path, cctools: Path, ldids: dict[int, Path]) -> dict[str, str]:
    if shim.exists():
        shutil.rmtree(shim)
    shim.mkdir(parents=True)
    for name in ('clang', 'clang++'):
        shutil.copy2(CLANG_WRAPPER, shim / name)
        (shim / name).chmod(0o755)
    llvm_ar = which('llvm-ar', ['/usr/bin/llvm-ar', '/usr/bin/llvm-ar-18', '/usr/bin/llvm-ar-19'])
    llvm_ranlib = which('llvm-ranlib', ['/usr/bin/llvm-ranlib', '/usr/bin/llvm-ranlib-18', '/usr/bin/llvm-ranlib-19'])
    os.symlink(llvm_ar, shim / 'ar')
    os.symlink(llvm_ranlib, shim / 'ranlib')
    for name in ('libtool', 'lipo', 'otool', 'strip'):
        tool = require_file(cctools / name, f'cctools {name}')
        os.symlink(tool, shim / name)

    cctools_s = str(cctools)
    sdk_s = str(sdk)
    xcrun = f'''#!/usr/bin/env python3
import os, sys
sdk = {sdk_s!r}
bindir = os.path.dirname(os.path.abspath(__file__))
cctools = {cctools_s!r}
args = sys.argv[1:]
i = 0
while i < len(args):
    a = args[i]
    if a in ('--sdk', '-sdk'):
        i += 2
        continue
    if a.startswith('--sdk=') or a.startswith('-sdk='):
        i += 1
        continue
    if a == '--show-sdk-path':
        print(sdk)
        sys.exit(0)
    if a == '--show-sdk-version':
        print('26.1')
        sys.exit(0)
    if a == '--find':
        if i + 1 >= len(args):
            sys.exit('xcrun --find needs a tool')
        t = args[i + 1]
        mapping = {{
            'clang': bindir + '/clang',
            'clang++': bindir + '/clang++',
            'ar': bindir + '/ar',
            'ranlib': bindir + '/ranlib',
            'libtool': cctools + '/libtool',
            'lipo': cctools + '/lipo',
            'otool': cctools + '/otool',
            'strip': cctools + '/strip',
            'codesign': bindir + '/codesign',
        }}
        if t in mapping:
            print(mapping[t])
            sys.exit(0)
        sys.exit(f'xcrun: unsupported --find tool {{t}}')
    break
if i >= len(args):
    sys.exit('xcrun: no tool given')
tool = args[i]
rest = args[i + 1:]
if tool in ('clang', 'clang++', 'codesign'):
    os.execv(bindir + '/' + tool, [bindir + '/' + tool, *rest])
if tool in ('ar', 'ranlib', 'libtool', 'lipo', 'otool', 'strip'):
    os.execv(cctools + '/' + tool if tool not in ('ar', 'ranlib') else bindir + '/' + tool,
             [bindir + '/' + tool, *rest])
sys.exit(f'xcrun: unsupported tool {{tool}}')
'''
    install_executable(shim / 'xcrun', xcrun)

    ld16 = str(ldids[16384])
    ld4 = str(ldids[4096])
    codesign = f'''#!/usr/bin/env python3
import os, plistlib, subprocess, sys, tempfile
LDID_16K = {ld16!r}
LDID_4K = {ld4!r}
RESTRICTED_PREFIXES = ('com.apple.private.', 'com.apple.rootless.')
RESTRICTED_KEYS = {{'platform-application', 'dynamic-codesigning'}}

def is_restricted(key):
    return key in RESTRICTED_KEYS or key.startswith(RESTRICTED_PREFIXES)

def filter_entitlements(path):
    try:
        with open(path, 'rb') as fh:
            data = plistlib.load(fh)
    except Exception as exc:
        sys.stderr.write('codesign: ignoring unreadable entitlements %s: %s\\n' % (path, exc))
        return None
    if not isinstance(data, dict):
        return None
    kept = {{k: v for k, v in data.items() if not is_restricted(k)}}
    if len(kept) == len(data):
        return path
    if not kept:
        sys.stderr.write('codesign: dropped restricted entitlements from %s\\n' % path)
        return None
    sys.stderr.write('codesign: stripped restricted entitlements from %s\\n' % path)
    fd, tmp = tempfile.mkstemp(prefix='codesign-entitlements-', suffix='.plist')
    with os.fdopen(fd, 'wb') as fh:
        plistlib.dump(kept, fh)
    return tmp

args = sys.argv[1:]
if not args:
    sys.exit('codesign: no arguments')

def ldid_for(pagesize):
    if pagesize in (None, '', '16384'):
        return LDID_16K
    if pagesize == '4096':
        return LDID_4K
    return None

if '--display' in args or '-d' in args:
    path = args[-1]
    r = subprocess.run([LDID_16K, '-h', path], capture_output=True, text=True)
    if r.returncode != 0:
        sys.stderr.write(r.stderr)
        sys.stderr.write(r.stdout)
        sys.exit(r.returncode)
    sys.stderr.write(r.stdout)
    sys.exit(0)
if '--verify' in args:
    path = args[-1]
    r = subprocess.run([LDID_16K, '-h', path], capture_output=True, text=True)
    if r.returncode != 0 or 'CDHash=' not in r.stdout:
        sys.stderr.write(r.stderr or r.stdout)
        sys.exit(1)
    sys.exit(0)

pagesize = None
identifier = None
entitlements = None
path = None
i = 0
while i < len(args):
    a = args[i]
    if a in ('--force', '-f'):
        i += 1
    elif a in ('--sign', '-s'):
        i += 2
    elif a == '--pagesize':
        pagesize = args[i + 1]
        i += 2
    elif a == '--identifier':
        identifier = args[i + 1]
        i += 2
    elif a == '--entitlements':
        entitlements = args[i + 1]
        i += 2
    elif a.startswith('-'):
        i += 1
    else:
        path = a
        i += 1
if not path:
    sys.exit('codesign: missing path')
ldid = ldid_for(pagesize)
if not ldid:
    sys.exit(f'codesign: unsupported pagesize {{pagesize}}')
original_entitlements = entitlements
if entitlements:
    entitlements = filter_entitlements(entitlements)
cmd = [ldid, '-Cadhoc', '-Hsha256']
if identifier:
    cmd.append('-I' + identifier)
cmd.append('-S' + entitlements if entitlements else '-S')
cmd.append(path)
try:
    subprocess.run(cmd, check=True)
finally:
    if entitlements and entitlements != original_entitlements:
        try:
            os.unlink(entitlements)
        except OSError:
            pass
'''
    install_executable(shim / 'codesign', codesign)
    return {'xcrun': str(shim / 'xcrun'), 'codesign': str(shim / 'codesign')}


CPU_TYPE_ARM64 = 0x0100000C
CPU_SUBTYPE_ARM64_ALL = 0
CPU_SUBTYPE_ARM64E = 2
CPU_SUBTYPE_MASK = 0x00FFFFFF
CS_ADHOC = 0x2
CS_HASH_SHA256 = 2

RESTRICTED_ENTITLEMENT_PREFIXES = ('com.apple.private.', 'com.apple.rootless.')
RESTRICTED_ENTITLEMENT_KEYS = frozenset({'platform-application', 'dynamic-codesigning'})


def is_restricted_entitlement(key: str) -> bool:
    return key in RESTRICTED_ENTITLEMENT_KEYS or key.startswith(RESTRICTED_ENTITLEMENT_PREFIXES)


def inspect_macho(binary: Path) -> dict:
    data = binary.read_bytes()
    if len(data) < 32:
        raise SystemExit(f'{binary}: too small for Mach-O')
    magic, cputype, cpusubtype = struct.unpack_from('<III', data, 0)
    if magic != 0xFEEDFACF:
        raise SystemExit(f'{binary}: expected thin 64-bit Mach-O (magic={magic:#x})')
    ncmds = struct.unpack_from('<I', data, 16)[0]
    off = 32
    code_directories: list[dict] = []
    entitlements: dict = {}
    found_signature = False
    for _ in range(ncmds):
        cmd, cmdsize = struct.unpack_from('<II', data, off)
        if cmd == 0x1D:  # LC_CODE_SIGNATURE
            found_signature = True
            dataoff, datasize = struct.unpack_from('<II', data, off + 8)
            blob = data[dataoff:dataoff + datasize]
            if len(blob) < 12 or struct.unpack_from('>I', blob, 0)[0] != 0xFADE0CC0:
                raise SystemExit(f'{binary}: malformed embedded signature superblob')
            count = struct.unpack_from('>I', blob, 8)[0]
            for i in range(count):
                typ, boff = struct.unpack_from('>II', blob, 12 + 8 * i)
                if boff + 8 > len(blob):
                    raise SystemExit(f'{binary}: signature blob index out of range')
                sub = blob[boff:]
                sub_magic, sub_length = struct.unpack_from('>II', sub, 0)
                if sub_length > len(sub):
                    raise SystemExit(f'{binary}: truncated signature blob')
                if sub_magic == 0xFADE0C02:  # CSMAGIC_CODEDIRECTORY
                    if sub_length < 44:
                        raise SystemExit(f'{binary}: truncated CodeDirectory')
                    version, flags = struct.unpack_from('>II', sub, 8)
                    code_directories.append({
                        'slot': typ,
                        'version': version,
                        'flags': flags,
                        'hash_size': sub[36],
                        'hash_type': sub[37],
                        'page_shift': sub[39],
                    })
                elif sub_magic == 0xFADE7171:  # CSMAGIC_EMBEDDED_ENTITLEMENTS
                    try:
                        parsed = plistlib.loads(sub[8:sub_length])
                    except Exception as exc:
                        raise SystemExit(f'{binary}: unreadable entitlements blob: {exc}')
                    if isinstance(parsed, dict):
                        entitlements.update(parsed)
            break
        off += cmdsize
    if not found_signature:
        raise SystemExit(f'{binary}: no LC_CODE_SIGNATURE')
    return {
        'cputype': cputype,
        'cpusubtype': cpusubtype,
        'code_directories': code_directories,
        'entitlements': entitlements,
    }


def validate_output(out: Path, expected_subtype: int, expected_shift: int, pagesize: int) -> None:
    info = inspect_macho(out)
    if info['cputype'] != CPU_TYPE_ARM64:
        raise SystemExit(f'{out}: unexpected CPU type {info["cputype"]:#x}')
    subtype = info['cpusubtype'] & CPU_SUBTYPE_MASK
    if subtype != expected_subtype:
        want = 'arm64e' if expected_subtype == CPU_SUBTYPE_ARM64E else 'arm64'
        got = 'arm64e' if subtype == CPU_SUBTYPE_ARM64E else f'{subtype:#x}'
        raise SystemExit(f'{out}: expected {want} (subtype={expected_subtype:#x}), got {got}')

    code_directories = info['code_directories']
    if not code_directories:
        raise SystemExit(f'{out}: signature has no CodeDirectory')
    shifts = sorted({cd['page_shift'] for cd in code_directories})
    if shifts != [expected_shift]:
        raise SystemExit(f'{out}: unexpected CodeDirectory page shift(s) {shifts} (expected {expected_shift})')
    for cd in code_directories:
        if cd['hash_type'] != CS_HASH_SHA256:
            raise SystemExit(
                f'{out}: CodeDirectory slot {cd["slot"]:#x} has hashType={cd["hash_type"]} '
                f'(expected SHA-256/{CS_HASH_SHA256})')
    primary = next((cd for cd in code_directories if cd['slot'] == 0), None)
    if primary is None:
        raise SystemExit(f'{out}: missing primary CodeDirectory (slot 0x0)')
    if not primary['flags'] & CS_ADHOC:
        raise SystemExit(f'{out}: primary CodeDirectory flags={primary["flags"]:#x} missing CS_ADHOC (0x2)')

    restricted = sorted(k for k in info['entitlements'] if is_restricted_entitlement(k))
    if restricted:
        raise SystemExit(f'{out}: restricted private entitlements present: {", ".join(restricted)}')
    print(f'[OK] {out} ({out.stat().st_size} bytes, subtype={subtype:#x}, pagesize={pagesize}, '
          f'flags={primary["flags"]:#x}, hashType={primary["hash_type"]}, '
          f'entitlements={len(info["entitlements"])})')


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--source', type=Path, required=True, help='AppleAuthStore checkout')
    ap.add_argument('--shim-bin', type=Path, required=True, help='Directory for Linux build shims')
    ap.add_argument('--sdk', type=Path, default=None, help='macOS SDK path (default $NATIVEMETAL_SDK)')
    ap.add_argument('--cctools', type=Path, default=None, help='cctools-port bin directory')
    ap.add_argument('--ldid-16k', type=Path, default=None, help='ldid built with PageShift_=0x0e')
    ap.add_argument('--ldid-4k', type=Path, default=None, help='stock ldid (PageShift_=0x0c)')
    ap.add_argument('--pagesize', type=int, default=16384, choices=(4096, 16384))
    args = ap.parse_args()

    source = require_dir(args.source, 'AppleAuthStore source')
    sdk = require_dir(args.sdk or Path(os.environ.get('NATIVEMETAL_SDK', '')), 'macOS SDK')
    if args.cctools:
        cctools = require_dir(args.cctools, 'cctools')
    else:
        prefix = os.environ.get('XNU_LINUX_PREFIX', '')
        cctools = require_dir(Path(prefix) / 'cctools/bin', 'cctools')
    ldid_16k = require_file(
        args.ldid_16k or Path(os.environ.get('APPLE_AUTH_STORE_LDID_16K', '')), 'ldid (16K)')
    ldid_4k = require_file(
        args.ldid_4k or Path(os.environ.get('APPLE_AUTH_STORE_LDID_4K', '')), 'ldid (4K)')
    require_file(CLANG_WRAPPER, 'nativemetal-clang wrapper')
    require_file(ADAPTER, 'AppleAuthStore adapter')

    original_path = os.environ.get('PATH', '')
    real_clang = which('clang', ['/usr/bin/clang'])
    real_clangxx = which('clang++', ['/usr/bin/clang++'])
    real_ld = require_file(cctools / 'ld', 'cctools ld')

    shim = args.shim_bin.expanduser().resolve()
    make_shims(shim, sdk, cctools, {16384: ldid_16k, 4096: ldid_4k})

    print(f'== adapting AppleAuthStore sources in {source}', flush=True)
    subprocess.run([sys.executable, str(ADAPTER), str(source)], check=True)

    build_dir = source / 'build'
    if build_dir.exists():
        shutil.rmtree(build_dir)

    env = os.environ.copy()
    env.update({
        'PATH': str(shim) + os.pathsep + original_path,
        'APPLE_AUTH_STORE_SDK': str(sdk),
        'APPLE_AUTH_STORE_CCTOOLS': str(cctools),
        'APPLE_AUTH_STORE_LDID_16K': str(ldid_16k),
        'APPLE_AUTH_STORE_LDID_4K': str(ldid_4k),
        'NATIVEMETAL_CLANG': str(real_clang),
        'NATIVEMETAL_CLANGXX': str(real_clangxx),
        'NATIVEMETAL_LD64': str(real_ld),
        'TARGET_PLATFORM': 'macos',
        'TARGET_PAGESIZE': str(args.pagesize),
    })

    commands = [
        [sys.executable, 'scripts/build-compat.py', '--output', 'build/compat',
         '--target', 'arm64e-apple-macos15.0', '--pagesize', str(args.pagesize)],
        [sys.executable, 'scripts/build-anisetted.py', '--output', 'build/bin/unixnu-anisetted',
         '--target', 'arm64-apple-macos15.0', '--pagesize', str(args.pagesize), '--sign'],
        [sys.executable, 'sapd/scripts/build-sapd.py', '--cache-dir', '.cache/unicorn-sapd',
         '--output', 'build/bin/unixnu-sapd', '--pagesize', str(args.pagesize), '--sign'],
    ]
    if (source / 'nacd/scripts/build-nacd.py').is_file():
        commands.append([
            sys.executable, 'nacd/scripts/build-nacd.py', '--unicorn-cache-dir', '.cache/unicorn-sapd',
            '--cache-dir', '.cache/nacd', '--output', 'build/bin/unixnu-nacd',
            '--pagesize', str(args.pagesize), '--sign',
        ])

    for cmd in commands:
        print('+', ' '.join(cmd), flush=True)
        subprocess.run(cmd, cwd=source, env=env, check=True)

    expected_shift = {16384: 14, 4096: 12}[args.pagesize]
    outputs = [
        (source / 'build/compat/lib/libunixnu_apple_auth_store.dylib', CPU_SUBTYPE_ARM64E),
        (source / 'build/bin/unixnu-anisetted', CPU_SUBTYPE_ARM64_ALL),
        (source / 'build/bin/unixnu-sapd', CPU_SUBTYPE_ARM64_ALL),
    ]
    if (source / 'build/bin/unixnu-nacd').is_file():
        outputs.append((source / 'build/bin/unixnu-nacd', CPU_SUBTYPE_ARM64_ALL))
    for out, subtype in outputs:
        if not out.is_file():
            raise SystemExit(f'missing build output: {out}')
        validate_output(out, subtype, expected_shift, args.pagesize)


if __name__ == '__main__':
    main()
