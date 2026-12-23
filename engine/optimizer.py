"""迭代優化器：用復盤結果自動調參（全部有界、留痕），並重估掛單觸價機率曲線。

- 因子權重：以「因子方向 vs 未來 3 日報酬方向」的命中率緩慢調整（0.3~1.6）
- 掛單深度：成交率 <55% 拉近、>85% 且期望值不佳加深（0.7~1.4）
- 停損緩衝：被插針掃損比例 >30% 加寬（0.4~1.1 ATR）
- 分數門檻：依觀望率與勝率微調（18~32）
每次變更都寫入優化日誌（何時、改了什麼、為什麼）。

DEFAULT_STATE 的 params 代表「現行上線設計」：經 A/B 驗證並在優化日誌留痕後上線的參數改動
（如 8/13 停損緩衝 0.5、8/20 同結構閘門 0.35 ATR 與方向化冷卻）要同步回這裡，首次部署
（--reset-all）與 tools.ab_ablation --base default 才會從同一套規格起跑；weights 維持初始值，
由優化器依復盤結果自調，不回寫。
"""
import datetime as dt

import numpy as np

from .util import DAY_MS, ts_to_date

DEFAULT_STATE = {
    "version": 1,
    "tuned_at": None,
    "closed_at_last_tune": 0,
    "params": {
        "entry_offsets_atr": [0.32, 0.70, 1.10],   # 後備檔位（觸價機率表不可用時）
        "entry_prob_targets": [0.60, 0.42, 0.25],  # 機率導向掛單：各檔目標 48h 觸價率，由近期觸價曲線反推 ATR 檔位
        "touch_lookback": 180,                     # 觸價機率曲線回看天數（180 = 跟隨近期波動結構自動再校準）
        "entry_depth_mult": 1.0,
        "rung_weights": [0.40, 0.35, 0.25],
        "stop_buffer_atr": 0.5,     # 結構外停損緩衝（ATR）：8/13 A/B 上線 0.6→0.5（單獨測即全面小勝，與機率導向掛單組合為全域最優）
        "stop_max_atr": 2.2,
        "stop_min_atr": 1.0,
        "trail_atr_mult": 2.5,
        "tp1_r": 0.7,               # TP1 距離（R 倍數）：對齊 7 日 MFE 分布 65-70 百分位；TP2 = TP1 + 1R
        "trail_after": "tp1",       # 吊燈移動停損啟動點：tp1（預設）或 tp2
        "ratchet_mfe_r": 0.6,       # 浮盈曾達此 R 數 → 觸發鎖利棘輪（TP1 前，防浮盈變全虧）
        "ratchet_lock_r": 0.25,     # 棘輪觸發後，停損上移到 -此 R 數
        "profit_ratchet_r": 0.6,    # 利潤棘輪（TP1 後）：停損跟著 MFE 爬，最多讓出此 R 數的回吐
        "short_threshold_add": 0,   # 做空門檻加嚴（9/17 消融：+4/+8 皆劣化，維持 0）
        "short_ct_gate": 55,        # 做空逆勢閘門 trend_daily 門檻（9/17 消融：40/30 無差異）
        "short_risk_mult": 1.0,     # 做空風險倍率（9/17 消融：回測空單 +3.19R，降風險反而少賺）
        "er_gate": 0.50,            # 單邊急行情閘門：近 er_window 日效率比 > 此值不出手（10/5 研究：>0.47 時命中率 44%）
        "er_window": 7,             # 效率比視窗（5/10 日消融皆劣於 7）
        "struct_4h_mode": "all",    # 4H 結構突破因子模式：all / chop（僅盤整啟用）；權重 struct_4h=0 時不參與
        "struct_gate": False,       # 4H 反向結構突破 → 觀望（實驗閘門）
        "trend_enabled": True,      # 順勢單（日線突破，獨立於波段單；見 engine/trend.py）
        "trend_lookback": 30,       # 突破回看天數（10~100 日訓練／樣本外全為正，取高原中央）
        "trend_atr_mult": 3.0,      # 吊燈停損寬度（ATR 倍數）
        "trend_risk_pct": 1.0,      # 順勢單單筆風險 %
        "trend_join_days": 15,      # 進場後幾天內仍可中途上車（之後期望值歸零、60 天後轉負）
        "stagnation_days": 5,       # 進場滿 N 天無進展 → 停滯出場
        "stagnation_mfe_r": 0.35,   # 「無進展」定義：MFE 從未達此 R 數
        "risk_pct_base": 1.0,
        "score_threshold": 20,
        "confidence_floor": 55,
        "scout_enabled": True,      # 試探單：分數達次級門檻即以「半風險」出手（低成本試錯）
        "scout_threshold": 13,      # 試探單分數門檻（優化器依試探單期望值自動調整 11~19）
        "scout_conf_floor": 48,     # 試探單信心門檻
        "scout_risk_mult": 0.5,     # 試探單風險 = 基準風險 × 此倍率
        "entry_validity_hours": 48,
        "max_hold_days": 7,
        "max_leverage": 5,
        "rr_floor": None,              # 獲利空間下限（R）：到最近強反向級別不足此值 → 不出手（None=停用）
        "dup_stop_atr": 0.35,          # 同結構重複風險：與在途同向單結構停損相距 < 此 ATR 倍數 → 不重複下注（None=停用；8/20 上線 0.35）
        "dup_risk_floor": 0.5,         # 在途單剩餘風險低於此 R 數視為已卸險，不再佔用同結構額度
        "cooling_directional": True,   # 方向化冷卻：連續停損只擋同方向訊號，反向放行（8/20 上線；回測零成本、實盤解開誤鎖）
        "tp_wall": True,               # TP1 擋牆前緣：路徑上第一道仍有效的強級別 → TP1 提前到級別前緣
        "tp_wall_min_r": 0.45,         # 牆前緣不足此 R 數視為太近（噪音可穿），改看下一道牆
        "tp_wall_breach_atr": 0.3,     # 近 2 日被穿越超過此 ATR 倍數的級別視為已失效，不再當牆
        "tp2_struct": True,            # TP2 對齊最近主級別（強度 ≥3）前緣（介於 TP1+0.3R 與預設 TP2 之間才採用）
        "cluster_span_atr": 0.45,      # 止盈擋牆用的細群最大跨度（ATR 倍數）；因子/掛單仍用無上限粗群（消融證實較優）
    },
    "weights": {"trend_daily": 1.0, "trend_4h": 0.8, "momentum": 0.7, "funding": 0.9,
                "oi_price": 0.9, "taker_flow": 0.6, "rvol": 0.5, "wick_magnet": 0.5,
                "levels": 0.6, "squeeze_setup": 0.7, "struct_4h": 0.0},
    "history": [],
}


def ensure_defaults(state: dict) -> None:
    """舊版 state 檔補上新增參數/權重（引擎升級後向前相容）。"""
    for k, v in DEFAULT_STATE["params"].items():
        state.setdefault("params", {}).setdefault(k, v)
    for k, v in DEFAULT_STATE["weights"].items():
        state.setdefault("weights", {}).setdefault(k, v)


def touch_prob_table(D, horizon_days: int = 2, lookback: int = 700) -> dict:
    """歷史觸價機率：收盤價 ±k×ATR 的限價單，在接下來 horizon 天內成交的頻率。"""
    lo = max(30, len(D) - lookback)
    offs = [round(x, 1) for x in np.arange(0.1, 2.6, 0.1)]
    long_hit = {o: [0, 0] for o in offs}
    short_hit = {o: [0, 0] for o in offs}
    closes = D["close"].to_numpy()
    atrs = D["atr"].to_numpy()
    lows, highs = D["low"].to_numpy(), D["high"].to_numpy()
    for t in range(lo, len(D) - horizon_days):
        c, a = closes[t], atrs[t]
        if not a or np.isnan(a):
            continue
        w_lo = lows[t + 1:t + 1 + horizon_days].min()
        w_hi = highs[t + 1:t + 1 + horizon_days].max()
        for o in offs:
            long_hit[o][1] += 1
            short_hit[o][1] += 1
            if w_lo <= c - o * a:
                long_hit[o][0] += 1
            if w_hi >= c + o * a:
                short_hit[o][0] += 1
    fmt = lambda d: {f"{o:.1f}": round(v[0] / v[1], 3) for o, v in d.items() if v[1] > 50}
    return {"long": fmt(long_hit), "short": fmt(short_hit),
            "horizon_days": horizon_days, "lookback": lookback}


def invert_touch_targets(touch: dict, targets: list[float]) -> list[float] | None:
    """機率導向掛單：把「目標觸價率」反推成 ATR 檔位（多空曲線平均、線性內插）。

    波動結構改變時，觸價曲線隨之位移，檔位自動再校準——比固定 ATR 倍數
    更貼近「每一檔都應該有明確的成交機率預算」的設計意圖。
    """
    tl, ts = touch.get("long") or {}, touch.get("short") or {}
    xs = sorted(set(float(k) for k in tl) & set(float(k) for k in ts))
    if len(xs) < 4:
        return None
    ps = [(tl[f"{x:.1f}"] + ts[f"{x:.1f}"]) / 2 for x in xs]
    offs = []
    for tg in targets:
        off = xs[-1]
        for (x1, p1), (x2, p2) in zip(zip(xs, ps), zip(xs[1:], ps[1:])):
            if p2 <= tg <= p1:
                off = x1 + (x2 - x1) * (p1 - tg) / (p1 - p2) if p1 != p2 else x1
                break
        else:
            if tg >= ps[0]:
                off = xs[0]
        offs.append(float(np.clip(off, 0.15, 1.6)))
    for i in range(1, len(offs)):  # 保證由淺到深且至少隔 0.12 ATR
        offs[i] = max(offs[i], offs[i - 1] + 0.12)
    return [round(o, 2) for o in offs]


def factor_edges(factor_history: list[dict], D) -> dict:
    """每個因子的方向命中率（vs 未來 3 日報酬）。"""
    idx_by_ts = {int(ts): i for i, ts in enumerate(D["ts"])}
    closes = D["close"].to_numpy()
    edges = {}
    recent = factor_history[-150:]
    for name in DEFAULT_STATE["weights"]:
        hits, n = 0, 0
        for fh in recent:
            s = fh["scores"].get(name)
            i = idx_by_ts.get(fh["ts"])
            if s is None or abs(s) < 10 or i is None or i + 3 >= len(closes):
                continue
            fwd = closes[i + 3] / closes[i] - 1
            if abs(fwd) < 0.002:
                continue
            n += 1
            if (s > 0) == (fwd > 0):
                hits += 1
        # 貝氏收縮：小樣本的命中率往 50% 拉（先驗 n0=20），避免權重追逐雜訊
        n0 = 20
        edges[name] = {"edge": round((hits + 0.5 * n0) / (n + n0), 3) if n >= 25 else None,
                       "raw_edge": round(hits / n, 3) if n else None, "n": n}
    return edges


def maybe_tune(state: dict, trades: list[dict], factor_history: list[dict], D,
               now_ms: int, force: bool = False) -> list[dict]:
    """視條件執行調參；就地修改 state，回傳本次日誌。"""
    closed = [t for t in trades if t["status"] in ("closed", "cancelled")]
    n_new = len(closed) - state.get("closed_at_last_tune", 0)
    is_sunday = dt.datetime.fromtimestamp(now_ms / 1000, dt.timezone.utc).weekday() == 6
    if not force and not (n_new >= 6 or (is_sunday and n_new >= 3)):
        return []
    logs = []
    today = ts_to_date(now_ms)

    def log_change(param, old, new, why):
        if isinstance(old, float):
            old, new = round(old, 3), round(new, 3)
        if old == new:
            return
        entry = {"date": today, "param": param, "old": old, "new": new, "reason": why}
        logs.append(entry)
        state["history"].append(entry)

    # 1) 因子權重
    edges = factor_edges(factor_history, D)
    for name, info in edges.items():
        if info["edge"] is None:
            continue
        w_old = state["weights"][name]
        w_new = float(np.clip(w_old * (0.7 + 0.6 * info["edge"]), 0.3, 1.6))
        w_new = round(w_new, 3)
        if abs(w_new - w_old) >= 0.02:
            log_change(f"權重 {name}", w_old, w_new,
                       f"近 150 日方向命中率 {info['edge']:.0%}（n={info['n']}）")
            state["weights"][name] = w_new

    # 2) 掛單深度（用最近 20 筆訊號的成交率）
    recent = [t for t in closed if t["status"] in ("closed", "cancelled")][-20:]
    if len(recent) >= 10:
        fill_rate = sum(1 for t in recent if t["fills"]) / len(recent)
        rs = [t["r"] for t in recent if t["r"] is not None]
        exp_r = float(np.mean(rs)) if rs else 0
        m_old = state["params"]["entry_depth_mult"]
        if fill_rate < 0.55:
            m_new = float(np.clip(m_old * 0.90, 0.7, 1.4))
            log_change("掛單深度倍率", m_old, m_new, f"近 20 筆成交率僅 {fill_rate:.0%} → 掛近一點")
            state["params"]["entry_depth_mult"] = round(m_new, 3)
        elif fill_rate > 0.85 and exp_r < 0.15:
            m_new = float(np.clip(m_old * 1.08, 0.7, 1.4))
            log_change("掛單深度倍率", m_old, m_new,
                       f"成交率 {fill_rate:.0%} 但期望值 {exp_r:.2f}R 偏低 → 掛深換更好成本")
            state["params"]["entry_depth_mult"] = round(m_new, 3)

    # 3) 停損緩衝（插針掃損比例）
    losses = [t for t in closed if t["status"] == "closed" and (t["r"] or 0) < 0]
    if len(losses) >= 5:
        hunted = sum(1 for t in losses if any("插針掃損" in l for l in t["lessons"]))
        frac = hunted / len(losses)
        b_old = state["params"]["stop_buffer_atr"]
        if frac > 0.3:
            b_new = float(np.clip(b_old + 0.1, 0.4, 1.1))
            log_change("停損緩衝(ATR)", b_old, b_new, f"{frac:.0%} 的虧損疑似被插針掃損 → 加寬停損")
            state["params"]["stop_buffer_atr"] = round(b_new, 2)

    # 4) 分數門檻（交易頻率 × 勝率平衡；排除 ±0.1R 平手單，避免零和出場稀釋訊號）
    closed_only = [t for t in closed
                   if t["status"] == "closed" and t["r"] is not None and abs(t["r"]) > 0.1][-30:]
    if len(closed_only) >= 15:
        wr = sum(1 for t in closed_only if t["r"] > 0) / len(closed_only)
        th_old = state["params"]["score_threshold"]
        if wr < 0.42:
            th_new = int(np.clip(th_old + 2, 18, 32))
            log_change("分數門檻", th_old, th_new, f"近 30 筆勝率 {wr:.0%} 偏低 → 提高出手標準")
            state["params"]["score_threshold"] = th_new
        elif wr > 0.60 and th_old > 20:
            th_new = int(np.clip(th_old - 1, 18, 32))
            log_change("分數門檻", th_old, th_new, f"勝率 {wr:.0%} 良好 → 略放寬出手頻率")
            state["params"]["score_threshold"] = th_new

    # 5) 試探單治理：期望值持續為負 → 提高試探門檻（收緊）；表現好 → 略放寬
    scouts = [t for t in closed if t.get("tier") == "scout"
              and t["status"] == "closed" and t["r"] is not None][-25:]
    if state["params"].get("scout_enabled") and len(scouts) >= 12:
        exp_s = float(np.mean([t["r"] for t in scouts]))
        th_old = state["params"]["scout_threshold"]
        if exp_s < -0.06:
            th_new = int(np.clip(th_old + 2, 11, 19))
            log_change("試探單門檻", th_old, th_new,
                       f"近 {len(scouts)} 筆試探單期望值 {exp_s:.2f}R 為負 → 收緊試探出手")
            state["params"]["scout_threshold"] = th_new
        elif exp_s > 0.10 and th_old > 11:
            th_new = th_old - 1
            log_change("試探單門檻", th_old, th_new,
                       f"近 {len(scouts)} 筆試探單期望值 {exp_s:+.2f}R 良好 → 略放寬")
            state["params"]["scout_threshold"] = th_new

    state["tuned_at"] = today
    state["closed_at_last_tune"] = len(closed)
    state["version"] = state.get("version", 1) + (1 if logs else 0)
    state["history"] = state["history"][-300:]
    return logs
