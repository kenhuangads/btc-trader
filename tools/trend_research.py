"""順勢單驗證（可重跑）：抓 Binance 長歷史 1h K → 8 種日界平移的準獨立樣本 → 用 engine/trend.py 同一段程式碼回放。

切分：2017-08～2022-12（BTC 現貨）選規格；2023-01 起（BTC 合約，含資金費率）與 8 個其他幣種只用來驗證。
單次抓取＋單一日界的結果抖動很大（見 11/5 可重現性校驗），所以一律看 8 份平均與範圍。

用法：python -m tools.trend_research            # 抓資料（約 2 分鐘）、印表、寫 docs/data/trend_backtest.json
      python -m tools.trend_research --cache X  # 重用 X（pickle），不存在則抓取後寫入
"""
import argparse
import pickle
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from engine import indicators as ind                                  # noqa: E402
from engine import trend as TR                                        # noqa: E402
from engine.optimizer import DEFAULT_STATE                            # noqa: E402
from engine.util import DATA, DAY_MS, H1_MS, http_get, jdump, now_ms  # noqa: E402

FAPI, SPOT = "https://fapi.binance.com/fapi/v1", "https://api.binance.com/api/v3"
COINS = ["ETHUSDT", "BNBUSDT", "XRPUSDT", "LTCUSDT", "ADAUSDT", "LINKUSDT", "SOLUSDT", "DOGEUSDT"]
OFFS = [0, 3, 6, 9, 12, 15, 18, 21]
SPLIT = int(pd.Timestamp("2023-01-01").timestamp() * 1000)
P = DEFAULT_STATE["params"]


def _klines(base, sym, start, lim):
    out, cur = [], start
    while True:
        rows = http_get(f"{base}/klines", {"symbol": sym, "interval": "1h", "limit": lim, "startTime": cur})
        out += rows
        if len(rows) < lim:
            break
        cur = rows[-1][0] + H1_MS
        time.sleep(0.15)
    df = pd.DataFrame([[r[0], *map(float, r[1:5])] for r in out], columns=["ts", "open", "high", "low", "close"])
    return df[df["ts"] + H1_MS <= now_ms()].drop_duplicates("ts").reset_index(drop=True)


def _funding(sym, start):
    out, cur = [], start
    while True:
        rows = http_get(f"{FAPI}/fundingRate", {"symbol": sym, "limit": 1000, "startTime": cur})
        out += rows
        if len(rows) < 1000:
            break
        cur = rows[-1]["fundingTime"] + 1
        time.sleep(0.3)
    return pd.DataFrame([[r["fundingTime"], float(r["fundingRate"])] for r in out], columns=["ts", "rate"])


def fetch() -> dict:
    t0 = 1_567_900_800_000  # 2019-09-08 合約上市
    res = {"BTC_SPOT": {"h1": _klines(SPOT, "BTCUSDT", 1_502_928_000_000, 1000)}}
    with ThreadPoolExecutor(3) as ex:
        for s, r in zip(["BTCUSDT"] + COINS, ex.map(
                lambda s: {"h1": _klines(FAPI, s, t0, 1500), "funding": _funding(s, t0)}, ["BTCUSDT"] + COINS)):
            res[s] = r
    return res


def daily(raw: dict, off: int) -> pd.DataFrame:
    """1h → 日 K，日界平移 off 小時；funding 欄存「當日費率總和 ÷3」以對齊引擎的 ×3 口徑。"""
    h = raw["h1"]
    k = (h["ts"] - off * H1_MS) // DAY_MS * DAY_MS
    g = h.groupby(k)
    d = g.agg(open=("open", "first"), high=("high", "max"), low=("low", "min"), close=("close", "last"))
    d = d[g.size() >= 18].iloc[:-1]
    d.index.name = "ts"
    d = d.reset_index()
    d["funding"] = 0.0
    if "funding" in raw:
        f = raw["funding"]
        d["funding"] = d["ts"].map(f.groupby((f["ts"] - off * H1_MS) // DAY_MS * DAY_MS)["rate"].sum() / 3).fillna(0.0)
    d["atr"] = ind.atr(d)
    return d


def replay(d, params, start=None, end=None) -> pd.DataFrame:
    if end:
        d = d[d["ts"] < end].reset_index(drop=True)
    st = TR.new_state()
    TR.advance(st, d, params, "backtest", start_ts=start)
    if st["pos"]:  # 期末未平倉以最後收盤計價
        TR._close(st, float(d["close"].iloc[-1]), int(d["ts"].iloc[-1]) + DAY_MS, "open")
    return pd.DataFrame(st["trades"])


def summary(ds: list, params: dict, start=None, end=None) -> dict:
    runs = [replay(d, params, start, end) for d in ds]
    a, b = start or int(ds[0]["ts"].iloc[0]), end or int(ds[0]["ts"].iloc[-1])
    yrs = (b - a) / DAY_MS / 365.25
    tot, al = [r["r"].sum() / yrs for r in runs], pd.concat(runs)
    return {"r_per_year": round(float(np.mean(tot)), 2), "lo": round(min(tot), 2), "hi": round(max(tot), 2),
            "avg_r": round(float(al["r"].mean()), 3), "win_rate": round(float((al["r"] > 0).mean()), 3),
            "trades_per_year": round(len(al) / len(runs) / yrs, 1), "_all": al, "_n": len(runs)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cache")
    a = ap.parse_args()
    if a.cache and Path(a.cache).exists():
        raw = pickle.loads(Path(a.cache).read_bytes())
    else:
        raw = fetch()
        if a.cache:
            Path(a.cache).write_bytes(pickle.dumps(raw))
    spot, perp = [daily(raw["BTC_SPOT"], o) for o in OFFS], [daily(raw["BTCUSDT"], o) for o in OFFS]
    print("每年 R（8 份日界平移平均）：訓練 2017–2022 ／ 樣本外 2023 起")
    for n in (10, 20, 30, 40, 55, 80, 100):
        cells = []
        for k in (2, 3, 4):
            q = {**P, "trend_lookback": n, "trend_atr_mult": k}
            cells.append(f"{summary(spot, q, end=SPLIT)['r_per_year']:+5.1f} / {summary(perp, q, start=SPLIT)['r_per_year']:+5.1f}")
        print(f"  N={n:<4}" + "   ".join(f"k={k}: {x}" for k, x in zip((2, 3, 4), cells)))
    tr, te, full = summary(spot, P, end=SPLIT), summary(perp, P, start=SPLIT), summary(perp, P)
    by = full["_all"].groupby(full["_all"]["date"].str[:4])["r"].sum() / full["_n"]
    out = {"generated_at": now_ms(), "data_to": pd.to_datetime(perp[0]["ts"].iloc[-1], unit="ms").strftime("%Y-%m-%d"),
           "params": {k: v for k, v in P.items() if k.startswith("trend_")},
           "train": {k: v for k, v in tr.items() if k[0] != "_"}, "test": {k: v for k, v in te.items() if k[0] != "_"},
           "by_year": {y: round(float(v), 1) for y, v in by.items()}, "coins": {}}
    print("選定規格 訓練", out["train"], "\n         樣本外", out["test"], "\n         逐年", out["by_year"])
    for s in COINS:
        x = summary([daily(raw[s], o) for o in OFFS[::2]], P, start=SPLIT)
        out["coins"][s] = x["r_per_year"]
    print("其他幣 2023 起 R/年", out["coins"])
    jdump(out, DATA / "trend_backtest.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
