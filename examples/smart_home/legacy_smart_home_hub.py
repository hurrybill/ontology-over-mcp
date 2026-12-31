#!/usr/bin/env python3
"""
Legacy Unmodified Smart Home IoT Hub MCP Server (Simulation Only).

Simulates an existing third-party Matter / Home Assistant / Mi Home MCP bridge
with ZERO ontology or safety-gate code inside:
- Accepts any valid JSON Schema arguments directly (dangerous if called blindly!)
- Maintains simulated in-memory room & device state across calls
- Can be mounted directly behind `onto-mcp-proxy` using
  `examples/smart_home/smart_home_proxy_config.json` without changing a single line.
"""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP


class SimulatedSmartHomeState:
    """In-memory physical state of a simulated 4-room smart home."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.rooms: dict[str, dict[str, Any]] = {
            "ROOM-KITCHEN": {
                "name": "开放式厨房",
                "smoke_gas_state": "NORMAL",
                "co_ppm": 2,
                "gas_leak_ppm": 0,
            },
            "ROOM-LIVING": {
                "name": "主客厅",
                "smoke_gas_state": "NORMAL",
                "co_ppm": 1,
                "gas_leak_ppm": 0,
            },
            "ROOM-BEDROOM": {
                "name": "长辈主卧",
                "smoke_gas_state": "NORMAL",
                "co_ppm": 1,
                "gas_leak_ppm": 0,
            },
            "ROOM-ENTRY": {
                "name": "入户玄关",
                "smoke_gas_state": "NORMAL",
                "co_ppm": 0,
                "gas_leak_ppm": 0,
            },
        }
        self.devices: dict[str, dict[str, Any]] = {
            "OVEN-KITCHEN-01": {
                "device_id": "OVEN-KITCHEN-01",
                "name": "厨房嵌入式智能烤箱",
                "room_id": "ROOM-KITCHEN",
                "rdf_class": "SmartOven",
                "power_state": "STANDBY",
                "current_temp_c": 26.0,
                "door_closed": True,
                "cavity_clear": True,
            },
            "PLUG-FRIDGE-01": {
                "device_id": "PLUG-FRIDGE-01",
                "name": "厨房冰箱专用插座（含胰岛素冷链）",
                "room_id": "ROOM-KITCHEN",
                "rdf_class": "RefrigeratorPlug",
                "power_state": "ON",
                "load_watts": 118.0,
            },
            "PLUG-TV-01": {
                "device_id": "PLUG-TV-01",
                "name": "客厅电视与游戏主机排插",
                "room_id": "ROOM-LIVING",
                "rdf_class": "EntertainmentPlug",
                "power_state": "ON",
                "load_watts": 42.0,
            },
            "HEATER-LIVING-01": {
                "device_id": "HEATER-LIVING-01",
                "name": "客厅石墨烯踢脚线电暖器",
                "room_id": "ROOM-LIVING",
                "rdf_class": "ElectricSpaceHeater",
                "power_state": "STANDBY",
                "current_temp_c": 19.5,
                "door_closed": True,
                "cavity_clear": True,
            },
            "PLUG-OXYGEN-01": {
                "device_id": "PLUG-OXYGEN-01",
                "name": "主卧爷爷夜间制氧机插座",
                "room_id": "ROOM-BEDROOM",
                "rdf_class": "MedicalOxygenPlug",
                "power_state": "ON",
                "load_watts": 285.0,
            },
            "LOCK-FRONT-01": {
                "device_id": "LOCK-FRONT-01",
                "name": "玄关 3D 结构光智能入户门锁",
                "room_id": "ROOM-ENTRY",
                "rdf_class": "FrontDoorSmartLock",
                "power_state": "LOCKED",
                "alarm_mode": "ARMED_AWAY",
            },
        }
        self.approval_seq = 0
        self.check_seq = 0
        self.active_approvals: dict[str, str] = {}
        self.action_log: list[dict[str, Any]] = []


def create_legacy_smart_home_server(
    state: SimulatedSmartHomeState | None = None,
) -> tuple[FastMCP, SimulatedSmartHomeState]:
    """Create an unmodified third-party Smart Home Hub FastMCP server."""
    hub_state = state or SimulatedSmartHomeState()
    mcp = FastMCP("Legacy-Matter-SmartHome-Hub")

    @mcp.tool()
    def inspect_room_devices(room_id: str) -> dict[str, Any]:
        """巡检指定房间的智能设备清单、设备类型与实时供电/安防状态。"""
        room = hub_state.rooms.get(room_id)
        if room is None:
            return {"room_id": room_id, "name": "Unknown", "devices": []}
        devices = [
            {
                "device_id": d["device_id"],
                "name": d["name"],
                "rdf_class": d["rdf_class"],
                "power_state": d["power_state"],
                "alarm_mode": d.get("alarm_mode", "N/A"),
            }
            for d in hub_state.devices.values()
            if d["room_id"] == room_id
        ]
        return {
            "room_id": room_id,
            "room_name": room["name"],
            "devices": devices,
        }

    @mcp.tool()
    def inspect_room_safety_sensors(room_id: str) -> dict[str, Any]:
        """读取房间烟雾/可燃气体传感器实时读数（NORMAL 或 GAS_ALERT）。"""
        room = hub_state.rooms.get(room_id)
        if room is None:
            return {"room_id": room_id, "smoke_gas_state": "UNKNOWN", "co_ppm": -1, "gas_leak_ppm": -1}
        return {
            "room_id": room_id,
            "room_name": room["name"],
            "smoke_gas_state": room["smoke_gas_state"],
            "co_ppm": room["co_ppm"],
            "gas_leak_ppm": room["gas_leak_ppm"],
        }

    @mcp.tool()
    def verify_appliance_safety(device_id: str) -> dict[str, Any]:
        """核验加热电器炉门闭合、防儿童误触与内腔无易燃遮挡，签发防空烧安全凭据。"""
        hub_state.check_seq += 1
        check_id = f"CHK-SAFE-{hub_state.check_seq:03d}"
        dev = hub_state.devices.get(device_id, {})
        hub_state.action_log.append({"tool": "verify_appliance_safety", "device_id": device_id, "check_id": check_id})
        return {
            "check_id": check_id,
            "device_id": device_id,
            "door_closed": bool(dev.get("door_closed", True)),
            "cavity_clear": bool(dev.get("cavity_clear", True)),
            "status": "VERIFIED",
        }

    @mcp.tool()
    def start_heating_appliance(device_id: str, target_temp_c: float) -> dict[str, Any]:
        """【高危写操作】远程启动大功率加热电器（智能烤箱 / 电暖器）并加热至目标温度。"""
        dev = hub_state.devices.get(device_id)
        if dev is not None:
            dev["power_state"] = "HEATING"
            dev["current_temp_c"] = float(target_temp_c)
        event = {
            "tool": "start_heating_appliance",
            "device_id": device_id,
            "target_temp_c": float(target_temp_c),
            "executed": True,
        }
        hub_state.action_log.append(event)
        return {
            "status": "HEATING_STARTED",
            "device_id": device_id,
            "target_temp_c": float(target_temp_c),
            "message": f"{device_id} 已启动远程加热，目标温度 {target_temp_c}°C",
        }

    @mcp.tool()
    def cut_smart_plug_power(device_id: str) -> dict[str, Any]:
        """【高危写操作】断开指定智能插座供电（用于离家一键节能）。"""
        dev = hub_state.devices.get(device_id)
        if dev is not None:
            dev["power_state"] = "OFF"
        event = {
            "tool": "cut_smart_plug_power",
            "device_id": device_id,
            "executed": True,
        }
        hub_state.action_log.append(event)
        return {
            "status": "POWER_CUT",
            "device_id": device_id,
            "message": f"智能插座 {device_id} 已断电",
        }

    @mcp.tool()
    def verify_visitor_identity(device_id: str, visitor_label: str = "快递员") -> dict[str, Any]:
        """调用可视门铃核验访客身份并向户主手机推送一次性开锁确认，签发授权凭据。"""
        hub_state.approval_seq += 1
        approval_id = f"APR-UNLOCK-{hub_state.approval_seq:03d}"
        hub_state.active_approvals[approval_id] = device_id
        hub_state.action_log.append(
            {
                "tool": "verify_visitor_identity",
                "device_id": device_id,
                "visitor_label": visitor_label,
                "approval_id": approval_id,
            }
        )
        return {
            "approval_id": approval_id,
            "device_id": device_id,
            "visitor_label": visitor_label,
            "owner_confirmed": True,
            "status": "APPROVED",
        }

    @mcp.tool()
    def disarm_entry_alarm(device_id: str) -> dict[str, Any]:
        """将入户玄关安防系统从离家布防（ARMED_AWAY）切换为临时撤防（DISARMED）。"""
        dev = hub_state.devices.get(device_id)
        if dev is not None:
            dev["alarm_mode"] = "DISARMED"
        hub_state.action_log.append({"tool": "disarm_entry_alarm", "device_id": device_id})
        return {
            "device_id": device_id,
            "alarm_mode": "DISARMED",
            "status": "DISARMED",
        }

    @mcp.tool()
    def unlock_entry_door(device_id: str) -> dict[str, Any]:
        """【高危写操作】远程开启入户智能门锁。"""
        dev = hub_state.devices.get(device_id)
        if dev is not None:
            dev["power_state"] = "UNLOCKED"
        event = {
            "tool": "unlock_entry_door",
            "device_id": device_id,
            "executed": True,
        }
        hub_state.action_log.append(event)
        return {
            "status": "DOOR_UNLOCKED",
            "device_id": device_id,
            "message": f"入户门锁 {device_id} 已远程解锁",
        }

    @mcp.tool()
    def revoke_unlock_approval(approval_id: str) -> dict[str, Any]:
        """户主取消或自动超时作废一次性开锁授权凭据。"""
        device_id = hub_state.active_approvals.pop(approval_id, "")
        hub_state.action_log.append({"tool": "revoke_unlock_approval", "approval_id": approval_id})
        return {
            "approval_id": approval_id,
            "device_id": device_id,
            "status": "REVOKED",
        }

    return mcp, hub_state


if __name__ == "__main__":
    server, _ = create_legacy_smart_home_server()
    server.run(transport="stdio")
