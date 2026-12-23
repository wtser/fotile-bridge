"""设备 MQTT 接入 + HA 命令桥。

设备连本地 mosquitto（1883），本模块：
  - 订阅 sync/#，把状态喂给 Discovery
  - 订阅 fotile/{pid}/{did}/set，把 HA 命令翻译成 control/... 报文
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from typing import Optional

from .config import Config
from .discovery import Discovery
from .profile import ProfileStore

LOG = logging.getLogger(__name__)

N10_WAKE_TIMEOUT = 15.0


class MqttBridge:
    def __init__(self, cfg: Config, profiles: ProfileStore):
        self.cfg = cfg
        self.profiles = profiles
        self.discovery = Discovery(self.publish, show_experimental=cfg.show_experimental)
        self.client = None
        self._state = {}  # (product, device) -> 合并后的状态
        self._programs = {}  # device_id -> 选中的程序名
        self._gsc_programs = {}  # device_id -> 选中的果蔬篮程序名
        self._params = {}  # device_id -> {字段: 值}，启动时带上
        self._online = {}  # device_id -> relay 发布的在线状态
        self._live_state = {}  # 仅设备实时 sync，retained 状态不能授权启动
        self._last_sync = {}
        self._start_pending = set()  # 发出启动后，等设备离开待机/暂停才解除锁定
        self._wake_requests = {}  # key -> 有期限的一次开机后启动请求
        self._n10_programs = {}
        self._program_state_sent = {}
        self._selection_path = os.path.join(cfg.data_dir, "n10_programs.json")
        self._load_programs()
        self.mirror = None

    # ---- paho ----

    def start(self) -> None:
        import paho.mqtt.client as mqtt

        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="fotile_bridge")
        client.on_connect = self._on_connect
        client.on_message = self._on_message
        client.connect("127.0.0.1", self.cfg.mqtt_port, keepalive=30)
        self.client = client
        client.loop_start()
        LOG.info("bridge connected to local broker :%s", self.cfg.mqtt_port)

    def _on_connect(self, client, userdata, flags, reason_code, properties=None):
        for key in list(self._wake_requests):
            self._cancel_wake(key, "MQTT reconnect")
        self._program_state_sent.clear()
        self._online.clear()
        self._last_sync.clear()
        self._live_state.clear()
        client.subscribe("fotile/availability/+")
        client.subscribe("sync/#")
        client.subscribe("fotile/state/#")
        client.subscribe("fotile/+/+/set")
        client.subscribe("fotile/+/+/raw")
        client.subscribe("fotile/+/+/program")
        client.subscribe("fotile/+/+/param")
        for did in self._n10_programs:
            self._publish_program(did)
        LOG.info("subscribed sync/#, fotile/state/#, fotile/+/+/set")

    def publish(self, topic: str, payload: str, retain: bool = False) -> None:
        if self.client is not None:
            self.client.publish(topic, payload, qos=0, retain=retain)

    # ---- 消息 ----

    def _on_message(self, client, userdata, msg):
        self._expire_wakes()
        topic = msg.topic
        raw = msg.payload.decode("utf-8", "replace")
        if topic.startswith("fotile/availability/"):
            did = topic.rsplit("/", 1)[-1]
            self._online[did] = raw == "online"
            if raw != "online":
                self._cancel_wake(("102FA", did), "device offline")
            return
        # 启动命令永远不能从 broker 的 retained 历史重放。
        parts = topic.split("/")
        if (len(parts) == 4 and parts[0] == "fotile" and parts[1].upper() == "102FA"
                and parts[3] == "set" and getattr(msg, "retain", False)):
            LOG.warning("ignored retained N10 command on %s", topic)
            return
        if topic.endswith("/program"):
            # select 可能发原始字符串，也可能发 JSON
            name = raw
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    name = str(parsed.get("program") or "")
                elif isinstance(parsed, str):
                    name = parsed
            except ValueError:
                pass
            name = name.strip().strip('"')
            parts = topic.split("/")
            if len(parts) == 4:
                if parts[1].upper() == "102FA":
                    self._select_n10(parts[2], name, retained=getattr(msg, "retain", False))
                    return
                self._programs[parts[2]] = name
                LOG.info("program selection only (no start): topic=%s program=%s", topic, name)
            return
        try:
            payload = json.loads(raw)
        except ValueError:
            LOG.debug("non-json message on %s", topic)
            return

        if not isinstance(payload, dict):
            return
        if topic.startswith("sync/"):
            self._handle_sync(topic, payload, live=not getattr(msg, "retain", False))
        elif topic.startswith("fotile/state/"):
            self._handle_retained_state(topic, payload)
        elif topic.startswith("fotile/") and topic.endswith("/param"):
            parts = topic.split("/")
            if len(parts) == 4 and isinstance(payload, dict):
                self._cancel_wake((parts[1].upper(), parts[2]), "parameters changed")
                self._params.setdefault(parts[2], {}).update(payload)
                LOG.info("param set for %s: %s", parts[2], payload)
        elif topic.startswith("fotile/") and topic.endswith("/program"):
            parts = topic.split("/")
            if len(parts) == 4:
                self._programs[parts[2]] = str(payload.get("program") or "")
                LOG.info("selected program %s for %s", self._programs[parts[2]], parts[2])
        elif topic.startswith("fotile/") and topic.endswith("/raw"):
            self._handle_raw(topic, payload)
        elif topic.startswith("fotile/") and topic.endswith("/set"):
            self._handle_command(topic, payload)

    def _handle_sync(self, topic: str, payload: dict, live: bool = True) -> None:
        self._expire_wakes()
        parts = topic.split("/")
        if len(parts) != 3:
            return
        product_id, device_id = parts[1].upper(), parts[2]
        key = (product_id, device_id)
        if live and product_id == "102FA":
            current = dict(self._live_state.get(key) or {})
            current.update(payload)
            self._live_state[key] = current
            # 要求当前状态字段也来自新鲜上报，普通心跳不延长启动许可。
            if "WorkState" in payload:
                self._last_sync[key] = time.monotonic()
                if key not in self._wake_requests and payload["WorkState"] in (2, 4, 6):
                    if key in self._start_pending:
                        LOG.info("N10 start observation device=%s WorkState=%s RunState=%s",
                                 device_id, payload["WorkState"], current.get("RunState"))
                    self._start_pending.discard(key)
            LOG.debug("N10 live sync device=%s safety=%s", device_id,
                      {k: current.get(k) for k in ("PowerSwitchAll", "WorkState", "RunState",
                       "ErrorNum", "AllowRemoteControl")})
            self._advance_wake(key, payload)
        merged = dict(self._state.get(key) or {})
        merged.update(payload)
        self._state[key] = merged

        # 保留合并后的状态，HA 重启后也能直接拿到数值
        self.publish(f"fotile/state/{product_id}/{device_id}", json.dumps(merged, ensure_ascii=False), True)

        # 镜像到方太云（App 显示在线）
        if self.mirror is not None:
            self.mirror.publish_state(product_id, device_id, merged)

        profile = self.profiles.get(product_id)
        if profile is None:
            LOG.info("no profile for product %s, using generic discovery", product_id)
            self.discovery.ensure_generic(product_id, device_id, merged)
            return
        self._sync_gsc_selection(profile, product_id, device_id, merged)
        self.discovery.ensure(profile, device_id, merged)
        if product_id == "102FA":
            self._publish_program(device_id)

    def _sync_gsc_selection(self, profile, product_id: str, device_id: str, state: dict) -> None:
        """设备自己启动果蔬篮程序时，把选择器同步成对应名字。"""
        gsc = profile.gsc or {}
        programs = gsc.get("programs") or {}
        mode = state.get("GSCWorkMode")
        if not programs or mode is None:
            return
        for name, spec in programs.items():
            spec_mode = spec.get("GSCWorkMode") if isinstance(spec, dict) else spec
            if spec_mode is not None and int(spec_mode) == int(mode):
                if self._gsc_programs.get(device_id) != name:
                    self._gsc_programs[device_id] = name
                    self.publish(f"fotile/{product_id}/{device_id}/gsc_program", name, True)
                return

    def _handle_retained_state(self, topic: str, payload: dict) -> None:
        parts = topic.split("/")
        if len(parts) != 4:
            return
        product_id, device_id = parts[2].upper(), parts[3]
        self._state[(product_id, device_id)] = dict(payload)
        profile = self.profiles.get(product_id)
        if profile is None:
            self.discovery.ensure_generic(product_id, device_id, payload)
        else:
            self.discovery.ensure(profile, device_id, payload)
            if product_id == "102FA":
                self._publish_program(device_id)

    def _handle_raw(self, topic: str, payload: dict) -> None:
        parts = topic.split("/")
        if len(parts) != 4:
            return
        self._cancel_wake((parts[1].upper(), parts[2]), "raw command")
        control_topic = f"control/{parts[1].upper()}/{parts[2]}"
        self.publish(control_topic, json.dumps(payload, ensure_ascii=False), False)
        LOG.info("raw command -> %s %s", control_topic, payload)

    def _handle_command(self, topic: str, payload: dict) -> None:
        self._expire_wakes()
        parts = topic.split("/")
        if len(parts) != 4:
            return
        product_id, device_id = parts[1].upper(), parts[2]
        profile = self.profiles.get(product_id)
        control_topic = f"control/{product_id}/{device_id}"

        if product_id == "102FA":
            LOG.info("N10 command received topic=%s keys=%s program=%s selected=%s pending=%s", topic,
                     list(payload), payload.get("start_program"), self._n10_programs.get(device_id),
                     "wake" if (product_id, device_id) in self._wake_requests else
                     "awaiting-device-report" if (product_id, device_id) in self._start_pending else "no")
            if "start_program" not in payload:
                self._cancel_wake((product_id, device_id), "new control command")
            elif set(payload) != {"start_program"}:
                return

        if "raw" in payload and isinstance(payload["raw"], dict):
            self.publish(control_topic, json.dumps(payload["raw"]), False)
            LOG.info("raw command -> %s %s", control_topic, payload["raw"])
            return

        if "gsc_program" in payload:
            name = str(payload.get("gsc_program") or "")
            self._gsc_programs[device_id] = name
            self.publish(f"fotile/{product_id}/{device_id}/gsc_program", name, True)
            LOG.info("selected gsc program %s for %s", name, device_id)
            return

        if profile is not None and any(k.startswith("gsc_") for k in payload):
            gsc = profile.gsc or {}
            programs = {str(k): v for k, v in (gsc.get("programs") or {}).items()}
            if "gsc_start" in payload:
                name = self._gsc_programs.get(device_id, "")
                spec = programs.get(name)
                if spec is None:
                    fallback = next(iter(programs), "")
                    if fallback:
                        LOG.warning("no gsc program selected for %s, fallback to %s", device_id, fallback)
                        name, spec = fallback, programs[fallback]
                if spec is None:
                    LOG.warning("unknown gsc program %s for %s", name, device_id)
                    return
                mode = spec.get("GSCWorkMode") if isinstance(spec, dict) else int(spec)
                body = {"GSCWorkMode": int(mode), "GSCWorkSta": 1, "PowerSwitchAll": 1}
                self.publish(control_topic, json.dumps(body), False)
                LOG.info("start gsc program %s (GSCWorkMode=%s)", name, body["GSCWorkMode"])
                return
            for key, value in (("gsc_pause", 2), ("gsc_resume", 1), ("gsc_stop", 0)):
                if key in payload:
                    self.publish(control_topic, json.dumps({"GSCWorkSta": value}), False)
                    LOG.info("gsc %s -> GSCWorkSta=%s", key, value)
                    return
            return

        if profile is not None and "start_program" in payload:
            requested = payload["start_program"]
            if isinstance(requested, str):
                LOG.warning("named start command rejected device=%s; select then start", device_id)
                return
            if product_id == "102FA":
                if set(payload) != {"start_program"} or type(requested) is not int:
                    return
                if requested != 1:
                    return
                if not self._can_start_n10(product_id, device_id):
                    return
            name = (self._n10_programs if product_id == "102FA" else self._programs).get(device_id, "")
            spec = (profile.programs or {}).get(name)
            if not spec and product_id != "102FA":
                # add-on 重启后 HA 不会重发未变化的 select 值，回退到第一个程序（日常洗）
                fallback = next(iter(profile.programs or {}), "")
                if fallback:
                    LOG.warning("no program selected for %s, fallback to %s", device_id, fallback)
                    name, spec = fallback, profile.programs[fallback]
            if not spec:
                LOG.warning("start rejected device=%s: no valid bridge selection (%s); select a program first", device_id, name)
                return
            params = self._params.get(device_id, {})
            store = params.get("StoreTotalTime")
            if store is None:
                store = self._state.get((profile.product_id, device_id), {}).get("StoreTotalTime", 1 if product_id == "102FA" else 10)
            try:
                body = {
                    "WorkMode": int(spec.get("WorkMode", 0)),
                    "WorkState": 1,
                    "AddFunL": int(spec.get("AddFunL", 1)),
                    "StoreTotalTime": int(store) if spec.get("store") else 0,
                    "PowerSwitchAll": 1,
                }
                if "AddFunH" in spec:
                    body["AddFunH"] = int(spec["AddFunH"])
            except (TypeError, ValueError, OverflowError):
                LOG.warning("start rejected device=%s: invalid program/storage parameters", device_id)
                return
            if product_id == "102FA":
                self._request_n10_start(device_id, name, body, profile)
                return
            self.publish(control_topic, json.dumps(body), False)
            LOG.info("start selected program %s (WorkMode=%s)", name, body["WorkMode"])
            return

        # 语义化命令：动态值直接写进 TSL 字段
        if "appointment" in payload:
            try:
                minutes = int(payload["appointment"])
            except (TypeError, ValueError):
                return
            self.publish(control_topic, json.dumps({"SetAppointmentTime": minutes}), False)
            LOG.info("appointment=%s -> %s", minutes, control_topic)
            return
        if profile is not None:
            known = {f.key for f in profile.fields}
            if payload and all(k in known for k in payload):
                self.publish(control_topic, json.dumps(payload), False)
                # 同步更新本地缓存，紧接着启动程序时能用上新值
                key = (profile.product_id, device_id)
                merged = dict(self._state.get(key) or {})
                merged.update(payload)
                self._state[key] = merged
                LOG.info("field command -> %s %s", control_topic, payload)
                return

        if profile is None or not profile.commands:
            # 没有映射时按原样下发，方便调试
            self.publish(control_topic, json.dumps(payload), False)
            LOG.info("passthrough command -> %s %s", control_topic, payload)
            return

        for name, value in payload.items():
            spec = profile.commands.get(name)
            if spec is None:
                continue
            if isinstance(spec, dict) and spec.get("sequence"):
                seq = spec["sequence"]
                delay = float(spec.get("delay_ms", 0)) / 1000.0
                for idx, item in enumerate(seq):
                    self.publish(control_topic, json.dumps(item), False)
                    LOG.info("sequence %s step %s -> %s", name, idx + 1, item)
                    if delay and idx < len(seq) - 1:
                        time.sleep(delay)
                continue
            options = spec.get("options") or {}
            body = options.get(str(value), spec.get("payload"))
            if body is None:
                continue
            self.publish(control_topic, json.dumps(body), False)
            LOG.info("mapped command %s=%s -> %s", name, value, body)

    def _load_programs(self):
        try:
            with open(self._selection_path, encoding="utf-8") as source:
                data = json.load(source)
            if not isinstance(data, dict) or data.get("version") != 1:
                return
            entries = data.get("programs", {})
            profile = self.profiles.get("102FA")
            if isinstance(entries, dict) and profile:
                self._n10_programs.update({did: name for did, name in entries.items()
                                       if isinstance(did, str) and isinstance(name, str)
                                       and name in profile.programs})
                self._programs.update(self._n10_programs)
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError) as exc:
            LOG.warning("N10 selection restore failed: %s", exc)

    def _save_programs(self):
        temporary = None
        try:
            os.makedirs(self.cfg.data_dir, exist_ok=True)
            profile = self.profiles.get("102FA")
            entries = {did: name for did, name in self._n10_programs.items()
                       if profile and name in profile.programs}
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.cfg.data_dir,
                                             prefix=".n10-programs-", delete=False) as target:
                temporary = target.name
                json.dump({"version": 1, "programs": entries}, target, ensure_ascii=False)
            os.replace(temporary, self._selection_path)
        except OSError as exc:
            LOG.warning("N10 selection persistence failed (memory only): %s", exc)
        finally:
            if temporary and os.path.exists(temporary):
                os.unlink(temporary)

    def _publish_program(self, device_id, force=False):
        # MQTT select 用字面 None 重置为 unknown，空串会被 HA 忽略。
        name = self._n10_programs.get(device_id) or "None"
        if force or self._program_state_sent.get(device_id) != name:
            self.publish(f"fotile/102FA/{device_id}/selected_program", name, True)
            self._program_state_sent[device_id] = name

    def _select_n10(self, device_id, name, retained=False):
        profile = self.profiles.get("102FA")
        previous = self._n10_programs.get(device_id)
        if not profile or name not in profile.programs:
            LOG.warning("N10 invalid selection rejected device=%s program=%s", device_id, name)
            self._publish_program(device_id, force=True)
            return
        if retained and previous is not None:
            # 迁移旧版 retained 命令时，本地已确认选择优先；不把命令当状态。
            LOG.info("N10 legacy retained selection ignored device=%s confirmed=%s", device_id, previous)
            self._publish_program(device_id, force=True)
            return
        if previous != name:
            self._cancel_wake(("102FA", device_id), "program selection changed")
        self._programs[device_id] = name
        self._n10_programs[device_id] = name
        self._save_programs()
        self._publish_program(device_id, force=True)
        LOG.info("program selection only (no start): device=%s program=%s changed=%s",
                 device_id, name, previous != name)

    def _cancel_wake(self, key, reason):
        request = self._wake_requests.pop(key, None)
        if request is not None:
            self._start_pending.discard(key)
            LOG.warning("N10 wake/start aborted device=%s program=%s reason=%s",
                        key[1], request["name"], reason)

    def _expire_wakes(self):
        now = time.monotonic()
        for key, request in list(self._wake_requests.items()):
            if now >= request["deadline"]:
                self._cancel_wake(key, "standby confirmation timeout (15s); no delayed start")

    def _can_start_n10(self, product_id: str, device_id: str, *, confirming=False) -> bool:
        key = (product_id, device_id)
        state = self._live_state.get(key, {})
        last = self._last_sync.get(key)
        reason = None
        if not self._online.get(device_id, False):
            reason = "offline"
        elif last is None or time.monotonic() - last > self.cfg.availability_fresh:
            reason = "missing/stale live WorkState"
        elif type(state.get("WorkState")) is not int or state["WorkState"] not in (0, 1, 3):
            reason = "unsafe WorkState"
        elif state.get("RunState", 0) != 0:
            reason = "running"
        elif state.get("ErrorNum", 0) != 0:
            reason = "device error"
        elif state.get("AllowRemoteControl", 1) != 1:
            reason = "remote control denied"
        elif not confirming and key in self._start_pending:
            reason = "duplicate/pending start"
        elif not confirming and state["WorkState"] == 0 and state.get("PowerSwitchAll") != 0:
            reason = "power-off not confirmed"
        elif state["WorkState"] in (1, 3) and state.get("PowerSwitchAll", 1) != 1:
            reason = "power/state inconsistent"
        if reason:
            LOG.warning("N10 start rejected device=%s reason=%s state=%s", device_id, reason, state)
        return reason is None

    def _request_n10_start(self, device_id, name, body, profile):
        key = ("102FA", device_id)
        self._start_pending.add(key)
        if self._live_state[key]["WorkState"] != 0:
            self._send_n10_start(key, name, body)
            return
        # 只用 profile 中已经验证的开机命令；不以本地缓存或固定 sleep 当作开机成功。
        power = profile.commands.get("power", {}).get("options", {}).get("on")
        if power != {"PowerSwitchAll": 1}:
            self._start_pending.discard(key)
            LOG.warning("N10 start rejected: unsupported power-on mapping")
            return
        self._wake_requests[key] = {
            "name": name, "body": body, "deadline": time.monotonic() + N10_WAKE_TIMEOUT,
            "standby_seen": False, "power_seen": False,
        }
        self.publish(f"control/102FA/{device_id}", json.dumps(power), False)
        LOG.info("N10 wake sent device=%s program=%s body=%s waiting live standby (15s)",
                 device_id, name, power)

    def _advance_wake(self, key, payload):
        self._expire_wakes()
        request = self._wake_requests.get(key)
        if request is None:
            return
        state = self._live_state[key]
        if (state.get("WorkState") not in (0, 1) or state.get("RunState", 0) != 0
                or state.get("ErrorNum", 0) != 0 or state.get("AllowRemoteControl", 1) != 1):
            self._cancel_wake(key, "unsafe live state changed")
            return
        if request["power_seen"] and payload.get("PowerSwitchAll") == 0:
            self._cancel_wake(key, "power turned off while waiting")
            return
        if payload.get("PowerSwitchAll") == 1:
            request["power_seen"] = True
        if payload.get("WorkState") == 1:
            request["standby_seen"] = True
        if request["standby_seen"] and state.get("WorkState") == 0:
            self._cancel_wake(key, "left confirmed standby")
            return
        if not (request["standby_seen"] and request["power_seen"]):
            return
        if not self._can_start_n10(*key, confirming=True):
            self._cancel_wake(key, "standby safety check failed")
            return
        self._wake_requests.pop(key)
        self._send_n10_start(key, request["name"], request["body"])

    def _send_n10_start(self, key, name, body):
        topic = f"control/{key[0]}/{key[1]}"
        self.publish(topic, json.dumps(body), False)
        LOG.info("N10 start sent topic=%s program=%s body=%s; awaiting device running report",
                 topic, name, json.dumps(body, ensure_ascii=False))
