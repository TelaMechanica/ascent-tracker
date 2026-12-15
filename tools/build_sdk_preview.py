"""Build Tracker's declarative ASCENT Widget SDK 0.1 catalog package."""
import argparse
import hashlib
import json
from pathlib import Path
from zipfile import ZipFile, ZipInfo


def build(output):
    view = json.dumps({
        'type': 'text',
        'text': 'Tracker is a standalone widget. Open the standalone Tracker monitor to view its feed.',
    }, sort_keys=True).encode() + b'\n'
    manifest = {
        'schema': 'ascent.widget.v0',
        'id': 'tracker-preview',
        'version': '0.1.0',
        'sdk': '0.1',
        'display_name': 'ASCENT Tracker Preview',
        'capabilities': [],
        'files': {'view.json': hashlib.sha256(view).hexdigest()},
        'view': 'view.json',
    }
    with ZipFile(output, 'x') as archive:
        for name, payload in (
            ('widget.json', json.dumps(manifest, sort_keys=True).encode() + b'\n'),
            ('view.json', view),
        ):
            entry = ZipInfo(name, (2026, 1, 1, 0, 0, 0))
            entry.external_attr = 0o100644 << 16
            archive.writestr(entry, payload)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    build(parser.parse_args().output)
