"""业务路由汇总：所有模块共用一套资源路由，由领域服务完成分派。

复核路由含 /api/review/... 与 /api/harvest-flow/... 固定前缀，必须先于
通用资源路由注册，否则会被 /api/{module} 动态路径抢先匹配。
"""
from __future__ import annotations

from app.routers import resource, review

ROUTERS = [review, resource]
