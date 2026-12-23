"""在庫・入出荷・売上管理システムの Tkinter 画面。標準ライブラリだけで動作する。"""

import demo_paths
import windows_startup as startup
from demo_seed import prepare_database
from dataclasses import replace
from pathlib import Path
import sqlite3
import sys
import tkinter as tk
from tkinter import filedialog, font, messagebox, ttk

from backup import BackupManager
from csv_import import read_product_csv, write_csv_template
from inventory import (ConflictError, InventoryStore, Product, ValidationError,
                       SHIPMENT_KINDS, sale_price, validate_new_product_code)
from history_gui import HistoryWindow, show_history_error
from procurement_gui import open_procurement_window
from price_csv_gui import choose_sale_price_update, price_text
from product_name_suggestions import ProductNameSuggestions
from schema import (V2_SCHEMA_VERSION, V3_SCHEMA_VERSION, V4_SCHEMA_VERSION,
                    database_error_message, validate_schema)
from stock_gui import AdjustmentWindow, is_uncertain_stock_error, show_stock_error
from windows_ime import HalfWidthInput




class InventoryApp(tk.Tk):
    """画面の状態だけを管理し、入力検証と更新は InventoryStore に委譲する。"""

    def __init__(self, store: InventoryStore, *, backup_manager=None, db_kind=None):
        version = validate_schema(store._connection)
        super().__init__()
        self.store = store
        self.db_kind = {"demo": "デモ", "test": "テスト"}.get(db_kind, "未指定")
        self.db_path = str(store.db_path)
        self._editing_code = None
        self._loaded_product = None
        self._products = {}
        self._history_windows = {}
        self._adjustment_window = None
        self._procurement_window = None
        self._lifecycle_enabled = version == V4_SCHEMA_VERSION
        self._lifecycle_blocked = False
        self._lifecycle_buttons = ()
        self._procurement_enabled = version in (V2_SCHEMA_VERSION, V3_SCHEMA_VERSION, V4_SCHEMA_VERSION)
        self._sales_enabled = version in (V3_SCHEMA_VERSION, V4_SCHEMA_VERSION)
        self._shipment_saved = False
        self._shipment_blocked = False
        self._stock_operation_active = False
        self._csv_active = False
        self._price_csv_blocked = False
        self.backup_manager = backup_manager
        self._backup_active = False
        self._startup_backup_id = None
        self._backup_status_timer = None
        self._startup_pending = backup_manager is not None
        self._close_after_startup = False
        self.title(demo_paths.APP_TITLE)
        if db_kind == "demo":
            startup.set_icon(self)
        self.geometry("960x600" if self._procurement_enabled else "1060x730")
        self.minsize(940, 560 if self._procurement_enabled else 690)
        font.nametofont("TkDefaultFont", root=self).configure(family="Yu Gothic UI", size=10)
        font.nametofont("TkTextFont", root=self).configure(family="Yu Gothic UI", size=10)
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)

        self.search_var = tk.StringVar(self)
        self.include_inactive_var = tk.BooleanVar(self, value=False)
        self.code_var = tk.StringVar(self)
        self.name_var = tk.StringVar(self)
        self.case_size_var = tk.StringVar(self)
        self.reorder_point_var = tk.StringVar(self)
        if not self._procurement_enabled:
            self.receive_cases_var = tk.StringVar(self)
            self.receive_units_var = tk.StringVar(self)
        self.ship_quantity_var = tk.StringVar(self)
        if self._sales_enabled:
            self.master_price_var = tk.StringVar(self)
            self.shipment_kind_var = tk.StringVar(self)
            self.shipment_price_var = tk.StringVar(self)
            self.shipment_reason_var = tk.StringVar(self)
        self.editor_title_var = tk.StringVar(self, value="商品を新規登録")
        self.selected_var = tk.StringVar(self, value="一覧から商品を選択してください。")
        self.stock_var = tk.StringVar(self)
        self.stock_number_var = tk.StringVar(self)
        self.case_number_var = tk.StringVar(self)
        self.db_display_var = tk.StringVar(self, value=f"接続先：{self.db_kind} | {self.db_path}")
        self.count_var = tk.StringVar(self)
        self.status_var = tk.StringVar(self, value="商品を登録するか、一覧から選択してください。")
        self.backup_status_var = tk.StringVar(self, value="バックアップ機能は未設定です。")
        self._build_widgets()
        self.product_name_suggestions = ProductNameSuggestions(
            self, self.name_entry, self.name_var, self.store,
            lambda: self._editing_code is None,
        )
        if self._sales_enabled:
            self.shipment_kind_var.trace_add("write", self._shipment_kind_changed)
            for variable in (self.ship_quantity_var, self.shipment_price_var, self.shipment_reason_var):
                variable.trace_add("write", self._shipment_edited)
        self.ime_input = HalfWidthInput(self, self.half_width_entries, self.status_var.set)
        self.search_var.trace_add("write", lambda *_: self.refresh_products())
        self.refresh_products()
        self.code_entry.focus_set()
        self.protocol("WM_DELETE_WINDOW", self.request_close)
        if self.backup_manager is not None:
            self._refresh_backup_status()
            # 一覧の初回描画が終わるまで、入出荷や手動バックアップを開始させない。
            self.begin_stock_operation()
            self._expose_binding = self.tree.bind("<Expose>", self._first_draw, add="+")
            self._schedule_backup_status()

    def _build_widgets(self):
        body = ttk.Frame(self, padding=8)
        body.grid(row=0, column=0, sticky="nsew")
        body.columnconfigure(0, weight=1)
        body.rowconfigure(2, weight=1)

        heading = ttk.Frame(body)
        heading.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        heading.columnconfigure(0, weight=1)
        ttk.Label(heading, text=demo_paths.APP_TITLE, font=("Yu Gothic UI", 18, "bold")).grid(
            row=0, column=0, rowspan=2, sticky="w"
        )
        ttk.Button(heading, text="商品マスタ変更履歴",
                   command=lambda: self.open_history("product")).grid(row=0, column=1, padx=4)
        ttk.Button(heading, text="在庫変動履歴",
                   command=lambda: self.open_history("stock")).grid(row=0, column=2, padx=4)
        ttk.Button(heading, text="＋ 新規商品", command=self.new_product).grid(row=0, column=3)
        self.backup_button = ttk.Button(heading, text="バックアップ作成", command=self.manual_backup)
        self.backup_button.grid(row=1, column=1, sticky="e", padx=4, pady=(4, 0))
        if self.backup_manager is None:
            self.backup_button.configure(state="disabled")
        self.csv_import_button = ttk.Button(heading, text="CSV取込", command=self.import_csv)
        self.csv_import_button.grid(row=1, column=2, sticky="e", padx=4, pady=(4, 0))
        self.csv_template_button = ttk.Button(heading, text="CSVひな形を保存", command=self.save_csv_template)
        self.csv_template_button.grid(row=1, column=3, sticky="e", pady=(4, 0))
        for button in (self.csv_import_button, self.csv_template_button):
            button.bind("<Double-Button-1>", lambda _event: "break")

        search = ttk.Frame(body)
        search.grid(row=1, column=0, sticky="ew", pady=(0, 6))
        search.columnconfigure(1, weight=1)
        ttk.Label(search, text="コード・商品名で検索").grid(row=0, column=0, padx=(0, 10))
        self.search_entry = ttk.Entry(search, textvariable=self.search_var)
        self.search_entry.grid(row=0, column=1, sticky="ew")
        ttk.Button(search, text="検索解除", command=lambda: self.search_var.set("")).grid(
            row=0, column=2, padx=(8, 0)
        )
        if self._lifecycle_enabled:
            self.include_inactive_check = ttk.Checkbutton(
                search, text="無効商品も表示", variable=self.include_inactive_var, command=self.refresh_products)
            self.include_inactive_check.grid(row=0, column=3, padx=(8, 0))

        listing = ttk.Frame(body)
        listing.grid(row=2, column=0, sticky="nsew")
        listing.columnconfigure(0, weight=1)
        listing.rowconfigure(0, weight=1)
        column_settings = [
            ("code", "商品コード", 80 if self._sales_enabled else 145, "w", False),
            ("name", "商品名", 273 if self._lifecycle_enabled else 290, "w", True),
            ("case_size", "ケース入数（個）", 96 if self._sales_enabled else 125, "e", False),
            ("stock", "在庫（個）", 70 if self._sales_enabled else 105, "e", False),
            ("reorder_point", "発注点（個）", 82 if self._sales_enabled else 110, "e", False),
            ("state", "状態", 50 if self._sales_enabled else 100, "center", False),
        ]
        if self._sales_enabled:
            column_settings.insert(2, ("sale_price", "販売単価（税込円/個）", 174, "e", False))
        if self._lifecycle_enabled:
            column_settings.append(("active", "有効／無効", 70, "center", False))
        columns = tuple(setting[0] for setting in column_settings)
        self.tree = ttk.Treeview(listing, columns=columns, show="headings", selectmode="browse", height=6)
        for key, label, width, anchor, stretch in column_settings:
            self.tree.heading(key, text=label)
            minimum = width if self._sales_enabled and not stretch else 70
            self.tree.column(key, width=width, minwidth=minimum, anchor=anchor, stretch=stretch)
        self.tree.tag_configure("low_stock", background="#fff0c2", foreground="#713e00")
        self.tree.grid(row=0, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(listing, orient="vertical", command=self.tree.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.tree.bind("<<TreeviewSelect>>", self._on_select)

        legend = ttk.Frame(body)
        legend.grid(row=3, column=0, sticky="ew", pady=(4, 6))
        legend.columnconfigure(1, weight=1)
        ttk.Label(legend, textvariable=self.count_var).grid(row=0, column=0, sticky="w")
        self.db_label = ttk.Label(legend, textvariable=self.db_display_var, width=1,
                                  anchor="w", takefocus=True, cursor="hand2")
        self.db_label.grid(row=0, column=1, sticky="ew", padx=12)
        self.db_label.bind("<Configure>", self._fit_db_label)
        for sequence in ("<Button-1>", "<Return>", "<space>"):
            self.db_label.bind(sequence, self.show_connection)
        for sequence in ("<KeyRelease-Return>", "<KP_Enter>", "<KeyRelease-KP_Enter>"):
            self.db_label.bind(sequence, lambda _event: "break")
        ttk.Label(legend, text="要発注：在庫が発注点以下（黄色で表示）").grid(row=0, column=2)

        controls = ttk.Frame(body)
        controls.grid(row=4, column=0, sticky="ew")
        controls.columnconfigure(0, weight=3)
        controls.columnconfigure(1, weight=2)

        editor = ttk.LabelFrame(controls, text="商品情報", padding=8)
        editor.grid(row=0, column=0, sticky="nsew", padx=(0, 4))
        editor.columnconfigure(1, weight=1)
        ttk.Label(editor, textvariable=self.editor_title_var).grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 4)
        )
        self.half_width_entries = []
        field_rows = {}
        for row, column, label, variable, width in (
            (1, 0, "商品コード *", self.code_var, 8),
            (1, 1, "商品名 *", self.name_var, 22),
            (2, 0, "ケース入数（個）*", self.case_size_var, 8),
            (2, 1, "発注点（個）*", self.reorder_point_var, 8),
        ):
            if row not in field_rows:
                field_rows[row] = ttk.Frame(editor)
                field_rows[row].grid(row=row, column=0, columnspan=2, sticky="ew", pady=3)
                field_rows[row].columnconfigure(1, weight=1)
            field = ttk.Frame(field_rows[row])
            field.grid(row=0, column=column, sticky="ew", padx=(0, 8) if column == 0 else 0)
            field.columnconfigure(1, weight=1)
            ttk.Label(field, text=label).grid(row=0, column=0, sticky="w", padx=(0, 4))
            entry = ttk.Entry(field, textvariable=variable, width=width)
            entry.grid(row=0, column=1, sticky="ew")
            if variable is self.code_var:
                self.code_entry = entry
            if variable is self.name_var:
                self.name_entry = entry
            if variable is not self.name_var:
                self.half_width_entries.append(entry)
        if self._sales_enabled:
            pricing = ttk.Frame(editor)
            pricing.grid(row=3, column=0, columnspan=2, sticky="ew", pady=3)
            ttk.Label(pricing, text="販売単価（税込円/個・任意）").grid(row=0, column=0, sticky="w")
            self.master_price_entry = ttk.Entry(pricing, textvariable=self.master_price_var, width=12)
            self.master_price_entry.grid(row=0, column=1, padx=4)
            self.half_width_entries.append(self.master_price_entry)
            self.price_csv_button = ttk.Button(pricing, text="単価CSV更新", width=0,
                                               command=self.import_sale_prices_csv)
            self.price_csv_button.grid(row=0, column=2, padx=(4, 0))
            self.price_csv_button.bind("<Double-Button-1>", lambda _event: "break")
            for sequence in ("<Return>", "<KeyRelease-Return>", "<KP_Enter>", "<KeyRelease-KP_Enter>"):
                self.price_csv_button.bind(sequence, lambda _event: "break")
        if self._lifecycle_enabled:
            save_row = ttk.Frame(editor)
            save_row.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(3, 0))
            save_row.columnconfigure(0, weight=1)
            ttk.Label(save_row, text="登録後の商品コードは変更できません。").grid(row=0, column=0, sticky="w")
            self.product_state_button = ttk.Button(
                save_row, text="無効化", command=self.toggle_product_active, width=0)
            self.delete_product_button = ttk.Button(save_row, text="完全削除", command=self.delete_product, width=0)
            self._lifecycle_buttons = (self.product_state_button, self.delete_product_button)
            for column, button in enumerate(self._lifecycle_buttons, start=1):
                button.grid(row=0, column=column, padx=(4, 0))
                button.bind("<Double-Button-1>", lambda _event: "break")
            self.save_button = ttk.Button(save_row, text="登録する", command=self.save_product)
            self.save_button.grid(row=0, column=3, sticky="e", padx=(4, 0))
        else:
            ttk.Label(editor, text="登録後の商品コードは変更できません。").grid(
                row=4 if self._sales_enabled else 3, column=0,
                columnspan=1 if self._sales_enabled else 2, sticky="w", pady=(3, 0))
            self.save_button = ttk.Button(editor, text="登録する", command=self.save_product)
            self.save_button.grid(row=4, column=1 if self._sales_enabled else 0,
                                  columnspan=1 if self._sales_enabled else 2, sticky="e", pady=(3, 0))

        movement = ttk.LabelFrame(controls, text="選択商品の在庫操作", padding=8)
        movement.grid(row=0, column=1, sticky="nsew", padx=(4, 0))
        movement.columnconfigure(0, weight=1)
        self.selected_label = ttk.Label(movement, textvariable=self.selected_var, width=1, wraplength=360)
        self.selected_label.grid(
            row=0, column=0, sticky="ew"
        )
        self.selected_label.bind("<Configure>", self._wrap_label)
        self.stock_line = ttk.Frame(movement)
        self.stock_line.grid(row=1, column=0, sticky="w", pady=3)
        for column, (text, variable) in enumerate((
            ("在庫 ", None), (None, self.stock_number_var), (" 個 ／ ケース入数 ", None),
            (None, self.case_number_var), (" 個", None),
        )):
            label = ttk.Label(self.stock_line, text=text, textvariable=variable,
                              foreground="#1756a9" if variable is not None else "")
            label.grid(row=0, column=column)

        receipt_widgets = ()
        if not self._procurement_enabled:
            incoming = ttk.Frame(movement)
            incoming.grid(row=2, column=0, sticky="ew", pady=(0, 3))
            incoming.columnconfigure(5, weight=1)
            ttk.Label(incoming, text="入荷").grid(row=0, column=0, padx=(0, 8))
            self.receive_cases_entry = ttk.Entry(incoming, textvariable=self.receive_cases_var, width=7)
            self.receive_cases_entry.grid(row=0, column=1)
            ttk.Label(incoming, text="ケース ＋").grid(row=0, column=2, padx=4)
            self.receive_units_entry = ttk.Entry(incoming, textvariable=self.receive_units_var, width=7)
            self.receive_units_entry.grid(row=0, column=3)
            ttk.Label(incoming, text="個").grid(row=0, column=4, padx=4)
            self.receive_button = ttk.Button(incoming, text="入荷する", command=self.receive_stock)
            self.receive_button.grid(row=0, column=6, padx=(8, 0))
            ttk.Label(movement, text="入荷の空欄は0。合計1個以上で登録できます。").grid(
                row=3, column=0, sticky="w", pady=(0, 4)
            )
            receipt_widgets = (self.receive_cases_entry, self.receive_units_entry, self.receive_button)
            self.half_width_entries.extend(receipt_widgets[:2])

        outgoing = ttk.Frame(movement)
        outgoing.grid(row=2 if self._procurement_enabled else 4, column=0, sticky="ew", pady=3)
        outgoing.columnconfigure(3, weight=1)
        ttk.Label(outgoing, text="出荷").grid(row=0, column=0, padx=(0, 10))
        self.ship_quantity_entry = ttk.Entry(outgoing, textvariable=self.ship_quantity_var, width=7)
        self.ship_quantity_entry.grid(row=0, column=1)
        self.half_width_entries.append(self.ship_quantity_entry)
        ttk.Label(outgoing, text="個" if self._sales_enabled else "個（1～在庫数）").grid(row=0, column=2, padx=5)
        if self._sales_enabled:
            self.shipment_kind_combo = ttk.Combobox(outgoing, textvariable=self.shipment_kind_var,
                                                   state="readonly", values=tuple(SHIPMENT_KINDS.values()), width=20)
            self.shipment_kind_combo.grid(row=0, column=3, sticky="ew")
            self.shipment_price_label = ttk.Label(outgoing, text="単価（税込円/個）")
            self.shipment_price_label.grid(row=1, column=0, columnspan=2, sticky="w", pady=(3, 0))
            self.shipment_price_entry = ttk.Entry(outgoing, textvariable=self.shipment_price_var, width=12)
            self.shipment_price_entry.grid(row=1, column=2, columnspan=2, sticky="w", pady=(3, 0))
            self.shipment_reason_label = ttk.Label(outgoing, text="理由（任意）")
            self.shipment_reason_label.grid(row=1, column=0, columnspan=2, sticky="w", pady=(3, 0))
            self.shipment_reason_entry = ttk.Entry(outgoing, textvariable=self.shipment_reason_var, width=24)
            self.shipment_reason_entry.grid(row=1, column=2, columnspan=3, sticky="ew", pady=(3, 0))
            self.half_width_entries.append(self.shipment_price_entry)
        self.ship_button = ttk.Button(outgoing, text="出荷する", command=self.ship_stock)
        self.ship_button.grid(row=0, column=4, padx=(10, 0))
        if self._sales_enabled:
            self.ship_button.bind("<Double-Button-1>", lambda _event: "break")
        actions = ttk.Frame(movement)
        actions.grid(row=3 if self._procurement_enabled else 5, column=0, sticky="ew", pady=(3, 0))
        actions.columnconfigure(1, weight=1)
        self.adjust_button = ttk.Button(actions, text="在庫調整", command=self.open_adjustment)
        self.adjust_button.grid(row=0, column=1, sticky="e")
        self.procurement_button = ttk.Button(actions, text="仕入・入荷", command=self.open_procurement,
                                            state="normal" if self._procurement_enabled else "disabled")
        self.procurement_button.grid(row=0, column=0, sticky="w")
        self.procurement_button.bind("<Double-Button-1>", lambda _event: "break")
        # ダイアログを閉じたEnterの反復・解放が背景の操作を起動しないようにする。
        # ボタンだけで遮断するため、標準messageboxのEnter操作には影響しない。
        for button in (self.save_button, *receipt_widgets[2:], self.ship_button,
                       self.adjust_button, self.procurement_button, self.backup_button,
                        self.csv_import_button, self.csv_template_button, *self._lifecycle_buttons):
            for sequence in ("<Return>", "<KeyRelease-Return>",
                             "<KP_Enter>", "<KeyRelease-KP_Enter>"):
                button.bind(sequence, lambda _event: "break")
        self._movement_widgets = (
            *receipt_widgets,
            self.ship_quantity_entry,
            self.ship_button,
            self.adjust_button,
        )
        if self._sales_enabled:
            self._movement_widgets += (self.shipment_kind_combo, self.shipment_price_entry, self.shipment_reason_entry)
        for row, variable in ((5, self.status_var), (6, self.backup_status_var)):
            label = ttk.Label(body, textvariable=variable, width=1, wraplength=900)
            label.grid(row=row, column=0, sticky="ew", pady=(4, 0))
            label.bind("<Configure>", self._wrap_label)

    def _wrap_label(self, event):
        event.widget.configure(wraplength=max(1, event.width))

    def _fit_db_label(self, _event=None):
        prefix = f"接続先：{self.db_kind} | "
        path = self.db_path
        measure = font.nametofont("TkDefaultFont", root=self).measure
        available = max(1, self.db_label.winfo_width())
        if measure(prefix + path) > available:
            suffix = "\\" + Path(path).name
            path = str(Path(path).anchor) + "…" + suffix
            while measure(prefix + path) > available and len(suffix) > 2:
                suffix = suffix[1:]
                path = "…" + suffix
        self.db_display_var.set(prefix + path)

    def show_connection(self, _event=None):
        messagebox.showinfo("接続先DB", f"接続先：{self.db_kind}\n{self.db_path}\n\n"
                            "区分は起動時の指定値です。DBファイルの真正性を保証しません。", parent=self)
        return "break"

    def _refresh_backup_status(self, *, cached=False):
        if self.backup_manager is not None:
            self.backup_status_var.set(self.backup_manager.describe_status(check_files=not cached))

    def _schedule_backup_status(self):
        if self._backup_status_timer is None:
            self._backup_status_timer = self.after(60_000, self._tick_backup_status)

    def _tick_backup_status(self):
        self._backup_status_timer = None
        self._refresh_backup_status(cached=True)
        self._schedule_backup_status()

    def destroy(self):
        if hasattr(self, "product_name_suggestions"):
            self.product_name_suggestions.close()
        if hasattr(self, "ime_input"):
            self.ime_input.close()
        for attribute in ("_backup_status_timer", "_startup_backup_id"):
            identifier = getattr(self, attribute, None)
            if identifier is not None:
                self.after_cancel(identifier)
                setattr(self, attribute, None)
        super().destroy()

    def _run_backup(self, *, manual=False, trigger):
        """業務の保存結果と独立して、バックアップ結果だけを通知する。"""
        result = self.backup_manager.run(manual=manual, trigger=trigger)
        self._refresh_backup_status()
        return result

    def _begin_backup(self):
        if self.backup_manager is None or self._backup_active or not self.begin_stock_operation():
            return False
        self._backup_active = True
        self.backup_button.configure(state="disabled")
        return True

    def _end_backup(self):
        self._backup_active = False
        self.end_stock_operation()

    def _first_draw(self, event):
        if self._startup_backup_id is None and self.tree.winfo_viewable():
            self._startup_backup_id = self.after_idle(self._finish_startup)

    def _finish_startup(self):
        self._startup_backup_id = None
        if not self.tree.winfo_viewable():
            return  # 最小化中なら次の描画イベントを待つ。
        self.tree.unbind("<Expose>", self._expose_binding)
        stage = "初回表示"
        try:
            if self.db_kind == "デモ":
                startup.present(self)
                startup.notice(f"初回表示完了。Alt+Tabで「{demo_paths.APP_TITLE}」を選べます。")
            stage = "起動時バックアップ"
            self.end_stock_operation()
            self.startup_backup()
        except Exception as exc:
            # Tk のコールバックからメイン処理へ失敗を伝える。
            self.startup_error = startup.failure(stage, exc)
            self.quit()
            return
        self._startup_pending = False
        if self._close_after_startup:
            self.request_close()

    def startup_backup(self):
        if not self._begin_backup():
            return
        try:
            if self.db_kind == "デモ":
                startup.notice("起動時バックアップ開始。")
            result = self._run_backup(trigger="startup")
            if self.db_kind == "デモ":
                startup.backup_notice(result)
            if (not result.success or getattr(result, "state_error", None)
                    or getattr(result, "warning", None)):
                message = result.message
                if result.success and result.path:
                    message += f"\n保存先：{result.path}\n作成日時：{result.created_at}"
                messagebox.showwarning("起動時バックアップの警告", message, parent=self)
        finally:
            self._end_backup()

    def manual_backup(self):
        if not self._begin_backup():
            return
        try:
            result = self._run_backup(manual=True, trigger="manual")
            if not result.success:
                messagebox.showerror("バックアップ作成失敗", result.message, parent=self)
            elif getattr(result, "state_error", None) or getattr(result, "warning", None):
                messagebox.showwarning("バックアップの警告", f"{result.message}\n保存先：{result.path}\n作成日時：{result.created_at}", parent=self)
            else:
                messagebox.showinfo(
                    "バックアップ作成完了",
                    f"バックアップを作成・検証しました。\n保存先：{result.path}\n作成日時：{result.created_at}",
                    parent=self,
                )
        finally:
            self._end_backup()

    def _ask_shutdown_retry(self, message):
        """終了をマウスで明示するまで、Enterだけでは終了させない。"""
        dialog = tk.Toplevel(self)
        dialog.title("終了時バックアップの警告")
        dialog.transient(self)
        dialog.resizable(False, False)
        body = ttk.Frame(dialog, padding=18)
        body.grid()
        ttk.Label(body, text=message + "\n\n再試行するか、バックアップせずに終了できます。",
                  wraplength=540).grid(row=0, column=0, columnspan=2, pady=(0, 16))
        answer = {"retry": True}

        def choose(retry):
            answer["retry"] = retry
            dialog.destroy()

        retry_button = ttk.Button(body, text="再試行", command=lambda: choose(True))
        retry_button.grid(row=1, column=0, padx=8)
        close_button = ttk.Button(body, text="そのまま終了", command=lambda: choose(False))
        close_button.grid(row=1, column=1, padx=8)
        for widget in (dialog, retry_button, close_button):
            for sequence in ("<Return>", "<KeyRelease-Return>",
                             "<KP_Enter>", "<KeyRelease-KP_Enter>"):
                widget.bind(sequence, lambda _event: "break")
        dialog.protocol("WM_DELETE_WINDOW", lambda: choose(True))
        dialog.bind("<Escape>", lambda _event: choose(True))
        dialog.grab_set()
        retry_button.focus_set()
        self.wait_window(dialog)
        return answer["retry"]

    def request_close(self):
        if self._startup_pending:
            self._close_after_startup = True
            return
        if self._stock_operation_active or self._backup_active:
            return
        if self.backup_manager is None:
            self.destroy()
            return
        if not self._begin_backup():
            return
        try:
            while True:
                result = self._run_backup(trigger="shutdown")
                if result.success:
                    if getattr(result, "state_error", None) or getattr(result, "warning", None):
                        title = "バックアップ成功・状態記録警告" if getattr(result, "state_error", None) else "バックアップ成功・警告"
                        messagebox.showwarning(title, f"{result.message}\n保存先：{result.path}\n作成日時：{result.created_at}", parent=self)
                    break
                if not self._ask_shutdown_retry(result.message):
                    break
        finally:
            self._end_backup()
        self.destroy()

    def open_history(self, source):
        if self._backup_active or self._csv_active:
            return None
        window = self._history_windows.get(source)
        if window is not None and window.winfo_exists():
            window.deiconify()
            window.lift()
            window.code_entry.focus_set()
            return window
        try:
            reader = self.store.open_history_reader()
        except (ValidationError, sqlite3.Error, OSError) as exc:
            show_history_error(self, exc)
            return None
        try:
            window = HistoryWindow(self, reader, source)
        except Exception:
            reader.close()
            raise
        self._history_windows[source] = window
        return window

    def _clear_quantities(self):
        if not self._procurement_enabled:
            self.receive_cases_var.set("")
            self.receive_units_var.set("")
        self.ship_quantity_var.set("")
        if self._sales_enabled:
            self.shipment_kind_var.set("")
            self.shipment_price_var.set("")
            self.shipment_reason_var.set("")

    def open_adjustment(self):
        if self._editing_code is None or self._stock_operation_active:
            return None
        if self._loaded_product is not None and not self._loaded_product.is_active:
            self._show_error(ValidationError("無効商品の在庫調整はできません。再有効化してください。"))
            return None
        window = self._adjustment_window
        if window is not None and window.winfo_exists():
            if window.code == self._editing_code:
                window.deiconify()
                window.lift()
                window.quantity_entry.focus_set()
                return window
            window.destroy()
        self._adjustment_window = AdjustmentWindow(self, self._editing_code)
        return self._adjustment_window

    def open_procurement(self):
        if not self._procurement_enabled or self._stock_operation_active or self._csv_active or self._backup_active:
            return None
        window = self._procurement_window
        if window is not None and window.winfo_exists():
            window.deiconify()
            window.lift()
            window.name_entry.focus_set()
            return window
        self._procurement_window = open_procurement_window(self, self.store.db_path, self._editing_code)
        return self._procurement_window

    def begin_stock_operation(self):
        if self._stock_operation_active:
            return False
        self._stock_operation_active = True
        self.csv_import_button.configure(state="disabled")
        self.csv_template_button.configure(state="disabled")
        self.backup_button.configure(state="disabled")
        self.save_button.configure(state="disabled")
        self.procurement_button.configure(state="disabled")
        if self._sales_enabled:
            self.price_csv_button.configure(state="disabled")
        for button in self._lifecycle_buttons:
            button.configure(state="disabled")
        for widget in self._movement_widgets:
            widget.configure(state="disabled")
        return True

    def end_stock_operation(self):
        self._stock_operation_active = False
        self.csv_import_button.configure(state="normal")
        self.csv_template_button.configure(state="normal")
        self.backup_button.configure(state="normal" if self.backup_manager is not None else "disabled")
        self.save_button.configure(state="normal")
        self.procurement_button.configure(state="normal" if self._procurement_enabled else "disabled")
        if self._sales_enabled:
            self.price_csv_button.configure(state="disabled" if self._price_csv_blocked else "normal")
        for widget in self._movement_widgets:
            widget.configure(state="normal" if self._editing_code is not None else "disabled")
        if self._sales_enabled:
            self._set_shipment_controls()
        self._set_product_controls()

    def _set_product_controls(self):
        product = self._loaded_product
        active = product is not None and product.is_active and not self._stock_operation_active
        if not active:
            for widget in self._movement_widgets:
                widget.configure(state="disabled")
        if self._lifecycle_enabled:
            enabled = product is not None and not self._stock_operation_active and not self._lifecycle_blocked
            self.product_state_button.configure(
                text="再有効化" if product is not None and not product.is_active else "無効化",
                state="normal" if enabled else "disabled")
            self.delete_product_button.configure(state="normal" if enabled else "disabled")

    def toggle_product_active(self):
        if self._loaded_product is not None:
            self._manage_product("deactivate" if self._loaded_product.is_active else "reactivate")

    def deactivate_product(self):
        self._manage_product("deactivate")

    def reactivate_product(self):
        self._manage_product("reactivate")

    def delete_product(self):
        self._manage_product("delete")

    def _manage_product(self, action):
        if (not self._lifecycle_enabled or self._editing_code is None or self._lifecycle_blocked
                or not self.begin_stock_operation()):
            return
        code = self._editing_code
        verb = {"deactivate": "無効化", "reactivate": "再有効化", "delete": "完全削除"}[action]
        saving = saved = False
        try:
            product = self.store.get_product(code)
            revision_id = None
            if action == "delete":
                check = self.store.check_deletion(code)
                if not check.can_delete:
                    raise ValidationError(check.reason)
                revisions = self.store.list_product_history(code, limit=1).items
                revision_id = revisions[0].id if revisions else 0
            explanation = ("商品と関連するすべての履歴・仕入情報・出荷情報を削除します。元に戻せません。"
                           if action == "delete" else "商品・在庫・履歴は保持します。")
            if messagebox.askyesno(
                    f"商品の{verb}", f"商品コード：{code}\n商品名：{product.name}\n\n{explanation}\n{verb}しますか？",
                    parent=self, default="no") is not True:
                return
            saving = True
            if action == "delete":
                self.store.delete_product(code, expected_product=product, expected_revision_id=revision_id)
            else:
                operation = self.store.deactivate_product if action == "deactivate" else self.store.reactivate_product
                product = operation(code, expected_product=product)
            saved = True
            # 削除済みの選択と入力は、関連画面の更新に先立って解除する。
            if action == "delete":
                self.tree.selection_remove(self.tree.selection())
                self._show_new_form()
            for window in (self._adjustment_window, self._procurement_window):
                if window is not None and window.winfo_exists() and window.code == code:
                    window.destroy()
            main_ok = self.refresh_products(preferred_code=None if action == "delete" else code)
            history_ok = True
            procurement = self._procurement_window
            if (action == "delete" and procurement is not None and procurement.winfo_exists()
                    and not procurement.load_history()):
                history_ok = False
            for window in self._history_windows.values():
                if window.winfo_exists() and not window.reload_after_stock_change():
                    history_ok = False
            if main_ok and history_ok:
                self._show_success(f"商品『{product.name}』（{code}）を{verb}しました。")
            else:
                raise ValidationError("画面更新に失敗しました。")
        except (ValidationError, sqlite3.Error, OSError, tk.TclError) as exc:
            if saved:
                self._show_error(ValidationError(f"{verb}は完了しました。再実行せず、画面を読み込み直してください。\n{exc}"))
            else:
                if saving and is_uncertain_stock_error(exc):
                    self._lifecycle_blocked = True
                if isinstance(exc, ConflictError):
                    self.refresh_products(preferred_code=code)
                show_stock_error(self, exc, saving=saving)
        finally:
            self.end_stock_operation()

    def _product_values(self, product):
        values = (product.code, product.name)
        if self._sales_enabled:
            values += ("未設定" if product.sale_unit_price_yen is None else price_text(product.sale_unit_price_yen),)
        values += (product.case_size, product.stock, product.reorder_point,
                   "要発注" if product.needs_reorder else "")
        return values + (("有効" if product.is_active else "無効"),) if self._lifecycle_enabled else values

    def import_csv(self):
        if not self.begin_stock_operation():
            return
        self._csv_active = True
        try:
            path = filedialog.askopenfilename(parent=self, title="商品CSVを選択",
                                              filetypes=(("CSVファイル", "*.csv"),))
            if not path:
                return
            try:
                demo_paths.check_csv(path)
                rows = self.store.prepare_product_import(read_product_csv(path, allow_sale_price=self._sales_enabled))
            except OSError:
                self._show_error(ValidationError("CSVファイルを読み込めません。保存先とアクセス権を確認してください。"))
                return
            except (ValidationError, sqlite3.Error) as exc:
                show_stock_error(self, exc)
                return
            count, total = len(rows), sum(row.stock for row in rows)
            if not messagebox.askyesno(
                "CSV取込の確認", f"新商品 {count}件、初期在庫 合計{total}個を登録します。\n登録しますか？",
                parent=self, default=messagebox.NO,
            ):
                return
            try:
                result = self.store.import_products(rows)
            except (ValidationError, sqlite3.Error, OSError) as exc:
                show_stock_error(self, exc, saving=True)
                return
            message = f"CSVから{result.product_count}件を登録しました。初期在庫：合計{result.total_stock}個。"
            warning = message + "\n保存は完了しましたが、画面更新に失敗しました。再取込せず、読み込み直してください。"
            try:
                refreshed = self.refresh_products(failure_message=warning)
                for window in self._history_windows.values():
                    if window.winfo_exists():
                        refreshed = window.reload_after_stock_change() and refreshed
            except (ValidationError, sqlite3.Error, OSError, tk.TclError):
                refreshed = False
            if refreshed:
                self._show_success(message)
            else:
                self.status_var.set(warning)
                messagebox.showwarning("CSV取込完了・画面更新の警告", warning, parent=self)
        finally:
            self._csv_active = False
            self.end_stock_operation()

    def save_csv_template(self):
        if not self.begin_stock_operation():
            return
        self._csv_active = True
        try:
            template_type = tk.StringVar(self, value="従来5列CSV")
            options = ({"filetypes": (("従来5列CSV", "*.csv"), ("販売単価付き6列CSV", "*.csv")),
                        "typevariable": template_type} if self._sales_enabled else
                       {"filetypes": (("CSVファイル", "*.csv"),)})
            path = filedialog.asksaveasfilename(
                parent=self, title="CSVひな形を保存", defaultextension=".csv",
                initialfile="商品取込ひな形.csv", confirmoverwrite=False, **options,
            )
            if not path:
                return
            try:
                try:
                    demo_paths.check_csv(path)
                    stream = open(path, "x", encoding="utf-8-sig", newline="")
                except FileExistsError:
                    if not messagebox.askyesno("上書きの確認", "既存のファイルを上書きしますか？",
                                              parent=self, default=messagebox.NO):
                        return
                    stream = open(path, "w", encoding="utf-8-sig", newline="")
                with stream:
                    write_csv_template(stream, include_sale_price=(
                        self._sales_enabled and template_type.get() == "販売単価付き6列CSV"))
            except OSError:
                self._show_error(ValidationError("CSVひな形を保存できません。保存先とアクセス権を確認してください。"))
                return
            self._show_success("CSVひな形を保存しました。")
        finally:
            self._csv_active = False
            self.end_stock_operation()

    def _has_unsaved_price_csv_input(self):
        """一括更新前に、既存の商品編集・出荷入力の破棄を防ぐ。"""
        product = self._loaded_product
        expected = ("", "", "", "", "") if product is None else (
            product.code, product.name, str(product.case_size), str(product.reorder_point),
            "" if product.sale_unit_price_yen is None else str(product.sale_unit_price_yen))
        actual = tuple(variable.get() for variable in (self.code_var, self.name_var, self.case_size_var,
                                                       self.reorder_point_var, self.master_price_var))
        return actual != expected or any(variable.get() for variable in (
            self.ship_quantity_var, self.shipment_kind_var, self.shipment_price_var, self.shipment_reason_var))

    def import_sale_prices_csv(self):
        if not self._sales_enabled or self._stock_operation_active or self._price_csv_blocked:
            return
        if self._has_unsaved_price_csv_input():
            self._show_error(ValidationError("未保存の商品編集・出荷入力があります。保存するか、入力をクリアしてから単価CSV更新を開いてください。"))
            return
        if not self.begin_stock_operation():
            return
        self._csv_active = True
        saving = saved = False
        try:
            plan = choose_sale_price_update(self)
            if plan is None:
                return
            saving = True
            result = self.store.update_sale_prices(plan)
            saved = True
            refreshed = self.refresh_products()
            # 在庫履歴は不変なので、販売単価訂正の入力や選択を再読込で破棄しない。
            window = self._history_windows.get("product")
            if window is not None and window.winfo_exists():
                refreshed = window.reload_after_stock_change() and refreshed
            if not refreshed:
                raise ValidationError("画面更新に失敗しました。")
            self._show_success(f"販売単価を{result.changed_count}件更新しました。"
                               f"うち未設定化：{result.cleared_count}件、変更なし：{result.unchanged_count}件。")
        except (ValidationError, sqlite3.Error, OSError, tk.TclError) as exc:
            self._price_csv_blocked = saved or (saving and is_uncertain_stock_error(exc))
            if saved:
                self._show_error(ValidationError("販売単価の更新は完了しましたが、表示更新に失敗しました。"
                    "再更新せず、商品変更履歴を確認して画面を開き直してください。\n" + str(exc)))
            else:
                show_stock_error(self, exc, saving=saving)
        finally:
            self._csv_active = False
            self.end_stock_operation()

    def refresh_after_stock_change(self, product, *, preserve_edits=False):
        """確定済み結果を保持し、検索条件を維持して開いている画面を更新する。"""
        warning = "保存は完了しましたが、画面更新に失敗しました。読み込み直してください。"
        if preserve_edits:
            try:
                product = self.store.get_product(product.code)
                if product.code in self._products:
                    self._products[product.code] = product
                    self.tree.item(product.code,
                                   values=self._product_values(product),
                                   tags=("low_stock",) if product.needs_reorder else ())
                if self._editing_code == product.code:
                    # 編集時のマスタ比較値を保ち、今回確定した在庫だけを更新する。
                    self._loaded_product = replace(self._loaded_product, stock=product.stock, is_active=product.is_active)
                    self._show_stock(product)
                    self._set_product_controls()
                main_ok = True
            except (ValidationError, sqlite3.Error, OSError, tk.TclError):
                self._show_error(ValidationError(warning))
                main_ok = False
        else:
            self._show_product(product)
            main_ok = self.refresh_products(preferred_code=product.code, failure_message=warning)
        history_ok = True
        for window in self._history_windows.values():
            if window.winfo_exists() and not window.reload_after_stock_change():
                history_ok = False
        if main_ok and not history_ok:
            self._show_error(ValidationError(warning))
        return main_ok and history_ok

    def _show_new_form(self):
        self._editing_code = None
        self._loaded_product = None
        self.code_entry.configure(state="normal")
        self.code_var.set("")
        self.name_var.set("")
        self.case_size_var.set("")
        self.reorder_point_var.set("")
        if self._sales_enabled:
            self.master_price_var.set("")
        self.editor_title_var.set("商品を新規登録（初期在庫0個）")
        self.save_button.configure(text="登録する")
        self.selected_var.set("一覧から商品を選択してください。")
        self.selected_label.configure(foreground="")
        self.stock_var.set("")
        self.stock_number_var.set("")
        self.case_number_var.set("")
        self.stock_line.grid_remove()
        self._clear_quantities()
        for widget in self._movement_widgets:
            widget.configure(state="disabled")
        self._set_product_controls()

    def new_product(self):
        if self._stock_operation_active:
            return
        self.tree.selection_remove(self.tree.selection())
        self._show_new_form()
        self.status_var.set("新しい商品を入力してください。")
        self.code_entry.focus_set()

    def _show_product(self, product: Product):
        self._editing_code = product.code
        self._loaded_product = product
        self.code_var.set(product.code)
        self.code_entry.configure(state="readonly")
        self.name_var.set(product.name)
        self.case_size_var.set(str(product.case_size))
        self.reorder_point_var.set(str(product.reorder_point))
        if self._sales_enabled:
            self.master_price_var.set("" if product.sale_unit_price_yen is None else str(product.sale_unit_price_yen))
        self.editor_title_var.set("選択した商品を編集")
        self.save_button.configure(text="変更を保存")
        self.selected_var.set(f"{product.code}  {product.name}" + ("（無効）" if not product.is_active else ""))
        self.selected_label.configure(foreground="#1756a9")
        self._show_stock(product)
        self._clear_quantities()
        for widget in self._movement_widgets:
            widget.configure(state="disabled" if self._stock_operation_active else "normal")
        if self._sales_enabled:
            self._set_shipment_controls()
        self._set_product_controls()

    def _show_stock(self, product):
        self.stock_var.set(f"在庫 {product.stock} 個 ／ ケース入数 {product.case_size} 個")
        self.stock_number_var.set(str(product.stock))
        self.case_number_var.set(str(product.case_size))
        self.stock_line.grid()

    def _on_select(self, _event=None):
        selected = self.tree.selection()
        product = self._products.get(selected[0]) if selected else None
        if product is None:
            self._show_new_form()
        elif product.code != self._editing_code:
            self._show_product(product)

    def refresh_products(self, preferred_code=None, failure_message=None):
        """検索を維持して一覧を再取得し、表示中なら選択商品も更新する。"""
        try:
            options = {"include_inactive": self.include_inactive_var.get()} if self._lifecycle_enabled else {}
            products = self.store.list_products(self.search_var.get(), **options)
        except (ValidationError, sqlite3.Error, OSError) as exc:
            self._show_error(ValidationError(failure_message) if failure_message else exc)
            return False
        selected_code = preferred_code if preferred_code is not None else self._editing_code
        self._products = {product.code: product for product in products}
        self.tree.delete(*self.tree.get_children())
        for product in products:
            self.tree.insert(
                "", "end", iid=product.code,
                values=self._product_values(product),
                tags=("low_stock",) if product.needs_reorder else (),
            )
        self.count_var.set(f"表示：{len(products)} 商品")
        if selected_code in self._products:
            self.tree.selection_set(selected_code)
            self.tree.focus(selected_code)
            self.tree.see(selected_code)
            self._show_product(self._products[selected_code])
        else:
            self._show_new_form()
        return True

    def _show_error(self, exc):
        if isinstance(exc, ValidationError):
            message = str(exc)
        else:
            message = f"データベースを操作できませんでした。\n{database_error_message(exc)}"
        self.status_var.set(message.replace("\n", " "))
        messagebox.showerror("入力・保存エラー", message, parent=self)

    def _show_success(self, message):
        self.status_var.set(message)
        messagebox.showinfo(demo_paths.APP_TITLE, message, parent=self, default=messagebox.OK)

    def _reload_after_conflict(self, exc):
        code = self._editing_code
        if self.refresh_products(preferred_code=code) and code not in self._products:
            # 商品名の変更で検索対象から外れた場合も、最新の商品を表示する。
            self.search_var.set("")
            self.refresh_products(preferred_code=code)
        self._show_error(exc)

    def save_product(self):
        if self._stock_operation_active:
            return
        try:
            arguments = (self.name_var.get(), self.case_size_var.get(), self.reorder_point_var.get())
            pricing = {"sale_unit_price_yen": self.master_price_var.get()} if self._sales_enabled else {}
            if self._editing_code is None:
                code = validate_new_product_code(self.code_var.get())
                product = self.store.add_product(code, *arguments, **pricing)
                verb = "登録"
            else:
                product = self.store.update_product(
                    self._editing_code, *arguments, expected_product=self._loaded_product, **pricing
                )
                verb = "更新"
        except ConflictError as exc:
            self._reload_after_conflict(exc)
            return
        except (ValidationError, sqlite3.Error) as exc:
            self._show_error(exc)
            return
        self._show_product(product)
        if self.refresh_products(
            preferred_code=product.code,
            failure_message="保存は完了しました。一覧の更新に失敗したため、再読み込みしてください",
        ):
            self._show_success(f"商品『{product.name}』を{verb}しました。")

    def receive_stock(self):
        if self._procurement_enabled or self._editing_code is None or self._stock_operation_active:
            return
        cases = self.receive_cases_var.get()
        quantity = self.receive_units_var.get()
        try:
            product = self.store.receive(
                self._editing_code, cases, quantity,
                expected_case_size=self._loaded_product.case_size,
            )
        except ConflictError as exc:
            self._reload_after_conflict(exc)
            return
        except (ValidationError, sqlite3.Error) as exc:
            self._show_error(exc)
            return
        # コミット済みの数量は、一覧再取得が失敗しても再送信させない。
        self._show_product(product)
        if self.refresh_products(
            preferred_code=product.code,
            failure_message="保存は完了しました。一覧の更新に失敗したため、再読み込みしてください",
        ):
            # 保存時の検証済み入力と、同じトランザクションで取得したケース入数を使う。
            # 先頭の0を除き、正常な長い入力もintの桁数制限にかけない。
            amount = (int(cases.strip().lstrip("0") or "0") * product.case_size
                      + int(quantity.strip().lstrip("0") or "0"))
            self._show_success(f"{product.name}を{amount}個入荷しました。在庫：{product.stock}個")

    def ship_stock(self):
        if self._sales_enabled:
            return self._ship_with_sales()
        if self._editing_code is None or self._stock_operation_active:
            return
        quantity = self.ship_quantity_var.get()
        try:
            product = self.store.ship(self._editing_code, quantity)
        except (ValidationError, sqlite3.Error) as exc:
            self._show_error(exc)
            return
        self._show_product(product)
        if self.refresh_products(
            preferred_code=product.code,
            failure_message="保存は完了しました。一覧の更新に失敗したため、再読み込みしてください",
        ):
            amount = int(quantity.strip().lstrip("0") or "0")
            self._show_success(f"{product.name}を{amount}個出荷しました。在庫：{product.stock}個")

    def _shipment_kind_changed(self, *_args):
        kind = self.shipment_kind_var.get()
        price = self._loaded_product.sale_unit_price_yen if self._loaded_product is not None else None
        self.shipment_price_var.set(str(price) if kind == SHIPMENT_KINDS["SALE"] and price is not None else "")
        self.shipment_reason_var.set("")
        self._shipment_edited()

    def _shipment_edited(self, *_args):
        if not self._stock_operation_active:
            self._shipment_saved = False
        self._set_shipment_controls()

    def _set_shipment_controls(self):
        kind = self.shipment_kind_var.get()
        enabled = (self._loaded_product is not None and self._loaded_product.is_active
                   and not self._stock_operation_active and not self._shipment_blocked)
        self.shipment_kind_combo.configure(state="readonly" if enabled else "disabled")
        for widget in (self.shipment_price_entry, self.shipment_price_label):
            widget.grid() if kind == SHIPMENT_KINDS["SALE"] else widget.grid_remove()
        for widget in (self.shipment_reason_entry, self.shipment_reason_label):
            widget.grid() if kind == SHIPMENT_KINDS["OTHER"] else widget.grid_remove()
        self.shipment_price_entry.configure(state="normal" if enabled and kind == SHIPMENT_KINDS["SALE"] else "disabled")
        self.shipment_reason_entry.configure(state="normal" if enabled and kind == SHIPMENT_KINDS["OTHER"] else "disabled")
        self.ship_button.configure(state="normal" if enabled and not self._shipment_saved else "disabled")

    def _ship_with_sales(self):
        if (self._editing_code is None or self._stock_operation_active or self._shipment_blocked
                or self._shipment_saved or not self.begin_stock_operation()):
            return
        self._set_shipment_controls()
        saving = saved = False
        try:
            code, quantity = self._editing_code, self.ship_quantity_var.get()
            kind = next((key for key, label in SHIPMENT_KINDS.items() if label == self.shipment_kind_var.get()), None)
            price = sale_price(self.shipment_price_var.get()) if kind == "SALE" else None
            reason = self.shipment_reason_var.get() if kind == "OTHER" else None
            saving = True
            product = self.store.ship(code, quantity, shipment_kind=kind,
                                      sale_unit_price_yen=price, other_reason=reason)
            saved = True
            self._shipment_saved = True
            if self.refresh_after_stock_change(product):
                self._show_success(f"{product.name}を{int(quantity.strip().lstrip('0') or '0')}個出荷しました。"
                                   f"在庫：{product.stock}個")
            else:
                self._shipment_blocked = True
                self.status_var.set("出荷保存は完了しましたが、表示更新に失敗しました。"
                                    "再出荷せず、履歴を確認して画面を開き直してください。")
        except (ValidationError, sqlite3.Error, OSError, tk.TclError) as exc:
            self._shipment_blocked = saved or (saving and is_uncertain_stock_error(exc))
            message = database_error_message(exc)
            if saved:
                message = "出荷保存は完了しましたが、画面更新に失敗しました。再出荷せず、履歴を確認してください。\n" + message
            elif self._shipment_blocked:
                message += "\n保存結果を確認できません。再出荷せず、履歴を確認して画面を開き直してください。"
            self._show_error(ValidationError(message))
        finally:
            self.end_stock_operation()


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if args:
        if args in (["--help"], ["-h"]):
            if sys.stdout:
                print("python app.py  デモ専用。保存先の指定はできません。")
            return 0
        if sys.stderr:
            print("デモ版では起動引数を使用できません。旧オプションは廃止しました。", file=sys.stderr)
        return 2
    store = None
    stage = "デモDB準備"
    try:
        startup.notice(f"{demo_paths.APP_TITLE}　{stage}開始。")
        path = prepare_database()
        store = InventoryStore(path)
        manager = BackupManager(path, backup_root=demo_paths.root() / "backups",
                                state_root=demo_paths.root() / "backup-status")
        startup.notice("デモDB準備完了。")
        stage = "画面初期化"
        startup.notice("画面初期化開始。")
        startup.identify()
        app = InventoryApp(store, backup_manager=manager, db_kind="demo")
        startup.notice("画面初期化完了。")
        stage = "初回表示"
        startup.notice("初回表示開始。")
        app.mainloop()
        message = getattr(app, "startup_error", None)
        if not isinstance(message, str):
            return 0
        app.destroy()
    except Exception as exc:
        message = startup.failure(stage, exc)
    finally:
        if store is not None:
            store.close()
    if sys.stderr:
        startup.notice(message, error=True)
    else:
        messagebox.showerror(demo_paths.APP_TITLE, message)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
