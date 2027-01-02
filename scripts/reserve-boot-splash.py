#!/usr/bin/env python3
"""Set the board's splash reservation in each DTB in a boot-image DTB bundle."""
import argparse
from pathlib import Path
import struct
import subprocess
import tempfile
import tomllib


def patch_bundle(bundle, node):
    offset = 0
    updated = bytearray()
    with tempfile.TemporaryDirectory() as work:
        tree = Path(work) / 'variant.dtb'
        while offset < len(bundle):
            if len(bundle) - offset < 40:
                raise ValueError(f'Truncated DTB at byte {offset}')
            magic, size = struct.unpack_from('>II', bundle, offset)
            if magic != 0xD00DFEED or not 40 <= size <= len(bundle) - offset:
                raise ValueError(f'Invalid DTB at byte {offset}')
            tree.write_bytes(bundle[offset:offset + size])
            subprocess.run(['fdtput', '-p', '-c', tree, node['path']], check=True)
            for prop in node['props']:
                values = prop['value'] if isinstance(prop['value'], list) else [prop['value']]
                args = ['-t', prop['type'], tree, node['path'], prop['name']]
                subprocess.run(['fdtput', *args, *values], check=True)
                actual = subprocess.check_output(['fdtget', *args], text=True).strip()
                if prop['type'] == 'x':
                    matches = [int(word, 16) for word in actual.split()] == [int(word, 0) for word in values]
                else:
                    matches = actual == ' '.join(values)
                if not matches:
                    raise ValueError(f'{prop["name"]} failed readback at byte {offset}')
            updated.extend(tree.read_bytes())
            offset += size
    if not updated:
        raise ValueError('The boot DTB bundle is empty')
    return updated


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('board', type=Path)
    parser.add_argument('dtb', type=Path)
    args = parser.parse_args()
    with args.board.open('rb') as stream:
        board = tomllib.load(stream)
    node, = [node for node in board['bootimg']['dtb_node'] if node['path'] == '/reserved-memory/splash_region']
    args.dtb.write_bytes(patch_bundle(args.dtb.read_bytes(), node))


if __name__ == '__main__':
    main()
