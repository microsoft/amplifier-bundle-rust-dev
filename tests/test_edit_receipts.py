"""Successful edit receipts select the checked file without changing check policy."""

import asyncio
import gc
import importlib.util
import sys
import weakref
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from amplifier_bundle_rust_dev.models import CheckResult


@pytest.fixture
def hook_module(monkeypatch):
    # Keep tests independent of an installed Core while matching its result fields.
    monkeypatch.setitem(sys.modules, "amplifier_core", SimpleNamespace(HookResult=SimpleNamespace))
    path = Path(__file__).parents[1] / "modules/hooks-rust-check/amplifier_module_hooks_rust_check/__init__.py"
    spec = importlib.util.spec_from_file_location("rust_edit_hooks", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def checked(hook_module, tmp_path, monkeypatch):
    working_dir = tmp_path / "workspace"
    working_dir.mkdir()
    monkeypatch.chdir(tmp_path)
    checker = Mock(return_value=CheckResult(files_checked=1, checks_run=["fixture"]))
    monkeypatch.setattr(hook_module, "check_files", checker)
    return hook_module.RustCheckHooks(working_dir=working_dir), checker, working_dir


def result_value(shape, **fields):
    return fields if shape == "dict" else SimpleNamespace(**fields)


def invoke(hook, data):
    return asyncio.run(hook.handle_tool_post("tool:post", data))


@pytest.mark.parametrize("shape", ["dict", "object"])
@pytest.mark.parametrize("field", ["result", "tool_result"])
@pytest.mark.parametrize("tool", ["write_file", "edit_file"])
def test_success_uses_resolved_target_instead_of_mention_input(checked, shape, field, tool):
    hook, checker, root = checked
    target = root / "resolved.rs"
    target.write_text("source")
    invoke(
        hook,
        {
            "tool_name": tool,
            "tool_input": {"file_path": "@bundle:unresolved-mention"},
            field: result_value(shape, success=True, output={"file_path": str(target)}, error=None),
        },
    )
    assert checker.call_count == 1
    assert [Path(p) for p in checker.call_args.args[0]] == [target]
    assert checker.call_args.kwargs["config"] is hook.check_config


@pytest.mark.parametrize("shape", ["dict", "object"])
@pytest.mark.parametrize("field", ["result", "tool_result"])
@pytest.mark.parametrize("tool", ["write_file", "edit_file"])
def test_failed_edit_never_checks_old_or_output_file(checked, shape, field, tool):
    hook, checker, root = checked
    target = root / "existing.rs"
    target.write_text("unchanged old contents")
    response = invoke(
        hook,
        {
            "tool_name": tool,
            "tool_input": {"file_path": str(target)},
            field: result_value(shape, success=False, output={"file_path": str(target)}, error={"message": "failed"}),
        },
    )
    checker.assert_not_called()
    assert response.action == "continue" and not getattr(response, "context_injection", None)


@pytest.mark.parametrize(
    "payload",
    [
        None,
        {},
        {"output": {"file_path": "wrong.rs"}},
        {"success": True},
        {"success": True, "output": "written"},
        {"success": True, "output": {"file_path": None}},
        {"success": True, "output": {"file_path": ""}},
        {"success": True, "output": {"file_path": 3}},
    ],
)
@pytest.mark.parametrize("input_key", ["file_path", "path"])
def test_legacy_or_missing_resolved_path_uses_session_working_directory(checked, payload, input_key):
    hook, checker, root = checked
    target = root / "legacy.rs"
    target.write_text("source")
    data = {"tool_name": "Edit", "tool_input": {input_key: target.name}}
    if payload is not None:
        data["result"] = payload
    invoke(hook, data)
    assert checker.call_count == 1
    assert [Path(p) for p in checker.call_args.args[0]] == [target]


def test_resolved_path_controls_language_selection(checked):
    hook, checker, root = checked
    raw = root / "old.rs"
    raw.write_text("source")
    actual = root / "actual.txt"
    actual.write_text("source")
    invoke(
        hook,
        {
            "tool_name": "write_file",
            "tool_input": {"file_path": str(raw)},
            "result": {"success": True, "output": {"file_path": str(actual)}},
        },
    )
    checker.assert_not_called()


@pytest.mark.parametrize("tool,enabled", [("read_file", True), ("apply_patch", True), ("write_file", False)])
def test_non_edits_and_disabled_hooks_do_not_check(checked, tool, enabled):
    hook, checker, root = checked
    hook.enabled = enabled
    target = root / "source.rs"
    target.write_text("source")
    invoke(
        hook,
        {
            "tool_name": tool,
            "tool_input": {"file_path": str(target)},
            "result": {"success": True, "output": {"file_path": str(target)}},
        },
    )
    checker.assert_not_called()


class CallIdentity:
    """Weakly held token with the same lifetime as a dispatch call."""


@pytest.fixture
def patch_dispatch(checked):
    hook, _, _ = checked
    dispatch = Mock()
    hook.coordinator = Mock()
    hook.coordinator.get_capability.return_value = dispatch
    dispatch.current_call.return_value = None
    return dispatch


def select_patch(dispatch, call_id="patch", name="apply_patch"):
    call = SimpleNamespace(name=name, call_id=call_id, identity=CallIdentity())
    dispatch.current_call.return_value = call
    return call


def observe_write(hook, target):
    return asyncio.run(hook.observe_patch("apply-patch:applied", {"written_path": str(target)}))


def finish_patch(hook, call_id="patch", success=True):
    return invoke(hook, {"tool_name": "apply_patch", "tool_call_id": call_id, "result": {"success": success}})


def test_single_patch_checks_confirmed_destination_once(checked, patch_dispatch):
    hook, checker, root = checked
    select_patch(patch_dispatch)
    destination = root / "renamed.rs"
    destination.write_text("fn main() {}\n")
    observe_write(hook, destination)
    observe_write(hook, destination)
    finish_patch(hook)
    assert checker.call_args.args[0] == [str(destination)]
    assert checker.call_args.kwargs == {"config": hook.check_config, "workspace_root": root}
    assert not hook.patch_writes
    finish_patch(hook)
    assert checker.call_count == 1


def test_multi_file_patch_batches_only_committed_surviving_rust_files(checked, patch_dispatch):
    hook, checker, root = checked
    select_patch(patch_dispatch)
    paths = [root / name for name in ("first.rs", "second.rs", "deleted.rs", "ignored.txt")]
    for target in paths:
        target.write_text("source\n")
        observe_write(hook, target)
    paths[2].unlink()
    never_written = root / "intended.rs"
    never_written.write_text("untouched\n")
    finish_patch(hook)
    assert checker.call_count == 1
    assert checker.call_args.args[0] == [str(path) for path in paths[:2]]
    assert not hook.patch_writes


def test_partial_patch_failure_still_checks_committed_rust_destination(checked, patch_dispatch):
    hook, checker, root = checked
    select_patch(patch_dispatch)
    target = root / "committed.rs"
    target.write_text("fn main() {}\n")
    observe_write(hook, target)
    finish_patch(hook, success=False)
    assert checker.call_args.args[0] == [str(target)]
    assert not hook.patch_writes


def test_different_dispatch_call_cannot_consume_patch_writes(checked, patch_dispatch):
    hook, checker, root = checked
    first = select_patch(patch_dispatch, "first")
    target = root / "first.rs"
    target.write_text("source\n")
    observe_write(hook, target)
    select_patch(patch_dispatch, "second")
    finish_patch(hook, "first")
    finish_patch(hook, "second")
    checker.assert_not_called()
    assert first.identity in hook.patch_writes
    patch_dispatch.current_call.return_value = first
    finish_patch(hook, "first")
    assert checker.call_args.args[0] == [str(target)]


def test_cancelled_patch_identity_releases_unconsumed_observations(checked, patch_dispatch):
    hook, checker, root = checked
    cancelled = select_patch(patch_dispatch, "cancelled")
    identity_ref = weakref.ref(cancelled.identity)
    target = root / "cancelled.rs"
    target.write_text("source\n")
    observe_write(hook, target)
    assert hook.patch_writes
    patch_dispatch.current_call.return_value = None
    del cancelled
    gc.collect()
    assert identity_ref() is None and not hook.patch_writes
    finish_patch(hook, "cancelled")
    checker.assert_not_called()


@pytest.mark.parametrize("written_path", [None, 7, "", "relative.rs", "/tmp/not-rust.txt"])
def test_patch_observer_ignores_non_confirmed_or_non_rust_paths(checked, patch_dispatch, written_path):
    hook, checker, _ = checked
    select_patch(patch_dispatch)
    asyncio.run(hook.observe_patch("apply-patch:applied", {"written_path": written_path}))
    assert not hook.patch_writes
    # Unrelated destinations should not even query dispatch or touch the filesystem.
    patch_dispatch.current_call.assert_not_called()
    finish_patch(hook)
    checker.assert_not_called()


@pytest.mark.parametrize("enabled,call_name", [(False, "apply_patch"), (True, "write_file")])
def test_observer_requires_enabled_hook_and_live_patch_call(checked, patch_dispatch, enabled, call_name):
    hook, checker, root = checked
    hook.enabled = enabled
    select_patch(patch_dispatch, name=call_name)
    observe_write(hook, root / "main.rs")
    assert not hook.patch_writes
    checker.assert_not_called()


@pytest.mark.parametrize("capability", [None, object()])
def test_patch_without_dispatch_observer_is_quiet(checked, capability):
    hook, checker, root = checked
    hook.coordinator = Mock()
    hook.coordinator.get_capability.return_value = capability
    observe_write(hook, root / "main.rs")
    assert not hook.patch_writes
    assert finish_patch(hook).action == "continue"
    checker.assert_not_called()


def test_clean_patch_with_show_clean_false_is_silent(checked, patch_dispatch):
    hook, checker, root = checked
    hook.show_clean = False
    select_patch(patch_dispatch)
    target = root / "clean.rs"
    target.write_text("fn main() {}\n")
    observe_write(hook, target)
    result = finish_patch(hook)
    checker.assert_called_once()
    assert result.action == "continue"
    assert not getattr(result, "user_message", None)
    assert not getattr(result, "context_injection", None)


def test_multifile_structure_patch_is_advisory_deduplicated_and_non_executing(hook_module, tmp_path, monkeypatch):
    hook = hook_module.RustCheckHooks({"checks": ["structure"], "show_clean": False}, working_dir=tmp_path)
    dispatch = Mock()
    hook.coordinator = Mock()
    hook.coordinator.get_capability.return_value = dispatch
    monkeypatch.setattr(
        "amplifier_bundle_rust_dev.checker.subprocess.run",
        Mock(side_effect=AssertionError("edit feedback must not run Cargo")),
    )
    paths = [tmp_path / name for name in ("first.rs", "second.rs")]
    for target in paths:
        target.write_text("// source\n" * 501)

    def patch():
        select_patch(dispatch)
        for target in reversed(paths):
            observe_write(hook, target)
        return finish_patch(hook)

    first = patch()
    assert first.action == "inject_context"
    assert first.user_message_level == "warning"
    assert "2 patched Rust files: 2 complexity/size findings" in first.user_message
    assert "Complexity/size warnings are review prompts; preserve cohesive design" in first.context_injection
    for target in paths:
        assert str(target) in first.context_injection
    assert first.append_to_last_tool_result and first.ephemeral
    repeated = patch()
    assert repeated.action == "continue" and not getattr(repeated, "user_message", None)
    paths[0].write_text("// source\n" * 502)
    assert "502 physical lines" in patch().context_injection


def test_single_patch_fingerprint_tracks_changed_findings_not_just_counts(checked, patch_dispatch, hook_module):
    from amplifier_bundle_rust_dev.models import Issue
    from amplifier_bundle_rust_dev.models import Severity

    hook, checker, root = checked
    target = root / "main.rs"
    target.touch()

    def patch(message):
        select_patch(patch_dispatch)
        checker.return_value = CheckResult(
            issues=[Issue(str(target), 1, 1, "FILE-LENGTH", message, Severity.WARNING, "structure")]
        )
        observe_write(hook, target)
        return finish_patch(hook)

    assert patch("501 lines").action == "inject_context"
    assert patch("501 lines").action == "continue"
    assert "502 lines" in patch("502 lines").context_injection


def test_mount_registers_committed_patch_observer(hook_module, tmp_path):
    coordinator = Mock()
    coordinator.get_capability.return_value = str(tmp_path)
    metadata = asyncio.run(hook_module.mount(coordinator, {"checks": ["structure"], "show_clean": False}))
    registrations = {call.args[0]: call for call in coordinator.hooks.register.call_args_list}
    assert set(registrations) == {"apply-patch:applied", "tool:post"}
    observer = registrations["apply-patch:applied"].args[1]
    handler = registrations["tool:post"].args[1]
    assert observer.__self__ is handler.__self__
    assert observer.__self__.coordinator is coordinator
    assert registrations["apply-patch:applied"].kwargs == {"priority": 15, "name": "rust-check"}
    assert metadata["version"] == "0.4.2"
    assert metadata["config"]["checks"] == ["structure"] and metadata["config"]["show_clean"] is False
