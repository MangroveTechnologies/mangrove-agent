"""Local desktop design tokens; no changes to custody or approval behavior."""
from tkinter import ttk

PALETTE = dict(bg='#141b20', surface='#1c252b', ink='#edf4f5', muted='#a7b8bf',
               line='#35434b', accent='#80d7cf', on_accent='#112a2b',
               selected='#233c3d', warning='#efc581', warning_bg='#352c20')


def install(root):
    """Use portable ttk elements so macOS does not override product colors."""
    c = PALETTE
    style = ttk.Style(root)
    style.theme_use('clam')
    root.configure(background=c['bg'])
    root.option_add('*Font', ('Helvetica', 12))
    root.option_add('*Text.background', c['surface'])
    root.option_add('*Text.foreground', c['ink'])
    root.option_add('*Text.insertBackground', c['ink'])
    style.configure('.', background=c['bg'], foreground=c['ink'], font=('Helvetica', 12))
    style.configure('TFrame', background=c['bg'])
    style.configure('TLabel', background=c['bg'], foreground=c['ink'])
    style.configure('Muted.TLabel', foreground=c['muted'])
    style.configure('Title.TLabel', font=('Helvetica', 22, 'bold'))
    style.configure('Card.TFrame', background=c['surface'], bordercolor=c['line'], relief='solid', borderwidth=1)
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
    style.configure('TSeparator', background=c['line'])
    return style
