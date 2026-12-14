from copy import deepcopy

import pytest

from neo2_control.program_mission import run_program_mission

from ai_drone_agent import missions
from ai_drone_agent.missions import MissionRejected


def status(*, channel=400, flight=60.0, yaw_trial=True, translation=False, battery=80.0):
    return {"connected": True, "possible_airborne": False, "state": "ready", "vertical_trial": False,
            "yaw_trial": yaw_trial, "translation_trial": translation,
            "controller_owner": {"epoch": "a" * 48},
            "connection": {"generation": "b" * 24, "video": {"live": True}},
            "limits": {"maximum_channel": channel, "maximum_flight_seconds": flight},
            "telemetry": {"motors_on": False, "flying": False, "grounded": True, "altitude_m": 0,
                          "battery_percent": battery},
            "recovery": {"required": False}}


class FakeOwner:
    """Mismo patrón que tests/test_program_mission.py del repo de referencia."""

    def __init__(self, initial):
        self.now = 100.0
        self.calls = []
        self.renewals = 0
        self.current = deepcopy(initial)

    def pin_connection(self, value):
        pass

    def status(self):
        self.current["now"] = self.now
        self.current["telemetry"]["motion_received_at"] = self.now
        self.current["_client_received_at"] = self.now
        self.current["_client_round_trip_seconds"] = 0.0
        if self.current["state"] == "landing":
            self.current["telemetry"].update(motors_on=False, flying=False, grounded=None)
        return deepcopy(self.current)

    def intent(self, action, parameters=None):
        self.calls.append((action, parameters or {}))
        fields = {}
        if action == "prepare":
            fields = {"confirmation_token": "t"}
        elif action == "arm":
            fields = {"lease": "lease"}
        elif action == "takeoff":
            self.current.update(state="flying", possible_airborne=True)
            self.current["telemetry"].update(motors_on=True, flying=True, grounded=False, altitude_m=1)
        elif action == "program_start":
            fields = {"program_id": "p"}
            self.current["remote_control"] = {"program": {"program_id": "p", "phase": "running"}}
        elif action == "program_keepalive":
            self.renewals += 1
            if self.renewals >= 2:
                self.current["remote_control"]["program"]["phase"] = "motion_complete"
                self.current.update(state="landing", land_requested_at=self.now)
        elif action == "land":
            self.current.update(state="landing", land_requested_at=self.now)
        return {"accepted": True, "status": self.status(), **fields}

    def wait(self, seconds):
        self.now += seconds


@pytest.mark.parametrize("views", [1, 3, 4, 6])
def test_panorama_passes_reference_executor_admission(views):
    st = status()
    program, used, _ = missions.fit_panorama(st, views, 400)
    assert used == views
    owner = FakeOwner(st)
    result = run_program_mission(owner, program, operator_confirmed_grounded=True,
                                 clock=lambda: owner.now, wait=owner.wait)
    assert result["failure"] is None and result["motion_complete"]
    sent = next(p for a, p in owner.calls if a == "program_start")["program"]
    assert sum(1 for s in sent["steps"] if s["kind"] == "hold") == views


def test_slow_profile_reduces_views_and_explains_why():
    program, used, notes = missions.fit_panorama(status(channel=200, flight=30.0), 6, 400)
    assert used < 6
    assert any("limitado a 200" in n for n in notes)
    assert any("Reducida" in n for n in notes)
    missions.validate(program, status(channel=200, flight=30.0))


def test_translation_is_refused_in_yaw_only_profile():
    program = {"version": 1, "finish": "land",
               "steps": [{"kind": "translate", "seconds": 1, "right": 0, "forward": 200, "up": 0}]}
    with pytest.raises(MissionRejected, match="solo permite giros"):
        missions.validate(program, status())


def test_program_longer_than_budget_is_refused():
    with pytest.raises(MissionRejected, match="máximo por vuelo"):
        missions.validate(missions.hover_program(25), status())


def test_hover_program_is_valid_and_chunked():
    program = missions.hover_program(12)
    assert [s["seconds"] for s in program["steps"]] == [5.0, 5.0, 2.0]
    missions.validate(program, status())


def test_preflight_lists_every_problem():
    st = status(battery=25)
    st["connection"]["video"]["live"] = False
    problems = missions.preflight_problems(st, 40)
    assert any("Batería" in p for p in problems)
    assert any("vídeo" in p for p in problems)
    assert missions.preflight_problems(status(), 40) == []


class ProgressClient:
    """Simula status() avanzando por pasos para el grabador de frames."""

    def __init__(self, program):
        self.program = program
        self.t = 0.0
        self.reads = 0

    def pin_connection(self, status):
        pass

    def status(self):
        self.t += 0.2
        index = min(int(self.t // 1.0), len(self.program["steps"]) - 1)
        return {"remote_control": {"program": {"phase": "running", "step_index": index,
                                               "step_started_at": index * 1.0}},
                "telemetry": {"yaw_deg": index * 10.0, "altitude_m": 1.0}}

    def read_frame(self):
        self.reads += 1

        class F:
            data = b"\xff\xd8x\xff\xd9"
            encoded_age_seconds = 0.1
        return F()


def test_frame_recorder_captures_once_per_hold(tmp_path):
    program = missions.panorama_program(3, channel=400)
    record = missions.new_record(tmp_path, "t", None, program, False)
    client = ProgressClient(program)
    recorder = missions.FrameRecorder(client, record, program, poll=0, clock=lambda: client.t)
    import threading
    threading.Timer(0.3, recorder.stop).start()
    recorder.run()  # bucle en este hilo: determinista respecto al cliente falso
    holds = [i for i, s in enumerate(program["steps"]) if s["kind"] == "hold"]
    assert sorted(f["paso"] for f in record.frames) == holds
    assert client.reads == len(holds)
    assert all((record.folder / f["archivo"]).exists() for f in record.frames)
