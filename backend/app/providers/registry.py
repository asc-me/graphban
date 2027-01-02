"""AI provider registry — the catalog the Settings UI lists and the provider layer
resolves against. One entry per provider; `kind` picks the adapter:

- `stub`     — deterministic offline (no config)
- `anthropic`— native Claude SDK
- `openai`   — any OpenAI-compatible /chat/completions API (OpenAI, Groq, DeepSeek,
               Mistral, xAI, Gemini's compat endpoint, the CN labs, the hosted
               open-weights providers) — base_url + api_key + model
- `ollama`   — local/self-hosted Ollama (base_url, optional bearer for a Caddy-guarded
               endpoint, chat + embedding models)

`embeds` marks providers that can also serve embeddings. NOTE: switching the embedding
provider/model changes the vector dimension, so it stays a deploy-time choice (EMBED_PROVIDER
+ EMBED_DIM) — only the base_url/model are read from this config.

Optional `models` lists the selectable chat models the picker offers for a provider (e.g.
xAI's general `grok-4.5` and coding-tuned `grok-build-0.1`); when absent the picker offers
just `chat_model`. `chat_model` remains the out-of-box default.
"""
from __future__ import annotations

PROVIDERS: list[dict] = [
    # `serves` names what model type(s) this provider entry can serve: "chat", "embed",
    # "decide", or a comma-separated combination. `embeds` is derived from it for backward
    # compatibility with code that reads the boolean (GRPH-895).
    {"id": "stub", "label": "Offline stub", "kind": "stub", "serves": "chat,embed",
     "embeds": True,
     "base_url": "", "chat_model": "", "embed_model": "", "auth": False},
    {"id": "anthropic", "label": "Anthropic", "kind": "anthropic", "serves": "chat",
     "embeds": False,
     "base_url": "", "chat_model": "claude-opus-4-8", "embed_model": "", "auth": True},
    {"id": "openai", "label": "OpenAI", "kind": "openai", "serves": "chat,embed",
     "embeds": True,
     "base_url": "https://api.openai.com/v1", "chat_model": "gpt-4o-mini",
     "embed_model": "text-embedding-3-small", "auth": True},
    {"id": "gemini", "label": "Google Gemini", "kind": "openai", "serves": "chat,embed",
     "embeds": True,
     "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
     "chat_model": "gemini-2.0-flash", "embed_model": "text-embedding-004", "auth": True},
    {"id": "xai", "label": "xAI Grok", "kind": "openai", "serves": "chat",
     "embeds": False,
     "base_url": "https://api.x.ai/v1", "chat_model": "grok-4.5",
     "models": ["grok-4.5", "grok-build-0.1"], "embed_model": "", "auth": True},
    {"id": "groq", "label": "Groq", "kind": "openai", "serves": "chat",
     "embeds": False,
     "base_url": "https://api.groq.com/openai/v1", "chat_model": "llama-3.3-70b-versatile",
     "embed_model": "", "auth": True},
    {"id": "deepseek", "label": "DeepSeek", "kind": "openai", "serves": "chat",
     "embeds": False,
     "base_url": "https://api.deepseek.com/v1", "chat_model": "deepseek-chat", "embed_model": "", "auth": True},
    {"id": "mistral", "label": "Mistral", "kind": "openai", "serves": "chat",
     "embeds": False,
     "base_url": "https://api.mistral.ai/v1", "chat_model": "mistral-large-latest", "embed_model": "", "auth": True},
    {"id": "ollama", "label": "Ollama", "kind": "ollama", "serves": "chat,embed",
     "embeds": True,
     "base_url": "http://localhost:11434", "chat_model": "qwen2.5-coder",
     "embed_model": "nomic-embed-text", "auth": True},
    # GRPH-625. The CN labs and the hosted open-weights providers, all OpenAI-compat wire —
    # registry entries, not new adapters. `chat_model`/`models` are best-known-at-filing
    # defaults, NOT gospel: every one of them is checked against the provider's live
    # /v1/models on save (probe.known_models), and a wrong guess surfaces there as a 422
    # that lists what the provider actually offers. That is why the list errs toward
    # long-lived aliases (qwen-plus, kimi-latest) over dated snapshot names.
    {"id": "qwen", "label": "Qwen (DashScope)", "kind": "openai", "serves": "chat",
     "embeds": False,
     "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
     "chat_model": "qwen-plus", "models": ["qwen-plus", "qwen-max", "qwen-turbo"],
     # DashScope's qwen3.x reasons before answering unless told not to; the adapter
     # discards the reasoning but it is still billed and slow (GRPH-1357). `extra_body`
     # is merged into every chat request body for this provider.
     "extra_body": {"enable_thinking": False},
     "embed_model": "", "auth": True},
    {"id": "kimi", "label": "Kimi (Moonshot)", "kind": "openai", "serves": "chat",
     "embeds": False,
     "base_url": "https://api.moonshot.ai/v1", "chat_model": "kimi-latest",
     "embed_model": "", "auth": True},
    {"id": "glm", "label": "GLM (Z.ai)", "kind": "openai", "serves": "chat",
     "embeds": False,
     "base_url": "https://api.z.ai/api/paas/v4", "chat_model": "glm-4.5",
     "models": ["glm-4.5", "glm-4.5-air"], "embed_model": "", "auth": True},
    {"id": "minimax", "label": "MiniMax", "kind": "openai", "serves": "chat",
     "embeds": False,
     "base_url": "https://api.minimax.io/v1", "chat_model": "MiniMax-M2",
     "embed_model": "", "auth": True},
    {"id": "openrouter", "label": "OpenRouter", "kind": "openai", "serves": "chat",
     "embeds": False,
     "base_url": "https://openrouter.ai/api/v1", "chat_model": "anthropic/claude-sonnet-5",
     # Verified live against openrouter.ai/api/v1/models on 2026-09-01 (its listing is
     # public, so these are the only defaults here checked by evidence and not by memory).
     "models": ["anthropic/claude-sonnet-5", "openai/gpt-5.6-luna", "moonshotai/kimi-k3",
                "z-ai/glm-5.3", "deepseek/deepseek-v4-pro-0813"],
     "embed_model": "", "auth": True},
    {"id": "together", "label": "Together AI", "kind": "openai", "serves": "chat",
     "embeds": False,
     "base_url": "https://api.together.xyz/v1", "chat_model": "deepseek-ai/DeepSeek-V3",
     "embed_model": "", "auth": True},
    {"id": "fireworks", "label": "Fireworks AI", "kind": "openai", "serves": "chat",
     "embeds": False,
     # No default model: Fireworks serves per-account endpoints, so guessing a public id
     # here would be a wrong guess on half the deployments. The form requires the operator
     # to name one and the probe checks it.
     "base_url": "https://api.fireworks.ai/inference/v1", "chat_model": "",
     "embed_model": "", "auth": True},
    {"id": "perplexity", "label": "Perplexity", "kind": "openai", "serves": "chat",
     "embeds": False,
     # /v1 was 401 (routed) where bare /models was 404 (unknown), and the quickstart
     # documents /router/v1/chat/completions — probed 2026-09-01.
     "base_url": "https://api.perplexity.ai/router/v1", "chat_model": "sonar-pro",
     "models": ["sonar-pro", "sonar"], "embed_model": "", "auth": True},
    {"id": "cohere", "label": "Cohere", "kind": "openai", "serves": "chat",
     "embeds": False,
     "base_url": "https://api.cohere.com/v2", "chat_model": "command-a-03-2025",
     "models": ["command-a-03-2025", "command-r-plus"], "embed_model": "", "auth": True},
    # GRPH-3783 (PRD GRPH-P178). Five more OpenAI-compatible providers. `key_url` is where a
    # person gets a key; `models_path` is how to ask for the model list (relative to
    # `base_url`). A key-only provider asks only for a key — the address is "Advanced".
    {"id": "openscale", "label": "OpenScale", "kind": "openai", "serves": "chat",
     "embeds": False,
     "base_url": "https://api.openscale.so/v1", "chat_model": "",
     "embed_model": "", "auth": True, "key_url": "https://openscale.so",
     "models_path": "/models"},
    {"id": "huggingface", "label": "Hugging Face", "kind": "openai", "serves": "chat",
     "embeds": False,
     "base_url": "https://router.huggingface.co/v1", "chat_model": "",
     "embed_model": "", "auth": True,
     "key_url": "https://huggingface.co/settings/tokens", "models_path": "/models"},
    {"id": "nvidia", "label": "NVIDIA", "kind": "openai", "serves": "chat",
     "embeds": False,
     "base_url": "https://integrate.api.nvidia.com/v1", "chat_model": "",
     "embed_model": "", "auth": True, "key_url": "https://build.nvidia.com/settings/api-keys",
     "models_path": "/models"},
    {"id": "vercel", "label": "Vercel AI Gateway", "kind": "openai", "serves": "chat",
     "embeds": False,
     "base_url": "https://ai-gateway.vercel.sh/v1", "chat_model": "",
     "embed_model": "", "auth": True,
     "key_url": "https://vercel.com/dashboard/ai-gateway/api-keys", "models_path": "/models"},
    {"id": "cerebras", "label": "Cerebras", "kind": "openai", "serves": "chat",
     "embeds": False,
     "base_url": "https://api.cerebras.ai/v1", "chat_model": "",
     "embed_model": "", "auth": True, "key_url": "https://cloud.cerebras.ai/platform",
     "models_path": "/models"},
    # The generic shape of the `openai` kind finally gets an entry: vLLM, LM Studio,
    # llama.cpp's server, an internal LiteLLM gateway — anything that speaks the wire but
    # has no business being in a shipped catalogue. Empty base_url + the visible endpoint
    # field IS the feature; adding a provider per local server is what this replaces.
    {"id": "custom", "label": "Custom (OpenAI-compat)", "kind": "openai", "serves": "chat",
     "embeds": False,
     "base_url": "", "chat_model": "", "embed_model": "", "auth": True},
    # GRPH-895 (PRD-45 S1). The third model type: a decider speaks /v1/systemone, not
    # /chat/completions. Two entries share the kind — one for a self-host laya box (no
    # default base_url; the operator names their host), one for TypeSafe's cloud (fixed
    # base_url, bearer auth, `chat_model` reused as the model/head name). `embeds` is
    # always false: a decider embeds nothing.
    {"id": "systemone", "label": "System One (self-host)", "kind": "systemone",
     "serves": "decide", "embeds": False,
     "base_url": "", "chat_model": "", "embed_model": "", "auth": True},
    {"id": "typesafe", "label": "TypeSafe AI", "kind": "systemone",
     "serves": "decide", "embeds": False,
     "base_url": "https://api.typesafe.ai", "chat_model": "jev-1.13.0",
     "embed_model": "", "auth": True},
    # GRPH-P107 D1. A stored logistic regression, evaluated in-process. It serves only the
    # `delegation.tier` job; `platform` refuses it on every other decider role. The
    # credential's model slot (or the role pointer's `head`) names the scorer.
    {"id": "tier_scorer", "label": "Tier scorer (in-process)", "kind": "tier_scorer",
     "serves": "decide", "embeds": False,
     "base_url": "", "chat_model": "", "embed_model": "", "auth": False},
]

_BY_ID = {p["id"]: p for p in PROVIDERS}
OPENAI_COMPAT = {p["id"] for p in PROVIDERS if p["kind"] == "openai"}

# GRPH-P106 Server provider. A host-side harness bridge (`gban harness serve`) answering for
# Claude Code or the Grok CLI. Deliberately NOT in `PROVIDERS`: that list is the static
# catalog every server shows, and a harness is offered only when a machine on the server's
# own host reports its bridge available (`services.machines.harness_offer`, D1/D5). A shared
# box therefore never lists it. It is a credential kind all the same, so it resolves through
# the ordinary credential and `chat_roles` paths.
LOCAL_HARNESS = "local_harness"
#: The model of a `local_harness` credential names the harness (D6: Codex is not offered).
HARNESS_MODELS = {"claude": "Claude Code", "grok": "Grok CLI"}
_LOCAL_HARNESS_ENTRY = {
    "id": LOCAL_HARNESS, "label": "Local harness", "kind": LOCAL_HARNESS, "serves": "chat",
    "embeds": False, "base_url": "http://host.docker.internal:18765/v1", "chat_model": "",
    "models": list(HARNESS_MODELS), "embed_model": "", "auth": True,
}
IDS = set(_BY_ID) | {LOCAL_HARNESS}


def get(pid: str) -> dict | None:
    if pid == LOCAL_HARNESS:
        return _LOCAL_HARNESS_ENTRY
    return _BY_ID.get(pid)


def is_local_harness(pid: str) -> bool:
    return pid == LOCAL_HARNESS


def is_openai_compat(pid: str) -> bool:
    return pid in OPENAI_COMPAT


def kind(pid: str) -> str:
    p = get(pid)
    return p["kind"] if p else "stub"


def serves(pid: str) -> str:
    """What model type(s) this provider serves: 'chat', 'embed', 'decide', or a combo.

    Falls back to deriving from `embeds` for entries that predate the `serves` field.
    """
    p = get(pid)
    if not p:
        return "chat"
    s = p.get("serves", "")
    if s:
        return s
    return "chat,embed" if p.get("embeds") else "chat"


def serves_decide(pid: str) -> bool:
    """Whether this provider entry can serve as a decider (GRPH-895)."""
    return "decide" in serves(pid)


# ---- Can this provider be ASKED what models it has? (GRPH-485) -------------------------
#
# `kind` decides. Ollama lists at `/api/tags`; every OpenAI-compatible endpoint lists at
# `/v1/models`. Anthropic has no listing endpoint and the stub has no models, so both
# answer "cannot be asked" rather than "has none" — a distinction the caller must keep,
# because refusing every model on a provider that simply cannot enumerate would make the
# check worse than its absence.
LISTS_MODELS = {p["id"] for p in PROVIDERS if p["kind"] in ("ollama", "openai", "systemone")}
