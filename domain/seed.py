"""A trail patrol dispatch with two live schema generations and real survey units."""
import json
from pathlib import Path

from domain import advice, contracts, nightroster, online, samples, stops

AS_OF = "2030-10-10T20:00:00+08:00"
FILES = Path(__file__).resolve().parents[1] / "fixtures"

NIGHT_CORRIDOR = nightroster.NIGHT_CORRIDOR
NIGHT_SPACING_M = 45

BASIC = [
    {"field": "lighting_lux", "attribute": "light", "unit": "lux", "mandatory": True},
    {"field": "gradient_pct", "attribute": "slope", "unit": "%", "mandatory": True},
]
MOBILE = [
    {"field": "illumination_mlx", "attribute": "light", "unit": "millilux", "mandatory": True},
    {"field": "gradient_angle", "attribute": "slope", "unit": "degree", "mandatory": True},
]
WATER = {"field": "has_water", "attribute": "water", "unit": "boolean", "mandatory": False}


def fixture(name):
    return json.loads((FILES / name).read_text(encoding="utf-8"))


def contract(conn, version, mapping, approval):
    preview = contracts.draft(conn, {"version": version, "fields": mapping}, "operator")
    return contracts.publish(conn, {"version": version, "fingerprint": preview["fingerprint"],
                                    "approval": approval}, "admin")


def install_night_network(conn):
    """Register the twelve-segment corridor: twenty open stops per segment."""
    if conn.execute("SELECT 1 FROM night_segments WHERE corridor=? LIMIT 1", (NIGHT_CORRIDOR,)).fetchone():
        return {"corridor": NIGHT_CORRIDOR, "segments": nightroster.SEGMENT_COUNT,
                "stops": nightroster.SEGMENT_COUNT * nightroster.POSITIONS_PER_SEGMENT}
    for segment in range(1, nightroster.SEGMENT_COUNT + 1):
        base_chainage = segment * 1000
        for position in range(nightroster.POSITIONS_PER_SEGMENT):
            code = f"NB-K{segment:02d}-S{position:02d}"
            stops.register(conn, {
                "stop": code,
                "title": f"North bank kilometer {segment} warm bay {position}",
                "corridor": NIGHT_CORRIDOR,
                "at_m": base_chainage + position * NIGHT_SPACING_M,
                "off_path_m": 20,
                "reach": "both",
                "staff_dusk": position % 5 == 0,
                "water": position % 4 == 0,
            }, "admin")
            partner = position + (1 if position % 2 == 0 else -1)
            conn.execute(
                "INSERT INTO night_segments VALUES (?,?,?,?,?)",
                (NIGHT_CORRIDOR, segment, position, partner, code),
            )
    return {"corridor": NIGHT_CORRIDOR, "segments": nightroster.SEGMENT_COUNT,
            "stops": nightroster.SEGMENT_COUNT * nightroster.POSITIONS_PER_SEGMENT}


def seed(conn):
    if not conn.execute("SELECT 1 FROM feature_contracts WHERE major=1 AND minor=1").fetchone():
        for row in fixture("stops.json"):
            stops.register(conn, row, "admin")
        for row in fixture("devices.json"):
            samples.add_device(conn, row, "admin")
        for reading in fixture("survey-round.json"):
            samples.receive(conn, reading, "operator")
        contract(conn, "1.0", BASIC, "APP-ONE")
        contract(conn, "1.1", [*BASIC, WATER], "APP-WATER")
        contract(conn, "2.0", [*MOBILE, WATER], "APP-TWO")
    night_network = install_night_network(conn)
    return {"registered_corridor": "EAST-LEVEE", "initial_contracts": ["1.0", "1.1", "2.0"],
            "night_network": night_network}


def route(**overrides):
    return {
        "at_m": 1050, "corridor": "EAST-LEVEE", "direction": "outbound", "as_of": AS_OF,
        "version": "1.2", "require_water": True, **overrides,
    }


def close_case():
    return {"stop":"PINE-SLUICE", "revision":1, "action":"closed", "order":"RAMP-LOCK",
            "reason":"Gate hardware requires emergency replacement"}


def demo(conn):
    request = route()
    initial = advice.route_advice(conn, request, "viewer")
    mobile = online.fetch(conn, {"stop": "PINE-SLUICE", "version": "2.0", "as_of": AS_OF}, "viewer")
    unsupported = advice.route_advice(conn, {**request, "version": "3.0"}, "viewer")
    received = samples.receive(conn, fixture("bad-light.json"), "operator")
    degraded = advice.route_advice(conn, request, "viewer")
    stops.condition(conn, close_case(), "admin")
    after_stop = online.fetch(conn, {"stop": "PINE-SLUICE", "version": "2.0", "as_of": AS_OF}, "viewer")
    roster = nightroster.issue_roster(conn, {"shift": 1, "as_of": AS_OF}, "operator")
    closed_stop = roster["stops"][0]["stop"]
    stop_before = next(card for card in roster["stops"] if card["stop"] == closed_stop)
    target = stops.get(conn, closed_stop)
    stops.condition(conn, {"stop": closed_stop, "revision": target["condition_revision"], "action": "closed",
                           "order": "NIGHT-LOCK-01", "reason": "Night warm-up bay reported unsafe"}, "admin")
    retried = nightroster.issue_roster(conn, {"shift": 1, "as_of": AS_OF}, "operator")
    stop_after = next(card for card in retried["stops"] if card["stop"] == closed_stop)
    return {"baseline": initial, "major_two": mobile, "unsupported_fallback": unsupported,
            "dirty_packet": received, "after_dirty_packet": degraded, "closed_after_cache": after_stop,
            "night_roster": {"issued": roster, "closed_card_before": stop_before,
                             "retried_same_shift": retried, "closed_card_after": stop_after}}
