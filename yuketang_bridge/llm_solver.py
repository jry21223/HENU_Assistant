"""OpenAI-compatible structured solver for quiz/exam takeover tasks."""
from __future__ import annotations

import base64
import json
import os
from typing import Any
from urllib.parse import urlsplit

import httpx


def resolve_llm_config(extras: dict[str, Any] | None) -> dict[str, str] | None:
    """Resolve active OpenAI-compatible model from extras or environment."""
    extras = extras if isinstance(extras, dict) else {}
    llm = extras.get("llm") if isinstance(extras.get("llm"), dict) else {}
    models = llm.get("models") if isinstance(llm.get("models"), list) else []
    for entry in models:
        if not isinstance(entry, dict) or entry.get("enabled") is not True:
            continue
        base_url = str(entry.get("baseURL") or "").strip().rstrip("/")
        api_key = str(entry.get("apiKey") or "").strip()
        model = str(entry.get("model") or "").strip()
        if base_url and api_key and model:
            return {"base_url": base_url, "api_key": api_key, "model": model}
    base_url = os.environ.get("YUKETANG_LLM_URL", "").strip().rstrip("/")
    api_key = os.environ.get("YUKETANG_LLM_KEY", "").strip()
    model = os.environ.get("YUKETANG_LLM_MODEL", "").strip()
    if base_url and api_key and model:
        return {"base_url": base_url, "api_key": api_key, "model": model}
    return None


def _composite_white_bg(ctype: str, raw: bytes) -> tuple[str, bytes]:
    """Composite transparent RGBA/LA/P images onto white RGB PNG so black text stays readable."""
    from io import BytesIO
    from PIL import Image

    with Image.open(BytesIO(raw)) as img:
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            rgba = img.convert("RGBA")
            bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            rgb = Image.alpha_composite(bg, rgba).convert("RGB")
            out = BytesIO()
            rgb.save(out, format="PNG")
            return "image/png", out.getvalue()
        return ctype, raw


def _image_part(url: str) -> dict[str, Any]:
    target = urlsplit(url)
    if (
        target.scheme != "https"
        or target.username
        or target.password
        or target.port not in (None, 443)
        or not (target.hostname or "").endswith((".yuketang.cn", ".xuetangx.com"))
    ):
        raise ValueError("unverified_question_image_url")
    with httpx.stream("GET", url, timeout=12, follow_redirects=False) as resp:
        resp.raise_for_status()
        ctype = resp.headers.get("Content-Type", "").split(";", 1)[0]
        if ctype not in {"image/jpeg", "image/png", "image/webp", "image/gif"}:
            raise ValueError("unsupported_question_image")
        buf = bytearray()
        for chunk in resp.iter_bytes():
            buf.extend(chunk)
            if len(buf) > 2_000_000:
                raise ValueError("question_image_too_large")
    raw = bytes(buf)
    if ctype == "image/png" or ctype == "image/webp":
        ctype, raw = _composite_white_bg(ctype, raw)
    return {"type": "image_url", "image_url": {"url": f"data:{ctype};base64,{base64.b64encode(raw).decode()}"}}


def solve_question(config: dict[str, str], question: dict[str, Any], *, timeout: float = 120.0) -> Any:
    """Call an OpenAI-compatible chat completions endpoint and validate with RainQuiz._answer."""
    from henu_plugin.yuketang_quiz import QuizError, RainQuiz

    qtype = question.get("type")
    if qtype == "FillBlank":
        blanks = {str(n): {"type": "string"} for n in question.get("blank_numbers", [])}
        shape: dict[str, Any] = {
            "type": "object",
            "properties": blanks,
            "required": list(blanks),
            "additionalProperties": False,
        }
    else:
        labels = [item["Label"] for item in question.get("choices", [])]
        shape = {
            "type": "array",
            "items": {"type": "string", "enum": labels},
            "minItems": 1,
            "maxItems": 1 if qtype == "MultipleChoice" else len(labels),
        }
    schema = {
        "type": "object",
        "properties": {"answer": shape},
        "required": ["answer"],
        "additionalProperties": False,
    }

    text = json.dumps({k: v for k, v in question.items() if k != "image_urls"}, ensure_ascii=False)
    content: list[dict[str, Any]] = [{"type": "text", "text": text}]
    urls = list(question.get("image_urls", []))
    choices = list(question.get("choices", []))
    if (
        choices
        and len(urls) == 1 + len(choices)
        and not any(c.get("ImageURLs") for c in choices)
    ):
        content.append({"type": "text", "text": "Question stem image:"})
        content.append(_image_part(urls[0]))
        for choice, url in zip(choices, urls[1:]):
            content.append({"type": "text", "text": f"Option {choice['Label']} image:"})
            content.append(_image_part(url))
    else:
        for idx, url in enumerate(urls, 1):
            content.append({"type": "text", "text": f"Image {idx}:"})
            content.append(_image_part(url))
    for choice in question.get("choices", []):
        images = choice.get("ImageURLs", [])
        if images:
            content.append({"type": "text", "text": f"Images for option {choice['Label']}"})
            for url in images:
                content.append(_image_part(url))

    messages = [
        {
            "role": "system",
            "content": (
                "Solve this Rain Classroom question. Return strictly valid JSON matching the schema. "
                "For FillBlank map each exact blank number string to the answer string. "
                "For choice questions return valid option label strings."
            ),
        },
        {"role": "user", "content": content},
    ]
    endpoint = config["base_url"] + "/chat/completions"
    headers = {"Authorization": f"Bearer {config['api_key']}"}
    formats = [
        {"type": "json_schema", "json_schema": {"name": "rain_answer", "strict": True, "schema": schema}},
        {"type": "json_object"},
    ]
    with httpx.Client(timeout=timeout) as client:
        for attempt, fmt in enumerate(formats):
            resp = client.post(
                endpoint,
                headers=headers,
                json={
                    "model": config["model"],
                    "messages": messages,
                    "response_format": fmt,
                    "temperature": 0.1 + 0.2 * attempt,
                    "max_tokens": 4096,
                },
            )
            resp.raise_for_status()
            try:
                choice = resp.json()["choices"][0]
                if choice.get("finish_reason") == "length":
                    continue
                parsed = json.loads(choice["message"]["content"])
                answer = parsed.get("answer") if isinstance(parsed, dict) and "answer" in parsed else parsed
                if qtype == "FillBlank" and isinstance(answer, dict):
                    answer = {k: str(v) if type(v) in {int, float} else v for k, v in answer.items()}
                return RainQuiz._answer(question, answer)
            except (KeyError, IndexError, TypeError, ValueError, QuizError):
                continue
    raise RuntimeError(f"llm_no_valid_answer_q{question.get('number')}")
