from typing import Protocol, TypedDict

from astrbot.api.star import service_contract


class RG2Status(TypedDict):
    version: str
    instance_id: str
    qqoffice_available: bool


@service_contract("rg2-status")
class RG2StatusProtocol(Protocol):
    """查询左轮游戏插件的运行状态。"""

    async def get_status(self) -> RG2Status:
        """返回插件版本、本次加载的标识和 QQ 原生服务的注册状态。"""
        ...
