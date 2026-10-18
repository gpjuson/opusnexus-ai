"""DOCX template helpers for OpusNexus AI.

1. extract_docx_template_outline(path)
   Turns a .docx Output Template into a *structured* outline for the AI prompt:
   heading levels and section numbers, tables as Markdown tables (columns preserved),
   list items, placeholders and fixed boilerplate - in document order. The previous
   plain-text extraction flattened all of this, so the model could not see the layout.

2. build_docx_from_template(content, template_path, ...)
   Renders AI output (HTML or Markdown) into a copy of the template .docx so the produced
   document inherits the template's styles, page setup, cover page, headers/footers,
   heading numbering, table formatting and Table of Contents.
"""

import copy
import io
import re
from collections import Counter, defaultdict
from datetime import datetime
from html.parser import HTMLParser

import docx
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.table import Table, _Cell
from docx.text.paragraph import Paragraph

_HEADING_NUM_RE = re.compile(r'^\s*(\d{1,2}(?:\.\d{1,3}){0,6})\.?\s+(\S.*)$', re.S)
_MD_WS_RE = re.compile(r'\s+')


# ---------------------------------------------------------------------------
# Shared template analysis
# ---------------------------------------------------------------------------

def _style_id(p_el):
    ppr = p_el.find(qn('w:pPr'))
    if ppr is None:
        return None
    ps = ppr.find(qn('w:pStyle'))
    return ps.get(qn('w:val')) if ps is not None else None


def _num_pr(p_el):
    """(numId, ilvl) from a paragraph's direct numbering, or None."""
    ppr = p_el.find(qn('w:pPr'))
    if ppr is None:
        return None
    npr = ppr.find(qn('w:numPr'))
    if npr is None:
        return None
    nid = npr.find(qn('w:numId'))
    lvl = npr.find(qn('w:ilvl'))
    if nid is None:
        return None
    return nid.get(qn('w:val')), int(lvl.get(qn('w:val'))) if lvl is not None else 0


def _heading_level_from_style(doc, style_id):
    """Outline level (1-based) for heading-like styles, else None."""
    if not style_id:
        return None
    try:
        st = doc.styles.get_by_id(style_id, 1)  # WD_STYLE_TYPE.PARAGRAPH == 1
    except Exception:
        st = None
    name = (st.name if st is not None else style_id) or ''
    m = re.match(r'^heading\s*(\d)$', name.strip(), re.I)
    if m:
        return int(m.group(1))
    if name.strip().lower() == 'title':
        return 1
    return None


def _is_toc_style(doc, style_id):
    if not style_id:
        return False
    try:
        st = doc.styles.get_by_id(style_id, 1)
        name = (st.name or '') if st is not None else style_id
    except Exception:
        name = style_id
    n = name.lower().replace(' ', '')
    return n.startswith('toc') or n == 'tocheading'


def _analyse_headings(doc):
    """Find the numbering list used for headings and the style used per numbering level."""
    body = doc.element.body
    heading_num_ids = Counter()
    for p in body.iter(qn('w:p')):
        sid = _style_id(p)
        np_ = _num_pr(p)
        if np_ and _heading_level_from_style(doc, sid):
            heading_num_ids[np_[0]] += 1
    heading_num_id = heading_num_ids.most_common(1)[0][0] if heading_num_ids else None

    level_styles = defaultdict(Counter)
    if heading_num_id:
        for p in body.iter(qn('w:p')):
            np_ = _num_pr(p)
            if np_ and np_[0] == heading_num_id:
                level_styles[np_[1]][_style_id(p) or 'Normal'] += 1
    style_for_ilvl = {lvl: c.most_common(1)[0][0] for lvl, c in level_styles.items()}
    return heading_num_id, style_for_ilvl


_MC_FALLBACK = '{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback'


def _iter_runs(el):
    """Yield runs in order, skipping mc:Fallback copies; yields None between nested paragraphs."""
    for ch in el:
        if ch.tag == _MC_FALLBACK:
            continue
        if ch.tag == qn('w:r'):
            yield ch
            # textboxes live inside runs (w:drawing / w:pict)
            for sub in ch:
                if sub.tag not in (qn('w:t'), qn('w:rPr')):
                    yield from _iter_runs(sub)
        else:
            if ch.tag == qn('w:p'):
                yield None
            yield from _iter_runs(ch)


def _p_text(p_el):
    """Visible text of a paragraph, excluding struck-through runs and field codes."""
    parts = []
    for r in _iter_runs(p_el):
        if r is None:
            parts.append(' ')
            continue
        rpr = r.find(qn('w:rPr'))
        if rpr is not None and (rpr.find(qn('w:strike')) is not None or rpr.find(qn('w:dstrike')) is not None):
            v = (rpr.find(qn('w:strike')) if rpr.find(qn('w:strike')) is not None else rpr.find(qn('w:dstrike'))).get(qn('w:val'), 'true')
            if v.lower() in ('true', '1', 'on'):
                continue
        for ch in r:
            if ch.tag == qn('w:t') and ch.text:
                parts.append(ch.text)
            elif ch.tag == qn('w:tab'):
                parts.append('\t')
            elif ch.tag in (qn('w:br'), qn('w:cr')):
                parts.append(' ')
    return ''.join(parts)


# ---------------------------------------------------------------------------
# 1. Template outline for the prompt
# ---------------------------------------------------------------------------

def _md_cell(text):
    return _MD_WS_RE.sub(' ', (text or '').replace('|', '/')).strip()


def _table_to_markdown(tbl_el, doc):
    rows = []
    for tr in tbl_el.findall(qn('w:tr')):
        cells = []
        for tc in tr.findall(qn('w:tc')):
            tcpr = tc.find(qn('w:tcPr'))
            if tcpr is not None:
                vm = tcpr.find(qn('w:vMerge'))
                if vm is not None and vm.get(qn('w:val')) is None:
                    cells.append('^')  # continuation of a vertically merged cell
                    continue
            txt = ' <br> '.join(t for t in (_p_text(p).strip() for p in tc.iter(qn('w:p'))) if t)
            span = 1
            if tcpr is not None and tcpr.find(qn('w:gridSpan')) is not None:
                span = int(tcpr.find(qn('w:gridSpan')).get(qn('w:val'), '1'))
            cells.append(_md_cell(txt))
            cells.extend([''] * (span - 1))
        rows.append(cells)
    if not rows:
        return ''
    ncols = max(len(r) for r in rows)
    rows = [r + [''] * (ncols - len(r)) for r in rows]
    out = [f'TABLE ({ncols} columns, {len(rows)} rows in template; first row is the header):']
    out.append('| ' + ' | '.join(rows[0]) + ' |')
    out.append('|' + '---|' * ncols)
    for r in rows[1:]:
        if any(c.strip() for c in r):
            out.append('| ' + ' | '.join(r) + ' |')
    blank_rows = sum(1 for r in rows[1:] if not any(c.strip() for c in r))
    if blank_rows:
        out.append(f'(+ {blank_rows} empty row(s) to be filled with content)')
    return '\n'.join(out)


def _hdr_ftr_text(doc):
    hdr, ftr = [], []
    for s in doc.sections:
        for part, bucket in ((s.header, hdr), (s.footer, ftr)):
            try:
                t = ' '.join(_p_text(p).strip() for p in part._element.iter(qn('w:p')))
                t = re.sub(r'\s+', ' ', t).strip()
                if t and t not in bucket:
                    bucket.append(t)
            except Exception:
                pass
    return hdr, ftr


def extract_docx_template_outline(path):
    """Return a structure-preserving outline of a .docx template (Markdown-like)."""
    doc = docx.Document(path)
    heading_num_id, _ = _analyse_headings(doc)
    counters = [0] * 9
    lines = []

    hdr, ftr = _hdr_ftr_text(doc)
    lines.append('[TEMPLATE OUTLINE - "#" marks heading levels (# = level 1, ## = level 2, ...). '
                 'Section numbers are produced by the template\'s automatic numbering. '
                 'Items in << >> or { } are authoring guidance / placeholders.]')
    if hdr:
        lines.append(f'[Page header text: {" || ".join(hdr)}]')
    if ftr:
        lines.append(f'[Page footer text: {" || ".join(ftr)}]')
    lines.append('')

    in_toc_field = False
    has_toc = any(re.search(r'\bTOC\b', t.text or '') for t in doc.element.body.iter(qn('w:instrText')))
    seen_toc = cover_noted = False
    for el in doc.element.body.iterchildren():
        tag = el.tag.rsplit('}', 1)[-1]
        blocks = [el]
        if tag == 'sdt':
            content = el.find(qn('w:sdtContent'))
            if content is None:
                continue
            if any('TOC' in (t.text or '') for t in el.iter(qn('w:instrText'))):
                seen_toc = True
                lines.append('[TABLE OF CONTENTS - supplied by the template; do not reproduce]')
                continue
            blocks = list(content)
        for b in blocks:
            btag = b.tag.rsplit('}', 1)[-1]
            if btag == 'tbl':
                md = _table_to_markdown(b, doc)
                if md:
                    lines.append(md)
                    lines.append('')
                continue
            if btag != 'p':
                continue
            instr = ''.join(t.text or '' for t in b.iter(qn('w:instrText')))
            if re.search(r'\bTOC\b', instr):
                in_toc_field = True
                seen_toc = True
                lines.append('[TABLE OF CONTENTS - supplied by the template; do not reproduce]')
            elif has_toc and not seen_toc:
                # Cover page (before the TOC) is kept from the template by the DOCX export
                if not cover_noted and _p_text(b).strip():
                    lines.append('[COVER PAGE - supplied by the template; do not reproduce]')
                    cover_noted = True
                continue
            sid = _style_id(b)
            if in_toc_field or _is_toc_style(doc, sid):
                # TOC field ends when its outermost fldChar 'end' closes; simple heuristic:
                if in_toc_field and not _is_toc_style(doc, sid) and not instr:
                    in_toc_field = False
                else:
                    continue
            text = _MD_WS_RE.sub(' ', _p_text(b)).strip()
            np_ = _num_pr(b)
            style_level = _heading_level_from_style(doc, sid)
            if np_ and heading_num_id and np_[0] == heading_num_id:
                ilvl = np_[1]
                counters[ilvl] += 1
                for i in range(ilvl + 1, len(counters)):
                    counters[i] = 0
                number = '.'.join(str(c) for c in counters[:ilvl + 1])
                if text:
                    lines.append(f"{'#' * min(ilvl + 1, 6)} {number} {text}")
                continue
            if style_level:
                if text:
                    lines.append(f"{'#' * style_level} {text}   (unnumbered heading)")
                continue
            if not text:
                continue
            if np_:
                lines.append(f'- {text}')
            else:
                lines.append(text)
    return re.sub(r'\n{3,}', '\n\n', '\n'.join(lines)).strip()


# ---------------------------------------------------------------------------
# 2. HTML / Markdown -> DOCX inside the template
# ---------------------------------------------------------------------------

class _Node:
    __slots__ = ('tag', 'attrs', 'children', 'parent')

    def __init__(self, tag, attrs=None, parent=None):
        self.tag = tag
        self.attrs = dict(attrs or [])
        self.children = []
        self.parent = parent


_VOID = {'br', 'hr', 'img', 'meta', 'link', 'input', 'col', 'base'}
_SKIP = {'style', 'script', 'head', 'title', 'meta', 'link'}
_AUTOCLOSE = {'p': {'p'}, 'li': {'li'}, 'tr': {'tr', 'td', 'th'}, 'td': {'td', 'th'}, 'th': {'td', 'th'},
              'h1': {'p'}, 'h2': {'p'}, 'h3': {'p'}, 'h4': {'p'}, 'h5': {'p'}, 'h6': {'p'},
              'table': {'p'}, 'ul': {'p'}, 'ol': {'p'}}


class _TreeBuilder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Node('root')
        self.cur = self.root

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        closers = _AUTOCLOSE.get(tag)
        if closers and self.cur.tag in closers:
            self.cur = self.cur.parent or self.root
        node = _Node(tag, attrs, self.cur)
        self.cur.children.append(node)
        if tag not in _VOID:
            self.cur = node

    def handle_startendtag(self, tag, attrs):
        node = _Node(tag.lower(), attrs, self.cur)
        self.cur.children.append(node)

    def handle_endtag(self, tag):
        tag = tag.lower()
        n = self.cur
        while n is not None and n.tag != tag:
            n = n.parent
        if n is not None and n.parent is not None:
            self.cur = n.parent

    def handle_data(self, data):
        if data:
            self.cur.children.append(data)


def markdown_to_html(md):
    """Minimal Markdown -> HTML (headings, lists, tables, code, emphasis)."""
    import html as _h

    def inline(s):
        s = _h.escape(s)
        s = re.sub(r'`([^`]+)`', r'<code>\1</code>', s)
        s = re.sub(r'\*\*([^*]+)\*\*', r'<strong>\1</strong>', s)
        s = re.sub(r'__([^_]+)__', r'<strong>\1</strong>', s)
        s = re.sub(r'(^|[^*])\*([^*\s][^*]*)\*', r'\1<em>\2</em>', s)
        return s.replace('&lt;br&gt;', '<br>')

    lines = (md or '').replace('\r\n', '\n').split('\n')
    out, para, i = [], [], 0

    def flush():
        if para:
            out.append(f"<p>{inline(' '.join(para))}</p>")
            para.clear()

    while i < len(lines):
        line = lines[i]
        if line.startswith('```'):
            flush()
            buf = []
            i += 1
            while i < len(lines) and not lines[i].startswith('```'):
                buf.append(lines[i])
                i += 1
            i += 1
            out.append(f"<pre>{_h.escape(chr(10).join(buf))}</pre>")
            continue
        m = re.match(r'^(#{1,6})\s+(.*)$', line)
        if m:
            flush()
            out.append(f"<h{len(m.group(1))}>{inline(m.group(2))}</h{len(m.group(1))}>")
            i += 1
            continue
        if re.match(r'^\s*\|.*\|\s*$', line) and i + 1 < len(lines) and re.match(r'^\s*\|?\s*:?-{2,}', lines[i + 1]):
            flush()
            cells = lambda r: [c.strip() for c in r.strip().strip('|').split('|')]
            out.append('<table><tr>' + ''.join(f'<th>{inline(c)}</th>' for c in cells(line)) + '</tr>')
            i += 2
            while i < len(lines) and re.match(r'^\s*\|.*\|\s*$', lines[i]):
                out.append('<tr>' + ''.join(f'<td>{inline(c)}</td>' for c in cells(lines[i])) + '</tr>')
                i += 1
            out.append('</table>')
            continue
        if re.match(r'^\s*([-*+]|\d+[.)])\s+', line):
            flush()
            ordered = bool(re.match(r'^\s*\d+[.)]\s+', line))
            out.append('<ol>' if ordered else '<ul>')
            while i < len(lines) and re.match(r'^\s*([-*+]|\d+[.)])\s+', lines[i]):
                item_text = re.sub(r'^\s*([-*+]|\d+[.)])\s+', '', lines[i])
                out.append(f"<li>{inline(item_text)}</li>")
                i += 1
            out.append('</ol>' if ordered else '</ul>')
            continue
        if not line.strip():
            flush()
        else:
            para.append(line.strip())
        i += 1
    flush()
    return '\n'.join(out)


def normalize_ai_html(text):
    """Convert stray Markdown headings / bold that models sometimes mix into HTML output."""
    if not text or not _looks_like_html(text):
        return text

    def h(m):
        lvl = len(m.group(1))
        return f'<h{lvl}>{m.group(2).strip()}</h{lvl}>'
    text = re.sub(r'(?m)^[ \t]*(#{1,6})[ \t]+([^<\n][^\n]*?)[ \t]*#*[ \t]*$', h, text)
    text = re.sub(r'\*\*([^*<>\n]+)\*\*', r'<strong>\1</strong>', text)
    return text


def _looks_like_html(text):
    t = text.lstrip()
    return t.startswith('<') and bool(re.search(r'</(p|h\d|table|div|ul|ol|body|html|section)>', t, re.I))


def _set_update_fields(doc):
    settings = doc.settings.element
    uf = settings.find(qn('w:updateFields'))
    if uf is None:
        uf = OxmlElement('w:updateFields')
        settings.append(uf)
    uf.set(qn('w:val'), 'true')


def _make_toc_paragraph(proto_p, instr):
    p = OxmlElement('w:p')
    ppr = proto_p.find(qn('w:pPr')) if proto_p is not None else None
    if ppr is not None:
        p.append(copy.deepcopy(ppr))

    def run(child):
        r = OxmlElement('w:r')
        r.append(child)
        p.append(r)

    b = OxmlElement('w:fldChar'); b.set(qn('w:fldCharType'), 'begin'); run(b)
    it = OxmlElement('w:instrText'); it.set(qn('xml:space'), 'preserve'); it.text = f' {instr.strip()} '; run(it)
    s = OxmlElement('w:fldChar'); s.set(qn('w:fldCharType'), 'separate'); run(s)
    t = OxmlElement('w:t'); t.text = 'Right-click and choose "Update Field" to refresh the Table of Contents.'; run(t)
    e = OxmlElement('w:fldChar'); e.set(qn('w:fldCharType'), 'end'); run(e)
    return p


def _is_blank_block(el):
    if el.tag != qn('w:p'):
        return False
    return not _p_text(el).strip()


def _strip_template_body(doc):
    """Keep cover page + TOC (refreshed), drop the template's sample content."""
    body = doc.element.body
    children = [c for c in body.iterchildren() if c.tag != qn('w:sectPr')]
    keep_until = -1
    toc_idx = None
    for i, el in enumerate(children):
        if any(re.search(r'\bTOC\b', t.text or '') for t in el.iter(qn('w:instrText'))):
            toc_idx = i
            break

    if toc_idx is not None:
        el = children[toc_idx]
        if el.tag == qn('w:sdt'):
            keep_until = toc_idx
        else:
            depth, end_idx = 0, toc_idx
            for j in range(toc_idx, len(children)):
                for fc in children[j].iter(qn('w:fldChar')):
                    t = fc.get(qn('w:fldCharType'))
                    depth += 1 if t == 'begin' else (-1 if t == 'end' else 0)
                end_idx = j
                if depth <= 0:
                    break
            instr = ''.join(t.text or '' for t in el.iter(qn('w:instrText')))
            instr = re.search(r'TOC[^\\]*(?:\\[^\\]+)*', instr)
            instr = instr.group(0).split('PAGEREF')[0] if instr else 'TOC \\o "1-3" \\h \\z \\u'
            # Preserve anything before the field inside the TOC's first paragraph? Keep it simple:
            new_p = _make_toc_paragraph(el, instr)
            el.addprevious(new_p)
            for j in range(toc_idx, end_idx + 1):
                body.remove(children[j])
            children = [c for c in body.iterchildren() if c.tag != qn('w:sectPr')]
            keep_until = children.index(new_p)
        # keep trailing blank paragraphs that carry page/section breaks after the TOC
        k = keep_until + 1
        while k < len(children) and _is_blank_block(children[k]):
            el = children[k]
            has_break = any(br.get(qn('w:type')) == 'page' for br in el.iter(qn('w:br'))) or \
                el.find('.//' + qn('w:sectPr')) is not None
            if has_break:
                keep_until = k
            k += 1
    else:
        first_heading = next((i for i, c in enumerate(children)
                              if c.tag == qn('w:p') and _heading_level_from_style(doc, _style_id(c))), len(children))
        for i, c in enumerate(children[:first_heading]):
            if c.find('.//' + qn('w:sectPr')) is not None:
                keep_until = i

    for c in children[keep_until + 1:]:
        body.remove(c)

    # Drop dangling bookmarks left behind by removed content
    starts = {b.get(qn('w:id')): b for b in body.iter(qn('w:bookmarkStart'))}
    ends = {b.get(qn('w:id')): b for b in body.iter(qn('w:bookmarkEnd'))}
    for bid, el in list(starts.items()):
        if bid not in ends:
            el.getparent().remove(el)
    for bid, el in list(ends.items()):
        if bid not in starts:
            el.getparent().remove(el)


class _TemplateRenderer:
    def __init__(self, doc):
        self.doc = doc
        self.body = doc.element.body
        self.heading_num_id, self.style_for_ilvl = _analyse_headings(doc)
        self.style_ids = {s.style_id for s in doc.styles}
        self.style_names = {s.name: s.style_id for s in doc.styles if s.name}
        self.table_protos = self._collect_table_protos()

    # -- template tables -------------------------------------------------------
    def _collect_table_protos(self):
        protos = []
        for t in self.doc.tables:
            tbl = t._tbl
            trs = tbl.findall(qn('w:tr'))
            if not trs:
                continue
            header = tuple(_md_cell(_p_text(tc)).lower() for tc in trs[0].findall(qn('w:tc')))
            protos.append({'tbl': copy.deepcopy(tbl), 'header': header,
                           'cols': len(trs[0].findall(qn('w:tc'))), 'rows': len(trs)})
        return protos

    def _pick_table_proto(self, header_texts, ncols):
        norm = [_md_cell(h).lower() for h in header_texts]
        best, best_score = None, 0.0
        for p in self.table_protos:
            if p['cols'] != ncols or not any(p['header']):
                continue
            matches = sum(1 for a, b in zip(norm, p['header']) if a and b and (a == b or a in b or b in a))
            score = matches / max(ncols, 1)
            if score > best_score:
                best, best_score = p, score
        if best and best_score >= 0.5:
            return best
        candidates = [p for p in self.table_protos if p['cols'] >= 2 and p['rows'] >= 2]
        if not candidates:
            return None
        return max(candidates, key=lambda p: p['cols'] * p['rows'])

    # -- low-level helpers -------------------------------------------------------
    def _style(self, *names):
        for n in names:
            if n in self.style_ids:
                return n
            if n in self.style_names:
                return self.style_names[n]
        return None

    def _append_block(self, container, el):
        if container is None:
            sect = self.body.find(qn('w:sectPr'))
            if sect is not None:
                sect.addprevious(el)
            else:
                self.body.append(el)
        else:
            container.append(el)

    def _new_p(self, container, style_id=None, ppr_proto=None):
        p = OxmlElement('w:p')
        if ppr_proto is not None:
            ppr = copy.deepcopy(ppr_proto)
            for n in ppr.findall(qn('w:numPr')):
                ppr.remove(n)
            p.append(ppr)
        if style_id:
            ppr = p.find(qn('w:pPr'))
            if ppr is None:
                ppr = OxmlElement('w:pPr')
                p.insert(0, ppr)
            ps = ppr.find(qn('w:pStyle'))
            if ps is None:
                ps = OxmlElement('w:pStyle')
                ppr.insert(0, ps)
            ps.set(qn('w:val'), style_id)
        self._append_block(container, p)
        return p

    def _add_run(self, p, text, fmt, rpr_proto=None):
        r = OxmlElement('w:r')
        # CT_RPr's get_or_add_* helpers keep child elements in the schema order Word requires
        rpr = copy.deepcopy(rpr_proto) if rpr_proto is not None else OxmlElement('w:rPr')
        if fmt.get('b'):
            rpr.get_or_add_b().set(qn('w:val'), '1')
        if fmt.get('i'):
            rpr.get_or_add_i().set(qn('w:val'), '1')
        if fmt.get('u'):
            rpr.get_or_add_u().set(qn('w:val'), 'single')
        if fmt.get('code'):
            f = rpr.get_or_add_rFonts()
            for a in ('w:ascii', 'w:hAnsi', 'w:cs'):
                f.set(qn(a), 'Courier New')
        if fmt.get('sup') or fmt.get('sub'):
            rpr.get_or_add_vertAlign().set(qn('w:val'), 'superscript' if fmt.get('sup') else 'subscript')
        if len(rpr):
            r.append(rpr)
        parts = text.split('\n')
        for idx, part in enumerate(parts):
            if idx:
                r.append(OxmlElement('w:br'))
            if part:
                t = OxmlElement('w:t')
                t.set(qn('xml:space'), 'preserve')
                t.text = part
                r.append(t)
        p.append(r)

    # -- inline content ----------------------------------------------------------
    def _inline_runs(self, node, fmt=None, out=None):
        fmt = dict(fmt or {})
        out = [] if out is None else out
        if isinstance(node, str):
            out.append((node, fmt))
            return out
        tag = node.tag
        if tag in _SKIP:
            return out
        if tag in ('b', 'strong', 'th'):
            fmt['b'] = True
        elif tag in ('i', 'em', 'cite'):
            fmt['i'] = True
        elif tag in ('u', 'ins', 'a'):
            fmt['u'] = True
        elif tag in ('code', 'kbd', 'samp', 'tt'):
            fmt['code'] = True
        elif tag == 'sup':
            fmt['sup'] = True
        elif tag == 'sub':
            fmt['sub'] = True
        elif tag in ('s', 'strike', 'del'):
            return out  # struck-through text is not part of the deliverable
        if tag == 'br':
            out.append(('\n', fmt))
            return out
        for ch in node.children:
            self._inline_runs(ch, fmt, out)
        return out

    def _write_runs(self, p, runs, rpr_proto=None, prefix=''):
        # collapse HTML whitespace
        merged, first = [], True
        for text, fmt in runs:
            if text == '\n':
                merged.append((text, fmt))
                continue
            t = _MD_WS_RE.sub(' ', text)
            if first:
                t = t.lstrip()
            if t:
                merged.append((t, fmt))
                first = False
        if merged and merged[-1][0] != '\n':
            merged[-1] = (merged[-1][0].rstrip(), merged[-1][1])
        if prefix:
            self._add_run(p, prefix, {}, rpr_proto)
        for text, fmt in merged:
            if text:
                self._add_run(p, text, fmt, rpr_proto)

    # -- blocks ------------------------------------------------------------------
    _BLOCK_TAGS = {'p', 'div', 'section', 'article', 'header', 'footer', 'main', 'h1', 'h2', 'h3', 'h4', 'h5',
                   'h6', 'ul', 'ol', 'table', 'pre', 'blockquote', 'hr', 'body', 'html', 'figure', 'dl', 'nav',
                   'aside', 'thead', 'tbody', 'tfoot', 'tr', 'li'}

    def render(self, root):
        self._render_children(root, None)

    def _render_children(self, node, container, cell_ctx=None):
        pending = []

        def flush():
            if pending and any((isinstance(x, str) and x.strip()) or not isinstance(x, str) for x in pending):
                runs = []
                for x in pending:
                    self._inline_runs(x, None, runs)
                if any(t.strip() for t, _ in runs):
                    self._paragraph(container, runs, cell_ctx)
            pending.clear()

        for ch in node.children:
            if isinstance(ch, str) or ch.tag not in self._BLOCK_TAGS:
                if not isinstance(ch, str) and ch.tag in _SKIP:
                    continue
                pending.append(ch)
                continue
            flush()
            self._block(ch, container, cell_ctx)
        flush()

    def _paragraph(self, container, runs, cell_ctx, style=None, prefix=''):
        if cell_ctx:
            p = self._new_p(container, None, cell_ctx.get('ppr'))
            self._write_runs(p, runs, cell_ctx.get('rpr'), prefix)
        else:
            p = self._new_p(container, style or self._style('Normal'))
            self._write_runs(p, runs, None, prefix)
        return p

    def _block(self, node, container, cell_ctx=None, list_level=0):
        tag = node.tag
        if tag in ('html', 'body', 'div', 'section', 'article', 'main', 'header', 'footer', 'figure', 'nav',
                   'aside', 'thead', 'tbody', 'tfoot', 'dl'):
            self._render_children(node, container, cell_ctx)
        elif re.fullmatch(r'h[1-6]', tag):
            self._heading(node, container, cell_ctx, int(tag[1]))
        elif tag == 'p':
            runs = self._inline_runs(node)
            if any(t.strip() for t, _ in runs):
                self._paragraph(container, runs, cell_ctx)
        elif tag in ('ul', 'ol'):
            self._list(node, container, cell_ctx, tag == 'ol', list_level)
        elif tag == 'li':
            self._list(_wrap('ul', node), container, cell_ctx, False, list_level)
        elif tag == 'table':
            if cell_ctx:  # nested table -> flatten into text rows
                for tr in _find_all(node, 'tr'):
                    texts = [''.join(t for t, _ in self._inline_runs(c)).strip() for c in tr.children
                             if not isinstance(c, str) and c.tag in ('td', 'th')]
                    self._paragraph(container, [(' | '.join(texts), {})], cell_ctx)
            else:
                self._table(node)
        elif tag == 'tr':
            self._table(_wrap('table', node))
        elif tag == 'pre':
            text = ''.join(t for t, _ in self._inline_runs(node))
            for line in text.strip('\n').split('\n'):
                p = self._new_p(container, None if cell_ctx else self._style('Normal'),
                                cell_ctx.get('ppr') if cell_ctx else None)
                self._add_run(p, line, {'code': True}, cell_ctx.get('rpr') if cell_ctx else None)
        elif tag == 'blockquote':
            runs = self._inline_runs(node)
            for i, (t, f) in enumerate(runs):
                f = dict(f); f['i'] = True; runs[i] = (t, f)
            self._paragraph(container, runs, cell_ctx, self._style('Quote', 'Normal'))
        elif tag == 'hr':
            return

    def _heading(self, node, container, cell_ctx, tag_level):
        runs = self._inline_runs(node)
        text = ''.join(t for t, _ in runs).strip()
        if not text:
            return
        if cell_ctx:
            for i, (t, f) in enumerate(runs):
                f = dict(f); f['b'] = True; runs[i] = (t, f)
            self._paragraph(container, runs, cell_ctx)
            return
        m = _HEADING_NUM_RE.match(_MD_WS_RE.sub(' ', text))
        if m and self.heading_num_id:
            number, title = m.group(1), m.group(2)
            ilvl = min(number.count('.'), 8)
            style = self._style(self.style_for_ilvl.get(ilvl, ''), f'Heading{min(ilvl + 1, 9)}',
                                f'Heading {min(ilvl + 1, 9)}', 'Heading1')
            p = self._new_p(container, style)
            ppr = p.find(qn('w:pPr'))
            npr = OxmlElement('w:numPr')
            il = OxmlElement('w:ilvl'); il.set(qn('w:val'), str(ilvl)); npr.append(il)
            ni = OxmlElement('w:numId'); ni.set(qn('w:val'), str(self.heading_num_id)); npr.append(ni)
            ps = ppr.find(qn('w:pStyle'))
            (ps.addnext(npr) if ps is not None else ppr.insert(0, npr))
            is_heading_style = bool(re.match(r'^heading\s*\d', (self._style_name(style) or ''), re.I))
            self._add_run(p, title, {'b': not is_heading_style})
            return
        style = self._style(f'Heading{tag_level}', f'Heading {tag_level}', 'Heading1')
        p = self._new_p(container, style)
        self._write_runs(p, runs)

    def _style_name(self, style_id):
        try:
            return self.doc.styles.get_by_id(style_id, 1).name
        except Exception:
            return None

    def _list(self, node, container, cell_ctx, ordered, level):
        idx = 0
        for li in node.children:
            if isinstance(li, str) or li.tag != 'li':
                if not isinstance(li, str) and li.tag in ('ul', 'ol'):
                    self._list(li, container, cell_ctx, li.tag == 'ol', level + 1)
                continue
            idx += 1
            inline_nodes = [c for c in li.children if isinstance(c, str) or c.tag not in ('ul', 'ol', 'table', 'p', 'div')]
            runs = []
            for c in inline_nodes:
                self._inline_runs(c, None, runs)
            for c in li.children:
                if not isinstance(c, str) and c.tag in ('p', 'div') and not runs:
                    self._inline_runs(c, None, runs)
            prefix = f'{idx}. ' if ordered else '\u2022 '
            if cell_ctx:
                self._paragraph(container, runs, cell_ctx, prefix=('    ' * level) + prefix)
            else:
                lvl_suffix = '' if level == 0 else f' {level + 1}'
                style = self._style(f"List {'Number' if ordered else 'Bullet'}{lvl_suffix}")
                if style:
                    self._paragraph(container, runs, None, style)
                else:
                    p = self._paragraph(container, runs, None, self._style('List Paragraph', 'ListParagraph', 'Normal'),
                                        prefix=prefix)
                    if level:
                        Paragraph(p, self.doc._body).paragraph_format.left_indent = docx.shared.Cm(0.63 * (level + 1))
            for c in li.children:
                if not isinstance(c, str) and c.tag in ('ul', 'ol'):
                    self._list(c, container, cell_ctx, c.tag == 'ol', level + 1)
                elif not isinstance(c, str) and c.tag == 'table' and not cell_ctx:
                    self._table(c)

    def _table(self, node):
        rows = []
        for tr in _find_all(node, 'tr'):
            cells = [c for c in tr.children if not isinstance(c, str) and c.tag in ('td', 'th')]
            if cells:
                rows.append((tr, cells))
        if not rows:
            return
        ncols = max(sum(int(c.attrs.get('colspan', '1') or 1) if str(c.attrs.get('colspan', '1')).isdigit() else 1
                        for c in cells) for _, cells in rows)
        header_texts = [''.join(t for t, _ in self._inline_runs(c)).strip() for c in rows[0][1]]
        proto = self._pick_table_proto(header_texts, ncols)
        has_header = all(c.tag == 'th' for c in rows[0][1]) or (rows[0][0].parent and rows[0][0].parent.tag == 'thead')

        if proto is not None:
            tbl = copy.deepcopy(proto['tbl'])
            proto_trs = tbl.findall(qn('w:tr'))
            for tr in proto_trs:
                tbl.remove(tr)
            hdr_tr = proto_trs[0]
            body_tr = proto_trs[1] if len(proto_trs) > 1 else proto_trs[0]
        else:
            tbl = self.doc.add_table(rows=1, cols=ncols)._tbl
            style = self._style('Table Grid', 'TableGrid')
            if style:
                Table(tbl, self.doc._body).style = self.doc.styles.get_by_id(style, 3)
            hdr_tr = body_tr = copy.deepcopy(tbl.findall(qn('w:tr'))[0])
            for tr in tbl.findall(qn('w:tr')):
                tbl.remove(tr)
            tbl.getparent().remove(tbl)

        # Grid: keep template column widths when the column count matches, else split evenly
        grid = tbl.find(qn('w:tblGrid'))
        proto_cols = grid.findall(qn('w:gridCol')) if grid is not None else []
        widths = [int(g.get(qn('w:w'), '0') or 0) for g in proto_cols]
        if len(widths) != ncols or not all(widths):
            tblw = tbl.find(qn('w:tblPr') + '/' + qn('w:tblW'))
            total = sum(widths) or (int(tblw.get(qn('w:w'))) if tblw is not None and tblw.get(qn('w:type')) == 'dxa'
                                    and str(tblw.get(qn('w:w'), '')).isdigit() else 9000)
            widths = [total // ncols] * ncols
            if grid is None:
                grid = OxmlElement('w:tblGrid')
                tbl.find(qn('w:tblPr')).addnext(grid)
            for g in list(grid):
                grid.remove(g)
            for w in widths:
                g = OxmlElement('w:gridCol'); g.set(qn('w:w'), str(w)); grid.append(g)

        for r_idx, (tr_node, cells) in enumerate(rows):
            is_hdr = r_idx == 0 and (has_header or proto is not None and proto['rows'] > 1)
            src_tr = hdr_tr if is_hdr else body_tr
            tr = copy.deepcopy(src_tr)
            src_tcs = tr.findall(qn('w:tc'))
            for tc in src_tcs:
                tr.remove(tc)
            col = 0
            for c_idx, cnode in enumerate(cells):
                span = int(cnode.attrs.get('colspan', '1')) if str(cnode.attrs.get('colspan', '1')).isdigit() else 1
                span = max(1, min(span, ncols - col))
                tc_proto = src_tcs[min(c_idx, len(src_tcs) - 1)] if src_tcs else OxmlElement('w:tc')
                tc = copy.deepcopy(tc_proto)
                p0 = tc.find(qn('w:p'))
                ppr = copy.deepcopy(p0.find(qn('w:pPr'))) if p0 is not None and p0.find(qn('w:pPr')) is not None else None
                r0 = p0.find('.//' + qn('w:r')) if p0 is not None else None
                rpr = copy.deepcopy(r0.find(qn('w:rPr'))) if r0 is not None and r0.find(qn('w:rPr')) is not None else None
                if ppr is not None:
                    rpr_mark = ppr.find(qn('w:rPr'))
                    if rpr is None and rpr_mark is not None:
                        rpr = copy.deepcopy(rpr_mark)
                if rpr is not None:  # track-change markers are not valid on new runs
                    for tagname in ('w:ins', 'w:del', 'w:moveFrom', 'w:moveTo', 'w:rPrChange'):
                        for e in rpr.findall(qn(tagname)):
                            rpr.remove(e)
                for ch in list(tc):
                    if ch.tag != qn('w:tcPr'):
                        tc.remove(ch)
                tcpr = tc.get_or_add_tcPr()
                for tagname in ('w:gridSpan', 'w:vMerge', 'w:hMerge'):
                    for e in tcpr.findall(qn(tagname)):
                        tcpr.remove(e)
                tcw = tcpr.get_or_add_tcW()
                tcw.set(qn('w:w'), str(sum(widths[col:col + span])))
                tcw.set(qn('w:type'), 'dxa')
                if span > 1:
                    tcpr.grid_span = span
                if rpr is not None and cnode.tag == 'th':
                    rpr.get_or_add_b().set(qn('w:val'), '1')
                ctx = {'ppr': ppr, 'rpr': rpr}
                before = len(tc)
                self._render_children(cnode, tc, ctx)
                if len(tc) == before:
                    self._new_p(tc, None, ppr)
                tr.append(tc)
                col += span
            while col < ncols:  # pad short rows
                tc = OxmlElement('w:tc')
                tcpr = OxmlElement('w:tcPr'); tcw = OxmlElement('w:tcW')
                tcw.set(qn('w:w'), str(widths[col])); tcw.set(qn('w:type'), 'dxa'); tcpr.append(tcw); tc.append(tcpr)
                tc.append(OxmlElement('w:p'))
                tr.append(tc)
                col += 1
            if is_hdr:
                trpr = tr.find(qn('w:trPr'))
                if trpr is None:
                    trpr = OxmlElement('w:trPr'); tr.insert(0, trpr)
                if trpr.find(qn('w:tblHeader')) is None:
                    trpr.append(OxmlElement('w:tblHeader'))
            tbl.append(tr)
        self._append_block(None, tbl)
        # Word requires a paragraph between consecutive tables
        self._new_p(None, self._style('Normal'))


def _wrap(tag, child):
    n = _Node(tag)
    n.children = [child]
    child.parent = n
    return n


def _find_all(node, tag):
    out = []
    for c in node.children:
        if isinstance(c, str):
            continue
        if c.tag == tag:
            out.append(c)
        elif c.tag != 'table':
            out.extend(_find_all(c, tag))
    return out


def _clean_ai_output(content):
    text = (content or '').strip()
    m = re.match(r'^```[\w-]*\n([\s\S]*?)\n?```\s*$', text)
    if m:
        text = m.group(1).strip()
    return text


def build_docx_from_template(content, template_path=None, title='', author=''):
    """Render AI output (HTML or Markdown) into the template .docx and return the bytes."""
    text = _clean_ai_output(content)
    html = normalize_ai_html(text) if _looks_like_html(text) else markdown_to_html(text)

    if template_path:
        doc = docx.Document(template_path)
        # Learn heading numbering / table formats from the template's sample content first,
        # then remove that sample content (cover page + TOC are kept).
        renderer = _TemplateRenderer(doc)
        _strip_template_body(doc)
    else:
        doc = docx.Document()
        renderer = _TemplateRenderer(doc)

    builder = _TreeBuilder()
    builder.feed(html)
    builder.close()
    renderer.render(builder.root)

    _set_update_fields(doc)
    cp = doc.core_properties
    if title:
        cp.title = title
    if author:
        cp.author = author
        cp.last_modified_by = author
    now = datetime.now()
    cp.created = now
    cp.modified = now
    cp.revision = 1

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()
