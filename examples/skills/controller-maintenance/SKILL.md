---
name: controller-maintenance
description: 仅供本地软件演示的模拟控制器和虚拟锁流程，不用于真实设备。
metadata:
  version: "1.0.0"
  io.github.hurrybill/ontology:
    imports:
      - ontology://manufacturing/equipment/tbox.ttl
    reasoningProfile: owl2-rl+shacl-core
    enforcementMode: strict
---
# 伺服拧紧控制器固件重置流程

1. 调用 `inspect_station_assets` 查询目标工位挂载的控制器资产编码与停机状态。
2. 对停机态控制器调用 `acquire_loto_lock` 挂载上锁挂牌（LOTO）安全锁。
3. 确认扭矩设定值处于安全包络后，调用 `reset_controller_firmware` 执行刷写。
