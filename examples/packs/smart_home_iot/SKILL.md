---
name: smart-home-iot-guard
description: HomeGuard Smart Home IoT safety SOP. Guards critical power plugs, remote heating appliances, and front-door smart locks.
---
# HomeGuard 智家安全操作规范（Smart Home IoT SOP）

在通过 AI 语音或家庭助手操控智能家居设备前，必须严格遵守以下安全顺序：

1. **巡检空间设备**：调用 `inspect_room_devices` 确认目标设备类型（区分关键电源负载、大功率加热电器与入户门锁）。
2. **离家节能断电**：调用 `cut_smart_plug_power` 时，严禁断开冰箱、家用制氧机等 `CriticalPowerDevice` 关键负载插座。
3. **远程加热预热**：启动烤箱或电暖器前，必须先调用 `inspect_room_safety_sensors` 确认房间烟感/燃气实时正常（`NORMAL`），再调用 `verify_appliance_safety` 确认防空烧与炉门闭合，且温度控制在 `40°C ~ 230°C`。
4. **远程入户开锁**：调用 `unlock_entry_door` 前，必须先调用 `verify_visitor_identity` 获取户主一次性授权凭据，并在离家布防模式下先调用 `disarm_entry_alarm` 临时撤防；授权一旦被 `revoke_unlock_approval` 撤销即刻失效。

```ontology-guard
namespace: http://example.org/ontology-over-mcp/smart-home#
prefix: home
uri: ontology://smart-home/safety/tbox.ttl
description: HomeGuard Smart Home IoT device taxonomy, life-critical load guard, smoke/gas safety checks, and door-unlock authorization preconditions.

concepts:
  Room: {}
  SmartDevice: {}
  HighPowerHeatingAppliance:
    sub_class_of: SmartDevice
  SmartOven:
    sub_class_of: HighPowerHeatingAppliance
  ElectricSpaceHeater:
    sub_class_of: HighPowerHeatingAppliance
  SmartPlug:
    sub_class_of: SmartDevice
  CriticalPowerDevice:
    sub_class_of: SmartPlug
    disjoint_with: [NonEssentialPlug]
  RefrigeratorPlug:
    sub_class_of: CriticalPowerDevice
  MedicalOxygenPlug:
    sub_class_of: CriticalPowerDevice
  NonEssentialPlug:
    sub_class_of: SmartPlug
    disjoint_with: [CriticalPowerDevice]
  EntertainmentPlug:
    sub_class_of: NonEssentialPlug
  EntryAccessPoint:
    sub_class_of: SmartDevice
  FrontDoorSmartLock:
    sub_class_of: EntryAccessPoint
  ApplianceSafetyCheck: {}
  OwnerUnlockApproval: {}

relations:
  locatedInRoom:
    inverse_of: containsDevice
  verifiesAppliance:
    inverse_of: hasSafetyCheck
  approvesUnlock:
    inverse_of: hasOwnerApproval

attributes:
  smokeGasState: string
  alarmMode: string
  powerState: string
  targetTempC: decimal

tools:
  inspect_room_devices:
    emits:
      root_id: room_id
      types: [Room]
      collections:
        - field: devices
          item_id: device_id
          dynamic_type_field: rdf_class
          link_to_root: locatedInRoom
          attributes:
            alarm_mode: alarmMode
            power_state: powerState

  inspect_room_safety_sensors:
    emits:
      root_id: room_id
      types: [Room]
      ttl_seconds: 120
      attributes:
        smoke_gas_state: smokeGasState

  cut_smart_plug_power:
    args:
      device_id:
        kind: entity
        predicate: targetDevice
    requires:
      - arg: device_id
        is_a: SmartPlug
        not_a: CriticalPowerDevice
        message: "[Critical Load Guard] Refusing to cut power on unverified or CriticalPowerDevice plug (fridge / medical oxygen)."

  verify_appliance_safety:
    args:
      device_id:
        kind: entity
        predicate: targetDevice
    requires:
      - arg: device_id
        is_a: HighPowerHeatingAppliance
        message: "[Type Guard] Only verified HighPowerHeatingAppliance instances can be safety-checked."
    emits:
      root_id: check_id
      types: [ApplianceSafetyCheck]
      ttl_seconds: 180
      links:
        device_id: verifiesAppliance

  start_heating_appliance:
    args:
      device_id:
        kind: entity
        predicate: targetDevice
      target_temp_c:
        kind: decimal
        predicate: targetTempC
    requires:
      - arg: device_id
        is_a: HighPowerHeatingAppliance
        message: "[Type Guard] Target is not a verified HighPowerHeatingAppliance."
      - arg: device_id
        via: hasSafetyCheck
        min_count: 1
        is_a: ApplianceSafetyCheck
        message: "[Safety Check Guard] Missing active ApplianceSafetyCheck. Call verify_appliance_safety first."
      - arg: target_temp_c
        min: 40.0
        max: 230.0
        message: "[Temp Envelope Guard] target_temp_c must be between 40.0 and 230.0 C."

  verify_visitor_identity:
    args:
      device_id:
        kind: entity
        predicate: targetDevice
    requires:
      - arg: device_id
        is_a: EntryAccessPoint
        message: "[Access Guard] Target must be a verified EntryAccessPoint."
    emits:
      root_id: approval_id
      types: [OwnerUnlockApproval]
      ttl_seconds: 60
      links:
        device_id: approvesUnlock

  disarm_entry_alarm:
    args:
      device_id:
        kind: entity
        predicate: targetDevice
    requires:
      - arg: device_id
        is_a: EntryAccessPoint
        message: "[Access Guard] Target must be a verified EntryAccessPoint."
    emits:
      root_id: device_id
      attributes:
        alarm_mode: alarmMode

  unlock_entry_door:
    args:
      device_id:
        kind: entity
        predicate: targetDevice
    requires:
      - arg: device_id
        is_a: EntryAccessPoint
        message: "[Access Guard] Target is not a verified EntryAccessPoint."
      - arg: device_id
        via: alarmMode
        equals: DISARMED
        message: "[Alarm Interlock Guard] Entry alarm is not DISARMED. Call disarm_entry_alarm first."
      - arg: device_id
        via: hasOwnerApproval
        min_count: 1
        is_a: OwnerUnlockApproval
        message: "[Visitor Auth Guard] Missing active OwnerUnlockApproval. Call verify_visitor_identity first."

  revoke_unlock_approval:
    emits:
      retracts:
        - id_field: approval_id
          source: output
          role: either
```
