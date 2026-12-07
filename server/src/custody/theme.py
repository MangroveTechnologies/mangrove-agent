"""Local desktop design tokens; no changes to custody or approval behavior."""
from tkinter import ttk, PhotoImage
import base64
import struct
import zlib

PALETTE = dict(bg='#141b20', surface='#1c252b', ink='#edf4f5', muted='#a7b8bf',
               line='#35434b', accent='#80d7cf', on_accent='#112a2b',
               selected='#233c3d', warning='#efc581', warning_bg='#352c20')


def install(root):
    """Use portable ttk elements so macOS does not override product colors."""
    c = PALETTE
    style = ttk.Style(root)
    style.theme_use('clam')
    root.configure(background=c['bg'])
    root.option_add('*Text.font', ('Helvetica', 12))
    root.option_add('*Text.background', c['surface'])
    root.option_add('*Text.foreground', c['ink'])
    root.option_add('*Text.insertBackground', c['ink'])
    style.configure('.', background=c['bg'], foreground=c['ink'], font=('Helvetica', 12))
    style.configure('TFrame', background=c['bg'])
    style.configure('TLabel', background=c['bg'], foreground=c['ink'], borderwidth=0, relief='flat')
    style.configure('Surface.TFrame', background=c['surface'], borderwidth=0, relief='flat')
    style.configure('Muted.TLabel', foreground=c['muted'])
    style.configure('Title.TLabel', font=('Helvetica', 22, 'bold'))
    style.configure('Card.TFrame', background=c['bg'], bordercolor=c['line'], relief='solid', borderwidth=1)
    style.configure('Card.TLabel', background=c['surface'], foreground=c['ink'])
    style.configure('CardMuted.TLabel', background=c['surface'], foreground=c['muted'], font=('Helvetica', 11))
    style.configure('CardTitle.TLabel', background=c['surface'], foreground=c['ink'], font=('Helvetica', 14, 'bold'))
    style.configure('Metric.TLabel', background=c['surface'], font=('Helvetica', 22, 'bold'))
    style.configure('Warning.TFrame', background=c['warning_bg'])
    style.configure('Warning.TLabel', background=c['warning_bg'], foreground=c['warning'])
    style.configure('TButton', background=c['surface'], foreground=c['ink'], bordercolor=c['line'],
                    lightcolor=c['surface'], darkcolor=c['surface'], borderwidth=1, padding=(14, 9), relief='flat')
    style.map('TButton', background=[('disabled', c['bg']), ('active', c['selected'])],
              foreground=[('disabled', '#798a92')], bordercolor=[('focus', c['accent'])])
    style.configure('Primary.TButton', background=c['accent'], foreground=c['on_accent'], bordercolor=c['accent'])
    style.map('Primary.TButton', background=[('disabled', c['line']), ('active', '#a6e8e2')],
              foreground=[('disabled', c['muted']), ('active', c['on_accent'])])
    style.configure('Nav.TButton', background=c['bg'], borderwidth=0, padding=(12, 9))
    style.configure('Selected.Nav.TButton', background=c['selected'], foreground=c['accent'])
    style.map('Selected.Nav.TButton', background=[('active', c['selected'])])
    style.configure('Link.TButton', background=c['bg'], foreground=c['accent'], borderwidth=0, padding=(0, 6))
    style.configure('TEntry', fieldbackground=c['surface'], foreground=c['ink'], insertcolor=c['ink'],
                    bordercolor=c['line'], padding=10)
    style.configure('TCombobox', fieldbackground=c['surface'], background=c['surface'], foreground=c['ink'],
                    arrowcolor=c['accent'], bordercolor=c['line'], padding=8)
    style.map('TCombobox', fieldbackground=[('readonly', c['surface'])], foreground=[('readonly', c['ink'])])
    style.configure('TNotebook', background=c['bg'], borderwidth=0)
    style.layout('WalletShell.TNotebook.Tab', [])
    style.configure('TLabelframe', background=c['surface'], bordercolor=c['line'], borderwidth=1)
    style.configure('TLabelframe.Label', background=c['surface'], foreground=c['muted'])
    style.configure('Treeview', background=c['surface'], fieldbackground=c['surface'], foreground=c['ink'], rowheight=36, borderwidth=0)
    style.configure('Treeview.Heading', background=c['bg'], foreground=c['muted'], relief='flat', padding=8)
    style.map('Treeview', background=[('selected', c['selected'])], foreground=[('selected', c['accent'])])
    style.configure('Vertical.TScrollbar', background=c['line'], troughcolor=c['bg'], borderwidth=0, arrowsize=10)
    style.configure('TRadiobutton', background=c['bg'], foreground=c['ink'], padding=(0, 6))
    style.map('TRadiobutton', background=[('active', c['bg'])], indicatorbackground=[('selected', c['accent'])])
    style.configure('TCheckbutton', background=c['bg'], foreground=c['ink'], padding=6)
    style.map('TCheckbutton', background=[('active', c['bg']), ('disabled', c['bg'])],
              foreground=[('disabled', c['muted']), ('active', c['ink'])],
              indicatorbackground=[('selected', c['accent']), ('active', c['surface']), ('!selected', c['surface'])],
              indicatorforeground=[('selected', c['on_accent'])])
    style.configure('TSeparator', background=c['line'])
    rounded_elements(root, style)
    return style


def rounded_image(root, fill, outline=None, radius=9):
    """Small antialiased RGBA tile stretched by ttk's nine-slice image element."""
    size = radius * 2 + 8
    rgb = tuple(int(fill[i:i+2], 16) for i in (1, 3, 5))
    edge = tuple(int(outline[i:i+2], 16) for i in (1, 3, 5)) if outline else rgb
    def inside(x, y, inset):
        r = radius - inset
        cx = min(max(x, radius), size - radius)
        cy = min(max(y, radius), size - radius)
        return inset <= x <= size-inset and inset <= y <= size-inset and (x-cx)**2+(y-cy)**2 <= r*r
    raw = bytearray()
    for y in range(size):
        raw.append(0)
        for x in range(size):
            samples = []
            for sy in range(4):
                for sx in range(4):
                    px, py = x+(sx+.5)/4, y+(sy+.5)/4
                    if inside(px, py, 0):
                        samples.append(rgb if inside(px, py, 1) else edge)
            n = len(samples)
            raw.extend([*(round(sum(c[i] for c in samples)/n) if n else 0 for i in range(3)), round(n*255/16)])
    def chunk(kind, data):
        return struct.pack('!I',len(data))+kind+data+struct.pack('!I',zlib.crc32(kind+data)&0xffffffff)
    png=b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('!2I5B',size,size,8,6,0,0,0))+chunk(b'IDAT',zlib.compress(bytes(raw)))+chunk(b'IEND',b'')
    return PhotoImage(master=root, data=base64.b64encode(png).decode('ascii'))


def rounded_elements(root, style):
    c = PALETTE
    images = []
    tiles = {}
    def tile(fill, border=None):
        key = (fill, border)
        if key not in tiles:
            tiles[key] = rounded_image(root, fill, border)
            images.append(tiles[key])
        return tiles[key]
    def element(name, fill, border=None, interactive=False):
        normal=tile(fill,border)
        states=[]
        if interactive:
            disabled=tile(c['bg'],c['line'])
            focused=tile(fill,c['accent'])
            hover=tile(c['selected'] if fill!=c['accent'] else '#a6e8e2',c['accent'])
            states=[('disabled',disabled),('focus',focused),('active',hover)]
        style.element_create(name,'image',normal,*states,border=9,sticky='nsew')
    for name,fill,border in [('TButton',c['surface'],c['line']),('Primary.TButton',c['accent'],c['accent']),
                             ('Nav.TButton',c['surface'],c['line']),('Selected.Nav.TButton',c['selected'],None),
                             ('Link.TButton',c['bg'],None),('CardHelp.TButton',c['surface'],None),('Action.TButton',c['surface'],c['line']),
                             ('WalletPicker.TButton',c['surface'],c['line'])]:
        element_name='Mangrove.'+name
        element(element_name,fill,border,True)
        # The image owns state colors; the rectangular widget background must
        # remain the page color, including focus/hover/disabled states.
        style.configure(name, background=c['bg'], padding=(10, 3))
        style.map(name, background=[])
        style.layout(name,[(element_name,{'sticky':'nsew','children':[('Button.padding',{'sticky':'nsew','children':[('Button.label',{'sticky':'nsew'})]})]})])
    style.configure('CardHelp.TButton', background=c['surface'], foreground=c['accent'], padding=(4, 3))
    element('Mangrove.card',c['surface'],c['line'])
    style.layout('Card.TFrame',[('Mangrove.card',{'sticky':'nsew'})])
    # The native clam Notebook.client and Treeview.field draw bright square
    # borders on macOS even with borderwidth=0. Replace those outer elements.
    element('Mangrove.shell',c['bg'])
    style.layout('WalletShell.TNotebook',[('Mangrove.shell',{'sticky':'nsew'})])
    style.layout('Treeview',[('Mangrove.card',{'sticky':'nsew','children':[('Treeview.padding',{'sticky':'nsew','children':[('Treeview.treearea',{'sticky':'nsew'})]})]})])
    style.configure('Action.TButton',anchor='w',padding=(12,6))
    style.configure('WalletPicker.TButton',anchor='w',padding=(14,10))
    style.layout('WalletPicker.TButton', [('Mangrove.WalletPicker.TButton', {'sticky':'nsew', 'children':[
        ('Button.padding', {'sticky':'nsew', 'children':[
            ('Combobox.downarrow', {'side':'right', 'sticky':'e'}),
            ('Button.label', {'side':'left', 'sticky':'w'})]})]})])
    style.configure('WalletPicker.TButton', arrowcolor=c['accent'], arrowsize=16)
    # Keep the native field element: Tk uses it to render editable/readonly
    # text. Replacing it with an image produces a blank field on macOS.
    for name in ('TEntry', 'TCombobox'):
        style.configure(name, lightcolor=c['surface'], darkcolor=c['surface'],
                        bordercolor=c['line'], padding=7)
    root._mangrove_theme_images=images
