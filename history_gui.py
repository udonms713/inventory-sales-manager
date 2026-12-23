"""履歴一覧・詳細と、既存APIを利用した入出荷の全量取消。"""

import sqlite3
from functools import partial
import tkinter as tk
from tkinter import font, messagebox, ttk

from demo_paths import APP_TITLE
from history_view import (
    HistoryPager, product_details, product_row, stock_details, stock_row,
)
from inventory import CancellationError, ConflictError, SHIPMENT_KINDS, ValidationError, sale_price
from schema import DatabaseBusyError, SchemaError
from stock_gui import is_uncertain_stock_error, show_stock_error


def show_history_error(parent, exc):
    message = (str(exc) if isinstance(exc, ValidationError) else
               "履歴を取得できませんでした。\n" +
               (str(exc) if isinstance(exc, SchemaError) else
                "DBの接続状態を確認して、再取得してください。"))
    if hasattr(parent, "status_var"):
        parent.status_var.set(message.replace("\n", " "))
    messagebox.showerror("履歴参照エラー", message, parent=parent)


def _isolate_enter(window, action):
    """標準ボタンクラスより先に処理し、当該Toplevel内でEnterを完結する。"""
    tag = f"HistoryEnter:{window}"
    sequences = ("<Return>", "<KP_Enter>", "<KeyRelease-Return>", "<KeyRelease-KP_Enter>")

    def pressed(_event):
        action()
        return "break"

    for sequence in sequences:
        window.bind_class(tag, sequence,
                          (lambda _event: "break") if "KeyRelease" in sequence else pressed)

    def install(widget):
        widget.bindtags((tag, *widget.bindtags()))
        for child in widget.winfo_children():
            install(child)

    install(window)

    def cleanup(event):
        if event.widget is window:
            for sequence in sequences:
                window.unbind_class(tag, sequence)

    window.bind("<Destroy>", cleanup, add="+")


class HistoryDetail(tk.Toplevel):
    def __init__(self, parent, title, fields):
        super().__init__(parent)
        self.title(title)
        self.transient(parent)
        self.resizable(True, True)
        self.columnconfigure(0, weight=1)
        self.fields = fields
        body = ttk.Frame(self, padding=16)
        body.grid(sticky="nsew")
        body.columnconfigure(1, weight=1)
        for row, (label, value) in enumerate(fields):
            ttk.Label(body, text=label).grid(row=row, column=0, sticky="nw", padx=(0, 22), pady=2)
            ttk.Label(body, text=value, wraplength=550).grid(row=row, column=1, sticky="nw", pady=2)
        self.close_button = ttk.Button(body, text="閉じる", command=self.destroy)
        self.close_button.grid(row=len(fields), column=0, columnspan=2, sticky="e", pady=(12, 0))
        _isolate_enter(self, self.destroy)
        self.close_button.focus_set()


class HistoryWindow(tk.Toplevel):
    def __init__(self, parent, reader, source):
        super().__init__(parent)
        self.reader = reader
        self.source = source
        self.detail_window = None
        self._reader_closed = False
        self._busy = False
        self._blocked_history_ids = set()
        self._sales_enabled = source == "stock" and getattr(reader, "sales_enabled", False) is True
        self._lifecycle_enabled = getattr(reader, "lifecycle_enabled", False) is True
        self._blocked_sale_ids = set()
        self._sale_target_id = None
        self.title("商品マスタ変更履歴" if source == "product" else "在庫変動履歴")
        self.geometry("1120x560" if source == "stock" else "980x540")
        self.minsize(900, 430)
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        self.pager = HistoryPager(reader.list_product_history if source == "product"
                                  else partial(reader.list_stock_history, exclude_reversals=True))
        self.code_var = tk.StringVar(self)
        self.kind_var = tk.StringVar(self, value="すべて")
        if source == "stock":
            self.shipment_kind_var = tk.StringVar(self, value="すべて")
        self.date_start_var = tk.StringVar(self)
        self.date_end_var = tk.StringVar(self)
        self.status_var = tk.StringVar(self)
        self.cancel_status_var = tk.StringVar(self)
        self.page_var = tk.StringVar(self)
        if self._sales_enabled:
            self.pending_sales_var = tk.BooleanVar(self, value=False)
            self.confirm_price_var = tk.StringVar(self)
            self.sales_summary_var = tk.StringVar(self)
        self._build_widgets()
        for variable in self._filter_variables():
            variable.trace_add("write", self._conditions_changed)
        _isolate_enter(self, self._enter_action)
        self.bind("<Destroy>", self._on_destroy, add="+")
        self.protocol("WM_DELETE_WINDOW", lambda: None if self._busy else self.destroy())
        self.search()
        if source == "stock" and hasattr(parent, "ime_input"):
            entries = (self.date_start_entry, self.date_end_entry)
            if self._sales_enabled:
                entries += (self.confirm_price_entry,)
            parent.ime_input.register_window(self, entries)
        self.code_entry.focus_set()

    def _enter_action(self):
        # 一覧内のEnterは無操作とし、検索・保存や親画面への伝播を防ぐ。
        return

    def _build_widgets(self):
        body = ttk.Frame(self, padding=14)
        body.grid(sticky="nsew")
        body.columnconfigure(0, weight=1)
        body.rowconfigure(1, weight=1)
        filters = ttk.Frame(body)
        filters.grid(row=0, column=0, sticky="ew", pady=(0, 12))
        ttk.Label(filters, text="商品コード（完全一致）").grid(row=0, column=0, sticky="w")
        self.code_entry = ttk.Entry(filters, textvariable=self.code_var, width=20)
        self.code_entry.grid(row=0, column=1, padx=(6, 14))
        self.filter_widgets = [self.code_entry]
        if self.source == "stock":
            # 取消はAPIのreversal条件で検索し、各行は元履歴種別で区別する。
            self.kind_values = {"すべて": None, "初期在庫": "opening", "入荷": "receipt",
                                "出荷": "shipment", "在庫調整": "adjustment",
                                "入荷取消・出荷取消": "reversal"}
            ttk.Label(filters, text="履歴種別").grid(row=0, column=2)
            self.kind_combo = ttk.Combobox(filters, textvariable=self.kind_var, state="readonly",
                                           values=tuple(self.kind_values), width=19)
            self.kind_combo.grid(row=0, column=3, padx=(6, 14))
            self.shipment_kind_values = {"すべて": None,
                                         **{label: kind for kind, label in SHIPMENT_KINDS.items()},
                                         "区分不明": "UNKNOWN"}
            self.shipment_kind_label = ttk.Label(filters, text="出荷区分")
            self.shipment_kind_label.grid(row=0, column=4, sticky="w")
            self.shipment_kind_combo = ttk.Combobox(
                filters, textvariable=self.shipment_kind_var, state="readonly",
                values=tuple(self.shipment_kind_values), width=16)
            self.shipment_kind_combo.grid(row=0, column=5, sticky="w", padx=(6, 0))
            self.shipment_kind_label.grid_remove()
            self.shipment_kind_combo.grid_remove()
            ttk.Label(filters, text="業務日付（YYYY-MM-DD、両端を含む）").grid(
                row=1, column=0, columnspan=2, sticky="w", pady=(8, 0))
            self.date_start_entry = ttk.Entry(filters, textvariable=self.date_start_var, width=12)
            self.date_start_entry.grid(row=1, column=2, pady=(8, 0))
            ttk.Label(filters, text="～").grid(row=1, column=3, sticky="w", pady=(8, 0))
            self.date_end_entry = ttk.Entry(filters, textvariable=self.date_end_var, width=12)
            self.date_end_entry.grid(row=1, column=3, sticky="e", pady=(8, 0))
            self.filter_widgets.extend((self.kind_combo, self.date_start_entry, self.date_end_entry))
            if self._sales_enabled:
                self.pending_sales_check = ttk.Checkbutton(filters, text="未確定販売のみ",
                                                           variable=self.pending_sales_var)
                self.pending_sales_check.grid(row=1, column=4, columnspan=2, sticky="w", padx=8)
                self.filter_widgets.append(self.pending_sales_check)
        self.search_button = ttk.Button(filters, text="検索", command=self.search)
        self.search_button.grid(row=0, column=4, padx=(0, 8))
        self.refresh_button = ttk.Button(filters, text="更新", command=self.refresh)
        self.refresh_button.grid(row=0, column=5)
        if self.source == "stock":
            self.search_button.configure(width=4)
            self.refresh_button.configure(width=4)

        listing = ttk.Frame(body)
        listing.grid(row=1, column=0, sticky="nsew")
        listing.columnconfigure(0, weight=1)
        listing.rowconfigure(0, weight=1)
        columns = [("business_date", "業務日付", 100), ("recorded_at", "記録日時（日本時間）", 155),
                   ("code", "商品コード", 130), ("name", "商品名", 210)]
        if self.source == "product":
            columns += [("operation", "操作区分", 85)]
        else:
            columns += [("kind", "履歴種別", 100), ("delta", "増減数量", 90),
                        ("cancelled", "取消状態", 85)]
            if self._sales_enabled:
                columns += [("shipment_kind", "出荷区分", 150), ("sale_price", "販売単価（税込円/個）", 160),
                            ("sale_total", "売上金額", 130)]
        self.tree = ttk.Treeview(listing, columns=[c[0] for c in columns], show="headings",
                                 selectmode="browse", height=15)
        self.cancelled_font = font.Font(self, font=ttk.Style(self).lookup("Treeview", "font"))
        self.cancelled_font.configure(overstrike=True)
        self.tree.tag_configure("cancelled_original", foreground="#9b2525", font=self.cancelled_font)
        for key, label, width in columns:
            self.tree.heading(key, text=label)
            self.tree.column(key, width=width, minwidth=80, stretch=(key == "name"),
                             anchor="e" if key == "delta" else "w")
        self.tree.grid(row=0, column=0, sticky="nsew")
        vertical = ttk.Scrollbar(listing, orient="vertical", command=self.tree.yview)
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal = ttk.Scrollbar(listing, orient="horizontal", command=self.tree.xview)
        horizontal.grid(row=1, column=0, sticky="ew")
        self.tree.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        self.tree.bind("<<TreeviewSelect>>", lambda _event: self._update_buttons())
        self.tree.bind("<Double-1>", self._open_clicked_detail)
        footer = ttk.Frame(body)
        footer.grid(row=2, column=0, sticky="ew", pady=(10, 0))
        footer.columnconfigure(0, weight=1)
        ttk.Label(footer, textvariable=self.page_var).grid(row=0, column=0, sticky="w")
        self.previous_button = ttk.Button(footer, text="前へ", command=self.previous_page)
        self.previous_button.grid(row=0, column=1, padx=4)
        self.next_button = ttk.Button(footer, text="次へ", command=self.next_page)
        self.next_button.grid(row=0, column=2, padx=4)
        self.detail_button = ttk.Button(footer, text="詳細", command=self.open_detail)
        self.detail_button.grid(row=0, column=3, padx=(12, 0))
        if self._sales_enabled:
            confirmation = ttk.Frame(footer)
            confirmation.grid(row=1, column=0, columnspan=5, sticky="ew", pady=(4, 0))
            ttk.Label(confirmation, text="選択した販売の単価（税込円/個）").grid(row=0, column=0)
            self.confirm_price_entry = ttk.Entry(confirmation, textvariable=self.confirm_price_var, width=12)
            self.confirm_price_entry.grid(row=0, column=1, padx=6)
            self.confirm_price_button = ttk.Button(confirmation, text="単価を確定", command=self.confirm_selected_sale)
            self.confirm_price_button.grid(row=0, column=2)
            self.confirm_price_button.bind("<Double-Button-1>", lambda _event: "break")
            ttk.Label(footer, textvariable=self.sales_summary_var, wraplength=1000).grid(
                row=2, column=0, columnspan=5, sticky="w", pady=(4, 0))
        if self.source == "stock":
            self.cancel_button = ttk.Button(footer, text="選択履歴を取り消す",
                                            command=self.cancel_selected)
            self.cancel_button.grid(row=0, column=4, padx=(12, 0))
            ttk.Label(body, textvariable=self.cancel_status_var, wraplength=1000).grid(
                row=3, column=0, sticky="w", pady=(8, 0))
        ttk.Label(body, textvariable=self.status_var, wraplength=1000).grid(
            row=4, column=0, sticky="w", pady=(8, 0))

    def _filter_variables(self):
        variables = ((self.code_var,) if self.source == "product" else
                     (self.code_var, self.kind_var, self.date_start_var, self.date_end_var,
                      self.shipment_kind_var))
        return variables + (self.pending_sales_var,) if self._sales_enabled else variables

    def _filters(self):
        filters = {"product_code": self.code_var.get().strip() or None}
        if self.source == "stock":
            filters.update(kind=self.kind_values[self.kind_var.get()],
                           date_start=self.date_start_var.get().strip() or None,
                           date_end=self.date_end_var.get().strip() or None)
            if filters["kind"] == "shipment":
                filters["shipment_kind"] = self.shipment_kind_values[self.shipment_kind_var.get()]
            if self._sales_enabled:
                filters["pending_sales_only"] = self.pending_sales_var.get()
        return filters

    def _conditions_changed(self, *_args):
        if self.source == "stock":
            shipment = self.kind_var.get() == "出荷"
            for widget in (self.shipment_kind_label, self.shipment_kind_combo):
                if shipment:
                    widget.grid()
                else:
                    widget.grid_remove()
            self.search_button.grid_configure(column=6 if shipment else 4)
            self.refresh_button.grid_configure(column=7 if shipment else 5)
        self.status_var.set("入力中の検索条件は未適用です。検索ボタンをクリックして適用してください。")

    def _load(self, action):
        try:
            # 集計取得に失敗しても、表示済み履歴とPagerの条件を食い違わせない。
            self._refresh_sales_summary()
            action()
        except (ValidationError, sqlite3.Error, OSError) as exc:
            show_history_error(self, exc)
            return False
        self._render()
        self.tree.yview_moveto(0)
        self.status_var.set("履歴がありません。" if not self.pager.items else
                            "商品を選択し、詳細ボタンまたはダブルクリックで確認できます。")
        return True

    def search(self):
        if self._busy:
            return False
        return self._load(lambda: self.pager.search(**self._filters()))

    def refresh(self):
        """入力途中の条件は適用せず、表示済みの条件で先頭から再取得する。"""
        if self._busy:
            return False
        return self._load(self.pager.refresh)

    def next_page(self):
        if self._busy or not self.pager.has_next:
            return False
        return self._load(self.pager.next)

    def previous_page(self):
        if self._busy or not self.pager.has_previous:
            return False
        return self._load(self.pager.previous)

    def reload_after_stock_change(self, *, keep_page=False):
        """保存後に再取得する。単価変更は同じページ、それ以外は先頭から取得する。"""
        self.tree.selection_remove(self.tree.selection())
        if self.detail_window is not None and self.detail_window.winfo_exists():
            self.detail_window.destroy()
        try:
            self._refresh_sales_summary()
            if keep_page:
                self.pager.reload_current()
            else:
                self.pager.refresh()
        except (ValidationError, sqlite3.Error, OSError):
            self.status_var.set("保存は完了しましたが、画面更新に失敗しました。更新してください。")
            self._update_buttons()
            return False
        self._render()
        self.tree.yview_moveto(0)
        self.status_var.set("履歴を更新しました。")
        return True

    def _render(self):
        self.tree.delete(*self.tree.get_children())
        formatter = product_row if self.source == "product" else partial(
            stock_row, include_sales=self._sales_enabled, include_lifecycle=self._lifecycle_enabled)
        for item in self.pager.items:
            tags = (("cancelled_original",) if self.source == "stock"
                    and item.kind in ("opening", "receipt", "shipment", "adjustment") and item.is_cancelled else ())
            self.tree.insert("", "end", iid=str(item.id), values=formatter(item), tags=tags)
        self.page_var.set(f"{self.pager.page_number}ページ ／ 表示 {len(self.pager.items)}件（1ページ50件）")
        self._update_buttons()

    def _update_buttons(self):
        self.previous_button.configure(state="normal" if self.pager.has_previous and not self._busy else "disabled")
        self.next_button.configure(state="normal" if self.pager.has_next and not self._busy else "disabled")
        self.detail_button.configure(state="normal" if self.tree.selection() and not self._busy else "disabled")
        if self.source == "stock":
            self._update_cancellation()
        if self._sales_enabled:
            self._update_sale_confirmation()

    def _refresh_sales_summary(self):
        if self._sales_enabled:
            try:
                summary = self.reader.sales_summary()
            except (ValidationError, sqlite3.Error, OSError):
                self.sales_summary_var.set("当月・全商品の売上集計を取得できません。更新してください。")
                raise
            self.sales_summary_var.set(
                f"{summary['month']} 全商品：確定売上 {summary['total_yen']:,}円 ／ "
                f"未確定 {summary['pending_count']}件・{summary['pending_quantity']}個")

    def _update_sale_confirmation(self):
        item = self._selected_movement()
        target_id = item.id if item is not None else None
        if target_id != self._sale_target_id:
            self._sale_target_id = target_id
            self.confirm_price_var.set("" if item is None or item.sale_unit_price_yen is None
                                       else str(item.sale_unit_price_yen))
        enabled = (not self._busy and item is not None and item.shipment_kind == "SALE"
                   and not item.is_cancelled
                   and item.id not in self._blocked_sale_ids)
        state = "normal" if enabled else "disabled"
        self.confirm_price_entry.configure(state=state)
        self.confirm_price_button.configure(state=state, text=("単価を変更" if item is not None
                                            and item.sale_unit_price_yen is not None else "単価を確定"))

    def confirm_selected_sale(self):
        item = self._selected_movement()
        if (not self._sales_enabled or self._busy or item is None or item.id != self._sale_target_id
                or item.shipment_kind != "SALE" or item.is_cancelled
                or item.id in self._blocked_sale_ids or not self.master.begin_stock_operation()):
            return
        self._busy = True
        self._update_buttons()
        saving = saved = False
        operation = "単価確定" if item.sale_unit_price_yen is None else "単価変更"
        try:
            price = sale_price(self.confirm_price_var.get())
            if price is None:
                raise ValidationError("販売単価を入力してください。")
            saving = True
            self.master.store.confirm_sale_price(item.id, expected_revision_no=item.shipment_revision_no,
                                                 sale_unit_price_yen=price)
            if price == item.sale_unit_price_yen:
                self.status_var.set("販売単価は現在と同じです。変更はありません。")
                return
            saved = True
            self._blocked_sale_ids.add(item.id)
            if not self.reload_after_stock_change(keep_page=True):
                raise ValidationError("履歴・売上集計の表示更新に失敗しました。")
            if self.tree.exists(str(item.id)):
                self.tree.selection_set(str(item.id))
                self.tree.see(str(item.id))
            verb = "確定" if item.sale_unit_price_yen is None else "変更"
            self.status_var.set(f"出荷ID {item.id} の単価を{price:,}円に{verb}しました。在庫は変更していません。")
            self._blocked_sale_ids.discard(item.id)
        except (ValidationError, sqlite3.Error, OSError, tk.TclError) as exc:
            if saving and is_uncertain_stock_error(exc):
                self._blocked_sale_ids.add(item.id)
            if saved:
                exc = ValidationError(f"{operation}は完了しましたが、表示更新に失敗しました。"
                                      "再保存せず、更新で確認してください。\n" + str(exc))
            elif isinstance(exc, ConflictError):
                self.pager.invalidate()
                self._render()
            show_stock_error(self, exc, saving=saving and not saved)
        finally:
            self._busy = False
            self.master.end_stock_operation()
            self._update_buttons()
            if saved:
                # 再選択イベントで対象が同期されるまで、保存直後の操作を再送しない。
                self._sale_target_id = None

    def _selected_movement(self):
        selected = self.tree.selection()
        return next((item for item in self.pager.items
                     if selected and str(item.id) == selected[0]), None)

    def _cancellation_reason(self, check, kind=None):
        if check.reason_code == "NEGATIVE_STOCK":
            item = self._selected_movement()
            kind = kind if kind is not None else item.kind if item is not None else None
            verb = "在庫調整取消" if kind == "adjustment" else "入荷取消"
            return f"現在庫が不足しているため、{verb}できません。"
        return check.reason

    def _update_cancellation(self):
        self.cancel_button.configure(state="disabled")
        if self._busy:
            self.cancel_status_var.set("取消処理中です。")
            return
        item = self._selected_movement()
        if item is None:
            self.cancel_status_var.set("取り消す履歴を1件選択してください。" if self._lifecycle_enabled else
                                       "取り消す入荷・出荷履歴を1件選択してください。")
            return
        if item.id in self._blocked_history_ids:
            self.cancel_status_var.set("この履歴は実行済み、または結果の確認が必要です。履歴を確認してください。")
            return
        try:
            check = self.master.store.check_cancellation(item.id)
        except (ValidationError, sqlite3.Error, OSError) as exc:
            self.cancel_status_var.set("DBが使用中です。更新して再確認してください。"
                                       if isinstance(exc, DatabaseBusyError) else
                                       "取消可否を確認できません。更新して再確認してください。")
            return
        self.cancel_status_var.set("選択した履歴を全量取消できます。" if check.can_cancel
                                   else self._cancellation_reason(check))
        if check.can_cancel:
            self.cancel_button.configure(state="normal")

    def cancel_selected(self):
        item = self._selected_movement()
        if self._busy or item is None or item.id in self._blocked_history_ids:
            return
        if not self.master.begin_stock_operation():
            return
        self._busy = True
        self._update_buttons()
        saving = False
        try:
            check = self.master.store.check_cancellation(item.id)
            if not check.can_cancel:
                raise ValidationError(self._cancellation_reason(check))
            product = self.master.store.get_product(item.product_code)
            verb = {"receipt": "入荷取消", "shipment": "出荷取消",
                    "adjustment": "在庫調整取消", "opening": "初期在庫取消"}[item.kind]
            delta = -item.quantity_delta
            message = (f"{verb}を実行しますか？\n\n商品名：{product.name}\n"
                       f"履歴ID：{item.id}\n取消する数量：{abs(item.quantity_delta)}個\n"
                       f"現在庫（参考）：{product.stock}個\n"
                       f"取消後の予定在庫（参考）：{product.stock + delta}個\n" +
                       ("在庫は変わりません（0個の初期在庫取消）。\n" if delta == 0 else
                        f"在庫が{abs(delta)}個{'増えます' if delta > 0 else '減ります'}。\n") +
                       "在庫は確定時に再検証します。")
            if messagebox.askyesno(verb, message, parent=self, default="no") is not True:
                return
            saving = True
            cancel = getattr(self.master.store, "cancel_" + item.kind)
            updated = cancel(item.id)
        except (ValidationError, sqlite3.Error, OSError) as exc:
            if saving and is_uncertain_stock_error(exc):
                self._blocked_history_ids.add(item.id)
                self.tree.selection_remove(self.tree.selection())
            if isinstance(exc, CancellationError):
                self.reload_after_stock_change()
                if exc.reason_code == "NEGATIVE_STOCK":
                    exc = ValidationError(self._cancellation_reason(exc, item.kind))
            show_stock_error(self, exc, saving=saving)
        else:
            # 再取得が失敗しても、コミット済みの元履歴を再送信させない。
            self._blocked_history_ids.add(item.id)
            self.tree.selection_remove(self.tree.selection())
            if self.master.refresh_after_stock_change(updated):
                message = (f"{updated.name}の{verb}を完了しました。\n"
                           f"取消数量：{abs(item.quantity_delta)}個\n確定在庫：{updated.stock}個")
                self.status_var.set(message.replace("\n", " "))
                messagebox.showinfo(APP_TITLE, message, parent=self, default=messagebox.OK)
        finally:
            self._busy = False
            self.master.end_stock_operation()
            self._update_buttons()

    def _open_clicked_detail(self, event):
        item = self.tree.identify_row(event.y)
        if item:
            self.tree.selection_set(item)
            self.open_detail()
        return "break"

    def open_detail(self):
        if self._busy:
            return
        selected = self.tree.selection()
        if not selected:
            return
        try:
            if self.source == "product":
                fields = product_details(self.reader.get_product_history(int(selected[0])),
                                         include_sales=getattr(self.reader, "sales_enabled", False) is True)
            else:
                fields = stock_details(self.reader.get_stock_history(int(selected[0])), include_sales=self._sales_enabled)
        except (ValidationError, sqlite3.Error, OSError) as exc:
            show_history_error(self, exc)
            return
        if self.detail_window is not None and self.detail_window.winfo_exists():
            self.detail_window.destroy()
        self.detail_window = HistoryDetail(self, f"{self.title()} 詳細", fields)

    def _on_destroy(self, event):
        if event.widget is self and not self._reader_closed:
            self._reader_closed = True
            self.reader.close()
