######################  Offline Phase ##############################
'''
[+] RAG
[+] Evaluator: FEEDBACK INTEGRATOR AGENT
'''

# Built-in imports
import logging
import re, json, ast
import time
import inspect
from uuid import uuid4
from typing import Any, Dict, List
import inspect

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
from tools.compiler import compile_C, compile_CPP, compile_rust #collect_cache_info
from tools.measureHPC import measure_HPC
from tools.executor import execute_binaries
from tools.code_reader_tools import template_code_reader, read_problem_statement
from tools.retriever_llm import rag_tool
from tools.feedback_reader import store_rag_document, read_feedback, read_rag_document
from s3_meta_query import get_s3_template_query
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
    programmer_retriever_node: tuple[str, callable]
    programmer_evaluator_node: tuple[str, callable]
    programmer_evaluator_tools_node: tuple[str, callable]
    final_summary_node: tuple[str, callable]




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
        
        self.programmer_retriever_node = (
            f"{self.programmer_agent.name}Retriever",
            self._retriever_node_action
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
        prog_tools   = [read_problem_statement, collect_system_info, template_code_reader, compile_C, compile_CPP,compile_rust]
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
        prog_ref_tools   = [compile_C, compile_CPP,compile_rust, measure_HPC, execute_binaries]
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
        prog_eva_tools   = [read_problem_statement, execute_binaries, read_rag_document, read_feedback, store_rag_document]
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
        workflow.add_node(*self.programmer_retriever_node) 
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

        workflow.add_edge(
            self.programmer_retriever_node[0],      # source
            self.programmer_node[0]  # sink
        )

        # Evaluator Tools -> Evaluator Agent
        workflow.add_edge(
            self.programmer_evaluator_tools_node[0],   # source
            self.programmer_evaluator_node[0]          # sink
        )


        # Reflection -> Reflection Tools or, Programmer Agent, or END
        workflow.add_conditional_edges(
            self.programmer_reflection_node[0],         # source
            self._programmer_reflection_router          # conditional sink
        )

        # Evaluator Agent-> Evaluator tools or, Reflection Agent
        workflow.add_conditional_edges(
            self.programmer_evaluator_node[0],   # source
            self._programmer_evaluator_router         # sink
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
        state['total_nodes_executed'] = state.get('total_nodes_executed', 0) + 1


        # Consume new retrievals exactly once
        if state.get('retrieval_responses'):
            state['conversation'].extend(state['retrieval_responses'])
            state['retrieval_responses'].clear()

        # Claude/gpt reject a trailing assistant turn; when we arrive here from the
        # Reflection agent the conversation ends with its AIMessage, and the Programmer
        # prompt ends with the {conversation} placeholder (no built-in trailing human).
        self._ensure_trailing_user_turn(state, (
            "[HANDOFF] Continue as the ProgrammerAgent. Apply the ProgrammerReflectionAgent's "
            "requested changes (or proceed with the next step) and return the full updated code."
        ))
        result: AIMessage = self.programmer_agent.invoke(state)
        result.content = result.content.strip()

        state['programmer_count'] += 1  
        state['conversation'].append(result)
        self.log.info(f"Programmer Agent Response:\n{result.content}")
        self.log.info('##### Programmer Node End #####')
        return state
    

    def _programmer_tools_node_action(self, state: AgentState) -> AgentState:
        ''' Action for the programmer tools node.
        Args:
            state (AgentState): The current state of the agent.
        Returns:
            AgentState: The updated state of the agent.
        '''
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
                if "state" in fields:  # ALWAYS inject the real graph state (authoritative); never trust LLM-supplied state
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
    

    def _retriever_node_action(self, state: AgentState) -> AgentState:
        ''' Action for the retriever node.
        Args:
            state (AgentState): The current state of the agent.
        Returns:
            AgentState: The updated state of the agent.
        '''

        self.log.info(f"##### Retriever Node Start {state['query_index']+1}#####")
        state['total_nodes_executed'] = state.get('total_nodes_executed', 0) + 1

        # Simulate retrieval based on document questions
        query_index = state.get('query_index',[])
        retrieval_questions = state.get('retrieval_questions', [])
        query = retrieval_questions[query_index] if query_index < len(retrieval_questions) else ""
        # tool_call_id = state.get('retrieval_tool_call_id', uuid4().hex)
       
        # S3: template-tied retrieval. `query` is the single template-specific query
        # from the meta-query file (get_s3_template_query in run()), e.g. T2 ->
        # "T-Table Localization". We feed it to the rag_tool similarity search so the
        # Programmer gets the RAG doc that best matches this template's missing metric.
        try:
            ret = rag_tool.invoke({'query': query, 'state': dict(state)})
            if ret is None:
                ret = f"No RAG document found for query \"{query}\"."
        except Exception as e:
            ret = f"Tool execution error: {e}"

        # Format output as in offline graph
        if isinstance(ret, dict):
            content = [f"{key}:\n```\n{value}\n```" for key, value in ret.items()]
        elif isinstance(ret, tuple):
            content = [f"Retriever Tool Output:\n```\n{ret}\n```"]
        else:
            content = [f"Retriever Tool Output:\n```\n{ret}\n```"]

        # result = ToolMessage(
        #     name='rag_tool',
        #     tool_call_id=tool_call_id,
        #     content='\n'.join(content)
        # )
        # Retrieval responses are injected as HumanMessage (not AIMessage), mirroring S4:
        #  (1) it keeps the conversation ending on a USER turn — Claude rejects a trailing
        #      assistant message with 400 "does not support assistant message prefill";
        #  (2) the LLM sees the content as externally delivered info, not its own prior
        #      output, so it doesn't fabricate further retrievals.
        result = HumanMessage(
          content=f"""[Retriever Node] Retrieved information for query: \"{query}\"\n{''.join(content)}"""
        )
        # state['conversation'].append(result)
        state['retrieval_responses'].append(result)
        self.log.info(f"Question: {query}\nRetrieved Answer: {content or 'No answer found.'}")

        state['query_index'] += 1
        self.log.info(f"##### Retriever Node End #####")
        return state




    def _programmer_reflection_node_action(self, state: AgentState) -> AgentState:
        ''' Action for the programmer reflection node.
        Args:
            state (AgentState): The current state of the agent.
        Returns:
            AgentState: The updated state of the agent.
        '''
        self.log.info(f"##### Programmer Reflection Node Start {state['programmer_reflection_count']+1} #####")
        state['total_nodes_executed'] = state.get('total_nodes_executed', 0) + 1
        # Arriving from the Programmer agent the conversation ends with its AIMessage.
        # The Reflection prompt does append a trailing human turn, but we normalize here
        # too (defensive + consistent with S2) so no Claude invoke sees a trailing AIMessage.
        self._ensure_trailing_user_turn(state, (
            "[HANDOFF] Continue as the ProgrammerReflectionAgent. Review the latest PoC code and "
            "compiler/execution output above, then state your assessment or CHANGES_REQUESTED."
        ))
        result: AIMessage = self.programmer_reflection_agent.invoke(state)
        result.content = result.content.strip()
        
        state['programmer_reflection_count'] += 1
        state['conversation'].append(result)
        self.log.info(f"Programmer Reflection Agent Response:\n{result.content}")

        # Convergence (mirrors S2/S4): if the Reflection Agent confirms the code/RAG
        # document is correct, the Programmer/Reflection loop validated the target RAG
        # document by itself → end via the FinalSummary node and SKIP the Evaluator
        # (the RAG document is validated; no update is required).
        if self._detect_convergence(result):
            state['reflection_converged'] = True
            self.log.info("[S3] Reflection converged — handing off to the Evaluator (final judge).")

        self.log.info('##### Programmer Reflection Node End #####')
        return state
    
    
    def _programmer_reflection_tools_node_action(self, state: AgentState) -> AgentState:
        ''' Action for the programmer reflection tools node.
        Args:
            state (AgentState): The current state of the agent.
        Returns:
            AgentState: The updated state of the agent.
        '''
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
                if "state" in fields:  # ALWAYS inject the real graph state (authoritative); never trust LLM-supplied state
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

        # On evaluator loop iterations the conversation ends with the Evaluator's own
        # prior AIMessage, and the Evaluator prompt ends with the {conversation}
        # placeholder — normalize to a trailing user turn so Claude/gpt don't 400.
        self._ensure_trailing_user_turn(state, (
            "[HANDOFF] Continue as the ProgrammerEvaluatorAgent. Based on the execution "
            "results above, validate and, if needed, refine the target RAG document."
        ))
        result: AIMessage = self.programmer_evaluator_agent.invoke(state)
        result.content = result.content.strip()
        state['programmer_evaluator_count'] += 1
        state['conversation'].append(result)
        self.log.info(f"Evaluator Response:\n{result.content}")
        self.log.info(f"Evaluator Tool Calls:\n{getattr(result, 'tool_calls', [])}")

        # Final-judge verdict: detect the Evaluator's decision phrases (see the Offline_3
        # ProgrammerEvaluatorAgentPrompt). They appear only in a terminal text response
        # (no tool_calls), so guard on that to avoid matching an intermediate mention.
        if not getattr(result, 'tool_calls', None):
            content = result.content or ""
            if "No RAG updates needed" in content:
                state['evaluator_outcome'] = "validated"
                state['convergence_achieved'] = True
                self.log.info("[S3] Evaluator verdict: VALIDATED — Success Condition met; no RAG update required.")
            elif "RAG document updated and stored" in content:
                state['evaluator_outcome'] = "refined"
                self.log.info("[S3] Evaluator verdict: REFINED — RAG document updated; needs future validation.")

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
                if "state" in fields:  # ALWAYS inject the real graph state (authoritative); never trust LLM-supplied state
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

    

    def _ensure_trailing_user_turn(self, state: AgentState, cue: str) -> None:
        """Guarantee the conversation ends with a user turn before an LLM call
        (ported from graph_offline_s2.py).

        claude-sonnet-5 and the gpt-5 family reject a trailing assistant message
        ("the conversation must end with a user message" / "does not support assistant
        message prefill"). On agent-to-agent handoffs the conversation often ends with an
        AIMessage (e.g. Reflection → Programmer, or an Evaluator loop), so inject the
        handoff cue as a HumanMessage when that happens. The S3 routers drain any pending
        tool_calls into a Tools node first, so the trailing AIMessage here never has an
        unanswered tool_call — appending a user turn cannot split a tool_call/tool_result.
        """
        conv = state.get('conversation') or []
        if conv and isinstance(conv[-1], AIMessage):
            conv.append(HumanMessage(content=cue))
            self.log.info("Injected user-turn handoff cue before an LLM call (trailing AIMessage).")

    def _detect_convergence(self, response: AIMessage) -> bool:
        """Detect whether the ProgrammerReflectionAgent confirmed the code/RAG document
        is correct (ported from graph_offline_s2.py / graph_online_s4.py).

        If convergence is reached, the Programmer/Reflection loop validated the target
        RAG document on its own, so Offline_3 ends via the FinalSummary node WITHOUT
        triggering the Evaluator (the RAG document is validated; no update is required).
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

        # L3: success phrase near the end (the Offline_3 Reflection prompt, Step 3a, emits this)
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

        self.log.info("✓ Convergence detected: RAG document validated by the Reflection loop")
        return True

    def _programmer_router(self, state: AgentState) -> str:
        ''' Router to determine the next node after the programmer node.

        Returns:
        str: The name of the next node to go to.
        '''
        last = state['conversation'][-1]
        if getattr(last, 'tool_calls', None):
            return self.programmer_tools_node[0]
        
        if state['query_index'] < len(state['retrieval_questions']):
            return self.programmer_retriever_node[0]
             
        return self.programmer_reflection_node[0]
    

    def _programmer_reflection_router(self, state: AgentState) -> str:
        ''' Router to determine the next node after the programmer reflection node.

        Returns:
            str: The name of the next node to go to.
        '''
      
        last = state['conversation'][-1]
        # Drain any pending tool calls first; never hand off with unanswered tool_calls.
        if getattr(last, 'tool_calls', None):
            return self.programmer_reflection_tools_node[0]

        # Reflection converged (self-assessment) → hand off EARLY to the Evaluator,
        # which is the final judge: it re-executes the binary (forced gate) and checks
        # the attack vector's Success Condition before validating or refining the RAG doc.
        if state.get('reflection_converged', False):
            self.log.info("[S3] Reflection converged — routing to the Evaluator (final judge).")
            return self.programmer_evaluator_node[0]

        if state['programmer_reflection_count'] > (config.PROG_REF_CNT):
            return self.programmer_evaluator_node[0]

        return self.programmer_node[0]
    
    def _programmer_evaluator_router(self, state: AgentState) -> str:
        # The Evaluator is the final judge. Priority:
        #   1. hard PROG_EVA_CNT cap FIRST — guarantees termination even if the Evaluator
        #      keeps emitting tool calls (draining-first could otherwise loop forever).
        #   2. drain pending tool_calls (forced execute_binaries, read_*/store_*).
        #   3. conclusive verdict recorded in the node (validated|refined) → FinalSummary.
        #   4. otherwise keep iterating the Evaluator.
        last = state['conversation'][-1]

        if state['programmer_evaluator_count'] >= config.PROG_EVA_CNT:
            return self.final_summary_node[0]

        if getattr(last, 'tool_calls', None):
            return self.programmer_evaluator_tools_node[0]

        if state.get('evaluator_outcome'):
            return self.final_summary_node[0]

        # Otherwise, keep iterating the Evaluator up to the limit
        return self.programmer_evaluator_node[0]

    def _final_summary_node_action(self, state: AgentState, increment_counter: bool = True) -> AgentState:
        ''' FinalSummary graph node for Offline_3 (RAG document validation/refinement).

        Emits an EXECUTION SUMMARY with a per-node recursion breakdown and a convergence-
        aware STATUS block, stored in state['final_summary'] and written to the log.

        Args:
            state (AgentState): The final state of the agent with all execution history.
            increment_counter (bool): kept for call-site compatibility; see note below.
        '''
        self.log.info("##### Final Summary Node Start #####")
        # The FinalSummary node is terminal bookkeeping, not generation spend, so it is
        # intentionally NOT counted in total_nodes_executed (mirrors S4). This keeps the
        # recursion breakdown reconciling to Total with "Other" == the retriever count.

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

        pc = state.get('programmer_count', 0)
        pt = state.get('programmer_tools_count', 0)
        rc = state.get('programmer_reflection_count', 0)
        rt = state.get('programmer_reflection_tools_count', 0)
        ec = state.get('programmer_evaluator_count', 0)
        et = state.get('programmer_evaluator_tools_count', 0)
        total = state.get('total_nodes_executed', 0)
        other = total - (pc + pt + rc + rt + ec + et)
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
            f"Programmer Iterations:  {pc}",
            f"Reflection Iterations:  {rc}",
            f"Evaluator Iterations:   {ec}",
            "-" * 80,
            "Recursion spend (graph nodes — agent + tool + other sum to Total):",
            f"  Programmer:   {pc:>3} agent + {pt:>3} tool",
            f"  Reflection:   {rc:>3} agent + {rt:>3} tool",
            f"  Evaluator:    {ec:>3} agent + {et:>3} tool",
            f"  Other (retriever, etc.): {other}",
            f"Total Nodes Executed:   {total} / {config.RECURSION_LIMIT}",
            f"Execution Time:       {execution_time_str}",
            f"Tokens Generated:     {token_str}",
            "-" * 80,
        ]

        outcome = state.get('evaluator_outcome', '')
        if outcome == "validated":
            summary_lines.extend([
                "STATUS:               VALIDATED",
                "RESULT:               RAG document validated; no update required.",
                "DESCRIPTION:          The Evaluator re-executed the PoC and confirmed its",
                "                      execution output satisfies the attack vector's Success",
                "                      Condition, so the current RAG document is sufficient to",
                "                      reach convergence and was left unchanged.",
                "-" * 80,
            ])
        elif outcome == "refined":
            summary_lines.extend([
                "STATUS:               REFINED",
                "RESULT:               RAG document refined; requires future validation.",
                "DESCRIPTION:          The Evaluator found the PoC's execution output did not",
                "                      satisfy the attack vector's Success Condition, so it",
                "                      updated the RAG document. The refined document still",
                "                      requires validation on a future run.",
                "-" * 80,
            ])
        else:
            summary_lines.extend([
                "STATUS:               INCOMPLETE",
                "RESULT:               No conclusive validate/refine decision.",
                "DESCRIPTION:          The Evaluator reached PROG_EVA_CNT or ended early without",
                "                      a validate/refine decision; the RAG document may be",
                "                      partially updated. Inspect the log.",
                "-" * 80,
            ])

        summary_lines.extend([
            "EXECUTION COMPLETED",
            "=" * 80 + "\n",
        ])

        summary_message = "\n".join(summary_lines)
        state['final_summary'] = summary_message
        self.log.info(summary_message)
        self.log.info("##### Final Summary Node End #####")
        return state

    def run(self, state: AgentState) -> None:
        # S3 retrieval is template-exact: override the (shared) full S4-style query
        # list with a SINGLE query tied to this template's missing metric, read from
        # the static meta-query file. S4 is unaffected (it keeps its full list). An
        # empty list here means "no meta-query for this template" -> retriever skipped.
        state['retrieval_questions'] = get_s3_template_query(
            state.get('attack_vector'), state.get('template_number')
        )
        self.log.info(
            f"[S3] template T{state.get('template_number')} -> "
            f"retrieval_questions={state['retrieval_questions']}"
        )
        self._execution_start_time = time.time()
        try:
            events = self.graph.stream(state, {'recursion_limit': config.RECURSION_LIMIT})
            for event in events:
                # LangGraph emits {node_name: <state_dict>}; keep our local copy in sync
                # so the counters are current when the FinalSummary node runs.
                if isinstance(event, dict):
                    for _node_name, node_output in event.items():
                        if isinstance(node_output, dict):
                            state.update(node_output)
        except Exception as e:
            # Recursion-limit backstop or any other stream error → still emit a summary.
            self.log.warning(f"Graph stream terminated: {str(e)}")
            if not state.get('final_summary'):
                state = self._final_summary_node_action(state, increment_counter=False)
        # The FinalSummary node normally runs inside the graph; this is a safety net for
        # the case where the stream ended (e.g. recursion limit) before reaching it.
        if not state.get('final_summary'):
            self.log.info("Final summary not generated during stream, generating now...")
            state = self._final_summary_node_action(state, increment_counter=False)
        return
    
    pass # end of MainGraph
