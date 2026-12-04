"""通用接口契约；模块字段由领域服务持有，不再为每个模块复制一份模型类。"""
from __future__ import annotations

from typing import Any, Generic, TypeVar

from pydantic import BaseModel, ConfigDict, Field

T = TypeVar("T")


class PageResult(BaseModel, Generic[T]):
    items: list[T]
    total: int
    page: int = 1
    size: int = 20


class ActionResult(BaseModel):
    ok: bool
    message: str
    entry: dict[str, Any] | None = None


class EntryPayload(BaseModel):
    values: dict[str, Any] = Field(default_factory=dict)
    remark: str | None = None


class ActionPayload(BaseModel):
    # 允许验收脚本把调度者、额度等参数平铺在动作体里；路由层会把
    # model_extra 合并进 params 交给领域服务分派。
    model_config = ConfigDict(extra="allow")

    action: str
    remark: str | None = None
    # 场景化动作的结构化参数（如调度者标识、发放额度、补建配额字段）。
    params: dict[str, Any] = Field(default_factory=dict)
