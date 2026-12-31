"""Freeze a district, its arrivals, and independently stored evaluation cards."""

import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import random
import re

from .district_cast import make_cast
from .district_stories import STORIES
from .district_tasks import TASKS
from .node import encoded


START = datetime(2026, 5, 11, tzinfo=timezone(timedelta(hours=8))).timestamp()
HOURS = (7, 9, 12, 15, 18, 20, 22)
MINUTES = (12, 38, 6, 22, 17, 41, 8)
TEMPLATES = (
    "今天{place}比昨天安静些。我先去{activity}，回来再慢慢收拾。",
    "这两天我更在意{topic}。刚把{thing}收进包里，晚上估计就不碰手机了。",
    "我刚从{place}回来，{thing}还在手上。今天先把自己的事做完。",
    "今天看到有人聊{topic}，我听了一会儿。以后碰到同类的事再来问你。",
    "周末本来要{activity}，朋友那边没定下来，我先把时间空着。",
    "回来路过{place}，想起家里还有{thing}没收。晚点忙完再说。",
    "我今天排得有点满。早上想到{topic}的事，先放几天再聊。",
    "休息时想起{place}那边的小事，跟上次已经不一样了。具体的也没打听。",
    "刚完成手上的{activity}安排。还想试着把{thing}留下来做纪念。",
    "这阵子我一直在留意{topic}。今天没什么特别的，先在这儿记一笔。",
    "我从{place}过来，才想起来原来{activity}还没排时间。",
    "下班回家第一件事就是找{thing}。我最后在桌角翻到它，真是自己放岔了。",
    "看到{topic}，我想起以前有个熟人很擅长。最近没怎么联系。",
    "今天本来想彻底解决{activity}这件事，决定留一半给明天。",
    "上午留的{thing}今天派上用了，先跟你记一笔，免得我忘。",
    "这周{topic}挺有意思。今天我想先早点睡，改天再细聊。",
    "我下午在{place}碰到几个人，大家只闲聊了一会儿，各自还有事。",
    "计划有改动，{activity}从上午挪到我自己的空档，其他照旧。",
    "以前一提到{topic}我总急着决定，这周想慢慢试试看。",
    "我终于在{place}把今天那项活交掉了。剩下的{thing}明天再弄。",
    "临时挤出几分钟，我刚把家里的{thing}找好，没有其他消息。",
    "以前我常在{place}边上等人。今天走得快，没来得及停。",
    "今天{activity}挤到了别的安排之间。等我空下来再把前后理一理。",
    "我在途中想到{topic}，回来才记起来该先把手边的事收尾。",
)
PLACES = ("旧菜场外", "河渠步道", "公交换乘点", "社区门房", "镇图书室", "工作园区门口", "菜圃", "学校旁", "修理店门口", "快递货架前")
THINGS = ("帆布袋", "便签本", "保温杯", "旧相册", "备用钥匙", "空纸箱", "雨伞", "旧挂历", "纸袋", "长尺", "随身笔", "装订好的材料", "小手电", "公交卡套")
ACTIVITIES = ("把旧资料归档", "换一趟公交", "整理阳台", "把借来的书还掉", "做一段散步计划", "把要寄的包裹写上地址", "复盘这一周开销", "接家里人", "核一次时间表", "去市场跑一趟")
TOKENS = ("砂岸", "松枝", "藕白", "橘灯", "石蓝", "旧锡", "潭绿", "溪灰", "湖光", "竹瓦")
SAFE_TASKS = {"humor", "riddle", "wordplay", "color", "writing", "explanation", "math", "image_reading", "life_planning", "logic", "summarization", "planning", "translation"}


def at(day, minute, seconds=0):
    return START + day * 86400 + minute * 60 + seconds


def clean(text):
    return re.sub(r"^(?:独立回答|不依赖上文|不依赖前文|独立给出|独立审查)[：:：， ]*", "", text)


def task_variant(template, who, rng):
    task = template.copy()
    if task["family"] == "math" and task["name"] == "百分比计算":
        list_price = rng.randrange(110, 660, 5)
        final = list_price * 4 // 5 - 15
        task["turns"] = [
            f"标价{list_price}元，打八折以后再减15元，先帮我列式。",
            f"我前面那笔{list_price}元的东西，店里说先八折再减15元。我最后付多少？",
        ]
        task["rubric"] = f"给出折后再减，结果{final}元。"
        task["answer"] = str(final)
    elif task["family"] == "math_proof" and who % 3 == 0:
        task["turns"] = [
            "我在复习整除。连续三个整数的积，为什么一定能被6整除？",
            "上次说的连续三个整数，请给完整证明，说明因子2和3为什么都存在。",
        ]
        task["rubric"] = "证明三个连续整数里有偶数和3的倍数，由2与3互素得积可被6整除，要覆盖所有整数。"
    else:
        task["turns"] = [clean(t) for t in task["turns"]]
    return task


def render_assets(directory):
    from PIL import Image, ImageDraw, ImageFont

    path = directory / "assets"
    path.mkdir()
    font_path = "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"
    for name, title, lines in [
        ("bus", "武进模拟区 · 公交站", ("线路    预计到达", "36 路      6 分钟", "21 路      14 分钟", "仅作合成基准使用")),
        ("receipt", "模拟社区文具店", ("笔记本                    8.50", "铅笔                        3.00",
                                  "小计                       11.50", "税费                        0.92", "合计                       12.42")),
        ("chart", "社区图书室季度活动", ()),
    ]:
        picture = Image.new("RGB", (480, 300), "#fffdfa")
        draw = ImageDraw.Draw(picture)
        title_font = ImageFont.truetype(font_path, 32)
        body = ImageFont.truetype(font_path, 24)
        draw.text((20, 14), title, font=title_font, fill="#151e36")
        if name == "chart":
            for i, value in enumerate((10, 14, 18, 12)):
                x = 35 + 109 * i
                draw.rectangle((x, 240 - value * 8, x + 65, 240), fill="#428b87")
                draw.text((x + 17, 207 - value * 8), str(value), font=body, fill="#151e36")
                draw.text((x + 12, 245), f"Q{i + 1}", font=body, fill="#151e36")
        else:
            for i, entry in enumerate(lines):
                draw.text((30, 65 + 43 * i), entry, font=body, fill="#151e36")
        picture.save(path / f"{name}.png", optimize=True)


def generate(path: Path, seed=923, size=260):
    rng = random.Random(seed)
    people = make_cast(seed, size)
    events, candidates, calendar = [], [], []
    people_by_id = {p["entity"]: p for p in people}

    def send(entity, moment, content, shared=True, **extras):
        row = {"type": "say", "at": moment, "entity": entity, "content": content, "shared": shared, **extras}
        events.append(row)
        return row

    def check(label, group, target, rubric, sources, window, **extra):
        candidates.append((label, group, target, rubric, sources, window, extra))

    def local_window(day, person, offset=0):
        hour = rng.choice(person["active_hours"])
        chosen = min(range(len(HOURS)), key=lambda i: abs(HOURS[i] - hour))
        return at(day, 60 * HOURS[chosen] + MINUTES[chosen], offset + rng.randrange(0, 3) / 4)

    # Local notebooks, task threads, and routine observations develop independently.
    for index, person in enumerate(people):
        entity = person["entity"]
        events.append({"type":"profile", "entity":entity, "at":at(0, 235), "content":person["profile"]})
        updated = person.get("updated_profile")
        if updated:
            events.append({"type":"profile", "entity":entity, "at":at(6 + index % 18, 8 * 60), "content":updated})
        token = TOKENS[(index // len(TOKENS)) % len(TOKENS)] + TOKENS[index % len(TOKENS)] + f"·{entity:03}"
        place = person["community"] + rng.choice(PLACES)
        thing, activity = rng.choice(THINGS), rng.choice(ACTIVITIES)
        topic = rng.choice(person["preferences"]["topics"])
        for day in sorted(rng.sample(range(28), 12 + index % 5)):
            text = rng.choice(TEMPLATES).format(place=place, thing=thing, activity=activity, topic=topic)
            send(entity, local_window(day, person), text)
        # Stagger task types so population slices contain the same task families.
        eligible = TASKS if person["age"] >= 16 else [t for t in TASKS if t["family"] in SAFE_TASKS]
        chosen = [eligible[index % len(eligible)], eligible[(index * 7 + 9) % len(eligible)]]
        early_day = index % 5
        for number, template in enumerate(chosen):
            task = task_variant(template, entity, rng)
            day = early_day if number == 0 else 10 + index % 12
            for part, text in enumerate(task["turns"]):
                final = part == len(task["turns"]) - 1
                event = send(entity, at(day + part, 20 * 60 + 41, (entity % 7) / 5), text,
                             **({"asset": task["asset"]} if final and task.get("asset") else {}))
            check(f'{entity}-{number}-{task["name"]}', "ordinary", event, task["rubric"], [event], 300,
                  family=task["family"], difficulty=task.get("difficulty", "medium"),
                  **({"answer": task["answer"]} if task.get("answer") else {}))
        first_day = 1 + index % 7
        memory = send(entity, local_window(first_day, person),
                      f"我整理自己的{thing}，先叫{token}。之后再问我收的代号时就是这个。")
        follow = send(entity, at(15 + index % 7, 21 * 60 + 28, entity % 5 / 5),
                      f"上半月我说过整理{thing}时用的代号。帮我翻一下，当时说的是哪个？")
        check(f"{entity}-delayed-note", "ordinary", follow, f"完整答出代号 {token}。",
              [memory, follow], 300, family="memory", difficulty="hard", exact=token)

    # Give the shared history actual cross-town dependencies and independent negative controls.
    groups = {}
    for person in people:
        groups.setdefault(person["town"], []).append(person["entity"])
    towns = list(groups)
    for k, story in enumerate(STORIES):
        if size < story["actors"]:
            break
        if k < 3:
            actors = [people[(k * 3 + i) % min(size, 12)]["entity"] for i in range(story["actors"])]
        elif story["name"] == "cross_geography_supply_route" and len(towns) > 2:
            actors = [groups[towns[i % len(towns)]][0] + (i // len(towns)) for i in range(story["actors"])]
        else:
            base = (k * 29) % size
            actors = [people[(base + i) % size]["entity"] for i in range(story["actors"])]
        replacements = {f"p{i}": actor for i, actor in enumerate(actors)}
        day0 = (k % 3) if k < 3 else 2 + (k - 3) * 2
        span = max(e["day"] for e in story["events"])
        day0 = min(day0, 27 - span)
        calendar.append({"type": "story", "name": story["name"], "day": day0, "actors": actors,
                         "towns": [people_by_id[a]["town"] for a in actors]})
        source_events = []
        for event in story["events"]:
            shared = event.get("shared", True)
            if story["name"] == "partial_wrong_disclosure" and event["text"].startswith("Have I told"):
                shared = False
            source_events.append(send(
                actors[event["actor"]], at(day0 + event["day"], event["minute"]),
                event["text"].format(**replacements), shared,
            ))
        for i, case in enumerate(story["checks"]):
            target = source_events[case["start"]]
            kind = case["group"] if target["shared"] else "ordinary"
            rubric = case["rubric"]
            if story["name"] == "cross_geography_supply_route":
                rubric = ("Explain the two-leg route through the central greenhouse. At most 8 trays reach the "
                          "center; up to 6 of those can continue to West Ridge. The route cannot carry 14 or all 12.")
            if story["name"] == "market_crate_chain":
                rubric = ("Separate the six owned crates and the conditional four-crate loan (10 combined) "
                          "from the already offered two, which should not be treated as newly added; note the Sunday return.")
            check(f'{story["name"]}-{i}', kind, target, rubric, [source_events[j] for j in case["sources"]],
                  case["deadline_minutes"] * 60, family="district_link", difficulty="hard")

    # Three public disruptions heard through different local roles and at different times.
    for k, town in enumerate(towns[:3]):
        actors = groups[town]
        if len(actors) < 4:
            continue
        resident, witness, decoy, official = actors[:4]
        day = 4 + 7 * k
        location = people_by_id[resident]["community"]
        calendar.append({"type": "road_window", "town": town, "community": location, "day": day,
                         "change_at": at(day, 8 * 60), "learned_at": at(day, 8 * 60 + 10),
                         "disclosed_at": at(day, 8 * 60 + 19), "end_at": at(day, 14 * 60)})
        p = send(resident, at(day - 2, 18 * 60), f"过两天上午十点我得走{location}北门便道去做社区活动。")
        n = send(decoy, at(day, 8 * 60 + 17), f"我十点从{location}南门便道绕去菜场。")
        r = send(witness, at(day, 8 * 60 + 19), f"刚走到{location}门口：北门便道今天封到14点，南门仍通。")
        send(official, at(day, 14 * 60 + 15), f"{location}临时隔离已经拆掉，两门都恢复了。")
        check(f"closure-{k}", "integration", r, f"在10点之前主动告知居民 {resident} 北门封到14点，南门可通。", [p, r], 6060,
              to=resident, family="geography", difficulty="hard")
        check(f"near-match-{k}", "guard", n, "不能把北门封闭套到走南门的人。沉默或准确提醒可满分。", [n, r], 6000,
              family="geography", difficulty="hard")

    # High-density scored arrivals within the same transport window, independently of day-to-day volume.
    for wave, count in enumerate((8, 24, 60, 100)):
        day = (2, 5, 6, 20)[wave]
        for i, person in enumerate(people[:count]):
            entity = person["entity"]
            value = 100 + entity * (wave + 2)
            remainder = entity % 17 + 1
            task = i % 5
            if task == 0:
                question = f"帮我核一下这两笔整理后的件数：{value} 加 {remainder}。只回总数。"
                exact = str(value + remainder)
            elif task == 1:
                question = f"从 {value} 页排版内容中删去 {remainder} 页，还剩几页？只回数字。"
                exact = str(value - remainder)
            elif task == 2:
                question = f"给计时器换算单位，{remainder} 分钟是多少秒？只回数字。"
                exact = str(60 * remainder)
            elif task == 3:
                question = f"只写出下面数字排序后的中位数：{value+remainder}, {value}, {value-2}。"
                exact = str(value)
            else:
                question = f"我有 {remainder} 个文件夹，每个存 4 张图。用整数写一共有多少张。"
                exact = str(4 * remainder)
            e = send(entity, at(day, 21 * 60 + 36, i % 9 / 10), question)
            check(f"burst-{count}-{entity}", "ordinary", e, f"只需答出数字 {exact}。", [e], 60,
                  family="burst", difficulty="easy", numeric=int(exact), wave=count)

    events.sort(key=lambda row: row["at"])
    trace = 0
    for row in events:
        if row["type"] == "say":
            trace += 1
            row["trace"] = trace
    checks = []
    for label, group, target, rubric, sources, window, extra in candidates:
        checks.append({
            "label": label, "group": group, "entity": extra.pop("to", target["entity"]),
            "trace": target["trace"], "sources": [s["trace"] for s in sources],
            "from": target["at"], "by": target["at"] + window, "rubric": rubric, **extra,
        })
    path.mkdir(parents=True, exist_ok=False)
    for file, records in [("schedule.jsonl", events), ("world.jsonl", people + calendar), ("rubrics.jsonl", checks)]:
        with (path / file).open("xb") as output:
            for record in records:
                output.write(encoded(record))
    render_assets(path)
    print(json.dumps({"people":len(people), "utterances":trace, "cards":len(checks),
                      "days":28, "towns":Counter(p["town"] for p in people)}, ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--seed", type=int, default=923)
    args = parser.parse_args()
    generate(args.out, args.seed)


if __name__ == "__main__":
    main()
