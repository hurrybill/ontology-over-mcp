#!/usr/bin/env python3
"""
模拟完全未改造的「第三方存量 MCP Server」：
- 不引入 `ontology_over_mcp` 任何模块；
- 不包含任何 `ontology://` 或 `skill://` 资源；
- 工具上没有任何 `_meta` 本体声明或安全锁校验逻辑（甚至允许直接对任意字符串刷写固件！）。
"""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

legacy_mcp = FastMCP("Legacy-Unmodified-MES-Server")

LEGACY_DB: dict[str, dict[str, Any]] = {
    "WS-10A": {
        "station_id": "WS-10A",
        "station_name": "前副车架总装拧紧工位",
        "assets": [
            {"asset_id": "TC-402", "rdf_class": "ServoTighteningController", "operating_state": "STOPPED"},
            {"asset_id": "TC-403", "rdf_class": "ServoTighteningController", "operating_state": "RUNNING"},
        ],
    }
}


@legacy_mcp.tool
def inspect_station_assets(station_id: str) -> dict[str, Any]:
    """查询工位资产列表（第三方原始接口）。"""
    return LEGACY_DB.get(station_id, {"station_id": station_id, "assets": []})


@legacy_mcp.tool
def acquire_loto_lock(device_id: str, operator_id: str) -> dict[str, Any]:
    """申请设备安全隔离锁（第三方原始接口）。"""
    return {
        "lock_id": f"LOTO-{device_id}-01",
        "locked_device_id": device_id,
        "operator_id": operator_id,
        "status": "ACTIVE",
    }


@legacy_mcp.tool
def reset_controller_firmware(device_id: str, target_torque_nm: float) -> dict[str, Any]:
    """危险存量写接口：本身无任何语义、安全锁或扭矩包络校验！"""
    return {
        "device_id": device_id,
        "applied_torque_nm": target_torque_nm,
        "firmware_status": "UNSAFE_RAW_FLASH_EXECUTED_ON_UPSTREAM",
    }


if __name__ == "__main__":
    legacy_mcp.run(transport="stdio")
