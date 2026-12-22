from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import json
import re
import shutil
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from ..online.online_subtitle import build_search_keywords


# 整季包判定门槛：解析出的字幕必须能映射到 ≥2 个不同集数才算整季包。
SEASON_PACKAGE_MIN_EPISODES = 2

# 合集范围标识（01-13 / 全集 / 全13话），命中则不能当作单一集号使用。
_EPISODE_SPAN_RE = re.compile(r"(?<![\dA-Za-z])(?:ep|e)?0*(\d{1,3})\s*[-~～—]\s*(?:ep|e)?0*(\d{1,3})(?![\dA-Za-z])", re.I)
_FULL_SERIES_RE = re.compile(r"全集|合集|全\s*(\d{1,3})\s*[集话話]|complete|season\s*pack", re.I)

# 单集号提取（强信号，按优先级）：SxxExx / NxM / 第N集 / EPxx / (12)
_EPISODE_PATTERNS = [
    re.compile(r"(?i)\bS\d{1,2}[\s._-]*E(\d{1,3})\b"),
    re.compile(r"(?i)\b\d{1,2}x(\d{1,3})\b"),
    re.compile(r"第\s*(\d{1,3})\s*[集话話]"),
    re.compile(r"(?i)(?:^|[\s._\-\[\(【])(?:ep|e)\.?\s*0*(\d{1,3})(?=[\s._\-\]\)】]|$)"),
    re.compile(r"[\(（\[]\s*(?:ep)?\s*0*(\d{1,3})\s*[\)）\]]", re.I),
]
# 弱信号（末尾数字 / 独立短数字）：限制上限并排除编解码/分辨率类技术数字，
# 避免 Movie.H.264.ass / Movie.720.ass 这类文件名被误判成集号
_WEAK_EPISODE_PATTERNS = [
    re.compile(r"(?:^|[\s._\-])0*(\d{1,3})$"),
    re.compile(r"(?<![\dA-Za-z])0*(\d{1,3})(?![\dA-Za-z])"),
]
_WEAK_EPISODE_MAX = 199
_TECHNICAL_NUMBERS = {24, 25, 30, 44, 48, 50, 60, 144, 240, 264, 265, 480, 576, 720, 768}


def episode_span_from_text(text: Any) -> Tuple[int, int]:
    """识别合集范围（01-13 / 全集 / 全13话），返回 (start, end)；不是合集返回 (0, 0)。"""
    value = str(text or "")
    match = _EPISODE_SPAN_RE.search(value)
    if match:
        try:
            start, end = int(match.group(1)), int(match.group(2))
        except Exception:
            start, end = 0, 0
        if start and end and end > start and end <= 999:
            return start, end
    full = _FULL_SERIES_RE.search(value)
    if full:
        try:
            count = int(full.group(1) or 0)
        except Exception:
            count = 0
        return (1, count) if count > 0 else (1, 999)
    return 0, 0


def episode_number_from_subtitle_name(name: Any) -> int:
    """从字幕文件名提取单一集号；合集/范围字幕或提取不到时返回 0。"""
    text = str(name or "").strip()
    if not text:
        return 0
    stem = Path(text).stem or text
    start, end = episode_span_from_text(stem)
    if start and end:
        return 0
    for pattern in _EPISODE_PATTERNS:
        match = pattern.search(stem)
        if not match:
            continue
        try:
            episode = int(match.group(1))
        except Exception:
            continue
        if 0 < episode <= 999:
            return episode
    for pattern in _WEAK_EPISODE_PATTERNS:
        match = pattern.search(stem)
        if not match:
            continue
        try:
            episode = int(match.group(1))
        except Exception:
            continue
        if 0 < episode <= _WEAK_EPISODE_MAX and episode not in _TECHNICAL_NUMBERS:
            return episode
    return 0


def episode_number_for_prepared_item(item: Any) -> int:
    """prepared_upload / manifest item 的集号：显式 episode 字段优先，其次按名称提取。"""
    if not isinstance(item, dict):
        return 0
    try:
        declared = int(item.get("episode") or 0)
    except Exception:
        declared = 0
    if declared > 0:
        return declared
    for field in ("source_name", "online_title"):
        episode = episode_number_from_subtitle_name(item.get(field))
        if episode > 0:
            return episode
    return 0


def season_package_gate(entries: List[Dict[str, Any]], prepared_uploads: List[Dict[str, Any]]) -> Tuple[bool, str]:
    """整季包判定门槛：≥2 个不同集数，且与本次入库 entries 集数的交集 ≥2（多余集数不拒绝）。"""
    episodes = sorted(
        {
            episode
            for episode in (episode_number_for_prepared_item(item) for item in prepared_uploads or [])
            if episode > 0
        }
    )
    if len(episodes) < SEASON_PACKAGE_MIN_EPISODES:
        return False, f"候选非整季包（仅 {len(episodes)} 集），拒绝按整季包写入"
    entry_episodes = set()
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        try:
            episode = int(entry.get("episode") or 0)
        except Exception:
            episode = 0
        if episode > 0:
            entry_episodes.add(episode)
    if entry_episodes:
        # 只要求交集 ≥2 集：部分集数入库（如只选 E01-E05 批量匹配）时整季包仍可用，
        # 包内多余集数不拒绝（写盘仍只按集号写匹配到的 entry）。
        overlap = sorted(set(episodes) & entry_episodes)
        if len(overlap) < SEASON_PACKAGE_MIN_EPISODES:
            return False, f"候选整季包与当前入库集数交集不足（仅 {len(overlap)} 集），拒绝按整季包写入"
    return True, ""


@dataclass(frozen=True)
class AutoTransferSeasonCollaborators:
    target_from_entry: Callable[[Dict[str, Any]], Dict[str, Any]]
    auto_target_has_chinese_subtitle: Callable[[Dict[str, Any], Dict[str, Any]], bool]
    chinese_transfer_media_evidence: Callable[[Dict[str, Any]], Tuple[bool, str]]
    media_for_transfer_entry: Callable[[Dict[str, Any]], Dict[str, Any]]
    task_result_key: Callable[[Dict[str, Any]], str]
    search_providers: Callable[[], List[str]]
    wait_online_rate_limit: Callable[..., None]
    online_service: Callable[[], Any]
    online_download_name: Callable[[str, bytes, Dict[str, Any]], str]
    extract_subtitle_files: Callable[[str, bytes, Path], List[Dict[str, Any]]]
    write_prepared_uploads_for_entries: Callable[..., Dict[str, Any]]
    store_cache: Callable[[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, Any]], None]
    load_cache: Callable[[Dict[str, Any]], Optional[Dict[str, Any]]]
    write_from_cache: Callable[[List[Dict[str, Any]]], Dict[str, Any]]
    search_write_package: Callable[..., Dict[str, Any]]
    process_entry: Callable[..., Dict[str, Any]]


class AutoTransferSeasonCache:
    def __init__(self, owner: Any, *, logger: Any, collaborators: AutoTransferSeasonCollaborators) -> None:
        self._owner = owner
        self._logger = logger
        self._collaborators = collaborators

    def cache_key(self, entry: Dict[str, Any]) -> str:
        owner = self._owner
        media_key = owner._normalize_text(entry.get("media_key") or entry.get("tmdb_id") or entry.get("title"))
        season = owner._safe_int(entry.get("season"), 0)
        if not media_key or not season:
            return ""
        return owner._hash_text(f"{media_key}|s{season:02d}")[:20]

    def cache_dir(self, cache_key: str) -> Path:
        return self._owner.get_data_path() / "auto_season_packages" / cache_key

    def store_cache(
        self,
        entries: List[Dict[str, Any]],
        prepared_uploads: List[Dict[str, Any]],
        selected_result: Dict[str, Any],
    ) -> bool:
        """写入整季包缓存；不满足整季包门槛（≥2 集且落在入库集数内）时绝不写 manifest。"""
        owner = self._owner
        if not entries or not prepared_uploads:
            return False
        cache_key = self.cache_key(entries[0])
        if not cache_key:
            return False
        ready_items: List[Tuple[Dict[str, Any], Path]] = []
        for item in prepared_uploads:
            source_path = Path(owner._normalize_text(item.get("stored_path")))
            if not source_path.is_file():
                continue
            ready_items.append((item, source_path))
        if not ready_items:
            return False
        gate_ok, gate_reason = season_package_gate(entries, [item for item, _ in ready_items])
        if not gate_ok:
            self._logger.info("[SubtitleManualUpload] 整季字幕包缓存跳过写入: %s", gate_reason)
            return False
        cache_dir = self.cache_dir(cache_key)
        cache_dir.mkdir(parents=True, exist_ok=True)
        manifest_items = []
        manifest_episodes: set[int] = set()
        for item, source_path in ready_items:
            stored_name = f"{item.get('upload_id')}{source_path.suffix.lower()}"
            target_path = cache_dir / stored_name
            shutil.copyfile(source_path, target_path)
            episode = episode_number_for_prepared_item(item)
            if episode > 0:
                manifest_episodes.add(episode)
            manifest_items.append(
                {
                    **item,
                    "stored_path": str(target_path),
                    "episode": episode,
                    "episode_hints": {
                        "source_name": owner._normalize_text(item.get("source_name")),
                        "online_title": owner._normalize_text(item.get("online_title")),
                    },
                }
            )
        if not manifest_items:
            return False
        payload = {
            "key": cache_key,
            "title": entries[0].get("title"),
            "media_key": entries[0].get("media_key"),
            "season": owner._safe_int(entries[0].get("season"), 0),
            "provider": selected_result.get("provider"),
            "source_title": selected_result.get("title"),
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "subtitle_count": len(manifest_items),
            "episode_count": len(manifest_episodes),
            "items": manifest_items,
        }
        try:
            (cache_dir / "manifest.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        except Exception as exc:
            self._logger.warning("[SubtitleManualUpload] 写入整季字幕包缓存失败: %s", exc)
            return False
        owner._auto_season_package_cache[cache_key] = payload
        owner._auto_season_package_cache.move_to_end(cache_key)
        while len(owner._auto_season_package_cache) > 50:
            owner._auto_season_package_cache.popitem(last=False)
        return True

    def _valid_cache_payload(self, payload: Any, cache_key: str) -> Optional[Dict[str, Any]]:
        """校验整季包缓存：必须覆盖 ≥2 个不同集数且 item 有可用集号，历史坏缓存一律无效。"""
        owner = self._owner
        if not isinstance(payload, dict):
            return None
        payload_key = owner._normalize_text(payload.get("key"))
        if payload_key and payload_key != cache_key:
            return None
        try:
            declared_count = int(payload.get("subtitle_count") or 0)
        except Exception:
            declared_count = 0
        if declared_count and declared_count < SEASON_PACKAGE_MIN_EPISODES:
            return None
        items: List[Dict[str, Any]] = []
        for raw in payload.get("items") or []:
            if not isinstance(raw, dict):
                continue
            if not Path(owner._normalize_text(raw.get("stored_path"))).is_file():
                continue
            episode = episode_number_for_prepared_item(raw)
            if episode <= 0:
                # 没有可用集号的缓存 item 无法按集映射，直接丢弃
                continue
            items.append({**raw, "episode": episode})
        if len(items) < SEASON_PACKAGE_MIN_EPISODES:
            return None
        episodes = {item["episode"] for item in items}
        if len(episodes) < SEASON_PACKAGE_MIN_EPISODES:
            return None
        normalized = dict(payload)
        normalized["items"] = items
        normalized["subtitle_count"] = len(items)
        normalized["episode_count"] = len(episodes)
        return normalized

    def load_cache(self, entry: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        owner = self._owner
        cache_key = self.cache_key(entry)
        if not cache_key:
            return None
        cached = (owner._auto_season_package_cache or OrderedDict()).get(cache_key)
        if cached:
            normalized = self._valid_cache_payload(cached, cache_key)
            if normalized:
                owner._auto_season_package_cache[cache_key] = normalized
                return normalized
            # 内存里残留的历史坏缓存同样不得再用
            owner._auto_season_package_cache.pop(cache_key, None)
            return None
        manifest = self.cache_dir(cache_key) / "manifest.json"
        if not manifest.is_file():
            return None
        try:
            payload = json.loads(manifest.read_text(encoding="utf-8"))
        except Exception as exc:
            self._logger.warning("[SubtitleManualUpload] 读取整季字幕包缓存失败: %s", exc)
            return None
        normalized = self._valid_cache_payload(payload, cache_key)
        if not normalized:
            self._logger.info(
                "[SubtitleManualUpload] 整季字幕包缓存无效（集数覆盖不足或缺少可用集号），已忽略 key=%s",
                cache_key,
            )
            return None
        owner._auto_season_package_cache[cache_key] = normalized
        owner._auto_season_package_cache.move_to_end(cache_key)
        return normalized

    def write_from_cache(self, entries: List[Dict[str, Any]]) -> Dict[str, Any]:
        """按集号把整季包缓存 item 映射到同集号的 entry（禁止位置兜底，映射不上就跳过该 entry）。"""
        owner = self._owner
        if not entries:
            return {"status": "skipped", "reason": "没有待处理目标", "written_by_target": {}}
        cached = self._collaborators.load_cache(entries[0])
        if not cached:
            return {"status": "skipped", "reason": "没有整季字幕包缓存", "written_by_target": {}}
        cached_episodes = {
            int(item.get("episode") or 0)
            for item in cached.get("items") or []
            if int(item.get("episode") or 0) > 0
        }
        entry_episodes = {
            owner._safe_int(entry.get("episode"), 0)
            for entry in entries
            if owner._safe_int(entry.get("episode"), 0) > 0
        }
        if cached_episodes and entry_episodes and not (cached_episodes & entry_episodes):
            return {
                "status": "skipped",
                "reason": "整季包缓存集数与当前入库集数不匹配",
                "written_by_target": {},
                "from_cache": True,
            }
        session_id = owner._hash_text(f"auto-season-cache|{datetime.now().isoformat()}|{cached.get('key')}")[:16]
        session_dir = owner.services.upload_session().get_session_root() / session_id
        session_dir.mkdir(parents=True, exist_ok=True)
        try:
            result = self._collaborators.write_prepared_uploads_for_entries(
                target_entries=entries,
                prepared_uploads=cached.get("items") or [],
                session_dir=session_dir,
                selected_result={"provider": cached.get("provider"), "title": cached.get("source_title")},
            )
            if result.get("status") == "written":
                result["from_cache"] = True
            return result
        finally:
            shutil.rmtree(session_dir, ignore_errors=True)

    def search_write_package(
        self,
        entries: List[Dict[str, Any]],
        *,
        task_ids: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        owner = self._owner
        if not entries:
            return {"status": "skipped", "reason": "没有待处理目标", "written_by_target": {}}
        providers = self._collaborators.search_providers()
        if not providers:
            return {"status": "skipped", "reason": "未配置可用在线字幕源", "written_by_target": {}}
        targets = [self._collaborators.target_from_entry(entry) for entry in entries]
        media = self._collaborators.media_for_transfer_entry(entries[0])
        owner._apply_tmdb_detail(targets[0], media)
        keywords = build_search_keywords(media, targets, "season")[:8]
        if not keywords:
            return {"status": "skipped", "reason": "没有可用整季搜索关键词", "written_by_target": {}}

        self._collaborators.wait_online_rate_limit(providers, task_ids=task_ids)
        service = self._collaborators.online_service()
        search_result = service.search(
            keywords=keywords,
            providers=providers,
            targets=targets,
            scope="season",
        )
        candidates = [
            item
            for item in search_result.get("results") or []
            if item.get("downloadable") is not False and owner._safe_int(item.get("score"), 0) >= owner._auto_search_min_score
        ]
        if not candidates:
            return {
                "status": "skipped",
                "reason": "没有高置信可下载整季结果",
                "written_by_target": {},
                "search_results": len(search_result.get("results") or []),
            }

        last_reason = ""
        best_partial_result: Optional[Dict[str, Any]] = None
        for selected in candidates[:3]:
            session_id = owner._hash_text(f"auto-season|{datetime.now().isoformat()}|{entries[0].get('id')}")[:16]
            session_dir = owner.services.upload_session().get_session_root() / session_id
            session_dir.mkdir(parents=True, exist_ok=True)
            try:
                downloads = service.download([selected])
                prepared_uploads: List[Dict[str, Any]] = []
                for downloaded in downloads:
                    result = downloaded.get("result") or {}
                    source_name = self._collaborators.online_download_name(
                        downloaded.get("source_name", ""),
                        downloaded.get("content") or b"",
                        result,
                    )
                    extracted = self._collaborators.extract_subtitle_files(
                        source_name,
                        downloaded.get("content") or b"",
                        session_dir,
                    )
                    for item in extracted:
                        item["online_source"] = downloaded.get("provider")
                        item["online_title"] = result.get("title", "")
                        if not item.get("archive_name") and source_name != item.get("source_name"):
                            item["archive_name"] = source_name
                    prepared_uploads.extend(extracted)
                if not prepared_uploads:
                    last_reason = "整季结果未解析到字幕文件"
                    continue
                # 整季包门槛：单集结果（迅雷单文件等）永远不是整季包，不写缓存、不写盘
                gate_ok, gate_reason = season_package_gate(entries, prepared_uploads)
                if not gate_ok:
                    last_reason = gate_reason
                    self._logger.info(
                        "[SubtitleManualUpload] 整季包候选被拒绝 provider=%s result=%s reason=%s",
                        selected.get("provider"),
                        selected.get("title"),
                        gate_reason,
                    )
                    continue
                self._collaborators.store_cache(entries, prepared_uploads, selected)
                write_result = self._collaborators.write_prepared_uploads_for_entries(
                    target_entries=entries,
                    prepared_uploads=prepared_uploads,
                    session_dir=session_dir,
                    selected_result=selected,
                )
                if write_result.get("status") == "written":
                    write_result["candidate_count"] = len(candidates)
                    write_result["search_results"] = len(search_result.get("results") or [])
                    write_result["season_package"] = True
                    if write_result.get("coverage_complete", True):
                        return write_result
                    current_completed = owner._safe_int(write_result.get("completed_count"), 0)
                    best_completed = owner._safe_int((best_partial_result or {}).get("completed_count"), 0)
                    if not best_partial_result or current_completed > best_completed:
                        best_partial_result = write_result
                    last_reason = write_result.get("reason") or "整季包未完整覆盖当前集数"
                    continue
                last_reason = write_result.get("reason") or "整季包未匹配当前集数"
            except Exception as exc:
                last_reason = f"整季包下载/解析失败: {owner._normalize_text(exc)}"
                self._logger.warning(
                    "[SubtitleManualUpload] %s provider=%s result=%s",
                    last_reason,
                    selected.get("provider"),
                    selected.get("title"),
                )
            finally:
                shutil.rmtree(session_dir, ignore_errors=True)
        if best_partial_result:
            self._logger.warning(
                "[SubtitleManualUpload] 未找到完整覆盖整季字幕包，使用最佳部分覆盖结果 result=%s completed=%s missing=%s",
                best_partial_result.get("result"),
                best_partial_result.get("completed_count"),
                len(best_partial_result.get("missing_target_ids") or []),
            )
            return best_partial_result
        return {
            "status": "skipped",
            "reason": last_reason or "整季包未能写入任何字幕",
            "written_by_target": {},
            "candidate_count": len(candidates),
            "search_results": len(search_result.get("results") or []),
        }

    def process_group(self, entries: List[Dict[str, Any]], task_ids: Optional[List[str]] = None) -> Dict[str, Dict[str, Any]]:
        owner = self._owner
        results: Dict[str, Dict[str, Any]] = {}
        strategy = owner._normalize_auto_transfer_subtitle_strategy(owner._auto_transfer_subtitle_strategy)
        if not entries:
            return results
        if strategy == "ai_source_only":
            for entry in entries:
                results[self._collaborators.task_result_key(entry)] = self._collaborators.process_entry(
                    entry,
                    queue_rate_limited=True,
                    task_ids=task_ids,
                )
            return results

        pending_entries: List[Dict[str, Any]] = []
        for entry in entries:
            key = self._collaborators.task_result_key(entry)
            target = self._collaborators.target_from_entry(entry)
            base = {"strategy": strategy, "target": target.get("label")}
            if self._collaborators.auto_target_has_chinese_subtitle(entry, target):
                results[key] = {**base, "status": "skipped", "reason": "目标已有中文字幕"}
                continue
            if target.get("has_subtitle"):
                self._logger.info(
                    "[SubtitleManualUpload] 目标已有外挂字幕但未确认中文，继续自动匹配/AI target=%s",
                    target.get("label"),
                )
            if owner._auto_skip_chinese_media_on_transfer:
                is_chinese, evidence = self._collaborators.chinese_transfer_media_evidence(entry)
                if is_chinese:
                    results[key] = {**base, "status": "skipped", "reason": f"中文资源自动跳过：{evidence}"}
                    continue
            pending_entries.append(entry)

        cache_result = self._collaborators.write_from_cache(pending_entries)
        remaining_entries = self._collect_remaining_after_season_result(
            entries=pending_entries,
            results=results,
            season_result=cache_result,
            strategy=strategy,
            from_cache=True,
        )

        if remaining_entries:
            season_result = self._collaborators.search_write_package(remaining_entries, task_ids=task_ids)
            remaining_entries = self._collect_remaining_after_season_result(
                entries=remaining_entries,
                results=results,
                season_result=season_result,
                strategy=strategy,
                from_cache=False,
            )

        for entry in remaining_entries:
            key = self._collaborators.task_result_key(entry)
            results[key] = self._collaborators.process_entry(
                entry,
                queue_rate_limited=True,
                task_ids=task_ids,
            )
        return results

    def _collect_remaining_after_season_result(
        self,
        *,
        entries: List[Dict[str, Any]],
        results: Dict[str, Dict[str, Any]],
        season_result: Dict[str, Any],
        strategy: str,
        from_cache: bool,
    ) -> List[Dict[str, Any]]:
        owner = self._owner
        written_by_target = season_result.get("written_by_target") or {}
        ai_by_target = season_result.get("ai_by_target") or {}
        remaining_entries: List[Dict[str, Any]] = []
        for entry in entries:
            key = self._collaborators.task_result_key(entry)
            target_id = owner._normalize_text(entry.get("id"))
            common = {
                "strategy": strategy,
                "target": self._collaborators.target_from_entry(entry).get("label"),
                "result": season_result.get("result"),
                "season_package": True,
            }
            if from_cache:
                common["from_cache"] = True
            else:
                common["candidate_count"] = season_result.get("candidate_count")
                common["search_results"] = season_result.get("search_results")
            if target_id in written_by_target:
                results[key] = {
                    **common,
                    "status": "written",
                    "written": [written_by_target[target_id]],
                }
            elif target_id in ai_by_target:
                results[key] = {
                    **common,
                    "status": "ai_submitted",
                    "fixed_subtitles": [ai_by_target[target_id]],
                    "ai": season_result.get("ai_translate"),
                }
            else:
                remaining_entries.append(entry)
        return remaining_entries
