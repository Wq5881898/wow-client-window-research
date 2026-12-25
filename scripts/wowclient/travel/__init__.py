"""Unified travel package: Flight Master graph & overland transit executors (Stage R4-C)."""
from .flight_graph import (
    FlightLeg,
    execute_flight_plan,
    flight_node_for_zone,
    list_continent_flight_nodes,
    plan_flight,
    resolve_flight_node,
    same_continent,
)
from .overland import (
    VALID_TRANSIT_MODES,
    TransitPlan,
    TransitSegment,
    build_transit_segment,
    run_overland_transit,
    select_transit_mode,
)

__all__ = [
    'FlightLeg',
    'resolve_flight_node',
    'flight_node_for_zone',
    'list_continent_flight_nodes',
    'same_continent',
    'plan_flight',
    'execute_flight_plan',
    'VALID_TRANSIT_MODES',
    'TransitSegment',
    'TransitPlan',
    'select_transit_mode',
    'build_transit_segment',
    'run_overland_transit',
]
