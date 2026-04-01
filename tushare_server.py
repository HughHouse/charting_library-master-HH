"""
TradingView Charting Library - Tushare A股+港股数据后端
UDF 协议实现: /config /symbols /search /history
"""

import time
import warnings
warnings.filterwarnings("ignore")

from fastapi import FastAPI, Query, Request, Cookie
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
import tushare as ts
import pandas as pd
from datetime import datetime
from functools import lru_cache

TUSHARE_TOKEN = "382a31d6e78b311a262e23bcc0bbd271326bdd69dba76522d629aab1"

pro = ts.pro_api(TUSHARE_TOKEN)
app = FastAPI(title="Tushare UDF Feed")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:8081", "http://127.0.0.1:8081", "http://localhost:8080"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

import logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("udf")

@app.middleware("http")
async def log_requests(request, call_next):
    logger.info(f">>> {request.method} {request.url}")
    response = await call_next(request)
    logger.info(f"<<< {response.status_code} {request.url.path}")
    return response

SUPPORTED_RESOLUTIONS = ["D", "2D", "3D", "W", "3W", "M", "6M"]
MINUTE_FREQ_MAP = {"1": "1min", "5": "5min", "15": "15min", "30": "30min", "60": "60min"}


# ─── 股票列表缓存（A股+港股，当天内不重复请求）──────────────────
_stock_cache: dict = {"data": None, "date": ""}

def get_stock_list():
    today = datetime.now().strftime("%Y%m%d")
    if _stock_cache["date"] != today or _stock_cache["data"] is None:
        # A股
        a_df = pro.stock_basic(
            exchange="", list_status="L",
            fields="ts_code,symbol,name,area,industry"
        )
        a_df["market"] = "CN"

        # 港股
        hk_df = pro.hk_basic(list_status="L")
        hk_df = hk_df[["ts_code", "name"]].copy()
        hk_df["symbol"] = hk_df["ts_code"].str.replace(".HK", "", regex=False)
        hk_df["area"] = "香港"
        hk_df["industry"] = ""
        hk_df["market"] = "HK"

        combined = pd.concat([a_df, hk_df], ignore_index=True)
        _stock_cache["data"] = combined
        _stock_cache["date"] = today
    return _stock_cache["data"]


def is_hk(ts_code: str) -> bool:
    return ts_code.endswith(".HK")


def to_ts_code(symbol: str) -> str:
    """600519 -> 600519.SH, 000001 -> 000001.SZ, 00700 -> 00700.HK"""
    symbol = symbol.strip().upper()
    if "." in symbol:
        return symbol
    # 港股：5位纯数字且以0开头（00700, 09988 等）
    # 但 A 股也有 00 开头的（000001.SZ）
    # 通过查表来确定
    stocks = get_stock_list()
    # 先精确匹配 symbol 列
    matches = stocks[stocks["symbol"] == symbol]
    if len(matches) == 1:
        return matches.iloc[0]["ts_code"]
    if len(matches) > 1:
        # 多个匹配时优先 A 股
        cn = matches[matches["market"] == "CN"]
        if not cn.empty:
            return cn.iloc[0]["ts_code"]
        return matches.iloc[0]["ts_code"]
    # fallback: A 股规则
    if symbol.startswith(("6", "5", "9")):
        return f"{symbol}.SH"
    return f"{symbol}.SZ"


def date_to_ts(date_str: str) -> int:
    """'20230101' -> Unix timestamp (秒), 用 UTC 中午 避免时区偏移导致日期错位"""
    from datetime import timezone
    dt = datetime.strptime(date_str, "%Y%m%d").replace(hour=12, tzinfo=timezone.utc)
    return int(dt.timestamp())


def datetime_to_ts(dt_str: str) -> int:
    """'2023-01-01 09:30:00' -> Unix timestamp (秒)"""
    dt = datetime.strptime(dt_str, "%Y-%m-%d %H:%M:%S")
    return int(dt.timestamp())


# ─── UDF 接口 ───────────────────────────────────────────────────

@app.get("/config")
def config():
    return {
        "supports_search": True,
        "supports_group_request": False,
        "supports_marks": False,
        "supports_timescale_marks": False,
        "supports_time": True,
        "supported_resolutions": SUPPORTED_RESOLUTIONS,
        "exchanges": [
            {"value": "", "name": "All Exchanges", "desc": ""},
            {"value": "SH", "name": "上交所", "desc": "上海证券交易所"},
            {"value": "SZ", "name": "深交所", "desc": "深圳证券交易所"},
            {"value": "HK", "name": "港交所", "desc": "香港交易所"},
        ],
        "symbols_types": [
            {"name": "All types", "value": ""},
            {"name": "Stock", "value": "stock"},
        ],
    }


@app.get("/time")
def server_time():
    return int(time.time())


@app.get("/symbols")
def symbols(symbol: str = Query(...)):
    ts_code = to_ts_code(symbol)
    stocks = get_stock_list()
    row = stocks[stocks["ts_code"] == ts_code]

    if row.empty:
        code_only = symbol.split(".")[0]
        row = stocks[stocks["symbol"] == code_only]

    if row.empty:
        return {"s": "error", "errmsg": f"未找到股票: {symbol}"}

    r = row.iloc[0]
    exchange = r["ts_code"].split(".")[1]
    hk = is_hk(r["ts_code"])

    return {
        "name": r["symbol"],
        "ticker": r["ts_code"],
        "description": r["name"],
        "type": "stock",
        "session": "0930-1200,1300-1600" if hk else "0930-1500",
        "timezone": "Asia/Hong_Kong" if hk else "Asia/Shanghai",
        "exchange": exchange,
        "listed_exchange": exchange,
        "minmov": 1,
        "pricescale": 1000 if hk else 100,
        "has_intraday": False,
        "has_no_volume": False,
        "supported_resolutions": SUPPORTED_RESOLUTIONS,
        "volume_precision": 2,
        "data_status": "endofday",
    }


@app.get("/search")
def search(query: str = Query(...), limit: int = Query(30), type: str = Query("")):
    stocks = get_stock_list()
    mask = (
        stocks["name"].str.contains(query, na=False)
        | stocks["symbol"].str.contains(query, na=False)
        | stocks["ts_code"].str.contains(query.upper(), na=False)
    )
    results = stocks[mask].head(limit)
    return [
        {
            "symbol": r["ts_code"],
            "full_name": f"{r['ts_code']} {r['name']}",
            "description": r["name"],
            "exchange": r["ts_code"].split(".")[1],
            "ticker": r["ts_code"],
            "type": "stock",
        }
        for _, r in results.iterrows()
    ]


@app.get("/set_adj")
def set_adj(adj: str = Query("qfq")):
    """设置复权模式: qfq=前复权, hfq=后复权, none=不复权"""
    if adj not in ("qfq", "hfq", "none"):
        adj = "qfq"
    resp = JSONResponse({"adj": adj})
    resp.set_cookie("adj", adj, max_age=86400 * 365)
    return resp


FREQ_MAP = {"D": "D", "W": "W", "M": "M"}

# ─── 港股日线缓存（避免触发 hk_daily 每日调用限制）─────────────
_hk_cache: dict = {}  # key: ts_code, value: DataFrame (全量日线)

def get_hk_daily_cached(ts_code: str, start: str, end: str):
    """港股日线带本地缓存：首次拉全量，后续从缓存筛选"""
    if ts_code not in _hk_cache:
        # 首次：拉最近 10 年数据
        logger.info(f"HK cache miss, fetching full history for {ts_code}")
        df = pro.hk_daily(ts_code=ts_code, start_date="20160101")
        if df is not None and not df.empty:
            _hk_cache[ts_code] = df.sort_values("trade_date").reset_index(drop=True)
        else:
            return None

    df = _hk_cache.get(ts_code)
    if df is None:
        return None
    return df[(df["trade_date"] >= start) & (df["trade_date"] <= end)].copy()

@app.get("/history")
def history(
    request: Request,
    symbol: str = Query(...),
    resolution: str = Query(...),
    from_: int = Query(..., alias="from"),
    to: int = Query(...),
):
    ts_code = to_ts_code(symbol)
    hk = is_hk(ts_code)
    from_dt = datetime.fromtimestamp(from_)
    to_dt = datetime.fromtimestamp(to)

    # 读取复权模式 cookie
    adj = request.cookies.get("adj", "qfq")
    if adj == "none":
        adj = None

    try:
        res = resolution.upper().replace("1D", "D").replace("1W", "W").replace("1M", "M")
        if res in ("D", "W", "M"):
            start = from_dt.strftime("%Y%m%d")
            end = to_dt.strftime("%Y%m%d")

            if hk:
                # 港股用缓存日线
                df = get_hk_daily_cached(ts_code, start, end)
            else:
                # A股用 pro_bar 支持复权
                freq = FREQ_MAP.get(res, "D")
                df = ts.pro_bar(
                    ts_code=ts_code, adj=adj, freq=freq,
                    start_date=start, end_date=end
                )

            if df is None or df.empty:
                return {"s": "no_data"}

            df = df.sort_values("trade_date")
            t = [date_to_ts(d) for d in df["trade_date"]]

        else:
            # 分钟线（仅A股）
            if hk:
                return {"s": "no_data"}
            freq = MINUTE_FREQ_MAP.get(resolution, "60min")
            start = from_dt.strftime("%Y-%m-%d %H:%M:%S")
            end = to_dt.strftime("%Y-%m-%d %H:%M:%S")
            df = pro.stk_mins(ts_code=ts_code, start_date=start, end_date=end, freq=freq)

            if df is None or df.empty:
                return {"s": "no_data"}

            df = df.sort_values("trade_time")
            t = [datetime_to_ts(d) for d in df["trade_time"]]

        return {
            "s": "ok",
            "t": t,
            "o": df["open"].round(2).tolist(),
            "h": df["high"].round(2).tolist(),
            "l": df["low"].round(2).tolist(),
            "c": df["close"].round(2).tolist(),
            "v": df["vol"].round(0).tolist(),
        }

    except Exception as e:
        return {"s": "error", "errmsg": str(e)}


if __name__ == "__main__":
    import uvicorn
    from fastapi.staticfiles import StaticFiles
    import os

    # 静态文件挂在最后（API 优先匹配）
    static_dir = os.path.dirname(os.path.abspath(__file__))
    app.mount("/", StaticFiles(directory=static_dir, html=True), name="static")

    print("启动 Tushare A股+港股行情: http://localhost:8000")
    uvicorn.run(app, host="0.0.0.0", port=8082)
