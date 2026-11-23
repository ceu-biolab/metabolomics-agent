import json
import time
from importlib.resources import files

from .evidence_models import StageIssue
from .llm import Provider, request_payload_bytes
from .models import LLMConfig
from .state import RunState, dumps
from .tools import ToolRegistry


class Agent:
    def __init__(self, state: RunState, provider: Provider, config: LLMConfig):
        self.state, self.provider, self.config = state, provider, config
        self.registry = ToolRegistry(state)
        self.messages: list[dict] = []

    def _reject_call(self, name, message):
        self.state.event("tool_error", tool=name, error=message)
        report = self.state.evidence.active
        if self.state.workflow and report is not None:
            report.issues.append(StageIssue(code="AGENT_TOOL_CALL_REJECTED", severity="warning",
                source="tool_error", message=f"{name}: {message}", scope={"stage": self.state.workflow.stage}))
            self.state.evidence._save_report()
        return {"ok": False, "error": message}

    def run(self, request: str, *, progress=print, resume=False):
        state, config = self.state, self.config
        phase_window = bool(state.workflow and state.run_info.get("context_strategy") == "phase_window_v1")
        system = (state.workflow.prompt() if state.workflow else
                  files("metabolomics_agent").joinpath("prompts/system.md").read_text())
        if resume:
            self.messages = json.loads((state.output_dir / "conversation.json").read_text())
            pending = set()
            for message in self.messages:
                if message["role"] == "assistant":
                    pending.update(c["id"] for c in message.get("tool_calls", []))
                elif message["role"] == "tool":
                    pending.discard(message["tool_call_id"])
            if pending:
                raise ValueError("Cannot resume an incomplete tool-call batch; inspect the saved trace.")
            previous = state.run_info.get("llm", {})
            if any(previous.get(k) != getattr(config, k) for k in ("model", "base_url")):
                raise ValueError("Resume must use the original model and endpoint.")
            if previous.get("api", "chat_completions") != config.api:
                raise ValueError("Resume must use the original API format; start a new run to switch APIs.")
            if phase_window:
                window = state.context_window
                user_requests = state.run_info.get("user_requests")
                if (not isinstance(window.get("start_index"), int)
                        or not 2 <= window["start_index"] <= len(self.messages)
                        or not isinstance(window.get("phase"), str)
                        or not isinstance(window.get("epoch"), int)
                        or not self.messages[1:2] or self.messages[1]["role"] != "user"
                        or not isinstance(user_requests, list) or not user_requests
                        or user_requests[0].get("kind") != "initial"
                        or user_requests[0].get("message_index") != 1):
                    raise ValueError("Invalid saved phase context window.")
                boundary_pending = set()
                for message in self.messages[:window["start_index"]]:
                    if message["role"] == "assistant":
                        boundary_pending.update(call["id"] for call in message.get("tool_calls", []))
                    elif message["role"] == "tool":
                        boundary_pending.discard(message["tool_call_id"])
                if boundary_pending:
                    raise ValueError("Saved phase context starts inside a tool-call batch.")
                for entry in user_requests:
                    index = entry["message_index"]
                    if (not isinstance(index, int) or not 1 <= index < len(self.messages)
                            or self.messages[index]["role"] != "user"):
                        raise ValueError("Saved user clarification is absent from the conversation.")
                    if index > 1 and entry.get("text") != self.messages[index]["content"]:
                        raise ValueError("Saved user clarification differs from the conversation.")
            if request:
                if phase_window:
                    state.run_info.setdefault("user_requests", []).append({
                        "kind": "clarification", "text": request,
                        "message_index": len(self.messages),
                    })
                self.messages.append({"role": "user", "content": request})
            state.run_info.setdefault("sessions", []).append({
                "previous_status": state.status, "previous_usage": state.run_info.get("usage", {}),
                "previous_llm": previous,
            })
            state.event("run_resumed", request=request)
        else:
            self.messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": dumps({
                "request": request, "study": state.config.model_dump(exclude={"data_path", "metadata_path"}),
                "seed": state.seed,
            })},
            ]
        state.run_info["llm"] = config.model_dump()
        state.run_info["system_prompt"] = system
        if not resume:
            state.run_info["request"] = request
            if phase_window:
                state.run_info["user_requests"] = [
                    {"kind": "initial", "text": request, "message_index": 1},
                ]
            state.write_json("model_input.json", {
                "messages": self.messages, "tools": self.registry.schemas(),
            })
        state.write_json("run.json", state.run_info)
        state.status = "running"
        state.snapshot()
        prior_usage = state.run_info.get("usage", {}) if resume else {}
        total_tokens = prior_usage.get("total_tokens", 0)
        tool_count = 0
        previous_tool_count = prior_usage.get("tool_calls", 0)
        previous_model_turns = prior_usage.get("model_turns", 0)
        # Anchor later input estimates to actual provider usage instead of repeatedly
        # treating the entire growing context as one token per UTF-8 byte.
        anchor_tokens = anchor_count = None
        anchor_phase = None
        anchor_sizes = None
        if resume:
            events = [json.loads(line) for line in (state.output_dir / "events.jsonl").read_text().splitlines()]
            if not previous_model_turns:
                previous_model_turns = sum(e["kind"] == "model_response" for e in events)
            for event in reversed(events):
                tokens = event.get("usage", {}).get("prompt_tokens")
                if event["kind"] == "model_response" and isinstance(tokens, int) and tokens > 0:
                    for index in range(len(self.messages) - 1, -1, -1):
                        if self.messages[index] == event["message"]:
                            anchor_tokens, anchor_count = tokens, index
                            break
                    break
            if state.workflow:
                records = sorted((state.output_dir / "requests").glob("request_*.json"))
                responses = [e for e in events if e["kind"] == "model_response"]
                if anchor_tokens is not None and len(records) == len(responses) and records:
                    record = json.loads(records[-1].read_text())
                    context = json.loads(record["messages"][-1]["content"])["stage_context"]
                    anchor_phase = f"{context['revision']}:{record['stage']}:{context['analysis_block']}"
                    anchor_sizes = self._context_sizes(record["messages"], record["tools"])
                else:
                    anchor_tokens = anchor_count = None
        started = time.monotonic()
        turns_used = 0
        try:
            for turn in range(1, config.max_turns + 1):
                remaining_seconds = config.max_run_seconds - (time.monotonic() - started)
                if remaining_seconds <= 0:
                    state.status = "time_limit"
                    break
                if state.workflow:
                    state.workflow.activate()
                    if phase_window:
                        phase = state.workflow.context_phase()
                        window = state.context_window
                        if window["phase"] != phase:
                            window = {"phase": phase, "start_index": len(self.messages),
                                      "epoch": window["epoch"] + 1}
                            state.context_window = window
                            state.event("context_window_started", **window)
                            state.snapshot()
                        start = window["start_index"]
                        earlier_clarifications = [
                            self.messages[item["message_index"]]
                            for item in state.run_info["user_requests"][1:]
                            if item["message_index"] < start
                        ]
                        context = state.workflow.model_context()
                        context["tool_responses_seen"] = sum(
                            message["role"] == "tool" for message in self.messages
                        )
                        request_messages = [
                            {"role": "system", "content": state.workflow.prompt()},
                            self.messages[1], *earlier_clarifications,
                            *self.messages[start:],
                            {"role": "user", "content": dumps({"stage_context": context})},
                        ]
                    else:
                        request_messages = [
                            {"role": "system", "content": state.workflow.prompt()},
                            *self.messages[1:],
                            {"role": "user", "content": dumps({"stage_context": state.workflow.context()})},
                        ]
                else:
                    request_messages = self.messages
                request_tools = self.registry.schemas()
                # UTF-8 bytes plus protocol overhead is a deliberately conservative
                # input-token estimate. Provider-reported usage replaces it after a call.
                payload_bytes = request_payload_bytes(request_messages, request_tools, config.api)
                input_bound = payload_bytes + 64 * (len(request_messages) + len(request_tools))
                phase = state.workflow.context_phase() if state.workflow else None
                sizes = self._context_sizes(request_messages, request_tools) if state.workflow else None
                estimation = "provider_payload_bytes"
                if anchor_tokens is not None and anchor_phase == phase:
                    added = self.messages[anchor_count:]
                    input_bound = (anchor_tokens + request_payload_bytes(added, [], config.api)
                                   + 64 * (len(added) + 2))
                    if sizes is not None:
                        input_bound += sum(max(0, value - anchor_sizes[key])
                                           for key, value in sizes.items())
                    estimation = "observed_phase_usage_plus_new_content"
                remaining = config.max_total_tokens - total_tokens
                budget = {"phase": phase, "method": estimation, "spent_tokens": total_tokens,
                          "estimated_input_tokens": input_bound, "remaining_tokens": remaining,
                          "total_token_limit": config.max_total_tokens}
                if input_bound + 128 > remaining:
                    state.status = "token_limit"
                    state.event("budget_stop", **budget, minimum_output_tokens=128)
                    break
                completion_limit = min(config.max_completion_tokens, remaining - input_bound)
                if state.workflow:
                    number = max((int(path.stem.split("_")[1]) for path in
                                  (state.output_dir / "requests").glob("request_*.json")), default=0) + 1
                    state.write_json(f"requests/request_{number:04d}.json", {
                        "stage": state.workflow.stage, "messages": request_messages, "tools": request_tools,
                        "budget": budget,
                        **({"context_window": state.context_window.copy()} if phase_window else {}),
                    })
                reply = self.provider.complete(request_messages, request_tools,
                                               max_tokens=completion_limit,
                                               timeout=min(config.timeout_seconds, remaining_seconds))
                turns_used += 1
                prompt_tokens = reply.usage.get("prompt_tokens")
                if isinstance(prompt_tokens, int) and prompt_tokens > 0:
                    anchor_tokens, anchor_count = prompt_tokens, len(self.messages)
                    anchor_phase, anchor_sizes = phase, sizes
                usage = reply.usage.get("total_tokens")
                if usage is None:
                    usage = input_bound + completion_limit
                total_tokens += int(usage)
                state.event("model_response", turn=previous_model_turns + turn, message=reply.message,
                            usage=reply.usage, budget_tokens_charged=int(usage),
                            input_budget=budget,
                            finish_reason=reply.finish_reason)
                self.messages.append(reply.message)
                state.write_json("conversation.json", self.messages)
                if reply.finish_reason in {"length", "content_filter"}:
                    state.status = "model_output_incomplete"
                    break
                calls = reply.message.get("tool_calls") or []
                if not calls:
                    state.status = "needs_input" if reply.message.get("content") else "incomplete"
                    break
                if (len(calls) + tool_count > config.max_tool_calls
                        or total_tokens > config.max_total_tokens
                        or time.monotonic() - started >= config.max_run_seconds):
                    state.status = ("tool_limit" if len(calls) + tool_count > config.max_tool_calls
                                    else "token_limit" if total_tokens > config.max_total_tokens else "time_limit")
                    break
                ids = [c.get("id") for c in calls]
                if not all(isinstance(i, str) and i for i in ids) or len(ids) != len(set(ids)):
                    raise ValueError("Provider returned invalid/duplicate tool call IDs.")
                for index, call in enumerate(calls):
                    tool_count += 1
                    function = call.get("function", {})
                    name, arguments = function.get("name", ""), function.get("arguments", "")
                    progress(f"[{turn:02d}] {name}")
                    offered = {tool["function"]["name"] for tool in request_tools}
                    if state.workflow and name not in offered:
                        result = self._reject_call(name, "Tool was not offered in this request's stage.")
                    elif time.monotonic() - started >= config.max_run_seconds:
                        result = {"ok": False, "error": "Run time limit reached before tool execution."}
                        state.status = "time_limit"
                    elif name == "finish_analysis" and index != len(calls) - 1:
                        result = self._reject_call(name, "finish_analysis must be the last call in a batch.")
                    else:
                        result = self.registry.execute(name, arguments)
                    self.messages.append({"role": "tool", "tool_call_id": call["id"], "content": dumps(result)})
                    state.write_json("conversation.json", self.messages)
                if state.finished or state.status in {"time_limit", "needs_input"}:
                    break
            else:
                state.status = "turn_limit"
        except BaseException as error:
            state.status = "failed" if isinstance(error, Exception) else "interrupted"
            state.event("run_error", error_type=type(error).__name__)
            raise
        finally:
            if state.workflow and not state.finished:
                state.workflow.interrupt(
                    f"Agent invocation ended with status {state.status}.",
                    status="failed" if state.status == "failed" else "interrupted",
                )
            state.run_info["usage"] = {"total_tokens": total_tokens, "tool_calls": tool_count,
                                       "model_turns": previous_model_turns + turns_used,
                                       "elapsed_seconds": prior_usage.get("elapsed_seconds", 0) + time.monotonic() - started}
            state.run_info["usage"]["tool_calls"] += previous_tool_count
            state.write_json("run.json", state.run_info)
            state.write_json("conversation.json", self.messages)
            state.snapshot()
            if not state.finished and state.workflow and state.run_info.get("visualization_version"):
                from .report import write_partial_report
                write_partial_report(state)
            elif not state.finished:
                content = self.messages[-1].get("content") if self.messages else None
                (state.output_dir / "incomplete.md").write_text(
                    f"# Analysis did not finish\n\nStatus: {state.status}.\n\n"
                    f"{content if self.messages[-1]['role'] == 'assistant' and content else ''}\n\n"
                    "Inspect state.json and events.jsonl before starting a new run. "
                    "Partial numerical outputs are preserved.\n"
                )
        return {"status": state.status, "output_dir": str(state.output_dir),
                "total_tokens": total_tokens,
                "tool_calls": state.run_info["usage"]["tool_calls"],
                "session_tool_calls": tool_count,
                "model_requests": state.run_info["usage"]["model_turns"]}

    def _context_sizes(self, messages, tools):
        return {
            "system": request_payload_bytes(messages[:1], [], self.config.api),
            "context": request_payload_bytes(messages[-1:], [], self.config.api),
            "tools": request_payload_bytes([], tools, self.config.api),
        }
