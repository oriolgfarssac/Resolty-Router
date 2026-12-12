import json
import os
import re
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).parent
MODEL_ID = re.compile(r"^[a-zA-Z0-9._-]+/[a-zA-Z0-9._:-]+$")
PRICE_FIELDS = ("input", "output", "cache_read", "cache_write_5m", "cache_write_1h", "cache_write_30m", "cache_write_12h", "request")
UNAVAILABLE_MODELS = {
    "sourceful/riverflow-v2.5-fast": "The reviewed hosted API has no verified maximum billable output for the current 1K request.",
    "bytedance-seed/seedream-4.5": "The first-party API cannot reproduce the current 1K request. The minimum output is 3,686,400 pixels.",
}


@dataclass(frozen=True)
class Provider:
    url: str
    key_env: str
    adapter: str = "compatible"
    cap_field: str = "max_tokens"
    stream_usage: bool = False
    trial_only: bool = False


PROVIDERS = {
    "openai": Provider("https://api.openai.com/v1/chat/completions", "OPENAI_API_KEY",
                       cap_field="max_completion_tokens", stream_usage=True),
    "groq": Provider("https://api.groq.com/openai/v1/chat/completions", "GROQ_API_KEY",
                     cap_field="max_completion_tokens"),
    "anthropic": Provider("https://api.anthropic.com/v1/messages", "ANTHROPIC_API_KEY", "anthropic"),
    "google": Provider("https://generativelanguage.googleapis.com/v1beta/models", "GEMINI_API_KEY", "google"),
    "mistral": Provider("https://api.mistral.ai/v1/chat/completions", "MISTRAL_API_KEY"),
    "deepseek": Provider("https://api.deepseek.com/chat/completions", "DEEPSEEK_API_KEY", stream_usage=True),
    "xai": Provider("https://api.x.ai/v1/chat/completions", "XAI_API_KEY"),
    "cloudflare": Provider("https://api.cloudflare.com/client/v4/accounts/{account}/ai/v1/chat/completions",
                           "CLOUDFLARE_API_TOKEN"),
    "nvidia": Provider("https://integrate.api.nvidia.com/v1/chat/completions", "NVIDIA_API_KEY", trial_only=True),
    "deepinfra": Provider("https://api.deepinfra.com/v1/openai/chat/completions", "DEEPINFRA_API_KEY"),
    "together": Provider("https://api.together.ai/v1/chat/completions", "TOGETHER_API_KEY"),
    "alibaba": Provider("https://{workspace}.us-east-1.maas.aliyuncs.com/compatible-mode/v1/chat/completions",
                        "DASHSCOPE_API_KEY", stream_usage=True),
    "openrouter": Provider("https://openrouter.ai/api/v1/chat/completions", "OPENROUTER_API_KEY"),
}


def money(value):
    if not isinstance(value, (str, int, Decimal)) or isinstance(value, bool):
        raise ValueError("Expected a decimal string or integer")
    amount = Decimal(value)
    if not amount.is_finite() or amount < 0 or amount > 1_000_000_000:
        raise ValueError("Invalid monetary amount")
    if amount and amount.as_tuple().exponent < -24:
        raise ValueError("Monetary precision exceeds 24 decimal places")
    return amount


@dataclass(frozen=True)
class Model:
    id: str
    provider: str
    native: str
    name: str
    context: int
    max_output: int
    capabilities: list[str]
    tier: str
    enabled: bool
    pricing: dict
    source: str
    updated: str
    version: str
    endpoint: str | None = None
    rpm: int | None = None
    daily: int | None = None
    max_input: int | None = None
    thinking_bound: int = 0
    retires_at: str | None = None
    creator: str | None = None

    @property
    def model_creator(self):
        return self.creator or self.id.split("/", 1)[0]

    @property
    def routing_allowed(self):
        if self.tier == "paid":
            return self.provider != "openrouter"
        return (self.tier == "free" and self.provider == "openrouter" and self.native.endswith(":free")
                and bool(self.pricing.get("base"))
                and all(not rate for name, rates in self.pricing.items()
                        if name in {"base", "long", "off_peak", "future"} for rate in rates.values()))

    @property
    def artifact_support(self):
        return self.tier == "paid" and (
            self.provider in {"anthropic", "google", "mistral", "deepseek", "alibaba"}
            or self.provider == "openai" and self.native in {"gpt-6.2-sol", "gpt-6.2-astra"}
            or self.provider == "groq" and self.native == "openai/gpt-oss-20b"
        )

    def catalog_entry(self, rates):
        from pricing import MILLION

        parameters = ["max_tokens", "usage"]
        if self.accepts_sampling:
            parameters += ["temperature", "top_p"]
        return {
            "id": self.id, "name": self.name, "context_length": self.context,
            "architecture": {
                "modality": "text+image->text" if "image" in self.capabilities else "text->text",
                "input_modalities": [kind for kind in ("text", "image", "pdf") if kind in self.capabilities],
                "output_modalities": ["text"],
            },
            "top_provider": {
                "context_length": self.context, "max_completion_tokens": self.max_output,
            },
            "max_input_tokens": self.max_input or self.context,
            "supported_parameters": parameters,
            "pricing": {
                "prompt": str(rates["input"] / MILLION),
                "completion": str(rates["output"] / MILLION),
                "request": str(rates["request"]),
                "input_cache_read": str(rates["cache_read"] / MILLION),
                "input_cache_write": str(rates["cache_write_5m"] / MILLION),
                "input_cache_write_1h": str(rates["cache_write_1h"] / MILLION),
            },
            "provider": self.provider, "model_creator": self.model_creator, "tier": self.tier, "pricing_source": self.source,
            "pricing_version": self.version, "pricing_updated": self.updated,
            "capabilities": {
                "tool_calling": self.artifact_support,
                "document_generation": self.artifact_support,
                "spreadsheet_generation": self.artifact_support,
                "charts": self.artifact_support,
                "structured_output": False,
                "web_search": False,
                "image_generation": False,
                "image_editing": False,
                "multimodal_input": "image" in self.capabilities or "pdf" in self.capabilities,
            },
        }

    @property
    def accepts_sampling(self):
        return (self.provider not in {"openai", "deepseek", "anthropic", "google"}
                or self.native.startswith("gpt-4o"))


def _validate_rates(rates):
    if not {"input", "output"} <= rates.keys() or rates.keys() - set(PRICE_FIELDS):
        raise ValueError("Invalid pricing fields")
    return {field: money(rate) for field, rate in rates.items()}


def load_models(path):
    models = {}
    for entry in json.loads(Path(path).read_text(encoding="utf-8")):
        model = Model(**entry)
        if not MODEL_ID.fullmatch(model.id) or model.id in models or model.provider not in PROVIDERS:
            raise ValueError(f"Invalid model registry entry {model.id}")
        if (not 0 < model.max_output <= model.context or model.tier not in {"free", "paid"}
                or (model.max_input is not None and not 0 < model.max_input <= model.context)
                or model.thinking_bound < 0):
            raise ValueError(f"Invalid limits or tier for {model.id}")
        if not re.fullmatch(r"[@a-zA-Z0-9_./:-]+", model.native) or model.native.startswith("/") or ".." in model.native:
            raise ValueError(f"Invalid native model ID for {model.id}")
        if (model.tier == "free" and model.provider == "openrouter" and
                not model.native.endswith(":free")):
            raise ValueError("Free OpenRouter entries must name explicit free variants")
        if model.tier == "paid" and model.provider == "openrouter":
            raise ValueError("Paid OpenRouter routes are prohibited")
        if model.enabled or model.pricing:
            model.pricing["base"] = _validate_rates(model.pricing["base"])
            for variant in ("long", "off_peak", "future"):
                if variant in model.pricing:
                    model.pricing[variant] = _validate_rates(model.pricing[variant])
            if model.tier == "paid" and (
                not model.pricing["base"]["input"] or not model.pricing["base"]["output"]
            ):
                raise ValueError(f"Paid model {model.id} requires verified input and output pricing")
            if model.tier == "free" and any(model.pricing["base"].values()):
                raise ValueError(f"Free model {model.id} cannot carry paid pricing")
            if model.tier == "free" and model.provider == "openrouter" and not model.routing_allowed:
                raise ValueError("OpenRouter free models require zero pricing in every configured variant")
        models[model.id] = model
    return models


def env_json(name, default):
    return json.loads(os.getenv(name, default))


class Settings:
    def __init__(self):
        self.production = os.getenv("GATEWAY_ENV", "development") == "production"
        self.token = os.getenv("GATEWAY_API_TOKEN", "")
        self.ops_token = os.getenv("GATEWAY_OPS_TOKEN", "")
        self.signing_key = os.getenv("GATEWAY_SIGNING_KEY") or self.token
        processor_policy = os.getenv("GATEWAY_REQUIRE_PROCESSOR_AUTHORIZATION", "true" if self.production else "false")
        if processor_policy not in {"true", "false"}:
            raise ValueError("Set GATEWAY_REQUIRE_PROCESSOR_AUTHORIZATION to true or false")
        self.require_processor = processor_policy == "true"
        if self.ops_token and (len(self.ops_token) < 32 or self.ops_token == self.token):
            raise ValueError("Set a separate operations token of at least 32 characters")
        self.supabase_url = os.getenv("SUPABASE_URL", "").rstrip("/")
        self.supabase_key = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "")
        if bool(self.supabase_url) != bool(self.supabase_key):
            raise ValueError("Set both Supabase ledger variables")
        if self.production and (len(self.token) < 32 or not self.supabase_url.startswith("https://")):
            raise ValueError("Production requires a strong gateway token and a durable HTTPS ledger")
        if self.production and len(self.signing_key) < 32:
            raise ValueError("Production requires a strong gateway signing key")
        self.keys = {name: os.getenv(provider.key_env) for name, provider in PROVIDERS.items()}
        self.cloudflare_account = os.getenv("CLOUDFLARE_ACCOUNT_ID", "")
        self.dashscope_workspace = os.getenv("DASHSCOPE_WORKSPACE_ID", "")
        self.approved_free = set(env_json("GATEWAY_APPROVED_FREE_MODELS", "[]"))
        self.free_plan_providers = set(env_json("GATEWAY_FREE_PLAN_PROVIDERS", "[]"))
        self.enabled_models = set(env_json("GATEWAY_ENABLE_MODELS", "[]"))
        self.shared_search_durable = bool(self.supabase_url) or not os.getenv("VERCEL")
        self.shared_search_key = os.getenv("DEEPSEEK_SEARCH_API_KEY", "")
        self.shared_fetch_hosts = set(env_json("GATEWAY_SHARED_FETCH_HOSTS", "[]"))
        self.shared_search_models = set(env_json("GATEWAY_SHARED_SEARCH_MODELS", "[]"))
        self.shared_search_budget = money(os.getenv("GATEWAY_SHARED_SEARCH_MAX_USD", "0.015"))
        if not Decimal("0.00075") <= self.shared_search_budget <= Decimal("0.075"):
            raise ValueError("Shared search budget must be between 0.00075 and 0.075 USD")
        self.native_search_models = set(env_json("GATEWAY_NATIVE_SEARCH_MODELS", "[]"))
        self.disabled_models = set(env_json("GATEWAY_DISABLE_MODELS", "[]"))
        self.monthly_limits = {
            provider: money(value) for provider, value in env_json("GATEWAY_MONTHLY_LIMITS_USD", "{}").items()
        }
        self.low_balances = {
            provider: money(value) for provider, value in env_json("GATEWAY_LOW_BALANCES_USD", "{}").items()
        }
        self.openrouter_management_key = os.getenv("OPENROUTER_MANAGEMENT_KEY")
        self.openai_admin_key = os.getenv("OPENAI_ADMIN_KEY")
        self.anthropic_analytics_key = os.getenv("ANTHROPIC_ANALYTICS_KEY")
        self.xai_management_key = os.getenv("XAI_MANAGEMENT_KEY")
        self.xai_team = os.getenv("XAI_TEAM_ID", "")
        self.deepseek_holidays = set(env_json("DEEPSEEK_UTC_HOLIDAYS", "[]"))
        self.deepseek_calendar_through = os.getenv("DEEPSEEK_CALENDAR_THROUGH")
        self.models = load_models(os.getenv("GATEWAY_MODELS_FILE", ROOT / "models.json"))
        self.rpm = int(os.getenv("GATEWAY_REQUESTS_PER_MINUTE", "120"))
        self.timeout = float(os.getenv("GATEWAY_TIMEOUT_SECONDS", "120"))
        self.max_body_bytes = int(os.getenv("GATEWAY_MAX_BODY_BYTES", "2097152"))
        if self.rpm < 1 or not 0 < self.timeout <= 900 or self.max_body_bytes < 1024:
            raise ValueError("Invalid gateway limits")

    def usable(self, model, now):
        return self.configuration_status(model, now) == "configured"

    def configuration_status(self, model, now):
        if not model.routing_allowed:
            return "route_policy_blocked"
        if model.retires_at and now.date().isoformat() >= model.retires_at:
            return "model_deprecated"
        if model.id in self.disabled_models or not (model.enabled or model.id in self.enabled_models):
            return "model_disabled"
        if not model.pricing or not self.keys[model.provider]:
            return "credential_missing" if not self.keys[model.provider] else "pricing_unavailable"
        if model.provider == "cloudflare" and not re.fullmatch(r"[0-9a-fA-F]{32}", self.cloudflare_account):
            return "configuration_incomplete"
        if model.provider == "alibaba" and not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", self.dashscope_workspace):
            return "configuration_incomplete"
        if self.production and PROVIDERS[model.provider].trial_only:
            return "model_disabled"
        if model.tier == "free":
            if self.production and model.id not in self.approved_free:
                return "model_disabled"
        elif model.provider in self.free_plan_providers:
            return "model_disabled"
        return "configured"

