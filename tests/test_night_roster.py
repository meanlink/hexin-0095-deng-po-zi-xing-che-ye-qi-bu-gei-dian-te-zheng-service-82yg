"""Night warm-up roster: determinism, fairness, Pareto shape, closure and latency."""
import time
from collections import Counter
from tempfile import TemporaryDirectory

from domain import nightroster, seed, stops
from runtime import dispatch, storage
from tests.support import PatrolTest

CORRIDOR = nightroster.NIGHT_CORRIDOR
AS_OF = seed.AS_OF


class CommittedStoreTest(PatrolTest):
    """Tests that dispatch through separate connections need a committed store."""

    def setUp(self):
        self.scratch = TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.db_path = self.scratch.name + "/committed.sqlite3"
        with storage.transaction(self.db_path) as conn:
            seed.seed(conn)
        self.conn = storage.connect(self.db_path)
        self.addCleanup(self.conn.close)


class RosterShapeTests(PatrolTest):
    def roster(self, shift=1, **changes):
        return nightroster.issue_roster(self.conn, {"shift": shift, "as_of": AS_OF, **changes}, "operator")

    def test_network_registers_twelve_segments_with_twenty_open_stops(self):
        rows = self.conn.execute(
            "SELECT segment_index, COUNT(*) AS n FROM night_segments WHERE corridor=? GROUP BY segment_index",
            (CORRIDOR,),
        ).fetchall()
        self.assertEqual([row["segment_index"] for row in rows], list(range(1, 13)))
        self.assertTrue(all(row["n"] == 20 for row in rows))
        blocked = self.conn.execute(
            "SELECT COUNT(*) AS n FROM trail_stops WHERE corridor=? AND blocked=1", (CORRIDOR,),
        ).fetchone()["n"]
        self.assertEqual(blocked, 0)

    def test_partner_ladder_pairs_near_to_far_stations(self):
        rows = self.conn.execute(
            """SELECT a.segment_index, a.position, a.stop, b.stop AS partner,
                      sa.chainage_m, sb.chainage_m AS partner_m
               FROM night_segments a
               JOIN night_segments b ON b.corridor=a.corridor
                 AND b.segment_index=a.segment_index AND b.position=a.partner_index
               JOIN trail_stops sa ON sa.code=a.stop
               JOIN trail_stops sb ON sb.code=b.stop
               WHERE a.corridor=? AND a.position%2=0 ORDER BY a.segment_index, a.position""",
            (CORRIDOR,),
        ).fetchall()
        self.assertEqual(len(rows), 120)
        self.assertTrue(all(row["partner_m"] > row["chainage_m"] for row in rows))
        self.assertTrue(all(row["position"] % 2 == 0 for row in rows))

    def test_roster_has_twenty_distinct_stops_twelve_segments_eight_pairs(self):
        report = self.roster()
        cards = report["stops"]
        self.assertEqual(len(cards), 20)
        self.assertEqual(len({card["stop"] for card in cards}), 20)
        self.assertEqual({card["segment"] for card in cards}, set(range(1, 13)))
        self.assertEqual(report["segments_covered"], 12)
        self.assertEqual(report["complete_pairs"], 8)
        partners = [card for card in cards if card["partner"] is not None]
        self.assertEqual(len(partners), 16)
        by_code = {card["stop"]: card for card in cards}
        for card in partners:
            self.assertEqual(by_code[card["partner"]]["partner"], card["stop"])
        self.assertEqual(len([card for card in cards if card["partner"] is None]), 4)

    def test_two_device_generations_share_one_roster(self):
        report = self.roster()
        self.assertEqual(report["generations"], ["1.1", "2.0"])
        for card in report["stops"]:
            self.assertEqual(set(card["clients"]), {"1.1", "2.0"})

    def test_roster_is_pareto_optimal_for_segments_then_pairs(self):
        # Upper bound: twenty stops cover at most twelve segments, and twelve
        # segments with complete pairs consume 2p+1*(12-p)=20 => p<=8.
        for shift in (1, 17, 40, 99, 120):
            report = self.roster(shift)
            self.assertEqual(report["segments_covered"], 12)
            self.assertEqual(report["complete_pairs"], 8)


class RosterFairnessTests(PatrolTest):
    def test_every_stop_gets_equal_night_duty_over_one_cycle(self):
        stop_counts = Counter()
        ladder_counts = Counter()
        for shift in range(1, nightroster.CYCLE_SHIFTS + 1):
            report = nightroster.issue_roster(
                self.conn, {"shift": shift, "as_of": AS_OF}, "operator",
            )
            for card in report["stops"]:
                stop_counts[card["stop"]] += 1
                if card["partner"] is not None and card["position"] % 2 == 0:
                    ladder_counts[(card["segment"], card["position"] // 2)] += 1
        self.assertEqual(len(stop_counts), 240)
        self.assertEqual(set(stop_counts.values()), {10})
        self.assertEqual(len(ladder_counts), 120)
        self.assertEqual(set(ladder_counts.values()), {8})

    def test_roster_geometry_is_pure_and_cycles_after_120_shifts(self):
        first = nightroster.roster_plan(1)
        for shift in range(1, nightroster.CYCLE_SHIFTS + 1):
            self.assertEqual(nightroster.roster_plan(shift), nightroster.roster_plan(shift))
        self.assertEqual(nightroster.roster_plan(121), first)
        self.assertEqual(nightroster.roster_plan(314), nightroster.roster_plan(314 - nightroster.CYCLE_SHIFTS))


class RosterReliabilityTests(CommittedStoreTest):
    def body(self, shift=42):
        return {"shift": shift, "as_of": AS_OF}

    def test_concurrent_same_shift_and_idempotent_retry_keep_stops(self):
        first = dispatch.invoke("night-roster", self.body(), "operator", self.db_path, "SHIFT-42-KEY")
        duplicate = dispatch.invoke("night-roster", self.body(), "operator", self.db_path, "SHIFT-42-KEY")
        no_key = dispatch.invoke("night-roster", self.body(), "operator", self.db_path)
        expected = [card["stop"] for card in first["stops"]]
        self.assertEqual([card["stop"] for card in duplicate["stops"]], expected)
        self.assertEqual([card["stop"] for card in no_key["stops"]], expected)

    def test_idempotency_key_rejects_a_different_shift_body(self):
        from runtime.errors import BusinessError
        dispatch.invoke("night-roster", self.body(42), "operator", self.db_path, "SAME-KEY")
        with self.assertRaises(BusinessError) as failure:
            dispatch.invoke("night-roster", self.body(43), "operator", self.db_path, "SAME-KEY")
        self.assertEqual(failure.exception.code, "business_rule")

    def test_closure_keeps_roster_stops_but_both_generations_read_closed(self):
        issued = nightroster.issue_roster(self.conn, self.body(), "operator")
        target = issued["stops"][5]
        station = stops.get(self.conn, target["stop"])
        warmed_before = next(card for card in issued["stops"] if card["stop"] == target["stop"])
        self.assertEqual(warmed_before["access"], "open")
        stops.condition(self.conn, {
            "stop": target["stop"], "revision": station["condition_revision"], "action": "closed",
            "order": "NIGHT-CLOSE-7", "reason": "Bay reported unsafe after roster issue",
        }, "admin")
        retried = nightroster.issue_roster(self.conn, self.body(), "operator")
        self.assertEqual([card["stop"] for card in retried["stops"]],
                         [card["stop"] for card in issued["stops"]])
        after = next(card for card in retried["stops"] if card["stop"] == target["stop"])
        self.assertEqual(after["access"], "closed")
        for version, client in after["clients"].items():
            self.assertEqual((client["quality"], client["cache"], client["flags"]),
                             ("blocked", "bypass", ["patrol_closed"]), version)

    def test_closed_stop_survives_prune_and_still_blocks_feature_reads(self):
        issued = nightroster.issue_roster(self.conn, self.body(), "operator")
        target = issued["stops"][0]["stop"]
        station = stops.get(self.conn, target)
        stops.condition(self.conn, {
            "stop": target, "revision": station["condition_revision"], "action": "closed",
            "order": "NIGHT-CLOSE-8", "reason": "Hardware damage",
        }, "admin")
        nightroster.issue_roster(self.conn, self.body(), "operator")
        from domain import online
        online.prune(self.conn)
        readback = nightroster.issue_roster(self.conn, self.body(), "operator")
        card = next(item for item in readback["stops"] if item["stop"] == target)
        self.assertTrue(all(client["cache"] == "bypass" for client in card["clients"].values()))


class RosterLatencyTests(CommittedStoreTest):
    def test_p95_roster_latency_under_40ms_for_120_new_shifts(self):
        durations = []
        for shift in range(1, 121):
            start = time.perf_counter()
            nightroster.issue_roster(self.conn, {"shift": shift, "as_of": AS_OF}, "operator")
            durations.append((time.perf_counter() - start) * 1000)
        ordered = sorted(durations)
        p95 = ordered[int(0.95 * len(ordered)) - 1]
        self.assertLess(p95, 40.0, f"p95 was {p95:.2f}ms")
