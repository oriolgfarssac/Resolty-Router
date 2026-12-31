import base64
import binascii
import json
import os
import re
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit

from auto import profiles as auto_profiles

ROOT = Path(__file__).parent
MODEL_ID = re.compile(r"^[a-zA-Z0-9._-]+/[a-zA-Z0-9._:-]+$")
PRICE_FIELDS = ("input", "output", "cache_read", "cache_write_5m", "cache_write_1h", "cache_write_30m", "cache_write_12h", "request", "search", "container",
                "image_text_input", "image_input", "image_output", "image_text_output")
# The image model's per-million-token rates, billed from the provider's reported image usage. Google's image
# model also writes text, at `image_text_output`; OpenAI's image tool writes none.
IMAGE_PRICE_FIELDS = ("image_text_input", "image_input", "image_output")
MODEL_OWNERS = {"openai": "openai", "anthropic": "anthropic", "google": "google", "deepseek": "alibaba", "mistralai": "mistral",
                "x-ai": "xai", "qwen": "alibaba", "moonshotai": "alibaba", "z-ai": "alibaba"}
UNAVAILABLE_MODELS = {
    "openai/gpt-oss-20b": "No approved direct provider route is configured.",
    "deepseek/deepseek-v4-flash": "No approved direct provider route is configured.",
    "deepseek/deepseek-v4-pro-0813": "No approved direct provider route is configured.",
    "meta-llama/llama-4-scout": "No approved direct provider route is configured.",
    "groq/gpt-oss-20b:free": "No approved direct provider route is configured.",
    "cloudflare/gpt-oss-20b:free": "No approved direct provider route is configured.",
    "nvidia/llama-3.1-8b-instruct:free": "No approved direct provider route is configured.",
    "google/gemma-4-26b-a4b-it:free": "No approved direct provider route is configured.",
    "baidu/ernie-5.5-flash-preview:free": "No approved direct provider route is configured.",
    "nvidia/nemotron-3.5-lightning:free": "No approved direct provider route is configured.",
    "nvidia/nemotron-3.5-super-vl:free": "No approved direct provider route is configured.",

    "sourceful/riverflow-v2.5-fast": "The reviewed hosted API has no verified maximum billable output for the current 1K request.",
    "bytedance-seed/seedream-4.5": "The first-party API cannot reproduce the current 1K request. The minimum output is 3,686,400 pixels.",
}


@dataclass(frozen=True)
class Provider:
    name: str
    url: str
    key_env: str
    adapter: str = "compatible"
    cap_field: str = "max_tokens"
    stream_usage: bool = False


# Display names are served in the catalog so the App can render providers without its own list.
PROVIDERS = {
    "openai": Provider("OpenAI", "https://api.openai.com/v1/responses", "OPENAI_API_KEY", "responses"),
    "anthropic": Provider("Anthropic", "https://api.anthropic.com/v1/messages", "ANTHROPIC_API_KEY", "anthropic"),
    "google": Provider("Google", "https://generativelanguage.googleapis.com/v1beta/models", "GEMINI_API_KEY", "google"),
    "deepseek": Provider("DeepSeek", "https://api.deepseek.com/chat/completions", "DEEPSEEK_API_KEY", stream_usage=True),
    "xai": Provider("xAI", "https://api.x.ai/v1/chat/completions", "XAI_API_KEY"),
    # Mistral's La Plateforme. Usage arrives in the final stream chunk without stream_options.
    "mistral": Provider("Mistral AI", "https://api.mistral.ai/v1/chat/completions", "MISTRAL_API_KEY"),
    # A Frankfurt workspace with the Global deployment scope: inference may run outside the EU.
    "alibaba": Provider("Alibaba Cloud", "https://{workspace}.eu-central-1.maas.aliyuncs.com/compatible-mode/v1/chat/completions",
                        "DASHSCOPE_API_KEY", "alibaba", stream_usage=True),
    # Resolty's own GPU server (llama.cpp, OpenAI-compatible), reached through an authenticated tunnel. Its URL is
    # LOCAL_LLM_URL; it serves only free models, so nothing it runs is ever charged.
    "resolty": Provider("Resolty Local", "", "LOCAL_LLM_API_KEY", "local", stream_usage=True),
}
# Providers that run on Resolty-owned hardware. Only these may serve free-tier models.
LOCAL_PROVIDERS = {"resolty"}
# Providers allowed to process requests that carry Google user data (Calendar or Gmail content read through an
# integration, in the message or anywhere earlier in its conversation). Google's API Services User Data Policy forbids
# sending that data to a service that uses it to train generalized models. Listed only where the provider's API terms
# exclude API content from training by default and Resolty's account has no opt-in, checked 2026-12-31 (App repository,
# docs/google-verification/providers.md). Gemini and Mistral are left out until the paid tier and training opt-out of
# Resolty's accounts are confirmed; GATEWAY_GOOGLE_DATA_PROVIDERS (a JSON list) replaces this list once they are.
GOOGLE_DATA_PROVIDERS = frozenset({"openai", "anthropic", "resolty"})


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
    rpm: int | None = None
    daily: int | None = None
    max_input: int | None = None
    thinking_bound: int = 0
    # Thinking depth sent to Alibaba and Mistral ("low", "medium", "high"; Mistral also takes "none"): fast models
    # think less before they answer.
    reasoning_effort: str | None = None
    retires_at: str | None = None
    # A provider preview (early release that can change or be withdrawn at short notice): manual selection only,
    # never chosen by Auto.
    preview: bool = False
    creator: str | None = None
    description: str = ""
    # Auto mode quality profile and classifier role (auto/profiles.py); None keeps the model out of Auto.
    auto: dict | None = None
    # Thinking set for each reply without losing the prompt cache: {"via": ..., "levels": {Resolty effort: native}}.
    # "anthropic_message" adds a per-message effort (Claude models with per-message effort); "openai_update" adds a
    # configuration_update item (GPT-6 and later). Only values the provider's model page lists belong in "levels".
    # None keeps the provider's default for every reply.
    effort_control: dict | None = None

    def native_effort(self, effort):
        """The provider's value for a Resolty effort level, or None when this model keeps its default."""
        control = self.effort_control or {}
        return (control.get("levels") or {}).get(effort) if effort else None

    @property
    def model_creator(self):
        return self.creator or self.id.split("/", 1)[0]

    @property
    def local(self):
        return self.provider in LOCAL_PROVIDERS

    @property
    def routing_allowed(self):
        # Paid models run only on their creator's approved provider; free models only on Resolty's own servers.
        if self.tier == "free":
            return self.local
        return MODEL_OWNERS.get(self.id.split("/", 1)[0]) == self.provider

    @property
    def image_generation(self):
        # The model creates images with its provider's image tool, at the image model's verified rates.
        return (self.tier == "paid" and "image_generation" in self.capabilities
                and all(self.pricing.get("base", {}).get(key) for key in IMAGE_PRICE_FIELDS))

    @property
    def file_creation(self):
        # The model creates files in its provider's own sandbox.
        return self.tier == "paid" and "files" in self.capabilities

    def catalog_entry(self, rates):
        from pricing import MILLION

        parameters = ["max_tokens", "usage"]
        if self.accepts_sampling:
            parameters += ["temperature", "top_p"]
        return {
            "id": self.id, "name": self.name, "description": self.description,
            "provider_name": PROVIDERS[self.provider].name, "context_length": self.context,
            "architecture": {
                "modality": "text+image->text" if "image" in self.capabilities else "text->text",
                # "office" is Word, Excel and PowerPoint; "text_file" is TXT, CSV and TSV (see attachments.py).
                "input_modalities": [kind for kind in ("text", "image", "pdf", "office", "text_file") if kind in self.capabilities],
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
                "web_search": str(rates["search"]),
                **({"image_input": str(rates["image_input"] / MILLION), "image_output": str(rates["image_output"] / MILLION)}
                   if self.image_generation else {}),
            },
            "provider": self.provider, "model_creator": self.model_creator, "tier": self.tier, "pricing_source": self.source,
            "pricing_version": self.version, "pricing_updated": self.updated,
            "capabilities": {
                "tool_calling": False,
                "document_generation": self.file_creation,
                "spreadsheet_generation": self.file_creation,
                "charts": self.file_creation,
                "structured_output": False,
                "image_generation": self.image_generation,
                "image_editing": self.image_generation and "image" in self.capabilities,
                "multimodal_input": bool({"image", "pdf", "office", "text_file"} & set(self.capabilities)),
                "reasoning": "reasoning" in self.capabilities,
                "web_search": "search" in self.capabilities,
            },
        }

    @property
    def accepts_sampling(self):
        return self.provider not in {"openai", "deepseek", "anthropic", "google"}


EFFORT_LEVELS = ("minimal", "low", "medium", "high")
EFFORT_VIA = {"anthropic_message": "anthropic", "openai_update": "openai"}
# The documented values each mechanism accepts (per model, the registry lists only what its page confirms).
EFFORT_VALUES = {"anthropic_message": {"low", "medium", "high"}, "openai_update": {"none", "low", "medium", "high"}}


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
                or model.thinking_bound < 0 or model.reasoning_effort not in {None, "none", "low", "medium", "high"}):
            raise ValueError(f"Invalid limits or tier for {model.id}")
        control = model.effort_control
        if control is not None and not (
                isinstance(control, dict) and set(control) == {"via", "levels"}
                and EFFORT_VIA.get(control["via"]) == model.provider and isinstance(control["levels"], dict)
                and set(control["levels"]) == set(EFFORT_LEVELS)
                and all(value in EFFORT_VALUES[control["via"]] for value in control["levels"].values())):
            raise ValueError(f"Invalid effort control for {model.id}")
        if not re.fullmatch(r"[@a-zA-Z0-9_./:-]+", model.native) or model.native.startswith("/") or ".." in model.native:
            raise ValueError(f"Invalid native model ID for {model.id}")
        # The ":free" suffix is what the App database admits at zero cost, so it must mean exactly a free local model.
        if model.id.endswith(":free") != (model.tier == "free") or (model.tier == "free") != (model.provider in LOCAL_PROVIDERS):
            raise ValueError(f"Free models must be local, end in :free, and carry no price: {model.id}")
        if model.tier == "free" and (set(model.capabilities) - {"text"} or model.thinking_bound):
            raise ValueError(f"Free local model {model.id} may only declare text input")
        if model.enabled or model.pricing:
            model.pricing["base"] = _validate_rates(model.pricing["base"])
            hours = model.pricing.get("off_peak_utc_hours")
            if hours is not None and not (isinstance(hours, list) and len(hours) == 2
                                          and all(type(hour) is int for hour in hours) and 0 <= hours[0] < hours[1] <= 24):
                raise ValueError(f"Invalid off-peak hours for {model.id}")
            for variant in ("long", "off_peak", "future"):
                if variant in model.pricing:
                    model.pricing[variant] = _validate_rates(model.pricing[variant])
            if model.tier == "paid" and (
                not model.pricing["base"]["input"] or not model.pricing["base"]["output"]
            ):
                raise ValueError(f"Paid model {model.id} requires verified input and output pricing")
            if "image_generation" in model.capabilities and not all(
                    model.pricing["base"].get(key) for key in IMAGE_PRICE_FIELDS
                    + (("image_text_output",) if model.provider == "google" else ())):
                raise ValueError(f"Model {model.id} creates images without verified image pricing")
            if model.tier == "free" and any(model.pricing["base"].values()):
                raise ValueError(f"Free model {model.id} cannot carry paid pricing")
        auto_profiles.validate(model.id, model.auto)
        models[model.id] = model
    return models


LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
ENV_FILES = (".env.development.local", ".env")


def parse_env_file(text):
    """KEY=VALUE lines as in dotenv files: comments, blank lines, `export` and surrounding quotes are allowed."""
    values = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        name, sep, value = line.partition("=")
        name, value = name.strip(), value.strip()
        if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[name] = value
    return values


def load_env_files(directory=None, environ=None):
    """
    Local development only: read .env.development.local, then .env, from the Router directory. The process
    environment wins over both, and .env.development.local wins over .env (an empty value there blanks a
    value from .env). Nothing is read in production, on Vercel, or with GATEWAY_ENV_FILES=false.
    Returns the names of the files read.
    """
    environ = os.environ if environ is None else environ
    if (environ.get("GATEWAY_ENV_FILES", "true") == "false" or environ.get("VERCEL")
            or environ.get("GATEWAY_ENV", "development") != "development"):
        return []
    directory = Path(directory or Path(__file__).resolve().parent)
    merged, read = {}, []
    for name in reversed(ENV_FILES):
        path = directory / name
        if path.is_file():
            merged.update(parse_env_file(path.read_text(encoding="utf-8-sig")))
            read.append(name)
    if merged.get("GATEWAY_ENV", "development") != "development":
        raise ValueError("Environment files are for local development only; set GATEWAY_ENV=development in them")
    for name, value in merged.items():
        environ.setdefault(name, value)
    return list(reversed(read))
CLOUD_HOST = re.compile(r"^([a-z0-9]{20})\.supabase\.co$")


def legacy_claims(key):
    """The payload of a legacy Supabase JWT key, unverified: Supabase verifies every request."""
    parts = key.split(".")
    if len(parts) != 3 or not key.startswith("eyJ"):
        return None
    try:
        payload = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
    except (ValueError, binascii.Error):
        return None
    return payload if isinstance(payload, dict) else None


def supabase_problem(url, key):
    """Why the ledger project settings are unsafe, or None. Works for Supabase Cloud and self-hosted Supabase."""
    if not url:
        return None
    link = urlsplit(url)
    if link.scheme not in {"https", "http"} or not link.hostname or link.path or link.query or link.fragment or link.username:
        return "SUPABASE_URL must be an origin such as https://api.example.com"
    loopback = link.hostname in LOOPBACK_HOSTS
    if link.scheme == "http" and not loopback:
        return "SUPABASE_URL must use HTTPS unless it is a loopback address"
    cloud = CLOUD_HOST.match(link.hostname)
    ref = cloud.group(1) if cloud else None
    if key.startswith("sb_publishable_"):
        return "SUPABASE_SERVICE_ROLE_KEY is a publishable key, not a secret key"
    if key.startswith("sb_secret_"):
        return None
    claims = legacy_claims(key)
    if claims is None:
        return "SUPABASE_SERVICE_ROLE_KEY is not a Supabase API key"
    if claims.get("role") != "service_role":
        return "SUPABASE_SERVICE_ROLE_KEY must be the service_role key"
    if isinstance(claims.get("ref"), str) and claims["ref"] != ref:
        return ("SUPABASE_SERVICE_ROLE_KEY belongs to a different Supabase Cloud project" if ref
                else "SUPABASE_SERVICE_ROLE_KEY is a Supabase Cloud key, but SUPABASE_URL is not Supabase Cloud")
    if claims.get("iss") == "supabase-demo" and (ref or not loopback):
        return "SUPABASE_SERVICE_ROLE_KEY is the public self-hosted demo key"
    return None


def canonical_origin(url):
    """The URL's origin as browsers and the App write it: lower-case host, no default port."""
    link = urlsplit(url)
    port = link.port
    default = {"https": 443, "http": 80}.get(link.scheme)
    host = link.hostname or ""
    host = f"[{host}]" if ":" in host else host
    return f"{link.scheme}://{host}" + (f":{port}" if port and port != default else "")


def env_json(name, default):
    return json.loads(os.getenv(name, default))


def env_int(name, default, low, high):
    value = os.getenv(name, "").strip()
    if not value:
        return default
    if not re.fullmatch(r"[0-9]{1,9}", value) or not low <= int(value) <= high:
        raise ValueError(f"{name} must be a whole number from {low} to {high}")
    return int(value)


def local_origin(url):
    """LOCAL_LLM_URL as an origin: HTTPS, or plain HTTP only on a loopback address (local development).

    The OpenAI-style base URL (https://inference.example.com/v1) is accepted too; its /v1 is dropped here and the
    provider adds the endpoint paths itself."""
    url = (url or "").strip().rstrip("/")
    if url.lower().endswith("/v1"):
        url = url[:-3]
    if not url:
        return ""
    link = urlsplit(url)
    if (link.scheme not in {"https", "http"} or not link.hostname or link.path or link.query or link.fragment
            or link.username or link.password):
        raise ValueError("LOCAL_LLM_URL must be an origin such as https://llm.example.com")
    if link.scheme == "http" and link.hostname not in LOOPBACK_HOSTS:
        raise ValueError("LOCAL_LLM_URL must use HTTPS unless it is a loopback address")
    return canonical_origin(url)


@dataclass(frozen=True)
class LocalSettings:
    """Resolty's own inference server and the limits that share its slots fairly across every Router instance."""
    url: str = ""
    access_client_id: str = ""
    access_client_secret: str = ""
    # Generations running at once across all instances: llama.cpp's parallel slots.
    max_concurrent: int = 10
    # Generations one member may run at once.
    max_per_subject: int = 1
    # Requests that may wait for a slot, and how long one waits before it is turned away.
    queue: int = 20
    queue_seconds: int = 20
    # Per member per UTC day. None means no quota.
    daily_requests: int | None = None
    daily_tokens: int | None = None
    timeout: float = 150.0
    # How long a health result is trusted.
    health_seconds: int = 15
    # Tokens kept for each reply out of a slot's context window; the conversation gets the rest. None (the default)
    # gives a reply a quarter of the window the server really has: 1,024 of a 4K slot, 4,096 of a 16K one.
    max_output: int | None = None

    @property
    def lease_seconds(self):
        # A crashed instance's slot frees itself after the longest possible generation plus a margin.
        return int(self.timeout) + 30

    @property
    def access_headers(self):
        if not self.access_client_id:
            return {}
        return {"CF-Access-Client-Id": self.access_client_id, "CF-Access-Client-Secret": self.access_client_secret}


def load_local_settings():
    client_id = os.getenv("LOCAL_LLM_ACCESS_CLIENT_ID", "").strip()
    client_secret = os.getenv("LOCAL_LLM_ACCESS_CLIENT_SECRET", "").strip()
    if bool(client_id) != bool(client_secret):
        raise ValueError("Set both LOCAL_LLM_ACCESS_CLIENT_ID and LOCAL_LLM_ACCESS_CLIENT_SECRET, or neither")
    daily_requests = env_int("LOCAL_LLM_DAILY_REQUESTS_PER_USER", 0, 0, 1_000_000)
    daily_tokens = env_int("LOCAL_LLM_DAILY_TOKENS_PER_USER", 0, 0, 1_000_000_000)
    return LocalSettings(
        url=local_origin(os.getenv("LOCAL_LLM_URL")), access_client_id=client_id, access_client_secret=client_secret,
        max_concurrent=env_int("LOCAL_LLM_MAX_CONCURRENT", 10, 1, 64),
        max_per_subject=env_int("LOCAL_LLM_MAX_PER_USER", 1, 1, 8),
        queue=env_int("LOCAL_LLM_QUEUE", 20, 0, 500),
        queue_seconds=env_int("LOCAL_LLM_QUEUE_SECONDS", 20, 1, 120),
        daily_requests=daily_requests or None, daily_tokens=daily_tokens or None,
        timeout=float(env_int("LOCAL_LLM_TIMEOUT_SECONDS", 150, 10, 600)),
        health_seconds=env_int("LOCAL_LLM_HEALTH_SECONDS", 15, 5, 300),
        # Unset: a quarter of the window.
        max_output=env_int("LOCAL_LLM_MAX_OUTPUT_TOKENS", 0, 256, 131_072) or None,
    )


def local_reply_tokens(context, max_output=None):
    """The reply's share of one of Resolty's own model windows: LOCAL_LLM_MAX_OUTPUT_TOKENS when set, otherwise a
    quarter of the window, always leaving 512 tokens for input."""
    return max(256, min(max_output or context // 4, context - 512))


def with_local_output(models, max_output=None):
    """Resolty's own models reply with their share of the window (local_reply_tokens). The catalog publishes this limit,
    so the App sizes its context with the same split, and Auto checks fit."""
    return {model_id: replace(model, max_output=local_reply_tokens(model.context, max_output)) if model.local else model
            for model_id, model in models.items()}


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
        problem = supabase_problem(self.supabase_url, self.supabase_key)
        if problem:
            raise ValueError(problem)
        if self.supabase_url:
            self.supabase_url = canonical_origin(self.supabase_url)
        if self.production and (len(self.token) < 32 or not self.supabase_url.startswith("https://")):
            raise ValueError("Production requires a strong gateway token and a durable HTTPS ledger")
        if self.production and len(self.signing_key) < 32:
            raise ValueError("Production requires a strong gateway signing key")
        self.keys = {name: os.getenv(provider.key_env) for name, provider in PROVIDERS.items()}
        self.dashscope_workspace = os.getenv("DASHSCOPE_WORKSPACE_ID", "")
        self.local = load_local_settings()
        if self.production and self.local.url and not self.local.access_client_id:
            raise ValueError("Production requires a Cloudflare Access service token for LOCAL_LLM_URL")
        self.free_plan_providers = set(env_json("GATEWAY_FREE_PLAN_PROVIDERS", "[]"))
        self.enabled_models = set(env_json("GATEWAY_ENABLE_MODELS", "[]"))
        self.disabled_models = set(env_json("GATEWAY_DISABLE_MODELS", "[]"))
        google_data = env_json("GATEWAY_GOOGLE_DATA_PROVIDERS", json.dumps(sorted(GOOGLE_DATA_PROVIDERS)))
        if not isinstance(google_data, list) or not set(google_data) <= set(PROVIDERS):
            raise ValueError("GATEWAY_GOOGLE_DATA_PROVIDERS must be a JSON list of provider names.")
        self.google_data_providers = frozenset(google_data)
        # Single models kept out even when their provider is cleared (Mistral's Labs models may be used for training
        # whatever the account's opt-out): GATEWAY_GOOGLE_DATA_EXCLUDED_MODELS, a JSON list of model ids.
        excluded = env_json("GATEWAY_GOOGLE_DATA_EXCLUDED_MODELS", "[]")
        if not isinstance(excluded, list) or not all(isinstance(item, str) for item in excluded):
            raise ValueError("GATEWAY_GOOGLE_DATA_EXCLUDED_MODELS must be a JSON list of model ids.")
        self.google_data_excluded_models = frozenset(excluded)
        self.monthly_limits = {
            provider: money(value) for provider, value in env_json("GATEWAY_MONTHLY_LIMITS_USD", "{}").items()
        }
        self.low_balances = {
            provider: money(value) for provider, value in env_json("GATEWAY_LOW_BALANCES_USD", "{}").items()
        }
        self.openai_admin_key = os.getenv("OPENAI_ADMIN_KEY")
        self.anthropic_analytics_key = os.getenv("ANTHROPIC_ANALYTICS_KEY")
        self.xai_management_key = os.getenv("XAI_MANAGEMENT_KEY")
        self.xai_team = os.getenv("XAI_TEAM_ID", "")
        self.deepseek_holidays = set(env_json("DEEPSEEK_UTC_HOLIDAYS", "[]"))
        self.deepseek_calendar_through = os.getenv("DEEPSEEK_CALENDAR_THROUGH")
        self.models = with_local_output(load_models(os.getenv("GATEWAY_MODELS_FILE", ROOT / "models.json")), self.local.max_output)
        # Display names for models that are no longer served, so saved conversations keep their labels.
        self.retired_names = {**json.loads((ROOT / "retired_models.json").read_text(encoding="utf-8")),
                              **{model.id: model.name for model in self.models.values()}}
        self.rpm = int(os.getenv("GATEWAY_REQUESTS_PER_MINUTE", "120"))
        self.timeout = float(os.getenv("GATEWAY_TIMEOUT_SECONDS", "240"))
        self.max_body_bytes = int(os.getenv("GATEWAY_MAX_BODY_BYTES", "2097152"))
        # Seconds /v1/models may spend confirming account access per model. 0 disables the check.
        self.catalog_probe_seconds = float(os.getenv("GATEWAY_CATALOG_PROBE_SECONDS", "1.5"))
        # Requests that can reach a paid provider. Always on in production; off in development unless enabled.
        paid = os.getenv("GATEWAY_ALLOW_PAID_INFERENCE", "true" if self.production else "false")
        if paid not in {"true", "false"}:
            raise ValueError("Set GATEWAY_ALLOW_PAID_INFERENCE to true or false")
        if self.production and paid != "true":
            raise ValueError("Production requires GATEWAY_ALLOW_PAID_INFERENCE=true")
        self.allow_paid_inference = paid == "true"
        # Auto routing: the LLM classifier's spending guard and deadline, and whether founders may test provisional profiles.
        self.auto_classifier_daily_usd = money(os.getenv("AUTO_CLASSIFIER_DAILY_USD", "1.00"))
        self.auto_classifier_rpm = int(os.getenv("AUTO_CLASSIFIER_RPM", "120"))
        # The cap on any classifier's deadline; each classifier model sets its own in the registry.
        self.auto_classifier_timeout = float(os.getenv("AUTO_CLASSIFIER_TIMEOUT_SECONDS", "2.5"))
        provisional = os.getenv("AUTO_ALLOW_PROVISIONAL_PROFILES", "false" if self.production else "true")
        if provisional not in {"true", "false"} or self.auto_classifier_rpm < 0 or not 0 < self.auto_classifier_timeout <= 5:
            raise ValueError("Invalid Auto routing settings")
        self.auto_allow_provisional = provisional == "true"
        if self.rpm < 1 or not 0 < self.timeout <= 900 or self.max_body_bytes < 1024:
            raise ValueError("Invalid gateway limits")

    def key_for(self, model):
        return self.keys[model.provider]

    def workspace_for(self, model):
        return self.dashscope_workspace

    def google_data_eligible(self, model):
        """Whether the model may process Google user data: its provider is on the list, and it is no preview (provider
        terms carve preview releases out of their training exclusions, or may change them at short notice)."""
        return (model.provider in self.google_data_providers and not model.preview
                and model.id not in self.google_data_excluded_models)

    def usable(self, model, now):
        return self.configuration_status(model, now) == "configured"

    def timeout_for(self, model):
        return min(self.timeout, self.local.timeout) if model.local else self.timeout

    def configuration_status(self, model, now):
        if not model.routing_allowed:
            return "route_policy_blocked"
        if model.retires_at and now.date().isoformat() >= model.retires_at:
            return "model_deprecated"
        if model.id in self.disabled_models or not (model.enabled or model.id in self.enabled_models):
            return "model_disabled"
        if model.local:
            # Free local inference: no price to verify, only the server's address and credential.
            if not self.key_for(model):
                return "credential_missing"
            return "configured" if self.local.url else "configuration_incomplete"
        if not model.pricing or not self.key_for(model):
            return "credential_missing" if not self.key_for(model) else "pricing_unavailable"
        if model.provider == "alibaba" and not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", self.workspace_for(model)):
            return "configuration_incomplete"
        if model.tier != "paid" or model.provider in self.free_plan_providers:
            return "model_disabled"
        return "configured"

