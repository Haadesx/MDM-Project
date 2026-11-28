import unittest

import numpy as np
import pandas as pd

from scripts.run_graph_ablation import history_features


class HistoryFeaturesTest(unittest.TestCase):
    def test_cutoff_excludes_future_counts_and_keeps_recency(self):
        days = pd.date_range("2024-01-01", periods=91).strftime("%Y-%m-%d")
        counts = pd.DataFrame(0, index=days, columns=["active", "inactive"])
        counts.iloc[0, 0] = 2
        counts.iloc[88, 0] = 3
        counts.iloc[90] = 1000

        features, active = history_features(counts, days[89])

        np.testing.assert_allclose(features, [[np.log1p(3), np.log1p(5), 1], [0, 0, 90]])
        np.testing.assert_array_equal(active, [True, False])

    def test_missing_history_fails(self):
        counts = pd.DataFrame({"active": [1]}, index=["2024-01-01"])

        with self.assertRaisesRegex(ValueError, "Incomplete 90-day history"):
            history_features(counts, "2024-01-01")
