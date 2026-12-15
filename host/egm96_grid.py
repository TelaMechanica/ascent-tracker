"""Read a local big-endian GTX geoid grid without network access."""
import hashlib
import math
import mmap
import os
import struct


class GeoidGrid:
    def __init__(self, path, expected_sha256=None):
        with open(path, 'rb') as source:
            size = os.fstat(source.fileno()).st_size
            if size < 40 or size > 100_000_000:
                raise ValueError('invalid GTX grid size')
            self.data = mmap.mmap(source.fileno(), 0, access=mmap.ACCESS_READ)
        try:
            if expected_sha256 and hashlib.sha256(self.data).hexdigest() != expected_sha256:
                raise ValueError('geoid grid checksum mismatch')
            self.lat0, self.lon0, self.dlat, self.dlon, self.rows, self.cols = struct.unpack_from('>4d2i', self.data)
            if (not all(math.isfinite(x) for x in (self.lat0, self.lon0, self.dlat, self.dlon))
                or self.dlat <= 0 or self.dlon <= 0 or self.rows < 2 or self.cols < 2
                or self.lat0 < -90 or self.lat0 + (self.rows - 1) * self.dlat > 90
                or not math.isclose(self.dlon * self.cols, 360, abs_tol=1e-8)
                or size != 40 + self.rows * self.cols * 4):
                raise ValueError('invalid GTX grid geometry')
        except Exception:
            self.data.close()
            raise

    def offset(self, lat, lon):
        if not math.isfinite(lat) or not math.isfinite(lon) or not -90 <= lat <= 90 or not -180 <= lon <= 180:
            raise ValueError('invalid geoid coordinate')
        row = (lat - self.lat0) / self.dlat
        if row < 0 or row > self.rows - 1:
            raise ValueError('coordinate outside geoid grid')
        col = ((lon - self.lon0) % 360) / self.dlon
        i = min(int(row), self.rows - 2)
        j = int(col) % self.cols
        y, x = row - i, col - int(col)
        values = [struct.unpack_from('>f', self.data, 40 + (r * self.cols + k) * 4)[0]
                  for r, k in ((i, j), (i, (j + 1) % self.cols),
                               (i + 1, j), (i + 1, (j + 1) % self.cols))]
        if not all(math.isfinite(v) and abs(v) < 1000 for v in values):
            raise ValueError('invalid geoid grid value')
        a, b, c, d = values
        return (a * (1-x) + b*x) * (1-y) + (c*(1-x) + d*x)*y
