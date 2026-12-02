import pytest
import desktop.teardown as mod

CASES = [
    ("tdo_state_migrate", (1,)),
    ("tdo_rollback_on_fail", (1,)),
    ("tdo_unidirectional", (1,)),
    ("tdo_insert_index", (1,)),
    ("tdo_mouse_screen", (1,)),
    ("tdo_window_visible", (1,)),
    ("load_teardown", (1,)),
    ("build_teardown", (1,)),
    ("render_teardown", (1,)),
    ("validate_teardown", (1,)),
    ("metrics_teardown", (1,)),
    ("audit_teardown", (1,)),
    ("fallback_teardown", (1,)),
    ("determinism_teardown", (1,)),
    ("replay_teardown", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
