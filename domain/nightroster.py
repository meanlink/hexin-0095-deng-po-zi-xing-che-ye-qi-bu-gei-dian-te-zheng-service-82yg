"""Deterministic night warm-up rosters over twelve kilometer segments.

Each segment holds twenty open stops ordered near to far and paired into ten
fixed partner ladders (positions 0-1, 2-3, ... 18-19). A shift warms twenty
different stops. The roster construction is pure arithmetic on the shift
number, so two keepers posting the same shift, or a retried receipt, always
observe the same stops while the stop register is unchanged.

Coverage is lexicographically optimal: every roster reaches all twelve
segments and completes eight partner pairs, leaving four segments with one
stop each. No alternative twenty-stop roster can cover more segments, and at
twelve segments none can complete more pairs, so every roster is Pareto
optimal for the segment-then-pair objectives. Over a 120-shift cycle each
stop is picked exactly ten times (eight as a pair member, twice alone) and
each partner ladder exactly eight times, giving every stop equal night duty.
"""
from domain import contracts, online, stops
from runtime.errors import BusinessError

NIGHT_CORRIDOR = "NORTH-BANK"
SEGMENT_COUNT = 12
POSITIONS_PER_SEGMENT = 20
ROSTER_SIZE = 20
PAIR_SEGMENTS = 8
SINGLE_SEGMENTS = 4
PAIRS_PER_ROSTER = 8
CYCLE_SHIFTS = SEGMENT_COUNT * POSITIONS_PER_SEGMENT // 2


def roster_plan(shift):
    """Pure roster geometry for a shift number; no database access."""
    n = shift - 1
    pairs, singles = [], []
    for slot in range(PAIR_SEGMENTS):
        segment = (n + slot) % SEGMENT_COUNT + 1
        near = 2 * ((n + slot // 2) % (POSITIONS_PER_SEGMENT // 2))
        pairs.append((segment, near, near + 1))
    for slot in range(SINGLE_SEGMENTS):
        # The four segments immediately after the paired window, so the
        # twelve segment indices stay disjoint and every shift covers all 12.
        segment = (n + PAIR_SEGMENTS + slot) % SEGMENT_COUNT + 1
        position = (2 * (n % (POSITIONS_PER_SEGMENT // 2)) + slot) % POSITIONS_PER_SEGMENT
        singles.append((segment, position))
    plan = {"pairs": pairs, "singles": singles}
    assert_optimal(plan)
    return plan


def assert_optimal(plan):
    pairs, singles = plan["pairs"], plan["singles"]
    if len(pairs) != PAIRS_PER_ROSTER or len(singles) != SINGLE_SEGMENTS:
        raise RuntimeError("Night roster must carry eight pairs and four singles")
    covered = [segment for segment, _, _ in pairs] + [segment for segment, _ in singles]
    if len(set(covered)) != SEGMENT_COUNT:
        raise RuntimeError("Night roster must cover all twelve kilometer segments")
    for segment, near, far in pairs:
        if far != near + 1 or near % 2:
            raise RuntimeError("Partner pairs must be adjacent near-to-far ladder mates")
    identities = {*((segment, near) for segment, near, _ in pairs),
                  *((segment, far) for segment, _, far in pairs),
                  *singles}
    if len(identities) != ROSTER_SIZE:
        raise RuntimeError("Night roster stops must be distinct")


def network(conn, corridor):
    """Map (segment, position) to the registered stop row."""
    rows = conn.execute(
        """SELECT n.segment_index, n.position, n.stop AS code, s.*
           FROM night_segments n JOIN trail_stops s ON s.code=n.stop
           WHERE n.corridor=? ORDER BY n.segment_index, n.position""",
        (corridor,),
    ).fetchall()
    if not rows:
        raise BusinessError("Night roster network is not registered for this corridor", 404,
                            code="unknown_night_network")
    return {(row["segment_index"], row["position"]): dict(row) for row in rows}


def live_generations(conn):
    """The two newest published contract generations share one roster."""
    rows = conn.execute(
        """SELECT major, MAX(minor) AS minor FROM feature_contracts
           WHERE state='published' GROUP BY major ORDER BY major DESC LIMIT 2""",
    ).fetchall()
    return [contracts.detail(conn, (row["major"], row["minor"])) for row in reversed(rows)]


def issue_roster(conn, data, role):
    shift = stops.integer(data.get("shift"), "shift", 1, 1_000_000_000)
    corridor = stops.ref(data.get("corridor", NIGHT_CORRIDOR), "corridor")
    at = stops.clock(data)
    plan = roster_plan(shift)
    grid = network(conn, corridor)
    schemas = live_generations(conn)
    summary = {schema["version"]: {"hit": 0, "miss": 0, "bypass": 0} for schema in schemas}
    cards = []
    for segment, near, far in plan["pairs"]:
        cards.append(_card(conn, grid, segment, near, far, schemas, at, summary))
        cards.append(_card(conn, grid, segment, far, near, schemas, at, summary))
    for segment, position in plan["singles"]:
        cards.append(_card(conn, grid, segment, position, None, schemas, at, summary))
    cards.sort(key=lambda card: (card["segment"], card["position"]))
    return {
        "corridor": corridor,
        "shift": shift,
        "as_of": stops.iso(at),
        "segments_covered": SEGMENT_COUNT,
        "complete_pairs": PAIRS_PER_ROSTER,
        "generations": [schema["version"] for schema in schemas],
        "stops": cards,
        "summary": summary,
    }


def _card(conn, grid, segment, position, partner_position, schemas, at, summary):
    station = grid[(segment, position)]
    partner = None if partner_position is None else grid[(segment, partner_position)]["code"]
    clients = {}
    for schema in schemas:
        # Read through the shared projection: a closure is served as an
        # immediate bypass and never returns previously warmed features.
        record = online.load(conn, station, schema, at)
        clients[schema["version"]] = {
            "served_version": record["served_version"], "quality": record["quality"],
            "flags": record["flags"], "cache": record["cache"],
        }
        summary[schema["version"]][record["cache"]] += 1
    return {"stop": station["code"], "segment": segment, "position": position, "partner": partner,
            "chainage_m": station["chainage_m"], "access": online.active_state(station), "clients": clients}
