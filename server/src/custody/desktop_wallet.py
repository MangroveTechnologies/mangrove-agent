"""Public wallet selection and dedicated human-only private wallet operations.

Native secrets use a separate bounded pipe; never public projections or argv.
"""
from src.custody.desktop_view import address, snapshot
from src.custody.human_approvals import NETWORKS


def validate(controller, payload):
    controller.require_role()
    fields = {'create': {'chainId'}, 'import': {'chainId'}, 'backup': {'chainId', 'address'},
              'confirm': {'chainId', 'address'}, 'select': {'chainId', 'address', 'token'},
              'retry': {'chainId', 'address', 'token'}}
    if not isinstance(payload, dict) or payload.get('operation') not in fields:
        raise ValueError('Unsupported wallet action')
    operation = payload['operation']
    if set(payload) != fields[operation] | {'operation'}:
        raise ValueError('Unexpected wallet action fields')
    current = controller.guided_status()
    chain = payload['chainId']
    if type(chain) is not int or chain != current['chain_id']:
        raise ValueError('Network changed; refresh the wallet list')
    network = next((name for name, (_, value) in NETWORKS.items() if value == chain), None)
    if not network:
        raise ValueError('Unsupported wallet network')
    wallet = None
    if 'address' in payload:
        target = address(payload['address'])
        if not target:
            raise ValueError('Invalid wallet address')
        wallet = next((w for w in controller.list_wallets()
                       if address(w.address) == target and w.chain == 'evm' and w.chain_id == chain), None)
        if wallet is None:
            raise ValueError('Wallet is not in custody on this network')
    if operation in {'select', 'retry'}:
        if payload['token'] != current['wallet_selection']['token']:
            raise ValueError('Wallet selection changed; refresh before selecting')
        if operation == 'retry' and address(payload['address']) != current['selected_wallet']:
            raise ValueError('Retry only the currently selected wallet')
    return network, wallet


def dispatch(controller, payload):
    """Public selection only. Private operations cannot execute via this adapter."""
    validate(controller, payload)
    if payload['operation'] == 'select':
        controller.guided_select_checked(payload['address'], payload['token'])
        return {'state': 'completed', 'snapshot': snapshot(controller, refresh=True)}
    if payload['operation'] == 'retry':
        controller.guided_selection_retry(payload['token'])
        return {'state': 'completed', 'snapshot': snapshot(controller)}
    raise ValueError('A separate private human dialog is required')


def perform_private(controller, payload, *, secret=None):
    """Called by protected human interfaces after explicit user confirmation."""
    network, wallet = validate(controller, payload)
    operation = payload['operation']
    if operation == 'create':
        return controller.create_wallet(network)
    if operation == 'import':
        if not isinstance(secret, str) or not secret.strip() or len(secret) > 4096:
            raise ValueError('Enter a recovery phrase or private key in the private dialog')
        return controller.import_wallet(secret, network)
    if operation == 'backup':
        return controller.backup_secret(wallet.address)
    if operation == 'confirm':
        if not wallet.backup_confirmed_at:
            controller.confirm_backup(wallet.address)
        return wallet.address
    raise ValueError('Unsupported private action')


def dispatch_private(controller, payload):
    """Dedicated protected-app pipe; never called by public wallet/agent APIs.

    Only the enrolled human UID can initialize this controller. The immutable
    native app collects the explicit action. Secrets are neither argv nor files.
    """
    controller.require_role()
    if not isinstance(payload, dict):
        raise ValueError('Invalid private request')
    request = dict(payload)
    secret = request.pop('secret', None)
    operation = request.get('operation')
    if operation not in {'create', 'import', 'backup', 'confirm'}:
        raise ValueError('Invalid private operation')
    if (operation == 'import') != ('secret' in payload):
        raise ValueError('Unexpected secret field')
    result = perform_private(controller, request, secret=secret)
    if operation == 'backup':
        if not isinstance(result, str) or not result or len(result) > 4096:
            raise ValueError('Invalid recovery response')
        return {'state': 'completed', 'secret': result}
    target = address(result)
    if not target:
        raise ValueError('Invalid wallet response')
    return {'state': 'completed', 'address': target}


def open_private(controller, payload):
    """Focused protected Tk surface; only human input can start a wallet action."""
    import queue
    import threading
    import tkinter as tk
    from tkinter import messagebox, ttk

    from src.custody.private_ui import open_secret_dialog

    network, wallet = validate(controller, payload)
    operation = payload['operation']
    if operation not in {'create', 'import', 'backup', 'confirm'}:
        raise ValueError('Unsupported private dialog')
    root = tk.Tk()
    root.title('Mangrove · Private wallet action')
    root.geometry('650x420')
    root.minsize(520, 360)
    root.report_callback_exception = lambda *_: None  # Never emit secret-bearing callback diagnostics.
    body = ttk.Frame(root, padding=24)
    body.pack(fill='both', expand=True)
    titles = {'create': 'Create wallet', 'import': 'Import wallet',
              'backup': 'View recovery phrase', 'confirm': 'Confirm backup'}
    ttk.Label(body, text=titles[operation], font=('TkDefaultFont', 20, 'bold')).pack(anchor='w')
    ttk.Label(body, text=network, padding=(0, 12)).pack(anchor='w')
    if wallet:
        ttk.Label(body, text=wallet.address, wraplength=560).pack(anchor='w')
    info = tk.StringVar(value='No spending permission or escrow deposit is approved by this action.')
    ttk.Label(body, textvariable=info, wraplength=560).pack(anchor='w', pady=12)
    entry = None
    reveal = None
    saved = tk.BooleanVar(value=False)
    if operation == 'import':
        ttk.Label(body, text='Recovery phrase or private key — enter here only, never in chat').pack(anchor='w')
        secret_row = ttk.Frame(body)
        secret_row.pack(fill='x', pady=12)
        entry = ttk.Entry(secret_row, show='*', exportselection=False, width=48)
        entry.pack(side='left', fill='x', expand=True)
        def toggle():
            hidden = bool(entry.cget('show'))
            entry.configure(show='' if hidden else '*')
            reveal.configure(text='Hide' if hidden else 'Show')
        reveal = ttk.Button(secret_row, text='Show', command=toggle)
        reveal.pack(side='right', padx=(8, 0))
    if operation in {'import', 'confirm'}:
        ttk.Checkbutton(body, text='I have securely saved an independent backup.', variable=saved).pack(anchor='w', pady=12)
    private_closers = []
    result = queue.Queue(maxsize=1)
    busy, finished, closed, close_pending = [False], [False], [False], [False]

    def close():
        if closed[0]:
            return
        if entry is not None:
            entry.delete(0, 'end')
        for closer in list(private_closers):
            closer()
        if busy[0]:
            close_pending[0] = True
            info.set('Waiting for the original request. Closing does not cancel a submitted action.')
            return
        closed[0] = True
        root.destroy()

    def submit():
        if busy[0] or finished[0]:
            return
        if operation in {'import', 'confirm'} and not saved.get():
            info.set('Confirm your independent backup first.')
            return
        value = entry.get() if entry is not None else None
        if operation == 'import' and (not value or not value.strip() or len(value) > 4096):
            info.set('Enter a valid recovery phrase or private key here.')
            return
        explanation = (f'{titles[operation]} on {network}?' +
                       ('\n\n' + wallet.address if wallet else '') +
                       ('\n\nAnyone with the recovery information can control this wallet.' if operation == 'backup' else
                        '\n\nNo spending permission or funding is approved.'))
        if not messagebox.askyesno(titles[operation], explanation, parent=root):
            return
        busy[0] = True
        approve.configure(state='disabled')
        if entry is not None:
            entry.delete(0, 'end')
            entry.configure(state='disabled', show='*')
            reveal.configure(state='disabled')
        info.set('Checking the protected custody request…')
        def work(private_value):
            try:
                response = perform_private(controller, payload, secret=private_value)
                result.put((True, response))
            except Exception:  # noqa: BLE001 -- no raw errors or secrets leave this surface
                result.put((False, None))
            finally:
                private_value = None
        threading.Thread(target=work, args=(value,), daemon=True).start()
        value = None

    def poll():
        if closed[0]:
            return
        try:
            ok, response = result.get_nowait()
        except queue.Empty:
            root.after(100, poll)
            return
        busy[0] = False
        finished[0] = True
        if close_pending[0]:
            response = None
            close()
            return
        if not ok:
            info.set('The outcome could not be confirmed. Check the wallet list before starting another action. Nothing was retried.')
        elif operation == 'backup':
            open_secret_dialog(root, response, wallet.address, private_closers)
            info.set('Recovery information is visible only in the private window. Confirmation is a separate action.')
        elif operation in {'create', 'import'}:
            public = address(response)
            info.set('Wallet added: ' + (public or 'Check the wallet list') + '\nReturn to Wallets to confirm its backup and select it.')
        else:
            info.set('Backup confirmed. Return to Wallets to continue setup.')
        response = None
        done.configure(text='Done')

    actions = ttk.Frame(body)
    actions.pack(side='bottom', fill='x', pady=16)
    approve = ttk.Button(actions, text=titles[operation], command=submit)
    approve.pack(side='right')
    done = ttk.Button(actions, text='Cancel', command=close)
    done.pack(side='right', padx=12)
    root.protocol('WM_DELETE_WINDOW', close)
    root.bind('<Escape>', lambda _: close())
    root.after(100, poll)
    root.after(480000, close)
    root.lift()
    done.focus_set()
    try:
        root.mainloop()
    finally:
        if not closed[0]:
            close()
