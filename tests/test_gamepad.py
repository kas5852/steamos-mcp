"""Tests for InputPlumber capability mapping, chords, sticks, macros, and stuck-button cleanup."""

from __future__ import annotations

import pytest

from tests.conftest import agentd


class FakeUinputPad:
    def __init__(self) -> None:
        self.profile = "xbox360"
        self.device_path = "/dev/uinput"
        self.connected = False
        self.events: list[tuple] = []

    def open(self) -> None:
        self.connected = True

    def close(self) -> None:
        self.connected = False

    def set_button(self, button: str, pressed: bool) -> None:
        self.events.append(("btn", button, pressed))

    def set_trigger(self, trigger: str, value: float) -> None:
        self.events.append(("trig", trigger, value))

    def set_stick(self, stick: str, x: float, y: float) -> None:
        self.events.append(("stick", stick, round(x, 2), round(y, 2)))


def test_inputplumber_capability_mapping_and_busctl_syntax(mock_env: tuple) -> None:
    env, cmd_log, _ = mock_env
    pad = agentd.GamepadController(env)

    assert pad.resolve_capability("a") == ("button", "Gamepad:Button:South")
    assert pad.resolve_capability("quick_access") == ("button", "Gamepad:Button:QuickAccess")
    assert pad.resolve_capability("rt") == ("trigger", "Gamepad:Trigger:RightTrigger")
    assert pad.resolve_capability("l4") == ("button", "Gamepad:Button:LeftPaddle1")

    with pytest.raises(agentd.RpcError) as exc_info:
        pad.resolve_capability("nonexistent_btn")
    assert exc_info.value.code == "ERR_UNKNOWN_BUTTON"

    # Single press emits SendEvent sv Gamepad:Button:South b true then false
    pad.press(["a"], hold_ms=110)
    assert cmd_log[0] == [
        "busctl",
        "--system",
        "call",
        "org.shadowblip.InputPlumber",
        "/org/shadowblip/InputPlumber/CompositeDevice0",
        "org.shadowblip.Input.CompositeDevice",
        "SendEvent",
        "sv",
        "Gamepad:Button:South",
        "b",
        "true",
    ]
    assert cmd_log[1][-1] == "false"

    # Chord emits SendButtonChord as 2 Gamepad:Button:Select Gamepad:Button:Start
    cmd_log.clear()
    pad.press(["select", "start"], chord=True)
    assert cmd_log[0][6:11] == [
        "SendButtonChord",
        "as",
        "2",
        "Gamepad:Button:Select",
        "Gamepad:Button:Start",
    ]


def test_stick_pan_sweep_and_recenter(mock_env: tuple) -> None:
    env, cmd_log, _ = mock_env
    pad = agentd.GamepadController(env)
    res = pad.stick("right", x=0.8, y=0.0, duration_ms=1000, trajectory="pan_sweep", steps=8)
    assert res["updates"] == 8
    # Last busctl command must recenter right stick to 0.0000 0.0000!
    assert cmd_log[-1][6:] == [
        "SendEvent",
        "sv",
        "Gamepad:Axis:RightStick",
        "ad",
        "2",
        "0.0000",
        "0.0000",
    ]
    assert pad._active_sticks == set()


def test_stuck_button_cleanup_on_exception_mid_hold_and_macro(mock_env: tuple) -> None:
    """If an exception fires while buttons/triggers/sticks are held, EVERY input MUST be released."""
    env, cmd_log, state_bag = mock_env
    pad = agentd.GamepadController(env)

    # Simulate failure on the 2nd button press during hold(["a", "rt"])
    call_count = {"n": 0}

    def fail_on_second(argv: list[str]) -> bool:
        call_count["n"] += 1
        return call_count["n"] == 2

    state_bag["fail_cmd"] = fail_on_second
    with pytest.raises(agentd.RpcError):
        pad.hold(["a", "rt"], duration_ms=500)

    # Clear failure flag; verify release_all already cleared held state AND emitted false for 'a'
    assert pad._held_buttons == set()
    assert pad._held_triggers == set()
    assert any(c[-3:] == ["Gamepad:Button:South", "b", "false"] for c in cmd_log)

    # Macro failing on an unknown op after a hold step must leave zero held inputs
    state_bag["fail_cmd"] = None
    with pytest.raises(agentd.RpcError) as exc_info:
        pad.run_macro(
            [
                {"op": "press", "buttons": ["a"]},
                {"op": "invalid_step_xyz"},
            ]
        )
    assert exc_info.value.code == "ERR_UNKNOWN_MACRO_OP"
    assert pad._held_buttons == set()
    assert pad._active_sticks == set()


def test_automation_stop_and_persistent_uinput_fallback(mock_env: tuple) -> None:
    env, _, _ = mock_env
    fake_uinput = FakeUinputPad()
    pad = agentd.GamepadController(env, uinput_pad=fake_uinput)

    st = pad.set_mode("virtual_uinput", uinput_profile="xbox360")
    assert st["mode"] == "virtual_uinput"
    assert st["uinput_connected"] is True

    # Two separate presses keep the same persistent uinput pad connected (no hotplug toast spam)
    pad.press(["a"])
    assert fake_uinput.connected is True
    pad.press(["b"])
    assert fake_uinput.connected is True
    assert ("btn", "a", True) in fake_uinput.events
    assert ("btn", "a", False) in fake_uinput.events

    # Manually mark held button & stick, then trigger automation_stop killswitch
    pad._set_input("x", True)
    pad._set_stick("left", 0.5, -0.5)
    stop_res = pad.automation_stop()
    assert stop_res["aborted"] is True
    assert "x" in stop_res["released_buttons"]
    assert "left" in stop_res["recentered_sticks"]
    assert ("btn", "x", False) in fake_uinput.events
    assert ("stick", "left", 0.0, 0.0) in fake_uinput.events
