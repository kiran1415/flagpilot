import os
from dataclasses import dataclass, field


@dataclass
class ModelReply:
    content: str
    calls: list[dict] = field(default_factory=list)
    tokens: int | None = None
    cost: float | None = None


class Model:
    def __init__(self, config, key):
        if not key:
            raise ValueError("A user-provided LLM API key is required.")
        self.config = config
        self._key = key

    async def complete(self, messages, definitions):
        # Import lazily: local config and provider discovery do not need LiteLLM.
        os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
        os.environ["LITELLM_LOG"] = "ERROR"
        import litellm

        litellm.suppress_debug_info = True
        litellm.turn_off_message_logging = True
        litellm.log_raw_request_response = False
        options = {"api_base": self.config.api_base} if self.config.api_base else {}
        response = await litellm.acompletion(
            model=self.config.model_id,
            messages=messages,
            tools=definitions,
            tool_choice="auto",
            api_key=self._key,
            timeout=self.config.timeout,
            num_retries=0,
            **options,
        )
        message = response.choices[0].message
        calls = [
            {
                "id": c.id,
                "type": "function",
                "function": {
                    "name": c.function.name,
                    "arguments": c.function.arguments,
                },
            }
            for c in message.tool_calls or []
        ]
        try:
            cost = litellm.completion_cost(completion_response=response)
        except Exception:
            cost = None
        return ModelReply(
            message.content or "",
            calls,
            getattr(getattr(response, "usage", None), "total_tokens", None),
            cost,
        )
