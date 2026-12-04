"""
回測每日市場報告中各頻道的市場情緒命中率。

用法：
    uv run scripts/backtest.py [--window 1] [--start YYYY-MM-DD] [--end YYYY-MM-DD]
    uv run scripts/backtest.py --by-horizon          # 短線/中線/長線各用自己的窗口

輸出：
    reports/backtest_{start}_{end}_T{window}.md
    reports/backtest_{start}_{end}_H{短}-{中}-{長}.md    （--by-horizon）
"""
from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass, field
from datetime import date, timedelta
from math import exp, lgamma, log
from pathlib import Path
from statistics import mean
from typing import Optional

import pandas as pd
import yfinance as yf

from channel_registry import Registry, load_registry
from sentiment import HORIZONS, Judgement, parse_judgement

REPORTS_DIR = Path(__file__).parent.parent / "reports"

# 各市場的基準指數；頻道講哪個盤就用哪個驗收
BENCHMARKS = {"tw": "^TWII", "us": "^IXIC"}
MARKET_LABELS = {"tw": "台股加權", "us": "NASDAQ"}

# ── 解析用正則 ────────────────────────────────────────────────────────────────

CHANNEL_BLOCK_RE = re.compile(
    r"^### (.+?)\n(.*?)(?=^### |\Z)",
    re.MULTILINE | re.DOTALL,
)
SOURCE_LINE_RE = re.compile(r"\*\*來源\*\*[：:]\s*`?(\S+?)`?\s*$", re.MULTILINE)
PUBLISH_DATE_RE = re.compile(r"\*\*發布時間\*\*[：:]\s*(\d{4}-\d{2}-\d{2})")
SENTIMENT_LINE_RE = re.compile(r"\*\*市場情緒判斷\*\*[：:]\s*(.+)")
TICKERS_LINE_RE = re.compile(r"\*\*提及(?:的)?標的\*\*[：:]\s*(.+)")
NO_UPDATE_RE = re.compile(r"今日無更新")

# ── Ticker 正規化 ──────────────────────────────────────────────────────────────

US_TICKER_RE = re.compile(r"\b([A-Z]{2,5})\b")
US_STOPWORDS = {
    "AI", "LNG", "ETF", "IPO", "CEO", "CFO", "IRS", "AGI",
    "VIX", "HBM", "GPU", "CPU", "CNN", "NASA", "OPEC",
    "GDP", "CPI", "FED", "IMF", "SPX", "EPS", "GTC",
    "LBO", "RSS", "AMD",  # AMD is valid but often noise; keep for now
}

TW_TICKER_RE = re.compile(r"[（(](\d{4})[）)]")
YEAR_EXCLUSIONS = {str(y) for y in range(2010, 2035)}


def extract_us_tickers(text: str) -> list[str]:
    raw = US_TICKER_RE.findall(text)
    return [t for t in raw if t not in US_STOPWORDS]


def extract_tw_tickers(text: str) -> list[str]:
    raw = TW_TICKER_RE.findall(text)
    return [f"{t}.TW" for t in raw if t not in YEAR_EXCLUSIONS]


def extract_tickers(tickers_line: str) -> list[str]:
    us = extract_us_tickers(tickers_line)
    tw = extract_tw_tickers(tickers_line)
    seen: set[str] = set()
    result: list[str] = []
    for t in us + tw:
        if t not in seen:
            seen.add(t)
            result.append(t)
    return result


# ── 資料型別 ──────────────────────────────────────────────────────────────────

@dataclass
class ChannelEntry:
    handle: Optional[str]           # 穩定身分：sources/ 宣告的 handle
    channel_name: str               # 日報標題寫的自由文字名稱
    resolved_by: str                # "field"（日報帶 handle）| "alias"（名稱映射）| "none"
    report_date: date
    publish_date: Optional[date]
    judgement: Optional[Judgement]  # 解析後的情緒判斷（含時間框架與強度）
    tickers: list[str] = field(default_factory=list)


@dataclass
class SentimentResult:
    handle: str
    channel_name: str
    report_date: date
    sentiment: str
    strength: str                   # strong | weak（「中性偏多」這種算 weak）
    horizon: str                    # 整體 | 短線 | 中線 | 長線
    window: int                     # 這筆用幾個交易日的窗口驗收
    market: str                     # tw | us
    bench_return: Optional[float]   # 該市場基準指數的 T+window 報酬
    hit: Optional[bool]             # None = no data


@dataclass
class TickerResult:
    handle: str
    channel_name: str
    report_date: date
    ticker: str
    implied_direction: str
    ticker_return: Optional[float]
    hit: Optional[bool]


# ── 報告解析 ──────────────────────────────────────────────────────────────────

def parse_report(path: Path, registry: Registry) -> list[ChannelEntry]:
    """解析單份日報，回傳所有頻道的 ChannelEntry 列表。"""
    try:
        report_date = date.fromisoformat(path.stem)
    except ValueError:
        return []

    text = path.read_text(encoding="utf-8")

    # 只看「各頻道摘要」章節，避免把跨頻道比對的小標題當成頻道
    section_match = re.search(r"^## 各頻道摘要\s*\n", text, re.MULTILINE)
    if section_match:
        text = text[section_match.end():]
        next_section = re.search(r"^## ", text, re.MULTILINE)
        if next_section:
            text = text[:next_section.start()]

    entries: list[ChannelEntry] = []
    for m in CHANNEL_BLOCK_RE.finditer(text):
        heading = m.group(1).strip()
        body = m.group(2)

        # 頻道名稱：有全形冒號則取冒號前
        channel_name = heading.split("：")[0].strip() if "：" in heading else heading

        # 今日無更新 → 跳過
        if NO_UPDATE_RE.search(body):
            continue

        # 身分：優先用日報寫的 **來源**，舊日報退回名稱映射
        srcm = SOURCE_LINE_RE.search(body)
        if srcm and registry.resolve(srcm.group(1)):
            handle = registry.resolve(srcm.group(1))
            resolved_by = "field"
        elif (handle := registry.resolve(channel_name)):
            resolved_by = "alias"
        else:
            resolved_by = "none"

        # 發布時間
        pm = PUBLISH_DATE_RE.search(body)
        publish_date = date.fromisoformat(pm.group(1)) if pm else None

        # 市場情緒：一行可能帶多個時間框架，交給 sentiment.parse_judgement 拆
        sm = SENTIMENT_LINE_RE.search(body)
        judgement = parse_judgement(sm.group(1)) if sm else None

        # 提及標的
        tm = TICKERS_LINE_RE.search(body)
        tickers = extract_tickers(tm.group(1)) if tm else []

        entries.append(ChannelEntry(
            handle=handle,
            channel_name=channel_name,
            resolved_by=resolved_by,
            report_date=report_date,
            publish_date=publish_date,
            judgement=judgement,
            tickers=tickers,
        ))

    return entries


def find_report_files(start: Optional[date], end: Optional[date]) -> list[Path]:
    """找出 reports/ 下符合日期範圍的日報（YYYY-MM-DD.md 格式）。"""
    pattern = re.compile(r"^\d{4}-\d{2}-\d{2}\.md$")
    files = sorted(
        p for p in REPORTS_DIR.glob("*.md") if pattern.match(p.name)
    )
    if start:
        files = [p for p in files if date.fromisoformat(p.stem) >= start]
    if end:
        files = [p for p in files if date.fromisoformat(p.stem) <= end]
    return files


# ── 價格資料 ──────────────────────────────────────────────────────────────────

def fetch_prices(
    symbols: list[str],
    start_date: date,
    end_date: date,
    window: int,
) -> dict[str, pd.Series]:
    """批次抓取所有 symbols 的收盤價格。"""
    # window 是交易日，換算日曆日要再放寬（一週 5 個交易日）
    buffer_end = end_date + timedelta(days=int(window * 1.5) + 14)
    # 往前多抓兩週：T0 可能落在日報日期之前（美股頻道、或日報日是休市日）
    buffer_start = start_date - timedelta(days=14)
    all_syms = list(dict.fromkeys(list(BENCHMARKS.values()) + symbols))

    print(f"[backtest] 抓取 {len(all_syms)} 個 symbols 的價格資料...", file=sys.stderr)
    try:
        raw = yf.download(
            all_syms,
            start=buffer_start.isoformat(),
            end=buffer_end.isoformat(),
            auto_adjust=True,
            progress=False,
            threads=True,
        )
    except Exception as e:
        print(f"[backtest] yfinance 批次下載失敗：{e}", file=sys.stderr)
        return {}

    if raw.empty:
        return {}

    # MultiIndex columns when multiple symbols
    if isinstance(raw.columns, pd.MultiIndex):
        if "Close" in raw.columns.get_level_values(0):
            close_df = raw["Close"]
        else:
            return {}
    else:
        # Single symbol
        close_df = raw[["Close"]].rename(columns={"Close": all_syms[0]})

    result: dict[str, pd.Series] = {}
    for sym in all_syms:
        if sym in close_df.columns:
            series = close_df[sym].dropna()
            if not series.empty:
                result[sym] = series
        else:
            print(f"[backtest] 無法取得 {sym} 的資料，跳過", file=sys.stderr)

    return result


def calc_return(
    series: pd.Series,
    report_date: date,
    window: int,
    market: str,
) -> Optional[float]:
    """日報產出當下的最後一根收盤 → 之後第 window 個交易日收盤的報酬率（%）。

    日報在台灣時間傍晚產出，所以：
      台股：當天 13:30 已收盤 → T0 = 日報當日（或之前最近一個交易日）的收盤
      美股：當天還沒開盤     → T0 = 日報前一個交易日的收盤
    兩者都等於「寫日報時已知的最後一個收盤價」，T+1 就是日報之後第一個完整交易日，
    週末與休市日的日報也因此自動順延到下一個有開盤的日子。
    """
    idx = series.index
    stamp = pd.Timestamp(report_date)
    prior = idx[idx <= stamp] if market == "tw" else idx[idx < stamp]
    if prior.empty:
        return None
    t0_pos = idx.get_loc(prior[-1])
    t_n_pos = t0_pos + window
    if t_n_pos >= len(idx):
        return None
    p0 = float(series.iloc[t0_pos])
    pn = float(series.iloc[t_n_pos])
    if p0 == 0:
        return None
    return (pn - p0) / p0 * 100


def is_hit(sentiment: str, ret: Optional[float]) -> Optional[bool]:
    """判斷情緒方向是否命中（沒有報酬資料回傳 None）。"""
    if ret is None:
        return None
    if sentiment == "偏多":
        return ret > 0
    if sentiment == "偏空":
        return ret < 0
    return None


# ── 評估 ──────────────────────────────────────────────────────────────────────

def eval_channel_sentiment(
    entries: list[ChannelEntry],
    prices: dict[str, pd.Series],
    windows: dict[str, int],
    registry: Registry,
    by_horizon: bool,
) -> list[SentimentResult]:
    """把每個區塊的方向判斷對到基準指數報酬。

    by_horizon=False：只取代表性的一個判斷（短線優先），全部用同一個窗口驗收。
    by_horizon=True ：該區塊講幾個時間框架就產生幾筆，各自用對應窗口驗收。
    """
    results: list[SentimentResult] = []
    for e in entries:
        if not e.judgement or not e.handle:
            continue
        if by_horizon:
            calls = list(e.judgement.calls.values())
        else:
            primary = e.judgement.primary()
            calls = [primary] if primary else []

        market = registry.market(e.handle)
        bench = prices.get(BENCHMARKS[market])
        for c in calls:
            window = windows[c.horizon]
            ret = calc_return(bench, e.report_date, window, market) if bench is not None else None
            results.append(SentimentResult(
                handle=e.handle,
                channel_name=e.channel_name,
                report_date=e.report_date,
                sentiment=c.direction,
                strength=c.strength,
                horizon=c.horizon,
                window=window,
                market=market,
                bench_return=ret,
                hit=is_hit(c.direction, ret),
            ))
    return results


def eval_ticker_calls(
    entries: list[ChannelEntry],
    prices: dict[str, pd.Series],
    window: int,
) -> list[TickerResult]:
    results: list[TickerResult] = []
    for e in entries:
        primary = e.judgement.primary() if e.judgement else None
        if not primary or not e.handle:
            continue
        for ticker in e.tickers:
            series = prices.get(ticker)
            market = "tw" if ticker.endswith(".TW") else "us"
            ret = calc_return(series, e.report_date, window, market) if series is not None else None
            hit = is_hit(primary.direction, ret)
            results.append(TickerResult(
                handle=e.handle,
                channel_name=e.channel_name,
                report_date=e.report_date,
                ticker=ticker,
                implied_direction=primary.direction,
                ticker_return=ret,
                hit=hit,
            ))
    return results


# ── 報表輸出 ──────────────────────────────────────────────────────────────────

def no_skill_baseline(results: list[SentimentResult]) -> Optional[float]:
    """同樣的多空比例、但完全沒有資訊的頻道，在同一批日期上會拿到的命中率。

    p = 該頻道喊偏多的比例，q = 這些日子基準指數上漲的比例，
    亂猜但維持同樣偏多傾向的期望命中率 = p·q + (1-p)(1-q)。
    拿命中率減掉它，才看得出來是「有判斷力」還是「剛好一路偏多、而大盤剛好在漲」。
    """
    valid = [r for r in results if r.hit is not None]
    if not valid:
        return None
    p = sum(1 for r in valid if r.sentiment == "偏多") / len(valid)
    q = sum(1 for r in valid if (r.bench_return or 0) > 0) / len(valid)
    return p * q + (1 - p) * (1 - q)


def binomial_p_value(hits: int, n: int, prob: float) -> Optional[float]:
    """雙尾 binomial test：n 次裡中 hits 次，在無技能假設下有多不尋常。"""
    if n == 0 or not 0 < prob < 1:
        return None

    # 在對數空間算，n 上千時二項式係數會爆掉 float
    def log_pmf(k: int) -> float:
        return (
            lgamma(n + 1) - lgamma(k + 1) - lgamma(n - k + 1)
            + k * log(prob) + (n - k) * log(1 - prob)
        )

    logs = [log_pmf(k) for k in range(n + 1)]
    observed = logs[hits]
    return min(1.0, sum(exp(lp) for lp in logs if lp <= observed + 1e-9))


def fmt_pct(v: Optional[float]) -> str:
    if v is None:
        return "—"
    sign = "+" if v > 0 else ""
    return f"{sign}{v:.2f}%"


def hit_str(hit: Optional[bool]) -> str:
    if hit is None:
        return "—"
    return "✓" if hit else "✗"


def render_markdown(
    sent_results: list[SentimentResult],
    ticker_results: list[TickerResult],
    entries: list[ChannelEntry],
    registry: Registry,
    start: date,
    end: date,
    windows: dict[str, int],
    by_horizon: bool,
) -> str:
    lines: list[str] = []

    by_field = sum(1 for e in entries if e.resolved_by == "field")
    by_alias = sum(1 for e in entries if e.resolved_by == "alias")
    unresolved = [e for e in entries if e.resolved_by == "none" and e.judgement]
    neutral_n = sum(1 for e in entries if e.judgement and e.judgement.neutral)
    unparsed_n = sum(1 for e in entries if e.judgement and e.judgement.unparsed)
    multi_n = sum(1 for e in entries if e.judgement and e.judgement.multi_horizon)

    if by_horizon:
        title_window = "分時間框架"
        window_desc = "、".join(f"{h} T+{windows[h]}" for h in ("短線", "中線", "長線"))
        window_desc += f"（沒標時間框架的「整體」判斷用 T+{windows['整體']}）"
    else:
        w = windows["整體"]
        title_window = f"T+{w}"
        window_desc = f"T+{w}（日報後第 {w} 個交易日收盤），所有時間框架一律用同一個窗口"

    date_range = f"{start}" if start == end else f"{start} ～ {end}"
    lines += [
        f"# 回測報告 {date_range}（{title_window}）",
        "",
        f"**評估期間**：{date_range}  ",
        f"**評估窗口**：{window_desc}  ",
        "**基準指數**：台股頻道用台股加權 (^TWII)、美股頻道用 NASDAQ (^IXIC)，"
        "對應關係定義在 `sources/channel_aliases.txt`  ",
        f"**報告份數**：{len({r.report_date for r in sent_results})}  ",
        f"**頻道歸戶**：{by_field} 個區塊由日報的 `**來源**` 欄位判定，"
        f"{by_alias} 個靠名稱映射回推，{len(unresolved)} 個無法歸戶  ",
        f"**情緒解析**：{len(sent_results)} 筆方向判斷；另有 {neutral_n} 個區塊寫中性、"
        f"{unparsed_n} 個讀不出方向，皆不計入。其中 {multi_n} 個區塊同時講了多個時間框架  ",
        "",
        "---",
        "",
    ]

    # ── 全體概況 ──────────────────────────────────────────────────────────────
    strong = [r for r in sent_results if r.strength == "strong"]
    weak = [r for r in sent_results if r.strength == "weak"]

    lines.append("## 總覽")
    lines.append("")
    lines.append("| 範圍 | 樣本數 | 偏多佔比 | 命中率 | 無技能基準 | 超額 | p 值 |")
    lines.append("|------|--------|---------|--------|-----------|------|------|")
    scopes: list[tuple[str, list[SentimentResult]]] = [
        ("全部", sent_results),
        ("　強訊號（偏多／偏空）", strong),
        ("　弱訊號（中性偏多／偏空）", weak),
        *[(MARKET_LABELS[m], [r for r in sent_results if r.market == m])
          for m in ("tw", "us")],
    ]
    if by_horizon:
        scopes += [
            (f"{h}（T+{windows[h]}）", [r for r in sent_results if r.horizon == h])
            for h in HORIZONS
        ]
    for scope, rlist in scopes:
        valid = [r for r in rlist if r.hit is not None]
        if not valid:
            continue
        hr = sum(1 for r in valid if r.hit) / len(valid)
        base = no_skill_baseline(valid)
        bull = sum(1 for r in valid if r.sentiment == "偏多") / len(valid)
        pv = binomial_p_value(sum(1 for r in valid if r.hit), len(valid), base)
        lines.append(
            f"| {scope} | {len(valid)} | {bull:.1%} | {hr:.1%} | "
            f"{base:.1%} | {(hr - base) * 100:+.1f} pp | "
            f"{'—' if pv is None else (f'**{pv:.3f}**' if pv < 0.05 else f'{pv:.3f}')} |"
        )
    max_window = max(windows.values())
    lines += [
        "",
        "> 無技能基準＝維持同樣多空比例、但完全沒有判斷力時的期望命中率"
        "（偏多比例 × 指數上漲比例 ＋ 偏空比例 × 指數下跌比例）。"
        "命中率本身沒有意義，要看超額。  ",
        "> 強訊號＝原文寫「偏多／偏空」；弱訊號＝原文寫「中性偏多／中性偏空」這類"
        "自帶保留的說法。「中性偏謹慎」沒講價格方向，算中性不計入。  ",
        "> 這裡的 p 值把每個區塊當成獨立事件，但同一天不同頻道看的是同一根 K 棒，"
        "實際上高度相關，所以會偏樂觀，當成上限看。",
    ]
    if max_window > 1:
        lines.append(
            f"> 窗口 > 1 時，相鄰日報的評估期間會重疊（T+{max_window} 的兩份相鄰日報共用 "
            f"{max_window - 1} 天報酬），有效樣本數約為表上的 1/{max_window}，p 值要再打更大的折。"
        )
    lines += ["", "---", ""]

    # ── 各頻道命中率排名 ──────────────────────────────────────────────────────
    lines.append("## 各頻道市場情緒命中率排名")
    lines.append("")

    # 按 handle 聚合（頻道身分以 sources/ 的 handle 為準，不看日報寫的名稱）
    channel_data: dict[str, list[SentimentResult]] = {}
    for r in sent_results:
        channel_data.setdefault(r.handle, []).append(r)

    ranked: list[tuple[str, dict]] = []
    for ch, rlist in channel_data.items():
        valid = [r for r in rlist if r.hit is not None]
        hits = [r for r in valid if r.hit]
        bullish = [r for r in valid if r.sentiment == "偏多" and r.bench_return is not None]
        bearish = [r for r in valid if r.sentiment == "偏空" and r.bench_return is not None]

        hit_rate = len(hits) / len(valid) if valid else None
        baseline = no_skill_baseline(valid)
        excess = hit_rate - baseline if hit_rate is not None and baseline is not None else None
        p_value = (
            binomial_p_value(len(hits), len(valid), baseline)
            if valid and baseline is not None else None
        )
        avg_bull = mean(r.bench_return for r in bullish) if bullish else None  # type: ignore[arg-type]
        avg_bear = mean(r.bench_return for r in bearish) if bearish else None  # type: ignore[arg-type]

        ranked.append((ch, {
            "sample": len(valid),
            "hit_rate": hit_rate,
            "baseline": baseline,
            "excess": excess,
            "p_value": p_value,
            "avg_bull": avg_bull,
            "avg_bear": avg_bear,
            "results": rlist,
        }))

    # 排序：超額由高到低（沒有超額可算的排後面）
    ranked.sort(key=lambda x: (x[1]["excess"] is None, -(x[1]["excess"] or 0)))

    lines.append(
        "| 排名 | 頻道 | handle | 基準 | 樣本數 | 命中率 | 無技能基準 | 超額 | p 值 | "
        "偏多均報酬 | 偏空均報酬 |"
    )
    lines.append(
        "|------|------|--------|------|--------|--------|-----------|------|------|"
        "-----------|-----------|"
    )
    for i, (ch, stats) in enumerate(ranked, 1):
        n = stats["sample"]
        hr = f"{stats['hit_rate']:.1%}" if stats["hit_rate"] is not None else "—"
        base = f"{stats['baseline']:.1%}" if stats["baseline"] is not None else "—"
        exc = f"{stats['excess'] * 100:+.1f} pp" if stats["excess"] is not None else "—"
        pv = stats["p_value"]
        pv_str = "—" if pv is None else (f"**{pv:.3f}**" if pv < 0.05 else f"{pv:.3f}")
        note = " ⚠️" if n > 0 and n < 3 else ""
        lines.append(
            f"| {i} | {registry.display(ch)} | `{ch}` | "
            f"{MARKET_LABELS[registry.market(ch)]} | {n}{note} | {hr} | {base} | {exc} | "
            f"{pv_str} | {fmt_pct(stats['avg_bull'])} | {fmt_pct(stats['avg_bear'])} |"
        )

    lines += [
        "",
        "> 中性判斷不計入命中率。⚠️ 表示樣本數不足 3 筆，結果僅供參考。  ",
        "> p 值＝在「無技能基準」下拿到這個成績的雙尾機率，粗體代表 < 0.05；"
        "沒有粗體就把超額當雜訊看。",
        "",
    ]

    if unresolved:
        lines += [
            "### 無法歸戶的區塊",
            "",
            "以下 `###` 標題對不到任何 handle（多半是跨頻道比對章節的小標，"
            "或是新來源尚未寫進 `sources/channel_aliases.txt`），不列入統計：",
            "",
        ]
        counts: dict[str, int] = {}
        for e in unresolved:
            counts[e.channel_name] = counts.get(e.channel_name, 0) + 1
        for name, c in sorted(counts.items(), key=lambda kv: -kv[1]):
            lines.append(f"- {name}（{c} 次）")
        lines.append("")

    lines += ["---", ""]

    # ── 各頻道詳細回測 ─────────────────────────────────────────────────────────
    lines.append("## 各頻道詳細回測")
    lines.append("")

    for ch, stats in ranked:
        lines.append(f"### {registry.display(ch)}（`{ch}`）")
        valid = [r for r in stats["results"] if r.hit is not None]
        hits = [r for r in valid if r.hit]
        n = stats["sample"]
        hr = f"{stats['hit_rate']:.1%}" if stats["hit_rate"] is not None else "—"
        base = f"{stats['baseline']:.1%}" if stats["baseline"] is not None else "—"
        exc = f"{stats['excess'] * 100:+.1f} pp" if stats["excess"] is not None else "—"
        bench = MARKET_LABELS[registry.market(ch)]
        lines.append(
            f"- 樣本數：{n}，命中率：{hr}（{len(hits)}/{n}），"
            f"無技能基準：{base}，超額：{exc}，基準指數：{bench}"
        )
        lines.append("")
        lines.append(f"| 日期 | 日報標示名稱 | 時間框架 | 情緒 | 強度 | {bench} 報酬 | 命中 |")
        lines.append("|------|-------------|---------|------|------|-----------|------|")
        for r in sorted(stats["results"], key=lambda x: (x.report_date, x.horizon)):
            lines.append(
                f"| {r.report_date} | {r.channel_name} | {r.horizon} | {r.sentiment} | "
                f"{'強' if r.strength == 'strong' else '弱'} | "
                f"{fmt_pct(r.bench_return)}（T+{r.window}） | {hit_str(r.hit)} |"
            )
        lines.append("")

    lines += ["---", ""]

    # ── 個別標的追蹤 ───────────────────────────────────────────────────────────
    if ticker_results:
        lines.append("## 個別標的追蹤")
        lines.append("")
        lines.append(
            f"| 標的 | 提及頻道 | 隱含方向 | 日期 | T+{windows['整體']} 報酬 | 命中 |"
        )
        lines.append("|------|----------|---------|------|----------------|------|")
        for r in sorted(ticker_results, key=lambda x: (x.ticker, x.report_date)):
            lines.append(
                f"| {r.ticker} | {registry.display(r.handle)} | {r.implied_direction} | "
                f"{r.report_date} | {fmt_pct(r.ticker_return)} | {hit_str(r.hit)} |"
            )
        lines.append("")

        # 聚合
        lines.append("## 個別標的命中率彙整")
        lines.append("")
        ticker_agg: dict[str, list[TickerResult]] = {}
        for r in ticker_results:
            ticker_agg.setdefault(r.ticker, []).append(r)

        ticker_ranked = []
        for tk, rlist in ticker_agg.items():
            valid = [r for r in rlist if r.hit is not None]
            hits = [r for r in valid if r.hit]
            hr = len(hits) / len(valid) if valid else None
            ticker_ranked.append((tk, len(rlist), len(valid), hr))

        ticker_ranked.sort(key=lambda x: (x[3] is None, -(x[3] or 0)))

        lines.append("| 標的 | 總提及次數 | 有效樣本 | 命中率 |")
        lines.append("|------|-----------|---------|--------|")
        for tk, total, valid_n, hr in ticker_ranked:
            hr_str = f"{hr:.1%}" if hr is not None else "—"
            lines.append(f"| {tk} | {total} | {valid_n} | {hr_str} |")

        lines += ["", "---", ""]

    lines.append("*本報告由 `scripts/backtest.py` 自動生成，僅供回測研究，不構成投資建議。*")
    lines.append("")

    return "\n".join(lines)


# ── CLI ───────────────────────────────────────────────────────────────────────

def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="回測每日市場報告的情緒命中率")
    p.add_argument("--window", type=int, default=1, metavar="N",
                   help="評估窗口：T+N 個交易日（預設 1）；--by-horizon 時被下面三個覆蓋")
    p.add_argument("--by-horizon", action="store_true",
                   help="依日報標示的時間框架各自用對應窗口驗收（短線/中線/長線）")
    p.add_argument("--window-short", type=int, default=1, metavar="N",
                   help="短線判斷的窗口（預設 1 個交易日）")
    p.add_argument("--window-mid", type=int, default=10, metavar="N",
                   help="中線判斷的窗口（預設 10 個交易日 ≈ 兩週）")
    p.add_argument("--window-long", type=int, default=60, metavar="N",
                   help="長線判斷的窗口（預設 60 個交易日 ≈ 一季）")
    p.add_argument("--start", type=str, default=None, metavar="YYYY-MM-DD",
                   help="起始日期（預設：所有可用報告）")
    p.add_argument("--end", type=str, default=None, metavar="YYYY-MM-DD",
                   help="結束日期（預設：同起始日期）")
    return p.parse_args()


def main() -> None:
    args = parse_args()

    start = date.fromisoformat(args.start) if args.start else None
    end = date.fromisoformat(args.end) if args.end else (start if start else None)

    files = find_report_files(start, end)
    if not files:
        print("[backtest] 找不到符合條件的日報檔案。", file=sys.stderr)
        sys.exit(1)

    registry = load_registry()
    if undeclared := registry.missing_market():
        print(
            f"[backtest] 警告：{', '.join(undeclared)} 沒在 channel_aliases.txt 標市場，"
            f"暫時用預設的 {BENCHMARKS[registry.market(undeclared[0])]} 驗收",
            file=sys.stderr,
        )

    print(f"[backtest] 找到 {len(files)} 份日報，開始解析...", file=sys.stderr)
    all_entries: list[ChannelEntry] = []
    for f in files:
        entries = parse_report(f, registry)
        all_entries.extend(entries)
        unmapped = sum(1 for e in entries if e.resolved_by == "none" and e.judgement)
        note = f"（{unmapped} 個無法歸戶）" if unmapped else ""
        print(f"  {f.name}: {len(entries)} 個區塊{note}", file=sys.stderr)

    if not all_entries:
        print("[backtest] 無法解析任何頻道資料。", file=sys.stderr)
        sys.exit(1)

    by_field = sum(1 for e in all_entries if e.resolved_by == "field")
    by_alias = sum(1 for e in all_entries if e.resolved_by == "alias")
    print(
        f"[backtest] 歸戶：{by_field} 個用 **來源** 欄位、{by_alias} 個用名稱映射，"
        f"共 {len({e.handle for e in all_entries if e.handle})} 個頻道",
        file=sys.stderr,
    )

    # 蒐集所有 symbols（只看歸得了戶的區塊）
    all_tickers: list[str] = []
    for e in all_entries:
        if e.handle:
            all_tickers.extend(e.tickers)
    all_tickers = list(dict.fromkeys(all_tickers))

    # 確定日期範圍
    report_dates = [e.report_date for e in all_entries]
    actual_start = min(report_dates)
    actual_end = max(report_dates)

    # 每個時間框架用哪個窗口驗收
    if args.by_horizon:
        windows = {
            "整體": args.window_short,      # 沒標框架的總評，當短線看
            "短線": args.window_short,
            "中線": args.window_mid,
            "長線": args.window_long,
        }
    else:
        windows = {h: args.window for h in HORIZONS}

    prices = fetch_prices(all_tickers, actual_start, actual_end, max(windows.values()))

    # 基準指數抓不到就直接停：否則每一筆報酬都是 None，會產出一份看似正常、
    # 實際上樣本數全 0 的報告
    missing_bench = [
        BENCHMARKS[m] for m in {registry.market(e.handle) for e in all_entries if e.handle}
        if BENCHMARKS[m] not in prices
    ]
    if missing_bench:
        print(
            f"[backtest] 基準指數 {', '.join(missing_bench)} 沒抓到價格資料"
            f"（yfinance 可能暫時擋了請求），停止以免產出空報告。稍後再試。",
            file=sys.stderr,
        )
        sys.exit(1)

    sent_results = eval_channel_sentiment(
        all_entries, prices, windows, registry, args.by_horizon
    )
    ticker_results = eval_ticker_calls(all_entries, prices, windows["整體"])

    md = render_markdown(
        sent_results, ticker_results, all_entries, registry,
        actual_start, actual_end, windows, args.by_horizon,
    )

    # 輸出檔名
    suffix = (
        f"H{args.window_short}-{args.window_mid}-{args.window_long}"
        if args.by_horizon else f"T{args.window}"
    )
    if actual_start == actual_end:
        out_name = f"backtest_{actual_start}_{suffix}.md"
    else:
        out_name = f"backtest_{actual_start}_{actual_end}_{suffix}.md"
    out_path = REPORTS_DIR / out_name
    out_path.write_text(md, encoding="utf-8")
    print(f"[backtest] 回測報告已儲存：{out_path}", file=sys.stderr)
    print(str(out_path))


if __name__ == "__main__":
    main()
