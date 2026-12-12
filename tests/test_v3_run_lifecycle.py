from ci.v3.activity import ActivityStore, RunState, WakeIntent


def test_run_id_survives_session_change(tmp_path) -> None:
    """Run 跨 Session：run_id 不变，session_id 换。"""
    store = ActivityStore(tmp_path)
    store.save_run(RunState(run_id="run_001", session_id="s1"))
    prev = store.load_run()
    store.save_run(RunState(run_id=prev.run_id, session_id="s2"))
    now = store.load_run()
    assert now.run_id == "run_001"
    assert now.session_id == "s2"


def test_continuation_semantics() -> None:
    """三种接续方式的语义（用户 2026-12-12 的表）。"""
    # continue  ⇒ 接着用同一个 Session
    # new_session ⇒ 换一个 Session（Run 不变）
    # resume    ⇒ 同一 Run 的后续会话
    for c in ("continue", "new_session", "end"):
        i = WakeIntent.make(delay_seconds=60, reason="r", continuation=c)
        assert i.is_valid(), c
    # 非法接续方式 ⇒ 直接拒绝（不静默接受）
    import pytest
    with pytest.raises(ValueError):
        WakeIntent.make(delay_seconds=60, reason="r", continuation="whatever")
