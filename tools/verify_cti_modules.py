#!/usr/bin/env python3
"""Check AArch64 modules against the exact CTI kernel/framework symbol CRCs.

Ubuntu Noble's CTI kernel uses variable-length modversion entries, which older
host kmod versions cannot read with --dump-modversions. Read the ELF sections
directly and select the format from the supplied kernel's module.h.
"""
import argparse
from pathlib import Path
import re
import struct
import sys
from cti_headers import locate


def sections(path):
    data = Path(path).read_bytes()
    if data[:6] != b'\x7fELF\x02\x01' or struct.unpack_from('<H', data, 18)[0] != 183:
        raise ValueError(f'{path}: expected little-endian ELF64 AArch64 module')
    offset = struct.unpack_from('<Q', data, 40)[0]
    size, count, strings = struct.unpack_from('<HHH', data, 58)
    headers = [struct.unpack_from('<IIQQQQIIQQ', data, offset + i*size) for i in range(count)]
    table = headers[strings]
    names = data[table[4]:table[4]+table[5]]
    return {names[h[0]:].split(b'\0',1)[0].decode(): data[h[4]:h[4]+h[5]] for h in headers}


def versions(data, variable):
    offset = 0
    while offset < len(data):
        # A C string literal used by Noble's modpost adds a trailing NUL.
        if variable and not any(data[offset:]):
            break
        if variable:
            size, crc = struct.unpack_from('<II', data, offset)
            if size < 12 or size % 4 or offset + size > len(data):
                raise ValueError('Malformed variable-length __versions entry')
        else:
            size = 64
            if offset + size > len(data):
                raise ValueError('Truncated fixed-length __versions entry')
            crc = struct.unpack_from('<Q', data, offset)[0]
        name = data[offset+8:offset+size].split(b'\0',1)[0].decode()
        if not name:
            raise ValueError('Empty versioned symbol')
        yield name, crc
        offset += size


def verify(headers, modules):
    kernel, oot, release = locate(headers)
    symbols = {}
    for path in (kernel/'Module.symvers', oot/'Module.symvers'):
        for line in path.read_text().splitlines():
            fields = line.split()
            symbols[fields[1]] = int(fields[0],16)
    variable = bool(re.search(r'\bu32\s+next\s*;', (kernel/'include/linux/module.h').read_text()))
    results = []
    for module in modules:
        sec = sections(module)
        info = dict(item.split(b'=',1) for item in sec['.modinfo'].split(b'\0') if b'=' in item)
        magic = info.get(b'vermagic',b'').decode().split()
        if not magic or magic[0] != release or 'modversions' not in magic:
            raise ValueError(f'{module}: unexpected vermagic {magic}')
        imported = dict(versions(sec['__versions'], variable))
        if 'module_layout' not in imported:
            raise ValueError(f'{module}: missing module_layout version')
        for symbol, crc in imported.items():
            if crc != symbols.get(symbol):
                raise ValueError(f'{module}: CTI CRC mismatch or missing symbol: {symbol}')
        results.append(f'{Path(module).name}: {release}, {len(imported)} imported symbol CRCs match CTI')
    return results


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('headers')
    parser.add_argument('modules', nargs='+')
    args = parser.parse_args()
    try:
        print(*verify(args.headers, args.modules), sep='\n')
    except (ValueError, KeyError, OSError, struct.error) as exc:
        print(f'CTI ABI verification failed: {exc}', file=sys.stderr)
        sys.exit(1)
