"""移动端人工调整/平仓接口：请求记录与命令元数据。"""
from __future__ import annotations

import json
from datetime import date, timedelta

from fastapi import FastAPI
from fastapi.testclient import TestClient

from chartapi import mobile, mobile_quant

HEADERS = {"X-Chanlun-Client": "mobile"}


def _status(tmp_path):
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / "status.json"
    path.write_text(json.dumps({
        "equity": 10000.0, "cash": 9000.0,
        "positions": [{"symbol": "BTCUSDT", "price": 100.0, "stop": 90.0,
                       "take_profit": 130.0, "qty": 1.0,
                       "entry_price": 95.0, "entry_ts": 1700000000}]}),
        encoding="utf-8")
    return state_dir, path


def _client(router):
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def _requests(tmp_path):
    path = tmp_path / "ops" / "requests.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def test_adjust_records_request_and_embeds_meta(tmp_path, monkeypatch):
    state_dir, status = _status(tmp_path)
    monkeypatch.setenv("CQT_OPS_DIR", str(tmp_path / "ops"))
    monkeypatch.setattr(mobile, "_CQT_STATUS", status)
    monkeypatch.setattr(mobile, "_CQT_ADJUST", state_dir / "adjust.json")
    r = _client(mobile.router).post(
        "/api/m/positions/adjust", headers=HEADERS,
        json={"symbol": "BTCUSDT", "stop": 95.0})
    assert r.status_code == 200
    cmd = json.loads((state_dir / "adjust.json").read_text(encoding="utf-8"))
    assert cmd["stop"] == 95.0
    meta = cmd["_op"]
    assert meta["source"] == "mobile_adjust"
    assert meta["context"]["position"]["symbol"] == "BTCUSDT"
    reqs = _requests(tmp_path)
    assert len(reqs) == 1
    assert reqs[0]["op_id"] == meta["op_id"]
    assert reqs[0]["accepted"] is True
    assert reqs[0]["payload"]["stop"] == 95.0
    assert reqs[0]["source"] == "mobile_adjust"


def test_adjust_reject_still_records_request(tmp_path, monkeypatch):
    state_dir, status = _status(tmp_path)
    monkeypatch.setenv("CQT_OPS_DIR", str(tmp_path / "ops"))
    monkeypatch.setattr(mobile, "_CQT_STATUS", status)
    monkeypatch.setattr(mobile, "_CQT_ADJUST", state_dir / "adjust.json")
    r = _client(mobile.router).post(
        "/api/m/positions/adjust", headers=HEADERS,
        json={"symbol": "ETHUSDT", "stop": 95.0})
    assert r.status_code == 404
    reqs = _requests(tmp_path)
    assert len(reqs) == 1
    assert reqs[0]["accepted"] is False
    assert "没有 ETHUSDT" in reqs[0]["error"]
    assert not (state_dir / "adjust.json").exists()


def test_close_records_request_and_embeds_meta(tmp_path, monkeypatch):
    state_dir, status = _status(tmp_path)
    monkeypatch.setenv("CQT_OPS_DIR", str(tmp_path / "ops"))
    monkeypatch.setattr(mobile_quant, "_STATUS", status)
    monkeypatch.setattr(mobile_quant, "_MANUAL", state_dir / "manual.json")
    r = _client(mobile_quant.router).post(
        "/api/m/quant/close", headers=HEADERS,
        json={"symbol": "BTCUSDT", "reason": "manual"})
    assert r.status_code == 200
    cmd = json.loads((state_dir / "manual.json").read_text(encoding="utf-8"))
    assert cmd["symbols"] == ["BTCUSDT"]
    meta = cmd["_ops"]["BTCUSDT"]
    assert meta["source"] == "mobile_close"
    assert meta["context"]["position"]["symbol"] == "BTCUSDT"
    reqs = _requests(tmp_path)
    assert len(reqs) == 1
    assert reqs[0]["op_id"] == meta["op_id"]
    assert reqs[0]["accepted"] is True
    assert reqs[0]["source"] == "mobile_close"


def test_close_reject_still_records_request(tmp_path, monkeypatch):
    state_dir, status = _status(tmp_path)
    monkeypatch.setenv("CQT_OPS_DIR", str(tmp_path / "ops"))
    monkeypatch.setattr(mobile_quant, "_STATUS", status)
    monkeypatch.setattr(mobile_quant, "_MANUAL", state_dir / "manual.json")
    r = _client(mobile_quant.router).post(
        "/api/m/quant/close", headers=HEADERS,
        json={"symbol": "ETHUSDT"})
    assert r.status_code == 404
    reqs = _requests(tmp_path)
    assert len(reqs) == 1
    assert reqs[0]["accepted"] is False
    assert "没有 ETHUSDT" in reqs[0]["error"]
    assert not (state_dir / "manual.json").exists()


def test_add_records_request_and_writes_manual(tmp_path, monkeypatch):
    state_dir, status = _status(tmp_path)
    monkeypatch.setenv("CQT_OPS_DIR", str(tmp_path / "ops"))
    monkeypatch.setattr(mobile_quant, "_STATUS", status)
    monkeypatch.setattr(mobile_quant, "_MANUAL", state_dir / "manual.json")
    r = _client(mobile_quant.router).post(
        "/api/m/quant/add", headers=HEADERS,
        json={"symbol": "btcusdt", "quote": 100.0, "stop": 88.0})
    assert r.status_code == 200
    cmd = json.loads((state_dir / "manual.json").read_text(encoding="utf-8"))
    assert cmd["symbol"] == "BTCUSDT"
    assert cmd["action"] == "add"
    assert cmd["quote"] == 100.0
    assert cmd["stop"] == 88.0
    meta = cmd["_ops"]["BTCUSDT"]
    assert meta["source"] == "mobile_add"
    assert meta["context"]["position"]["symbol"] == "BTCUSDT"
    reqs = _requests(tmp_path)
    assert len(reqs) == 1
    assert reqs[0]["op_id"] == meta["op_id"]
    assert reqs[0]["accepted"] is True
    assert reqs[0]["action"] == "add"
    assert reqs[0]["source"] == "mobile_add"


def test_add_rejects_bad_quote_and_records(tmp_path, monkeypatch):
    state_dir, status = _status(tmp_path)
    monkeypatch.setenv("CQT_OPS_DIR", str(tmp_path / "ops"))
    monkeypatch.setattr(mobile_quant, "_STATUS", status)
    monkeypatch.setattr(mobile_quant, "_MANUAL", state_dir / "manual.json")
    r = _client(mobile_quant.router).post(
        "/api/m/quant/add", headers=HEADERS,
        json={"symbol": "BTCUSDT", "quote": -5})
    assert r.status_code == 400
    assert not (state_dir / "manual.json").exists()
    reqs = _requests(tmp_path)
    assert len(reqs) == 1
    assert reqs[0]["accepted"] is False
    assert reqs[0]["source"] == "mobile_add"


def test_reduce_records_request_and_writes_manual(tmp_path, monkeypatch):
    state_dir, status = _status(tmp_path)
    monkeypatch.setenv("CQT_OPS_DIR", str(tmp_path / "ops"))
    monkeypatch.setattr(mobile_quant, "_STATUS", status)
    monkeypatch.setattr(mobile_quant, "_MANUAL", state_dir / "manual.json")
    r = _client(mobile_quant.router).post(
        "/api/m/quant/reduce", headers=HEADERS,
        json={"symbol": "BTCUSDT", "pct": 0.25})
    assert r.status_code == 200
    cmd = json.loads((state_dir / "manual.json").read_text(encoding="utf-8"))
    assert cmd["symbol"] == "BTCUSDT"
    assert cmd["action"] == "reduce"
    assert cmd["pct"] == 0.25
    meta = cmd["_ops"]["BTCUSDT"]
    assert meta["source"] == "mobile_reduce"
    assert meta["context"]["position"]["symbol"] == "BTCUSDT"
    reqs = _requests(tmp_path)
    assert len(reqs) == 1
    assert reqs[0]["op_id"] == meta["op_id"]
    assert reqs[0]["accepted"] is True
    assert reqs[0]["action"] == "reduce"
    assert reqs[0]["source"] == "mobile_reduce"


def test_reduce_rejects_bad_pct_and_missing_position(tmp_path, monkeypatch):
    state_dir, status = _status(tmp_path)
    monkeypatch.setenv("CQT_OPS_DIR", str(tmp_path / "ops"))
    monkeypatch.setattr(mobile_quant, "_STATUS", status)
    monkeypatch.setattr(mobile_quant, "_MANUAL", state_dir / "manual.json")
    client = _client(mobile_quant.router)
    r = client.post("/api/m/quant/reduce", headers=HEADERS,
                    json={"symbol": "BTCUSDT", "pct": 1.0})
    assert r.status_code == 400
    r = client.post("/api/m/quant/reduce", headers=HEADERS,
                    json={"symbol": "ETHUSDT", "pct": 0.25})
    assert r.status_code == 404
    assert not (state_dir / "manual.json").exists()
    reqs = _requests(tmp_path)
    assert len(reqs) == 2
    assert all(not x["accepted"] and x["source"] == "mobile_reduce" for x in reqs)


def test_manual_endpoints_require_mobile_header(tmp_path, monkeypatch):
    state_dir, status = _status(tmp_path)
    monkeypatch.setattr(mobile_quant, "_STATUS", status)
    monkeypatch.setattr(mobile_quant, "_MANUAL", state_dir / "manual.json")
    client = _client(mobile_quant.router)
    for path, payload in (("/add", {"symbol": "BTCUSDT", "quote": 100}),
                          ("/reduce", {"symbol": "BTCUSDT", "pct": 0.25}),
                          ("/close", {"symbol": "BTCUSDT"})):
        assert client.post("/api/m/quant" + path, json=payload).status_code == 403
    assert not (state_dir / "manual.json").exists()


def test_quant_trade_lists_can_return_all(tmp_path, monkeypatch):
    state_dir, status = _status(tmp_path)
    trades = [
        {"symbol": f"S{i:02d}USDT", "interval": "15m", "side": "long",
         "kind": "seg_buy1", "entry_ts": 1700000000 + i, "exit_ts": 1700000100 + i,
         "entry_price": 100.0, "exit_price": 101.0, "pnl": 1.0,
         "r_multiple": 0.5, "reason": "signal"}
        for i in range(25)
    ]
    (state_dir / "state.json").write_text(
        json.dumps({"trades": trades}), encoding="utf-8")
    monkeypatch.setattr(mobile_quant, "_STATUS", status)
    monkeypatch.setattr(mobile_quant, "_STATE", state_dir / "state.json")
    monkeypatch.setattr(mobile_quant, "_CONFIG", tmp_path / "config.json")
    monkeypatch.setattr(mobile_quant, "_EQUITY", state_dir / "equity.jsonl")
    mobile_quant._CACHE.clear()
    client = _client(mobile_quant.router)
    overview = client.get("/api/m/quant/overview?days=30&trades_limit=0").json()
    assert overview["trades_total"] == 25
    assert len(overview["recent_trades"]) == 25
    default_overview = client.get("/api/m/quant/overview?days=30").json()
    assert len(default_overview["recent_trades"]) == 20
    listed = client.get("/api/m/quant/trades").json()
    assert listed["total"] == 25
    assert listed["returned"] == 25
    assert len(listed["items"]) == 25
    limited = client.get("/api/m/quant/trades?limit=5").json()
    assert limited["returned"] == 5
    assert limited["total"] == 25


def test_quant_trade_rows_include_position_and_pnl_pct(tmp_path, monkeypatch):
    state_dir, status = _status(tmp_path)
    trades = [
        {"symbol": "BTCUSDT", "interval": "15m", "side": "long",
         "kind": "seg_buy1", "entry_ts": 1700000000, "exit_ts": 1700000300,
         "entry_price": 100.0, "exit_price": 110.0, "qty": 2.5,
         "margin": 90.0, "leverage": 3.0, "pnl": 50.0, "pnl_pct": 55.56,
         "r_multiple": 1.5, "fee": 1.234, "reason": "signal",
         "trigger_kind": "seg_buy1", "trigger_label": "段一买",
         "exit_trigger_kind": "seg_sell2", "exit_trigger_label": "段二卖"},
        {"symbol": "OLDUSDT", "interval": "15m", "side": "long",
         "kind": "seg_buy1", "entry_ts": 1700000000, "exit_ts": 1700000200,
         "entry_price": 10.0, "exit_price": 11.0, "pnl": 1.0,
         "r_multiple": 0.5, "reason": "stop"},
    ]
    (state_dir / "state.json").write_text(
        json.dumps({"trades": trades}), encoding="utf-8")
    monkeypatch.setattr(mobile_quant, "_STATUS", status)
    monkeypatch.setattr(mobile_quant, "_STATE", state_dir / "state.json")
    monkeypatch.setattr(mobile_quant, "_CONFIG", tmp_path / "config.json")
    monkeypatch.setattr(mobile_quant, "_EQUITY", state_dir / "equity.jsonl")
    mobile_quant._CACHE.clear()
    client = _client(mobile_quant.router)

    overview = client.get("/api/m/quant/overview?days=30").json()
    newest = overview["recent_trades"][0]
    assert newest["qty"] == 2.5
    assert newest["entry_notional"] == 250.0
    assert newest["margin"] == 90.0
    assert newest["leverage"] == 3.0
    assert newest["pnl_pct"] == 55.56
    assert newest["fee"] == 1.23
    assert newest["trigger_kind"] == "seg_buy1"
    assert newest["trigger_label"] == "段一买"
    assert newest["exit_trigger_kind"] == "seg_sell2"
    assert newest["exit_trigger_label"] == "段二卖"

    old = overview["recent_trades"][1]
    assert old["trigger_kind"] == "seg_buy1"
    assert old["trigger_label"] == "段一买"  # 旧成交按 kind 回退中文标签
    assert old["exit_trigger_kind"] == ""
    assert old["exit_trigger_label"] == ""
    assert old["qty"] == 0.0
    assert old["entry_notional"] == 0.0
    assert old["margin"] == 0.0
    assert old["leverage"] == 1.0
    assert old["pnl_pct"] == 0.0
    assert old["fee"] == 0.0

    listed = client.get("/api/m/quant/trades").json()
    assert listed["items"][0]["entry_notional"] == 250.0
    assert listed["items"][0]["pnl_pct"] == 55.56
    assert listed["items"][0]["fee"] == 1.23


def test_quant_equity_can_return_all_days(tmp_path, monkeypatch):
    state_dir, status = _status(tmp_path)
    rows = []
    start = date(2026, 1, 1)
    for i in range(130):
        equity = 10000.0 + i * 10
        if i == 100:
            equity = 9000.0
        rows.append({"day": (start + timedelta(days=i)).isoformat(),
                     "equity": equity})
    (state_dir / "equity.jsonl").write_text(
        "\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    monkeypatch.setattr(mobile_quant, "_STATUS", status)
    monkeypatch.setattr(mobile_quant, "_STATE", state_dir / "state.json")
    monkeypatch.setattr(mobile_quant, "_CONFIG", tmp_path / "config.json")
    monkeypatch.setattr(mobile_quant, "_EQUITY", state_dir / "equity.jsonl")
    mobile_quant._CACHE.clear()
    client = _client(mobile_quant.router)

    all_equity = client.get("/api/m/quant/equity?days=0").json()
    assert all_equity["days"] == 130
    assert len(all_equity["values"]) == 130
    assert all_equity["from"] == "2026-01-01"
    assert all_equity["to"] == rows[-1]["day"]
    assert all_equity["max_drawdown_pct"] > 0

    last_30 = client.get("/api/m/quant/equity?days=30").json()
    assert last_30["days"] == 30

    overview = client.get("/api/m/quant/overview?days=0&trades_limit=0").json()
    assert overview["equity_curve"]["days"] == 130
