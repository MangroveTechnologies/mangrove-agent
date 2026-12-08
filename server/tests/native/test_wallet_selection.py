"""Synthetic global wallet selection and private import presentation checks."""
import os
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from test_approval_layout import SyntheticGuide


@unittest.skipUnless(os.environ.get('MANGROVE_NATIVE_UI_TEST') == '1', 'Opt-in native test')
class WalletSelectionTests(unittest.TestCase):
    def test_selection_is_global_and_import_stays_private(self):
        import tkinter as tk
        from tkinter import ttk
        from src.custody import approval_ui
        from src.custody.theme import PALETTE
        from src.custody.wallet_picker import WalletPicker
        root = tk.Tk()
        controller = SyntheticGuide()
        controller.snapshot['wallet_selection'] = {'state': 'setup_required', 'reason': 'permission_required', 'wallet': controller.wallet.address, 'token': 'first'}
        controller.open_claude = lambda token, wallet: controller.calls.append(('launch', token, wallet))
        def retry(token):
            self.assertEqual(token, controller.snapshot['wallet_selection']['token'])
            controller.snapshot['wallet_selection'].update(state='switching', token='retry')
            return controller.guided_status()
        controller.guided_selection_retry = retry
        second = SimpleNamespace(address='0x' + 'ab' * 20, chain='evm', network='testnet', backup_confirmed_at='synthetic')
        controller.list_wallets = lambda: [controller.wallet, second]
        refuse = [False]
        def select(address):
            controller.calls.append(('select', address))
            if refuse[0]:
                raise ValueError('Synthetic selection refusal')
            controller.snapshot.update(selected_wallet=address.lower(), plan=None, balance=None)
            controller.snapshot['allocation'] = {'accounting_state': 'wallet_mismatch', 'actual_spent_micro_usd': None}
            controller.snapshot['wallet_selection'] = {'state': 'switching', 'wallet': address.lower(), 'token': 'second'}
            return controller.guided_status()
        controller.guided_select = select
        def children(widget):
            for child in widget.winfo_children():
                yield child
                yield from children(child)
        def pump(condition):
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                root.update()
                if condition():
                    return
                time.sleep(.01)
            self.fail('UI did not reach expected state: ' + repr((controller.calls, controller.snapshot['selected_wallet'],
                [(w.get(), w.state()) for w in children(root) if isinstance(w, WalletPicker)])))
        def button(text):
            return next(w for w in children(root) if isinstance(w, ttk.Button)
                        and w.winfo_ismapped() and w.cget('text') == text)
        def picker():
            return next(w for w in children(root) if isinstance(w, WalletPicker) and w.winfo_ismapped())
        def capture(window, name):
            destination = os.environ.get('MANGROVE_UI_ARTIFACT_DIR')
            if destination:
                from own_view_render import capture_root
                Path(destination).mkdir(parents=True, exist_ok=True)
                window.title('Synthetic wallet UI test - ' + name)
                root.update_idletasks()
                capture_root(window, Path(destination) / (name + '.png'))
        def choose(index):
            p = picker()
            p.open()
            root.update()
            popup = p.popup
            self.assertIsNotNone(popup)
            tree = next(w for w in children(popup) if isinstance(w, ttk.Treeview))
            self.assertEqual(len(tree.get_children()), 2)
            tree.selection_set(str(index))
            tree.focus(str(index))
            tree.focus_force()
            root.update()
            capture(popup, 'wallet-selector-open')
            tree.event_generate('<Return>')
            root.update()
        def check():
            root.focus_force()
            pump(lambda: any(isinstance(w, WalletPicker) and w.winfo_ismapped()
                            and controller.wallet.address in w.get() for w in children(root)))
            capture(root, 'overview-wallet-selector')
            self.assertTrue(button('Open Claude').instate(['disabled']))
            choose(1)
            pump(lambda: second.address in picker().get() and not picker().instate(['disabled']))
            self.assertEqual(controller.snapshot['selected_wallet'], second.address)
            self.assertIsNone(controller.snapshot['balance'], 'Old wallet balance must not follow selection')
            displayed = [str(root.getvar(w.cget('textvariable'))) for w in children(root)
                         if isinstance(w, ttk.Label) and w.winfo_ismapped() and w.cget('textvariable')]
            self.assertEqual(displayed.count('Not checked'), 2)
            self.assertIn('Select Refresh balance to check', displayed)
            self.assertFalse(any('Needs attention' in value for value in displayed))
            capture(root, 'wallet-switched-not-checked')
            self.assertTrue(button('Open Claude').instate(['disabled']))
            capture(root, 'wallet-switching')
            controller.snapshot['wallet_selection']['state'] = 'sync_failed'
            pump(lambda: any(isinstance(w, ttk.Button) and w.winfo_ismapped() and w.cget('text') == 'Retry wallet sync' for w in children(root)))
            self.assertTrue(button('Open Claude').instate(['disabled']))
            capture(root, 'wallet-sync-retry')
            button('Retry wallet sync').invoke()
            pump(lambda: not picker().instate(['disabled']))
            controller.snapshot['wallet_selection']['state'] = 'ready'
            pump(lambda: not button('Open Claude').instate(['disabled']))
            capture(root, 'wallet-ready-for-claude')
            button('Open Claude').invoke()
            pump(lambda: ('launch', 'retry', second.address) in controller.calls and not button('Open Claude').instate(['disabled']))
            button('Wallet & limits').invoke()
            root.update()
            self.assertIn(second.address, picker().get())
            button('Continue to allowance').invoke()
            pump(lambda: any(isinstance(w, ttk.Button) and w.winfo_ismapped()
                            and w.cget('text') == 'Add funds to escrow' for w in children(root)))
            self.assertEqual(controller.calls[-1], ('select', second.address))
            button('Wallet overview').invoke()
            root.update()
            self.assertIn(second.address, picker().get())
            refuse[0] = True
            choose(0)
            pump(lambda: not picker().instate(['disabled']))
            self.assertIn(second.address, picker().get(), 'Failed selection must restore custody selection')
            self.assertEqual(controller.snapshot['selected_wallet'], second.address)
            button('Wallet & limits').invoke()
            root.update()
            button('Manage wallets').invoke()
            root.update()
            button('Import wallet').invoke()
            root.update()
            dialog = next(w for w in root.winfo_children() if isinstance(w, tk.Toplevel))
            entry = next(w for w in children(dialog) if isinstance(w, ttk.Entry))
            checkbox = next(w for w in children(dialog) if isinstance(w, ttk.Checkbutton))
            submit = next(w for w in children(dialog) if isinstance(w, ttk.Button) and w.cget('text') == 'Import wallet')
            self.assertEqual(entry.cget('show'), '*')
            self.assertTrue(submit.instate(['disabled']))
            checkbox.state(['active'])
            style = ttk.Style(root)
            self.assertEqual(style.lookup('TCheckbutton', 'background', ['active']), PALETTE['bg'])
            self.assertEqual(style.lookup('TCheckbutton', 'foreground', ['active']), PALETTE['ink'])
            capture(dialog, 'import-hover')
            entry.insert(0, 'synthetic non-secret fixture')
            checkbox.invoke()
            self.assertFalse(submit.instate(['disabled']))
            capture(dialog, 'import-ready')
            button('Cancel').invoke()
            self.assertFalse(dialog.winfo_exists())
            self.assertFalse(any(call[0] in {'approve_permission', 'approve_funding', 'plan'} for call in controller.calls))
        root.mainloop = check
        try:
            with patch.object(tk, 'Tk', return_value=root), patch('tkinter.messagebox.showerror'), patch('tkinter.messagebox.showinfo'):
                approval_ui.open_screen(controller)
        finally:
            root.destroy()
