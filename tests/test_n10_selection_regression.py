"""0.11.18 选择状态回归；不连接 MQTT 或设备。"""
import json
import pytest

from test_bridge import FakeClient, PROFILE_DIR
from app.config import Config
from app.mqtt_bridge import MqttBridge
from app.profile import ProfileStore
from test_n10_buttons import controls, message, press


def bridge_at(path):
    bridge = MqttBridge(Config(data_dir=str(path)), ProfileStore(PROFILE_DIR))
    bridge.client = FakeClient()
    message(bridge, "fotile/availability/test", "online")
    message(bridge, "sync/102FA/test", '{"WorkState":0,"PowerSwitchAll":0}')
    bridge.client.sent.clear()
    return bridge


def test_same_selection_during_wake_does_not_cancel(tmp_path):
    bridge = bridge_at(tmp_path)
    message(bridge, "fotile/102FA/test/program", "日常洗")
    press(bridge)
    message(bridge, "fotile/102FA/test/program", "日常洗")
    message(bridge, "sync/102FA/test", '{"WorkState":1,"PowerSwitchAll":1}')
    assert len(controls(bridge)) == 2
    assert controls(bridge)[1][0]["WorkMode"] == 0


def test_selection_survives_restart_without_command_replay(tmp_path):
    first = bridge_at(tmp_path)
    message(first, "fotile/102FA/test/program", "超净洗")
    second = bridge_at(tmp_path)
    assert second._programs["test"] == "超净洗"
    # 旧 broker 的 retained 命令不能覆盖本地已确认选择。
    message(second, "fotile/102FA/test/program", "日常洗", retain=True)
    assert second._programs["test"] == "超净洗"
    press(second)
    message(second, "sync/102FA/test", '{"WorkState":1,"PowerSwitchAll":1}')
    assert controls(second)[-1][0]["WorkMode"] == 2


def test_discovery_uses_confirmed_selection_state(tmp_path):
    bridge = bridge_at(tmp_path)
    bridge.discovery._done.clear()
    bridge.discovery.ensure(bridge.profiles.get("102FA"), "test", {})
    cfg = next(json.loads(p) for t, p, _ in bridge.client.sent
               if t == "homeassistant/select/fotile_102FA_test_program/config")
    assert cfg["state_topic"] == "fotile/102FA/test/selected_program"
    assert cfg["optimistic"] is False
    assert cfg["retain"] is False
    message(bridge, cfg["command_topic"], "超净洗")
    assert (cfg["state_topic"], "超净洗", True) in bridge.client.sent
    assert not controls(bridge)


@pytest.mark.parametrize("raw", ["日常洗", '"日常洗"', '{"program":"日常洗"}'])
def test_same_value_formats_do_not_cancel_and_changed_value_still_cancels(tmp_path, raw):
    bridge = bridge_at(tmp_path)
    message(bridge, "fotile/102FA/test/program", "日常洗")
    press(bridge)
    message(bridge, "fotile/102FA/test/program", raw)
    assert bridge._wake_requests
    message(bridge, "fotile/102FA/test/program", "超净洗")
    message(bridge, "sync/102FA/test", '{"WorkState":1,"PowerSwitchAll":1}')
    assert controls(bridge) == [({"PowerSwitchAll": 1}, False)]


def test_unknown_invalid_or_corrupt_selection_never_defaults_or_autostarts(tmp_path):
    (tmp_path / "n10_programs.json").write_text("invalid json")
    bridge = bridge_at(tmp_path)
    message(bridge, "fotile/102FA/test/program", "invalid program")
    assert ("fotile/102FA/test/selected_program", "None", True) in bridge.client.sent
    press(bridge)
    assert controls(bridge) == []
    message(bridge, "fotile/102FA/test/program", "超净洗")
    message(bridge, "fotile/102FA/test/program", "invalid program")
    assert bridge._programs["test"] == "超净洗"
    restored = bridge_at(tmp_path)
    assert not controls(restored)
    assert restored._programs["test"] == "超净洗"


def test_legacy_retained_selection_only_migrates_when_no_confirmed_selection(tmp_path):
    bridge = bridge_at(tmp_path)
    message(bridge, "fotile/102FA/test/program", "超净洗", retain=True)
    assert bridge._programs["test"] == "超净洗"
    message(bridge, "fotile/102FA/test/program", "日常洗", retain=True)
    assert bridge._programs["test"] == "超净洗"
    assert controls(bridge) == []


def test_persistence_is_n10_only_and_state_topic_is_bridged(tmp_path):
    from pathlib import Path
    bridge = bridge_at(tmp_path)
    message(bridge, "fotile/1032A/other/program", "日常洗")
    message(bridge, "fotile/102FA/test/program", "超净洗")
    saved = json.loads((tmp_path / "n10_programs.json").read_text())
    assert saved == {"version": 1, "programs": {"test": "超净洗"}}
    assert "topic fotile/+/+/selected_program out 0" in (Path(PROFILE_DIR).parents[1] / "run.sh").read_text()
    message(bridge, "fotile/1032A/test/program", "日常洗")
    press(bridge)
    message(bridge, "sync/102FA/test", '{"WorkState":1,"PowerSwitchAll":1}')
    assert controls(bridge)[-1][0]["WorkMode"] == 2


def test_reconnect_republishes_confirmed_selection_without_starting(tmp_path):
    from types import SimpleNamespace
    bridge = bridge_at(tmp_path)
    message(bridge, "fotile/102FA/test/program", "日常洗")
    bridge.client.sent.clear()
    bridge._on_connect(SimpleNamespace(subscribe=lambda _: None), None, None, 0)
    assert ("fotile/102FA/test/selected_program", "日常洗", True) in bridge.client.sent
    press(bridge)  # 选择持久化不等于实时在线/安全状态仍有效
    assert controls(bridge) == []


def test_work_state_before_power_confirmation_is_supported(tmp_path):
    bridge = bridge_at(tmp_path)
    message(bridge, "fotile/102FA/test/program", "日常洗")
    press(bridge)
    message(bridge, "sync/102FA/test", '{"WorkState":1}')
    assert len(controls(bridge)) == 1
    message(bridge, "sync/102FA/test", '{"PowerSwitchAll":1}')
    assert len(controls(bridge)) == 2


def test_failed_persistence_keeps_confirmed_memory_selection(tmp_path, caplog):
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("test")
    bridge = bridge_at(blocked)
    message(bridge, "fotile/102FA/test/program", "超净洗")
    assert bridge._programs["test"] == "超净洗"
    assert ("fotile/102FA/test/selected_program", "超净洗", True) in bridge.client.sent
    assert "persistence failed" in caplog.text
    assert not controls(bridge)
