"""Synthetic slow-custody tests. No sockets, real wallets or secrets are used."""
import os
import time
import threading
import unittest
from src.custody.wallet_picker import WalletPicker
from unittest.mock import patch

from test_approval_layout import SyntheticGuide


@unittest.skipUnless(os.environ.get('MANGROVE_NATIVE_UI_TEST') == '1', 'Opt-in native test')
class ResponsivenessTests(unittest.TestCase):
    def run_scenario(self, operation=None, hide=False):
        import tkinter as tk
        from tkinter import ttk
        from src.custody import approval_ui
        root = tk.Tk()
        controller = SyntheticGuide()
        controller.wallet.backup_confirmed_at = None
        started, finished = threading.Event(), threading.Event()
        audit_finished = threading.Event()
        ticks, work_times, shown = [], [], []
        def slow_audit():
            time.sleep(1.2)
            audit_finished.set()
            return {'counts': {}}
        controller.audit_poll = slow_audit
        def slow_result(*_args):
            work_times.append(time.monotonic())
            started.set()
            time.sleep(.7)
            finished.set()
            work_times.append(time.monotonic())
            return 'synthetic backup only' if operation == 'backup' else controller.wallet.address
        controller.create_wallet = slow_result
        controller.import_wallet = slow_result
        controller.backup_secret = slow_result
        controller.confirm_backup = slow_result
        def children(widget):
            for child in widget.winfo_children():
                yield child
                yield from children(child)
        def pump(condition, timeout=3):
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                root.update()
                if condition():
                    return
                time.sleep(.005)
            self.fail('Synthetic UI did not reach expected state')
        def button(text):
            return next(w for w in children(root) if isinstance(w, ttk.Button)
                        and w.winfo_ismapped() and w.cget('text') == text)
        def tick():
            ticks.append(time.monotonic())
            root.after(20, tick)
        def check():
            pump(lambda: any(isinstance(w, WalletPicker) and w.get() for w in children(root)))
            self.assertFalse(audit_finished.is_set(), 'Wallet must display before slow history status returns')
            if operation is None:
                return
            button('Wallet & limits').invoke()
            root.update()
            button('Manage wallets').invoke()
            root.update()
            root.after(20, tick)
            if operation == 'import':
                button('Import wallet').invoke()
                dialog = next(w for w in root.winfo_children() if isinstance(w, tk.Toplevel))
                entry = next(w for w in children(dialog) if isinstance(w, ttk.Entry))
                entry.insert(0, 'synthetic non-secret fixture')
                next(w for w in children(dialog) if isinstance(w, ttk.Checkbutton)).invoke()
                next(w for w in children(dialog) if isinstance(w, ttk.Button) and w.cget('text') == 'Import wallet').invoke()
            else:
                button({'create':'Create wallet', 'backup':'View recovery phrase', 'confirm':'Confirm backup'}[operation]).invoke()
            pump(started.is_set)
            self.assertTrue(button('Create wallet').instate(['disabled']))
            button('Create wallet').invoke()  # Disabled controls cannot queue a duplicate.
            if hide:
                root.tk.call(root.protocol('WM_DELETE_WINDOW'))
                root.deiconify()
            pump(finished.is_set)
            pump(lambda: not button('Create wallet').instate(['disabled']))
            self.assertEqual(len(work_times), 2, 'Exactly one authorized synthetic operation must run')
            during = [t for t in ticks if work_times[0] <= t <= work_times[-1]]
            self.assertGreater(len(during), 5, 'UI must continue processing events during custody wait')
            gaps = [b-a for a,b in zip(during, during[1:])]
            self.assertLess(max(gaps), .2)
            print(operation, 'max UI interval ms:', round(max(gaps)*1000, 1), flush=True)
            if operation == 'backup':
                self.assertEqual(len(shown), 0 if hide else 1)
        root.mainloop = check
        try:
            with patch.object(tk, 'Tk', return_value=root), patch('tkinter.messagebox.askyesno', return_value=True), patch.object(approval_ui, 'open_secret_dialog', side_effect=lambda *_args, **_kw: shown.append(True)):
                approval_ui.open_screen(controller)
        finally:
            root.destroy()
            audit_finished.wait(2)

    def test_wallet_display_does_not_wait_for_history(self):
        self.run_scenario()

    def test_create_import_backup_confirmation_remain_responsive(self):
        for operation in ('create', 'import', 'backup', 'confirm'):
            with self.subTest(operation=operation):
                self.run_scenario(operation)

    def test_private_result_is_discarded_after_hide_and_reopen(self):
        self.run_scenario('backup', hide=True)
