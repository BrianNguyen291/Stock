"""資料庫驗收：隔離的暫存資料庫，不觸碰正式資料。"""

import sqlite3
from pathlib import Path
import shutil
import subprocess
import sys

import pandas as pd
import pytest

from database import StockDatabase, get_database_path
from data_processor import process_data

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def database(tmp_path):
    return StockDatabase(tmp_path / "test.sqlite3")


def prices(stock_id="2327", count=65):
    close = [10 * (i + 1) for i in range(count)]
    return pd.DataFrame({
        "stock_id": stock_id, "stock_name": "測試",
        "date": pd.bdate_range("2026-01-01", periods=count),
        "open": close, "high": close, "low": close, "close": close,
        "trade_volume": [100 * (i + 1) for i in range(count)],
    })


def test_google_user_identity_survives_profile_changes(database):
    user = database.upsert_user("google", "subject-a", email="old@example.com")
    assert database.upsert_user("google", "subject-a", email="new@example.com") == user
    assert database.upsert_user("google", "subject-b", email="new@example.com") != user


def test_watchlists_are_isolated_between_accounts(database):
    a = database.upsert_user("google", "subject-a")
    b = database.upsert_user("google", "subject-b")

    assert database.add_to_watchlist(a, "2327")
    assert not database.add_to_watchlist(a, "2327")
    assert database.add_to_watchlist(b, "2492")
    assert database.list_watchlist(a) == ["2327"]
    assert database.list_watchlist(b) == ["2492"]
    assert not database.remove_from_watchlist(a, "2492")
    assert not database.remove_from_watchlist(b, "2327")

    assert database.add_to_watchlist(b, "2327")
    assert database.remove_from_watchlist(a, "2327")
    assert database.list_watchlist(a) == []
    assert database.list_watchlist(b) == ["2327", "2492"]


def test_holdings_are_isolated_even_when_both_accounts_own_same_stock(database):
    a = database.upsert_user("google", "subject-a")
    b = database.upsert_user("google", "subject-b")
    lot_a = database.add_holding(a, "2327", purchase_price=100, shares=1000, purchase_date="2026-01-02")
    lot_b = database.add_holding(b, "2327", purchase_price=200, shares=2000, purchase_date="2026-01-05")

    holdings = database.list_holdings(a)
    assert holdings[0].pop("created_at")  # 新增時記錄輸入時間
    assert holdings == [
        {"id": lot_a, "stock_id": "2327", "purchase_price": 100, "shares": 1000, "purchase_date": "2026-01-02"}
    ]
    assert [lot["id"] for lot in database.list_holdings(b)] == [lot_b]
    assert not database.remove_holding(a, lot_b)
    assert not database.remove_holding(b, lot_a)
    assert database.remove_holding(a, lot_a)
    assert database.list_holdings(a) == []
    assert [lot["id"] for lot in database.list_holdings(b)] == [lot_b]


def test_personal_tables_require_a_registered_owner(database):
    with pytest.raises(sqlite3.IntegrityError):
        database.add_to_watchlist(999, "2327")
    with pytest.raises(sqlite3.IntegrityError):
        database.add_holding(999, "2327", purchase_price=100, shares=1000, purchase_date="2026-01-02")
    with pytest.raises(sqlite3.IntegrityError), database.connect() as connection:
        connection.execute(
            "INSERT INTO alerts(user_id, stock_id, kind, threshold) VALUES (999, '2327', 'price_above', 100)"
        )


def test_import_bundled_csv_is_idempotent_and_matches_all_rows(database):
    for filename in ("2327.csv", "2492.csv"):
        path = ROOT / filename
        original = pd.read_csv(path, encoding="utf-8-sig", dtype={"stock_id": str})
        assert database.import_csv(path) == len(original)
        database.import_csv(path)
        result = database.query_prices(path.stem, indicators=False)
        assert len(result) == len(original)
        assert result["date"].dt.strftime("%Y-%m-%d").tolist() == original["date"].tolist()
        for column in ("open", "high", "low", "close", "trade_volume"):
            assert result[column].tolist() == original[column].tolist()
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM stocks").fetchone()[0] == 2
        assert connection.execute("SELECT COUNT(*) FROM update_logs").fetchone()[0] == 4


def test_upsert_keeps_stocks_separate_and_seed_does_not_overwrite(database):
    first = prices(count=1)
    database.upsert_prices(pd.concat([first, prices("2492", count=1)]))
    updated = first.assign(open=55, high=55, low=55, close=55)
    database.upsert_prices(updated)
    assert database.query_prices("2327")["close"].tolist() == [55]
    assert database.query_prices("2492")["close"].tolist() == [10]
    assert database.upsert_prices(first, only_if_empty=True) == 0
    assert database.query_prices("2327")["close"].tolist() == [55]


def test_full_windows_and_inclusive_query_use_previous_trading_days(database):
    raw = prices()
    database.upsert_prices(raw)
    all_days = database.query_prices("2327")
    for column, window in (("ma_5", 5), ("ma_20", 20), ("ma_60", 60), ("volume_ma_20", 20)):
        assert all_days[column].iloc[:window - 1].isna().all()
        scale = 100 if column.startswith("volume") else 10
        assert all_days[column].iloc[window - 1] == scale * (window + 1) / 2
    start, end = raw["date"].iloc[59], raw["date"].iloc[61]
    query = database.query_prices("2327", start.date(), end.date())
    assert len(query) == 3
    for column in ("ma_5", "ma_20", "ma_60", "volume_ma_20", "price_change"):
        assert query[column].tolist() == all_days[column].iloc[59:62].tolist()
    assert database.query_prices("9999", start.date(), end.date()).empty
    with pytest.raises(ValueError):
        database.query_prices("2327", end.date(), start.date())


@pytest.mark.parametrize("column,value", [
    ("date", "2026-02-30"), ("stock_id", "bad id"), ("close", float("inf")),
    ("open", None), ("trade_volume", -1), ("trade_volume", 1.5),
    ("trade_volume", 2**63), ("low", 999), ("high", "--"),
])
def test_invalid_batch_does_not_write_any_rows_or_log(database, column, value):
    valid = prices(count=1)
    invalid = valid.assign(stock_id="2492").astype({column: object})
    invalid.loc[0, column] = value
    with pytest.raises(ValueError):
        database.upsert_prices(pd.concat([valid, invalid]))
    with database.connect() as connection:
        for table in ("stocks", "daily_prices", "update_logs"):
            assert connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


def test_sql_failure_rolls_back_prices_stock_metadata_and_log(database):
    database.upsert_prices(prices(count=1))
    with database.connect() as connection:
        connection.execute("""CREATE TRIGGER fail_log BEFORE INSERT ON update_logs
            BEGIN SELECT RAISE(ABORT, 'simulated write failure'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        database.upsert_prices(prices("2492", count=3))
    assert database.query_prices("2492").empty
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM stocks").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM daily_prices").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM update_logs").fetchone()[0] == 1


def test_multi_stock_processing_never_mixes_windows():
    raw = pd.concat([prices(count=5), prices("2492", count=5).assign(close=100, high=100)])
    result = process_data(raw.sample(frac=1, random_state=1))
    assert len(result) == 10
    assert result.groupby("stock_id")["ma_5"].last().to_dict() == {"2327": 30, "2492": 100}
    assert result.groupby("stock_id")["previous_close"].first().to_dict() == {"2327": 10, "2492": 100}


def test_azure_defaults_and_explicit_path_are_isolated(monkeypatch, tmp_path):
    monkeypatch.delenv("STOCK_DB_PATH", raising=False)
    monkeypatch.setenv("WEBSITE_SITE_NAME", "stock")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("WEBSITE_SLOT_NAME", raising=False)
    production = get_database_path()
    monkeypatch.setenv("WEBSITE_SLOT_NAME", "test")
    test = get_database_path()
    assert production == tmp_path / "data" / "stock" / "production.sqlite3"
    assert test == tmp_path / "data" / "stock" / "test.sqlite3"
    monkeypatch.setenv("STOCK_DB_PATH", str(tmp_path / "custom.sqlite3"))
    assert get_database_path() == tmp_path / "custom.sqlite3"
    monkeypatch.setenv("STOCK_DB_PATH", "relative.sqlite3")
    with pytest.raises(ValueError):
        get_database_path()


@pytest.mark.parametrize("stdio_encoding", ["utf-8", "cp1252"])
def test_local_restart_and_replaced_deployment_preserve_database(tmp_path, monkeypatch, stdio_encoding):
    # 本機模擬；不代表已在 Azure 執行重啟／部署驗收。
    monkeypatch.setenv("PYTHONIOENCODING", stdio_encoding)
    deployment = tmp_path / "site" / "wwwroot"
    deployment.mkdir(parents=True)
    path = tmp_path / "data" / "股票.sqlite3"
    for filename in ("database.py", "data_processor.py"):
        shutil.copy(ROOT / filename, deployment)
    imported = subprocess.run([
        sys.executable, str(deployment / "database.py"), "--db", str(path),
        "--import-csv", str(ROOT / "2327.csv"),
    ], capture_output=True)
    assert imported.returncode == 0, imported.stderr.decode("utf-8", errors="replace")
    assert str(path) in imported.stdout.decode("utf-8")
    before = StockDatabase(path).query_prices("2327")
    shutil.rmtree(deployment)
    deployment.mkdir()
    for filename in ("database.py", "data_processor.py"):
        shutil.copy(ROOT / filename, deployment)
    subprocess.run([
        sys.executable, "-c",
        "from database import StockDatabase; import sys; "
        "assert len(StockDatabase(sys.argv[1]).query_prices('2327')) == int(sys.argv[2])",
        str(path), str(len(before)),
    ], check=True, cwd=deployment, capture_output=True)
    pd.testing.assert_frame_equal(before, StockDatabase(path).query_prices("2327"))


def test_sales_are_validated_against_holdings_and_isolated(database):
    a = database.upsert_user("google", "subject-a")
    b = database.upsert_user("google", "subject-b")
    buy = database.add_holding(a, "2330", purchase_price=100, shares=1000, purchase_date="2026-01-02")

    with pytest.raises(ValueError):
        database.add_sale(a, "2330", sale_price=120, shares=1001, sale_date="2026-01-05")
    with pytest.raises(ValueError):
        database.add_sale(a, "2330", sale_price=120, shares=500, sale_date="2026-01-01")
    with pytest.raises(ValueError):
        database.add_sale(b, "2330", sale_price=120, shares=500, sale_date="2026-01-05")
    assert database.list_sales(a) == []

    sold = database.add_sale(a, "2330", sale_price=120, shares=600, sale_date="2026-01-05")
    with pytest.raises(ValueError):
        database.add_sale(a, "2330", sale_price=120, shares=500, sale_date="2026-01-06")
    sales = database.list_sales(a)
    assert sales[0].pop("created_at")
    assert sales == [
        {"id": sold, "stock_id": "2330", "sale_price": 120.0, "shares": 600, "sale_date": "2026-01-05"}
    ]
    assert database.list_sales(b) == []
    assert not database.remove_sale(b, sold)


def test_buy_used_by_a_sale_cannot_be_removed_until_the_sale_is(database):
    user = database.upsert_user("google", "subject-a")
    buy = database.add_holding(user, "2330", purchase_price=100, shares=1000, purchase_date="2026-01-02")
    sold = database.add_sale(user, "2330", sale_price=120, shares=600, sale_date="2026-01-05")

    with pytest.raises(ValueError):
        database.remove_holding(user, buy)
    assert [lot["id"] for lot in database.list_holdings(user)] == [buy]

    assert database.remove_sale(user, sold)
    assert database.remove_holding(user, buy)
    assert database.list_holdings(user) == []


@pytest.mark.parametrize("price", [0, -1, float("nan"), float("inf"), True])
def test_invalid_sale_price_is_rejected(database, price):
    user = database.upsert_user("google", "subject-a")
    database.add_holding(user, "2330", purchase_price=100, shares=1000, purchase_date="2026-01-02")
    with pytest.raises(ValueError):
        database.add_sale(user, "2330", sale_price=price, shares=100, sale_date="2026-01-05")


def test_old_users_table_is_upgraded_without_losing_personal_data(tmp_path):
    path = tmp_path / "old.sqlite3"
    with sqlite3.connect(path) as old:
        old.executescript("""
            PRAGMA foreign_keys = ON;
            CREATE TABLE users (
                id INTEGER PRIMARY KEY,
                provider TEXT NOT NULL CHECK(provider IN ('google', 'local_test')),
                subject TEXT NOT NULL, email TEXT, display_name TEXT,
                UNIQUE (provider, subject)
            );
            CREATE TABLE watchlists (
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                stock_id TEXT NOT NULL, PRIMARY KEY (user_id, stock_id)
            );
            INSERT INTO users(id, provider, subject) VALUES (7, 'local_test', 'test');
            INSERT INTO watchlists VALUES (7, '2330');
        """)

    database = StockDatabase(path)
    assert database.upsert_user("local_test", "test") == 7
    assert database.list_watchlist(7) == ["2330"]
    new_user = database.create_local_account("alice", "hash")
    assert database.local_account_password_hash("alice") == "hash"
    assert database.upsert_user("local", "alice") == new_user
    with pytest.raises(ValueError):
        database.create_local_account("alice", "other")

    StockDatabase(path)  # 已升級過的資料庫再次開啟不會重複升級
    assert database.list_watchlist(7) == ["2330"]


def test_entry_time_column_is_added_to_old_holdings_and_sales_tables(tmp_path):
    path = tmp_path / "old-trades.sqlite3"
    with sqlite3.connect(path) as old:
        old.executescript("""
            CREATE TABLE users (id INTEGER PRIMARY KEY,
                provider TEXT NOT NULL CHECK(provider IN ('google', 'local_test', 'local')),
                subject TEXT NOT NULL, email TEXT, display_name TEXT, UNIQUE (provider, subject));
            CREATE TABLE holdings (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, stock_id TEXT NOT NULL,
                purchase_price REAL NOT NULL, shares INTEGER NOT NULL, purchase_date TEXT NOT NULL);
            CREATE TABLE sales (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, stock_id TEXT NOT NULL,
                sale_price REAL NOT NULL, shares INTEGER NOT NULL, sale_date TEXT NOT NULL);
            INSERT INTO users VALUES (1, 'local_test', 'test', NULL, NULL);
            INSERT INTO holdings VALUES (5, 1, '1101', 20, 1000, '2026-11-29');
        """)
    database = StockDatabase(path)
    assert database.list_holdings(1) == [{"id": 5, "stock_id": "1101", "purchase_price": 20.0, "shares": 1000,
                                          "purchase_date": "2026-11-29", "created_at": None}]
    database.add_sale(1, "1101", sale_price=30, shares=500, sale_date="2026-11-29")
    assert database.list_sales(1)[0]["created_at"]
