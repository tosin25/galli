"""One request that must answer with JSON, sent to the first AI key that works: main key (Claude), DeepSeek,
OpenRouter, Google. Images go in as Gemini-style parts ({'inline_data': ...} / {'text': ...}); each provider converts.
Returns (answer, note): note says which backup answered and why, or '' when the first key did.
"""
from . import claude, settings


class NoAnswer(Exception):
    pass


def ask_svg(system, parts):
    """SVG code from the first AI that can draw it well: Claude (main key), then DeepSeek"""
    from . import deepseek
    from .assistant import _explain
    schema = {'type': 'object', 'properties': {'svg': {'type': 'string'}}, 'required': ['svg'], 'additionalProperties': False}
    tier = settings.get('model', 'galley')
    cmodel = 'claude-fable-5-2' if tier == 'galley-pro' else 'claude-opus-5-5'
    chain = [('Claude', claude.key(), lambda k: claude.generate_json(system, parts, schema, model=cmodel, effort='medium')['svg']),
             ('DeepSeek', settings.get('deepseek_api_key'), lambda k: deepseek.generate_text(k, system, parts))]
    reasons = []
    for name, key, run in chain:
        if not key:
            continue
        for attempt in range(2):  # a long drawing can be cut off once: try again before moving on
            try:
                return run(key)
            except Exception as e:  # noqa: BLE001
                msg = _explain(name, e)[0]
                if attempt == 1 or 'cut off' not in msg:
                    reasons.append(msg)
                    break
    raise NoAnswer('; '.join(reasons) if reasons else 'Drawing concepts needs the main AI key or a DeepSeek key (Settings).')


def ask_json(system, parts, schema=None, effort='high'):
    from . import deepseek, gemini, openrouter
    from .assistant import _explain
    tier = settings.get('model', 'galley')
    cmodel = 'claude-fable-5-2' if tier == 'galley-pro' else 'claude-opus-5-5'
    chain = [('Claude', claude.key(), lambda k: claude.generate_json(system, parts, schema, model=cmodel, effort=effort)),
             ('DeepSeek', settings.get('deepseek_api_key'), lambda k: deepseek.generate_json(k, system, parts)),
             ('OpenRouter', settings.get('openrouter_api_key'), lambda k: openrouter.generate_json(k, system, parts)),
             ('Google AI', settings.get('gemini_api_key'), lambda k: gemini.generate_json(k, system, parts))]
    if schema is None:
        chain = chain[1:]  # Claude's structured outputs need a schema
    reasons = []
    for name, key, run in chain:
        if not key:
            continue
        try:
            answer = run(key)
            return answer, ('Answered with the backup AI (%s): %s' % (name, '; '.join(reasons))) if reasons else ''
        except Exception as e:  # noqa: BLE001 - every service's error becomes a reason; the next key is tried
            reasons.append(_explain(name, e)[0])
    if not reasons:
        raise NoAnswer('Add an AI key in Settings first.')
    raise NoAnswer('; '.join(reasons))
