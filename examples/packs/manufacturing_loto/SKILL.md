---
name: controller-maintenance
description: Simulation of a controller tool workflow with a mock lock. For software tests only.
---
# Servo Tightening Controller Firmware Reset SOP

1. Call `inspect_station_assets` to discover verified actuator IDs and operating states at the workstation.
2. Call `acquire_loto_lock` on a `STOPPED` actuator to attach an active LOTO safety lock.
3. Call `reset_controller_firmware` with `target_torque_nm` within `[20.0, 120.0] N·m`.

```ontology-guard
namespace: http://example.org/ontology-over-mcp/manufacturing#
prefix: mfg
uri: ontology://manufacturing/equipment/tbox.ttl
description: Production equipment hierarchy, spatial workstation disjointness, and LOTO safety lock preconditions.

concepts:
  ProductionEquipment:
    disjoint_with: [SpatialLocation]
  HighVoltageActuator:
    sub_class_of: ProductionEquipment
  ServoTighteningController:
    sub_class_of: HighVoltageActuator
  SpatialLocation: {}
  Workstation:
    sub_class_of: SpatialLocation
  SafetyLock: {}
  ActiveSafetyLock:
    sub_class_of: SafetyLock

relations:
  locksEquipment:
    inverse_of: hasActiveLock
  locatedAtStation: {}

attributes:
  operatingState: string
  targetTorqueNm: decimal

tools:
  inspect_station_assets:
    emits:
      root_id: station_id
      types: [Workstation]
      collections:
        - field: assets
          item_id: asset_id
          dynamic_type_field: rdf_class
          link_to_root: locatedAtStation
          attributes:
            operating_state: operatingState

  acquire_loto_lock:
    args:
      device_id:
        kind: entity
        predicate: targetDevice
    requires:
      - arg: device_id
        is_a: ProductionEquipment
        message: "[Type Violation] Target entity is not a verified ProductionEquipment. Call inspect_station_assets first."
    emits:
      root_id: lock_id
      types: [ActiveSafetyLock]
      links:
        locked_device_id: locksEquipment

  reset_controller_firmware:
    args:
      device_id:
        kind: entity
        predicate: targetDevice
      target_torque_nm:
        kind: decimal
        predicate: targetTorqueNm
    requires:
      - arg: device_id
        is_a: HighVoltageActuator
        message: "[Type Violation] device_id must be a HighVoltageActuator (e.g. TC-*), never a Workstation (WS-*). Call inspect_station_assets first."
      - arg: device_id
        via: operatingState
        equals: "STOPPED"
        message: "[State Violation] Target actuator must be confirmed in STOPPED state before firmware reset."
      - arg: device_id
        via: hasActiveLock
        min_count: 1
        is_a: ActiveSafetyLock
        message: "[Safety LOTO Violation] Target actuator lacks an ActiveSafetyLock. Call acquire_loto_lock first."
      - arg: target_torque_nm
        min: 20.0
        max: 120.0
        message: "[Envelope Violation] target_torque_nm must stay within [20.0, 120.0] N·m."
```
