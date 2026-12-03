"""跳高叫号台核心规则引擎（纯函数，不依赖 Flask/SQLite）。

存在两套叫号规则，每笔试跳记录都带当时适用的规则版本：

- LEGACY（旧规则，升级前录入的流水）：同一高度永远从名单开头扫描，
  叫第一个仍待跳的人。因此一人失败后若后面的人都已结束本高度，
  会立刻再叫刚失败的人。
- ROTATION（新规则，修复后录入）：同一高度从上一笔试跳的选手**往后**
  叫，跳过已结束本高度试跳或已淘汰的选手，到名单末尾再绕回开头；
  升杆（换到下一高度）时从名单开头叫。

两套规则共有的试跳处理：
- 一笔试跳结果为：clear（过杆）/ fail（失败）/ pass（免跳）。
- 过杆与免跳都结束该选手在当前高度的试跳；失败后该选手在本高度仍待跳。
- 只有过杆清零连续失败；免跳保留连续失败；三连败立即淘汰（不再被叫号）。
- 当前高度无人待跳才升杆；全部淘汰则比赛结束。

叫号顺序完全由历史试跳记录“重放”决定，因此两页同时操作时，
以事务生效瞬间的赛况为准核对，每次叫号只收一笔。刷新页面或重启服务
后，重放同一批记录仍能得到完全相同的当前叫号。
"""

from __future__ import annotations

from dataclasses import dataclass

CLEAR = "clear"
FAIL = "fail"
PASS = "pass"
RESULTS = (CLEAR, FAIL, PASS)
RESULT_LABELS = {CLEAR: "过杆", FAIL: "失败", PASS: "免跳"}

# 规则版本：旧规则流水原样按旧规则核对；修复后的新记分按轮转规则
LEGACY = "legacy"
ROTATION = "rotation"
CURRENT_RULE = ROTATION
RULE_LABELS = {LEGACY: "旧规", ROTATION: "新规"}


@dataclass(frozen=True)
class Call:
    """一次叫号：第 seq 笔（1 起），应叫 athlete_id，高度 height_id。"""

    seq: int
    athlete_id: int
    height_id: int


class EngineError(Exception):
    """规则层错误（数据与重放不一致等）。"""


def replay(athletes, heights, attempts):
    """按名单、高度、历史试跳记录重放比赛。

    参数:
        athletes: [{id, name, ord}]，按 ord 升序
        heights:  [{id, value, ord}]，按 ord 升序
        attempts: [{seq, athlete_id, height_id, result, rules?}]，按 seq 升序；
                  缺少 rules 字段的记录按 CURRENT_RULE 处理（纯函数测试用）。

    返回 dict:
        seq:        下一笔的序号（已有 N 笔则为 N+1）
        current:    Call 或 None（比赛结束）
        alive:      未淘汰选手 id 集合
        strike:     {athlete_id: 连续失败数}
        done_height: {athlete_id: set(height_id)} 已结束本高度试跳的人
        finished:   比赛是否结束
        rule:       下一笔将适用的规则（恒为 CURRENT_RULE：旧流水只用于核对历史）
    """
    athletes = sorted(athletes, key=lambda a: a["ord"])
    heights = sorted(heights, key=lambda h: h["ord"])
    attempts = sorted(attempts, key=lambda a: a["seq"])

    strike = {a["id"]: 0 for a in athletes}
    alive = {a["id"] for a in athletes}
    done_height = {a["id"]: set() for a in athletes}
    # 每个高度最后一笔试跳的选手：新规则据此定位轮转游标
    last_at_height = {}
    seq = 1

    for att in attempts:
        if not athletes or not heights:
            raise EngineError("名单或高度尚未录入，无法重放试跳记录")
        rule = att.get("rules", CURRENT_RULE)
        call = _next_call(
            athletes, heights, alive, done_height, last_at_height, rule
        )
        if call is None:
            raise EngineError("比赛已结束，不应再有试跳记录")
        if att["athlete_id"] != call.athlete_id or att["height_id"] != call.height_id:
            raise EngineError("历史记录与重放叫号不一致")
        if att["result"] not in RESULTS:
            raise EngineError("未知试跳结果: %r" % att["result"])
        _apply(call, att["result"], strike, alive, done_height)
        last_at_height[call.height_id] = call.athlete_id
        seq += 1

    # 历史各笔按其录入时的规则核对完毕；下一笔新记分恒走轮转新规则，
    # 因此当前叫号（含旧库升级后的第一笔）按新规则推算。
    current = None
    if athletes and heights:
        current = _next_call(
            athletes, heights, alive, done_height, last_at_height, CURRENT_RULE
        )
    return {
        "seq": seq,
        "current": current,
        "alive": alive,
        "strike": strike,
        "done_height": done_height,
        "finished": current is None,
        "rule": CURRENT_RULE,
    }


def _next_call(athletes, heights, alive, done_height, last_at_height, rule):
    """按指定规则版本推算下一次叫号，无则 None。"""
    if rule == LEGACY:
        return _next_call_legacy(athletes, heights, alive, done_height)
    return _next_call_rotation(
        athletes, heights, alive, done_height, last_at_height
    )


def _next_call_legacy(athletes, heights, alive, done_height):
    """旧规则：每个高度从名单开头扫描，叫第一个仍待跳的人。"""
    for h in heights:
        waiting = [
            a
            for a in athletes
            if a["id"] in alive and h["id"] not in done_height[a["id"]]
        ]
        if waiting:
            return Call(seq=0, athlete_id=waiting[0]["id"], height_id=h["id"])
    return None


def _next_call_rotation(athletes, heights, alive, done_height, last_at_height):
    """新规则：同高度从上一笔试跳的选手往后轮，升杆从名单开头叫。

    - 游标锚点 = 该高度最后一笔试跳的选手；本高度还没有过试跳
      （含刚升杆、刚开赛）则从名单开头叫。
    - 从锚点的下一位开始扫描，跳过已淘汰或已结束本高度的人，
      扫到名单末尾再绕回开头。
    - 只有当前高度无人待跳才推进到下一高度；下一高度同样从开头叫。
    """
    index_of = {a["id"]: i for i, a in enumerate(athletes)}
    n = len(athletes)
    for h in heights:
        hid = h["id"]
        anchor = last_at_height.get(hid)
        start = 0 if anchor is None else (index_of[anchor] + 1) % n
        for step in range(n):
            a = athletes[(start + step) % n]
            if a["id"] in alive and hid not in done_height[a["id"]]:
                return Call(seq=0, athlete_id=a["id"], height_id=hid)
        # 本高度无人待跳 -> 升杆，下一高度从名单开头叫
    return None


def _apply(call, result, strike, alive, done_height):
    aid, hid = call.athlete_id, call.height_id
    if result == FAIL:
        strike[aid] += 1
        if strike[aid] >= 3:
            alive.discard(aid)
            # 淘汰同时结束他在当前高度的待跳身份
            done_height[aid].add(hid)
    elif result == CLEAR:
        strike[aid] = 0
        done_height[aid].add(hid)
    elif result == PASS:
        # 免跳保留连续失败计数，仅结束本高度试跳
        done_height[aid].add(hid)
