"""Concepts: the designer's pins + the manuscript -> 3 painted page concepts -> pick one -> refine it by chat.

1. brief()   an art-director step: a reasoning model studies the pins and the chapter and writes 3 sharp, different
             briefs (one big idea each, what it takes from which pin, what generic choices to avoid) plus edit ideas.
2. paint()   Google's image model paints each concept as a flat page spread (opener + content page), with the pins
             given as pictures so it works in their style, and the chapter's real headings and words on the page.
3. edit()    the designer asks for a change in plain words; the image model repaints the chosen concept. Every version
             is kept, so a change can be undone.
4. score()   rates an edit request (is it clear what to change, how, and where?) with tips; improve() rewrites a vague
             request into a clear one.
The concept is a direction, not the final page: the real text and layout come from the manuscript in InDesign.
"""
import base64
import io
import json
import os
import re
import threading
import time

from . import ai, gemini, paths, settings

DIR = os.path.join(paths.WORK, 'concepts')
INDEX = os.path.join(DIR, 'concepts.json')
job = {'running': False, 'step': '', 'done': 0, 'total': 0, 'error': '', 'started': 0}
_lock = threading.Lock()


def _obj(props):
    return {'type': 'object', 'properties': props, 'required': list(props), 'additionalProperties': False}


_S = {'type': 'string'}
_L = {'type': 'array', 'items': _S}
BRIEF_SCHEMA = _obj({'concepts': {'type': 'array', 'items': _obj({
    'name': _S, 'big_idea': _S, 'from_pins': _S, 'palette': _L, 'type_feel': _S, 'layout': _S, 'motifs': _S,
    'avoid': _S, 'edit_ideas': _L})}})

BRIEF_SYSTEM = """You are the art director of an award-winning children's book studio. A book designer gives you their
reference pins (images) and one chapter of a manuscript. Write THREE concept briefs for how this book could look. An
illustrator will paint each brief as a page spread, so be visual and concrete.

Rules:
- Each concept has ONE strong big idea that shapes the whole page (a structure, a motif, a way of showing the content),
  not just a colour scheme. The three must differ in structure and big idea, not only in colour.
- Root each concept in the pins: name what it takes from which pin (pin 1, pin 2...): shapes, textures, lettering,
  colour blocking, illustration style, framing. Take style and mood only; never copy a pin's artwork, characters or text.
- Let the content inspire the design too (for example a phonics chapter: letters and sounds as playful shapes, word
  lists as picture cards; maths: numbers and shapes).
- Fit the readers (age, subject) and keep text easy to read.
- "avoid" lists the generic choices this concept must NOT use (e.g. corner circles, a plain colour banner, a centred
  column of photos, stock template look).
- edit_ideas: 5 short, specific changes the designer might want to try on this concept, written as instructions
  (e.g. "Make the title hand-lettered with a thick outline").

Answer with JSON only:
{"concepts": [{"name": "2-4 words", "big_idea": "one or two sentences", "from_pins": "what comes from which pin",
  "palette": ["#RRGGBB", ...4-6], "type_feel": "the lettering and type", "layout": "how the opener and the content page are
  built", "motifs": "shapes, decorations, illustrations", "avoid": "generic things not to use", "edit_ideas": ["...", x5]}]}"""

ELEMENTS = r'title|heading|header|head|card|word|picture|image|photo|illustration|background|colou?r|font|type|letter|' \
           r'lettering|border|frame|panel|box|band|ribbon|cloud|badge|flower|decoration|shape|page|space|spacing|margin|' \
           r'icon|number|folio|text|layout|grid|column|pin|concept|character|sound|line|curve|corner|edge'
ACTIONS = r'bigger|smaller|larger|bolder|lighter|darker|brighter|softer|thicker|thinner|more|less|add|remove|delete|' \
          r'move|replace|swap|change|make|use|turn|round|curve|tilt|straighten|enlarge|shrink|increase|reduce|put|' \
          r'keep|drop|mix|blend|fill|outline|highlight|spread|centre|center|align|stack|arrange|simplify|calm|brighten'
DETAILS = r'#[0-9a-f]{3,6}\b|\d|red|orange|yellow|green|blue|purple|pink|teal|navy|gold|cream|white|black|grey|gray|' \
          r'brown|top|bottom|left|right|middle|centre|center|corner|behind|under|above|below|beside|next to|around|' \
          r'like pin|like concept|from concept|from pin|edge|half|twice|slightly|a lot|a little|wavy|row|zigzag|circle|round|stripe|dotted|grid|outline|hand-lettered|shadow|gradient|thick|thin'
VAGUE = r'^(make it |it should be |more )?(better|nicer|cool|pretty|good|great|nice|amazing|pop|creative|fun)\W*$'


def _norm_image(path, max_side=1536):
    """a pin as JPEG bytes the AI services accept (GIF/PNG/WebP/large photos are converted and scaled down)"""
    try:
        from PIL import Image
        im = Image.open(path)
        im.seek(0)
        im = im.convert('RGB')
        im.thumbnail((max_side, max_side))
        buf = io.BytesIO()
        im.save(buf, 'JPEG', quality=88)
        data = buf.getvalue()
    except Exception:  # noqa: BLE001 - without Pillow, send the file as it is
        with open(path, 'rb') as f:
            data = f.read()
    return {'inline_data': {'mime_type': 'image/jpeg', 'data': base64.b64encode(data).decode('ascii')}}


def _png_part(path):
    with open(path, 'rb') as f:
        return {'inline_data': {'mime_type': 'image/png', 'data': base64.b64encode(f.read()).decode('ascii')}}


def page_words(max_chars=900):
    """the chapter's real words for the concept pages: book, chapter, first headings, first lines, a word list"""
    with open(os.path.join(paths.WORK, 'content.json'), encoding='utf-8') as f:
        c = json.load(f)
    m, out = c['meta'], []
    out.append('Book: %s' % (m.get('book') or ''))
    out.append('Chapter %s: %s' % (m.get('chapter_no') or '', m.get('chapter_title') or ''))
    for b in c['blocks'][:16]:
        t = b.get('text') or b.get('title') or b.get('caption') or ''
        if b['type'] == 'list':
            t = ', '.join((i if isinstance(i, str) else i.get('text', '')) for i in b.get('items', [])[:6])
        if t:
            out.append('%s: %s' % (b['type'], t[:160]))
    return '\n'.join(out)[:max_chars]


def _load():
    try:
        with open(INDEX, encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return {'concepts': [], 'pins': []}


def _save(data):
    os.makedirs(DIR, exist_ok=True)
    with open(INDEX, 'w', encoding='utf-8') as f:
        json.dump(data, f, indent=1, ensure_ascii=False)


def _public(data):
    out = []
    for c in data['concepts']:
        v = c['versions'][c['current']] if c['versions'] else None
        out.append({'id': c['id'], 'name': c['name'], 'big_idea': c['big_idea'], 'from_pins': c['from_pins'],
                    'palette': c['palette'], 'edit_ideas': c['edit_ideas'], 'error': c.get('error', ''),
                    'image': ('/work/concepts/%s/%s?t=%d' % (c['id'], os.path.basename(v['file']), int(v['at']))) if v else '',
                    'version': c['current'] + 1, 'versions': len(c['versions']), 'last_prompt': v['prompt'] if v else ''})
    return {'concepts': out, 'chosen': data.get('chosen', ''), 'approved': data.get('approved', ''),
            'note': data.get('note', ''), 'job': dict(job)}


def state():
    return _public(_load())


# ---------- painting ----------

def _paint(key, model, parts, prompt, out_path):
    body = {'contents': [{'role': 'user', 'parts': parts + [{'text': prompt}]}],
            'generationConfig': {'responseModalities': ['IMAGE', 'TEXT'], 'imageConfig': {'aspectRatio': '3:2'}}}
    try:
        r = gemini._call('POST', '/models/%s:generateContent' % model, key, body, timeout=300)
    except gemini.GeminiError as e:
        if getattr(e, 'code', None) in (429, 403):
            raise gemini.GeminiError('Google\'s image model needs billing on your Google AI key. Open aistudio.google.com, '
                                     'go to Billing (or "Set up billing") for this key\'s project, then try again. '
                                     'Each concept costs a few cents.') from e
        if getattr(e, 'code', None) != 400:
            raise
        body['generationConfig'].pop('imageConfig')  # an older image model may not take the aspect ratio
        r = gemini._call('POST', '/models/%s:generateContent' % model, key, body, timeout=300)
    parts_out = ((r.get('candidates') or [{}])[0].get('content') or {}).get('parts', [])
    img = next((p.get('inline_data') or p.get('inlineData') for p in parts_out if p.get('inline_data') or p.get('inlineData')), None)
    if not img:
        said = ' '.join(p.get('text', '') for p in parts_out).strip()
        raise gemini.GeminiError('The image model sent no picture back.' + (' It said: ' + said[:200] if said else ''))
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, 'wb') as f:
        f.write(base64.b64decode(img['data']))


def _concept_prompt(c, words):
    return ("Paint a design concept for a printed children's book: ONE flat, front-on view of an open two-page spread "
            "(left page: the chapter opener; right page: a content page). Not a photo of a book, no 3D mockup, no table "
            "or background around it.\n\n"
            "Concept: %s. Big idea: %s\nTake from the reference pins (the images given): %s\nColours: %s\n"
            "Lettering and type: %s\nLayout: %s\nShapes, decorations, illustrations: %s\nDo NOT use: %s\n\n"
            "Use these real words from the chapter on the pages (headings large and readable; body text may be "
            "suggested by neat lines where it is small):\n%s\n\n"
            "Make it look designed by a talented human designer: original, specific to this content, print-ready, "
            "easy for young readers. Use the pins for style and mood only; do not copy their artwork or text."
            % (c['name'], c['big_idea'], c['from_pins'], ', '.join(c['palette']), c['type_feel'], c['layout'],
               c['motifs'], c['avoid'], words))


def start(ref_paths):
    """write the 3 briefs, then paint them in the background; the copilot polls state()"""
    key = settings.get('gemini_api_key')
    if not key:
        return {'error': 'Painting concepts needs a Google AI key with billing on (Settings).'}
    if not os.path.exists(os.path.join(paths.WORK, 'content.json')):
        return {'error': 'Choose a manuscript first.'}
    if not ref_paths:
        return {'error': 'Select a few reference pins first.'}
    if job['running']:
        return {'error': 'Concepts are already being made.'}
    try:
        from . import images
        model = images._image_model(key)
    except gemini.GeminiError as e:
        return {'error': str(e)}
    pins = [_norm_image(p) for p in ref_paths[:6]]
    words = page_words()
    labelled = []
    for i, p in enumerate(pins, 1):
        labelled += [{'text': 'Pin %d:' % i}, p]
    try:
        answer, note = ai.ask_json(BRIEF_SYSTEM, labelled + [{'text': 'The chapter:\n' + words}], BRIEF_SCHEMA)
    except ai.NoAnswer as e:
        return {'error': str(e)}
    briefs = (answer.get('concepts') or [])[:3]
    if not briefs:
        return {'error': 'The AI wrote no concepts. Try again, or with other pins.'}
    import shutil
    shutil.rmtree(DIR, ignore_errors=True)
    data = {'concepts': [], 'pins': ref_paths[:6], 'note': note, 'chosen': '', 'approved': ''}
    for n, b in enumerate(briefs, 1):
        pal = [p for p in (b.get('palette') or []) if re.match(r'^#[0-9a-fA-F]{6}$', str(p))][:6]
        data['concepts'].append({'id': 'concept-%d' % n, 'name': (b.get('name') or 'Concept %d' % n)[:40],
                                 'big_idea': b.get('big_idea', ''), 'from_pins': b.get('from_pins', ''), 'palette': pal,
                                 'type_feel': b.get('type_feel', ''), 'layout': b.get('layout', ''), 'motifs': b.get('motifs', ''),
                                 'avoid': b.get('avoid', ''), 'edit_ideas': [e for e in (b.get('edit_ideas') or []) if e][:5],
                                 'versions': [], 'current': -1})
    _save(data)

    def paint_one(c):
        out = os.path.join(DIR, c['id'], 'v1.png')
        try:
            _paint(key, model, pins, _concept_prompt(c, words), out)
            c['versions'].append({'file': out, 'prompt': 'first concept', 'at': time.time()})
            c['current'] = 0
        except gemini.GeminiError as e:
            c['error'] = str(e)
        with _lock:
            job['done'] += 1
            job['step'] = 'Painted %d of %d concepts' % (job['done'], job['total'])
            _save(data)

    def work():
        job.update(running=True, done=0, total=len(data['concepts']), error='', started=time.time(), step='Painting 3 concepts')
        threads = [threading.Thread(target=paint_one, args=(c,), daemon=True) for c in data['concepts']]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        errs = [c['error'] for c in data['concepts'] if c.get('error')]
        job.update(running=False, step='', error=errs[0] if len(errs) == len(data['concepts']) else '')
    threading.Thread(target=work, daemon=True).start()
    return {'ok': True, 'names': [c['name'] for c in data['concepts']], 'note': note}


def choose(cid):
    data = _load()
    if not any(c['id'] == cid for c in data['concepts']):
        return {'error': 'That concept is gone. Make the concepts again.'}
    data['chosen'] = cid
    _save(data)
    return _public(data)


def edit(cid, instruction):
    """repaint the chosen concept with one change; every version is kept"""
    instruction = (instruction or '').strip()
    if not instruction:
        return {'error': 'Say what to change.'}
    key = settings.get('gemini_api_key')
    data = _load()
    c = next((x for x in data['concepts'] if x['id'] == cid), None)
    if not c or c['current'] < 0:
        return {'error': 'That concept has no picture yet.'}
    if not key:
        return {'error': 'Editing concepts needs a Google AI key with billing on (Settings).'}
    try:
        from . import images
        model = images._image_model(key)
    except gemini.GeminiError as e:
        return {'error': str(e)}
    pins = [_norm_image(p) for p in data.get('pins', []) if os.path.exists(p)][:3]
    # "like pin 2": the pins go in after the current design, labelled, so the request can point at them
    parts = [{'text': 'The current design (edit this one):'}, _png_part(c['versions'][c['current']]['file'])]
    for i, p in enumerate(pins, 1):
        parts += [{'text': 'Reference pin %d (style reference only):' % i}, p]
    other = re.search(r'concept\s*(\d)', instruction, re.I)
    if other:  # "the flowers from concept 1": show that concept too
        o = next((x for x in data['concepts'] if x['id'] == 'concept-%s' % other.group(1) and x['current'] >= 0 and x['id'] != cid), None)
        if o:
            parts += [{'text': 'Concept %s (for reference):' % other.group(1)}, _png_part(o['versions'][o['current']]['file'])]
    prompt = ('Edit the current design: %s\nChange only what is asked. Keep everything else the same: the layout, the '
              'other colours, the words, the style. Keep it a flat, front-on two-page spread.' % instruction)
    out = os.path.join(DIR, cid, 'v%d.png' % (len(c['versions']) + 1))
    try:
        _paint(key, model, parts, prompt, out)
    except gemini.GeminiError as e:
        return {'error': str(e)}
    c['versions'] = c['versions'][:c['current'] + 1]  # editing after an undo drops the undone versions
    c['versions'].append({'file': out, 'prompt': instruction, 'at': time.time()})
    c['current'] = len(c['versions']) - 1
    data['chosen'] = cid
    _save(data)
    return _public(data)


def step(cid, delta):
    """undo (-1) / redo (+1) between versions of a concept"""
    data = _load()
    c = next((x for x in data['concepts'] if x['id'] == cid), None)
    if not c:
        return {'error': 'That concept is gone.'}
    c['current'] = max(0, min(len(c['versions']) - 1, c['current'] + delta))
    _save(data)
    return _public(data)


def approve(cid):
    data = _load()
    c = next((x for x in data['concepts'] if x['id'] == cid and x['current'] >= 0), None)
    if not c:
        return {'error': 'That concept has no picture yet.'}
    data['chosen'] = data['approved'] = cid
    _save(data)
    r = _public(data)
    r['approved_file'] = c['versions'][c['current']]['file']
    return r


# ---------- prompt help ----------

def score(text):
    """how clear an edit request is (0-100), with tips; instant and free (no AI call)"""
    t = (text or '').strip().lower()
    words = len(t.split())
    what = re.search(r'\b(%s)s?\b' % ELEMENTS, t)
    how = re.search(r'\b(%s)\b' % ACTIONS, t)
    detail = re.search(r'(%s)' % DETAILS, t)
    s = (35 if what else 0) + (25 if how else 0) + (25 if detail else 0)
    s += 15 if 4 <= words <= 40 else (8 if words > 40 else 0)
    tips = []
    if re.match(VAGUE, t) or words < 3:
        s = min(s, 25)
        tips.append('Say exactly what to change. "Better" or "nicer" gives the AI nothing to work with.')
    if not what:
        tips.append('Say which part: the title, the headings, the word cards, the background, the colours...')
    if not how:
        tips.append('Say what to do: bigger, bolder, another colour, move it, add, remove...')
    if not detail:
        tips.append('Add a detail: a colour, where on the page, how much, or "like pin 2".')
    if words > 40:
        tips.append('Ask for one or two changes at a time; long lists get half done.')
    fuzzy = re.search(r'\b(pop|better|nicer|cool|nice|fun|creative|amazing|good|great|pretty|fancy|interesting)\b', t)
    if not detail:
        s = min(s, 45 if fuzzy else 65)  # "Clear" needs a concrete detail
        if fuzzy and len(tips) < 2:
            tips.insert(0, 'Words like "%s" are vague: say how (bigger, a colour, an outline, a shape).' % fuzzy.group(1))
    s = max(0, min(100, s))
    return {'score': s, 'label': 'Clear' if s >= 70 else ('Okay' if s >= 40 else 'Vague'), 'tips': tips[:2]}


IMPROVE_SCHEMA = _obj({'prompt': _S})


def improve(cid, text):
    """rewrite a vague request into one clear, specific instruction for this concept"""
    data = _load()
    c = next((x for x in data['concepts'] if x['id'] == cid), None)
    ctx = ('Concept "%s": %s Colours %s. Type: %s. Motifs: %s.' % (c['name'], c['big_idea'], ', '.join(c['palette']), c['type_feel'], c['motifs'])) if c else ''
    system = ('You help a book designer ask an image model for a change to a page design. Rewrite their request as ONE '
              'clear instruction (max 30 words): which part of the page, what to do, and a concrete detail (colour, size, '
              'position or "like pin N"). Keep their intent; do not add unrelated changes. Answer with JSON only: {"prompt": "..."}')
    try:
        answer, _ = ai.ask_json(system, [{'text': '%s\nTheir request: %s' % (ctx, text)}], IMPROVE_SCHEMA, effort='low')
    except ai.NoAnswer as e:
        return {'error': str(e)}
    p = (answer.get('prompt') or '').strip()
    return {'prompt': p, **score(p)} if p else {'error': 'Could not improve that one. Try adding which part and what to change.'}
