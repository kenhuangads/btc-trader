"""排程守門：決定這一輪要不要真的跑引擎。

為什麼需要：GitHub 的 schedule 觸發在高負載時會延遲甚至直接丟棄。實測 2026-07～12 的 daily-update，
原本每天 6 個排程點，到 11 月只剩 2～3 次會觸發，12 月初一天只剩 1 次，每日第一輪（訊號定案）
落後 00:07 UTC 的中位數 4 小時、最壞 15 小時以上。工作流程本身 617 次只失敗 1 次，問題全在觸發。

所以排程改成每 30 分鐘嘗試一次，由這支腳本控制實際節奏：
  · 今日訊號還沒定案（state/signal_lock.json 的 signal_date 不是今天的 UTC 日期）→ 立刻跑
  · 上一輪資料抓取失敗（latest.json stale）或讀不到檔案 → 跑
  · 距上次更新 ≥ MIN_GAP_H 小時 → 跑（盤中追蹤維持約每 4 小時一輪）
  · 其餘 → 略過：工作流程在 checkout 之後就結束，不跑引擎、不產生 commit
手動執行勾選 force／bootstrap／refresh_signal 時一律跑。外部排程器呼叫 workflow_dispatch 不帶參數，
同樣受這裡管控，所以多個觸發來源重疊也不會重複跑。

在 repo 根目錄執行；結果寫到 $GITHUB_OUTPUT 的 run=true|false（本機測試時可不設，只印出判斷）。
"""
import json
import os
import sys
import time
from datetime import datetime, timezone

MIN_GAP_H = float(os.environ.get("MIN_GAP_H", "3.5"))


def decide(now: float, force: bool, lock: dict | None, latest: dict | None) -> tuple[bool, str]:
    if force:
        return True, "手動強制執行（force／bootstrap／refresh_signal）"
    today = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")
    lock_date = (lock or {}).get("signal_date")
    if lock_date != today:
        return True, f"今日 {today} 訊號尚未定案（訊號鎖停在 {lock_date}）"
    if not latest or "generated_at" not in latest:
        return True, "讀不到 docs/data/latest.json"
    if latest.get("stale"):
        return True, "上一輪資料抓取失敗，重試"
    age_h = (now - latest["generated_at"] / 1000) / 3600
    if age_h >= MIN_GAP_H:
        return True, f"距上次更新 {age_h:.1f} 小時（≥ {MIN_GAP_H} 小時）"
    return False, f"距上次更新 {age_h:.1f} 小時（< {MIN_GAP_H} 小時），略過這一輪"


def _load(path: str) -> dict | None:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def main() -> int:
    force = os.environ.get("FORCE", "").strip().lower() == "true"
    run, why = decide(time.time(), force, _load("state/signal_lock.json"), _load("docs/data/latest.json"))
    print(f"run={'true' if run else 'false'}：{why}（觸發來源 {os.environ.get('EVENT', 'local')}）")
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write(f"run={'true' if run else 'false'}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
