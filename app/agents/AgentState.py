# Built-in imports
from typing_extensions import TypedDict

# Langchain imports
from langchain_core.messages import BaseMessage # type: ignore

# Local imports

class AgentState(TypedDict):
    attack_vector: str
    target_language: str
    target_file_extension: str
    victim_function: int
    template_number: int
    selected_model_key: str
    query_index: int
    conversation: list[BaseMessage]
    programmer_response: BaseMessage
    programmer_reflection_response: BaseMessage
    programmer_tool_response: list[tuple[str,str]]
    programmer_reflection_tool_response: list[tuple[str,str]]
    programmer_count: int
    programmer_reflection_count: int
    programmer_evaluator_count: int
    # Per-node-type recursion accounting (graph nodes, not LLM calls). Tool-node
    # counters + programmer_evaluator_node_count (every Evaluator node entry, incl.
    # the forced execute_binaries gate) let the summary show how RECURSION_LIMIT is
    # spent and reconcile exactly to total_nodes_executed.
    programmer_tools_count: int
    programmer_reflection_tools_count: int
    programmer_evaluator_tools_count: int
    programmer_evaluator_node_count: int
    programmer_retriever_count: int          # S4: Retriever node entries (counts toward RECURSION_LIMIT)
    programmer_source_code: str | None
    
    total_nodes_executed: int      # Total graph nodes executed during run
    retrieval_questions: list[str]
    retrieval_responses: list[tuple[str,str]]
    retrieval_status: bool
    awaiting_retrieval: bool                 # gate: Programmer must yield to Retriever
    retrieval_result_ready: bool             # gate: Programmer can resume


    eva_exec_done: bool            # has execute_binaries run at least once?
    eva_exec_output: str           # latest stdout/stderr from execute_binaries
    eva_decision: str | None       # "success" | "fail" (or None)
    
    convergence_achieved: bool     # True if Reflection Agent declares PoC is correct and satisfactory
    reflection_converged: bool     # S3: Reflection's self-assessment; routes EARLY to the Evaluator (not the final verdict)
    evaluator_outcome: str         # S3 Evaluator final verdict: "" | "validated" | "refined"
    final_summary: str             # Final summary message with success/incomplete status
    
    pass # end of AgentState
