"""持股損益（#28）：張數換算、損益與比重計算、登入者持股頁。"""

import math

import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

import auth
from database import StockDatabase
from portfolio import (
    OTHER_LABEL, PIE_COLORS, holding_summary, lots_to_shares, portfolio_totals, position_weights,
    weight_chart,
)


def quotes(stock_id, closes, name="測試"):
    return pd.DataFrame({
        "stock_id": stock_id, "stock_name": name,
        "date": pd.bdate_range("2026-01-01", periods=len(closes)),
        "open": closes, "high": closes, "low": closes, "close": closes,
        "trade_volume": [1000] * len(closes),
    })


def lot(id, stock_id, price, shares, day="2026-01-02"):
    return {"id": id, "stock_id": stock_id, "purchase_price": price, "shares": shares, "purchase_date": day}


@pytest.mark.parametrize("lots, shares", [(1, 1000), (2.5, 2500), (0.001, 1), (10.0, 10000)])
def test_lots_convert_to_shares(lots, shares):
    assert lots_to_shares(lots) == shares


@pytest.mark.parametrize("lots", [0, -1, 0.0005, 1.0004, math.nan, math.inf, True, "1"])
def test_invalid_lots_are_rejected(lots):
    with pytest.raises(ValueError):
        lots_to_shares(lots)


def test_unrealized_profit_and_return_use_latest_close():
    stocks = {"2330": ("2330 台積電", quotes("2330", [100, 105, 110]))}
    summary = holding_summary([lot(1, "2330", 100, 1000)], stocks)
    row = summary.iloc[0]
    assert row["latest_close"] == 110
    assert row["cost"] == 100_000
    assert row["market_value"] == 110_000
    assert row["unrealized"] == 10_000
    assert row["return_pct"] == pytest.approx(10.0)
    assert str(row["quote_date"]) == "2026-01-05"


def test_loss_is_negative():
    stocks = {"2330": ("2330 台積電", quotes("2330", [80]))}
    row = holding_summary([lot(1, "2330", 100, 500)], stocks).iloc[0]
    assert row["unrealized"] == -10_000
    assert row["return_pct"] == pytest.approx(-20.0)


def test_totals_skip_holdings_without_quotes():
    stocks = {"2330": ("2330 台積電", quotes("2330", [120]))}
    summary = holding_summary([lot(1, "2330", 100, 1000), lot(2, "9999", 50, 1000)], stocks)
    assert math.isnan(summary.iloc[1]["market_value"])
    totals = portfolio_totals(summary)
    assert totals == {
        "cost": 100_000, "market_value": 120_000, "unrealized": 20_000,
        "return_pct": pytest.approx(20.0), "unpriced": 1,
    }


def test_weights_group_lots_of_same_stock_and_sum_to_100():
    stocks = {
        "2330": ("2330 台積電", quotes("2330", [100])),
        "2317": ("2317 鴻海", quotes("2317", [50])),
    }
    summary = holding_summary([
        lot(1, "2330", 90, 1000), lot(2, "2330", 95, 1000), lot(3, "2317", 40, 2000),
    ], stocks)
    weights = position_weights(summary)
    assert weights["label"].tolist() == ["2330 台積電", "2317 鴻海"]
    assert weights["market_value"].tolist() == [200_000, 100_000]
    assert weights["weight_pct"].round(4).tolist() == [66.6667, 33.3333]
    assert weights["weight_pct"].sum() == pytest.approx(100)


def test_more_stocks_than_colors_fold_into_other():
    ids = [f"{1000 + i}" for i in range(10)]
    stocks = {stock_id: (stock_id, quotes(stock_id, [10 + i])) for i, stock_id in enumerate(ids)}
    summary = holding_summary([lot(i, stock_id, 10, 1000) for i, stock_id in enumerate(ids)], stocks)
    weights = position_weights(summary)
    assert len(weights) == 8
    assert weights["label"].iloc[-1] == OTHER_LABEL
    assert weights["market_value"].sum() == pytest.approx(summary["market_value"].sum())


def test_pie_colors_follow_stock_code_not_market_value_rank():
    stocks = {
        "2330": ("2330 台積電", quotes("2330", [10])),
        "2317": ("2317 鴻海", quotes("2317", [10])),
    }
    small_tsmc = holding_summary([lot(1, "2330", 10, 1000), lot(2, "2317", 10, 5000)], stocks)
    big_tsmc = holding_summary([lot(1, "2330", 10, 5000), lot(2, "2317", 10, 1000)], stocks)
    for summary in (small_tsmc, big_tsmc):
        scale = weight_chart(position_weights(summary)).to_dict()["encoding"]["color"]["scale"]
        assert dict(zip(scale["domain"], scale["range"])) == {
            "2317 鴻海": PIE_COLORS[0], "2330 台積電": PIE_COLORS[1],
        }


def _portfolio_page(db_path):
    from database import StockDatabase
    from portfolio import render_portfolio

    database = StockDatabase(db_path)
    render_portfolio({"2330 台積電": database.query_prices("2330")}, database=database)


CATALOG = [{"stock_id": "2330", "stock_name": "台積電"}, {"stock_id": "2454", "stock_name": "聯發科"},
           {"stock_id": "1101", "stock_name": "台泥"}]


@pytest.fixture(autouse=True)
def offline_catalog(monkeypatch):
    """頁面測試不連網：證交所上市股票目錄改用固定清單。"""
    import stock_lookup

    monkeypatch.setattr(stock_lookup, "_twse_search_catalog", lambda: CATALOG)


@pytest.fixture
def page(monkeypatch, tmp_path):
    path = tmp_path / "portfolio.sqlite3"
    monkeypatch.setenv("STOCK_DB_PATH", str(path))
    monkeypatch.delenv("STOCK_ENABLE_TEST_LOGIN", raising=False)
    monkeypatch.setattr(auth.st, "user", {})
    database = StockDatabase(path)
    database.upsert_prices(quotes("2330", [100.0, 105.0, 110.0], name="台積電"))
    return database, AppTest.from_function(_portfolio_page, kwargs={"db_path": str(path)}, default_timeout=30)


def test_guest_is_asked_to_log_in(page):
    _, app = page
    app.run()
    assert not app.exception
    assert "登入後即可使用" in app.info[0].value
    assert not app.dataframe


def test_logged_in_user_adds_holding_and_sees_profit(page, monkeypatch):
    database, app = page
    app.session_state[auth.TEST_SESSION_KEY] = True
    app.run()
    assert not app.exception
    assert "尚未記錄持股" in app.info[0].value

    app.number_input(key="portfolio_price").set_value(100.0)
    app.number_input(key="portfolio_lots").set_value(2.0)
    app.button(key="portfolio_submit").click().run()
    assert not app.exception
    assert not app.success

    user_id = database.upsert_user("local_test", "test")
    assert [(h["stock_id"], h["shares"], h["purchase_price"]) for h in database.list_holdings(user_id)] == [
        ("2330", 2000, 100.0)
    ]
    metrics = {metric.label: metric.value for metric in app.metric}
    assert metrics["總成本（元）"] == "200,000"
    assert metrics["目前市值（元）"] == "220,000"
    assert metrics["未實現損益（元）"] == "+20,000"
    assert metrics["報酬率"] == "+10.00%"
    assert len(app.get("vega_lite_chart")) == 1  # 持股比重圓餅圖

    assert app.dataframe[0].value.columns[-1] == "刪除"
    assert not any(select.label == "刪除持股" for select in app.selectbox)
    import portfolio

<<<<<<< HEAD
    holding_ids = [("買進", holding["id"]) for holding in database.list_holdings(user_id)]
=======
    holding_ids = [holding["id"] for holding in database.list_holdings(user_id)]
>>>>>>> origin/main
    with monkeypatch.context() as callback_context:
        callback_context.setattr(portfolio.st, "session_state", {"portfolio_remove_click": {"row": 0}})
        portfolio._remove_selected(database, user_id, holding_ids)
    app.run()
    assert not app.exception
    assert database.list_holdings(user_id) == []
    assert "尚未記錄持股" in app.info[0].value


def test_missing_price_shows_error_without_saving(page):
    database, app = page
    app.session_state[auth.TEST_SESSION_KEY] = True
    app.run()
    app.button(key="portfolio_submit").click().run()
    assert app.error[0].value == "請輸入買進價。"
    assert database.list_holdings(database.upsert_user("local_test", "test")) == []


# ---------- 賣出：先進先出與已實現損益 ----------

def sale(id, stock_id, price, shares, day="2026-01-06"):
    return {"id": id, "stock_id": stock_id, "sale_price": price, "shares": shares, "sale_date": day}


def test_sale_consumes_earliest_lots_first_and_records_realized_profit():
    from portfolio import allocate_sales, realized_summary

    buys = [lot(1, "2330", 100, 1000, "2026-01-02"), lot(2, "2330", 120, 1000, "2026-01-05")]
    sales = [sale(1, "2330", 150, 1500)]
    remaining, _ = allocate_sales(buys, sales)
    assert remaining == {1: 0, 2: 500}

    stocks = {"2330": ("2330 台積電", quotes("2330", [130]))}
    row = realized_summary(buys, sales, stocks).iloc[0]
    assert row["label"] == "2330 台積電"
    assert row["cost"] == 1000 * 100 + 500 * 120
    assert row["proceeds"] == 225_000
    assert row["realized"] == 65_000
    assert row["return_pct"] == pytest.approx(65_000 / 160_000 * 100)


def test_holdings_show_remaining_shares_and_drop_fully_sold_lots():
    buys = [lot(1, "2330", 100, 1000, "2026-01-02"), lot(2, "2330", 120, 1000, "2026-01-05")]
    stocks = {"2330": ("2330 台積電", quotes("2330", [130]))}
    summary = holding_summary(buys, stocks, [sale(1, "2330", 150, 1500)])
    assert summary["id"].tolist() == [2]
    assert summary.iloc[0]["shares"] == 500
    assert summary.iloc[0]["cost"] == 60_000


def test_sale_cannot_use_shares_bought_after_the_sale_date():
    from portfolio import allocate_sales

    buys = [lot(1, "2330", 100, 1000, "2026-01-02"), lot(2, "2330", 120, 1000, "2026-01-10")]
    with pytest.raises(ValueError):
        allocate_sales(buys, [sale(1, "2330", 150, 1500, "2026-01-06")])


def test_sales_only_match_the_same_stock():
    from portfolio import allocate_sales

    with pytest.raises(ValueError):
        allocate_sales([lot(1, "2317", 100, 1000)], [sale(1, "2330", 150, 500)])


def test_logged_in_user_sells_and_sees_realized_profit(page):
    database, app = page
    user_id = database.upsert_user("local_test", "test")
    database.add_holding(user_id, "2330", purchase_price=100, shares=2000, purchase_date="2026-01-02")
    app.session_state[auth.TEST_SESSION_KEY] = True
    app.run()
    assert not app.exception

    app.radio(key="portfolio_side").set_value("賣出").run()
    app.number_input(key="portfolio_price").set_value(120.0)
    app.number_input(key="portfolio_lots").set_value(0.5)
    app.button(key="portfolio_submit").click().run()
    assert not app.exception
    assert not app.error

    assert [(s["stock_id"], s["shares"], s["sale_price"]) for s in database.list_sales(user_id)] == [
        ("2330", 500, 120.0)
    ]
    metrics = {metric.label: metric.value for metric in app.metric}
    assert metrics["已實現損益（元）"] == "+10,000"
    assert metrics["總成本（元）"] == "150,000"  # 剩 1.5 張 × 100
    records = app.dataframe[0].value  # 買賣合併紀錄表
    assert records.columns[-1] == "刪除"
    assert records["類型"].tolist() == ["賣出", "買進"]  # 最新的在上面


def test_selling_more_than_held_shows_error_without_saving(page):
    database, app = page
    user_id = database.upsert_user("local_test", "test")
    database.add_holding(user_id, "2330", purchase_price=100, shares=1000, purchase_date="2026-01-02")
    app.session_state[auth.TEST_SESSION_KEY] = True
    app.run()
    app.radio(key="portfolio_side").set_value("賣出").run()
    app.number_input(key="portfolio_price").set_value(120.0)
    app.number_input(key="portfolio_lots").set_value(2.0)
    app.button(key="portfolio_submit").click().run()
    assert app.error[0].value == "賣出張數超過賣出日當時的持股。"
    assert database.list_sales(user_id) == []


def test_trade_records_merge_buys_and_sells_in_date_order():
    from portfolio import trade_records

    buys = [lot(1, "2330", 100, 1000, "2026-01-02"), lot(2, "2330", 120, 1000, "2026-01-08")]
    sales = [sale(1, "2330", 150, 1000, "2026-01-06")]
    stocks = {"2330": ("2330 台積電", quotes("2330", [130]))}
    records = trade_records(buys, sales, stocks)
    assert list(zip(records["kind"], records["id"])) == [("買進", 2), ("賣出", 1), ("買進", 1)]  # 新到舊

    open_lot, sell, sold_out = records.to_dict("records")
    assert sold_out["remaining_lots"] == 0 and math.isnan(sold_out["pnl"])  # 已全部賣出
    assert sell["amount"] == 150_000 and sell["pnl"] == 50_000 and math.isnan(sell["remaining_lots"])
    assert open_lot["remaining_lots"] == 1 and open_lot["pnl"] == 10_000


def test_record_filter_and_deleting_a_sell_row(page):
    import portfolio

    database, app = page
    user_id = database.upsert_user("local_test", "test")
    buy = database.add_holding(user_id, "2330", purchase_price=100, shares=2000, purchase_date="2026-01-02")
    sold = database.add_sale(user_id, "2330", sale_price=120, shares=500, sale_date="2026-01-05")
    app.session_state[auth.TEST_SESSION_KEY] = True
    app.run()

    app.radio(key="portfolio_filter").set_value("賣出").run()
    assert app.dataframe[0].value["類型"].tolist() == ["賣出"]
    app.radio(key="portfolio_filter").set_value("買進").run()
    assert app.dataframe[0].value["類型"].tolist() == ["買進"]

    state = {"portfolio_remove_click": {"row": 0}}
    portfolio_st = portfolio.st
    original = portfolio_st.session_state
    try:
        portfolio.st.session_state = state
        portfolio._remove_selected(database, user_id, [("買進", buy)])  # 有賣出依賴，不可刪
        assert "請先刪除相關的賣出紀錄" in state["portfolio_remove_error"]
        portfolio._remove_selected(database, user_id, [("賣出", sold)])
    finally:
        portfolio.st.session_state = original
    assert database.list_sales(user_id) == []
    assert [h["id"] for h in database.list_holdings(user_id)] == [buy]


# ---------- 買進可搜尋任何上市股票 ----------

def test_buy_options_list_loaded_stocks_first_then_whole_catalog_without_duplicates():
    from portfolio import buy_options

    options = buy_options(["2330 台積電"], CATALOG)
    assert options == ["2330 台積電", "1101 台泥", "2454 聯發科"]


def test_buy_list_includes_catalog_and_sell_list_only_held(page):
    database, app = page
    app.session_state[auth.TEST_SESSION_KEY] = True
    app.run()
    assert app.selectbox(key="portfolio_stock").options == ["2330 台積電", "1101 台泥", "2454 聯發科"]

    user_id = database.upsert_user("local_test", "test")
    database.add_holding(user_id, "2330", purchase_price=100, shares=1000, purchase_date="2026-01-02")
    app.run()
    app.radio(key="portfolio_side").set_value("賣出").run()
    assert app.selectbox(key="portfolio_stock_sell").options == ["2330 台積電"]


def test_buying_a_stock_without_prices_fetches_them_and_shows_profit(page, monkeypatch):
    import stock_lookup

    database, app = page
    fetched = []

    def fake_fetch(stock_id, days=180):
        fetched.append(stock_id)
        database.upsert_prices(quotes(stock_id, [1000.0, 1100.0], name="聯發科"))
        return {"stock_id": stock_id, "source_rows": 2}

    monkeypatch.setattr(stock_lookup, "fetch_and_store_stock", fake_fetch)
    app.session_state[auth.TEST_SESSION_KEY] = True
    app.run()
    app.selectbox(key="portfolio_stock").set_value("2454 聯發科")
    app.number_input(key="portfolio_price").set_value(1000.0)
    app.number_input(key="portfolio_lots").set_value(1.0)
    app.button(key="portfolio_submit").click().run()
    assert not app.exception
    assert fetched == ["2454"]

    assert app.dataframe[0].value["股票"].tolist() == ["2454 聯發科"]
    metrics = {metric.label: metric.value for metric in app.metric}
    assert metrics["未實現損益（元）"] == "+100,000"

    app.radio(key="portfolio_side").set_value("賣出").run()
    assert app.selectbox(key="portfolio_stock_sell").options == ["2454 聯發科"]


def test_buy_list_falls_back_to_loaded_stocks_when_catalog_is_unavailable(page, monkeypatch):
    import requests
    import stock_lookup

    def offline():
        raise requests.ConnectionError("offline")

    monkeypatch.setattr(stock_lookup, "_twse_search_catalog", offline)
    database, app = page
    app.session_state[auth.TEST_SESSION_KEY] = True
    app.run()
    assert not app.exception
    assert app.selectbox(key="portfolio_stock").options == ["2330 台積電"]


def test_same_day_buys_and_sells_follow_entry_order():
    from portfolio import trade_records

    buys = [
        {**lot(1, "1101", 20, 1000, "2026-11-29"), "created_at": "2026-11-29T01:00:00.000Z"},
        {**lot(2, "1101", 24, 1000, "2026-11-29"), "created_at": "2026-11-29T03:00:00.000Z"},
    ]
    sales = [{**sale(1, "1101", 30, 1000, "2026-11-29"), "created_at": "2026-11-29T02:00:00.000Z"}]
    records = trade_records(buys, sales, {"1101": ("1101 台泥", quotes("1101", [25]))})
    assert list(zip(records["kind"], records["id"])) == [("買進", 2), ("賣出", 1), ("買進", 1)]


def test_old_records_without_entry_time_list_sell_above_buy_on_same_day():
    from portfolio import trade_records

    records = trade_records([lot(1, "1101", 20, 1000, "2026-11-29")],
                            [sale(1, "1101", 30, 500, "2026-11-29")],
                            {"1101": ("1101 台泥", quotes("1101", [25]))})
    assert records["kind"].tolist() == ["賣出", "買進"]
