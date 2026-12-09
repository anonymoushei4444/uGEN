# model_configs.py
import os

models = {
    "gpt-4o": {
        "provider": "openai",
        "model": "gpt-4o",
        "args": {
            "temperature": 0,
            "api_key": os.getenv("OPENAI_API_KEY"),
            "base_url": os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1"),
        }
    },
    "gpt-5.4": {
        "provider": "openai",
        "model": "gpt-5.4",
        "args": {
            # No 'temperature': gpt-5-family reasoning models reject the parameter.
            "api_key": os.getenv("OPENAI_API_KEY"),
            "base_url": os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1"),
        }
    },
    "claude-sonnet-4": {
        "provider": "anthropic",
        "model": "claude-sonnet-4-20250514",
        "args": {
            "temperature": 0,
            "api_key": os.getenv("ANTHROPIC_API_KEY"),
            "base_url": os.getenv("ANTHROPIC_BASE_URL", "https://api.anthropic.com/v1"),
        }
    },
    "claude-sonnet-5": {
        "provider": "anthropic",
        "model": "claude-sonnet-5",
        "args": {
            "api_key": os.getenv("ANTHROPIC_API_KEY"),
            "base_url": os.getenv("ANTHROPIC_BASE_URL", "https://api.anthropic.com/v1"),
            "extra_body": {"thinking": {"type": "disabled"}}
        }
    },
    "Qwen3-Coder": {
        "provider": "together",
        "model": "Qwen/Qwen3-Coder-480B-A35B-Instruct-FP8",  # use your exact Together model id
        "args": {
            "temperature": 0,
            "api_key": os.getenv("TOGETHER_API_KEY"),
            "base_url": os.getenv("TOGETHER_BASE_URL", "https://api.together.xyz/v1"),
            # "max_tokens": 32000,
            "thinking": {
                "type": "enabled",
            }
        }
    },

    "Qwen3.5-9B": {
        "provider": "together",
        "model": "Qwen/Qwen3.5-9B",
        "args": {
            "temperature": 0,
            "api_key": os.getenv("TOGETHER_API_KEY"),
            "base_url": os.getenv("TOGETHER_BASE_URL", "https://api.together.xyz/v1"),
            "max_tokens": 8000,
            "extra_body": {
                "chat_template_kwargs": {"enable_thinking": False}
            },
        }
    }
}
