"""格力空调协议扩展：轮询 UDP 7000 上内置 HA 集成未暴露的字段（化霜 Defrost）。

内置 gree 集成只映射 climate + 4 个 switch，但设备状态响应里还支持
"Defrost" 列（0/1，1=化霜中）。这里复用 gree 的 V3 协议：广播/单播 scan →
bind 拿 device key → 用 device key 加密 status 请求，读取 Defrost 并通过
MQTT Discovery 暴露成 binary_sensor。
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import socket

from .config import Config

LOG = logging.getLogger(__name__)

GENERIC_KEY = b"a3K8Bx%2r8Y7#xDh"  # 所有格力的通用 scan/bind 密钥
STATUS_COLS = ["Defrost", "TemSen", "TemUn", "TemRec"]


def _encrypt(data: dict, key: bytes) -> str:
    from Crypto.Cipher import AES

    raw = json.dumps(data).encode()
    pad = 16 - len(raw) % 16
    raw += bytes([pad]) * pad
    return base64.b64encode(AES.new(key, AES.MODE_ECB).encrypt(raw)).decode()


def _decrypt(pack: str, key: bytes) -> dict:
    from Crypto.Cipher import AES

    raw = AES.new(key, AES.MODE_ECB).decrypt(base64.b64decode(pack))
    text = raw.decode("utf-8", "ignore")
    return json.loads(text[: text.rindex("}") + 1])


class GreeClient:
    """最小化的格力 V3 客户端（同步阻塞，调用方用 to_thread 包装）。"""

    def __init__(self, host: str, port: int = 7000, timeout: float = 3.0):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.mac = ""
        self.name = ""
        self.key = b""

    def _request(self, payload: dict) -> dict:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(self.timeout)
        try:
            sock.sendto(json.dumps(payload).encode(), (self.host, self.port))
            data, _ = sock.recvfrom(16384)
            return json.loads(data)
        finally:
            sock.close()

    def scan(self) -> dict:
        outer = self._request({"t": "scan"})
        inner = _decrypt(outer["pack"], GENERIC_KEY)
        if inner.get("t") != "dev":
            raise ValueError(f"unexpected scan reply: {inner.get('t')}")
        self.mac = inner.get("mac", "")
        self.name = inner.get("name", "") or self.mac
        return inner

    def bind(self) -> None:
        if not self.mac:
            self.scan()
        outer = self._request({
            "t": "pack", "i": 1, "uid": 0, "cid": "app",
            "tcid": self.mac,
            "pack": _encrypt({"t": "bind", "mac": self.mac, "uid": 0}, GENERIC_KEY),
        })
        inner = _decrypt(outer["pack"], GENERIC_KEY)
        if inner.get("t") != "bindok" or not inner.get("key"):
            raise ValueError(f"bind failed: {inner.get('t')}")
        self.key = inner["key"].encode()

    def status(self, cols: list[str] | None = None) -> dict:
        if not self.key:
            self.bind()
        cols = cols or STATUS_COLS
        outer = self._request({
            "t": "pack", "i": 0, "uid": 0, "cid": "app",
            "tcid": self.mac,
            "pack": _encrypt({"t": "status", "mac": self.mac, "cols": cols}, self.key),
        })
        inner = _decrypt(outer["pack"], self.key)
        if inner.get("t") != "dat":
            raise ValueError(f"status failed: {inner.get('t')}")
        return dict(zip(inner.get("cols") or [], inner.get("dat") or []))


class GreeDefrostPoller:
    POLL_COLS = ["Defrost"]

    def __init__(self, cfg: Config, publish):
        self.cfg = cfg
        self.publish = publish
        self.client = GreeClient(cfg.gree_host)
        self._discovered = False
        self._fails = 0

    def _availability(self, online: bool) -> None:
        self.publish(self._topic("availability"), "online" if online else "offline", True)

    def _topic(self, suffix: str) -> str:
        return f"gree/{self.client.mac}/{suffix}"

    def _publish_discovery(self) -> None:
        node = f"gree_{self.client.mac}_defrost"
        payload = {
            "name": "化霜中",
            "unique_id": node,
            "object_id": node,
            "state_topic": self._topic("defrost"),
            "payload_on": "1",
            "payload_off": "0",
            "availability_topic": self._topic("availability"),
            "payload_available": "online",
            "payload_not_available": "offline",
            "device_class": "running",
            "icon": "mdi:snowflake-melt",
            "device": {
                "identifiers": [f"gree_{self.client.mac}_ext"],
                "name": f"格力空调 {self.client.name}（协议扩展）",
                "manufacturer": "Gree",
                "model": self.client.name,
            },
        }
        self.publish(f"homeassistant/binary_sensor/{node}/config",
                     json.dumps(payload, ensure_ascii=False), True)
        self._discovered = True

    async def poll_once(self) -> None:
        data = await asyncio.to_thread(self.client.status, self.POLL_COLS)
        if "Defrost" not in data:
            raise ValueError(f"no Defrost in reply: {data}")
        if not self._discovered:
            self._publish_discovery()
        self.publish(self._topic("defrost"), "1" if int(data["Defrost"]) else "0", True)
        self._availability(True)
        self._fails = 0
        LOG.info("gree %s defrost=%s", self.client.mac, data["Defrost"])

    async def run(self) -> None:
        LOG.info("gree defrost poller started for %s", self.cfg.gree_host)
        while True:
            try:
                await self.poll_once()
            except Exception as exc:  # noqa: BLE001
                self._fails += 1
                LOG.warning("gree poll failed (%s): %s", self._fails, exc)
                if self._fails == 1:
                    try:
                        self.client.key = b""
                        await asyncio.to_thread(self.client.scan)
                        if self._discovered:
                            self._discovered = False
                    except Exception as exc2:  # noqa: BLE001
                        LOG.warning("gree rescan failed: %s", exc2)
                if self._fails >= 3:
                    self._availability(False)
            await asyncio.sleep(max(5, self.cfg.gree_poll_seconds))
