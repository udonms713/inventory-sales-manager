"""販売単価CSVの選択・ひな形保存・更新予定の確認画面。"""

from pathlib import Path
import sqlite3
import demo_paths
import tkinter as tk
from tkinter import filedialog, font, messagebox, ttk

from csv_import import read_sale_price_update_csv, write_sale_price_update_template
from inventory import ValidationError
from stock_gui import show_stock_error


def price_text(price):
    return "未設定（NULL）" if price is None else f"{price:,}円"


def preview_rows(plan):
    return tuple((item.row.code, item.product.name, price_text(item.product.sale_unit_price_yen),
                  price_text(item.after_price), item.row.operation,
                  "変更あり" if item.changed else "変更なし") for item in plan)


def preview_summary(plan):
    changed = sum(item.changed for item in plan)
    cleared = sum(item.changed and item.after_price is None for item in plan)
    return f"対象 {len(plan)}件 ／ 更新 {changed}件（うち未設定化 {cleared}件）／ 変更なし {len(plan) - changed}件"


def choose_sale_price_update(parent):
    dialog = SalePriceCsvDialog(parent)
    parent.wait_window(dialog)
    return dialog.confirmed_plan


class SalePriceCsvDialog(tk.Toplevel):
    """確認時点の更新予定だけを返し、DBへの書込みは親画面へ委譲する。"""

    def __init__(self, parent):
        super().__init__(parent)
        self.plan = ()
        self.confirmed_plan = None
        self._busy = False
        self.title("単価CSV更新")
        self.transient(parent)
        self.geometry("780x430")
        self.minsize(680, 330)
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        body = ttk.Frame(self, padding=12)
        body.grid(sticky="nsew")
        body.columnconfigure(0, weight=1)
        body.rowconfigure(2, weight=1)
        ttk.Label(body, text="既存商品の販売単価だけを更新します。在庫・過去の販売は変更しません。\n"
                  "未設定（NULL）と0円は別の値です。維持・未設定化の単価欄は空欄にしてください。").grid(
                      row=0, column=0, columnspan=2, sticky="w")
        actions = ttk.Frame(body)
        actions.grid(row=1, column=0, columnspan=2, sticky="w", pady=8)
        self.select_button = ttk.Button(actions, text="更新CSVを選択", command=self.select_csv)
        self.select_button.grid(row=0, column=0, padx=(0, 8))
        self.template_button = ttk.Button(actions, text="更新用ひな形を保存", command=self.save_template)
        self.template_button.grid(row=0, column=1)
        columns = ("code", "name", "before", "after", "operation", "change")
        self.tree = ttk.Treeview(body, columns=columns, show="headings", height=10)
        for column, text, width in zip(columns, ("商品コード", "商品名", "現在の販売単価", "更新後の販売単価", "処理", "変更"),
                                       (100, 170, 130, 130, 90, 80)):
            self.tree.heading(column, text=text)
            self.tree.column(column, width=width, minwidth=60, stretch=column == "name")
        self.tree.grid(row=2, column=0, sticky="nsew")
        vertical = ttk.Scrollbar(body, orient="vertical", command=self.tree.yview)
        vertical.grid(row=2, column=1, sticky="ns")
        horizontal = ttk.Scrollbar(body, orient="horizontal", command=self.tree.xview)
        horizontal.grid(row=3, column=0, sticky="ew")
        self.tree.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        self._fit_price_columns(())
        self.status_var = tk.StringVar(self, value="更新CSVを選択し、全商品の更新予定を確認してください。")
        ttk.Label(body, textvariable=self.status_var, wraplength=650).grid(
            row=4, column=0, columnspan=2, sticky="w", pady=8)
        buttons = ttk.Frame(body)
        buttons.grid(row=5, column=0, columnspan=2, sticky="e")
        self.confirm_button = ttk.Button(buttons, text="更新する", command=self.confirm, state="disabled")
        self.confirm_button.grid(row=0, column=0, padx=8)
        self.close_button = ttk.Button(buttons, text="閉じる", command=self.close)
        self.close_button.grid(row=0, column=1)
        for button in (self.select_button, self.template_button, self.confirm_button, self.close_button):
            button.bind("<Double-Button-1>", lambda _event: "break")
            for sequence in ("<Return>", "<KeyRelease-Return>", "<KP_Enter>", "<KeyRelease-KP_Enter>"):
                button.bind(sequence, lambda _event: "break")
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.wait_visibility()
        self.grab_set()
        self.close_button.focus_set()

    def _controls(self):
        for button in (self.select_button, self.template_button, self.close_button):
            button.configure(state="disabled" if self._busy else "normal")
        self.confirm_button.configure(state="normal" if self.plan and not self._busy else "disabled")

    def _fit_price_columns(self, rows):
        """描画と同じ文字列・Tkフォントを測り、価格列を個別に再配分する。"""
        tree = self.tree
        style = ttk.Style(tree)
        name = str(tree.cget("style")) or "Treeview"
        cell_font = font.Font(root=tree, font=style.lookup(name, "font") or "TkDefaultFont")
        heading_font = font.Font(root=tree, font=style.lookup(name + ".Heading", "font") or "TkHeadingFont")

        def insets(style_name):
            padding = [tree.winfo_pixels(str(value)) for value in
                       tree.tk.splitlist(style.lookup(style_name, "padding") or "0")]
            horizontal = 2 * padding[0] if len(padding) < 3 else padding[0] + padding[2]
            border = tree.winfo_pixels(str(style.lookup(style_name, "borderwidth") or 0))
            # テーマ指定の余白に、表示倍率に追従する文字端の余裕を加える。
            return horizontal + 2 * border + max(8, tree.winfo_pixels("6p"))

        cell_insets = insets(name + ".Item")
        heading_insets = insets(name + ".Heading")
        for column, index in (("before", 2), ("after", 3)):
            content = max((cell_font.measure(row[index], displayof=tree) for row in rows), default=0)
            heading = heading_font.measure(tree.heading(column, "text"), displayof=tree)
            width = max(130, content + cell_insets, heading + heading_insets)
            tree.column(column, width=width, minwidth=width)
        tree.xview_moveto(0)

    def select_csv(self):
        if self._busy:
            return
        self._busy = True
        self._controls()
        try:
            path = filedialog.askopenfilename(parent=self, title="単価更新CSVを選択",
                                              filetypes=(("CSVファイル", "*.csv"),))
            if not path:
                return
            self.plan = ()
            self.tree.delete(*self.tree.get_children())
            self._fit_price_columns(())
            self.status_var.set("更新予定を読み込んでいます。")
            demo_paths.check_csv(path)
            self.plan = self.master.store.prepare_sale_price_update(read_sale_price_update_csv(path))
            rows = preview_rows(self.plan)
            self._fit_price_columns(rows)
            for index, values in enumerate(rows):
                self.tree.insert("", "end", iid=str(index), values=values)
            self.status_var.set(preview_summary(self.plan))
        except (ValidationError, sqlite3.Error, OSError, tk.TclError) as exc:
            self.plan = ()
            self.tree.delete(*self.tree.get_children())
            self.status_var.set("読込に失敗しました。CSVを確認して選び直してください。")
            show_stock_error(self, exc)
        finally:
            self._busy = False
            self._controls()

    def save_template(self):
        if self._busy:
            return
        self._busy = True
        self._controls()
        try:
            path = filedialog.asksaveasfilename(parent=self, title="単価更新CSVひな形を保存",
                initialfile="販売単価更新ひな形.csv", defaultextension=".csv",
                filetypes=(("CSVファイル", "*.csv"),), confirmoverwrite=False)
            if not path:
                return
            try:
                demo_paths.check_csv(path)
                stream = Path(path).open("x", encoding="utf-8-sig", newline="")
            except FileExistsError:
                if messagebox.askyesno("上書きの確認", "既存のファイルを上書きしますか？",
                                      parent=self, default="no") is not True:
                    return
                stream = Path(path).open("w", encoding="utf-8-sig", newline="")
            with stream:
                write_sale_price_update_template(stream)
            self.status_var.set("単価更新CSVひな形を保存しました。")
        except OSError as exc:
            self.status_var.set("ひな形を保存できませんでした。")
            show_stock_error(self, exc)
        finally:
            self._busy = False
            self._controls()

    def confirm(self):
        if self._busy or not self.plan:
            return
        self._busy = True
        self._controls()
        accepted = False
        try:
            accepted = messagebox.askyesno("販売単価の一括更新", preview_summary(self.plan) +
                "\n\n販売単価だけを更新しますか？在庫・過去の販売は変更しません。",
                parent=self, default="no") is True
            if accepted:
                self.confirmed_plan = self.plan
                self.destroy()
        finally:
            if not accepted:
                self._busy = False
                self._controls()

    def close(self):
        if not self._busy:
            self.destroy()
