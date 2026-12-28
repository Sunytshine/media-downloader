"""多季短剧标题识别、中文季号解析与 Emby 友好目录归档工具。"""
from __future__ import annotations

import re
from typing import Any

# 匹配 "第六季" / "第6季" / "第十二季" / "Season 6" / "S6" / "第二部"
_CN_SEASON_RE = re.compile(
    r"(?:[\s·\-_:：\(\[（【]*)(?:第\s*([零〇一二两三四五六七八九十百\d]+)\s*([季部]))(?:\s*[\)\]）】])?\s*$"
)
_EN_SEASON_RE = re.compile(
    r"(?:[\s·\-_:：\(\[（【]*)(?:Season\s*(\d{1,3})|S(\d{1,2}))(?:\s*[\)\]）】])?\s*$",
    re.IGNORECASE,
)
# 也兼容季号不在最末尾的情况，如 "魔神人生第六季（全437集）"
_CN_SEASON_ANY_RE = re.compile(r"第\s*([零〇一二两三四五六七八九十百\d]+)\s*([季部])")
# 兼容无“第几季”但标题末尾带季号数字的情况，如 "蜜梨传1"、"守庙结缘，我为乡邻消弭异状3"（排除 4 位年份如 2025）
_TRAILING_NUM_RE = re.compile(r"([\u4e00-\u9fa5a-zA-Z）\)\]】])\s*(?:·|-|:|：)?\s*([1-9]|[12]\d|30)\s*$")
# 兼容 "主剧名 + 数字季号 + 冒号/分隔符 + 副标题" 格式，如 "一品布衣1：开局篇"、"一品布衣5：入蜀篇"
_NUM_SUBTITLE_RE = re.compile(
    r"^([\u4e00-\u9fa5a-zA-Z]{2,}?)\s*([1-9]|[12]\d|30)\s*[:：\-—·]\s*(.+)$"
)

_CN_DIGIT = {
    "零": 0, "〇": 0,
    "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}


def chinese_to_int(raw: str) -> int:
    """将中文数字或阿拉伯数字转换为正整数（支持 1~999）。"""
    s = (raw or "").strip()
    if not s:
        return 0
    if s.isdigit():
        return int(s)
    total = 0
    current = 0
    for ch in s:
        if ch in _CN_DIGIT:
            current = _CN_DIGIT[ch]
        elif ch == "十":
            total += (current if current > 0 else 1) * 10
            current = 0
        elif ch == "百":
            total += (current if current > 0 else 1) * 100
            current = 0
        else:
            return 0
    return total + current


def _clean_base_title(s: str) -> str:
    return re.sub(r"[\s·\-_:：\(\[（【]+$", "", (s or "").strip()).strip()


def _strip_modal_particle(s: str) -> str:
    cleaned = re.sub(r"[啊呀呢吧啦嘛哦哇]+$", "", (s or "").strip()).strip()
    # 统一半角冒号为全角冒号，防止如 S3 "魔神人生:弃子问天" 与其他季 "魔神人生：弃子问天" 分裂到两个目录
    cleaned = re.sub(r"\s*[:：]\s*", "：", cleaned)
    return cleaned


def _norm_title_key(s: str) -> str:
    return re.sub(r"[\s·\-_:：（）\(\)\[\]【】,，。!！?？]+", "", _strip_modal_particle(s)).lower()


def parse_season_info(title: str) -> dict[str, Any]:
    """解析剧集标题中的季号与主干剧名。

    示例:
        "魔神人生：弃子问天第六季" -> is_multi_season=True, season_num=6,
            base_title="魔神人生：弃子问天", season_folder="Season 06",
            canonical_base="魔神人生：弃子问天", short_keyword="魔神人生"
    """
    text = (title or "").strip()
    if not text:
        return {
            "is_multi_season": False,
            "season_num": 0,
            "unit": "",
            "base_title": "",
            "canonical_base": "",
            "short_keyword": "",
            "season_folder": "",
        }

    season_num = 0
    unit = ""
    base = text

    m = _CN_SEASON_RE.search(text)
    if m:
        season_num = chinese_to_int(m.group(1))
        unit = m.group(2)
        base = _clean_base_title(text[: m.start()])
    else:
        m2 = _EN_SEASON_RE.search(text)
        if m2:
            season_num = int(m2.group(1) or m2.group(2) or 0)
            unit = "季"
            base = _clean_base_title(text[: m2.start()])
        else:
            m3 = _CN_SEASON_ANY_RE.search(text)
            if m3:
                season_num = chinese_to_int(m3.group(1))
                unit = m3.group(2)
                base = _clean_base_title(text[: m3.start()])
            else:
                m4 = _TRAILING_NUM_RE.search(text)
                if m4 and not re.search(r"(?:19|20)\d{2}\s*$", text):
                    season_num = int(m4.group(2))
                    unit = "季"
                    base = _clean_base_title(text[: m4.start(2)])
                else:
                    m5 = _NUM_SUBTITLE_RE.match(text)
                    if m5:
                        season_num = int(m5.group(2))
                        unit = "季"
                        base = _clean_base_title(m5.group(1))

    if season_num <= 0 or not base:
        canon = _strip_modal_particle(text) or text
        return {
            "is_multi_season": False,
            "season_num": 0,
            "unit": "",
            "base_title": text,
            "canonical_base": canon,
            "short_keyword": text,
            "season_folder": "",
        }

    # 统一归档目录名：去掉末尾语气词（如 "我合成了全世界啊" -> "我合成了全世界"），让 S1~S4 落在同一主目录
    canon = _strip_modal_particle(base) or base
    short_kw = re.split(r"[:：]", base, maxsplit=1)[0].strip() or base
    return {
        "is_multi_season": True,
        "season_num": season_num,
        "unit": unit,
        "base_title": base,
        "canonical_base": canon,
        "short_keyword": short_kw,
        "season_folder": f"Season {season_num:02d}",
    }


def matches_series_base(candidate_title: str, base_title: str, short_keyword: str = "") -> bool:
    """严格甄别候选标题是否真正属于同一多季系列剧（避免混入同名后缀/衍生剧）。"""
    cand = (candidate_title or "").strip()
    base = (base_title or "").strip()
    if not cand or not base:
        return False

    cand_info = parse_season_info(cand)
    cand_base = str(cand_info.get("base_title") or cand).strip()
    cand_has_season = bool(cand_info.get("is_multi_season"))

    # 1) 精确归一化主剧名比对（忽略空格、冒号全半角及末尾常见语气词如 啊/呀）
    norm_cand_base = _norm_title_key(cand_base)
    norm_target_base = _norm_title_key(base)
    if norm_cand_base and norm_target_base and norm_cand_base == norm_target_base:
        # 若候选剧完全没有季号，必须检查末尾语气词是否与目标一致（允许“守庙结缘”匹配“守庙结缘3”，排除“我合成了全世界呀”误配“我合成了全世界啊第4季”）
        if not cand_has_season:
            raw_cand_no_punc = re.sub(r"[\s·\-_:：（）\(\)\[\]【】,，。!！?？]+", "", cand_base).lower()
            raw_tgt_no_punc = re.sub(r"[\s·\-_:：（）\(\)\[\]【】,，。!！?？]+", "", base).lower()
            return raw_cand_no_punc == raw_tgt_no_punc or raw_cand_no_punc == _norm_title_key(base)
        return True

    # 2) 若候选剧带有明确季号，允许主剧名以目标短关键词（冒号前前缀）开头且匹配
    if cand_has_season and short_keyword:
        norm_short = _norm_title_key(short_keyword)
        if len(norm_short) >= 4 and norm_cand_base.startswith(norm_short):
            return True

    # 3) 长剧名（>=8字）高相似度容错：兼容第一季与后续季相差 1~2 个虚词的情况
    #    （如 "我开五金店，顾客问我买航母" vs "我开五金店，顾客却问我买航母第二季"）
    if (
        norm_cand_base
        and norm_target_base
        and min(len(norm_cand_base), len(norm_target_base)) >= 8
        and abs(len(norm_cand_base) - len(norm_target_base)) <= 2
    ):
        from difflib import SequenceMatcher
        if SequenceMatcher(None, norm_cand_base, norm_target_base).ratio() >= 0.88:
            return True

    return False
