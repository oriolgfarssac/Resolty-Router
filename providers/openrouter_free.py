import re
from urllib.parse import quote

import httpx

from pricing import reported_money
from protocol import GatewayError, read_json
from providers.base import mapping


async def verified_routes(client, model, key):
    author, slug = (quote(part, safe=":") for part in model.native.split("/", 1))
    url = f"https://openrouter.ai/api/v1/models/{author}/{slug}/endpoints"
    try:
        response = await client.get(url, headers={"Authorization": f"Bearer {key}"}, timeout=4)
        if response.status_code == 429:
            raise GatewayError(429, "provider_rate_limited", "OpenRouter free capacity is rate limited.")
        if response.status_code == 401:
            raise GatewayError(503, "provider_authentication_failed", "OpenRouter rejected the Router credential.")
        response.raise_for_status()
        data = mapping(mapping(read_json(response.content)).get("data"))
    except (httpx.HTTPError, ValueError):
        return []
    if data.get("id") != model.native or not isinstance(data.get("endpoints"), list):
        return []
    architecture = mapping(data.get("architecture"))
    modalities = architecture.get("input_modalities")
    outputs = architecture.get("output_modalities")
    if not isinstance(modalities, list) or "text" not in modalities or not isinstance(outputs, list) or "text" not in outputs:
        return []
    routes = []
    for raw in data["endpoints"]:
        endpoint = mapping(raw)
        tag = endpoint.get("tag")
        price = mapping(endpoint.get("pricing"))
        parameters = endpoint.get("supported_parameters")
        cap = endpoint.get("max_completion_tokens")
        if (endpoint.get("model_id") != model.native or not isinstance(tag, str)
                or not re.fullmatch(r"[a-z0-9][a-z0-9._/-]{0,100}", tag) or ".." in tag
                or (model.endpoint is not None and tag != model.endpoint)
                or not isinstance(parameters, list) or "max_tokens" not in parameters
                or type(cap) is not int or cap <= 0):
            continue
        if {"prompt", "completion"} <= price.keys() and all(reported_money(value) == 0 for value in price.values()):
            routes.append({"tag": tag, "max_output_tokens": cap, "image": "image" in modalities})
    return sorted(routes, key=lambda route: route["tag"])
