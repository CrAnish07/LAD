"""Provider-specific log classifiers used by the analysis worker pool."""
import os
import json
from pathlib import Path
from dotenv import find_dotenv, load_dotenv
from google import genai
from google.genai import types

load_dotenv(find_dotenv())

SYSTEM_INSTRUCTIONS = """
You are a Site Reliability / Systems Assistant. Classify the supplied live log
entry itself, using retrieved log snippets as supporting context.

Detect whether the entry indicates an anomaly. If it does, identify the error
type, suggest a fix, and provide useful commands. Treat clear failures,
timeouts, connection errors, and critical conditions as anomalies unless the
entry shows they were expected or recovered.

Return only a JSON object with these keys:
- anomaly_detected (true or false)
- error_type (string or "none")
- suggested_fix (string or "none")
- commands (list of strings or [])
- explanation (short reasoning)
- confidence (low, medium, or high)
"""


def _prompt(inputs):
    """Build the structured prompt sent to a configured log-analysis model."""
    return f"""LOG ENTRY TO ANALYZE:
{inputs['query']}

RELATED LOG SNIPPETS:
{inputs['context'] or '(No related entries yet; classify the log entry itself.)'}
"""


# Every classifier is expected to return JSON text with the keys listed in
# SYSTEM_INSTRUCTIONS, so main.py can treat all providers the same way.
def get_analyzers():
    """Return configured model workers as {worker_name: (model_id, callable)}.

    Configure ANALYSIS_WORKERS as comma-separated provider/model pairs, for
    example: gemini:gemini-3.8-flash,groq:qwen/qwen3.8-27b,
    nanogpt:openai/gpt-6.1-sol,cloudflare:@cf/cloudflare/clairic,
    requesty:nvidia/nemotron-3.5-lightning-30b-a3b,
    openrouter:recursive/flint-v1.0:free.
    """
    # Models saved from the dashboard override ANALYSIS_WORKERS. The worker
    # pool is built once at startup, so a change takes effect after a restart.
    settings_path = Path(__file__).resolve().parent.parent / "config" / "model_settings.json"
    configured = os.getenv(
        "ANALYSIS_WORKERS",
        "gemini:gemini-3.8-flash,groq:qwen/qwen3.8-27b",
    )
    try:
        saved_settings = json.loads(settings_path.read_text(encoding="utf-8"))
        if isinstance(saved_settings.get("workers"), list) and saved_settings["workers"]:
            configured = ",".join(saved_settings["workers"])
    except (FileNotFoundError, json.JSONDecodeError, AttributeError):
        pass
    workers = {}
    for item in configured.split(","):
        item = item.strip()
        if not item:
            continue
        # Split at the first colon only: model IDs such as "...:free" contain colons.
        provider, separator, model = item.partition(":")
        if not separator or not model.strip():
            raise ValueError(f"Invalid ANALYSIS_WORKERS entry: {item!r}")
        provider, model = provider.strip().lower(), model.strip()
        worker_name = f"{provider}:{model}"

        # Each branch builds a classify(inputs) function for one provider. SDK retries
        # are turned off where configurable so main.py controls failover and backoff.
        # Default arguments (client=client, model=model) freeze this iteration's values;
        # without them every function would use the last model in the loop.
        if provider == "gemini":
            api_key = os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY")
            if not api_key:
                raise RuntimeError("Set GOOGLE_API_KEY to enable the Gemini analysis worker.")
            client = genai.Client(
                api_key=api_key,
                http_options=types.HttpOptions(
                    # This SDK expects milliseconds.
                    timeout=60_000,
                    retry_options=types.HttpRetryOptions(attempts=1),
                ),
            )

            def classify_gemini(inputs, client=client, model=model):
                result = client.models.generate_content(
                    model=model,
                    contents=_prompt(inputs),
                    config=types.GenerateContentConfig(
                        system_instruction=SYSTEM_INSTRUCTIONS,
                        # Ask Gemini for JSON output directly.
                        response_mime_type="application/json",
                        max_output_tokens=500,
                    ),
                )
                if not result.text:
                    raise RuntimeError("Gemini completed without returning classification text.")
                return result.text

            workers[worker_name] = (model, classify_gemini)
        elif provider == "groq":
            api_key = os.getenv("GROQ_API_KEY")
            if not api_key:
                raise RuntimeError("Set GROQ_API_KEY to enable the Groq analysis worker.")
            # Optional providers import their client library only when configured.
            from groq import Groq

            client = Groq(api_key=api_key, timeout=60.0, max_retries=0)

            def classify_groq(inputs, client=client, model=model):
                result = client.chat.completions.create(
                    model=model,
                    messages=[
                        {"role": "system", "content": SYSTEM_INSTRUCTIONS},
                        {"role": "user", "content": _prompt(inputs)},
                    ],
                    response_format={"type": "json_object"},
                    temperature=0.2,
                    max_completion_tokens=500,
                )
                content = result.choices[0].message.content
                if not content:
                    raise RuntimeError("Groq completed without returning classification text.")
                return content

            workers[worker_name] = (model, classify_groq)
        elif provider == "nanogpt":
            api_key = os.getenv("NANOGPT_API_KEY")
            if not api_key:
                raise RuntimeError("Set NANOGPT_API_KEY to enable the NanoGPT analysis worker.")
            # NanoGPT, Requesty, OpenRouter and local servers all speak the OpenAI API,
            # so they differ mainly in base URL and credentials. JSON is requested
            # in the prompt.
            from openai import OpenAI

            client = OpenAI(
                api_key=api_key,
                base_url=os.getenv("NANOGPT_BASE_URL", "https://nano-gpt.com/api/v1"),
                timeout=60.0,
                max_retries=0,
            )

            def classify_nanogpt(inputs, client=client, model=model):
                result = client.chat.completions.create(
                    model=model,
                    messages=[
                        {"role": "system", "content": SYSTEM_INSTRUCTIONS + " Return valid JSON only; do not use Markdown."},
                        {"role": "user", "content": _prompt(inputs)},
                    ],
                    temperature=0.2,
                    max_tokens=500,
                )
                content = result.choices[0].message.content
                if not content:
                    raise RuntimeError("NanoGPT completed without returning classification text.")
                return content

            workers[worker_name] = (model, classify_nanogpt)
        elif provider == "requesty":
            api_key = os.getenv("REQUESTY_API_KEY")
            if not api_key:
                raise RuntimeError("Set REQUESTY_API_KEY to enable the Requesty analysis worker.")
            from openai import OpenAI

            client = OpenAI(
                api_key=api_key,
                base_url=os.getenv("REQUESTY_BASE_URL", "https://router.requesty.ai/v1"),
                timeout=60.0,
                max_retries=0,
            )

            def classify_requesty(inputs, client=client, model=model):
                result = client.chat.completions.create(
                    model=model,
                    messages=[
                        {"role": "system", "content": SYSTEM_INSTRUCTIONS + " Return valid JSON only; do not use Markdown."},
                        {"role": "user", "content": _prompt(inputs)},
                    ],
                    temperature=0.2,
                    max_tokens=500,
                )
                content = result.choices[0].message.content
                if not content:
                    raise RuntimeError("Requesty completed without returning classification text.")
                return content

            workers[worker_name] = (model, classify_requesty)
        elif provider == "openrouter":
            api_key = os.getenv("OPENROUTER_API_KEY")
            if not api_key:
                raise RuntimeError("Set OPENROUTER_API_KEY to enable the OpenRouter analysis worker.")
            from openai import OpenAI

            client = OpenAI(
                api_key=api_key,
                base_url=os.getenv("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1"),
                timeout=60.0,
                max_retries=0,
            )

            def classify_openrouter(inputs, client=client, model=model):
                result = client.chat.completions.create(
                    model=model,
                    messages=[
                        {"role": "system", "content": SYSTEM_INSTRUCTIONS + " Return valid JSON only; do not use Markdown."},
                        {"role": "user", "content": _prompt(inputs)},
                    ],
                    temperature=0.2,
                    max_tokens=500,
                )
                content = result.choices[0].message.content
                if not content:
                    raise RuntimeError("OpenRouter completed without returning classification text.")
                return content

            workers[worker_name] = (model, classify_openrouter)
        elif provider == "local":
            # OpenAI-compatible local inference servers (vLLM, llama.cpp, LM Studio, etc.)
            # can be exposed through LOCAL_LLM_BASE_URL. The supplied default is the
            # user's Cloudflare tunnel; keep its API path configurable for other servers.
            from openai import OpenAI

            client = OpenAI(
                api_key=os.getenv("LOCAL_LLM_API_KEY") or "not-needed",
                base_url=os.getenv(
                    "LOCAL_LLM_BASE_URL",
                    "https://arbitrary-knee-efficiency-intro.trycloudflare.com/v1",
                ),
                timeout=60.0,
                max_retries=0,
            )

            def classify_local(inputs, client=client, model=model):
                result = client.chat.completions.create(
                    model=model,
                    messages=[
                        {"role": "system", "content": SYSTEM_INSTRUCTIONS + " Return valid JSON only; do not use Markdown."},
                        {"role": "user", "content": _prompt(inputs)},
                    ],
                    temperature=0.2,
                    max_tokens=500,
                )
                content = result.choices[0].message.content
                if not content:
                    raise RuntimeError("Local inference server completed without returning classification text.")
                return content

            workers[worker_name] = (model, classify_local)
        elif provider == "anthropic":
            api_key = os.getenv("ANTHROPIC_API_KEY")
            if not api_key:
                raise RuntimeError("Set ANTHROPIC_API_KEY to enable the Anthropic Claude worker.")
            import requests

            # Called over plain HTTP, so no Anthropic SDK is needed.
            def classify_anthropic(inputs, model=model, api_key=api_key):
                response = requests.post(
                    os.getenv("ANTHROPIC_BASE_URL", "https://api.anthropic.com") + "/v1/messages",
                    headers={
                        "x-api-key": api_key,
                        "anthropic-version": "2023-06-01",
                        "content-type": "application/json",
                    },
                    json={
                        "model": model,
                        "system": SYSTEM_INSTRUCTIONS,
                        "messages": [{"role": "user", "content": _prompt(inputs)}],
                        "max_tokens": 500,
                        "temperature": 0.2,
                    },
                    timeout=60,
                )
                response.raise_for_status()
                # The reply is a list of content blocks; keep only the text ones.
                blocks = response.json().get("content", [])
                content = "\n".join(block.get("text", "") for block in blocks if block.get("type") == "text")
                if not content:
                    raise RuntimeError("Anthropic completed without returning classification text.")
                return content

            workers[worker_name] = (model, classify_anthropic)
        elif provider == "cloudflare":
            account_id = os.getenv("CLOUDFLARE_ACCOUNT_ID")
            api_token = os.getenv("CLOUDFLARE_AUTH_TOKEN")
            if not account_id or not api_token:
                raise RuntimeError(
                    "Set CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_AUTH_TOKEN to enable Cloudflare Workers AI."
                )
            import requests

            # Clairic extracts named fields instead of writing an analysis, so this
            # function converts its answers into the JSON shape used by the other providers.
            def classify_cloudflare(inputs, model=model, account_id=account_id, api_token=api_token):
                state = inputs.get("state") or inputs["query"]
                url = f"https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run/{model}"
                response = requests.post(
                    url,
                    headers={"Authorization": f"Bearer {api_token}"},
                    json={
                        "model": "clairic",
                        "state": state,
                        "fields": {
                            "severity": {
                                "type": "text",
                                "instructions": "Extract the exact log severity level if present, such as ERROR, WARN, INFO, FATAL, or CRITICAL.",
                            },
                            "error_type": {
                                "type": "text",
                                "instructions": "Extract the exact exception or error type explicitly named in the log.",
                            },
                            "error_code": {
                                "type": "text",
                                "instructions": "Extract an explicit error code or identifier from the log, if present.",
                            },
                        },
                    },
                    timeout=60,
                )
                response.raise_for_status()
                payload = response.json()
                # The API can report errors in the body even when the HTTP status is OK.
                if payload.get("success") is False or payload.get("errors"):
                    raise RuntimeError(f"Cloudflare Workers AI error: {payload.get('errors')}")
                result = payload.get("result", payload)
                answers = result.get("answers", {})

                # Use the "guess" field when an answer has no "value".
                def answer_value(name):
                    answer = answers.get(name) or {}
                    return answer.get("value") or answer.get("guess")

                severity = answer_value("severity")
                error_type = answer_value("error_type")
                error_code = answer_value("error_code")
                severity_text = str(severity or "").upper()
                # Warnings and any extracted error type or code count as anomalies.
                is_anomaly = bool(
                    severity_text in {"ERROR", "FATAL", "CRITICAL", "PANIC", "ALERT", "EMERGENCY", "WARN", "WARNING"}
                    or error_type
                    or error_code
                )
                # Use the weakest field's confidence to stay cautious.
                confidence_values = [
                    answer.get("confidence")
                    for answer in answers.values()
                    if isinstance(answer, dict) and isinstance(answer.get("confidence"), (int, float))
                ]
                confidence = min(confidence_values) if confidence_values else 0
                extracted = ", ".join(
                    f"{name}={value}" for name, value in (
                        ("severity", severity), ("error_type", error_type), ("error_code", error_code)
                    ) if value
                )
                # Nothing extracted, or low confidence: ask a person to check.
                needs_review = not extracted or confidence < 0.6
                return json.dumps({
                    "anomaly_detected": is_anomaly,
                    "error_type": error_type or ("log_error" if is_anomaly else "none"),
                    "suggested_fix": "Clairic extracts structured fields but does not generate remediation advice.",
                    "commands": [],
                    "explanation": (
                        f"Clairic extracted {extracted}. Confidence: {confidence:.2f}."
                        if extracted else "Clairic found no explicit severity or error fields; manual review is needed."
                    ),
                    "confidence": "high" if confidence >= 0.85 else "medium" if confidence >= 0.6 else "low",
                    "needs_review": needs_review,
                })

            workers[worker_name] = (model, classify_cloudflare)
        else:
            raise ValueError(
                f"Unsupported analysis provider {provider!r}; use gemini, groq, nanogpt, requesty, openrouter, local, anthropic, or cloudflare."
            )

    if not workers:
        raise RuntimeError("ANALYSIS_WORKERS must configure at least one model worker.")
    return workers
