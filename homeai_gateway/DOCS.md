# HomeAI Gateway

HomeAI Gateway is a private, local-network bridge between PalousOS and a local
Ollama model running in Home Assistant. It starts in **read-only** mode.

## What it does

- Accepts authenticated chat requests from PalousOS.
- Optionally produces a minimized Home Assistant summary: lighting counts,
  weather state, climate state, alarm state, and lock counts.
- Sends the request only to the configured local Ollama endpoint.
- Returns text only.

## What it does not do

- It cannot call Home Assistant services.
- It cannot arm/disarm, unlock, change lighting, or schedule anything.
- It does not forward camera streams, camera images, raw entity lists, Home
  Assistant credentials, or Supervisor tokens to the model.

## Configuration

1. Install the Ollama Home Assistant add-on and download a local model, such as
   `qwen3:1.7b`.
2. Generate a separate random gateway token with at least 32 characters.
3. In the add-on Configuration tab, set `gateway_token`, `ollama_url`, and
   `model`. The default `ollama_url` is the internal Home Assistant add-on URL
   `http://76e18fb5-ollama:11434`.
4. Keep port `8099` local to your LAN. Do not create a router port forward.

`home_context_enabled` may be disabled to require PalousOS to send all approved
context explicitly.

## PalousOS connection contract

`GET /health` reports whether the gateway is configured. `POST /v1/chat` and
`GET /v1/home-context` require:

```text
Authorization: Bearer <gateway_token>
```

Example request body:

```json
{
  "message": "How is the house doing?",
  "include_home_context": true,
  "context": {
    "calendar": ["Recycling Thursday"],
    "weather_summary": "93 degrees and clear"
  }
}
```

## Security notes

- The add-on uses Home Assistant's internal API proxy only when the optional
  context summary is requested.
- The Supervisor token stays in the container and is never logged or returned.
- The in-memory request limiter resets when the add-on restarts.
- Do not expose the Ollama port or gateway port to the public internet.
