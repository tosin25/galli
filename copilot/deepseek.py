"""DeepSeek over its OpenAI-style REST API (standard library only).

deepseek-flash reads images, calls tools and answers in JSON mode; deepseek-v4-pro thinks harder but reads no images,
so a request with pictures moves on to deepseek-flash. Thinking mode is on by default; with tools, every earlier
assistant turn's reasoning_content must be sent back (the API answers 400 otherwise), so the chat loop keeps it.
Errors carry DeepSeek's own reason. Docs: api-docs.deepseek.com
"""
import json
import urllib.error
import urllib.request

API = 'https://api.deepseek.com'
FLASH, PRO = 'deepseek-flash', 'deepseek-v4-pro'
# Galley tier (Anthropic name) -> DeepSeek models in order; Pro falls back to Flash for requests with pictures
TIER = {
    'claude-opus-5-5': [FLASH],
    'claude-sonnet-5-5': [FLASH],
    'claude-fable-5-2': [PRO, FLASH],
}
EFFORT = {'claude-opus-5-5': 'low', 'claude-sonnet-5-5': 'low', 'claude-fable-5-2': 'high'}  # chat: quick answers; design ideas use their own 'high'
VISION = [FLASH]
FREE = []  # no free fallback: an empty balance is reported, and the next key in Galley's chain answers


class DeepSeekError(Exception):
    code = None


def _error(code, raw):
    try:
        msg = json.loads(raw)['error']['message']
    except (ValueError, KeyError, TypeError):
        msg = raw[:300] or 'error %s' % code
    if code == 401:
        msg = 'The DeepSeek key was refused. Check it in Settings.'
    elif code == 402:
        msg = 'The DeepSeek balance is used up. Top up at platform.deepseek.com. (%s)' % msg
    e = DeepSeekError(msg if code in (401, 402) else 'DeepSeek said: %s' % msg)
    e.code = code
    return e


def call(key, body, timeout=300):
    req = urllib.request.Request(API + '/chat/completions', method='POST', data=json.dumps(body).encode(),
                                 headers={'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            out = json.loads(r.read().decode('utf-8'))
    except urllib.error.HTTPError as e:
        raise _error(e.code, e.read().decode('utf-8', 'replace')) from e
    except urllib.error.URLError as e:
        raise DeepSeekError('Cannot reach DeepSeek. Check the internet connection.') from e
    except (TimeoutError, OSError) as e:
        raise DeepSeekError('DeepSeek took too long to answer. Try again.') from e
    if out.get('error'):
        raise _error(out['error'].get('code') or 500, json.dumps(out))
    return out


def _has_images(body):
    for m in body.get('messages', []):
        c = m.get('content')
        if isinstance(c, list) and any(isinstance(b, dict) and b.get('type') == 'image_url' for b in c):
            return True
    return False


def complete(key, models, body, timeout=300):
    """try the models in order (Pro is skipped when the request has pictures); move on when one is busy or slow"""
    if _has_images(body):
        models = [m for m in models if m != PRO] or [FLASH]
    last = None
    for m in models:
        try:
            r = call(key, dict(body, model=m), timeout)
            r['galley_model'] = m
            return r
        except DeepSeekError as e:
            last = e
            if e.code not in (404, 429, 500, 502, 503) and 'too long' not in str(e):
                raise
    raise last


def from_gemini_parts(parts):
    out = []
    for p in parts:
        if 'text' in p:
            out.append({'type': 'text', 'text': p['text']})
        elif 'inline_data' in p:
            d = p['inline_data']
            if d['mime_type'] in ('image/png', 'image/jpeg', 'image/gif', 'image/webp'):
                out.append({'type': 'image_url', 'image_url': {'url': 'data:%s;base64,%s' % (d['mime_type'], d['data'])}})
    return out


def generate_text(key, system, parts, max_tokens=32000, effort='low'):
    """one long plain-text answer (e.g. SVG code); a cut-off answer raises"""
    body = {'messages': [{'role': 'system', 'content': system}, {'role': 'user', 'content': from_gemini_parts(parts)}],
            'reasoning_effort': effort, 'max_tokens': max_tokens}
    try:
        r = complete(key, VISION, body, timeout=600)
    except DeepSeekError as e:
        if e.code != 400:
            raise
        body['max_tokens'] = 16000  # in case this model allows less
        r = complete(key, VISION, body, timeout=600)
    text = (r['choices'][0]['message'].get('content') or '').strip()
    if r['choices'][0].get('finish_reason') == 'length' and len(text) < 4000:
        raise DeepSeekError('The DeepSeek answer was cut off. Try again.')
    return text  # a long drawing cut off near its end is repaired by the caller


def generate_json(key, system, parts):
    """one request that must answer with JSON (JSON mode; the prompt says 'JSON' and shows the shape)"""
    body = {'messages': [{'role': 'system', 'content': system}, {'role': 'user', 'content': from_gemini_parts(parts)}],
            'response_format': {'type': 'json_object'}, 'reasoning_effort': 'high', 'max_tokens': 16000}
    for _ in range(2):  # JSON mode can rarely answer with blank content: ask once more
        r = complete(key, VISION, body)
        text = (r['choices'][0]['message'].get('content') or '').strip()
        if r['choices'][0].get('finish_reason') == 'length':
            raise DeepSeekError('The DeepSeek answer was cut off. Try again.')
        if text:
            try:
                return json.loads(text)
            except ValueError:
                a, b = text.find('{'), text.rfind('}')
                if a >= 0 and b > a:
                    return json.loads(text[a:b + 1])
    raise DeepSeekError('DeepSeek did not return a design. Try again.')
