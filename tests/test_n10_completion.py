"""N10 完成状态的离线测试，不连接 MQTT、HA 或设备。"""
import json
import os
import sys

import pytest
from jinja2 import Environment, StrictUndefined

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "fotile_bridge"))

from app.config import Config
from app.mqtt_bridge import MqttBridge
from app.profile import ProfileStore

PROFILE_DIR = os.path.join(os.path.dirname(__file__), "..", "fotile_bridge", "app", "profiles")
TOPIC = "homeassistant/binary_sensor/fotile_102FA_N10TEST_wash_complete/config"


def make_bridge():
    bridge = MqttBridge(Config(), ProfileStore(PROFILE_DIR))
    sent = []
    bridge.discovery.publish = lambda *args: sent.append(args)
    bridge.publish = lambda *args: sent.append(args)
    return bridge, sent


def completion_config(sent):
    return json.loads(next(payload for topic, payload, _ in sent if topic == TOPIC))


def completion_template():
    bridge, sent = make_bridge()
    bridge._handle_sync("sync/102FA/N10TEST", {})
    return Environment(undefined=StrictUndefined).from_string(
        completion_config(sent)["value_template"]
    )


def test_completion_discovered_even_before_workstate_and_uses_existing_availability():
    bridge, sent = make_bridge()
    bridge._handle_sync("sync/102FA/N10TEST", {})
    config = completion_config(sent)
    assert config["name"] == "洗碗完成"
    assert config["unique_id"] == config["object_id"] == "fotile_102FA_N10TEST_wash_complete"
    assert config["device_class"] == "motion"
    assert config.get("enabled_by_default", True) is True
    assert config["state_topic"] == "fotile/state/102FA/N10TEST"
    assert config["availability_topic"] == "fotile/availability/N10TEST"
    assert config["payload_available"] == "online"
    assert config["payload_not_available"] == "offline"
    assert config["payload_on"] == "ON"
    assert config["payload_off"] == "OFF"
    assert config["device"]["identifiers"] == ["fotile_N10TEST"]
    assert next(retain for topic, _, retain in sent if topic == TOPIC) is True
    assert "force_update" not in config
    assert "off_delay" not in config


@pytest.mark.parametrize("value", [4, "4"])
def test_only_completion_values_turn_on(value):
    assert completion_template().render(value_json={"WorkState": value}) == "ON"


@pytest.mark.parametrize("value", [
    0, 1, 2, 3, 6, "0", "1", "2", "3", "6", None, True, False,
    -1, 5, 4.1, "4.1", "4.0", "04", " 4 ", "", "unknown", [], {}, [4],
])
def test_other_and_invalid_values_turn_off(value):
    assert completion_template().render(value_json={"WorkState": value}) == "OFF"


@pytest.mark.parametrize("payload", [{}, None, [], "invalid", 4])
def test_missing_workstate_turns_off(payload):
    assert completion_template().render(value_json=payload) == "OFF"


def test_missing_json_turns_off():
    assert completion_template().render() == "OFF"


def test_running_complete_repeat_and_reset_are_states_without_added_messages():
    bridge, sent = make_bridge()
    bridge._handle_sync("sync/102FA/N10TEST", {"WorkState": 2})
    template = Environment().from_string(completion_config(sent)["value_template"])
    assert template.render(value_json={"WorkState": 2}) == "OFF"
    for value, expected in [(4, "ON"), (4, "ON"), ("4", "ON"), (1, "OFF")]:
        sent.clear()
        bridge._handle_sync("sync/102FA/N10TEST", {"WorkState": value})
        assert sent == [("fotile/state/102FA/N10TEST", json.dumps({"WorkState": value}), True)]
        assert template.render(value_json=json.loads(sent[0][1])) == expected


def test_retained_completion_restores_on_without_a_new_cycle():
    bridge, sent = make_bridge()
    bridge._handle_retained_state("fotile/state/102FA/N10TEST", {"WorkState": "4"})
    config = completion_config(sent)
    assert Environment().from_string(config["value_template"]).render(
        value_json={"WorkState": "4"}
    ) == "ON"
    assert not any(topic.startswith("control/") for topic, _, _ in sent)


def test_partial_update_preserves_existing_workstate_merge_behavior():
    bridge, sent = make_bridge()
    bridge._handle_sync("sync/102FA/N10TEST", {"WorkState": 4})
    template = Environment().from_string(completion_config(sent)["value_template"])
    sent.clear()
    bridge._handle_sync("sync/102FA/N10TEST", {"ClRemTime": 0})
    assert len(sent) == 1
    state = json.loads(sent[0][1])
    assert state == {"WorkState": 4, "ClRemTime": 0}
    assert template.render(value_json=state) == "ON"


def test_completion_identity_is_separate_per_device():
    bridge, sent = make_bridge()
    for device in ["N10TEST", "ANOTHER"]:
        bridge._handle_sync(f"sync/102FA/{device}", {"WorkState": 4})
    configs = [json.loads(payload) for topic, payload, _ in sent if "_wash_complete/config" in topic]
    assert {c["unique_id"] for c in configs} == {
        "fotile_102FA_N10TEST_wash_complete", "fotile_102FA_ANOTHER_wash_complete",
    }


@pytest.mark.parametrize("product", ["1032A", "9999X"])
def test_other_models_do_not_get_completion_sensor(product):
    bridge, sent = make_bridge()
    bridge._handle_sync(f"sync/{product}/OTHER", {"WorkState": 4})
    assert not any("_wash_complete/" in topic for topic, _, _ in sent)
