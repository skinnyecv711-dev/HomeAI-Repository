"""HomeAI Gateway — a deliberately read-only Home Assistant add-on.

The OpenAI key never leaves this add-on. PalousOS authenticates with a separate
gateway token and may only request a natural-language response. This version
contains no Home Assistant service-call path and therefore cannot control the
home, even if a model response asks for an action.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import time
from collections import deque
from dataclasses import dataclass
from typing import Any

from aiohttp import ClientSession, ClientTimeout, web


LOGGER = logging.getLogger("homeai_gateway")
MAX_MESSAGE_CHARACTERS = 6_000
MAX_CONTEXT_CHARACTERS = 12_000
MAX_REQUEST_BYTES = 64 * 1024

SYSTEM_INSTRUCTIONS = """You are HomeAI, a calm household information assistant.
Answer only from the supplied user message and home context. Be concise and do
not claim a state is current unless it is present in the context. You are
read-only: never claim to have performed, scheduled, armed, disarmed, unlocked,
or changed anything. If a user requests an action, explain that HomeAI is
currently in read-only mode."""


@dataclass(frozen=True)
class GatewayConfiguration:
    openai_api_key: str
    gateway_token: str
    model: str
    requests_per_hour: int
    home_context_enabled: bool

    @property
    def is_valid(self) -> bool:
        return (
            self.openai_api_key.startswith("sk-")
            and len(self.gateway_token) >= 32
            and bool(self.model.strip())
        )


class RequestLimiter:
    def __init__(self, maximum_requests: int) -> None:
        self.maximum_requests = maximum_requests
        self.timestamps: deque[float] = deque()
        self.lock = asyncio.Lock()

    async def allow_request(self) -> bool:
        now = time.monotonic()
        async with self.lock:
            while self.timestamps and now - self.timestamps[0] >= 3600:
                self.timestamps.popleft()
            if len(self.timestamps) >= self.maximum_requests:
                return False
            self.timestamps.append(now)
            return True


def load_configuration() -> GatewayConfiguration:
    try:
        with open("/data/options.json", "r", encoding="utf-8") as options_file:
            options = json.load(options_file)
    except (OSError, json.JSONDecodeError):
        options = {}

    return GatewayConfiguration(
        openai_api_key=str(options.get("openai_api_key", "")).strip(),
        gateway_token=str(options.get("gateway_token", "")).strip(),
        model=str(options.get("model", "gpt-5.6-luna")).strip(),
        requests_per_hour=max(1, min(120, int(options.get("requests_per_hour", 30)))),
        home_context_enabled=bool(options.get("home_context_enabled", True)),
    )


def bearer_token(request: web.Request) -> str:
    header = request.headers.get("Authorization", "")
    prefix = "Bearer "
    return header[len(prefix):].strip() if header.startswith(prefix) else ""


@web.middleware
async def security_headers(request: web.Request, handler: web.RequestHandler) -> web.StreamResponse:
    response = await handler(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


class HomeAIGateway:
    def __init__(self, configuration: GatewayConfiguration) -> None:
        self.configuration = configuration
        self.limiter = RequestLimiter(configuration.requests_per_hour)
        self.timeout = ClientTimeout(total=35)

    def authorized(self, request: web.Request) -> bool:
        supplied = bearer_token(request)
        return bool(supplied) and hmac.compare_digest(supplied, self.configuration.gateway_token)

    async def health(self, _request: web.Request) -> web.Response:
        return web.json_response(
            {
                "service": "homeai-gateway",
                "version": "0.1.0",
                "ready": self.configuration.is_valid,
                "mode": "read_only",
                "home_context_enabled": self.configuration.home_context_enabled,
            }
        )

    async def home_context(self, request: web.Request) -> web.Response:
        if not self.authorized(request):
            raise web.HTTPUnauthorized(text="Gateway authentication is required.")
        if not self.configuration.home_context_enabled:
            raise web.HTTPForbidden(text="Home context is disabled in HomeAI Gateway configuration.")
        return web.json_response(await self.fetch_home_context())

    async def chat(self, request: web.Request) -> web.Response:
        if not self.authorized(request):
            raise web.HTTPUnauthorized(text="Gateway authentication is required.")
        if not self.configuration.is_valid:
            raise web.HTTPServiceUnavailable(text="HomeAI Gateway configuration is incomplete.")
        if request.content_length is not None and request.content_length > MAX_REQUEST_BYTES:
            raise web.HTTPRequestEntityTooLarge(max_size=MAX_REQUEST_BYTES, actual_size=request.content_length)
        if not await self.limiter.allow_request():
            raise web.HTTPTooManyRequests(text="HomeAI Gateway hourly request limit reached.")

        try:
            body = await request.json()
        except (json.JSONDecodeError, ValueError) as error:
            raise web.HTTPBadRequest(text="A JSON request body is required.") from error

        message = body.get("message") if isinstance(body, dict) else None
        if not isinstance(message, str) or not message.strip():
            raise web.HTTPBadRequest(text="A non-empty message is required.")
        if len(message) > MAX_MESSAGE_CHARACTERS:
            raise web.HTTPBadRequest(text="The message is too long.")

        supplied_context = body.get("context", {})
        if not isinstance(supplied_context, dict):
            raise web.HTTPBadRequest(text="Context must be an object.")
        context = sanitize_context(supplied_context)

        if body.get("include_home_context") and self.configuration.home_context_enabled:
            context["home_assistant"] = await self.fetch_home_context()

        response_text = await self.ask_openai(message.strip(), context)
        return web.json_response(
            {
                "response": response_text,
                "mode": "read_only",
                "model": self.configuration.model,
            }
        )

    async def fetch_home_context(self) -> dict[str, Any]:
        supervisor_token = os.environ.get("SUPERVISOR_TOKEN", "")
        if not supervisor_token:
            return {"available": False, "reason": "Home Assistant API access is unavailable."}

        headers = {"Authorization": f"Bearer {supervisor_token}"}
        try:
            async with ClientSession(timeout=ClientTimeout(total=8)) as session:
                async with session.get("http://supervisor/core/api/states", headers=headers) as response:
                    response.raise_for_status()
                    states = await response.json()
        except Exception as error:  # Never expose internal token or endpoint details.
            LOGGER.warning("Home Assistant context request failed: %s", type(error).__name__)
            return {"available": False, "reason": "Home Assistant context is temporarily unavailable."}

        return summarize_states(states)

    async def ask_openai(self, message: str, context: dict[str, Any]) -> str:
        input_text = json.dumps(
            {"message": message, "context": context},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        payload = {
            "model": self.configuration.model,
            "store": False,
            "instructions": SYSTEM_INSTRUCTIONS,
            "input": input_text,
            "max_output_tokens": 500,
            "text": {"verbosity": "low"},
        }
        headers = {
            "Authorization": f"Bearer {self.configuration.openai_api_key}",
            "Content-Type": "application/json",
        }

        try:
            async with ClientSession(timeout=self.timeout) as session:
                async with session.post(
                    "https://api.openai.com/v1/responses",
                    headers=headers,
                    json=payload,
                ) as response:
                    data = await response.json(content_type=None)
                    if response.status >= 400:
                        LOGGER.warning("OpenAI request failed with HTTP %s", response.status)
                        raise web.HTTPBadGateway(text="HomeAI could not complete that request.")
        except web.HTTPException:
            raise
        except Exception as error:
            LOGGER.warning("OpenAI request failed: %s", type(error).__name__)
            raise web.HTTPBadGateway(text="HomeAI could not reach its AI provider.") from error

        text = response_text(data)
        if not text:
            raise web.HTTPBadGateway(text="HomeAI returned no readable response.")
        return text


def sanitize_context(value: dict[str, Any]) -> dict[str, Any]:
    """Bound application-provided context to a small JSON-safe payload."""
    cleaned: dict[str, Any] = {}
    for key, item in value.items():
        if not isinstance(key, str) or len(key) > 80:
            continue
        if isinstance(item, str):
            cleaned[key] = item[:800]
        elif isinstance(item, (int, float, bool)) or item is None:
            cleaned[key] = item
        elif isinstance(item, list):
            cleaned[key] = [str(entry)[:240] for entry in item[:20]]
    serialized = json.dumps(cleaned, ensure_ascii=False)
    return cleaned if len(serialized) <= MAX_CONTEXT_CHARACTERS else {}


def summarize_states(states: list[dict[str, Any]]) -> dict[str, Any]:
    """Create a conservative summary; never forward raw entities or camera data."""
    summary: dict[str, Any] = {"available": True}
    lights = [item for item in states if item.get("entity_id", "").startswith(("light.", "switch."))]
    summary["lighting"] = {
        "controls": len(lights),
        "on": sum(item.get("state") == "on" for item in lights),
    }

    for prefix, key in (("weather.", "weather"), ("climate.", "climate"), ("alarm_control_panel.", "alarm")):
        entity = next((item for item in states if item.get("entity_id", "").startswith(prefix)), None)
        if entity:
            attributes = entity.get("attributes", {})
            summary[key] = {
                "state": str(entity.get("state", "unknown"))[:80],
                "name": str(attributes.get("friendly_name", key.title()))[:80],
            }

    locks = [item for item in states if item.get("entity_id", "").startswith("lock.")]
    summary["locks"] = {"count": len(locks), "unlocked": sum(item.get("state") == "unlocked" for item in locks)}
    return summary


def response_text(response: Any) -> str:
    if not isinstance(response, dict):
        return ""
    direct = response.get("output_text")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    fragments: list[str] = []
    for item in response.get("output", []):
        if not isinstance(item, dict):
            continue
        for content in item.get("content", []):
            if isinstance(content, dict) and content.get("type") == "output_text":
                text = content.get("text")
                if isinstance(text, str):
                    fragments.append(text)
    return "\n".join(fragments).strip()


def create_app(configuration: GatewayConfiguration) -> web.Application:
    gateway = HomeAIGateway(configuration)
    app = web.Application(middlewares=[security_headers], client_max_size=MAX_REQUEST_BYTES)
    app.router.add_get("/health", gateway.health)
    app.router.add_get("/v1/home-context", gateway.home_context)
    app.router.add_post("/v1/chat", gateway.chat)
    return app


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    configuration = load_configuration()
    if configuration.is_valid:
        LOGGER.info("HomeAI Gateway started in read-only mode; home context enabled=%s", configuration.home_context_enabled)
    else:
        LOGGER.warning("HomeAI Gateway is waiting for valid configuration.")
    web.run_app(create_app(configuration), host="0.0.0.0", port=8099, access_log=None)


if __name__ == "__main__":
    main()
