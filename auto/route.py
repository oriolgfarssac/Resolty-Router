"""POST /v1/route: one Auto decision per App request key, the same on every Router instance.

The flow is classify (CPU, then an LLM only when unsure and allowed), rank, store. A decision moves
no money and creates no hold; the App quotes and holds only the candidate it finally sends.
"""
import asyncio
import logging
import time
from dataclasses import replace
import hashlib
import json
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path
from uuid import uuid4

from auto import features, intent
from auto.classifier import CpuClassifier, LlmClassifier, ceiling_usd, classifier_model
from auto.cost import input_tokens
from auto.rank import rank
from auto.taxonomy import ATTACHMENTS, TASKS, DIFFICULTIES, SEARCH, OUTPUTS
from protocol import GatewayError, encode
from validation import invalid

ENGINE = "auto-v1.0"
POLICY_PATH = Path(__file__).resolve().parent / "policy.json"
# Integrations the App used for this message (their data is already in the measured context). Each needs a model
# that follows a structured reply format, such as a calendar confirmation block.
INTEGRATIONS = {"calendar", "notion", "gmail", "github", "drive"}
# Integrations whose content is Google user data: a route request naming one is treated as data_origin "google".
GOOGLE_INTEGRATIONS = {"calendar", "gmail", "drive"}
FIELDS = {"prompt", "language", "attachments", "explicit", "history", "eligible", "excluded_models",
          "excluded_creators", "budget_usd", "cost_ceiling_usd", "classifier_processors", "profile_mode", "model_stats",
          "context", "extracted", "data_origin"}
# Attachment kinds the App can send as their complete extracted text instead of the original file.
EXTRACTED = {"pdf", "office"}
CONTEXT_FIELDS = {"fixed_tokens", "optional_tokens", "history_tokens", "window_tokens", "output_tokens", "files"}
MAX_BODY = 64_000
PROMPT_CHARS = 16_000
STALE_SECONDS = 15
# A concurrent duplicate waits for the owner's decision: longer than the slowest classifier call allowed.
PENDING_MARGIN = 1.0
REQUEST_KEY = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}")
MODEL_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,39}/[a-z0-9][a-z0-9._:-]{0,99}")
USABLE_STATUSES = {"operational", "metadata_accessible", "unverified", "configured"}
CLASSIFIER_PROCESSORS = {"anthropic", "openai"}
LOG = logging.getLogger("resolty.gateway")
# How long routing waits for the first health check of Resolty's own server on an instance that has none yet. A known
# result that has expired is used as it is while a new check runs in the background, so routing never waits for it.
LOCAL_HEALTH_WAIT = 1.0
# The most routing waits for anything about the free model: health and capacity together.
LOCAL_STATE_SECONDS = 1.5


def load_policy(path=POLICY_PATH):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def money(value, name):
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 32:
        raise invalid(f"{name} must be a decimal string.")
    try:
        amount = Decimal(value)
    except InvalidOperation:
        raise invalid(f"{name} must be a decimal string.") from None
    if not amount.is_finite() or amount < 0:
        raise invalid(f"{name} must be a non-negative amount.")
    return amount


def plain(value):
    """A decision read back from the Supabase ledger has its JSON numbers parsed as Decimal (protocol.read_json,
    exact for money). Decisions carry money as strings, so their other fractional numbers go back to float here and
    every decision, fresh, stored or replayed, stays JSON-serializable."""
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, dict):
        return {key: plain(item) for key, item in value.items()}
    if isinstance(value, list):
        return [plain(item) for item in value]
    return value


def ids(value, name, limit=200):
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > limit or not all(isinstance(item, str) and len(item) <= 140 for item in value):
        raise invalid(f"{name} must be a list of identifiers.")
    return value


def previous_labels(value):
    if value is None:
        return None
    if (not isinstance(value, dict) or set(value) != {"task", "difficulty", "search", "output"}
            or value["task"] not in TASKS or value["difficulty"] not in DIFFICULTIES
            or value["search"] not in SEARCH or value["output"] not in OUTPUTS):
        raise invalid("history.previous must carry task, difficulty, search and output labels.")
    return dict(value)


def count(value, name, low=0, high=50_000_000):
    if type(value) is not int or not low <= value <= high:
        raise invalid(f"context.{name} must be an integer from {low} to {high}.")
    return value


def read_context(value):
    """The App's measure of what the reply will send, in tokens, with the same accounting it builds the context with:
    fixed (the system message, project instructions, notes and the message itself, which are never left out),
    optional (saved memory, project passages and recalled excerpts, left out first when they don't fit), history
    (earlier turns, which the App keeps newest first as far as they fit), the window it caps every context at, the
    output it reserves, and each attachment's kind and size. Counts only: no content."""
    if value is None:
        return None
    if not isinstance(value, dict) or value.keys() - CONTEXT_FIELDS or "fixed_tokens" not in value:
        raise invalid("context carries only token counts and attachment sizes.")
    files = value.get("files") or []
    if not isinstance(files, list) or len(files) > 20 or any(
            not isinstance(item, dict) or item.keys() != {"kind", "bytes"} or item["kind"] not in ATTACHMENTS
            or type(item["bytes"]) is not int or not 0 <= item["bytes"] <= 1_000_000_000 for item in files):
        raise invalid("context.files must list each attachment's kind and bytes.")
    return {"fixed_tokens": count(value["fixed_tokens"], "fixed_tokens", 1),
            "optional_tokens": count(value.get("optional_tokens", 0), "optional_tokens"),
            "history_tokens": count(value.get("history_tokens", 0), "history_tokens"),
            "window_tokens": None if value.get("window_tokens") is None else count(value["window_tokens"], "window_tokens", 1),
            "output_tokens": None if value.get("output_tokens") is None else count(value["output_tokens"], "output_tokens", 1, 1_000_000),
            "files": [{"kind": item["kind"], "bytes": item["bytes"]} for item in files]}


def read_profile(data, settings):
    if not isinstance(data, dict) or data.keys() - FIELDS:
        raise invalid("The route request includes unsupported parameters.")
    prompt = data.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip() or "\x00" in prompt:
        raise invalid("Send the user's message as prompt.")
    attachments = data.get("attachments") or []
    # Every membership check below runs on strings only: a list or object where a name belongs is a 400, not a 500.
    if (not isinstance(attachments, list) or not all(isinstance(item, str) for item in attachments)
            or not set(attachments) <= set(ATTACHMENTS) or len(attachments) > 10):
        raise invalid("Attachments must be a list of file kinds.")
    extracted = data.get("extracted") or []
    if (not isinstance(extracted, list) or not all(isinstance(item, str) for item in extracted)
            or not set(extracted) <= EXTRACTED & set(attachments)):
        raise invalid("extracted must list attached pdf or office kinds.")
    explicit = data.get("explicit") or {}
    integrations = explicit.get("integrations", []) if isinstance(explicit, dict) else None
    if (not isinstance(explicit, dict) or explicit.keys() - {"image", "file", "search", "integrations"}
            or any(not isinstance(explicit.get(key, False), bool) for key in ("image", "file"))
            or not isinstance(explicit.get("search", "default"), str)
            or explicit.get("search", "default") not in {"default", "auto", "prefer", "off"}
            or not isinstance(integrations, list) or not all(isinstance(item, str) for item in integrations)
            or not set(integrations) <= INTEGRATIONS):
        raise invalid("Explicit capabilities must be image and file flags, a project search mode and known integrations.")
    history = data.get("history") or {}
    if not isinstance(history, dict) or history.keys() - {"tokens", "messages", "previous_model", "idle_seconds", "previous", "previous_user"}:
        raise invalid("History carries only counts, the previous model and labels.")
    for key in ("tokens", "messages", "idle_seconds"):
        if history.get(key) is not None and (type(history[key]) is not int or not 0 <= history[key] <= 10_000_000):
            raise invalid(f"history.{key} must be a non-negative integer.")
    if history.get("previous_model") is not None and not (isinstance(history["previous_model"], str) and MODEL_ID.fullmatch(history["previous_model"])):
        raise invalid("history.previous_model must be a model id.")
    if history.get("previous_user") is not None and not isinstance(history["previous_user"], str):
        raise invalid("history.previous_user must be text.")
    eligible = ids(data.get("eligible"), "eligible")
    if not eligible or not all(MODEL_ID.fullmatch(model) for model in eligible):
        raise invalid("Send the models this member may use as eligible.")
    processors = ids(data.get("classifier_processors"), "classifier_processors", 10)
    origin = data.get("data_origin")
    if origin is not None and origin != "google":
        raise invalid("data_origin must be google when present.")
    if origin is None and set(integrations) & GOOGLE_INTEGRATIONS:
        # The App tags every request carrying Google data. One naming a Google integration without the tag (an App
        # deployed before the tag existed) is treated as Google data: routed to cleared providers only, never refused.
        origin = "google"
    if origin == "google":
        # Google user data reaches only cleared providers: as the answering model and as the classifier alike.
        eligible = [model for model in eligible if model in settings.models and settings.google_data_eligible(settings.models[model])]
        processors = [processor for processor in processors if processor in settings.google_data_providers]
        if not eligible:
            raise GatewayError(403, "processor_not_eligible", "No model this member may use is cleared to process Google data.")
    mode = data.get("profile_mode", "evaluated")
    if not isinstance(mode, str) or mode not in {"evaluated", "provisional"}:
        raise invalid("profile_mode must be evaluated or provisional.")
    if mode == "provisional" and not settings.auto_allow_provisional:
        raise GatewayError(403, "provisional_profiles_disabled", "Provisional Auto profiles are not enabled on this Router.")
    stats = data.get("model_stats") or {}
    if not isinstance(stats, dict) or len(stats) > 200 or any(
            not isinstance(value, dict) or value.keys() - {"failure_rate", "ttft_ms"}
            or any(not isinstance(number, (int, float)) or isinstance(number, bool) or number < 0 for number in value.values())
            for value in stats.values()):
        raise invalid("model_stats must map model ids to failure_rate and ttft_ms.")
    language = data.get("language")
    if language is not None and (not isinstance(language, str) or language not in {"en", "es", "ca", "other"}):
        raise invalid("language must be en, es, ca or other.")
    return {
        "prompt": prompt[:PROMPT_CHARS], "language": language, "attachments": sorted(set(attachments)),
        "extracted": sorted(set(extracted)),
        "explicit": {"image": explicit.get("image", False), "file": explicit.get("file", False),
                     "search": explicit.get("search", "default"), "integrations": sorted(set(integrations))},
        "history": {**{key: history.get(key) for key in ("tokens", "messages", "previous_model", "idle_seconds")},
                    "previous": previous_labels(history.get("previous")),
                    "previous_user": (history.get("previous_user") or "")[:600] or None},
        "eligible": list(dict.fromkeys(eligible)),
        "excluded_models": ids(data.get("excluded_models"), "excluded_models"),
        "excluded_creators": ids(data.get("excluded_creators"), "excluded_creators", 50),
        "budget_usd": money(data.get("budget_usd"), "budget_usd"),
        "cost_ceiling_usd": money(data.get("cost_ceiling_usd"), "cost_ceiling_usd"),
        "classifier_processors": [processor for processor in processors if processor in CLASSIFIER_PROCESSORS],
        "profile_mode": mode,
        "model_stats": stats,
        "context": read_context(data.get("context")),
        "data_origin": origin,
    }


# Fields that change between an App retry and the first attempt without changing the request itself.
# The context measure is volatile too: saved memory or recalled excerpts can differ on a retry of the same message.
VOLATILE = ("budget_usd", "model_stats", "context", "extracted")


def fingerprint(profile):
    """Identifies the request for idempotency. A retry after the balance or live model stats moved is
    the same request, so it gets the stored decision instead of a route_conflict."""
    stable = {key: value for key, value in profile.items() if key not in VOLATILE}
    stable["history"] = {key: value for key, value in (profile.get("history") or {}).items() if key != "idle_seconds"}
    canonical = json.dumps({**stable, "cost_ceiling_usd": str(profile["cost_ceiling_usd"])},
                           sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256((ENGINE + "\n" + canonical).encode("utf-8")).hexdigest()


def log_context(decision, profile, policy):
    """One line when any model was left out for its context: the tokens needed and each model's limit. Counts and
    model ids only, never the conversation."""
    left = [entry for entry in decision.get("left_out") or () if entry["reason"].startswith("context")]
    if not left:
        return
    tokens = input_tokens(profile, policy)
    LOG.info(encode({"event": "auto_context", "status": decision["status"], "complete_tokens": tokens["total"],
                     "required_tokens": tokens["required"], "measured": profile.get("context") is not None,
                     "left_out": [{"model": entry["model"], "need": entry.get("need_tokens"), "limit": entry.get("limit_tokens")}
                                  for entry in left[:20]]}))


class Router:
    def __init__(self, gateway, clock, weights=None, policy=None):
        self.gateway = gateway
        self.clock = clock
        self.cpu = CpuClassifier(weights) if weights else CpuClassifier()
        self.policy = policy or load_policy()

    def usable(self, now, local_busy=False):
        settings, status = self.gateway.settings, self.gateway.status

        def check(model):
            if model.local:
                # Resolty's own server counts on its latest health check (local_state refreshes it), and not while
                # it is saturated or still unchecked for a member who could use another model.
                return (settings.usable(model, now) and not local_busy
                        and status.catalog_status(model, now).get("status") in USABLE_STATUSES)
            if not settings.usable(model, now):
                return False
            return status.catalog_status(model, now).get("status") in USABLE_STATUSES
        return check

    async def local_state(self, profile, now):
        """Whether to leave Resolty's own free model out of this decision.

        Its health is refreshed without holding routing up: an expired success is used while a new check runs in the
        background; an instance with no result, or whose last result is an expired failure, waits for a fresh check,
        briefly (one round trip: health is recorded before the slot window is read). For a member who
        could pay for another model, the free model is also left out while that first check is unfinished or while
        its slots are saturated (every slot busy and someone already waiting). For a member with no budget the free
        model is the only option, so it stays in and they queue. Routing never waits more than LOCAL_STATE_SECONDS
        here, and a failure leaves the free model out only for members who have another option.
        """
        budget = profile.get("budget_usd")
        free_only = budget is not None and budget <= 0
        try:
            return await asyncio.wait_for(self._local_state(profile, now, free_only), LOCAL_STATE_SECONDS)
        except TimeoutError:
            LOG.warning(encode({"event": "auto_local_state_timeout"}))
        except Exception as error:  # noqa: BLE001 - routing must survive any failure of the optional free model
            LOG.warning(encode({"event": "auto_local_state_failed", "error": type(error).__name__}))
        return not free_only

    async def _local_state(self, profile, now, free_only):
        settings, status = self.gateway.settings, self.gateway.status
        local = [settings.models[model] for model in profile["eligible"]
                 if model in settings.models and settings.models[model].local and settings.usable(settings.models[model], now)]
        if not local:
            return False
        # Capacity is read while health is checked, so the two waits overlap instead of adding up.
        load = None if free_only else asyncio.ensure_future(self.gateway.capacity.status())
        try:
            # A check is awaited (briefly) when there is no result yet, and when the last result is an expired
            # failure: a server that was down once, minutes or hours ago, must not stay left out until a later
            # request happens to find the refreshed result. An expired success is used while it refreshes.
            doubtful = [model for model in local if model.id not in status.availability
                        or (status.stale(model) and status.availability[model.id][1].get("status") not in USABLE_STATUSES)]
            for model in local:
                if status.stale(model):
                    status.probe_in_background(model, now)
            if doubtful:
                await asyncio.wait([asyncio.ensure_future(status.health_recorded(model)) for model in doubtful],
                                   timeout=LOCAL_HEALTH_WAIT)
                if not free_only and any(model.id not in status.availability for model in doubtful):
                    return True
            if free_only:
                return False
            try:
                result = await load
            except GatewayError:
                return False
            return int(result.get("active", 0)) >= settings.local.max_concurrent and int(result.get("queued", 0)) > 0
        finally:
            if load is not None:
                if not load.done():
                    load.cancel()
                elif not load.cancelled():
                    load.exception()  # retrieved, so an unawaited failure is never reported as unhandled

    def fallback(self, requirements, probabilities):
        """Labels when external classification is unavailable: the plain CPU labels (auto-policy-3), which the
        Phase 1.5 evaluation found safer than the conservative adjustment; capability and budget checks still apply."""
        if self.policy.get("degraded_labels") == "conservative":
            return self.cpu.conservative(requirements, probabilities)
        return requirements

    async def wait_for(self, key):
        loop = asyncio.get_running_loop()
        until = loop.time() + self.gateway.settings.auto_classifier_timeout + PENDING_MARGIN
        while loop.time() < until:
            await asyncio.sleep(0.15)
            decision = await self.gateway.ledger.route_get(key)
            if decision:
                return plain(decision)
        return None

    async def decide(self, key, data):
        if not REQUEST_KEY.fullmatch(key or ""):
            raise invalid("Send the App request UUID as Idempotency-Key.")
        settings, ledger = self.gateway.settings, self.gateway.ledger
        started = time.perf_counter()
        timings = {"ledger_ms": 0.0, "cpu_ms": 0.0, "llm_ms": None}
        profile = read_profile(data, settings)
        print_ = fingerprint(profile)
        durable = True
        mark = time.perf_counter()
        try:
            began = await ledger.route_begin(key, print_, STALE_SECONDS)
        except GatewayError:
            # Without the routing ledger: no paid classification and no cross-processor fallback.
            durable, began = False, {"outcome": "owner"}
        timings["ledger_ms"] += (time.perf_counter() - mark) * 1000
        if began.get("outcome") == "decided":
            return {**plain(began["decision"]), "replayed": True}
        if began.get("outcome") == "conflict":
            raise GatewayError(409, "route_conflict", "This request key was already routed with different inputs.")
        if began.get("outcome") == "pending":
            decision = await self.wait_for(key)
            if decision:
                return {**decision, "replayed": True}
            raise GatewayError(409, "route_in_progress", "This request is being routed. Retry shortly.")
        if began.get("outcome") != "owner":
            raise GatewayError(503, "ledger_unavailable", "The routing ledger returned an unexpected result.")

        loop = asyncio.get_running_loop()
        now = self.clock()
        language = profile["language"] or features.language(profile["prompt"]).split("+")[0]
        profile["language"] = language
        offered = [settings.models[model] for model in profile["eligible"] if model in settings.models]
        asked = intent.read(profile["prompt"], offered)
        profile["requested"] = asked.requested
        request = {"source": "message" if asked.requested else None, "asked": asked.asked, "mentions": asked.mentions[:6]}
        if not asked.unsure:
            # A request for a model this member can't use here (workspace permissions, their own exclusions, consent,
            # or Google data) isn't honoured; the decision says so instead of silently choosing another model. "Use
            # Claude Opus" without Opus still reads as the Claude family, which answers, with that said.
            outside = intent.read(profile["prompt"], [model for model in settings.models.values() if model.enabled])
            specific = outside.requested and not outside.unsure and (
                not asked.requested or (outside.requested.get("model") and outside.requested["model"] not in profile["eligible"]))
            if specific:
                named = {outside.requested["model"]} if outside.requested.get("model") else set(outside.requested.get("models", ()))
                google = profile.get("data_origin") == "google" and not any(
                    settings.google_data_eligible(settings.models[model]) for model in named if model in settings.models)
                request = {**request, "asked": outside.asked, "unavailable": "google_data" if google else "not_allowed"}
        mark = time.perf_counter()
        requirements, probabilities = self.cpu.decide(profile, language)
        timings["cpu_ms"] = (time.perf_counter() - mark) * 1000
        # What the rules can't settle goes to the LLM classifier: a model name that may or may not be a request
        # ("Gemini is better, right?"), and words that may mean a web lookup ("find out who runs acme").
        escalation = list(requirements.escalation)
        if asked.unsure:
            escalation.append("model_request")
        if (requirements.search != "required" and "search" not in escalation
                and features.search_hint(profile["prompt"]) and not features.acknowledgement(profile["prompt"])):
            escalation.append("search")
        if set((profile.get("explicit") or {}).get("integrations") or []) == {"calendar"}:
            # Task, level and search are fixed for Calendar messages (see rank.revalidate): paying the classifier to
            # read them would change nothing. Only a possible request for a named model is still worth reading.
            escalation = [reason for reason in escalation if reason == "model_request"]
        elif (profile.get("explicit") or {}).get("integrations"):
            # Notion messages keep their task and level; web search is off for them, so it is never worth asking about.
            escalation = [reason for reason in escalation if reason != "search"]
        requirements = replace(requirements, escalation=escalation)
        classifier = {"used": "cpu", "escalation": requirements.escalation, "model": None, "cost_usd": None}
        cost = None
        # With no budget only free models can be chosen, so Resolty never pays to classify the request.
        free_only = profile["budget_usd"] is not None and profile["budget_usd"] <= 0
        if requirements.escalation and free_only:
            requirements = self.fallback(requirements, probabilities)
            classifier.update(used="fallback", fallback="free_only")
        elif requirements.escalation:
            model = classifier_model(settings, profile["classifier_processors"], now, profile) if durable else None
            outcome = None
            if model is not None:
                mark = time.perf_counter()
                try:
                    outcome = (await ledger.route_reserve(key, ceiling_usd(model), settings.auto_classifier_daily_usd,
                                                          settings.auto_classifier_rpm)).get("outcome")
                except GatewayError:
                    outcome = "ledger_unavailable"
                timings["ledger_ms"] += (time.perf_counter() - mark) * 1000
            if outcome == "allowed":
                timeout = min(settings.auto_classifier_timeout, model.auto["classifier"].get("timeout_ms", 1500) / 1000)
                deadline = loop.time() + timeout
                mark = time.perf_counter()
                labels, cost = await LlmClassifier(self.gateway.client, settings, model, self.clock).classify(profile, deadline)
                timings["llm_ms"] = (time.perf_counter() - mark) * 1000
                classifier.update(model=model.id, cost_usd=cost)
                if labels is not None:
                    labels.confidence, labels.escalation = requirements.confidence, requirements.escalation
                    if asked.unsure and not profile["requested"]:
                        resolved = intent.resolve(labels.model_request, offered)
                        if resolved:
                            profile["requested"], request = resolved[0], {**request, "source": "classifier", "asked": resolved[1]}
                    requirements = self.cpu.merge(requirements, labels, probabilities)
                    classifier["used"] = "llm"
                else:
                    requirements = self.fallback(requirements, probabilities)
                    classifier.update(used="fallback", fallback="classifier_failed")
            else:
                requirements = self.fallback(requirements, probabilities)
                classifier.update(used="fallback", fallback=outcome or ("no_classifier" if durable else "not_durable"))
        if requirements.search != "required" and features.search_request(profile["prompt"]):
            # An explicit or live-data request keeps its search whatever the LLM classifier or fallback decided.
            requirements = replace(requirements, search="required")
        local_busy = await self.local_state(profile, now)
        # Resolty's own model is weighed with the window its server reports (see ProviderStatus.read_local_window).
        models = self.gateway.status.effective_models(settings.models)
        decision = rank(models, profile, requirements, self.policy, now, settings, self.usable(now, local_busy), durable)
        log_context(decision, profile, self.policy)
        decision.update(decision_id=str(uuid4()), engine=ENGINE, policy_version=self.policy["version"],
                        classifier_version=self.cpu.meta.get("version"), classifier=classifier, durable=durable, request=request,
                        category=decision["requirements"]["category"])
        if request.get("unavailable") and "request_unmet" not in decision:
            decision["request_unmet"] = {"reason": request["unavailable"]}
        if decision.get("request_unmet"):
            decision["request_unmet"] = {**decision["request_unmet"], "asked": request.get("asked")}
        if durable:
            mark = time.perf_counter()
            try:
                stored = await ledger.route_finish(key, print_, decision, cost)
                if stored.get("outcome") == "stored" and stored.get("decision"):
                    decision = plain(stored["decision"])
            except GatewayError:
                decision["durable"] = False
            timings["ledger_ms"] += (time.perf_counter() - mark) * 1000
        # This call's own processing time. Replays return the stored decision without timings.
        decision = {**decision, "timings": {key_: (round(value, 1) if value is not None else None) for key_, value in
                                            {**timings, "total_ms": (time.perf_counter() - started) * 1000}.items()}}
        return decision
