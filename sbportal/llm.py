"""The portal's AI brain. Every AI job goes through OpenRouter (one key, many models), and each call gets the model
that suits that job, picked again every time:

* each job (JOBS) says how hard it is - fast (read a WhatsApp message, check headlines), balanced (answer a question
  from the portal's data), deep (a question that needs real analysis) - and whether the answer must come back as
  JSON in a fixed shape or may call the portal's tools;
* each level has a list of models, best first, from different labs (MODELS). OpenRouter's live catalogue (read
  twice a day) says which are on offer today, what they cost, how much text they take and whether they can return
  fixed-shape JSON or call tools. The first that fits the job and its input goes first and the next two go along as
  fallbacks, so OpenRouter moves on by itself when one is down or busy;
* a model whose estimate for this one call is over the level's limit (CALL_CAP) goes to the back, so a long input
  goes to a cheaper model of the same level;
* an answer that comes back broken, or that the job's own check finds unsure, is asked again one level up;
* near the month's budget (Admin > AI brain) jobs drop a level; past it, the portal falls back to its plain rules.

Requests ask OpenRouter for providers that don't keep or train on what's sent (data_collection: deny). Every request
is logged in llm_calls (job, level, the model that answered, tokens, dollars) for the Admin page.
"""
import json
import logging
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import httpx
from sqlalchemy import func, select

from . import config
from .db import session_scope
from .events_fetch import get_setting, set_setting
from .models import LlmCall, now

log = logging.getLogger("sbportal.llm")
API = "https://openrouter.ai/api/v1"

LEVELS = ["fast", "balanced", "deep"]
# best first; a mix of labs, so one lab being down doesn't stop a job (checked against OpenRouter, 18 Nov 2026)
MODELS = {
    "fast": ["anthropic/claude-haiku-5.5", "openai/gpt-6-luna", "google/gemini-3.1-flash-lite",
             "deepseek/deepseek-v4.1-flash"],
    "balanced": ["anthropic/claude-sonnet-5.5", "openai/gpt-6.1-terra", "google/gemini-4-hydrogen"],
    "deep": ["anthropic/claude-opus-5.5", "openai/gpt-6.2-sol", "google/gemini-4-carbon"],
}
CALL_CAP = {"fast": 0.01, "balanced": 0.08, "deep": 0.40}  # dollars one call may be expected to cost
MAX_TOKENS = {"fast": 2500, "balanced": 5000, "deep": 10000}  # thinking + answer
EFFORT = {"fast": "low", "balanced": "medium", "deep": "high"}  # how long the model may think first
TIMEOUT = {"fast": 45, "balanced": 120, "deep": 240}

JOBS = {
    "wa_understand": ("fast", "Read a WhatsApp message to NiaTech: a task, a to-do list, done, a trip's costs or a "
                              "question"),
    "news_review": ("fast", "Check new headlines are about the company and say in a line why they matter"),
    "answer": ("balanced", "Answer a question from the portal's data; the question picks the level: a lookup goes "
                           "fast, an analysis balanced, 'think it through' deep"),
}
DEFAULT_BUDGET = 10.0  # dollars a month

status = {"last_call": None, "last_error": None}
_catalog: dict = {"at": None, "models": {}}
_key_info: dict = {"at": None, "data": None}
_cat_lock = threading.Lock()


@dataclass
class Reply:
    text: str
    data: dict | list | None
    model: str
    level: str
    cost: float
    message: dict = field(default_factory=dict)  # the assistant message as sent back (tool calls included)

    @property
    def tool_calls(self) -> list[dict]:
        return self.message.get("tool_calls") or []


# ---------------------------------------------------------------- settings

def enabled(db=None) -> bool:
    if not (config.OPENROUTER_API_KEY and config.AI_ENABLED):
        return False
    if db is None:
        with session_scope() as s:
            return get_setting(s, "llm_off") != "1"
    return get_setting(db, "llm_off") != "1"


def budget(db) -> float:
    try:
        return float(get_setting(db, "llm_budget_usd") or DEFAULT_BUDGET)
    except ValueError:
        return DEFAULT_BUDGET


def month_spend(db) -> float:
    start = now().replace(day=1, hour=0, minute=0, second=0)
    return float(db.scalar(select(func.coalesce(func.sum(LlmCall.cost), 0.0)).where(LlmCall.at >= start)) or 0)


def preferred(db, level: str) -> list[str]:
    """The level's models, best first; a model set on Admin > AI brain goes in front."""
    own = (get_setting(db, f"llm_model_{level}") or "").strip()
    return ([own] if own else []) + [m for m in MODELS[level] if m != own]


def budget_level(db, level: str, spent: float | None = None, cap: float | None = None) -> str | None:
    """Past 80% of the month's budget a job drops a level; past 100% there's no AI until the 1st."""
    spent = month_spend(db) if spent is None else spent
    cap = budget(db) if cap is None else cap
    if spent >= cap:
        return None
    if spent >= 0.8 * cap and level != "fast":
        return LEVELS[LEVELS.index(level) - 1]
    return level


# ---------------------------------------------------------------- OpenRouter's catalogue

def _slim(m: dict) -> dict:
    p = m.get("pricing") or {}

    def price(k):
        try:
            return max(0.0, float(p.get(k) or 0))
        except ValueError:
            return 0.0
    return {"in": price("prompt"), "out": price("completion"), "ctx": int(m.get("context_length") or 0),
            "params": sorted(set(m.get("supported_parameters") or []) & {"tools", "structured_outputs",
                                                                       "response_format", "reasoning"}),
            "name": m.get("name") or m["id"]}


def catalog(db=None, refresh: bool = False) -> dict:
    """{model id: price per token in / out, context length, what it supports} for the models in MODELS (and any set
    on Admin), read from OpenRouter at most every 12 hours and kept in settings across restarts."""
    if db is None:
        with session_scope() as s:
            return catalog(s, refresh)
    with _cat_lock:
        fresh = _catalog["at"] and datetime.now() - _catalog["at"] < timedelta(hours=12)
        if fresh and not refresh:
            return _catalog["models"]
        if not _catalog["at"] and not refresh:  # first use since the start: the saved copy, if recent
            try:
                saved = json.loads(get_setting(db, "llm_catalog") or "{}")
                at = datetime.fromisoformat(saved["at"]) if saved.get("at") else None
                if at and datetime.now() - at < timedelta(hours=12):
                    _catalog.update(at=at, models=saved["models"])
                    return _catalog["models"]
            except (ValueError, KeyError):
                pass
        want = {m for lv in LEVELS for m in preferred(db, lv)}
        try:
            r = httpx.get(f"{API}/models", timeout=30)
            r.raise_for_status()
            models = {m["id"]: _slim(m) for m in r.json().get("data", []) if m.get("id") in want}
            _catalog.update(at=datetime.now(), models=models)
            set_setting(db, "llm_catalog", json.dumps({"at": datetime.now().isoformat(timespec="seconds"),
                                                       "models": models}))
        except Exception as e:  # keep what we had; with nothing, every listed model is tried as it is
            log.info("OpenRouter catalogue not read: %s", e)
            _catalog["at"] = datetime.now() - timedelta(hours=11)  # try again in an hour
        return _catalog["models"]


def all_models() -> list[dict]:
    """Every chat model OpenRouter offers (for the Admin picker): id, name, $ per million tokens in / out."""
    try:
        r = httpx.get(f"{API}/models", timeout=30)
        r.raise_for_status()
    except Exception:
        return []
    out = []
    for m in r.json().get("data", []):
        s = _slim(m)
        if s["in"] > 0 and ":" not in m["id"]:
            out.append({"id": m["id"], "name": s["name"], "in": s["in"] * 1e6, "out": s["out"] * 1e6})
    return sorted(out, key=lambda m: m["id"])


def key_info() -> dict | None:
    """The key's credit limit and what's used, from OpenRouter (read at most hourly)."""
    if not config.OPENROUTER_API_KEY:
        return None
    if _key_info["at"] and datetime.now() - _key_info["at"] < timedelta(hours=1):
        return _key_info["data"]
    try:
        r = httpx.get(f"{API}/key", headers={"Authorization": f"Bearer {config.OPENROUTER_API_KEY}"}, timeout=20)
        r.raise_for_status()
        d = r.json().get("data") or {}
        _key_info.update(at=datetime.now(), data={k: d.get(k) for k in ("limit", "limit_remaining", "usage",
                                                                        "limit_reset")})
    except Exception as e:
        log.info("OpenRouter key info not read: %s", e)
        _key_info.update(at=datetime.now(), data=None)
    return _key_info["data"]


# ---------------------------------------------------------------- choosing the model

def est_tokens(*parts) -> int:
    """Rough token count (about 3.5 characters a token for English mixed with numbers)."""
    return int(sum(len(json.dumps(p, ensure_ascii=False, default=str)) for p in parts if p) / 3.5) + 50


def choose(db, level: str, need_json: bool = False, need_tools: bool = False, tokens_in: int = 1000,
           max_out: int | None = None) -> list[str]:
    """Models for this call, best first: offered today, able to do what the job needs, big enough for the input.
    One expected to cost more than the level's cap for this call goes behind the ones that don't."""
    cat = catalog(db)
    max_out = max_out or MAX_TOKENS[level]
    fits, pricey = [], []
    for mid in preferred(db, level):
        m = cat.get(mid)
        if m is None:
            if not cat:  # no catalogue at all: try the list as it is
                fits.append((mid, 0.0))
            continue
        params = set(m["params"])
        if m["ctx"] and tokens_in + max_out > m["ctx"]:
            continue
        if need_json and not params & {"structured_outputs", "response_format"}:
            continue
        if need_tools and "tools" not in params:
            continue
        est = tokens_in * m["in"] + max_out * 0.4 * m["out"]  # answers rarely use the whole allowance
        (pricey if est > CALL_CAP[level] else fits).append((mid, est))
    return [m for m, _ in fits] + [m for m, _ in sorted(pricey, key=lambda x: x[1])]


def plan(db) -> list[dict]:
    """For Admin: each job's level now (after the budget) and the models it would go to, first one first."""
    out = []
    spent, cap = month_spend(db), budget(db)
    for job, (level, about) in JOBS.items():
        lv = budget_level(db, level, spent, cap)
        out.append({"job": job, "about": about, "level": level, "now": lv,
                    "models": choose(db, lv, need_json=job != "answer", need_tools=job == "answer") if lv else []})
    return out


# ---------------------------------------------------------------- calling

def _json(text: str):
    """The JSON in a reply (some models wrap it in ```json fences or add a line before it)."""
    t = (text or "").strip()
    m = re.search(r"```(?:json)?\s*(.+?)```", t, re.S)
    if m:
        t = m.group(1).strip()
    try:
        return json.loads(t)
    except ValueError:
        m = re.search(r"[\[{].*[\]}]", t, re.S)
        return json.loads(m.group(0)) if m else None


def _log(job, level, model, ok, usage, ms, note=None):
    usage = usage or {}
    try:
        with session_scope() as db:
            db.add(LlmCall(job=job, level=level, model=(model or "")[:100] or None, ok=ok,
                           tokens_in=usage.get("prompt_tokens"), tokens_out=usage.get("completion_tokens"),
                           cost=float(usage.get("cost") or 0), ms=ms, note=(note or None) and str(note)[:300]))
    except Exception:
        log.exception("couldn't log an AI call")


def _post(body: dict, level: str) -> dict:
    r = httpx.post(f"{API}/chat/completions", json=body, timeout=TIMEOUT[level],
                   headers={"Authorization": f"Bearer {config.OPENROUTER_API_KEY}",
                            "HTTP-Referer": "https://niveshaay.com", "X-Title": "Niveshaay SB Portal"})
    if r.status_code >= 400:
        raise RuntimeError(f"{r.status_code}: {r.text[:240]}")
    data = r.json()
    if data.get("error"):
        raise RuntimeError(str(data["error"])[:240])
    return data


def chat(job: str, messages: list[dict], schema: dict | None = None, tools: list[dict] | None = None,
         level: str | None = None, check=None, escalate: bool = True, max_tokens: int | None = None,
         tool_choice: str | None = None) -> Reply | None:
    """Ask the brain. schema = the JSON shape the answer must have (parsed into Reply.data); tools = functions the
    model may call (OpenAI format; Reply.tool_calls; tool_choice "none" = answer now); check(data) -> False = broken
    or unsure, asked again one level up. None when the brain is off, over budget or every try failed: the caller
    then uses its plain rules."""
    with session_scope() as db:
        if not enabled(db):
            return None
        start = budget_level(db, level or JOBS[job][0])
        if start is None:
            status["last_error"] = "monthly AI budget used up"
            return None
        tokens_in = est_tokens(messages, tools, schema)
        tries = [start] + ([LEVELS[LEVELS.index(start) + 1]] if escalate and start != "deep" else [])
        picks = {lv: choose(db, lv, need_json=bool(schema), need_tools=bool(tools), tokens_in=tokens_in,
                            max_out=max_tokens) for lv in tries}
    why = None
    for lv in tries:
        models = picks[lv] or MODELS[lv]
        body = {"model": models[0], "models": models[:3], "messages": messages,
                "max_tokens": max_tokens or MAX_TOKENS[lv], "reasoning": {"effort": EFFORT[lv]},
                "provider": {"data_collection": "deny", "require_parameters": True}}
        if schema:
            body["response_format"] = {"type": "json_schema",
                                       "json_schema": {"name": job, "strict": True, "schema": schema}}
        if tools:
            body["tools"] = tools
            if tool_choice:
                body["tool_choice"] = tool_choice
        else:
            body["reasoning"]["exclude"] = True  # only the answer is needed
        t0 = time.monotonic()
        try:
            data = _post(body, lv)
        except Exception as e:
            ms = int((time.monotonic() - t0) * 1000)
            _log(job, lv, models[0], False, None, ms, f"{why + '; ' if why else ''}{e}")
            status["last_error"] = f"{job}: {e}"[:300]
            why = "error one level down"
            continue
        ms = int((time.monotonic() - t0) * 1000)
        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        text = msg.get("content") or ""
        model, usage = data.get("model") or models[0], data.get("usage") or {}
        parsed = None
        problem = None
        if schema:
            try:
                parsed = _json(text)
            except ValueError:
                parsed = None
            if parsed is None:
                problem = "answer wasn't the JSON asked for"
            elif check and not check(parsed):
                problem = "answer unsure or didn't check out"
        elif not tools and not text.strip():
            problem = "empty answer"
        elif tools and not text.strip() and not msg.get("tool_calls"):
            problem = "empty answer"
        _log(job, lv, model, problem is None, usage, ms, problem and f"{why + '; ' if why else ''}{problem}"
             or why)
        status["last_call"] = datetime.now()
        if problem:
            why = f"{problem} ({model.split('/')[-1]})"
            continue
        status["last_error"] = None
        keep = {k: v for k, v in msg.items() if k in ("role", "content", "tool_calls", "reasoning_details") and v}
        keep.setdefault("role", "assistant")
        keep.setdefault("content", text)
        return Reply(text=text, data=parsed, model=model, level=lv, cost=float(usage.get("cost") or 0), message=keep)
    return None
