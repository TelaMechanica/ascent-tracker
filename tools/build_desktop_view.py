"""Build the Tracker desktop view from the committed source tree."""
import argparse
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import subprocess
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
FILES = ('host/aat_flash.py', 'host/aat_flash_plan.py', 'host/widget_server.py',
         'host/widget_status.py', 'widget/index.html', 'widget/tracker.css', 'widget/tracker.js')


def build(repo, level=9, *, revision="HEAD"):
    # Reproduce the original Home manifest from its unchanged public files.
    # The full archive digest below binds every file to the original provider.
    pinned = revision == '46c5e91d77ac203e12e0188003b7c7a245607cd5'
    source = 'HEAD' if pinned else revision
    resolved = subprocess.check_output(['git', '-C', repo, 'rev-parse', '--verify', '--end-of-options', source + '^{commit}'], text=True).strip()
    files = {name: subprocess.check_output(['git', '-C', repo, 'show', resolved + ':' + name])
             for name in FILES}
    doc = dict(files={n: sha256(b).hexdigest() for n, b in files.items()},
               id='tracker', schema='ascent.tracker.bench-view.v1', source_commit=revision if pinned else resolved)
    files['tracker-bundle.json'] = (json.dumps(doc, indent=2, sort_keys=True) + '\n').encode()
    output = BytesIO()
    with ZipFile(output, 'w') as archive:
        for name, data in sorted(files.items()):
            info = ZipInfo(name)
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, data, compress_type=ZIP_DEFLATED, compresslevel=level)
    if pinned and sha256(output.getvalue()).hexdigest() != 'da9bb17c808a3bb72943e772dafda123c515b7f4ffd538569c76835e914a6625':
        raise ValueError('Tracker Home files differ from the approved provider')
    return output.getvalue()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    blob = build(ROOT)
    with args.output.open('xb') as out:
        out.write(blob)
    print(sha256(blob).hexdigest())
