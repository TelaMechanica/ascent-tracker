"""Build the MAX HF/WF station with optional Front Panel Manager handoff."""
import argparse
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

import build_desktop_view as home
import build_station_settings as settings
import build_station_widget as station
import build_tracker_receiver as native
import build_tracker_widget as widget


def build(inputs, revision):
    commit = widget.git('rev-parse', '--verify', '--end-of-options', revision + '^{commit}').decode().strip()
    with TemporaryDirectory() as directory:
        root = Path(directory)
        native.build(root / 'tracker-ingress', commit, 'aarch64-linux-gnu-gcc')
        settings.build(root / 'settings.tgz', inputs, commit)
        runtime = (inputs / 'tracker-runtime-sanitized.tgz').read_bytes()
        ingress = (root / 'tracker-ingress').read_bytes()
        for (name, digest), blob in zip(widget.candidate_assets(commit), (runtime, ingress), strict=True):
            if sha256(blob).hexdigest() != digest:
                raise ValueError(name)
        grid = (inputs / 'egm96_15.gtx').read_bytes()
        if sha256(grid).hexdigest() != 'c02a6eb70a7a78efebe5adf3ade626eb75390e170bb8b3f36136a2c28f5326a0':
            raise ValueError('Unexpected grid')
        names = ['receiver/S99ztracker', 'receiver/uart-session']
        names.extend(f'host/{name}.py' for name in (
            'bridge', 'cot_xml', 'egm96_grid', 'receiver_ingress', 'tak_identity', 'widget_status'))
        files = {name: widget.git('show', f'{commit}:{name}') for name in names}
        view = home.build(home.ROOT, revision=station.DESKTOP)
        return station.assemble('0.2.3-dev.1', commit, view, {
            'tracker-max-payload.tgz': widget.max_payload(runtime, ingress, files, grid),
            'settings.tgz': (root / 'settings.tgz').read_bytes(),
        }, True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('inputs', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('revision')
    args = parser.parse_args()
    package = build(args.inputs, args.revision)
    with args.output.open('xb') as stream:
        stream.write(package)
    print(sha256(package).hexdigest())
