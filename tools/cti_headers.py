#!/usr/bin/env python3
"""Locate the configured kernel and camera headers in a CTI BSP extraction.

Print kernel directory, camera OOT directory and kernel release, one per line.
CTI 36.x uses linux-jammy/kernel-source + nvidia-oot; 39.x uses
linux-noble + nvidia-public. Never substitute headers from a generic build.
"""
import argparse
from pathlib import Path
import sys


def locate(root):
    root = Path(root).resolve()
    kernels = [p.parent for p in (root / 'cti-kdir/usr/src').rglob('Module.symvers')
               if all((p.parent / f).is_file() for f in (
                   'Makefile', '.config', 'include/config/kernel.release',
                   'include/generated/autoconf.h'))]
    oots = [p.parent for p in (root / 'cti-oot-headers/usr/src/nvidia').glob('*/Module.symvers')
            if (p.parent / 'include/media/tegracam_core.h').is_file()]
    if len(kernels) != 1 or len(oots) != 1:
        raise ValueError(f'Expected one configured kernel and one camera OOT header tree in {root}; '
                         f'found {len(kernels)} and {len(oots)}')
    release = (kernels[0] / 'include/config/kernel.release').read_text().strip()
    if not release or '/' in release or any(c.isspace() for c in release):
        raise ValueError('Invalid CTI kernel release')
    return kernels[0], oots[0], release


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory')
    args = parser.parse_args()
    try:
        print(*locate(args.directory), sep='\n')
    except (ValueError, OSError) as exc:
        print(f'CTI headers: {exc}', file=sys.stderr)
        sys.exit(1)
