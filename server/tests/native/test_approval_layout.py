"""Opt-in native Tk guided flow/geometry checks with synthetic data only.

Run with MANGROVE_NATIVE_UI_TEST=1 using a Python with Tk. No custody socket,
wallet secret, chain RPC, account change or real approval is used.
"""
import copy
import os
import sys
import time
import unittest
from pathlib import Path
from src.custody.wallet_picker import WalletPicker
from types import SimpleNamespace


class SyntheticGuide:
    desktop_remote = True
    def __init__(self):
        self.calls = []
        self.chain_balance = 50_000_000
        self.status_reads = 0
        self.wallet = SimpleNamespace(address='0x' + '11' * 20, chain='evm', network='testnet', backup_confirmed_at='synthetic')
        self.snapshot = {'selected_wallet': self.wallet.address, 'chain_id': 84532, 'service_origin': 'https://example.com',
                         'limits': {'total_micro_usd': 10_000_000, 'used_micro_usd': 7_000_000,
                                    'remaining_micro_usd': 3_000_000, 'max_payment_micro_usd': 100_000},
                         'balance': {'state': 'verified', 'wallet_micro_usd': 50_000_000,
                                     'escrow_onchain_micro_usd': 2_000_000, 'checked_at': 1},
                         'plan': None, 'pending_requests': [], 'agent_connected': True}
        self.spending = SimpleNamespace(list_requests=lambda: [
            {'approval_id': 'history-permission', 'state': 'active',
             'request': {'wallet_address': self.wallet.address, 'total_limit_micro_usd': 10_000_000}}])
    def require_role(self): pass
    def list_wallets(self): return [self.wallet]
    def list_escrow_requests(self):
        return [{'identifier': 'history-funding', 'state': 'approved', 'request': {'arguments': {
            'wallet_address': self.wallet.address, 'message': {'value': 5_000_000}}}}]
    def audit_poll(self): return {'counts': {}}
    def guided_status(self):
        self.status_reads += 1
        return copy.deepcopy(self.snapshot)
    def guided_retry(self, identifier):
        self.calls.append(('retry', identifier))
        return self.guided_status()
    def guided_select(self, address):
        self.calls.append(('select', address))
        return self.guided_status()
    def guided_balance(self):
        self.calls.append(('balance',))
        self.snapshot['balance']['wallet_micro_usd'] = self.chain_balance
        self.snapshot['balance']['checked_at'] = int(time.time())
        return self.guided_status()
    def guided_plan(self, total, funding):
        self.calls.append(('plan', total, funding))
        self.snapshot['plan'] = {'id': 'synthetic-plan', 'state': 'draft', 'can_cancel': True, 'review_digest': 'synthetic-review',
                                 'approval_id': None, 'deposit_id': None, 'funding_request': None, 'error_code': None,
                                 'summary': {'wallet_address': self.wallet.address, 'chain_id': 84532,
                                             'service_origin': 'https://example.com', 'payee': '0x' + '22' * 20,
                                             'total_limit_micro_usd': total, 'used_micro_usd': 7_000_000,
                                             'remaining_micro_usd': total - 7_000_000, 'max_payment_micro_usd': 100_000,
                                             'funding_micro_usd': funding, 'withdraw_delay_seconds': 86400}}
        return self.guided_status()
    def guided_cancel(self, identifier, revision):
        self.calls.append(('cancel', identifier, revision))
        assert self.snapshot['plan']['state'] == 'draft'
        self.snapshot['plan'] = None
        return self.guided_status()
    def guided_approve(self, identifier, revision):
        self.calls.append(('approve_permission', identifier, revision))
        plan = self.snapshot['plan']
        funding = plan['summary']['funding_micro_usd']
        self.snapshot['limits'].update(total_micro_usd=plan['summary']['total_limit_micro_usd'],
                                       remaining_micro_usd=plan['summary']['remaining_micro_usd'])
        plan['state'] = 'funding_review' if funding else 'ready'
        if funding:
            plan['funding_request'] = {'identifier': 'synthetic-deposit', 'revision': 'synthetic-exact-funding', 'state': 'pending',
                                      'request': {'operation': 'sign_batch_payment', 'arguments': {
                                          'wallet_address': self.wallet.address, 'domain': {'chainId': 84532},
                                          'channel_config': {'receiver': '0x' + '22' * 20},
                                          'message': {'value': funding, 'to': '0x' + '33' * 20, 'validBefore': 2_000_000_000}}}}
        return self.guided_status()
    def approve_escrow_request(self, identifier, revision):
        self.calls.append(('approve_funding', identifier, revision))
        self.snapshot['plan']['state'] = 'funding_submitting'
        self.snapshot['plan']['funding_request']['state'] = 'approved'
        return self.snapshot['plan']['funding_request']


@unittest.skipUnless(os.environ.get('MANGROVE_NATIVE_UI_TEST') == '1', 'Native desktop check is opt-in')
class ApprovalLayoutTests(unittest.TestCase):
    def run_guide(self, funding):
        import tkinter as tk
        from tkinter import messagebox, ttk
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
        from src.custody.approval_ui import open_screen
        root = tk.Tk()
        original_factory, original_ask = tk.Tk, messagebox.askyesno
        tk.Tk = lambda: root
        messagebox.askyesno = lambda *_args, **_kwargs: True
        controller = SyntheticGuide()

        def require_window():
            try:
                exists = root.winfo_exists()
            except tk.TclError:
                exists = False
            if not exists:
                self.fail('Synthetic test window was destroyed before the scenario finished. The test did not complete; no approval result is implied.')

        def children(widget):
            require_window()
            for child in widget.winfo_children():
                yield child
                yield from children(child)

        def visible_buttons():
            return [w for w in children(root) if isinstance(w, ttk.Button) and w.winfo_ismapped()]

        def button(label):
            return next((w for w in visible_buttons() if w.cget('text') == label), None)

        def pump(predicate, timeout=3):
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                # Keep this synthetic fixture visible if macOS hides/minimizes
                # its window while the desktop user switches applications.
                if root.state() != 'normal':
                    root.deiconify()
                root.update()
                if predicate():
                    return
                time.sleep(0.01)
            raise AssertionError('Native guided state did not arrive: ' + str((root.state(), root.winfo_width(), root.winfo_height(), [w.cget('text') for w in visible_buttons()])))

        def confirm_synthetic():
            # Exercise the actual dialog, only against this synthetic controller.
            dialogs = [w for w in root.winfo_children() if isinstance(w, tk.Toplevel)]
            for dialog in dialogs:
                controls = [w for w in children(dialog) if isinstance(w, ttk.Button) and w.winfo_ismapped()]
                cancel = next((w for w in controls if w.cget('text') == 'Cancel'), None)
                approve = next((w for w in controls if w.cget('text').startswith(('Approve', 'Continue'))), None)
                if cancel and approve:
                    for control in (cancel, approve):
                        self.assertLessEqual(control.winfo_rooty() + control.winfo_height(), dialog.winfo_rooty() + dialog.winfo_height())
                    approve.invoke()

        def click(label):
            pump(lambda: button(label) is not None and 'disabled' not in button(label).state())
            root.after(100, confirm_synthetic)
            button(label).invoke()

        def fill(value):
            for control in children(root):
                if isinstance(control, ttk.Radiobutton) and control.winfo_ismapped() and control.cget('text') == 'Add funds':
                    control.invoke()
                    root.update()
                    break
            pump(lambda: any(isinstance(w, ttk.Entry) and w.winfo_class() == 'TEntry' and w.winfo_ismapped() for w in children(root)))
            entry = next(w for w in children(root) if isinstance(w, ttk.Entry) and w.winfo_class() == 'TEntry' and w.winfo_ismapped())
            entry.delete(0, 'end')
            entry.insert(0, value)

        def geometry(stage):
            for size in ['760x540', '960x680', '1100x800']:
                root.geometry(size + '+20+30')
                root.update()
                require_window()
                for box in (w for w in children(root) if isinstance(w, tk.Text) and w.winfo_ismapped()):
                    box.configure(state='normal')
                    box.insert('end', '\n' + '\n'.join('Synthetic review line ' + str(i) for i in range(100)))
                    box.configure(state='disabled')
                    root.update_idletasks()
                    box.yview_moveto(1)
                    root.update_idletasks()
                    box.yview_moveto(1)
                    box.see('end-1c')
                    root.update_idletasks()
                    self.assertIsNotNone(box.bbox('end-2c'), 'Final review text must be reachable')
                for control in visible_buttons():
                    x, y = control.winfo_rootx(), control.winfo_rooty()
                    assert control.winfo_height() >= control.winfo_reqheight(), (stage, size, control.cget('text'), 'height')
                    assert x >= root.winfo_rootx() and x + control.winfo_width() <= root.winfo_rootx() + root.winfo_width(), (stage, size, control.cget('text'), 'width')
                    assert y + control.winfo_height() <= root.winfo_rooty() + root.winfo_height(), (stage, size, control.cget('text'), 'bottom')
                self.assertFalse(any(control.cget('text') == 'Refresh' for control in visible_buttons()))
            artifacts = os.environ.get('MANGROVE_UI_ARTIFACT_DIR')
            if artifacts and sys.platform == 'darwin':
                from own_view_render import capture_root
                destination = Path(artifacts)
                destination.mkdir(parents=True, exist_ok=True)
                root.title('Synthetic wallet UI verification')
                root.update_idletasks()
                capture_root(root, destination / (stage.replace(' ', '-') + '.png'))
            print('Guided controls fit:', stage, flush=True)

        def check():
            root.title('Synthetic wallet UI test — let this window finish automatically')
            root.deiconify()
            pump(lambda: button('Manage wallet & limits') is not None)
            click('Wallet & limits')
            pump(lambda: button('Continue to allowance') is not None)
            geometry('wallet')
            next_button = button('Continue to allowance')
            self.assertLess(next_button.winfo_rooty() - root.winfo_rooty(), 680, 'Wallet action must follow content, not the window bottom')
            picker = next(w for w in children(root) if isinstance(w, WalletPicker) and w.winfo_ismapped())
            self.assertTrue(picker.get())
            self.assertIn('Button.label', str(ttk.Style(root).layout('WalletPicker.TButton')))
            before = list(controller.calls)
            click('Wallet overview')
            pump(lambda: button('Manage wallet & limits') is not None)
            geometry('overview before setup')
            self.assertEqual(controller.calls, before, 'Overview navigation must not change wallet or payment state')
            click('Manage wallet & limits')
            pump(lambda: button('Continue to allowance') is not None)
            click('Continue to allowance')
            pump(lambda: button('Add funds to escrow') is not None)
            geometry('allowance')
            fill('25')
            root.update()
            self.assertTrue(any(isinstance(w, ttk.Label) and w.winfo_ismapped()
                and w.cget('text') == 'Current spending limit' for w in children(root)))
            self.assertEqual(ttk.Style(root).theme_use(), 'clam')
            self.assertEqual(button('Review spending limit').cget('style'), 'Primary.TButton')
            click('Add funds to escrow')
            pump(lambda: button('Review setup') is not None)
            geometry('funding')
            step_notebook = [w for w in children(root) if isinstance(w, ttk.Notebook)][1]
            self.assertEqual([step_notebook.tab(tab, 'text') for tab in step_notebook.tabs()],
                             ['1  Wallet', '2  Spending limit', '3  Funding', '4  Review'])
            # Status polling must not query the chain or redraw unchanged text.
            balance_calls = controller.calls.count(('balance',))
            reads = controller.status_reads
            details = next(w for w in children(root) if isinstance(w, tk.Text))
            settle_until = time.monotonic() + 0.5
            while time.monotonic() < settle_until:
                root.update()
                time.sleep(0.01)
            before_text, before_scroll = details.get('1.0', 'end'), details.index('@0,0')
            controller.chain_balance = 20_000_000
            pump(lambda: controller.status_reads > reads, timeout=8)
            self.assertEqual(controller.calls.count(('balance',)), balance_calls)
            self.assertEqual(details.get('1.0', 'end'), before_text)
            self.assertEqual(details.index('@0,0'), before_scroll, str((root.state(), details.winfo_ismapped(), details.winfo_width(), details.winfo_height())))
            fill('5')
            click('Refresh balance')
            pump(lambda: any(isinstance(w, ttk.Label) and w.winfo_ismapped()
                and w.cget('textvariable') and root.getvar(w.cget('textvariable')) == '20 USDC' for w in children(root)), timeout=18)
            self.assertEqual(controller.snapshot['balance']['wallet_micro_usd'], 20_000_000)
            entry = next(w for w in children(root) if isinstance(w, ttk.Entry) and w.winfo_class() == 'TEntry' and w.winfo_ismapped())
            self.assertEqual(entry.get(), '5')
            step_notebook.select(step_notebook.tabs()[1])
            pump(lambda: button('Add funds to escrow') is not None)
            click('Add funds to escrow')
            pump(lambda: button('Review setup') is not None)
            fill(str(funding))
            click('Review setup')
            pump(lambda: button('Approve spending limit') is not None)
            geometry('review')
            visible_labels = [str(w.cget('text')) for w in children(root) if isinstance(w, ttk.Label) and w.winfo_ismapped()]
            self.assertIn('Spending permission', visible_labels)
            self.assertIn('Escrow funding', visible_labels)
            self.assertEqual(button('Approve spending limit').cget('style'), 'Primary.TButton')
            self.assertEqual(button('4 Review').cget('style'), 'Selected.Nav.TButton')
            if funding:
                click('Cancel')
                pump(lambda: controller.snapshot['plan'] is None)
                pump(lambda: button('Manage wallet & limits') is not None)
                self.assertFalse(any(call[0].startswith('approve') for call in controller.calls))
                self.assertEqual(controller.snapshot['limits']['total_micro_usd'], 10_000_000)
                click('Manage wallet & limits')
                click('Continue to allowance')
                pump(lambda: button('Add funds to escrow') is not None)
                fill('25')
                click('Add funds to escrow')
                pump(lambda: button('Review setup') is not None)
                fill('5')
                click('Review setup')
                pump(lambda: button('Approve spending limit') is not None)
            self.assertFalse(any(call[0].startswith('approve') for call in controller.calls))
            if funding:
                controller.snapshot['plan'].update(state='needs_review', error_code='PREPARATION_UNAVAILABLE')
                pump(lambda: button('Resume original setup') is not None, timeout=8)
                geometry('blocked recovery')
                click('Resume original setup')
                pump(lambda: any(isinstance(w, ttk.Label) and w.cget('textvariable')
                     and 'Recovery is still blocked' in str(root.getvar(w.cget('textvariable')))
                     for w in children(root)))
                click('Wallet overview')
                pump(lambda: button('Manage wallet & limits') is not None)
                self.assertFalse(any(call[0].startswith('approve') for call in controller.calls))
                click('Manage wallet & limits')
                pump(lambda: button('Resume original setup') is not None)
                controller.snapshot['plan'].update(state='draft', error_code=None)
                pump(lambda: button('Approve spending limit') is not None, timeout=8)
            click('Approve spending limit')
            if funding:
                pump(lambda: button('Approve deposit') is not None)
                geometry('separate funding review')
                self.assertEqual([call[0] for call in controller.calls if call[0].startswith('approve')], ['approve_permission'])
                click('Approve deposit')
                pump(lambda: button('Manage wallet & limits') is not None)
                self.assertEqual(controller.snapshot['plan']['state'], 'funding_submitting')
                geometry('pending overview')
                shown = '\n'.join(str(root.getvar(w.cget('textvariable'))) for w in children(root)
                                  if isinstance(w, ttk.Label) and w.winfo_ismapped() and w.cget('textvariable'))
                self.assertIn('Pending ·', shown)
                pending_picker = next(w for w in children(root) if isinstance(w, WalletPicker) and w.winfo_ismapped())
                self.assertIn(controller.snapshot['selected_wallet'], pending_picker.get())
                self.assertTrue(pending_picker.instate(['disabled']))
                self.assertIsNone(button('Go to wallet overview'))
                plans_before = len([call for call in controller.calls if call[0] == 'plan'])
                click('Wallet overview')
                pump(lambda: button('Manage wallet & limits') is not None)
                self.assertIsNone(button('Continue to allowance'))
                self.assertIsNone(button('Review setup'))
                self.assertFalse(any(isinstance(w, ttk.Entry) and w.winfo_ismapped()
                                     and str(w.cget('state')) != 'disabled' for w in children(root)))
                self.assertEqual(len([call for call in controller.calls if call[0] == 'plan']), plans_before)
                click('Manage wallet & limits')
                self.assertEqual(sum(w.cget('text') == 'Wallet overview' for w in visible_buttons()), 1)
                controller.snapshot['plan']['state'] = 'funding_finalizing'  # Synthetic independently verified inclusion.
                pump(lambda: button('Manage wallet & limits') is not None, timeout=7)
                shown = '\n'.join(str(root.getvar(w.cget('textvariable'))) for w in children(root)
                                  if isinstance(w, ttk.Label) and w.winfo_ismapped() and w.cget('textvariable'))
                self.assertIn('Finalizing ·', shown)
                self.assertIn('available credit within your approved limits', shown)
                self.assertIsNone(button('Approve deposit'))
                geometry('included overview')
                controller.snapshot['plan']['state'] = 'ready'  # Synthetic independent chain confirmation.
                controller.snapshot['allocation'] = {
                    'state': 'accounting_unavailable', 'actual_spent_micro_usd': None, 'tool_spent_micro_usd': None,
                    'exposure_hold_micro_usd': 1, 'verified_channel_subtotals': {
                        'channel_count': 1, 'missing_channel_count': 1,
                        'escrow_micro_usd': 4999999, 'tool_spent_micro_usd': 0,
                        'funding_charges_micro_usd': 1}}
                pump(lambda: any(isinstance(w, ttk.Label) and w.winfo_ismapped()
                                 and w.cget('text') == 'Tool charges (partial)' for w in children(root)), timeout=7)
                visible_text = '\n'.join(str(w.cget('text')) for w in children(root) if isinstance(w, ttk.Label) and w.winfo_ismapped())
                self.assertIn('Tool charges (partial)', visible_text)
                self.assertIn('Accounting is incomplete', visible_text)
            else:
                pump(lambda: button('Manage wallet & limits') is not None)
                self.assertFalse(any(call[0] == 'approve_funding' for call in controller.calls))
                visible_text = '\n'.join(str(w.cget('text')) for w in children(root) if isinstance(w, ttk.Label) and w.winfo_ismapped())
                self.assertIn('Skipped.', visible_text)
            geometry('ready')
            pump(lambda: button('Manage wallet & limits') is not None)
            geometry('dashboard')
            click('History')
            pump(lambda: button('Close ×') is not None)
            pump(lambda: any(isinstance(w, ttk.Treeview) and w.winfo_ismapped() and len(w.get_children()) == 2
                             for w in children(root)))
            tree = next(w for w in children(root) if isinstance(w, ttk.Treeview) and w.winfo_ismapped())
            self.assertTrue(any('confirmation not verified' in str(tree.item(item, 'values')) for item in tree.get_children()))
            click('Close ×')
            pump(lambda: button('Close ×') is None)

            notebook = next(w for w in children(root) if isinstance(w, ttk.Notebook))
            notebook.select(notebook.tabs()[0])
            root.update()
            geometry('wallet management')
            self.assertFalse(any(isinstance(w, WalletPicker) and w.winfo_ismapped() for w in children(root)))
            wallet_tree = next(w for w in children(root) if isinstance(w, ttk.Treeview) and w.winfo_ismapped())
            self.assertEqual(int(wallet_tree.cget('height')), 1)
            self.assertEqual(button('Create wallet').cget('style'), 'Action.TButton')
            self.assertEqual(ttk.Style(root).layout('TButton')[0][0], 'Mangrove.TButton')
            self.assertTrue(root._mangrove_theme_images[0].transparency_get(0, 0))
            prompts = []
            messagebox.askyesno = lambda title, message, **kwargs: prompts.append(message) or False
            click('Create wallet')
            self.assertIn('Base Sepolia', prompts[0])
            self.assertFalse(any(call[0] == 'create_wallet' for call in controller.calls))
            root.destroy()
        root.mainloop = check
        try:
            open_screen(controller)
        finally:
            tk.Tk, messagebox.askyesno = original_factory, original_ask
            try:
                root.destroy()
            except tk.TclError:
                pass

    def test_bounded_confirmation_keeps_decisions_visible_with_large_details(self):
        import tkinter as tk
        from tkinter import ttk
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
        from src.custody.approval_ui import confirm_review
        root = tk.Tk()
        root.geometry('640x480+20+30')
        root.update()
        root.winfo_screenwidth = lambda: 800
        root.winfo_screenheight = lambda: 600
        failures = []
        try:
            for action in ('Cancel', 'Escape', 'Close', 'Approve 10 USDC'):
                def inspect_and_decide(action=action):
                    dialog = next(w for w in root.winfo_children() if isinstance(w, tk.Toplevel))
                    try:
                        dialog.update_idletasks()
                        pages = next(w for w in dialog.winfo_children() if isinstance(w, ttk.Notebook))
                        self.assertEqual([pages.tab(t, 'text') for t in pages.tabs()], ['Summary', 'Technical details'])
                        for tab in pages.tabs():
                            pages.select(tab)
                            dialog.update()
                            page = dialog.nametowidget(tab)
                            box = next(w for w in page.winfo_children() if isinstance(w, tk.Text))
                            box.see('end-1c')
                            dialog.update_idletasks()
                            self.assertIsNotNone(box.bbox('end-2c'))
                        controls = [w for f in dialog.winfo_children() if isinstance(f, ttk.Frame)
                                    for w in f.winfo_children() if isinstance(w, ttk.Button)]
                        self.assertEqual({w.cget('text') for w in controls}, {'Cancel', 'Approve 10 USDC'})
                        for control in controls:
                            self.assertTrue(control.winfo_ismapped())
                            self.assertLessEqual(control.winfo_rooty() + control.winfo_height(), 600)
                            self.assertLessEqual(control.winfo_rootx() + control.winfo_width(), 800)
                        if action == 'Escape':
                            dialog.event_generate('<Escape>')
                        elif action == 'Close':
                            dialog.tk.call(dialog.protocol('WM_DELETE_WINDOW'))
                        else:
                            next(w for w in controls if w.cget('text') == action).invoke()
                    except BaseException as error:
                        failures.append(error)
                        dialog.destroy()
                root.after(150, inspect_and_decide)
                result = confirm_review(root, 'Synthetic exact deposit', 'Summary line\n' * 100,
                                        details='Synthetic request detail\n' * 2000, approve_label='Approve 10 USDC')
                if failures:
                    raise failures[0]
                self.assertEqual(result, action == 'Approve 10 USDC')
        finally:
            root.destroy()

    def test_private_backup_starts_masked_and_copy_cleanup_preserves_other_content(self):
        import tkinter as tk
        from tkinter import ttk
        from src.custody.approval_ui import open_secret_dialog
        root = tk.Tk()
        clipboard = ['previous synthetic clipboard']
        root.clipboard_clear = lambda: clipboard.__setitem__(0, '')
        root.clipboard_append = lambda value: clipboard.__setitem__(0, value)
        root.clipboard_get = lambda: clipboard[0]
        closers = []
        sample = 'sample one two three four five six seven eight nine ten eleven'
        def descendants(widget):
            for child in widget.winfo_children():
                yield child
                yield from descendants(child)
        try:
            for replace in (False, True):
                dialog = open_secret_dialog(root, sample, 'synthetic-wallet', closers)
                root.update()
                box = next(w for w in descendants(dialog) if isinstance(w, tk.Text))
                def button(label):
                    return next(w for w in descendants(dialog) if isinstance(w, ttk.Button) and w.cget('text') == label)
                self.assertNotIn(sample, box.get('1.0', 'end'))
                self.assertIn('xxxx', box.get('1.0', 'end'))
                button('Show').invoke()
                self.assertEqual(box.get('1.0', 'end-1c'), sample)
                button('Hide').invoke()
                self.assertNotIn(sample, box.get('1.0', 'end'))
                button('Copy recovery phrase').invoke()
                self.assertEqual(clipboard[0], sample)
                if replace:
                    clipboard[0] = 'different synthetic clipboard'
                button('Close').invoke()
                self.assertEqual(clipboard[0], 'different synthetic clipboard' if replace else '')
                self.assertEqual(closers, [])
                self.assertFalse(dialog.winfo_exists())
        finally:
            root.destroy()

    def test_first_run_overview_empty_states_and_trackpad(self):
        import tkinter as tk
        from tkinter import ttk
        from src.custody.approval_ui import open_screen
        root = tk.Tk()
        factory, mainloop = tk.Tk, root.mainloop
        controller = SyntheticGuide()
        controller.list_wallets = lambda: []
        controller.list_escrow_requests = lambda: []
        controller.snapshot.update(selected_wallet=None, limits=None, balance=None,
                                   allocation={'state': 'accounting_unavailable'})
        failures = []
        def children(widget):
            for child in widget.winfo_children():
                yield child
                yield from children(child)
        def button(text):
            return next(w for w in children(root) if isinstance(w, ttk.Button)
                        and w.winfo_ismapped() and str(w.cget('text')) == text)
        def capture(name):
            target = os.environ.get('MANGROVE_UI_ARTIFACT_DIR')
            if target and sys.platform == 'darwin':
                from own_view_render import capture_root
                Path(target).mkdir(parents=True, exist_ok=True)
                capture_root(root, Path(target) / (name + '.png'))
        def check():
            try:
                root.title('Synthetic first-run wallet UI')
                root.geometry('1040x680+20+30')
                root.update_idletasks()
                notebooks = [w for w in children(root) if isinstance(w, ttk.Notebook)]
                self.assertEqual(notebooks[0].tab(notebooks[0].select(), 'text'), 'Wallet overview')
                labels = [w for w in children(root) if isinstance(w, ttk.Label) and w.winfo_ismapped()]
                self.assertFalse(any(w.cget('style') == 'Warning.TLabel' for w in labels))
                self.assertFalse(any(w.cget('style') == 'Metric.TLabel' for w in labels))
                capture('empty-overview')
                button('Manage wallets').invoke()
                root.update_idletasks()
                self.assertFalse(any(isinstance(w, ttk.Treeview) and w.winfo_ismapped() for w in children(root)))
                self.assertFalse(any(isinstance(w, ttk.Label) and w.winfo_ismapped() and w.cget('text') == 'Backup & recovery' for w in children(root)))
                self.assertIsNotNone(button('Create wallet'))
                self.assertIsNotNone(button('Import wallet'))
                capture('empty-manage-wallets')
                button('Wallet & limits').invoke()
                root.update_idletasks()
                picker = next(w for w in children(root) if isinstance(w, WalletPicker) and w.winfo_ismapped())
                self.assertIn('No wallets yet', picker.get())
                self.assertTrue(picker.instate(['disabled']))
                self.assertTrue(button('Continue to allowance').instate(['disabled']))
                self.assertFalse(any(isinstance(w, ttk.Label) and w.winfo_ismapped() and w.cget('style') == 'Warning.TLabel' for w in children(root)))
                capture('empty-wallet-limits')
                canvas = next(w for w in children(root) if isinstance(w, tk.Canvas) and w.winfo_ismapped())
                rows = canvas.winfo_children()[0]
                for i in range(30):
                    label = ttk.Label(rows, text='Synthetic scroll row ' + str(i))
                    label.grid(row=i+20, column=0)
                root.update()
                canvas.yview_moveto(0)
                before = canvas.yview()
                label.event_generate('<MouseWheel>', delta=-12)
                root.update()
                self.assertGreater(canvas.yview()[0], before[0], 'Trackpad events over child labels must scroll their panel')
            except Exception as error:
                failures.append(error)
            finally:
                root.quit()
        def run():
            root.after(1000, check)
            mainloop()
            if failures:
                raise failures[0]
        root.mainloop = run
        tk.Tk = lambda: root
        try:
            open_screen(controller)
        finally:
            tk.Tk = factory
            root.destroy()

    def test_claude_handoff_button_opens_without_blocking_ui(self):
        import tkinter as tk
        from src.custody.approval_ui import open_screen
        root = tk.Tk()
        factory, mainloop = tk.Tk, root.mainloop
        controller = SyntheticGuide()
        calls = []
        controller.snapshot['wallet_selection'] = {'state': 'ready', 'wallet': controller.wallet.address, 'token': 'synthetic'}
        def launch(token, wallet):
            self.assertEqual((token, wallet), ('synthetic', controller.wallet.address))
            time.sleep(0.4)
            calls.append('restricted handoff')
        controller.open_claude = launch
        errors = []
        def children(widget):
            for child in widget.winfo_children():
                yield child
                yield from children(child)
        def check_buttons():
            try:
                buttons = [w for w in children(root) if 'text' in w.keys()]
                next(w for w in buttons if str(w.cget('text')) == 'Wallet overview').invoke()
                root.update_idletasks()
                button = next(w for w in buttons if str(w.cget('text')) == 'Open Claude')
                self.assertTrue(button.winfo_ismapped())
                self.assertGreater(button.winfo_width(), 60)
                started = time.monotonic()
                button.invoke()
                self.assertLess(time.monotonic() - started, 0.2)
            except Exception as error:
                errors.append(error)
            root.after(800, root.quit)
        def check():
            root.after(800, check_buttons)
            mainloop()
            if errors:
                raise errors[0]
            self.assertEqual(calls, ['restricted handoff'])
        root.mainloop = check
        tk.Tk = lambda: root
        try:
            open_screen(controller)
        finally:
            tk.Tk = factory
            root.destroy()

    def test_slow_wallet_read_does_not_block_first_paint_or_event_loop(self):
        import tkinter as tk
        import threading
        from src.custody.approval_ui import open_screen
        root = tk.Tk()
        factory, mainloop = tk.Tk, root.mainloop
        entered, finished = threading.Event(), threading.Event()
        controller = SyntheticGuide()
        def slow_wallets():
            entered.set()
            time.sleep(0.7)
            finished.set()
            return [controller.wallet]
        controller.list_wallets = slow_wallets
        observations = []
        def check():
            self.assertFalse(entered.is_set(), 'Custody must not be read on the startup UI thread')
            root.after(400, lambda: observations.append((entered.is_set(), finished.is_set())))
            root.after(1100, root.quit)
            mainloop()
            self.assertEqual(observations, [(True, False)], 'UI callback must run while custody read is still waiting')
        root.mainloop = check
        tk.Tk = lambda: root
        try:
            open_screen(controller)
        finally:
            tk.Tk = factory
            root.destroy()

    @unittest.skipUnless(sys.platform == 'darwin', 'Native NSView paint verification is macOS-only')
    def test_labels_are_painted_in_every_button_style_and_state(self):
        import tkinter as tk
        from tkinter import ttk
        from src.custody.theme import install
        from own_view_render import capture_root
        root = tk.Tk()
        root.title('Synthetic button paint verification')
        root.geometry('650x450')
        style = install(root)
        names = ['TButton', 'Primary.TButton', 'Nav.TButton', 'Selected.Nav.TButton', 'Link.TButton', 'Action.TButton']
        buttons = [ttk.Button(root, text='Wallet approval', style=name, width=24) for name in names]
        for button in buttons:
            button.pack(pady=4)
        try:
            root.update()
            for state in ((), ('active',), ('focus',), ('disabled',)):
                for button in buttons:
                    button.state(('!active', '!focus', '!disabled'))
                    button.state(state)
                root.update()
                for button in buttons:
                    with self.subTest(style=button.cget('style'), state=state):
                        before = capture_root(root)
                        button.configure(text='')
                        root.update_idletasks()
                        after = capture_root(root)
                        self.assertGreater(sum(a != b for a, b in zip(before, after)), 100,
                                           'Text must change painted pixels, not only widget metadata')
                        button.configure(text='Wallet approval')
                        root.update_idletasks()
            # Negative control: recreate the regression and prove the pixel
            # check detects text hidden beneath the opaque background.
            layout = style.layout('Primary.TButton')
            layout[0][1]['border'] = 1
            style.layout('Primary.TButton', layout)
            primary = buttons[1]
            root.update_idletasks()
            before = capture_root(root)
            primary.configure(text='')
            root.update_idletasks()
            self.assertEqual(before, capture_root(root))
        finally:
            root.destroy()

    def test_destroy_cancels_callbacks_before_next_tk_window(self):
        import tkinter as tk
        from unittest.mock import patch
        from src.custody.approval_ui import open_screen
        for _ in range(2):
            root = tk.Tk()
            def check():
                root.after(60000, lambda: self.fail('Destroyed-window callback ran'))
                self.assertTrue(root.tk.call('after', 'info'))
                root.destroy()
                self.assertEqual(root.tk.splitlist(root.tk.call('after', 'info')), ())
            root.mainloop = check
            with patch.object(tk, 'Tk', return_value=root):
                open_screen(SyntheticGuide())
            self.assertEqual(root.tk.splitlist(root.tk.call('after', 'info')), ())

    def test_guided_funding_requires_separate_approval_and_confirmation(self):
        self.run_guide(5)

    def test_guided_skip_funding_does_not_claim_available_credit(self):
        self.run_guide(0)


if __name__ == '__main__':
    unittest.main()
