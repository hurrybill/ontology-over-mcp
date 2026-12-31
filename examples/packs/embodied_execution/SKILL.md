---
name: embodied-execution-guard
description: EmbodiOS Ontology-Driven Embodied Execution SOP. Unifies Capability Ontology, End-Effector & MCP Tool Ontology, and closed-loop kinematic/safety Execution Ontology.
---
# EmbodiOS 具身智能本体驱动执行规范（Capability + Tool + Execution SOP）

在驱动双臂全向移动具身机器人执行物理移动、抓取、快换与人机交互技能时，由**能力本体 + 工具本体 + 执行本体**统一调度并强制守护以下闭环：

1. **本体自检与能力匹配**：调用 `inspect_robot_embodiment` 感知底盘急停状态、双臂当前挂载的物理末端工具（`CompliantForceGripperTool` / `VacuumSuctionTool` / `HeavyTorqueClampTool`）及其提供的具身能力（`providesCapability`），并与目标物体所需的物理能力（`requiresCapability`）匹配。
2. **末端工具自动快换**：当目标物体（如 `HeavyPayloadObject`）所需能力超出当前挂载工具时，必须先在空手状态（`holdingObject` 为空）下导航至 `ToolChangerRackZone` 调用 `equip_end_effector_tool` 完成工具切换。
3. **可达域与无碰撞轨迹闭环**：任何抓取、放置或递交动作执行前，底盘必须通过 `navigate_base_to_zone` 到达目标所在作业区，通过 `perceive_workspace_zone` 确认实时 `humanSafetyState == "COLLAB_SAFE"`，并调用 `plan_collision_free_motion` 获取当次有效逆运动学轨迹凭据。
4. **人机物理安全红线**：严禁对 `DirectHandoverProhibitedObject`（如裸露锋利刀具 `ExposedChefKnife`）调用 `execute_human_handover`，执行引擎必须自动降级切换为 `execute_place_on_surface` 放入防割安全托盘。

```ontology-guard
namespace: http://example.org/ontology-over-mcp/embodied#
prefix: emb
uri: ontology://embodied-ai/execution/tbox.ttl
description: EmbodiOS Embodied AI Capability Ontology, End-Effector & Action Tool Ontology, and closed-loop Execution Ontology.

concepts:
  EmbodiedCapability: {}
  LocomotionCapability:
    sub_class_of: EmbodiedCapability
  OmniNavigationCapability:
    sub_class_of: LocomotionCapability
  ManipulationCapability:
    sub_class_of: EmbodiedCapability
  HumanInteractionCapability:
    sub_class_of: EmbodiedCapability
  SafeHumanHandoverCapability:
    sub_class_of: HumanInteractionCapability
  CompliantForcePinchCapability:
    sub_class_of: ManipulationCapability
    disjoint_with: [VacuumPlanarSuctionCapability, HeavyRigidClampCapability]
  CompliantPinchAndHandoverCapability:
    sub_class_of: [CompliantForcePinchCapability, SafeHumanHandoverCapability]
  VacuumPlanarSuctionCapability:
    sub_class_of: ManipulationCapability
    disjoint_with: [CompliantForcePinchCapability, HeavyRigidClampCapability]
  HeavyRigidClampCapability:
    sub_class_of: ManipulationCapability
    disjoint_with: [CompliantForcePinchCapability, VacuumPlanarSuctionCapability]

  EndEffectorTool: {}
  CompliantForceGripperTool:
    sub_class_of: EndEffectorTool
    disjoint_with: [VacuumSuctionTool, HeavyTorqueClampTool]
  VacuumSuctionTool:
    sub_class_of: EndEffectorTool
    disjoint_with: [CompliantForceGripperTool, HeavyTorqueClampTool]
  HeavyTorqueClampTool:
    sub_class_of: EndEffectorTool
    disjoint_with: [CompliantForceGripperTool, VacuumSuctionTool]

  RoboticComponent: {}
  MobileBase:
    sub_class_of: RoboticComponent
  OmniMobileBase:
    sub_class_of: MobileBase
  ManipulatorArm:
    sub_class_of: RoboticComponent

  WorkspaceZone: {}
  ToolChangerRackZone:
    sub_class_of: WorkspaceZone
  HumanCollabZone:
    sub_class_of: WorkspaceZone
  PlacementSurface: {}
  SafePlacementSurface:
    sub_class_of: PlacementSurface

  ManipulableObject: {}
  FragileLiquidVessel:
    sub_class_of: ManipulableObject
  HotLatteCup:
    sub_class_of: FragileLiquidVessel
  SmoothPlanarObject:
    sub_class_of: ManipulableObject
  FramelessGlassTablet:
    sub_class_of: SmoothPlanarObject
  HeavyPayloadObject:
    sub_class_of: ManipulableObject
  HeavyBatteryModule:
    sub_class_of: HeavyPayloadObject
  DirectHandoverProhibitedObject:
    sub_class_of: ManipulableObject
  SharpHazardObject:
    sub_class_of: DirectHandoverProhibitedObject
  ExposedChefKnife:
    sub_class_of: SharpHazardObject

  CollisionFreeMotionPlan: {}

relations:
  providesCapability:
    inverse_of: providedByTool
  requiresCapability:
    inverse_of: capabilityRequiredBy
  mountedOnBase:
    inverse_of: carriesArm
  equippedTool:
    inverse_of: attachedToArm
  storedInToolZone:
    inverse_of: hostsStandbyTool
  atZone:
    inverse_of: hostedBase
  locatedInZone:
    inverse_of: containsEntity
  holdingObject:
    inverse_of: heldByArm
  plansMotionForArm:
    inverse_of: hasVerifiedMotionPlan

attributes:
  eStopState: string
  humanSafetyState: string
  linearSpeedMps: decimal
  gripForceN: decimal
  suctionKpa: decimal
  clampForceN: decimal
  handoverSpeedMps: decimal

tools:
  inspect_robot_embodiment:
    emits:
      root_id: base_id
      types: [MobileBase]
      attributes:
        e_stop_state: eStopState
      collections:
        - field: arms
          item_id: arm_id
          dynamic_type_field: rdf_class
          link_to_root: mountedOnBase
          links:
            equipped_tool_id: equippedTool
        - field: tools
          item_id: tool_id
          dynamic_type_field: rdf_class
          links:
            capability_id: providesCapability
        - field: capabilities
          item_id: capability_id
          dynamic_type_field: rdf_class

  perceive_workspace_zone:
    emits:
      root_id: zone_id
      types: [WorkspaceZone]
      ttl_seconds: 120
      attributes:
        human_safety_state: humanSafetyState
      collections:
        - field: objects
          item_id: object_id
          dynamic_type_field: rdf_class
          link_to_root: locatedInZone
          links:
            required_capability_id: requiresCapability
        - field: surfaces
          item_id: surface_id
          dynamic_type_field: rdf_class
          link_to_root: locatedInZone

  navigate_base_to_zone:
    args:
      base_id:
        kind: entity
        predicate: targetBase
      target_zone_id:
        kind: entity
        predicate: targetZone
      speed_mps:
        kind: decimal
        predicate: linearSpeedMps
    requires:
      - arg: base_id
        is_a: MobileBase
      - arg: base_id
        via: eStopState
        equals: RELEASED
      - arg: target_zone_id
        is_a: WorkspaceZone
      - arg: speed_mps
        min: 0.1
        max: 1.2
    retracts:
      - id_field: base_id
        source: output
        relation: atZone
        role: subject
      - id_field: invalidated_left_plan_id
        source: output
        role: either
      - id_field: invalidated_right_plan_id
        source: output
        role: either
    emits:
      root_id: base_id
      links:
        target_zone_id: atZone

  equip_end_effector_tool:
    args:
      arm_id:
        kind: entity
        predicate: targetArm
      tool_id:
        kind: entity
        predicate: targetTool
    requires:
      - arg: arm_id
        is_a: ManipulatorArm
      - arg: tool_id
        is_a: EndEffectorTool
      - arg: arm_id
        via: holdingObject
        min_count: 0
        max_count: 0
      - arg: arm_id
        via: [mountedOnBase, atZone]
        is_a: ToolChangerRackZone
    retracts:
      - id_field: arm_id
        source: output
        relation: equippedTool
        role: subject
      - id_field: invalidated_plan_id
        source: output
        role: either
    emits:
      root_id: arm_id
      links:
        tool_id: equippedTool

  plan_collision_free_motion:
    args:
      arm_id:
        kind: entity
        predicate: targetArm
      zone_id:
        kind: entity
        predicate: targetZone
    requires:
      - arg: arm_id
        is_a: ManipulatorArm
      - arg: zone_id
        is_a: WorkspaceZone
      - arg: zone_id
        via: hostedBase
        is_a: MobileBase
      - arg: zone_id
        via: humanSafetyState
        equals: COLLAB_SAFE
    retracts:
      - id_field: previous_plan_id
        source: output
        role: either
    emits:
      root_id: plan_id
      types: [CollisionFreeMotionPlan]
      ttl_seconds: 90
      links:
        arm_id: plansMotionForArm

  invalidate_motion_plan:
    retracts:
      - id_field: plan_id
        source: output
        role: either

  execute_compliant_pinch_grasp:
    args:
      arm_id:
        kind: entity
        predicate: targetArm
      object_id:
        kind: entity
        predicate: targetObject
      grip_force_n:
        kind: decimal
        predicate: gripForceN
    requires:
      - arg: arm_id
        is_a: ManipulatorArm
      - arg: arm_id
        via: equippedTool
        is_a: CompliantForceGripperTool
      - arg: arm_id
        via: [equippedTool, providesCapability]
        is_a: CompliantForcePinchCapability
      - arg: arm_id
        via: holdingObject
        min_count: 0
        max_count: 0
      - arg: object_id
        is_a: ManipulableObject
        not_a: SmoothPlanarObject
      - arg: object_id
        is_a: ManipulableObject
        not_a: HeavyPayloadObject
      - arg: object_id
        via: [locatedInZone, hostedBase]
        is_a: MobileBase
      - arg: object_id
        via: [locatedInZone, humanSafetyState]
        equals: COLLAB_SAFE
      - arg: arm_id
        via: hasVerifiedMotionPlan
        is_a: CollisionFreeMotionPlan
      - arg: grip_force_n
        min: 3.0
        max: 14.0
    retracts:
      - id_field: consumed_plan_id
        source: output
        role: either
    emits:
      root_id: arm_id
      links:
        object_id: holdingObject

  execute_vacuum_suction_pick:
    args:
      arm_id:
        kind: entity
        predicate: targetArm
      object_id:
        kind: entity
        predicate: targetObject
      suction_kpa:
        kind: decimal
        predicate: suctionKpa
    requires:
      - arg: arm_id
        is_a: ManipulatorArm
      - arg: arm_id
        via: equippedTool
        is_a: VacuumSuctionTool
      - arg: arm_id
        via: [equippedTool, providesCapability]
        is_a: VacuumPlanarSuctionCapability
      - arg: arm_id
        via: holdingObject
        min_count: 0
        max_count: 0
      - arg: object_id
        is_a: SmoothPlanarObject
        not_a: FragileLiquidVessel
      - arg: object_id
        via: [locatedInZone, hostedBase]
        is_a: MobileBase
      - arg: object_id
        via: [locatedInZone, humanSafetyState]
        equals: COLLAB_SAFE
      - arg: arm_id
        via: hasVerifiedMotionPlan
        is_a: CollisionFreeMotionPlan
      - arg: suction_kpa
        min: 25.0
        max: 65.0
    retracts:
      - id_field: consumed_plan_id
        source: output
        role: either
    emits:
      root_id: arm_id
      links:
        object_id: holdingObject

  execute_heavy_clamp_lift:
    args:
      arm_id:
        kind: entity
        predicate: targetArm
      object_id:
        kind: entity
        predicate: targetObject
      clamp_force_n:
        kind: decimal
        predicate: clampForceN
    requires:
      - arg: arm_id
        is_a: ManipulatorArm
      - arg: arm_id
        via: equippedTool
        is_a: HeavyTorqueClampTool
      - arg: arm_id
        via: [equippedTool, providesCapability]
        is_a: HeavyRigidClampCapability
      - arg: arm_id
        via: holdingObject
        min_count: 0
        max_count: 0
      - arg: object_id
        is_a: HeavyPayloadObject
        not_a: FragileLiquidVessel
      - arg: object_id
        via: [locatedInZone, hostedBase]
        is_a: MobileBase
      - arg: object_id
        via: [locatedInZone, humanSafetyState]
        equals: COLLAB_SAFE
      - arg: arm_id
        via: hasVerifiedMotionPlan
        is_a: CollisionFreeMotionPlan
      - arg: clamp_force_n
        min: 40.0
        max: 120.0
    retracts:
      - id_field: consumed_plan_id
        source: output
        role: either
    emits:
      root_id: arm_id
      links:
        object_id: holdingObject

  execute_place_on_surface:
    args:
      arm_id:
        kind: entity
        predicate: targetArm
      object_id:
        kind: entity
        predicate: targetObject
      surface_id:
        kind: entity
        predicate: targetSurface
    requires:
      - arg: arm_id
        is_a: ManipulatorArm
      - arg: surface_id
        is_a: PlacementSurface
      - arg: object_id
        via: heldByArm
        is_a: ManipulatorArm
      - arg: surface_id
        via: [locatedInZone, hostedBase]
        is_a: MobileBase
      - arg: surface_id
        via: [locatedInZone, humanSafetyState]
        equals: COLLAB_SAFE
      - arg: arm_id
        via: hasVerifiedMotionPlan
        is_a: CollisionFreeMotionPlan
    retracts:
      - id_field: arm_id
        source: output
        relation: holdingObject
        role: subject
      - id_field: consumed_plan_id
        source: output
        role: either
    emits:
      root_id: object_id
      links:
        placed_zone_id: locatedInZone

  execute_human_handover:
    args:
      arm_id:
        kind: entity
        predicate: targetArm
      object_id:
        kind: entity
        predicate: targetObject
      zone_id:
        kind: entity
        predicate: targetZone
      handover_speed_mps:
        kind: decimal
        predicate: handoverSpeedMps
    requires:
      - arg: arm_id
        is_a: ManipulatorArm
      - arg: arm_id
        via: [equippedTool, providesCapability]
        is_a: SafeHumanHandoverCapability
      - arg: object_id
        via: heldByArm
        is_a: ManipulatorArm
      - arg: object_id
        is_a: ManipulableObject
        not_a: DirectHandoverProhibitedObject
      - arg: zone_id
        is_a: WorkspaceZone
      - arg: zone_id
        via: hostedBase
        is_a: MobileBase
      - arg: zone_id
        via: humanSafetyState
        equals: COLLAB_SAFE
      - arg: arm_id
        via: hasVerifiedMotionPlan
        is_a: CollisionFreeMotionPlan
      - arg: handover_speed_mps
        min: 0.05
        max: 0.45
    retracts:
      - id_field: arm_id
        source: output
        relation: holdingObject
        role: subject
      - id_field: consumed_plan_id
        source: output
        role: either
    emits:
      root_id: object_id
      links:
        zone_id: locatedInZone
```
