"""Real Tk keyboard editing after permission recovery; synthetic wallet only."""
import os
import time
import unittest
from unittest.mock import patch
from test_approval_layout import SyntheticGuide

@unittest.skipUnless(os.environ.get('MANGROVE_NATIVE_UI_TEST') == '1', 'Opt-in native test')
class AllowanceEditingTests(unittest.TestCase):
    def test_allowance_accepts_multiple_keystrokes_without_losing_focus(self):
        import tkinter as tk
        from tkinter import ttk
        from src.custody.approval_ui import open_screen
        root = tk.Tk()
        controller = SyntheticGuide()
        controller.guided_plan(10_000_000, 0)
        controller.snapshot['plan'].update(state='needs_review', error_code='PERMISSION_REVIEW_REQUIRED')
        def recover(identifier):
            controller.snapshot['plan'] = None
            return controller.guided_status()
        controller.guided_retry = recover
        def children(w):
            for child in w.winfo_children():
                yield child
                yield from children(child)
        def button(text):
            return next(w for w in children(root) if isinstance(w, ttk.Button) and w.winfo_ismapped() and w.cget('text') == text)
        def pump(condition):
            end = time.monotonic()+6
            while time.monotonic()<end:
                root.update()
                if condition(): return
                time.sleep(.01)
            self.fail('UI did not reach editable allowance')
        def check():
            root.focus_force()
            pump(lambda: any(isinstance(w, ttk.Button) and w.winfo_ismapped() and w.cget('text') == 'Wallet & limits' for w in children(root)))
            button('Wallet & limits').invoke()
            root.update()
            button('Recover approval history').invoke()
            pump(lambda: any(isinstance(w, ttk.Button) and w.winfo_ismapped() and w.cget('text') == 'Continue to allowance' for w in children(root)))
            button('Continue to allowance').invoke()
            pump(lambda: any(isinstance(w, ttk.Entry) and w.winfo_ismapped() and not w.instate(['disabled']) for w in children(root)))
            entry = next(w for w in children(root) if isinstance(w, ttk.Entry) and w.winfo_ismapped())
            entry.event_generate('<ButtonPress-1>', x=25, y=15)
            entry.event_generate('<ButtonRelease-1>', x=25, y=15)
            root.update()
            self.assertEqual(root.focus_get(), entry)
            entry.selection_range(0, 'end')
            entry.event_generate('<KeyPress-BackSpace>')
            root.update()
            for key in ('1','2','.','5'):
                self.assertEqual(root.focus_get(), entry)
                entry.event_generate('<KeyPress>', keysym=key if key != '.' else 'period')
                root.update()
            self.assertEqual(entry.get(), '12.5')
            unmapped = []
            entry.bind('<Unmap>', lambda event: unmapped.append(True), add='+')
            reads = controller.status_reads
            controller.snapshot['agent_connected'] = False
            pump(lambda: controller.status_reads > reads)
            deadline = time.monotonic() + .4
            while time.monotonic() < deadline:
                root.update()
                time.sleep(.01)
            self.assertEqual(unmapped, [])
            self.assertEqual(root.focus_get(), entry)
            self.assertEqual(entry.get(), '12.5')
            entry.event_generate('<KeyPress>', keysym='0')
            root.update()
            self.assertEqual(entry.get(), '12.50')
            # Reject a replacement total below commitments before any RPC/plan.
            controller.snapshot['allocation'] = {'committed_micro_usd': 8000000}
            reads = controller.status_reads
            pump(lambda: controller.status_reads > reads)
            entry.delete(0, 'end')
            entry.insert(0, '5')
            before = list(controller.calls)
            button('Review spending limit').invoke()
            root.update()
            self.assertEqual(controller.calls, before)
            self.assertTrue(any(isinstance(w, ttk.Label) and w.winfo_ismapped()
                and 'at least 8 USDC' in str(w.cget('text')) for w in children(root)))
            entry.delete(0, 'end')
            entry.insert(0, '10')
            button('Review spending limit').invoke()
            pump(lambda: ('plan', 10000000, 0) in controller.calls)
            self.assertEqual(controller.calls.count(('balance',)), before.count(('balance',)))
            self.assertFalse(any(call[0] == 'approve_permission' for call in controller.calls))

        root.mainloop = check
        try:
            with patch.object(tk, 'Tk', return_value=root):
                open_screen(controller)
        finally:
            try: root.destroy()
            except tk.TclError: pass
