"""Approved concept (SVG spread) -> the same spread in InDesign, as native editable objects.

parse()  reads the SVG and flattens it into items in millimetres, in paint order:
           {'k': 'path', 'paths': [[[left, anchor, right], ...], ...], 'closed': [...], 'fill', 'stroke', 'sw', 'op'}
           {'k': 'text', 'x', 'y' (baseline), 'anchor', 'runs': [{'t', 'fill', 'size', 'fonts', 'bold', 'italic'}], 'ls', 'op', 'rot'}
         Rects, circles, ellipses, lines, polygons, polylines and paths (all commands, arcs too) become bezier paths;
         groups, transforms, <use>, CSS classes and inherited styles are applied; gradients use their middle colour.
preview() writes the items back as an SVG, to check the conversion without InDesign.
build()  runs indesign/concept_to_indd.jsx: a 2-page facing spread, the items drawn on it, saved and opened.
"""
import json
import math
import os
import re
import xml.etree.ElementTree as ET

from . import bridge, paths

NS = '{http://www.w3.org/2000/svg}'
SKIP = {'defs', 'clipPath', 'mask', 'pattern', 'symbol', 'linearGradient', 'radialGradient', 'style', 'title', 'desc',
        'metadata', 'filter', 'marker'}
INHERIT = ('fill', 'stroke', 'stroke-width', 'font-family', 'font-size', 'font-weight', 'font-style', 'text-anchor',
           'letter-spacing', 'dominant-baseline', 'fill-opacity', 'stroke-opacity', 'stroke-dasharray')
NAMED = {'black': '#000000', 'white': '#ffffff', 'red': '#ff0000', 'green': '#008000', 'blue': '#0000ff', 'yellow': '#ffff00',
         'orange': '#ffa500', 'purple': '#800080', 'pink': '#ffc0cb', 'gray': '#808080', 'grey': '#808080', 'navy': '#000080',
         'teal': '#008080', 'gold': '#ffd700', 'brown': '#a52a2a', 'transparent': 'none', 'cream': '#fffdd0'}
K = 0.5522847498


# ---------- small helpers ----------

def _tag(el):
    return el.tag.split('}', 1)[-1]


def _num(v, d=0.0):
    try:
        return float(re.match(r'\s*(-?[\d.]+(?:e-?\d+)?)', str(v)).group(1))
    except (AttributeError, ValueError, TypeError):
        return d


def _mul(a, b):  # affine matrices (a, b, c, d, e, f): x' = a x + c y + e, y' = b x + d y + f
    return (a[0] * b[0] + a[2] * b[1], a[1] * b[0] + a[3] * b[1], a[0] * b[2] + a[2] * b[3],
            a[1] * b[2] + a[3] * b[3], a[0] * b[4] + a[2] * b[5] + a[4], a[1] * b[4] + a[3] * b[5] + a[5])


def _pt(m, x, y):
    return (m[0] * x + m[2] * y + m[4], m[1] * x + m[3] * y + m[5])


def _transform(s):
    m = (1, 0, 0, 1, 0, 0)
    for name, args in re.findall(r'(\w+)\s*\(([^)]*)\)', s or ''):
        v = [float(x) for x in re.findall(r'-?[\d.]+(?:e-?\d+)?', args)]
        if name == 'matrix' and len(v) == 6:
            t = tuple(v)
        elif name == 'translate':
            t = (1, 0, 0, 1, v[0], v[1] if len(v) > 1 else 0)
        elif name == 'scale':
            t = (v[0], 0, 0, v[1] if len(v) > 1 else v[0], 0, 0)
        elif name == 'rotate':
            r = math.radians(v[0])
            t = (math.cos(r), math.sin(r), -math.sin(r), math.cos(r), 0, 0)
            if len(v) == 3:
                t = _mul(_mul((1, 0, 0, 1, v[1], v[2]), t), (1, 0, 0, 1, -v[1], -v[2]))
        elif name == 'skewX':
            t = (1, 0, math.tan(math.radians(v[0])), 1, 0, 0)
        elif name == 'skewY':
            t = (1, math.tan(math.radians(v[0])), 0, 1, 0, 0)
        else:
            continue
        m = _mul(m, t)
    return m


def _color(v, grads):
    v = (v or '').strip()
    if not v or v == 'none':
        return 'none'
    if v.startswith('url('):
        g = grads.get(re.sub(r'url\(\s*#?([^)\s]+)\s*\)', r'\1', v).strip('\'"'))
        return g or 'none'
    v = NAMED.get(v.lower(), v)
    if v == 'none':
        return 'none'
    m = re.match(r'#([0-9a-fA-F]{3})$', v)
    if m:
        return '#' + ''.join(c * 2 for c in m.group(1)).lower()
    if re.match(r'#[0-9a-fA-F]{6}', v):
        return v[:7].lower()
    m = re.match(r'rgba?\(\s*([\d.]+%?)\s*,?\s*([\d.]+%?)\s*,?\s*([\d.]+%?)', v)
    if m:
        def c(x):
            return round(float(x[:-1]) * 2.55) if x.endswith('%') else round(float(x))
        return '#%02x%02x%02x' % tuple(max(0, min(255, c(x))) for x in m.groups())
    return '#000000' if v == 'currentColor' else 'none'


def _css(root):
    rules = []
    for st in root.iter(NS + 'style'):
        txt = re.sub(r'/\*.*?\*/', '', st.text or '', flags=re.S)
        for sel, body in re.findall(r'([^{}]+)\{([^}]*)\}', txt):
            decl = dict((k.strip(), v.strip()) for k, v in (d.split(':', 1) for d in body.split(';') if ':' in d))
            for s in sel.split(','):
                rules.append((s.strip(), decl))
    return rules


def _style(el, rules):
    st = {}
    for k in INHERIT + ('opacity', 'stroke-linecap'):
        if el.get(k) is not None:
            st[k] = el.get(k)
    classes = (el.get('class') or '').split()
    for sel, decl in rules:
        if sel == _tag(el) or (sel.startswith('.') and sel[1:] in classes) or \
                (sel.startswith(_tag(el) + '.') and sel.split('.', 1)[1] in classes):
            st.update(decl)
    for d in (el.get('style') or '').split(';'):
        if ':' in d:
            k, v = d.split(':', 1)
            st[k.strip()] = v.strip()
    return st


# ---------- geometry -> bezier subpaths: [[(x,y) start, (c1, c2, p), ...], ...] ----------

def _arc(x1, y1, rx, ry, phi, fa, fs, x2, y2):
    """SVG arc -> cubic segments [(c1, c2, p)]"""
    if rx == 0 or ry == 0:
        return [((x1, y1), (x2, y2), (x2, y2))]
    rx, ry, ph = abs(rx), abs(ry), math.radians(phi)
    cp, sp = math.cos(ph), math.sin(ph)
    dx, dy = (x1 - x2) / 2, (y1 - y2) / 2
    x1p, y1p = cp * dx + sp * dy, -sp * dx + cp * dy
    lam = (x1p / rx) ** 2 + (y1p / ry) ** 2
    if lam > 1:
        rx, ry = rx * math.sqrt(lam), ry * math.sqrt(lam)
    num = rx * rx * ry * ry - rx * rx * y1p * y1p - ry * ry * x1p * x1p
    den = rx * rx * y1p * y1p + ry * ry * x1p * x1p
    co = math.sqrt(max(0, num / den)) if den else 0
    if fa == fs:
        co = -co
    cxp, cyp = co * rx * y1p / ry, -co * ry * x1p / rx
    cx, cy = cp * cxp - sp * cyp + (x1 + x2) / 2, sp * cxp + cp * cyp + (y1 + y2) / 2

    def ang(ux, uy, vx, vy):
        a = math.atan2(ux * vy - uy * vx, ux * vx + uy * vy)
        return a
    t1 = ang(1, 0, (x1p - cxp) / rx, (y1p - cyp) / ry)
    dt = ang((x1p - cxp) / rx, (y1p - cyp) / ry, (-x1p - cxp) / rx, (-y1p - cyp) / ry)
    if not fs and dt > 0:
        dt -= 2 * math.pi
    elif fs and dt < 0:
        dt += 2 * math.pi
    n = max(1, int(math.ceil(abs(dt) / (math.pi / 2) - 1e-9)))
    d = dt / n
    k = 4 / 3 * math.tan(d / 4)
    out = []

    def P(t):
        return (cx + rx * math.cos(t) * cp - ry * math.sin(t) * sp, cy + rx * math.cos(t) * sp + ry * math.sin(t) * cp)

    def D(t):
        return (-rx * math.sin(t) * cp - ry * math.cos(t) * sp, -rx * math.sin(t) * sp + ry * math.cos(t) * cp)
    for i in range(n):
        a, b = t1 + i * d, t1 + (i + 1) * d
        p0, p3, d0, d3 = P(a), P(b), D(a), D(b)
        out.append(((p0[0] + k * d0[0], p0[1] + k * d0[1]), (p3[0] - k * d3[0], p3[1] - k * d3[1]), p3))
    return out


def _path_d(d):
    toks = re.findall(r'[MmLlHhVvCcSsQqTtAaZz]|-?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?', d or '')
    subs, closed, cur, i = [], [], None, 0
    x = y = sx = sy = 0.0
    last_c = last_q = None
    cmd = None

    def nums(n):
        nonlocal i
        v = []
        while len(v) < n and i < len(toks) and not toks[i].isalpha():
            v.append(float(toks[i]))
            i += 1
        return v if len(v) == n else None
    while i < len(toks):
        if toks[i].isalpha():
            cmd = toks[i]
            i += 1
        elif cmd is None:
            i += 1
            continue
        c, rel = cmd.upper(), cmd.islower()
        if c == 'Z':
            if cur:
                closed[-1] = True
            x, y = sx, sy
            cur = None
            last_c = last_q = None
            continue
        if c == 'M':
            v = nums(2)
            if not v:
                break
            x, y = (x + v[0], y + v[1]) if rel else (v[0], v[1])
            sx, sy = x, y
            cur = [(x, y)]
            subs.append(cur)
            closed.append(False)
            cmd = 'l' if rel else 'L'
            last_c = last_q = None
            continue
        if cur is None:  # drawing after Z starts a new subpath at the last point
            cur = [(x, y)]
            subs.append(cur)
            closed.append(False)
        if c in 'LHV':
            if c == 'L':
                v = nums(2)
                if not v:
                    break
                nx, ny = (x + v[0], y + v[1]) if rel else tuple(v)
            elif c == 'H':
                v = nums(1)
                if not v:
                    break
                nx, ny = (x + v[0] if rel else v[0]), y
            else:
                v = nums(1)
                if not v:
                    break
                nx, ny = x, (y + v[0] if rel else v[0])
            cur.append(((x, y), (nx, ny), (nx, ny)))
            x, y = nx, ny
            last_c = last_q = None
        elif c in 'CS':
            if c == 'C':
                v = nums(6)
                if not v:
                    break
                c1 = (x + v[0], y + v[1]) if rel else (v[0], v[1])
                c2, p = ((x + v[2], y + v[3]), (x + v[4], y + v[5])) if rel else ((v[2], v[3]), (v[4], v[5]))
            else:
                v = nums(4)
                if not v:
                    break
                c1 = (2 * x - last_c[0], 2 * y - last_c[1]) if last_c else (x, y)
                c2, p = ((x + v[0], y + v[1]), (x + v[2], y + v[3])) if rel else ((v[0], v[1]), (v[2], v[3]))
            cur.append((c1, c2, p))
            last_c, last_q = c2, None
            x, y = p
        elif c in 'QT':
            if c == 'Q':
                v = nums(4)
                if not v:
                    break
                q, p = ((x + v[0], y + v[1]), (x + v[2], y + v[3])) if rel else ((v[0], v[1]), (v[2], v[3]))
            else:
                v = nums(2)
                if not v:
                    break
                q = (2 * x - last_q[0], 2 * y - last_q[1]) if last_q else (x, y)
                p = (x + v[0], y + v[1]) if rel else (v[0], v[1])
            cur.append(((x + 2 / 3 * (q[0] - x), y + 2 / 3 * (q[1] - y)), (p[0] + 2 / 3 * (q[0] - p[0]), p[1] + 2 / 3 * (q[1] - p[1])), p))
            last_q, last_c = q, None
            x, y = p
        elif c == 'A':
            v = nums(7)
            if not v:
                break
            p = (x + v[5], y + v[6]) if rel else (v[5], v[6])
            cur.extend(_arc(x, y, v[0], v[1], v[2], int(v[3]), int(v[4]), p[0], p[1]))
            x, y = p
            last_c = last_q = None
        else:
            i += 1
    return [(s, cl) for s, cl in zip(subs, closed) if len(s) > 1]


def _ellipse(cx, cy, rx, ry):
    kx, ky = rx * K, ry * K
    return [[(cx + rx, cy), ((cx + rx, cy + ky), (cx + kx, cy + ry), (cx, cy + ry)),
             ((cx - kx, cy + ry), (cx - rx, cy + ky), (cx - rx, cy)),
             ((cx - rx, cy - ky), (cx - kx, cy - ry), (cx, cy - ry)),
             ((cx + kx, cy - ry), (cx + rx, cy - ky), (cx + rx, cy))], True]


def _rect(x, y, w, h, rx, ry):
    if rx <= 0 and ry <= 0:
        return [[(x, y), ((x, y), (x + w, y), (x + w, y)), ((x + w, y), (x + w, y + h), (x + w, y + h)),
                 ((x + w, y + h), (x, y + h), (x, y + h)), ((x, y + h), (x, y), (x, y))], True]
    rx, ry = min(rx or ry, w / 2), min(ry or rx, h / 2)
    kx, ky = rx * K, ry * K
    L = lambda a, b: (a, b, b)  # noqa: E731
    return [[(x + rx, y), L((x + rx, y), (x + w - rx, y)),
             ((x + w - rx + kx, y), (x + w, y + ry - ky), (x + w, y + ry)), L((x + w, y + ry), (x + w, y + h - ry)),
             ((x + w, y + h - ry + ky), (x + w - rx + kx, y + h), (x + w - rx, y + h)), L((x + w - rx, y + h), (x + rx, y + h)),
             ((x + rx - kx, y + h), (x, y + h - ry + ky), (x, y + h - ry)), L((x, y + h - ry), (x, y + ry)),
             ((x, y + ry - ky), (x + rx - kx, y), (x + rx, y))], True]


def _shape(el, tag):
    g = el.get
    if tag == 'rect':
        w, h = _num(g('width')), _num(g('height'))
        if w <= 0 or h <= 0:
            return []
        rx, ry = _num(g('rx'), -1), _num(g('ry'), -1)
        rx, ry = (rx if rx >= 0 else max(ry, 0)), (ry if ry >= 0 else max(rx, 0))
        return [_rect(_num(g('x')), _num(g('y')), w, h, rx, ry)]
    if tag == 'circle':
        r = _num(g('r'))
        return [_ellipse(_num(g('cx')), _num(g('cy')), r, r)] if r > 0 else []
    if tag == 'ellipse':
        rx, ry = _num(g('rx')), _num(g('ry'))
        return [_ellipse(_num(g('cx')), _num(g('cy')), rx, ry)] if rx > 0 and ry > 0 else []
    if tag == 'line':
        a, b = (_num(g('x1')), _num(g('y1'))), (_num(g('x2')), _num(g('y2')))
        return [[[a, (a, b, b)], False]] if a != b else []
    if tag in ('polygon', 'polyline'):
        v = [float(n) for n in re.findall(r'-?[\d.]+(?:e-?\d+)?', g('points') or '')]
        pts = list(zip(v[0::2], v[1::2]))
        if len(pts) < 2:
            return []
        segs = [pts[0]] + [(pts[j - 1], pts[j], pts[j]) for j in range(1, len(pts))]
        if tag == 'polygon':
            segs.append((pts[-1], pts[0], pts[0]))
        return [[segs, tag == 'polygon']]
    if tag == 'path':
        return [[s, cl] for s, cl in _path_d(g('d'))]
    return []


def _to_indd(sub, closed, m, s):
    """one subpath -> InDesign points [[left], [anchor], [right]] in mm"""
    T = lambda p: [round(v * s, 3) for v in _pt(m, p[0], p[1])]  # noqa: E731
    start = sub[0]
    pts = [[T(start), T(start), T(start)]]
    for c1, c2, p in sub[1:]:
        pts[-1][2] = T(c1)
        pts.append([T(c2), T(p), T(p)])
    if closed and len(pts) > 2 and all(abs(a - b) < 0.01 for a, b in zip(pts[-1][1], pts[0][1])):
        pts[0][0] = pts[-1][0]  # the closing point is the start point: keep its incoming handle, drop the copy
        pts.pop()
    return pts


# ---------- the walk ----------

def parse(svg_text, page_w_mm=210.0):
    """SVG spread (viewBox 1400 x 990: two pages side by side) -> (items, spread size in mm)"""
    root = ET.fromstring(svg_text)
    vb = [float(v) for v in re.findall(r'-?[\d.]+', root.get('viewBox') or '0 0 1400 990')][:4]
    if len(vb) < 4:
        vb = [0, 0, 1400, 990]
    s = page_w_mm / (vb[2] / 2)  # svg units -> mm
    base = (1, 0, 0, 1, -vb[0], -vb[1])
    rules = _css(root)
    ids = {el.get('id'): el for el in root.iter() if el.get('id')}
    grads, gop = {}, {}
    for el in root.iter():
        if _tag(el) in ('linearGradient', 'radialGradient') and el.get('id'):
            stops = [st for st in el.iter() if _tag(st) == 'stop']
            if not stops and el.get('{http://www.w3.org/1999/xlink}href', el.get('href', '')).lstrip('#') in ids:
                stops = [st for st in ids[el.get('{http://www.w3.org/1999/xlink}href', el.get('href', '')).lstrip('#')].iter() if _tag(st) == 'stop']
            if stops:
                st = stops[len(stops) // 2]
                sty = _style(st, [])
                ops = [_num(x.get('stop-opacity') or _style(x, []).get('stop-opacity'), 1) for x in stops]
                gop[el.get('id')] = sum(ops) / len(ops)
                grads[el.get('id')] = _color(st.get('stop-color') or sty.get('stop-color') or '#000000', {})
    items = []

    def clip_of(el, m):
        ref = re.match(r'url\(\s*#([^)\s]+)\s*\)', (el.get('clip-path') or _style(el, rules).get('clip-path') or ''))
        cp = ids.get(ref.group(1)) if ref else None
        if cp is None:
            return None
        cm = _mul(m, _transform(cp.get('transform')))
        for ch in cp:
            geo = _shape(ch, _tag(ch))
            if geo:
                cm2 = _mul(cm, _transform(ch.get('transform')))
                return [_to_indd(g, True, cm2, s) for g, cl in geo]
        return None

    def walk(el, m, inh, op, depth=0, clip=None):
        tag = _tag(el)
        if tag in SKIP or depth > 40:
            return
        st = dict(inh)
        own = _style(el, rules)
        st.update({k: v for k, v in own.items() if k in INHERIT})
        if (own.get('display') == 'none') or own.get('visibility') == 'hidden':
            return
        op = op * max(0.0, min(1.0, _num(own.get('opacity'), 1)))
        m = _mul(m, _transform(el.get('transform')))
        clip = clip_of(el, m) or clip
        if tag in ('svg', 'g', 'a'):
            for ch in el:
                walk(ch, m, st, op, depth + 1, clip)
            return
        if tag == 'use':
            ref = ids.get((el.get('{http://www.w3.org/1999/xlink}href') or el.get('href') or '').lstrip('#'))
            if ref is not None:
                walk(ref, _mul(m, (1, 0, 0, 1, _num(el.get('x')), _num(el.get('y')))), st, op, depth + 1)
            return
        if tag == 'text':
            text_item(el, m, st, op)
            return
        geo = _shape(el, tag)
        if not geo:
            return
        fill = _color(st.get('fill', '#000000'), grads)
        fref = re.match(r'url\(\s*#([^)\s]+)', st.get('fill', ''))
        gfop = gop.get(fref.group(1), 1) if fref else 1
        if tag in ('line', 'polyline'):
            fill = 'none' if tag == 'line' else fill
        stroke = _color(st.get('stroke', 'none'), grads)
        if fill == 'none' and stroke == 'none':
            return
        scale = math.sqrt(abs(m[0] * m[3] - m[1] * m[2])) or 1
        items.append({'k': 'path', 'paths': [_to_indd(g, cl, m, s) for g, cl in geo], 'closed': [cl for g, cl in geo],
                      'fill': fill, 'stroke': stroke, 'sw': round(_num(st.get('stroke-width'), 1) * scale * s * 2.8346, 2),
                      'fop': _num(st.get('fill-opacity'), 1) * gfop, 'op': round(op * 100), 'clip': clip, 'dash': bool(st.get('stroke-dasharray')) and st.get('stroke-dasharray') != 'none',
                      'cap': own.get('stroke-linecap', '')})

    def text_item(el, m, st, op):
        scale = math.sqrt(abs(m[0] * m[3] - m[1] * m[2])) or 1
        rot = math.degrees(math.atan2(m[1], m[0]))
        lines = []  # each positioned chunk becomes its own text item

        def run_of(node_st, txt):
            size = _num(node_st.get('font-size'), 16) * scale * s * 2.8346  # pt
            w = str(node_st.get('font-weight', '400')).lower()
            return {'t': txt, 'fill': _color(node_st.get('fill', '#000000'), grads), 'size': round(size, 2),
                    'fonts': [f.strip().strip('"\'') for f in node_st.get('font-family', 'Arial').split(',')],
                    'w': 900 if w in ('900', 'black', 'heavy') else 800 if w in ('800', 'extrabold') else
                    700 if w in ('bold', 'bolder', '700', '600') else 400,
                    'italic': node_st.get('font-style', '') == 'italic'}
        x, y = _num(el.get('x')), _num(el.get('y'))
        cur = {'x': x, 'y': y, 'st': st, 'runs': []}
        lines.append(cur)
        if el.text and el.text.strip('\n'):
            cur['runs'].append(run_of(st, el.text))
        for ch in el:
            if _tag(ch) != 'tspan':
                continue
            cst = dict(st)
            cst.update({k: v for k, v in _style(ch, rules).items() if k in INHERIT})
            nx = ch.get('x')
            ny, dy = ch.get('y'), ch.get('dy')
            if nx is not None or ny is not None or (dy and _num(dy) != 0):
                cur = {'x': _num(nx, cur['x']) if nx is not None else cur['x'],
                       'y': (_num(ny) if ny is not None else cur['y']) + _num(dy, 0) * (1 if not str(dy).endswith('em') else _num(cst.get('font-size'), 16)),
                       'st': cst, 'runs': []}
                lines.append(cur)
            cur['x'] += _num(ch.get('dx'), 0)
            if ch.text:
                cur['runs'].append(run_of(cst, ch.text))
            if ch.tail and ch.tail.strip():
                cur['runs'].append(run_of(st, ch.tail))
        for ln in lines:
            runs = [r for r in ln['runs'] if r['t'].strip()]
            if not runs:
                continue
            for r in runs:
                r['t'] = re.sub(r'\s+', ' ', r['t'])
            runs[0]['t'] = runs[0]['t'].lstrip()
            runs[-1]['t'] = runs[-1]['t'].rstrip()
            lst = ln['st']
            size_u = _num(lst.get('font-size'), 16)
            by = ln['y']
            db = lst.get('dominant-baseline', '')
            if db in ('middle', 'central'):
                by += 0.35 * size_u
            elif db in ('hanging', 'text-before-edge'):
                by += 0.8 * size_u
            px, py = _pt(m, ln['x'], by)
            ls = lst.get('letter-spacing')
            items.append({'k': 'text', 'x': round(px * s, 3), 'y': round(py * s, 3), 'anchor': lst.get('text-anchor', 'start'),
                          'runs': runs, 'ls': round(_num(ls) / max(size_u, 1) * 1000) if ls and ls != 'normal' else 0,
                          'op': round(op * 100), 'rot': round(-rot, 2)})
    walk(root, base, {}, 1.0)
    return items, (round(vb[2] * s, 3), round(vb[3] * s, 3))


def preview(items, size):
    """the items back as SVG (mm units): to check the conversion with the eye"""
    out = ['<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 %s %s">' % size]
    for it in items:
        if it['k'] == 'path':
            d = ''
            for pts, cl in zip(it['paths'], it['closed']):
                d += 'M%s,%s ' % tuple(pts[0][1])
                for a, b in zip(pts, pts[1:] + ([pts[0]] if cl else [])):
                    d += 'C%s,%s %s,%s %s,%s ' % (a[2][0], a[2][1], b[0][0], b[0][1], b[1][0], b[1][1])
                d += 'Z ' if cl else ''
            out.append('<path d="%s" fill="%s" fill-opacity="%s" stroke="%s" stroke-width="%s" opacity="%s"/>'
                       % (d, it['fill'], it['fop'], it['stroke'], it['sw'] / 2.8346, it['op'] / 100))
        else:
            spans = ''.join('<tspan fill="%s" font-size="%s" font-family="%s" font-weight="%s">%s</tspan>'
                            % (r['fill'], r['size'] / 2.8346, ','.join(r['fonts']), r['w'],
                               r['t'].replace('&', '&amp;').replace('<', '&lt;')) for r in it['runs'])
            out.append('<text x="%s" y="%s" text-anchor="%s" opacity="%s">%s</text>' % (it['x'], it['y'], it['anchor'], it['op'] / 100, spans))
    out.append('</svg>')
    return '\n'.join(out)


def build(svg_path, name, page_w_mm=210.0):
    """the concept as a new InDesign document (2-page spread), saved to out/concepts/<name>.indd and left open"""
    with open(svg_path, encoding='utf-8') as f:
        items, size = parse(f.read(), page_w_mm)
    out_dir = os.path.join(paths.OUT, 'concepts')
    os.makedirs(out_dir, exist_ok=True)
    data = os.path.join(out_dir, name + '.json')
    with open(data, 'w', encoding='utf-8') as f:
        json.dump({'items': items, 'page_w': size[0] / 2, 'page_h': size[1]}, f, ensure_ascii=False)
    jsx = os.path.join(paths.RES, 'indesign', 'concept_to_indd.jsx')
    r = bridge.run_file(jsx, {'galley_items': data, 'galley_out': os.path.join(out_dir, name + '.indd'),
                              'galley_jpg': os.path.join(out_dir, name + '.jpg')})
    if str(r).strip() != 'OK':
        return {'error': 'InDesign could not build the concept: ' + str(r)[:300]}
    rep = os.path.join(out_dir, name + '_report.json')
    try:
        with open(rep, encoding='utf-8-sig') as f:
            report = json.load(f)
    except (OSError, ValueError):
        report = {}
    report['fonts_missing'] = sorted(set(x for x in report.get('fonts_missing', []) if x))
    return dict(report, ok=True, items=len(items), indd=os.path.join(out_dir, name + '.indd'), jpg=os.path.join(out_dir, name + '.jpg'))
