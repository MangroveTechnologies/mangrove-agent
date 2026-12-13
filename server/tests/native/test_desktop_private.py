"""Native batch-5 private dialogs with synthetic controllers only."""
import os
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch


@unittest.skipUnless(os.environ.get('MANGROVE_NATIVE_UI_TEST') == '1', 'Opt-in synthetic native UI test')
class PrivateDesktopTests(unittest.TestCase):
    def controller(self):
        c = Mock()
        c.guided_status.return_value = {'chain_id': 84532}
        c.list_wallets.return_value = [SimpleNamespace(address='0x'+'11'*20, chain='evm', chain_id=84532, backup_confirmed_at=0)]
        c.import_wallet.return_value = '0x'+'11'*20
        c.backup_secret.return_value = 'SYNTHETIC PRIVATE TEST VALUE NOT A WALLET'
        return c

    def run_dialog(self, operation, check):
        import tkinter as tk
        from tkinter import ttk

        from src.custody.desktop_wallet import open_private
        root = tk.Tk()
        c = self.controller()
        errors = []
        started = time.monotonic()
        def children(widget):
            for child in widget.winfo_children():
                yield child
                yield from children(child)
        def button(text):
            return next(w for w in children(root) if isinstance(w, ttk.Button) and w.cget('text') == text)
        def tick():
            try:
                if time.monotonic() - started > 8:
                    self.fail('Private test dialog did not finish')
                if check(root, c, list(children(root)), button):
                    return
            except Exception as error:
                errors.append(error)
                try:
                    button('Cancel').invoke()
                except Exception:
                    root.destroy()
                return
            root.after(30, tick)
        root.after(100, tick)
        payload = {'operation': operation, 'chainId': 84532}
        if operation == 'backup':
            payload['address'] = '0x'+'11'*20
        with patch.object(tk, 'Tk', return_value=root), patch('tkinter.messagebox.askyesno', return_value=True):
            open_private(c, payload)
        if errors:
            raise errors[0]
        return c

    def test_import_is_masked_confirmed_once_and_cleared(self):
        from tkinter import ttk
        stage = [0]
        entries = []
        def check(root, c, widgets, button):
            if stage[0] == 0:
                c.import_wallet.assert_not_called()
                entry = next(w for w in widgets if isinstance(w, ttk.Entry))
                entries.append(entry)
                self.assertEqual(entry.cget('show'), '*')
                button('Show').invoke()
                self.assertEqual(entry.cget('show'), '')
                button('Hide').invoke()
                self.assertEqual(entry.cget('show'), '*')
                entry.insert(0, 'SYNTHETIC-NOT-A-REAL-KEY')
                button('Import wallet').invoke()
                c.import_wallet.assert_not_called()  # Independent-backup checkbox is required.
                next(w for w in widgets if isinstance(w, ttk.Checkbutton)).invoke()
                button('Import wallet').invoke()
                button('Import wallet').invoke()
                self.assertEqual(entry.get(), '')
                stage[0] = 1
            elif any(isinstance(w, ttk.Button) and w.cget('text') == 'Done' for w in widgets):
                c.import_wallet.assert_called_once_with('SYNTHETIC-NOT-A-REAL-KEY', 'Base Sepolia (test funds)')
                c.confirm_backup.assert_not_called()
                button('Done').invoke()
                return True
            return False
        self.run_dialog('import', check)

    def test_recovery_starts_masked_and_requires_explicit_reveal(self):
        import tkinter as tk
        stage = [0]
        def check(root, c, widgets, button):
            if stage[0] == 0:
                c.backup_secret.assert_not_called()
                button('View recovery phrase').invoke()
                stage[0] = 1
            else:
                boxes = [w for w in widgets if isinstance(w, tk.Text)]
                if not boxes:
                    return False
                text = boxes[0].get('1.0', 'end')
                self.assertNotIn('SYNTHETIC', text)
                button('Show').invoke()
                self.assertIn('SYNTHETIC', boxes[0].get('1.0', 'end'))
                c.backup_secret.assert_called_once_with('0x'+'11'*20)
                button('Close').invoke()
                button('Done').invoke()
                return True
            return False
        self.run_dialog('backup', check)

    def test_private_backup_starts_masked_and_copy_cleanup_preserves_other_content(self):
        import tkinter as tk
        from tkinter import ttk
        from src.custody.private_ui import open_secret_dialog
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
