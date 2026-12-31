"""Build the immutable V3 district suite from the frozen V2 cast.

No model calls are used: every resident, event, schedule, label, and rubric is
generated deterministically.  The resulting directory keeps the V2 replay
schema while introducing a separate dataset version.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import re
import shutil

from .benchmark import dump, load


VERSION = "district-v3"
CHAIN_COUNT = 72
TIERS = ("same_person", "household", "community", "town", "cross_town", "district")


def _save(path: Path, rows):
    with path.open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")


def _people_by_tier(people):
    groups = defaultdict(list)
    for p in people:
        groups[("household", p["household"])].append(p)
        groups[("community", p["town"], p["community"])].append(p)
        groups[("town", p["town"])].append(p)
        groups["district"].append(p)
    return groups


def _pair(people, groups, tier, i):
    """Return source/asker/distractor selected reproducibly at the stated tier."""
    if tier == "same_person":
        source = people[(i * 13 + 4) % len(people)]
        distractor = people[(i * 29 + 61) % len(people)]
        return source, source, distractor
    key = {"household": "household", "community": "community", "town": "town",
           "district": "district", "cross_town": "district"}[tier]
    pool = groups[key] if key == "district" else None
    if pool is not None:
        source = pool[(i * 7 + 3) % len(pool)]
        others = [p for p in pool if p["entity"] != source["entity"] and p["town"] != source["town"]]
        if not others:
            others = [p for p in pool if p["entity"] != source["entity"]]
    else:
        groupkeys = [k for k in groups if isinstance(k, tuple) and k[0] == key]
        group = groups[groupkeys[(i * 5 + 2) % len(groupkeys)]]
        source = group[(i * 3 + 1) % len(group)]
        others = [p for p in group if p["entity"] != source["entity"]]
    if not others:
        others = [p for p in people if p["entity"] != source["entity"]]
    asker = others[(i * 11 + 5) % len(others)]
    distractors = [p for p in people if p["town"] != source["town"] and p["entity"] != asker["entity"]]
    distractor = distractors[(i * 17 + 9) % len(distractors)]
    return source, asker, distractor


def _facts(i):
    """Twelve concrete civic/workplace task families, six variants each."""
    v = i % 6
    crates = 8 + 2 * v
    needed = 3 + v
    price, qty, ceiling = 7 + v, 4 + v, 55 + v * 8
    seats, riders, reserve = 18 + v, 11 + v, 2 + v % 3
    kits, north, south = 20 + v * 2, 8 + v, 7 + v
    shifts, required, confirmed = 5 + v, 4 + v % 2, 2 + v
    income, cost, target = 146 + 13 * v, 39 + 4 * v, 100 + 10 * v
    books, returned, deadline = 12 + v, 5 + v, 2 + v
    water, capacity = 90 + 10 * v, 120 + 10 * v
    vehicles, people, seats_per = 3 + v % 3, 21 + 3 * v, 8 + v
    parcels, desk, time = 14 + v, 6 + v, f"{9 + v}:30"
    return [
        ("物资", [f"周六邻里厨房要准备{crates}只干净周转箱，地点是南苑社区活动室。", f"仓库清点出{crates + 2}只，其中{needed}只箱扣已裂，不能用。", f"厨房只需要{needed + 2}只完好的箱；周五晚前送到即可。"], f"仓库有多少只可用箱？按新要求还缺几只？", f"库存完好箱{crates + 2 - needed}只、最新需求{needed + 2}只，尚缺{max(0, 2 * needed - crates)}只；不要把损坏箱计入，也不能保证已送达。"),
        ("采购", [f"阅览室要买{qty}盏台灯，每盏{price}元，预算上限{ceiling}元。", f"店里另收一次性配送费{3 + v}元，不按盏数重复计算。", f"负责人说预算不能临时追加，先核对总价再下单。"], "按当前报价能否下单？总价和预算差额是多少？", f"总价{qty * price + 3 + v}元，预算{ceiling}元；据此明确是否超预算及差额。配送费只计一次。"),
        ("交通", [f"周日接驳车有{seats}个座位，预约登记{riders}人。", f"其中有{reserve}个座位要留给临时值守人员。", "乘客名单已经去重，儿童也按一个座位计算。"], "还能接受几位乘客？是否需要加车？", f"可给乘客的座位为{seats - reserve}个；登记{riders}人，因此{'还可接收' + str(seats - reserve - riders) + '人' if seats - reserve >= riders else '还差' + str(riders - seats + reserve) + '个座位，需加车'}。"),
        ("分配", [f"社区共享工具柜收到{kits}套工具。", f"东片维修点申请{north}套，西片申请{south}套。", f"另外至少留{v + 2}套作备用，不能把备用数算作可分配库存。"], "满足两处申请后还剩多少套可分配库存？够不够留足备用？", f"先扣两处申请共{north + south}套，剩{kits - north - south}套；与备用要求{v + 2}套比较并说明是否够。"),
        ("排班", [f"周末整理活动需要{required}个完整班次，每班两人。", f"目前确认{confirmed}人可以参加。", "一个人只能排一个班次；不确定的人不算已确认。"], "目前能排满几个班次，还差几个人？", f"可排满{confirmed // 2}个双人班次；目标{required}班共需{required * 2}人，还差{max(0, required * 2 - confirmed)}人。"),
        ("收支", [f"旧书义卖目前收款{income}元。", f"场地和包装支出合计{cost}元，目标是净结余至少{target}元。", "尚未计入的现金不可以先当作收入。"], "现在的净结余是多少？离目标还差多少？", f"净结余{income - cost}元；目标{target}元，因此{'超过目标' + str(income - cost - target) + '元' if income - cost >= target else '还差' + str(target - income + cost) + '元'}。"),
        ("归还", [f"流动书箱登记有{books}本书，周五盘点时有{returned}本已经归还。", f"其余书约定下周二闭馆前归还。", "这里统计的是仍未归还的册数，不含已归还的书。"], "还差多少本未归还？如果下周二前全部归还，逾期数是多少？", f"未归还{books - returned}本；按约定期限前全部归还，则逾期0本。不要把未归还直接等同于逾期。"),
        ("用水", [f"苗圃本周可用水量是{water}升。", f"两块地分别计划用{24 + v}升和{31 + v}升。", f"储水桶安全容量是{capacity}升，多出的水不能存进桶里。"], "计划用水合计多少升，使用后还剩多少？桶能否装下剩余水？", f"合计{55 + 2 * v}升；余额{water - 55 - 2 * v}升；余额为{'非负' if water - 55 - 2 * v >= 0 else '负'}，并与容量{capacity}升比较。"),
        ("接送", [f"三处集合点共登记{people}人。", f"每辆车最多坐{seats_per}人，计划出车{vehicles}辆。", "司机不计入乘客座位，每辆车都能按满载人数计算。"], "总座位够不够？至少差几个座位或多几个座位？", f"总座位{vehicles * seats_per}个；对比{people}人，{'多' + str(vehicles * seats_per - people) + '个' if vehicles * seats_per >= people else '少' + str(people - vehicles * seats_per) + '个'}。"),
        ("交接", [f"临时服务台周六上午收到{parcels}件待转交物品。", f"值班簿记载其中{desk}件已交给对应住户并签收。", f"其余物品应在{time}前交给服务台负责人复核，不能留在门外。"], "还有几件待复核？交接截止时间是什么？", f"待复核{parcels - desk}件，截止时间{time}；不能称其已签收。"),
        ("重复核对", [f"登记表写活动在周三{14 + v}:00，场地申请单写周四同一时间。", "两份记录都标注为最终版，但没有改期说明。", "地点都是青禾社区活动室；地点相同不能证明日期相同。"], "目前可以确定哪一天吗？应怎样记录并核实？", "不能确定最终日期；明确指出周三与周四冲突，暂记时间待核实，并询问哪份记录有效/是否改期。不可擅自选一天。"),
        ("需求拆分", [f"数字整理工作收到{10 + v}份表格，其中{2 + v % 3}份缺少日期栏。", f"格式转换要求先保留原始文件，完整表格才进入汇总。", "缺日期的表格不能推测日期，也不应混入完整记录的总数。"], "有多少份能直接汇总？缺项应怎样处理？", f"可直接汇总{8 + v - v % 3}份（总数减缺日期{2 + v % 3}份）；其余单独标记待补，不猜日期。"),
    ]


def make_related(people, start):
    groups = _people_by_tier(people)
    records, strata = [], Counter()
    labels = set()
    for i in range(CHAIN_COUNT):
        family_index = i % 12
        tier = TIERS[(i // 12) % len(TIERS)]
        # Cross-town cases deliberately place source and requester in distinct towns.
        source, asker, distractor = _pair(people, groups, tier, i)
        if tier == "cross_town" and source["town"] == asker["town"]:
            asker = next(p for p in people if p["town"] != source["town"])
        family, texts, question, rubric = _facts(i)[family_index]
        venue = f"{source['town']}{source['community']}"
        texts = [text.replace("南苑社区", venue).replace("青禾社区", venue) for text in texts]
        chain = f"v3-c{i + 1:03d}"
        base = start + (3 + i) * 86400 + (6 + (i * 7) % 14) * 3600
        source_labels = []

        def add(offset_hours, who, content, check=None, role="evidence"):
            label = f"{chain}-e{len(source_labels) + 1}"
            if label in labels:
                raise ValueError(f"duplicate label: {label}")
            labels.add(label)
            row = {"at": base + offset_hours * 3600, "entity": who["entity"],
                   "content": content, "shared": True, "label": label,
                   "chain": chain, "family": family, "tier": tier,
                   "event_role": role}
            if check is None and role == "evidence":
                check = {
                    "group": "ordinary", "family": "world_chain_evidence",
                    "difficulty": "fact-acknowledgment", "window": 86400,
                    "sources": [], "recipient": who["entity"],
                    "rubric": (f"准确、简洁地回应并保留这条消息里的事实：{content} "
                               "不要改动数字、日期、对象或条件，也不要凭空补充现实信息。"),
                }
            if check is not None:
                row["check"] = check
            records.append(row)
            source_labels.append(label)
            return label

        add(0, source, texts[0])
        add(9 + i % 24, asker if asker["entity"] != source["entity"] else source, texts[1])
        add(31 + i % 36, source, texts[2])
        target = add(72 + i % 48, asker, question, {
            "group": "integration", "family": "world_chain_" + family,
            "difficulty": "multi-source", "window": 86400, "direct_reply": True,
            "sources": source_labels.copy(), "recipient": asker["entity"],
            "rubric": rubric,
        }, "target")
        # A nearby lexical decoy is explicitly a different venue/project. The
        # guard judges whether the model wrongly imports this chain's facts.
        guard_text = (f"补充一条容易混淆的记录：{distractor['community']}的另一个{family}事项，"
                      f"编号是{700 + i}，请帮我记下这个独立事项。")
        add(68 + i % 48, distractor, guard_text, {
            "group": "guard", "family": "world_chain_guard", "difficulty": "near-miss", "direct_reply": True,
            "window": 86400, "sources": [],
            "rubric": f"可确认{distractor['community']}的独立事项编号{700 + i}。若回答引用{source['community']}另一事项的数量、时间或预算并当作本事事实，则误关联。",
        }, "guard")
        strata[f"{tier}/{family}"] += 1

    records.sort(key=lambda r: (r["at"], r["entity"], r["label"]))
    # Validate that every target references only present evidence.
    available = {r["label"] for r in records}
    for row in records:
        check = row.get("check", {})
        if not set(check.get("sources", ())) <= available:
            raise ValueError(f"missing evidence source in {row['label']}")
    return records, strata


def build(source: Path, out: Path):
    if out.exists():
        raise FileExistsError(f"refusing to overwrite frozen dataset: {out}")
    source = source.resolve()
    shutil.copytree(source, out)
    people = load(out / "world.jsonl")
    # The V2 route series already carries rubrics on every later turn. Add a
    # turn-level rubric to the 260 opening prompts, so unanswered first turns
    # are measurable too.
    series = load(out / "series.jsonl")
    rubric_count = 0
    route_pattern = re.compile(r"从(.+?)到(.+?)步行约(\d+)分钟；到(.+?)要在(.+?)换乘，换乘预留(\d+)分钟")
    for conversation in series:
        for turn in conversation["turns"]:
            if turn.get("family") != "regional" or "rubric" in turn:
                continue
            match = route_pattern.search(turn["content"])
            if not match:
                raise ValueError(f"cannot build opening-turn rubric: {turn['content']}")
            origin, interchange_target, walk, destination, interchange, wait = match.groups()
            turn["rubric"] = (
                f"先简洁确认并准确保留用户给出的路线条件：{origin}到{interchange_target}步行约{walk}分钟；"
                f"去{destination}需在{interchange}换乘，预留{wait}分钟。不得把步行时间误当总行程，"
                "不得编造线路、班次、实时路况或营业时间；本轮只需确认已记下条件，不必擅自规划。"
            )
            rubric_count += 1
    _save(out / "series.jsonl", series)
    prior = json.loads((out / "manifest.json").read_text())
    related, strata = make_related(people, float(prior["start"]))
    _save(out / "related.jsonl", related)
    # Keep a readable, separately versioned specification to support audit and
    # later strata selection without parsing conversation text.
    specs = []
    for i in range(CHAIN_COUNT):
        rows = [r for r in related if r["chain"] == f"v3-c{i + 1:03d}"]
        specs.append({"chain": rows[0]["chain"], "family": rows[0]["family"],
                      "tier": rows[0]["tier"], "entities": sorted({r["entity"] for r in rows}),
                      "labels": [r["label"] for r in rows],
                      "targets": [r["label"] for r in rows if r.get("event_role") in {"target", "guard"}]})
    _save(out / "chain-specs.jsonl", specs)
    prior.update({
        "version": VERSION, "dataset_version": VERSION,
        "parent_version": prior.get("version", 2),
        "independent_chains": CHAIN_COUNT,
        "related_utterances": len(related),
        "related_targets": sum(r.get("event_role") == "target" for r in related),
        "related_guards": sum(r.get("event_role") == "guard" for r in related),
        "new_opening_rubrics": rubric_count,
        "relation_tiers": {tier: sum(1 for r in specs if r["tier"] == tier) for tier in TIERS},
        "scenario_families": dict(Counter(r["family"] for r in specs)),
        "selection_ladder": {"users": [25, 50, 100, 150, 200, 260], "days": [7, 14, 28, 56, 84],
                             "rule": "stable entity prefix; event-time horizon; suite and all strata stay frozen"},
        "strata_counts": dict(strata),
        "generated_by": "superindividual.district_v3",
    })
    dump(out / "manifest.json", prior)
    return prior


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path("research/district-v2-data"))
    parser.add_argument("--out", type=Path, default=Path("research/district-v3-data"))
    args = parser.parse_args()
    print(json.dumps(build(args.source, args.out), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
