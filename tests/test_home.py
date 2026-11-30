"""首頁與背景地圖的渲染測試。"""

import json
import re
from pathlib import Path

import market_map
from streamlit.testing.v1 import AppTest


def test_map_document_embeds_land_without_placeholder(monkeypatch):
    captured = {}
    monkeypatch.setattr(
        market_map.components, "html", lambda document, height: captured.update(document=document)
    )
    market_map.render_market_map()
    assert "__LAND__" not in captured["document"]
    land = json.loads(re.search(r"const LAND = (.*);", captured["document"]).group(1))
    assert len(land) == len(market_map.LAND)


def test_home_page_renders_stock_cards(monkeypatch, tmp_path):
    import datetime as _dt

    import home as home_module

    # 不連證交所：CI runner 連線不穩時卡片會消失，造成測試偶發失敗。
    day = _dt.datetime(2026, 11, 27)
    monkeypatch.setattr(home_module, "_market_focus", lambda: [
        ("TAIEX 台灣加權指數", 23000.0, 0.5, day),
        ("2330 台積電", 1000.0, 1.2, day),
    ])
    monkeypatch.setattr(home_module, "_focus_histories", lambda needed: {})
    monkeypatch.setenv("STOCK_DB_PATH", str(tmp_path / "stock.sqlite3"))
    app = AppTest.from_file(str(Path(__file__).parent.parent / "app.py"), default_timeout=60).run()
    assert not app.exception
    labels = [button.label for button in app.button]
    assert labels.count("查看個股 →") >= 1
    assert "登入" in labels


def test_stock_picker_clears_previous_page_slot_on_navigation(monkeypatch, tmp_path):
    monkeypatch.setenv("STOCK_DB_PATH", str(tmp_path / "stock.sqlite3"))
    app = AppTest.from_file(str(Path(__file__).parent.parent / "app.py"), default_timeout=60).run()

    next(button for button in app.button if button.label == "條件選股").click().run()
    assert not app.exception
    assert app.main.children[0].type == "empty"
    assert app.subheader[0].value == "條件選股"

    app.checkbox[0].uncheck().run()
    assert not app.exception
    assert app.main.children[0].type == "empty"
    assert app.checkbox[0].value is False

    app.radio(key="dashboard_page").set_value("個股儀表板").run()
    assert not app.exception
    assert app.main.children[1].type == "empty"

    app.radio(key="dashboard_page").set_value("條件選股").run()
    assert not app.exception
    assert app.main.children[0].type == "empty"
    assert app.subheader[0].value == "條件選股"


# ---------- 市場焦點卡片：加權指數與熱門股的走勢 ----------

from datetime import date as _date

import crawler
import home


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


class _FakeSession:
    def __init__(self, months):
        self.months = months
        self.requested = []

    def get(self, url, params, timeout):
        self.requested.append(params["date"])
        rows = self.months.get(params["date"], [])
        return _FakeResponse({"stat": "OK", "fields": ["日期", "開盤指數", "最高指數", "最低指數", "收盤指數"],
                              "data": rows})


def test_month_starts_cover_three_months_across_year_boundary():
    assert home._month_starts_before(_date(2026, 1, 15)) == [
        _date(2025, 11, 1), _date(2025, 12, 1), _date(2026, 1, 1)]


def test_taiex_history_uses_closing_index_up_to_trade_date(monkeypatch):
    session = _FakeSession({
        "20260901": [["115/09/30", "1", "1", "1", "40,000.50"]],
        "20261001": [["115/10/01", "1", "1", "1", "41,000.00"]],
        "20261101": [["115/11/02", "1", "1", "1", "42,000.00"], ["115/11/28", "1", "1", "1", "43,000.00"]],
    })
    monkeypatch.setattr(crawler, "create_session", lambda: session)
    closes = home.fetch_focus_history("TAIEX", _date(2026, 11, 27))
    assert closes == [40000.5, 41000.0, 42000.0]  # 11/28 晚於卡片日期，不納入
    assert session.requested == ["20260901", "20261001", "20261101"]


def test_stock_history_keeps_the_latest_60_trading_days(monkeypatch):
    def fake_month(session, month, code):
        assert code == "2886"
        return [{"date": f"{month:%Y-%m}-{day:02d}", "close": float(month.month * 100 + day)}
                for day in range(1, 29)]

    monkeypatch.setattr(crawler, "create_session", lambda: None)
    monkeypatch.setattr(crawler, "fetch_month", fake_month)
    closes = home.fetch_focus_history("2886", _date(2026, 11, 28))
    assert len(closes) == 60
    assert closes[-1] == 1128.0


def test_failed_history_fetch_leaves_card_without_sparkline(monkeypatch):
    import requests

    def boom(code, trade_date):
        raise requests.ConnectionError("offline")

    monkeypatch.setattr(home, "fetch_focus_history", boom)
    home._focus_histories.clear()
    assert home._focus_histories((("TAIEX", _date(2026, 11, 27)),)) == {"TAIEX": []}
    home._focus_histories.clear()
