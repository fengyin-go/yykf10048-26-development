"""业务路由汇总：缺配额续办专用路由先注册，通用资源路由按模块 key 分派。

ROUTERS 直接持有 FastAPI 路由实例，注册顺序即匹配顺序：
1. /api/gap/*            缺配额续办主接口；
2. /api/alert/gap/*      同一能力在告警规则模块下的别名；
3. /api/{module}/*       20 个通用模块资源接口（动态路径，必须最后）。
"""
from __future__ import annotations

from app.routers.gap import alert_router as alert_gap_router
from app.routers.gap import router as gap_router
from app.routers.resource import router as resource_router

ROUTERS = [gap_router, alert_gap_router, resource_router]
