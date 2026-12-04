"""把日報的 `**市場情緒判斷**` 文字解析成可回測的方向判斷。

一行情緒常常同時帶好幾個時間框架（「短線偏空、長線偏多」），也常常帶強度
（「中性偏多」≠「偏多」）。這個模組負責把那行字拆成 0~N 個 Call，每個 Call 是
「某個時間框架上的一個方向」，回測才有辦法各自用對應的窗口驗收。

用法：
    from sentiment import parse_judgement
    j = parse_judgement("短線偏空、長線偏多——月線支撐仍硬")
    j.calls["短線"].direction   # → "偏空"
    j.calls["長線"].direction   # → "偏多"

自我檢查：
    uv run scripts/sentiment.py            # 跑內建測試
    uv run scripts/sentiment.py --scan     # 掃 reports/ 看實際分布
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

# 時間框架桶。「整體」＝原文沒標時間框架，只寫了一個總評
HORIZONS = ("整體", "短線", "中線", "長線")

# 不是判斷，是缺資料
NON_JUDGEMENT_RE = re.compile(r"今日無更新|無法判斷|無法確認|無法取得|不適用|無字幕|無分析")

# 總評與理由的分界。破折號、句號、逗號、分號之後多半在講理由，
# 「、」與「／」不切——「短期偏空、長期偏多」「偏空（短線）／偏多（長線）」是同一個總評
VERDICT_SPLIT_RE = re.compile(r"[—–]{1,2}|--|[。，,；;]")

# 方向詞 → (方向, 強度)。長詞必須排在短詞前面，否則「中性偏多」會先被「中性」吃掉
TOKENS: list[tuple[str, Optional[str], str]] = [
    ("強烈偏多", "偏多", "strong"),
    ("強烈偏空", "偏空", "strong"),
    ("中性略偏多", "偏多", "weak"),
    ("中性略偏空", "偏空", "weak"),
    ("中性偏樂觀", "偏多", "weak"),
    ("中性偏多", "偏多", "weak"),
    ("中性偏空", "偏空", "weak"),
    ("中性偏弱", "偏空", "weak"),
    # 「謹慎／保守／觀望」沒有講價格方向，當中性看，不進命中率
    ("中性偏謹慎", None, "neutral"),
    ("中性偏審慎", None, "neutral"),
    ("中性偏保守", None, "neutral"),
    ("中性偏觀望", None, "neutral"),
    ("略偏多", "偏多", "weak"),
    ("略偏空", "偏空", "weak"),
    ("偏多", "偏多", "strong"),
    ("偏空", "偏空", "strong"),
    ("短多長空", None, "compound"),   # 特例，下面單獨展開
    ("短空長多", None, "compound"),
    ("短多", "偏多", "strong"),
    ("短空", "偏空", "strong"),
    ("中性", None, "neutral"),
]
TOKEN_RE = re.compile("|".join(re.escape(t) for t, _, _ in TOKENS))
TOKEN_MAP = {t: (d, s) for t, d, s in TOKENS}

# 時間框架詞。「中長期」歸中線（原文多半指數週到一季）
HORIZON_PATTERNS: list[tuple[str, str]] = [
    ("短線", r"短線|短期|隔日|明日|明天|本週|近期|當沖"),
    ("中線", r"中長期|中長線|中線|中期|數週|幾週|下半年"),
    ("長線", r"長線|長期|長遠|結構性|明年|未來[一二三兩幾]年"),
]
HORIZON_RES = [(h, re.compile(p)) for h, p in HORIZON_PATTERNS]

# 「偏多但謹慎」這種自我打折的寫法，強度降級成 weak
HEDGE_RE = re.compile(r"(?:但|惟|不過)[^，,。；;]{0,6}(?:謹慎|審慎|保守|觀望|震盪)")

# 子句切分：只有「同一個子句」裡的時間框架才算修飾這個方向詞
CLAUSE_SPLIT_RE = re.compile(r"[，,。；;、／/]|[—–]{1,2}")


@dataclass
class Call:
    direction: str                  # "偏多" | "偏空"
    strength: str                   # "strong" | "weak"
    horizon: str                    # 整體 | 短線 | 中線 | 長線


@dataclass
class Judgement:
    raw: str
    calls: dict[str, Call] = field(default_factory=dict)   # horizon → Call
    neutral: bool = False           # 原文明確寫了中性（而不是沒寫）
    unparsed: bool = False          # 完全讀不出方向或中性

    @property
    def multi_horizon(self) -> bool:
        dirs = {c.direction for c in self.calls.values()}
        return len(self.calls) > 1 and len(dirs) > 1

    def primary(self) -> Optional[Call]:
        """單一方向的代表 Call：短線優先，其次整體，再其次中線、長線。

        舊回測只有一個固定窗口，這個方法是給它用的（也用來和舊標籤對照）。
        """
        for h in ("短線", "整體", "中線", "長線"):
            if h in self.calls:
                return self.calls[h]
        return None


def _horizon_of(clause: str) -> Optional[str]:
    """子句裡標了哪個時間框架；沒標回 None。"""
    hits = [(m.start(), h) for h, rx in HORIZON_RES if (m := rx.search(clause))]
    if not hits:
        return None
    return min(hits)[1]        # 同一子句標了兩個，取先出現的


def _scan(text: str, default_horizon: Optional[str]) -> list[Call]:
    """在一段文字裡找方向詞，並用所在子句的時間框架標記它。"""
    calls: list[Call] = []
    for clause in CLAUSE_SPLIT_RE.split(text):
        clause = clause.strip()
        if not clause:
            continue
        horizon = _horizon_of(clause)
        hedged = bool(HEDGE_RE.search(clause))
        matches = list(TOKEN_RE.finditer(clause))

        # 「偏空轉中性」「中性轉偏多」：講的是轉變後的狀態，只取後者
        if len(matches) > 1 and "轉" in clause:
            matches = matches[-1:]

        for m in matches:
            token = m.group(0)
            direction, strength = TOKEN_MAP[token]

            if strength == "compound":          # 短空長多／短多長空
                bull, bear = ("長線", "短線") if token == "短空長多" else ("短線", "長線")
                calls.append(Call("偏多", "strong", bull))
                calls.append(Call("偏空", "strong", bear))
                continue

            if direction is None:               # 中性類，不產生方向
                continue

            if hedged and strength == "strong":
                strength = "weak"
            calls.append(Call(direction, strength, horizon or default_horizon or "整體"))
    return calls


def parse_judgement(raw: str) -> Judgement:
    """解析一行 `**市場情緒判斷**` 的內容。"""
    text = raw.replace("*", "").strip()
    j = Judgement(raw=raw)

    if not text or NON_JUDGEMENT_RE.search(text):
        j.unparsed = True
        return j

    verdict = VERDICT_SPLIT_RE.split(text)[0]

    # 總評：沒標時間框架就進「整體」桶
    calls = _scan(verdict, default_horizon=None)

    # 理由段落裡明確標了「中線／長線 + 方向」的，補進來；沒標框架的一律不採信
    # （理由段常有個股、族群層級的方向詞，抓進來只會變噪音）
    for c in _scan(text[len(verdict):], default_horizon=None):
        if c.horizon in ("中線", "長線"):
            calls.append(c)

    for c in calls:
        j.calls.setdefault(c.horizon, c)        # 同一框架重複出現，取第一個

    # 只寫了總評（整體）又另外標了短線，兩者會在同一個窗口驗收，去掉整體避免雙算
    if "整體" in j.calls and "短線" in j.calls:
        del j.calls["整體"]

    j.neutral = not j.calls and bool(re.search(r"中性|謹慎|審慎|保守|觀望", text))
    j.unparsed = not j.calls and not j.neutral
    return j


# ── 自我檢查 ──────────────────────────────────────────────────────────────────

CASES: list[tuple[str, dict[str, tuple[str, str]]]] = [
    ("偏多，長期趨勢明確，資金與基本面共振支撐。",
     {"整體": ("偏多", "strong")}),
    ("中性偏多，Fed 轉鴿與站回均線為正面信號，惟非農未明朗",
     {"整體": ("偏多", "weak")}),
    ("短線偏空、長線偏多，供需結構優良的產業仍有投資價值",
     {"短線": ("偏空", "strong"), "長線": ("偏多", "strong")}),
    ("偏空短期 / 偏多中期 — 千點急殺反映恐慌性拋售",
     {"短線": ("偏空", "strong"), "中線": ("偏多", "strong")}),
    ("**偏空（短線）／中性（中線）**——川普對伊朗強硬表態",
     {"短線": ("偏空", "strong")}),
    ("中性偏空（短線）／偏多（中長線），短期川普強硬言論觸發急跌",
     {"短線": ("偏空", "weak"), "中線": ("偏多", "strong")}),
    ("偏多。外資回補、投信積極布局，但記憶體局部偏空。",
     {"整體": ("偏多", "strong")}),
    ("中性；分化加劇，DDR4族群偏空，NOR Flash/旺宏偏多",
     {}),
    ("中性偏謹慎，量能不足",
     {}),
    ("短空長多，建議週一逢低承接光通訊",
     {"短線": ("偏空", "strong"), "長線": ("偏多", "strong")}),
    ("偏空轉中性，空方力道衰竭",
     {}),
    ("偏多但謹慎，估值偏高",
     {"整體": ("偏多", "weak")}),
    ("強烈偏多 — AI 需求爆發",
     {"整體": ("偏多", "strong")}),
    ("短線偏空——空方缺口封閉不了；長線中性偏多",
     {"短線": ("偏空", "strong"), "長線": ("偏多", "weak")}),
    # CLAUDE.md 規定的新格式
    ("短線 偏空 ／ 長線 偏多 — 月線支撐仍在，但短期籌碼凌亂",
     {"短線": ("偏空", "strong"), "長線": ("偏多", "strong")}),
    ("短線 偏多 — 外資連三買", {"短線": ("偏多", "strong")}),
    ("中線 中性偏空 — 關稅變數未解", {"中線": ("偏空", "weak")}),
    ("短線 中性 — 量縮觀望", {}),
    ("今日無更新（無市場分析）", {}),
    ("無法判斷（無字幕）", {}),
]


def _selftest() -> int:
    failed = 0
    for raw, expect in CASES:
        j = parse_judgement(raw)
        got = {h: (c.direction, c.strength) for h, c in j.calls.items()}
        if got != expect:
            failed += 1
            print(f"FAIL  {raw}\n      期望 {expect}\n      實得 {got}")
    print(f"{len(CASES) - failed}/{len(CASES)} 通過")
    return failed


def _scan_reports() -> None:
    import glob
    from collections import Counter
    stats = Counter()
    horizon_stats = Counter()
    samples: dict[str, str] = {}
    for path in sorted(glob.glob("reports/[0-9]*.md")):
        text = open(path, encoding="utf-8").read()
        for raw in re.findall(r"\*\*市場情緒判斷\*\*[：:]\s*(.+)", text):
            j = parse_judgement(raw)
            if j.unparsed:
                stats["讀不出"] += 1
                samples.setdefault("讀不出", raw)
            elif j.neutral:
                stats["中性"] += 1
            else:
                stats["有方向"] += 1
                for h, c in j.calls.items():
                    horizon_stats[f"{h}/{c.direction}/{c.strength}"] += 1
            if j.multi_horizon:
                stats["多時間框架"] += 1
                samples.setdefault("多時間框架", raw)
    print("整體：", dict(stats))
    print("\n各時間框架的 Call 分布：")
    for k, v in horizon_stats.most_common():
        print(f"  {v:5}  {k}")
    for k, v in samples.items():
        print(f"\n[{k}] 例：{v[:100]}")


if __name__ == "__main__":
    import sys
    if "--scan" in sys.argv:
        _scan_reports()
    else:
        sys.exit(1 if _selftest() else 0)
