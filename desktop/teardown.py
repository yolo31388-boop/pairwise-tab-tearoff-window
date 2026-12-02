"""标签拖出拆分窗口：六项修复的确定性可执行行为模型。

题目把一类桌面应用“把标签页从窗口拖出、新建窗口承接”的缺陷压缩成 15 个入口。
六个领域修复分别对应题面给出的六条修复方针，每个场景都在同一组确定性数据上
同时给出“修复后的正确行为”与“修复前朴素实现”的对照证据：

1. :func:`tdo_state_migrate`     状态按迁移而非重建：拖出时页面状态（正文、光标、
                                   滚动位置、选区、脏标记、修订号）作为同一份状态
                                   句柄整体迁移到新窗口，新页面不重新初始化，
                                   编辑内容零丢失。
2. :func:`tdo_rollback_on_fail`   失败按回滚原窗口：拖出是一个事务——先解析屏幕、
                                   再创建目标窗口，**创建成功后才迁移/摘除**；
                                   建窗失败时把原窗口标签序列与页面状态原样恢复，
                                   不存在“原页面已销毁、新窗口又没建成”的双空。
3. :func:`tdo_unidirectional`     共享按单向数据流：拆分后仍需共享的逻辑状态走
                                   ``action -> reducer -> store 快照 -> 视图渲染``
                                   的单一数据流，两个窗口的视图都订阅 store，
                                   一边修改另一边经通知自动刷新；视图不直写共享态。
4. :func:`tdo_insert_index`       插入按落点索引：拖回原窗口时按指针在标签条上的
                                   落点（标签中点规则 + 槽位边界）计算插入下标，
                                   插到落点位置，而不是无条件追加到末尾。
5. :func:`tdo_mouse_screen`       位置按鼠标屏幕：新窗口落在指针当前所在的显示器
                                   （支持负坐标多屏），并把窗口钳制进该屏工作区；
                                   指针在所有屏外时回退主屏。
6. :func:`tdo_window_visible`     窗口按创建可见：创建窗口即 ``show`` 并完成首帧
                                   渲染，窗口立即可见、可交互；不依赖可能丢失的
                                   异步 ready 回调。

九个基础设施入口把上述机制组装成一条确定性流水线：
``load -> build -> render -> validate / metrics / audit / fallback /
determinism / replay``。

约定：

* 纯标准库；不读取墙钟、不依赖随机源（``seed`` 只用于场景标识，几何与数据全部
  由模块常量与输入配置决定），同输入两次构造的结果可逐字节比较。
* 所有入口都接受契约测试的 ``fn(1)`` 调用，返回 JSON 安全的 dict 且带 ``ok`` 键。
* 输入宽松：标量 seed、配置 Mapping、JSON 字符串、事件序列、畸形对象都不会抛异常，
  非法几何/状态会被钳制或修复到合法范围。
"""

from __future__ import annotations

import copy
import json
import math
from typing import Any, Mapping, Sequence

__all__ = [
    "tdo_state_migrate",
    "tdo_rollback_on_fail",
    "tdo_unidirectional",
    "tdo_insert_index",
    "tdo_mouse_screen",
    "tdo_window_visible",
    "load_teardown",
    "build_teardown",
    "render_teardown",
    "validate_teardown",
    "metrics_teardown",
    "audit_teardown",
    "fallback_teardown",
    "determinism_teardown",
    "replay_teardown",
]

SLUG = "pairwise-tab-tearoff-window"
ENTRY_COUNT = len(__all__)

_EPS = 1e-9

# --------------------------------------------------------------------------- #
#   canonical 桌面 / 显示器 / 窗口 / 标签条几何（单位 px）
# --------------------------------------------------------------------------- #

TASKBAR_HEIGHT = 40.0

MON_MAIN: dict[str, Any] = {
    "id": "mon-main", "label": "主屏", "primary": True, "scale": 1.0,
    "left": 0.0, "top": 0.0, "right": 1920.0, "bottom": 1080.0,
    "work_left": 0.0, "work_top": 0.0,
    "work_right": 1920.0, "work_bottom": 1040.0,
}
MON_RIGHT: dict[str, Any] = {
    "id": "mon-right", "label": "右屏", "primary": False, "scale": 1.0,
    "left": 1920.0, "top": 0.0, "right": 3840.0, "bottom": 1080.0,
    "work_left": 1920.0, "work_top": 0.0,
    "work_right": 3840.0, "work_bottom": 1040.0,
}
MON_LEFT: dict[str, Any] = {
    "id": "mon-left", "label": "左屏（负坐标）", "primary": False, "scale": 1.0,
    "left": -1920.0, "top": 0.0, "right": 0.0, "bottom": 1080.0,
    "work_left": -1920.0, "work_top": 0.0,
    "work_right": 0.0, "work_bottom": 1040.0,
}
CANONICAL_MONITORS = [copy.deepcopy(MON_MAIN), copy.deepcopy(MON_RIGHT)]
MONITORS_WITH_LEFT = [copy.deepcopy(MON_MAIN), copy.deepcopy(MON_LEFT),
                      copy.deepcopy(MON_RIGHT)]

# 原窗口（位于主屏工作区内）
WIN_MAIN_RECT = {"left": 120.0, "top": 80.0, "right": 1400.0, "bottom": 880.0,
                 "width": 1280.0, "height": 800.0}
# 拖出新窗口的默认尺寸与光标抓取偏移（光标相对窗口左上角）
TEAR_WINDOW_WIDTH = 1280.0
TEAR_WINDOW_HEIGHT = 800.0
GRAB_OFFSET_X = 96.0
GRAB_OFFSET_Y = 24.0

#  canonical 鼠标落点（右屏内）
POINTER_X = 2450.0
POINTER_Y = 520.0

# 标签条几何（目标窗口拖回时，原窗口剩余 4 个标签）
TAB_WIDTH = 160.0
TAB_HEIGHT = 40.0
TAB_GAP = 8.0
STRIP_ORIGIN_X = 8.0
STRIP_ORIGIN_Y = 12.0
DROP_X = 508.0          # 落在 code 与 settings 之间的槽位上
EXPECTED_LANDING_INDEX = 3

REPORT_TAB_ID = "tab-report"
REPORT_TITLE = "季度报告.md"
REPORT_MARKER = "TD-MIGRATE-7741"
REPORT_TEXT = (
    "# 季度报告\n"
    "\n"
    "Q3 营收 1280 万元，环比 +12%，数据已核对。\n"
    "待补充：图表与附录。\n"
    f"草稿标记：{REPORT_MARKER}\n"
)
REPORT_CURSOR = REPORT_TEXT.index("数据已核对")
REPORT_SELECTION = [REPORT_CURSOR, REPORT_CURSOR + len("数据已核对")]
REPORT_SCROLL_TOP = 240.0
REPORT_REVISION = 11
REPORT_DIRTY = True
REPORT_STATE_ID = "state-report-7741"

SHARED_DOC_TITLE = "联合编辑草稿"
SHARED_DOC_INITIAL = "# 联合编辑草稿\n\n拆分后两个窗口共同访问的同一份文档。\n"
SHARED_EDIT_A = "【窗口A 编辑 001：补充结论】\n"
SHARED_EDIT_B = "【窗口B 编辑 002：校对修正】\n"


# --------------------------------------------------------------------------- #
#  宽松输入与几何原语
# --------------------------------------------------------------------------- #


def _num(value: Any, default: float = 0.0) -> float:
    """尽力把任意输入转成有限 float；失败返回 default。"""
    if isinstance(value, bool) or value is None:
        return float(default)
    try:
        number = float(value)
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(number):
        return float(default)
    return number


def _int(value: Any, default: int = 0) -> int:
    return int(round(_num(value, float(default))))


def _first(data: Mapping[str, Any], keys: Sequence[str], default: Any = None) -> Any:
    for key in keys:
        if key in data and data[key] is not None:
            return data[key]
    return default


def make_rect(left: Any, top: Any, right: Any, bottom: Any) -> dict[str, float]:
    """构造规范化矩形（自动修正反向边与负尺寸）。"""
    l = _num(left, 0.0)
    t = _num(top, 0.0)
    r = _num(right, l)
    b = _num(bottom, t)
    if r < l:
        r = l
    if b < t:
        b = t
    return {"left": l, "top": t, "right": r, "bottom": b,
            "width": r - l, "height": b - t}


def rect_of(value: Any, default: Mapping[str, float] | None = None) -> dict[str, float]:
    """把 Mapping / 序列 / 标量宽松归一化为矩形。

    支持 ``{left,top,right,bottom}``、``{x,y,width,height}``、
    ``[l,t,r,b]`` 以及单个高度标量；任何畸形输入都回退到 default。
    """
    base = dict(default) if default is not None else make_rect(0, 0, 1920, 1080)

    if isinstance(value, Mapping):
        left = _num(_first(value, ("left", "x", "l"), base["left"]))
        top = _num(_first(value, ("top", "y", "t"), base["top"]))
        width = _first(value, ("width", "w"), None)
        height = _first(value, ("height", "h"), None)
        right_v = _first(value, ("right", "x2", "r"), None)
        bottom_v = _first(value, ("bottom", "y2", "b"), None)
        if width is not None:
            right = left + max(0.0, _num(width, 0.0))
        elif right_v is not None:
            right = _num(right_v, base["right"])
        else:
            right = base["right"]
        if height is not None:
            bottom = top + max(0.0, _num(height, 0.0))
        elif bottom_v is not None:
            bottom = _num(bottom_v, base["bottom"])
        else:
            bottom = base["bottom"]
        return make_rect(left, top, right, bottom)

    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        seq = list(value)
        if len(seq) >= 4:
            return make_rect(seq[0], seq[1], seq[2], seq[3])
        if len(seq) == 2:
            return make_rect(base["left"], seq[0], base["right"], seq[1])
        return make_rect(seq[0] if seq else base["left"],
                         seq[1] if len(seq) > 1 else base["top"],
                         seq[2] if len(seq) > 2 else base["right"],
                         seq[3] if len(seq) > 3 else base["bottom"])

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return make_rect(base["left"], base["top"], base["right"], _num(value, base["height"]))

    return make_rect(base["left"], base["top"], base["right"], base["bottom"])


def rect_contains(rect: Mapping[str, float], x: Any, y: Any, *, eps: float = 0.0) -> bool:
    px, py = _num(x), _num(y)
    return (rect["left"] - eps <= px < rect["right"] + eps
            and rect["top"] - eps <= py < rect["bottom"] + eps)


def clamp(value: float, low: float, high: float) -> float:
    if high < low:
        high = low
    return max(low, min(value, high))


def normalize_monitor(raw: Any, index: int = 0) -> dict[str, Any]:
    """把任意显示器描述归一化为带 bounds/work area 的规范 dict。"""
    fallback = CANONICAL_MONITORS[index % len(CANONICAL_MONITORS)]
    if not isinstance(raw, Mapping):
        return copy.deepcopy(fallback)
    left = _num(_first(raw, ("left", "x", "l"), 0.0))
    top = _num(_first(raw, ("top", "y", "t"), 0.0))
    width = _first(raw, ("width", "w"), None)
    height = _first(raw, ("height", "h"), None)
    right_v = _first(raw, ("right",), None)
    bottom_v = _first(raw, ("bottom",), None)
    if width is not None:
        right = left + max(1.0, _num(width, 1920.0))
    elif right_v is not None:
        right = _num(right_v, left + 1920.0)
    else:
        right = left + 1920.0
    if height is not None:
        bottom = top + max(1.0, _num(height, 1080.0))
    elif bottom_v is not None:
        bottom = _num(bottom_v, top + 1080.0)
    else:
        bottom = top + 1080.0
    bounds = make_rect(left, top, right, bottom)
    taskbar = max(0.0, _num(_first(raw, ("taskbar", "taskbar_height", "work_inset_bottom")),
                            TASKBAR_HEIGHT))
    work = {
        "left": bounds["left"], "top": bounds["top"],
        "right": bounds["right"], "bottom": max(bounds["top"], bounds["bottom"] - taskbar),
    }
    return {
        "id": str(_first(raw, ("id", "name_id"), f"mon-{index + 1}")),
        "label": str(_first(raw, ("label", "name"), f"显示器 {index + 1}")),
        "primary": bool(raw.get("primary", index == 0)),
        "scale": _num(raw.get("scale", 1.0), 1.0),
        **bounds,
        "work_left": work["left"], "work_top": work["top"],
        "work_right": work["right"], "work_bottom": work["bottom"],
        "work": work,
    }


def normalize_monitors(raw: Any) -> list[dict[str, Any]]:
    if raw is None:
        return copy.deepcopy(CANONICAL_MONITORS)
    if isinstance(raw, Mapping):
        return [normalize_monitor(raw, 0)]
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes, bytearray)):
        monitors = [normalize_monitor(item, i) for i, item in enumerate(raw)]
        return monitors or copy.deepcopy(CANONICAL_MONITORS)
    return copy.deepcopy(CANONICAL_MONITORS)


def primary_monitor(monitors: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    for mon in monitors:
        if mon.get("primary"):
            return dict(mon)
    return dict(monitors[0])


def monitor_at_pointer(monitors: Sequence[Mapping[str, Any]], x: Any, y: Any) -> dict[str, Any] | None:
    """返回包含指针的显示器；多屏重叠时取面积最小（最具体）的一块。"""
    px, py = _num(x), _num(y)
    hits = [m for m in monitors if rect_contains(m, px, py)]
    if not hits:
        return None

    def _area(m: Mapping[str, Any]) -> float:
        w = _num(m.get("width", _num(m["right"]) - _num(m["left"])))
        h = _num(m.get("height", _num(m["bottom"]) - _num(m["top"])))
        return w * h

    return dict(min(hits, key=_area))


def resolve_mouse_screen(monitors: Sequence[Mapping[str, Any]], x: Any, y: Any) -> dict[str, Any]:
    """指针所在屏幕；屏外回退主屏，并记录是否发生回退。"""
    hit = monitor_at_pointer(monitors, x, y)
    if hit is not None:
        return {"monitor": hit, "fallback_used": False,
                "pointer": {"x": _num(x), "y": _num(y)}}
    primary = primary_monitor(monitors)
    return {"monitor": primary, "fallback_used": True,
            "pointer": {"x": _num(x), "y": _num(y)},
            "reason": "pointer outside all monitor bounds; fallback to primary"}


def place_window_at_pointer(x: Any, y: Any, monitor: Mapping[str, Any],
                            width: Any = TEAR_WINDOW_WIDTH,
                            height: Any = TEAR_WINDOW_HEIGHT,
                            grab_dx: Any = GRAB_OFFSET_X,
                            grab_dy: Any = GRAB_OFFSET_Y) -> dict[str, Any]:
    """以光标抓取偏移放置新窗口，并把整个窗口钳制进显示器工作区。"""
    px, py = _num(x), _num(y)
    w = max(1.0, _num(width, TEAR_WINDOW_WIDTH))
    h = max(1.0, _num(height, TEAR_WINDOW_HEIGHT))
    work_l, work_t = _num(monitor.get("work_left", monitor["left"])), \
        _num(monitor.get("work_top", monitor["top"]))
    work_r, work_b = _num(monitor.get("work_right", monitor["right"])), \
        _num(monitor.get("work_bottom", monitor["bottom"]))
    w = min(w, max(1.0, work_r - work_l))
    h = min(h, max(1.0, work_b - work_t))

    raw_left = px - max(0.0, _num(grab_dx, GRAB_OFFSET_X))
    raw_top = py - max(0.0, _num(grab_dy, GRAB_OFFSET_Y))
    left = clamp(raw_left, work_l, work_r - w)
    top = clamp(raw_top, work_t, work_b - h)
    rect = make_rect(left, top, left + w, top + h)
    return {
        "rect": rect,
        "raw_rect": make_rect(raw_left, raw_top, raw_left + w, raw_top + h),
        "raw_left": raw_left, "raw_top": raw_top,
        "clamped_left": abs(left - raw_left) > _EPS,
        "clamped_top": abs(top - raw_top) > _EPS,
        "work_area": {"left": work_l, "top": work_t, "right": work_r, "bottom": work_b},
    }


def normalize_pointer(raw: Any, default: tuple[float, float] = (POINTER_X, POINTER_Y)) -> dict[str, float]:
    if isinstance(raw, Mapping):
        return {"x": _num(_first(raw, ("x", "px", "left"), default[0])),
                "y": _num(_first(raw, ("y", "py", "top"), default[1]))}
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes, bytearray)) and len(raw) >= 2:
        return {"x": _num(raw[0], default[0]), "y": _num(raw[1], default[1])}
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return {"x": _num(raw, default[0]), "y": default[1]}
    return {"x": default[0], "y": default[1]}


# --------------------------------------------------------------------------- #
#  标签条几何与落点索引
# --------------------------------------------------------------------------- #


def tab_strip_rects(tab_ids: Sequence[str], *, origin_x: Any = STRIP_ORIGIN_X,
                    origin_y: Any = STRIP_ORIGIN_Y, tab_width: Any = TAB_WIDTH,
                    tab_height: Any = TAB_HEIGHT, gap: Any = TAB_GAP) -> list[dict[str, Any]]:
    """按固定标签宽/间距计算每个标签在标签条坐标系中的矩形与中点。"""
    ox, oy = _num(origin_x), _num(origin_y)
    tw, th, g = max(1.0, _num(tab_width, TAB_WIDTH)), max(1.0, _num(tab_height, TAB_HEIGHT)), \
        max(0.0, _num(gap, TAB_GAP))
    rects: list[dict[str, Any]] = []
    for i, tid in enumerate(tab_ids):
        left = ox + i * (tw + g)
        rects.append({
            "index": i, "tab_id": str(tid),
            "left": left, "top": oy, "right": left + tw, "bottom": oy + th,
            "width": tw, "height": th, "mid_x": left + tw / 2.0,
        })
    return rects


def insertion_index_at_x(tab_rects: Sequence[Mapping[str, Any]], x: Any) -> int:
    """落点下标：指针在某个标签中点左侧 -> 插到该标签之前；否则越过。

    这是标签拖放的标准中点规则，返回 ``[0, len(tabs)]`` 的插入位置。
    """
    px = _num(x)
    for tr in tab_rects:
        if px < _num(tr["mid_x"]):
            return int(tr["index"])
    return len(tab_rects)


def slot_indicator_x(tab_rects: Sequence[Mapping[str, Any]], index: int,
                     gap: Any = TAB_GAP) -> float:
    """插入槽位（第 index 个间隙）对应的指示线 x 坐标。"""
    g = max(0.0, _num(gap, TAB_GAP))
    if not tab_rects:
        return STRIP_ORIGIN_X
    if index <= 0:
        return _num(tab_rects[0]["left"]) - g / 2.0
    if index >= len(tab_rects):
        return _num(tab_rects[-1]["right"]) + g / 2.0
    return (_num(tab_rects[index - 1]["right"]) + _num(tab_rects[index]["left"])) / 2.0


def insert_at(ids: Sequence[str], tab_id: str, index: int) -> list[str]:
    """把 tab_id 插入有序 id 列表的 index 位置（自动钳制）。"""
    out = [str(t) for t in ids if str(t) != str(tab_id)]
    pos = clamp(int(index), 0, len(out))
    out.insert(pos, str(tab_id))
    return out


def id_list(value: Any, default: Sequence[str]) -> list[str]:
    """把标签 id 列表输入宽松归一化；字符串/畸形值回退默认列表。"""
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [str(v) for v in value if isinstance(v, (str, int)) and not isinstance(v, bool)]
    return [str(v) for v in default]


def move_id_to_index(ids: Sequence[str], tab_id: str, target_index: int) -> list[str]:
    """同窗口内拖动重排：先摘除再按移除偏移修正后插入。"""
    current = [str(t) for t in ids]
    src = current.index(str(tab_id)) if str(tab_id) in current else -1
    without = [t for t in current if t != str(tab_id)]
    pos = clamp(int(target_index), 0, len(without))
    if src >= 0 and src < pos:
        pos -= 1
    pos = clamp(pos, 0, len(without))
    without.insert(pos, str(tab_id))
    return without


# --------------------------------------------------------------------------- #
#  配置 / 输出辅助
# --------------------------------------------------------------------------- #


def _seed_value(seed: Any) -> int | float:
    if isinstance(seed, bool):
        return 1
    if isinstance(seed, (int, float)) and math.isfinite(float(seed)):
        return seed
    return 1


def _config_from_seed(seed: Any, kwargs: Mapping[str, Any] | None = None,
                       args: Sequence[Any] = ()) -> dict[str, Any]:
    """把位置 seed / 位置 Mapping / 关键字参数合并成配置 dict。"""
    cfg: dict[str, Any] = {}
    if isinstance(seed, Mapping):
        cfg.update(dict(seed))
    elif seed is not None:
        cfg["seed"] = seed
    for arg in args:
        if isinstance(arg, Mapping):
            cfg.update(dict(arg))
    if kwargs:
        for key, value in kwargs.items():
            if key in ("config", "cfg") and isinstance(value, Mapping):
                cfg.update(dict(value))
            else:
                cfg[key] = value
    return cfg


def _resolve_config(defaults: Mapping[str, Any], cfg: Mapping[str, Any] | None,
                    aliases: Mapping[str, Sequence[str]] | None = None) -> dict[str, Any]:
    """合并默认值与调用配置，并把常见别名键映射到规范键。"""
    merged = copy.deepcopy(dict(defaults))
    if isinstance(cfg, Mapping):
        for key, value in cfg.items():
            if key == "seed":
                continue
            if key in merged and isinstance(merged[key], Mapping) and isinstance(value, Mapping):
                merged[key].update(copy.deepcopy(dict(value)))
            else:
                merged[key] = copy.deepcopy(value)
    if aliases and isinstance(cfg, Mapping):
        for canonical, alias_keys in aliases.items():
            if canonical in cfg and cfg[canonical] is not None:
                continue
            for alias in alias_keys:
                if alias in cfg and cfg[alias] is not None:
                    merged[canonical] = copy.deepcopy(cfg[alias])
                    break
    return merged


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False,
                      default=lambda o: repr(o))


def _json_safe(value: Any) -> Any:
    """递归把可能的非 JSON 原生对象转成可序列化表示（模型输出本就应是纯数据）。"""
    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [_json_safe(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        if isinstance(value, float) and not math.isfinite(value):
            return None
        return value
    return repr(value)


# --------------------------------------------------------------------------- #
#  canonical 页面状态与标签夹具
# --------------------------------------------------------------------------- #


def report_page_state() -> dict[str, Any]:
    return {
        "state_id": REPORT_STATE_ID,
        "page_kind": "editor",
        "title": REPORT_TITLE,
        "text": REPORT_TEXT,
        "cursor": REPORT_CURSOR,
        "scroll_top": REPORT_SCROLL_TOP,
        "selection": list(REPORT_SELECTION),
        "dirty": REPORT_DIRTY,
        "revision": REPORT_REVISION,
        "edits": ["输入标题", "写入 Q3 营收数据", f"添加草稿标记 {REPORT_MARKER}"],
        "init_count": 0,
    }


def home_page_state() -> dict[str, Any]:
    return {"state_id": "state-home-1", "page_kind": "home", "title": "首页",
            "text": "首页工作台：今日待办 3 项，消息 5 条。\n",
            "cursor": 0, "scroll_top": 0.0, "selection": [], "dirty": False,
            "revision": 1, "init_count": 0}


def mail_page_state() -> dict[str, Any]:
    return {"state_id": "state-mail-2", "page_kind": "mail", "title": "收件箱",
            "text": "收件箱（3 封未读）\n- 季度报告提醒\n- 会议邀请\n",
            "cursor": 0, "scroll_top": 120.0, "selection": [], "dirty": False,
            "revision": 2, "init_count": 0}


def code_page_state() -> dict[str, Any]:
    text = "def tear_off(window, tab):\n    state = migrate(tab.state)\n    return new_window(state)\n"
    return {"state_id": "state-code-5", "page_kind": "code", "title": "teardown.py",
            "text": text, "cursor": min(88, len(text)), "scroll_top": 0.0,
            "selection": [], "dirty": False, "revision": 5, "init_count": 0}


def settings_page_state() -> dict[str, Any]:
    return {"state_id": "state-settings-1", "page_kind": "settings", "title": "设置",
            "text": "主题：深色\n语言：中文\n多显示器：跟随鼠标屏幕\n",
            "cursor": 0, "scroll_top": 0.0, "selection": [], "dirty": False,
            "revision": 1, "init_count": 0}


def canonical_tab_ids() -> list[str]:
    return ["tab-home", "tab-mail", REPORT_TAB_ID, "tab-code", "tab-settings"]


def canonical_tab_meta() -> list[dict[str, Any]]:
    return [
        {"tab_id": "tab-home", "title": "首页", "state": home_page_state()},
        {"tab_id": "tab-mail", "title": "收件箱", "state": mail_page_state()},
        {"tab_id": REPORT_TAB_ID, "title": REPORT_TITLE, "state": report_page_state()},
        {"tab_id": "tab-code", "title": "teardown.py", "state": code_page_state()},
        {"tab_id": "tab-settings", "title": "设置", "state": settings_page_state()},
    ]


def fresh_page_state(title: str, init_counter: list[int] | None = None) -> dict[str, Any]:
    """朴素实现的新页面初始化：从默认模板新建状态（编辑内容全部不在）。"""
    if init_counter is not None:
        init_counter[0] += 1
    return {
        "state_id": f"state-fresh-{_int(init_counter[0] if init_counter else 1)}",
        "page_kind": "editor", "title": title,
        "text": f"# {title}\n",
        "cursor": 0, "scroll_top": 0.0, "selection": [0, 0],
        "dirty": False, "revision": 0,
        "edits": [], "init_count": 1,
        "initialized_by": "new_window_page_init",
    }


PRESERVED_STATE_FIELDS = ["state_id", "text", "cursor", "scroll_top",
                          "selection", "dirty", "revision"]


def state_payload_equal(a: Mapping[str, Any] | None, b: Mapping[str, Any] | None,
                        fields: Sequence[str] = PRESERVED_STATE_FIELDS) -> dict[str, Any]:
    if not isinstance(a, Mapping) or not isinstance(b, Mapping):
        return {"equal": False, "differing_fields": list(fields)}
    differing = [f for f in fields if _canonical_json(a.get(f)) != _canonical_json(b.get(f))]
    return {"equal": not differing, "differing_fields": differing,
            "preserved_fields": [f for f in fields if f not in differing]}


# --------------------------------------------------------------------------- #
#  窗口 / 拖出事务管理器（修复后的确定性状态机）
# --------------------------------------------------------------------------- #


class TearoffManager:
    """管理显示器、窗口、标签与页面状态；拖出走可回滚的事务协议。

    状态所有权模型：``tab_states[tab_id]`` 是页面状态的唯一存放处；标签在窗口间
    迁移只改变 ``window["tab_ids"]`` 的归属，状态句柄与内容原样转移（迁移而非
    重建）。窗口创建 / 显示 / 首帧渲染都记录在确定性事件流里。
    """

    def __init__(self, monitors: Any = None) -> None:
        self.monitors = normalize_monitors(monitors)
        self.windows: dict[str, dict[str, Any]] = {}
        self.tab_states: dict[str, dict[str, Any]] = {}
        self.tab_titles: dict[str, str] = {}
        self.events: list[dict[str, Any]] = []
        self.page_inits = 0
        self.migrations = 0
        self.rollbacks = 0
        self.creation_failures = 0
        self.paint_count = 0
        self._seq = 0

    def _log(self, etype: str, **data: Any) -> dict[str, Any]:
        self._seq += 1
        event = {"seq": self._seq, "type": etype}
        event.update(_json_safe(data))
        self.events.append(event)
        return event

    def add_tab(self, tab_id: str, title: str, state: Mapping[str, Any]) -> None:
        self.tab_titles[str(tab_id)] = str(title)
        self.tab_states[str(tab_id)] = copy.deepcopy(dict(state))

    def visible_windows(self) -> list[dict[str, Any]]:
        return [w for w in self.windows.values() if w.get("visible")]

    def create_window(self, *, wid: str | None = None, rect: Mapping[str, Any] | None = None,
                      monitor_id: str | None = None, title: str = "",
                      tab_ids: Sequence[str] | None = None, active_tab_id: str | None = None,
                      visible: bool = True, show: bool = True,
                      fail: str | None = None) -> dict[str, Any]:
        """创建窗口。``fail`` 非空时模拟创建失败：不写入任何状态。"""
        if fail:
            self.creation_failures += 1
            self._log("window_create_failed", reason=str(fail),
                      requested_wid=wid or f"win-{len(self.windows) + 1}")
            return {"ok": False, "window": None,
                    "error": f"window creation failed: {fail}"}
        wid = wid or f"win-{len(self.windows) + 1}"
        if wid in self.windows:
            return {"ok": False, "window": self.windows[wid],
                    "error": f"window {wid} already exists"}
        win_rect = dict(rect) if rect is not None else make_rect(120, 80, 1400, 880)
        ids = [str(t) for t in (tab_ids or [])]
        active = active_tab_id if active_tab_id is not None else (ids[0] if ids else None)
        win = {
            "id": wid, "title": title, "rect": _json_safe(win_rect),
            "monitor_id": monitor_id, "tab_ids": ids, "active_tab_id": active,
            "visible": bool(visible), "show_calls": 0, "paint_count": 0,
            "created": True,
        }
        self.windows[wid] = win
        self._log("window_created", window=wid, monitor=monitor_id, visible=bool(visible),
                  rect=win_rect)
        if show and visible:
            self.show_window(wid)
        return {"ok": True, "window": win, "error": None}

    def show_window(self, wid: str) -> dict[str, Any]:
        win = self.windows.get(wid)
        if win is None:
            return {"ok": False, "error": f"window {wid} missing"}
        win["visible"] = True
        win["show_calls"] += 1
        self._log("window_shown", window=wid, show_calls=win["show_calls"])
        self.paint_window(wid)
        return {"ok": True, "window": win}

    def paint_window(self, wid: str) -> dict[str, Any]:
        win = self.windows.get(wid)
        if win is None:
            return {"ok": False, "error": f"window {wid} missing"}
        win["paint_count"] += 1
        self.paint_count += 1
        self._log("first_paint" if win["paint_count"] == 1 else "repaint",
                  window=wid, paint_count=win["paint_count"])
        return {"ok": True, "paint_count": win["paint_count"]}

    def tear_out(self, source_wid: str, tab_id: str, pointer: Any, *,
                 fail_create: bool = False, target_wid: str = "win-tear-1",
                 fail_reason: str = "display surface unavailable (simulated)") -> dict[str, Any]:
        """固定的拖出事务：准备快照 → 解析屏幕 → 建窗 → 迁移状态 → 提交摘除。

        任何一步失败都执行回滚，保证原窗口标签序列与页面状态恢复到事务前。
        """
        tab_id = str(tab_id)
        phases: list[str] = []
        src = self.windows.get(source_wid)
        if src is None or tab_id not in src["tab_ids"]:
            return {"status": "error", "ok": False,
                    "error": f"source window/tab not found: {source_wid}/{tab_id}",
                    "phases": phases}

        point = normalize_pointer(pointer)
        backup_ids = list(src["tab_ids"])
        backup_active = src["active_tab_id"]
        backup_state = copy.deepcopy(self.tab_states.get(tab_id))
        phases.append("prepare_snapshot")

        screen = resolve_mouse_screen(self.monitors, point["x"], point["y"])
        mon = screen["monitor"]
        placement = place_window_at_pointer(point["x"], point["y"], mon)
        phases.append("resolve_mouse_screen")

        created = self.create_window(
            wid=target_wid, rect=placement["rect"], monitor_id=mon["id"],
            title=f"{self.tab_titles.get(tab_id, tab_id)} — 拖出窗口",
            visible=True, show=True,
            fail=(fail_reason if fail_create else None),
        )
        phases.append("create_target_window")

        if not created["ok"]:
            # ---- 回滚：源窗口在创建前未被摘除，这里仍显式恢复备份契约 ----
            self.rollbacks += 1
            src["tab_ids"] = list(backup_ids)
            src["active_tab_id"] = backup_active
            if backup_state is not None:
                self.tab_states[tab_id] = copy.deepcopy(backup_state)
            phases.append("rollback_restore_source")
            self._log("tearoff_rollback", tab=tab_id, source=source_wid,
                      reason=created["error"])
            state_check = state_payload_equal(backup_state, self.tab_states.get(tab_id))
            return {
                "status": "rolled_back", "ok": True,
                "designed_recovery": True,
                "reason": created["error"],
                "phases": phases,
                "pointer": point,
                "screen": {"monitor_id": mon["id"], "monitor_label": mon["label"],
                           "fallback_used": screen["fallback_used"]},
                "placement": placement,
                "source": {
                    "window_id": source_wid,
                    "tab_ids": list(src["tab_ids"]),
                    "active_tab_id": src["active_tab_id"],
                    "tab_count": len(src["tab_ids"]),
                    "page_destroyed": False,
                },
                "target": None,
                "migration": {"migrated": False, "tab_id": tab_id},
                "rollback": {
                    "performed": True,
                    "restored": True,
                    "source_tab_ids_restored": list(src["tab_ids"]) == backup_ids,
                    "active_restored": src["active_tab_id"] == backup_active,
                    "state_payload_equal": state_check["equal"],
                    "differing_fields": state_check["differing_fields"],
                    "target_window_created": target_wid in self.windows,
                    "destroyed_pages": 0,
                },
                "manager": {"windows": sorted(self.windows.keys()),
                            "page_inits": self.page_inits,
                            "migrations": self.migrations,
                            "rollbacks": self.rollbacks,
                            "creation_failures": self.creation_failures,
                            "paints": self.paint_count},
                "events": [e["type"] for e in self.events],
            }

        # ---- 成功路径：目标窗口已就绪，迁移同一状态句柄，最后摘除源标签 ----
        tgt = created["window"]
        state_before = copy.deepcopy(self.tab_states.get(tab_id))
        state_id = state_before.get("state_id") if isinstance(state_before, Mapping) else None
        self.migrations += 1
        tgt["tab_ids"].append(tab_id)
        tgt["active_tab_id"] = tab_id
        phases.append("migrate_state_handle")

        removed_index = src["tab_ids"].index(tab_id)
        src["tab_ids"].remove(tab_id)
        source_active_before = src["active_tab_id"]
        if src["active_tab_id"] == tab_id:
            new_idx = min(removed_index, len(src["tab_ids"]) - 1)
            src["active_tab_id"] = src["tab_ids"][new_idx] if src["tab_ids"] else None
        phases.append("commit_detach_source")

        state_after = self.tab_states.get(tab_id)
        check = state_payload_equal(state_before, state_after)
        self._log("tearoff_committed", tab=tab_id, source=source_wid,
                  target=tgt["id"], monitor=mon["id"], state_id=state_id)
        return {
            "status": "migrated", "ok": True,
            "designed_recovery": False,
            "phases": phases,
            "pointer": point,
            "screen": {"monitor_id": mon["id"], "monitor_label": mon["label"],
                       "fallback_used": screen["fallback_used"]},
            "placement": placement,
            "source": {
                "window_id": source_wid,
                "tab_ids": list(src["tab_ids"]),
                "active_tab_id": src["active_tab_id"],
                "active_was": source_active_before,
                "removed_index": removed_index,
                "tab_count": len(src["tab_ids"]),
                "page_destroyed": False,
            },
            "target": {
                "window_id": tgt["id"], "rect": tgt["rect"],
                "monitor_id": tgt["monitor_id"],
                "tab_ids": list(tgt["tab_ids"]),
                "active_tab_id": tgt["active_tab_id"],
                "visible": tgt["visible"], "show_calls": tgt["show_calls"],
                "paint_count": tgt["paint_count"],
            },
            "migration": {
                "migrated": True, "tab_id": tab_id, "state_id": state_id,
                "mode": "migrate_same_handle",
                "reinitialized": False,
                "page_init_count": self.page_inits,
                "payload_equal": check["equal"],
                "preserved_fields": check["preserved_fields"],
                "differing_fields": check["differing_fields"],
                "state_snapshot": _json_safe(state_after),
                "from_window": source_wid, "to_window": tgt["id"],
            },
            "rollback": {"performed": False},
            "manager": {"windows": sorted(self.windows.keys()),
                        "page_inits": self.page_inits,
                        "migrations": self.migrations,
                        "rollbacks": self.rollbacks,
                        "creation_failures": self.creation_failures,
                        "paints": self.paint_count},
            "events": [e["type"] for e in self.events],
        }

    def insert_back(self, dest_wid: str, tab_id: str, x: Any,
                     *, tab_width: Any = TAB_WIDTH, tab_gap: Any = TAB_GAP) -> dict[str, Any]:
        """把拖回的标签按落点索引插入目标窗口标签条。"""
        win = self.windows.get(dest_wid)
        if win is None:
            return {"ok": False, "error": f"window {dest_wid} missing"}
        rects = tab_strip_rects(win["tab_ids"], tab_width=tab_width, gap=tab_gap)
        index = insertion_index_at_x(rects, x)
        indicator_x = slot_indicator_x(rects, index, gap=tab_gap)
        before = list(win["tab_ids"])
        after = insert_at(before, tab_id, index)
        win["tab_ids"] = after
        if win["active_tab_id"] is None:
            win["active_tab_id"] = tab_id
        self._log("tab_insert_at_drop_index", window=dest_wid, tab=tab_id,
                  x=_num(x), index=index, indicator_x=indicator_x)
        return {"ok": True, "window_id": dest_wid, "x": _num(x),
                "landing_index": index, "indicator_x": indicator_x,
                "order_before": before, "order_after": after,
                "dragged_index_after": after.index(str(tab_id)),
                "tab_rects": rects}


def build_canonical_workspace(*, fail_create: bool = False,
                             monitors: Any = None) -> tuple[TearoffManager, str]:
    """构造 canonical 五标签 + 原窗口（活动标签为季度报告）的工作区。"""
    mgr = TearoffManager(monitors=monitors if monitors is not None else CANONICAL_MONITORS)
    for meta in canonical_tab_meta():
        mgr.add_tab(meta["tab_id"], meta["title"], meta["state"])
    created = mgr.create_window(
        wid="win-main", rect=WIN_MAIN_RECT, monitor_id="mon-main",
        title="主窗口", tab_ids=canonical_tab_ids(), active_tab_id=REPORT_TAB_ID,
        visible=True, show=True)
    assert created["ok"], created
    return mgr, "win-main"


# --------------------------------------------------------------------------- #
#  朴素（修复前）对照模型
# --------------------------------------------------------------------------- #


def naive_rebuild_tear() -> dict[str, Any]:
    """朴素实现：新窗口把标签当作新页面宿主，页面工厂重新初始化 -> 编辑丢失。"""
    counter = [0]
    fresh = fresh_page_state(REPORT_TITLE, counter)
    return {
        "flow": ["destroy_source_page", "create_new_window", "page_factory_init"],
        "source_page_destroyed": True,
        "target_state": fresh,
        "target_text": fresh["text"],
        "reinitialized": True,
        "init_count": counter[0],
        "marker_preserved": REPORT_MARKER in fresh["text"],
        "edit_content_preserved": REPORT_TEXT == fresh["text"],
        "lost_fields": ["text", "cursor", "scroll_top", "selection", "dirty", "revision"],
        "lost_edit_markers": 1 if REPORT_MARKER not in fresh["text"] else 0,
    }


def naive_destroy_first_failure() -> dict[str, Any]:
    """朴素实现 + 建窗失败：先销毁原页面/摘除标签，建窗又失败 -> 拖拽内容双空。"""
    remaining = [t for t in canonical_tab_ids() if t != REPORT_TAB_ID]
    return {
        "order": ["destroy_source_page", "remove_source_tab", "create_target_window"],
        "create_attempted": True,
        "create_error": "display_unavailable: 无法创建新窗口（模拟）",
        "create_failed": True,
        "source_window_id": "win-main",
        "source_tab_ids_after": remaining,
        "source_tab_count_after": len(remaining),
        "report_page_destroyed": True,
        "report_state_available": False,
        "report_marker_survives": False,
        "target_window": None,
        "target_window_id": "win-tear-1",
        "dragged_content_available_in_any_window": False,
        "both_windows_empty_of_dragged_content": True,
        "content_lost": True,
    }


# --------------------------------------------------------------------------- #
#  单向数据流 store 与窗口视图（修复 3）
# --------------------------------------------------------------------------- #


class DocStore:
    """单一数据源：状态只能经 dispatch(action) + reducer 变更，快照通知订阅者。"""

    def __init__(self, initial: Mapping[str, Any]) -> None:
        self._state = copy.deepcopy(dict(initial))
        self.revision = int(self._state.get("revision", 0))
        self._subscribers: list[Any] = []
        self.notifications: list[dict[str, Any]] = []
        self.actions: list[dict[str, Any]] = []

    def get_state(self) -> dict[str, Any]:
        return copy.deepcopy(self._state)

    def subscribe(self, callback: Any) -> int:
        self._subscribers.append(callback)
        return len(self._subscribers)

    def dispatch(self, action: Mapping[str, Any]) -> dict[str, Any]:
        action = dict(action) if isinstance(action, Mapping) else {"type": "unknown"}
        self.actions.append(copy.deepcopy(action))
        new_state = _doc_reducer(self._state, action)
        self._state = new_state
        self.revision = int(new_state.get("revision", self.revision + 1))
        snapshot = self.get_state()
        for cb in list(self._subscribers):
            cb(snapshot, self.revision)
        self.notifications.append({"revision": self.revision,
                                   "subscriber_count": len(self._subscribers)})
        return snapshot


def _doc_reducer(state: Mapping[str, Any], action: Mapping[str, Any]) -> dict[str, Any]:
    nxt = copy.deepcopy(dict(state))
    atype = action.get("type")
    if atype == "append":
        piece = action.get("text", "")
        if not isinstance(piece, str):
            piece = str(piece)
        nxt["text"] = str(nxt.get("text", "")) + piece
        nxt["revision"] = int(nxt.get("revision", 0)) + 1
    elif atype == "set_text":
        nxt["text"] = str(action.get("text", ""))
        nxt["revision"] = int(nxt.get("revision", 0)) + 1
    # 未知 action：状态不变（但仍是一次受控派发）
    return nxt


class SyncedWindowView:
    """订阅 store 的窗口视图：每次快照到达都重新渲染，渲染结果只来自 store。"""

    def __init__(self, view_id: str, store: DocStore) -> None:
        self.view_id = view_id
        self.store = store
        self.render_count = 1
        self.updates_received = 0
        self.displayed_text = store.get_state()["text"]
        store.subscribe(self._on_snapshot)

    def _on_snapshot(self, snapshot: Mapping[str, Any], revision: int) -> None:
        self.updates_received += 1
        self.render_count += 1
        self.displayed_text = str(snapshot["text"])
        self.last_revision = revision

    def render(self) -> str:
        self.displayed_text = str(self.store.get_state()["text"])
        self.render_count += 1
        return self.displayed_text


def unidirectional_scenario_data(*, edit_a: str = SHARED_EDIT_A,
                                  edit_b: str = SHARED_EDIT_B,
                                  initial_text: str = SHARED_DOC_INITIAL) -> dict[str, Any]:
    """固定架构：两窗口视图订阅同一 store，交叉编辑互相可见。"""
    store = DocStore({"doc_id": "shared-doc-7741", "title": SHARED_DOC_TITLE,
                      "text": initial_text, "revision": 0})
    view_a = SyncedWindowView("win-a", store)
    view_b = SyncedWindowView("win-b", store)
    steps: list[dict[str, Any]] = []

    store.dispatch({"type": "append", "text": edit_a, "actor": "win-a"})
    steps.append({
        "step": 1, "actor": "win-a", "action": "append",
        "marker": edit_a.strip(), "store_revision": store.revision,
        "views": {
            "win-a": {"render_count": view_a.render_count,
                      "has_edit_a": edit_a in view_a.displayed_text,
                      "has_edit_b": edit_b in view_a.displayed_text},
            "win-b": {"render_count": view_b.render_count,
                      "has_edit_a": edit_a in view_b.displayed_text,
                      "has_edit_b": edit_b in view_b.displayed_text,
                      "cross_window_updated": edit_a in view_b.displayed_text},
        },
    })

    store.dispatch({"type": "append", "text": edit_b, "actor": "win-b"})
    steps.append({
        "step": 2, "actor": "win-b", "action": "append",
        "marker": edit_b.strip(), "store_revision": store.revision,
        "views": {
            "win-a": {"render_count": view_a.render_count,
                      "has_edit_a": edit_a in view_a.displayed_text,
                      "has_edit_b": edit_b in view_a.displayed_text,
                      "cross_window_updated": edit_b in view_a.displayed_text},
            "win-b": {"render_count": view_b.render_count,
                      "has_edit_a": edit_a in view_b.displayed_text,
                      "has_edit_b": edit_b in view_b.displayed_text},
        },
    })

    final_text = initial_text + edit_a + edit_b
    return {
        "store": {"doc_id": "shared-doc-7741", "title": SHARED_DOC_TITLE,
                  "text": store.get_state()["text"], "revision": store.revision,
                  "action_count": len(store.actions),
                  "subscriber_count": len(store._subscribers),
                  "notification_count": len(store.notifications)},
        "views": {
            "win-a": {"render_count": view_a.render_count,
                      "updates_received": view_a.updates_received,
                      "displayed_text": view_a.displayed_text,
                      "in_sync": view_a.displayed_text == final_text},
            "win-b": {"render_count": view_b.render_count,
                      "updates_received": view_b.updates_received,
                      "displayed_text": view_b.displayed_text,
                      "in_sync": view_b.displayed_text == final_text},
        },
        "steps": steps,
        "final_text": final_text,
        "views_in_sync": (view_a.displayed_text == final_text
                          and view_b.displayed_text == final_text),
        "data_flow": "UI action -> reducer -> immutable-ish snapshot -> subscribed views render",
        "unidirectional": True,
        "views_mutate_store_directly": False,
    }


def naive_shared_state_stale(*, edit_a: str = SHARED_EDIT_A,
                              edit_b: str = SHARED_EDIT_B,
                              initial_text: str = SHARED_DOC_INITIAL) -> dict[str, Any]:
    """朴素架构：两窗口共用同一个可变 dict，视图只在创建时渲染一次、无订阅。"""
    shared = {"text": initial_text}

    class NaiveEditorView:
        """发起编辑的窗口：直接改共享 dict 并刷新自己的缓存。"""

        def __init__(self) -> None:
            self.displayed_text = shared["text"]
            self.render_count = 1

        def append(self, piece: str) -> None:
            shared["text"] += piece  # 直接写共享可变状态，没有 action/store
            self.displayed_text = shared["text"]
            self.render_count += 1

    class NaivePassiveView:
        """另一个窗口：创建时渲染一次，之后没有任何更新通道。"""

        def __init__(self) -> None:
            self.displayed_text = shared["text"]
            self.render_count = 1

    editor_a = NaiveEditorView()
    passive_b = NaivePassiveView()
    editor_a.append(edit_a)
    editor_a.append(edit_b)
    return {
        "shared_text": shared["text"],
        "editor_window_a_display": editor_a.displayed_text,
        "other_window_b_display": passive_b.displayed_text,
        "b_stale": passive_b.displayed_text != shared["text"],
        "b_display_frozen_at_initial": passive_b.displayed_text == initial_text,
        "subscription_count": 0,
        "direct_mutation_count": 2,
        "cross_window_update_delivered": False,
        "render_counts": {"win-a": editor_a.render_count, "win-b": passive_b.render_count},
    }


# --------------------------------------------------------------------------- #
#  场景 1：状态按迁移而非重建
# --------------------------------------------------------------------------- #

MIGRATE_DEFAULTS: dict[str, Any] = {
    "source_window_id": "win-main",
    "target_window_id": "win-tear-1",
    "tab_id": REPORT_TAB_ID,
    "pointer": [POINTER_X, POINTER_Y],
    "monitors": None,
}
MIGRATE_ALIASES = {
    "pointer": ("mouse", "position", "cursor_point", "point", "pointer_xy"),
    "monitors": ("screens", "displays", "monitor_list"),
    "tab_id": ("tab", "dragged_tab"),
}


def _state_migrate_scenario(cfg: Mapping[str, Any]) -> dict[str, Any]:
    c = _resolve_config(MIGRATE_DEFAULTS, cfg, MIGRATE_ALIASES)
    monitors = normalize_monitors(c.get("monitors"))
    point = normalize_pointer(c.get("pointer"))
    mgr, src_id = build_canonical_workspace(monitors=monitors)

    # 本场景的叙事固定为“季度报告”标签带着草稿标记迁出（配置只影响屏幕/落点几何）
    tx = mgr.tear_out(src_id, REPORT_TAB_ID, point,
                      fail_create=False, target_wid=str(c["target_window_id"]))
    naive = naive_rebuild_tear()

    mig = tx["migration"]
    source = tx["source"]
    target = tx["target"]
    canonical_state = report_page_state()
    canonical_equal = state_payload_equal(canonical_state, mig.get("state_snapshot"))
    remaining_expected = [t for t in canonical_tab_ids() if t != REPORT_TAB_ID]
    canonical_rect = place_window_at_pointer(POINTER_X, POINTER_Y, MON_RIGHT)["rect"]
    pointer_is_canonical = (abs(point["x"] - POINTER_X) <= _EPS
                            and abs(point["y"] - POINTER_Y) <= _EPS
                            and c.get("monitors") is None)
    rect_is_canonical = bool(target and target["rect"] == canonical_rect)

    # ok = 无论调用方给什么几何配置，迁移机制本身都成立（状态同句柄、零重初始化）
    fixed_ok = bool(
        tx["status"] == "migrated"
        and mig["migrated"] is True
        and mig["reinitialized"] is False
        and mig["page_init_count"] == 0
        and mig["payload_equal"] is True
        and canonical_equal["equal"]
        and target is not None and target["visible"] is True
        and target["paint_count"] >= 1
        and source["tab_ids"] == remaining_expected
        and source["active_tab_id"] in remaining_expected
        and REPORT_MARKER in str(mig.get("state_snapshot", {}).get("text", ""))
    )
    strong = bool(
        fixed_ok
        and pointer_is_canonical and rect_is_canonical
        and source["active_tab_id"] == "tab-code"
        and naive["reinitialized"] is True
        and naive["marker_preserved"] is False
        and naive["edit_content_preserved"] is False
        and naive["init_count"] == 1
        and naive["lost_edit_markers"] == 1
    )

    return {
        "ok": fixed_ok,
        "fix": "state_migrate",
        "principle": "状态按迁移而非重建",
        "mechanism": (
            "tear-off transfers the live page-state handle (same state_id and payload) "
            "into the new window; the page factory is never invoked for the migrated tab, "
            "so text/cursor/scroll/selection/dirty/revision survive byte-for-byte"
        ),
        "seed": _seed_value(cfg.get("seed", 1)),
        "pointer": tx["pointer"],
        "screen": tx["screen"],
        "migration": {
            "mode": "migrate_same_handle",
            "tab_id": REPORT_TAB_ID,
            "state_id": mig.get("state_id"),
            "reinitialized": False,
            "page_init_count": 0,
            "preserved_fields": mig.get("preserved_fields", PRESERVED_STATE_FIELDS),
            "payload_equal": mig["payload_equal"],
            "canonical_payload_equal": canonical_equal["equal"],
            "state_after": mig.get("state_snapshot"),
            "from_window": mig.get("from_window"),
            "to_window": mig.get("to_window"),
        },
        "source_window_after": source,
        "target_window_after": target,
        "transaction_phases": tx["phases"],
        "naive": naive,
        "proof": {
            "migration_preserves_all_edits": mig["payload_equal"] and canonical_equal["equal"],
            "no_page_reinit_on_migration": mig["page_init_count"] == 0,
            "target_window_visible_and_painted": bool(target and target["visible"]
                                                      and target["paint_count"] >= 1),
            "source_active_switches_to_neighbor": source["active_tab_id"] == "tab-code",
            "naive_rebuild_loses_edits": naive["edit_content_preserved"] is False
            and naive["marker_preserved"] is False,
            "canonical_fixture_strong": strong,
        },
    }


def tdo_state_migrate(seed: Any = 1, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """场景：把“季度报告”标签拖出到右屏新窗口，编辑状态整体迁移、零丢失。"""
    cfg = _config_from_seed(seed, kwargs, args)
    return _state_migrate_scenario(cfg)


# --------------------------------------------------------------------------- #
#  场景 2：失败按回滚原窗口
# --------------------------------------------------------------------------- #

ROLLBACK_DEFAULTS: dict[str, Any] = {
    "fail_create": True,       # canonical 夹具：新窗口创建必然失败
    "fail_reason": "display surface unavailable: 显示器句柄获取失败（模拟）",
    "pointer": [POINTER_X, POINTER_Y],
    "monitors": None,
}
ROLLBACK_ALIASES = {
    "fail_create": ("fail", "inject_failure", "create_fails", "fail_at_create"),
    "fail_reason": ("reason", "error", "failure_reason"),
    "pointer": ("mouse", "position", "point"),
}


def _rollback_on_fail_scenario(cfg: Mapping[str, Any]) -> dict[str, Any]:
    c = _resolve_config(ROLLBACK_DEFAULTS, cfg, ROLLBACK_ALIASES)
    fail_create = c["fail_create"]
    if isinstance(fail_create, str):
        fail_create = fail_create not in ("", "false", "0", "none", "no")
    fail_create = bool(fail_create)
    monitors = normalize_monitors(c.get("monitors"))
    point = normalize_pointer(c.get("pointer"))

    mgr, src_id = build_canonical_workspace(monitors=monitors)
    tx = mgr.tear_out(src_id, REPORT_TAB_ID, point,
                      fail_create=fail_create,
                      fail_reason=str(c["fail_reason"]))
    naive = naive_destroy_first_failure()

    rb = tx.get("rollback", {})
    source = tx.get("source", {})
    marker_intact = REPORT_MARKER in str(mgr.tab_states[REPORT_TAB_ID].get("text", ""))

    if fail_create:
        mode = "rollback"
        mechanism_ok = bool(
            tx["status"] == "rolled_back"
            and rb.get("performed") is True
            and rb.get("restored") is True
            and rb.get("source_tab_ids_restored") is True
            and rb.get("active_restored") is True
            and rb.get("state_payload_equal") is True
            and rb.get("target_window_created") is False
            and rb.get("destroyed_pages") == 0
            and source.get("tab_count") == 5
            and source.get("tab_ids") == canonical_tab_ids()
            and source.get("active_tab_id") == REPORT_TAB_ID
            and source.get("page_destroyed") is False
            and marker_intact
        )
        strong = bool(
            mechanism_ok
            and naive["create_failed"] is True
            and naive["report_page_destroyed"] is True
            and naive["dragged_content_available_in_any_window"] is False
            and naive["both_windows_empty_of_dragged_content"] is True
            and naive["source_tab_count_after"] == 4
            and naive["target_window"] is None
        )
    else:
        mode = "committed"
        mig = tx.get("migration", {})
        target = tx.get("target")
        remaining = [t for t in canonical_tab_ids() if t != REPORT_TAB_ID]
        mechanism_ok = bool(
            tx["status"] == "migrated"
            and mig.get("migrated") is True
            and mig.get("payload_equal") is True
            and mig.get("reinitialized") is False
            and target is not None and target.get("visible") is True
            and source.get("tab_ids") == remaining
            and marker_intact
        )
        strong = False  # 强对照夹具固定为“注入建窗失败 + 回滚”路径

    return {
        "ok": mechanism_ok,
        "fix": "rollback_on_fail",
        "principle": "失败按回滚原窗口",
        "mechanism": (
            "tear-off is a transaction: snapshot source, resolve screen, create the target "
            "window first, and only then migrate state and detach the source tab; if window "
            "creation fails the source tab order, active tab and page payload are restored "
            "from the backup and no half-window remains"
        ),
        "seed": _seed_value(cfg.get("seed", 1)),
        "mode": mode,
        "failure_injected": fail_create,
        "fixed": {
            "mode": mode,
            "status": tx["status"],
            "error": tx.get("reason"),
            "phases": tx["phases"],
            "rollback": rb,
            "source_after": source,
            "target_after": tx.get("target"),
            "source_state_marker_intact": marker_intact,
            "manager_counters": tx.get("manager"),
        },
        "naive": naive,
        "proof": {
            "rollback_restores_tab_order": rb.get("source_tab_ids_restored") is True
            and source.get("tab_ids") == canonical_tab_ids(),
            "rollback_restores_active_tab": rb.get("active_restored") is True
            and source.get("active_tab_id") == REPORT_TAB_ID,
            "rollback_restores_page_state": rb.get("state_payload_equal") is True
            and marker_intact,
            "no_target_window_left_behind": rb.get("target_window_created") is False,
            "no_page_destroyed_in_fixed_flow": rb.get("destroyed_pages") == 0,
            "naive_destroyed_page_before_create": naive["report_page_destroyed"] is True,
            "naive_ends_with_both_windows_empty":
                naive["both_windows_empty_of_dragged_content"] is True,
            "canonical_fixture_strong": strong,
        },
    }


def tdo_rollback_on_fail(seed: Any = 1, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """场景：注入新窗口创建失败，固定事务回滚原窗口；对照朴素实现双空。"""
    cfg = _config_from_seed(seed, kwargs, args)
    return _rollback_on_fail_scenario(cfg)


# --------------------------------------------------------------------------- #
#  场景 3：共享按单向数据流
# --------------------------------------------------------------------------- #

UNIDIRECTIONAL_DEFAULTS: dict[str, Any] = {
    "edit_a": SHARED_EDIT_A,
    "edit_b": SHARED_EDIT_B,
    "initial_text": SHARED_DOC_INITIAL,
}
UNIDIRECTIONAL_ALIASES = {
    "edit_a": ("marker_a", "edit1", "append_a"),
    "edit_b": ("marker_b", "edit2", "append_b"),
    "initial_text": ("initial", "text", "doc_text"),
}


def _unidirectional_scenario(cfg: Mapping[str, Any]) -> dict[str, Any]:
    c = _resolve_config(UNIDIRECTIONAL_DEFAULTS, cfg, UNIDIRECTIONAL_ALIASES)
    fixed = unidirectional_scenario_data(edit_a=str(c["edit_a"]),
                                          edit_b=str(c["edit_b"]),
                                          initial_text=str(c["initial_text"]))
    naive = naive_shared_state_stale(edit_a=str(c["edit_a"]),
                                     edit_b=str(c["edit_b"]),
                                     initial_text=str(c["initial_text"]))
    fixed_ok = bool(
        fixed["unidirectional"] is True
        and fixed["views_in_sync"] is True
        and fixed["store"]["revision"] == 2
        and fixed["store"]["subscriber_count"] == 2
        and fixed["views"]["win-a"]["render_count"] == 3
        and fixed["views"]["win-b"]["render_count"] == 3
        and fixed["steps"][0]["views"]["win-b"]["cross_window_updated"] is True
        and fixed["steps"][1]["views"]["win-a"]["cross_window_updated"] is True
    )
    strong = bool(
        fixed_ok
        and naive["b_stale"] is True
        and naive["b_display_frozen_at_initial"] is True
        and naive["subscription_count"] == 0
        and naive["cross_window_update_delivered"] is False
        and naive["editor_window_a_display"] == fixed["final_text"]
    )
    return {
        "ok": fixed_ok,
        "fix": "unidirectional",
        "principle": "共享按单向数据流",
        "mechanism": (
            "shared logical state lives in a single store; window views subscribe and "
            "re-render from immutable-ish snapshots after dispatched actions; edits in one "
            "window notify every subscriber so the other window's UI updates, and no view "
            "writes the shared state directly"
        ),
        "seed": _seed_value(cfg.get("seed", 1)),
        "fixed": fixed,
        "naive": naive,
        "proof": {
            "both_views_render_store_state": fixed["views_in_sync"],
            "cross_window_update_after_edit_a":
                fixed["steps"][0]["views"]["win-b"]["cross_window_updated"],
            "cross_window_update_after_edit_b":
                fixed["steps"][1]["views"]["win-a"]["cross_window_updated"],
            "all_changes_via_actions": fixed["store"]["action_count"] == 2
            and fixed["views_mutate_store_directly"] is False,
            "naive_other_view_stale": naive["b_stale"],
            "naive_has_no_subscription": naive["subscription_count"] == 0,
            "canonical_fixture_strong": strong,
        },
    }


def tdo_unidirectional(seed: Any = 1, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """场景：拆分后两窗口共享文档，action/store/订阅驱动跨窗刷新。"""
    cfg = _config_from_seed(seed, kwargs, args)
    return _unidirectional_scenario(cfg)


# --------------------------------------------------------------------------- #
#  场景 4：插入按落点索引
# --------------------------------------------------------------------------- #

INSERT_DEFAULTS: dict[str, Any] = {
    "drop_x": DROP_X,
    "tab_width": TAB_WIDTH,
    "tab_height": TAB_HEIGHT,
    "tab_gap": TAB_GAP,
    "origin_x": STRIP_ORIGIN_X,
    "destination_tab_ids": ["tab-home", "tab-mail", "tab-code", "tab-settings"],
    "dragged_tab_id": REPORT_TAB_ID,
    "probe_xs": [40.0, 128.0, 296.0, 384.0, 464.0, DROP_X, 700.0, -50.0, 5000.0],
}
INSERT_ALIASES = {
    "drop_x": ("x", "pointer_x", "drop_position", "mouse_x", "insert_x"),
    "tab_width": ("width", "tab_w"),
    "tab_gap": ("gap", "spacing"),
    "destination_tab_ids": ("tabs", "tab_ids", "order_before"),
}


def _insert_index_scenario(cfg: Mapping[str, Any]) -> dict[str, Any]:
    c = _resolve_config(INSERT_DEFAULTS, cfg, INSERT_ALIASES)
    dest_ids = id_list(c["destination_tab_ids"],
                       ["tab-home", "tab-mail", "tab-code", "tab-settings"])
    dragged = str(c["dragged_tab_id"])
    tw, th, gap = c["tab_width"], c["tab_height"], c["tab_gap"]
    ox = c["origin_x"]
    rects = tab_strip_rects(dest_ids, origin_x=ox, tab_width=tw,
                            tab_height=th, gap=gap)
    drop_x = _num(c["drop_x"], DROP_X)
    landing = insertion_index_at_x(rects, drop_x)
    indicator_x = slot_indicator_x(rects, landing, gap=gap)
    order_after = insert_at(dest_ids, dragged, landing)
    naive_after = list(dest_ids) + [dragged]
    naive_index = len(dest_ids)

    probes = []
    for px in c["probe_xs"]:
        px_v = _num(px)
        idx = insertion_index_at_x(rects, px_v)
        probes.append({
            "x": px_v,
            "landing_index": idx,
            "indicator_x": slot_indicator_x(rects, idx, gap=gap),
            "result_order": insert_at(dest_ids, dragged, idx),
        })

    # 同窗口重排探针：把 settings（末尾）拖到 x=128（home/mail 之间 -> 下标 1）
    reorder_rects = tab_strip_rects(canonical_tab_ids(), origin_x=ox,
                                    tab_width=tw, tab_height=th, gap=gap)
    reorder_index = insertion_index_at_x(reorder_rects, 128.0)
    reorder_after = move_id_to_index(canonical_tab_ids(), "tab-settings", reorder_index)

    canonical = {
        "drop_x": drop_x,
        "computed_index": landing,
        "landing_index": landing,
        "indicator_x": indicator_x,
        "slot_rule": "first tab whose mid_x is strictly greater than pointer x",
        "order_before": dest_ids,
        "order_after": order_after,
        "dragged_index_after": order_after.index(dragged),
        "tab_rects": rects,
    }
    # 机制正确性对任意落点/配置都成立：索引由规则算出、顺序与索引一致、指示线在槽位
    mechanism_ok = bool(
        landing == insertion_index_at_x(rects, drop_x)
        and 0 <= landing <= len(dest_ids)
        and order_after[order_after.index(dragged)] == dragged
        and order_after.index(dragged) == landing
        and abs(indicator_x - slot_indicator_x(rects, landing, gap=gap)) <= _EPS
        and all(0 <= p["landing_index"] <= len(dest_ids) for p in probes)
        and all(p["result_order"][p["landing_index"]] == dragged for p in probes)
        and reorder_after.index("tab-settings") == reorder_index
    )
    canonical_config = (
        abs(drop_x - DROP_X) <= _EPS
        and dest_ids == ["tab-home", "tab-mail", "tab-code", "tab-settings"]
        and abs(_num(tw, TAB_WIDTH) - TAB_WIDTH) <= _EPS
        and abs(_num(gap, TAB_GAP) - TAB_GAP) <= _EPS
    )
    strong = bool(
        mechanism_ok
        and canonical_config
        and landing == EXPECTED_LANDING_INDEX
        and canonical["dragged_index_after"] == EXPECTED_LANDING_INDEX
        and order_after == ["tab-home", "tab-mail", "tab-code", REPORT_TAB_ID, "tab-settings"]
        and abs(indicator_x - DROP_X) <= _EPS
        and probes[[p["x"] for p in probes].index(384.0)]["landing_index"] == 2
        and probes[0]["landing_index"] == 0
        and probes[-1]["landing_index"] == len(dest_ids)
        and naive_index == 4
        and naive_after == ["tab-home", "tab-mail", "tab-code", "tab-settings", REPORT_TAB_ID]
        and naive_after.index(dragged) == 4
        and order_after != naive_after
    )

    return {
        "ok": mechanism_ok,
        "fix": "insert_index",
        "principle": "插入按落点索引",
        "mechanism": (
            "the drop position is hit-tested against the laid-out tab strip: the pointer x "
            "is compared with each tab midpoint to derive the insertion slot index, the "
            "indicator line is drawn at that slot boundary, and the tab is inserted at that "
            "index instead of being appended"
        ),
        "seed": _seed_value(cfg.get("seed", 1)),
        "canonical_config": canonical_config,
        "canonical_drop": canonical,
        "probes": probes,
        "same_window_reorder": {
            "dragged_tab_id": "tab-settings", "pointer_x": 128.0,
            "landing_index": reorder_index, "order_after": reorder_after,
        },
        "naive": {
            "strategy": "append_to_end",
            "insert_index": naive_index,
            "order_after": naive_after,
            "dragged_index_after": naive_after.index(dragged),
            "ignores_drop_point": True,
        },
        "proof": {
            "lands_at_drop_index": landing == canonical["dragged_index_after"]
            and order_after.index(dragged) == landing,
            "indicator_at_slot_boundary": abs(indicator_x - slot_indicator_x(
                rects, landing, gap=gap)) <= _EPS,
            "index_clamped_to_strip": all(0 <= p["landing_index"] <= len(dest_ids)
                                           for p in probes),
            "original_slot_restorable": probes[[p["x"] for p in probes].index(384.0)]
            ["landing_index"] == 2 if 384.0 in [p["x"] for p in probes] else None,
            "naive_appends_to_end": naive_after.index(dragged) == len(dest_ids),
            "canonical_landing_is_index_3": landing == EXPECTED_LANDING_INDEX,
            "canonical_fixture_strong": strong,
        },
    }


def tdo_insert_index(seed: Any = 1, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """场景：把拖回的报告标签放到 code/settings 之间的落点（下标 3）。"""
    cfg = _config_from_seed(seed, kwargs, args)
    return _insert_index_scenario(cfg)


# --------------------------------------------------------------------------- #
#  场景 5：位置按鼠标屏幕
# --------------------------------------------------------------------------- #

SCREEN_DEFAULTS: dict[str, Any] = {
    "pointer": [POINTER_X, POINTER_Y],
    "monitors": None,
    "window_width": TEAR_WINDOW_WIDTH,
    "window_height": TEAR_WINDOW_HEIGHT,
    "grab_dx": GRAB_OFFSET_X,
    "grab_dy": GRAB_OFFSET_Y,
}
SCREEN_ALIASES = {
    "pointer": ("mouse", "position", "cursor", "point", "mouse_position"),
    "monitors": ("screens", "displays", "monitor_list"),
    "window_width": ("width", "win_w"),
    "window_height": ("height", "win_h"),
}


def _mouse_screen_scenario(cfg: Mapping[str, Any]) -> dict[str, Any]:
    c = _resolve_config(SCREEN_DEFAULTS, cfg, SCREEN_ALIASES)
    monitors = normalize_monitors(c.get("monitors"))
    point = normalize_pointer(c.get("pointer"))
    placed = place_window_at_pointer(
        point["x"], point["y"], resolve_mouse_screen(monitors, point["x"], point["y"])["monitor"],
        width=c["window_width"], height=c["window_height"],
        grab_dx=c["grab_dx"], grab_dy=c["grab_dy"])
    screen = resolve_mouse_screen(monitors, point["x"], point["y"])
    rect = placed["rect"]
    mon = screen["monitor"]

    # 附加探针：右屏顶部不钳制 / 左屏负坐标 / 屏外回退主屏
    probe_right_top = place_window_at_pointer(
        2600.0, 200.0, MON_RIGHT, c["window_width"], c["window_height"],
        c["grab_dx"], c["grab_dy"])
    left_screen = resolve_mouse_screen(MONITORS_WITH_LEFT, -1200.0, 400.0)
    probe_left = place_window_at_pointer(
        -1200.0, 400.0, left_screen["monitor"], c["window_width"],
        c["window_height"], c["grab_dx"], c["grab_dy"])
    outside = resolve_mouse_screen(CANONICAL_MONITORS, 5000.0, 500.0)
    probe_outside = place_window_at_pointer(
        5000.0, 500.0, outside["monitor"], c["window_width"],
        c["window_height"], c["grab_dx"], c["grab_dy"])

    naive_rect = make_rect(120.0, 80.0, 1400.0, 880.0)
    naive_mon = monitor_at_pointer(CANONICAL_MONITORS,
                                   (naive_rect["left"] + naive_rect["right"]) / 2,
                                   (naive_rect["top"] + naive_rect["bottom"]) / 2)

    within_work = (rect["left"] >= mon["work_left"] - _EPS
                   and rect["top"] >= mon["work_top"] - _EPS
                   and rect["right"] <= mon["work_right"] + _EPS
                   and rect["bottom"] <= mon["work_bottom"] + _EPS)
    resolution_consistent = bool(
        screen["fallback_used"]
        or rect_contains(mon, point["x"], point["y"])
    )
    # 内置多屏探针套件：恒定几何，任何配置下都必须成立
    probe_suite_ok = bool(
        probe_right_top["rect"]["top"] == 176.0
        and probe_right_top["rect"]["left"] == 2504.0
        and left_screen["monitor"]["id"] == "mon-left"
        and abs(probe_left["rect"]["left"] - (-1296.0)) <= _EPS
        and abs(probe_left["rect"]["top"] - 240.0) <= _EPS
        and outside["fallback_used"] is True
        and outside["monitor"]["id"] == "mon-main"
        and abs(probe_outside["rect"]["left"] - 640.0) <= _EPS
        and abs(probe_outside["rect"]["top"] - 240.0) <= _EPS
    )
    # ok = 对调用方给定的指针/显示器配置，“按鼠标屏幕定位 + 工作区钳制”机制成立
    mechanism_ok = bool(
        within_work and resolution_consistent
        and rect["width"] > 0 and rect["height"] > 0
        and probe_suite_ok
    )
    pointer_is_canonical = (
        abs(point["x"] - POINTER_X) <= _EPS and abs(point["y"] - POINTER_Y) <= _EPS
        and c.get("monitors") is None
    )
    canonical_rect_ok = bool(
        mon["id"] == "mon-right" and not screen["fallback_used"]
        and abs(rect["left"] - 2354.0) <= _EPS
        and abs(rect["top"] - 240.0) <= _EPS
        and abs(rect["right"] - 3634.0) <= _EPS
        and abs(rect["bottom"] - 1040.0) <= _EPS
        and placed["clamped_top"] is True
    )
    strong = bool(
        mechanism_ok and pointer_is_canonical and canonical_rect_ok
        and naive_mon is not None and naive_mon["id"] == "mon-main"
        and naive_rect["left"] == 120.0
        and not rect_contains(MON_RIGHT, naive_rect["left"] + 10, naive_rect["top"] + 10)
    )

    return {
        "ok": mechanism_ok,
        "fix": "mouse_screen",
        "principle": "位置按鼠标屏幕",
        "mechanism": (
            "hit-test the pointer against every monitor bounds (including negative-origin "
            "displays), place the tear-off window with the grab offset, then clamp its rect "
            "into that monitor's work area; when the pointer is outside every monitor, fall "
            "back to the primary display"
        ),
        "seed": _seed_value(cfg.get("seed", 1)),
        "canonical_config": pointer_is_canonical,
        "pointer": point,
        "monitor": {"id": mon["id"], "label": mon["label"], "primary": mon["primary"],
                    "bounds": {k: mon[k] for k in ("left", "top", "right", "bottom")},
                    "work_area": {"left": mon["work_left"], "top": mon["work_top"],
                                 "right": mon["work_right"], "bottom": mon["work_bottom"]},
                    "fallback_used": screen["fallback_used"]},
        "window_rect": rect,
        "placement": {k: v for k, v in placed.items() if k != "rect"},
        "probes": [
            {"name": "right_screen_canonical", "pointer": [POINTER_X, POINTER_Y],
             "monitor_id": mon["id"], "rect": rect},
            {"name": "right_screen_top_no_clamp", "pointer": [2600.0, 200.0],
             "monitor_id": "mon-right", "rect": probe_right_top["rect"]},
            {"name": "left_negative_origin", "pointer": [-1200.0, 400.0],
             "monitor_id": left_screen["monitor"]["id"], "rect": probe_left["rect"]},
            {"name": "outside_all_fallback_primary", "pointer": [5000.0, 500.0],
             "monitor_id": outside["monitor"]["id"], "fallback_used": True,
             "rect": probe_outside["rect"]},
        ],
        "naive": {
            "strategy": "always_open_on_primary_default_cascade",
            "rect": naive_rect,
            "monitor_id": naive_mon["id"] if naive_mon else "mon-main",
            "follows_pointer_screen": False,
        },
        "proof": {
            "window_on_pointer_monitor": resolution_consistent and within_work,
            "window_clamped_into_work_area": within_work,
            "multi_monitor_negative_origin_supported":
                left_screen["monitor"]["id"] == "mon-left",
            "outside_pointer_falls_back_to_primary": outside["fallback_used"],
            "naive_always_uses_primary": (naive_mon is not None
                                          and naive_mon["id"] == "mon-main"),
            "canonical_rect_on_right_screen": canonical_rect_ok,
            "canonical_fixture_strong": strong,
        },
    }


def tdo_mouse_screen(seed: Any = 1, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """场景：鼠标在右屏 (2450,520)，新窗口出现在右屏并钳制进工作区。"""
    cfg = _config_from_seed(seed, kwargs, args)
    return _mouse_screen_scenario(cfg)


# --------------------------------------------------------------------------- #
#  场景 6：窗口按创建可见
# --------------------------------------------------------------------------- #

VISIBLE_DEFAULTS: dict[str, Any] = {
    "window_id": "win-tear-visible",
    "monitor_id": "mon-right",
    "rect": {"left": 2354.0, "top": 240.0, "right": 3634.0, "bottom": 1040.0},
}
VISIBLE_ALIASES = {"window_id": ("wid", "id"), "monitor_id": ("monitor", "screen")}


def _window_visible_scenario(cfg: Mapping[str, Any]) -> dict[str, Any]:
    c = _resolve_config(VISIBLE_DEFAULTS, cfg, VISIBLE_ALIASES)
    mgr = TearoffManager(monitors=CANONICAL_MONITORS)
    created = mgr.create_window(
        wid=str(c["window_id"]), rect=rect_of(c["rect"]),
        monitor_id=str(c["monitor_id"]), title=f"{REPORT_TITLE} — 拖出窗口",
        tab_ids=[REPORT_TAB_ID], active_tab_id=REPORT_TAB_ID,
        visible=True, show=True)
    win = created["window"]
    fixed = {
        "window_id": win["id"],
        "visible": win["visible"],
        "show_calls": win["show_calls"],
        "paint_count": win["paint_count"],
        "first_painted": win["paint_count"] >= 1,
        "in_visible_window_list": win["id"] in [w["id"] for w in mgr.visible_windows()],
        "event_types": [e["type"] for e in mgr.events],
        "visible_window_ids": [w["id"] for w in mgr.visible_windows()],
    }

    # 显式预加载（visible=False）后再 show：生命周期同样正确
    pre = mgr.create_window(wid="win-preload", rect=make_rect(120, 80, 1400, 880),
                            monitor_id="mon-main", title="预加载窗口",
                            visible=False, show=False)
    pre_win = pre["window"]
    preload_before = {"visible": pre_win["visible"], "paint_count": pre_win["paint_count"]}
    mgr.show_window("win-preload")
    preload_after = {"visible": pre_win["visible"], "paint_count": pre_win["paint_count"]}

    # 朴素实现：create 只建对象（默认 hidden），show 挂在可能丢失的异步 ready 回调上
    naive_window = {"id": "win-naive-hidden", "visible": False,
                    "show_calls": 0, "paint_count": 0}
    naive = {
        "strategy": "create_hidden_then_async_show",
        "window": naive_window,
        "show_called": False,
        "first_painted": False,
        "visible_window_count": 0,
        "hidden_window_count": 1,
        "user_sees_window": False,
        "root_cause": "tear-off path never invokes show() synchronously; the async ready "
                      "callback is dropped when the drag transaction finishes",
    }

    fixed_ok = bool(
        created["ok"] and fixed["visible"] is True
        and fixed["show_calls"] == 1
        and fixed["paint_count"] == 1
        and fixed["first_painted"] is True
        and fixed["in_visible_window_list"] is True
        and "window_created" in fixed["event_types"]
        and "window_shown" in fixed["event_types"]
        and "first_paint" in fixed["event_types"]
        and preload_before["visible"] is False
        and preload_after["visible"] is True
        and preload_after["paint_count"] == 1
    )
    strong = bool(
        fixed_ok
        and naive["window"]["visible"] is False
        and naive["show_called"] is False
        and naive["first_painted"] is False
        and naive["user_sees_window"] is False
    )
    return {
        "ok": fixed_ok,
        "fix": "window_visible",
        "principle": "窗口按创建可见",
        "mechanism": (
            "the tear-off window is created with visible=True and the same synchronous "
            "step calls show() and performs the first render/paint; visibility is part of "
            "the creation contract rather than a best-effort later callback"
        ),
        "seed": _seed_value(cfg.get("seed", 1)),
        "fixed": fixed,
        "deferred_show_probe": {"before": preload_before, "after": preload_after},
        "naive": naive,
        "proof": {
            "created_visible": fixed["visible"] is True,
            "show_called_synchronously": fixed["show_calls"] == 1,
            "first_paint_done": fixed["first_painted"],
            "window_listed_as_visible": fixed["in_visible_window_list"],
            "deferred_show_still_works": preload_after["visible"] is True,
            "naive_window_stays_hidden": naive["user_sees_window"] is False,
            "canonical_fixture_strong": strong,
        },
    }


def tdo_window_visible(seed: Any = 1, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """场景：拖出新窗口创建即 show + 首帧；对照异步 show 丢失导致的不可见。"""
    cfg = _config_from_seed(seed, kwargs, args)
    return _window_visible_scenario(cfg)


# --------------------------------------------------------------------------- #
#  统一事件时间线与重放机器（供 build / audit / replay 使用）
# --------------------------------------------------------------------------- #

FIX_IDS = ["state_migrate", "rollback_on_fail", "unidirectional",
            "insert_index", "mouse_screen", "window_visible"]
FIX_FNS = {
    "state_migrate": tdo_state_migrate,
    "rollback_on_fail": tdo_rollback_on_fail,
    "unidirectional": tdo_unidirectional,
    "insert_index": tdo_insert_index,
    "mouse_screen": tdo_mouse_screen,
    "window_visible": tdo_window_visible,
}

AUDIT_TITLES = {
    "state_migrate": "状态按迁移而非重建：拖出后页面状态整体迁移，编辑/光标/滚动不重置",
    "rollback_on_fail": "失败按回滚原窗口：建窗失败时原窗口标签与页面完整恢复、无残留空窗",
    "unidirectional": "共享按单向数据流：action→store→快照→视图，跨窗修改自动刷新",
    "insert_index": "插入按落点索引：拖回按指针落点计算下标，插到槽位而非追加末尾",
    "mouse_screen": "位置按鼠标屏幕：新窗口落在指针所在显示器并钳制进工作区",
    "window_visible": "窗口按创建可见：创建即显示并完成首帧渲染",
}


def _default_timeline() -> list[dict[str, Any]]:
    """一条覆盖六类机制的确定性拖出/拖回事件时间线。"""
    return [
        {"type": "desktop_setup", "monitors": ["mon-main", "mon-right"], "monitor_count": 2},
        {"type": "tab_open", "tab_id": "tab-home", "title": "首页"},
        {"type": "tab_open", "tab_id": "tab-mail", "title": "收件箱"},
        {"type": "tab_open", "tab_id": REPORT_TAB_ID, "title": REPORT_TITLE,
         "state_id": REPORT_STATE_ID, "marker": REPORT_MARKER},
        {"type": "tab_open", "tab_id": "tab-code", "title": "teardown.py"},
        {"type": "tab_open", "tab_id": "tab-settings", "title": "设置"},
        {"type": "page_edit", "tab_id": REPORT_TAB_ID, "cursor": REPORT_CURSOR,
         "revision": REPORT_REVISION, "marker": REPORT_MARKER},
        {"type": "drag_start", "tab_id": REPORT_TAB_ID, "pointer": {"x": 1200, "y": 200}},
        {"type": "tearoff_success", "tab_id": REPORT_TAB_ID, "window_id": "win-tear-1",
         "monitor_id": "mon-right", "pointer": {"x": POINTER_X, "y": POINTER_Y},
         "state_preserved": True, "state_id": REPORT_STATE_ID},
        {"type": "store_edit", "view": "win-a", "marker": SHARED_EDIT_A.strip(),
         "revision": 1},
        {"type": "store_edit", "view": "win-b", "marker": SHARED_EDIT_B.strip(),
         "revision": 2},
        {"type": "tearoff_failure", "fail": "create_window", "reason": "display_unavailable",
         "rollback_performed": True},
        {"type": "drop_back", "tab_id": REPORT_TAB_ID, "x": DROP_X,
         "landing_index": EXPECTED_LANDING_INDEX,
         "order_after": ["tab-home", "tab-mail", "tab-code", REPORT_TAB_ID, "tab-settings"]},
        {"type": "window_show", "window_id": "win-tear-1", "paint": 1, "visible": True},
    ]


def _replay_timeline(events: Any) -> dict[str, Any]:
    """把事件流重放到最小状态机，产出最终快照（纯函数、确定性、容错）。"""
    if not isinstance(events, Sequence) or isinstance(events, (str, bytes, bytearray)):
        events = []
    state: dict[str, Any] = {
        "monitor_count": 0, "monitors": [],
        "tabs_opened": 0, "opened_tab_ids": [],
        "page_edits": 0, "last_edit_marker": None,
        "drags": 0,
        "tearoffs_committed": 0, "migrated_tabs": [], "state_preserved": False,
        "store_edits": 0, "store_revision": 0, "store_markers": [],
        "failed_creates": 0, "rollbacks": 0,
        "drop_inserts": 0, "last_landing_index": None, "last_order_after": None,
        "shows": 0, "paints": 0,
        "event_count": 0, "ignored": 0,
    }
    for ev in events:
        if not isinstance(ev, Mapping):
            state["ignored"] += 1
            continue
        state["event_count"] += 1
        etype = ev.get("type")
        if etype == "desktop_setup":
            state["monitor_count"] = _int(ev.get("monitor_count"),
                                          len(ev.get("monitors", []) or []))
            state["monitors"] = [str(m) for m in ev.get("monitors", []) if m]
        elif etype == "tab_open":
            state["tabs_opened"] += 1
            state["opened_tab_ids"].append(str(ev.get("tab_id")))
        elif etype == "page_edit":
            state["page_edits"] += 1
            state["last_edit_marker"] = ev.get("marker")
        elif etype == "drag_start":
            state["drags"] += 1
        elif etype in ("tearoff_success", "tearoff_commit"):
            state["tearoffs_committed"] += 1
            state["migrated_tabs"].append(str(ev.get("tab_id")))
            if ev.get("state_preserved"):
                state["state_preserved"] = True
        elif etype == "store_edit":
            state["store_edits"] += 1
            state["store_revision"] = max(state["store_revision"],
                                          _int(ev.get("revision"), state["store_revision"] + 1))
            if ev.get("marker"):
                state["store_markers"].append(str(ev.get("marker")))
        elif etype == "tearoff_failure":
            state["failed_creates"] += 1
            if ev.get("rollback_performed"):
                state["rollbacks"] += 1
        elif etype == "drop_back":
            state["drop_inserts"] += 1
            state["last_landing_index"] = _int(ev.get("landing_index"), 0)
            order = ev.get("order_after")
            if isinstance(order, Sequence) and not isinstance(order, (str, bytes, bytearray)):
                state["last_order_after"] = [str(t) for t in order]
        elif etype == "window_show":
            state["shows"] += 1
            state["paints"] += _int(ev.get("paint"), 1)
        else:
            state["ignored"] += 1

    state["invariants_ok"] = bool(
        state["monitor_count"] == 2
        and state["tabs_opened"] == 5
        and state["page_edits"] == 1
        and state["drags"] == 1
        and state["tearoffs_committed"] == 1
        and state["migrated_tabs"] == [REPORT_TAB_ID]
        and state["state_preserved"] is True
        and state["store_edits"] == 2
        and state["store_revision"] == 2
        and state["failed_creates"] == 1
        and state["rollbacks"] == 1
        and state["drop_inserts"] == 1
        and state["last_landing_index"] == EXPECTED_LANDING_INDEX
        and state["last_order_after"] == [
            "tab-home", "tab-mail", "tab-code", REPORT_TAB_ID, "tab-settings"]
        and state["shows"] == 1 and state["paints"] == 1
        and state["ignored"] == 0
    )
    return _json_safe(state)


# --------------------------------------------------------------------------- #
#  场景组装与九个基础设施入口
# --------------------------------------------------------------------------- #


def _build_scene(seed: Any = 1, config: Mapping[str, Any] | None = None) -> dict[str, Any]:
    seed_value = _seed_value(seed)
    base_cfg: dict[str, Any] = {"seed": seed_value}
    if config:
        base_cfg.update(copy.deepcopy(dict(config)))
    fixes = {fid: FIX_FNS[fid](base_cfg) for fid in FIX_IDS}
    timeline = _default_timeline()
    replay_snapshot = _replay_timeline(timeline)
    return {
        "kind": SLUG,
        "seed": seed_value,
        "config": base_cfg,
        "monitors": CANONICAL_MONITORS,
        "fixes": fixes,
        "timeline": timeline,
        "replay_snapshot": replay_snapshot,
    }


def _resolve_scene(seed: Any, scene: Any, kwargs: Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(scene, Mapping):
        if isinstance(scene.get("scene"), Mapping):
            return dict(scene["scene"])
        if "fixes" in scene:
            return dict(scene)
    kw_scene = kwargs.get("scene")
    if isinstance(kw_scene, Mapping):
        if isinstance(kw_scene.get("scene"), Mapping):
            return dict(kw_scene["scene"])
        if "fixes" in kw_scene:
            return dict(kw_scene)
    if isinstance(seed, Mapping):
        if isinstance(seed.get("scene"), Mapping) and "fixes" in seed["scene"]:
            return dict(seed["scene"])
        if "fixes" in seed:
            return dict(seed)
    seed_value = _seed_value(seed)
    cfg = seed if isinstance(seed, Mapping) else None
    return _build_scene(seed_value, cfg)


def load_teardown(seed: Any = 1, source: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """加载并归一化拖出窗口场景配置；接受标量 / Mapping / JSON 字符串 / 事件序列。"""
    effective = source if source is not None else seed
    input_type = type(effective).__name__
    config: dict[str, Any] = {}
    raw_events: list[Any] | None = None

    if isinstance(effective, Mapping):
        config.update(dict(effective))
    elif isinstance(effective, (bytes, bytearray)):
        effective = bytes(effective).decode("utf-8", "replace")
    if isinstance(effective, str):
        try:
            parsed = json.loads(effective)
        except (TypeError, ValueError):
            config["raw_text"] = effective
        else:
            if isinstance(parsed, Mapping):
                config.update(dict(parsed))
            elif isinstance(parsed, Sequence):
                raw_events = list(parsed)
            else:
                config["seed"] = parsed
    elif isinstance(effective, Sequence) and not isinstance(effective, (str, bytes, bytearray)):
        raw_events = list(effective)
    elif isinstance(effective, (int, float)) and not isinstance(effective, bool):
        config["seed"] = effective
    elif effective is not None:
        config["source_repr"] = repr(effective)

    if kwargs.get("config") and isinstance(kwargs["config"], Mapping):
        config.update(dict(kwargs["config"]))
    seed_value = _seed_value(config.get("seed", 1))
    return {
        "ok": True,
        "loaded": True,
        "kind": SLUG,
        "input_type": input_type,
        "seed": seed_value,
        "config": _json_safe(config),
        "event_count": len(raw_events) if raw_events is not None
        else _int(config.get("event_count", 0)),
        "events": _json_safe(raw_events),
        "entry_count": ENTRY_COUNT,
    }


def build_teardown(seed: Any = 1, config: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """构造覆盖六项修复的完整确定性场景（所有子场景均已执行并附对照证据）。"""
    if isinstance(seed, Mapping) and config is None:
        config = seed
        seed = config.get("seed", 1)
    if config is None and isinstance(kwargs.get("config"), Mapping):
        config = kwargs["config"]
    seed_value = _seed_value(seed)
    cfg = config if isinstance(config, Mapping) else None
    scene = _build_scene(seed_value, cfg)
    return {
        "ok": True,
        "built": True,
        "kind": SLUG,
        "seed": scene["seed"],
        "scene": scene,
        "summary": {
            "fixes": list(scene["fixes"].keys()),
            "all_fixes_ok": all(bool(r["ok"]) for r in scene["fixes"].values()),
            "canonical_strong_count": sum(
                1 for r in scene["fixes"].values()
                if r.get("proof", {}).get("canonical_fixture_strong")),
            "timeline_events": len(scene["timeline"]),
            "replay_invariants_ok": bool(scene["replay_snapshot"]["invariants_ok"]),
        },
    }


def _ascii_render(scene: Mapping[str, Any]) -> str:
    r1 = scene["fixes"]["state_migrate"]
    r4 = scene["fixes"]["insert_index"]
    r5 = scene["fixes"]["mouse_screen"]
    r6 = scene["fixes"]["window_visible"]
    target_rect = r5["window_rect"]
    drop = r4["canonical_drop"]
    lines = [
        f"{SLUG} tear-off layout (units=px, deterministic model)",
        "+----------------------------------------------------------------------+",
        "| virtual desktop: mon-left[-1920..0] mon-main[0..1920] mon-right[1920..3840] |",
        "+----------------------------------------------------------------------+",
        f"| [win-main] rect 120,80..1400,880 on mon-main  (5 tabs before tear)     |",
        "|   tab strip: [home][mail][code][settings]   report torn out -> 4 tabs   |",
        f"|   drop probe x={DROP_X:.0f} -> landing index {drop['landing_index']} "
        f"indicator x={drop['indicator_x']:.0f}              |",
        f"|   drop result: {' '.join(drop['order_after'])}                                |",
        "+----------------------------------------------------------------------+",
        f"| pointer ({POINTER_X:.0f},{POINTER_Y:.0f}) -> mon-right                      |",
        f"| [win-tear-1] rect {target_rect['left']:.0f},{target_rect['top']:.0f}.."
        f"{target_rect['right']:.0f},{target_rect['bottom']:.0f} (clamped to work) |",
        f"|   tab report migrated SAME state handle {r1['migration']['state_id']} "
        f"init_count=0 |",
        f"|   visible={r6['fixed']['visible']} show_calls={r6['fixed']['show_calls']} "
        f"paint={r6['fixed']['paint_count']}  (create -> show -> first paint)     |",
        "+----------------------------------------------------------------------+",
        "| rollback path: create fails -> source 5 tabs + report state restored   |",
        "| shared state: DocStore revision=2; win-a/win-b views both in sync      |",
        f"| all six fixes ok={all(bool(r['ok']) for r in scene['fixes'].values())}                              |",
        "+----------------------------------------------------------------------+",
    ]
    return "\n".join(lines)


def render_teardown(seed: Any = 1, scene: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """把场景渲染为确定性的布局树与 ASCII 文本摘要（不依赖任何 UI 框架）。"""
    resolved = _resolve_scene(seed, scene, kwargs)
    text = _ascii_render(resolved)
    r1 = resolved["fixes"]["state_migrate"]
    r4 = resolved["fixes"]["insert_index"]
    r5 = resolved["fixes"]["mouse_screen"]
    r6 = resolved["fixes"]["window_visible"]
    drop = r4["canonical_drop"]
    layout_tree = [
        {"role": "virtual_desktop",
         "rect": make_rect(-1920, 0, 3840, 1080), "monitor_count": 3},
        {"role": "monitor", "id": "mon-main", "rect": {k: CANONICAL_MONITORS[0][k]
                                                        for k in ("left", "top", "right", "bottom")}},
        {"role": "monitor", "id": "mon-right", "rect": {k: CANONICAL_MONITORS[1][k]
                                                        for k in ("left", "top", "right", "bottom")}},
        {"role": "source_window", "id": "win-main", "rect": WIN_MAIN_RECT,
         "monitor": "mon-main"},
        {"role": "tab_strip", "window": "win-main",
         "tab_ids": ["tab-home", "tab-mail", "tab-code", "tab-settings"],
         "tab_rects": drop["tab_rects"]},
        {"role": "drop_indicator", "x": drop["indicator_x"],
         "landing_index": drop["landing_index"]},
        {"role": "pointer", "x": POINTER_X, "y": POINTER_Y,
         "resolved_monitor": r5["monitor"]["id"]},
        {"role": "tear_window", "id": "win-tear-1", "rect": r5["window_rect"],
         "monitor": r5["monitor"]["id"], "visible": r6["fixed"]["visible"]},
        {"role": "migrated_page_state", "tab_id": REPORT_TAB_ID,
         "state_id": r1["migration"]["state_id"],
         "reinitialized": False, "payload_equal": r1["migration"]["payload_equal"]},
        {"role": "unidirectional_store", "revision":
         resolved["fixes"]["unidirectional"]["fixed"]["store"]["revision"],
         "synced_views": list(resolved["fixes"]["unidirectional"]["fixed"]["views"].keys())},
    ]
    return {
        "ok": True,
        "rendered": True,
        "format": "dict+ascii",
        "kind": SLUG,
        "text": text,
        "line_count": len(text.splitlines()),
        "layout_tree": layout_tree,
        "layout_node_count": len(layout_tree),
        "rendered_fixes": {name: bool(r["ok"]) for name, r in resolved["fixes"].items()},
    }


def validate_teardown(seed: Any = 1, scene: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """校验场景的全部不变量：六修复证据 + 关键恒等式 + 重放快照。"""
    resolved = _resolve_scene(seed, scene, kwargs)
    checks: list[dict[str, Any]] = []
    errors: list[str] = []

    for name, result in resolved["fixes"].items():
        passed = bool(result.get("ok"))
        checks.append({"id": f"fix_{name}", "passed": passed,
                       "title": AUDIT_TITLES[name],
                       "detail": str(result.get("mechanism", ""))[:160]})
        if not passed:
            errors.append(f"修复场景 {name} 的 ok 断言未通过")

    r1 = resolved["fixes"]["state_migrate"]
    mig_ok = bool(r1["migration"]["payload_equal"]
                  and r1["migration"]["page_init_count"] == 0
                  and r1["migration"]["canonical_payload_equal"])
    checks.append({"id": "migration_payload_identity", "passed": mig_ok,
                   "detail": "迁移前后状态字段逐字段相等且未重新初始化"})
    if not mig_ok:
        errors.append("状态迁移载荷不一致或发生了重新初始化")

    r2 = resolved["fixes"]["rollback_on_fail"]
    rb = r2["fixed"]["rollback"]
    rb_ok = bool(rb.get("state_payload_equal") and rb.get("source_tab_ids_restored")
                 and not rb.get("target_window_created"))
    checks.append({"id": "rollback_restores_source", "passed": rb_ok,
                   "detail": "建窗失败后原窗口标签/活动标签/页面状态恢复"})
    if not rb_ok:
        errors.append("失败回滚未完整恢复原窗口")

    r3 = resolved["fixes"]["unidirectional"]
    flow_ok = bool(r3["fixed"]["views_in_sync"] and r3["fixed"]["store"]["revision"] == 2)
    checks.append({"id": "unidirectional_cross_view_sync", "passed": flow_ok,
                   "detail": "两窗口视图经 store 订阅后与最终快照一致"})
    if not flow_ok:
        errors.append("单向数据流跨窗同步不成立")

    r4 = resolved["fixes"]["insert_index"]
    drop = r4["canonical_drop"]
    recomputed = insertion_index_at_x(drop["tab_rects"], drop["drop_x"])
    idx_ok = bool(
        drop["landing_index"] == recomputed
        and drop["order_after"][drop["dragged_index_after"]] == REPORT_TAB_ID
        and 0 <= drop["landing_index"] <= len(drop["order_before"])
        and abs(drop["indicator_x"] - slot_indicator_x(
            drop["tab_rects"], drop["landing_index"])) <= _EPS
    )
    if r4.get("canonical_config"):
        idx_ok = idx_ok and bool(
            drop["landing_index"] == EXPECTED_LANDING_INDEX
            and drop["order_after"] == [
                "tab-home", "tab-mail", "tab-code", REPORT_TAB_ID, "tab-settings"])
    checks.append({"id": "insert_at_drop_index", "passed": idx_ok,
                   "detail": f"drop_x={drop['drop_x']} -> index={drop['landing_index']}"})
    if not idx_ok:
        errors.append("落点索引插入结果不正确")

    r5 = resolved["fixes"]["mouse_screen"]
    rect = r5["window_rect"]
    mon = r5["monitor"]
    mon_bounds = {"left": mon["bounds"]["left"], "top": mon["bounds"]["top"],
                  "right": mon["bounds"]["right"], "bottom": mon["bounds"]["bottom"]}
    center_in_monitor = rect_contains(
        mon_bounds, (rect["left"] + rect["right"]) / 2,
        (rect["top"] + rect["bottom"]) / 2)
    screen_ok = bool(
        center_in_monitor
        and rect["left"] >= mon["work_area"]["left"] - _EPS
        and rect["top"] >= mon["work_area"]["top"] - _EPS
        and rect["right"] <= mon["work_area"]["right"] + _EPS
        and rect["bottom"] <= mon["work_area"]["bottom"] + _EPS
        and r5["proof"].get("window_clamped_into_work_area"))
    if r5.get("canonical_config"):
        screen_ok = screen_ok and mon["id"] == "mon-right"
    checks.append({"id": "window_on_pointer_screen", "passed": screen_ok,
                   "detail": f"rect={rect['left']:.0f},{rect['top']:.0f} monitor={mon['id']}"})
    if not screen_ok:
        errors.append("新窗口未落在鼠标所在屏幕/工作区")

    r6 = resolved["fixes"]["window_visible"]
    vis_ok = bool(r6["fixed"]["visible"] and r6["fixed"]["first_painted"]
                  and r6["fixed"]["show_calls"] == 1)
    checks.append({"id": "window_visible_on_create", "passed": vis_ok,
                   "detail": "创建即 show 且首帧完成"})
    if not vis_ok:
        errors.append("新窗口创建后不可见")

    snap = resolved.get("replay_snapshot", {})
    replay_ok = bool(snap.get("invariants_ok"))
    checks.append({"id": "timeline_replay_invariants", "passed": replay_ok,
                   "detail": f"events={snap.get('event_count')} ignored={snap.get('ignored')}"})
    if not replay_ok:
        errors.append("统一时间线重放不变量不成立")

    return {
        "ok": not errors,
        "valid": not errors,
        "kind": SLUG,
        "errors": errors,
        "checks": checks,
        "check_count": len(checks),
    }


def metrics_teardown(seed: Any = 1, scene: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """汇总六项修复相关的全部数值指标（扁平、JSON 安全、可跨运行比较）。"""
    resolved = _resolve_scene(seed, scene, kwargs)
    f = resolved["fixes"]
    r1, r2, r3, r4, r5, r6 = (f["state_migrate"], f["rollback_on_fail"],
                               f["unidirectional"], f["insert_index"],
                               f["mouse_screen"], f["window_visible"])
    snap = resolved.get("replay_snapshot", {})
    return {
        "ok": True,
        "kind": SLUG,
        "seed": resolved.get("seed", 1),
        # 修复 1：状态迁移
        "migrate_mode": "same_handle",
        "migrate_state_id": r1["migration"]["state_id"],
        "migrate_preserved_field_count": len(r1["migration"]["preserved_fields"]),
        "migrate_payload_equal": bool(r1["migration"]["payload_equal"]),
        "migrate_reinit_count": r1["migration"]["page_init_count"],
        "migrate_source_tab_count_after": r1["source_window_after"]["tab_count"],
        "migrate_target_visible": bool(r1["target_window_after"]["visible"]),
        "naive_rebuild_init_count": r1["naive"]["init_count"],
        "naive_edits_lost": not r1["naive"]["edit_content_preserved"],
        # 修复 2：失败回滚
        "rollback_injected": bool(r2["failure_injected"]),
        "rollback_status": r2["fixed"]["status"],
        "rollback_performed": bool(r2["fixed"]["rollback"].get("performed")),
        "rollback_source_tabs_restored":
            bool(r2["fixed"]["rollback"].get("source_tab_ids_restored")),
        "rollback_state_payload_equal": bool(r2["fixed"]["rollback"].get("state_payload_equal")),
        "rollback_source_tab_count_final": r2["fixed"]["source_after"]["tab_count"],
        "rollback_destroyed_pages_fixed": r2["fixed"]["rollback"].get("destroyed_pages", 0),
        "rollback_target_window_created":
            bool(r2["fixed"]["rollback"].get("target_window_created")),
        "naive_failure_source_tabs_after": r2["naive"]["source_tab_count_after"],
        "naive_both_windows_empty": bool(r2["naive"]["both_windows_empty_of_dragged_content"]),
        # 修复 3：单向数据流
        "unidir_store_revision": r3["fixed"]["store"]["revision"],
        "unidir_subscriber_count": r3["fixed"]["store"]["subscriber_count"],
        "unidir_view_a_render_count": r3["fixed"]["views"]["win-a"]["render_count"],
        "unidir_view_b_render_count": r3["fixed"]["views"]["win-b"]["render_count"],
        "unidir_views_in_sync": bool(r3["fixed"]["views_in_sync"]),
        "unidir_cross_updates": 2,
        "naive_other_view_stale": bool(r3["naive"]["b_stale"]),
        "naive_subscription_count": r3["naive"]["subscription_count"],
        # 修复 4：落点索引
        "insert_drop_x": r4["canonical_drop"]["drop_x"],
        "insert_landing_index": r4["canonical_drop"]["landing_index"],
        "insert_indicator_x": r4["canonical_drop"]["indicator_x"],
        "insert_dragged_index_after": r4["canonical_drop"]["dragged_index_after"],
        "insert_order_after": r4["canonical_drop"]["order_after"],
        "insert_probe_count": len(r4["probes"]),
        "naive_append_index": r4["naive"]["insert_index"],
        # 修复 5：鼠标屏幕
        "mouse_pointer_x": r5["pointer"]["x"],
        "mouse_pointer_y": r5["pointer"]["y"],
        "mouse_monitor_id": r5["monitor"]["id"],
        "mouse_window_left": r5["window_rect"]["left"],
        "mouse_window_top": r5["window_rect"]["top"],
        "mouse_window_right": r5["window_rect"]["right"],
        "mouse_window_bottom": r5["window_rect"]["bottom"],
        "mouse_clamped_top": bool(r5["placement"]["clamped_top"]),
        "mouse_monitor_probe_count": len(r5["probes"]),
        "naive_monitor_id": r5["naive"]["monitor_id"],
        # 修复 6：创建可见
        "visible_on_create": bool(r6["fixed"]["visible"]),
        "visible_show_calls": r6["fixed"]["show_calls"],
        "visible_first_paint_count": r6["fixed"]["paint_count"],
        "visible_event_count": len(r6["fixed"]["event_types"]),
        "naive_window_visible": bool(r6["naive"]["window"]["visible"]),
        "naive_user_sees_window": bool(r6["naive"]["user_sees_window"]),
        # 流水线
        "timeline_events": len(resolved["timeline"]),
        "replay_event_count": snap.get("event_count", 0),
        "replay_ignored_events": snap.get("ignored", 0),
        "replay_invariants_ok": bool(snap.get("invariants_ok", False)),
    }


def audit_teardown(seed: Any = 1, scene: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """逐项审计六条修复是否成立，并返回事件轨迹。"""
    resolved = _resolve_scene(seed, scene, kwargs)
    checks = []
    for name in FIX_IDS:
        result = resolved["fixes"][name]
        checks.append({
            "id": name,
            "title": AUDIT_TITLES[name],
            "passed": bool(result.get("ok")),
            "evidence": result.get("proof", {}),
            "mechanism": result.get("mechanism", ""),
        })
    failed = [c["id"] for c in checks if not c["passed"]]
    type_counts: dict[str, int] = {}
    for ev in resolved["timeline"]:
        t = ev.get("type", "?") if isinstance(ev, Mapping) else "?"
        type_counts[str(t)] = type_counts.get(str(t), 0) + 1
    return {
        "ok": not failed,
        "passed": not failed,
        "failed": failed,
        "kind": SLUG,
        "checks": checks,
        "check_count": len(checks),
        "event_trail": resolved["timeline"],
        "event_type_counts": type_counts,
        "replay_snapshot": resolved.get("replay_snapshot", {}),
    }


def fallback_teardown(seed: Any = 1, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """降级与健壮性：畸形输入/极端坐标/损坏状态/建窗失败重试下安全收敛，绝不抛异常。"""
    cases: dict[str, Any] = {}

    # 1. 所有公开入口面对奇葩输入都返回 dict 且不抛异常
    try:
        weird = ["garbage", None, object(), [1, 2, 3], -5, {"unknown": object()}]
        results = []
        for fn in FIX_FNS.values():
            for w in weird:
                r = fn(w)
                results.append(isinstance(r, dict) and r.get("ok") is True)
        cases["lenient_public_inputs"] = {"ok": all(results), "call_count": len(results)}
    except Exception as exc:  # noqa: BLE001
        cases["lenient_public_inputs"] = {"ok": False, "error": repr(exc)}

    # 2. 非法矩形归一化与钳制
    try:
        bad = rect_of({"width": -100, "height": -200})
        garbage = rect_of("not-a-rect")
        cases["rect_clamp"] = {
            "ok": bad["width"] == 0.0 and bad["height"] == 0.0 and garbage["width"] > 0,
            "bad": bad, "garbage_width": garbage["width"]}
    except Exception as exc:  # noqa: BLE001
        cases["rect_clamp"] = {"ok": False, "error": repr(exc)}

    # 3. 指针在所有屏幕外 -> 回退主屏且放置矩形合法
    try:
        out = resolve_mouse_screen(CANONICAL_MONITORS, 99999, 99999)
        placed = place_window_at_pointer(99999, 99999, out["monitor"])
        r = placed["rect"]
        cases["monitor_fallback"] = {
            "ok": out["fallback_used"] is True and out["monitor"]["id"] == "mon-main"
            and r["width"] > 0 and r["height"] > 0
            and r["left"] >= out["monitor"]["work_left"],
            "monitor": out["monitor"]["id"], "rect": r}
    except Exception as exc:  # noqa: BLE001
        cases["monitor_fallback"] = {"ok": False, "error": repr(exc)}

    # 4. 损坏的页面状态包安全修复，不影响后续编辑
    try:
        repaired = coerce_page_state({"text": 12345, "cursor": "x", "selection": "bad",
                                      "revision": None})
        store = DocStore({"text": repaired["text"], "revision": repaired["revision"]})
        store.dispatch({"type": "append", "text": "后续编辑"})
        cases["corrupt_state_repair"] = {
            "ok": isinstance(repaired["text"], str) and repaired["text"] == "12345"
            and store.get_state()["text"].endswith("后续编辑"),
            "repaired": repaired}
    except Exception as exc:  # noqa: BLE001
        cases["corrupt_state_repair"] = {"ok": False, "error": repr(exc)}

    # 5. 落点索引在空标签条与越界坐标下安全钳制
    try:
        empty_idx = insertion_index_at_x([], 100)
        rects = tab_strip_rects(["a", "b"])
        left_idx = insertion_index_at_x(rects, -9999)
        right_idx = insertion_index_at_x(rects, 9999)
        cases["drop_index_clamp"] = {
            "ok": empty_idx == 0 and left_idx == 0 and right_idx == 2
            and insert_at([], "x", 99) == ["x"],
            "empty": empty_idx, "left": left_idx, "right": right_idx}
    except Exception as exc:  # noqa: BLE001
        cases["drop_index_clamp"] = {"ok": False, "error": repr(exc)}

    # 6. 建窗失败不残留窗口；随后同 id 健康重试成功且立即可见
    try:
        mgr = TearoffManager(CANONICAL_MONITORS)
        bad = mgr.create_window(wid="win-retry", rect=WIN_MAIN_RECT, monitor_id="mon-main",
                                fail="temporary display error")
        after_fail = "win-retry" in mgr.windows
        good = mgr.create_window(wid="win-retry", rect=WIN_MAIN_RECT, monitor_id="mon-main")
        w = good["window"]
        cases["create_failure_then_retry"] = {
            "ok": bad["ok"] is False and after_fail is False and good["ok"] is True
            and w["visible"] is True and w["paint_count"] == 1,
            "failure_recorded": mgr.creation_failures == 1,
            "retry_visible": w["visible"]}
    except Exception as exc:  # noqa: BLE001
        cases["create_failure_then_retry"] = {"ok": False, "error": repr(exc)}

    all_ok = all(bool(case.get("ok")) for case in cases.values())
    return {
        "ok": all_ok,
        "fallback": True,
        "kind": SLUG,
        "mechanism": (
            "all primitives coerce/clamp malformed input; monitor lookup falls back to the "
            "primary screen; corrupt state bundles are repaired; drop indices clamp to the "
            "strip; failed window creation leaves no residue and a healthy retry succeeds"
        ),
        "cases": cases,
        "passed_cases": sum(1 for c in cases.values() if c.get("ok")),
        "total_cases": len(cases),
    }


def coerce_page_state(raw: Any) -> dict[str, Any]:
    """把任意（可能损坏的）页面状态归一化为合法状态（fallback 使用）。"""
    if not isinstance(raw, Mapping):
        raw = {}
    text = raw.get("text", "")
    if not isinstance(text, str):
        text = str(text)
    selection = raw.get("selection", [])
    if not isinstance(selection, Sequence) or isinstance(selection, (str, bytes, bytearray)):
        selection = []
    return {
        "state_id": str(raw.get("state_id", "state-repaired")),
        "text": text,
        "cursor": max(0, _int(raw.get("cursor"), 0)),
        "scroll_top": max(0.0, _num(raw.get("scroll_top"), 0.0)),
        "selection": list(selection),
        "dirty": bool(raw.get("dirty", False)),
        "revision": max(0, _int(raw.get("revision"), 0)),
        "repaired": True,
    }


def determinism_teardown(seed: Any = 1, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """同一种子独立构造两次完整场景，所有输出必须完全一致。"""
    seed_value = _seed_value(seed)
    run1 = build_teardown(seed_value)
    run2 = build_teardown(seed_value)
    m1 = metrics_teardown(seed_value)
    m2 = metrics_teardown(seed_value)
    a, b = _canonical_json(run1), _canonical_json(run2)
    ma, mb = _canonical_json(m1), _canonical_json(m2)
    equal = a == b and ma == mb
    return {
        "ok": equal,
        "deterministic": equal,
        "equal": equal,
        "kind": SLUG,
        "seed": seed_value,
        "build_signature_length": len(a),
        "metrics_signature_length": len(ma),
        "build_equal": a == b,
        "metrics_equal": ma == mb,
        "mechanism": "injected constants and pure logical geometry only; no wall clock, "
                      "no randomness, no object identity in output",
    }


def replay_teardown(seed: Any = 1, events: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """重放事件流：默认重放内置统一时间线并与构建快照核对；也接受自定义事件序列。"""
    custom_events = events if events is not None else kwargs.get("events")
    if custom_events is None and isinstance(seed, Sequence) \
            and not isinstance(seed, (str, bytes, bytearray)):
        custom_events = seed
        seed_value = 1
    else:
        seed_value = _seed_value(seed)

    if custom_events is None:
        built = build_teardown(seed_value)
        scene = built["scene"]
        replayed = _replay_timeline(scene["timeline"])
        matches = _canonical_json(replayed) == _canonical_json(scene["replay_snapshot"])
        return {
            "ok": matches and bool(replayed["invariants_ok"]),
            "replayed": True,
            "kind": SLUG,
            "source": "built_in_timeline",
            "replayed_events": replayed["event_count"],
            "ignored_events": replayed["ignored"],
            "matches_built_snapshot": matches,
            "snapshot": replayed,
            "mechanism": "event-sourced replay of the unified tab-tearoff timeline",
        }

    replayed = _replay_timeline(custom_events)
    return {
        "ok": True,
        "replayed": True,
        "kind": SLUG,
        "source": "caller_events",
        "replayed_events": replayed["event_count"],
        "ignored_events": replayed["ignored"],
        "snapshot": replayed,
        "mechanism": "tolerant replay of caller-supplied typed events",
    }
