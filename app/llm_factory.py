# llm_factory.py
import os
from langchain_openai import ChatOpenAI         # type: ignore
from app_config import config

def build_chat_llm(name: str, registry: dict):
    spec = registry[name]
    provider = spec["provider"].lower()
    model = spec["model"]
    args = spec.get("args", {})

    temperature = args.get("temperature")
    max_tokens = args.get("max_tokens", None)
    extra_body = args.get("extra_body")


    if provider == "openai":
        api_key  = args.get("api_key")  or os.getenv("OPENAI_API_KEY")
        base_url = args.get("base_url") or os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
        # Attach the OpenAI safety identifier to every OpenAI chat request body.
        # Gated to the openai branch so it is NEVER sent to other providers (which
        # route through the same OpenAI-compatible client and could reject it).
        # Merged so a model-specific extra_body (if any) is preserved.
        sid = config.OPENAI_SAFETY_IDENTIFIER
        if sid:
            extra_body = {**(extra_body or {}), "safety_identifier": sid}

    elif provider == "together":
        api_key  = args.get("api_key")  or os.getenv("TOGETHER_API_KEY")
        base_url = args.get("base_url") or os.getenv("TOGETHER_BASE_URL", "https://api.together.xyz/v1")

    elif provider == "anthropic":
        api_key  = args.get("api_key")  or os.getenv("ANTHROPIC_API_KEY")
        base_url = args.get("base_url") or os.getenv("ANTHROPIC_BASE_URL", "https://api.anthropic.com/v1")

    else:
        raise RuntimeError(f"Unknown provider '{provider}' for model '{name}'.")
    
    if not api_key:
        raise RuntimeError(f"Missing API key for provider '{provider}'")
    
    kwargs = dict(model=model, api_key=api_key, base_url=base_url)
    if temperature is not None:
        kwargs["temperature"] = temperature
    if max_tokens is not None:
        kwargs["max_tokens"] = max_tokens
    if extra_body is not None:
        kwargs["extra_body"] = extra_body
    return ChatOpenAI(**kwargs)

