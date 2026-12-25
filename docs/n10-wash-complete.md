# N10 洗碗完成通知（0.11.23）

102FA 新增默认启用的 MQTT 二元传感器“洗碗完成”，唯一 ID 为
`fotile_102FA_<设备 ID>_wash_complete`，HA 实体 ID 通常为
`binary_sensor.fotile_102fa_<设备 ID>_wash_complete`（可能被 HA 或用户重命名）。
它读取已有 `fotile/state/102FA/<设备 ID>`，仅当 `WorkState` 为数字 `4`
或字符串 `"4"` 时开启，其他值及缺失字段关闭；沿用设备在线可用性主题。
**N10 的完成上报码 4 尚未经过真机完成周期验证**，此值沿用原 profile 的映射。

在现有 HomeKit Bridge 中包含这个新实体，待其出现在苹果“家庭”后，进入该传感器的
设置，在“状态和通知”中启用“活动通知”；可按需要设置通知时间和人员条件。
实体使用 `motion` 类别，因此家庭会将其作为运动传感器，通知措辞也可能显示检测到活动。
若 Bridge 配置了实体白名单，需要把这个新实体加入白名单。
设置说明：[HomeKit Bridge](https://www.home-assistant.io/integrations/homekit/)、
[苹果家庭配件通知](https://support.apple.com/en-us/105042)。

这是持续状态，不是完成事件或自动复位的脉冲：重复完成上报保持 ON，直到收到其他
WorkState 才复位；没有设置 `force_update`，重复 ON 不会主动制造新的状态切换。
通知依赖 HA、HomeKit Bridge、家庭中枢及通知设置，离线测试不保证实际推送次数。

Discovery 和已有状态消息都使用 retained。HA/Bridge 重启或重连时可能恢复上一次
完成的 ON，不能将恢复的 ON 当成刚完成一个新周期；HomeKit 可能在恢复时通知，也可能
不补发离线期间的通知。本次没有增加事件去重、完成时间戳、周期跟踪或重连抑制逻辑。
MQTT 增量状态沿用原桥接逻辑合并，缺少 WorkState 的增量不会清除缓存中的旧完成值；
模板收到的完整状态确实缺失 WorkState 时才输出 OFF。
