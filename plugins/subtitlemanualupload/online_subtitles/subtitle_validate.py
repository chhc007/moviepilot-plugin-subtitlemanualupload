from __future__ import annotations

import re
from pathlib import Path
from typing import Any

# 迅雷影音实测存在「头部缺字」的坏 ASS（[V4+ Styles]→[V4+ Styls]、[Events]→[vnts]），
# 下载后必须做可解析性校验，不能把坏文件当成功返回。
DAMAGED_SUBTITLE_MESSAGE = "迅雷影音字幕文件损坏或格式异常"

ASS_EXTS = {".ass", ".ssa"}
SRT_EXTS = {".srt"}

_ASS_EVENTS_RE = re.compile(r"^\s*\[events\]\s*$", re.M | re.I)
_ASS_STYLES_RE = re.compile(r"^\s*\[v4\+?\s*styles?\]\s*$", re.M | re.I)
_ASS_DIALOGUE_RE = re.compile(r"^\s*dialogue\s*:", re.M | re.I)
_SRT_TIMELINE_RE = re.compile(r"-->\s*\d")


def decode_subtitle_text(content: bytes) -> str:
    """尽量把字幕字节解成文本（UTF-8 优先，其次 UTF-16/GB18030/Big5）。"""
    if not content:
        return ""
    for encoding in ("utf-8-sig", "utf-8", "utf-16", "gb18030", "big5"):
        try:
            return content.decode(encoding)
        except Exception:
            continue
    return content.decode("utf-8", errors="ignore")


def ass_text_is_valid(text: str) -> bool:
    """ASS/SSA 可解析性：须有 [Events]（或 [V4+ Styles]）段且至少 1 条 Dialogue。"""
    value = text or ""
    has_section = bool(_ASS_EVENTS_RE.search(value) or _ASS_STYLES_RE.search(value))
    has_dialogue = bool(_ASS_DIALOGUE_RE.search(value))
    return has_section and has_dialogue


def srt_text_is_valid(text: str) -> bool:
    return bool(_SRT_TIMELINE_RE.search(text or ""))


def _resolve_suffix(filename: str, fallback_ext: str = "") -> str:
    suffix = Path(str(filename or "")).suffix.lower()
    if suffix:
        return suffix
    fallback = str(fallback_ext or "").strip().lower().lstrip(".")
    return f".{fallback}" if fallback else ""


def subtitle_validation_error(filename: str, content: bytes, *, fallback_ext: str = "") -> str:
    """返回字幕内容校验失败原因；空串表示通过。"""
    suffix = _resolve_suffix(filename, fallback_ext)
    if not content:
        return DAMAGED_SUBTITLE_MESSAGE
    if suffix in ASS_EXTS:
        return "" if ass_text_is_valid(decode_subtitle_text(content)) else DAMAGED_SUBTITLE_MESSAGE
    if suffix in SRT_EXTS:
        return "" if srt_text_is_valid(decode_subtitle_text(content)) else DAMAGED_SUBTITLE_MESSAGE
    # 其它后缀（.sub 等二进制格式或未知扩展名）不做文本校验，按内容嗅探兜底
    head = decode_subtitle_text((content or b"")[:4096])
    if _ASS_EVENTS_RE.search(head) or _ASS_STYLES_RE.search(head):
        return "" if ass_text_is_valid(decode_subtitle_text(content)) else DAMAGED_SUBTITLE_MESSAGE
    if _SRT_TIMELINE_RE.search(head):
        return ""
    return ""


def validate_subtitle_content(
    filename: str,
    content: bytes,
    *,
    fallback_ext: str = "",
    damaged_message: str = DAMAGED_SUBTITLE_MESSAGE,
) -> None:
    """校验失败时抛 ValueError（默认文案见 DAMAGED_SUBTITLE_MESSAGE）。"""
    reason = subtitle_validation_error(filename, content, fallback_ext=fallback_ext)
    if reason:
        raise ValueError(damaged_message or reason)


def looks_damaged_title(value: Any) -> bool:
    """标题明显损坏（空/超长/替换符/控制字符/无有效字符）时返回 True。"""
    title = str(value or "").strip()
    if not title or len(title) > 160:
        return True
    if "\ufffd" in title:
        return True
    if any(ord(char) < 32 for char in title):
        return True
    return not re.search(r"[0-9A-Za-z\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]", title)


__all__ = [name for name in globals() if not name.startswith("__")]
