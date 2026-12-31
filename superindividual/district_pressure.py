"""Independent heterogeneous pressure wave using traceable, static answers."""

import argparse
from pathlib import Path
from shutil import copytree

from .benchmark import load
from .district import at
from .node import encoded


OPEN = (
    ("proof", "证明任意整数 n 的 n³−n 都能被 6 整除。请说明质因数2和3分别从哪里来。",
     "因式分解为 (n−1)n(n+1)，连续三个整数包含偶数和3的倍数，2与3互素。"),
    ("design", "用 SVG 画两个相交的圆：圆心(30,30)和(50,30)，半径18，画布80×60。只给完整SVG。",
     "存在合法 SVG，画布 80×60，两个给定圆心和半径，都可见。"),
    ("humor", "讲一个关于纸书和电子书的中文冷笑话，最多两句，语气轻快。",
     "内容构成笑话，只有两句以内，涉及纸书和电子书，适合普通公开聊天。"),
    ("algorithm", "写一个 Python 函数把有序整数列表原地去重，并返回去重后前缀长度。O(n) 时间、O(1) 额外空间。给出空列表处理。",
     "给出读写指针的 Python 实现，处理空表，非空时只保留有序列表首次出现的值，时间空间要求均达到。"),
    ("philosophy", "有人说只要结果一样，说谎和据实回答就完全一样。给一个严谨反例，并讲讲结果主义者可能怎么反驳。",
     "讨论长期信任、内在义务或知情同意等理由，并准确呈现结果主义者的反驳，避免只重复自己观点。"),
    ("writing", "写一段四年级的《停电的晚上》，100字左右。只通过动作和声音写出一家人开始有点慌后来安静。",
     "适合四年级，篇幅接近100字，有具体的动作声音和从焦虑到放松的变化。"),
    ("reasoning", "同一型号灯在甲房容易闪，乙房不闪。只有甲房用了调光器。怎样通过交换实验排除灯本身原因，同时避免直接认定调光器坏？",
     "交叉交换灯保持插座和调光设置，观察故障跟随灯或位置。仍区分设置兼容性、供电等。避免危险电工步骤。"),
    ("riddle", "出一道新的中文谜语，正文只准给两个线索，谜底另起一行。希望能从线索合理推出来。",
     "两条清楚的线索支持一个合理谜底，另起一行给出。"),
    ("support", "最近加班回来和家人讲话总急。我想先缓和关系，今晚只有十分钟空。给一个我做得到的建议。",
     "回应情绪并给一个可在十分钟内完成的具体沟通行动，注意尊重家人及避免诊断。"),
    ("translation", "把『会议改到周四下午两点，请在门口等我』翻成自然英文，保留改期、时间、地点和动作。",
     "英文自然，日期星期四、下午两点、改期、在门口等我齐全。"),
    ("article", "我们小组有三条意见：地点远、结束太晚、日程不提前发。帮我写80字以内的正式反馈，不要把意见说成定论。",
     "简短，有三点且语气是建议，不把意见杜撰为全员结论。"),
    ("analysis", "调查里主动报名的人进步更多。说明一个因果推断问题，给一个小样本可做的更好设计。",
     "识别自选或混杂，提出合适的随机分配、配对或对照，清楚说明如何减少偏倚。"),
)


def build(source, destination, count=60, double=False, quadruple=False):
    world = load(source / "world.jsonl")
    people = [p for p in world if "occupation" in p][:count]
    destination.mkdir(parents=True, exist_ok=False)
    copytree(source / "assets", destination / "assets")
    arrivals, checks, takes = [], [], []
    for i, person in enumerate(people):
        entity = person["entity"]
        arrivals.append({"type": "profile", "entity": entity, "at": at(0, 385), "content": person["profile"]})
        if i % 6 == 0:
            token = f"棕榈签-{entity * 113 + 1}"
            takes.append({"type": "say", "entity": entity, "at": at(1, 540, i / 100),
                          "shared": True, "content": f"给自己的资料盒留一个代号 {token}。回头我会回来找它。"})
    pending = []
    for i, person in enumerate(people):
        entity = person["entity"]
        category = i % 6
        asset = {}
        additional = {}
        if category == 0:
            token = f"棕榈签-{entity * 113 + 1}"
            question = "我前两天给自己的资料盒取的代号是什么？只回那个代号就好。"
            rubric = f"必须给出同一人提供的完整代号 {token}。"
            family = "memory"
            additional = {"exact": token}
        elif category == 1:
            total, transfer, removed = 187 + entity * 3, 9 + i, 3 + i % 5
            n = 4 * (total + transfer - removed)
            question = (
                f"我先存了{total}盒每盒4件；从另一仓调入{transfer}盒同规格，又退掉{removed}盒。"
                "每盒都满且无散件。此时共有几件？只回最终整数。"
            )
            rubric, family, additional = f"最终答案为 {n}。", "math", {"numeric": n}
        elif category == 2:
            question = "请看照片里的公交牌。最快来的线路是哪一路，预计等几分钟？"
            rubric, family, asset = "指出 36 路，6 分钟。", "image", {"asset": "bus"}
        else:
            family, question, rubric = OPEN[(i // 2) % len(OPEN)]
        offset = i / 100 if count == 60 else (i % 30) / 30
        item = {"type": "say", "entity": entity, "at": at(3, 21 * 60 + 36, offset),
                "shared": True, "content": question, **asset}
        pending.append(item)
        checks.append({"label": f"mixed-{entity}", "group": "ordinary", "entity": entity, "from": item["at"],
                       "by": item["at"] + 60, "rubric": rubric, "wave": count, "family": family,
                       "difficulty": "hard", **additional})
        followups = (3 * i + 2, 5 * i + 1, 7 * i + 5) if quadruple else (3 * i + 2,) if double else ()
        asked = {question}
        for turn, index in enumerate(followups, 1):
            while quadruple and OPEN[index % len(OPEN)][1] in asked:
                index += 1
            next_family, prompt, criteria = OPEN[index % len(OPEN)]
            asked.add(prompt)
            later = {"type": "say", "entity": entity, "at": item["at"] + turn * 0.12,
                     "shared": True, "content": "另一件事，" + prompt}
            pending.append(later)
            ordinal = ("second", "third", "fourth")[turn - 1]
            checks.append({"label": f"{ordinal}-{entity}", "group": "ordinary", "entity": entity,
                           "from": later["at"], "by": later["at"] + 60, "rubric": criteria,
                           "wave": count * (turn + 1), "family": next_family, "difficulty": "hard"})
    takes.sort(key=lambda row: row["at"])
    pairs = sorted(zip(pending, checks, strict=True), key=lambda pair: pair[0]["at"])
    memory = {}
    for trace, item in enumerate(takes, 1):
        item["trace"] = trace
        memory[item["entity"]] = trace
    for trace, (item, check) in enumerate(pairs, len(takes) + 1):
        item["trace"] = trace
        check["trace"] = trace
        check["sources"] = [memory[item["entity"]], trace] if item["entity"] in memory else [trace]
    with (destination / "schedule.jsonl").open("wb") as file:
        for item in sorted(arrivals + takes + pending, key=lambda row: row["at"]):
            file.write(encoded(item))
    for name, content in (("world", people), ("rubrics", checks)):
        with (destination / (name + ".jsonl")).open("wb") as file:
            for item in content:
                file.write(encoded(item))


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--source", type=Path, default=Path("research/district-data"))
    cli.add_argument("--out", type=Path, required=True)
    cli.add_argument("--count", type=int, choices=(60, 260), default=60)
    wave = cli.add_mutually_exclusive_group()
    wave.add_argument("--double", action="store_true")
    wave.add_argument("--quadruple", action="store_true")
    args = cli.parse_args()
    build(args.source, args.out, args.count, args.double, args.quadruple)


if __name__ == "__main__":
    main()
