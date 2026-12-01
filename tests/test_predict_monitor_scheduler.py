import sys
import threading
import time
import types
import unittest

from services.predict_monitor_scheduler import run_predict_monitor_for_die


class PredictMonitorSchedulerTests(unittest.TestCase):
    def test_batched_parts_both_run(self):
        calls = []
        fake_predictor = types.ModuleType("services.predictor")

        def predictions(die, part_id=None):
            calls.append(("prediction", part_id))
            time.sleep(0.1)
            return [0.0] * 6

        def monitor_data(die):
            calls.append(("monitor", die))

        fake_predictor.predictions = predictions
        fake_predictor.monitor_data = monitor_data
        original = sys.modules.get("services.predictor")
        sys.modules["services.predictor"] = fake_predictor

        try:
            results = {}

            def run(part_id):
                results[part_id] = run_predict_monitor_for_die(
                    "TEST_BATCH_DIE", part_id, trigger="test"
                )

            threads = [
                threading.Thread(target=run, args=("TEST_PART_1",)),
                threading.Thread(target=run, args=("TEST_PART_2",)),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)

            self.assertEqual(results["TEST_PART_1"]["status"], "ok")
            self.assertEqual(results["TEST_PART_2"]["status"], "ok")
            self.assertIn(("prediction", "TEST_PART_1"), calls)
            self.assertIn(("prediction", "TEST_PART_2"), calls)
        finally:
            if original is None:
                sys.modules.pop("services.predictor", None)
            else:
                sys.modules["services.predictor"] = original


if __name__ == "__main__":
    unittest.main()
