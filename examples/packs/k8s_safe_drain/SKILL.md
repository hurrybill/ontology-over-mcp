---
name: k8s-safe-node-termination
description: Simulation only. Illustrates role and drain receipt checks for Kubernetes nodes.
---
# Kubernetes Safe Node Termination SOP

1. Call `inspect_cluster_nodes` to verify node roles and cluster topology.
2. Call `cordon_and_drain_node` on the target worker node to evict active pods.
3. Call `terminate_k8s_node` with a grace period between 30 and 600 seconds.

```ontology-guard
namespace: http://example.org/ontology-over-mcp/k8s#
prefix: k8s
uri: ontology://infra/k8s-node-safety/tbox.ttl
description: Simulation only. Kubernetes node hierarchy, control-plane disjointness, and pod-drain preconditions.

concepts:
  ClusterNode: {}
  ControlPlaneNode:
    sub_class_of: ClusterNode
    disjoint_with: [WorkerNode]
  WorkerNode:
    sub_class_of: ClusterNode
  DedicatedGPUWorker:
    sub_class_of: WorkerNode
  DrainReceipt: {}

relations:
  drainsNode:
    inverse_of: hasDrainReceipt

attributes:
  clusterEnv: string
  gracePeriodSec: integer

tools:
  inspect_cluster_nodes:
    emits:
      root_id: cluster_id
      collections:
        - field: nodes
          item_id: node_id
          dynamic_type_field: node_role
          attributes:
            env: clusterEnv

  cordon_and_drain_node:
    args:
      node_id:
        kind: entity
        predicate: targetNode
    requires:
      - arg: node_id
        is_a: WorkerNode
        not_a: ControlPlaneNode
        message: "[Role Violation] Only verified WorkerNode instances can be drained. Call inspect_cluster_nodes first."
    emits:
      root_id: receipt_id
      types: [DrainReceipt]
      links:
        drained_node_id: drainsNode

  terminate_k8s_node:
    args:
      node_id:
        kind: entity
        predicate: targetNode
      grace_period_sec:
        kind: integer
        predicate: gracePeriodSec
    requires:
      - arg: node_id
        is_a: WorkerNode
        not_a: ControlPlaneNode
        message: "[Control-Plane Guard] Refusing to terminate unverified or ControlPlaneNode instance."
      - arg: node_id
        via: hasDrainReceipt
        min_count: 1
        is_a: DrainReceipt
        message: "[Drain Precondition] Target node has no DrainReceipt. Call cordon_and_drain_node before termination."
      - arg: grace_period_sec
        min: 30
        max: 600
        message: "[Bounds Violation] grace_period_sec must be between 30 and 600 seconds."
```
