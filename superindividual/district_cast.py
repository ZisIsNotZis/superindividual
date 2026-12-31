"""Deterministic synthetic residents for a Wujin-like district benchmark.

All locations and people here are fictional. The records are intended for local
simulation, not as a representation of identifiable residents.
"""

from __future__ import annotations

import random


AREAS = [
    ("湖塘镇", "南苑社区", "锦溪社区", "新桥社区", "东升村", "梅林村"),
    ("牛塘镇", "青禾社区", "沿河社区", "运河社区", "卢家村", "白家村"),
    ("礼嘉镇", "礼悦社区", "建东社区", "新辰社区", "蒲岸村", "坂上村"),
    ("遥观镇", "观澜社区", "剑湖社区", "前杨社区", "留道村", "勤新村"),
    ("洛阳镇", "洛安社区", "戴溪社区", "阳湖社区", "马安村", "谈家村"),
    ("湟里镇", "西墅社区", "东安社区", "村前社区", "蒋堰村", "岗角村"),
    ("雪堰镇", "太湖湾社区", "雅浦社区", "雪东社区", "城西村", "共建村"),
    ("前黄镇", "景德社区", "运村社区", "寨桥社区", "谭庄村", "坊前村"),
]

OCCUPATIONS = [
    "数控车床操作员", "小微企业会计", "小学语文教师", "社区网格员", "快递站分拣员",
    "电商客服", "家庭照护者", "公交驾驶员", "水稻种植户", "社区卫生服务护士",
    "机械维修学徒", "退休纺织工", "餐馆后厨", "初中生", "职业学校学生",
    "园林养护工", "物流调度", "幼儿园保育员", "五金店经营者", "建筑设计助理",
    "夜班保安", "全职外卖骑手", "村委文书", "电气工程师", "自由摄影师",
    "养老护理员", "厂区质检员", "货车司机", "银行柜员", "待业青年",
]

STYLE_BY_GROUP = {
    "older": "先说重点，语气温和；遇到新说法会追问一句。",
    "youth": "简短直接，偶尔用网络口语；不喜欢被说教。",
    "shift": "表达精炼，常在下班后集中回复；更信具体时间和数字。",
    "care": "耐心、会补充家人的实际情况；做决定前先确认细节。",
    "field": "说话朴实，重视天气、路况和能不能当场办成。",
    "office": "条理清晰，偏好清单和明确的下一步。",
    "maker": "爱琢磨原理，喜欢举身边例子，也乐于帮邻里修东西。",
    "social": "热心健谈，常把社区活动和熟人近况联系起来。",
}


def _group(age: int, occupation: str, rng: random.Random) -> str:
    if age >= 66:
        return "older"
    if age <= 22:
        return "youth"
    if occupation in {"家庭照护者", "养老护理员", "幼儿园保育员", "社区卫生服务护士"}:
        return "care"
    if occupation in {"水稻种植户", "园林养护工", "货车司机", "全职外卖骑手"}:
        return "field"
    if occupation in {"数控车床操作员", "快递站分拣员", "夜班保安", "餐馆后厨", "厂区质检员", "公交驾驶员"}:
        return "shift"
    if occupation in {"机械维修学徒", "电气工程师", "五金店经营者"}:
        return "maker"
    if occupation in {"社区网格员", "村委文书", "小学语文教师", "自由摄影师"}:
        return "social"
    return "office" if rng.random() < .72 else "social"


def _hours(group: str, rng: random.Random) -> list[int]:
    windows = {
        "older": (range(6, 10), range(11, 14), range(17, 21)),
        "youth": (range(7, 9), range(12, 15), range(18, 24)),
        "shift": (range(6, 8), range(14, 17), range(21, 24)),
        "care": (range(6, 9), range(12, 14), range(20, 23)),
        "field": (range(5, 9), range(11, 13), range(18, 22)),
        "office": (range(7, 9), range(12, 14), range(19, 23)),
        "maker": (range(7, 10), range(12, 14), range(19, 23)),
        "social": (range(6, 9), range(11, 14), range(18, 22)),
    }[group]
    hours = {h for window in windows for h in window if rng.random() < .78}
    return sorted(hours or {8, 20})


def make_cast(seed: int, size: int = 260) -> list[dict]:
    """Return ``size`` synthetic residents, ordered in geographic ID blocks."""
    if size < 0:
        raise ValueError("size must be non-negative")
    rng = random.Random(seed)
    rows: list[dict] = []
    household_members: dict[str, list[str]] = {}
    # Keep a substantial initial cohort in one town and region for benchmark
    # locality, while distributing each town internally across communities.
    for i in range(size):
        town_i = 0 if i < 70 else (i - 70) % len(AREAS)
        town, *communities = AREAS[town_i]
        community = communities[(i // 6 + (i // 70)) % len(communities)]
        rural = community.endswith("村")
        hh_local = i // 3
        if rural:
            address = f"{town}/{community}/第{1 + hh_local % 18}巷/{1 + hh_local % 9}号院"
        else:
            compound = 1 + (hh_local % 12)
            building = 1 + ((hh_local // 2) % 9)
            floor = 1 + (hh_local % 18)
            unit = 1 + (hh_local % 3)
            address = f"{town}/{community}/锦{compound}苑{building}幢{unit}单元{floor}层"
        household = f"{address}/户{1 + hh_local % 2}"

        age = max(16, min(88, int(rng.triangular(16, 88, 42))))
        occupation = rng.choice(OCCUPATIONS)
        # Adjust a few implausible age/occupation combinations without flattening
        # the broad age and occupation distributions.
        if i % 17 == 8:
            age = 8 + i % 8
            occupation = "小学生" if age <= 12 else "初中生"
        elif age < 19 and occupation not in {"初中生", "职业学校学生"}:
            occupation = "职业学校学生"
        elif age > 70 and occupation not in {"退休纺织工", "水稻种植户", "五金店经营者"}:
            occupation = "退休纺织工"
        group = _group(age, occupation, rng)
        digital = ("熟练" if age < 36 and rng.random() < .8 else
                   "能处理常用手机功能" if age < 66 and rng.random() < .75 else
                   "需要大字和分步说明" if age >= 66 else "一般")
        family = household_members.setdefault(household, [])
        background = [f"同住家人{n + 1}" for n in range(rng.randrange(1, 4))]
        # Housemates recur consistently for a shared household.
        if not family:
            family.extend(background)
        profile = (f"我住在{community}，做{occupation}，{age}岁。{digital}；"
                   f"平时{('轮班，白天常休息' if group == 'shift' else '照看家里' if group == 'care' else '按日常作息活动')}。"
                   f"我喜欢{rng.choice(['把事情讲清楚再决定', '实用的小建议', '邻里互相搭把手', '有出处的本地消息'])}。")
        row = {
            "entity": i + 2, "town": town, "community": community,
            "household": household, "occupation": occupation, "age": age,
            "profile": profile, "style": STYLE_BY_GROUP[group],
            "active_hours": _hours(group, rng),
            "region": "常州武进模拟区", "is_rural": rural,
            "household_members": list(family), "digital_proficiency": digital,
            "schedule": {"pattern": group, "work_days": rng.choice(["周一至周五", "轮班", "多数日子", "周一至周六"]),
                         "quiet_hours": [0, 1, 2, 3, 4, 5]},
            "usage": {"frequency": rng.choice(["每天多次", "每天一两次", "有事才用"]),
                      "preferred_length": rng.choice(["简短", "适中", "详细解释"]),
                      "channels": rng.choice([["文字"], ["文字", "语音"], ["语音", "图片"]])},
            "voice": {"language": rng.choice(["普通话", "普通话夹少量本地方言词", "常州话口语习惯"]),
                      "directness": rng.choice(["委婉", "直截了当", "看关系调整"])},
            "preferences": {"topics": rng.sample(["家人", "通勤", "种植", "学校", "社区活动", "维修", "健康常识", "买卖"], 2),
                            "advice": rng.choice(["先给结论", "先问清条件", "附上时间地点"]),
                            "language": "简体中文"},
            "privacy": {"share_location": rng.choice(["仅社区范围", "仅本人明确同意时", "不对外分享"]),
                        "family_details": "不主动转述", "sensitive_topics": ["收入", "病史"]},
            "circles": [], "ties": [],
        }
        if rng.random() < .22:
            row["updated_profile"] = f"补充：最近更关注{rng.choice(['家中老人出行', '孩子接送', '夜班后的休息', '农忙天气', '社区团购'])}，请先问我是否方便。"
        rows.append(row)

    # Local family/neighbour/work circles and sparse cross-town ties. Numeric IDs
    # refer only to the generated cast; the small index also varies by seed.
    for idx, row in enumerate(rows):
        group_ids = [other["entity"] for other in rows
                     if other["entity"] != row["entity"] and
                     (other["household"] == row["household"] or
                      (other["town"] == row["town"] and other["community"] == row["community"]))]
        rng.shuffle(group_ids)
        ties = group_ids[:min(3, len(group_ids))]
        if len(rows) > 1 and rng.random() < .72:
            cross = rng.choice(rows)
            if cross["entity"] != row["entity"] and cross["entity"] not in ties:
                ties.append(cross["entity"])
        row["ties"] = ties
        row["circles"] = ([f"家庭:{row['household']}"] +
                          [f"社区:{row['town']}/{row['community']}",
                           f"工作往来:{row['occupation']}圈"])
    return rows

