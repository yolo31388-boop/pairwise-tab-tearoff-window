"""标签拖出拆分窗口：六项修复的深度行为测试。

仓库自带的 ``test_teardown.py`` 只做 ``fn(1) is not None`` 契约检查；
本文件对 ``desktop.teardown`` 的六个修复场景与九条流水线入口做属性级断言，
任何一条修复回退都会在这里失败。

运行：``python -m pytest -q``
"""

from __future__ import annotations

import json

import pytest

import desktop.teardown as mod

ENTRIES = [
    "tdo_state_migrate", "tdo_rollback_on_fail", "tdo_unidirectional",
    "tdo_insert_index", "tdo_mouse_screen", "tdo_window_visible",
    "load_teardown", "build_teardown", "render_teardown",
    "validate_teardown", "metrics_teardown", "audit_teardown",
    "fallback_teardown", "determinism_teardown", "replay_teardown",
]
FIX_ENTRIES = ENTRIES[:6]


@pytest.mark.parametrize("name", ENTRIES)
def test_all_entries_return_ok_dict(name):
    result = getattr(mod, name)(1)
    assert isinstance(result, dict)
    assert result.get("ok") is True, f"{name}(1) 未返回 ok=True: {result}"


@pytest.mark.parametrize("seed", [1, 2, 3, 7, 42])
def test_scenarios_stable_across_seeds(seed):
    for name in FIX_ENTRIES:
        result = getattr(mod, name)(seed)
        assert result["ok"] is True
        assert result["proof"]["canonical_fixture_strong"] is True


def test_results_are_json_safe():
    for name in ENTRIES:
        json.dumps(getattr(mod, name)(1), ensure_ascii=False)


# --------------------------------------------------------------------------- #
#  修复 1：状态按迁移而非重建
# --------------------------------------------------------------------------- #


def test_state_migrate_preserves_edits_and_identity():
    r = mod.tdo_state_migrate(1)
    assert r["proof"]["canonical_fixture_strong"] is True
    m = r["migration"]
    assert m["mode"] == "migrate_same_handle"
    assert m["state_id"] == mod.REPORT_STATE_ID
    assert m["reinitialized"] is False
    assert m["page_init_count"] == 0
    assert m["payload_equal"] is True
    assert m["canonical_payload_equal"] is True
    assert set(m["preserved_fields"]) >= {
        "text", "cursor", "scroll_top", "selection", "dirty", "revision", "state_id"}
    state = m["state_after"]
    assert mod.REPORT_MARKER in state["text"]
    assert state["text"] == mod.REPORT_TEXT
    assert state["cursor"] == mod.REPORT_CURSOR
    assert state["scroll_top"] == mod.REPORT_SCROLL_TOP
    assert state["revision"] == mod.REPORT_REVISION
    assert state["dirty"] is True

    # 原窗口摘除报告标签后剩 4 个，活动标签切到相邻的 code
    src = r["source_window_after"]
    assert src["tab_ids"] == ["tab-home", "tab-mail", "tab-code", "tab-settings"]
    assert src["active_tab_id"] == "tab-code"
    assert src["page_destroyed"] is False

    # 新窗口在右屏、可见、已首帧
    tgt = r["target_window_after"]
    assert tgt["monitor_id"] == "mon-right"
    assert tgt["tab_ids"] == [mod.REPORT_TAB_ID]
    assert tgt["active_tab_id"] == mod.REPORT_TAB_ID
    assert tgt["visible"] is True and tgt["paint_count"] >= 1
    assert tgt["rect"] == {"left": 2354.0, "top": 240.0, "right": 3634.0,
                           "bottom": 1040.0, "width": 1280.0, "height": 800.0}

    # 朴素重建：新页面初始化一次，草稿标记与正文全部丢失
    naive = r["naive"]
    assert naive["reinitialized"] is True
    assert naive["init_count"] == 1
    assert naive["marker_preserved"] is False
    assert naive["edit_content_preserved"] is False
    assert naive["lost_edit_markers"] == 1


def test_state_migrate_custom_pointer_still_preserves_state():
    r = mod.tdo_state_migrate({"pointer": [100.0, 100.0]})
    assert r["ok"] is True
    assert r["migration"]["payload_equal"] is True
    assert mod.REPORT_MARKER in r["migration"]["state_after"]["text"]


# --------------------------------------------------------------------------- #
#  修复 2：失败按回滚原窗口
# --------------------------------------------------------------------------- #


def test_rollback_restores_original_window_on_create_failure():
    r = mod.tdo_rollback_on_fail(1)
    assert r["proof"]["canonical_fixture_strong"] is True
    assert r["mode"] == "rollback" and r["failure_injected"] is True
    fixed = r["fixed"]
    assert fixed["status"] == "rolled_back"
    assert "rollback_restore_source" in fixed["phases"]
    rb = fixed["rollback"]
    assert rb["performed"] is True and rb["restored"] is True
    assert rb["source_tab_ids_restored"] is True
    assert rb["active_restored"] is True
    assert rb["state_payload_equal"] is True
    assert rb["target_window_created"] is False
    assert rb["destroyed_pages"] == 0
    src = fixed["source_after"]
    assert src["tab_count"] == 5
    assert src["tab_ids"] == mod.canonical_tab_ids()
    assert src["active_tab_id"] == mod.REPORT_TAB_ID
    assert src["page_destroyed"] is False
    assert fixed["source_state_marker_intact"] is True
    assert fixed["target_after"] is None

    # 朴素“先毁页面再建窗”在同样失败下双空
    naive = r["naive"]
    assert naive["create_failed"] is True
    assert naive["report_page_destroyed"] is True
    assert naive["source_tab_count_after"] == 4
    assert naive["target_window"] is None
    assert naive["dragged_content_available_in_any_window"] is False
    assert naive["both_windows_empty_of_dragged_content"] is True


def test_rollback_without_failure_commits_migration():
    r = mod.tdo_rollback_on_fail({"fail_create": False})
    assert r["ok"] is True
    assert r["mode"] == "committed"
    assert r["fixed"]["status"] == "migrated"
    assert r["fixed"]["rollback"].get("performed") is False
    assert r["fixed"]["target_after"]["visible"] is True
    assert r["fixed"]["source_after"]["tab_count"] == 4


# --------------------------------------------------------------------------- #
#  修复 3：共享按单向数据流
# --------------------------------------------------------------------------- #


def test_unidirectional_store_syncs_both_views():
    r = mod.tdo_unidirectional(1)
    assert r["proof"]["canonical_fixture_strong"] is True
    f = r["fixed"]
    assert f["unidirectional"] is True
    assert f["views_mutate_store_directly"] is False
    assert f["store"]["revision"] == 2
    assert f["store"]["subscriber_count"] == 2
    assert f["store"]["action_count"] == 2
    assert f["views"]["win-a"]["render_count"] == 3
    assert f["views"]["win-b"]["render_count"] == 3
    assert f["views"]["win-a"]["in_sync"] and f["views"]["win-b"]["in_sync"]
    assert f["views_in_sync"] is True
    assert mod.SHARED_EDIT_A.strip() in f["views"]["win-b"]["displayed_text"]
    assert mod.SHARED_EDIT_B.strip() in f["views"]["win-a"]["displayed_text"]
    # 第一步后 B 窗口已经收到 A 的编辑（跨窗更新）
    assert r["fixed"]["steps"][0]["views"]["win-b"]["cross_window_updated"] is True
    assert r["fixed"]["steps"][1]["views"]["win-a"]["cross_window_updated"] is True

    naive = r["naive"]
    assert naive["b_stale"] is True
    assert naive["b_display_frozen_at_initial"] is True
    assert naive["subscription_count"] == 0
    assert naive["cross_window_update_delivered"] is False
    assert naive["editor_window_a_display"] == f["final_text"]


def test_unidirectional_custom_markers():
    r = mod.tdo_unidirectional({"edit_a": "甲编辑", "edit_b": "乙编辑"})
    assert r["ok"] is True
    assert "甲编辑" in r["fixed"]["views"]["win-b"]["displayed_text"]
    assert "乙编辑" in r["fixed"]["views"]["win-a"]["displayed_text"]
    assert r["fixed"]["views_in_sync"] is True


# --------------------------------------------------------------------------- #
#  修复 4：插入按落点索引
# --------------------------------------------------------------------------- #


def test_insert_index_uses_drop_point_not_append():
    r = mod.tdo_insert_index(1)
    assert r["proof"]["canonical_fixture_strong"] is True
    d = r["canonical_drop"]
    assert d["drop_x"] == 508.0
    assert d["landing_index"] == 3
    assert d["indicator_x"] == 508.0
    assert d["order_after"] == [
        "tab-home", "tab-mail", "tab-code", mod.REPORT_TAB_ID, "tab-settings"]
    assert d["dragged_index_after"] == 3
    naive = r["naive"]
    assert naive["strategy"] == "append_to_end"
    assert naive["insert_index"] == 4
    assert naive["order_after"] == [
        "tab-home", "tab-mail", "tab-code", "tab-settings", mod.REPORT_TAB_ID]

    # 探针：左半区插最前 / x=384 恢复原槽位下标 2 / 越界钳制
    by_x = {p["x"]: p for p in r["probes"]}
    assert by_x[40.0]["landing_index"] == 0
    assert by_x[384.0]["landing_index"] == 2
    assert by_x[464.0]["landing_index"] == 3
    assert by_x[508.0]["landing_index"] == 3
    assert by_x[700.0]["landing_index"] == 4
    assert by_x[-50.0]["landing_index"] == 0
    assert by_x[5000.0]["landing_index"] == 4

    # 同窗口重排也走同一索引规则
    rr = r["same_window_reorder"]
    assert rr["landing_index"] == 1
    assert rr["order_after"] == ["tab-home", "tab-settings", "tab-mail",
                                  "tab-report", "tab-code"]


def test_insert_index_custom_drop_x_is_config_relative():
    r = mod.tdo_insert_index({"drop_x": 128})
    assert r["ok"] is True
    assert r["canonical_drop"]["landing_index"] == 1
    assert r["canonical_drop"]["order_after"] == [
        "tab-home", mod.REPORT_TAB_ID, "tab-mail", "tab-code", "tab-settings"]
    assert r["proof"]["canonical_fixture_strong"] is False


def test_insert_index_empty_strip():
    r = mod.tdo_insert_index({"destination_tab_ids": []})
    assert r["ok"] is True
    assert r["canonical_drop"]["landing_index"] == 0
    assert r["canonical_drop"]["order_after"] == [mod.REPORT_TAB_ID]


# --------------------------------------------------------------------------- #
#  修复 5：位置按鼠标屏幕
# --------------------------------------------------------------------------- #


def test_mouse_screen_places_window_on_pointer_monitor():
    r = mod.tdo_mouse_screen(1)
    assert r["proof"]["canonical_fixture_strong"] is True
    assert r["monitor"]["id"] == "mon-right"
    assert r["monitor"]["fallback_used"] is False
    rect = r["window_rect"]
    assert rect == {"left": 2354.0, "top": 240.0, "right": 3634.0,
                    "bottom": 1040.0, "width": 1280.0, "height": 800.0}
    assert r["placement"]["clamped_top"] is True
    wa = r["monitor"]["work_area"]
    assert rect["left"] >= wa["left"] and rect["right"] <= wa["right"]
    assert rect["top"] >= wa["top"] and rect["bottom"] <= wa["bottom"]
    assert r["naive"]["monitor_id"] == "mon-main"
    assert r["naive"]["follows_pointer_screen"] is False

    probes = {p["name"]: p for p in r["probes"]}
    assert probes["right_screen_top_no_clamp"]["rect"]["top"] == 176.0
    left = probes["left_negative_origin"]
    assert left["monitor_id"] == "mon-left"
    assert left["rect"]["left"] == -1296.0 and left["rect"]["top"] == 240.0
    outside = probes["outside_all_fallback_primary"]
    assert outside["monitor_id"] == "mon-main" and outside["fallback_used"] is True
    assert outside["rect"]["left"] == 640.0 and outside["rect"]["top"] == 240.0


def test_mouse_screen_custom_pointer_main():
    r = mod.tdo_mouse_screen({"pointer": [960, 540]})
    assert r["ok"] is True
    assert r["monitor"]["id"] == "mon-main"
    assert r["window_rect"]["left"] == 640.0
    assert r["window_rect"]["top"] == 240.0


# --------------------------------------------------------------------------- #
#  修复 6：窗口按创建可见
# --------------------------------------------------------------------------- #


def test_window_visible_on_create_with_first_paint():
    r = mod.tdo_window_visible(1)
    assert r["proof"]["canonical_fixture_strong"] is True
    f = r["fixed"]
    assert f["visible"] is True
    assert f["show_calls"] == 1
    assert f["paint_count"] == 1
    assert f["first_painted"] is True
    assert f["in_visible_window_list"] is True
    assert f["visible_window_ids"] == ["win-tear-visible"]
    assert "window_created" in f["event_types"]
    assert "window_shown" in f["event_types"]
    assert "first_paint" in f["event_types"]
    # 显式隐藏预加载后 show 仍正确
    probe = r["deferred_show_probe"]
    assert probe["before"] == {"visible": False, "paint_count": 0}
    assert probe["after"] == {"visible": True, "paint_count": 1}
    # 朴素异步 show 丢失 -> 窗口不可见
    naive = r["naive"]
    assert naive["window"]["visible"] is False
    assert naive["show_called"] is False
    assert naive["first_painted"] is False
    assert naive["user_sees_window"] is False
    assert naive["visible_window_count"] == 0


# --------------------------------------------------------------------------- #
#  流水线
# --------------------------------------------------------------------------- #


def test_build_composes_all_sixes():
    b = mod.build_teardown(1)
    assert b["ok"] is True and b["built"] is True
    assert b["kind"] == "pairwise-tab-tearoff-window"
    assert b["summary"]["fixes"] == mod.FIX_IDS
    assert b["summary"]["all_fixes_ok"] is True
    assert b["summary"]["canonical_strong_count"] == 6
    assert b["summary"]["replay_invariants_ok"] is True
    assert b["summary"]["timeline_events"] == 14


def test_validate_clean_and_audit_six_checks():
    v = mod.validate_teardown(1)
    assert v["ok"] is True and v["errors"] == []
    assert v["check_count"] >= 8
    a = mod.audit_teardown(1)
    assert a["ok"] is True and a["failed"] == []
    assert len(a["checks"]) == 6
    assert all(c["passed"] for c in a["checks"])
    assert [c["id"] for c in a["checks"]] == mod.FIX_IDS


def test_metrics_canonical_values():
    m = mod.metrics_teardown(1)
    assert m["ok"] is True
    assert m["migrate_state_id"] == mod.REPORT_STATE_ID
    assert m["migrate_preserved_field_count"] == 7
    assert m["migrate_reinit_count"] == 0
    assert m["naive_edits_lost"] is True
    assert m["rollback_status"] == "rolled_back"
    assert m["rollback_source_tab_count_final"] == 5
    assert m["rollback_destroyed_pages_fixed"] == 0
    assert m["naive_both_windows_empty"] is True
    assert m["unidir_store_revision"] == 2
    assert m["unidir_view_a_render_count"] == 3
    assert m["unidir_views_in_sync"] is True
    assert m["naive_other_view_stale"] is True
    assert m["insert_landing_index"] == 3
    assert m["insert_drop_x"] == 508.0
    assert m["naive_append_index"] == 4
    assert m["mouse_monitor_id"] == "mon-right"
    assert m["mouse_window_left"] == 2354.0
    assert m["mouse_window_top"] == 240.0
    assert m["naive_monitor_id"] == "mon-main"
    assert m["visible_on_create"] is True
    assert m["visible_first_paint_count"] == 1
    assert m["naive_user_sees_window"] is False
    assert m["replay_invariants_ok"] is True


def test_fallback_six_cases():
    fb = mod.fallback_teardown(1)
    assert fb["ok"] is True
    assert fb["passed_cases"] == fb["total_cases"] == 6
    assert set(fb["cases"]) == {
        "lenient_public_inputs", "rect_clamp", "monitor_fallback",
        "corrupt_state_repair", "drop_index_clamp", "create_failure_then_retry"}


def test_determinism_byte_equal():
    d = mod.determinism_teardown(1)
    assert d["ok"] is True
    assert d["build_equal"] is True and d["metrics_equal"] is True
    d2 = mod.determinism_teardown(7)
    assert d2["build_equal"] is True and d2["metrics_equal"] is True


def test_replay_matches_built_snapshot_and_tolerates_custom():
    rp = mod.replay_teardown(1)
    assert rp["ok"] is True
    assert rp["matches_built_snapshot"] is True
    assert rp["replayed_events"] == 14
    custom = mod.replay_teardown([{"type": "tearoff_commit"}, {"type": "unknown"}])
    assert custom["ok"] is True
    assert custom["snapshot"]["tearoffs_committed"] == 1
    assert custom["ignored_events"] == 1
    garbage = mod.replay_teardown("not-a-list")
    assert garbage["ok"] is True and isinstance(garbage["snapshot"], dict)


def test_render_tree_and_ascii():
    r = mod.render_teardown(1)
    assert r["ok"] is True
    assert "pairwise-tab-tearoff-window" in r["text"]
    assert len(r["layout_tree"]) >= 8
    roles = {n["role"] for n in r["layout_tree"]}
    assert {"monitor", "source_window", "tear_window", "drop_indicator",
            "migrated_page_state"} <= roles
    assert all(v is True for v in r["rendered_fixes"].values())


def test_load_accepts_varied_sources():
    assert mod.load_teardown(1)["ok"] is True
    assert mod.load_teardown({"seed": 3, "drop_x": 10})["seed"] == 3
    loaded = mod.load_teardown(json.dumps({"seed": 9}, ensure_ascii=False))
    assert loaded["ok"] is True and loaded["seed"] == 9
    assert mod.load_teardown(object())["ok"] is True
    events = mod.load_teardown([{"type": "desktop_setup"}])
    assert events["event_count"] == 1 and events["events"][0]["type"] == "desktop_setup"


# --------------------------------------------------------------------------- #
#  输入健壮性：奇葩输入不得抛异常，且六场景始终 ok
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("fn_name,bad", [
    ("tdo_state_migrate", "garbage"),
    ("tdo_rollback_on_fail", None),
    ("tdo_unidirectional", [1, 2, 3]),
    ("tdo_insert_index", object()),
    ("tdo_mouse_screen", -5),
    ("tdo_window_visible", {"rect": "bad"}),
    ("load_teardown", object()),
    ("build_teardown", {"seed": 3}),
    ("validate_teardown", None),
    ("replay_teardown", "not-a-list"),
    ("fallback_teardown", "??"),
])
def test_weird_inputs_no_raise_and_ok(fn_name, bad):
    r = getattr(mod, fn_name)(bad)
    assert isinstance(r, dict)
    assert r["ok"] is True
    json.dumps(r, ensure_ascii=False, default=str)


def test_pipeline_accepts_custom_config_build():
    b = mod.build_teardown({"seed": 3, "pointer": [100, 100]})
    assert b["ok"] is True and b["summary"]["all_fixes_ok"] is True
    v = mod.validate_teardown(b)
    assert v["ok"] is True and v["errors"] == []
    r = mod.render_teardown(b)
    assert r["ok"] is True and len(r["layout_tree"]) >= 8
