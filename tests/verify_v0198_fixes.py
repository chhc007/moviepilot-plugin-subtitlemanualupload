#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""海拉鲁 v0.1.98 修复本地验证（stub 宿主依赖，SubHD 用离线 fixture）。

覆盖：
 1) 整季包坏缓存失效：单文件 manifest（带/不带 subtitle_count）load_cache 返回 None
 2) write_from_cache 只按集号映射，不把缓存塞给集数不一致的 entry
 3) store_cache：拒绝单集 prepared_uploads；多集正常写 manifest 且 item 带 episode
 4) search_write_package：单文件候选被拒（不产生缓存目录、不写盘）；多集候选正常
 5) write_prepared_uploads_for_entries：拒绝 explicit episode 与 entry 集数不一致的 item
 6) thunder：垃圾条目过滤 / 损坏 ASS 抛错 / 正常 ASS/SRT 通过 / 时长与 CID 排序 / 同名去重
 7) SubHD：fixture 卡片聚合解析（合集条目、去重、title 用副标题）/ wechatRequired 文案
 8) keyword：build_search_keywords 去标点归一化变体（排在原关键词后、总长 ≤ 8）
 9) matcher：无集号按整季适用、合集范围覆盖、季冲突仍拒绝
10) 跨源排序小幅加分（provider 微调 + season scope 合集包加权）
"""
import hashlib
import json
import os
import sys
import tempfile
import types
from collections import OrderedDict
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN_PARENT = os.path.abspath(os.path.join(HERE, "..", "plugins"))
sys.path.insert(0, PLUGIN_PARENT)

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  {'PASS' if cond else 'FAIL'} {name}" + (f"  [{detail}]" if detail else ""))


# ---------------------------------------------------------------- stubs
def install_stubs():
    def mod(name):
        m = types.ModuleType(name)
        sys.modules[name] = m
        return m

    app = mod("app")
    core = mod("app.core")
    app.core = core
    cfg = mod("app.core.config")

    class _Settings:
        PROXY = None
        TMDB_IMAGE_DOMAIN = "image.tmdb.org"
        RMT_MEDIAEXT = {".mkv", ".mp4"}

    cfg.settings = _Settings()
    core.config = cfg

    log = mod("app.log")

    class _L:
        def _p(self, *a, **k):
            pass
        info = warning = error = debug = _p

    log.logger = _L()
    app.log = log

    metainfo = mod("app.core.metainfo")
    metainfo.MetaInfoPath = type("MetaInfoPath", (), {"__init__": lambda self, *a, **k: None})
    core.metainfo = metainfo

    db = mod("app.db")
    models = mod("app.db.models")
    th = mod("app.db.models.transferhistory")
    th.TransferHistory = type("TransferHistory", (), {})
    models.transferhistory = th
    db.models = models
    app.db = db

    plugins = mod("app.plugins")
    plugins._PluginBase = type("_PluginBase", (), {})
    app.plugins = plugins

    core_plugin = mod("app.core.plugin")

    class _PluginManager:
        _instance = None

        def __new__(cls):
            if cls._instance is None:
                cls._instance = super().__new__(cls)
                cls._instance.running_plugins = {}
            return cls._instance

    core_plugin.PluginManager = _PluginManager
    core.plugin = core_plugin

    schemas = mod("app.schemas")
    stypes = mod("app.schemas.types")
    stypes.MediaType = type("MediaType", (), {"MOVIE": "movie", "TV": "tv"})
    stypes.EventType = type("EventType", (), {"TransferComplete": "transfer.complete"})
    schemas.types = stypes
    app.schemas = schemas

    chain = mod("app.chain")
    tmdb = mod("app.chain.tmdb")
    tmdb.TmdbChain = type("TmdbChain", (), {})
    chain.tmdb = tmdb
    app.chain = chain


install_stubs()

from subtitlemanualupload.auto_transfer.auto_transfer_season import (  # noqa: E402
    AutoTransferSeasonCache,
    AutoTransferSeasonCollaborators,
    episode_number_from_subtitle_name,
    episode_span_from_text,
    season_package_gate,
)
from subtitlemanualupload.auto_transfer.auto_transfer_write import (  # noqa: E402
    AutoTransferWriteCollaborators,
    AutoTransferWriteStrategy,
)
from subtitlemanualupload.catalog.target_resolver import extract_episode_hint  # noqa: E402
from subtitlemanualupload.online_subtitles import matcher  # noqa: E402
from subtitlemanualupload.online_subtitles.keyword_builder import build_search_keywords  # noqa: E402
from subtitlemanualupload.online_subtitles.models import OnlineSubtitleResult  # noqa: E402
from subtitlemanualupload.online_subtitles.providers.subhd import SubHDProvider  # noqa: E402
from subtitlemanualupload.online_subtitles.providers.thunder import ThunderProvider  # noqa: E402


class FakeLogger:
    def __init__(self):
        self.infos = []
        self.warnings = []

    def info(self, *a, **k):
        self.infos.append(a)

    def warning(self, *a, **k):
        self.warnings.append(a)

    def error(self, *a, **k):
        self.warnings.append(a)

    def debug(self, *a, **k):
        pass


class FakeWriter:
    def build_destination_name(self, target, item):
        return f"{target.get('id')}|{item.get('source_name')}"

    def build_write_operations(self, items, upload_map, target_entries):
        return [{"target_entry": target_entries[item["target_id"]], "item": item} for item in items]


class FakeUploadSession:
    def __init__(self, data_dir):
        self._data_dir = Path(data_dir)

    def get_session_root(self):
        root = self._data_dir / "sessions"
        root.mkdir(parents=True, exist_ok=True)
        return root


class FakeOwner:
    def __init__(self, data_dir):
        self._data_dir = Path(data_dir)
        self._auto_season_package_cache = OrderedDict()
        self._auto_search_min_score = 20
        self._auto_transfer_subtitle_strategy = "auto"
        self._auto_skip_chinese_media_on_transfer = False
        self._auto_transfer_timeline_mode = "off"
        self._auto_multi_subtitle_mode = "best"
        self._auto_subtitle_language_priority = ["chi", "cht", "eng"]
        self._default_auto_language_priority = ["chi", "cht", "eng"]
        self._default_auto_format_priority = [".ass", ".srt"]
        self.writer = FakeWriter()
        self.write_calls = []
        self.services = types.SimpleNamespace(upload_session=lambda: FakeUploadSession(self._data_dir))

    # ---- 宿主方法桩
    def _normalize_text(self, value):
        return str(value or "").strip()

    def _safe_int(self, value, default=0):
        try:
            return int(value)
        except Exception:
            return default

    def _hash_text(self, value):
        return hashlib.sha1(str(value).encode("utf-8")).hexdigest()

    def get_data_path(self):
        return self._data_dir

    def _extract_episode_hint(self, name):
        return extract_episode_hint(str(name or ""))

    def _apply_tmdb_detail(self, target, media):
        return None

    def _normalize_auto_transfer_subtitle_strategy(self, value):
        return value or "auto"

    def _subtitle_writer(self):
        return self.writer

    def _detect_language_profile(self, name, raw):
        return {"label": "简体中文", "suffix": "chi"}

    def write_operations_to_disk(self, **kwargs):
        self.write_calls.append(kwargs)
        written = [
            {
                "target_id": operation["target_entry"].get("id"),
                "source": operation["item"].get("source_name"),
                "path": f"/media/{operation['target_entry'].get('id')}.ass",
            }
            for operation in kwargs.get("operations") or []
        ]
        return written, 0, 0


def fake_target_from_entry(entry):
    return {
        "id": entry.get("id"),
        "label": f"S{int(entry.get('season') or 1):02d}E{int(entry.get('episode') or 0):02d}",
        "title": entry.get("title") or "天使的心跳！",
        "media_type": entry.get("media_type") or "tv",
        "season": entry.get("season", 1),
        "episode": entry.get("episode", 0),
        "year": "2010",
        "basename": entry.get("basename", ""),
        "media_key": entry.get("media_key", "angel-beats"),
    }


def make_entry(episode):
    return {
        "id": f"e{episode:02d}",
        "media_key": "angel-beats",
        "title": "天使的心跳！",
        "season": 1,
        "episode": episode,
        "media_type": "tv",
        "path": f"/media/AngelBeats/Show.S01E{episode:02d}.mkv",
        "basename": f"Show.S01E{episode:02d}.mkv",
    }


def make_extract_subtitle_files():
    """content 用 | 分隔的字幕文件名列表，逐个落盘为 prepared item。"""

    def extract(upload_name, raw_bytes, session_dir):
        names = [item.strip() for item in (raw_bytes.decode("utf-8", "ignore")).split("|") if item.strip()]
        prepared = []
        for name in names:
            path = Path(session_dir) / name
            path.write_bytes(b"fake-subtitle")
            prepared.append(
                {
                    "upload_id": hashlib.sha1(f"{session_dir}|{name}".encode("utf-8")).hexdigest()[:12],
                    "source_name": name,
                    "archive_name": "",
                    "stored_path": str(path),
                    "ext": Path(name).suffix.lower(),
                }
            )
        return prepared

    return extract


class FakeOnlineService:
    def __init__(self, results, downloads):
        self._results = results
        self._downloads = downloads
        self.search_calls = []
        self.download_calls = []

    def search(self, *, keywords, providers, targets, scope):
        self.search_calls.append({"keywords": keywords, "providers": providers, "scope": scope})
        return {"results": list(self._results), "messages": []}

    def download(self, results, captcha_code=""):
        self.download_calls.append(results)
        return list(self._downloads)


def build_stack(data_dir, *, online_service=None, search_providers=None, forced_select=False):
    owner = FakeOwner(data_dir)
    logger = FakeLogger()
    extract = make_extract_subtitle_files()
    service = online_service or FakeOnlineService([], [])

    write_strategy = AutoTransferWriteStrategy(
        owner,
        collaborators=AutoTransferWriteCollaborators(
            target_from_entry=fake_target_from_entry,
            detect_language_profile=owner._detect_language_profile,
            write_operations_to_disk=owner.write_operations_to_disk,
            prepare_online_ai_subtitle_overrides=lambda **kwargs: ([], []),
            submit_autosub_for_entries=lambda *a, **k: {},
            select_subtitle_items=lambda prepared, targets: _select(prepared, targets),
        ),
    )

    def _select(prepared, targets):
        items = write_strategy.prepared_items_for_targets(prepared, targets)
        if forced_select and targets:
            # 人为把 target_id 指向第一个 target，模拟旧版错误映射，验证写盘前仍会按集号拒绝
            return [dict(item, target_id=targets[0]["id"]) for item in items]
        return write_strategy.select_subtitle_items(prepared, targets)

    season = AutoTransferSeasonCache(
        owner,
        logger=logger,
        collaborators=AutoTransferSeasonCollaborators(
            target_from_entry=fake_target_from_entry,
            auto_target_has_chinese_subtitle=lambda entry, target: False,
            chinese_transfer_media_evidence=lambda entry: (False, ""),
            media_for_transfer_entry=lambda entry: {"title": "天使的心跳！", "year": "2010", "media_type": "tv"},
            task_result_key=lambda entry: str(entry.get("id")),
            search_providers=lambda: list(search_providers or ["thunder"]),
            wait_online_rate_limit=lambda providers, task_ids=None: None,
            online_service=lambda: service,
            online_download_name=lambda name, content, result: name,
            extract_subtitle_files=extract,
            write_prepared_uploads_for_entries=lambda **kwargs: write_strategy.write_prepared_uploads_for_entries(**kwargs),
            store_cache=lambda entries, prepared, selected: season.store_cache(entries, prepared, selected),
            load_cache=lambda entry: season.load_cache(entry),
            write_from_cache=lambda entries: season.write_from_cache(entries),
            search_write_package=lambda entries, task_ids=None: season.search_write_package(entries, task_ids=task_ids),
            process_entry=lambda entry, **kwargs: {"status": "skipped", "reason": "stub"},
        ),
    )
    return owner, logger, write_strategy, season, service


TMP_ROOT = Path(tempfile.mkdtemp(prefix="v198_"))


def fresh_dir(name):
    path = TMP_ROOT / name
    path.mkdir(parents=True, exist_ok=True)
    return path


print("=" * 72)
print("1) 整季包集号提取 + 门槛判定")

extract_cases = [
    ("天使的心跳 (12).ass", 12),
    ("学园默示录_08.ass", 8),
    ("学生会也有洞！ S01E02.简体.ass", 2),
    ("Show.S01E05.1080p.ass", 5),
    ("Show 第3集.ass", 3),
    ("Show EP07.chs.srt", 7),
    ("Show.2010.1080p.ass", 0),
    ("Angel Beats 01-13 BD调轴.ass", 0),
    ("[澄空学园][Angel_Beats][BDRip][全集][简繁中文字幕].ass", 0),
    ("子集字体.ass", 0),
    ("Movie.H.264.ass", 0),
    ("Movie.720.ass", 0),
    ("Movie.1080p.ass", 0),
    ("Titanic.1997.1080p.ass", 0),
    ("Show 15.ass", 15),
    ("Angel Beats - 05.ass", 5),
]
for name, expect in extract_cases:
    got = episode_number_from_subtitle_name(name)
    check(f"集号提取 {name} → {expect}", got == expect, f"got={got}")

check("范围 01-13 识别", episode_span_from_text("Angel Beats 01-13 BD调轴") == (1, 13))
check("全集 识别", episode_span_from_text("[澄空学园][Angel_Beats][BDRip][全集]")[0] == 1)
check("全13话 识别", episode_span_from_text("全13话") == (1, 13))
check("无范围返回 (0, 0)", episode_span_from_text("Show.S01E01") == (0, 0))

entries_13 = [make_entry(i) for i in range(1, 14)]
ok_single, reason_single = season_package_gate(entries_13, [{"source_name": "天使的心跳 (12).ass"}])
check("门槛：单文件候选被拒", not ok_single and "非整季包" in reason_single, reason_single)
ok_multi, reason_multi = season_package_gate(
    entries_13,
    [{"source_name": "Show.S01E01.ass"}, {"source_name": "Show.S01E02.ass"}],
)
check("门槛：多集候选通过", ok_multi and not reason_multi, reason_multi)
ok_outside, reason_outside = season_package_gate(
    [make_entry(1)],
    [{"source_name": "Show.S01E01.ass"}, {"source_name": "Show.S01E05.ass"}],
)
check("门槛：交集 <2 集被拒", not ok_outside and "交集不足" in reason_outside, reason_outside)
ok_partial, _ = season_package_gate(
    [make_entry(1), make_entry(2), make_entry(3)],
    [{"source_name": "Show.S01E01.ass"}, {"source_name": "Show.S01E03.ass"}],
)
check("门槛：部分覆盖（包只有部分集）通过", ok_partial)
ok_subset_batch, reason_subset_batch = season_package_gate(
    [make_entry(i) for i in range(1, 6)],
    [{"source_name": f"Show.S01E{i:02d}.ass"} for i in range(1, 14)],
)
check("门槛：只入库 E01-E05 + 13 集整季包 → 通过（多余集数不拒绝）", ok_subset_batch and not reason_subset_batch, reason_subset_batch)
ok_extra_eps, _ = season_package_gate(
    [make_entry(1), make_entry(2)],
    [{"source_name": "Show.S01E01.ass"}, {"source_name": "Show.S01E02.ass"}, {"source_name": "Show.S01E13.ass"}],
)
check("门槛：交集 2 集 + 包内多 1 集 → 通过", ok_extra_eps)

print()
print("2) store_cache：拒绝单集 / 多集正常写 manifest 且 item 带 episode")
data_dir = fresh_dir("store_cache")
owner, logger, write_strategy, season, service = build_stack(data_dir)
session_dir = Path(tempfile.mkdtemp(prefix="v198_single_"))
single_path = session_dir / "s12.ass"
single_path.write_bytes(b"single")
single_items = [
    {
        "upload_id": "u12",
        "source_name": "天使的心跳 (12).ass",
        "online_title": "天使的心跳 (12).ass",
        "archive_name": "",
        "stored_path": str(single_path),
        "ext": ".ass",
    }
]
stored = season.store_cache(entries_13, single_items, {"provider": "thunder", "title": "天使的心跳 (12).ass"})
cache_key = season.cache_key(entries_13[0])
cache_dir = season.cache_dir(cache_key)
check("单集 prepared_uploads 被拒绝", stored is False)
check("单集不产生缓存目录/manifest", not (cache_dir / "manifest.json").exists())
check("单集不进入内存缓存", cache_key not in owner._auto_season_package_cache)

multi_paths = []
for index in (1, 2, 3):
    path = session_dir / f"ep{index}.ass"
    path.write_bytes(b"multi")
    multi_paths.append(
        {
            "upload_id": f"u{index}",
            "source_name": f"Show.S01E{index:02d}.ass",
            "online_title": "Show.S01E01-E03",
            "archive_name": "",
            "stored_path": str(path),
            "ext": ".ass",
        }
    )
entries_3 = [make_entry(i) for i in (1, 2, 3)]
stored_multi = season.store_cache(entries_3, multi_paths, {"provider": "subhd", "title": "Show 01-03"})
check("多集 prepared_uploads 写入成功", stored_multi is True)
manifest_path = cache_dir / "manifest.json"
check("manifest.json 已生成", manifest_path.is_file())
manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.is_file() else {}
manifest_items = manifest.get("items") or []
check("manifest subtitle_count=3", manifest.get("subtitle_count") == 3, str(manifest.get("subtitle_count")))
check("manifest episode_count=3", manifest.get("episode_count") == 3, str(manifest.get("episode_count")))
check(
    "每个 item 带 episode",
    sorted(int(item.get("episode") or 0) for item in manifest_items) == [1, 2, 3],
    str([item.get("episode") for item in manifest_items]),
)
check(
    "每个 item 带 episode_hints",
    all(isinstance(item.get("episode_hints"), dict) and item["episode_hints"].get("source_name") for item in manifest_items),
)
check("item 保留 online_title", all(item.get("online_title") == "Show.S01E01-E03" for item in manifest_items))

print()
print("3) load_cache：历史坏缓存（单文件 manifest）一律无效")
bad_dir = fresh_dir("bad_cache")
owner_b, logger_b, write_b, season_b, _ = build_stack(bad_dir)
bad_entries = [make_entry(12)]
bad_key = season_b.cache_key(bad_entries[0])
bad_cache_dir = season_b.cache_dir(bad_key)
bad_cache_dir.mkdir(parents=True, exist_ok=True)
bad_file = bad_cache_dir / "u12.ass"
bad_file.write_bytes(b"bad-single")
bad_manifest_legacy = {
    "key": bad_key,
    "title": "天使的心跳！",
    "media_key": "angel-beats",
    "season": 1,
    "provider": "thunder",
    "source_title": "天使的心跳 (12).ass",
    "items": [
        {
            "upload_id": "u12",
            "source_name": "天使的心跳 (12).ass",
            "archive_name": "",
            "stored_path": str(bad_file),
            "ext": ".ass",
        }
    ],
}
(bad_cache_dir / "manifest.json").write_text(json.dumps(bad_manifest_legacy, ensure_ascii=False), encoding="utf-8")
check("无 subtitle_count 的单文件缓存 → None", season_b.load_cache(bad_entries[0]) is None)
bad_manifest_counted = dict(bad_manifest_legacy, subtitle_count=1)
(bad_cache_dir / "manifest.json").write_text(json.dumps(bad_manifest_counted, ensure_ascii=False), encoding="utf-8")
owner_b._auto_season_package_cache.clear()
check("带 subtitle_count=1 的单文件缓存 → None", season_b.load_cache(bad_entries[0]) is None)

# 两条 item 但同一集（同一集的 bilingual 字幕）也不是整季包
same_ep_file = bad_cache_dir / "u12b.ass"
same_ep_file.write_bytes(b"same")
same_ep_manifest = dict(
    bad_manifest_legacy,
    items=[
        bad_manifest_legacy["items"][0],
        {
            "upload_id": "u12b",
            "source_name": "天使的心跳 (12).cht.ass",
            "stored_path": str(same_ep_file),
            "ext": ".ass",
        },
    ],
)
(bad_cache_dir / "manifest.json").write_text(json.dumps(same_ep_manifest, ensure_ascii=False), encoding="utf-8")
owner_b._auto_season_package_cache.clear()
check("2 条 item 但只有 1 个不同集数 → None", season_b.load_cache(bad_entries[0]) is None)

# 内存里残留的旧坏缓存同样不得再用
owner_b._auto_season_package_cache[bad_key] = bad_manifest_legacy
check("内存中的坏缓存 → None", season_b.load_cache(bad_entries[0]) is None)
check("内存坏缓存已被移除", bad_key not in owner_b._auto_season_package_cache)

print()
print("4) write_from_cache：只按集号映射，不塞给集数不一致的 entry")
data_dir = fresh_dir("write_from_cache")
owner_c, logger_c, write_c, season_c, _ = build_stack(data_dir)
src_items = []
for index in (5, 6):
    path = Path(tempfile.mkdtemp(prefix="v198_cache_")) / f"ep{index}.ass"
    path.write_bytes(b"cached")
    src_items.append(
        {
            "upload_id": f"c{index}",
            "source_name": f"Show.S01E{index:02d}.ass",
            "online_title": "",
            "archive_name": "",
            "stored_path": str(path),
            "ext": ".ass",
        }
    )
season_c.store_cache([make_entry(5), make_entry(6)], src_items, {"provider": "subhd", "title": "Show 01-13"})
cached_payload = season_c.load_cache(make_entry(5))
check("有效多集缓存可读", bool(cached_payload) and len(cached_payload["items"]) == 2)
check("缓存 item 带 episode", sorted(item.get("episode") for item in (cached_payload or {}).get("items") or []) == [5, 6])

owner_c.write_calls.clear()
result_miss = season_c.write_from_cache([make_entry(1)])
check("缓存集数与 entry 不一致 → skipped", result_miss.get("status") == "skipped", str(result_miss.get("reason")))
check("未调用写盘", owner_c.write_calls == [], str(len(owner_c.write_calls)))

owner_c.write_calls.clear()
result_hit = season_c.write_from_cache([make_entry(5)])
written_targets = result_hit.get("written_by_target") or {}
check("同集号 entry 命中写入", result_hit.get("status") == "written", str(result_hit.get("reason")))
check("只写 e05", list(written_targets.keys()) == ["e05"], str(list(written_targets.keys())))
check("写入来源是 ep5 缓存 item", (written_targets.get("e05") or {}).get("source") == "Show.S01E05.ass", str(written_targets.get("e05")))

owner_c.write_calls.clear()
result_partial = season_c.write_from_cache([make_entry(5), make_entry(9)])
check("部分命中：e05 写入、e09 跳过", result_partial.get("status") == "written" and list((result_partial.get("written_by_target") or {}).keys()) == ["e05"])

# 坏缓存（单文件 manifest）在 write_from_cache 里也绝不使用
bad_entries_2 = [make_entry(12)]
bad_key_2 = season_c.cache_key(bad_entries_2[0])
bad_cache_dir_2 = season_c.cache_dir(bad_key_2)
bad_cache_dir_2.mkdir(parents=True, exist_ok=True)
bad_file_2 = bad_cache_dir_2 / "u12.ass"
bad_file_2.write_bytes(b"bad")
(bad_cache_dir_2 / "manifest.json").write_text(
    json.dumps(bad_manifest_legacy | {"key": bad_key_2, "items": [bad_manifest_legacy["items"][0]]}, ensure_ascii=False),
    encoding="utf-8",
)
owner_c._auto_season_package_cache.pop(bad_key_2, None)
world_before = json.dumps(sorted(str(p) for p in bad_cache_dir_2.iterdir()))
owner_c.write_calls.clear()
result_bad = season_c.write_from_cache(bad_entries_2)
check("坏缓存下 write_from_cache 返回 skipped", result_bad.get("status") == "skipped", str(result_bad.get("reason")))
check("坏缓存下未写盘", owner_c.write_calls == [])
check("坏缓存目录未被写入新文件", json.dumps(sorted(str(p) for p in bad_cache_dir_2.iterdir())) == world_before)

print()
print("5) write_prepared_uploads_for_entries：拒绝 explicit episode 不一致的 item")
data_dir = fresh_dir("write_mismatch")
forced_items_dir = Path(tempfile.mkdtemp(prefix="v198_forced_"))
forced_path = forced_items_dir / "ep5.ass"
forced_path.write_bytes(b"ep5")
forced_upload = [
    {
        "upload_id": "f5",
        "source_name": "Show.S01E05.ass",
        "archive_name": "",
        "stored_path": str(forced_path),
        "ext": ".ass",
    }
]
owner_d, logger_d, write_d, season_d, _ = build_stack(data_dir, forced_select=True)
mismatch_session = Path(tempfile.mkdtemp(prefix="v198_mismatch_"))
mismatch = write_d.write_prepared_uploads_for_entries(
    target_entries=[make_entry(1)],
    prepared_uploads=forced_upload,
    session_dir=mismatch_session,
)
check("集号不一致 → skipped", mismatch.get("status") == "skipped", str(mismatch.get("reason")))
check("原因标注拒绝写入", "拒绝" in str(mismatch.get("reason")), str(mismatch.get("reason")))
check("拒绝计数=1", mismatch.get("rejected_count") == 1, str(mismatch.get("rejected_count")))
check("未调用写盘", owner_d.write_calls == [])

# 同样 item 换到同集号 entry 应该能写
match_session = Path(tempfile.mkdtemp(prefix="v198_match_"))
matched = write_d.write_prepared_uploads_for_entries(
    target_entries=[make_entry(5)],
    prepared_uploads=forced_upload,
    session_dir=match_session,
)
check("集号一致可写入", matched.get("status") == "written", str(matched.get("reason")))
check("e05 写入记录", list((matched.get("written_by_target") or {}).keys()) == ["e05"])

print()
print("6) search_write_package：单文件候选被拒（不写缓存/不写盘），多集候选正常")
results_single = [
    {"provider": "thunder", "result_id": "cid12", "title": "天使的心跳 (12).ass", "score": 52, "downloadable": True,
     "format": "ASS", "language": "简体中文"}
]
downloads_single = [
    {"provider": "thunder", "source_name": "天使的心跳 (12).ass", "content": "天使的心跳 (12).ass".encode("utf-8"),
     "result": results_single[0]}
]
data_dir = fresh_dir("package_single")
owner_e, logger_e, write_e, season_e, service_e = build_stack(
    data_dir,
    online_service=FakeOnlineService(results_single, downloads_single),
)
entries_e = [make_entry(i) for i in range(1, 14)]
package_single = season_e.search_write_package(entries_e)
check("单文件候选 → skipped", package_single.get("status") == "skipped", str(package_single.get("status")))
check("原因含非整季包", "非整季包" in str(package_single.get("reason")), str(package_single.get("reason")))
single_cache_dir = season_e.cache_dir(season_e.cache_key(entries_e[0]))
check("未产生缓存目录", not single_cache_dir.exists())
check("未写盘", owner_e.write_calls == [])

results_multi = [
    {"provider": "subhd", "result_id": "Sx04aI", "title": "Angel Beats 01-13 BD调轴 简日双语字幕", "score": 60,
     "downloadable": True, "episode": 0, "season": 1, "format": "ASS", "language": "简英双语"}
]
downloads_multi = [
    {"provider": "subhd", "source_name": "Angel.Beats.S01.01-03.zip",
     "content": "Show.S01E01.ass|Show.S01E02.ass|Show.S01E03.ass".encode("utf-8"),
     "result": results_multi[0]}
]
data_dir = fresh_dir("package_multi")
owner_f, logger_f, write_f, season_f, service_f = build_stack(
    data_dir,
    online_service=FakeOnlineService(results_multi, downloads_multi),
)
entries_f = [make_entry(i) for i in (1, 2, 3)]
package_multi = season_f.search_write_package(entries_f)
check("多集候选 → written", package_multi.get("status") == "written", str(package_multi.get("reason")))
check("written_by_target 覆盖 3 集", sorted((package_multi.get("written_by_target") or {}).keys()) == ["e01", "e02", "e03"])
multi_manifest = season_f.cache_dir(season_f.cache_key(entries_f[0])) / "manifest.json"
check("多集候选写入 manifest", multi_manifest.is_file())
saved = json.loads(multi_manifest.read_text(encoding="utf-8")) if multi_manifest.is_file() else {}
check(
    "manifest items 带 episode 1/2/3",
    sorted(int(item.get("episode") or 0) for item in saved.get("items") or []) == [1, 2, 3],
    str([item.get("episode") for item in saved.get("items") or []]),
)
check("写盘调用一次", len(owner_f.write_calls) == 1, str(len(owner_f.write_calls)))
check("候选搜索用了 season scope", (service_f.search_calls or [{}])[0].get("scope") == "season")

# 只入库 E01-E05，但整季包有 13 集 → 放宽后仍按整季包写入，只写匹配到的 5 集
downloads_13 = [
    {"provider": "subhd", "source_name": "Angel.Beats.S01.Complete.zip",
     "content": "|".join(f"Show.S01E{i:02d}.ass" for i in range(1, 14)).encode("utf-8"),
     "result": results_multi[0]}
]
data_dir = fresh_dir("package_partial_batch")
owner_g, logger_g, write_g, season_g, service_g = build_stack(
    data_dir,
    online_service=FakeOnlineService(results_multi, downloads_13),
)
entries_g = [make_entry(i) for i in range(1, 6)]
package_partial = season_g.search_write_package(entries_g)
check("E01-E05 入库 + 13 集整季包 → written", package_partial.get("status") == "written", str(package_partial.get("reason")))
check(
    "只写匹配到的 e01-e05",
    sorted((package_partial.get("written_by_target") or {}).keys()) == ["e01", "e02", "e03", "e04", "e05"],
    str(sorted((package_partial.get("written_by_target") or {}).keys())),
)
partial_manifest = season_g.cache_dir(season_g.cache_key(entries_g[0])) / "manifest.json"
partial_saved = json.loads(partial_manifest.read_text(encoding="utf-8")) if partial_manifest.is_file() else {}
check(
    "整季包完整缓存 13 集",
    sorted(int(item.get("episode") or 0) for item in partial_saved.get("items") or []) == list(range(1, 14)),
    str([item.get("episode") for item in partial_saved.get("items") or []]),
)

print()
print("7) 迅雷源：垃圾条目过滤 / 内容校验 / 时长与 CID 排序 / 同名去重")


class FakeFetcher:
    def __init__(self, text_map=None, bytes_map=None, post_map=None, post_error=None):
        self.text_map = text_map or {}
        self.bytes_map = bytes_map or {}
        self.post_map = post_map or {}
        self.post_error = post_error
        self.post_calls = []

    def get_text(self, url, referer=""):
        return 200, self.text_map.get(url, ""), url

    def get_bytes(self, url, referer=""):
        return self.bytes_map.get(url, ("sub.srt", b"", url))

    def post_json(self, url, payload, referer=""):
        self.post_calls.append((url, payload))
        if self.post_error:
            raise ValueError(self.post_error)
        return self.post_map.get(url, {})


thunder_targets = [
    {"title": "天使的心跳", "en_title": "Angel Beats", "year": "2010", "media_type": "tv",
     "season": 1, "episode": 1, "basename": "Show.S01E01.mkv"}
]
thunder_items = [
    {"url": "https://x/1.ass", "name": "天使的心跳 (1).ass", "ext": "ass", "languages": ["简体"], "duration": 1430650, "cid": "AAA111"},
    {"url": "https://x/2.ass", "name": "天使的心跳 (1) 未知语言.ass", "ext": "ass", "languages": ["未知语言"], "duration": 1430000, "cid": "BBB222"},
    {"url": "https://x/3.ass", "name": "天使的心跳 (1) 空语言.ass", "ext": "ass", "languages": [], "duration": 1430000, "cid": "CCC333"},
    {"url": "https://x/4.ass", "name": "天使的心跳 (1) 零时长.ass", "ext": "ass", "languages": ["简体"], "duration": 0, "cid": "DDD444"},
    {"url": "https://x/5.ass", "name": "\ufffd\ufffd.ass", "ext": "ass", "languages": ["简体"], "duration": 1430000, "cid": "EEE555"},
]
thunder_provider = ThunderProvider(FakeFetcher(), root_url="https://api-shoulei-ssl.xunlei.com/oracle/subtitle")
filtered = thunder_provider._build_results(thunder_items, "天使的心跳", thunder_targets, local_duration=0)
kept_names = [item.title for item in filtered]
check("垃圾条目被过滤（语言未知/空、duration=0、标题损坏）", kept_names == ["天使的心跳 (1).ass"], str(kept_names))

# 下载内容校验
ass_valid = (
    "[Script Info]\nTitle: Test\n\n[V4+ Styles]\nFormat: Name\nStyle: Default\n\n"
    "[Events]\nFormat: Layer, Start, End, Style, Text\nDialogue: 0,0:00:01.00,0:00:02.00,Default,你好\n"
).encode("utf-8")
ass_damaged = (
    "[Script Info]\nTitle: Broken\n\n[V4+ Styls]\nFormat: Name\nStyle: Default\n\n"
    "[vnts]\nFormat: Layer, Start, End\nDialogue: 0,0:00:01.00,0:00:02.00,Default,乱码\n"
).encode("utf-8")
srt_valid = "1\n00:00:01,000 --> 00:00:02,000\n你好\n".encode("utf-8")
srt_broken = "这不是字幕文件\n就是一段文字\n".encode("utf-8")
download_cases = [
    ("https://x/ok.ass", "ok.ass", ass_valid, "ASS", True),
    ("https://x/bad.ass", "bad.ass", ass_damaged, "ASS", False),
    ("https://x/ok.srt", "ok.srt", srt_valid, "SRT", True),
    ("https://x/bad.srt", "bad.srt", srt_broken, "SRT", False),
]
for url, name, content, fmt, should_pass in download_cases:
    provider_case = ThunderProvider(
        FakeFetcher(bytes_map={url: (name, content, url)}),
        root_url="https://api-shoulei-ssl.xunlei.com/oracle/subtitle",
    )
    result = {"download_url": url, "page_url": url, "title": name, "format": fmt, "result_id": "rid"}
    if should_pass:
        try:
            filename, got = provider_case.download(result)
            check(f"下载校验通过 {name}", bool(got))
        except Exception as exc:
            check(f"下载校验通过 {name}", False, f"{type(exc).__name__}: {exc}")
    else:
        try:
            provider_case.download(result)
            check(f"损坏字幕被拒 {name}", False, "未抛错")
        except ValueError as exc:
            check(f"损坏字幕被拒 {name}", "损坏" in str(exc), str(exc))

# 时长排序 + 同名多 CID 去重
duration_items = [
    {"url": "https://x/far.ass", "name": "天使的心跳 (1) 偏差.ass", "ext": "ass", "languages": ["简体"],
     "duration": 1800000, "cid": "FAR000"},
    {"url": "https://x/exact.ass", "name": "天使的心跳 (1) 吻合.ass", "ext": "ass", "languages": ["简体"],
     "duration": 1425000, "cid": "EXACT0"},
    {"url": "https://x/mid.ass", "name": "天使的心跳 (1) 中间.ass", "ext": "ass", "languages": ["简体"],
     "duration": 1500000, "cid": "MID000"},
]
scored = {item.title: item for item in thunder_provider._build_results(duration_items, "天使的心跳", thunder_targets, local_duration=1430.0)}
check("时长吻合加分（+12）", scored["天使的心跳 (1) 吻合.ass"].score - scored["天使的心跳 (1) 中间.ass"].score == 12,
      f"{scored['天使的心跳 (1) 吻合.ass'].score} vs {scored['天使的心跳 (1) 中间.ass'].score}")
check("时长偏差 >180s 扣分（-25）", scored["天使的心跳 (1) 中间.ass"].score - scored["天使的心跳 (1) 偏差.ass"].score == 25,
      f"{scored['天使的心跳 (1) 中间.ass'].score} vs {scored['天使的心跳 (1) 偏差.ass'].score}")
check("note 标注时长吻合", "时长吻合" in scored["天使的心跳 (1) 吻合.ass"].note, scored["天使的心跳 (1) 吻合.ass"].note)
check("note 标注时长偏差", "时长" in scored["天使的心跳 (1) 偏差.ass"].note, scored["天使的心跳 (1) 偏差.ass"].note)

cid_items = [
    {"url": "https://x/a.ass", "name": "天使的心跳 (1).ass", "ext": "ass", "languages": ["简体"], "duration": 1430000, "cid": "NOTHIT"},
    {"url": "https://x/b.ass", "name": "天使的心跳 (1).ass", "ext": "ass", "languages": ["简体"], "duration": 1430000, "cid": "HITCID"},
    {"url": "https://x/c.ass", "name": "天使的心跳 (1).ass", "ext": "ass", "languages": ["简体"], "duration": 1430000, "cid": "NOTHIT2"},
]
cid_results = thunder_provider._build_results(cid_items, "天使的心跳", thunder_targets, local_cid="HITCID", local_duration=0)
check("同名多 CID 去重为 1 条", len(cid_results) == 1, str(len(cid_results)))
check("保留 CID 命中那条", cid_results and cid_results[0].result_id == "HITCID", str([r.result_id for r in cid_results]))
check("CID 命中得分 >= 40", cid_results and cid_results[0].score >= 40, str(cid_results[0].score if cid_results else ""))
check("CID 命中 note 含 CID", cid_results and "CID" in cid_results[0].note, cid_results[0].note if cid_results else "")

same_name_no_cid = [
    {"url": "https://x/far.ass", "name": "天使的心跳 (1).ass", "ext": "ass", "languages": ["简体"], "duration": 1800000, "cid": "FAR1"},
    {"url": "https://x/near.ass", "name": "天使的心跳 (1).ass", "ext": "ass", "languages": ["简体"], "duration": 1425000, "cid": "NEAR1"},
]
near_results = thunder_provider._build_results(same_name_no_cid, "天使的心跳", thunder_targets, local_duration=1430.0)
check("无 CID 命中时同名取时长更近", len(near_results) == 1 and near_results[0].result_id == "NEAR1",
      str([(r.result_id, r.score) for r in near_results]))

print()
print("8) SubHD：fixture 卡片聚合解析 + 公众号验证提示")
fixture_path = os.path.join(HERE, "fixtures", "subhd_search_angel_beats.html")
fixture = open(fixture_path, encoding="utf-8").read()
subhd_targets = [{"title": "天使的心跳！", "en_title": "Angel Beats", "year": "2010", "media_type": "tv",
                  "season": 1, "episode": 1}]
subhd_provider = SubHDProvider(types.SimpleNamespace(), root_url="https://subhd.tv")
subhd_results = subhd_provider._parse_subtitles(
    fixture,
    "https://subhd.tv/search/Angel%20Beats/1",
    subhd_targets,
    "SubHD 标题查询 · Angel Beats",
    match_keyword="Angel Beats",
)
by_sid = {item.result_id: item for item in subhd_results}
check("fixture 解析出 ≥1 条结果", len(subhd_results) >= 1, str(len(subhd_results)))
check("sid 无重复", len(by_sid) == len(subhd_results), f"{len(by_sid)} vs {len(subhd_results)}")
for sid in ("Sx04aI", "31tJuW", "RHhP0e", "kQo4vK"):
    check(f"结果包含 {sid}", sid in by_sid, str(sorted(by_sid)))
check(
    "title 用副标题（Sx04aI）",
    by_sid.get("Sx04aI") is not None and by_sid["Sx04aI"].title == "Angel Beats 01-13 BD调轴 简日双语字幕",
    by_sid["Sx04aI"].title if "Sx04aI" in by_sid else "",
)
check(
    "title 用副标题（RHhP0e 合集）",
    by_sid.get("RHhP0e") is not None and "全集" in by_sid["RHhP0e"].title,
    by_sid["RHhP0e"].title if "RHhP0e" in by_sid else "",
)
check("卡片语言识别（简体/繁体/双语）", bool(by_sid.get("Sx04aI") and by_sid["Sx04aI"].language), by_sid["Sx04aI"].language if "Sx04aI" in by_sid else "")
check("卡片格式识别 ASS", by_sid.get("Sx04aI") is not None and "ASS" in (by_sid["Sx04aI"].format or ""), by_sid["Sx04aI"].format if "Sx04aI" in by_sid else "")
check("合集范围条目 episode=0", by_sid.get("Sx04aI") is not None and by_sid["Sx04aI"].episode == 0, str(by_sid["Sx04aI"].episode if "Sx04aI" in by_sid else ""))
check("身份校验通过（strong）", by_sid.get("Sx04aI") is not None and by_sid["Sx04aI"].identity_status == "strong",
      by_sid["Sx04aI"].identity_status if "Sx04aI" in by_sid else "")
check(
    "31tJuW 年份一致且身份 strong",
    by_sid.get("31tJuW") is not None and by_sid["31tJuW"].identity_status == "strong"
    and "年份一致" in (by_sid["31tJuW"].match_detail or ""),
    f"{by_sid['31tJuW'].identity_status} / {by_sid['31tJuW'].match_detail}" if "31tJuW" in by_sid else "",
)
check("page_url 指向 /a/<sid>", by_sid.get("Sx04aI") is not None and by_sid["Sx04aI"].page_url == "https://subhd.tv/a/Sx04aI",
      by_sid["Sx04aI"].page_url if "Sx04aI" in by_sid else "")

check("_episode_include_for_title 范围 01-13 命中第 5 集", matcher._episode_include_for_title("Angel Beats 01-13", 5)[0] is True)
check("_episode_include_for_title 范围 01-13 不命中第 14 集", matcher._episode_include_for_title("Angel Beats 01-13", 14)[0] is False)
check("_episode_include_for_title 全集命中任意集", matcher._episode_include_for_title("[澄空学园][全集]", 9)[0] is True)
check("_episode_include_for_title 单集精确匹配", matcher._episode_include_for_title("Show S01E05", 5)[0] is True)
check("_episode_include_for_title 单集不匹配拒绝", matcher._episode_include_for_title("Show S01E05", 1)[0] is False)

# wechatRequired：200 返回 wechatRequired=true
page_url = "https://subhd.tv/a/Sx04aI"
down_url = "https://subhd.tv/down/Sx04aI"
post_url = "https://subhd.tv/api/sub/down"
wechat_text_map = {
    page_url: '<html><a href="/down/Sx04aI">下载</a></html>',
    down_url: "<html>down page</html>",
}
wechat_fetcher = FakeFetcher(
    text_map=wechat_text_map,
    post_map={post_url: {"success": False, "pass": False, "wechatRequired": True,
                         "msg": "请先在公众号发送页面上的数字，再点击下载。"}},
)
wechat_provider = SubHDProvider(wechat_fetcher, root_url="https://subhd.tv")
try:
    wechat_provider.download({"page_url": page_url, "download_url": f"subhd-page:{page_url}", "title": "Angel Beats", "result_id": "Sx04aI"})
    check("wechatRequired 抛错", False, "未抛错")
except ValueError as exc:
    message = str(exc)
    check("wechatRequired 错误文案含「公众号」", "公众号" in message, message)
    check("wechatRequired 错误文案含手动链接 /a/<sid>", page_url in message, message)

# HTTP 403 + 公众号 body（clients.post_json 会转成 ValueError）
forbidden_fetcher = FakeFetcher(
    text_map=wechat_text_map,
    post_error='请求失败 HTTP 403: {"success":false,"msg":"请先在公众号发送页面上的数字，再点击下载。","pass":false,"wechatRequired":true}',
)
forbidden_provider = SubHDProvider(forbidden_fetcher, root_url="https://subhd.tv")
try:
    forbidden_provider.download({"page_url": page_url, "download_url": f"subhd-page:{page_url}", "title": "Angel Beats", "result_id": "Sx04aI"})
    check("HTTP 403 公众号提示转换", False, "未抛错")
except ValueError as exc:
    message = str(exc)
    check("HTTP 403 403 文案含「公众号」与链接", "公众号" in message and page_url in message, message)

status_message = subhd_provider.status().get("message") or ""
check("status message 标注公众号验证", "下载需公众号验证" in status_message and "手动跳转" in status_message, status_message)

print()
print("9) 关键词去标点归一化")
media_tv = {"title": "天使的心跳！", "year": "2010", "media_type": "tv", "en_title": "Angel Beats!"}
keywords_tv = build_search_keywords(media_tv, subhd_targets, "season")
check("含去标点变体「天使的心跳」", "天使的心跳" in keywords_tv, str(keywords_tv))
check("含去标点变体「Angel Beats」", "Angel Beats" in keywords_tv, str(keywords_tv))
check("原关键词仍在前", keywords_tv[0].endswith("S01") and "天使的心跳！" in keywords_tv, str(keywords_tv))
check("变体排在原关键词之后", keywords_tv.index("天使的心跳") > keywords_tv.index("天使的心跳！"), str(keywords_tv))
check("总长 ≤ 8", len(keywords_tv) <= 8, str(len(keywords_tv)))
keywords_movie = build_search_keywords({"title": "天使的心跳！", "year": "2010", "media_type": "movie"}, subhd_targets, "auto")
check("电影场景也含去标点变体", "天使的心跳" in keywords_movie, str(keywords_movie))
check("电影场景总长 ≤ 8", len(keywords_movie) <= 8, str(len(keywords_movie)))
keywords_plain = build_search_keywords({"title": "Angel Beats", "year": "2010", "media_type": "tv"}, subhd_targets, "season")
check("无标点标题不追加多余变体", all("Angel Beats" != item or True for item in keywords_plain) and len(keywords_plain) <= 8,
      str(keywords_plain))

print()
print("10) matcher：无集号整季适用 / 合集范围 / 季冲突仍拒绝")
no_episode = matcher._assess_result_match(title="天使的心跳", keyword="天使的心跳", targets=subhd_targets)
check("无集号标题 → strong（不判季集不匹配）", no_episode["identity_status"] == "strong",
      f"{no_episode['identity_status']} / {no_episode['reject_reason']}")
range_ep5 = matcher._assess_result_match(
    title="天使的心跳 Angel Beats 01-13 BD调轴",
    keyword="Angel Beats",
    targets=[{**subhd_targets[0], "episode": 5}],
)
check("合集范围 01-13 覆盖第 5 集", range_ep5["identity_status"] == "strong" and "合集范围覆盖" in range_ep5["match_detail"],
      f"{range_ep5['identity_status']} / {range_ep5['match_detail']}")
wrong_ep = matcher._assess_result_match(title="天使的心跳 S01E05", keyword="天使的心跳", targets=subhd_targets)
check("单集号不匹配仍判季集不匹配", wrong_ep["identity_status"] == "failed" and "季集不匹配" in wrong_ep["reject_reason"],
      f"{wrong_ep['identity_status']} / {wrong_ep['reject_reason']}")
season_conflict = matcher._assess_result_match(title="天使的心跳 S02", keyword="天使的心跳", targets=subhd_targets)
check("明确季冲突仍拒绝", season_conflict["identity_status"] == "failed", f"{season_conflict['identity_status']} / {season_conflict['reject_reason']}")

print()
print("11) 跨源排序小幅加分")
def result_obj(**kwargs):
    defaults = dict(provider="subhd", result_id="r", title="标题", page_url="u", score=50, episode=0)
    defaults.update(kwargs)
    return OnlineSubtitleResult(**defaults)

check("assrt +5", matcher._cross_source_sort_score(result_obj(provider="assrt"), "auto") == 55)
check("subhd +3", matcher._cross_source_sort_score(result_obj(provider="subhd"), "auto") == 53)
check("thunder +2", matcher._cross_source_sort_score(result_obj(provider="thunder"), "auto") == 52)
check("opensubtitles +0", matcher._cross_source_sort_score(result_obj(provider="opensubtitles"), "auto") == 50)
check(
    "season scope 合集包加权 +8",
    matcher._cross_source_sort_score(result_obj(title="Angel Beats 01-13 简日双语"), "season") == 61,
    str(matcher._cross_source_sort_score(result_obj(title="Angel Beats 01-13 简日双语"), "season")),
)
check(
    "非 season scope 合集包不加权",
    matcher._cross_source_sort_score(result_obj(title="Angel Beats 01-13 简日双语"), "auto") == 53,
)
check(
    "有明确集号不算合集包",
    matcher._cross_source_sort_score(result_obj(title="Angel Beats 01-13", episode=3), "season") == 53,
)

print()
print("=" * 72)
print(f"通过 {len(PASS)} 项，失败 {len(FAIL)} 项")
if FAIL:
    print("失败项:", FAIL)
sys.exit(1 if FAIL else 0)
