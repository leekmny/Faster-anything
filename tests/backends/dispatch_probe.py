"""Executed only in ExecutionService's disposable native-extension worker."""

import inspect
import runpy


def floor_paths(wrapper_path):
    bind = runpy.run_path(wrapper_path)["bind"]
    original = runpy.run_path("floor.py")["floor"]
    checked_counts = {}
    call = bind(original, evidence=checked_counts)
    checked = call(xs=[-3, 2])
    errors = []
    for value in ([True], [101], (4,), [2] * 4097):
        try:
            call(value)
        except Exception as exc:
            errors.append(type(exc).__name__)
    control_counts = {}
    control = bind(original, evidence=control_counts, all_fallback=True)([-3, 2])

    def unexpected_hash(*_args):
        raise AssertionError("timed dispatch performed a precheck hash")

    bind.__globals__["_sha256"] = unexpected_hash
    timed_call = bind(original)
    for mode in (call, timed_call):
        assert mode.__qualname__ == original.__qualname__
        assert inspect.signature(mode) == inspect.signature(original)
    timed = timed_call([-3, 2])
    return {
        "checked": checked, "timed": timed, "control": control, "errors": errors,
        "checked_counts": checked_counts, "control_counts": control_counts,
    }


def scalar_and_list_paths(wrapper_path):
    bind = runpy.run_path(wrapper_path)["bind"]
    counts = {}
    call = bind(runpy.run_path("pack.py")["pack"], evidence=counts)
    outputs = [
        call([0.5]).hex(),
        call([], enabled=False, factor=-2.0).hex(),
        call([float("nan")]).hex(),
        call([1]).hex(),
        call([0.5], enabled=1).hex(),
        call([0.5], factor=float("inf")).hex(),
    ]
    return {"outputs": outputs, "counts": counts}


def crash_after_dispatch(wrapper_path, should_crash):
    import os
    bind = runpy.run_path(wrapper_path)["bind"]
    counts = {}
    result = bind(runpy.run_path("floor.py")["floor"], evidence=counts)([-3, 2])
    if should_crash:
        os._exit(37)
    return result


def exercise_go_error(path):
    original = runpy.run_path("floor.py")["floor"]
    calls = {}
    call = runpy.run_path(path)["bind"](original, evidence=calls)
    errors = []
    for args in ([], [], [12], []):
        try:
            errors.append(call(args))
        except RuntimeError as exc:
            errors.append(str(exc))
    return errors, calls
