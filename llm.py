"""Lớp gọi LLM dùng chung, trả về dict theo JSON schema.

Chọn AI qua biến môi trường LLM_BACKEND (không đặt = tự dò, xem `detect_backend`):

| LLM_BACKEND | AI                         | Cần gì                                              |
|-------------|----------------------------|-----------------------------------------------------|
| claude-cli  | Claude qua Claude Code CLI | `claude` đã cài và đã login (không cần API key)     |
| anthropic   | Claude qua API             | ANTHROPIC_API_KEY (`api` là tên cũ, vẫn dùng được)  |
| openai      | ChatGPT (OpenAI API)       | OPENAI_API_KEY                                      |
| gemini      | Google Gemini              | GEMINI_API_KEY (hoặc GOOGLE_API_KEY)                |
| ollama      | Model chạy trên máy        | Ollama đang chạy, đã `ollama pull <model>`          |
| compatible  | API chuẩn OpenAI bất kỳ    | LLM_BASE_URL (+ LLM_API_KEY nếu dịch vụ yêu cầu)    |

Các biến khác:
- LLM_MODEL: tên model. Bỏ trống = model mặc định của backend.
  `--model sonnet|haiku|opus` được đổi sang model tương ứng của backend (mạnh / rẻ / mạnh nhất).
- LLM_BASE_URL, LLM_API_KEY: ghi đè địa chỉ và key cho mọi backend API (vd. OpenRouter, Azure, LM Studio).
- LLM_JSON_MODE=tools|prompt: cách ép AI trả JSON. Mặc định `tools` (function calling),
  tự chuyển sang `prompt` nếu model không hỗ trợ tool.
- LLM_OUTPUT_LANG: ngôn ngữ phần chữ tự do trong kết quả (mặc định Vietnamese).

Kiểm tra cấu hình: `utr check` (hoặc `python llm.py`).
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

# Prompt viết bằng tiếng Anh; chỉ phần chữ tự do trong kết quả được viết theo ngôn ngữ này.
OUTPUT_LANG = os.environ.get("LLM_OUTPUT_LANG", "Vietnamese")
JSON_MODE = os.environ.get("LLM_JSON_MODE", "tools")

# Tên model theo "hạng": sonnet = mặc định, haiku = rẻ/nhanh, opus = mạnh nhất.
# Tên model của các hãng thay đổi theo thời gian: đặt LLM_MODEL nếu tên dưới đây không còn dùng được.
MODELS = {
    "claude-cli": {"sonnet": "sonnet", "haiku": "haiku", "opus": "opus"},
    "anthropic": {"sonnet": "claude-sonnet-5-5", "haiku": "claude-haiku-5-5", "opus": "claude-opus-5-5"},
    "openai": {"sonnet": "gpt-5", "haiku": "gpt-5-mini", "opus": "gpt-5"},
    "gemini": {"sonnet": "gemini-2.5-pro", "haiku": "gemini-2.5-flash", "opus": "gemini-2.5-pro"},
    "ollama": {"sonnet": "qwen2.5-coder:14b", "haiku": "qwen2.5-coder:7b", "opus": "qwen2.5-coder:32b"},
    "compatible": {},
}

# Backend dùng API chuẩn OpenAI: địa chỉ mặc định và biến chứa key.
OPENAI_LIKE = {
    "openai": ("https://api.openai.com/v1", ["OPENAI_API_KEY"]),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai", ["GEMINI_API_KEY", "GOOGLE_API_KEY"]),
    "ollama": ("http://localhost:11434/v1", []),
    "compatible": (None, []),
}

KEY_HELP = {
    "anthropic": "Lấy key tại https://console.anthropic.com/settings/keys",
    "openai": "Lấy key tại https://platform.openai.com/api-keys (gói ChatGPT Plus KHÔNG kèm API, phải nạp credit riêng)",
    "gemini": "Lấy key miễn phí tại https://aistudio.google.com/apikey",
}


# ---------------------------------------------------------------- lỗi

class LLMError(RuntimeError):
    """Lỗi khi gọi AI. `code` cho biết loại lỗi, `hint` là cách sửa, `retryable` = thử lại có thể được."""

    def __init__(self, code: str, message: str, hint: str = "", retryable: bool = False):
        super().__init__(f"[{code}] {message}")
        self.code, self.message, self.hint, self.retryable = code, message, hint, retryable

    def explain(self) -> str:
        title = ERROR_TITLES.get(self.code, self.code)
        out = f"Lỗi AI ({self.code}): {title}\n  {self.message}"
        if self.hint:
            out += "\n\nCách sửa:\n" + "\n".join("  " + line for line in self.hint.strip().splitlines())
        return out


ERROR_TITLES = {
    "NO_BACKEND": "chưa cấu hình AI nào",
    "UNKNOWN_BACKEND": "LLM_BACKEND không hợp lệ",
    "CLI_NOT_INSTALLED": "chưa cài Claude Code CLI",
    "CLI_NOT_LOGGED_IN": "Claude Code CLI chưa đăng nhập",
    "USAGE_LIMIT": "hết lượt dùng của gói Claude",
    "MISSING_API_KEY": "thiếu API key",
    "INVALID_API_KEY": "API key sai hoặc không có quyền",
    "NO_CREDIT": "tài khoản API hết credit / hết quota",
    "RATE_LIMIT": "gọi quá nhanh, bị giới hạn tốc độ",
    "MODEL_NOT_FOUND": "không có model này",
    "NETWORK": "không kết nối được tới AI",
    "SERVER": "máy chủ AI đang lỗi",
    "TIMEOUT": "AI trả lời quá lâu",
    "BAD_REQUEST": "AI từ chối yêu cầu",
    "BAD_OUTPUT": "AI trả kết quả không đúng định dạng JSON",
}

# Lỗi do cấu hình / tài khoản: gọi lại hay đổi file khác cũng không hết, nên dừng hẳn.
CONFIG_ERRORS = {"NO_BACKEND", "UNKNOWN_BACKEND", "CLI_NOT_INSTALLED", "CLI_NOT_LOGGED_IN", "USAGE_LIMIT",
                 "MISSING_API_KEY", "INVALID_API_KEY", "NO_CREDIT", "MODEL_NOT_FOUND"}

OTHER_AI = """  • Claude API:   export LLM_BACKEND=anthropic ANTHROPIC_API_KEY=sk-ant-...
  • ChatGPT:      export LLM_BACKEND=openai OPENAI_API_KEY=sk-...
  • Gemini:       export LLM_BACKEND=gemini GEMINI_API_KEY=...
  • Ollama (máy local, miễn phí): ollama pull qwen2.5-coder:14b && export LLM_BACKEND=ollama
Chi tiết: mục "Cấu hình AI" trong README.md"""

SETUP_HINT = """Chọn MỘT trong các cách sau rồi chạy lại (kiểm tra bằng: utr check):
  • Claude (tài khoản Pro/Max, không cần key): cài Claude Code
      npm install -g @anthropic-ai/claude-code   rồi chạy `claude` và gõ /login
""" + OTHER_AI


def _install_excepthook():
    """Lỗi LLM không ai bắt sẽ in hướng dẫn thay vì traceback dài."""
    prev = sys.excepthook

    def hook(tp, val, tb):
        if isinstance(val, LLMError):
            print("\n" + val.explain(), file=sys.stderr)
        else:
            prev(tp, val, tb)
    sys.excepthook = hook


_install_excepthook()


# ---------------------------------------------------------------- chọn backend / model

BACKEND_ALIASES = {"api": "anthropic", "claude": "claude-cli", "claude-api": "anthropic", "chatgpt": "openai",
                   "gpt": "openai", "google": "gemini", "local": "ollama", "openai-compatible": "compatible"}


def detect_backend() -> str:
    """LLM_BACKEND nếu có; không thì lấy cái đầu tiên có sẵn: claude CLI, rồi các API key."""
    b = os.environ.get("LLM_BACKEND", "").strip().lower()
    if b:
        return BACKEND_ALIASES.get(b, b)
    if shutil.which("claude"):
        return "claude-cli"
    for name, var in (("anthropic", "ANTHROPIC_API_KEY"), ("openai", "OPENAI_API_KEY"),
                      ("gemini", "GEMINI_API_KEY"), ("gemini", "GOOGLE_API_KEY")):
        if os.environ.get(var):
            return name
    if os.environ.get("LLM_BASE_URL"):
        return "compatible"
    return "none"


BACKEND = detect_backend()
DEFAULT_MODEL = os.environ.get("LLM_MODEL", "sonnet")


def resolve_model(model: str, backend: str = None) -> str:
    backend = backend or BACKEND
    table = MODELS.get(backend, {})
    if model in ("sonnet", "haiku", "opus"):
        env = os.environ.get("LLM_MODEL")
        if env and env not in ("sonnet", "haiku", "opus") and model == "sonnet":
            return env
        if model in table:
            return table[model]
        if env:
            return env
        raise LLMError("MODEL_NOT_FOUND", f"backend '{backend}' không có model mặc định.",
                       "Đặt tên model: export LLM_MODEL=<tên model của dịch vụ>")
    return model


def check_config(backend: str = None) -> None:
    """Kiểm tra nhanh (không gọi AI): backend hợp lệ, có CLI / key. Lỗi thì raise LLMError."""
    backend = backend or BACKEND
    if backend == "none":
        raise LLMError("NO_BACKEND", "Không thấy lệnh `claude` và không có API key nào trong biến môi trường.",
                       SETUP_HINT)
    if backend not in MODELS:
        raise LLMError("UNKNOWN_BACKEND", f"LLM_BACKEND={backend}",
                       "Giá trị hợp lệ: " + ", ".join(MODELS) + "\n\n" + SETUP_HINT)
    if backend == "claude-cli" and not shutil.which("claude"):
        raise LLMError("CLI_NOT_INSTALLED", "Không tìm thấy lệnh `claude` trong PATH.", SETUP_HINT)
    if backend == "anthropic" and not _api_key("anthropic"):
        raise LLMError("MISSING_API_KEY", "Chưa có ANTHROPIC_API_KEY.",
                       f"export ANTHROPIC_API_KEY=sk-ant-...\n{KEY_HELP['anthropic']}")
    if backend in ("openai", "gemini") and not _api_key(backend):
        var = OPENAI_LIKE[backend][1][0]
        raise LLMError("MISSING_API_KEY", f"Chưa có {var}.", f"export {var}=...\n{KEY_HELP[backend]}")
    if backend == "compatible" and not os.environ.get("LLM_BASE_URL"):
        raise LLMError("MISSING_API_KEY", "backend 'compatible' cần LLM_BASE_URL.",
                       "export LLM_BASE_URL=https://.../v1  LLM_API_KEY=...  LLM_MODEL=<tên model>")


def _api_key(backend: str) -> str:
    if os.environ.get("LLM_API_KEY"):
        return os.environ["LLM_API_KEY"]
    vars_ = ["ANTHROPIC_API_KEY"] if backend == "anthropic" else OPENAI_LIKE.get(backend, (None, []))[1]
    return next((os.environ[v] for v in vars_ if os.environ.get(v)), "")


# ---------------------------------------------------------------- gọi AI

def call(system: str, user: str, schema: dict, model: str = DEFAULT_MODEL) -> tuple[dict, dict]:
    """Trả về (kết quả theo schema, meta gồm cost_usd và duration_s). Lỗi: LLMError có code + hint."""
    check_config()
    model = resolve_model(model)
    delays = [3, 10, 30]
    for attempt in range(len(delays) + 1):
        t0 = time.time()
        try:
            if BACKEND == "claude-cli":
                data, cost = _call_cli(system, user, schema, model)
            elif BACKEND == "anthropic":
                data, cost = _call_anthropic(system, user, schema, model)
            else:
                data, cost = _call_openai_like(system, user, schema, model)
            _check_required(data, schema)
            return data, {"cost_usd": cost, "duration_s": round(time.time() - t0, 1),
                          "backend": BACKEND, "model": model}
        except LLMError as e:
            if not e.retryable or attempt == len(delays):
                raise
            time.sleep(delays[attempt])


def _check_required(data, schema):
    if not isinstance(data, dict):
        raise LLMError("BAD_OUTPUT", f"Kết quả không phải object JSON: {str(data)[:200]}", retryable=True)
    missing = [k for k in schema.get("required", []) if k not in data]
    if missing:
        raise LLMError("BAD_OUTPUT", f"Kết quả thiếu trường {missing}.",
                       "Model yếu có thể không theo được schema: thử model mạnh hơn (LLM_MODEL).", retryable=True)


# --- Claude Code CLI

def _call_cli(system, user, schema, model):
    # Bỏ ANTHROPIC_API_KEY để CLI dùng tài khoản đã login thay vì key.
    env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
    cmd = ["claude", "-p", "--system-prompt", system, "--tools", "", "--output-format", "json",
           "--json-schema", json.dumps(schema), "--model", model, "--no-session-persistence"]
    try:
        proc = subprocess.run(cmd, input=user, capture_output=True, text=True, env=env, timeout=600)
    except FileNotFoundError:
        raise LLMError("CLI_NOT_INSTALLED", "Không tìm thấy lệnh `claude`.", SETUP_HINT)
    except subprocess.TimeoutExpired:
        raise LLMError("TIMEOUT", "claude -p chạy quá 10 phút.", retryable=True)
    try:
        out = json.loads(proc.stdout)
    except json.JSONDecodeError:
        raise _classify_cli(proc.stderr + "\n" + proc.stdout)
    if out.get("is_error") or "structured_output" not in out:
        raise _classify_cli(str(out.get("result") or out))
    return out["structured_output"], out.get("total_cost_usd", 0)


def _classify_cli(text: str) -> LLMError:
    t = text.lower()
    short = text.strip()[-400:]
    if any(s in t for s in ("/login", "not logged in", "please log in", "invalid api key", "oauth",
                            "authentication", "unauthorized", "credentials")):
        return LLMError("CLI_NOT_LOGGED_IN", short,
                        "Chạy `claude` trong terminal rồi gõ /login (chọn tài khoản Claude Pro/Max).\n"
                        "Hoặc dùng AI khác:\n" + OTHER_AI)
    if any(s in t for s in ("usage limit", "limit reached", "limit will reset", "out of extra usage")):
        return LLMError("USAGE_LIMIT", short,
                        "Chờ tới giờ reset của gói Claude, hoặc tạm dùng AI khác:\n" + OTHER_AI)
    if "model" in t and ("not found" in t or "invalid" in t or "not available" in t):
        return LLMError("MODEL_NOT_FOUND", short, "Dùng --model sonnet | haiku | opus.")
    if any(s in t for s in ("overloaded", "529", "500", "internal server error")):
        return LLMError("SERVER", short, retryable=True)
    if any(s in t for s in ("rate limit", "429")):
        return LLMError("RATE_LIMIT", short, "Giảm số việc chạy song song (vd. --jobs 2).", retryable=True)
    if any(s in t for s in ("enotfound", "econnrefused", "network", "fetch failed", "connection")):
        return LLMError("NETWORK", short, "Kiểm tra kết nối mạng / proxy.", retryable=True)
    return LLMError("BAD_OUTPUT", short or "claude -p không trả JSON.", retryable=True)


# --- HTTP chung

def _post(url: str, headers: dict, body: dict, backend: str, model: str) -> dict:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=600) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise _classify_http(e.code, e.read().decode(errors="replace"), backend, model)
    except TimeoutError:
        raise LLMError("TIMEOUT", f"{url} không trả lời sau 10 phút.", retryable=True)
    except urllib.error.URLError as e:
        hint = ("Ollama chưa chạy? Mở ứng dụng Ollama hoặc chạy `ollama serve`." if backend == "ollama"
                else "Kiểm tra kết nối mạng / proxy / LLM_BASE_URL.")
        raise LLMError("NETWORK", f"Không kết nối được {url}: {e.reason}", hint, retryable=True)
    except json.JSONDecodeError:
        raise LLMError("BAD_OUTPUT", f"{url} không trả JSON.", retryable=True)


def _classify_http(status: int, body: str, backend: str, model: str) -> LLMError:
    t = body.lower()
    short = body.strip()[:400]
    key_hint = KEY_HELP.get(backend, "Kiểm tra LLM_API_KEY.")
    if any(s in t for s in ("insufficient_quota", "credit balance", "billing", "exceeded your current quota",
                            "payment required")) or status == 402:
        return LLMError("NO_CREDIT", short, "Nạp thêm credit / bật billing cho tài khoản API, "
                        "hoặc dùng AI khác (kiểm tra bằng: utr check).\n" + key_hint)
    if status in (401, 403) or "api key not valid" in t or "invalid_api_key" in t or "invalid x-api-key" in t:
        return LLMError("INVALID_API_KEY", short, "Key sai, đã bị thu hồi, hoặc dùng nhầm key của hãng khác.\n"
                        + key_hint)
    if status == 404 or ("model" in t and ("not found" in t or "does not exist" in t)):
        hint = (f"Tải model: ollama pull {model}" if backend == "ollama"
                else "Đặt tên model đúng của dịch vụ: export LLM_MODEL=<tên model>")
        return LLMError("MODEL_NOT_FOUND", f"Model '{model}': {short}", hint)
    if status == 429:
        return LLMError("RATE_LIMIT", short, "Giảm số việc chạy song song (vd. --jobs 2) hoặc chờ một lúc.",
                        retryable=True)
    if status >= 500:
        return LLMError("SERVER", f"HTTP {status}: {short}", retryable=True)
    return LLMError("BAD_REQUEST", f"HTTP {status}: {short}")


# --- Anthropic API

def _call_anthropic(system, user, schema, model):
    base = os.environ.get("LLM_BASE_URL", "https://api.anthropic.com/v1").rstrip("/")
    tool = {"name": "submit", "description": "Submit the result", "input_schema": schema}
    resp = _post(f"{base}/messages",
                 {"x-api-key": _api_key("anthropic"), "anthropic-version": "2023-06-01"},
                 {"model": model, "max_tokens": 16000, "system": system, "tools": [tool],
                  "tool_choice": {"type": "tool", "name": "submit"},
                  "messages": [{"role": "user", "content": user}]},
                 "anthropic", model)
    for block in resp.get("content", []):
        if block.get("type") == "tool_use":
            return block["input"], None
    raise LLMError("BAD_OUTPUT", "Claude API không trả tool_use.", retryable=True)


# --- OpenAI / Gemini / Ollama / dịch vụ chuẩn OpenAI

def _call_openai_like(system, user, schema, model):
    default_base, _ = OPENAI_LIKE[BACKEND]
    base = (os.environ.get("LLM_BASE_URL") or default_base).rstrip("/")
    key = _api_key(BACKEND)
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    url = f"{base}/chat/completions"
    msgs = [{"role": "system", "content": system}, {"role": "user", "content": user}]

    if JSON_MODE != "prompt":
        body = {"model": model, "messages": msgs,
                "tools": [{"type": "function", "function": {
                    "name": "submit", "description": "Submit the result", "parameters": schema}}],
                "tool_choice": {"type": "function", "function": {"name": "submit"}}}
        try:
            resp = _post(url, headers, body, BACKEND, model)
            msg = resp["choices"][0]["message"]
            for tc in msg.get("tool_calls") or []:
                return _parse_json(tc["function"]["arguments"]), None
            if msg.get("content"):   # model bỏ qua tool nhưng vẫn trả JSON trong text
                return _parse_json(msg["content"]), None
        except LLMError as e:
            if e.code != "BAD_REQUEST":   # lỗi key / quota / mạng: không đổi cách gọi được
                raise
        except (KeyError, IndexError, TypeError):
            pass
        # Model không hỗ trợ tool: chuyển sang yêu cầu JSON bằng prompt.

    prompt_sys = (system + "\n\nRespond with ONLY one JSON object (no markdown, no prose) "
                  "that matches this JSON Schema:\n" + json.dumps(schema))
    body = {"model": model, "messages": [{"role": "system", "content": prompt_sys}, msgs[1]],
            "response_format": {"type": "json_object"}}
    resp = _post(url, headers, body, BACKEND, model)
    try:
        return _parse_json(resp["choices"][0]["message"]["content"]), None
    except (KeyError, IndexError, TypeError):
        raise LLMError("BAD_OUTPUT", f"Phản hồi lạ: {str(resp)[:300]}", retryable=True)


def _parse_json(text):
    if isinstance(text, dict):
        return text
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except json.JSONDecodeError:
                pass
    raise LLMError("BAD_OUTPUT", f"Không đọc được JSON: {text[:200]}",
                   "Model yếu có thể không trả JSON ổn định: thử model mạnh hơn (LLM_MODEL).", retryable=True)


# ---------------------------------------------------------------- tự kiểm tra

def doctor() -> int:
    """In AI đang dùng và gọi thử một lần. Trả 0 nếu dùng được."""
    print(f"Backend : {BACKEND}" + ("" if os.environ.get("LLM_BACKEND") else "  (tự dò, đặt LLM_BACKEND để chọn)"))
    try:
        check_config()
        print(f"Model   : {resolve_model(DEFAULT_MODEL)}")
        print("Gọi thử ...", flush=True)
        schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}
        data, meta = call("You are a health check.", 'Return {"ok": true}.', schema)
    except LLMError as e:
        print("\n" + e.explain())
        return 1
    print(f"OK ({meta['duration_s']}s): AI trả {data}")
    return 0


if __name__ == "__main__":
    sys.exit(doctor())
