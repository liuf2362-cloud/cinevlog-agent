"""
OpenAI-Compatible Vision LLM (VLM) keyframe semantic analyzer.
Works with GLM-4.6V-Flash, Qwen-VL, GPT-4o, Gemini OpenAI-compatible endpoints, or local vLLM/Ollama VLMs.
"""

import base64
import json
import os
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional


DEFAULT_VISION_PROMPT = (
    "你是一位专业旅行Vlog剪辑师。请简洁描述这张视频抽帧画面的内容，"
    "并标注：镜头景别(远景/全景/中景/近景/特写)、运镜方式(固定/平稳推进/手持街拍)、画面氛围。"
    "请严格输出JSON对象：{\"description\": \"...\", \"shot_type\": \"...\", \"camera\": \"...\", \"mood\": \"...\"}"
)

# Default backup provider: Alibaba Bailian (DashScope) OpenAI-compatible endpoint
DASHSCOPE_COMPAT_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
DASHSCOPE_DEFAULT_MODEL = "qwen-vl-max"


def sample_keyframes_720p(video_path: str, duration_sec: float, out_dir: str) -> List[Dict[str, Any]]:
    """
    Adaptive keyframe sampling strategy:
      - <= 20s -> 3 frames (start / middle / end)
      - 20-60s -> 5 frames
      - > 60s  -> every 15s (capped at 8 frames per clip to save tokens)
    """
    if duration_sec <= 20.0:
        n_samples = 3
    elif duration_sec <= 60.0:
        n_samples = 5
    else:
        n_samples = min(8, max(5, int(duration_sec // 15)))

    timestamps = [
        round(duration_sec * (i + 0.5) / n_samples, 1)
        for i in range(n_samples)
    ]

    sampled = []
    for idx, ts in enumerate(timestamps):
        jpg_path = os.path.join(out_dir, f"frame_{idx:02d}.jpg")
        cmd = [
            "ffmpeg", "-y", "-v", "error",
            "-ss", str(ts),
            "-i", video_path,
            "-vf", "scale=1280:-2",
            "-frames:v", "1",
            "-q:v", "3",
            jpg_path,
        ]
        subprocess.run(cmd, check=False)
        if os.path.isfile(jpg_path):
            sampled.append({"timestamp": ts, "path": jpg_path})
    return sampled


def resolve_vision_providers(
    api_key: Optional[str] = None,
    api_url: Optional[str] = None,
    model: Optional[str] = None,
) -> List[Dict[str, str]]:
    """
    Build an ordered list of vision providers:
      1) Primary provider: explicit args / VISION_API_URL + VISION_MODEL + VISION_API_KEY
         (falls back to local Ollama when none is set)
      2) Optional backup provider: VISION_FALLBACK_API_KEY (or DASHSCOPE_API_KEY).
         Defaults to Alibaba Bailian / DashScope compatible-mode + qwen-vl-max.
         Override endpoint/model with VISION_FALLBACK_API_URL / VISION_FALLBACK_MODEL.
    """
    providers: List[Dict[str, str]] = []

    key = api_key or os.environ.get("VISION_API_KEY") or os.environ.get("OPENAI_API_KEY")
    endpoint = api_url or os.environ.get("VISION_API_URL")
    vlm_model = model or os.environ.get("VISION_MODEL")

    if not key and not endpoint:
        providers.append({
            "name": "primary",
            "endpoint": "http://127.0.0.1:11434/v1/chat/completions",
            "api_key": "ollama",
            "model": vlm_model or "qwen2.5vl:7b",
        })
    else:
        endpoint = endpoint or "https://open.bigmodel.cn/api/paas/v4/chat/completions"
        key = key or "EMPTY"
        vlm_model = vlm_model or "glm-4.6v-flash"
        providers.append({
            "name": "primary",
            "endpoint": endpoint,
            "api_key": key,
            "model": vlm_model,
        })

    fb_key = os.environ.get("VISION_FALLBACK_API_KEY") or os.environ.get("DASHSCOPE_API_KEY")
    fb_endpoint = os.environ.get("VISION_FALLBACK_API_URL") or DASHSCOPE_COMPAT_URL
    fb_model = os.environ.get("VISION_FALLBACK_MODEL") or DASHSCOPE_DEFAULT_MODEL
    if fb_key or os.environ.get("VISION_FALLBACK_API_URL"):
        fb_key = fb_key or "EMPTY"
        duplicate = any(
            p["endpoint"].rstrip("/") == fb_endpoint.rstrip("/")
            and p["model"] == fb_model
            and p["api_key"] == fb_key
            for p in providers
        )
        if not duplicate:
            providers.append({
                "name": "fallback",
                "endpoint": fb_endpoint,
                "api_key": fb_key,
                "model": fb_model,
            })

    return providers


def _call_vision_api(
    endpoint: str,
    key: str,
    vlm_model: str,
    img_b64: str,
    prompt: str,
    timeout: float = 45.0,
) -> str:
    payload = {
        "model": vlm_model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{img_b64}"}},
                    {"type": "text", "text": prompt},
                ],
            }
        ],
        "max_tokens": 250,
    }

    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace").strip()[:240]
        except Exception:
            pass
        raise RuntimeError(f"HTTP {exc.code} {detail}".strip()) from exc

    choices = body.get("choices") or []
    if not choices:
        raise RuntimeError(f"Unexpected response without choices: {str(body)[:200]}")
    message = choices[0].get("message") or {}
    content = (message.get("content") or "").strip()
    if not content:
        raise RuntimeError(f"Empty response content: {str(body)[:200]}")
    return content


def analyze_video_frames_vlm(
    video_path: str,
    duration_sec: float,
    api_key: Optional[str] = None,
    api_url: Optional[str] = None,
    model: Optional[str] = None,
    prompt: str = DEFAULT_VISION_PROMPT,
) -> List[Dict[str, Any]]:
    """
    Extract 720p keyframes from a video and analyze each frame via an OpenAI-compatible Vision API.
    Providers are tried in order (primary -> backup). If a provider fails (429 rate limit,
    timeout, 5xx, empty reply...), the next provider takes over for this and all remaining
    frames of the clip, so a saturated free model never blocks the render.

    Env:
      VISION_TIMEOUT_SEC        per-request timeout in seconds (default 45)
      VISION_FALLBACK_API_KEY   backup key (e.g. Alibaba Bailian DashScope key, or DASHSCOPE_API_KEY)
      VISION_FALLBACK_API_URL   backup endpoint (default DashScope compatible-mode URL)
      VISION_FALLBACK_MODEL     backup model (default qwen-vl-max)
    """
    providers = resolve_vision_providers(api_key=api_key, api_url=api_url, model=model)
    try:
        timeout = float(os.environ.get("VISION_TIMEOUT_SEC", "45") or 45)
    except ValueError:
        timeout = 45.0

    results: List[Dict[str, Any]] = []
    disabled: Dict[int, str] = {}
    used_fallback = False

    with tempfile.TemporaryDirectory(prefix="cinevlog_vlm_") as tmp_dir:
        frames = sample_keyframes_720p(video_path, duration_sec, tmp_dir)
        for item in frames:
            with open(item["path"], "rb") as f:
                img_b64 = base64.b64encode(f.read()).decode("ascii")

            content = None
            errors: List[str] = []
            active_provider = None
            for idx, provider in enumerate(providers):
                if idx in disabled:
                    errors.append(f"{provider['model']}: skipped after earlier failure ({disabled[idx]})")
                    continue
                try:
                    content = _call_vision_api(
                        provider["endpoint"], provider["api_key"], provider["model"],
                        img_b64, prompt, timeout=timeout,
                    )
                    active_provider = provider
                    break
                except Exception as exc:
                    msg = str(exc)
                    errors.append(f"{provider['model']} @ {provider['endpoint']}: {msg}")
                    # Skip this provider for the remaining frames of the current clip
                    disabled[idx] = msg[:160]
                    if idx < len(providers) - 1:
                        print(
                            f"[Vision] {provider['model']} 调用失败: {msg[:140]} -> 自动切换备用模型 {providers[idx + 1]['model']}",
                            file=sys.stderr,
                        )
                    else:
                        print(f"[Vision] {provider['model']} 调用失败: {msg[:140]}", file=sys.stderr)

            if content is None:
                raise RuntimeError(
                    "Vision VLM request failed on all configured providers:\n  - "
                    + "\n  - ".join(errors)
                    + "\n  [Local Model] Run `ollama pull qwen2.5vl:7b` (uses VISION_API_URL=http://127.0.0.1:11434/v1/chat/completions, VISION_MODEL=qwen2.5vl:7b).\n"
                    + "  [Add Backup] Fill in .env: VISION_FALLBACK_API_KEY=<Bailian/DashScope key> (optional VISION_FALLBACK_API_URL / VISION_FALLBACK_MODEL, default qwen-vl-max).\n"
                    + "  [Switch to Cloud API] Fill in .env:\n"
                    + "    - Zhipu Free : VISION_API_URL=https://open.bigmodel.cn/api/paas/v4/chat/completions | VISION_MODEL=glm-4.6v-flash | VISION_API_KEY=<key>\n"
                    + "    - DashScope  : VISION_API_URL=https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions | VISION_MODEL=qwen-vl-max | VISION_API_KEY=sk-xxx\n"
                    + "    - OpenAI     : VISION_API_URL=https://api.openai.com/v1/chat/completions | VISION_MODEL=gpt-4o | VISION_API_KEY=sk-xxx"
                )

            if active_provider is not None and active_provider["name"] == "fallback" and not used_fallback:
                used_fallback = True
                print(
                    f"[Vision] 主视觉模型不可用，本片已自动切到备用模型 {active_provider['model']} ({active_provider['endpoint']})",
                    file=sys.stderr,
                )

            parsed: Dict[str, Any] = {"time": item["timestamp"], "raw": content}
            try:
                start_brace = content.find("{")
                end_brace = content.rfind("}")
                if start_brace != -1 and end_brace != -1:
                    parsed.update(json.loads(content[start_brace : end_brace + 1]))
            except Exception:
                parsed["description"] = content

            results.append(parsed)

    return results
