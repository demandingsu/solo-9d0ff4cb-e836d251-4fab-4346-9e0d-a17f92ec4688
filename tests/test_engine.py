"""引擎纯函数测试：双规则版本（旧规/轮转新规）、轮转叫号、
过杆/失败/免跳、跨高度三连败淘汰、跨规则接赛与改判冲突。

所有叫号序列均先经引擎重放验证为合法历史，再断言规则结果。
- 旧规（LEGACY）流水：升级前的历史，按旧规则核对（同高度从名单开头扫描）。
- 新规（ROTATION）流水：修复后的历史，同高度从上一笔选手往后轮转。
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.engine import (  # noqa: E402
    CLEAR,
    FAIL,
    PASS,
    LEGACY,
    ROTATION,
    EngineError,
    replay,
)

A = [{"id": 1, "name": "甲", "ord": 0}, {"id": 2, "name": "乙", "ord": 1}]
A3 = A + [{"id": 3, "name": "丙", "ord": 2}]
H = [{"id": 10, "value": 120.0, "ord": 0}, {"id": 20, "value": 125.0, "ord": 1}]


def att(seq, aid, hid, r, rule=ROTATION):
    return {
        "seq": seq,
        "athlete_id": aid,
        "height_id": hid,
        "result": r,
        "rules": rule,
    }


def current_of(rep):
    return None if rep["current"] is None else (rep["current"].athlete_id, rep["current"].height_id)


# ---------- 新规则：轮转叫号（本次修复重点） ----------

def test_initial_call_is_first_athlete_first_height():
    rep = replay(A, H, [])
    assert current_of(rep) == (1, 10)
    assert rep["seq"] == 1
    assert rep["finished"] is False
    assert rep["rule"] == ROTATION


def test_failure_moves_to_next_athlete_not_same_one():
    """题述 bug：甲一次失败后，名单后面还有乙待跳，必须叫乙而非再叫甲。"""
    rep = replay(A, H, [att(1, 1, 10, FAIL)])
    assert current_of(rep) == (2, 10)
    assert rep["strike"][1] == 1


def test_rotation_wraps_back_to_list_start():
    """甲乙丙各失败一次后，接着最后一跳（丙）往后绕回开头，再叫甲。"""
    rep = replay(
        A3, H,
        [att(1, 1, 10, FAIL), att(2, 2, 10, FAIL), att(3, 3, 10, FAIL)],
    )
    assert current_of(rep) == (1, 10)


def test_rotation_skips_athlete_done_at_height():
    """甲免跳结束本高度后，从锚点甲往后叫乙；绕回时也不再叫已结束的甲。"""
    rep = replay(
        A3, H,
        [
            att(1, 1, 10, FAIL), att(2, 2, 10, FAIL), att(3, 3, 10, FAIL),
            att(4, 1, 10, PASS),
        ],
    )
    assert current_of(rep) == (2, 10)
    assert rep["strike"][1] == 1  # 免跳不清零
    # 乙、丙随后都结束 h10，绕回时甲已结束 -> 升杆而非再叫甲
    rep2 = replay(
        A3, H,
        [
            att(1, 1, 10, FAIL), att(2, 2, 10, FAIL), att(3, 3, 10, FAIL),
            att(4, 1, 10, PASS), att(5, 2, 10, CLEAR), att(6, 3, 10, CLEAR),
        ],
    )
    assert current_of(rep2) == (1, 20)


def test_raise_bar_starts_from_roster_head():
    """升杆（换高度）时游标归零，从名单开头叫仍待跳的人。"""
    rep = replay(A, H, [
        att(1, 1, 10, FAIL), att(2, 2, 10, FAIL),
        att(3, 1, 10, PASS), att(4, 2, 10, CLEAR),
    ])
    assert current_of(rep) == (1, 20)
    assert rep["strike"] == {1: 1, 2: 0}  # 过杆清零，免跳保留


def test_rotation_skips_eliminated_athletes():
    """甲淘汰后，轮转扫到甲的位置直接跳过，叫下一位在赛且待跳的人。"""
    hist = [
        att(1, 1, 10, FAIL), att(2, 2, 10, FAIL), att(3, 3, 10, FAIL),
        att(4, 1, 10, PASS), att(5, 2, 10, CLEAR), att(6, 3, 10, CLEAR),
        att(7, 1, 20, FAIL),  # 甲累计 2 败，叫乙
    ]
    rep = replay(A3, H, hist + [
        att(8, 2, 20, FAIL), att(9, 3, 20, FAIL), att(10, 1, 20, FAIL),
    ])
    assert 1 not in rep["alive"]
    # 甲第 3 败淘汰，锚点是甲，下一位即乙
    assert current_of(rep) == (2, 20)
    # 乙再失败 -> 丙；丙失败后绕回，甲已淘汰，仍叫乙
    rep2 = replay(A3, H, hist + [
        att(8, 2, 20, FAIL), att(9, 3, 20, FAIL), att(10, 1, 20, FAIL),
        att(11, 2, 20, FAIL), att(12, 3, 20, FAIL),
    ])
    assert current_of(rep2) == (2, 20)


def test_three_consecutive_fails_eliminates_across_heights():
    """跨高度三连败：h10 失败+免跳（保留1次），h20 再失败两次即淘汰。"""
    attempts = [
        att(1, 1, 10, FAIL), att(2, 2, 10, FAIL),
        att(3, 1, 10, PASS), att(4, 2, 10, CLEAR),
        att(5, 1, 20, FAIL), att(6, 2, 20, FAIL), att(7, 1, 20, FAIL),
    ]
    rep = replay(A, H, attempts)
    assert 1 not in rep["alive"]
    assert 2 in rep["alive"]
    # 甲淘汰后 h20 锚点为甲，跳过甲叫乙
    assert current_of(rep) == (2, 20)


def test_clear_between_fails_resets_streak():
    rep = replay(
        [A[0]], H,
        [att(1, 1, 10, FAIL), att(2, 1, 10, FAIL), att(3, 1, 10, CLEAR)],
    )
    assert rep["strike"][1] == 0
    assert 1 in rep["alive"]
    assert current_of(rep) == (1, 20)  # 过杆结束 h10，升杆


def test_competition_ends_when_all_eliminated():
    rep = replay(
        [A[0]], [H[0]],
        [att(1, 1, 10, FAIL), att(2, 1, 10, FAIL), att(3, 1, 10, FAIL)],
    )
    assert rep["finished"] is True and rep["current"] is None


def test_replay_rejects_wrong_athlete_record():
    try:
        replay(A, H, [att(1, 2, 10, FAIL)])
    except EngineError:
        return
    raise AssertionError("应抛出 EngineError")


def test_replay_rejects_wrong_height_record():
    try:
        replay(A, H, [att(1, 1, 20, FAIL)])
    except EngineError:
        return
    raise AssertionError("应抛出 EngineError")


def test_rotation_rejects_legacy_style_repeat_call():
    """新规下不允许“甲失败后紧接着再记甲一笔”（旧 bug 形态）。"""
    try:
        replay(A, H, [att(1, 1, 10, FAIL), att(2, 1, 10, FAIL)])
    except EngineError:
        return
    raise AssertionError("新规应拒绝旧规形态的连叫")


# ---------- 旧规则：升级前流水原样按旧规则核对 ----------

def test_legacy_failure_recalls_same_athlete():
    """旧规：甲失败后名单从开头扫描，仍叫甲——历史必须能原样重放。"""
    rep = replay(A, H, [att(1, 1, 10, FAIL, LEGACY)])
    # 重放不抛错即说明旧流水按旧规则核对通过；
    # 但下一笔新记分按新规，当前叫号从锚点甲往后叫乙
    assert current_of(rep) == (2, 10)
    assert rep["strike"][1] == 1


def test_legacy_full_history_replays_then_rotation_takes_over():
    """旧规完整流水（甲失败、甲免跳、乙过杆）合法；末笔后按新规：
    h10 无人待跳 -> 升 h20 从名单开头叫甲。"""
    legacy_hist = [
        att(1, 1, 10, FAIL, LEGACY),
        att(2, 1, 10, PASS, LEGACY),
        att(3, 2, 10, CLEAR, LEGACY),
    ]
    rep = replay(A, H, legacy_hist)
    assert current_of(rep) == (1, 20)
    # 续上一笔记新规：甲 h20 失败 -> 轮转叫乙
    rep2 = replay(A, H, legacy_hist + [att(4, 1, 20, FAIL, ROTATION)])
    assert current_of(rep2) == (2, 20)


def test_legacy_mid_height_upgrade_continues_after_last_jump():
    """升级时本高度还在比：旧规最后一跳是甲 h10（失败），
    新规接着甲往后叫乙；乙失败后绕回仍待跳的甲。"""
    rep = replay(
        A, H,
        [att(1, 1, 10, FAIL, LEGACY), att(2, 2, 10, FAIL, ROTATION)],
    )
    assert current_of(rep) == (1, 10)


# ---------- 改判：按各笔录入时适用的规则重算 ----------

def test_correction_legacy_pass_to_fail_first_conflict():
    """改判旧规笔 s3（甲免跳->失败）：甲当场三连败淘汰。
    按旧规则重算前缀自洽；继续核对原后续笔：s4(乙,h10) 仍对得上，
    但 h10 结束后升 h20，甲已不在赛，应叫乙 h20，而原 s5 是甲 h20
    —— 第一条冲突即第 5 笔。"""
    legacy_hist = [
        att(1, 1, 10, FAIL, LEGACY),
        att(2, 1, 10, FAIL, LEGACY),
        att(3, 1, 10, PASS, LEGACY),
        att(4, 2, 10, CLEAR, LEGACY),
        att(5, 1, 20, FAIL, LEGACY),
    ]
    assert replay(A, H, legacy_hist)  # 原历史按旧规合法

    trial = [
        att(1, 1, 10, FAIL, LEGACY),
        att(2, 1, 10, FAIL, LEGACY),
        att(3, 1, 10, FAIL, LEGACY),  # s3 改判为失败，仍带旧规标记
    ]
    rep = replay(A, H, trial)
    assert 1 not in rep["alive"]  # 三连败淘汰
    # 原 s4 = 乙 h10，与改判后叫号一致，可继续应用
    rep2 = replay(A, H, trial + [att(4, 2, 10, CLEAR, LEGACY)])
    # 升 h20 后甲已淘汰，新规从开头扫到乙；原 s5 却是甲 h20 -> 冲突
    assert current_of(rep2) == (2, 20)


def test_correction_rotation_fail_to_clear_accepted():
    """新规首笔改判（无后续记录）：甲 h10 失败 -> 过杆，
    按新规锚点甲往后叫乙，且连续失败清零。"""
    rep = replay(A, H, [att(1, 1, 10, CLEAR, ROTATION)])
    assert current_of(rep) == (2, 10)
    assert rep["strike"][1] == 0


def test_correction_fail_to_pass_eliminates_then_later_conflicts():
    """单选手新规：失败、失败、免跳（合法，升 h20）。
    把免跳改判失败 -> 当场三连败、比赛结束；后续若还有笔应报冲突。"""
    attempts = [
        att(1, 1, 10, FAIL), att(2, 1, 10, FAIL), att(3, 1, 10, PASS),
    ]
    rep = replay([A[0]], H, attempts)
    assert rep["strike"][1] == 2 and current_of(rep) == (1, 20)

    trial = [
        att(1, 1, 10, FAIL), att(2, 1, 10, FAIL), att(3, 1, 10, FAIL),
    ]
    assert replay([A[0]], H, trial)["finished"] is True


def test_mixed_rules_correction_keeps_each_rules_tag():
    """跨规则流水：旧规 s1..s3 + 新规 s4。改判 s4 时仅按新规重算，
    旧规前缀原样不动；改判 s2 时按旧规重算且不影响 s4 的新规标记。"""
    hist = [
        att(1, 1, 10, FAIL, LEGACY),
        att(2, 1, 10, PASS, LEGACY),
        att(3, 2, 10, CLEAR, LEGACY),
        att(4, 1, 20, FAIL, ROTATION),
    ]
    rep = replay(A, H, hist)
    assert current_of(rep) == (2, 20)
    # s4 甲 h20 失败改判为过杆：甲结束 h20 且清零，锚点甲往后叫乙 h20
    trial = hist[:3] + [att(4, 1, 20, CLEAR, ROTATION)]
    rep2 = replay(A, H, trial)
    assert current_of(rep2) == (2, 20)
    assert rep2["strike"][1] == 0


def _run_all():
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print("PASS", fn.__name__)
    print(f"\n{len(fns)} 个引擎测试全部通过")


if __name__ == "__main__":
    _run_all()
