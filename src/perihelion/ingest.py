"""Idempotent ingestion pipeline with deterministic dual-channel text embedding."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import ssl
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import httpx
import numpy as np

from perihelion.config import Settings, get_settings
from perihelion.schemas import ChoreographyCard, ExtractedCardPack
from perihelion.store import PerihelionStore

_TOKEN_RE = re.compile(r"[a-z0-9_]+|[\u4e00-\u9fff]+")

# Whisper ASR transcripts frequently output Traditional Chinese; normalize to Simplified
# so utterance_vec aligns deterministically with Simplified Chinese user scripts & hints.
_TRAD_CHARS = (
    "丟並亂亞佈佔併來係倉個們偉側傑備傢傳僅價儀億優兒內兩冊別刪則剛創勁動務勞勢勸匯區卻厲參員唸問單嗎嘗噴嚇"
    "國圍圓圖團執報場塊塗塵壓壞夠夾奮妝婦媽學實審寫寬寶將專對導層屬師帳帶幀幣幫幹幾庫廚廢廳張強彈彙徑從復"
    "恆愛態慣憐憶懇應戰戲戶捨掃採換揮搶擇擊擔據擠擬擴擾攝敗數斷時暫曆書會東桿條業極構槓樂樓標樣機橫檔檢檻"
    "櫥權歐歡歲歷歸殘氣決沒況涼淨淺減測湊湯準溝滾滿漲漸澱瀏為無煙煩熱燈燒營爐爭爾牆狀獎獨獲獻現環產畫異當"
    "疊瘋發盞盡盤眾確碼礎禮種稱積穩穫筆節範篩簡簽籤糾約紅紋純紙級紛細紹終組結絡給絨統綁經維綱網緊線編緩練"
    "縮總織繞繪繼續羅習聖聞聯聰聲職聽脹腦腫腳膠臉臨與興舉舊華萬著蓋薦藍藥蘇蘋蘭處號衝裏補裝裡製複褲見規視"
    "覺覽觀訂計訊訓記設許訴註評詞試詩話該詳認誒誕語誠誤說誰課調請論諾講證識譜譯議護讀變讓貓貝負財貢貨責貴"
    "買費貼資賣質賴賺購賽贊贏趕趨車軍軟軸較載輔輕輛輪輯輸轉辦辭辮辯這連週進遊過達違遙遜遠適選還邊邏醜醫針"
    "鈕銀銷鋪鋼錄錢錯鍵鎖鏈鏡鐘長門閃開閒間閱闆闖關隊階際隨險隱隻雙雜離難雲電靈響頁頂項順預頓領頭頻顆題額"
    "顏願類顯風飛馬駕駛騰驅驗驟體鬆鬧鵬麵麼黃點齊龍"
)
_SIMP_CHARS = (
    "丢并乱亚布占并来系仓个们伟侧杰备家传仅价仪亿优儿内两册别删则刚创劲动务劳势劝汇区却厉参员念问单吗尝喷吓"
    "国围圆图团执报场块涂尘压坏够夹奋妆妇妈学实审写宽宝将专对导层属师帐带帧币帮干几库厨废厅张强弹汇径从复"
    "恒爱态惯怜忆恳应战戏户舍扫采换挥抢择击担据挤拟扩扰摄败数断时暂历书会东杆条业极构杠乐楼标样机横档检槛"
    "橱权欧欢岁历归残气决没况凉净浅减测凑汤准沟滚满涨渐淀浏为无烟烦热灯烧营炉争尔墙状奖独获献现环产画异当"
    "叠疯发盏尽盘众确码础礼种称积稳获笔节范筛简签签纠约红纹纯纸级纷细绍终组结络给绒统绑经维纲网紧线编缓练"
    "缩总织绕绘继续罗习圣闻联聪声职听胀脑肿脚胶脸临与兴举旧华万着盖荐蓝药苏苹兰处号冲里补装里制复裤见规视"
    "觉览观订计讯训记设许诉注评词试诗话该详认诶诞语诚误说谁课调请论诺讲证识谱译议护读变让猫贝负财贡货责贵"
    "买费贴资卖质赖赚购赛赞赢赶趋车军软轴较载辅轻辆轮辑输转办辞辫辩这连周进游过达违遥逊远适选还边逻丑医针"
    "钮银销铺钢录钱错键锁链镜钟长门闪开闲间阅板闯关队阶际随险隐只双杂离难云电灵响页顶项顺预顿领头频颗题额"
    "颜愿类显风飞马驾驶腾驱验骤体松闹鹏面么黄点齐龙"
)
_TRAD_TO_SIMP = str.maketrans(_TRAD_CHARS, _SIMP_CHARS)


def normalize_zh_text(text: str) -> str:
    """Lowercase and normalize Traditional Chinese characters into Simplified Chinese."""
    return text.lower().translate(_TRAD_TO_SIMP)


class TextEmbedder(Protocol):
    """Protocol for pluggable text embedders (local hash embedder or remote API)."""

    @property
    def dim(self) -> int: ...

    def embed(self, text: str) -> list[float]: ...

    def embed_batch(self, texts: Sequence[str]) -> list[list[float]]: ...


class EmbeddingCacheMiss(ValueError):
    """Required query vectors were unavailable in offline mode."""


class HashingTextEmbedder:
    """Deterministic char n-gram feature-hashing embedder (zero external API required)."""

    def __init__(self, dim: int = 64) -> None:
        self._dim = dim

    @property
    def dim(self) -> int:
        return self._dim

    def _extract_features(self, text: str) -> list[str]:
        tokens = _TOKEN_RE.findall(normalize_zh_text(text))
        features: list[str] = []
        for tok in tokens:
            if tok.isascii():
                features.append(f"w:{tok}")
            else:
                # Chinese unigrams + bigrams preserve semantic phrase overlap
                features.extend(f"c1:{ch}" for ch in tok)
                features.extend(f"c2:{tok[i : i + 2]}" for i in range(len(tok) - 1))
        return features

    def embed(self, text: str) -> list[float]:
        vec = np.zeros(self._dim, dtype=np.float32)
        features = self._extract_features(text)
        if not features:
            vec[0] = 1.0
            return vec.tolist()

        for feat in features:
            # Use blake2b instead of built-in hash() to stay deterministic across processes
            digest = hashlib.blake2b(feat.encode(), digest_size=8).digest()
            raw_int = int.from_bytes(digest, "little")
            idx = raw_int % self._dim
            sign = 1.0 if ((raw_int >> 63) & 1) == 0 else -1.0
            weight = 1.5 if feat.startswith(("c2:", "w:")) else 1.0
            vec[idx] += sign * weight

        norm = float(np.linalg.norm(vec))
        if norm > 0.0:
            vec /= norm
        else:
            vec[0] = 1.0
        return vec.tolist()

    def embed_batch(self, texts: Sequence[str]) -> list[list[float]]:
        return [self.embed(t) for t in texts]


class OpenAICompatibleEmbedder:
    """Pooled HTTP embedder for DashScope Qwen (`text-embedding-v4`/`v3`) & OpenAI endpoints."""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1",
        model: str = "text-embedding-v4",
        dim: int = 1024,
        batch_size: int = 10,
        timeout_sec: float = 30.0,
        cache_db_path: Path | None = None,
        cache_only: bool = False,
    ) -> None:
        self._api_key = api_key
        self._endpoint = f"{base_url.rstrip('/')}/embeddings"
        self._model = model
        self._dim = dim
        self._batch_size = max(1, min(batch_size, 64))
        self._timeout_sec = timeout_sec
        self._client = self._new_client()
        self._cache: dict[str, list[float]] = {}
        self._cache_db = cache_db_path
        self._cache_only = cache_only
        if self._cache_db is not None:
            self._init_disk_cache(self._cache_db)

    def _new_client(self) -> httpx.Client:
        return httpx.Client(
            timeout=httpx.Timeout(10.0, connect=5.0),
            limits=httpx.Limits(max_keepalive_connections=0, max_connections=4),
            headers={
                "Authorization": f"Bearer {self._api_key}",
                "Content-Type": "application/json",
            },
        )

    def _init_disk_cache(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS embed_cache (
                    cache_key TEXT PRIMARY KEY,
                    vec_json TEXT NOT NULL
                )
                """
            )

    def _cache_key(self, cleaned: str) -> str:
        raw = f"{self._model}:{self._dim}:{cleaned}".encode()
        return hashlib.sha256(raw).hexdigest()

    def _load_from_disk(self, keys: Sequence[str]) -> dict[str, list[float]]:
        if self._cache_db is None or not keys:
            return {}
        found: dict[str, list[float]] = {}
        with sqlite3.connect(self._cache_db) as conn:
            for i in range(0, len(keys), 200):
                sub = list(keys[i : i + 200])
                ph = ",".join("?" for _ in sub)
                rows = conn.execute(
                    f"SELECT cache_key, vec_json FROM embed_cache WHERE cache_key IN ({ph})",
                    sub,
                ).fetchall()
                for ck, vj in rows:
                    found[str(ck)] = json.loads(str(vj))
        return found

    def _save_to_disk(self, items: Sequence[tuple[str, list[float]]]) -> None:
        if self._cache_db is None or not items:
            return
        with sqlite3.connect(self._cache_db) as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO embed_cache (cache_key, vec_json) VALUES (?, ?)",
                [(ck, json.dumps(vec)) for ck, vec in items],
            )

    @property
    def dim(self) -> int:
        return self._dim

    def _clean(self, text: str) -> str:
        cleaned = normalize_zh_text(text).strip()
        return cleaned[:2000] if cleaned else "空"

    def _request_chunk(self, chunk: list[str]) -> list[list[float]]:
        payload = {
            "model": self._model,
            "input": chunk,
            "dimensions": self._dim,
            "encoding_format": "float",
        }
        last_exc: Exception | None = None
        for attempt in range(5):
            try:
                resp = self._client.post(self._endpoint, json=payload)
                if resp.status_code in (429, 500, 502, 503, 504) and attempt < 4:
                    time.sleep(0.6 * (2**attempt))
                    continue
                resp.raise_for_status()
                body = resp.json()
                items = sorted(body["data"], key=lambda item: int(item["index"]))
                vectors: list[list[float]] = []
                for item in items:
                    arr = np.asarray(item["embedding"], dtype=np.float32)
                    norm = float(np.linalg.norm(arr))
                    if norm > 0.0:
                        arr /= norm
                    vectors.append(arr.tolist())
                return vectors
            except (httpx.HTTPError, ssl.SSLError) as exc:
                last_exc = exc
                # Reset pooled TLS socket when proxy/peer drops an idle keep-alive connection
                self._client.close()
                self._client = self._new_client()
                if attempt < 4:
                    time.sleep(0.6 * (2**attempt))
                else:
                    raise
        raise RuntimeError(f"Embedding 请求失败: {last_exc}")

    def embed_batch(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        cleaned = [self._clean(t) for t in texts]
        unseen = list(dict.fromkeys(c for c in cleaned if c not in self._cache))
        if unseen:
            ck_map = {c: self._cache_key(c) for c in unseen}
            disk_hits = self._load_from_disk(list(ck_map.values()))
            still_missing: list[str] = []
            for c in unseen:
                ck = ck_map[c]
                if ck in disk_hits:
                    self._cache[c] = disk_hits[ck]
                else:
                    still_missing.append(c)

            if self._cache_only and still_missing:
                raise EmbeddingCacheMiss(f"本地 embedding 缓存缺少 {len(still_missing)} 条文本的向量")

            for start in range(0, len(still_missing), self._batch_size):
                chunk = still_missing[start : start + self._batch_size]
                vecs = self._request_chunk(chunk)
                to_persist: list[tuple[str, list[float]]] = []
                for key, vec in zip(chunk, vecs, strict=True):
                    self._cache[key] = vec
                    to_persist.append((ck_map[key], vec))
                self._save_to_disk(to_persist)
        return [self._cache[c] for c in cleaned]

    def embed(self, text: str) -> list[float]:
        return self.embed_batch([text])[0]


def create_embedder(settings: Settings | None = None, *, cache_only: bool = False) -> TextEmbedder:
    """Create the configured cached API embedder, or use local hashing without an API key."""
    cfg = settings or get_settings()
    if cfg.embed_api_key.strip():
        return OpenAICompatibleEmbedder(
            api_key=cfg.embed_api_key.strip(),
            base_url=cfg.embed_base_url,
            model=cfg.embed_model,
            dim=cfg.embed_dim,
            batch_size=cfg.embed_batch_size,
            cache_db_path=cfg.db_path.parent / "embed_cache.db",
            cache_only=cache_only,
        )
    return HashingTextEmbedder(dim=cfg.embed_dim)


@dataclass(frozen=True, slots=True)
class IngestReport:
    files_processed: int
    inserted: int
    skipped: int
    total_cards: int


def build_intent_text(card: ChoreographyCard) -> str:
    """Channel 1: 修辞骨架文本（标题 + 叙事意图 + 标签 + 动作链）。"""
    tags = " ".join(card.tags)
    return f"{card.title} | {card.intent} | {tags} | {card.cue_chain}"


def build_utterance_text(card: ChoreographyCard) -> str:
    """Channel 2: 口播语感文本（原片 ASR 字幕拼接）。"""
    return " ".join(seg.text for seg in card.asr if seg.text)


def compute_content_hash(card: ChoreographyCard) -> str:
    """计算卡片语义内容的确定性 SHA-256 哈希，用于幂等去重。"""
    canonical_json = json.dumps(card.model_dump(mode="json"), sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()


def ingest_pack(
    pack: ExtractedCardPack,
    store: PerihelionStore,
    embedder: TextEmbedder | None = None,
) -> tuple[int, int]:
    """校验并幂等导入内存中的 ExtractedCardPack，返回 (inserted, skipped)。"""
    emb = embedder or HashingTextEmbedder(dim=store.embed_dim)
    cards = pack.materialize_cards()
    pending: list[tuple[ChoreographyCard, str]] = []
    skipped = 0

    for card in cards:
        chash = compute_content_hash(card)
        if store.has_content_hash(chash):
            skipped += 1
        else:
            pending.append((card, chash))

    if not pending:
        return 0, skipped

    intent_vecs = emb.embed_batch([build_intent_text(c) for c, _ in pending])
    utterance_vecs = emb.embed_batch([build_utterance_text(c) for c, _ in pending])

    inserted = 0
    for (card, chash), ivec, uvec in zip(pending, intent_vecs, utterance_vecs, strict=True):
        did_write = store.upsert_card_idempotent(
            card,
            author=pack.source.author,
            content_hash=chash,
            intent_vec=ivec,
            utterance_vec=uvec,
        )
        if did_write:
            inserted += 1
        else:
            skipped += 1
    return inserted, skipped


def ingest_file(
    json_path: Path,
    store: PerihelionStore,
    embedder: TextEmbedder | None = None,
) -> tuple[int, int]:
    """校验并幂等导入单个提取 JSON 文件中的全部卡片，返回 (inserted, skipped)。"""
    raw = json.loads(json_path.read_text(encoding="utf-8"))
    pack = ExtractedCardPack.model_validate(raw)
    return ingest_pack(pack, store, embedder=embedder)


def discover_pack_files(input_path: Path) -> list[Path]:
    """Discover card-pack JSON files from a single file, flat dir, or nested `**/cards.json` tree."""
    if not input_path.is_dir():
        return [input_path]
    found = set(input_path.glob("*.json")) | set(input_path.rglob("cards.json"))
    return sorted(found)


def ingest_path(
    input_path: Path,
    store: PerihelionStore,
    embedder: TextEmbedder | None = None,
) -> IngestReport:
    """Ingest a single JSON file, flat *.json dir, or nested **/cards.json library."""
    files = discover_pack_files(input_path)
    total_inserted = 0
    total_skipped = 0
    for file_path in files:
        ins, skp = ingest_file(file_path, store, embedder=embedder)
        total_inserted += ins
        total_skipped += skp
    return IngestReport(
        files_processed=len(files),
        inserted=total_inserted,
        skipped=total_skipped,
        total_cards=store.count_cards(),
    )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Ingest extracted motion card JSON files.")
    parser.add_argument("--input", type=Path, help="JSON file or directory of JSON files.")
    parser.add_argument("--db", type=Path, help="Optional override for SQLite database path.")
    args = parser.parse_args(argv)

    cfg = get_settings()
    source_path = args.input or cfg.samples_dir
    db_path = args.db or cfg.db_path

    embedder = create_embedder(cfg)
    store = PerihelionStore(db_path=db_path, embed_dim=embedder.dim)
    report = ingest_path(source_path, store, embedder=embedder)
    print(
        f"Ingest complete: files={report.files_processed}, "
        f"inserted={report.inserted}, skipped={report.skipped}, total={report.total_cards}"
    )


if __name__ == "__main__":
    main()
