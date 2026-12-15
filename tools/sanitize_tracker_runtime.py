"""Produce the offline candidate runtime without the external sitecustomize link."""
import argparse
import gzip
from hashlib import sha256
from pathlib import Path
import tarfile

SOURCE_SHA256 = 'ecdfb3c085c96ba6e342936bd0e6390629775bdbee67f2f3e3399ce2078525e3'
OUTPUT_SHA256 = 'de423650269f8539cd3322549f8238b9b9ac7a6b635c5953efb92904bac20a1b'
LINK = 'python/lib/python3.11/sitecustomize.py'


def sanitize(source, output):
    if sha256(source.read_bytes()).hexdigest() != SOURCE_SHA256:
        raise ValueError('Runtime source does not match the pinned archive')
    with tarfile.open(source, 'r:gz') as incoming, output.open('xb') as raw:
        with gzip.GzipFile(fileobj=raw, mode='wb', filename='', mtime=0) as compressed:
            with tarfile.open(fileobj=compressed, mode='w') as outgoing:
                removed = 0
                for member in incoming:
                    if member.name == LINK:
                        if not member.issym() or not member.linkname.startswith('/'):
                            raise ValueError('Unexpected sitecustomize entry')
                        removed += 1
                        continue
                    outgoing.addfile(member, incoming.extractfile(member) if member.isfile() else None)
                if removed != 1:
                    raise ValueError('Expected exactly one external sitecustomize link')
    if sha256(output.read_bytes()).hexdigest() != OUTPUT_SHA256:
        raise ValueError('Sanitized runtime differs from the pinned candidate')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    sanitize(args.source, args.output)
