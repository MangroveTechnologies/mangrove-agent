"""Independent native human approvals, using a separately authenticated desktop.

No HTTP listener, agent approval RPC, shell command, or clipboard export is
provided. The installed desktop launcher verifies the enrolled human identity;
custody authenticates it on a separate local socket. The legacy direct human
administrator mode still requires initialized custody. A native window is only
a presentation surface; OS identity isolation is the security boundary.
"""
from __future__ import annotations

import json
import queue
import signal
import threading
import time
import uuid
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

from src.custody import runtime
from src.custody.policy import canonical, digest
from src.custody.transport import MAX_FRAME, _unique_object

NETWORKS = {'Base Sepolia (test funds)': ('testnet', 84532), 'Base Mainnet (real funds)': ('mainnet', 8453)}


class DesktopVisibility:
    """Hide on close; reveal only new pending work, never approve it."""
    def __init__(self, window, clear_private):
        self.window, self.clear_private = window, clear_private
        self.seen = set()

    def hide(self):
        self.clear_private()
        self.window.withdraw()

    def show(self):
        self.window.deiconify()
        self.window.lift()

    def quit(self):
        self.clear_private()
        self.window.destroy()

    def observe(self, spending, escrow):
        pending = {('spending', item['approval_id'], item['revision']) for item in spending if item['state'] == 'pending'}
        pending |= {('escrow', item['identifier'], item['revision']) for item in escrow if item['state'] == 'pending'}
        new = pending - self.seen
        self.seen = pending
        if new:
            self.show()
        return bool(new)


def parse_amount(value):
    try:
        amount = Decimal(value) * 1_000_000
        if not amount.is_finite() or amount < 0 or amount > 1_000_000_000_000 or amount != amount.to_integral_value():
            raise ValueError
        return int(amount)
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError('Enter an exact USDC amount with at most six decimal places') from None


def amount(value: int) -> str:
    """Display exact USDC units without a binary-float conversion."""
    if type(value) is not int or value < 0:
        raise ValueError('Invalid amount')
    whole, fraction = divmod(value, 1_000_000)
    return f'{whole}.{fraction:06d}'.rstrip('0').rstrip('.') + ' USDC'


def enrollment_summary(terms):
    lines = [
        'Wallet: ' + terms['wallet_address'],
        'Network: ' + ('Base Sepolia (test funds)' if terms['chain_id'] == 84532 else 'Base Mainnet (real funds)'),
        'Service: ' + terms['service_origin'],
        'Allowed payment recipient: ' + terms['payee'],
        'Maximum per payment: ' + amount(terms['per_payment_micro_usd']),
        'Total lifetime allowance: ' + amount(terms['total_limit_micro_usd']),
        'Previously authorized: ' + amount(terms['usage_micro_usd']),
        'Remaining allowance: ' + amount(max(0, terms['total_limit_micro_usd'] - terms['usage_micro_usd'])),
        'Payment methods: ' + ', '.join(terms.get('payment_schemes', ['exact'])),
    ]
    escrow = terms.get('escrow_limits')
    if escrow:
        lines += [
            'Escrow receiver authorization wallet: ' + escrow['receiver_authorizer'],
            'Escrow withdrawal waiting period: ' + str(escrow['withdraw_delay_seconds']) + ' seconds',
            'Maximum each escrow deposit: ' + amount(escrow['max_deposit_micro_usd']),
            'Cumulative escrow funding limit: ' + amount(escrow['lifetime_deposit_micro_usd']),
            'Maximum channel allowance: ' + amount(escrow['max_channel_micro_usd']),
        ]
    lines += ['', 'The agent may pay automatically within these approved limits.',
        'Trading, escrow deposits and other recipients are not approved by this action.',
        'Every escrow deposit still needs its own exact human approval; no funds move now.',
        'Spending stays disabled until MangroveAI acknowledges this approval.',
    ]
    return '\n'.join(lines)


def escrow_summary(request):
    args = request['arguments']
    message = args['message']
    config = args['channel_config']
    return '\n'.join([
        'Deposit amount: ' + amount(message['value']),
        'From wallet: ' + args['wallet_address'],
        'Network chain: ' + str(args['domain']['chainId']),
        'Deposit contract: ' + message['to'],
        'Channel terms: ' + json.dumps(config, sort_keys=True, ensure_ascii=True),
        'Authorization expires (UTC): ' + time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(message['validBefore'])),
        '', 'This is an exact deposit approval, separate from your spending limit.',
        'The agent can resume this prepared deposit after approval. This screen does not submit it.',
        '', 'Exact request for verification:', json.dumps(request, indent=2, sort_keys=True, ensure_ascii=True),
    ])


@dataclass(frozen=True)
class ReviewedEscrow:
    """Keep precisely the bytes reviewed; never reread a mutable source file."""
    request_json: str
    revision: str


class HumanApprovals:
    def __init__(self, policy, spending, wallets=None, max_wallets=16):
        runtime.require()
        if wallets is None:
            from src.services import wallet_manager
            wallets = wallet_manager
        self.policy, self.spending, self.wallets = policy, spending, wallets
        if type(max_wallets) is not int or max_wallets < 1:
            raise ValueError('Invalid protected wallet count limit')
        self.max_wallets = max_wallets
        self.policy.db.execute('''CREATE TABLE IF NOT EXISTS human_action_events (
            id TEXT PRIMARY KEY, action_id TEXT NOT NULL, at INTEGER NOT NULL,
            action TEXT NOT NULL, outcome TEXT NOT NULL, public_details TEXT NOT NULL)''')
        self.policy.db.commit()

    def require_role(self):
        runtime.require()

    def enrollment_review(self, wallet_address, per_payment_micro_usd, total_limit_micro_usd):
        runtime.require()
        from src.custody.wallet_enrollment import Enrollment
        return Enrollment(self.policy).review(wallet_address, per_payment_micro_usd, total_limit_micro_usd)

    def enrollment_approve(self, review_digest, wallet_address, per_payment_micro_usd, total_limit_micro_usd):
        runtime.require()
        from src.custody.wallet_enrollment import Enrollment
        return Enrollment(self.policy).approve(review_digest, wallet_address, per_payment_micro_usd, total_limit_micro_usd)

    def _event(self, action_id, action, outcome, details):
        runtime.require()
        self.policy.db.execute('INSERT INTO human_action_events VALUES(?,?,?,?,?,?)',
                               (str(uuid.uuid4()), action_id, int(time.time()), action, outcome, canonical(details)))
        self.policy.db.commit()

    def list_wallets(self):
        runtime.require()
        return self.wallets.list_wallets()

    def create_wallet(self, network_name):
        runtime.require()
        if len(self.list_wallets()) >= self.max_wallets:
            raise ValueError('Custody wallet creation limit reached')
        network, chain_id = NETWORKS[network_name]
        action_id = str(uuid.uuid4())
        details = {'chain': 'evm', 'network': network, 'chain_id': chain_id}
        self._event(action_id, 'wallet_create', 'approved', details)
        result = self.wallets.create_wallet(**details)
        self._event(action_id, 'wallet_create', 'completed', {**details, 'address': result.address})
        return result.address

    def import_wallet(self, secret, network_name):
        runtime.require()
        if len(self.list_wallets()) >= self.max_wallets:
            raise ValueError('Custody wallet creation limit reached')
        network, chain_id = NETWORKS[network_name]
        action_id = str(uuid.uuid4())
        details = {'chain': 'evm', 'network': network, 'chain_id': chain_id}
        self._event(action_id, 'wallet_import', 'approved', details)
        # A one-use token exists only within this custody process. Neither it
        # nor the secret is put into an event, widget diagnostic or API reply.
        token = self.wallets.stash_external_secret(secret)
        result = self.wallets.import_wallet(token, **details)
        self._event(action_id, 'wallet_import', 'completed', {**details, 'address': result.address})
        return result.address

    def backup_secret(self, address):
        runtime.require()
        action_id = str(uuid.uuid4())
        self._event(action_id, 'wallet_backup', 'display_approved', {'address': address})
        return self.wallets.reveal_wallet_secret(address).secret

    def confirm_backup(self, address):
        runtime.require()
        result = self.wallets.confirm_backup(address)
        self._event(str(uuid.uuid4()), 'wallet_backup', 'confirmed', {'address': result.address})
        return True

    def load_escrow(self, path: Path) -> ReviewedEscrow:
        runtime.require()
        with path.open('rb') as stream:
            data = stream.read(MAX_FRAME + 1)
        if len(data) > MAX_FRAME:
            raise ValueError('Escrow request exceeds the size limit')
        request = json.loads(data, object_pairs_hook=_unique_object)
        self._validate_escrow(request)
        return ReviewedEscrow(canonical(request), digest(request))

    @staticmethod
    def _validate_escrow(request):
        if not isinstance(request, dict) or set(request) != {'operation', 'arguments'}:
            raise ValueError('Expected a complete escrow request')
        if request['operation'] != 'sign_batch_payment' or not isinstance(request['arguments'], dict):
            raise ValueError('Only a separate escrow deposit can be approved here')
        if request['arguments'].get('primary_type') != 'ReceiveWithAuthorization':
            raise ValueError('Expected an exact escrow deposit')
        from src.custody.batch import validate
        validate(**request['arguments'])

    def approve_escrow(self, reviewed: ReviewedEscrow):
        runtime.require()
        request = json.loads(reviewed.request_json)
        if digest(request) != reviewed.revision:
            raise ValueError('Escrow terms changed')
        self._validate_escrow(request)
        # Existing signer still checks independent policy, nonce, exact terms,
        # backup, limits and approval age before releasing a deposit signature.
        with self.policy.db:
            self.policy.db.execute('INSERT OR REPLACE INTO approvals VALUES(?,?)',
                                   (reviewed.revision, int(time.time())))
            self.policy.db.execute('INSERT INTO human_action_events VALUES(?,?,?,?,?,?)',
                                   (str(uuid.uuid4()), str(uuid.uuid5(uuid.NAMESPACE_URL, 'mangrove-escrow:' + reviewed.revision)), int(time.time()), 'escrow_deposit',
                                    'approved', canonical({'request_digest': reviewed.revision})))
        return reviewed.revision


def spending_summary(record):
    request = record['request']
    current = record.get('current_total_limit_micro_usd')
    used = record.get('current_usage_micro_usd', request['usage_micro_usd'])
    lines = [f"Request: {request['approval_id']}", f"State: {record['state']}",
             f"Wallet: {request['wallet_address']}", f"Chain: {request['chain_id']}",
             f"MangroveAI: {request['service_origin']}"]
    if current is not None:
        lines.append('Current total allowance: ' + amount(current))
    lines += ['Proposed total allowance: ' + amount(request['total_limit_micro_usd']),
              'Already authorized: ' + amount(used),
              'Remaining under proposed allowance: ' + amount(max(0, request['total_limit_micro_usd'] - used)),
              'Per-payment limit (unchanged): ' + amount(request['max_payment_micro_usd']),
              'Review/activation deadline (UTC): ' + time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(request['expires_at'])),
              'Previous policy revision: ' + request['previous_revision'],
              'Request revision: ' + record['revision'], '',
              'This changes the total allowance. Previously authorized spending remains counted.',
              'No wallet is created, no escrow is funded, and no budget period is reset.',
              'A higher allowance takes effect only after MangroveAI acknowledges the same approval.',
              'Existing protected wallet/network/recipient rules remain in force.']
    if record.get('delivery_status') == 'needs_review':
        lines += ['', 'Server synchronization needs human review. The previous allowance remains active.',
                  'Use Retry original synchronization after resolving the connection or configuration issue.']
    elif record.get('delivery_status') == 'retry_pending':
        lines += ['', 'Custody is retrying this original approved receipt automatically. The previous allowance remains active.']
    return '\n'.join(lines)


def open_screen(controller):
    """Open only after OS checks; missing native display fails closed."""
    controller.require_role()
    try:
        import tkinter as tk
        from tkinter import filedialog, messagebox, ttk
        root = tk.Tk()
    except (ImportError, RuntimeError) as error:
        raise RuntimeError('A supported independent native desktop session is required.') from error
    except Exception as error:
        # TclError can contain display paths; callers must not echo internals.
        raise RuntimeError('A supported independent native desktop session is required.') from error
    root.title('Mangrove - Human wallet approvals')
    root.geometry('960x680')
    root.minsize(760, 540)
    root.columnconfigure(0, weight=1)
    root.rowconfigure(1, weight=1)

    def note(parent, **kwargs):
        label = ttk.Label(parent, wraplength=680, **kwargs)
        def resize(event):
            if event.widget is root:
                label.configure(wraplength=max(240, event.width - 96))
        root.bind('<Configure>', resize, add='+')
        return label

    heading = ttk.Frame(root, padding=16)
    heading.grid(row=0, column=0, sticky='ew')
    ttk.Label(heading, text='Human wallet approvals', font=('TkDefaultFont', 18, 'bold')).pack(anchor='w')
    note(heading, text='Storage installation, wallet actions, spending permissions and escrow funding are separate approvals.').pack(anchor='w', pady=(8, 0))
    status = tk.StringVar(value='Installation alone does not authorize payments. Use this window outside the coding client.')
    note(root, textvariable=status, padding=12).grid(row=2, column=0, sticky='ew')
    tabs = ttk.Notebook(root)
    tabs.grid(row=1, column=0, sticky='nsew', padx=16, pady=8)
    private_closers = []
    visibility = None
    previous_wake_handler = None
    if getattr(controller, 'desktop_remote', False):
        def clear_private():
            for close in list(private_closers):
                close()
        visibility = DesktopVisibility(root, clear_private)
        def wake(_signal, _frame):
            try:
                root.after(0, visibility.show)
            except tk.TclError:
                pass  # The window has already been destroyed; no action is approved.
        previous_wake_handler = signal.signal(signal.SIGUSR1, wake)
        root.protocol('WM_DELETE_WINDOW', visibility.hide)
        note(heading, text='Closing hides this window. New requests reopen it; approved synchronization continues in custody.').pack(anchor='w', pady=(4, 0))
        menu = tk.Menu(root)
        application_menu = tk.Menu(menu, tearoff=False)
        application_menu.add_command(label='Show approvals', command=visibility.show)
        application_menu.add_command(label='Hide window', command=visibility.hide)
        application_menu.add_separator()
        application_menu.add_command(label='Quit approval notifications', command=visibility.quit)
        menu.add_cascade(label='Wallet approvals', menu=application_menu)
        root.configure(menu=menu)
        import sys
        if sys.platform == 'darwin':
            root.createcommand('::tk::mac::Quit', visibility.quit)
            root.createcommand('::tk::mac::ReopenApplication', visibility.show)

    def perform(action, completed='Action completed.', *, uncertain_wallet=False):
        try:
            result = action()
        except Exception:
            # Neither wallet secrets nor arbitrary network error bodies reach UI/logs.
            status.set('Wallet action did not return a confirmed result. Refresh the wallet list before trying again; it may already have completed. No automatic retry was made.'
                       if uncertain_wallet else 'Action refused or incomplete. Refresh its original request before retrying; no automatic retry was made.')
            messagebox.showerror('Action not completed', status.get(), parent=root)
            return None
        status.set(completed)
        return result

    def text_panel(parent, row):
        frame = ttk.Frame(parent)
        frame.grid(row=row, column=0, sticky='nsew', pady=8)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        box = tk.Text(frame, wrap='word', height=1, width=1, padx=12, pady=10, exportselection=False)
        box.grid(row=0, column=0, sticky='nsew')
        scrollbar = ttk.Scrollbar(frame, orient='vertical', command=box.yview)
        scrollbar.grid(row=0, column=1, sticky='ns')
        box.configure(state='disabled', yscrollcommand=scrollbar.set)
        return box

    def request_list(parent, row, **kwargs):
        frame = ttk.Frame(parent)
        frame.grid(row=row, column=0, sticky='nsew', pady=8)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        tree = ttk.Treeview(frame, **kwargs)
        tree.grid(row=0, column=0, sticky='nsew')
        scrollbar = ttk.Scrollbar(frame, orient='vertical', command=tree.yview)
        scrollbar.grid(row=0, column=1, sticky='ns')
        tree.configure(yscrollcommand=scrollbar.set)
        return tree

    def action_button(frame, index, **kwargs):
        column = index % 2
        frame.columnconfigure(column, weight=1)
        button = ttk.Button(frame, **kwargs)
        button.grid(row=index // 2, column=column, sticky='ew', padx=3, pady=3)
        return button

    def show_text(box, value):
        box.configure(state='normal')
        box.delete('1.0', 'end')
        box.insert('1.0', value)
        box.configure(state='disabled')

    wallet_tab = ttk.Frame(tabs, padding=12)
    tabs.add(wallet_tab, text='Wallets and backups')
    wallet_tab.columnconfigure(0, weight=1)
    wallet_tab.rowconfigure(1, weight=1)
    network = tk.StringVar(value=next(iter(NETWORKS)))
    ttk.Combobox(wallet_tab, textvariable=network, values=list(NETWORKS), state='readonly', width=34).grid(row=0, column=0, sticky='w')
    wallet_list = request_list(wallet_tab, 1, columns=('network', 'backup'), show='tree headings', height=4)
    wallet_list.heading('#0', text='Wallet address')
    wallet_list.heading('network', text='Network')
    wallet_list.heading('backup', text='Backup')
    wallet_list.column('#0', width=440)

    def refresh_wallets():
        entries = controller.list_wallets()
        wallet_list.delete(*wallet_list.get_children())
        for item in entries:
            wallet_list.insert('', 'end', iid=item.address, text=item.address,
                               values=(item.network, 'Confirmed' if item.backup_confirmed_at else 'Required'))

    def selected_wallet():
        selected = wallet_list.selection()
        if len(selected) != 1:
            raise ValueError('Select one wallet')
        return selected[0]

    def create_wallet():
        if messagebox.askyesno('Create wallet', f'Create a new wallet on {network.get()}?\n\nNo spending or escrow funding is approved.', parent=root):
            address = perform(lambda: controller.create_wallet(network.get()), 'Wallet created. Save and confirm its backup separately.', uncertain_wallet=True)
            if address:
                perform(refresh_wallets, 'Wallet created. Save and confirm its backup separately.')

    def import_wallet():
        dialog = tk.Toplevel(root)
        dialog.title('Import a wallet - private human input')
        dialog.transient(root)
        dialog.grab_set()
        ttk.Label(dialog, text='Network: ' + network.get() + '\nEnter the wallet secret here only. Never paste it into chat.', padding=12).pack()
        entry = ttk.Entry(dialog, show='*', width=66)
        entry.pack(padx=12, pady=8)
        backed_up = tk.BooleanVar(value=False)
        ttk.Checkbutton(dialog, text='I have saved this wallet secret securely outside the agent.', variable=backed_up).pack(padx=12, pady=8)
        def close_import():
            entry.delete(0, 'end')
            dialog.destroy()
            private_closers.remove(close_import)
        private_closers.append(close_import)
        dialog.protocol('WM_DELETE_WINDOW', close_import)

        def submit():
            if not backed_up.get() or not messagebox.askyesno('Approve import', 'Import this wallet on ' + network.get() + '?\nNo spending permission is granted.', parent=dialog):
                return
            secret = entry.get()
            close_import()
            try:
                address = perform(lambda value=secret: controller.import_wallet(value, network.get()), 'Wallet imported; spending approval remains separate.', uncertain_wallet=True)
            finally:
                del secret
            if address:
                perform(refresh_wallets, 'Wallet imported; spending approval remains separate.')
        ttk.Button(dialog, text='Import wallet', command=submit).pack(pady=12)
        entry.focus_set()

    def backup_wallet():
        address = perform(selected_wallet, 'Review the selected wallet before displaying its backup.')
        if not address or not messagebox.askyesno('Display private backup', 'Display the secret for:\n' + address + '\n\nOnly continue in your independent human session. No clipboard copy is provided.', parent=root):
            return
        secret = perform(lambda: controller.backup_secret(address), 'Backup displayed privately. Confirm only after saving it.')
        if secret is None:
            return
        dialog = tk.Toplevel(root)
        dialog.title('Private wallet backup')
        dialog.transient(root)
        dialog.grab_set()
        ttk.Label(dialog, text=address, padding=12).pack()
        box = tk.Text(dialog, height=5, width=75, wrap='word', exportselection=False)
        box.pack(padx=12, pady=8)
        box.insert('1.0', secret)
        box.configure(state='disabled')
        for event in ('<<Copy>>', '<Control-c>', '<Command-c>'):
            box.bind(event, lambda _event: 'break')
        del secret
        ttk.Label(dialog, text='Save this outside the agent. Closing this window does not confirm backup.', padding=12).pack()
        def close():
            box.configure(state='normal')
            box.delete('1.0', 'end')
            dialog.destroy()
            private_closers.remove(close)
        private_closers.append(close)
        dialog.protocol('WM_DELETE_WINDOW', close)
        ttk.Button(dialog, text='Hide backup and close', command=close).pack(pady=12)

    def confirm_backup():
        address = perform(selected_wallet, 'Backup confirmation is separate from displaying it.')
        if address and messagebox.askyesno('Confirm independent backup', 'Have you securely saved the backup for:\n' + address + '\n\noutside the agent?', parent=root):
            confirmed = perform(lambda: controller.confirm_backup(address), 'Backup confirmed; spending permission remains separate.')
            if confirmed:
                perform(refresh_wallets, 'Backup confirmed; spending permission remains separate.')

    wallet_actions = ttk.Frame(wallet_tab)
    wallet_actions.grid(row=2, column=0, sticky='ew')
    wallet_mutation_busy = [False]
    mutation_buttons = []
    def wallet_mutation(action):
        if wallet_mutation_busy[0]:
            return
        wallet_mutation_busy[0] = True
        for button in mutation_buttons:
            button.configure(state='disabled')
        try:
            action()
        finally:
            wallet_mutation_busy[0] = False
            for button in mutation_buttons:
                button.configure(state='normal')
    for index, (label, action) in enumerate([('Refresh', lambda: perform(refresh_wallets)), ('Create wallet', create_wallet), ('Import wallet', import_wallet),
                          ('Show backup', backup_wallet), ('Confirm backup', confirm_backup)]):
        mutation = label in {'Create wallet', 'Import wallet'}
        command = (lambda target=action: wallet_mutation(target)) if mutation else action
        button = action_button(wallet_actions, index, text=label, command=command)
        if mutation:
            mutation_buttons.append(button)

    spending_tab = ttk.Frame(tabs, padding=12)
    tabs.add(spending_tab, text='Spending permissions')
    spending_tab.columnconfigure(0, weight=1)
    spending_tab.rowconfigure(2, weight=1)
    spending_tab.rowconfigure(3, weight=2)
    note(spending_tab, text='Chat can request a change. Only your independent approval can authorize it.\n'
              'For a new wallet, select it in Wallets and backups, then review its initial permissions below.').grid(row=0, column=0, sticky='ew')
    enrollment = ttk.Frame(spending_tab)
    enrollment.grid(row=1, column=0, sticky='ew', pady=6)
    enrollment.columnconfigure(2, weight=1)
    per_payment = tk.StringVar(value='1')
    lifetime = tk.StringVar(value='10')
    ttk.Label(enrollment, text='Maximum per payment (USDC)').grid(row=0, column=0, sticky='w')
    ttk.Entry(enrollment, textvariable=per_payment, width=10).grid(row=0, column=1, padx=4, pady=2)
    ttk.Label(enrollment, text='Total allowance (USDC)').grid(row=1, column=0, sticky='w')
    ttk.Entry(enrollment, textvariable=lifetime, width=10).grid(row=1, column=1, padx=4, pady=2)

    def enroll():
        def review():
            address = selected_wallet()
            single, total = parse_amount(per_payment.get()), parse_amount(lifetime.get())
            return address, single, total, controller.enrollment_review(address, single, total)
        result = perform(review, 'Review the initial wallet permissions. No spending is enabled yet.')
        if not result:
            return
        address, single, total, terms = result
        explanation = 'Enable payments only within these exact terms?\n\n' + enrollment_summary(terms)
        if messagebox.askyesno('Approve initial wallet permissions', explanation, parent=root):
            approved = perform(lambda: controller.enrollment_approve(terms['review_digest'], address, single, total),
                               'Initial permission approval recorded. Check synchronization before paying.')
            if approved:
                perform(refresh_requests, 'Review the approval state below. No escrow was funded.')
    ttk.Button(enrollment, text='Review initial permissions', command=enroll).grid(row=0, column=2, rowspan=2, sticky='e', padx=4)
    requests = request_list(spending_tab, 2, columns=('state',), show='tree headings', height=3)
    requests.heading('#0', text='Approval request')
    requests.heading('state', text='State')
    requests.column('#0', width=600)
    details = text_panel(spending_tab, 3)
    reviewed = {}

    def refresh_requests(entries=None):
        if entries is None:
            entries = controller.spending.list_requests()
        requests.delete(*requests.get_children())
        reviewed.clear()
        show_text(details, 'Select a request to review exact terms.' if entries else 'No spending requests yet. Review initial permissions above, or request a limit change in chat.')
        for item in entries:
            requests.insert('', 'end', iid=item['approval_id'], text=item['approval_id'], values=(item['state'],))

    def select_request(_event=None):
        selected = requests.selection()
        if len(selected) != 1:
            return
        record = perform(lambda: controller.spending.review(selected[0]), 'Review the exact request. No permission has changed.')
        if record:
            reviewed.clear()
            reviewed.update(record)
            show_text(details, spending_summary(record))
    requests.bind('<<TreeviewSelect>>', select_request)

    def decide(approved):
        if not reviewed or reviewed['state'] != 'pending':
            status.set('Select a pending request and review it first.')
            return
        request_id, revision = reviewed['approval_id'], reviewed['revision']
        verb = 'Approve' if approved else 'Reject'
        if messagebox.askyesno(verb + ' exact request', verb + ' this exact spending request?\n\n' + spending_summary(reviewed), parent=root):
            operation = controller.spending.approve if approved else controller.spending.reject
            result = perform(lambda: operation(request_id, revision), 'Request recorded. Check its state before using the new allowance.')
            if result:
                perform(refresh_requests, 'Approval state: ' + result['state'] + '. No escrow deposit was requested.')

    def synchronize():
        if not reviewed or reviewed['state'] != 'approved_pending_sync':
            status.set('Select an approved request waiting for synchronization.')
            return
        request_id = reviewed['approval_id']
        result = perform(lambda: controller.spending.sync(request_id), 'Original approval synchronization attempted.')
        if result:
            perform(refresh_requests, 'Approval state: ' + result['state'] + '. No budget or operation identity was reset.')
    buttons = ttk.Frame(spending_tab)
    buttons.grid(row=4, column=0, sticky='ew')
    for index, (label, action) in enumerate([('Refresh', lambda: perform(refresh_requests)), ('Approve exact change', lambda: decide(True)),
                          ('Reject', lambda: decide(False)), ('Retry original synchronization', synchronize)]):
        action_button(buttons, index, text=label, command=action)

    escrow_tab = ttk.Frame(tabs, padding=12)
    tabs.add(escrow_tab, text='Escrow funding')
    escrow_tab.columnconfigure(0, weight=1)
    escrow_tab.rowconfigure(1, weight=1)
    escrow_tab.rowconfigure(2, weight=2)
    note(escrow_tab, text='Funding moves funds and needs its own approval. Increasing a spending limit never approves a deposit.').grid(row=0, column=0, sticky='ew')
    escrow_queue = request_list(escrow_tab, 1, columns=('state',), show='tree headings', height=3)
    escrow_queue.heading('#0', text='Prepared escrow request')
    escrow_queue.heading('state', text='State')
    escrow_queue.column('#0', width=600)
    queued_escrow = {}
    selected_escrow = []
    escrow_details = text_panel(escrow_tab, 2)
    escrow_review = []
    def refresh_escrow(entries):
        escrow_queue.delete(*escrow_queue.get_children())
        queued_escrow.clear()
        selected_escrow.clear()
        show_text(escrow_details, 'Select a deposit request to review it.' if entries else 'No funding requests yet. Prepared deposits from setup appear here for separate approval.')
        for item in entries:
            queued_escrow[item['identifier']] = item
            escrow_queue.insert('', 'end', iid=item['identifier'], text=item['identifier'], values=(item['state'],))
    def select_escrow(_event=None):
        selection = escrow_queue.selection()
        if len(selection) != 1:
            return
        record = queued_escrow[selection[0]]
        selected_escrow[:] = [record]
        escrow_review.clear()
        show_text(escrow_details, 'State: ' + record['state'] + '\nRequest digest: ' + record['revision']
                  + '\n\n' + escrow_summary(record['request']))
    escrow_queue.bind('<<TreeviewSelect>>', select_escrow)
    def load_escrow():
        name = filedialog.askopenfilename(parent=root, title='Select the original prepared escrow request', filetypes=[('JSON requests', '*.json')])
        if not name:
            return
        escrow_review.clear()
        selected_escrow.clear()
        show_text(escrow_details, '')
        result = perform(lambda: controller.load_escrow(Path(name)), 'Review the exact escrow request below.')
        if result:
            escrow_review.append(result)
            show_text(escrow_details, 'Request digest: ' + result.revision + '\n\n' + json.dumps(json.loads(result.request_json), indent=2, sort_keys=True, ensure_ascii=True)
                      + '\n\nApproval lasts ten minutes. This screen does not sign, submit or repeat a deposit.')
    def approve_escrow():
        if selected_escrow:
            record = selected_escrow[0]
            if record['state'] != 'pending':
                status.set('Select a pending escrow request first.')
                return
            if messagebox.askyesno('Approve exact escrow deposit', 'Approve the exact deposit currently displayed?\n\nRequest: '
                                   + record['revision'] + '\nThis is separate from spending permission.', parent=root):
                result = perform(lambda: controller.approve_escrow_request(record['identifier'], record['revision']),
                                 'Exact deposit approved. The agent can resume this original request; no duplicate deposit is needed.')
                if result:
                    selected_escrow.clear()
                    show_text(escrow_details, 'Exact deposit approval recorded. No transaction was sent by this screen.')
            return
        if not escrow_review:
            status.set('Load and review the original deposit request first.')
            return
        reviewed_escrow = escrow_review[0]
        if messagebox.askyesno('Approve exact escrow deposit', 'Approve the exact deposit currently displayed?\n\nRequest: ' + reviewed_escrow.revision + '\nNo spending-limit change is included.', parent=root):
            approved = perform(lambda: controller.approve_escrow(reviewed_escrow), 'Exact escrow deposit approved for ten minutes. No funds were signed or sent by this screen.')
            if approved:
                escrow_review.clear()
                show_text(escrow_details, 'Approval recorded. Resume the original deposit operation; do not prepare another deposit.')
    escrow_buttons = ttk.Frame(escrow_tab)
    escrow_buttons.grid(row=3, column=0, sticky='ew')
    action_button(escrow_buttons, 0, text='Review prepared deposit', command=load_escrow)
    action_button(escrow_buttons, 1, text='Approve exact deposit', command=approve_escrow)
    if getattr(controller, 'desktop_remote', False):
        def reject_escrow():
            if not selected_escrow or selected_escrow[0]['state'] != 'pending':
                status.set('Select a pending escrow request first.')
                return
            record = selected_escrow[0]
            if messagebox.askyesno('Reject escrow deposit', 'Reject this exact prepared deposit?\n\n' + record['revision'], parent=root):
                result = perform(lambda: controller.reject_escrow_request(record['identifier'], record['revision']),
                                 'Escrow request rejected. No funds were moved.')
                if result:
                    selected_escrow.clear()
                    show_text(escrow_details, 'Escrow request rejected. No funds were moved.')
        action_button(escrow_buttons, 2, text='Reject deposit', command=reject_escrow)
        action_button(escrow_buttons, 3, text='Retry audit synchronization',
                      command=lambda: perform(controller.audit_retry, 'Retrying original local audit records; no wallet action was repeated.'))
    perform(refresh_wallets)
    perform(refresh_requests, 'Ready for independent human review. No payments have been authorized by opening this screen.')
    if getattr(controller, 'desktop_remote', False):
        # Network/IPC work stays off the Tk thread. Custody owns durable receipt
        # retries; displaying or reopening this window grants no permission.
        outcomes = queue.Queue(maxsize=1)
        in_progress = [False]
        last_snapshot = [None]
        last_escrow_snapshot = [None]
        def poll_worker():
            try:
                entries = controller.spending.list_requests()
                try:
                    audit_status = controller.audit_poll()
                except Exception:
                    audit_status = None
                escrow_entries = controller.list_escrow_requests()
                outcomes.put((entries, escrow_entries, audit_status))
            except Exception:
                outcomes.put((None, None, None))
        def poll():
            if not in_progress[0]:
                in_progress[0] = True
                threading.Thread(target=poll_worker, daemon=True).start()
            try:
                entries, escrow_entries, audit_state = outcomes.get_nowait()
            except queue.Empty:
                root.after(200, poll)
                return
            in_progress[0] = False
            if entries is None:
                status.set('Custody connection unavailable. Existing approvals remain unchanged; reconnecting automatically.')
            else:
                snapshot = [(item['approval_id'], item['state'], item['revision'], item.get('delivery_status')) for item in entries]
                if snapshot != last_snapshot[0]:
                    refresh_requests(entries)
                    last_snapshot[0] = snapshot
                    status.set('Approval requests refreshed automatically. Select a pending request to review it.')
                escrow_snapshot = [(item['identifier'], item['state'], item['revision']) for item in escrow_entries]
                if escrow_snapshot != last_escrow_snapshot[0]:
                    refresh_escrow(escrow_entries)
                    last_escrow_snapshot[0] = escrow_snapshot
                visibility.observe(entries, escrow_entries)
                if any(item.get('delivery_status') == 'needs_review' for item in entries):
                    status.set('An approved change still needs synchronization. Its previous limit remains active; use Retry original synchronization.')
                elif audit_state and audit_state.get('counts', {}).get('needs_review', 0):
                    status.set('Local approval history is saved. Some audit deliveries need review; use Retry audit synchronization.')
                elif audit_state is None or audit_state.get('counts', {}).get('pending', 0):
                    status.set('Local approval history is saved. Server audit synchronization is pending; retrying automatically.')
            root.after(5000, poll)
        root.after(1000, poll)
    try:
        root.mainloop()
    finally:
        if previous_wake_handler is not None:
            signal.signal(signal.SIGUSR1, previous_wake_handler)


def launch(settings):
    runtime.require()
    from src.custody.policy import Policy
    from src.custody.spending_approvals import SpendingApprovals
    policy = Policy(settings.get('policy', {}), Path(settings['state_dir']))
    try:
        open_screen(HumanApprovals(policy, SpendingApprovals(policy), max_wallets=settings.get('max_wallets', 16)))
    finally:
        policy.db.close()
