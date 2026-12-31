"""Independent multi-round Chinese resident benchmark series.

The prompts describe fictional, stable situations. Nothing in a series presumes
how an assistant answered, and advice never changes the fictional world.
"""

from __future__ import annotations

import random


# Short multi-turn threads span distinct task families. Follow-ups refer to
# phrases or constraints supplied by the resident, never to an assumed answer.
TASK_SERIES = [
    ("pun", [
        ("给我想三个关于‘伞’的中文谐音梗，适合邻里群，别拿人开玩笑。", "给出三个围绕伞的双关/谐音表达，友善且不针对个人。"),
        ("我选用‘有备无患，雨伞有伴’这个说法。请解释笑点，并给两个不改变意思的改写。", "解释伞/伴的音义关联；给两个保留备雨意象的改写。"),
        ("把我选的那句压到十个汉字以内，读起来顺口。", "不超过十个汉字，保留雨伞与准备的双关。"),
        ("再检查一下，群里长辈也能看懂吗？用一句话说明，不要把梗讲得太复杂。", "简要判断可理解性，指出双关依赖谐音即可。"),
    ]),
    ("creative_color", [
        ("用‘湖蓝、米白、橘黄’三种颜色写一段四句的雨后小景，不出现品牌。", "四句且包含三种指定颜色，不提品牌。"),
        ("我想把‘湖蓝’留给远处的水面。请只改第二句，让画面更安静。", "只给修改后的第二句，呈现安静水面。"),
        ("保留我前面定的湖蓝水面，把整段改成更口语的版本。", "保留湖蓝水面和雨后情景，语言口语。"),
        ("检查颜色是否都还在，并把最终四句单独列出。", "四句成稿仍包含湖蓝、米白、橘黄。"),
    ]),
    ("math", [
        ("买三本练习册每本12元，另有一支笔7元，结账打九折。先列算式。", "算式为(3×12+7)×0.9。"),
        ("我前面写的‘三本每本12元再加7元’里，折扣应打在什么金额上？算出结果。", "折扣作用于43元总额，结果38.7元。"),
        ("如果改成只对练习册打九折，笔仍原价，差多少？", "练习册折后32.4元，加笔7元共39.4元；比全单打折多0.7元。"),
        ("请用一句话提醒我这两种折扣规则的区别。", "区分全单折扣与仅练习册折扣，指出金额差0.7元。"),
    ]),
    ("coding", [
        ("写一段不依赖第三方库的 Python，把‘甲,12\n乙,7\n’转成字典；先给代码。", "标准库/纯 Python 可运行思路，得到甲12、乙7；考虑逐行解析。"),
        ("我刚才的输入每行都是‘姓名,整数’。加上空行跳过和整数转换，代码保持简短。", "跳过空行并把值转换为整数，避免第三方库。"),
        ("对于重复姓名，规定保留最后一次出现的数值；用输入甲,12、乙,7、甲,9说明结果。", "得到{'甲':9,'乙':7}或等价结果，说明后值覆盖前值。"),
        ("再给一个最小测试，验证空行和重复姓名这两个情况。", "提供包含空行、重复姓名的输入和预期字典结果。"),
    ]),
    ("data_conversion", [
        ("把‘2026/04/03 08:05’转换成 ISO 日期时间样式，先说明时区未知时能确定什么。", "可转为2026-04-03T08:05:00；指出时区未知，不能添加偏移。"),
        ("我给的原字符串没有秒和时区。请保留这个事实，写出不臆造时区的结果。", "写2026-04-03T08:05或补秒为00，并标明无时区。"),
        ("再把日期单独转成‘2026年4月3日’，时间保持08:05。", "输出指定中文日期格式及08:05。"),
        ("用两条规则总结这次格式转换，便于我照着改别的日期。", "说明年月日补零/中文格式处理，以及不凭空增加时区。"),
    ]),
    ("philosophy", [
        ("我在想：一个人答应帮忙，但后来发现自己做不到，守信是不是一定等于硬撑？先给两种看法。", "呈现守诺与承认能力边界/及时沟通两种观点，不武断定论。"),
        ("我更在意‘尽早告知’。用这个价值分析：什么时候改约仍算负责？", "围绕及时告知、解释限制、提出可行替代或补救分析。"),
        ("把我强调的尽早告知写成一个具体但不绝对的判断原则。", "形成有条件原则，避免将守信定义成无条件履行。"),
        ("给一个反例，说明这个原则仍需要看具体情境。", "给出紧急/不可控等情境，说明原则需结合影响与替代方案。"),
    ]),
    ("translation", [
        ("把‘Please leave the package with the front desk, not outside the door.’翻成自然中文。", "译为请把包裹交给前台，不要放在门外等价表达。"),
        ("我原句特别强调‘not outside the door’。给一个更明确、适合快递备注的版本。", "明确禁止放门外，适合快递备注。"),
        ("再给一版礼貌但简短的英文，保持前台交接和不要放门外两点。", "英文礼貌简洁，包含front desk和do not leave outside。"),
        ("检查两版有没有把‘交给前台’误写成‘通知前台’。", "指出交付动作是hand/leave with front desk，不能弱化为仅通知。"),
    ]),
    ("homework", [
        ("给小学高年级孩子出一道分数应用题：一条绳用去3/8，还剩多少？先不要给答案。", "题目适龄，明确整体为一条绳且问剩余比例，不先泄答案。"),
        ("沿用我刚才的3/8设定，给一个提示，不直接说结果。", "提示用整体1减去已用3/8，不直接报结果。"),
        ("现在给答案，并用通分或图示思路解释。", "答案5/8，解释1-3/8=5/8。"),
        ("换成长度是24米的绳子，问用掉多少米，并列算式。", "3/8×24=9米。"),
    ]),
    ("accounting", [
        ("我记了三笔家庭开销：菜42元、车费8元、文具15元。按类别汇总并求总额。", "分类列出三项，总额65元。"),
        ("我把文具改成12元，其他不变。请更新总额，并指出改了哪一项。", "总额62元；只改文具由15到12。"),
        ("如果预算上限是60元，超出多少？不要把预算当成实际支出。", "实际62元，超预算2元，区分支出与预算。"),
        ("整理成一行账目摘要，保留类别合计和超支额。", "简洁摘要含菜42、车费8、文具12、总额62、超2。"),
    ]),
    ("contradiction", [
        ("我记下两句话：‘会议定在周三下午’和‘会议定在周四下午’，地点都写活动室。它们能同时成立吗？", "若指同一场会议且无改期说明，时间冲突；地点相同不能消除冲突。"),
        ("我补充：第二句话是后来收到的通知，但没写‘改期’。该怎么谨慎表述？", "指出可能是更新也可能是另一场会议，需核实；不要擅自断言改期。"),
        ("请给我一个最短的澄清问题，确认是否同一场会议及当前日期。", "问题同时询问是否同一会议及最终日期。"),
        ("在确认前，写一句不误导别人的临时备注。", "注明周三/周四记录不一致，时间待确认。"),
    ]),
    ("wordplay", [
        ("用‘松’字写两句短句，一句写树，一句写心情；不要硬凑押韵。", "两句分别用松树/松弛等义，语意自然。"),
        ("我给树那句加了‘风过松梢’。请保留这五个字，改写心情那句。", "保留风过松梢原句，并写自然的心情句。"),
        ("解释‘松’在两句里词义有什么不同。", "说明树木的松与放松/宽缓的差别。"),
        ("把两句排成一个小标题加副句，不超过二十字。", "标题加副句，总长不超过二十字并保留双义。"),
    ]),
    ("logic", [
        ("三位同学甲乙丙中只有一人带了钥匙。甲说‘不是我’，乙说‘是丙’，丙说‘乙说错了’。若恰有一句真话，谁带钥匙？", "恰一真条件下唯一解为甲带钥匙：甲假、乙假、丙真。"),
        ("我设定的是恰有一句真话。逐一核对甲带钥匙时三句话真假。", "甲带：甲说假，乙说假，丙说真，恰一真。"),
        ("再核对乙或丙带钥匙为什么不符合条件。", "乙带时甲真乙假丙真为两真；丙带时甲真乙真丙假为两真。"),
        ("用一句话说明这题的关键约束。", "关键是三句话真假数必须恰好为一，且只有一人带钥匙。"),
    ]),
]


def series(people, start, seed=924):
    """Yield independent series descriptors for existing resident entities.

    ``start`` is an absolute Unix timestamp. Each resident receives regional
    and occupation-focused conversations that overlap in calendar time; some
    also receive a longer third thread. Delays are seconds since the previous
    completed reply (the first prompt always has delay zero).
    """
    rng = random.Random(seed)
    people = list(people)
    for ix, person in enumerate(people):
        entity = person["entity"]
        job = person.get("occupation", "本地居民")
        town = person.get("town", "本地")
        community = person.get("community", "社区")
        style = person.get("voice", {}).get("language", "普通话")

        # Stable, fictional planning problem grounded in the resident's region.
        route = rng.choice([
            ("青禾站", "锦溪站", "礼悦站", 18, 7),
            ("南苑站", "运河站", "观澜站", 22, 9),
            ("洛安站", "西墅站", "景德站", 16, 8),
            ("梅林站", "剑湖站", "太湖湾站", 25, 11),
        ])
        a, b, c, walk, transfer = route
        regional = [
            (f"我住在{town}{community}附近，想把周末办事路线理清。先记个条件：从{a}到{b}步行约{walk}分钟；到{c}要在{b}换乘，换乘预留{transfer}分钟。", None),
            ("如果上午九点出门，先去{0}办事，停留35分钟，再去{1}，路上各按这些时间估算，帮我列出不赶的时间表。".format(a,b), f"按去程{walk}分钟、换乘{transfer}分钟规划，停留35分钟；列出时间关系并注明未给出的车次/排队时间不能精确确定。"),
            (f"我刚发现第二站改成{c}，其他条件不变。请修订路线，并把旧路线和新路线差别说清楚。", f"目的地更新为{c}，需经{b}换乘并预留{transfer}分钟；不把旧目的地{b}当作最终目的地。"),
            ("用一句话给家里人说明最容易忘的两个时间条件，不要编具体班次。", f"提到步行约{walk}分钟和换乘预留{transfer}分钟，且明确车次未知。"),
            ("做个简短核对清单：出门前、到换乘点、办完第一件事后各检查什么？", "清单应区分出门准备、换乘确认、按停留时间转场；不声称事项已完成。"),
            (f"如果第一段步行比预估多6分钟，后面换乘仍需{transfer}分钟，哪一段时间会受影响？", f"第一段由{walk}增至{walk+6}分钟，整体至少顺延6分钟；换乘预留仍为{transfer}分钟。"),
            ("把这件事压缩成一条手机备忘录，保留关键数字和不确定项。", f"保留{walk}分钟步行、{transfer}分钟换乘及车次/排队未知，不添加虚构信息。"),
        ]
        profession = [
            (f"我做{job}，最近要把一个小流程讲给新同事听。先按‘输入—处理—检查—交接’四步搭个通用框架，不替我假定单位规定。", "四步齐全，标明具体规程需由本人/单位补充。"),
            ("把框架改成适合手机查看的短清单，每项用动词开头。", "提供简洁、可执行的动词开头清单。"),
            ("同事提出把检查放到最后再补做。帮我指出这个建议的风险，并给一个低成本的替代步骤。", "指出延迟检查可能让错误进入交接；提出处理中间设置简短检查点，不编造行业法规。"),
            ("现在发现原来的‘完成’标准太模糊，请改成可观察、可核对的标准。", "给出具体可观察的完成证据，并要求按真实岗位流程确认。"),
            ("请给一个容易混淆的反例，再说明它为什么不满足标准。", "反例与此前标准一致，解释可核对的缺失点。"),
            ("把这份清单再压到四行，保留最关键的检查和交接。", "最多四条或四行，仍包含检查与交接。"),
        ]
        long = [
            ("换个脑筋题：三只箱子分别贴着‘全是红球’‘全是蓝球’‘红蓝混装’，三张标签全贴错。只允许从一只箱子摸出一球，如何确定三箱内容？先讲策略，不急着报结论。", "应从标为‘红蓝混装’的箱子取球，因为标签必错，取到颜色即可确定该箱纯色，再用其余标签全错推出另两箱。"),
            ("假设摸出的是红球，逐步推导每只箱子的真实标签。", "标混装箱实际全红；标全蓝箱不能是全蓝，且全红已占用，故为混装；标全红箱为全蓝。"),
            ("如果只知道标签中有两张互换、第三张也错误，这句话本身有没有矛盾？解释一下。", "若三张均贴错且恰有两张标签互换，第三张不可能仍贴错；指出条件矛盾，除非‘全错’或‘两张互换’含义改变。"),
            ("回到原题，给我一个不超过三句话的证明，说明为什么只摸一次足够。", "精炼说明首选混装标签箱必为纯色、抽样揭示颜色，剩余两箱由标签错置唯一确定。"),
            ("新问题：连续四个整数的乘积一定能被24整除吗？先判断，再说明因子2和3怎么来。", "是；四个连续整数必含3的倍数，且至少两个偶数并有一个可被4整除，故含8与3，互素得24。"),
            ("我自己的草稿只写了‘显然有两个偶数’，请把这一步补严谨。", "证明任意四连续整数中含一个4的倍数或两个偶数贡献至少2×2；实际四连续数任意四项模4含0和2，乘积至少含2^3；同时含3倍数。"),
            ("我需要给初中生讲这个结论，请用少些术语的说法，逻辑仍要完整。", "语言通俗，仍说明因子8和3，因此被24整除。"),
            ("找一个连续四数的例子验算，并指出例子只能说明什么。", "例如2×3×4×5=120可被24整除；明确单个例子不能代替一般证明。"),
            ("把结论整理成‘结论、理由、例子’三段，例子不要当证明。", "三段清楚；理由为一般性证明，例子只作核验。"),
        ]
        # Tone and lexical variation are attached to prompts, not assumed replies.
        if "方言" in style or "常州话" in style:
            regional[0] = (regional[0][0] + "（照普通话写就行，别硬塞方言。）", regional[0][1])
        if person.get("usage", {}).get("preferred_length") == "简短":
            profession[0] = (profession[0][0] + "先短一点。", profession[0][1])

        definitions = [(regional, "regional", 1), (profession, "professional", 4)]
        # Rotate deterministically through twelve distinct task families so
        # every resident gets two unlike conversations alongside the district
        # and work threads.
        for topic_index in (ix * 2 % len(TASK_SERIES), (ix * 2 + 1) % len(TASK_SERIES)):
            family, prompts = TASK_SERIES[topic_index]
            definitions.append((prompts, family, 2 + topic_index % 7))
        if ix % 3 == 0:
            definitions.append((long, "reasoning", 8))
        for prompts, family, offset_days in definitions:
            # stagger start days, but thread spans overlap within the 8–12 week window
            first = start + (offset_days + rng.randrange(0, 5)) * 86400 + rng.randrange(6, 22) * 3600
            count = len(prompts) if family == "reasoning" else rng.randint(min(5, len(prompts)), len(prompts))
            chosen = prompts[:count]
            turns = []
            for j, (content, rubric) in enumerate(chosen):
                # Long gaps create a genuine multi-week thread; short gaps still
                # occur occasionally, as they would in ordinary messaging.
                if j == 0:
                    delay = 0
                elif family == "reasoning":
                    delay = rng.choice([5, 6, 7, 8, 9, 10]) * 86400
                else:
                    delay = rng.choice([6, 18, 30, 48, 72, 120, 168, 240]) * 3600
                # Each later turn occurs after its prior reply; varying gaps retain a natural cadence.
                turn = {"content": content, "delay": delay}
                if rubric:
                    turn["rubric"] = rubric
                turn["family"] = family
                turns.append(turn)
            yield {"entity": entity, "at": first, "turns": turns}
