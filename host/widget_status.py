"""Host-local observations for the standalone Tracker widget."""
import argparse
import json
import math
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
import time

ROW_RETENTION_SECONDS = 90
MAX_ROWS = 100
MAX_STATUS_BYTES = 256 * 1024
MAX_STATUS_AGE_SECONDS = 5
SCHEMA = 'ascent.tracker.sources.v1'
CLOCK_STATE = 'ascent.tracker.waiting-for-clock.v1'


class WidgetStatus:
    def __init__(self, path):
        self.path = Path(path)
        self.rows = {}

    def observe(self, source_id, label, protocol, now):
        if source_id not in self.rows and len(self.rows) >= MAX_ROWS:
            oldest = min(self.rows, key=lambda key: self.rows[key][0])
            del self.rows[oldest]
        self.rows[source_id] = (now, label[:128], protocol)

    def clear_protocol(self, protocol):
        for source_id, row in list(self.rows.items()):
            if row[2] == protocol:
                del self.rows[source_id]

    def document(self, now):
        rows = []
        for source_id, (seen, label, protocol) in list(self.rows.items()):
            age = now - seen
            if age >= ROW_RETENTION_SECONDS:
                del self.rows[source_id]
                continue
            rows.append({'id': source_id, 'name': label, 'protocol': protocol,
                         'last_seen_seconds': int(age)})
        rows.sort(key=lambda row: (row['last_seen_seconds'], row['id']))
        return {'schema': SCHEMA,
                'observed_at': time.time(), 'sources': rows}

    def publish(self, now, *, pipe_counts=None):
        temporary = None
        try:
            with NamedTemporaryFile(mode='w', encoding='utf-8', delete=False,
                                    dir=self.path.parent) as output:
                temporary = Path(output.name)
                document = self.document(now)
                if pipe_counts is not None:
                    document['ingress_pipe_snapshots'] = pipe_counts
                json.dump(document, output)
            os.replace(temporary, self.path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

def read_status(path, *, now=None):
    """Read an observation without presenting old rows as current."""
    unavailable = {'state': 'unavailable', 'sources': []}
    try:
        with Path(path).open('rb') as stream:
            data = stream.read(MAX_STATUS_BYTES + 1)
        if len(data) > MAX_STATUS_BYTES:
            return unavailable
        status = json.loads(data)
    except (OSError, ValueError, RecursionError):
        return unavailable
    if not isinstance(status, dict) or status.get('schema') not in (SCHEMA, CLOCK_STATE):
        return unavailable
    observed = status.get('observed_at')
    rows = status.get('sources')
    if (type(observed) not in (int, float) or abs(observed) > 1e12
            or not math.isfinite(observed)
            or (status['schema'] == SCHEMA and
                (not isinstance(rows, list) or len(rows) > MAX_ROWS))):
        return unavailable
    age = (time.time() if now is None else now) - observed
    if not 0 <= age <= MAX_STATUS_AGE_SECONDS:
        return {'state': 'stale', 'sources': []}
    if status['schema'] == CLOCK_STATE:
        return {'state': 'waiting_for_clock', 'sources': []}
    ids = set()
    sources = []
    for row in rows:
        if not isinstance(row, dict):
            return unavailable
        source_id = row.get('id')
        name = row.get('name')
        protocol = row.get('protocol')
        last_seen = row.get('last_seen_seconds')
        if (type(source_id) is not int or not 0 < source_id <= 0xffffffff
                or source_id in ids or not isinstance(name, str) or len(name) > 128
                or protocol not in ('cot', 'mav', 'crsf') or type(last_seen) is not int
                or not 0 <= last_seen < ROW_RETENTION_SECONDS):
            return unavailable
        ids.add(source_id)
        current_age = last_seen + int(age)
        if current_age < ROW_RETENTION_SECONDS:
            sources.append({'id': source_id, 'name': name, 'protocol': protocol,
                            'last_seen_seconds': current_age})
    result = {'state': 'observed', 'observed_at': observed, 'sources': sources}
    counts = status.get('ingress_pipe_snapshots')
    if (isinstance(counts, dict) and set(counts) == {'position', 'heartbeat'} and
            all(isinstance(group, dict) and set(group) == {'cot', 'crsf', 'mav'} and
                all(type(n) is int and n >= 0 for n in group.values()) for group in counts.values())):
        result['ingress_pipe_snapshots'] = counts
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Read the local Tracker source status')
    parser.add_argument('status_file', type=Path)
    print(json.dumps(read_status(parser.parse_args().status_file)))
