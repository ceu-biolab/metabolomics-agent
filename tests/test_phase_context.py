"""Phase requests are smaller views of a complete, resumable local trace."""

import json

import pytest

from metabolomics_agent.agent import Agent
from metabolomics_agent.evidence_models import StageIssue
from metabolomics_agent.examples import generate_example
from metabolomics_agent.llm import DemoProvider
from metabolomics_agent.models import LLMConfig, StudyConfig
from metabolomics_agent.state import RunState


def requests(root):
    return [json.loads(path.read_text()) for path in sorted((root / "requests").glob("*.json"))]


@pytest.mark.parametrize("resume", [False, True])
def test_observed_usage_allows_staged_progress_and_survives_resume(tmp_path, resume):
    from metabolomics_agent.llm import Reply, request_payload_bytes
    from test_agent import SequenceProvider, tool_reply

    study = generate_example(tmp_path / "input")
    config = StudyConfig.model_validate_json(study.read_text())
    state = RunState(config, study.parent, tmp_path / "run")
    first = tool_reply("get_workflow_state")
    first.usage = {"prompt_tokens": 1000, "total_tokens": 1100}
    second = Reply({"role": "assistant", "content": "Please clarify the scientific objective."},
                   {"prompt_tokens": 1200, "total_tokens": 1300})
    llm = LLMConfig(model="metered-test", max_total_tokens=21000)
    if resume:
        assert Agent(state, SequenceProvider([first]), llm.model_copy(update={"max_turns": 1})).run(
            config.objective, progress=lambda _: None)["status"] == "turn_limit"
        state = RunState.restore(state.output_dir)
        result = Agent(state, SequenceProvider([second]), llm).run("", resume=True, progress=lambda _: None)
    else:
        result = Agent(state, SequenceProvider([first, second]), llm).run(
            config.objective, progress=lambda _: None)
    assert result["status"] == "needs_input"
    assert result["total_tokens"] == 2400
    saved = requests(state.output_dir)
    assert len(saved) == 2
    assert saved[1]["budget"]["method"] == "observed_phase_usage_plus_new_content"
    full_bytes = request_payload_bytes(saved[1]["messages"], saved[1]["tools"], llm.api)
    full_bytes += 64 * (len(saved[1]["messages"]) + len(saved[1]["tools"]))
    assert full_bytes + 128 > saved[1]["budget"]["remaining_tokens"]
    assert saved[1]["budget"]["estimated_input_tokens"] + 128 <= saved[1]["budget"]["remaining_tokens"]


def test_observed_usage_anchor_resets_at_phase_boundaries(tmp_path):
    class MeteredDemo(DemoProvider):
        def complete(self, *args, **kwargs):
            reply = super().complete(*args, **kwargs)
            reply.usage = {"prompt_tokens": 1000, "total_tokens": 1100}
            return reply

    study = generate_example(tmp_path / "input")
    config = StudyConfig.model_validate_json(study.read_text())
    state = RunState(config, study.parent, tmp_path / "run")
    result = Agent(state, MeteredDemo(), LLMConfig(model="metered-test", max_turns=48,
                   max_total_tokens=500000)).run(config.objective, progress=lambda _: None)
    assert result["status"] == "complete"
    previous = None
    for record in requests(state.output_dir):
        phase = record["budget"]["phase"]
        expected = "provider_payload_bytes" if phase != previous else "observed_phase_usage_plus_new_content"
        assert record["budget"]["method"] == expected
        previous = phase


def test_stage_requests_drop_prior_batches_without_orphaning_tools(tmp_path):
    study = generate_example(tmp_path / "input")
    config = StudyConfig.model_validate_json(study.read_text())
    state = RunState(config, study.parent, tmp_path / "run")
    result = Agent(state, DemoProvider(), LLMConfig(model="offline", max_total_tokens=500000)).run(
        config.objective, progress=lambda _: None)
    assert result["status"] == "complete"

    saved = requests(state.output_dir)
    assert len(saved) == result["model_requests"]
    assert len({record["context_window"]["epoch"] for record in saved}) == 5
    for record in saved:
        messages = record["messages"]
        context = json.loads(messages[-1]["content"])["stage_context"]
        assert context["stage"] == record["stage"]
        assert "incoming_handoff" not in context
        assert "study" not in context
        assert messages[1]["role"] == "user"
        calls = {call["id"] for message in messages if message["role"] == "assistant"
                 for call in message.get("tool_calls", [])}
        assert all(message["tool_call_id"] in calls for message in messages
                   if message["role"] == "tool")
    preparation = next(record for record in saved if record["stage"] == "02_preparation")
    assert not any(call["function"]["name"] == "set_workflow_plan"
                   for message in preparation["messages"] if message["role"] == "assistant"
                   for call in message.get("tool_calls", []))
    assert "set_workflow_plan" in (state.output_dir / "conversation.json").read_text()


def test_resume_keeps_clarification_across_stage_windows(tmp_path):
    study = generate_example(tmp_path / "input")
    config = StudyConfig.model_validate_json(study.read_text())
    state = RunState(config, study.parent, tmp_path / "run")
    provider = DemoProvider()
    base = LLMConfig(model="offline", max_total_tokens=500000)
    assert Agent(state, provider, base.model_copy(update={"max_turns": 2})).run(
        config.objective, progress=lambda _: None)["status"] == "turn_limit"
    clarification = "Keep the declared groups and do not normalize again."
    state = RunState.restore(state.output_dir)
    assert Agent(state, provider, base.model_copy(update={"max_turns": 7})).run(
        clarification, resume=True, progress=lambda _: None)["status"] == "turn_limit"
    assert state.workflow.stage == "03_univariate"
    state = RunState.restore(state.output_dir)
    assert Agent(state, provider, base.model_copy(update={"max_turns": 1})).run(
        "", resume=True, progress=lambda _: None)["status"] == "turn_limit"
    last = requests(state.output_dir)[-1]
    assert last["stage"] == "03_univariate"
    assert any(message.get("content") == clarification for message in last["messages"])
    assert last["context_window"]["start_index"] > state.run_info["user_requests"][1]["message_index"]
    assert len(state.run_info["user_requests"]) == 2
    assert sum(message["role"] == "user" and message.get("content") == clarification
               for message in last["messages"]) == 1


def test_pca_and_univariate_have_separate_windows(tmp_path):
    study = generate_example(tmp_path / "input")
    config = StudyConfig.model_validate_json(study.read_text())
    state = RunState(config, study.parent, tmp_path / "run")
    result = Agent(state, DemoProvider(pca=True), LLMConfig(
        model="offline", max_turns=48, max_tool_calls=64, max_total_tokens=500000,
    )).run(config.objective, progress=lambda _: None)
    assert result["status"] == "complete"
    statistical = [record for record in requests(state.output_dir)
                   if record["stage"] == "03_univariate"]
    pca = [record for record in statistical if json.loads(
        record["messages"][-1]["content"])["stage_context"]["analysis_block"] == "pca"]
    univariate = [record for record in statistical if json.loads(
        record["messages"][-1]["content"])["stage_context"]["analysis_block"] == "univariate"]
    assert pca and univariate
    assert pca[0]["context_window"]["epoch"] != univariate[0]["context_window"]["epoch"]
    assert not any(call["function"]["name"] == "run_pca"
                   for message in univariate[0]["messages"] if message["role"] == "assistant"
                   for call in message.get("tool_calls", []))


def test_resume_rejects_window_inside_tool_batch(tmp_path):
    study = generate_example(tmp_path / "input")
    config = StudyConfig.model_validate_json(study.read_text())
    state = RunState(config, study.parent, tmp_path / "run")
    provider = DemoProvider()
    settings = LLMConfig(model="offline", max_turns=1, max_total_tokens=500000)
    assert Agent(state, provider, settings).run(config.objective, progress=lambda _: None)[
        "status"] == "turn_limit"
    state.context_window["start_index"] = 3  # between the assistant call and its tool result
    state.snapshot()
    restored = RunState.restore(state.output_dir)
    with pytest.raises(ValueError, match="inside a tool-call batch"):
        Agent(restored, provider, settings).run("", resume=True, progress=lambda _: None)


def test_old_staged_run_resumes_with_full_history(tmp_path):
    study = generate_example(tmp_path / "input")
    config = StudyConfig.model_validate_json(study.read_text())
    state = RunState(config, study.parent, tmp_path / "run")
    provider = DemoProvider()
    settings = LLMConfig(model="offline", max_turns=2, max_total_tokens=500000)
    assert Agent(state, provider, settings).run(config.objective, progress=lambda _: None)[
        "status"] == "turn_limit"
    info = json.loads((state.output_dir / "run.json").read_text())
    info.pop("context_strategy")
    info.pop("user_requests")
    (state.output_dir / "run.json").write_text(json.dumps(info))
    saved = json.loads((state.output_dir / "state.json").read_text())
    saved.pop("context_window")
    (state.output_dir / "state.json").write_text(json.dumps(saved))
    restored = RunState.restore(state.output_dir)
    assert Agent(restored, provider, settings.model_copy(update={"max_turns": 1})).run(
        "", resume=True, progress=lambda _: None)["status"] == "turn_limit"
    final_request = requests(state.output_dir)[-1]
    assert "context_window" not in final_request
    assert any(call["function"]["name"] == "set_workflow_plan"
               for message in final_request["messages"] if message["role"] == "assistant"
               for call in message.get("tool_calls", []))


def test_compact_context_keeps_blocking_issue_after_many_warnings(tmp_path):
    study = generate_example(tmp_path / "input")
    config = StudyConfig.model_validate_json(study.read_text())
    state = RunState(config, study.parent, tmp_path / "run")
    state.workflow.activate()
    state.evidence.active.issues.extend(StageIssue(
        code=f"WARNING_{index}", severity="warning", source="computed_check",
        message=f"Warning {index}",
    ) for index in range(25))
    state.evidence.active.issues.append(StageIssue(
        code="LATE_BLOCKER", severity="error", source="computed_check",
        message="The current input cannot be used.", blocking=True,
    ))
    context = state.workflow.model_context()
    assert context["issue_count"] == 26
    assert len(context["issues"]) == 20
    assert context["issues"][0]["code"] == "LATE_BLOCKER"
    state.workflow.interrupt("End of compact-context verification.")
