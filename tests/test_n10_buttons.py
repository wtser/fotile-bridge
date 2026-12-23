"""N10 选择后启动的离线协议、安全与 Discovery 迁移回归。"""
import json
import time
import tempfile

from test_bridge import Config
from types import SimpleNamespace

import pytest

from test_bridge import make_bridge


def message(bridge, topic, body, retain=False):
    bridge._on_message(None, None, SimpleNamespace(
        topic=topic, payload=body.encode(), retain=retain))


def ready():
    temporary = tempfile.TemporaryDirectory(prefix="fotile-n10-")
    bridge = make_bridge(Config(data_dir=temporary.name))
    bridge._test_data_dir = temporary
    message(bridge, "fotile/availability/test", "online", retain=True)
    bridge._handle_sync("sync/102FA/test", {
        "WorkState": 1, "RunState": 0, "ErrorNum": 0,
        "AllowRemoteControl": 1, "StoreTotalTime": 1,
        "ConvBowlPlace": 1,  # N10 预留字段不能误当果蔬篮联锁
    })
    message(bridge, "fotile/102FA/test/program", "日常洗")
    bridge.client.sent.clear()
    return bridge


def controls(bridge):
    return [(json.loads(p), r) for t, p, r in bridge.client.sent
            if t.startswith("control/")]


PROGRAMS = [
    ("日常洗", 0, 1, True), ("超快洗", 1, 1, True),
    ("超净洗", 2, 1, True), ("晶亮洗", 3, 1, True),
    ("蒸汽清洁", 4, 0, False), ("节能洗", 5, 1, True),
    ("智能洗", 6, 1, True), ("预冲洗", 128, 0, False),
    ("母婴洗", 129, 0, False), ("静音洗", 130, 1, True),
    ("煲仔锅", 131, 0, False), ("独立消杀", 132, 1, True),
    ("独立烘干", 133, 1, True), ("餐前暖碟", 136, 0, False),
]


@pytest.mark.parametrize("name,mode,add,store", PROGRAMS)
@pytest.mark.parametrize("powered_off", [False, True])
def test_select_then_start_all_modes(name, mode, add, store, powered_off):
    bridge = off() if powered_off else ready()
    bridge.discovery._done.clear()
    bridge.discovery.ensure(bridge.profiles.get("102FA"), "test", {})
    cfgs = {t: json.loads(p) for t, p, _ in bridge.client.sent if p and t.endswith("/config")}
    select = cfgs["homeassistant/select/fotile_102FA_test_program/config"]
    start = cfgs["homeassistant/button/fotile_102FA_test_btn_start_program/config"]
    assert len(select["options"]) == 14
    assert "[0, 1, 3]" in select["availability"][0]["value_template"]
    assert select["retain"] is False
    message(bridge, select["command_topic"], name)
    assert controls(bridge) == []
    bridge._params["test"] = {"StoreTotalTime": 7}
    message(bridge, start["command_topic"], start["payload_press"])
    if powered_off:
        assert controls(bridge) == [({"PowerSwitchAll": 1}, False)]
        # 同一启动不能重复排队，retained 状态也不能确认开机。
        message(bridge, start["command_topic"], start["payload_press"])
        message(bridge, "sync/102FA/test", '{"WorkState":0,"PowerSwitchAll":0}')
        message(bridge, "fotile/state/102FA/test", '{"WorkState":1,"PowerSwitchAll":1}', True)
        message(bridge, "sync/102FA/test", '{"WorkState":1,"PowerSwitchAll":1}', True)
        assert len(controls(bridge)) == 1
        message(bridge, "sync/102FA/test", '{"PowerSwitchAll":1}')
        assert len(controls(bridge)) == 1
        message(bridge, "sync/102FA/test", '{"WorkState":1}')
    assert controls(bridge)[-1] == ({
        "WorkMode": mode, "WorkState": 1, "AddFunH": 0, "AddFunL": add,
        "StoreTotalTime": 7 if store else 0, "PowerSwitchAll": 1,
    }, False)
    count = len(controls(bridge))
    message(bridge, "sync/102FA/test", '{"WorkState":1}')
    message(bridge, start["command_topic"], start["payload_press"])
    assert len(controls(bridge)) == count
    assert bridge._programs["test"] == name


@pytest.mark.parametrize("state", [0, 2, 4, 6, -1, None, "1"])
def test_unsafe_work_state(state):
    bridge = ready()
    bridge._handle_sync("sync/102FA/test", {"WorkState": state})
    bridge._handle_command("fotile/102FA/test/set", {"start_program": 1})
    assert controls(bridge) == []


@pytest.mark.parametrize("field,value", [
    ("RunState", 1), ("ErrorNum", 8), ("AllowRemoteControl", 0),
])
def test_safety_fields(field, value):
    bridge = ready()
    bridge._handle_sync("sync/102FA/test", {field: value})
    bridge._handle_command("fotile/102FA/test/set", {"start_program": 1})
    assert controls(bridge) == []


@pytest.mark.parametrize("requested", ["不存在", "", "0", 0, None, [], {}, True])
def test_invalid_program_never_falls_back(requested):
    bridge = ready()
    bridge._handle_command("fotile/102FA/test/set", {"start_program": requested})
    assert controls(bridge) == []


def test_offline_stale_retained_and_missing_state():
    for reason in ("offline", "stale", "retained", "missing", "replay"):
        bridge = ready()
        if reason == "offline":
            message(bridge, "fotile/availability/test", "offline")
        elif reason == "stale":
            bridge._last_sync[("102FA", "test")] = time.monotonic() - 901
            bridge._handle_sync("sync/102FA/test", {"ClRemTime": 0})
        elif reason == "missing":
            bridge._live_state.clear()
        elif reason == "replay":
            bridge._last_sync.clear()
            message(bridge, "sync/102FA/test", '{"WorkState":1}', retain=True)
            message(bridge, "fotile/state/102FA/test", '{"WorkState":1}', retain=True)
        message(bridge, "fotile/102FA/test/set", '{"start_program":1}',
                retain=reason == "retained")
        assert controls(bridge) == [], reason


def test_duplicate_latch_shared_with_selector_until_state_transition():
    bridge = ready()
    bridge._programs["test"] = "日常洗"
    bridge._handle_command("fotile/102FA/test/set", {"start_program": 1})
    bridge._handle_sync("sync/102FA/test", {"WorkState": 1})
    bridge._handle_command("fotile/102FA/test/set", {"start_program": 1})
    assert len(controls(bridge)) == 1
    bridge._handle_sync("sync/102FA/test", {"WorkState": 2, "RunState": 1})
    bridge._handle_command("fotile/102FA/test/set", {"start_program": 1})
    assert len(controls(bridge)) == 1
    bridge._handle_sync("sync/102FA/test", {"WorkState": 3, "RunState": 0})
    bridge._handle_command("fotile/102FA/test/set", {"start_program": 1})
    assert len(controls(bridge)) == 2


def test_exact_legacy_button_cleanup_only_n10():
    bridge = ready()
    bridge.discovery._cleaned.clear()
    bridge.discovery._done.clear()
    bridge.discovery.ensure(bridge.profiles.get("102FA"), "test", {})
    migrated = [(t, p, r) for t, p, r in bridge.client.sent if "_start_program_" in t]
    expected = {f"homeassistant/button/fotile_102FA_test_start_program_{mode}/config"
                for _, mode, _, _ in PROGRAMS}
    assert {t for t, _, _ in migrated} == expected
    assert all(p == "" and r is True for _, p, r in migrated)
    assert not any(t.endswith("_start_program_135/config") for t, _, _ in migrated)
    bridge.client.sent.clear()
    bridge._handle_sync("sync/1032A/other", {"WorkState": 1})
    bridge._handle_sync("sync/UNKNOWN/other", {"WorkState": 1})
    assert not any("_start_program_" in t for t, _, _ in bridge.client.sent)
    bridge.client.sent.clear()
    bridge.discovery._done.clear()
    bridge._handle_sync("sync/102FA/another", {"WorkState": 1})
    assert all("fotile_102FA_another_" in t for t, _, _ in bridge.client.sent if "_start_program_" in t)


def test_original_controls_and_selector_remain():
    bridge = ready()
    bridge.discovery._done.clear()
    bridge._handle_sync("sync/102FA/test", {"WorkState": 1})
    topics = {t for t, _, _ in bridge.client.sent}
    assert "homeassistant/select/fotile_102FA_test_program/config" in topics
    for name in ("start_program", "start", "pause", "stop"):
        assert f"homeassistant/button/fotile_102FA_test_btn_{name}/config" in topics
    bridge._handle_command("fotile/102FA/test/set", {"pause": 1})
    assert controls(bridge) == [({"WorkState": 2}, False)]


def test_mixed_command_and_bad_json_are_rejected():
    bridge = ready()
    for payload in ("[]", "null", "not json", '{"start_program":"日常洗","raw":{"WorkState":1}}'):
        message(bridge, "fotile/102FA/test/set", payload)
    assert controls(bridge) == []


def test_reconnect_requires_new_live_state_and_availability():
    bridge = ready()
    subscriptions = []
    client = SimpleNamespace(subscribe=subscriptions.append)
    bridge._on_connect(client, None, None, 0)
    assert "fotile/availability/+" in subscriptions
    message(bridge, "fotile/state/102FA/test", '{"WorkState":1}', retain=True)
    bridge._handle_command("fotile/102FA/test/set", {"start_program": 1})
    assert controls(bridge) == []
    bridge._handle_sync("sync/102FA/test", {"WorkState": 1})
    bridge._handle_command("fotile/102FA/test/set", {"start_program": 1})
    assert controls(bridge) == []
    message(bridge, "fotile/availability/test", "online", retain=True)
    bridge._handle_command("fotile/102FA/test/set", {"start_program": 1})
    assert len(controls(bridge)) == 1


def test_device_ids_are_isolated_and_state_replay_cannot_override_safety():
    bridge = ready()
    bridge._handle_command("fotile/102FA/other/set", {"start_program": 1})
    assert controls(bridge) == []

    bridge._handle_sync("sync/102FA/test", {"WorkState": 2})
    message(bridge, "fotile/state/102FA/test", '{"WorkState":1}', retain=True)
    bridge._handle_command("fotile/102FA/test/set", {"start_program": 1})
    assert controls(bridge) == []


def off():
    bridge = ready()
    message(bridge, "sync/102FA/test", '{"WorkState":0,"PowerSwitchAll":0}')
    bridge.client.sent.clear()
    return bridge


def press(bridge):
    message(bridge, "fotile/102FA/test/set", '{"start_program":1}')


@pytest.mark.parametrize("topic,body", [
    ("fotile/102FA/test/set", '{"stop":1}'),
    ("fotile/102FA/test/set", '{"power":"off"}'),
    ("fotile/102FA/test/set", '{"pause":1}'),
    ("fotile/102FA/test/program", "超快洗"),
    ("fotile/102FA/test/param", '{"StoreTotalTime":3}'),
    ("fotile/102FA/test/raw", '{"WorkState":0}'),
    ("fotile/availability/test", "offline"),
    ("sync/102FA/test", '{"WorkState":2}'),
    ("sync/102FA/test", '{"WorkState":3}'),
    ("sync/102FA/test", '{"WorkState":4}'),
    ("sync/102FA/test", '{"WorkState":6}'),
    ("sync/102FA/test", '{"WorkState":-1}'),
    ("sync/102FA/test", '{"RunState":1}'),
    ("sync/102FA/test", '{"ErrorNum":1}'),
    ("sync/102FA/test", '{"AllowRemoteControl":0}'),
])
def test_waiting_start_is_cancelled_and_never_runs_later(topic, body):
    bridge = off()
    press(bridge)
    message(bridge, topic, body)
    count = len(controls(bridge))
    message(bridge, "fotile/availability/test", "online")
    message(bridge, "sync/102FA/test", '{"WorkState":1,"PowerSwitchAll":1,"RunState":0,"ErrorNum":0,"AllowRemoteControl":1}')
    assert len(controls(bridge)) == count
    assert not bridge._wake_requests


def test_timeout_and_reconnect_do_not_start_late(monkeypatch, caplog):
    import app.mqtt_bridge as module
    for reason in ("timeout", "reconnect"):
        bridge = off()
        press(bridge)
        if reason == "timeout":
            deadline = bridge._wake_requests[("102FA", "test")]["deadline"]
            monkeypatch.setattr(module.time, "monotonic", lambda: deadline + 1)
        else:
            bridge._on_connect(SimpleNamespace(subscribe=lambda _: None), None, None, 0)
            message(bridge, "fotile/availability/test", "online")
        message(bridge, "sync/102FA/test", '{"WorkState":1,"PowerSwitchAll":1}')
        assert controls(bridge) == [({"PowerSwitchAll": 1}, False)]
        assert not bridge._wake_requests
        monkeypatch.undo()
    assert "timeout" in caplog.text
    assert "MQTT reconnect" in caplog.text


def test_power_off_after_partial_confirmation_aborts():
    bridge = off()
    press(bridge)
    message(bridge, "sync/102FA/test", '{"PowerSwitchAll":1}')
    message(bridge, "sync/102FA/test", '{"PowerSwitchAll":0}')
    message(bridge, "sync/102FA/test", '{"WorkState":1,"PowerSwitchAll":1}')
    assert controls(bridge) == [({"PowerSwitchAll": 1}, False)]


def test_select_is_only_selection_and_captured_commands_unchanged(caplog):
    import logging
    caplog.set_level(logging.INFO)
    bridge = ready()
    message(bridge, "fotile/102FA/test/program", "日常洗")
    assert controls(bridge) == []
    assert "selection only" in caplog.text
    press(bridge)
    assert controls(bridge) == [({"WorkMode": 0, "WorkState": 1, "AddFunH": 0,
                                 "AddFunL": 1, "StoreTotalTime": 1, "PowerSwitchAll": 1}, False)]
    assert "N10 start sent" in caplog.text
    message(bridge, "fotile/102FA/test/set", '{"pause":1}')
    message(bridge, "fotile/102FA/test/set", '{"stop":1}')
    assert controls(bridge)[-2:] == [({"WorkState": 2}, False), ({"WorkState": 0}, False)]


def test_off_select_then_generic_start_preserves_selection():
    bridge = off()
    cfgs = []
    bridge.discovery._done.clear()
    bridge.discovery.publish = lambda t, p, r: cfgs.append((t, p, r))
    bridge.discovery.ensure(bridge.profiles.get("102FA"), "test", {})
    select = next(json.loads(p) for t, p, _ in cfgs if t.endswith("_test_program/config"))
    assert "不启动" in select["name"]
    assert "[0, 1, 3]" in select["availability"][0]["value_template"]
    assert select["retain"] is False
    message(bridge, select["command_topic"], "超净洗")
    assert controls(bridge) == []
    assert bridge._programs["test"] == "超净洗"
    start = next(json.loads(p) for t, p, _ in cfgs if t.endswith("_btn_start_program/config"))
    assert "[0, 1, 3]" in start["availability"][0]["value_template"]
    message(bridge, start["command_topic"], start["payload_press"])
    assert controls(bridge) == [({"PowerSwitchAll": 1}, False)]
    message(bridge, "sync/102FA/test", '{"PowerSwitchAll":1,"WorkState":1}')
    assert controls(bridge)[1][0]["WorkMode"] == 2
    assert bridge._programs["test"] == "超净洗"


def test_generic_start_without_valid_selection_never_defaults():
    for selected in (None, "无效选择"):
        bridge = off()
        bridge._programs.clear()
        bridge._n10_programs.clear()
        if selected is not None:
            bridge._programs["test"] = selected
            bridge._n10_programs["test"] = selected
        message(bridge, "fotile/102FA/test/set", '{"start_program":1}')
        assert controls(bridge) == []


def test_default_store_matches_captured_n10_and_off_stale_report_is_not_unlock():
    bridge = ready()
    bridge._state[("102FA", "test")].pop("StoreTotalTime")
    press(bridge)
    assert controls(bridge)[0][0]["StoreTotalTime"] == 1
    message(bridge, "sync/102FA/test", '{"WorkState":0,"PowerSwitchAll":0}')
    press(bridge)
    assert len(controls(bridge)) == 1


def test_invalid_storage_never_queues_wake_or_start():
    bridge = off()
    bridge._params["test"] = {"StoreTotalTime": "invalid"}
    press(bridge)
    assert not controls(bridge)
    assert not bridge._wake_requests


@pytest.mark.parametrize("name,mode,add,store", PROGRAMS)
def test_removed_named_button_commands_are_rejected(name, mode, add, store):
    bridge = ready()
    message(bridge, "fotile/102FA/test/set", json.dumps({"start_program": name}))
    assert not controls(bridge)


@pytest.mark.asyncio
async def test_final_relay_packet_is_full_start_payload(tmp_path):
    from app.config import Config
    from app.relay import MqttRelay
    bridge = ready()
    press(bridge)
    topic, body, retain = next(item for item in bridge.client.sent if item[0].startswith("control/"))
    packets = []
    async def drain():
        pass
    writer = SimpleNamespace(write=packets.append, drain=drain)
    async def ensure_cloud():
        return writer
    relay = MqttRelay(Config(data_dir=str(tmp_path)), lambda *args: None)
    relay._ensure_cloud = ensure_cloud
    assert await relay.inject(topic, body)
    packet = packets[0]
    assert packet[0] == 0x32  # QoS 1 final cloud packet, retained bit is zero
    index = 1
    while packet[index] & 0x80:
        index += 1
    index += 1
    size = int.from_bytes(packet[index:index + 2], "big")
    assert packet[index + 2:index + 2 + size].decode() == "control/102FA/test"
    assert json.loads(packet[index + 4 + size:]) == json.loads(body)
    assert not retain
