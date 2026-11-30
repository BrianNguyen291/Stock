"""持股損益：記錄買進與賣出，計算未實現損益、已實現損益、報酬率與持股比重。

未實現損益以資料庫中最新一個交易日的收盤價（未還原）計算；已實現損益以賣出價計算。
兩者都未計手續費、證交稅與股利。賣出依「先進先出」對應到同一檔股票最早的買進紀錄。
買進存在 holdings、賣出存在 sales 資料表；資料庫以「股」為單位，畫面以「張」輸入（1 張 = 1000 股）。
"""

from __future__ import annotations

from datetime import date
import math
import sqlite3

import altair as alt
import pandas as pd
import requests
import streamlit as st

import auth
from database import StockDatabase

PAGE_NAME = "持股損益"
LOT_SIZE = 1000
# 類別色依固定順序指派（dataviz 參考色盤，已通過色盲辨識檢查）；超過的股票併入「其他」，不另生顏色。
PIE_COLORS = ("#2a78d6", "#eb6834", "#1baf7a", "#eda100", "#e87ba4", "#008300", "#6250d6", "#e34948")
OTHER_LABEL = "其他"
OTHER_COLOR = "#a3a4aa"
UP_COLOR, DOWN_COLOR = "#e5484d", "#12a594"  # 與首頁一致：台股漲紅跌綠

SUMMARY_COLUMNS = (
    "id", "stock_id", "label", "purchase_date", "purchase_price", "shares", "cost",
    "latest_close", "quote_date", "market_value", "unrealized", "return_pct",
)
BUY, SELL = "買進", "賣出"
SELL_ROW_COLOR = "#FFF6CC"  # 賣出列淡黃色底，與買進列區分
RECORD_FILTERS = {"全部": None, "買進": BUY, "賣出": SELL}
RECORD_COLUMNS = (
    "kind", "id", "stock_id", "label", "date", "price", "lots", "remaining_lots", "cost",
    "latest_close", "amount", "pnl", "return_pct",
)
REALIZED_COLUMNS = (
    "id", "stock_id", "label", "sale_date", "sale_price", "shares", "cost", "proceeds",
    "realized", "return_pct",
)


# ---------- 計算（不依賴 Streamlit，可直接測試） ----------

def lots_to_shares(lots: float) -> int:
    """張數換算為股數；最小單位 0.001 張（1 股），可記錄零股。"""
    if isinstance(lots, bool) or not isinstance(lots, (int, float)) or not math.isfinite(lots):
        raise ValueError("張數必須是數字")
    shares = round(lots * LOT_SIZE)
    if shares <= 0 or abs(lots * LOT_SIZE - shares) > 1e-6:
        raise ValueError("張數必須大於 0，最小單位為 0.001 張（1 股）")
    return shares


def frames_by_stock_id(stocks: dict[str, pd.DataFrame]) -> dict[str, tuple[str, pd.DataFrame]]:
    """app 以「代號 名稱」為鍵，這裡改成以代號查詢 (顯示名稱, 行情)。"""
    return {label.split(" ", 1)[0]: (label, frame) for label, frame in stocks.items()}


def buy_options(stock_labels: list[str], catalog: list[dict[str, str]]) -> list[str]:
    """買進可選：已載入行情的股票在前，其餘依代號列出證交所全部上市股票（同代號不重複）。"""
    known = {label.split(" ", 1)[0] for label in stock_labels}
    extra = sorted(
        (f'{item["stock_id"]} {item["stock_name"]}' for item in catalog if item["stock_id"] not in known),
        key=lambda label: label.split(" ", 1)[0],
    )
    return list(stock_labels) + extra


def with_stored_prices(stocks_by_id: dict[str, tuple[str, pd.DataFrame]], stock_ids,
                       database: StockDatabase) -> dict[str, tuple[str, pd.DataFrame]]:
    """持股中若有 app 尚未載入的股票（例如剛從證交所搜尋買進），直接從資料庫讀行情。"""
    missing = sorted({stock_id for stock_id in stock_ids if stock_id not in stocks_by_id})
    if not missing:
        return stocks_by_id
    names = {item["stock_id"]: item["stock_name"] for item in database.list_available_stocks()}
    result = dict(stocks_by_id)
    for stock_id in missing:
        frame = database.query_prices(stock_id, indicators=False)
        if not frame.empty:
            result[stock_id] = (f"{stock_id} {names.get(stock_id, '')}".strip(), frame)
    return result


def latest_row(frame: pd.DataFrame | None) -> pd.Series | None:
    """最新一個有收盤價的交易日。"""
    if frame is None or frame.empty or "close" not in frame:
        return None
    priced = frame.dropna(subset=["close"]).sort_values("date")
    return None if priced.empty else priced.iloc[-1]


def allocate_sales(holdings: list[dict], sales: list[dict]) -> tuple[dict[int, int], list[dict]]:
    """先進先出：每筆賣出依序扣掉同一檔股票最早、且在賣出日（含）之前買進的股數。

    回傳 (每筆買進剩餘股數, 每筆賣出對應的買進成本)；賣出超過持股時拋出 ValueError。
    """
    remaining = {lot["id"]: lot["shares"] for lot in holdings}
    lots = sorted(holdings, key=lambda lot: (str(lot["purchase_date"]), lot["id"]))
    matched = []
    for sale in sorted(sales, key=lambda sale: (str(sale["sale_date"]), sale["id"])):
        need, cost = sale["shares"], 0.0
        for lot in lots:
            if need == 0:
                break
            if lot["stock_id"] != sale["stock_id"] or str(lot["purchase_date"]) > str(sale["sale_date"]):
                continue
            used = min(need, remaining[lot["id"]])
            remaining[lot["id"]] -= used
            cost += used * lot["purchase_price"]
            need -= used
        if need:
            raise ValueError(f'{sale["stock_id"]} 的賣出張數超過當時的持股')
        matched.append({**sale, "cost": cost})
    return remaining, matched


def realized_summary(holdings: list[dict], sales: list[dict],
                     stocks_by_id: dict[str, tuple[str, pd.DataFrame]]) -> pd.DataFrame:
    """每筆賣出一列：成本為先進先出對應的買進金額，已實現損益 = 賣出金額 − 成本。"""
    _, matched = allocate_sales(holdings, sales)
    rows = []
    for sale in matched:
        proceeds = sale["sale_price"] * sale["shares"]
        rows.append({
            "id": sale["id"], "stock_id": sale["stock_id"],
            "label": stocks_by_id.get(sale["stock_id"], (sale["stock_id"], None))[0],
            "sale_date": sale["sale_date"], "sale_price": sale["sale_price"], "shares": sale["shares"],
            "cost": sale["cost"], "proceeds": proceeds, "realized": proceeds - sale["cost"],
            "return_pct": (proceeds - sale["cost"]) / sale["cost"] * 100,
        })
    return pd.DataFrame(rows, columns=REALIZED_COLUMNS)


def trade_records(holdings: list[dict], sales: list[dict],
                  stocks_by_id: dict[str, tuple[str, pd.DataFrame]]) -> pd.DataFrame:
    """買進與賣出合併成一張表，依日期排序。

    買進列：成本、市值與未實現損益以剩餘張數計算；已全部賣出的買進，這些欄位為 NaN。
    賣出列：成本為先進先出對應的買進金額，金額為賣出金額，損益為已實現損益。
    """
    remaining, _ = allocate_sales(holdings, sales)
    rows = []
    for lot in holdings:
        label, frame = stocks_by_id.get(lot["stock_id"], (lot["stock_id"], None))
        quote = latest_row(frame)
        close = float(quote["close"]) if quote is not None else math.nan
        left = remaining[lot["id"]]
        cost = lot["purchase_price"] * left if left else math.nan
        value = close * left if left else math.nan
        rows.append({
            "kind": BUY, "id": lot["id"], "stock_id": lot["stock_id"], "label": label,
            "date": str(lot["purchase_date"]), "price": lot["purchase_price"],
            "lots": lot["shares"] / LOT_SIZE, "remaining_lots": left / LOT_SIZE,
            "cost": cost, "latest_close": close, "amount": value, "pnl": value - cost,
            "return_pct": (value - cost) / cost * 100 if left else math.nan,
        })
    for sale in realized_summary(holdings, sales, stocks_by_id).to_dict("records"):
        rows.append({
            "kind": SELL, "id": sale["id"], "stock_id": sale["stock_id"], "label": sale["label"],
            "date": str(sale["sale_date"]), "price": sale["sale_price"],
            "lots": sale["shares"] / LOT_SIZE, "remaining_lots": math.nan,
            "cost": sale["cost"], "latest_close": math.nan, "amount": sale["proceeds"],
            "pnl": sale["realized"], "return_pct": sale["return_pct"],
        })
    # 最新的在最上面：依交易日期由新到舊；同一天再依實際輸入先後（created_at）由新到舊，買賣交錯呈現。
    # 舊紀錄沒有輸入時間時，排在同日有輸入時間的紀錄之後，且同日賣出在買進之上。
    entered = {(BUY, lot["id"]): lot.get("created_at") or "" for lot in holdings}
    entered.update({(SELL, sale["id"]): sale.get("created_at") or "" for sale in sales})
    order = {BUY: 0, SELL: 1}
    rows.sort(key=lambda row: (row["date"], entered[(row["kind"], row["id"])], order[row["kind"]], row["id"]),
              reverse=True)
    return pd.DataFrame(rows, columns=RECORD_COLUMNS)


def holding_summary(holdings: list[dict], stocks_by_id: dict[str, tuple[str, pd.DataFrame]],
                    sales: list[dict] = ()) -> pd.DataFrame:
    """每筆仍有剩餘股數的買進一列；查不到行情的持股，市值與損益為 NaN（不當成 0）。"""
    remaining, _ = allocate_sales(holdings, list(sales))
    rows = []
    for lot in holdings:
        shares = remaining[lot["id"]]
        if shares == 0:
            continue
        label, frame = stocks_by_id.get(lot["stock_id"], (lot["stock_id"], None))
        quote = latest_row(frame)
        close = float(quote["close"]) if quote is not None else math.nan
        cost = lot["purchase_price"] * shares
        value = close * shares
        rows.append({
            "id": lot["id"], "stock_id": lot["stock_id"], "label": label,
            "purchase_date": lot["purchase_date"], "purchase_price": lot["purchase_price"],
            "shares": shares, "cost": cost, "latest_close": close,
            "quote_date": pd.Timestamp(quote["date"]).date() if quote is not None else None,
            "market_value": value, "unrealized": value - cost,
            "return_pct": (value - cost) / cost * 100,
        })
    return pd.DataFrame(rows, columns=SUMMARY_COLUMNS)


def portfolio_totals(summary: pd.DataFrame) -> dict:
    """只加總有報價的持股，成本與市值才可比較。"""
    priced = summary.dropna(subset=["market_value"])
    cost = float(priced["cost"].sum())
    value = float(priced["market_value"].sum())
    pnl = value - cost
    return {
        "cost": cost, "market_value": value, "unrealized": pnl,
        "return_pct": pnl / cost * 100 if cost else math.nan,
        "unpriced": len(summary) - len(priced),
    }


def position_weights(summary: pd.DataFrame, max_slices: int = len(PIE_COLORS)) -> pd.DataFrame:
    """依股票加總市值算比重；超過 max_slices 檔時，市值最小的併入「其他」。"""
    priced = summary.dropna(subset=["market_value"])
    priced = priced[priced["market_value"] > 0]
    if priced.empty:
        return pd.DataFrame(columns=["stock_id", "label", "market_value", "weight_pct"])
    grouped = (
        priced.groupby(["stock_id", "label"], as_index=False)["market_value"].sum()
        .sort_values(["market_value", "stock_id"], ascending=[False, True])
    )
    if len(grouped) > max_slices:
        kept, rest = grouped.iloc[:max_slices - 1], grouped.iloc[max_slices - 1:]
        other = pd.DataFrame([{"stock_id": "", "label": OTHER_LABEL, "market_value": rest["market_value"].sum()}])
        grouped = pd.concat([kept, other], ignore_index=True)
    grouped["weight_pct"] = grouped["market_value"] / grouped["market_value"].sum() * 100
    return grouped.reset_index(drop=True)


def weight_chart(weights: pd.DataFrame) -> alt.Chart:
    """持股市值比重圓環圖。顏色依股票代號固定順序指派，不隨市值排名變動。"""
    stocks = sorted(label for label in weights["label"] if label != OTHER_LABEL)
    domain = stocks + ([OTHER_LABEL] if OTHER_LABEL in set(weights["label"]) else [])
    colors = list(PIE_COLORS[:len(stocks)]) + ([OTHER_COLOR] if OTHER_LABEL in domain else [])
    data = weights.assign(order=range(len(weights)))
    return alt.Chart(data).mark_arc(innerRadius=70, stroke="#ffffff", strokeWidth=2).encode(
        theta=alt.Theta("market_value:Q", stack=True),
        color=alt.Color(
            "label:N", scale=alt.Scale(domain=domain, range=colors),
            legend=alt.Legend(title=None, orient="right", labelFontSize=13),
        ),
        order=alt.Order("order:Q"),
        tooltip=[
            alt.Tooltip("label:N", title="股票"),
            alt.Tooltip("market_value:Q", title="市值（元）", format=",.0f"),
            alt.Tooltip("weight_pct:Q", title="比重（%）", format=".2f"),
        ],
    ).properties(height=300)


# ---------- 畫面 ----------

def signed_in_user_id(navigate=None, feature: str = PAGE_NAME) -> int | None:
    """回傳登入者的資料庫 ID；訪客或資料庫錯誤時顯示提示並回傳 None。"""
    try:
        user_id = auth.current_user_id()
    except (OSError, sqlite3.Error, ValueError):
        st.error("目前無法載入使用者資料，請稍後再試。")
        return None
    if user_id is None:
        st.info(f"登入後即可使用「{feature}」，資料只有你自己看得到。")
        if navigate is not None:
            st.button("前往登入", on_click=navigate, args=("登入",), key=f"login_for_{feature}")
    return user_id


def _money(value: float) -> str:
    return "-" if value is None or pd.isna(value) else f"{value:,.0f}"


def _pnl_color(value) -> str:
    if value is None or pd.isna(value) or value == 0:
        return ""
    return f"color: {UP_COLOR if value > 0 else DOWN_COLOR}"


def _render_add_form(database: StockDatabase, user_id: int, stock_labels: list[str],
                     held_labels: list[str]) -> None:
    side = st.radio("交易類型", ["買進", "賣出"], horizontal=True, key="portfolio_side")
    selling = side == "賣出"
    if selling and not held_labels:
        st.info("目前沒有持股可賣出，請先記錄買進。")
        return
    with st.form("portfolio_add", clear_on_submit=True, border=True):
        st.markdown("**記錄賣出**" if selling else "**新增持股**")
        stock_col, price_col, lots_col, date_col = st.columns([2, 1, 1, 1])
        label = stock_col.selectbox("股票", held_labels if selling else _all_buy_options(stock_labels),
                                    key="portfolio_stock_sell" if selling else "portfolio_stock",
                                    placeholder="輸入代號或名稱搜尋")
        price = price_col.number_input(f"{side}價（元）", min_value=0.01, value=None, step=0.5,
                                       format="%.2f", key="portfolio_price")
        lots = lots_col.number_input("張數", min_value=0.001, value=1.0, step=1.0,
                                     format="%.3f", key="portfolio_lots",
                                     help="1 張 = 1000 股；零股請輸入小數，例如 0.25 張 = 250 股")
        traded = date_col.date_input(f"{side}日期", value=date.today(), max_value=date.today(),
                                     key="portfolio_date")
        submitted = st.form_submit_button("記錄賣出" if selling else "加入持股", type="primary",
                                          key="portfolio_submit")
    if not submitted:
        return
    if not label:
        st.error("請選擇股票。")
        return
    if price is None:
        st.error(f"請輸入{side}價。")
        return
    stock_id = label.split(" ", 1)[0]
    try:
        shares = lots_to_shares(lots)
        if selling:
            database.add_sale(user_id, stock_id, sale_price=float(price), shares=shares, sale_date=traded)
        else:
            database.add_holding(user_id, stock_id, purchase_price=float(price),
                                 shares=shares, purchase_date=traded)
    except ValueError as exc:
        st.error(str(exc))
        return
    except (OSError, sqlite3.Error):
        st.error(f"{side}紀錄儲存失敗，請稍後再試。")
        return
<<<<<<< HEAD
    if not selling and label not in stock_labels:
        _fetch_prices_for_new_stock(stock_id)


def _all_buy_options(stock_labels: list[str]) -> list[str]:
    """證交所目錄暫時抓不到時，退回只列出已載入行情的股票。"""
    from stock_lookup import _twse_search_catalog

    try:
        catalog = _twse_search_catalog()
    except (requests.RequestException, ValueError, OSError):
        return stock_labels
    return buy_options(stock_labels, catalog)


def _fetch_prices_for_new_stock(stock_id: str) -> None:
    """買進尚無行情的股票時，向證交所抓近半年日成交資料，並加入每日自動更新。"""
    from stock_lookup import cached_stock_prices, fetch_and_store_stock

    try:
        with st.spinner("正在向證交所取得這檔股票的行情…"):
            result = fetch_and_store_stock(stock_id, days=180)
    except (RuntimeError, ValueError, OSError, requests.RequestException):
        st.warning("已記錄買進，但暫時無法取得這檔股票的行情，損益稍後才會顯示。")
        return
    if not result.get("source_rows"):
        st.warning("已記錄買進，但證交所沒有回傳這檔股票的交易資料。")
        return
    cached_stock_prices.clear()


def _remove_selected(database: StockDatabase, user_id: int, records: list[tuple[str, int]]) -> None:
    """records 為畫面上每一列的 (類型, id)，依點選的列刪除買進或賣出紀錄。"""
    click = st.session_state.get("portfolio_remove_click")
    if click is None:
        return
    kind, record_id = records[click["row"]]
    try:
        if kind == SELL:
            database.remove_sale(user_id, record_id)
        else:
            database.remove_holding(user_id, record_id)
    except ValueError as exc:
        st.session_state["portfolio_remove_error"] = str(exc)
    except (OSError, sqlite3.Error):
        st.session_state["portfolio_remove_error"] = f"{kind}紀錄刪除失敗，請稍後再試。"


def _render_totals(summary: pd.DataFrame, realized: pd.DataFrame) -> None:
    if summary.empty and realized.empty:
=======


def _remove_selected(database: StockDatabase, user_id: int, holding_ids: list[int]) -> None:
    click = st.session_state.get("portfolio_remove_click")
    if click is None:
        return
    try:
        database.remove_holding(user_id, holding_ids[click["row"]])
    except (OSError, sqlite3.Error, ValueError):
        st.error("持股刪除失敗，請稍後再試。")


def _render_totals(summary: pd.DataFrame) -> None:
    if summary.empty:
>>>>>>> origin/main
        st.info("尚未記錄持股，請在下方輸入買進價、張數與日期。")
        return
    totals = portfolio_totals(summary)
    cards = st.container(key="dashboard_summary")
<<<<<<< HEAD
    cost_col, value_col, pnl_col, return_col, realized_col = cards.columns(5)
    realized_col.metric("已實現損益（元）", f'{realized["realized"].sum():+,.0f}')
=======
    cost_col, value_col, pnl_col, return_col = cards.columns(4)
>>>>>>> origin/main
    cost_col.metric("總成本（元）", _money(totals["cost"]))
    value_col.metric("目前市值（元）", _money(totals["market_value"]))
    # delta_color="inverse"：正數顯示紅色，符合台股漲紅跌綠。
    pnl_col.metric("未實現損益（元）", f'{totals["unrealized"]:+,.0f}',
                   f'{totals["return_pct"]:+.2f}%' if not pd.isna(totals["return_pct"]) else None,
                   delta_color="inverse")
    return_col.metric("報酬率", "-" if pd.isna(totals["return_pct"]) else f'{totals["return_pct"]:+.2f}%')
    if totals["unpriced"]:
        st.warning(f'{totals["unpriced"]} 筆持股查無行情，未計入總計與比重。')

<<<<<<< HEAD
=======

def _render_overview(summary: pd.DataFrame, database: StockDatabase, user_id: int) -> None:
    if summary.empty:
        return
    table = pd.DataFrame({
        "股票": summary["label"],
        "買進日期": summary["purchase_date"],
        "買進價": summary["purchase_price"],
        "張數": summary["shares"] / LOT_SIZE,
        "成本（元）": summary["cost"],
        "最新收盤價": summary["latest_close"],
        "收盤日": summary["quote_date"].astype(str).replace("None", "-"),
        "市值（元）": summary["market_value"],
        "未實現損益（元）": summary["unrealized"],
        "報酬率（%）": summary["return_pct"],
        "刪除": ["刪除"] * len(summary),
    })
    styled = table.style.format({
        "買進價": "{:,.2f}", "張數": "{:,.3f}", "成本（元）": "{:,.0f}", "最新收盤價": "{:,.2f}",
        "市值（元）": "{:,.0f}", "未實現損益（元）": "{:+,.0f}", "報酬率（%）": "{:+.2f}",
    }, na_rep="-").map(_pnl_color, subset=["未實現損益（元）", "報酬率（%）"])
    st.dataframe(
        styled, hide_index=True, use_container_width=True,
        column_config={
            "刪除": st.column_config.ButtonColumn(
                "刪除", width="small", type="secondary",
                key="portfolio_remove_click", on_click=_remove_selected,
                args=(database, user_id, summary["id"].tolist()),
            ),
        },
    )
    st.caption("損益以最新收盤價（未還原）計算，未計手續費、證交稅與股利。")
>>>>>>> origin/main

def _sell_row_background(row: pd.Series) -> list[str]:
    return [f"background-color: {SELL_ROW_COLOR}" if row["類型"] == SELL else ""] * len(row)


def _render_records(records: pd.DataFrame, database: StockDatabase, user_id: int) -> None:
    if records.empty:
        return
    shown = st.radio("顯示", list(RECORD_FILTERS), horizontal=True, key="portfolio_filter")
    if RECORD_FILTERS[shown]:
        records = records[records["kind"] == RECORD_FILTERS[shown]]
    if records.empty:
        st.info(f"目前沒有{shown}紀錄。")
        return
    table = pd.DataFrame({
        "類型": records["kind"],
        "股票": records["label"],
        "日期": records["date"],
        "成交價": records["price"],
        "張數": records["lots"],
        "剩餘張數": records["remaining_lots"],
        "成本（元）": records["cost"],
        "最新收盤價": records["latest_close"],
        "市值／賣出金額（元）": records["amount"],
        "損益（元）": records["pnl"],
        "報酬率（%）": records["return_pct"],
        "刪除": ["刪除"] * len(records),
    })
    formats = {
        "成交價": "{:,.2f}", "張數": "{:,.3f}", "剩餘張數": "{:,.3f}", "成本（元）": "{:,.0f}",
        "最新收盤價": "{:,.2f}", "市值／賣出金額（元）": "{:,.0f}", "損益（元）": "{:+,.0f}",
        "報酬率（%）": "{:+.2f}",
    }
    # 先轉成文字：st.dataframe 會把 NaN 顯示成 None，不吃 Styler 的 na_rep。
    shown_table = table.assign(**{
        column: table[column].map(lambda value, pattern=pattern: "-" if pd.isna(value) else pattern.format(value))
        for column, pattern in formats.items()
    })
    pnl_columns = ["損益（元）", "報酬率（%）"]
    styled = (
        shown_table.style
        .apply(_sell_row_background, axis=1)
        .apply(lambda column: [_pnl_color(value) for value in table[column.name]], subset=pnl_columns)
    )
    st.dataframe(
        styled, hide_index=True, use_container_width=True,
        column_config={
            **{column: st.column_config.TextColumn(column, alignment="right") for column in formats},
            "刪除": st.column_config.ButtonColumn(
                "刪除", width="small", type="secondary",
                key="portfolio_remove_click", on_click=_remove_selected,
                args=(database, user_id, list(zip(records["kind"], records["id"]))),
            ),
        },
    )


def _render_overview(summary: pd.DataFrame) -> None:
    if summary.empty:
        return
    weights = position_weights(summary)
    if weights.empty:
        return
    st.markdown("**持股比重（依目前市值）**")
    chart_col, table_col = st.columns([3, 2], vertical_alignment="center")
    chart_col.altair_chart(weight_chart(weights), use_container_width=True)
    table_col.dataframe(
        pd.DataFrame({"股票": weights["label"], "市值（元）": weights["market_value"],
                      "比重（%）": weights["weight_pct"]})
        .style.format({"市值（元）": "{:,.0f}", "比重（%）": "{:.2f}"}),
        hide_index=True, use_container_width=True,
    )


def render_portfolio(stocks: dict[str, pd.DataFrame], navigate=None, *, database: StockDatabase | None = None) -> None:
    """持股損益頁。stocks 為 app 已載入的「代號 名稱」→ 行情（含技術指標）。"""
    st.subheader(PAGE_NAME)
    user_id = signed_in_user_id(navigate, PAGE_NAME)
    if user_id is None:
        return
    database = database or StockDatabase()
    by_id = frames_by_stock_id(stocks)
    stock_labels = [label for label, frame in stocks.items() if not frame.empty]

<<<<<<< HEAD
    def load():
        holdings, sales = database.list_holdings(user_id), database.list_sales(user_id)
        prices = with_stored_prices(by_id, [lot["stock_id"] for lot in holdings], database)
        return (holding_summary(holdings, prices, sales), realized_summary(holdings, sales, prices),
                trade_records(holdings, sales, prices))

    totals_area = st.container()
    removal_error = st.session_state.pop("portfolio_remove_error", None)
    if removal_error:
        st.error(removal_error)
    try:
        summary, realized, records = load()
    except (OSError, sqlite3.Error, ValueError):
        st.error("目前無法讀取持股，請稍後再試。")
        return
    held_labels = list(dict.fromkeys(summary["label"]))
=======
    totals_area = st.container()
>>>>>>> origin/main
    if stock_labels:
        _render_add_form(database, user_id, stock_labels, held_labels)
    else:
        st.warning("目前沒有可選擇的股票行情，請先用上方搜尋框查詢股票。")
    try:
<<<<<<< HEAD
        summary, realized, records = load()  # 重新讀取，表單剛送出的紀錄立即反映
    except (OSError, sqlite3.Error, ValueError):
        st.error("目前無法讀取持股，請稍後再試。")
        return
    with totals_area:
        _render_totals(summary, realized)
    _render_records(records, database, user_id)
    _render_overview(summary)
=======
        summary = holding_summary(database.list_holdings(user_id), by_id)
    except (OSError, sqlite3.Error):
        st.error("目前無法讀取持股，請稍後再試。")
        return
    with totals_area:
        _render_totals(summary)
    _render_overview(summary, database, user_id)
>>>>>>> origin/main
