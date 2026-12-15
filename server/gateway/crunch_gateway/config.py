import os
from dataclasses import dataclass, field
from pathlib import Path


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default)


@dataclass(frozen=True)
class Settings:
    vllm_url: str = field(default_factory=lambda: _env("VLLM_URL", "http://localhost:8000"))
    served_model: str = field(default_factory=lambda: _env("CRUNCH_SERVED_MODEL", "local-coder"))
    keys_file: Path = field(default_factory=lambda: Path(_env("CRUNCH_KEYS_FILE", "keys.yaml")))
    prompts_dir: Path = field(default_factory=lambda: Path(_env("CRUNCH_PROMPTS_DIR", "../../prompts")))
    cache_salt_secret: str = field(default_factory=lambda: _env("CRUNCH_CACHE_SALT_SECRET", ""))
    # Names this gateway's sandboxes, runtime volumes and orphan cleanup, so a second gateway (e.g. an evaluation
    # one) on the same Docker host never touches another's containers. Empty = the default instance.
    instance: str = field(default_factory=lambda: _env("CRUNCH_INSTANCE", ""))

    sandbox_image: str = field(default_factory=lambda: _env("CRUNCH_SANDBOX_IMAGE", "crunch-sandbox:latest"))
    sandbox_network: str = field(default_factory=lambda: _env("CRUNCH_SANDBOX_NETWORK", "crunch-sandbox"))
    sandbox_memory: str = field(default_factory=lambda: _env("CRUNCH_SANDBOX_MEMORY", "8g"))
    sandbox_cpus: float = field(default_factory=lambda: float(_env("CRUNCH_SANDBOX_CPUS", "4")))
    session_ttl_seconds: int = field(default_factory=lambda: int(_env("CRUNCH_SESSION_TTL_SECONDS", "7200")))
    max_upload_bytes: int = field(default_factory=lambda: int(_env("CRUNCH_MAX_UPLOAD_BYTES", str(200 * 1024 * 1024))))

    # Total requests in flight on the GPU across all users; match vLLM's --max-num-seqs.
    max_llm_concurrency: int = field(default_factory=lambda: int(_env("CRUNCH_MAX_LLM_CONCURRENCY", "8")))
    max_llm_concurrency_per_user: int = field(default_factory=lambda: int(_env("CRUNCH_MAX_LLM_CONCURRENCY_PER_USER", "2")))
    max_active_jobs_per_user: int = field(default_factory=lambda: int(_env("CRUNCH_MAX_ACTIVE_JOBS_PER_USER", "3")))

    temperature: float = field(default_factory=lambda: float(_env("CRUNCH_TEMPERATURE", "0.7")))
    top_p: float = field(default_factory=lambda: float(_env("CRUNCH_TOP_P", "0.8")))
    top_k: int = field(default_factory=lambda: int(_env("CRUNCH_TOP_K", "0")))  # 0 = server default
    # Passed to models that support it (Qwen4: xhigh|high|low|none). Empty = model default.
    reasoning_effort: str = field(default_factory=lambda: _env("CRUNCH_REASONING_EFFORT", ""))
    max_output_tokens: int = field(default_factory=lambda: int(_env("CRUNCH_MAX_OUTPUT_TOKENS", "16384")))
    # Older tool results are elided once the conversation passes this many prompt tokens.
    context_soft_limit: int = field(default_factory=lambda: int(_env("CRUNCH_CONTEXT_SOFT_LIMIT", "96000")))
    max_plan_steps: int = field(default_factory=lambda: int(_env("CRUNCH_MAX_PLAN_STEPS", "40")))
    max_code_steps: int = field(default_factory=lambda: int(_env("CRUNCH_MAX_CODE_STEPS", "150")))
    tool_output_chars: int = field(default_factory=lambda: int(_env("CRUNCH_TOOL_OUTPUT_CHARS", "24000")))
    # The planner's acceptance checks, run by the gateway when the model calls `finish`.
    check_timeout_seconds: int = field(default_factory=lambda: int(_env("CRUNCH_CHECK_TIMEOUT_SECONDS", "900")))
    check_output_chars: int = field(default_factory=lambda: int(_env("CRUNCH_CHECK_OUTPUT_CHARS", "3000")))

    # Metrics and tracing
    metrics_db: Path = field(default_factory=lambda: Path(_env("CRUNCH_METRICS_DB", "metrics.db")))
    price_in_per_mtok: float = field(default_factory=lambda: float(_env("CRUNCH_PRICE_IN_PER_MTOK", "5.0")))
    price_out_per_mtok: float = field(default_factory=lambda: float(_env("CRUNCH_PRICE_OUT_PER_MTOK", "25.0")))
    # Claude prompt-cache read price; local prefix-cache hits are priced at this instead of the input price.
    price_cache_read_per_mtok: float = field(
        default_factory=lambda: float(_env("CRUNCH_PRICE_CACHE_READ_PER_MTOK", "0.5")))
    # Claude prompt-cache write price; prices the orchestrator's (Claude's) own cache writes.
    price_cache_write_per_mtok: float = field(
        default_factory=lambda: float(_env("CRUNCH_PRICE_CACHE_WRITE_PER_MTOK", "6.25")))
    # What Claude alone would spend implementing an accepted change: base + per_line * changed lines, fitted by
    # `crunch benchmark` (docs/observability.md#net-savings). Both 0 = not calibrated; the report then falls back
    # to the legacy estimate (local tokens at Claude prices * counterfactual factor) and says so.
    avoided_base_usd: float = field(default_factory=lambda: float(_env("CRUNCH_AVOIDED_BASE_USD", "0")))
    avoided_usd_per_line: float = field(default_factory=lambda: float(_env("CRUNCH_AVOIDED_USD_PER_LINE", "0")))
    # Legacy: Claude-alone cost / local tokens priced at Claude rates. Only used while uncalibrated.
    counterfactual_factor: float = field(default_factory=lambda: float(_env("CRUNCH_COUNTERFACTUAL_FACTOR", "1.0")))
    # Monthly cost of the GPU server (amortised hardware + power + hosting), USD.
    infra_monthly_usd: float = field(default_factory=lambda: float(_env("CRUNCH_INFRA_MONTHLY_USD", "0")))

    @property
    def prices(self) -> "Prices":
        from .usage import Prices
        return Prices(self.price_in_per_mtok, self.price_out_per_mtok, self.price_cache_read_per_mtok,
                      self.price_cache_write_per_mtok, self.counterfactual_factor, self.infra_monthly_usd,
                      self.avoided_base_usd, self.avoided_usd_per_line)
    trace_output_chars: int = field(default_factory=lambda: int(_env("CRUNCH_TRACE_OUTPUT_CHARS", "4000")))
