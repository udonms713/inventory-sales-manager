"""取消・在庫調整の通知と、SQLを持たない在庫調整画面。"""

import re
import sqlite3
import tkinter as tk
from tkinter import messagebox, ttk

from inventory import (ADJUSTMENT_REASONS, MAX_INTEGER, ConflictError, ValidationError,
                       adjustment_reason)
from schema import DatabaseBusyError, DB_BUSY_MESSAGE


MAX_ADJUSTMENT_QUANTITY = 10_000


def parse_adjustment_quantity(value):
    if not isinstance(value, str) or re.fullmatch(r"[+-]?[0-9]+", value) is None:
        raise ValidationError("調整数量は半角数字で入力してください（先頭の+/-のみ使用できます）。")
    digits = value.lstrip("+-").lstrip("0") or "0"
    limit = str(MAX_ADJUSTMENT_QUANTITY)
    if len(digits) > len(limit) or (len(digits) == len(limit) and digits > limit):
        raise ValidationError(f"1回の調整数量は絶対値{MAX_ADJUSTMENT_QUANTITY:,}個以下にしてください。")
    quantity = int(digits)
    if not quantity:
        raise ValidationError("調整数量は0以外にしてください。")
    return -quantity if value.startswith("-") else quantity


def _is_busy_error(exc):
    return isinstance(exc, DatabaseBusyError) or (
        isinstance(exc, sqlite3.Error)
        and (getattr(exc, "sqlite_errorcode", 0) & 255) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
    )


def is_uncertain_stock_error(exc):
    return not isinstance(exc, ValidationError) and not _is_busy_error(exc)


def show_stock_error(parent, exc, *, saving=False):
    if isinstance(exc, ValidationError):
        message = ("現在庫が不足しているため、入荷を取り消せません。"
                   if getattr(exc, "reason_code", None) == "NEGATIVE_STOCK" else str(exc))
    elif _is_busy_error(exc):
        message = DB_BUSY_MESSAGE
    elif saving:
        message = ("保存結果を確認できません。二重実行を避け、履歴と最新の在庫を確認してください。"
                   "確認後に画面を読み込み直してください。")
    else:
        message = "データを取得できませんでした。DBの接続状態を確認して、読み込み直してください。"
    parent.status_var.set(message)
    messagebox.showerror("入力・保存エラー", message, parent=parent)


class AdjustmentWindow(tk.Toplevel):
    def __init__(self, parent, code):
        super().__init__(parent)
        self.app = parent
        self.store = parent.store
        self.code = code
        self.product = None
        self._busy = False
        self._uncertain = False
        self.title("在庫調整")
        self.transient(parent)
        self.resizable(False, False)
        self.product_var = tk.StringVar(self)
        self.stock_var = tk.StringVar(self)
        self.quantity_var = tk.StringVar(self)
        self.reason_var = tk.StringVar(self)
        self.reason_text_var = tk.StringVar(self)
        self.preview_var = tk.StringVar(self)
        self.status_var = tk.StringVar(self)
        self.reason_codes = {label: code for code, label in ADJUSTMENT_REASONS.items()}
        body = ttk.Frame(self, padding=18)
        body.grid(sticky="nsew")
        body.columnconfigure(1, weight=1)
        for row, (label, variable) in enumerate((
            ("商品コード・商品名", self.product_var), ("現在庫（個）", self.stock_var),
        )):
            ttk.Label(body, text=label).grid(row=row, column=0, sticky="w", padx=(0, 18), pady=5)
            ttk.Label(body, textvariable=variable).grid(row=row, column=1, sticky="w", pady=5)
        ttk.Label(body, text="調整数量（符号付き数量）").grid(row=2, column=0, sticky="w", pady=5)
        self.quantity_entry = ttk.Entry(body, textvariable=self.quantity_var, width=30)
        self.quantity_entry.grid(row=2, column=1, sticky="ew", pady=5)
        ttk.Label(body, text="調整理由").grid(row=3, column=0, sticky="w", pady=5)
        reasons = ttk.Frame(body)
        reasons.grid(row=3, column=1, sticky="ew", pady=5)
        reasons.columnconfigure(1, weight=1)
        self.reason_combo = ttk.Combobox(reasons, textvariable=self.reason_var, state="readonly",
                                         values=tuple(self.reason_codes), width=10)
        self.reason_combo.grid(row=0, column=0, padx=(0, 6))
        self.reason_text_entry = ttk.Entry(reasons, textvariable=self.reason_text_var, width=20,
                                           state="disabled")
        self.reason_text_entry.grid(row=0, column=1, sticky="ew")
        ttk.Label(body, text="調整後の予定在庫（参考）").grid(row=4, column=0, sticky="w", pady=5)
        ttk.Label(body, textvariable=self.preview_var).grid(row=4, column=1, sticky="w", pady=5)
        ttk.Label(body, text=f"正数で増加、負数で減少。1回の上限は{MAX_ADJUSTMENT_QUANTITY:,}個です。"
                  ).grid(row=5, column=0, columnspan=2, sticky="w", pady=8)
        buttons = ttk.Frame(body)
        buttons.grid(row=6, column=0, columnspan=2, sticky="e", pady=8)
        self.refresh_button = ttk.Button(buttons, text="読み込み直す", command=self.reload_product)
        self.refresh_button.grid(row=0, column=0, padx=5)
        self.save_button = ttk.Button(buttons, text="確認して調整", command=self.save_adjustment)
        self.save_button.grid(row=0, column=1, padx=5)
        self.close_button = ttk.Button(buttons, text="閉じる", command=self._close)
        self.close_button.grid(row=0, column=2, padx=5)
        ttk.Label(body, textvariable=self.status_var, wraplength=560).grid(
            row=7, column=0, columnspan=2, sticky="w", pady=8)
        self.quantity_var.trace_add("write", self._update_preview)
        self.reason_var.trace_add("write", self._reason_changed)
        # messageboxは別のウィンドウなので標準の「いいえ」選択を維持する。
        from history_gui import _isolate_enter
        _isolate_enter(self, lambda: None)
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.reload_product()
        parent.ime_input.register_window(self, (self.quantity_entry,))
        self.quantity_entry.focus_set()

    def _close(self):
        if not self._busy:
            self.destroy()

    def _buttons(self):
        self.save_button.configure(state="disabled" if self._busy or self._uncertain
                                   or self.product is None or not self.product.is_active else "normal")
        self.refresh_button.configure(state="disabled" if self._busy else "normal")
        self.quantity_entry.configure(state="disabled" if self._busy or self._uncertain else "normal")
        self.reason_combo.configure(state="disabled" if self._busy or self._uncertain else "readonly")
        self.reason_text_entry.configure(state="normal" if not self._busy and not self._uncertain
                                         and self.reason_var.get() == "その他" else "disabled")
        self.close_button.configure(state="disabled" if self._busy else "normal")

    def _reason_changed(self, *_args):
        self.reason_text_var.set("")
        self._buttons()

    def _display_product(self, product):
        self.product = product
        self.product_var.set(f"{product.code}  {product.name}")
        self.stock_var.set(str(product.stock))
        self._update_preview()

    def reload_product(self):
        if self._busy or self.app._stock_operation_active:
            return False
        try:
            product = self.store.get_product(self.code)
        except (ValidationError, sqlite3.Error, OSError) as exc:
            self.product = None
            self._buttons()
            show_stock_error(self, exc)
            return False
        self._display_product(product)
        if self._uncertain:
            self.quantity_var.set("")
            self.reason_var.set("")
        self._uncertain = False
        self.status_var.set("最新在庫を読み込みました。調整数量と理由を確認してください。" if product.is_active else
                            "無効商品の在庫調整はできません。ホームで再有効化してください。")
        self._buttons()
        return True

    def _planned_stock(self, quantity):
        planned = self.product.stock + quantity
        if planned < 0:
            raise ValidationError("現在庫が不足しているため、調整すると負在庫になります。")
        if planned > MAX_INTEGER:
            raise ValidationError("調整すると在庫の整数上限を超えます。")
        return planned

    def _update_preview(self, *_args):
        try:
            quantity = parse_adjustment_quantity(self.quantity_var.get())
            planned = self._planned_stock(quantity) if self.product is not None else None
        except ValidationError:
            planned = None
        self.preview_var.set("—" if planned is None else f"{planned} 個")

    def save_adjustment(self):
        if self._busy or self._uncertain or self.product is None:
            return
        if not self.app.begin_stock_operation():
            return
        self._busy = True
        self._buttons()
        saving = False
        try:
            quantity = parse_adjustment_quantity(self.quantity_var.get())
            reason = self.reason_codes.get(self.reason_var.get())
            if reason is None:
                raise ValidationError("調整理由は指定された理由から選択してください。")
            reason_text = self.reason_text_var.get() if reason == "OTHER" else None
            stored_reason = adjustment_reason(reason, reason_text)
            # 確認前に再取得し、このスナップショットだけを期待値として保存する。
            product = self.store.get_product(self.code)
            self._display_product(product)
            self.store._require_active(product)
            planned = self._planned_stock(quantity)
            from history_view import reason_label
            label = reason_label(stored_reason)
            if messagebox.askyesno(
                "在庫調整の確認",
                f"商品名：{product.name}\n現在庫：{product.stock}個\n"
                f"調整数量：{quantity:+d}個\n調整後の予定在庫：{planned}個\n"
                f"調整理由：{label}\n\n在庫は確認表示時点の参考値です。調整しますか？",
                parent=self, default="no",
            ) is not True:
                return
            saving = True
            arguments = {"expected_stock": product.stock}
            if reason_text is not None:
                arguments["reason_text"] = reason_text
            updated = self.store.adjust_stock(self.code, quantity, reason, **arguments)
            saving = False
            self._display_product(updated)
            # コミット済み入力を通知・再取得より前に破棄する。
            self.quantity_var.set("")
            self.reason_var.set("")
            result = (f"{updated.name}の在庫を{quantity:+d}個調整しました。"
                      f"在庫：{updated.stock}個／調整理由：{label}")
            self.status_var.set(result)
            if self.app.refresh_after_stock_change(updated):
                messagebox.showinfo("在庫調整", result, parent=self, default=messagebox.OK)
            else:
                self.status_var.set(result + " 保存は完了しましたが、画面更新に失敗しました。")
        except ConflictError as exc:
            try:
                self._display_product(self.store.get_product(self.code))
            except (ValidationError, sqlite3.Error, OSError):
                self.product = None
            show_stock_error(self, exc)
        except (ValidationError, sqlite3.Error, OSError) as exc:
            if saving and is_uncertain_stock_error(exc):
                self._uncertain = True
            show_stock_error(self, exc, saving=saving)
        finally:
            self._busy = False
            self.app.end_stock_operation()
            self._buttons()
