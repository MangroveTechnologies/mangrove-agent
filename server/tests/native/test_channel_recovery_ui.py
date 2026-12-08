"""Native channel recovery controls with synthetic inventory; no real wallet I/O."""
import os
import time
import unittest
from unittest.mock import patch
from test_approval_layout import SyntheticGuide


@unittest.skipUnless(os.environ.get('MANGROVE_NATIVE_UI_TEST') == '1', 'Opt-in native test')
class ChannelRecoveryTests(unittest.TestCase):
    def test_reviewed_channel_cannot_be_selected_and_ready_channel_waits_for_ack(self):
        import tkinter as tk
        from tkinter import ttk
        from src.custody import approval_ui
        root = tk.Tk()
        controller = SyntheticGuide()
        old, ready = '0x'+'11'*32, '0x'+'22'*32
        controller.snapshot.update(channel_id=old,channel_inventory={'state':'verified','channels':[
            dict(channel_id=old,state='review',can_select=False,available_micro_usd=5999999),
            dict(channel_id=ready,state='ready',can_select=True,available_micro_usd=4854999)]},
            wallet_selection=dict(token='original',wallet=controller.wallet.address,state='ready'))
        controller.open_claude=lambda *args: self.fail('Channel selection must not launch Claude')
        def select(identifier,channel,token):
            self.assertEqual(channel,ready)
            self.assertEqual(token,'original')
            controller.calls.append(('select_channel',channel))
            controller.snapshot.update(channel_id=channel,plan=None,balance=None)
            controller.snapshot['wallet_selection'].update(token='changed',state='switching')
            return controller.guided_status()
        controller.guided_select_channel=select
        def children(w):
            for child in w.winfo_children():
                yield child
                yield from children(child)
        def button(text):
            return next((w for w in children(root) if isinstance(w,ttk.Button) and w.winfo_ismapped()
                         and w.cget('text')==text),None)
        def pump(condition):
            until=time.monotonic()+8
            while time.monotonic()<until:
                root.update()
                if condition(): return
                time.sleep(.01)
            self.fail('Native channel selection did not reach expected state')
        def check():
            pump(lambda: button('Escrow channels') is not None)
            self.assertTrue(button('Open Claude').instate(['disabled']))
            button('Escrow channels').invoke()
            pump(lambda: button('Use this channel') is not None)
            tree=next(w for w in children(root) if isinstance(w,ttk.Treeview) and w.winfo_ismapped())
            tree.selection_set(old);root.update()
            self.assertTrue(button('Use this channel').instate(['disabled']))
            tree.selection_set(ready);root.update()
            destination=os.environ.get('MANGROVE_UI_ARTIFACT_DIR')
            if destination:
                from pathlib import Path
                from own_view_render import capture_root
                window=tree.winfo_toplevel()
                window.title('Synthetic escrow channel recovery')
                Path(destination).mkdir(parents=True,exist_ok=True)
                capture_root(window,Path(destination)/'channel-recovery.png')
            self.assertFalse(button('Use this channel').instate(['disabled']))
            button('Use this channel').invoke()
            pump(lambda: ('select_channel',ready) in controller.calls and button('Use this channel') is None)
            self.assertTrue(button('Open Claude').instate(['disabled']))
            controller.snapshot['wallet_selection']['state']='ready'
            pump(lambda: not button('Open Claude').instate(['disabled']))
        root.mainloop=check
        try:
            with patch.object(tk,'Tk',return_value=root), patch.object(approval_ui,'confirm_review',return_value=True):
                approval_ui.open_screen(controller)
        finally:
            try: root.destroy()
            except tk.TclError: pass

    def test_background_recovery_requires_no_dialog_and_waits_for_ack(self):
        import tkinter as tk
        from tkinter import ttk
        from src.custody import approval_ui
        root=tk.Tk(); controller=SyntheticGuide()
        old,ready='0x'+'11'*32,'0x'+'22'*32
        controller.snapshot.update(channel_id=old,channel_inventory={'state':'verified','channels':[
            dict(channel_id=old,state='review',can_select=False,available_micro_usd=5999999),
            dict(channel_id=ready,state='ready',can_select=True,available_micro_usd=4854999)]},
            wallet_selection=dict(token='original',wallet=controller.wallet.address,state='ready'))
        controller.open_claude=lambda *args:self.fail('Background refresh must not launch Claude')
        controller.guided_select_channel=lambda *args:self.fail('No manual channel request expected')
        def refresh():
            controller.calls.append(('background_balance',))
            time.sleep(.15)  # Simulate I/O: the UI event loop must keep painting.
            controller.snapshot.update(channel_id=ready)
            controller.snapshot['wallet_selection'].update(token='recovered',state='switching')
            return controller.guided_status()
        controller.guided_balance=refresh
        def children(w):
            for child in w.winfo_children():
                yield child
                yield from children(child)
        def launch():
            return next((w for w in children(root) if isinstance(w,ttk.Button)
                and w.winfo_ismapped() and w.cget('text')=='Open Claude'),None)
        ticks=[]
        def tick():
            ticks.append(time.monotonic());root.after(10,tick)
        def pump(condition):
            until=time.monotonic()+8
            while time.monotonic()<until:
                root.update()
                if condition(): return
                time.sleep(.005)
            self.fail('Background recovery did not reach expected state')
        def check():
            tick()
            pump(lambda:controller.snapshot['channel_id']==ready and launch() is not None)
            self.assertTrue(launch().instate(['disabled']))
            self.assertFalse(any(isinstance(w,tk.Toplevel) and w.winfo_ismapped() for w in children(root)))
            controller.snapshot['wallet_selection']['state']='ready'
            pump(lambda:not launch().instate(['disabled']))
            self.assertEqual(controller.calls.count(('background_balance',)),1)
            self.assertLess(max(b-a for a,b in zip(ticks,ticks[1:])),.25)
        root.mainloop=check
        try:
            with patch.object(tk,'Tk',return_value=root),patch.object(approval_ui,'confirm_review',side_effect=AssertionError('No approval dialog')):
                approval_ui.open_screen(controller)
        finally:
            try:root.destroy()
            except tk.TclError:pass
