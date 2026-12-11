"""Tk controls for the background release checker and installer."""
from queue import Empty, Queue
from threading import Thread
import logging
import os
import platform
import subprocess
import tkinter as tk
import webbrowser

from .updater import InstallResult, REPO, check_latest, install_release, read_skipped, skip_release, version_key


def reveal_folder(folder):
    if platform.system() == "Windows":
        os.startfile(folder)
    else:
        tool = "/usr/bin/open" if platform.system() == "Darwin" else "xdg-open"
        subprocess.Popen([tool, str(folder)])


class UpdatePanel:
    def __init__(self, viewer):
        self.viewer = viewer
        self.events = Queue()
        self.skipped = read_skipped()
        self.release = None
        self.dialog = None
        self.checking = False
        self.manual_check = False
        self.installing = False
        self.installed = False
        self.notice = None

    def build(self, top):
        self.button = self.viewer.button(top, "", self.click)
        self.button.pack(side="right", padx=(0, 5))
        self.paint_button()

    def paint_button(self):
        v = self.viewer
        text = v.t("update.check")
        if self.checking:
            text = v.t("update.checking")
        elif self.installing:
            text = v.t("update.installing")
        elif self.installed:
            text = v.t("update.restart_button")
        elif self.release:
            text = v.t("update.available", version=self.release.tag)
        highlighted = bool(self.release or self.installed) and not self.installing
        self.button.configure(text=text, bg=v.colors.primary if highlighted else v.colors.raised,
                              activebackground=v.colors.primary if highlighted else v.colors.hover,
                              fg=v.colors.primary_text if highlighted else v.colors.text,
                              activeforeground=v.colors.primary_text if highlighted else v.colors.text,
                              state="disabled" if self.installing else "normal")

    def start_check(self, manual=False):
        if self.installing or self.installed:
            return
        self.manual_check |= manual
        if self.checking:
            return
        self.checking = True
        self.paint_button()

        def check():
            self.events.put(("checked", check_latest()))

        Thread(target=check, daemon=True, name="gex-update-check").start()

    def click(self):
        if self.release:
            self.open_dialog()
        elif not self.installing:
            self.start_check(manual=True)

    def open_dialog(self):
        if self.dialog and self.dialog.winfo_exists():
            self.dialog.lift()
            return
        v = self.viewer
        self.dialog = tk.Toplevel(v.window, bg=v.colors.panel)
        self.dialog.transient(v.window)
        self.dialog.resizable(True, True)
        self.dialog.minsize(515, 270)
        self.dialog.geometry("680x375")
        self.render_dialog()

    def render_dialog(self):
        if not self.dialog or not self.dialog.winfo_exists():
            return
        v = self.viewer
        t, colors, release = v.t, v.colors, self.release
        self.dialog.title(t("update.available", version=release.tag))
        self.dialog.configure(bg=colors.panel)
        for child in self.dialog.winfo_children():
            child.destroy()
        body = tk.Frame(self.dialog, bg=colors.panel)
        body.pack(padx=14, pady=12, fill="both", expand=True)
        v.label(body, t("update.available", version=release.tag), size=13, bold=True).pack(fill="x", pady=(0, 8))
        panel = tk.Frame(body, bg=colors.card)
        panel.pack(fill="both", expand=True)
        scrollbar = tk.Scrollbar(panel)
        scrollbar.pack(side="right", fill="y")
        summary = tk.Text(panel, height=9, wrap="word", bg=colors.card, fg=colors.text, relief="flat",
                          padx=8, pady=6, font=(v.font, 10), yscrollcommand=scrollbar.set)
        summary.insert("1.0", release.notes or t("update.no_notes"))
        summary.configure(state="disabled")
        summary.pack(side="left", fill="both", expand=True)
        scrollbar.configure(command=summary.yview)
        if self.notice:
            message = t(self.notice[0], **self.notice[1])
            v.label(body, message, size=9, justify="left", wraplength=620).pack(fill="x", pady=(6, 0))
        elif not self.can_install():
            v.label(body, t("update.visit_for_package"), size=9, fg=colors.muted, justify="left",
                    wraplength=620).pack(fill="x", pady=(6, 0))
        actions = tk.Frame(body, bg=colors.panel)
        actions.pack(fill="x", pady=(10, 0))
        v.button(actions, t("update.install"), self.begin_install, primary=True,
                 state="normal" if self.can_install() and not self.installing and not self.installed
                 else "disabled").pack(side="left")
        v.button(actions, t("update.release"), lambda: webbrowser.open(release.page)).pack(side="left", padx=7)
        v.button(actions, t("update.skip"), self.skip,
                 state="disabled" if self.installing or self.installed else "normal").pack(side="right")

    def can_install(self):
        return bool(self.release and self.release.asset and self.release.asset.sha256)

    def skip(self):
        self.skipped = version_key(self.release.tag)
        skip_release(self.release)
        self.dialog.destroy()
        self.dialog = None
        self.release = self.notice = None
        self.paint_button()

    def begin_install(self):
        if self.installing or self.installed or not self.can_install():
            return
        self.installing = True
        self.notice = ("update.installing", {})
        self.paint_button()
        self.render_dialog()
        release = self.release
        settings = self.viewer.settings

        def install():
            try:
                result = install_release(release, (settings.path, settings.data_dir))
            except Exception:
                logging.exception("Unexpected updater failure")
                result = InstallResult("failed")
            self.events.put(("installed", result))

        Thread(target=install, daemon=True, name="gex-update-install").start()

    def tick(self):
        while True:
            try:
                kind, result = self.events.get_nowait()
            except Empty:
                return
            if kind == "checked":
                self.finish_check(*result)
            else:
                self.finish_install(result)

    def finish_check(self, success, release):
        v = self.viewer
        manual = self.manual_check
        self.manual_check = self.checking = False
        if release and (manual or version_key(release.tag) != self.skipped):
            self.release = release
            self.notice = None
            if manual:
                self.open_dialog()
        elif manual:
            v.set_status("update.current" if success else "update.unavailable", v.colors.muted)
        self.paint_button()

    def finish_install(self, result):
        v = self.viewer
        self.installing = False
        self.installed = result.state == "installed"
        key = "update." + result.state
        values = {"folder": str(result.folder)} if result.state == "rollback" else {}
        self.notice = key, values
        if result.state == "manual":
            try:
                reveal_folder(result.folder)
            except OSError:
                webbrowser.open(self.release.page if self.release else REPO + "/releases/latest")
        self.paint_button()
        self.render_dialog()
        # Keep the result visible even if the user dismissed the download dialog.
        if not self.dialog or not self.dialog.winfo_exists():
            self.open_dialog()
