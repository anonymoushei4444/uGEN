# tools/ground_truth_retriever.py
# compatible with graph_wo_rag_w_evaluator
import os
import logging
import re
import uuid
from typing import Dict, Any, Optional, Tuple

# Langchain imports
from langchain.tools import tool # type: ignore
from pydantic import BaseModel, Field # type: ignore

# Local imports
from tools.file_ops import do_in_workdir, read_file, write_file
from app_config import get_logger, config

# Get UNAME from environment, default to 'anonymous' for backward compatibility
UNAME = os.getenv('UNAME', 'anonymous')
HOME_DIR = f"/home/{UNAME}"

log = get_logger(__name__)

class StoreContent(BaseModel):
    """
    Search for a source file in the directory that matches the attack vector name and target file extension.

    Args:
        file_path: str = Field(description="the path of the file to be saved including file name")
        file_contents: str = Field(description="the contents of the file")
        state: (optional) runtime state with 'selected_model_key' and 'template_number'.

    Returns:
        Optional[str]: The full file path if found, otherwise None.
    """
    file_path: str = Field(description="the path of the file to be saved")
    file_contents: str = Field(description="the contents of the file")
    state: Dict[str, Any] = Field(default_factory=dict)
    pass # end of StoreContent

def _family_base(state: Dict[str, Any]) -> Optional[str]:
    """
    Map the selected model key to its RAG family base folder name
    ("RAG_Dir_Claude" / "RAG_Dir_GPT" / "RAG_Dir_Qwen3"), or None if the key
    is unrecognized. The draft store appends "_Draft" to this base; the
    original (S3/S4) store uses this base as-is.
    """
    selected_model_key = (
        state.get("selected_model_key")
        or getattr(config, "SELECTED_MODEL_KEY", None)
        or os.getenv("SELECTED_MODEL_KEY")
    )
    key = str(selected_model_key).lower()

    if ("claude" in key) or ("anthropic" in key):
        return "RAG_Dir_Claude"
    elif ("gpt" in key) or ("openai" in key):
        return "RAG_Dir_GPT"
    elif ("qwen" in key) or ("together" in key):
        # "qwen" (not "qwen3-coder") so every Qwen model key maps to the Qwen3 RAG store,
        # e.g. both "Qwen3-Coder" and "Qwen3.5-9B".
        return "RAG_Dir_Qwen3"
    else:
        log.error(f"[_family_base] Unknown model key '{selected_model_key}'.")
        return None

def _resolve_rag_dir(state: Dict[str, Any]) -> str:
    base = _family_base(state)
    attack_vector = state.get("attack_vector")

    if base is None:
        base_dir = f"{HOME_DIR}/workdir/"
    else:
        base_dir = f"{HOME_DIR}/workdir/{base}_Draft/{attack_vector}"

    # Template number
    tn = state.get("template_number", getattr(config, "TEMPLATE_NUMBER", 1))

    return os.path.join(base_dir, f"T{tn}")

def _resolve_original_rag_file(state: Dict[str, Any]) -> Optional[str]:
    """
    Resolve the fixed-name copy inside the ORIGINAL (non-draft) RAG dir that
    S3/S4 read from:  ~/workdir/RAG_Dir_<Family>/<Attack>/T<tn>_RAG_Document.txt
    Returns None when the model family is unknown (skip the second copy).
    """
    base = _family_base(state)
    if base is None:
        return None

    attack_vector = (
        state.get("attack_vector")
        or getattr(config, "ATTACK_VECTORS", None)
    )
    tn = state.get("template_number", getattr(config, "TEMPLATE_NUMBER", 1))

    original_dir = f"{HOME_DIR}/workdir/{base}/{attack_vector}"
    return os.path.join(original_dir, f"T{tn}_RAG_Document.txt")

def _safe_filename(name: str) -> str:
    # Keep letters, numbers, _, -, ., spaces; turn others into '_', then collapse spaces
    name = re.sub(r"[^\w\-. ]+", "_", name)
    name = re.sub(r"\s+", "_", name).strip("._")
    return name or "untitled"

@tool("store_content", args_schema=StoreContent, return_direct=True)
def store_content(file_path: str, file_contents: str, state: Dict[str, Any] = {}) -> dict[str, str]:
    """
     Store the document
     args: 
        file_path: str = Field(description="the name of the file to be saved")
        file_contents: str = Field(description="the path of the file to be saved including file name")
    """

    rag_dir = _resolve_rag_dir(state)
    # --- make filename unique ---
    base = os.path.basename(file_path)
    base = _safe_filename(base)
    stem, ext = os.path.splitext(base)

    # short UID to guarantee uniqueness even within the same second
    # ts   = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    run_uid = getattr(config, "UUID", "")  # set in app.py: config.UUID = uuid4().hex
    unique_name = f"{stem}_{run_uid}{ext}"


    rag_file = os.path.join(rag_dir, unique_name)

   

    # Ensure the directory exists
    os.makedirs(rag_dir, mode=0o755, exist_ok=True)
    log.info(f"[store_content] Saving content to {rag_file}")
    log.debug(f"[store_content] New Content:\n{file_contents}")
    
    
    try:
        with open(rag_file, 'w', encoding='utf-8') as f:
            f.write(file_contents)
        log.info(f"[+] File overwritten at: {rag_file}")

    except PermissionError as e:
        log.error(f"Permission denied: {e}")
        return {"error": "Permission denied while writing to file."}

    except Exception as e:
        log.error(f"Error saving file: {e}")
        return {"error": f"Failed to save file: {str(e)}"}

    # --- Second copy: mirror into the ORIGINAL (non-draft) RAG dir used by S3/S4 ---
    # Same content, but a fixed name "T<tn>_RAG_Document.txt" directly under
    # RAG_Dir_<Family>/<Attack>/ (no T<tn>/ subdir, no UUID). This is OVERWRITTEN
    # on every Offline_2 run for a given (model, attack, template) — intended, so
    # the latest synthesized doc is promoted automatically (removing the old manual
    # draft->original transfer). Offline_3 wipes/rebuilds the dir's .chroma_db next,
    # so staleness of the cached index is handled downstream.
    original_file = _resolve_original_rag_file(state)
    if original_file is None:
        log.warning(
            "[store_content] Model family unresolved; skipped the original-dir copy. "
            f"Draft saved at {rag_file}"
        )
        return {
            "status": "success",
            "message": f"File updated at {rag_file} (original-dir copy skipped: unknown model family)",
        }

    try:
        os.makedirs(os.path.dirname(original_file), mode=0o755, exist_ok=True)
        with open(original_file, 'w', encoding='utf-8') as f:
            f.write(file_contents)
        log.info(f"[+] Original-dir copy written at: {original_file}")
        return {
            "status": "success",
            "message": f"File updated at {rag_file} and mirrored to {original_file}",
        }

    except Exception as e:
        # Draft already saved; surface the mirror failure but don't fail the run.
        log.error(f"[store_content] Draft saved, but original-dir copy failed: {e}")
        return {
            "status": "success",
            "message": (
                f"File updated at {rag_file}, but the original-dir copy to "
                f"{original_file} FAILED: {str(e)}"
            ),
        }
    


@tool("save_missing_metrics", args_schema=StoreContent, return_direct=True)
def save_missing_metrics(file_path: str, file_contents: str, state: Dict[str, Any] = {}) -> None:
    """
     Save proof-of-concept code in the specified file.
    Args:
        file_path (str): The path of the file to save the code.
        file_contents (str): The contents of the code to be saved.
      """
    
    write_file(file_path, file_contents)



