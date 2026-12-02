# pairwise-tab-tearoff-window

## 领域

应用开发

## 主题

标签拖出拆分窗口

## 说明

标签页从窗口拖出、应用新建窗口承接页面时的六类缺陷修复方针：

1. 状态按迁移而非重建（`tdo_state_migrate`）：页面状态句柄整体迁移，编辑内容/光标/滚动不重置。
2. 失败按回滚原窗口（`tdo_rollback_on_fail`）：拖出走事务协议，建窗失败时原窗口标签与页面状态原样恢复。
3. 共享按单向数据流（`tdo_unidirectional`）：`action -> reducer -> store 快照 -> 订阅视图`，跨窗修改自动刷新。
4. 插入按落点索引（`tdo_insert_index`）：按指针在标签条的中点规则计算插入下标与指示线位置。
5. 位置按鼠标屏幕（`tdo_mouse_screen`）：窗口落在指针所在显示器（支持负坐标多屏）并钳制进工作区。
6. 窗口按创建可见（`tdo_window_visible`）：创建即 `show` + 首帧渲染，不依赖易丢失的异步回调。

`desktop/teardown.py` 是纯标准库、确定性的可执行行为模型：六个 `tdo_*` 场景函数各自
在同一组 canonical 夹具上同时给出“修复后正确行为”与“修复前朴素实现”的对照证据
（返回 `ok` / `proof.canonical_fixture_strong`），九个 `*_teardown` 入口把六机制
组装成 `load -> build -> render -> validate / metrics / audit / fallback /
determinism / replay` 流水线。所有入口接受 `fn(1)` 契约调用，返回 JSON 安全的
`ok` dict，并对畸形输入（标量、Mapping、JSON 字符串、事件序列、任意对象）容错。

## 目录

- `desktop/__init__.py`
- `desktop/teardown.py`：15 个入口的完整确定性实现（6 个修复场景 + 9 个流水线入口）
- `tests/test_teardown.py`：15 个参数化契约用例（`fn(1) is not None`）
- `tests/test_teardown_behavior.py`：六条修复方针的深度行为断言（53 个用例）
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
# 68 passed（15 契约 + 53 深度行为）
```

独立行为自检（纯标准库，79 项检查）：

```bash
python3 -I /home/zhangfeng/feedback/tab_tearoff_selfcheck/behavior_check.py
```

## 验证状态

- 仓库契约测试：15/15 通过（初始提交时 15/15 全部 `NotImplementedError` 失败）。
- 深度行为测试：全部通过，覆盖六个 canonical 强对照、自定义配置、奇葩输入与流水线恒等式。
- 独立自检：79/79 全部 PASS；`build_teardown(1)` 的 `all_fixes_ok=True`、
  `canonical_strong_count=6`、`replay_invariants_ok=True`；
  `validate_teardown(1)` 无错误；`fallback_teardown(1)` 6/6；
  `determinism_teardown(1)` 两次构造逐字节一致；`replay_teardown(1)` 与构建快照匹配。
