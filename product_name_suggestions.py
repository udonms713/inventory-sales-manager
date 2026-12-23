"""新規登録中の商品名候補を、入力を変更しない非モーダルの一覧で表示する。"""

import sqlite3
import tkinter as tk
from tkinter import font, ttk

from inventory import ValidationError


def candidate_bounds(entry_x, entry_y, entry_width, entry_height,
                     window_width, window_height, desired_height):
    """入力欄を覆わず、ホームの表示領域内に候補を配置する。"""
    margin = 8
    width = min(max(480, entry_width), max(1, window_width - margin * 2))
    x = max(margin, min(entry_x, window_width - margin - width))
    below_y = entry_y + entry_height + 3
    below = max(0, window_height - margin - below_y)
    above = max(0, entry_y - 3 - margin)
    if below >= desired_height or below >= above:
        height = min(desired_height, below)
        y = below_y
    else:
        height = min(desired_height, above)
        y = entry_y - 3 - height
    return x, y, width, height


class ProductNameSuggestions:
    """可変行を追加せず、ホーム内の重ね表示と取消可能なタイマーを管理する。"""

    def __init__(self, root, entry, variable, store, is_new):
        self.root = root
        self.entry = entry
        self.variable = variable
        self.store = store
        self.is_new = is_new
        self.frame = None
        self.tree = None
        self._timer = None
        self._closed = False
        self._rows = None
        self._desired_height = 48
        self._trace = variable.trace_add("write", self.changed)
        self._bindings = []
        for widget, sequence, callback in (
            (entry, "<FocusIn>", self.changed),
            (root, "<Configure>", self._configured),
            (root, "<Unmap>", self._unmapped),
        ):
            identifier = widget.bind(sequence, callback, add="+")
            self._bindings.append((widget, sequence, identifier))

    def changed(self, *_args):
        """古い結果をすぐ隠し、短時間の連続入力を最後の一回にまとめる。"""
        self.hide()
        if not self._closed and self.is_new() and self.variable.get().strip():
            self._timer = self.root.after(180, self._refresh)

    def hide(self):
        if self._timer is not None:
            self.root.after_cancel(self._timer)
            self._timer = None
        if self.frame is not None:
            self.frame.place_forget()
        self._rows = None

    def _build(self):
        if self.frame is not None:
            return
        self.frame = ttk.Frame(self.root, padding=6, relief="solid", borderwidth=1)
        self.frame.columnconfigure(0, weight=1)
        self.frame.rowconfigure(1, weight=1)
        header = ttk.Frame(self.frame)
        header.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 4))
        header.columnconfigure(0, weight=1)
        self.caption = ttk.Label(header, width=1)
        self.caption.grid(row=0, column=0, sticky="ew")
        self.close_button = ttk.Button(header, text="閉じる", width=6,
                                       takefocus=False, command=self.hide)
        self.close_button.grid(row=0, column=1, padx=(4, 0))
        # マウスで閉じても、編集中の入力欄からフォーカスを移さない。
        self.close_button.bind("<Button-1>", self._dismiss)
        self.tree = ttk.Treeview(self.frame, columns=("code", "name", "active"),
                                 show="headings", selectmode="none", takefocus=False,
                                 height=5)
        for key, label, width in (("code", "商品コード", 85),
                                   ("name", "商品名", 280), ("active", "有効／無効", 80)):
            self.tree.heading(key, text=label)
            self.tree.column(key, width=width, minwidth=width, stretch=key == "name")
        self.tree.grid(row=1, column=0, sticky="nsew")
        # 確認専用の一覧なので、行クリックによる選択・入力確定を発生させない。
        self.tree.bind("<Button-1>", lambda _event: "break")
        self.vertical = ttk.Scrollbar(self.frame, orient="vertical", command=self.tree.yview,
                                       takefocus=False)
        self.vertical.grid(row=1, column=1, sticky="ns")
        self.horizontal = ttk.Scrollbar(self.frame, orient="horizontal", command=self.tree.xview,
                                         takefocus=False)
        self.horizontal.grid(row=2, column=0, sticky="ew")
        self.tree.configure(yscrollcommand=self.vertical.set, xscrollcommand=self.horizontal.set)

    def _dismiss(self, _event):
        self.hide()
        return "break"

    def _refresh(self):
        self._timer = None
        query = self.variable.get().strip()
        if (self._closed or not self.is_new() or not query
                or not self.entry.winfo_viewable()):
            self.hide()
            return
        try:
            products = self.store.suggest_product_names(query)
        except (ValidationError, sqlite3.Error, OSError):
            rows = ()
            caption = "候補を取得できません。再試行中です。"
        else:
            rows = tuple((product.code, product.name, "有効" if product.is_active else "無効")
                         for product in products)
            caption = (f"登録済み候補：{len(rows)}件（同名でも登録できます）" if rows
                       else "登録済み候補：0件（一致する商品はありません）")
        self._build()
        self.caption.configure(text=caption)
        if rows != self._rows:
            self.tree.delete(*self.tree.get_children())
            for values in rows:
                self.tree.insert("", "end", values=values)
            text_font = font.nametofont("TkDefaultFont")
            self.tree.column("name", width=max([280] + [text_font.measure(row[1]) + 12
                                                       for row in rows]))
            self._rows = rows
        for widget in (self.tree, self.vertical, self.horizontal):
            if rows:
                widget.grid()
            else:
                widget.grid_remove()
        self._desired_height = 200 if rows else 48
        if self._position():
            # 表示中だけ再取得し、別接続による無効化なども古いまま表示し続けない。
            self._timer = self.root.after(1200, self._refresh)

    def _position(self):
        x, y, width, height = candidate_bounds(
            self.entry.winfo_rootx() - self.root.winfo_rootx(),
            self.entry.winfo_rooty() - self.root.winfo_rooty(),
            self.entry.winfo_width(), self.entry.winfo_height(),
            self.root.winfo_width(), self.root.winfo_height(), self._desired_height,
        )
        if height <= 0:
            self.hide()
            return False
        self.frame.place(x=x, y=y, width=width, height=height)
        self.frame.lift()
        return True

    def _configured(self, event):
        if (event.widget in (self.root, self.entry) and self.frame is not None
                and self.frame.winfo_manager() == "place"):
            self._position()

    def _unmapped(self, event):
        if event.widget in (self.root, self.entry):
            self.hide()

    def close(self):
        """終了時に、この補助機能が追加した監視とタイマーだけを解除する。"""
        if self._closed:
            return
        self._closed = True
        self.hide()
        self.variable.trace_remove("write", self._trace)
        for widget, sequence, identifier in self._bindings:
            widget.unbind(sequence, identifier)
        self._bindings.clear()
        if self.frame is not None:
            self.frame.destroy()
            self.frame = None
