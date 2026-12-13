"""UTF-8 legacy XML EMMX <-> Markdown outlines; standard library, Python 3.10+."""
from __future__ import annotations

import argparse
import html
from html.entities import html5 as HTML5_ENTITIES
import json
import os
from pathlib import Path, PurePosixPath
import re
import string
import sys
import tempfile
import uuid
import xml.etree.ElementTree as ET
import zipfile

TOPICS = {'MainIdea', 'MainTopic', 'SubTopic', 'Floating'}
MAX_INPUT = 8 * 1024 * 1024
MAX_ARCHIVE = 64 * 1024 * 1024
MAX_XML = 32 * 1024 * 1024
MAX_MEMBERS = 1000
MAX_PAGES = 64
MAX_NODES = 5000
MAX_PAGE_NODES = 1000
MAX_DEPTH = 100
MAX_LABEL = 8192
MAX_TEXT = 1024 * 1024
OUTLINE_WARNING = (
    '仅保留主题文字、父子层级、兄弟顺序和页名；布局、样式、图片、附件、备注、'
    '超链接目标、任务属性和关系线不保留。请保留原文件。'
)


def valid_string(text):
    if not isinstance(text, str) or any(
        not (c in '\t\n\r' or '\x20' <= c <= '\ud7ff'
             or '\ue000' <= c <= '\ufffd' or '\U00010000' <= c <= '\U0010ffff')
        for c in text
    ):
        raise ValueError('Invalid XML 1.0 text')
    if len(text.encode('utf-8')) > MAX_LABEL:
        raise ValueError('Text label exceeds the 8192-byte limit')
    return text


def validate_pages(pages):
    if not isinstance(pages, list) or not 1 <= len(pages) <= MAX_PAGES:
        raise ValueError('Expected 1..64 pages')
    seen, total, text_size = set(), 0, 0
    for page in pages:
        if not isinstance(page, dict) or set(page) != {'name', 'roots'}:
            raise ValueError('Invalid page structure')
        text_size += len(valid_string(page['name']).encode('utf-8'))
        if not isinstance(page['roots'], list) or not page['roots']:
            raise ValueError('Every page must contain at least one topic')
        stack = [(node, 1) for node in reversed(page['roots'])]
        page_count = 0
        while stack:
            node, depth = stack.pop()
            if not isinstance(node, dict) or set(node) != {'text', 'children'}:
                raise ValueError('Invalid topic structure')
            if id(node) in seen or depth > MAX_DEPTH:
                raise ValueError('Shared topic, cycle or excessive depth')
            seen.add(id(node))
            if not isinstance(node['children'], list):
                raise ValueError('Topic children must be a list')
            text_size += len(valid_string(node['text']).encode('utf-8'))
            total += 1
            page_count += 1
            if total > MAX_NODES or page_count > MAX_PAGE_NODES or text_size > MAX_TEXT:
                raise ValueError('Outline exceeds node or text limits')
            stack.extend((c, depth + 1) for c in reversed(node['children']))


def xml_read(data):
    if len(data) > MAX_XML:
        raise ValueError('XML exceeds size limit')
    text = data.decode('utf-8-sig', errors='strict')
    if '\x00' in text or re.search(r'<!\s*(?:DOCTYPE|ENTITY)\b', text, re.I):
        raise ValueError('Only UTF-8 XML without DTD/entities is supported')
    declaration = re.match(r'<\?xml\b[^?]*\?>', text, re.I)
    if declaration:
        encoding = re.search(r'encoding\s*=\s*["\']([^"\']+)', declaration[0], re.I)
        if encoding and encoding[1].lower() not in {'utf-8', 'utf8'}:
            raise ValueError('Only UTF-8 XML is supported')
    root = ET.fromstring(text)
    stack, count = [(root, 1)], 0
    while stack:
        item, depth = stack.pop()
        count += 1
        if depth > 128 or count > 250000:
            raise ValueError('XML structure exceeds limits')
        stack.extend((child, depth + 1) for child in item)
    return root


def one(element, path):
    current = element
    for part in path.split('/'):
        children = current.findall(part)
        if len(children) > 1:
            raise ValueError(f'Duplicate XML field: {path}')
        if not children:
            return None
        current = children[0]
    return current


def val(element, path, default=''):
    child = one(element, path)
    if child is None:
        return default
    if len(child) or (child.text and child.text.strip()) or 'V' not in child.attrib:
        raise ValueError(f'Invalid XML value field: {path}')
    return child.get('V')


def label(shape):
    container = one(shape, 'Text')
    if container is not None:
        if (container.text and container.text.strip()) or any(
                child.tail and child.tail.strip() for child in container):
            raise ValueError('Mixed text container content is not supported')
        if any(child.tag not in {'Transform', 'TextBlock'} for child in container):
            raise ValueError('Unsupported text container structure')
        block = one(container, 'TextBlock')
        if block is None:
            raise ValueError('Missing TextBlock')
        if (block.text and block.text.strip()) or any(
                child.tail and child.tail.strip() for child in block):
            raise ValueError('Mixed text block content is not supported')
        if any(child.tag not in {'Text', 'Color', 'Character', 'Paragraph'} for child in block):
            raise ValueError('Unsupported text block structure')
    text = one(shape, 'Text/TextBlock/Text')
    if text is None:
        if container is not None:
            raise ValueError('Missing text content field')
        return ''
    if not len(text):
        return text.text or ''
    if text.text and text.text.strip():
        raise ValueError('Mixed text outside paragraphs is not supported')
    lines = []
    for paragraph in text:
        if paragraph.tag != 'pp' or (paragraph.tail and paragraph.tail.strip()):
            raise ValueError('Unsupported paragraph structure')
        if not len(paragraph):
            lines.append(paragraph.text or '')
            continue
        if paragraph.text and paragraph.text.strip():
            raise ValueError('Mixed paragraph text is not supported')
        chunks = []
        for span in paragraph:
            if span.tag != 'tp' or len(span) or (span.tail and span.tail.strip()):
                raise ValueError('Unsupported text span structure')
            chunks.append(span.text or '')
        lines.append(''.join(chunks))
    return '\n'.join(lines)


def read_emmx(path):
    path = Path(path)
    if path.stat().st_size > MAX_INPUT:
        raise ValueError('Input exceeds 8 MiB')
    pages, warnings = [], [OUTLINE_WARNING]
    with zipfile.ZipFile(path) as archive:
        infos = archive.infolist()
        names = [i.filename for i in infos]
        if (len(infos) > MAX_MEMBERS or sum(i.file_size for i in infos) > MAX_ARCHIVE
                or len(set(names)) != len(names)):
            raise ValueError('Archive has excessive size/members or duplicate names')
        if any(i.flag_bits & 1 for i in infos):
            raise ValueError('Encrypted EMMX is not supported')
        for name in names:
            parts = PurePosixPath(name).parts
            if ('\\' in name or name.startswith('/') or '..' in parts or ':' in name
                    or str(PurePosixPath(name)) != name.rstrip('/')):
                raise ValueError('Unsafe archive member name')
            lowered = name.lower()
            if PurePosixPath(lowered).name == 'mm.bkiwi' or (lowered.startswith('mmpage/') and lowered.endswith('.bin')):
                raise ValueError('Native binary EMMX is not supported; legacy XML only')
        if 'document.xml' not in names:
            raise ValueError('Missing document.xml')
        def member_xml(name):
            with archive.open(name) as stream:
                return xml_read(stream.read(MAX_XML + 1))
        doc = member_xml('document.xml')
        if doc.tag != 'Document':
            raise ValueError('Expected Document XML root')
        available = [n for n in names if re.fullmatch(r'page/[^/]+\.xml', n)]
        page_names = [n for n in val(doc, 'Properties/Pages').split(';') if n]
        if not page_names:
            page_names = [PurePosixPath(n).stem for n in available]
        if not page_names or len(page_names) > MAX_PAGES or len(set(page_names)) != len(page_names):
            raise ValueError('Missing, duplicate or excessive pages')
        if any('/' in n or '\\' in n or n in {'.', '..'} for n in page_names):
            raise ValueError('Invalid page name')
        members = [f'page/{name}.xml' for name in page_names]
        if set(members) != set(available):
            raise ValueError('Declared pages and XML page members differ')
        for member in members:
            page = member_xml(member)
            if page.tag != 'Page':
                raise ValueError('Expected Page XML root')
            shapes = page.findall('Shape')
            if len(page.findall('.//Shape')) != len(shapes):
                raise ValueError('Nested shapes are not supported')
            nodes, source, parents = {}, {}, {}
            for shape in shapes:
                kind, sid = shape.get('Type', ''), shape.get('ID')
                if kind == 'MMConnector':
                    if label(shape):
                        raise ValueError('Text-bearing connectors are not supported')
                    continue
                if kind not in TOPICS:
                    raise ValueError(f'Unsupported shape type: {kind}')
                if not sid or sid in nodes or ';' in sid:
                    raise ValueError('Missing or duplicate topic ID')
                if len(nodes) >= MAX_PAGE_NODES:
                    raise ValueError('Too many topics on one page')
                nodes[sid] = {'text': label(shape), 'children': []}
                source[sid] = shape
            for sid, shape in source.items():
                for child in filter(None, val(shape, 'LevelData/SubLevel').split(';')):
                    if child not in nodes or child in parents:
                        raise ValueError('Missing child, duplicate reference or multiple parents')
                    parents[child] = sid
                    nodes[sid]['children'].append(nodes[child])
            for sid, shape in source.items():
                parent = val(shape, 'LevelData/Super')
                if parent and parent != parents.get(sid):
                    raise ValueError('Parent-child declarations disagree')
            roots = [n for sid, n in nodes.items() if sid not in parents]
            current = {'name': page.get('Name', PurePosixPath(member).stem), 'roots': roots}
            validate_pages([current])
            visited = set()
            stack = list(roots)
            while stack:
                item = stack.pop()
                visited.add(id(item))
                stack.extend(item['children'])
            if len(visited) != len(nodes):
                raise ValueError('Unreachable or cyclic topic structure')
            pages.append(current)
    validate_pages(pages)
    return pages, warnings


def encode_label(text):
    if not text:
        return '<!-- mm-empty -->'
    text = html.escape(text, quote=False)
    escaped = set(string.punctuation) - set('&;<>')
    text = ''.join('\\' + char if char in escaped else char for char in text)
    text = re.sub(r'^[^\S\n]+|[^\S\n]+$', lambda m: ''.join(f'&#{ord(c)};' for c in m[0]),
                  text, flags=re.M)
    text = re.sub(r'[\r\v\f\x85\u2028\u2029]', lambda m: f'&#{ord(m[0])};', text)
    return text.replace('\n', '<br>')


def decode_label(text):
    if text.strip() == '<!-- mm-empty -->':
        return ''
    text = re.sub(r'<br\s*/?>', '\n', text, flags=re.I)
    text = re.sub(r'\\([!"#$%&\'()*+,\-./:;<=>?@\[\]\\^_' + chr(96) + r'{|}~])', r'\1', text)
    # Decode each entity exactly once. Unlike HTML5, numeric C1 references
    # represent the actual Unicode code point (e.g. 133 stays U+0085).
    def entity(match):
        if not match[0].startswith('&#'):
            # Keep the semicolon in the lookup key. HTML's legacy prefix
            # matching would otherwise change literal text such as &copywriter;.
            return HTML5_ENTITIES.get(match[0][1:], match[0])
        value = match[0][2:-1]
        number = int(value[1:], 16) if value.lower().startswith('x') else int(value)
        if not 0 <= number <= 0x10ffff:
            raise ValueError('Invalid Unicode numeric reference')
        return chr(number)
    return re.sub(r'&(?:#[xX][0-9a-fA-F]+|#[0-9]+|[a-zA-Z][a-zA-Z0-9]+);', entity, text)


def write_markdown(pages):
    validate_pages(pages)
    lines = []
    def emit(node, depth):
        prefix = '#' * depth + ' ' if depth <= 6 else '  ' * (depth - 7) + '- '
        lines.append(prefix + encode_label(node['text']))
        if depth <= 6:
            lines.append('')
        for child in node['children']:
            emit(child, depth + 1)
    for page in pages:
        meta = json.dumps({'name': page['name']}, ensure_ascii=True).replace('--', '\\u002d\\u002d')
        lines.extend(['<!-- mindmaster-page: ' + meta + ' -->', ''])
        for root in page['roots']:
            emit(root, 1)
    return '\n'.join(lines).rstrip() + '\n'


def read_markdown(text, name='Markdown'):
    if len(text.encode('utf-8')) > MAX_INPUT:
        raise ValueError('Input exceeds 8 MiB')
    pages, headings, lists, page = [], [], [], None
    nodes, text_size = 0, 0
    for lineno, line in enumerate(text.lstrip('\ufeff').splitlines(), 1):
        if not line.strip():
            continue
        marker = re.fullmatch(r'<!-- mindmaster-page: (.+) -->', line)
        if marker:
            meta = json.loads(marker[1])
            if not isinstance(meta, dict) or set(meta) != {'name'} or not isinstance(meta['name'], str):
                raise ValueError('Page marker must contain only a string name')
            valid_string(meta['name'])
            page = {'name': meta['name'], 'roots': []}
            pages.append(page)
            if len(pages) > MAX_PAGES:
                raise ValueError('Too many pages')
            headings, lists = [], []
            continue
        heading = re.fullmatch(r'(#{1,6})[ \t]+(.*)', line)
        bullet = re.fullmatch(r'( *)(?:[-+*]|\d+[.)])[ \t]+(.*)', line)
        if not heading and not bullet:
            raise ValueError(f'Line {lineno}: only headings and nested lists are supported')
        if page is None:
            page = {'name': name, 'roots': []}
            pages.append(page)
        label_text = decode_label(heading[2] if heading else bullet[2])
        valid_string(label_text)
        text_size += len(label_text.encode('utf-8'))
        nodes += 1
        if nodes > MAX_NODES or text_size > MAX_TEXT:
            raise ValueError('Outline exceeds node or text limits')
        node = {'text': label_text, 'children': []}
        if heading:
            level = len(heading[1])
            while headings and headings[-1][0] >= level:
                headings.pop()
            (headings[-1][1]['children'] if headings else page['roots']).append(node)
            headings.append((level, node))
            lists = []
        else:
            indent = len(bullet[1])
            while lists and lists[-1][0] >= indent:
                lists.pop()
            if not lists and indent:
                raise ValueError(f'Line {lineno}: first list item must not be indented')
            parent = lists[-1][1] if lists else (headings[-1][1] if headings else None)
            (parent['children'] if parent else page['roots']).append(node)
            lists.append((indent, node))
            if len(headings) + len(lists) > MAX_DEPTH:
                raise ValueError('Outline exceeds depth limit')
    validate_pages(pages)
    return pages


def e(parent, tag, **attrs):
    return ET.SubElement(parent, tag, {k: str(v) for k,v in attrs.items()})

def v(parent, tag, value):
    return e(parent, tag, V=value)

def transform(parent, width, height, x, y):
    t=e(parent,'Transform')
    v(t,'Width',width); v(t,'Height',height)
    e(t,'CX',V=x,B=1,P=0); e(t,'CY',V=y,B=2,P=0)

def xml_bytes(root):
    return ET.tostring(root, encoding='utf-8', xml_declaration=True).replace(b'\r', b'&#13;')

def write_emmx(path, pages):
    validate_pages(pages)
    doc=ET.Element('Document',Version='8.5.0',DocGuid='{'+str(uuid.uuid4())+'}')
    props=e(doc,'Properties')
    for key, value in {'AutoLayout':1,'ActiveIndex':0,'Dpi':1,'Platform':'win','ModifyPlatform':'win','Pages':';'.join('page' if i==0 else f'page{i+1}' for i in range(len(pages)))}.items():
        v(props,key,value)
    with zipfile.ZipFile(path,'w',zipfile.ZIP_DEFLATED) as z:
        z.writestr('document.xml',xml_bytes(doc))
        for pi, data in enumerate(pages):
            flat=[]
            counter=101
            cursor=150
            def place(node, parent=None, depth=0):
                nonlocal counter,cursor
                if depth>100 or len(flat)>=10000:
                    raise ValueError('Maximum 100 levels / 10000 nodes per page')
                rec={'id':counter,'node':node,'parent':parent,'depth':depth,'children':[],'x':200+depth*300}
                counter+=1
                flat.append(rec)
                for child in node['children']:
                    rec['children'].append(place(child,rec,depth+1))
                if rec['children']:
                    rec['y']=(rec['children'][0]['y']+rec['children'][-1]['y'])/2
                else:
                    rec['y']=cursor
                    cursor+=max(75, len(node['text'].splitlines())*24+35)
                return rec
            for root in data['roots']:
                place(root)
                cursor+=70
            page=ET.Element('Page',ID='100',Type='Page',Name=data['name'],Zoom='1',QuickMask='0')
            pp=e(page,'PageProps'); width=max(1600,max((n['x'] for n in flat),default=0)+500); height=max(1200,cursor+100)
            for key,value in {'Width':width,'Height':height,'CX':width/2,'CY':height/2,'ScrollX':0,'ScrollY':0}.items(): v(pp,key,value)
            lay=e(page,'Layout');v(lay,'HSpacing',80);v(lay,'VSpacing',30);v(lay,'Layout',6)
            e(page,'FillFormat')
            for rec in flat:
                if rec['parent']:
                    rec['connector']=counter; counter+=1
                    parent=rec['parent']; ax=parent['x']+220; ay=parent['y']; bx=rec['x']; by=rec['y']
                    connector=e(page,'Shape',ID=rec['connector'],Type='MMConnector')
                    transform(connector,0,0,(ax+bx)/2,(ay+by)/2)
                    sf=e(connector,'ShapeFormat',QuickMask=0);e(sf,'FillFormat');lf=e(sf,'LineFormat');v(lf,'LineWeight',2);fill=e(lf,'LineFill',Type='Solid');e(fill,'Color',V='#ff708090')
                    ld=e(connector,'LevelData');v(ld,'Super',parent['id'])
                    geo=e(e(connector,'Geometries'),'Geometry',Closed=0)
                    for tag,x,y in [('MoveTo',(ax-bx)/2,(ay-by)/2),('LineTo',(bx-ax)/2,(by-ay)/2)]:
                        point=e(geo,tag);e(point,'X',V=x,B=1,P=0);e(point,'Y',V=y,B=2,P=0)
                    v(connector,'ShapeStyle',1); e(connector,'BeginPt',X=ax,Y=ay);e(connector,'EndPt',X=bx,Y=by);e(connector,'MMConnector',FlexoStyle=4,Thickness=0)
            for rec in flat:
                node=rec['node']; depth=rec['depth']; w=220; h=max(44,len(node['text'].splitlines())*24+20)
                kind='MainIdea' if rec['parent'] is None and rec is flat[0] else ('Floating' if rec['parent'] is None else ('MainTopic' if depth==1 else 'SubTopic'))
                s=e(page,'Shape',ID=rec['id'],Type=kind)
                transform(s,w,h,rec['x']+w/2,rec['y'])
                sf=e(s,'ShapeFormat',QuickMask=17);fill=e(sf,'FillFormat',Type='Solid');e(fill,'Color',V='#ff235789' if depth==0 else '#ffe9f2fa');e(sf,'LineFormat')
                text=e(s,'Text');transform(text,w-20,h-10,w/2,h/2)
                tb=e(text,'TextBlock',TextFormatMask=1136);e(tb,'Color',V='#ffffffff' if depth==0 else '#ff17324d')
                e(tb,'Character',IX=0,Family='Microsoft YaHei',Size=14 if depth==0 else 11,Color='#ffffff' if depth==0 else '#17324d')
                e(tb,'Paragraph',IX=0,Align=1,SpLine=100)
                tt=e(tb,'Text')
                for line in node['text'].split('\n'):
                    e(e(tt,'pp',PX=0,CX=0),'tp',CX=0).text=line
                ld=e(s,'LevelData')
                if rec['parent']:
                    v(ld,'Super',rec['parent']['id']);v(ld,'ToSuper',rec['connector'])
                if rec['children']:
                    v(ld,'SubLevel',';'.join(str(c['id']) for c in rec['children']))
                geo=e(e(s,'Geometries'),'Geometry',Closed=1)
                for j,(x,y) in enumerate([(0,0),(w,0),(w,h),(0,h),(0,0)]):
                    point=e(geo,'MoveTo' if j==0 else 'LineTo');e(point,'X',V=x,B=1,P=int(bool(x)));e(point,'Y',V=y,B=2,P=int(bool(y)))
                v(s,'ShapeStyle',1);lay=e(s,'Layout');v(lay,'Layout',6);v(lay,'FlexoStyle',4);v(lay,'ImagePos',1);e(lay,'Margins',LeftMargin=10,TopMargin=5,RightMargin=10,BottomMargin=5)
            name='page' if pi==0 else f'page{pi+1}'
            z.writestr(f'page/{name}.xml',xml_bytes(page))
            z.writestr(f'rels/{name}_rels.xml',b'<?xml version="1.0" encoding="utf-8"?><Relationships/>')


def count(pages):
    validate_pages(pages)
    stack = [node for page in pages for node in page['roots']]
    result = 0
    while stack:
        node = stack.pop()
        result += 1
        stack.extend(node['children'])
    return result


def convert(source, destination):
    source, destination = Path(source), Path(destination)
    if source.resolve() == destination.resolve():
        raise ValueError('Input and output must differ')
    if destination.exists() or destination.is_symlink():
        raise FileExistsError('Output already exists; choose a new filename')
    if source.stat().st_size > MAX_INPUT:
        raise ValueError('Input exceeds 8 MiB')
    pair = source.suffix.lower(), destination.suffix.lower()
    warnings = [OUTLINE_WARNING]
    if pair == ('.emmx', '.md'):
        pages, warnings = read_emmx(source)
    elif pair == ('.md', '.emmx'):
        with source.open('rb') as stream:
            data = stream.read(MAX_INPUT + 1)
        if len(data) > MAX_INPUT:
            raise ValueError('Input exceeds 8 MiB')
        pages = read_markdown(data.decode('utf-8-sig'), source.stem)
    else:
        raise ValueError('Use input.emmx output.md or input.md output.emmx')
    handle, temp = tempfile.mkstemp(prefix='.mindmaster-', dir=destination.parent)
    os.close(handle)
    try:
        if pair[1] == '.md':
            Path(temp).write_text(write_markdown(pages), encoding='utf-8')
        else:
            write_emmx(temp, pages)
        # Same-directory hard link publishes atomically and cannot replace an
        # existing destination, even if it appeared after the earlier check.
        # Filesystems without hard-link support fail closed; no unsafe fallback.
        os.link(temp, destination)
    finally:
        Path(temp).unlink(missing_ok=True)
    return {'output': str(destination), 'pages': len(pages), 'topics': count(pages),
            'warnings': warnings}


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    try:
        result = convert(args.input, args.output)
    except (ValueError, KeyError, ET.ParseError, zipfile.BadZipFile, OSError,
            UnicodeError, RuntimeError, NotImplementedError) as error:
        print(f'Conversion failed: {error}', file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    sys.exit(main())
