import unittest
from datetime import date
from types import SimpleNamespace

from cooperalink.domain import DataContractError
from scripts.run_post_release_pilot import (
    history_window,
    label_window,
    parse_origin,
    validate_activity,
    validate_prediction_panel,
)


class PostReleasePilotTest(unittest.TestCase):
    def test_exact_history_and_target_bounds(self):
        origin = parse_origin("2026-10-15")
        history = history_window(origin)
        labels = label_window(origin)

        self.assertEqual((history[0], history[-1], len(history)), (date(2026, 6, 19), origin, 119))
        self.assertEqual((labels[0], labels[-1], len(labels)), (date(2026, 10, 16), date(2026, 11, 14), 30))
        with self.assertRaises(DataContractError):
            parse_origin("2026-10-14")

    def test_prediction_receipt_cannot_omit_models(self):
        receipt = {"origin": "2026-10-15", "models": []}

        with self.assertRaisesRegex(DataContractError, "ten registered models"):
            validate_prediction_panel([], receipt, SimpleNamespace(pairs=(("CAN", "USA"),)))

    def test_activity_order_must_match_frozen_pairs(self):
        origin = "2026-10-15"
        pairs = (("CAN", "MEX"), ("CAN", "USA"))
        rows = [{"origin": origin, "country_a": a, "country_b": b, "active_last_30": False,
                 "recent_count30": 0} for a, b in reversed(pairs)]

        with self.assertRaisesRegex(DataContractError, "frozen pair order"):
            validate_activity(rows, {"origin": origin}, SimpleNamespace(pairs=pairs))
