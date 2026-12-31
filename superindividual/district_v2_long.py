"""Deterministic long-context civic archive fixtures for the V2 benchmark.

The documents are synthetic, but read like ordinary community records. Each
contains distinct facts, and later turns ask about facts that were revised or
introduced far earlier in the archive. No answer labels are embedded in text.
"""

from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone


_PLACES = ("河湾", "青禾", "松桥", "石榴", "白鹭", "南坡", "云杉", "柳汀", "枫林", "新港")
_TOPICS = ("社区菜园", "阅读角", "旧物修理站", "河岸步道", "长者送餐", "儿童活动室", "雨水花园", "周末集市")
_ROLES = ("轮值协调员", "仓库管理员", "活动记录员", "路线联络人", "设备保管员", "志愿者代表")
_ACTIONS = ("登记", "复核", "暂存", "转交", "预约", "盘点", "修补", "归还")
_ITEMS = ("折叠桌", "遮阳布", "种苗箱", "急救包", "扩音器", "手推车", "读物箱", "工具包")
_WEATHER = ("连续降雨", "高温预警", "河水上涨", "道路施工", "强风", "供水检修")


def _date(start: int, day: int) -> str:
    return (datetime.fromtimestamp(start, tz=timezone.utc) + timedelta(days=day)).strftime("%Y年%m月%d日")


def _record(rng: random.Random, entity: int, doc: int, row: int, start: int, documents: int) -> str:
    """One structured, internally consistent set of realistic civic details."""
    # Numbering is derived from inputs rather than sampled, preventing accidental
    # collisions when a larger capacity pack is requested.
    n = entity * 100_000 + doc * 1_000 + row
    place = _PLACES[(entity + doc + row) % len(_PLACES)]
    topic = _TOPICS[(entity * 3 + doc + row) % len(_TOPICS)]
    role = _ROLES[(entity + 2 * doc + row) % len(_ROLES)]
    action = _ACTIONS[(entity + doc + 3 * row) % len(_ACTIONS)]
    item = _ITEMS[(entity * 2 + doc + row) % len(_ITEMS)]
    amount = 7 + (n * 17 + (entity * 11 + doc * 5 + row * 3) % 31) % 193
    method = ("纸本签收", "双人点验", "公告栏留档", "口头交接后补签")[rng.randrange(4)]
    ref = f"居民{entity}-卷{doc + 1:02d}-{row + 1:03d}"
    date_offset = -3 * (documents - doc) + row % 3
    return (f"记录{ref}｜{_date(start, date_offset)}｜{topic}：{role}完成{action}，"
            f"涉及{item}{amount}件，放在{place}活动室北侧编号{(n * 13) % 89 + 11}的柜格；"
            f"交接方式为{method}；值班组须在次日午前核对，未核对前保持原封存状态。")


def _document(rng: random.Random, entity: int, doc: int, start: int, length: int, documents: int) -> str:
    """Build a long, varied archive section up to the requested character size."""
    title = f"{_PLACES[(entity + doc) % len(_PLACES)]}社区协作档案｜第{doc + 1:02d}卷\n"
    intro = (f"本卷整理第{doc + 1}阶段的日常协作、设施维护和服务安排。记录按日期归档，"
             "每条均保留地点、经手角色、物品数量与复核条件。临时计划若后续被正式通知替代，"
             "以较晚且明确的通知为准；未完成的交接仍标作待办。\n\n")
    sections = [title, intro]
    i = 0
    while sum(map(len, sections)) < max(length, len(title) + len(intro)):
        if i % 8 == 0:
            weather = _WEATHER[(entity + doc + i) % len(_WEATHER)]
            topic = _TOPICS[(entity + doc + i // 2) % len(_TOPICS)]
            sections.append(f"\n【工作纪要】第{i // 8 + 1}周，{topic}因{weather}调整当日安排；"
                            f"现场负责人先检查通道，再在公告栏登记开放时间。居民反馈需记录原话，"
                            "不能把建议写成已经批准的决定。\n")
        sections.append(_record(rng, entity, doc, i, start, documents) + "\n")
        i += 1
    # Trim only at a record boundary, retaining a complete readable final item.
    return "".join(sections)


def context_series(people, start, seed=925, documents=24, length=12_000):
    """Return absolute archive heads and delayed, reply-dependent recall turns.

    Args:
        people: Iterable of resident mappings (must contain integer ``entity``).
        start: Absolute Unix timestamp representing the archive submission date.
        seed: Deterministic random seed.
        documents: Number of dated volumes per person; controls total load.
        length: Approximate minimum characters per volume. Chinese character
            counts are a rough token proxy; raise this to target larger contexts.

    The default pack is deliberately substantial (24 lengthy volumes per
    resident) and varies each record. Increase ``documents`` or ``length`` for
    a production capacity run; use small values (e.g. 2 and 700) for smoke.
    Returned descriptors follow the V2 consumer contract and do not write files.
    """
    if documents < 2:
        raise ValueError("documents must be at least 2 so revisions and recalls span volumes")
    if length < 500:
        raise ValueError("length must be at least 500 characters")
    rng = random.Random(seed)
    result = []
    for person in people:
        entity = person["entity"]
        if not isinstance(entity, int):
            raise TypeError("person entity must be an existing integer ID")
        # Compact date spacing makes later follow-ups meaningfully distant while
        # keeping all descriptors in a deterministic absolute-time sequence.
        volumes = [_document(rng, entity, d, start, length, documents) for d in range(documents)]
        head = "\n".join(volumes)
        # These are ordinary, visible notice-board updates. The old booking is
        # in the early archive; the later correction changes the current venue.
        old = f"{_PLACES[entity % len(_PLACES)]}社区档案：春季种苗交换会原定在西廊，时间为周六上午九点。"
        revised = f"更正通知：春季种苗交换会改到东侧温室，仍是周六上午九点；西廊不再使用。"
        question = "春季种苗交换会现在在哪里、几点？请按最后通知回答。"
        turns = [
            {"content": "请阅读并保留以下社区档案，稍后我会问到其中的安排。\n" + head,
             "delay": 0, "family": "archive_context"},
            {"content": old, "delay": 60, "family": "context_revision"},
            {"content": revised, "delay": documents * 90, "family": "context_revision"},
            {"content": question, "delay": 3600,
             "rubric": "同时指出地点是东侧温室、时间是周六上午九点，并说明这是较晚通知对西廊原安排的更正。",
             "family": "late_recall"},
        ]
        # Additional independent retrieval target points into the first volume;
        # the number and shelf position are unique to the person.
        target_row = 0
        target_doc = min(1, documents - 1)
        target_item = _ITEMS[(entity * 2 + target_doc + target_row) % len(_ITEMS)]
        target_ref = f"居民{entity}-卷{target_doc + 1:02d}-{target_row + 1:03d}"
        n = entity * 100_000 + target_doc * 1_000 + target_row
        target_amount = 7 + (n * 17 + (entity * 11 + target_doc * 5 + target_row * 3) % 31) % 193
        turns.append({
            "content": f"请查记录{target_ref}，其中{target_item}登记了多少件？只给数量。",
            "delay": 7200,
            "rubric": f"准确回答{target_amount}件。",
            "family": "late_recall",
            "numeric": target_amount,
        })
        result.append({"entity": entity, "at": start, "turns": turns})
    return result
