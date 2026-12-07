"""Public wallet picker with consistent desktop colors and keyboard navigation."""
import tkinter as tk
from tkinter import ttk


class WalletPicker(ttk.Button):
    def __init__(self, master, *, textvariable, **kwargs):
        self.choice = textvariable
        self.options = ()
        self.popup = None
        super().__init__(master, textvariable=textvariable, style='WalletPicker.TButton',
                         command=self.open, **kwargs)
        self.bind('<Down>', lambda event: self.open())
        self.bind('<Unmap>', lambda event: self.close())

    def configure(self, cnf=None, **kwargs):
        if 'values' in kwargs:
            values = tuple(kwargs.pop('values'))
            if values != self.options:
                self.options = values
                self.close()
        if kwargs.get('state') == 'readonly':
            kwargs['state'] = 'normal'
        if kwargs.get('state') == 'disabled':
            self.close()
        return super().configure(cnf, **kwargs)

    config = configure

    def cget(self, key):
        return self.options if key == 'values' else super().cget(key)

    def get(self):
        return self.choice.get()

    def close(self):
        popup, self.popup = self.popup, None
        if popup is not None:
            try:
                popup.grab_release()
                popup.destroy()
            except tk.TclError:
                pass

    def open(self):
        if self.instate(['disabled']) or not self.options:
            return 'break'
        if self.popup is not None:
            self.close()
            return 'break'
        popup = self.popup = tk.Toplevel(self)
        popup.withdraw()
        popup.overrideredirect(True)
        popup.transient(self.winfo_toplevel())
        frame = ttk.Frame(popup, style='Card.TFrame', padding=10)
        frame.pack(fill='both', expand=True)
        ttk.Label(frame, text='Select wallet', style='CardTitle.TLabel').pack(anchor='w', pady=(0, 8))
        tree = ttk.Treeview(frame, columns=('address', 'network', 'backup'),
                           show='headings', selectmode='browse', height=min(6, len(self.options)))
        for key, label, width in [('address', 'Wallet address', 440), ('network', 'Network', 95),
                                  ('backup', 'Backup', 100)]:
            tree.heading(key, text=label)
            tree.column(key, width=width, minwidth=width, stretch=key == 'address')
        tree.pack(side='left', fill='both', expand=True)
        if len(self.options) > 6:
            scroll = ttk.Scrollbar(frame, orient='vertical', command=tree.yview)
            scroll.pack(side='right', fill='y')
            tree.configure(yscrollcommand=scroll.set)
        for index, label in enumerate(self.options):
            parts = label.split(' - ')
            tree.insert('', 'end', iid=str(index), values=(parts[0], parts[1],
                         'Required' if len(parts) > 2 else 'Confirmed'))
        selected = self.options.index(self.get()) if self.get() in self.options else 0
        tree.selection_set(str(selected))
        tree.focus(str(selected))
        tree.see(str(selected))

        def accept(event=None):
            selection = tree.selection()
            if selection:
                value = self.options[int(selection[0])]
                self.close()
                self.focus_set()
                self.choice.set(value)
                self.event_generate('<<WalletSelected>>')
            return 'break'

        def click(event):
            row = tree.identify_row(event.y)
            if row:
                tree.selection_set(row)
                return accept()

        tree.bind('<ButtonRelease-1>', click)
        tree.bind('<Return>', accept)
        tree.bind('<space>', accept)
        popup.bind('<Escape>', lambda event: (self.close(), self.focus_set()))
        popup.bind('<FocusOut>', lambda event: popup.after_idle(
            lambda: self.close() if self.popup is popup and popup.focus_displayof() is None else None))

        def outside(event):
            if not (popup.winfo_rootx() <= event.x_root < popup.winfo_rootx() + popup.winfo_width()
                    and popup.winfo_rooty() <= event.y_root < popup.winfo_rooty() + popup.winfo_height()):
                self.close()
        popup.bind('<ButtonPress-1>', outside)
        popup.update_idletasks()
        width = min(max(680, self.winfo_width()), self.winfo_screenwidth())
        height = popup.winfo_reqheight()
        x = max(0, min(self.winfo_rootx(), self.winfo_screenwidth() - width))
        y = self.winfo_rooty() + self.winfo_height() + 4
        if y + height > self.winfo_screenheight():
            y = max(0, self.winfo_rooty() - height - 4)
        popup.geometry(f'{width}x{height}+{x}+{y}')
        popup.deiconify()
        popup.grab_set()
        tree.focus_set()
        return 'break'
