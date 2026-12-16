"""Shared human-only recovery display, independent of the legacy wallet window.

Tk is loaded only when the protected human presentation opens the dialog.
"""


def open_secret_dialog(root, secret, address, private_closers, *, private_key=False):
    """Human-only reveal/copy surface; no secrets in logs, status or agent APIs."""
    import tkinter as tk
    from tkinter import ttk

    phrase = not private_key and ' ' in secret.strip()
    label = 'Recovery phrase' if phrase else 'Private key'
    dialog = tk.Toplevel(root)
    dialog.title('View ' + label.lower())
    dialog.geometry('620x390')
    dialog.minsize(420, 320)
    dialog.transient(root)
    dialog.grab_set()
    dialog.columnconfigure(0, weight=1)
    dialog.rowconfigure(2, weight=1)
    ttk.Label(dialog, text=label, font=('TkDefaultFont', 16, 'bold'), padding=12).grid(row=0, column=0, sticky='w')
    ttk.Label(dialog, text=address, wraplength=380, padding=(12, 0)).grid(row=1, column=0, sticky='w')
    box = tk.Text(dialog, height=4, width=1, wrap='word', exportselection=False, padx=12, pady=12)
    box.grid(row=2, column=0, sticky='nsew', padx=12, pady=12)
    value = [secret]
    copied = [None]
    revealed = [False]
    closed = [False]
    clipboard_timer = [None]
    info = tk.StringVar(value='Keep this private. Copying exposes it to other clipboard applications.')
    ttk.Label(dialog, textvariable=info, wraplength=380, padding=12).grid(row=3, column=0, sticky='w')
    buttons = ttk.Frame(dialog, padding=12)
    buttons.grid(row=4, column=0, sticky='ew')

    def paint():
        box.configure(state='normal')
        box.delete('1.0', 'end')
        box.insert('1.0', value[0] if revealed[0] else (' '.join('xxxx' for _ in value[0].split()) if phrase else 'x' * 48))
        box.configure(state='disabled')

    def clear_clipboard():
        if copied[0] is not None:
            try:
                # Do not erase clipboard contents the human replaced elsewhere.
                if root.clipboard_get() == copied[0]:
                    root.clipboard_clear()
            except tk.TclError:
                pass
            copied[0] = None
        clipboard_timer[0] = None

    def copy():
        try:
            root.clipboard_clear()
            root.clipboard_append(value[0])
            copied[0] = value[0]
            if clipboard_timer[0] is not None:
                root.after_cancel(clipboard_timer[0])
            clipboard_timer[0] = root.after(30000, clear_clipboard)
            info.set('Copied. Cleared after 30 seconds or when closed, if unchanged.')
        except tk.TclError:
            info.set('Clipboard unavailable. Nothing was copied.')

    def toggle():
        revealed[0] = not revealed[0]
        reveal.configure(text='Hide' if revealed[0] else 'Show')
        paint()

    def close():
        if closed[0]:
            return
        closed[0] = True
        copy_timer = clipboard_timer[0]
        clear_clipboard()
        for timer in (copy_timer, expiry):
            if timer is not None:
                root.after_cancel(timer)
        value[0] = ''
        box.configure(state='normal')
        box.delete('1.0', 'end')
        if close in private_closers:
            private_closers.remove(close)
        dialog.destroy()

    reveal = ttk.Button(buttons, text='Show', command=toggle)
    reveal.pack(side='left')
    ttk.Button(buttons, text='Copy ' + label.lower(), command=copy).pack(side='left', padx=8)
    ttk.Button(buttons, text='Close', command=close).pack(side='right')
    for event in ('<<Copy>>', '<Control-c>', '<Command-c>'):
        box.bind(event, lambda _event: 'break')
    dialog.bind('<Escape>', lambda _event: close())
    dialog.protocol('WM_DELETE_WINDOW', close)
    private_closers.append(close)
    expiry = root.after(60000, close)
    paint()
    reveal.focus_set()
    return dialog
