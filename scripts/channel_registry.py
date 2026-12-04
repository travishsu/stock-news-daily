"""頻道身分的單一事實來源：把日報裡的頻道名稱對回穩定的 handle。

handle 就是 sources/ 底下宣告的來源代號（也是字幕檔名的前綴），例如 `@007rich`、
`madmoney`。日報每個頻道區塊應直接帶上 `- **來源**：@handle`；這個模組負責
（a）提供 handle → 顯示名稱，（b）對舊日報做「名稱 → handle」的過渡映射。

用法：
    from channel_registry import load_registry
    reg = load_registry()
    reg.resolve("陳柏宏分析師（@007rich）")   # → "@007rich"
    reg.display("@007rich")                   # → "陳柏宏分析師"
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

SOURCES_DIR = Path(__file__).parent.parent / "sources"

# 名稱裡的括號補充（（第一集）、（Podcast）、（Jim Cramer）…）不影響身分
PARENS_RE = re.compile(r"[（(【\[][^）)】\]]*[）)】\]]")
# 正規化時一律丟掉的符號
PUNCT_RE = re.compile(r"[\s\-_·・.,，、。:：;；!！?？'\"“”‘’/／|｜+&*#~〜—–－=@]")


def normalise(name: str) -> str:
    """把顯示名稱壓成比對用的鍵：全形轉半形、小寫、去空白與標點。"""
    s = unicodedata.normalize("NFKC", name)
    return PUNCT_RE.sub("", s).lower()


def strip_parens(name: str) -> str:
    return PARENS_RE.sub(" ", name).strip()


DEFAULT_MARKET = "us"


@dataclass
class Source:
    handle: str                 # 原樣的來源代號，例如 "@007rich"、"madmoney"
    name: str                   # 顯示名稱
    kind: str                   # channel | podcast | playlist | retired
    market: str = DEFAULT_MARKET    # tw | us，決定回測拿哪個指數當 ground truth
    market_declared: bool = False   # False = 沒在 channel_aliases.txt 標，吃預設值
    aliases: list[str] = field(default_factory=list)


@dataclass
class Registry:
    sources: dict[str, Source]              # handle → Source
    _keys: list[tuple[str, str]]            # (正規化鍵, handle)，長鍵在前
    _exact: dict[str, str]                  # 正規化鍵 → handle

    def display(self, handle: str) -> str:
        src = self.sources.get(handle)
        return src.name if src else handle

    def kind(self, handle: str) -> str:
        src = self.sources.get(handle)
        return src.kind if src else "unknown"

    def market(self, handle: str) -> str:
        src = self.sources.get(handle)
        return src.market if src else DEFAULT_MARKET

    def missing_market(self) -> list[str]:
        """沒在 channel_aliases.txt 標市場、只能吃預設值的 handle。"""
        return sorted(h for h, s in self.sources.items() if not s.market_declared)

    def resolve(self, name: str) -> Optional[str]:
        """名稱 → handle；對不上回傳 None（例如交叉比對章節的小標題）。"""
        for candidate in (name, strip_parens(name)):
            key = normalise(candidate)
            if not key:
                continue
            if key in self._exact:
                return self._exact[key]
            for alias_key, handle in self._keys:      # 開頭相符，取最長
                if key.startswith(alias_key):
                    return handle
        key = normalise(name)
        for alias_key, handle in self._keys:          # 最後才用包含
            if alias_key in key:
                return handle
        return None


def _iter_source_lines(path: Path):
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#")[0].strip() if not raw.lstrip().startswith("#") else ""
        if line:
            yield line


def _load_declared() -> dict[str, Source]:
    """從 channels / podcasts / playlists 讀出所有現役來源的 handle。"""
    declared: dict[str, Source] = {}

    for line in _iter_source_lines(SOURCES_DIR / "channels.txt"):
        handle = line.split()[0]
        declared[handle] = Source(handle, handle.lstrip("@"), "channel")

    for line in _iter_source_lines(SOURCES_DIR / "podcasts.txt"):
        parts = line.split()
        handle = parts[0]
        name = " ".join(parts[2:]) if len(parts) > 2 else handle.lstrip("@")
        declared[handle] = Source(handle, name, "podcast")

    for line in _iter_source_lines(SOURCES_DIR / "playlists.txt"):
        handle = line.split()[0]
        declared[handle] = Source(handle, handle, "playlist")

    return declared


def load_registry() -> Registry:
    sources = _load_declared()

    # channel_aliases.txt：市場、顯示名稱與別名，順便收下已退役的 handle
    for line in _iter_source_lines(SOURCES_DIR / "channel_aliases.txt"):
        parts = [p.strip() for p in line.split("|")]
        if len(parts) < 3:
            raise ValueError(f"channel_aliases.txt 格式錯誤（需要 handle|市場|名稱）：{line}")
        handle, market, name, aliases = parts[0], parts[1].lower(), parts[2], parts[3:]
        if market not in ("tw", "us"):
            raise ValueError(f"channel_aliases.txt 的市場只能是 tw 或 us：{line}")
        src = sources.get(handle)
        if src is None:
            src = Source(handle, name, "retired")
            sources[handle] = src
        src.name = name
        src.market = market
        src.market_declared = True
        src.aliases = [a for a in aliases if a]

    exact: dict[str, str] = {}
    keys: dict[str, str] = {}
    for handle, src in sources.items():
        for candidate in [handle.lstrip("@"), src.name, *src.aliases]:
            key = normalise(candidate)
            if key:
                exact.setdefault(key, handle)
                keys.setdefault(key, handle)

    ordered = sorted(keys.items(), key=lambda kv: -len(kv[0]))
    return Registry(sources=sources, _keys=ordered, _exact=exact)


if __name__ == "__main__":
    reg = load_registry()
    for handle, src in sorted(reg.sources.items()):
        mark = "" if src.market_declared else "  ← 未標市場，用預設"
        print(f"{handle:<32} {src.kind:<9} {src.market:<3} {src.name}{mark}")
