# pairwise-tab-tearoff-window

## 领域

应用开发

## 主题

标签拖出拆分窗口

## 说明

状态按迁移而非重建、失败按回滚原窗口、插入按落点索引。

## 目录

- `desktop/__init__.py`
- `desktop/teardown.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_teardown.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
