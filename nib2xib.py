#!/usr/bin/env python3
"""nib2xib - convert compiled .nib files back into editable .xib documents.

Supported inputs
  * iOS nibs in NIBArchive format (a flat file or a bundle holding
    runtime.nib / objects-*.nib). These are decompiled directly into UIKit XIBs.
  * Legacy macOS (Cocoa) nibs stored as NSKeyedArchiver plists (a flat file, or
    a bundle holding keyedobjects.nib). These are wrapped as an Interface
    Builder 3 document and upgraded to .xib with ibtool.

Run `nib2xib.py --help` for usage.
"""
import argparse, hashlib, os, plistlib, re, shutil, struct, subprocess, sys, tempfile
from xml.sax.saxutils import quoteattr

TOOLS_VERSION = '25408'


# ===========================================================================
# NIBArchive reader
# ===========================================================================

def _varint(b, p):
    r = s = 0
    while True:
        c = b[p]; p += 1
        r |= (c & 0x7f) << s; s += 7
        if c & 0x80: return r, p


def parse_nibarchive(data):
    """Return a list of (class_name, [(key, (type, value)), ...]) objects."""
    if data[:10] != b'NIBArchive': raise ValueError('not a NIBArchive')
    _, _, nobj, oobj, nkey, okey, nval, oval, ncls, ocls = struct.unpack('<10I', data[10:50])
    p = ocls; classes = []
    for _ in range(ncls):
        l, p = _varint(data, p); ex, p = _varint(data, p)
        p += 4 * ex
        classes.append(data[p:p + l].rstrip(b'\0').decode()); p += l
    p = okey; keys = []
    for _ in range(nkey):
        l, p = _varint(data, p); keys.append(data[p:p + l].decode()); p += l
    p = oval; values = []
    for _ in range(nval):
        k, p = _varint(data, p); t = data[p]; p += 1
        if t == 0: v = ('int', struct.unpack('<b', data[p:p + 1])[0]); p += 1
        elif t == 1: v = ('int', struct.unpack('<h', data[p:p + 2])[0]); p += 2
        elif t == 2: v = ('int', struct.unpack('<i', data[p:p + 4])[0]); p += 4
        elif t == 3: v = ('int', struct.unpack('<q', data[p:p + 8])[0]); p += 8
        elif t == 4: v = ('bool', False)
        elif t == 5: v = ('bool', True)
        elif t == 6: v = ('float', struct.unpack('<f', data[p:p + 4])[0]); p += 4
        elif t == 7: v = ('double', struct.unpack('<d', data[p:p + 8])[0]); p += 8
        elif t == 8:
            l, p = _varint(data, p); v = ('data', data[p:p + l]); p += l
        elif t == 9: v = ('nil', None)
        elif t == 10: v = ('obj', struct.unpack('<I', data[p:p + 4])[0]); p += 4
        else: raise ValueError('unknown NIBArchive value type %d' % t)
        values.append((keys[k], v))
    p = oobj; objs = []
    for _ in range(nobj):
        c, p = _varint(data, p); vi, p = _varint(data, p); vc, p = _varint(data, p)
        objs.append((classes[c], values[vi:vi + vc]))
    return objs


# ===========================================================================
# Objective-C class metadata (used to guess each nib's File's Owner class)
# ===========================================================================

UIKIT_MEMBERS = {'UIViewController': {'view', 'nibName', 'title', 'navigationItem', 'tabBarItem'},
                 'UIView': {'tag', 'backgroundColor'}, 'UIControl': {'tag', 'backgroundColor'},
                 'UIApplication': {'delegate'}}


def load_objc_classes(binary):
    """Parse `otool -ov` output into {class: {super, members, methods}}."""
    try:
        out = subprocess.run(['otool', '-ov', binary], capture_output=True, text=True, errors='replace').stdout
    except FileNotFoundError:
        return {}
    classes = {}; addr2name = {}; cur = None; section = None; meta = False; hdr_addr = None; incl = False
    for line in out.splitlines():
        if line.startswith('Contents of'):
            incl = '__objc_classlist' in line; cur = None; continue
        if not incl: continue
        m = re.match(r'^[0-9a-f]{16} (0x[0-9a-f]+)', line)
        if m:
            hdr_addr = int(m.group(1), 16)
            cur = {'super': None, 'members': set(), 'methods': set()}; meta = False; section = None
            continue
        if line.startswith('Meta Class'): meta = True; continue
        if cur is None or meta: continue
        s = line.strip()
        m = re.match(r'^superclass (0x[0-9a-f]+)(?: (\S+))?', s)
        if m and section is None:
            cur['super'] = m.group(2).replace('_OBJC_CLASS_$_', '') if m.group(2) else int(m.group(1), 16)
            continue
        if s.startswith('baseMethods'): section = 'm'; continue
        if s.startswith('ivars'): section = 'i'; continue
        if s.startswith('baseProperties'): section = 'p'; continue
        if s.startswith('baseProtocols') or s.startswith('weakIvarLayout'): section = 'x'; continue
        m = re.match(r'^name\s+0x[0-9a-f]+ (\S+)$', s)
        if m:
            n = m.group(1)
            if section is None:
                classes[n] = cur; addr2name[hdr_addr] = n
            elif section == 'm': cur['methods'].add(n)
            elif section == 'i': cur['members'].add(n.lstrip('_'))
            elif section == 'p': cur['members'].add(n)
    for c in classes.values():
        if isinstance(c['super'], int): c['super'] = addr2name.get(c['super'])
        for meth in c['methods']:
            if meth.startswith('set') and meth.endswith(':') and meth.count(':') == 1:
                c['members'].add(meth[3].lower() + meth[4:-1])
    return classes


def _all_of(classes, n, key):
    out = set()
    while n in classes:
        out |= classes[n][key]; n = classes[n]['super']
    if key == 'members': out |= UIKIT_MEMBERS.get(n, set())
    return out


def find_app_binary(path):
    """If `path` lives inside an .app bundle, return the bundle's executable."""
    d = os.path.dirname(os.path.abspath(path))
    while d and d != os.path.dirname(d):
        for info in (os.path.join(d, 'Info.plist'), os.path.join(d, 'Contents', 'Info.plist')):
            if os.path.isfile(info):
                try:
                    exe = plistlib.load(open(info, 'rb')).get('CFBundleExecutable')
                except Exception:
                    exe = None
                if exe:
                    for cand in (os.path.join(d, exe), os.path.join(d, 'Contents', 'MacOS', exe)):
                        if os.path.isfile(cand): return cand
        d = os.path.dirname(d)
    return None


# ===========================================================================
# Font family names (read from .ttf/.otf name tables)
# ===========================================================================

def font_families(dirs):
    """Map PostScript name -> family name for every .ttf/.otf in `dirs`."""
    out = {}
    for d in dirs:
        if not os.path.isdir(d): continue
        for f in os.listdir(d):
            if not f.lower().endswith(('.ttf', '.otf')): continue
            try:
                b = open(os.path.join(d, f), 'rb').read()
                n = struct.unpack('>H', b[4:6])[0]
                for i in range(n):
                    tag, _, off, _ = struct.unpack('>4sIII', b[12 + 16 * i:28 + 16 * i])
                    if tag != b'name': continue
                    _, cnt, so = struct.unpack('>HHH', b[off:off + 6])
                    names = {}
                    for j in range(cnt):
                        pid, _, _, nid, l, o = struct.unpack('>6H', b[off + 6 + 12 * j:off + 18 + 12 * j])
                        s = b[off + so + o:off + so + o + l]
                        names.setdefault(nid, s.decode('utf-16-be', 'replace') if pid in (0, 3) else s.decode('latin1'))
                    if names.get(6) and names.get(1): out[names[6]] = names.get(16) or names[1]
            except Exception:
                pass
    return out


# ===========================================================================
# iOS NIBArchive -> XIB decompiler
# ===========================================================================

CONTENT_MODES = ['scaleToFill', 'scaleAspectFit', 'scaleAspectFill', 'redraw', 'center', 'top', 'bottom',
                 'left', 'right', 'topLeft', 'topRight', 'bottomLeft', 'bottomRight']
TEXT_ALIGN = ['left', 'center', 'right', 'justified', 'natural']
H_ALIGN = ['center', 'left', 'right', 'fill', 'leading', 'trailing']
V_ALIGN = ['center', 'top', 'bottom', 'fill']
LINE_BREAK = ['wordWrap', 'characterWrap', 'clip', 'headTruncation', 'tailTruncation', 'middleTruncation']
BUTTON_STATES = {0: 'normal', 1: 'highlighted', 2: 'disabled', 4: 'selected'}
EVENTS = [(1, 'touchDown'), (2, 'touchDownRepeat'), (4, 'touchDragInside'), (8, 'touchDragOutside'),
          (16, 'touchDragEnter'), (32, 'touchDragExit'), (64, 'touchUpInside'), (128, 'touchUpOutside'),
          (256, 'touchCancel'), (4096, 'valueChanged'), (8192, 'primaryActionTriggered'),
          (65536, 'editingDidBegin'), (131072, 'editingChanged'), (262144, 'editingDidEnd'),
          (524288, 'editingDidEndOnExit')]
LAYOUT_ATTRS = {1: 'left', 2: 'right', 3: 'top', 4: 'bottom', 5: 'leading', 6: 'trailing', 7: 'width',
                8: 'height', 9: 'centerX', 10: 'centerY', 11: 'lastBaseline', 12: 'firstBaseline',
                13: 'leftMargin', 14: 'rightMargin', 15: 'topMargin', 16: 'bottomMargin',
                17: 'leadingMargin', 18: 'trailingMargin', 19: 'centerXWithinMargins', 20: 'centerYWithinMargins'}
TRAITS = [(1, 'button'), (2, 'link'), (4, 'image'), (8, 'selected'), (16, 'playsSound'), (32, 'keyboardKey'),
          (64, 'staticText'), (128, 'summaryElement'), (256, 'notEnabled'), (512, 'updatesFrequently'),
          (1024, 'searchField'), (2048, 'startsMediaSession'), (4096, 'adjustable'),
          (8192, 'allowsDirectInteraction'), (16384, 'causesPageTurn'), (32768, 'tabBar'), (65536, 'header')]
ELEMENTS = {'UIView': 'view', 'UIButton': 'button', 'UILabel': 'label', 'UIImageView': 'imageView',
            'UITextField': 'textField', 'UIScrollView': 'scrollView', 'UITableView': 'tableView',
            'UIWindow': 'window', 'UIViewController': 'viewController', 'UICustomObject': 'customObject'}


def fmt(n):
    if isinstance(n, bool): return 'YES' if n else 'NO'
    if isinstance(n, float):
        if n == int(n): return '%d' % n
        return repr(round(n, 10)).rstrip('0').rstrip('.')
    return str(n)


class Nib:
    def __init__(self, data, name):
        self.objs = parse_nibarchive(data)
        self.name = name
        self.props = [dict() for _ in self.objs]
        self.lists = [[] for _ in self.objs]
        for i, (c, vals) in enumerate(self.objs):
            for k, v in vals:
                if k == 'UINibEncoderEmptyKey': self.lists[i].append(v[1])
                else: self.props[i][k] = v
        self.ids = {}
        self.used_ids = set()
        self.images = {}
        self.system_colors = {}
        self.unhandled = set()
        self.fonts = {}

    # --- value helpers ---------------------------------------------------
    def cls(self, i): return self.objs[i][0]

    def get(self, i, k, default=None):
        v = self.props[i].get(k)
        if v is None or v[0] == 'nil': return default
        return v[1]

    def ref(self, i, k):
        v = self.props[i].get(k)
        return v[1] if v and v[0] == 'obj' else None

    def string(self, i):
        if i is None: return None
        assert self.cls(i) in ('NSString', 'NSMutableString'), self.cls(i)
        return self.get(i, 'NS.bytes').decode('utf-8')

    def sref(self, i, k): return self.string(self.ref(i, k))

    def number(self, i):
        for k in ('NS.intval', 'NS.dblval'):
            if k in self.props[i]: return self.props[i][k][1]

    def array(self, i): return [] if i is None else list(self.lists[i])

    def dict(self, i):
        l = self.lists[i]
        return list(zip(l[0::2], l[1::2]))

    def doubles(self, i, k):
        d = self.get(i, k)
        if d is None: return None
        assert d[0] == 7, d
        return struct.unpack('<%dd' % ((len(d) - 1) // 8), d[1:])

    # --- ids -------------------------------------------------------------
    def new_id(self, seed):
        alphabet = '0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ'
        n = 0
        while True:
            h = int(hashlib.sha1(('%s:%s:%d' % (self.name, seed, n)).encode()).hexdigest(), 16)
            s = ''
            for _ in range(8):
                s += alphabet[h % 62]; h //= 62
            s = s[:3] + '-' + s[3:5] + '-' + s[5:8]
            if s not in self.used_ids:
                self.used_ids.add(s); return s
            n += 1

    def oid(self, i):
        if i not in self.ids: self.ids[i] = self.new_id('obj%d' % i)
        return self.ids[i]

    # --- conversion ------------------------------------------------------
    def convert(self, owner_class=None, ipad=False):
        root = 0
        assert self.cls(root) == 'NSObject'
        top = self.array(self.ref(root, 'UINibTopLevelObjectsKey'))
        visible = set(self.array(self.ref(root, 'UINibVisibleWindowsKey')))
        self.visible = visible
        for k in ('UINibKeyValuePairsKey', 'UINibTraitStorageListsKey'):
            if self.array(self.ref(root, k)): self.unhandled.add('root:' + k)

        # connections
        self.conns = {}
        for c in self.array(self.ref(root, 'UINibConnectionsKey')):
            cc = self.cls(c)
            src = self.ref(c, 'UISource'); dst = self.ref(c, 'UIDestination'); label = self.sref(c, 'UILabel')
            if cc == 'UIRuntimeOutletConnection':
                self.conns.setdefault(src, []).append(('outlet', label, dst, c))
            elif cc == 'UIRuntimeEventConnection':
                mask = self.get(c, 'UIEventMask')
                bits = [name for bit, name in EVENTS if mask & bit]
                if sum(bit for bit, _ in EVENTS if mask & bit) != mask: self.unhandled.add('eventmask %d' % mask)
                for b in bits:
                    self.conns.setdefault(src, []).append(('action', label, dst, c, b))
            else:
                self.unhandled.add('connection ' + cc)
        self.access = {}
        for a in self.array(self.ref(root, 'UINibAccessibilityConfigurationsKey')):
            self.access[self.ref(a, 'UIAccessibileObject')] = a

        # constraint owners
        self.uses_autolayout = any(self.cls(i) == 'NSLayoutConstraint' for i in range(len(self.objs))) or \
            any(self.get(i, 'UIViewDoesNotTranslateAutoresizingMaskIntoConstraints') for i in range(len(self.objs)))

        # assign ids: proxies
        for t in top:
            if self.cls(t) == 'UIProxyObject':
                pid = self.sref(t, 'UIProxiedObjectIdentifier')
                self.ids[t] = {'IBFilesOwner': '-1', 'IBFirstResponder': '-2'}.get(pid) or self.new_id(pid)

        body = []
        for t in top:
            if self.cls(t) == 'UIProxyObject':
                pid = self.sref(t, 'UIProxiedObjectIdentifier')
                attrs = [('placeholderIdentifier', pid), ('id', self.ids[t])]
                if pid == 'IBFilesOwner':
                    attrs.append(('userLabel', "File's Owner"))
                    if owner_class: attrs.append(('customClass', owner_class))
                elif pid == 'IBFirstResponder':
                    attrs.append(('customClass', 'UIResponder'))
                body += self.element('placeholder', attrs, self.connections_xml(t), 2)
        for t in top:
            if self.cls(t) != 'UIProxyObject':
                body += self.object_xml(t, 2, None)

        device = '<device id="ipad9_7" orientation="portrait" layout="fullscreen" appearance="light"/>' if ipad \
            else '<device id="retina4_7" orientation="portrait" appearance="light"/>'
        out = ['<?xml version="1.0" encoding="UTF-8"?>',
               '<document type="com.apple.InterfaceBuilder3.CocoaTouch.XIB" version="3.0" toolsVersion="%s" '
               'targetRuntime="iOS.CocoaTouch%s" propertyAccessControl="none" useAutolayout="%s" colorMatched="YES">'
               % (TOOLS_VERSION, '.iPad' if ipad else '', 'YES' if self.uses_autolayout else 'NO'),
               '    ' + device,
               '    <dependencies>',
               '        <plugIn identifier="com.apple.InterfaceBuilder.IBCocoaTouchPlugin" version="%s"/>' % TOOLS_VERSION,
               '        <capability name="documents saved in the Xcode 8 format" minToolsVersion="8.0"/>',
               '    </dependencies>',
               '    <objects>']
        out += body
        out.append('    </objects>')
        if self.images or self.system_colors:
            out.append('    <resources>')
            for n, (w, h) in sorted(self.images.items()):
                out.append('        <image name=%s width="%s" height="%s"/>' % (quoteattr(n), fmt(w), fmt(h)))
            for n, xml in sorted(self.system_colors.items()):
                out.append('        <systemColor name="%s">' % n)
                out.append('            ' + xml)
                out.append('        </systemColor>')
            out.append('    </resources>')
        out.append('</document>')
        return '\n'.join(out) + '\n'

    def element(self, tag, attrs, children, depth):
        pad = '    ' * depth
        a = ''.join(' %s=%s' % (k, quoteattr(str(v))) for k, v in attrs if v is not None)
        if not children: return ['%s<%s%s/>' % (pad, tag, a)]
        lines = ['%s<%s%s>' % (pad, tag, a)]
        for c in children:
            if isinstance(c, list): lines += c
            else: lines.append(pad + '    ' + c)
        return lines + ['%s</%s>' % (pad, tag)]

    def connections_xml(self, i):
        conns = self.conns.get(i)
        if not conns: return []
        lines = []
        for c in conns:
            if c[0] == 'outlet':
                lines.append('    <outlet property=%s destination="%s" id="%s"/>' % (quoteattr(c[1]), self.oid(c[2]), self.new_id('conn%d' % c[3])))
            else:
                lines.append('    <action selector=%s destination="%s" eventType="%s" id="%s"/>' % (quoteattr(c[1]), self.oid(c[2]), c[4], self.new_id('conn%d%s' % (c[3], c[4]))))
        return ['<connections>'] + lines + ['</connections>']

    # --- colors / fonts / images -----------------------------------------
    def color(self, i, key):
        if i is None: return None
        assert self.cls(i) == 'UIColor', self.cls(i)
        sysname = self.sref(i, 'UISystemColorName')
        if sysname:
            if sysname not in self.system_colors:
                self.system_colors[sysname] = self.raw_color(i, None)
            return '<color key="%s" systemColor="%s"/>' % (key, sysname)
        return self.raw_color(i, key)

    def raw_color(self, i, key):
        k = '' if key is None else 'key="%s" ' % key
        for p in self.props[i]:
            if p not in ('UIColorComponentCount', 'UIRed', 'UIGreen', 'UIBlue', 'UIAlpha', 'UIWhite', 'NSRGB', 'NSWhite',
                         'NSColorSpace', 'UISystemColorName') and not p.endswith('-Double'):
                self.unhandled.add('UIColor.' + p)

        def comp(n):
            return self.get(i, n + '-Double', self.get(i, n))
        alpha = comp('UIAlpha')
        if 'UIRed' in self.props[i]:
            return '<color %sred="%s" green="%s" blue="%s" alpha="%s" colorSpace="custom" customColorSpace="sRGB"/>' % (
                k, fmt(comp('UIRed')), fmt(comp('UIGreen')), fmt(comp('UIBlue')), fmt(alpha))
        if 'UIWhite' in self.props[i]:
            return '<color %swhite="%s" alpha="%s" colorSpace="custom" customColorSpace="genericGamma22GrayColorSpace"/>' % (
                k, fmt(comp('UIWhite')), fmt(alpha))
        self.unhandled.add('UIColor kind')
        return None

    def font(self, i):
        if i is None: return None
        size = self.get(i, 'UIFontPointSize')
        name = self.sref(i, 'UIFontName')
        if self.get(i, 'UISystemFont'):
            usage = None
            fd = self.ref(i, 'UIFontDescriptor')
            if fd is not None:
                for k, v in self.dict(self.ref(fd, 'UIFontDescriptorAttributes')):
                    if self.string(k) == 'NSCTFontUIUsageAttribute': usage = self.string(v)
            t = {'CTFontRegularUsage': 'system', 'CTFontEmphasizedUsage': 'boldSystem',
                 'CTFontObliqueUsage': 'italicSystem'}.get(usage)
            if t is None:
                self.unhandled.add('font usage %s' % usage); t = 'system'
            return '<fontDescription key="fontDescription" type="%s" pointSize="%s"/>' % (t, fmt(size))
        family = self.fonts.get(name) or name.split('-')[0]
        return '<fontDescription key="fontDescription" name=%s family=%s pointSize="%s"/>' % (
            quoteattr(name), quoteattr(family), fmt(size))

    def image(self, i):
        if i is None: return None
        assert self.cls(i) == 'UIImageNibPlaceholder', self.cls(i)
        n = self.sref(i, 'UIResourceName')
        self.images[n] = (self.get(i, 'UIImageWidth'), self.get(i, 'UIImageHeight'))
        return n

    # --- objects ---------------------------------------------------------
    def object_xml(self, i, depth, parent):
        c = self.cls(i)
        custom = None
        if c == 'UIClassSwapper':
            custom = self.sref(i, 'UIClassName')
            c = self.sref(i, 'UIOriginalClassName')
        tag = ELEMENTS.get(c)
        if tag is None:
            self.unhandled.add('class ' + c)
            tag = 'view'; custom = custom or c
        attrs = []
        children = []
        props = self.props[i]
        seen = {'UIClassName', 'UIOriginalClassName', 'UIViewSemanticContentAttribute', 'UIViewLargeContentStoredProperties',
                'UIDeepDrawRect', 'UIBounds', 'UICenter', 'UISubviews', 'UIViewAutolayoutConstraints'}

        def use(*ks): seen.update(ks)

        if tag == 'customObject':
            attrs = [('id', self.oid(i)), ('customClass', custom)]
            return self.element(tag, attrs, self.connections_xml(i), depth)
        if tag == 'viewController':
            use('UINibName', 'UIAutoresizesArchivedViewToFullSize', 'UIKeyEdgesForExtendedLayout')
            attrs = [('nibName', self.sref(i, 'UINibName')), ('id', self.oid(i)), ('customClass', custom)]
            if self.get(i, 'UIAutoresizesArchivedViewToFullSize') is False:
                attrs.insert(1, ('autoresizesArchivedViewToFullSize', 'NO'))
            edges = self.get(i, 'UIKeyEdgesForExtendedLayout', 15)
            ch = []
            if edges != 15:
                names = [n for b, n in ((1, 'top'), (2, 'left'), (4, 'bottom'), (8, 'right')) if edges & b]
                ch.append('<extendedEdge key="edgesForExtendedLayout"%s/>' % ''.join(' %s="YES"' % n for n in names))
            if 'UIView' in props: self.unhandled.add('viewController with embedded view')
            for p in props:
                if p not in seen: self.unhandled.add('%s.%s' % (c, p))
            return self.element(tag, attrs, ch + self.connections_xml(i), depth)

        # ---- UIView and subclasses ----
        def a(k, v):
            if v is not None: attrs.append((k, v))

        is_label = tag == 'label'
        opaque = self.get(i, 'UIOpaque', False)
        use('UIOpaque')
        if not opaque: a('opaque', 'NO')
        use('UIClearsContextBeforeDrawing', 'UIClipsToBounds', 'UIHidden', 'UIUserInteractionDisabled',
            'UIMultipleTouchEnabled', 'UIAlpha', 'UITag', 'UIContentMode', 'UIAutoresizeSubviews', 'UIAutoresizingMask',
            'UIViewDoesNotTranslateAutoresizingMaskIntoConstraints', 'UIBackgroundColor', 'UIViewContentHuggingPriority',
            'UIViewContentCompressionResistancePriority', 'UIContentStretch')
        if self.get(i, 'UIClipsToBounds'): a('clipsSubviews', 'YES')
        if self.get(i, 'UIHidden'): a('hidden', 'YES')
        if self.get(i, 'UIMultipleTouchEnabled'): a('multipleTouchEnabled', 'YES')
        if self.get(i, 'UIAlpha') is not None: a('alpha', fmt(self.get(i, 'UIAlpha')))
        if self.get(i, 'UIClearsContextBeforeDrawing') is False: a('clearsContextBeforeDrawing', 'NO')
        uid = self.get(i, 'UIUserInteractionDisabled', False)
        if uid: a('userInteractionEnabled', 'NO')
        elif tag in ('label', 'imageView'): a('userInteractionEnabled', 'YES')
        a('contentMode', CONTENT_MODES[self.get(i, 'UIContentMode', 0)])
        if not self.get(i, 'UIAutoresizeSubviews', False): a('autoresizesSubviews', 'NO')
        if self.get(i, 'UITag'): a('tag', self.get(i, 'UITag'))
        hug = self.sref(i, 'UIViewContentHuggingPriority')
        if hug:
            hh, vh = [x.strip() for x in hug.strip('{}').split(',')]
            if hh != '250': a('horizontalHuggingPriority', hh)
            if vh != '250': a('verticalHuggingPriority', vh)
        cr = self.sref(i, 'UIViewContentCompressionResistancePriority')
        if cr:
            hh, vh = [x.strip() for x in cr.strip('{}').split(',')]
            if hh != '750': a('horizontalCompressionResistancePriority', hh)
            if vh != '750': a('verticalCompressionResistancePriority', vh)

        tamic = not self.get(i, 'UIViewDoesNotTranslateAutoresizingMaskIntoConstraints', False)
        is_top = parent is None

        # class specific
        if tag == 'button':
            use('UIButtonStatefulContent', 'UIAdjustsImageWhenHighlighted', 'UIAdjustsImageWhenDisabled',
                'UIContentHorizontalAlignment', 'UIContentVerticalAlignment', 'UIShowsTouchWhenHighlighted',
                'UIFont', 'UIContentEdgeInsets', 'UIButtonType', 'UIReversesTitleShadowWhenHighlighted',
                'UISelected', 'UIHighlighted', 'UIDisabled', 'UITitleEdgeInsets', 'UIImageEdgeInsets')
            a('contentHorizontalAlignment', H_ALIGN[self.get(i, 'UIContentHorizontalAlignment', 0)])
            a('contentVerticalAlignment', V_ALIGN[self.get(i, 'UIContentVerticalAlignment', 0)])
            bt = self.get(i, 'UIButtonType', 0)
            a('buttonType', {0: 'custom', 1: 'roundedRect', 2: 'detailDisclosure', 3: 'infoLight', 4: 'infoDark', 5: 'contactAdd', 7: 'system'}.get(bt, 'custom'))
            if bt not in (0,): self.unhandled.add('buttonType %d' % bt)
            a('lineBreakMode', 'middleTruncation')
            if self.get(i, 'UIShowsTouchWhenHighlighted'): a('showsTouchWhenHighlighted', 'YES')
            if not self.get(i, 'UIAdjustsImageWhenHighlighted', False): a('adjustsImageWhenHighlighted', 'NO')
            if not self.get(i, 'UIAdjustsImageWhenDisabled', False): a('adjustsImageWhenDisabled', 'NO')
            if self.get(i, 'UISelected'): a('selected', 'YES')
            if self.get(i, 'UIHighlighted'): a('highlighted', 'YES')
            if self.get(i, 'UIDisabled'): a('enabled', 'NO')
            if self.get(i, 'UIReversesTitleShadowWhenHighlighted'): a('reversesTitleShadowWhenHighlighted', 'YES')
        elif tag == 'label':
            use('UIText', 'UIFont', 'UITextColor', 'UIShadowOffset', 'UIShadowColor', 'UITextAlignment', 'UINumberOfLines',
                'UIDisableUpdateTextColorOnTraitCollectionChange', 'UILineBreakMode', 'UIBaselineAdjustment',
                'UIAdjustsFontSizeToFit', 'UIMinimumScaleFactor', 'UIHighlightedColor', 'UIEnabled', 'UIHighlighted')
            a('text', self.sref(i, 'UIText'))
            a('textAlignment', TEXT_ALIGN[self.get(i, 'UITextAlignment', 4)])
            a('lineBreakMode', LINE_BREAK[self.get(i, 'UILineBreakMode', 4)])
            if self.get(i, 'UINumberOfLines', 1) != 1: a('numberOfLines', self.get(i, 'UINumberOfLines'))
            a('baselineAdjustment', ['alignBaselines', 'alignCenters', 'none'][self.get(i, 'UIBaselineAdjustment', 0)])
            a('adjustsFontSizeToFit', 'YES' if self.get(i, 'UIAdjustsFontSizeToFit') else 'NO')
            if self.get(i, 'UIMinimumScaleFactor') is not None: a('minimumScaleFactor', fmt(self.get(i, 'UIMinimumScaleFactor')))
            if self.get(i, 'UIHighlighted'): a('highlighted', 'YES')
            if self.get(i, 'UIEnabled') is False: a('enabled', 'NO')
        elif tag == 'imageView':
            use('UIImage', 'UIHighlightedImage')
            a('image', self.image(self.ref(i, 'UIImage')))
            a('highlightedImage', self.image(self.ref(i, 'UIHighlightedImage')))
        elif tag == 'textField':
            use('UIText', 'UIPlaceholder', 'UIFont', 'UITextColor', 'UITextAlignment', 'UIBorderStyle', 'UIAdjustsFontSizeToFit',
                'UIMinimumFontSize', 'UIClearButtonOffset', 'UIAutocapitalizationType', 'UIAutocorrectionType',
                'UIKeyboardAppearance', 'UIKeyboardType', 'UIReturnKeyType', 'UISecureTextEntry', 'UIClearButtonMode',
                'UIDisableTextColorUpdateOnTraitCollectionChange', 'UIContentHorizontalAlignment', 'UIContentVerticalAlignment')
            a('contentHorizontalAlignment', H_ALIGN[self.get(i, 'UIContentHorizontalAlignment', 0)])
            a('contentVerticalAlignment', V_ALIGN[self.get(i, 'UIContentVerticalAlignment', 0)])
            a('text', self.sref(i, 'UIText'))
            a('placeholder', self.sref(i, 'UIPlaceholder'))
            a('borderStyle', ['none', 'line', 'bezel', 'roundedRect'][self.get(i, 'UIBorderStyle', 0)])
            a('textAlignment', TEXT_ALIGN[self.get(i, 'UITextAlignment', 4)])
            a('adjustsFontSizeToFit', 'YES' if self.get(i, 'UIAdjustsFontSizeToFit') else 'NO')
            if self.get(i, 'UIMinimumFontSize') is not None: a('minimumFontSize', fmt(self.get(i, 'UIMinimumFontSize')))
            if self.get(i, 'UIClearButtonMode'): a('clearButtonMode', ['never', 'whileEditing', 'unlessEditing', 'always'][self.get(i, 'UIClearButtonMode')])
        elif tag in ('scrollView', 'tableView'):
            use('UIShowsHorizontalScrollIndicator', 'UIShowsVerticalScrollIndicator', 'UIScrollDisabled', 'UIBouncesZoom',
                'UIAlwaysBounceVertical', 'UIAlwaysBounceHorizontal', 'UIScrollViewContentInsetAdjustmentBehavior',
                'UIScrollViewIndicatorInsetAdjustmentBehavior', 'UIPagingEnabled', 'UIBounceDisabled', 'UIDelaysContentTouches',
                'UICanCancelContentTouches', 'UIMinimumZoomScale', 'UIMaximumZoomScale', 'UIContentSize', 'UIIndicatorStyle',
                'UIScrollsToTopDisabled', 'UIDirectionalLockEnabled')
            if self.get(i, 'UIScrollDisabled'): a('scrollEnabled', 'NO')
            if self.get(i, 'UIPagingEnabled'): a('pagingEnabled', 'YES')
            if self.get(i, 'UIBounceDisabled'): a('bounces', 'NO')
            if self.get(i, 'UIAlwaysBounceVertical'): a('alwaysBounceVertical', 'YES')
            if self.get(i, 'UIAlwaysBounceHorizontal'): a('alwaysBounceHorizontal', 'YES')
            if self.get(i, 'UIShowsHorizontalScrollIndicator') is False: a('showsHorizontalScrollIndicator', 'NO')
            if self.get(i, 'UIShowsVerticalScrollIndicator') is False: a('showsVerticalScrollIndicator', 'NO')
            if not self.get(i, 'UIBouncesZoom', False): a('bouncesZoom', 'NO')
            if self.get(i, 'UIDelaysContentTouches') is False: a('delaysContentTouches', 'NO')
            if self.get(i, 'UICanCancelContentTouches') is False: a('canCancelContentTouches', 'NO')
            if self.get(i, 'UIDirectionalLockEnabled'): a('directionalLockEnabled', 'YES')
            cib = self.get(i, 'UIScrollViewContentInsetAdjustmentBehavior', 0)
            if cib: a('contentInsetAdjustmentBehavior', ['automatic', 'scrollableAxes', 'never', 'always'][cib])
            if tag == 'tableView':
                use('UITableViewStyle', 'UIStyle', 'UISeparatorStyleIOS9AndLater', 'UISeparatorStyle', 'UIRowHeight',
                    'UISectionHeaderHeight', 'UISectionFooterHeight', 'UIEstimatedRowHeight', 'UIEstimatedSectionHeaderHeight',
                    'UIEstimatedSectionFooterHeight', 'UIInsetsContentViewsToSafeArea', 'UISeparatorInsetReference',
                    'UISeparatorColor', 'UIAllowsSelection', 'UIAllowsSelectionDuringEditing')
                a('style', ['plain', 'grouped', 'insetGrouped'][self.get(i, 'UITableViewStyle', 0)])
                a('separatorStyle', ['none', 'singleLine', 'singleLineEtched'][self.get(i, 'UISeparatorStyleIOS9AndLater', 1)])
                a('rowHeight', fmt(self.get(i, 'UIRowHeight', 44.0)))
                a('estimatedRowHeight', fmt(self.get(i, 'UIEstimatedRowHeight', -1.0)))
                a('sectionHeaderHeight', fmt(self.get(i, 'UISectionHeaderHeight', 28.0)))
                a('estimatedSectionHeaderHeight', fmt(self.get(i, 'UIEstimatedSectionHeaderHeight', -1.0)))
                a('sectionFooterHeight', fmt(self.get(i, 'UISectionFooterHeight', 28.0)))
                a('estimatedSectionFooterHeight', fmt(self.get(i, 'UIEstimatedSectionFooterHeight', -1.0)))
                if self.get(i, 'UIInsetsContentViewsToSafeArea') is False: a('insetsContentViewsToSafeArea', 'NO')
        elif tag == 'window':
            use('UIResizesToFullScreen')
            if not self.get(i, 'UIResizesToFullScreen', False): a('resizesToFullScreen', 'NO')
            if i in self.visible: a('visibleAtLaunch', 'YES')

        if self.uses_autolayout and tamic and not is_top:
            a('fixedFrame', 'YES')
        if not tamic: a('translatesAutoresizingMaskIntoConstraints', 'NO')
        a('id', self.oid(i))
        a('customClass', custom)

        # frame
        b = self.doubles(i, 'UIBounds'); cen = self.doubles(i, 'UICenter')
        if b and cen:
            w, h = b[2], b[3]
            x, y = cen[0] - w / 2, cen[1] - h / 2
            children.append('<rect key="frame" x="%s" y="%s" width="%s" height="%s"/>' % (fmt(x), fmt(y), fmt(w), fmt(h)))
        if tamic:
            m = self.get(i, 'UIAutoresizingMask', 0)
            names = [n for bit, n in ((1, 'flexibleMinX'), (2, 'widthSizable'), (4, 'flexibleMaxX'), (8, 'flexibleMinY'),
                                       (16, 'heightSizable'), (32, 'flexibleMaxY')) if m & bit]
            children.append('<autoresizingMask key="autoresizingMask"%s/>' % ''.join(' %s="YES"' % n for n in names))
        cs = self.doubles(i, 'UIContentStretch')
        if cs: children.append('<rect key="contentStretch" x="%s" y="%s" width="%s" height="%s"/>' % tuple(fmt(v) for v in cs))

        subs = self.array(self.ref(i, 'UISubviews'))
        if subs:
            sx = []
            for s in subs: sx += self.object_xml(s, depth + 2, i)
            children.append(['    ' * (depth + 1) + '<subviews>'] + sx + ['    ' * (depth + 1) + '</subviews>'])

        bg = self.color(self.ref(i, 'UIBackgroundColor'), 'backgroundColor')
        if bg: children.append(bg)

        if tag == 'button':
            ins = self.doubles(i, 'UIContentEdgeInsets')
            if ins: children.append('<inset key="contentEdgeInsets" minX="%s" minY="%s" maxX="%s" maxY="%s"/>' % (fmt(ins[1]), fmt(ins[0]), fmt(ins[3]), fmt(ins[2])))
            for kk, xk in (('UITitleEdgeInsets', 'titleEdgeInsets'), ('UIImageEdgeInsets', 'imageEdgeInsets')):
                ins = self.doubles(i, kk)
                if ins: children.append('<inset key="%s" minX="%s" minY="%s" maxX="%s" maxY="%s"/>' % (xk, fmt(ins[1]), fmt(ins[0]), fmt(ins[3]), fmt(ins[2])))
            f = self.font(self.ref(i, 'UIFont'))
            # a compiled button with no UIFont used IB's default font (system 18)
            children.append(f or '<fontDescription key="fontDescription" type="system" pointSize="18"/>')
            sc = self.ref(i, 'UIButtonStatefulContent')
            for k, v in (sorted(self.dict(sc), key=lambda kv: self.number(kv[0])) if sc is not None else []):
                st = self.number(k)
                if st not in BUTTON_STATES:
                    self.unhandled.add('button state %d' % st); continue
                sattrs = []
                for pk in self.props[v]:
                    if pk not in ('UITitle', 'UIImage', 'UIBackgroundImage', 'UITitleColor', 'UIShadowColor'):
                        self.unhandled.add('UIButtonContent.' + pk)
                if self.sref(v, 'UITitle') is not None: sattrs.append(('title', self.sref(v, 'UITitle')))
                if self.ref(v, 'UIImage') is not None: sattrs.append(('image', self.image(self.ref(v, 'UIImage'))))
                if self.ref(v, 'UIBackgroundImage') is not None: sattrs.append(('backgroundImage', self.image(self.ref(v, 'UIBackgroundImage'))))
                sch = []
                tc = self.color(self.ref(v, 'UITitleColor'), 'titleColor')
                if tc: sch.append(tc)
                sh = self.color(self.ref(v, 'UIShadowColor'), 'titleShadowColor')
                if sh: sch.append(sh)
                children.append(self.element('state', [('key', BUTTON_STATES[st])] + sattrs, sch, depth + 1))
        elif tag == 'label':
            f = self.font(self.ref(i, 'UIFont'))
            if f: children.append(f)
            tc = self.color(self.ref(i, 'UITextColor'), 'textColor')
            if tc: children.append(tc)
            hc = self.color(self.ref(i, 'UIHighlightedColor'), 'highlightedColor')
            children.append(hc or '<nil key="highlightedColor"/>')
            sc = self.color(self.ref(i, 'UIShadowColor'), 'shadowColor')
            if sc: children.append(sc)
            so = self.doubles(i, 'UIShadowOffset')
            if so: children.append('<size key="shadowOffset" width="%s" height="%s"/>' % (fmt(so[0]), fmt(so[1])))
        elif tag == 'textField':
            tc = self.color(self.ref(i, 'UITextColor'), 'textColor')
            if tc: children.append(tc)
            f = self.font(self.ref(i, 'UIFont'))
            if f: children.append(f)
            ti = []
            ac = self.get(i, 'UIAutocapitalizationType')
            if ac is not None: ti.append(('autocapitalizationType', ['none', 'words', 'sentences', 'allCharacters'][ac]))
            ac = self.get(i, 'UIAutocorrectionType')
            if ac is not None: ti.append(('autocorrectionType', ['default', 'no', 'yes'][ac]))
            kt = self.get(i, 'UIKeyboardType')
            if kt is not None: ti.append(('keyboardType', ['default', 'alphabet', 'numbersAndPunctuation', 'URL', 'numberPad', 'phonePad',
                                                            'namePhonePad', 'emailAddress', 'decimalPad', 'twitter', 'webSearch', 'asciiCapableNumberPad'][kt]))
            ka = self.get(i, 'UIKeyboardAppearance')
            if ka is not None: ti.append(('keyboardAppearance', ['default', 'alert', 'light'][ka]))
            rk = self.get(i, 'UIReturnKeyType')
            if rk is not None: ti.append(('returnKeyType', ['default', 'go', 'google', 'join', 'next', 'route', 'search', 'send', 'yahoo', 'done', 'emergencyCall', 'continue'][rk]))
            if self.get(i, 'UISecureTextEntry'): ti.append(('secureTextEntry', 'YES'))
            children.append(self.element('textInputTraits', [('key', 'textInputTraits')] + ti, [], depth + 1))

        # constraints
        cons = self.array(self.ref(i, 'UIViewAutolayoutConstraints'))
        if cons:
            cx = []
            for cn in cons:
                cx.append('    ' * (depth + 2) + self.constraint_xml(cn, i))
            children.append(['    ' * (depth + 1) + '<constraints>'] + cx + ['    ' * (depth + 1) + '</constraints>'])

        # accessibility
        acc = self.access.get(i)
        if acc is not None:
            aattrs = [('key', 'accessibilityConfiguration')]
            for p in self.props[acc]:
                if p not in ('UIAccessibileObject', 'UIAccessibilityTraits', 'UIAccessibilityLabel', 'UIIsAccessibilityElement', 'UIAccessibilityHint', 'UIAccessibilityIdentifier'):
                    self.unhandled.add('access.' + p)
            if self.ref(acc, 'UIAccessibilityIdentifier') is not None: aattrs.append(('identifier', self.sref(acc, 'UIAccessibilityIdentifier')))
            if self.ref(acc, 'UIAccessibilityLabel') is not None: aattrs.append(('label', self.sref(acc, 'UIAccessibilityLabel')))
            if self.ref(acc, 'UIAccessibilityHint') is not None: aattrs.append(('hint', self.sref(acc, 'UIAccessibilityHint')))
            ach = []
            tr = self.ref(acc, 'UIAccessibilityTraits')
            if tr is not None:
                t = self.number(tr)
                ach.append('<accessibilityTraits key="traits"%s/>' % ''.join(' %s="YES"' % n for bit, n in TRAITS if t & bit))
            ie = self.ref(acc, 'UIIsAccessibilityElement')
            if ie is not None:
                ach.append('<bool key="isElement" value="%s"/>' % ('YES' if self.number(ie) else 'NO'))
            children.insert(0, self.element('accessibility', aattrs, ach, depth + 1))

        if is_top:
            children.append('<freeformSimulatedSizeMetrics key="simulatedDestinationMetrics"/>')
        conn = self.connections_xml(i)
        children += conn

        for p in props:
            if p not in seen: self.unhandled.add('%s.%s' % (c, p))
        return self.element(tag, attrs, children, depth)

    def constraint_xml(self, cn, owner):
        for p in self.props[cn]:
            if p not in ('NSFirstItem', 'NSSecondItem', 'NSFirstAttribute', 'NSFirstAttributeV2', 'NSSecondAttribute',
                         'NSSecondAttributeV2', 'NSConstant', 'NSConstantV2', 'NSShouldBeArchived', 'NSRelation',
                         'NSMultiplier', 'NSPriority', 'NSLayoutIdentifier'):
                self.unhandled.add('constraint.' + p)
        f = self.ref(cn, 'NSFirstItem'); s = self.ref(cn, 'NSSecondItem')
        attrs = []
        if f is not None and f != owner: attrs.append(('firstItem', self.oid(f)))
        attrs.append(('firstAttribute', LAYOUT_ATTRS[self.get(cn, 'NSFirstAttributeV2', self.get(cn, 'NSFirstAttribute'))]))
        rel = self.get(cn, 'NSRelation', 0)
        if rel: attrs.append(('relation', {-1: 'lessThanOrEqual', 1: 'greaterThanOrEqual'}[rel]))
        if s is not None:
            attrs.append(('secondItem', self.oid(s)))
            attrs.append(('secondAttribute', LAYOUT_ATTRS[self.get(cn, 'NSSecondAttributeV2', self.get(cn, 'NSSecondAttribute'))]))
        mul = self.get(cn, 'NSMultiplier')
        if mul is not None and mul != 1: attrs.append(('multiplier', fmt(mul)))
        const = self.get(cn, 'NSConstantV2', self.get(cn, 'NSConstant'))
        if const: attrs.append(('constant', fmt(const)))
        pri = self.get(cn, 'NSPriority')
        if pri is not None and pri != 1000: attrs.append(('priority', fmt(pri)))
        ident = self.sref(cn, 'NSLayoutIdentifier') if self.ref(cn, 'NSLayoutIdentifier') is not None else None
        if ident: attrs.append(('identifier', ident))
        attrs.append(('id', self.oid(cn)))
        return '<constraint%s/>' % ''.join(' %s=%s' % (k, quoteattr(str(v))) for k, v in attrs)

    # --- owner inference -------------------------------------------------
    def owner_requirements(self):
        root = 0
        top = self.array(self.ref(root, 'UINibTopLevelObjectsKey'))
        owner = [t for t in top if self.cls(t) == 'UIProxyObject' and self.sref(t, 'UIProxiedObjectIdentifier') == 'IBFilesOwner']
        outlets, actions = set(), set()
        if not owner: return outlets, actions
        o = owner[0]
        for c in self.array(self.ref(root, 'UINibConnectionsKey')):
            if self.cls(c) == 'UIRuntimeOutletConnection' and self.ref(c, 'UISource') == o:
                outlets.add(self.sref(c, 'UILabel'))
            if self.cls(c) == 'UIRuntimeEventConnection' and self.ref(c, 'UIDestination') == o:
                actions.add(self.sref(c, 'UILabel'))
        return outlets, actions




def infer_owner(nib, classes, nibname):
    """Guess File's Owner's class from the outlets/actions it must have."""
    outlets, actions = nib.owner_requirements()
    base = nibname.split('~')[0]
    if outlets == {'delegate'} and not actions and base == 'MainWindow':
        return 'UIApplication', 'MainWindow convention'
    if not outlets and not actions: return None, 'no owner connections'
    if not classes: return None, 'no class metadata'
    cands = [n for n in classes
             if outlets <= _all_of(classes, n, 'members') and actions <= _all_of(classes, n, 'methods')]
    for n in cands:
        if n.lower() == base.lower(): return n, 'class name matches nib name'
    if not cands: return None, 'no class in the binary has these outlets/actions'
    if len(cands) == 1 and len(outlets - {'view', 'delegate'}) + len(actions) >= 2:
        return cands[0], 'only class with all %d outlets/actions' % (len(outlets) + len(actions))
    if len(cands) == 1: return None, 'too little evidence (only matched %s)' % cands[0]
    return None, 'ambiguous: %s' % ', '.join(sorted(cands))


# ===========================================================================
# Round-trip verification (iOS): compile the xib again and diff against the nib
# ===========================================================================

# keys that newer ibtool versions add with default values
_VERIFY_IGNORED_KEYS = {'UIFontDescriptorOptions', 'UIFillerRowHeight', 'UIPrefetchingEnabled', 'UISectionHeaderTopPadding',
                        'UIRoundedRectBackgroundCornerRadius', 'UIShouldNotAdaptToMaterials'}


def _canon_nib(data):
    objs = parse_nibarchive(data)
    props, lists = [], []
    for c, vals in objs:
        props.append({k: v for k, v in vals if k != 'UINibEncoderEmptyKey'})
        lists.append([v for k, v in vals if k == 'UINibEncoderEmptyKey'])
    root = props[0]
    paths = {}

    def walk(i, p):
        paths[i] = p
        sv = props[i].get('UISubviews')
        if sv:
            for n, v in enumerate(lists[sv[1]]): walk(v[1], p + '/' + str(n))
    for n, t in enumerate(lists[root['UINibTopLevelObjectsKey'][1]]): walk(t[1], 'T%d' % n)

    def val(v, depth):
        t, x = v
        if t == 'obj': return 'REF(' + paths[x] + ')' if x in paths else obj(x, depth + 1)
        if t == 'nil': return None
        if t in ('float', 'double', 'int'): return round(float(x), 4)
        return x

    def obj(i, depth=0):
        if depth > 12: return '...'
        c = objs[i][0]
        if c in ('NSString', 'NSMutableString'): return 'S:' + props[i]['NS.bytes'][1].decode()
        if c == 'NSNumber': return 'N:%s' % round(float(list(props[i].values())[0][1]), 4)
        if c in ('NSArray', 'NSMutableArray'): return [val(v, depth) for v in lists[i]]
        if c in ('NSDictionary', 'NSMutableDictionary'):
            l = [str(val(v, depth)) for v in lists[i]]
            return {'D': sorted(zip(l[0::2], l[1::2]))}
        d = {'$c': c}
        for k, v in props[i].items():
            if k.endswith('-Double') or k == 'UISubviews' or k in _VERIFY_IGNORED_KEYS: continue
            x = val(v, depth)
            if x is None: continue
            if k == 'UIContentMode' and x == 9: continue  # current ibtool never encodes topLeft
            if k == 'UIShowsVerticalScrollIndicator' and c == 'UITableView': continue  # ignored by current ibtool
            if k == 'UIViewAutolayoutConstraints': x = sorted(x, key=str)
            d[k] = x
        return d
    tree = {p: obj(i) for i, p in paths.items()}
    conns = sorted(str(obj(v[1])) for v in lists[root['UINibConnectionsKey'][1]])
    acc = sorted(str(obj(v[1])) for v in lists[root['UINibAccessibilityConfigurationsKey'][1]])
    return tree, conns, acc


def verify_ios(orig_data, xib_path, ipad):
    """Return a list of differences between the original nib and the recompiled xib."""
    tmp = tempfile.mkdtemp(prefix='nib2xib-')
    try:
        out = os.path.join(tmp, 'rt.nib')
        r = subprocess.run(['ibtool', '--compile', out, '--target-device', 'ipad' if ipad else 'iphone',
                            '--minimum-deployment-target', '12.0', xib_path], capture_output=True, text=True)
        if not os.path.exists(out): return ['ibtool could not compile the xib:\n' + r.stdout + r.stderr]
        f = os.path.join(out, 'runtime.nib') if os.path.isdir(out) else out
        a, b = _canon_nib(orig_data), _canon_nib(open(f, 'rb').read())
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    diffs = []
    for p in sorted(set(a[0]) | set(b[0])):
        x, y = a[0].get(p), b[0].get(p)
        if isinstance(x, dict) and isinstance(y, dict) and x.get('$c') in ('UIButton', 'UIClassSwapper') and 'UIFont' not in x:
            y = dict(y); y.pop('UIFont', None)  # current ibtool always encodes a button font; older ones omitted the default
        if x == y: continue
        if x is None or y is None:
            diffs.append('%s: missing in %s' % (p, 'original' if x is None else 'xib')); continue
        for k in sorted(set(x) | set(y)):
            if x.get(k) != y.get(k): diffs.append('%s %s.%s: nib=%r xib=%r' % (p, x['$c'], k, x.get(k), y.get(k)))
    for name, xa, xb in (('connection', a[1], b[1]), ('accessibility', a[2], b[2])):
        for s in sorted(set(xa) - set(xb)): diffs.append('%s only in nib: %s' % (name, s))
        for s in sorted(set(xb) - set(xa)): diffs.append('%s only in xib: %s' % (name, s))
    return diffs


# ===========================================================================
# Legacy Cocoa (NSKeyedArchiver) nibs
# ===========================================================================

def _runtime_attribute_xml(keypath, value):
    k = quoteattr(keypath)
    if value == '$null' or value is None: return '<userDefinedRuntimeAttribute type="nil" keyPath=%s/>' % k
    if isinstance(value, bool): return '<userDefinedRuntimeAttribute type="boolean" keyPath=%s value="%s"/>' % (k, 'YES' if value else 'NO')
    if isinstance(value, int): return '<userDefinedRuntimeAttribute type="number" keyPath=%s><integer key="value" value="%d"/></userDefinedRuntimeAttribute>' % (k, value)
    if isinstance(value, float): return '<userDefinedRuntimeAttribute type="number" keyPath=%s><real key="value" value="%r"/></userDefinedRuntimeAttribute>' % (k, value)
    if isinstance(value, str): return '<userDefinedRuntimeAttribute type="string" keyPath=%s value=%s/>' % (k, quoteattr(value))
    return None


def convert_cocoa_keyed(plist_bytes, xib_path, notes):
    """Wrap a compiled Cocoa keyed-archive nib as an IB3 document and let ibtool upgrade it."""
    d = plistlib.loads(plist_bytes)
    objs = d['$objects']
    UID = plistlib.UID

    def deref(v): return objs[v.data] if isinstance(v, UID) else v

    # Interface Builder 3 cannot import user-defined runtime attribute connectors, so take
    # them out of the archive and add them back to the upgraded xib afterwards.
    rt_cls = {i for i, o in enumerate(objs) if isinstance(o, dict) and o.get('$classname') == 'NSIBUserDefinedRuntimeAttributesConnector'}
    rt_objs = [i for i, o in enumerate(objs) if isinstance(o, dict) and isinstance(o.get('$class'), UID) and o['$class'].data in rt_cls]
    oids = {}
    od = deref(d['$top'].get('IB.objectdata'))
    if isinstance(od, dict) and 'NSOidsKeys' in od:
        for k, v in zip(deref(od['NSOidsKeys'])['NS.objects'], deref(od['NSOidsValues'])['NS.objects']):
            oids[k.data] = deref(v)
    attrs = {}
    for i in rt_objs:
        o = objs[i]
        target = o['NSObject'].data
        keys = [deref(x) for x in deref(o['NSKeyPaths'])['NS.objects']]
        vals = [deref(x) for x in deref(o['NSValues'])['NS.objects']]
        for kp, v in zip(keys, vals):
            xml = _runtime_attribute_xml(kp, v)
            if xml is None:
                notes.append('could not restore runtime attribute %r (unsupported value type)' % kp)
            elif target not in oids:
                notes.append('could not restore runtime attribute %r (target object not found)' % kp)
            else:
                attrs.setdefault(oids[target], []).append(xml)
    rt = set(rt_objs)
    if rt:
        for o in objs:
            if isinstance(o, dict) and isinstance(o.get('NS.objects'), list):
                o['NS.objects'] = [u for u in o['NS.objects'] if not (isinstance(u, UID) and u.data in rt)]

    tmp = tempfile.mkdtemp(prefix='nib2xib-')
    try:
        doc = os.path.join(tmp, 'Document.nib')
        os.mkdir(doc)
        plistlib.dump({'IBFramework Version': '677', 'IBOldestOS': 5, 'IBOpenObjects': [], 'IBSystem Version': '9G55',
                       'targetFramework': 'IBCocoaFramework'}, open(os.path.join(doc, 'info.nib'), 'wb'))
        plistlib.dump({'IBClasses': [], 'IBVersion': '1'}, open(os.path.join(doc, 'classes.nib'), 'wb'))
        plistlib.dump(d, open(os.path.join(doc, 'keyedobjects.nib'), 'wb'), fmt=plistlib.FMT_BINARY)
        out = os.path.join(tmp, 'out.xib')
        r = subprocess.run(['ibtool', doc, '--upgrade', '--write', out], capture_output=True, text=True)
        if not os.path.exists(out):
            msg = re.findall(r'<string>([^<]*)</string>', r.stdout)
            raise RuntimeError('ibtool could not open the nib: ' + (msg[0] if msg else (r.stdout + r.stderr).strip()))
        xml = open(out, encoding='utf-8').read()
        if attrs:
            xml = _insert_runtime_attributes(xml, attrs, notes)
            open(out, 'w', encoding='utf-8').write(xml)
            # let ibtool re-serialise the document so it is formatted the way Xcode writes it
            out2 = os.path.join(tmp, 'out2.xib')
            subprocess.run(['ibtool', out, '--upgrade', '--write', out2], capture_output=True, text=True)
            if os.path.exists(out2): xml = open(out2, encoding='utf-8').read()
        open(xib_path, 'w', encoding='utf-8').write(xml)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _insert_runtime_attributes(xml, attrs, notes):
    lines = xml.split('\n')
    for oid, items in attrs.items():
        idx = next((n for n, l in enumerate(lines) if re.search(r'^\s*<\w+ [^>]*\bid="%s"' % re.escape(str(oid)), l)), None)
        if idx is None:
            notes.append('could not restore runtime attributes for object %s' % oid); continue
        tag = re.match(r'^(\s*)<(\w+)', lines[idx])
        indent, name = tag.group(1), tag.group(2)
        block = [indent + '    <userDefinedRuntimeAttributes>'] + [indent + '        ' + x for x in items] + [indent + '    </userDefinedRuntimeAttributes>']
        if lines[idx].rstrip().endswith('/>'):
            lines[idx] = lines[idx].rstrip()[:-2] + '>'
            lines[idx + 1:idx + 1] = block + [indent + '</%s>' % name]
            continue
        # insert before this element's own <connections> or closing tag
        end = next(n for n in range(idx + 1, len(lines)) if lines[n] == indent + '</%s>' % name)
        conn = next((n for n in range(idx + 1, end) if lines[n] == indent + '    <connections>'), end)
        lines[conn:conn] = block
    return '\n'.join(lines)


# ===========================================================================
# Format detection and driver
# ===========================================================================

def _is_plist(b): return b[:8] == b'bplist00' or b.lstrip()[:5] == b'<?xml'


def identify(path):
    """Return (kind, data) where kind is 'ios', 'cocoa', or an 'unsupported: ...' message."""
    if os.path.isdir(path):
        names = os.listdir(path)
        if 'keyedobjects.nib' in names:
            data = open(os.path.join(path, 'keyedobjects.nib'), 'rb').read()
            if _is_plist(data): return _identify_plist(data)
        for n in ['runtime.nib'] + sorted(x for x in names if x.startswith('objects') and x.endswith('.nib')) + \
                sorted(x for x in names if x.startswith('keyedobjects') and x.endswith('.nib')):
            data = open(os.path.join(path, n), 'rb').read()
            if data[:10] == b'NIBArchive': return _identify_nibarchive(data)
        return 'unsupported: no recognisable archive inside the nib bundle', None
    data = open(path, 'rb').read()
    if data[:10] == b'NIBArchive': return _identify_nibarchive(data)
    if _is_plist(data): return _identify_plist(data)
    return 'unsupported: unrecognised file format', None


def _identify_nibarchive(data):
    objs = parse_nibarchive(data)
    if objs and any(k == 'UINibTopLevelObjectsKey' for k, _ in objs[0][1]): return 'ios', data
    return 'unsupported: macOS NIBArchive nib (only iOS NIBArchive nibs can be decompiled)', None


def _identify_plist(data):
    try:
        top = plistlib.loads(data).get('$top', {})
    except Exception:
        return 'unsupported: unreadable property list', None
    if 'IB.objectdata' in top: return 'cocoa', data
    if 'UINibTopLevelObjectsKey' in top: return 'unsupported: legacy iOS keyed-archive nib', None
    return 'unsupported: unknown keyed archive', None


def find_nibs(paths):
    out = []
    for p in paths:
        p = os.path.abspath(p)
        if p.endswith('.nib') and os.path.exists(p):
            out.append(p); continue
        if not os.path.isdir(p):
            print('warning: %s is not a nib or a directory' % p, file=sys.stderr); continue
        for root, dirs, files in os.walk(p):
            for d in list(dirs):
                if d.endswith('.nib'):
                    out.append(os.path.join(root, d)); dirs.remove(d)  # don't descend into nib bundles
            out += [os.path.join(root, f) for f in files if f.endswith('.nib')]
    return sorted(set(out))


def main():
    ap = argparse.ArgumentParser(description='Convert compiled .nib files into .xib documents.')
    ap.add_argument('paths', nargs='*', default=['.'], help='.nib files/bundles, or directories to search (default: .)')
    ap.add_argument('-o', '--output-dir', help='write .xib files here instead of next to each .nib')
    ap.add_argument('-f', '--force', action='store_true', help='overwrite existing .xib files')
    ap.add_argument('--binary', help="app executable used to guess File's Owner classes "
                                     '(default: found automatically when the nib is inside an .app bundle)')
    ap.add_argument('--no-owner', action='store_true', help="don't guess File's Owner classes")
    ap.add_argument('--fonts', action='append', default=[], metavar='DIR',
                    help='extra directory of .ttf/.otf files used to look up font family names')
    ap.add_argument('--verify', action='store_true',
                    help='recompile each iOS xib with ibtool and compare it with the original nib')
    args = ap.parse_args()

    if not shutil.which('ibtool'):
        sys.exit('error: ibtool not found (install Xcode and run xcode-select)')
    nibs = find_nibs(args.paths)
    if not nibs: sys.exit('no .nib files found')

    class_cache = {}
    ok = failed = skipped = 0
    for nib in nibs:
        name = os.path.basename(nib)[:-4]
        out_dir = args.output_dir or os.path.dirname(nib)
        os.makedirs(out_dir, exist_ok=True)
        xib = os.path.join(out_dir, name + '.xib')
        if os.path.exists(xib) and not args.force:
            print('%s: skipped (%s exists; use --force to overwrite)' % (name, xib)); skipped += 1; continue
        try:
            kind, data = identify(nib)
            if kind.startswith('unsupported'):
                print('%s: %s' % (name, kind)); skipped += 1; continue
            notes = []
            if kind == 'cocoa':
                convert_cocoa_keyed(data, xib, notes)
                info = 'macOS'
            else:
                n = Nib(data, name)
                n.fonts = font_families([os.path.dirname(nib)] + args.fonts)
                owner, why = None, ''
                if not args.no_owner:
                    binary = args.binary or find_app_binary(nib)
                    if binary:
                        if binary not in class_cache: class_cache[binary] = load_objc_classes(binary)
                        owner, why = infer_owner(n, class_cache[binary], name)
                ipad = name.endswith('~ipad')
                open(xib, 'w', encoding='utf-8').write(n.convert(owner_class=owner, ipad=ipad))
                info = 'iOS'
                if owner: info += ", File's Owner = %s" % owner
                elif why and not args.no_owner and why != 'no owner connections': info += ", File's Owner unknown (%s)" % why
                if n.unhandled: notes.append('not converted: ' + ', '.join(sorted(n.unhandled)))
                if args.verify:
                    diffs = verify_ios(data, xib, ipad)
                    info += ', verified' if not diffs else ', %d differences after recompiling' % len(diffs)
                    notes += diffs
            print('%s: %s' % (name, info))
            for note in notes: print('    ' + note)
            ok += 1
        except Exception as e:
            print('%s: FAILED: %s' % (name, e)); failed += 1
    print('\n%d converted, %d skipped, %d failed' % (ok, skipped, failed))
    sys.exit(1 if failed else 0)


if __name__ == '__main__':
    main()
