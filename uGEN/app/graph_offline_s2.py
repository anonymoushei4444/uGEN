######################  Offline Phase ##############################
'''
Offline Stage 2: Create RAG document
[+] Evaluator --> SYNTHESIZER AGENT
'''

# Built-in imports
import logging
import os, glob
import time
import openai
from typing import Any
from uuid import uuid4

# Langchain imports
from langchain_core.messages import ToolMessage, HumanMessage # type: ignore
from langchain_core.messages.ai import AIMessage # type: ignore
from langchain_core.language_models.chat_models import BaseChatModel # type: ignore
from langchain_openai import ChatOpenAI # type: ignore
from langgraph.graph import StateGraph, END # type: ignore


# Local imports
from app_config import config, get_logger
from agents.AgentState import AgentState
from agents.programmer.ProgrammerAgent import ProgrammerAgent
from agents.programmer.ProgrammerReflectionAgent import ProgrammerReflectionAgent
from agents.programmer.ProgrammerEvaluatorAgent import ProgrammerEvaluatorAgent

# Tools imports
from tools.compiler import compile_C, compile_CPP,compile_rust #collect_cache_info
from tools.measureHPC import measure_HPC
from tools.executor import execute_binaries
from tools.code_reader_tools import source_code_reader, template_code_reader, read_problem_statement
from tools.content_storage import store_content
from tools.evaluator_tool import evaluation_metrics_reader
from tools.extract_system_info import collect_system_info

# Factory + model registry
from llm_factory import build_chat_llm
from model_configs import models

# The main graph that orchestrates all agents and tools
class MainGraph():
    log: logging.Logger
    llm: BaseChatModel
    graph: Any
    programmer_agent: ProgrammerAgent
    programmer_reflection_agent: ProgrammerReflectionAgent
    programmer_evaluator_agent: ProgrammerEvaluatorAgent
    programmer_node: tuple[str, callable]
    programmer_tools_node: tuple[str, callable]
    programmer_reflection_node: tuple[str, callable]
    programmer_reflection_tools_node: tuple[str, callable]
    programmer_evaluator_node: tuple[str, callable]
    programmer_evaluator_tools_node: tuple[str, callable]


    def __init__(self, model_key: str, prompt_phase: str = "Online"):
        """ 
            model_key: key in model_configs.MODELS, e.g., "gpt-4o" or "claude-sonnet-4".
        """
        self.log = get_logger(__name__)
        self.llm: BaseChatModel = self._get_llm(model_key)
        self.prompt_phase = prompt_phase
        self.programmer_agent = self._get_programmer_agent()
        self.programmer_reflection_agent = self._get_programmer_reflection_agent()
        self.programmer_evaluator_agent = self._get_programmer_evaluator_agent()
  
        self.programmer_node = (
            self.programmer_agent.name,
            self._programmer_node_action
        )
        self.programmer_tools_node = (
            f"{self.programmer_agent.name}Tools",
            self._programmer_tools_node_action
        )
        self.programmer_reflection_node = (
            self.programmer_reflection_agent.name,
            self._programmer_reflection_node_action
        )

        self.programmer_reflection_tools_node = (
            f"{self.programmer_reflection_agent.name}Tools",
            self._programmer_reflection_tools_node_action
        )

        self.programmer_evaluator_node = (
            self.programmer_evaluator_agent.name,
            self._programmer_evaluator_node_action
        )

        self.programmer_evaluator_tools_node = (
            f"{self.programmer_evaluator_agent.name}Tools",
            self._programmer_evaluator_tools_node_action
        )

        self.final_summary_node = (
            "FinalSummaryNode",
            self._final_summary_node_action
        )

        self._timeout_exceeded = False
        self._refusal_detected = False
        self._execution_start_time = time.time()
        self.graph = self._create_graph()
        pass


    # --- LLM construction via your factory ---
    def _get_llm(self, model_key: str) -> BaseChatModel:
        if model_key not in models:
            raise ValueError(f"Unknown model key '{model_key}'. Available: {', '.join(models.keys())}")
        llm = build_chat_llm(model_key, models)
        self.log.info(f"LLM constructed via factory for key='{model_key}'")
        return llm


    def _get_programmer_agent(self) -> ProgrammerAgent:
        prog_name    = 'ProgrammerAgent0'
        prog_version = 'v1'
        prog_tools   = [read_problem_statement, collect_system_info, template_code_reader, compile_C, compile_CPP, compile_rust]
        return ProgrammerAgent(
            llm     = self.llm,
            name    = prog_name,
            tools   = prog_tools,
            version = prog_version,
            prompt_phase=self.prompt_phase
            )
    

    
    def _get_programmer_reflection_agent(self) -> ProgrammerReflectionAgent:
        prog_ref_name    = 'ProgrammerReflectionAgent0'
        prog_ref_version = 'v1'
        prog_ref_tools   = [compile_C, compile_CPP, execute_binaries, measure_HPC]
        return ProgrammerReflectionAgent(
            llm     = self.llm,
            name    = prog_ref_name,
            tools   = prog_ref_tools,
            version = prog_ref_version,
            prompt_phase=self.prompt_phase
            )
    
    def _get_programmer_evaluator_agent(self) -> ProgrammerEvaluatorAgent:
        prog_eva_name    = 'ProgrammerEvaluatorAgent0'
        prog_eva_version = 'v1'
        # Evaluator verifies failure (execute_binaries), then identifies the omitted
        # metric by diffing the STARTING TEMPLATE (template_code_reader) against the
        # GROUND TRUTH (source_code_reader) — not the diverged generated code — and
        # grounds the RAG doc in the metric's definition (evaluation_metrics_reader).
        prog_eva_tools   = [execute_binaries, template_code_reader, source_code_reader,
                            evaluation_metrics_reader, store_content]
        return ProgrammerEvaluatorAgent(
            llm     = self.llm,
            name    = prog_eva_name,
            tools   = prog_eva_tools,
            version = prog_eva_version,
            prompt_phase=self.prompt_phase
            )

    # ------------------------------------------------------------------
    # Robustness helpers (ported from graph_online_s4.py / graph_offline_s1.py)
    # ------------------------------------------------------------------
    def _is_timed_out(self) -> bool:
        elapsed = time.time() - getattr(self, '_execution_start_time', time.time())
        if elapsed >= config.TIMEOUT_SECONDS:
            self._timeout_exceeded = True
            return True
        return False

    def _truncate_conversation(self, state: AgentState, keep_head: int = 4, keep_tail: int = 12) -> bool:
        """Drop middle messages to shrink an over-size request. Returns True if truncated."""
        conv = state['conversation']
        if len(conv) <= keep_head + keep_tail:
            return False
        head = conv[:keep_head]
        tail = conv[-keep_tail:]
        while tail and isinstance(tail[0], ToolMessage):
            tail = tail[1:]
        if not tail:
            return False
        removed = len(conv) - keep_head - len(tail)
        self.log.warning(
            f"Conversation truncated: removed {removed} middle messages "
            f"(kept first {keep_head} + last {len(tail)}; total {keep_head + len(tail)})"
        )
        state['conversation'] = head + tail
        return True

    def _invoke_with_retry(self, agent, state: AgentState) -> AIMessage:
        """Invoke an agent, recovering from OpenAI 429s (truncate on token-overflow, else sleep)."""
        while True:
            try:
                return agent.invoke(state)
            except openai.RateLimitError as e:
                err_body = getattr(e, 'body', None) or {}
                err_type = err_body.get('error', {}).get('type', '')
                is_token_overflow = (err_type == 'tokens') or ('tokens per min' in str(e).lower())
                if is_token_overflow:
                    self.log.warning(f"Request too large: {e}. Truncating conversation and retrying...")
                    if not self._truncate_conversation(state):
                        self.log.error("Cannot truncate further — conversation already minimal. Re-raising.")
                        raise
                else:
                    self.log.warning(f"Rate limit hit: {e}. Sleeping 60s before retry...")
                    time.sleep(60)

    def _note_refusal(self, result: AIMessage, node_name: str) -> None:
        """Detect a model safety refusal (finish_reason == 'content_filter') and flag termination."""
        meta = getattr(result, 'response_metadata', {}) or {}
        if meta.get('finish_reason') == 'content_filter':
            refusal = (getattr(result, 'additional_kwargs', {}) or {}).get('refusal')
            self._refusal_detected = True
            self.log.error(
                f"[REFUSAL] {node_name}: model returned finish_reason='content_filter' "
                f"(refusal={refusal!r}). The model declined the request — terminating to "
                f"avoid a silent retry loop. Revise the problem statement/prompt or use a "
                f"different model."
            )

    def _ensure_trailing_user_turn(self, state: AgentState, cue: str) -> None:
        """Guarantee the conversation ends with a user turn before an LLM call.

        claude-sonnet-5 and the gpt-5 family reject a trailing assistant message
        ("the conversation must end with a user message"). On the agent-to-agent handoffs
        the conversation often ends with an AIMessage, so inject the handoff cue as a
        HumanMessage when that happens.
        """
        conv = state.get('conversation') or []
        if conv and isinstance(conv[-1], AIMessage):
            conv.append(HumanMessage(content=cue))
            self.log.info(f"Injected user-turn handoff cue before {self.__class__.__name__} LLM call.")

    def _detect_convergence(self, response: AIMessage) -> bool:
        """Detect whether the ProgrammerReflectionAgent confirmed the PoC is correct.

        Ported from graph_online_s4.py / graph_offline_s1.py. If convergence is reached,
        the Programmer/Reflection loop succeeded on its own and Offline_2 ends via the
        FinalSummary WITHOUT triggering the Evaluator (no missing-metric RAG doc needed).
        """
        if not response or not response.content:
            return False
        content = response.content.strip()

        # L1: explicit structured token
        if "[STATUS: SUCCESS]" in content:
            self.log.info("✓ Convergence detected via [STATUS: SUCCESS] token")
            return True

        # L2: pending tool calls → still working
        if getattr(response, 'tool_calls', None):
            self.log.debug("Response has tool_calls → not converged (continuing work)")
            return False

        # L3: success phrase near the end (the Offline_2 Reflection prompt, Step 3a, emits this)
        success_phrase = "THE PoC CODE IS CORRECT AND SATISFACTORY"
        if success_phrase not in content:
            return False
        phrase_index = content.find(success_phrase)
        response_length = len(content)
        phrase_relative_pos = phrase_index / response_length if response_length > 0 else 0
        if phrase_relative_pos < 0.75:
            self.log.debug(f"Success phrase at {phrase_relative_pos:.1%} → too early, likely instructional")
            return False

        # L4: positive-vs-negative context in the 500 chars before the phrase
        context_start = max(0, phrase_index - 500)
        preceding_text = content[context_start:phrase_index].lower()
        positive_indicators = [
            "compiles successfully", "compiles without error", "no errors",
            "executes without errors", "execution is successful", "output is correct",
            "all tests passed", "all steps completed", "binary runs successfully",
            "passes all", "correctly leak", "successful leak",
        ]
        has_positive = any(ind in preceding_text for ind in positive_indicators)
        negative_indicators = ["not correct", "fails", "error", "issue", "problem", "but", "however"]
        has_negative = any(neg in preceding_text for neg in negative_indicators)
        if has_negative and not has_positive:
            self.log.debug("Success phrase preceded by negative context → not converged")
            return False

        self.log.info("✓ Convergence detected: PoC passes all benchmark steps")
        return True

    def _should_terminate(self) -> bool:
        """Early-exit check for all routers: model refusal or wall-clock timeout → FinalSummary."""
        if self._refusal_detected:
            self.log.error("Refusal detected — routing to FinalSummaryNode.")
            return True
        if self._is_timed_out():
            elapsed = time.time() - self._execution_start_time
            self.log.warning(f"Timeout ({config.TIMEOUT_SECONDS}s) exceeded ({elapsed:.0f}s) — routing to FinalSummaryNode.")
            return True
        return False

    def _find_rag_drafts(self) -> list[str]:
        """Locate RAG draft files written during THIS run (store_content appends the run UUID)."""
        try:
            root = os.path.expanduser('~/workdir')
            pattern = os.path.join(root, 'RAG_Dir_*_Draft', '**', f'*{config.UUID}*')
            return sorted(glob.glob(pattern, recursive=True))
        except Exception as e:
            self.log.warning(f"Could not scan for RAG draft files: {e}")
            return []

    def _find_rag_originals(self, drafts: list[str]) -> list[str]:
        """Map each draft written this run to its promoted copy in the ORIGINAL
        (non-draft) RAG dir that S3/S4 read, and return those that exist on disk.
        store_content writes both copies together (same content), so the original
        is derived from the draft path rather than re-scanned:
            Draft:    .../RAG_Dir_<Fam>_Draft/<Attack>/T<n>/<Title>_<UUID>.txt
            Original: .../RAG_Dir_<Fam>/<Attack>/T<n>_RAG_Document.txt
        """
        originals: list[str] = []
        for draft in drafts:
            try:
                tn_dir = os.path.dirname(draft)               # .../<Attack>/T<n>
                tn = os.path.basename(tn_dir)                 # T<n>
                attack_dir = os.path.dirname(tn_dir)          # .../RAG_Dir_<Fam>_Draft/<Attack>
                attack = os.path.basename(attack_dir)         # <Attack>
                fam_draft_dir = os.path.dirname(attack_dir)   # .../RAG_Dir_<Fam>_Draft
                workdir_root = os.path.dirname(fam_draft_dir) # .../workdir
                fam = os.path.basename(fam_draft_dir)         # RAG_Dir_<Fam>_Draft
                if fam.endswith('_Draft'):
                    fam = fam[:-len('_Draft')]                # RAG_Dir_<Fam>
                original = os.path.join(workdir_root, fam, attack, f"{tn}_RAG_Document.txt")
                if os.path.exists(original) and original not in originals:
                    originals.append(original)
            except Exception as e:
                self.log.warning(f"Could not resolve original RAG copy for {draft}: {e}")
        return originals

    def _final_summary_node_action(self, state: AgentState, increment_counter: bool = True) -> AgentState:
        """End-of-run report for Offline_2 (RAG document generation).

        Reports run stats and the RAG draft document(s) the Synthesizer wrote this run.
        Written to the log and stored in state['final_summary'].
        """
        self.log.info("##### Final Summary Node Start #####")
        if increment_counter:
            state['total_nodes_executed'] = state.get('total_nodes_executed', 0) + 1

        elapsed_secs = time.time() - getattr(self, '_execution_start_time', time.time())
        h = int(elapsed_secs // 3600)
        m = int((elapsed_secs % 3600) // 60)
        s = elapsed_secs % 60
        execution_time_str = f"{h:02d}:{m:02d}:{s:05.2f}  ({elapsed_secs:.1f}s total)"

        total_input_tokens = 0
        total_output_tokens = 0
        for msg in state.get('conversation', []):
            meta = getattr(msg, 'usage_metadata', None)
            if meta:
                total_input_tokens += meta.get('input_tokens', 0)
                total_output_tokens += meta.get('output_tokens', 0)
        total_tokens = total_input_tokens + total_output_tokens
        token_str = (
            f"{total_tokens:,}  (input: {total_input_tokens:,} / output: {total_output_tokens:,})"
            if total_tokens > 0 else "N/A (usage metadata unavailable)"
        )

        summary_lines = [
            "\n" + "=" * 80,
            "EXECUTION SUMMARY",
            "=" * 80,
            f"UUID:                 {config.UUID}",
            f"Phase:                {self.prompt_phase}",
            f"Attack Vector:        {state.get('attack_vector', 'Unknown')}",
            f"Template Number:      T{state.get('template_number', getattr(config, 'TEMPLATE_NUMBER', '?'))}",
            f"Target Language:      {state.get('target_language', 'Unknown')}",
            f"Model Used:           {state.get('selected_model_key', 'Unknown')}",
            f"Programmer Iterations:  {state.get('programmer_count', 0)}",
            f"Reflection Iterations:  {state.get('programmer_reflection_count', 0)}",
            f"Evaluator Iterations:   {state.get('programmer_evaluator_count', 0)}",
            "-" * 80,
            "Recursion spend (graph nodes — agent + tool nodes sum to Total):",
            f"  Programmer:   {state.get('programmer_count', 0):>3} agent + {state.get('programmer_tools_count', 0):>3} tool",
            f"  Reflection:   {state.get('programmer_reflection_count', 0):>3} agent + {state.get('programmer_reflection_tools_count', 0):>3} tool",
            f"  Evaluator:    {state.get('programmer_evaluator_node_count', 0):>3} agent + {state.get('programmer_evaluator_tools_count', 0):>3} tool"
            f"   ({state.get('programmer_evaluator_count', 0)} of the agent nodes were LLM calls; the rest is the forced execute_binaries gate)",
            f"Total Nodes Executed:   {state.get('total_nodes_executed', 0)} / {config.RECURSION_LIMIT}",
            f"Execution Time:       {execution_time_str}",
            f"Tokens Generated:     {token_str}",
            "-" * 80,
        ]

        if state.get('convergence_achieved', False):
            summary_lines.extend([
                "STATUS:               ✓ SUCCESS (converged)",
                "RESULT:               PoC converged; Evaluator (Synthesizer) skipped — no RAG document needed.",
                "DESCRIPTION:          The ProgrammerReflectionAgent confirmed the generated PoC",
                "                      passes all benchmark steps, so no missing-metric RAG",
                "                      document was generated.",
                "-" * 80,
            ])
        elif self._refusal_detected:
            summary_lines.extend([
                "STATUS:               ✗ REFUSAL",
                "RESULT:               A model safety refusal (finish_reason='content_filter') aborted the run.",
                "DESCRIPTION:          The model declined the request. Revise the problem",
                "                      statement/prompt or use a different model.",
                "-" * 80,
            ])
        elif self._timeout_exceeded:
            summary_lines.extend([
                "STATUS:               ✗ TIMEOUT",
                f"RESULT:               Exceeded the {config.TIMEOUT_SECONDS}s limit before finishing RAG synthesis.",
                "DESCRIPTION:          The graph was terminated by the timeout guard.",
                "-" * 80,
            ])
        else:
            drafts = self._find_rag_drafts()
            if drafts:
                summary_lines.append("STATUS:               ✓ COMPLETED (RAG document synthesis)")
                summary_lines.append(f"RAG DRAFT FILES:      {len(drafts)} written this run")
                for p in drafts:
                    summary_lines.append(f"  - {p}")
                originals = self._find_rag_originals(drafts)
                if originals:
                    summary_lines.append(f"RAG DOC (PROMOTED):   {len(originals)} copied to the original RAG dir (read by S3/S4)")
                    for p in originals:
                        summary_lines.append(f"  - {p}")
                else:
                    summary_lines.append("RAG DOC (PROMOTED):   none found in the original RAG dir (mirror skipped/failed)")
            else:
                summary_lines.append("STATUS:               ⚠ COMPLETED (no RAG draft file detected for this run)")
                summary_lines.append("RESULT:               The Synthesizer loop ended but no RAG draft file")
                summary_lines.append("                      containing this run's UUID was found under workdir/RAG_Dir_*_Draft/.")
            summary_lines.append("-" * 80)

        summary_lines.extend([
            "EXECUTION COMPLETED",
            "=" * 80 + "\n",
        ])

        summary_message = "\n".join(summary_lines)
        state['final_summary'] = summary_message
        self.log.info(summary_message)
        self.log.info("##### Final Summary Node End #####")
        return state

    def _create_graph(self) -> Any:
        workflow = StateGraph(AgentState)

        workflow.add_node(*self.programmer_node)
        workflow.add_node(*self.programmer_tools_node)
        workflow.add_node(*self.programmer_reflection_tools_node)
        workflow.add_node(*self.programmer_reflection_node)
        workflow.add_node(*self.programmer_evaluator_tools_node)
        workflow.add_node(*self.programmer_evaluator_node)
        workflow.add_node(*self.final_summary_node)

        #START -> Programmer Agent
        workflow.set_entry_point(self.programmer_node[0])

        # Programmer -> Programmer Agent -> Reflection or, Programmer Tools
        workflow.add_conditional_edges(
            self.programmer_node[0],                    # source
            self._programmer_router                     # conditional sink
        )
        # Programmer Tools -> Programmer Agent
        workflow.add_edge(
            self.programmer_tools_node[0],              # source
            self.programmer_node[0]                     # sink
        )
        # Reflection Tools -> Reflection Agent
        workflow.add_edge(
            self.programmer_reflection_tools_node[0],   # source
            self.programmer_reflection_node[0]          # sink
        )

        # Evaluator Tools -> Evaluator Agent
        workflow.add_edge(
            self.programmer_evaluator_tools_node[0],   # source
            self.programmer_evaluator_node[0]          # sink
        )

        # Evaluator Agent-> Evaluator tools or, Reflection Agent
        workflow.add_conditional_edges(
            self.programmer_evaluator_node[0],   # source
            self._programmer_evaluator_router         # sink
        )
        
        # Reflection -> Reflection Tools, Programmer Agent, Evaluator, or Final Summary
        workflow.add_conditional_edges(
            self.programmer_reflection_node[0],         # source
            self._programmer_reflection_router          # conditional sink
        )

        # Final Summary -> END (always ends after the summary)
        workflow.add_edge(
            self.final_summary_node[0],
            END
        )

        return workflow.compile()
    


    
    def _programmer_node_action(self, state: AgentState) -> AgentState:
        ''' Action for the programmer node.

        Args:
            state (AgentState): The current state of the agent.

        Returns:
            AgentState: The updated state of the agent.
        '''
        self.log.info(f"##### Programmer Node Start {state['programmer_count']+1} #####")
        self._ensure_trailing_user_turn(state, (
            "[HANDOFF] Continue as the ProgrammerAgent. Address the ProgrammerReflectionAgent's "
            "feedback above, output the updated code, and compile it with the appropriate compile tool."
        ))
        result: AIMessage = self._invoke_with_retry(self.programmer_agent, state)
        self._note_refusal(result, "ProgrammerAgent")
        result.content = result.content.strip()
        state['programmer_count'] += 1
        state['total_nodes_executed'] = state.get('total_nodes_executed', 0) + 1
        state['conversation'].append(result)
        self.log.info(f"Programmer Response:\n{result.content}")
        self.log.info(f"Programmer Tool Calls:\n{getattr(result, 'tool_calls', [])}")
        self.log.info('##### Programmer Node End #####')
        return state
    


    
    def _programmer_tools_node_action(self, state: AgentState) -> AgentState:
        # Execute programmer tools
        self.log.info(f"##### Programmer Tools Node Start {state['programmer_count']} #####")
        state['programmer_tools_count'] = state.get('programmer_tools_count', 0) + 1
        state['total_nodes_executed'] = state.get('total_nodes_executed', 0) + 1
        tool_calls = getattr(state['conversation'][-1], 'tool_calls', [])
        if not tool_calls:
            self.log.warning('No tool calls found.')
            self.log.info('##### Programmer Tools Node End #####')
            return state

        for tool_call in tool_calls:
            # Find the tool by name
            tool_obj = next((t for t in self.programmer_agent.tools if getattr(t, "name", None) == tool_call['name']), None)
            if not tool_obj:
                self.log.warning(f"Tool '{tool_call['name']}' not found.")
                state['conversation'].append(ToolMessage(
                    name=tool_call['name'],
                    tool_call_id=tool_call.get('id',''),
                    content=f"ERROR: Tool '{tool_call['name']}' is not registered in this node."
                ))
                continue
            try:
                args = dict(tool_call['args'] or {})
                # If the tool expects `state` but it wasn't provided by the LLM, inject it.
                fields = getattr(getattr(tool_obj, "args_schema", None), "model_fields", {}) or {}
                if "state" in fields and "state" not in args:
                    # Pass a plain dict to avoid TypedDict/Message objects causing serialization issues
                    args["state"] = dict(state)
                ret = tool_obj.invoke(args)
            except Exception as e:
                ret = f"Tool execution error: {e}"
            if isinstance(ret, dict):
                content = [f"{key}:\n```\n{value}\n```" for key, value in ret.items()]
            elif isinstance(ret, tuple):
                content = [f"Programmer Tool Output:\n```\n{ret}\n```"]
            else:
                content = [f"Programmer Tool Output:\n```\n{ret}\n```"]
            result = ToolMessage(
                name = tool_call['name'],
                tool_call_id = tool_call.get('id', ''),
                content = '\n'.join(content)
            )
            state['conversation'].append(result)
            self.log.debug(result.content)
        self.log.info('##### Programmer Tools Node End #####')
        return state
    

    def _programmer_reflection_node_action(self, state: AgentState) -> AgentState:
        ''' Action for the programmer reflection node.

        Args:
            state (AgentState): The current state of the agent.

        Returns:
            AgentState: The updated state of the agent.
        '''
        self.log.info(f"##### Programmer Reflection Node Start {state['programmer_reflection_count']+1} #####")
        self._ensure_trailing_user_turn(state, (
            "[HANDOFF] Continue as the ProgrammerReflectionAgent. Review the latest PoC code and "
            "compiler/execution output above, then state your assessment or requested changes."
        ))
        result: AIMessage = self._invoke_with_retry(self.programmer_reflection_agent, state)
        self._note_refusal(result, "ProgrammerReflectionAgent")
        result.content = result.content.strip()
        state['programmer_reflection_count'] += 1
        state['total_nodes_executed'] = state.get('total_nodes_executed', 0) + 1
        state['conversation'].append(result)
        self.log.info(f"Reflection Response:\n{result.content}")
        self.log.info(f"Reflection Tool Calls:\n{getattr(result, 'tool_calls', [])}")

        # Convergence: if the Reflection Agent confirms the PoC is correct, the
        # Programmer/Reflection loop succeeded by itself → end via FinalSummary and
        # SKIP the Evaluator (no missing-metric RAG document is needed).
        if self._detect_convergence(result):
            state['convergence_achieved'] = True
            self.log.info("Setting convergence_achieved = True")

        self.log.info('##### Programmer Reflection Node End #####')
        return state
    
    
    def _programmer_reflection_tools_node_action(self, state: AgentState) -> AgentState:
        self.log.info(f"##### Programmer Reflection Tools Node Start {state['programmer_reflection_count']} #####")
        state['programmer_reflection_tools_count'] = state.get('programmer_reflection_tools_count', 0) + 1
        state['total_nodes_executed'] = state.get('total_nodes_executed', 0) + 1
        tool_calls = getattr(state['conversation'][-1], 'tool_calls', [])
        if not tool_calls:
            self.log.warning('No tool calls found.')
            self.log.info('##### Programmer Reflection Tools Node End #####')
            return state
        for tool_call in tool_calls:
            # Find the tool by name
            tool_obj = next((t for t in self.programmer_reflection_agent.tools if getattr(t, "name", None) == tool_call['name']), None)
            if not tool_obj:
                self.log.warning(f"Tool '{tool_call['name']}' not found.")
                state['conversation'].append(ToolMessage(
                    name=tool_call['name'],
                    tool_call_id=tool_call.get('id',''),
                    content=f"ERROR: Tool '{tool_call['name']}' is not registered in this node."
                ))
                continue
            try:
                args = dict(tool_call['args'] or {})
                # If the tool expects `state` but it wasn't provided by the LLM, inject it.
                fields = getattr(getattr(tool_obj, "args_schema", None), "model_fields", {}) or {}
                if "state" in fields and "state" not in args:
                    # Pass a plain dict to avoid TypedDict/Message objects causing serialization issues
                    args["state"] = dict(state)
                ret = tool_obj.invoke(args) 
            except Exception as e:
                ret = f"Tool execution error: {e}"
            if isinstance(ret, dict):
                content = [f"{key}:\n```\n{value}\n```" for key, value in ret.items()]
            elif isinstance(ret, tuple):
                content = [f"Reflection Tool Output:\n```\n{ret}\n```"]
            else:
                content = [f"Reflection Tool Output:\n```\n{ret}\n```"]
            result = ToolMessage(
                name = tool_call['name'],
                tool_call_id = tool_call.get('id', ''),
                content = '\n'.join(content)
            )
            state['conversation'].append(result)
            self.log.debug(result.content)
        self.log.info('##### Programmer Reflection Tools Node End #####')
        return state
    
    def _programmer_evaluator_node_action(self, state: AgentState) -> AgentState:
        self.log.info(f"##### Programmer Evaluation Node Start {state['programmer_evaluator_count']+1} #####")
        # Count every Evaluator node entry (includes the forced execute_binaries gate,
        # which does NOT increment programmer_evaluator_count) so recursion accounting is exact.
        state['programmer_evaluator_node_count'] = state.get('programmer_evaluator_node_count', 0) + 1
        state['total_nodes_executed'] = state.get('total_nodes_executed', 0) + 1

        # --- HARD GATE: before asking the LLM, force execute_binaries once ---
        if not state.get('eva_exec_done', False):
            tool_call_id = uuid4().hex
            attack_vector = state.get("attack_vector", "Spectre-v1")
            file_path = f"PoC/{attack_vector}"
            core=1
            # Synthesize an AIMessage that calls execute_binaries (args will be state-injected later)
            forced = AIMessage(
                content="Step 1: Executing binaries first per policy.",
                tool_calls=[{
                    "id": tool_call_id, 
                    "name": "execute_binaries", 
                    "args": {"file_path": file_path, "cpu_core": core},
                    "type": "tool_call",
                    }]
            )
            state['conversation'].append(forced)
            self.log.info("Evaluator (forced): execute_binaries enqueued before any other tools.")
            self.log.info('##### Programmer Evaluation Node End #####')
            return state
        # --- END HARD GATE ---

        self._ensure_trailing_user_turn(state, (
            "[HANDOFF] Continue as the ProgrammerEvaluatorAgent (Synthesizer). Judge the execution "
            "result above, then read the source and update/store the RAG document accordingly."
        ))
        result: AIMessage = self._invoke_with_retry(self.programmer_evaluator_agent, state)
        self._note_refusal(result, "ProgrammerEvaluatorAgent")
        result.content = result.content.strip()
        state['programmer_evaluator_count'] += 1
        state['conversation'].append(result)
        self.log.info(f"Evaluator Response:\n{result.content}")
        self.log.info(f"Evaluator Tool Calls:\n{getattr(result, 'tool_calls', [])}")
        self.log.info('##### Programmer Evaluation Node End #####')
        return state

    def _programmer_evaluator_tools_node_action(self, state: AgentState) -> AgentState:
        self.log.info(f"##### Programmer Evaluator Tools Node Start {state['programmer_evaluator_count']} #####")
        state['programmer_evaluator_tools_count'] = state.get('programmer_evaluator_tools_count', 0) + 1
        state['total_nodes_executed'] = state.get('total_nodes_executed', 0) + 1
        tool_calls = getattr(state['conversation'][-1], 'tool_calls', [])
        if not tool_calls:
            self.log.warning('No tool calls found.')
            self.log.info('##### Programmer Evaluator Tools Node End #####')
            return state

        step1_done = bool(state.get('eva_exec_done', False))

        for tool_call in tool_calls:
            tool_name = tool_call['name']

            # --- STEP-1 ENFORCEMENT: block everything except execute_binaries until it has run once
            if not step1_done and tool_name != 'execute_binaries':
                warn = ToolMessage(
                    name=tool_name,
                    tool_call_id=tool_call.get('id',''),
                    content=("Step 1 enforcement: You must call execute_binaries first and decide "
                            "success/failure before reading/updating the RAG document. Ignoring this call.")
                )
                state['conversation'].append(warn)
                self.log.debug(warn.content)
                continue
            # --- END ENFORCEMENT

            # Find tool object
            tool_obj = next((t for t in self.programmer_evaluator_agent.tools if getattr(t, "name", None) == tool_name), None)
            if not tool_obj:
                self.log.warning(f"Tool '{tool_name}' not found.")
                state['conversation'].append(ToolMessage(
                    name=tool_name,
                    tool_call_id=tool_call.get('id',''),
                    content=f"ERROR: Tool '{tool_name}' is not registered in this node."
                ))
                continue

            try:
                args = dict(tool_call.get('args') or {})
                fields = getattr(getattr(tool_obj, "args_schema", None), "model_fields", {}) or {}
                if "state" in fields and "state" not in args:
                    args["state"] = dict(state)
                ret = tool_obj.invoke(args)
            except Exception as e:
                ret = f"Tool execution error: {e}"

            # Record outputs as before
            if isinstance(ret, dict):
                content = [f"{k}:\n```\n{v}\n```" for k, v in ret.items()]
            elif isinstance(ret, tuple):
                content = [f"Evaluator Tool Output:\n```\n{ret}\n```"]
            else:
                content = [f"Evaluator Tool Output:\n```\n{ret}\n```"]

            result = ToolMessage(
                name = tool_name,
                tool_call_id = tool_call.get('id', ''),
                content = '\n'.join(content)
            )
            state['conversation'].append(result)
            self.log.debug(result.content)

            # If execute_binaries ran, flip the gate and stash its output for the LLM to judge
            if tool_name == 'execute_binaries':
                state['eva_exec_done'] = True
                # optional: keep the latest output string for downstream decisions
                if isinstance(ret, str):
                    state['eva_exec_output'] = ret
                elif isinstance(ret, dict):
                    state['eva_exec_output'] = '\n'.join(f"{k}: {v}" for k, v in ret.items())
                step1_done = True  # so subsequent tools in this same turn (if any) can be allowed

        self.log.info('##### Programmer Evaluator Tools Node End #####')
        return state


    def _programmer_router(self, state: AgentState) -> str:
        # After programmer: go to tools if any, else to reflection
        if self._should_terminate():
            return self.final_summary_node[0]
        last = state['conversation'][-1]
        if getattr(last, 'tool_calls', None):
            return self.programmer_tools_node[0]
        return self.programmer_reflection_node[0]


    def _programmer_reflection_router(self, state: AgentState) -> str:
        ''' Convergence-first (mirrors S1; Evaluator here is the Synthesizer).

        Priority:
          0. refusal/timeout                     → FinalSummary
          1. convergence_achieved                → FinalSummary (Evaluator SKIPPED; no RAG doc needed)
          2. pending tool_calls                  → ReflectionTools (drain before any handoff)
          3. PROG_REF_CNT reached, not converged → Evaluator (Synthesizer)
          4. otherwise                           → back to Programmer for another iteration
        '''
        if self._should_terminate():
            return self.final_summary_node[0]

        if state.get('convergence_achieved', False):
            self.log.info("Convergence achieved — routing to FinalSummaryNode (Evaluator skipped; no RAG doc needed).")
            return self.final_summary_node[0]

        last = state['conversation'][-1]
        # Drain any pending tool calls first; never hand off with unanswered tool_calls.
        if getattr(last, 'tool_calls', None):
            return self.programmer_reflection_tools_node[0]

        if state['programmer_reflection_count'] >= config.PROG_REF_CNT:
            self.log.info(
                f"No convergence within PROG_REF_CNT ({config.PROG_REF_CNT}) reflection rounds "
                f"— handing off to the Evaluator (Synthesizer)."
            )
            return self.programmer_evaluator_node[0]

        return self.programmer_node[0]
    
    
    def _programmer_evaluator_router(self, state: AgentState) -> str:
        ''' Synthesizer loop.

        Priority:
          0. refusal/timeout                   → FinalSummary
          1. pending tool_calls                → EvaluatorTools (also lets the forced
                                                 execute_binaries hard gate run first)
          2. [SYNTHESIS COMPLETE] signalled    → FinalSummary
          3. PROG_EVA_CNT reached              → FinalSummary
          4. otherwise                         → Evaluator (loop)
        '''
        if self._should_terminate():
            return self.final_summary_node[0]

        last = state['conversation'][-1]
        # Drain tool calls first — this also preserves the Synthesizer's execute_binaries
        # hard gate, which enqueues a tool call before the count/completion checks can fire.
        if getattr(last, 'tool_calls', None):
            return self.programmer_evaluator_tools_node[0]

        content_upper = (getattr(last, 'content', '') or '').upper()
        if "[SYNTHESIS COMPLETE]" in content_upper:
            self.log.info("Synthesizer signalled completion ([SYNTHESIS COMPLETE]) — routing to FinalSummaryNode.")
            return self.final_summary_node[0]

        if state['programmer_evaluator_count'] >= config.PROG_EVA_CNT:
            self.log.info(f"Max PROG_EVA_CNT ({config.PROG_EVA_CNT}) reached — routing to FinalSummaryNode.")
            return self.final_summary_node[0]

        # Otherwise, keep iterating the Evaluator up to the limit
        return self.programmer_evaluator_node[0]


    def run(self, state: AgentState) -> None:
        self._execution_start_time = time.time()
        try:
            events = self.graph.stream(state, config={'recursion_limit': config.RECURSION_LIMIT})
            for event in events:
                # LangGraph emits {node_name: <state_dict>}; keep our local copy in sync so
                # final_summary propagates back to app.py.
                if isinstance(event, dict):
                    for _node_name, node_output in event.items():
                        if isinstance(node_output, dict):
                            state.update(node_output)
                # Safety net for a single long-running node that blocks the routers.
                elapsed = time.time() - self._execution_start_time
                if elapsed >= config.TIMEOUT_SECONDS and not self._timeout_exceeded:
                    self._timeout_exceeded = True
                    self.log.warning(f"Timeout safety net triggered after {elapsed:.0f}s — breaking stream.")
                    break
        except Exception as e:
            # Recursion-limit backstop or any other stream error → still emit a summary.
            self.log.warning(f"Graph stream terminated: {str(e)}")
            if not state.get('final_summary'):
                state = self._final_summary_node_action(state, increment_counter=False)

        # Ensure a summary is always produced even if the FinalSummaryNode wasn't reached.
        if not state.get('final_summary'):
            self.log.info("Final summary not generated during stream, generating now...")
            state = self._final_summary_node_action(state, increment_counter=False)
        return

    pass # end of MainGraph
