"""Pillars 2 & 5: Type-directed Progress/Preservation/Erasure/Alpha and Dual-Model DAG Scheduler."""
from __future__ import annotations

from collections.abc import Mapping
from hypothesis import given, strategies as st
import pytest

from sophios.kernel import abt, dynamics, statics, types
from .gen import FAST, GeneratedWorkflow, MockExecutor, free_vars, st_typed_workflow


def _run_small_step_dag(
    wf: abt.Workflow, inputs: Mapping[str, abt.Val], executor: dynamics.TaskExecutor, data: st.DataObject
) -> tuple[dynamics.EvalResult, set[dynamics.RuntimeFailure]]:
    """Adversarial topological scheduler firing ready let-bindings in arbitrary valid order."""
    env: dict[str, abt.Val] = dict(inputs)
    binding_vars = {b.var for b in wf.bindings}
    deps_of = {b.var: free_vars(b.expr) & binding_vars for b in wf.bindings}
    by_var = {b.var: b for b in wf.bindings}
    pending = set(binding_vars)
    executed: set[str] = set()
    failed: dict[str, dynamics.Fail] = {}

    while pending:
        ready = sorted(v for v in pending if deps_of[v] <= executed)
        if not ready:
            break
        chosen: str = data.draw(st.sampled_from(ready))
        pending.remove(chosen)
        match dynamics.evaluate_expr(env, by_var[chosen].expr, executor, by_var[chosen].meta.step_id):
            case dynamics.Fail() as fail:
                failed[chosen] = fail
            case dynamics.Ok(val):
                env[chosen] = val
                executed.add(chosen)

    if failed:
        assert all(deps_of[ran].isdisjoint(failed) for ran in executed)
        return next(iter(failed.values())), {f.error for f in failed.values()}

    out_fields: list[tuple[str, abt.Val]] = []
    for name, expr in wf.outputs:
        match dynamics.evaluate_expr(env, expr, executor, f"{wf.name}.{name}"):
            case dynamics.Fail() as fail:
                return fail, {fail.error}
            case dynamics.Ok(val):
                out_fields.append((name, val))
    return dynamics.Ok(abt.RecordVal(tuple(out_fields))), set()


@pytest.mark.fast
@FAST
@given(gen=st_typed_workflow())
def test_progress_and_preservation(gen: GeneratedWorkflow) -> None:
    """Every well-typed workflow evaluates to Ok(val) inhabiting its statically inferred output RecordT."""
    checked = statics.check_workflow(gen.workflow)
    assert checked.ok, f"Synthesizer produced ill-typed workflow: {checked.errors}"
    res = dynamics.evaluate_workflow(gen.workflow, gen.inputs, gen.executor)
    assert isinstance(res, dynamics.Ok) and abt.val_has_type(res.value, types.RecordT(checked.output_types))


@pytest.mark.fast
@FAST
@given(gen=st_typed_workflow())
def test_erasure_and_alpha_invariance(gen: GeneratedWorkflow) -> None:
    """Metadata erasure and alpha-renaming preserve exact observable behavior."""
    erased_wf = abt.erase_meta(gen.workflow)
    res = dynamics.evaluate_workflow(gen.workflow, gen.inputs, gen.executor)
    erased = dynamics.evaluate_workflow(erased_wf, gen.inputs, gen.executor)
    twin = dynamics.evaluate_workflow(gen.alpha_twin, gen.inputs, gen.executor)
    assert abt.alpha_equiv(gen.workflow, gen.alpha_twin) and all(
        eb.meta == abt.StepMeta(b.meta.step_id) for eb, b in zip(erased_wf.bindings, gen.workflow.bindings)
    )
    assert isinstance(res, dynamics.Ok) and isinstance(erased, dynamics.Ok) and dynamics.observable_equiv(
        res.value, erased.value
    )
    assert isinstance(twin, dynamics.Ok) and dynamics.observable_equiv(res.value, twin.value)


@pytest.mark.fast
@FAST
@given(gen=st_typed_workflow(min_steps=2, max_steps=5), data=st.data())
def test_dual_model_property_p(gen: GeneratedWorkflow, data: st.DataObject) -> None:
    """Big-step dynamics.py agrees with an independent adversarial small-step DAG scheduler (Property P)."""
    fail_map: dict[str, int] = {}
    inject_fail: bool = data.draw(st.booleans())
    if gen.task_names and inject_fail:
        fail_map[data.draw(st.sampled_from(gen.task_names))] = data.draw(st.sampled_from((1, 137)))

    executor = MockExecutor(gen.executor.outputs_by_task, fail_map)
    big_res = dynamics.evaluate_workflow(gen.workflow, gen.inputs, executor)
    small_res, failed_errors = _run_small_step_dag(gen.workflow, gen.inputs, executor, data)

    match (big_res, small_res):
        case (dynamics.Ok(v1), dynamics.Ok(v2)):
            assert dynamics.observable_equiv(v1, v2)
        case (dynamics.Fail(err), dynamics.Fail()):
            assert err in failed_errors
        case _:
            pytest.fail(f"Schedule mismatch: big={big_res!r}, small={small_res!r}")
