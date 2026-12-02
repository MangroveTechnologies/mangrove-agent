"""Opt-in native Tk geometry regression; synthetic data and no custody connection.

Run with MANGROVE_NATIVE_UI_TEST=1 using a Python with Tk and custody dependencies.
"""
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace


@unittest.skipUnless(os.environ.get('MANGROVE_NATIVE_UI_TEST') == '1', 'Native desktop check is opt-in')
class ApprovalLayoutTests(unittest.TestCase):
    def test_controls_fit_all_tabs_at_supported_sizes(self):
        import tkinter as tk
        from tkinter import ttk
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
        from src.custody.approval_ui import open_screen
        root = tk.Tk()
        original_factory = tk.Tk
        tk.Tk = lambda: root
        controller = SimpleNamespace(require_role=lambda: None, desktop_remote=True,
            list_wallets=lambda: [], spending=SimpleNamespace(list_requests=lambda: []),
            audit_poll=lambda: {'counts': {}}, list_escrow_requests=lambda: [])

        def children(widget):
            for child in widget.winfo_children():
                yield child
                yield from children(child)

        def check():
            root.deiconify()
            root.update_idletasks()
            notebook = next(w for w in children(root) if isinstance(w, ttk.Notebook))
            for label in (w for w in children(root) if isinstance(w, ttk.Label) and w.cget('textvariable')):
                root.setvar(str(label.cget('textvariable')), 'An approved change still needs synchronization. Its previous limit remains active; use Retry original synchronization.')
            for size in ['760x540', '960x680', '1100x800']:
                root.geometry(size)
                for tab in notebook.tabs():
                    notebook.select(tab)
                    root.update_idletasks()
                    frame = root.nametowidget(tab)
                    for box in (w for w in children(frame) if isinstance(w, tk.Text)):
                        box.configure(state='normal')
                        box.delete('1.0', 'end')
                        box.insert('1.0', '\n'.join('Synthetic review line ' + str(i) for i in range(100)))
                        box.configure(state='disabled')
                        root.update_idletasks()
                        box.yview_moveto(1)
                        self.assertAlmostEqual(box.yview()[1], 1.0)
                    for button in (w for w in children(frame) if isinstance(w, ttk.Button)):
                        x, y = button.winfo_rootx(), button.winfo_rooty()
                        assert button.winfo_height() >= button.winfo_reqheight(), (size,button.cget('text'),'height')
                        assert x >= root.winfo_rootx() and x+button.winfo_width() <= root.winfo_rootx()+root.winfo_width(), (size,button.cget('text'),'width')
                        assert y+button.winfo_height() <= root.winfo_rooty()+root.winfo_height(), (size,button.cget('text'),'bottom')
                print('All tab buttons fit:',size,flush=True)
            root.destroy()
        root.mainloop=check
        try:
            open_screen(controller)
        finally:
            tk.Tk = original_factory
            try:
                root.destroy()
            except tk.TclError:
                pass


if __name__ == '__main__':
    unittest.main()
