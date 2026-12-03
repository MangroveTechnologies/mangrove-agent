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
        self.spending = SimpleNamespace(list_requests=lambda: [])
    def require_role(self): pass
    def list_wallets(self): return [self.wallet]
    def list_escrow_requests(self): return []
    def audit_poll(self): return {'counts': {}}
    def guided_status(self):
        self.status_reads += 1
        return copy.deepcopy(self.snapshot)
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
        self.snapshot['plan'] = {'id': 'synthetic-plan', 'state': 'draft', 'review_digest': 'synthetic-review',
                                 'approval_id': None, 'deposit_id': None, 'funding_request': None, 'error_code': None,
                                 'summary': {'wallet_address': self.wallet.address, 'chain_id': 84532,
                                             'service_origin': 'https://example.com', 'payee': '0x' + '22' * 20,
                                             'total_limit_micro_usd': total, 'used_micro_usd': 7_000_000,
                                             'remaining_micro_usd': total - 7_000_000, 'max_payment_micro_usd': 100_000,
                                             'funding_micro_usd': funding, 'withdraw_delay_seconds': 86400}}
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

        def children(widget):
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
                root.update()
                if predicate():
                    return
                time.sleep(0.01)
            raise AssertionError('Native guided state did not arrive')

        def click(label):
            pump(lambda: button(label) is not None and 'disabled' not in button(label).state())
            button(label).invoke()

        def fill(value):
            entry = next(w for w in children(root) if isinstance(w, ttk.Entry) and w.winfo_class() == 'TEntry' and w.winfo_ismapped())
            entry.delete(0, 'end')
            entry.insert(0, value)

        def geometry(stage):
            for size in ['760x540', '960x680', '1100x800']:
                root.geometry(size)
                root.update()
                for box in (w for w in children(root) if isinstance(w, tk.Text) and w.winfo_ismapped()):
                    box.configure(state='normal')
                    box.insert('end', '\n' + '\n'.join('Synthetic review line ' + str(i) for i in range(100)))
                    box.configure(state='disabled')
                    root.update_idletasks()
                    box.yview_moveto(1)
                    self.assertAlmostEqual(box.yview()[1], 1.0)
                for control in visible_buttons():
                    x, y = control.winfo_rootx(), control.winfo_rooty()
                    assert control.winfo_height() >= control.winfo_reqheight(), (stage, size, control.cget('text'), 'height')
                    assert x >= root.winfo_rootx() and x + control.winfo_width() <= root.winfo_rootx() + root.winfo_width(), (stage, size, control.cget('text'), 'width')
                    assert y + control.winfo_height() <= root.winfo_rooty() + root.winfo_height(), (stage, size, control.cget('text'), 'bottom')
                self.assertFalse(any(control.cget('text') == 'Refresh' for control in visible_buttons()))
            print('Guided controls fit:', stage, flush=True)

        def check():
            root.deiconify()
            pump(lambda: button('Continue to allowance') is not None)
            geometry('wallet')
            click('Continue to allowance')
            pump(lambda: button('Continue to funding') is not None)
            geometry('allowance')
            fill('25')
            click('Continue to funding')
            pump(lambda: button('Review setup') is not None)
            geometry('funding')
            step_notebook = [w for w in children(root) if isinstance(w, ttk.Notebook)][1]
            self.assertEqual([step_notebook.tab(tab, 'text') for tab in step_notebook.tabs()],
                             ['1  Wallet', '2  Allowance', '3  Funding', '4  Review'])
            # Status polling must not query the chain or redraw unchanged text.
            balance_calls = controller.calls.count(('balance',))
            reads = controller.status_reads
            details = next(w for w in children(root) if isinstance(w, tk.Text) and w.winfo_ismapped())
            before_text, before_scroll = details.get('1.0', 'end'), details.yview()
            controller.chain_balance = 20_000_000
            pump(lambda: controller.status_reads > reads, timeout=8)
            self.assertEqual(controller.calls.count(('balance',)), balance_calls)
            self.assertEqual(details.get('1.0', 'end'), before_text)
            self.assertEqual(details.yview(), before_scroll)
            fill('5')
            click('Refresh balance')
            pump(lambda: any(isinstance(w, ttk.Label) and w.winfo_ismapped()
                and w.cget('textvariable') and root.getvar(w.cget('textvariable')) == '20 USDC' for w in children(root)), timeout=18)
            self.assertEqual(controller.snapshot['balance']['wallet_micro_usd'], 20_000_000)
            entry = next(w for w in children(root) if isinstance(w, ttk.Entry) and w.winfo_class() == 'TEntry' and w.winfo_ismapped())
            self.assertEqual(entry.get(), '5')
            step_notebook.select(step_notebook.tabs()[1])
            pump(lambda: button('Continue to funding') is not None)
            click('Continue to funding')
            pump(lambda: button('Review setup') is not None)
            fill(str(funding))
            click('Review setup')
            pump(lambda: button('Approve allowance and continue') is not None)
            geometry('review')
            self.assertFalse(any(call[0].startswith('approve') for call in controller.calls))
            click('Approve allowance and continue')
            if funding:
                pump(lambda: button('Approve exact funding') is not None)
                geometry('separate funding review')
                self.assertEqual([call[0] for call in controller.calls if call[0].startswith('approve')], ['approve_permission'])
                click('Approve exact funding')
                pump(lambda: controller.snapshot['plan']['state'] == 'funding_submitting')
                self.assertIsNone(button('Done'))
                controller.snapshot['plan']['state'] = 'ready'  # Synthetic independent chain confirmation.
                pump(lambda: button('Done') is not None, timeout=7)
            else:
                pump(lambda: button('Done') is not None)
                self.assertFalse(any(call[0] == 'approve_funding' for call in controller.calls))
                visible_text = '\n'.join(w.get('1.0', 'end') for w in children(root) if isinstance(w, tk.Text) and w.winfo_ismapped())
                self.assertIn('chose not to add escrow funds', visible_text)
            geometry('ready')
            notebook = next(w for w in children(root) if isinstance(w, ttk.Notebook))
            notebook.select(notebook.tabs()[0])
            root.update()
            geometry('wallet management')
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

    def test_guided_funding_requires_separate_approval_and_confirmation(self):
        self.run_guide(5)

    def test_guided_skip_funding_does_not_claim_available_credit(self):
        self.run_guide(0)


if __name__ == '__main__':
    unittest.main()
