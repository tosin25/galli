"""Claude through the official Anthropic SDK: shared client, what each request costs, and a daily spending limit.

Galley shows designers only its own tiers (Galley / Galley Fast / Galley Pro); the model names stay in here and in
assistant.MODELS. Spend is counted on this machine from each response's token usage, so the limit works without
any account dashboard: %APPDATA%\\Galley\\usage.json keeps one total per day.
"""
import datetime
import json
import os

from . import settings

# US dollars per million tokens: input, output, cache read. Cache writes cost 1.25x input.
PRICES = {
    'claude-opus-5-5': (4.0, 20.0, 0.20),
    'claude-sonnet-5-5': (2.0, 10.0, 0.10),
    'claude-fable-5-2': (8.0, 40.0, 0.20),
    'claude-opus-5': (5.0, 25.0, 0.50),
    'claude-sonnet-5': (2.0, 10.0, 0.20),
    'claude-opus-4-8': (5.0, 25.0, 0.50),
}
FALLBACK_MODELS = {'claude-opus-5-5', 'claude-sonnet-5-5', 'claude-fable-5-2'}  # server-side refusal fallback
DEFAULT_LIMIT = 5.0  # dollars a day, until the designer sets their own in Settings
USAGE = os.path.join(os.path.dirname(settings.PATH), 'usage.json')


class LimitReached(Exception):
    """today's Claude spending reached the designer's daily limit"""


def key():
    return settings.get('anthropic_api_key') or os.environ.get('ANTHROPIC_API_KEY', '')


def client(api_key=None):
    import anthropic
    k = api_key or key()
    return anthropic.Anthropic(api_key=k) if k else anthropic.Anthropic()


# ---------- spend ----------

def _today():
    return datetime.date.today().isoformat()


def _load():
    try:
        with open(USAGE, encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def limit():
    v = settings.get('daily_limit_usd')
    try:
        return float(v) if v not in (None, '') else DEFAULT_LIMIT
    except (TypeError, ValueError):
        return DEFAULT_LIMIT


def spent_today():
    return round(_load().get(_today(), {}).get('usd', 0.0), 4)


def cost(model, usage):
    p = PRICES.get(model) or PRICES['claude-opus-5-5']
    g = lambda n: getattr(usage, n, None) or (usage.get(n) if isinstance(usage, dict) else 0) or 0  # noqa: E731
    return (g('input_tokens') * p[0] + g('cache_creation_input_tokens') * p[0] * 1.25
            + g('cache_read_input_tokens') * p[2] + g('output_tokens') * p[1]) / 1e6


def record(model, usage):
    """add one response's cost to today's total; returns that cost"""
    usd = cost(model, usage)
    data = _load()
    day = data.setdefault(_today(), {'usd': 0.0, 'calls': 0})
    day['usd'] = round(day['usd'] + usd, 6)
    day['calls'] = day.get('calls', 0) + 1
    for d in sorted(data)[:-30]:  # keep a month
        data.pop(d, None)
    try:
        os.makedirs(os.path.dirname(USAGE), exist_ok=True)
        with open(USAGE, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=1)
    except OSError:
        pass
    return usd


def check_limit():
    lim = limit()
    if lim > 0 and spent_today() >= lim:
        raise LimitReached("Today's spending limit for the main AI key ($%.2f) is reached. Raise it in Settings, or wait until tomorrow." % lim)


# ---------- requests ----------

def create(c, model, **kwargs):
    """one Messages request with Galley's defaults: refusal fallback on Claude 5.x, limit check, spend recorded"""
    check_limit()
    if model in FALLBACK_MODELS:
        resp = c.beta.messages.create(model=model, betas=['server-side-fallback-2026-07-01'], fallbacks='default', **kwargs)
    else:
        resp = c.beta.messages.create(model=model, **kwargs)
    record(getattr(resp, 'model', None) or model, resp.usage)
    return resp


def stream(c, model, **kwargs):
    """like create, streamed (long answers and big image inputs don't hit HTTP timeouts)"""
    check_limit()
    extra = dict(betas=['server-side-fallback-2026-07-01'], fallbacks='default') if model in FALLBACK_MODELS else {}
    with c.beta.messages.stream(model=model, **extra, **kwargs) as s:
        resp = s.get_final_message()
    record(getattr(resp, 'model', None) or model, resp.usage)
    return resp


def from_gemini_parts(parts):
    """the brainstorm builds Gemini-style parts; turn them into Claude content blocks"""
    out = []
    for p in parts:
        if 'text' in p:
            out.append({'type': 'text', 'text': p['text']})
        elif 'inline_data' in p:
            d = p['inline_data']
            if d['mime_type'] in ('image/png', 'image/jpeg', 'image/gif', 'image/webp'):
                out.append({'type': 'image', 'source': {'type': 'base64', 'media_type': d['mime_type'], 'data': d['data']}})
    return out


def generate_json(system, parts, schema, model='claude-opus-5-5', effort='high', api_key=None):
    """one request whose answer must match a JSON schema (structured outputs); returns the parsed object"""
    resp = stream(client(api_key), model, max_tokens=32000,
                  system=[{'type': 'text', 'text': system, 'cache_control': {'type': 'ephemeral'}}],
                  messages=[{'role': 'user', 'content': from_gemini_parts(parts)}],
                  output_config={'effort': effort, 'format': {'type': 'json_schema', 'schema': schema}})
    if resp.stop_reason == 'refusal':
        raise ValueError('The AI declined to design from these pins. Try other pins.')
    if resp.stop_reason == 'max_tokens':
        raise ValueError('The AI answer was cut off. Try again.')
    text = next((b.text for b in resp.content if b.type == 'text'), '')
    return json.loads(text)
