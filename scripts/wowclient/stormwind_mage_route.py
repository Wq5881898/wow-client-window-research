"""User-recorded Wizard's Sanctum route, in map-0 world yards."""

import math

from .navigation import project_segment

# Point 22 is an indoor observation, not a walkable segment from point 21.
RAMP_POINTS = (
    (-9008.353, 850.8928, 105.90451),
    (-9015.495, 860.3699, 108.849014),
    (-9018.822, 870.5287, 110.660065),
    (-9016.31, 881.0478, 112.47885),
    (-9010.304, 887.87555, 114.05813),
    (-8999.142, 890.6684, 115.99068),
    (-8989.565, 887.6756, 117.81408),
    (-8984.198, 882.162, 119.320244),
    (-8980.679, 875.47107, 120.99652),
    (-8981.352, 869.0804, 122.503365),
    (-8983.899, 864.34393, 123.8968),
    (-8987.89, 861.8923, 125.21265),
    (-8992.918, 860.0817, 126.918655),
    (-8999.209, 862.74854, 129.46501),
    (-9004.821, 867.2515, 129.69247),
    (-9013.068, 869.695, 130.31108),
    (-9012.049, 875.70056, 133.46124),
    (-9006.537, 877.08203, 136.5636),
    (-9001.881, 872.7193, 140.24779),
    (-9006.365, 867.00354, 144.26573),
    (-9013.823, 871.3493, 148.61647),
)
INDOOR_POINT = (-9017.01, 885.55365, 29.621292)

# User-recorded Trade District ground -> Gryphon Tower 3-switchback stairs -> Dungar Longdrink (2026-12-14).
GRYPHON_TOWER_ROUTE_WORLD = (
    (-8831.76, 557.93),  # Trade District ramp foot
    (-8835.79, 547.62),  # Switchback 1 (SE)
    (-8843.85, 532.34),
    (-8849.40, 524.58),
    (-8851.87, 525.87),  # Landing 1
    (-8854.70, 531.50),  # Switchback 2 (SW)
    (-8858.36, 537.17),  # Landing 2
    (-8864.10, 534.28),  # Switchback 3 (SE up top stairs)
    (-8866.40, 533.14),  # Top landing
    (-8863.94, 526.70),  # Turn NE into Gryphon Roost archway
    (-8850.00, 508.00),  # Mid wooden roost floor
    (-8839.00, 494.00),  # Beside Dungar Longdrink (-8835.8, 490.1, Z=109.7)
)

# Local 3.3.5 WorldMapArea.dbc row 301, map 0, area 1519.
NORTH, SOUTH = -7995.8330078125, -9154.166015625
WEST, EAST = 1722.9166259765625, -14.583333015441895


def stormwind_world_xy(state):
    return (NORTH + state['pos_y'] * (SOUTH - NORTH),
            WEST + state['pos_x'] * (EAST - WEST))


def ramp_segment(from_point, to_point):
    """Return fixed heading and endpoints for adjacent exterior points (one-based, forward or reverse)."""
    if not (1 <= from_point <= len(RAMP_POINTS) and 1 <= to_point <= len(RAMP_POINTS)) or abs(from_point - to_point) != 1:
        raise ValueError('invalid exterior ramp leg')
    start = RAMP_POINTS[from_point - 1][:2]
    end = RAMP_POINTS[to_point - 1][:2]
    return start, end, math.atan2(end[1] - start[1], end[0] - start[0]) % math.tau


def ramp_leg(point_number):
    """Return the fixed heading and endpoints for point N -> N+1 (one-based)."""
    return ramp_segment(point_number, point_number + 1)


def ramp_segment_progress(state, from_point, to_point):
    """Return along-track, lateral, and segment length in yards; no floor inference."""
    start, end, _ = ramp_segment(from_point, to_point)
    return project_segment(stormwind_world_xy(state), start, end)


def ramp_progress(state, point_number):
    """Return along-track, lateral, and segment length in yards; no floor inference."""
    return ramp_segment_progress(state, point_number, point_number + 1)
