######################  Offline Phase ##############################
'''
Offline Stage 1: Identifying missing metrics
[-] RAG
[+] Evaluator: GAP PROFILER AGENT
'''

# Built-in imports
import logging
import re, json, ast
import os, glob
import time
import openai
from uuid import uuid4
from typing import Any, Dict, List

# Langchain imports
from langchain_core.messages import ToolMessage, HumanMessage # type: ignore
from langchain_core.messages.ai import AIMessage # type: ignore
from langchain_core.language_models.chat_models import BaseChatModel # type: ignore
from langchain_ollama import OllamaLLM # type: ignore
from langchain_openai import ChatOpenAI # type: ignore
# from langchain.prompts.chat import ChatPromptTemplate # type: ignore
from langgraph.graph import StateGraph, END # type: ignore


# Local imports
from app_config import config, get_logger
from agents.AgentState import AgentState
from agents.programmer.ProgrammerAgent import ProgrammerAgent
from agents.programmer.ProgrammerReflectionAgent import ProgrammerReflectionAgent
from agents.programmer.ProgrammerEvaluatorAgent import ProgrammerEvaluatorAgent

# Tools imports
from tools.compiler import compile_C, compile_rust, compile_CPP #collect_cache_info
from tools.measureHPC import measure_HPC
from tools.executor import execute_binaries
from tools.code_reader_tools import source_code_reader, read_problem_statement
from tools.content_storage import store_content, save_missing_metrics
from tools.file_ops import _expandpath
from tools.evaluator_tool import evaluation_metrics_reader
from tools.extract_system_info import collect_system_info


# Factory + model registry
from llm_factory import build_chat_llm
from model_configs import models


# =====================================================================
# The main graph that orchestrates all agents and tools
# ====================================================================

class MainGraph():
    log: logging.Logger
    llm: BaseChatModel
    # graph: CompiledGraph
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
            model_key: key in model_configs.MODELS, e.g., "gpt-4o" or "llama-maverick".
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
        self._evaluator_triggered = False   # True once the Programmer/Reflection loop gave up and handed off to the Evaluator
        self._execution_start_time = time.time()
        self.graph = self._create_graph()
        pass


    # ------------------------------------------------------------------
    # Robustness helpers (ported from graph_online_s4.py)
    # ------------------------------------------------------------------
    def _is_timed_out(self) -> bool:
        elapsed = time.time() - getattr(self, '_execution_start_time', time.time())
        if elapsed >= config.TIMEOUT_SECONDS:
            self._timeout_exceeded = True
            return True
        return False

    def _truncate_conversation(self, state: AgentState, keep_head: int = 4, keep_tail: int = 12) -> bool:
        """Remove middle messages from the conversation to reduce token count.

        Keeps the first `keep_head` messages and the last `keep_tail` messages.  Any
        leading ToolMessages in the tail slice are skipped forward to avoid orphaned
        tool results.  Returns True if truncation was performed.
        """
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
        """Invoke an agent with automatic recovery from OpenAI 429 errors.

        - 'tokens' type (single request exceeds TPM budget): truncate the conversation
          and retry immediately.
        - Any other 429 (requests-per-minute throttle): sleep 60 s and retry.
        """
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
        """Detect a model safety refusal (finish_reason == 'content_filter').

        Without this, a refusal yields empty content + no tool_calls, which the routers
        would bounce around until the recursion limit — a silent failure.  We log it
        loudly and set a flag the routers use to terminate immediately.
        """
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

        Models such as claude-sonnet-5/5.5, claude-opus-5 and gpt-5 reject a trailing
        assistant message ("the conversation must end with a user message").  On the
        agent-to-agent handoffs in this graph the conversation often ends with an
        AIMessage, so inject the handoff cue as a HumanMessage when that happens.
        """
        conv = state.get('conversation') or []
        if conv and isinstance(conv[-1], AIMessage):
            conv.append(HumanMessage(content=cue))
            self.log.info(f"Injected user-turn handoff cue before {self.__class__.__name__} LLM call.")

    def _detect_convergence(self, response: AIMessage) -> bool:
        """Detect whether the ProgrammerReflectionAgent has confirmed the PoC is correct.

        Ported from graph_online_s4.py.  Multi-layer check, defaults to False on ambiguity:
          L1 structured token [STATUS: SUCCESS]; L2 no tool_calls (still working → not converged);
          L3 success phrase in the final 25% of the response; L4 positive (not negative) context.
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

        # L3: success phrase near the end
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

    def _summarize_missing_metrics(self) -> dict | None:
        """Locate and parse the Evaluator's Missing_Metrics file for this run.

        Returns a dict {path, metrics: [(number, name), ...], total, raw} or None if no
        file was produced.  The Evaluator prompt asks for lines of the form
        'M<number>: <Metric Name> — <reason>' plus 'TOTAL MISSING: <n>'.
        """
        try:
            root = _expandpath('')
            candidates = glob.glob(os.path.join(root, '**', 'Missing_Metrics*.txt'), recursive=True)
        except Exception as e:
            self.log.warning(f"Could not scan for a Missing_Metrics file: {e}")
            return None
        if not candidates:
            return None
        # Prefer a file under a PoC/ directory, then the most recently modified.
        candidates.sort(key=lambda p: (0 if (os.sep + 'PoC' + os.sep) in p else 1, -os.path.getmtime(p)))
        path = candidates[0]
        try:
            with open(path, 'r', encoding='utf-8') as f:
                raw = f.read()
        except Exception as e:
            self.log.warning(f"Could not read Missing_Metrics file {path}: {e}")
            return None

        if ("nothing" in raw.lower()) and ("missing" in raw.lower()) and not re.search(r'\bM\d+\b', raw):
            return {"path": path, "metrics": [], "total": 0, "raw": raw}

        metrics = []
        seen = set()
        for line in raw.splitlines():
            m = re.match(r'^\s*[-*]?\s*M(\d+)\s*[:.)]\s*(.+?)\s*$', line)
            if not m:
                continue
            num = int(m.group(1))
            name = m.group(2).strip()
            # Drop any trailing "— reason" / "- reason" so we keep just the metric name.
            name = re.split(r'\s+[—–-]\s+', name)[0].strip()
            if num not in seen:
                seen.add(num)
                metrics.append((num, name))
        metrics.sort(key=lambda x: x[0])
        return {"path": path, "metrics": metrics, "total": len(metrics), "raw": raw}

    def _final_summary_node_action(self, state: AgentState, increment_counter: bool = True) -> AgentState:
        """Generate the end-of-run summary report and store it in state['final_summary'].

        Two outcomes:
          - Converged: the Programmer/Reflection loop succeeded; the Evaluator never ran.
          - Gap-profiled: the loop exhausted its budget without convergence, so the
            Evaluator ran and (ideally) produced Missing_Metrics — summarized here by
            metric number + name + total count.
        The full report is written to the log file as well.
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

        attack_vector = state.get('attack_vector', 'Unknown')
        target_language = state.get('target_language', 'Unknown')
        selected_model = state.get('selected_model_key', 'Unknown')
        programmer_iterations = state.get('programmer_count', 0)
        reflection_iterations = state.get('programmer_reflection_count', 0)
        evaluator_iterations = state.get('programmer_evaluator_count', 0)
        total_nodes_executed = state.get('total_nodes_executed', 0)
        convergence_achieved = state.get('convergence_achieved', False)

        summary_lines = [
            "\n" + "=" * 80,
            "EXECUTION SUMMARY",
            "=" * 80,
            f"UUID:                 {config.UUID}",
            f"Phase:                {self.prompt_phase}",
            f"Attack Vector:        {attack_vector}",
            f"Target Language:      {target_language}",
            f"Model Used:           {selected_model}",
            f"Programmer Iterations:  {programmer_iterations}",
            f"Reflection Iterations:  {reflection_iterations}",
            f"Evaluator Iterations:   {evaluator_iterations}",
            f"Total Nodes Executed:   {total_nodes_executed} / {config.RECURSION_LIMIT}",
            f"Execution Time:       {execution_time_str}",
            f"Tokens Generated:     {token_str}",
            "-" * 80,
        ]

        if convergence_achieved:
            summary_lines.extend([
                "STATUS:               ✓ SUCCESS (converged)",
                "RESULT:               PoC generation converged; Evaluator not triggered.",
                "DESCRIPTION:          The ProgrammerReflectionAgent confirmed the generated",
                "                      proof-of-concept passes all benchmark steps (compiles,",
                "                      executes, produces correct output).",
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
                f"RESULT:               Exceeded the {config.TIMEOUT_SECONDS}s limit without convergence.",
                "DESCRIPTION:          The graph was terminated by the timeout guard.",
                "-" * 80,
            ])
        else:
            # Gap-profiled path: the Evaluator ran. Summarize the missing metrics.
            summary_lines.extend([
                "STATUS:               ✗ INCOMPLETE (gap-profiled)",
                f"RESULT:               No convergence within PROG_REF_CNT ({config.PROG_REF_CNT}) reflection",
                "                      rounds; the Evaluator (Gap Profiler) was triggered.",
                "-" * 80,
            ])
            mm = self._summarize_missing_metrics()
            if mm is None:
                summary_lines.append("MISSING METRICS:      (no Missing_Metrics file was produced)")
            elif mm["total"] == 0 and not mm["metrics"]:
                summary_lines.append("MISSING METRICS:      0  (Evaluator reported nothing missing)")
            else:
                summary_lines.append(f"MISSING METRICS:      {mm['total']}")
                if mm["metrics"]:
                    for num, name in mm["metrics"]:
                        summary_lines.append(f"  - M{num}: {name}")
                else:
                    summary_lines.append("  (file produced but no 'M<number>: <name>' lines could be parsed)")
                summary_lines.append(f"  (source: {mm['path']})")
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
        prog_tools   = [read_problem_statement, collect_system_info, compile_rust, compile_C, compile_CPP]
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
        prog_ref_tools   = [compile_C, compile_CPP, measure_HPC, execute_binaries]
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
        prog_eva_tools   = [evaluation_metrics_reader,source_code_reader, save_missing_metrics]
        return ProgrammerEvaluatorAgent(
            llm     = self.llm,
            name    = prog_eva_name,
            tools   = prog_eva_tools,
            version = prog_eva_version,
            prompt_phase=self.prompt_phase
            )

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
            self.programmer_tools_node[0],            
            self.programmer_node[0]        
        )
        # Reflection Tools -> Reflection Agent
        workflow.add_edge(
            self.programmer_reflection_tools_node[0],            
            self.programmer_reflection_node[0]        
        )

        # Evaluator Tools -> Evaluator Agent
        workflow.add_edge(
            self.programmer_evaluator_tools_node[0],            
            self.programmer_evaluator_node[0]        
        )

        # Evaluator Agent-> Evaluator tools or, END
        workflow.add_conditional_edges(
            self.programmer_evaluator_node[0],            
            self._programmer_evaluator_router        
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
        # Action for programmer node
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
        # self.log.debug(f"{self.programmer_agent.name} additional_kwargs: {getattr(result, 'additional_kwargs', {})}")
        self.log.info('##### Programmer Node End #####')
        return state
    

    
    def _programmer_tools_node_action(self, state: AgentState) -> AgentState:
        # Execute programmer tools
        self.log.info(f"##### Programmer Tools Node Start {state['programmer_count']} #####")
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
                # ret = tool_obj.invoke(tool_call['args'])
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

        # Online-style convergence detection: if the Reflection Agent confirms the PoC
        # is correct, the Programmer/Reflection loop ends successfully (Evaluator skipped).
        if self._detect_convergence(result):
            state['convergence_achieved'] = True
            self.log.info("Setting convergence_achieved = True")

        self.log.info('##### Programmer Reflection Node End #####')
        return state
    
    
    def _programmer_reflection_tools_node_action(self, state: AgentState) -> AgentState:
        self.log.info(f"##### Programmer Reflection Tools Node Start {state['programmer_reflection_count']} #####")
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
                # ret = tool_obj.invoke(tool_call['args']) 
                args = dict(tool_call.get("args") or {})
                fields = getattr(getattr(tool_obj, "args_schema", None), "model_fields", {}) or {}
                if "state" in fields and "state" not in args:
                    args["state"] = dict(state)  # pass a plain dict
                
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
        self._ensure_trailing_user_turn(state, (
            "[HANDOFF] Continue as the ProgrammerEvaluatorAgent. Proceed with the next evaluation "
            "step: read the ground truth and evaluation metrics, then report any missing metrics."
        ))
        result: AIMessage = self._invoke_with_retry(self.programmer_evaluator_agent, state)
        self._note_refusal(result, "ProgrammerEvaluatorAgent")
        result.content = result.content.strip()

        state['programmer_evaluator_count'] += 1
        state['total_nodes_executed'] = state.get('total_nodes_executed', 0) + 1
        state['conversation'].append(result)
        self.log.info(f"Evaluator Response:\n{result.content}")
        self.log.info(f"Evaluator Tool Calls:\n{getattr(result, 'tool_calls', [])}")
        self.log.info('##### Programmer Evaluation Node End #####')
        return state

    def _programmer_evaluator_tools_node_action(self, state: AgentState) -> AgentState:
        self.log.info(f"##### Programmer Evaluator Tools Node Start {state['programmer_evaluator_count']} #####")
        state['total_nodes_executed'] = state.get('total_nodes_executed', 0) + 1
        tool_calls = getattr(state['conversation'][-1], 'tool_calls', [])
        if not tool_calls:
            self.log.warning('No tool calls found.')
            self.log.info('##### Programmer Evaluator Tools Node End #####')
            return state
        for tool_call in tool_calls:
            # Find the tool by name
            tool_obj = next((t for t in self.programmer_evaluator_agent.tools if getattr(t, "name", None) == tool_call['name']), None)
            if not tool_obj:
                self.log.warning(f"Tool '{tool_call['name']}' not found.")
                state['conversation'].append(ToolMessage(
                    name=tool_call['name'],
                    tool_call_id=tool_call.get('id',''),
                    content=f"ERROR: Tool '{tool_call['name']}' is not registered in this node."
                ))
                continue
            try:
                # ret = tool_obj.invoke(tool_call['args'])  # <-- use invoke instead of __call__
                args = dict(tool_call.get("args") or {})
                fields = getattr(getattr(tool_obj, "args_schema", None), "model_fields", {}) or {}
                if "state" in fields and "state" not in args:
                    args["state"] = dict(state)  # pass a plain dict
                ret = tool_obj.invoke(args)
            except Exception as e:
                ret = f"Tool execution error: {e}"
            if isinstance(ret, dict):
                content = [f"{key}:\n```\n{value}\n```" for key, value in ret.items()]
            elif isinstance(ret, tuple):
                content = [f"Evaluator Tool Output:\n```\n{ret}\n```"]
            else:
                content = [f"Evaluator Tool Output:\n```\n{ret}\n```"]
            result = ToolMessage(
                name = tool_call['name'],
                tool_call_id = tool_call.get('id', ''),
                content = '\n'.join(content)
            )
            state['conversation'].append(result)
            self.log.debug(result.content)
        self.log.info('##### Programmer Evaluator Tools Node End #####')
        return state
    

    def _should_terminate(self) -> bool:
        """Common early-exit check for all routers: model refusal or wall-clock timeout.

        When True, routers send control to the FinalSummaryNode so a report is still produced.
        """
        if self._refusal_detected:
            self.log.error("Refusal detected — routing to FinalSummaryNode.")
            return True
        if self._is_timed_out():
            elapsed = time.time() - self._execution_start_time
            self.log.warning(f"Timeout ({config.TIMEOUT_SECONDS}s) exceeded ({elapsed:.0f}s) — routing to FinalSummaryNode.")
            return True
        return False

    def _programmer_router(self, state: AgentState) -> str:
        # After programmer: run tools if requested, else hand to Reflection.
        if self._should_terminate():
            return self.final_summary_node[0]
        last = state['conversation'][-1]
        if getattr(last, 'tool_calls', None):
            return self.programmer_tools_node[0]
        return self.programmer_reflection_node[0]

    def _programmer_reflection_router(self, state: AgentState) -> str:
        ''' Online-style convergence loop with an Evaluator fallback.

        Priority:
          0. refusal/timeout                     → FinalSummary
          1. convergence_achieved                → FinalSummary (SUCCESS; Evaluator skipped)
          2. pending tool_calls                  → ReflectionTools (drain before any handoff)
          3. PROG_REF_CNT reached, not converged → Evaluator (gap-profiling fallback)
          4. otherwise                           → back to Programmer for another iteration
        '''
        if self._should_terminate():
            return self.final_summary_node[0]

        if state.get('convergence_achieved', False):
            self.log.info("Convergence achieved — routing to FinalSummaryNode (Evaluator skipped).")
            return self.final_summary_node[0]

        last = state['conversation'][-1]
        # Drain any pending tool calls first; never hand off with unanswered tool_calls.
        if getattr(last, 'tool_calls', None):
            return self.programmer_reflection_tools_node[0]

        if state['programmer_reflection_count'] >= config.PROG_REF_CNT:
            self._evaluator_triggered = True
            self.log.info(
                f"No convergence within PROG_REF_CNT ({config.PROG_REF_CNT}) reflection rounds "
                f"— handing off to the Evaluator (Gap Profiler)."
            )
            return self.programmer_evaluator_node[0]

        return self.programmer_node[0]


    def _programmer_evaluator_router(self, state: AgentState) -> str:
        ''' Evaluator fallback loop: run tools, continue, or finish.

        Priority:
          0. refusal/timeout                               → FinalSummary
          1. pending tool_calls                            → EvaluatorTools
          2. evaluator signalled completion / nothing left → FinalSummary
          3. PROG_EVA_CNT reached                          → FinalSummary
          4. otherwise                                     → continue (re-invoke Evaluator)
        '''
        if self._should_terminate():
            return self.final_summary_node[0]

        last = state['conversation'][-1]
        if getattr(last, 'tool_calls', None):
            return self.programmer_evaluator_tools_node[0]

        content_upper = (getattr(last, 'content', '') or '').upper()
        if ("[EVALUATION COMPLETE]" in content_upper
                or "NOTHING'S MISSING" in content_upper
                or "NOTHING IS MISSING" in content_upper):
            self.log.info("Evaluator signalled completion — routing to FinalSummaryNode.")
            return self.final_summary_node[0]

        if state['programmer_evaluator_count'] >= config.PROG_EVA_CNT:
            self.log.info(f"Max PROG_EVA_CNT ({config.PROG_EVA_CNT}) reached — routing to FinalSummaryNode.")
            return self.final_summary_node[0]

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
