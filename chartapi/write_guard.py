"""写接口轻量防护（2026-11-12 验收整改）。

背景：chartapi 默认只绑 127.0.0.1，但手机上的其它 App 同样可以通过 loopback
访问 `POST /api/m/settings`、`POST /api/m/symbols`，从而改推送开关/监控列表。
Streamlit 面板无鉴权、不在 8765 上；本模块只保护这两个写接口：

- 必须带 `X-Chanlun-Client: mobile`（H5 前端统一携带；避免浏览器/脚本误 POST）；
- 若 `.env` 配置了非空 `CHARTAPI_WRITE_TOKEN`，还必须带匹配的
  `X-Chanlun-Token` 请求头（可选，默认空 = 仅客户端头校验）。

注意：这是"防误用/降低暴露面"，不是强鉴权；真要远程访问必须前置反代认证。
"""
from __future__ import annotations

import os

from fastapi import HTTPException, Request

_WRITE_TOKEN = os.getenv("CHARTAPI_WRITE_TOKEN", "").strip()


def require_write_client(request: Request) -> None:
    """校验写请求来源；失败抛 403（不改变原业务逻辑）。"""
    client = request.headers.get("X-Chanlun-Client", "").strip().lower()
    if client != "mobile":
        raise HTTPException(
            status_code=403,
            detail="写操作仅允许手机页（缺少 X-Chanlun-Client: mobile）")
    if _WRITE_TOKEN:
        token = request.headers.get("X-Chanlun-Token", "").strip()
        if token != _WRITE_TOKEN:
            raise HTTPException(status_code=403, detail="写操作 token 校验失败")
