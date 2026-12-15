"""Headless RF tracking policy. Callers own clocks, telemetry and transport."""
from dataclasses import dataclass
from enum import Enum
from math import asin, atan2, cos, degrees, isfinite, radians, sin, tan
from statistics import median


class Mode(Enum):
    GPS = "gps"
    RF = "rf"
    HYBRID = "hybrid"


@dataclass(frozen=True)
class Direction:
    az: float
    el: float


@dataclass(frozen=True)
class Profile:
    az_limits: tuple
    el_limits: tuple
    az_step: float
    el_step: float
    settle: float
    max_age: float
    timeout: float
    deadband: float
    samples: int = 5

    def __post_init__(self):
        values = (*self.az_limits, *self.el_limits, self.az_step, self.el_step,
                  self.settle, self.max_age, self.timeout, self.deadband)
        if not all(isfinite(value) for value in values):
            raise ValueError("Profile values must be finite")
        if not (0 < self.az_limits[1] - self.az_limits[0] < 180
                and -90 < self.el_limits[0] < self.el_limits[1] < 90
                and self.az_step > 0 and self.el_step > 0
                and self.settle > 0 and 0 < self.max_age < self.timeout
                and self.timeout > self.settle + self.max_age
                and self.deadband > 0 and type(self.samples) is int and self.samples >= 3):
            raise ValueError("Invalid tracking limits or measurement policy")

    def contains(self, direction):
        return (self.az_limits[0] <= direction.az <= self.az_limits[1]
                and self.el_limits[0] <= direction.el <= self.el_limits[1])


@dataclass(frozen=True)
class Sample:
    at: float
    quality: float
    epoch: str
    valid: bool = True


@dataclass(frozen=True)
class Command:
    sequence: int
    direction: Direction
    at: float


class StepTracker:
    """Compare center and settled probes; only an explicit arm starts a session."""

    def __init__(self, profile, *, diagonals=False):
        self.profile = profile
        self.diagonals = diagonals
        self.command = None
        self.mode = Mode.GPS
        self.reason = "gps"
        self.sequence = 0
        self.score = None
        self.improvement = None

    def arm(self, mode, reference, epoch, now):
        if mode is Mode.GPS:
            self.stop("gps")
            return None
        if (mode not in (Mode.RF, Mode.HYBRID) or not epoch
                or not isfinite(now) or not self.profile.contains(reference)):
            raise ValueError("Invalid reference, mode, time or RF configuration")
        self.mode = mode
        self.reference = reference
        self.center = reference
        self.epoch = epoch
        self.round = 0
        self.last_sample = float("-inf")
        self.last_now = now
        self.score = None
        self.improvement = None
        return self._start_round(now)

    def stop(self, reason="manual_override"):
        self.command = None
        self.reason = reason

    def _request(self, point, now):
        self.sequence += 1
        self.command = Command(self.sequence, point, now)
        self.values = []
        self.reason = "settling"
        return self.command

    def _start_round(self, now):
        p = self.profile
        moves = [(p.az_step, 0), (-p.az_step, 0), (0, p.el_step), (0, -p.el_step)]
        if self.diagonals:
            moves.extend((az, el) for az in (p.az_step, -p.az_step)
                         for el in (p.el_step, -p.el_step))
        if self.round % 2:
            moves.reverse()
        self.pending = []
        for az, el in moves:
            point = Direction(self.center.az + az, self.center.el + el)
            within_hybrid = (abs(point.az - self.reference.az) <= 2 * p.az_step
                             and abs(point.el - self.reference.el) <= 2 * p.el_step)
            if p.contains(point) and (self.mode is Mode.RF or within_hybrid):
                self.pending.append(point)
        self.pending.append(self.center)
        self.results = []
        return self._request(self.center, now)

    def advance(self, now, sample=None):
        """Return a new request, or None. A cleared command requires output inhibition."""
        if self.command is None:
            return None
        if not isfinite(now) or now < self.last_now:
            return self.stop("clock_invalid")
        self.last_now = now
        if sample is not None and sample.epoch != self.epoch:
            return self.stop("configuration_changed")
        if now - self.command.at >= self.profile.timeout:
            return self.stop("measurement_timeout")
        if sample is None:
            return None
        if not (sample.valid and isfinite(sample.quality)
                and self.command.at + self.profile.settle <= sample.at <= now
                and now - sample.at <= self.profile.max_age
                and sample.at > self.last_sample):
            self.reason = "sample_rejected"
            return None
        self.last_sample = sample.at
        self.values.append(sample.quality)
        self.reason = "sampling"
        if len(self.values) < self.profile.samples:
            return None
        self.score = median(self.values)
        self.results.append((self.command.direction, self.score))
        if self.pending:
            return self._request(self.pending.pop(0), now)
        first, last = self.results[0][1], self.results[-1][1]
        candidates = self.results[1:-1]
        self.improvement = None
        if candidates:
            point, score = max(candidates, key=lambda entry: entry[1])
            self.improvement = score - max(first, last)
            if abs(first - last) <= self.profile.deadband and self.improvement > self.profile.deadband:
                self.center = point
        else:
            self.stop("no_probe_within_limits")
            return None
        self.round += 1
        return self._start_round(now)


def virtual_position(home_lat, home_lon, home_msl, direction, range_m):
    """Offline candidate projection. Direction uses true bearing and degrees."""
    values = home_lat, home_lon, home_msl, direction.az, direction.el, range_m
    if (not all(isfinite(value) for value in values) or abs(home_lat) >= 90
            or abs(home_lon) > 180 or not -89 < direction.el < 89
            or not 10 < range_m <= 1000):
        raise ValueError("Invalid virtual target geometry")
    distance = range_m / 6371008.8
    lat = radians(home_lat)
    bearing = radians(direction.az % 360)
    target_lat = asin(sin(lat) * cos(distance) + cos(lat) * sin(distance) * cos(bearing))
    delta_lon = atan2(sin(bearing) * sin(distance) * cos(lat),
                      cos(distance) - sin(lat) * sin(target_lat))
    lon = (home_lon + degrees(delta_lon) + 180) % 360 - 180
    return degrees(target_lat), lon, home_msl + range_m * tan(radians(direction.el))
