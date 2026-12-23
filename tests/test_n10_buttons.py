"""N10 一键启动的离线协议、安全与 Discovery 回归。"""
import json
import time
from types import SimpleNamespace

import pytest

from test_bridge import make_bridge


def message(bridge, topic, body, retain=False):
    bridge._on_message(None, None, SimpleNamespace(
        topic=topic, payload=body.encode(), retain=retain))


def ready():
    bridge = make_bridge()
    message(bridge, "fotile/availability/test", "online", retain=True)
    bridge._handle_sync("sync/102FA/test", {
        "WorkState": 1, "RunState": 0, "ErrorNum": 0,
        "AllowRemoteControl": 1, "StoreTotalTime": 1,
        "ConvBowlPlace": 1,  # N10 预留字段不能误当果蔬篮联锁
    })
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
def test_each_discovery_button_starts_exact_program(name, mode, add, store):
    bridge = ready()
    bridge.discovery._done.clear()
    bridge._handle_sync("sync/102FA/test", {"WorkState": 1})
    topic = f"homeassistant/button/fotile_102FA_test_start_program_{mode}/config"
    cfg, retained = next((json.loads(p), r) for t, p, r in bridge.client.sent if t == topic)
    assert retained is True
    assert cfg["retain"] is False
    assert cfg["name"] == f"洗碗机{name}"
    assert cfg["unique_id"] == f"fotile_102FA_test_start_program_{mode}"
    assert cfg["device"]["identifiers"] == ["fotile_test"]
    assert cfg["availability_mode"] == "all"
    assert cfg["availability"][-1]["topic"] == "fotile/availability/test"
    assert "[1, 3]" in cfg["availability"][0]["value_template"]
    bridge._programs["test"] = "过期选择"
    bridge._params["test"] = {"StoreTotalTime": 7}
    message(bridge, cfg["command_topic"], cfg["payload_press"])
    assert controls(bridge) == [({
        "WorkMode": mode, "WorkState": 1, "AddFunH": 0, "AddFunL": add,
        "StoreTotalTime": 7 if store else 0, "PowerSwitchAll": 1,
    }, False)]
    assert bridge._programs["test"] == "过期选择"


@pytest.mark.parametrize("state", [0, 2, 4, 6, -1, None, "1"])
def test_unsafe_work_state(state):
    bridge = ready()
    bridge._handle_sync("sync/102FA/test", {"WorkState": state})
    bridge._handle_command("fotile/102FA/test/set", {"start_program": "日常洗"})
    assert controls(bridge) == []


@pytest.mark.parametrize("field,value", [
    ("RunState", 1), ("ErrorNum", 8), ("AllowRemoteControl", 0),
])
def test_safety_fields(field, value):
    bridge = ready()
    bridge._handle_sync("sync/102FA/test", {field: value})
    bridge._handle_command("fotile/102FA/test/set", {"start_program": "日常洗"})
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
        message(bridge, "fotile/102FA/test/set", '{"start_program":"日常洗"}',
                retain=reason == "retained")
        assert controls(bridge) == [], reason


def test_duplicate_latch_shared_with_selector_until_state_transition():
    bridge = ready()
    bridge._programs["test"] = "日常洗"
    bridge._handle_command("fotile/102FA/test/set", {"start_program": 1})
    bridge._handle_sync("sync/102FA/test", {"WorkState": 1})
    bridge._handle_command("fotile/102FA/test/set", {"start_program": "超净洗"})
    assert len(controls(bridge)) == 1
    bridge._handle_sync("sync/102FA/test", {"WorkState": 2, "RunState": 1})
    bridge._handle_command("fotile/102FA/test/set", {"start_program": "超净洗"})
    assert len(controls(bridge)) == 1
    bridge._handle_sync("sync/102FA/test", {"WorkState": 3, "RunState": 0})
    bridge._handle_command("fotile/102FA/test/set", {"start_program": "超净洗"})
    assert len(controls(bridge)) == 2


def test_only_n10_and_stable_ids():
    bridge = ready()
    profile = bridge.profiles.get("102FA")
    def configs():
        return {t: json.loads(p) for t, p, _ in bridge.client.sent
                if "_start_program_" in t and p}
    bridge.discovery._done.clear()
    bridge.discovery.ensure(profile, "test", {})
    before = configs()
    assert len(before) == 14
    profile.programs = dict(reversed(list(profile.programs.items())))
    profile.programs["改名"] = profile.programs.pop("日常洗")
    bridge.client.sent.clear()
    bridge.discovery._done.clear()
    bridge.discovery.ensure(profile, "test", {})
    assert before.keys() == configs().keys()
    bridge.client.sent.clear()
    bridge._handle_sync("sync/1032A/other", {"WorkState": 1})
    bridge._handle_sync("sync/UNKNOWN/other", {"WorkState": 1})
    assert configs() == {}
    bridge._handle_command("fotile/1032A/other/set", {"start_program": "日常洗"})
    assert controls(bridge) == []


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
    bridge._handle_command("fotile/102FA/test/set", {"start_program": "日常洗"})
    assert controls(bridge) == []
    bridge._handle_sync("sync/102FA/test", {"WorkState": 1})
    bridge._handle_command("fotile/102FA/test/set", {"start_program": "日常洗"})
    assert controls(bridge) == []
    message(bridge, "fotile/availability/test", "online", retain=True)
    bridge._handle_command("fotile/102FA/test/set", {"start_program": "日常洗"})
    assert len(controls(bridge)) == 1


def test_device_ids_are_isolated_and_state_replay_cannot_override_safety():
    bridge = ready()
    bridge._handle_command("fotile/102FA/other/set", {"start_program": "日常洗"})
    assert controls(bridge) == []
    bridge._handle_sync("sync/102FA/test", {"WorkState": 2})
    message(bridge, "fotile/state/102FA/test", '{"WorkState":1}', retain=True)
    bridge._handle_command("fotile/102FA/test/set", {"start_program": "日常洗"})
    assert controls(bridge) == []
