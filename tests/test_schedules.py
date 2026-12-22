import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from paho.mqtt.client import MQTTMessage

from psa_car_controller.common.utils import RateLimitException, same_preconditioning_programs
from psa_car_controller.psa.RemoteClient import (CAR_ON_TRUST_S, MQTT_EVENT_TOPIC, MQTT_RESP_TOPIC, PRECOND_ACK_WAIT_S,
                                                 PRECOND_NONE, PRECOND_STATUS_SLACK_S, SCHEDULE_CAR_ON,
                                                 SCHEDULE_CONFIRMED, SCHEDULE_FAILED, SCHEDULE_NOT_WOKEN,
                                                 SCHEDULE_WAITING, SCHEDULE_WAKING, WAKEUP_WAIT_S, RemoteClient)
from psa_car_controller.psa.connected_car_api import Vehicles
from psa_car_controller.psa.constants import DEFAULT_PRECONDITIONING_PROGRAM
from psa_car_controller.web.view.schedule_form import HOUR_OPTIONS, minute_options, programs_from_form

OFF = {"day": [0] * 7, "hour": 34, "minute": 0, "on": 0}
WEEKDAYS_7_15 = {"day": [1, 1, 1, 1, 1, 0, 0], "hour": 7, "minute": 15, "on": 1}
CAR_PROGRAMS = {"program1": WEEKDAYS_7_15, "program2": OFF, "program3": OFF, "program4": OFF}


def remote_client(programs_file=None):
    account_info = MagicMock()
    account_info.realm = ""
    client = RemoteClient(account_info, Vehicles, None, None)
    if programs_file:
        client.keep_programs_in(programs_file)
    client.publish = MagicMock(return_value=True)
    # wakeup's rate limit is shared by every client, so tests use a stand-in that publishes like it
    client.wakeup = MagicMock(side_effect=lambda vin: client.publish("wakeup"))
    return client


def sent_schedules(client):
    return [call.args[0].req_parameters["programs"] for call in client.publish.call_args_list
            if call.args[0] != "wakeup"]


def event_with_programs(vin, programs):
    msg = MQTTMessage(topic=MQTT_EVENT_TOPIC.encode("utf-8"))
    msg.payload = json.dumps({"vin": vin, "charging_state": {}, "precond_state": {"programs": programs}}).encode()
    return msg


def reply(vin, return_code, request="ThermalPrecond", **extra):
    msg = MQTTMessage(topic=(MQTT_RESP_TOPIC + "cid/" + request).encode("utf-8"))
    msg.payload = json.dumps(dict({"vin": vin, "return_code": return_code}, **extra)).encode()
    return msg


def process_message(vin, correlation_id, request="ThermalPrecond"):
    """How the server acknowledges a request within seconds, without a return_code."""
    msg = MQTTMessage(topic=(MQTT_RESP_TOPIC + "cid/" + request + "/ProcessManagement").encode("utf-8"))
    msg.payload = json.dumps({"vin": vin, "correlation_id": correlation_id, "process_code": "900"}).encode()
    return msg


def car_on_refusal(vin, request="ThermalPrecond"):
    """How the car refused every request while it was switched on, on 2026-10-16."""
    return reply(vin, "500", request, resp_data={"error": 4})


def event_with_ignition(vin, sev_state, minutes_ago=0):
    return car_event(vin, minutes_ago, sev_state=sev_state)


def car_event(vin, minutes_ago=0, **fields):
    msg = MQTTMessage(topic=MQTT_EVENT_TOPIC.encode("utf-8"))
    date = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    msg.payload = json.dumps(dict({"vin": vin, "date": date.strftime("%Y-%m-%dT%H:%M:%SZ"), "charging_state": {},
                                   "precond_state": {}}, **fields)).encode()
    return msg


class TestCarSignal(unittest.TestCase):

    def setUp(self):
        self.client = remote_client()

    def test_the_latest_events_signal_is_kept(self):
        # GIVEN the car reported a signal of 2, then 4
        self.client._on_mqtt_message(None, None, car_event("VIN", minutes_ago=30, signal_quality=2))
        self.client._on_mqtt_message(None, None, car_event("VIN", minutes_ago=5, signal_quality=4))
        # THEN the later one is shown, with the car's time for it
        seen_at, quality = self.client.last_signal("VIN")
        self.assertEqual(quality, 4)
        self.assertAlmostEqual(seen_at, time.time() - 5 * 60, delta=60)

    def test_an_older_event_arriving_late_doesnt_count(self):
        self.client._on_mqtt_message(None, None, car_event("VIN", minutes_ago=5, signal_quality=4))
        self.client._on_mqtt_message(None, None, car_event("VIN", minutes_ago=300, signal_quality=1))
        self.assertEqual(self.client.last_signal("VIN")[1], 4)

    def test_nothing_before_the_car_reports_one(self):
        self.assertIsNone(self.client.last_signal("VIN"))
        self.client._on_mqtt_message(None, None, car_event("VIN"))
        self.assertIsNone(self.client.last_signal("VIN"))


class TestScheduleForm(unittest.TestCase):

    def test_hour_choices(self):
        self.assertEqual(HOUR_OPTIONS[0], {"label": "Not set", "value": ""})
        self.assertEqual([o["label"] for o in HOUR_OPTIONS[1:]], [f"{h:02d}" for h in range(24)])

    def test_minutes_every_ten(self):
        self.assertEqual([o["value"] for o in minute_options(0)], ["0", "10", "20", "30", "40", "50"])
        self.assertEqual(minute_options(30)[0], {"label": "00", "value": "0"})

    def test_the_cars_own_minute_is_kept(self):
        # GIVEN the car has a schedule at :15, set elsewhere
        # THEN :15 is offered and kept in order, so loading the page and saving doesn't move it
        self.assertEqual([o["label"] for o in minute_options(15)], ["00", "10", "15", "20", "30", "40", "50"])

    def test_dropdown_values_arrive_as_text(self):
        programs, problem = programs_from_form([True, False, False, False], ["7", "", "", ""], ["10", "0", "0", "0"],
                                               [[0, 1, 2, 3, 4], [], [], []])
        self.assertIsNone(problem)
        self.assertEqual(programs["program1"], {"day": [1, 1, 1, 1, 1, 0, 0], "hour": 7, "minute": 10, "on": 1})
        self.assertEqual(programs["program2"], OFF)

    def test_weekday_and_weekend_schedules(self):
        programs, problem = programs_from_form([True, True, False, False], [7, 9, None, None], [15, None, None, None],
                                               [[0, 1, 2, 3, 4], [5, 6], [], []])
        self.assertIsNone(problem)
        self.assertEqual(programs["program1"], WEEKDAYS_7_15)
        self.assertEqual(programs["program2"], {"day": [0, 0, 0, 0, 0, 1, 1], "hour": 9, "minute": 0, "on": 1})
        self.assertEqual(programs["program3"], OFF)

    def test_numbers_typed_as_text(self):
        programs, problem = programs_from_form([True, False, False, False], ["7", None, None, None],
                                               ["15", None, None, None], [[0, 1, 2, 3, 4], [], [], []])
        self.assertIsNone(problem)
        self.assertEqual(programs["program1"], WEEKDAYS_7_15)

    def test_disabled_schedule_can_keep_its_time_and_days(self):
        programs, problem = programs_from_form([False] * 4, [7, None, None, None], [15, None, None, None],
                                               [[0], [], [], []])
        self.assertIsNone(problem)
        self.assertEqual(programs["program1"], {"day": [1, 0, 0, 0, 0, 0, 0], "hour": 7, "minute": 15, "on": 0})

    def test_enabled_without_an_hour_is_refused(self):
        # GIVEN schedule 2 switched on with days but no hour, which the car would never run
        programs, problem = programs_from_form([False, True, False, False], [None] * 4, [None] * 4,
                                               [[], [0], [], []])
        # THEN nothing is sent and the page says what to fix
        self.assertIsNone(programs)
        self.assertEqual(problem, "Schedule 2 is enabled but has no hour.")

    def test_enabled_without_days_is_refused(self):
        programs, problem = programs_from_form([True, False, False, False], [7, None, None, None], [0] * 4,
                                               [[], [], [], []])
        self.assertIsNone(programs)
        self.assertEqual(problem, "Schedule 1 is enabled but has no days.")

    def test_out_of_range_time_is_refused(self):
        programs, problem = programs_from_form([True, False, False, False], [24, None, None, None], [0] * 4,
                                               [[0], [], [], []])
        self.assertIsNone(programs)
        self.assertEqual(problem, "Hours must be 0–23 and minutes 0–59.")


class TestSameSchedules(unittest.TestCase):
    """Decides whether Save is needed: the page's schedules against the ones the car reported."""

    def test_the_same_schedules_match(self):
        self.assertTrue(same_preconditioning_programs(CAR_PROGRAMS, json.loads(json.dumps(CAR_PROGRAMS))))

    def test_the_minute_of_an_unset_schedule_is_ignored(self):
        # GIVEN the car keeps minute 7 on a schedule with no hour, while the page shows and sends 00
        car = dict(CAR_PROGRAMS, program4=DEFAULT_PRECONDITIONING_PROGRAM["program4"])
        # THEN they still match, so Save isn't offered for a change that isn't one
        self.assertEqual(car["program4"]["minute"], 7)
        self.assertTrue(same_preconditioning_programs(CAR_PROGRAMS, car))

    def test_a_different_time_day_or_switch_differs(self):
        for change in ({"hour": 8}, {"minute": 20}, {"day": [1, 1, 1, 1, 1, 1, 0]}, {"on": 0}):
            with self.subTest(change=change):
                changed = dict(CAR_PROGRAMS, program1=dict(WEEKDAYS_7_15, **change))
                self.assertFalse(same_preconditioning_programs(changed, CAR_PROGRAMS))

    def test_nothing_reported_never_matches(self):
        # Before the car has reported, Save stays available
        self.assertFalse(same_preconditioning_programs(CAR_PROGRAMS, None))


class TestKeptSchedules(unittest.TestCase):

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.file = os.path.join(self.folder.name, "precond_programs.json")

    def tearDown(self):
        self.folder.cleanup()

    def test_schedules_from_the_car_survive_a_restart(self):
        # GIVEN the car sent its schedules before the app restarted
        remote_client(self.file)._on_mqtt_message(None, None, event_with_programs("VIN", CAR_PROGRAMS))

        # WHEN the app starts again and preconditioning is turned on before the car sends anything
        client = remote_client(self.file)
        client.car_heard["VIN"] = time.time()  # awake, so the command goes straight away
        client.preconditioning("VIN", True)

        # THEN the car's schedules are sent back with it, not empty ones that would wipe them
        self.assertTrue(client.has_preconditioning_program("VIN"))
        self.assertEqual(client.get_preconditioning_program("VIN"), CAR_PROGRAMS)
        sent = client.publish.call_args[0][0]
        self.assertEqual(sent.req_parameters["programs"], CAR_PROGRAMS)

    def test_a_save_is_kept_only_once_the_car_reports_it(self):
        client = remote_client(self.file)
        client.set_preconditioning_program("VIN", CAR_PROGRAMS)
        self.assertFalse(remote_client(self.file).has_preconditioning_program("VIN"))
        client._on_mqtt_message(None, None, event_with_programs("VIN", CAR_PROGRAMS))
        self.assertEqual(remote_client(self.file).get_preconditioning_program("VIN"), CAR_PROGRAMS)

    def test_schedules_that_never_reached_the_car_are_not_kept(self):
        client = remote_client(self.file)
        client.publish.return_value = False
        self.assertFalse(client.set_preconditioning_program("VIN", CAR_PROGRAMS))
        self.assertFalse(remote_client(self.file).has_preconditioning_program("VIN"))

    def test_unknown_schedules_fall_back_to_the_default(self):
        client = remote_client(self.file)
        self.assertFalse(client.has_preconditioning_program("VIN"))
        self.assertEqual(client.get_preconditioning_program("VIN"), DEFAULT_PRECONDITIONING_PROGRAM)

    def test_unreadable_file_is_ignored(self):
        with open(self.file, "w", encoding="utf-8") as file:
            file.write('{"VIN": {"program1": "broken"}}')
        self.assertFalse(remote_client(self.file).has_preconditioning_program("VIN"))

    def test_what_the_car_reported_survives_a_restart(self):
        remote_client(self.file)._on_mqtt_message(None, None, event_with_programs("VIN", CAR_PROGRAMS))
        self.assertEqual(remote_client(self.file).reported_preconditioning_program("VIN"), CAR_PROGRAMS)

    def test_a_save_the_car_never_reported_is_not_what_the_car_has(self):
        # GIVEN the car reported its schedules, then a save went out while it was asleep, as on 2026-11-27
        remote_client(self.file)._on_mqtt_message(None, None, event_with_programs("VIN", CAR_PROGRAMS))
        saved = dict(CAR_PROGRAMS, program4={"day": [0, 0, 0, 0, 1, 0, 0], "hour": 17, "minute": 0, "on": 1})
        remote_client(self.file).set_preconditioning_program("VIN", saved)
        # THEN after a restart both still have the car's, not the save it never took
        client = remote_client(self.file)
        self.assertEqual(client.get_preconditioning_program("VIN"), CAR_PROGRAMS)
        self.assertEqual(client.reported_preconditioning_program("VIN"), CAR_PROGRAMS)

    def test_the_car_report_replaces_an_unconfirmed_save_kept_by_an_earlier_version(self):
        remote_client(self.file)._on_mqtt_message(None, None, event_with_programs("VIN", CAR_PROGRAMS))
        saved = dict(CAR_PROGRAMS, program4={"day": [0, 0, 0, 0, 1, 0, 0], "hour": 17, "minute": 0, "on": 1})
        with open(self.file, "w", encoding="utf-8") as file:
            json.dump({"VIN": saved}, file)
        self.assertEqual(remote_client(self.file).get_preconditioning_program("VIN"), CAR_PROGRAMS)

    def test_a_kept_report_does_not_confirm_a_later_save(self):
        remote_client(self.file)._on_mqtt_message(None, None, event_with_programs("VIN", CAR_PROGRAMS))
        client = remote_client(self.file)
        client.car_heard["VIN"] = time.time()
        sent_at = time.time()
        client.set_preconditioning_program("VIN", CAR_PROGRAMS)
        self.assertEqual(client.schedule_delivery("VIN", CAR_PROGRAMS, sent_at), SCHEDULE_WAITING)

    def test_no_file_without_a_file_name(self):
        remote_client()._on_mqtt_message(None, None, event_with_programs("VIN", CAR_PROGRAMS))
        self.assertFalse(os.path.exists(self.file))


class TestScheduleDelivery(unittest.TestCase):

    def setUp(self):
        self.client = remote_client()
        self.client._refresh_remote_token = MagicMock(return_value=True)
        self.client.car_heard["VIN"] = time.time()  # awake, so the schedules go straight away
        self.sent_at = time.time()
        self.client.set_preconditioning_program("VIN", CAR_PROGRAMS)

    def test_waiting_until_the_car_answers(self):
        self.assertEqual(self.client.schedule_delivery("VIN", CAR_PROGRAMS, self.sent_at), SCHEDULE_WAITING)

    def test_confirmed_when_the_car_reports_the_new_schedules(self):
        # GIVEN the car accepted the request and then reported its schedules, as at 11:58 on 2026-10-15
        self.client._on_mqtt_message(None, None, reply("VIN", "0"))
        self.client._on_mqtt_message(None, None, event_with_programs("VIN", CAR_PROGRAMS))
        # THEN the save is confirmed
        self.assertEqual(self.client.schedule_delivery("VIN", CAR_PROGRAMS, self.sent_at), SCHEDULE_CONFIRMED)

    def test_confirmed_when_the_car_keeps_its_own_minute_on_an_unset_schedule(self):
        car = dict(CAR_PROGRAMS, program2=dict(OFF, minute=7))
        self.client._on_mqtt_message(None, None, event_with_programs("VIN", car))
        self.assertEqual(self.client.schedule_delivery("VIN", CAR_PROGRAMS, self.sent_at), SCHEDULE_CONFIRMED)

    def test_reported_schedules_are_only_what_the_car_sent(self):
        # Saving isn't a report: the page compares against the car's own word
        self.assertIsNone(self.client.reported_preconditioning_program("VIN"))
        self.client._on_mqtt_message(None, None, event_with_programs("VIN", CAR_PROGRAMS))
        self.assertEqual(self.client.reported_preconditioning_program("VIN"), CAR_PROGRAMS)

    def test_accepted_but_not_reported_yet_is_still_waiting(self):
        self.client._on_mqtt_message(None, None, reply("VIN", "0"))
        self.assertEqual(self.client.schedule_delivery("VIN", CAR_PROGRAMS, self.sent_at), SCHEDULE_WAITING)

    def test_old_schedules_from_the_car_are_not_a_confirmation(self):
        old = dict(CAR_PROGRAMS, program1=OFF)
        self.client._on_mqtt_message(None, None, event_with_programs("VIN", old))
        self.assertEqual(self.client.schedule_delivery("VIN", CAR_PROGRAMS, self.sent_at), SCHEDULE_WAITING)

    def test_a_report_from_before_the_save_is_not_a_confirmation(self):
        self.client._on_mqtt_message(None, None, event_with_programs("VIN", CAR_PROGRAMS))
        later = time.time() + 1
        self.assertEqual(self.client.schedule_delivery("VIN", CAR_PROGRAMS, later), SCHEDULE_WAITING)

    def test_an_error_from_the_car_fails(self):
        self.client._on_mqtt_message(None, None, reply("VIN", "300"))
        self.assertEqual(self.client.schedule_delivery("VIN", CAR_PROGRAMS, self.sent_at), SCHEDULE_FAILED)

    def test_an_expired_token_answer_is_retried_not_failed(self):
        # "400" means the token had expired: the request is sent again, so keep waiting
        self.client._on_mqtt_message(None, None, reply("VIN", "400"))
        self.assertEqual(self.client.schedule_delivery("VIN", CAR_PROGRAMS, self.sent_at), SCHEDULE_WAITING)

    def test_errors_for_other_requests_are_ignored(self):
        self.client._on_mqtt_message(None, None, reply("VIN", "502", request="VehCharge/state"))
        self.assertEqual(self.client.schedule_delivery("VIN", CAR_PROGRAMS, self.sent_at), SCHEDULE_WAITING)

    def test_refused_because_the_car_is_switched_on(self):
        self.client._on_mqtt_message(None, None, car_on_refusal("VIN"))
        self.assertEqual(self.client.schedule_delivery("VIN", CAR_PROGRAMS, self.sent_at), SCHEDULE_CAR_ON)

    def test_another_500_is_just_a_failure(self):
        self.client._on_mqtt_message(None, None, reply("VIN", "500", resp_data={"error": 7}))
        self.assertEqual(self.client.schedule_delivery("VIN", CAR_PROGRAMS, self.sent_at), SCHEDULE_FAILED)


class InlineThread:
    """Runs a thread's work straight away, so a test sees what it sent."""

    def __init__(self, target, args, daemon):  # pylint: disable=unused-argument
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)


class HeldTimer:
    """Keeps a timer's work in held for the test to run, instead of running it after a delay."""
    held = []

    def __init__(self, interval, function, args):
        self.interval, self.function, self.args = interval, function, args
        self.daemon = False

    def start(self):
        HeldTimer.held.append(self)

    @classmethod
    def run_all(cls):
        timers, cls.held = cls.held, []
        for timer in timers:
            timer.function(*timer.args)


@patch("psa_car_controller.psa.RemoteClient.threading.Timer", HeldTimer)
@patch("psa_car_controller.psa.RemoteClient.threading.Thread", InlineThread)
class TestWakeBeforeSending(unittest.TestCase):
    """From midday on 2026-10-15 every schedule sent to the sleeping car timed out, while a wakeup still woke it."""

    def setUp(self):
        HeldTimer.held = []
        self.client = remote_client()
        self.sent_at = time.time()

    def not_answered(self):
        self.client._on_mqtt_message(None, None, reply("VIN", "300", request="VehCharge/state"))

    def test_a_sleeping_car_is_woken_first(self):
        # WHEN schedules are saved for a car that hasn't been heard from
        self.assertTrue(self.client.set_preconditioning_program("VIN", CAR_PROGRAMS))
        # THEN it's woken, and the schedules wait for it
        self.client.wakeup.assert_called_once_with("VIN")
        self.assertEqual(sent_schedules(self.client), [])
        self.assertEqual(self.client.schedule_delivery("VIN", CAR_PROGRAMS, self.sent_at), SCHEDULE_WAKING)

    def test_the_schedules_go_once_the_car_answers_the_wakeup(self):
        self.client.set_preconditioning_program("VIN", CAR_PROGRAMS)
        self.client._on_mqtt_message(None, None, reply("VIN", "0", request="VehCharge/state"))
        self.assertEqual(sent_schedules(self.client), [CAR_PROGRAMS])
        self.assertEqual(self.client.schedule_delivery("VIN", CAR_PROGRAMS, self.sent_at), SCHEDULE_WAITING)

    def test_the_schedules_wait_for_the_wakeups_answer_not_the_cars_first_event(self):
        # On 2026-10-15 schedules sent on the event, a second before the answer, were told the car was asleep
        self.client.set_preconditioning_program("VIN", CAR_PROGRAMS)
        self.client._on_mqtt_message(None, None, event_with_programs("VIN", dict(CAR_PROGRAMS, program1=OFF)))
        self.assertEqual(sent_schedules(self.client), [])
        self.assertEqual(self.client.schedule_delivery("VIN", CAR_PROGRAMS, self.sent_at), SCHEDULE_WAKING)
        self.client._on_mqtt_message(None, None, reply("VIN", "0", request="VehCharge/state"))
        self.assertEqual(sent_schedules(self.client), [CAR_PROGRAMS])

    def test_they_are_sent_once(self):
        self.client.set_preconditioning_program("VIN", CAR_PROGRAMS)
        self.client._on_mqtt_message(None, None, event_with_programs("VIN", CAR_PROGRAMS))
        self.client._on_mqtt_message(None, None, reply("VIN", "0", request="VehCharge/state"))
        self.assertEqual(sent_schedules(self.client), [CAR_PROGRAMS])

    def test_the_car_is_woken_once_more_when_it_doesnt_answer(self):
        # on 2026-10-30 a wakeup timed out at 13:01, and one 6 minutes later woke the car
        self.client.set_preconditioning_program("VIN", CAR_PROGRAMS)
        self.not_answered()
        self.assertEqual(self.client.wakeup.call_count, 2)
        self.assertEqual(sent_schedules(self.client), [])
        self.assertEqual(self.client.schedule_delivery("VIN", CAR_PROGRAMS, self.sent_at), SCHEDULE_WAKING)
        self.client._on_mqtt_message(None, None, reply("VIN", "0", request="VehCharge/state"))
        self.assertEqual(sent_schedules(self.client), [CAR_PROGRAMS])

    def test_the_second_wakeup_gets_its_own_wait(self):
        self.client.set_preconditioning_program("VIN", CAR_PROGRAMS)
        queued_at, requests = self.client.after_wakeup["VIN"]
        self.client.after_wakeup["VIN"] = (queued_at - WAKEUP_WAIT_S + 10, requests)
        self.not_answered()
        self.assertEqual(self.client.schedule_delivery("VIN", CAR_PROGRAMS, self.sent_at), SCHEDULE_WAKING)

    def test_an_error_for_another_wakeup_doesnt_count(self):
        # the server answers a wakeup sent while another is on its way with an error straight away
        self.client.set_preconditioning_program("VIN", CAR_PROGRAMS)
        self.client.last_wakeup["VIN"] = MagicMock(data={"correlation_id": "mine"})
        self.client._on_mqtt_message(None, None, reply("VIN", "502", request="VehCharge/state",
                                                       correlation_id="another"))
        self.assertEqual(self.client.wakeup.call_count, 1)
        self.assertFalse(self.client.wakeup_failed_since("VIN", self.sent_at))
        self.client._on_mqtt_message(None, None, reply("VIN", "300", request="VehCharge/state",
                                                       correlation_id="mine"))
        self.assertEqual(self.client.wakeup.call_count, 2)

    def duplicate_while_waking(self):
        """As at 13:55 on 2026-12-22: psacc's own wakeup on start is on its way when a save sends another, and the
        server answers that one with a duplicate under its own correlation_id."""
        self.client.last_wakeup["VIN"] = MagicMock(data={"correlation_id": "on start"})
        self.client.set_preconditioning_program("VIN", CAR_PROGRAMS)
        self.client.previous_wakeup["VIN"] = self.client.last_wakeup["VIN"]
        self.client.last_wakeup["VIN"] = MagicMock(data={"correlation_id": "for the save"})
        self.client._on_mqtt_message(None, None, reply("VIN", "502", request="VehCharge/state",
                                                       correlation_id="for the save",
                                                       reason="[duplicate.message.key]"))

    def test_a_duplicate_wakeup_keeps_them_waiting(self):
        self.duplicate_while_waking()
        self.assertEqual(self.client.wakeup.call_count, 1)
        self.assertFalse(self.client.wakeup_failed_since("VIN", self.sent_at))
        self.assertEqual(self.client.schedule_delivery("VIN", CAR_PROGRAMS, self.sent_at), SCHEDULE_WAKING)

    def test_after_a_duplicate_the_earlier_wakeups_answer_sends_them(self):
        self.duplicate_while_waking()
        self.client._on_mqtt_message(None, None, reply("VIN", "0", request="VehCharge/state",
                                                       correlation_id="on start"))
        self.assertEqual(sent_schedules(self.client), [CAR_PROGRAMS])

    def test_after_a_duplicate_the_earlier_wakeups_time_out_counts(self):
        # 13:57:32 on 2026-12-22: the wakeup on start timed out, so the car is woken once more
        self.duplicate_while_waking()
        self.client._on_mqtt_message(None, None, reply("VIN", "300", request="VehCharge/state",
                                                       correlation_id="on start"))
        self.assertEqual(self.client.wakeup.call_count, 2)
        self.assertEqual(self.client.schedule_delivery("VIN", CAR_PROGRAMS, self.sent_at), SCHEDULE_WAKING)

    def test_any_wakeups_answer_wakes_them(self):
        self.client.set_preconditioning_program("VIN", CAR_PROGRAMS)
        self.client.last_wakeup["VIN"] = MagicMock(data={"correlation_id": "mine"})
        self.client._on_mqtt_message(None, None, reply("VIN", "0", request="VehCharge/state",
                                                       correlation_id="another"))
        self.assertEqual(sent_schedules(self.client), [CAR_PROGRAMS])

    def test_they_dont_go_when_the_car_doesnt_answer_the_wakeup(self):
        # on 2026-10-15 schedules sent after a timed out wakeup timed out too, 2.5 minutes later
        self.client.set_preconditioning_program("VIN", CAR_PROGRAMS)
        self.not_answered()
        self.not_answered()
        self.assertEqual(self.client.wakeup.call_count, 2)
        self.assertEqual(sent_schedules(self.client), [])
        self.assertEqual(self.client.schedule_delivery("VIN", CAR_PROGRAMS, self.sent_at), SCHEDULE_NOT_WOKEN)
        # nor when the car wakes by itself later
        self.client._on_mqtt_message(None, None, event_with_programs("VIN", CAR_PROGRAMS))
        self.assertEqual(sent_schedules(self.client), [])

    def test_an_earlier_failed_wakeup_doesnt_count(self):
        self.client.wake_replies["VIN"] = (time.time() - 10, False)
        self.client.set_preconditioning_program("VIN", CAR_PROGRAMS)
        self.assertEqual(self.client.schedule_delivery("VIN", CAR_PROGRAMS, self.sent_at), SCHEDULE_WAKING)
        self.client._on_mqtt_message(None, None, reply("VIN", "0", request="VehCharge/state"))
        self.assertEqual(sent_schedules(self.client), [CAR_PROGRAMS])

    def test_a_save_after_one_the_car_didnt_wake_for_wakes_it_again(self):
        self.client.set_preconditioning_program("VIN", CAR_PROGRAMS)
        self.not_answered()
        self.not_answered()
        later = time.time()
        self.client.set_preconditioning_program("VIN", CAR_PROGRAMS)
        self.assertEqual(self.client.wakeup.call_count, 3)
        self.assertEqual(self.client.schedule_delivery("VIN", CAR_PROGRAMS, later), SCHEDULE_WAKING)

    def test_wakeup_failed_since(self):
        self.assertFalse(self.client.wakeup_failed_since("VIN", self.sent_at))
        self.client._on_mqtt_message(None, None, reply("VIN", "0", request="VehCharge/state"))
        self.assertFalse(self.client.wakeup_failed_since("VIN", self.sent_at))
        self.client._on_mqtt_message(None, None, reply("VIN", "300", request="VehCharge/state"))
        self.assertTrue(self.client.wakeup_failed_since("VIN", self.sent_at))
        self.assertFalse(self.client.wakeup_failed_since("VIN", time.time() + 1))

    def test_an_expired_token_answer_to_the_wakeup_keeps_them_waiting(self):
        # "400" means the token had expired: the wakeup is sent again, so its answer is still to come
        self.client._refresh_remote_token = MagicMock(return_value=True)
        self.client.set_preconditioning_program("VIN", CAR_PROGRAMS)
        self.client._on_mqtt_message(None, None, reply("VIN", "400", request="VehCharge/state"))
        self.assertEqual(sent_schedules(self.client), [])

    def test_they_go_when_the_car_refuses_the_wakeup_for_being_switched_on(self):
        # on 2026-10-16 the switched-on car refused all 7 wakeups within seconds: it was awake
        self.client.set_preconditioning_program("VIN", CAR_PROGRAMS)
        self.client._on_mqtt_message(None, None, car_on_refusal("VIN", request="VehCharge/state"))
        self.assertEqual(sent_schedules(self.client), [CAR_PROGRAMS])
        self.assertEqual(self.client.schedule_delivery("VIN", CAR_PROGRAMS, self.sent_at), SCHEDULE_WAITING)
        self.assertFalse(self.client.wakeup_failed_since("VIN", self.sent_at))
        self.assertTrue(self.client.heard_since("VIN", self.sent_at))

    def test_a_switched_on_car_gets_them_without_a_wakeup(self):
        self.client._on_mqtt_message(None, None, event_with_ignition("VIN", 1, minutes_ago=10))
        self.client.car_heard.clear()  # not just now, so only being switched on says it's awake
        self.client.set_preconditioning_program("VIN", CAR_PROGRAMS)
        self.client.wakeup.assert_not_called()
        self.assertEqual(sent_schedules(self.client), [CAR_PROGRAMS])

    def test_a_switched_off_car_is_woken(self):
        self.client._on_mqtt_message(None, None, event_with_ignition("VIN", 0, minutes_ago=5))
        self.client.car_heard.clear()
        self.client.set_preconditioning_program("VIN", CAR_PROGRAMS)
        self.client.wakeup.assert_called_once_with("VIN")

    def test_a_car_last_seen_on_long_ago_is_woken(self):
        self.client._on_mqtt_message(None, None, event_with_ignition("VIN", 1, minutes_ago=CAR_ON_TRUST_S / 60 + 1))
        self.client.car_heard.clear()
        self.client.set_preconditioning_program("VIN", CAR_PROGRAMS)
        self.client.wakeup.assert_called_once_with("VIN")

    def test_an_older_event_arriving_late_doesnt_count(self):
        # events can arrive out of order: switched off 5 minutes ago, after being on 10 minutes ago
        self.client._on_mqtt_message(None, None, event_with_ignition("VIN", 0, minutes_ago=5))
        self.client._on_mqtt_message(None, None, event_with_ignition("VIN", 1, minutes_ago=10))
        self.assertFalse(self.client.car_switched_on("VIN"))

    def test_a_car_heard_from_just_now_gets_them_straight_away(self):
        self.client._on_mqtt_message(None, None, reply("VIN", "0", request="VehCharge/state"))
        self.client.set_preconditioning_program("VIN", CAR_PROGRAMS)
        self.client.wakeup.assert_not_called()
        self.assertEqual(sent_schedules(self.client), [CAR_PROGRAMS])

    def test_schedules_are_not_sent_long_after_the_save(self):
        # GIVEN a save whose wakeup never got an answer
        self.client.set_preconditioning_program("VIN", CAR_PROGRAMS)
        queued_at, requests = self.client.after_wakeup["VIN"]
        self.client.after_wakeup["VIN"] = (queued_at - WAKEUP_WAIT_S - 1, requests)
        # WHEN the car wakes hours later
        self.client._on_mqtt_message(None, None, event_with_programs("VIN", CAR_PROGRAMS))
        # THEN the old schedules aren't sent, and the page stops showing "Waking the car"
        self.assertEqual(sent_schedules(self.client), [])
        self.assertNotEqual(self.client.schedule_delivery("VIN", CAR_PROGRAMS, self.sent_at), SCHEDULE_WAKING)

    def test_without_wakeups_left_they_go_straight_away(self):
        self.client.wakeup.side_effect = RateLimitException("wakeup")
        self.assertTrue(self.client.set_preconditioning_program("VIN", CAR_PROGRAMS))
        self.assertEqual(sent_schedules(self.client), [CAR_PROGRAMS])
        self.assertEqual(self.client.schedule_delivery("VIN", CAR_PROGRAMS, self.sent_at), SCHEDULE_WAITING)

    def test_a_wakeup_that_cant_be_sent_is_a_failed_save(self):
        self.client.publish.return_value = False
        self.assertFalse(self.client.set_preconditioning_program("VIN", CAR_PROGRAMS))
        self.assertNotEqual(self.client.schedule_delivery("VIN", CAR_PROGRAMS, self.sent_at), SCHEDULE_WAKING)

    def test_a_save_and_a_preconditioning_share_one_wakeup(self):
        # WHEN the tag is tapped while a save is still waking the car
        self.client.set_preconditioning_program("VIN", CAR_PROGRAMS)
        self.assertTrue(self.client.preconditioning("VIN", True))
        # THEN the car is woken once, and both go when it answers
        self.client.wakeup.assert_called_once_with("VIN")
        self.client._on_mqtt_message(None, None, reply("VIN", "0", request="VehCharge/state"))
        self.assertEqual(sent_schedules(self.client), [CAR_PROGRAMS, CAR_PROGRAMS])

    def test_heard_since(self):
        self.assertFalse(self.client.heard_since("VIN", self.sent_at))
        self.client._on_mqtt_message(None, None, event_with_programs("VIN", CAR_PROGRAMS))
        self.assertTrue(self.client.heard_since("VIN", self.sent_at))
        self.assertFalse(self.client.heard_since("VIN", time.time() + 1))


@patch("psa_car_controller.psa.RemoteClient.threading.Timer", HeldTimer)
@patch("psa_car_controller.psa.RemoteClient.threading.Thread", InlineThread)
class TestPreconditioningResult(unittest.TestCase):
    """What Home Assistant's NFC tag automation polls after it turns preconditioning on or off."""

    def setUp(self):
        HeldTimer.held = []
        self.client = remote_client()

    def not_answered(self):
        self.client._on_mqtt_message(None, None, reply("VIN", "300", request="VehCharge/state"))

    def car_status(self, status, seconds_ago=0):
        """The car's status from the rest api, showing preconditioning in status as of seconds_ago."""
        car = MagicMock()
        car.status.preconditionning.air_conditioning.status = status
        car.status.preconditionning.air_conditioning.updated_at = \
            datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)
        self.client.vehicles_list = MagicMock()
        self.client.vehicles_list.get_car_by_vin.return_value = car

    def sent_asaps(self):
        return [call.args[0].req_parameters["asap"] for call in self.client.publish.call_args_list
                if call.args[0] != "wakeup"]

    def publish_for_real(self):
        """Requests go through RemoteClient.publish, so each send gets its correlation_id, to an mqtt stand-in."""
        client = self.client
        client.account_info.get_mqtt_customer_id.return_value = "cid"
        client.remoteCredentials = MagicMock(access_token="token")
        client.mqtt_client = MagicMock()
        client._refresh_remote_token = MagicMock(return_value=True)
        client.publish = MagicMock(side_effect=lambda request, store=True: RemoteClient.publish(client, request, store))
        client.wakeup = MagicMock(return_value=True)

    def sent_id(self):
        return self.client.precond_sent["VIN"][2].data["correlation_id"]

    def state(self):
        return self.client.preconditioning_result("VIN")["state"]

    def test_nothing_sent_yet(self):
        self.assertEqual(self.client.preconditioning_result("VIN"), {"state": PRECOND_NONE})

    def test_a_sleeping_car_is_woken_first(self):
        self.assertTrue(self.client.preconditioning("VIN", True))
        self.client.wakeup.assert_called_once_with("VIN")
        self.assertEqual(sent_schedules(self.client), [])
        self.assertEqual(self.state(), SCHEDULE_WAKING)

    def test_sent_once_the_car_wakes(self):
        self.client.preconditioning("VIN", True)
        self.client._on_mqtt_message(None, None, reply("VIN", "0", request="VehCharge/state"))
        self.assertEqual(len(sent_schedules(self.client)), 1)
        self.assertEqual(self.state(), SCHEDULE_WAITING)

    def test_confirmed_when_the_car_accepts_it(self):
        self.client.car_heard["VIN"] = time.time()
        self.client.preconditioning("VIN", False)
        self.client._on_mqtt_message(None, None, reply("VIN", "0"))
        result = self.client.preconditioning_result("VIN")
        self.assertEqual(result["state"], SCHEDULE_CONFIRMED)
        self.assertFalse(result["activate"])

    def test_failed_with_the_servers_code(self):
        # e.g. 300 when the car didn't answer, as on 2026-10-15
        self.client.car_heard["VIN"] = time.time()
        self.client.preconditioning("VIN", True)
        self.client._on_mqtt_message(None, None, reply("VIN", "300"))
        result = self.client.preconditioning_result("VIN")
        self.assertEqual((result["state"], result["return_code"]), (SCHEDULE_FAILED, "300"))

    def test_confirmed_by_the_cars_event_despite_a_timeout(self):
        # GIVEN a start sent to a sleeping car, as on 2026-10-21
        self.client.preconditioning("VIN", True)
        self.client._on_mqtt_message(None, None, car_event("VIN", precond_state={"asap": 0, "status": 0}))
        self.client._on_mqtt_message(None, None, reply("VIN", "0", request="VehCharge/state"))
        self.assertEqual(self.state(), SCHEDULE_WAITING)
        # WHEN the car reports preconditioning on, and the server later says it timed out
        self.client._on_mqtt_message(None, None, car_event("VIN", precond_state={"asap": 1, "status": 1}))
        self.assertEqual(self.state(), SCHEDULE_CONFIRMED)
        self.client._on_mqtt_message(None, None, reply("VIN", "300"))
        # THEN it's still confirmed
        self.assertEqual(self.state(), SCHEDULE_CONFIRMED)

    def test_a_stop_is_confirmed_when_the_car_reports_it_off(self):
        self.client.car_heard["VIN"] = time.time()
        self.client.preconditioning("VIN", False)
        self.client._on_mqtt_message(None, None, car_event("VIN", precond_state={"asap": 1}))
        self.assertEqual(self.state(), SCHEDULE_WAITING)
        self.client._on_mqtt_message(None, None, car_event("VIN", precond_state={"asap": 0}))
        self.assertEqual(self.state(), SCHEDULE_CONFIRMED)

    def test_an_event_from_before_the_command_doesnt_confirm_it(self):
        self.client._on_mqtt_message(None, None, car_event("VIN", precond_state={"asap": 1}))
        self.client.car_precond_on["VIN"] = (time.time() - 10, True)
        self.client.preconditioning("VIN", True)
        self.client._on_mqtt_message(None, None, reply("VIN", "300"))
        self.assertEqual(self.state(), SCHEDULE_FAILED)

    def test_events_without_preconditioning_dont_confirm_it(self):
        self.client.car_heard["VIN"] = time.time()
        self.client.preconditioning("VIN", False)
        self.client._on_mqtt_message(None, None, car_event("VIN"))
        self.assertEqual(self.state(), SCHEDULE_WAITING)

    def test_an_answer_to_an_earlier_command_doesnt_count(self):
        self.client._on_mqtt_message(None, None, reply("VIN", "0"))
        self.client.preconditioning("VIN", True)
        self.assertEqual(self.state(), SCHEDULE_WAITING)

    def test_an_answer_to_the_previous_command_after_this_one_doesnt_count(self):
        # GIVEN a stop sent, then a start waiting for the car to wake, as on 2026-10-30 at 15:37
        self.publish_for_real()
        self.client.car_heard["VIN"] = time.time()
        self.client.preconditioning("VIN", False)
        stop_id = self.sent_id()
        self.client.car_heard["VIN"] = 0
        self.client.preconditioning("VIN", True)
        # WHEN the stop's 300 comes a second later, and the start goes anyway after two wakeups
        self.client._on_mqtt_message(None, None, reply("VIN", "300", correlation_id=stop_id))
        self.not_answered()
        self.not_answered()
        # THEN the start waits for its own answer
        self.assertEqual(self.sent_asaps(), ["deactivate", "activate"])
        self.assertEqual(self.state(), SCHEDULE_WAITING)

    def test_the_answer_to_this_command_counts(self):
        self.publish_for_real()
        self.client.car_heard["VIN"] = time.time()
        self.client.preconditioning("VIN", True)
        self.client._on_mqtt_message(None, None, reply("VIN", "300", correlation_id=self.sent_id()))
        result = self.client.preconditioning_result("VIN")
        self.assertEqual((result["state"], result["return_code"]), (SCHEDULE_FAILED, "300"))

    def test_the_answer_to_the_first_send_counts_after_it_was_sent_again(self):
        self.publish_for_real()
        self.client.car_heard["VIN"] = time.time()
        self.client.preconditioning("VIN", True)
        first_id = self.sent_id()
        HeldTimer.run_all()
        self.assertEqual(self.sent_asaps(), ["activate", "activate"])
        self.assertNotEqual(self.sent_id(), first_id)
        self.client._on_mqtt_message(None, None, reply("VIN", "0", correlation_id=first_id))
        self.assertEqual(self.state(), SCHEDULE_CONFIRMED)

    def test_a_refusal_for_the_previous_command_isnt_this_ones(self):
        self.publish_for_real()
        self.client.car_heard["VIN"] = time.time()
        self.client.preconditioning("VIN", True)
        start_id = self.sent_id()
        self.client.preconditioning("VIN", False)
        self.client._on_mqtt_message(None, None, reply("VIN", "500", resp_data={"error": 4}, correlation_id=start_id))
        self.assertEqual(self.state(), SCHEDULE_WAITING)
        self.client._on_mqtt_message(None, None, reply("VIN", "300", correlation_id=self.sent_id()))
        self.assertFalse(self.client.preconditioning_result("VIN")["car_on"])

    def test_failed_when_the_car_never_woke(self):
        self.client.preconditioning("VIN", True)
        queued_at, requests = self.client.after_wakeup["VIN"]
        self.client.after_wakeup["VIN"] = (queued_at - WAKEUP_WAIT_S - 1, requests)
        # an event long after doesn't send it either
        self.client._on_mqtt_message(None, None, event_with_programs("VIN", CAR_PROGRAMS))
        self.assertEqual(sent_schedules(self.client), [])
        result = self.client.preconditioning_result("VIN")
        self.assertEqual((result["state"], result["return_code"]), (SCHEDULE_FAILED, None))

    def test_sent_anyway_when_the_car_doesnt_answer_two_wakeups(self):
        self.client.preconditioning("VIN", True)
        self.not_answered()
        self.assertEqual(self.sent_asaps(), [])
        self.assertEqual(self.state(), SCHEDULE_WAKING)
        self.not_answered()
        self.assertEqual(self.sent_asaps(), ["activate"])
        self.assertEqual(self.state(), SCHEDULE_WAITING)
        # and the car waking later doesn't send it again
        self.client._on_mqtt_message(None, None, reply("VIN", "0", request="VehCharge/state"))
        self.assertEqual(self.sent_asaps(), ["activate"])

    def test_only_the_preconditioning_goes_anyway(self):
        saved_at = time.time()
        self.client.set_preconditioning_program("VIN", CAR_PROGRAMS)
        self.client.preconditioning("VIN", True)
        self.not_answered()
        self.not_answered()
        self.assertEqual(self.sent_asaps(), ["activate"])
        self.assertEqual(self.client.schedule_delivery("VIN", CAR_PROGRAMS, saved_at), SCHEDULE_NOT_WOKEN)

    def test_sent_anyway_when_no_wakeup_is_left_for_another_try(self):
        self.client.preconditioning("VIN", True)
        self.client.wakeup.side_effect = RateLimitException("wakeup")
        self.not_answered()
        self.assertEqual(self.sent_asaps(), ["activate"])
        self.assertEqual(self.state(), SCHEDULE_WAITING)

    def test_sent_again_when_the_server_doesnt_acknowledge_it(self):
        # on 2026-10-30 at 12:44 a start sent once the car woke got nothing back from the server
        self.client.car_heard["VIN"] = time.time()
        self.client.preconditioning("VIN", True)
        self.assertEqual([timer.interval for timer in HeldTimer.held], [PRECOND_ACK_WAIT_S])
        HeldTimer.run_all()
        self.assertEqual(self.sent_asaps(), ["activate", "activate"])
        # but only once
        self.client._publish_checked(self.client.precond_sent["VIN"][2])
        HeldTimer.run_all()
        self.assertEqual(self.sent_asaps(), ["activate", "activate", "activate"])

    def test_the_wait_for_an_acknowledgement_starts_once_the_car_wakes(self):
        self.client.preconditioning("VIN", True)
        self.assertEqual(HeldTimer.held, [])
        self.client._on_mqtt_message(None, None, reply("VIN", "0", request="VehCharge/state"))
        self.assertEqual(len(HeldTimer.held), 1)

    def test_not_sent_again_once_acknowledged(self):
        self.client.car_heard["VIN"] = time.time()
        self.client.preconditioning("VIN", True)
        request = self.client.precond_sent["VIN"][2]
        request.get_message("token")  # what publishing does
        self.client._on_mqtt_message(None, None, process_message("VIN", request.data["correlation_id"]))
        HeldTimer.run_all()
        self.assertEqual(self.sent_asaps(), ["activate"])

    def test_an_acknowledgement_of_another_request_doesnt_count(self):
        self.client.car_heard["VIN"] = time.time()
        self.client.preconditioning("VIN", True)
        self.client.precond_sent["VIN"][2].get_message("token")
        self.client._on_mqtt_message(None, None, process_message("VIN", "another"))
        HeldTimer.run_all()
        self.assertEqual(self.sent_asaps(), ["activate", "activate"])

    def test_not_sent_again_once_answered(self):
        self.client.car_heard["VIN"] = time.time()
        self.client.preconditioning("VIN", True)
        self.client._on_mqtt_message(None, None, reply("VIN", "300"))
        HeldTimer.run_all()
        self.assertEqual(self.sent_asaps(), ["activate"])

    def test_an_earlier_command_isnt_sent_again(self):
        self.client.car_heard["VIN"] = time.time()
        self.client.preconditioning("VIN", True)
        self.client.preconditioning("VIN", False)
        HeldTimer.run_all()
        self.assertEqual(self.sent_asaps(), ["activate", "deactivate", "deactivate"])

    def test_confirmed_by_the_cars_status(self):
        # GIVEN a start the server said timed out
        self.client.car_heard["VIN"] = time.time()
        self.client.preconditioning("VIN", True)
        self.client._on_mqtt_message(None, None, reply("VIN", "300"))
        self.assertEqual(self.state(), SCHEDULE_FAILED)
        # WHEN the car's status, fetched later, shows preconditioning on
        self.car_status("Enabled")
        # THEN it's confirmed
        self.assertEqual(self.state(), SCHEDULE_CONFIRMED)

    def test_a_stop_is_confirmed_by_the_cars_status(self):
        self.client.car_heard["VIN"] = time.time()
        self.client.preconditioning("VIN", False)
        self.car_status("Enabled")
        self.assertEqual(self.state(), SCHEDULE_WAITING)
        self.car_status("Disabled")
        self.assertEqual(self.state(), SCHEDULE_CONFIRMED)

    def test_a_status_from_before_the_command_doesnt_confirm_it(self):
        self.client.car_heard["VIN"] = time.time()
        self.client.preconditioning("VIN", True)
        self.car_status("Enabled", seconds_ago=PRECOND_STATUS_SLACK_S + 5)
        self.assertEqual(self.state(), SCHEDULE_WAITING)

    def test_a_failed_preconditioning_in_the_status_doesnt_confirm_a_start(self):
        self.client.car_heard["VIN"] = time.time()
        self.client.preconditioning("VIN", True)
        self.car_status("Failure")
        self.assertEqual(self.state(), SCHEDULE_WAITING)

    def test_refused_because_the_car_is_switched_on(self):
        self.client.car_heard["VIN"] = time.time()
        self.client.preconditioning("VIN", True)
        self.client._on_mqtt_message(None, None, car_on_refusal("VIN"))
        result = self.client.preconditioning_result("VIN")
        self.assertEqual((result["state"], result["return_code"], result["car_on"]), (SCHEDULE_FAILED, "500", True))

    def test_other_refusals_arent_for_being_switched_on(self):
        self.client.car_heard["VIN"] = time.time()
        self.client.preconditioning("VIN", True)
        self.client._on_mqtt_message(None, None, reply("VIN", "300"))
        self.assertFalse(self.client.preconditioning_result("VIN")["car_on"])

    def test_failed_when_it_couldnt_be_sent(self):
        self.client.publish.return_value = False
        self.assertFalse(self.client.preconditioning("VIN", True))
        self.assertEqual(self.state(), SCHEDULE_FAILED)


if __name__ == '__main__':
    unittest.main()
