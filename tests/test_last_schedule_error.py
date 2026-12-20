import unittest
from datetime import datetime

from psa_car_controller.web.view.schedule_form import LAST_SAVE_ERROR, last_save_error, record_save_result

NOT_SENT = "Couldn't reach the car — schedules not sent."


class TestLastScheduleError(unittest.TestCase):
    def setUp(self):
        LAST_SAVE_ERROR.clear()

    def test_nothing_before_a_save(self):
        self.assertIsNone(last_save_error())

    def test_a_failed_save_is_kept_with_its_time(self):
        record_save_result(NOT_SENT, now=datetime(2026, 12, 20, 11, 46).timestamp())
        self.assertEqual(last_save_error(), ("Sun 20 Dec 11:46", NOT_SENT))

    def test_the_next_failure_replaces_it(self):
        record_save_result(NOT_SENT)
        record_save_result("The car didn't wake up, so the schedules weren't sent.")
        self.assertEqual(last_save_error()[1], "The car didn't wake up, so the schedules weren't sent.")

    def test_a_save_that_gets_through_clears_it(self):
        record_save_result(NOT_SENT)
        record_save_result(None)
        self.assertIsNone(last_save_error())


if __name__ == "__main__":
    unittest.main()
