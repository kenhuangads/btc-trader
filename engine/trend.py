"""順勢單：日線突破＋吊燈停損的趨勢跟隨，與回檔掛單的波段單互補、各自獨立。

為什麼需要：波段單在單邊行情會被急行情閘門擋成觀望（這是對的——回檔常是反轉），
於是最賺錢的大行情反而沒有部位。順勢單只做那一段。

規則（刻意只有兩個參數，避免過擬合；驗證見 tools/trend_research.py）：
- 日收盤突破前 N 日收盤最高／最低 → 市價進場（收盤價計），反向突破則反手
- 停損 = 進場後收盤極值 ∓ k×ATR，每日收盤更新、只朝有利方向移動；無止盈、無持有期限
- 成本：進出皆 taker 手續費＋滑價，資金費率逐日入帳

實盤與回測共用 step()；狀態存 state/trend_state.json，不進 trades.json——
否則會污染波段單的成交率統計、冷卻、回撤保護與自動調參。
"""
import numpy as np

from .review import FEE_TAKER, SLIP
from .util import DAY_MS, H1_MS, price_rnd, ts_to_date

COST = FEE_TAKER + SLIP


def new_state() -> dict:
    return {"last_day": None, "pos": None, "trades": []}


def _pnl_r(pos: dict, px: float) -> float:
    e = pos["entry"]
    return (pos["dir"] * (px - e) - COST * (e + px) - pos["fund"] * e) / pos["dist"]


def _close(st: dict, px: float, ts: int, why: str) -> dict:
    pos = st["pos"]
    tr = {"date": ts_to_date(pos["entry_ts"]), "direction": "LONG" if pos["dir"] == 1 else "SHORT",
          "mode": pos["mode"], "entry": price_rnd(pos["entry"]), "exit": price_rnd(px),
          "entry_ts": pos["entry_ts"], "exit_ts": int(ts), "exit_date": ts_to_date(int(ts)),
          "reason": why, "r": round(_pnl_r(pos, px), 3)}
    st["trades"].append(tr)
    st["pos"] = None
    return tr


def _stop_hit(pos: dict, o: float, h: float, l: float) -> float | None:
    """觸及停損回傳成交價（跳空時以較差的開盤價計），否則 None。"""
    if pos["dir"] == 1:
        return min(pos["stop"], o) if l <= pos["stop"] else None
    return max(pos["stop"], o) if h >= pos["stop"] else None


def step(st: dict, bar: dict, hh: float, ll: float, k: float, mode: str) -> list[dict]:
    """處理一根已收盤日 K；hh/ll 為前 N 日（不含當日）收盤最高／最低。回傳本日事件。"""
    ev, pos, c, day_end = [], st["pos"], bar["close"], int(bar["ts"]) + DAY_MS
    if pos:
        px = _stop_hit(pos, bar["open"], bar["high"], bar["low"])
        if px is not None:
            ev.append({"kind": "exit", "trade": _close(st, px, day_end, "stop")})
        else:
            f = bar["funding"]
            if f == f:  # 非 NaN；日線費率為 8h 末筆 → ×3 近似一日
                pos["fund"] += pos["dir"] * f * 3
            pos["best"] = max(pos["best"], c) if pos["dir"] == 1 else min(pos["best"], c)
            cand = pos["best"] - pos["dir"] * k * bar["atr"]
            pos["stop"] = max(pos["stop"], cand) if pos["dir"] == 1 else min(pos["stop"], cand)
    sg = 1 if c > hh else (-1 if c < ll else 0)
    if sg and (st["pos"] is None or st["pos"]["dir"] != sg):
        if st["pos"]:
            ev.append({"kind": "exit", "trade": _close(st, c, day_end, "reverse")})
        dist = k * bar["atr"]
        st["pos"] = {"dir": sg, "entry": c, "entry_ts": day_end, "dist": dist, "stop": c - sg * dist,
                     "init_stop": c - sg * dist, "best": c, "fund": 0.0, "mode": mode}
        ev.append({"kind": "entry", "pos": dict(st["pos"])})
    st["last_day"] = int(bar["ts"])
    return ev


def advance(st: dict, D, params: dict, mode: str, start_ts: int | None = None) -> list[dict]:
    """把 last_day 之後的已收盤日 K 逐根餵入；已處理過的日子不重算（換資料來源不會改寫紀錄）。"""
    n, k = params["trend_lookback"], params["trend_atr_mult"]
    c = D["close"]
    hh, ll = c.rolling(n).max().shift(1).to_numpy(), c.rolling(n).min().shift(1).to_numpy()
    cols = {x: D[x].to_numpy() for x in ("ts", "open", "high", "low", "close", "atr", "funding")}
    ev = []
    for i in range(n + 1, len(D)):
        ts = int(cols["ts"][i])
        if (st["last_day"] is not None and ts <= st["last_day"]) or (start_ts and ts < start_ts):
            continue
        ev += step(st, {x: v[i] for x, v in cols.items()}, hh[i], ll[i], k, mode)
    return ev


def check_intraday(st: dict, h1) -> list[dict]:
    """今日尚未收盤：用已收盤的 1h K 檢查停損是否已被打到。"""
    if not st["pos"] or st["last_day"] is None or h1 is None:
        return []
    for r in h1[h1["ts"] >= st["last_day"] + DAY_MS].itertuples(index=False):
        px = _stop_hit(st["pos"], float(r.open), float(r.high), float(r.low))
        if px is not None:
            return [{"kind": "exit", "trade": _close(st, px, int(r.ts) + H1_MS, "stop")}]
    return []


def stats(trades: list[dict]) -> dict:
    r = [t["r"] for t in trades]
    if not r:
        return {"n": 0, "win_rate": None, "avg_r": None, "total_r": 0.0, "max_dd_r": 0.0}
    cum = np.concatenate([[0.0], np.cumsum(r)])
    return {"n": len(r), "win_rate": round(sum(x > 0 for x in r) / len(r), 3),
            "avg_r": round(float(np.mean(r)), 3), "total_r": round(float(sum(r)), 2),
            "max_dd_r": round(float((cum - np.maximum.accumulate(cum)).min()), 2)}


def view(st: dict, D, params: dict, live_px: float) -> dict:
    """儀表板用摘要：目前部位、今日動作、下一個突破觸發價、能否中途上車。"""
    n = params["trend_lookback"]
    last = D["close"].iloc[-n:]
    now_ts = int(D["ts"].iloc[-1]) + DAY_MS
    out = {"lookback": n, "atr_mult": params["trend_atr_mult"], "risk_pct": params["trend_risk_pct"],
           "long_above": price_rnd(float(last.max())), "short_below": price_rnd(float(last.min())),
           "pos": None, "action": "flat",
           "stats_live": stats([t for t in st["trades"] if t["mode"] == "live"]),
           "trades": st["trades"][-12:][::-1]}
    pos = st["pos"]
    if pos:
        days = (now_ts - pos["entry_ts"]) // DAY_MS
        room = abs(live_px - pos["stop"]) / live_px
        # 中途上車：進場 15 天內兩段歷史皆為正；30 天後歸零、60 天後 −0.7R
        fresh = days <= params["trend_join_days"]
        out["pos"] = {"direction": "LONG" if pos["dir"] == 1 else "SHORT", "mode": pos["mode"],
                      "entry": price_rnd(pos["entry"]), "entry_date": ts_to_date(pos["entry_ts"]),
                      "days": int(days), "stop": price_rnd(pos["stop"]), "stop_pct": round(room * 100, 1),
                      "r_open": round(_pnl_r(pos, live_px), 2),
                      "r_locked": round(_pnl_r(pos, pos["stop"]), 2), "can_join": bool(fresh),
                      "notional_pct": round(params["trend_risk_pct"] / max(room, 1e-6), 1)}
        out["action"] = "new" if days == 0 else ("join" if fresh else "hold")
    elif st["trades"] and st["trades"][-1]["exit_ts"] >= now_ts:
        out["action"] = "exited"
    return out


def notify_events(st: dict, params: dict, now: int) -> list[dict]:
    """近 24h 的實盤進出場推播；由狀態推導，發送失敗下一輪會重試（去重靠 notify_log）。"""
    out, pos = [], st["pos"]
    if pos and pos["mode"] == "live" and now - pos["entry_ts"] < DAY_MS:
        up = pos["dir"] == 1
        out.append({"key": f"trend:new:{pos['entry_ts']}", "priority": "high",
                    "title": f"{'🟢' if up else '🔴'} 順勢單新進場：{'做多' if up else '做空'}",
                    "body": f"突破 {params['trend_lookback']} 日收盤{'高' if up else '低'}點｜參考價 {pos['entry']:,.0f}"
                            f"｜停損 {pos['stop']:,.0f}。倉位大小見儀表板。"})
    for t in st["trades"][-3:]:
        if t["mode"] == "live" and now - t["exit_ts"] < DAY_MS:
            out.append({"key": f"trend:exit:{t['entry_ts']}", "priority": "high",
                        "title": f"順勢單出場：{t['r']:+.2f}R",
                        "body": f"{'停損' if t['reason'] == 'stop' else '反向突破'} @ {t['exit']:,.0f}"
                                f"（{t['date']} 進場 {t['entry']:,.0f}）"})
    return out
