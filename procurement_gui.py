"""ホームと同じv2 DBを使う、仕入先管理・入荷登録・仕入履歴画面。"""

from pathlib import Path
import sqlite3
import tkinter as tk
from tkinter import messagebox, simpledialog, ttk

from history_gui import _isolate_enter
from history_view import HistoryPager, format_jst, value_text
from inventory import ConflictError, HistoryReader, ValidationError
from receipts import ReceiptProcurementReader, ReceiptStore
from schema import database_error_message
from stock_gui import is_uncertain_stock_error
from suppliers import SupplierStore
from windows_ime import HalfWidthInput


def _purchase_total_value(value):
    """入力文字列をAPIへ渡す型に変換する。金額の範囲・形式はAPIが検証する。"""
    amount = value.strip()
    if amount and amount.isascii() and amount.isdecimal():
        try:
            return int(amount.lstrip("0") or "0")
        except ValueError:
            pass  # 極端に長い文字列も、APIの金額検証に渡す。
    return amount or None


def _revision_error_message(exc):
    """APIの例外や制約は変えず、仕入訂正のDB由来の入力エラーを表示用に整形する。"""
    message = database_error_message(exc)
    if isinstance(exc, ValidationError) and isinstance(exc.__cause__, sqlite3.IntegrityError):
        if message == "procurement correction requires a reason":
            return "仕入情報を訂正するには、訂正理由を入力してください。"
        if message.startswith("CHECK constraint failed: reason "):
            return "訂正理由はNUL・改行を含まない1〜200文字で入力してください。"
    return message


def open_procurement_window(parent, db_path, product_code=None):
    """ホームの既存DBと選択コードを受け取る。探索・新規作成・移行は行わない。"""
    store = None
    receipt_store = None
    window = None
    try:
        if db_path is None or db_path == "":
            raise ValidationError("ホームで使用中のDBの絶対パスを指定してください。")
        path = Path(db_path)
        if not path.is_absolute():
            raise ValidationError("ホームで使用中のDBの絶対パスを指定してください。")
        path = path.resolve()
        home_store = getattr(parent, "store", None)
        if home_store is None or path != Path(home_store.db_path).resolve():
            raise ValidationError("ホームと同じDBを指定してください。")
        if not path.is_file():
            raise ValidationError("ホームのDBファイルが見つかりません。")
        store = SupplierStore(path)
        receipt_store = ReceiptStore(path)
        window = _ProcurementWindow(parent, store, receipt_store, path, product_code)
        return window
    except (ValidationError, sqlite3.Error, OSError, tk.TclError) as exc:
        messagebox.showerror("仕入・入荷", database_error_message(exc), parent=parent)
        return None
    finally:
        # 正常に作られた画面だけが接続の所有者になる。
        if store is not None and window is None:
            try:
                if receipt_store is not None:
                    receipt_store.close()
            finally:
                store.close()


class _ProcurementWindow(tk.Toplevel):
    def __init__(self, parent, store, receipt_store, db_path, product_code):
        super().__init__(parent)
        self.store = store
        self.receipt_store = receipt_store
        self.code = product_code
        self.product = None
        self._receipt_saved = False
        self.ime_input = None
        self._owns_ime = False
        self._closed = False
        self._busy = False
        self._blocked = False
        self._history_db_path = db_path
        self.history_reader = None
        self.procurement_reader = None
        self.history_pager = HistoryPager(self._load_history_page)
        self._history_rows = ()
        self._history_dirty = True
        self._revision = None
        self._revision_suppliers = ()
        self._revision_cancelled = False
        self._revision_saved = False
        self._revision_stale = False
        try:
            self.title("仕入・入荷")
            self.transient(parent)
            self.columnconfigure(0, weight=1)
            self.rowconfigure(0, weight=1)
            self.name_var = tk.StringVar(self)
            self.status_var = tk.StringVar(self)
            self.history_status_var = tk.StringVar(self)
            body = ttk.Frame(self, padding=8)
            body.grid(sticky="nsew")
            body.columnconfigure(1, weight=1)
            body.rowconfigure(1, weight=1)
            body.rowconfigure(3, weight=3)
            self.db_label = ttk.Label(body, text=f"接続先DB：{db_path}", wraplength=540)
            self.db_label.grid(row=0, column=0, columnspan=5, sticky="w", pady=(0, 4))

            def show_status(*_args):
                # 終了時のIME通知は、子ウィジェットの破棄後にも届く。
                if self._closed or not self.db_label.winfo_exists():
                    return
                messages = (f"接続先DB：{db_path}", self.status_var.get(), self.history_status_var.get())
                self.db_label.configure(text="\n".join(dict.fromkeys(message for message in messages if message)))

            for variable in (self.status_var, self.history_status_var):
                variable.trace_add("write", show_status)
            self.tree = ttk.Treeview(body, columns=("name", "state"),
                                     show="headings", selectmode="browse", height=2)
            self.tree.heading("name", text="仕入先名")
            self.tree.heading("state", text="有効／無効")
            self.tree.column("name", width=360, minwidth=140)
            self.tree.column("state", width=90, stretch=False, anchor="center")
            self.tree.grid(row=1, column=0, columnspan=3, sticky="nsew")
            scrollbar = ttk.Scrollbar(body, orient="vertical", command=self.tree.yview)
            scrollbar.grid(row=1, column=3, sticky="ns")
            self.tree.configure(yscrollcommand=scrollbar.set)
            ttk.Label(body, text="仕入先名").grid(row=2, column=0, sticky="w", pady=3)
            self.name_entry = ttk.Entry(body, textvariable=self.name_var)
            self.name_entry.grid(row=2, column=1, sticky="ew", padx=8, pady=3)
            self.save_button = ttk.Button(body, text="登録", command=self.add_supplier)
            self.save_button.grid(row=2, column=2, pady=3)
            self.save_button.bind("<Double-Button-1>", lambda _event: "break")
            self.close_button = ttk.Button(body, text="閉じる", command=self.close)
            self.close_button.grid(row=2, column=4, sticky="e", padx=(8, 0))
            actions = ttk.Frame(body)
            actions.grid(row=1, column=4, sticky="n", padx=(8, 0))
            self.rename_button = ttk.Button(
                actions, text="名称変更", command=lambda: self.change_supplier("rename"))
            self.deactivate_button = ttk.Button(
                actions, text="無効化", command=lambda: self.change_supplier("deactivate"))
            self.reactivate_button = ttk.Button(
                actions, text="再有効化", command=lambda: self.change_supplier("reactivate"))
            for column, button in enumerate((self.rename_button, self.deactivate_button, self.reactivate_button)):
                button.grid(row=0, column=column, padx=(0, 4) if column < 2 else 0)
                button.bind("<Double-Button-1>", lambda _event: "break")
            # 上部は維持し、下部だけを切り替える。幅は履歴の全列幅に引きずらせない。
            self.tabs = ttk.Notebook(body, width=1)
            self.tabs.grid(row=3, column=0, columnspan=5, sticky="nsew", pady=(4, 0))
            self.receipt_frame = ttk.LabelFrame(self.tabs, text="入荷登録", padding=6)
            self.tabs.add(self.receipt_frame, text="入荷登録")
            self.receipt_frame.columnconfigure(1, weight=1)
            self.receipt_product_var = tk.StringVar(self)
            self.receipt_code_var = tk.StringVar(self)
            self.receipt_case_size_var = tk.StringVar(self)
            self.receipt_cases_var = tk.StringVar(self)
            self.receipt_units_var = tk.StringVar(self)
            self.receipt_total_var = tk.StringVar(self)
            ttk.Label(self.receipt_frame, text="商品名").grid(row=0, column=0, sticky="w")
            self.receipt_product_label = ttk.Label(
                self.receipt_frame, textvariable=self.receipt_product_var, wraplength=360)
            self.receipt_product_label.grid(row=0, column=1, columnspan=3, sticky="w", padx=8, pady=2)
            ttk.Label(self.receipt_frame, text="商品コード").grid(row=4, column=0, sticky="w")
            self.receipt_code_label = ttk.Label(self.receipt_frame, textvariable=self.receipt_code_var)
            self.receipt_code_label.grid(row=4, column=1, sticky="w", padx=8, pady=2)
            ttk.Label(self.receipt_frame, text="ケース入数（個）").grid(row=4, column=2, sticky="w")
            self.receipt_case_size_label = ttk.Label(self.receipt_frame, textvariable=self.receipt_case_size_var)
            self.receipt_case_size_label.grid(row=4, column=3, sticky="w", padx=8, pady=2)
            ttk.Label(self.receipt_frame, text="ケース数").grid(row=1, column=0, sticky="w")
            self.receipt_cases_entry = ttk.Entry(
                self.receipt_frame, textvariable=self.receipt_cases_var, width=8)
            self.receipt_cases_entry.grid(row=1, column=1, sticky="w", padx=8, pady=2)
            ttk.Label(self.receipt_frame, text="バラ数量").grid(row=1, column=2, sticky="w")
            self.receipt_units_entry = ttk.Entry(
                self.receipt_frame, textvariable=self.receipt_units_var, width=8)
            self.receipt_units_entry.grid(row=1, column=3, sticky="w", padx=8, pady=2)
            ttk.Label(self.receipt_frame, text="仕入先（任意）").grid(row=2, column=0, sticky="w")
            self.receipt_supplier_combo = ttk.Combobox(
                self.receipt_frame, state="readonly", postcommand=self.refresh_receipt_choices)
            self.receipt_supplier_combo.grid(row=2, column=1, columnspan=3, sticky="ew", padx=8, pady=2)
            ttk.Label(self.receipt_frame, text="税込仕入合計金額（任意・円）").grid(row=3, column=0, sticky="w")
            self.receipt_total_entry = ttk.Entry(
                self.receipt_frame, textvariable=self.receipt_total_var, width=12)
            self.receipt_total_entry.grid(row=3, column=1, sticky="w", padx=8, pady=2)
            self.receipt_button = ttk.Button(
                self.receipt_frame, text="入荷登録", command=self.receive_stock)
            self.receipt_button.grid(row=3, column=3, sticky="e", padx=8)
            self.receipt_button.bind("<Double-Button-1>", lambda _event: "break")
            self._build_history_widgets()
            for variable in (self.receipt_cases_var, self.receipt_units_var):
                variable.trace_add("write", self._receipt_edited)
            self._receipt_suppliers = ()
            self._refresh_suppliers()
            self._load_receipt_product()
            self._set_controls()
            _isolate_enter(self, lambda: None)
            self.protocol("WM_DELETE_WINDOW", self.close)
            numeric_entries = (self.receipt_cases_entry, self.receipt_units_entry,
                               self.receipt_total_entry, self.revision_total_entry)
            self.ime_input = getattr(parent, "ime_input", None)
            if self.ime_input is None:
                self._owns_ime = True
                self.ime_input = HalfWidthInput(self, numeric_entries, self.status_var.set)
            else:
                self.ime_input.register_window(self, numeric_entries)
            self.name_entry.focus_set()
            self.update_idletasks()
            self.minsize(self.winfo_reqwidth(), self.winfo_reqheight())
            # 両タブの要求サイズで起動し、余剰高さはユーザーが拡大した場合だけ一覧へ配る。
            self.tabs.bind("<<NotebookTabChanged>>", self._history_tab_changed)
        except Exception:
            if self._owns_ime and self.ime_input is not None:
                self.ime_input.close()
            super().destroy()
            raise
        self.bind("<Destroy>", self._on_destroy, add="+")

    def _build_history_widgets(self):
        self.history_frame = ttk.Frame(self.tabs, padding=4)
        self.tabs.add(self.history_frame, text="仕入履歴")
        self.history_frame.columnconfigure(0, weight=1)
        self.history_frame.rowconfigure(0, weight=1)
        columns = (("recorded_at", "登録日時（日本時間）", 165),
                   ("code", "商品コード", 100), ("name", "商品名", 180),
                   ("cases", "入荷ケース数", 110), ("units", "入荷バラ数量", 110),
                   ("quantity", "入荷総数量", 100), ("supplier", "仕入先", 180),
                   ("total", "税込仕入合計金額", 180), ("cancelled", "取消状態", 90))
        self.history_tree = ttk.Treeview(
            self.history_frame, columns=[column[0] for column in columns],
            show="headings", selectmode="browse", height=3)
        for key, label, width in columns:
            self.history_tree.heading(key, text=label)
            self.history_tree.column(key, width=width, minwidth=80, stretch=False,
                                     anchor="e" if key in ("cases", "units", "quantity", "total") else "w")
        self.history_tree.tag_configure("cancelled", foreground="#9b2525")
        self.history_tree.grid(row=0, column=0, sticky="nsew")
        vertical = ttk.Scrollbar(self.history_frame, orient="vertical", command=self.history_tree.yview)
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal = ttk.Scrollbar(self.history_frame, orient="horizontal", command=self.history_tree.xview)
        horizontal.grid(row=1, column=0, sticky="ew")
        self.history_tree.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        self.history_tree.bind("<<TreeviewSelect>>", self._history_selected)
        self.revision_frame = ttk.LabelFrame(self.history_frame, text="選択した入荷の仕入情報訂正", padding=4)
        self.revision_frame.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(4, 0))
        self.revision_frame.columnconfigure(1, weight=1)
        self.revision_selection_var = tk.StringVar(self, value="履歴を選択してください。")
        self.revision_total_var = tk.StringVar(self)
        self.revision_reason_var = tk.StringVar(self)
        ttk.Label(self.revision_frame, textvariable=self.revision_selection_var).grid(
            row=0, column=0, columnspan=4, sticky="w")
        ttk.Label(self.revision_frame, text="仕入先").grid(row=1, column=0, sticky="w")
        self.revision_supplier_combo = ttk.Combobox(
            self.revision_frame, state="disabled", width=20, postcommand=self.refresh_revision_choices)
        self.revision_supplier_combo.grid(row=1, column=1, sticky="ew", padx=6, pady=2)
        self.revision_supplier_combo.bind("<<ComboboxSelected>>", self._revision_edited)
        ttk.Label(self.revision_frame, text="税込仕入合計（円）").grid(row=1, column=2, sticky="w")
        self.revision_total_entry = ttk.Entry(
            self.revision_frame, textvariable=self.revision_total_var, width=12)
        self.revision_total_entry.grid(row=1, column=3, sticky="ew", padx=(6, 0), pady=2)
        ttk.Label(self.revision_frame, text="訂正理由").grid(row=2, column=0, sticky="w")
        self.revision_reason_entry = ttk.Entry(self.revision_frame, textvariable=self.revision_reason_var)
        self.revision_reason_entry.grid(row=2, column=1, columnspan=2, sticky="ew", padx=6, pady=2)
        self.revision_button = ttk.Button(self.revision_frame, text="訂正保存", command=self.revise_procurement)
        self.revision_button.grid(row=2, column=3, sticky="e")
        self.revision_button.bind("<Double-Button-1>", lambda _event: "break")
        for variable in (self.revision_total_var, self.revision_reason_var):
            variable.trace_add("write", self._revision_edited)
        footer = ttk.Frame(self.history_frame)
        footer.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(4, 0))
        footer.columnconfigure(0, weight=1)
        self.history_page_var = tk.StringVar(self, value="未取得")
        ttk.Label(footer, textvariable=self.history_page_var).grid(row=0, column=0, sticky="w")
        self.history_refresh_button = ttk.Button(footer, text="再取得", command=self.load_history)
        self.history_previous_button = ttk.Button(footer, text="前へ", command=lambda: self.load_history("previous"))
        self.history_next_button = ttk.Button(footer, text="次へ", command=lambda: self.load_history("next"))
        for column, button in enumerate((self.history_refresh_button, self.history_previous_button,
                                         self.history_next_button), 1):
            button.grid(row=0, column=column, padx=(6, 0))

    def _clear_revision(self):
        self._revision = None
        self._revision_cancelled = self._revision_saved = self._revision_stale = False
        self._revision_suppliers = ()
        self.revision_selection_var.set("履歴を選択してください。")
        self.revision_supplier_combo.configure(values=())
        self.revision_supplier_combo.set("")
        self.revision_total_var.set("")
        self.revision_reason_var.set("")

    def _set_revision_suppliers(self, suppliers, *, select_saved=False):
        if self._revision is None:
            return
        index = self.revision_supplier_combo.current()
        previous = self._revision_suppliers[index] if 0 <= index < len(self._revision_suppliers) else None
        saved = self._revision
        choices = [(None, "未指定")]
        if saved.supplier_id is not None:
            # 無効化・名称変更されても、保存済みのIDと名称を維持できる。
            choices.append((saved.supplier_id, f"{saved.supplier_name_snapshot} [{saved.supplier_id}]（保存済み）"))
        choices.extend((supplier.id, f"{supplier.name} [{supplier.id}]") for supplier in suppliers
                       if supplier.id != saved.supplier_id)
        self._revision_suppliers = tuple(identifier for identifier, _label in choices)
        self.revision_supplier_combo.configure(values=tuple(label for _identifier, label in choices))
        desired = saved.supplier_id if select_saved else previous
        if (select_saved or index >= 0) and desired in self._revision_suppliers:
            self.revision_supplier_combo.current(self._revision_suppliers.index(desired))
        else:
            # 失効した新規候補を「未指定」や保存済み値へ勝手に置換しない。
            self.revision_supplier_combo.set("")

    def _history_selected(self, _event=None):
        if self._closed or self._busy:
            return
        selected = self.history_tree.selection()
        if self._revision is not None and selected == (str(self._revision.receipt_movement_id),):
            return
        self._busy = True
        try:
            self._clear_revision()
            self._set_controls()
            movement = next((item for item in self.history_pager.items
                             if selected == (str(item.id),)), None)
            if movement is None or self._history_dirty:
                return
            latest = self.procurement_reader.get_procurement(movement.id)
            suppliers = self.store.list_suppliers()
            self._revision = latest
            self._revision_cancelled = movement.is_cancelled
            self._display_revision(latest, suppliers)
            self.history_status_var.set("")
        except (ValidationError, sqlite3.Error, OSError, tk.TclError) as exc:
            self._revision = None
            message = "選択した入荷の仕入情報を取得・表示できませんでした。再取得してください。"
            self._show_error(message + "\n" + database_error_message(exc), title="仕入情報参照エラー",
                             status_var=self.history_status_var)
        finally:
            self._busy = False
            self._set_controls()

    def _display_revision(self, latest, suppliers):
        self.revision_selection_var.set(
            f"入荷ID：{latest.receipt_movement_id} ／ 版：{latest.revision_no}"
            + (" ／ 取消済み（訂正不可）" if self._revision_cancelled else " ／ 金額の空欄は未指定"))
        self._set_revision_suppliers(suppliers, select_saved=True)
        self.revision_total_var.set("" if latest.purchase_total_yen is None else str(latest.purchase_total_yen))
        self.revision_reason_var.set("")

    def _revision_edited(self, *_args):
        if not self._closed and not self._busy:
            self._revision_saved = False
            self._set_controls()

    def refresh_revision_choices(self):
        if self._closed or self._busy or self._blocked or self._revision is None:
            return
        self._busy = True
        self._set_controls()
        try:
            self._set_revision_suppliers(self.store.list_suppliers())
            self.history_status_var.set("")
        except (ValidationError, sqlite3.Error, OSError, tk.TclError) as exc:
            self._show_error(database_error_message(exc), title="仕入先候補取得エラー",
                             status_var=self.history_status_var)
        finally:
            self._busy = False
            self._set_controls()

    def revise_procurement(self):
        if (self._closed or self._busy or self._blocked or self._revision is None
                or self._revision_cancelled or self._revision_saved or self._revision_stale
                or self.history_tree.selection() != (str(self._revision.receipt_movement_id),)):
            return
        self._busy = True
        self._set_controls()
        saving = saved = False
        current = self._revision
        try:
            index = self.revision_supplier_combo.current()
            if not 0 <= index < len(self._revision_suppliers):
                raise ValidationError("有効な仕入先・保存済みの仕入先か「未指定」を選択してください。")
            saving = True
            updated = self.receipt_store.revise_procurement(
                current.receipt_movement_id, expected_revision_no=current.revision_no,
                supplier_id=self._revision_suppliers[index],
                purchase_total_yen=_purchase_total_value(self.revision_total_var.get()),
                reason=self.revision_reason_var.get())
            saved = True
            self._revision_saved = True  # 再取得・表示失敗より先に再送を防ぐ。
            if self._closed:
                return
            latest = self.procurement_reader.get_procurement(current.receipt_movement_id)
            suppliers = self.store.list_suppliers()
            self.history_tree.set(str(current.receipt_movement_id), "supplier",
                                  "未指定" if latest.supplier_name_snapshot is None else latest.supplier_name_snapshot)
            self.history_tree.set(str(current.receipt_movement_id), "total",
                                  "未指定" if latest.purchase_total_yen is None else f"{latest.purchase_total_yen:,}円")
            self._revision = latest
            self._display_revision(latest, suppliers)
            self.history_status_var.set(
                "変更がないため、新しい訂正版は作成しませんでした。"
                if updated.revision_no == current.revision_no else
                f"入荷ID {current.receipt_movement_id} の仕入情報を訂正しました（版 {updated.revision_no}）。")
        except (ValidationError, sqlite3.Error, OSError, tk.TclError) as exc:
            self._blocked = self._blocked or (saving and not saved and is_uncertain_stock_error(exc))
            self._revision_stale = saved or isinstance(exc, ConflictError)
            message = _revision_error_message(exc)
            if saved:
                message = "訂正保存は完了しましたが、画面の更新に失敗しました。再保存せず、再取得してください。\n" + message
            elif isinstance(exc, ConflictError):
                message += "\n再取得して最新の仕入情報を選択し直してください。"
            elif self._blocked:
                message += "\n保存結果を確認できません。再保存せず、再取得で履歴を確認し、画面を開き直してください。"
            self._show_error(message, title="仕入情報訂正エラー", status_var=self.history_status_var)
        finally:
            self._busy = False
            self._set_controls()

    def _history_tab_changed(self, _event):
        if not self._closed and self.tabs.select() == str(self.history_frame) and self._history_dirty:
            self.load_history()

    def _load_history_page(self, **filters):
        # 補完が全件成功してからPagerへ返し、途中失敗でページを進めない。
        page = self.history_reader.list_stock_history(kind="receipt", **filters)
        rows = []
        for item in page.items:
            procurement = self.procurement_reader.get_procurement(item.id)
            rows.append((str(item.id), (
                format_jst(item.recorded_at), value_text(item.product_code), value_text(item.name),
                value_text(item.receive_cases), value_text(item.receive_bottles), value_text(item.quantity_delta),
                "未指定" if procurement.supplier_name_snapshot is None else procurement.supplier_name_snapshot,
                "未指定" if procurement.purchase_total_yen is None else f"{procurement.purchase_total_yen:,}円",
                "取消済み" if item.is_cancelled else "未取消"), ("cancelled",) if item.is_cancelled else ()))
        self._history_rows = rows
        return page

    def load_history(self, action="refresh"):
        if self._closed or self._busy:
            return False
        if action != "refresh" and (self._history_dirty or not (
                self.history_pager.has_previous if action == "previous" else self.history_pager.has_next)):
            return False
        self._busy = True
        self._set_controls()
        try:
            if self.history_reader is None:
                reader = HistoryReader(self._history_db_path)
                try:
                    procurement_reader = ReceiptProcurementReader(self._history_db_path)
                except Exception:
                    reader.close()
                    raise
                self.history_reader, self.procurement_reader = reader, procurement_reader
            if action == "refresh":
                self.history_pager.refresh()
            elif action == "previous":
                self.history_pager.previous()
            else:
                self.history_pager.next()
            self._clear_revision()
            self.history_tree.delete(*self.history_tree.get_children())
            for item_id, values, tags in self._history_rows:
                self.history_tree.insert("", "end", iid=item_id, values=values, tags=tags)
            self.history_tree.yview_moveto(0)
            self.history_page_var.set(
                f"{self.history_pager.page_number}ページ ／ 表示 {len(self.history_pager.items)}件（1ページ50件）")
            self.history_status_var.set("履歴がありません。" if not self.history_pager.items else "")
            self._history_dirty = False
            return True
        except (ValidationError, sqlite3.Error, OSError, tk.TclError) as exc:
            self.history_pager.invalidate()
            self._history_rows = ()
            self._history_dirty = True
            self._revision_stale = True
            if not self._closed:
                self.history_page_var.set("未取得")
                message = "仕入履歴を取得・表示できませんでした。再取得してください。"
                self.history_status_var.set(message)
                try:
                    self.history_tree.delete(*self.history_tree.get_children())
                except tk.TclError:
                    pass  # 一覧消去にも失敗しても、失敗表示・通知は維持する。
                messagebox.showerror("仕入履歴参照エラー", message + "\n" + database_error_message(exc), parent=self)
            return False
        finally:
            self._busy = False
            self._set_controls()

    def _refresh_suppliers(self):
        suppliers = self.store.list_suppliers(include_inactive=True)
        self.tree.delete(*self.tree.get_children())
        for supplier in suppliers:
            self.tree.insert("", "end", iid=str(supplier.id),
                             values=(supplier.name, "有効" if supplier.is_active else "無効"))
        self._set_receipt_suppliers([supplier for supplier in suppliers if supplier.is_active])
        self._set_revision_suppliers([supplier for supplier in suppliers if supplier.is_active])

    def _set_receipt_suppliers(self, suppliers):
        index = self.receipt_supplier_combo.current()
        if not self._receipt_suppliers:
            index = 0  # 初回表示だけは「未指定」を選択する。
        previous = self._receipt_suppliers[index] if 0 <= index < len(self._receipt_suppliers) else None
        self._receipt_suppliers = (None, *suppliers)
        self.receipt_supplier_combo.configure(
            values=("未指定", *(f"{supplier.name} [{supplier.id}]" for supplier in suppliers)))
        if index < 0:
            self.receipt_supplier_combo.set("")
        elif previous is None:
            self.receipt_supplier_combo.current(0)
        else:
            selected = next((i for i, supplier in enumerate(self._receipt_suppliers)
                             if supplier is not None and supplier.id == previous.id), None)
            # 無効化された選択を黙って「未指定」に置換して保存しない。
            if selected is None:
                self.receipt_supplier_combo.set("")
            else:
                self.receipt_supplier_combo.current(selected)

    def _load_receipt_product(self):
        self.product = None if self.code is None else self.receipt_store.get_product(self.code)
        self.receipt_code_var.set("商品未選択" if self.product is None else self.product.code)
        self.receipt_product_var.set("ホームで商品を選択して画面を開き直してください。"
                                     if self.product is None else self.product.name + ("（無効）" if not self.product.is_active else ""))
        self.receipt_case_size_var.set("—" if self.product is None else str(self.product.case_size))

    def _receipt_edited(self, *_args):
        self._receipt_saved = False
        self._set_controls()

    def refresh_receipt_choices(self):
        if self._closed or self._busy or self._blocked:
            return
        self._busy = True
        self._set_controls()
        try:
            self._set_receipt_suppliers(self.store.list_suppliers())
        except (ValidationError, sqlite3.Error, OSError, tk.TclError) as exc:
            self._show_error(database_error_message(exc), title="入荷登録エラー")
        finally:
            self._busy = False
            self._set_controls()

    def _set_controls(self):
        if self._closed:
            return
        state = "disabled" if self._busy or self._blocked else "normal"
        self.name_entry.configure(state=state)
        self.save_button.configure(state=state)
        for button in (self.rename_button, self.deactivate_button, self.reactivate_button):
            button.configure(state=state)
        receipt_state = "disabled" if state == "disabled" or self.product is None or not self.product.is_active else "normal"
        for widget in (self.receipt_cases_entry, self.receipt_units_entry, self.receipt_total_entry):
            widget.configure(state=receipt_state)
        self.receipt_button.configure(state="disabled" if self._receipt_saved else receipt_state)
        self.receipt_supplier_combo.configure(state="disabled" if receipt_state == "disabled" else "readonly")
        self.close_button.configure(state="disabled" if self._busy else "normal")
        self.history_refresh_button.configure(state="disabled" if self._busy else "normal")
        for button, available in ((self.history_previous_button, self.history_pager.has_previous),
                                  (self.history_next_button, self.history_pager.has_next)):
            button.configure(state="normal" if available and not self._busy and not self._history_dirty else "disabled")
        revision_enabled = (state == "normal" and self._revision is not None and not self._revision_cancelled
                            and not self._revision_stale and not self._history_dirty
                            and self.history_tree.selection() == (str(self._revision.receipt_movement_id),))
        revision_state = "normal" if revision_enabled else "disabled"
        self.revision_supplier_combo.configure(state="readonly" if revision_enabled else "disabled")
        for entry in (self.revision_total_entry, self.revision_reason_entry):
            entry.configure(state=revision_state)
        self.revision_button.configure(state="normal" if revision_enabled and not self._revision_saved else "disabled")

    def _show_error(self, message, *, title="仕入先登録エラー", status_var=None):
        """既定の共通通知、または明示された履歴通知の一方だけを更新する。"""
        if not self._closed:
            notification = self.status_var if status_var is None else status_var
            notification.set(message.replace("\n", " "))
            messagebox.showerror(title, message, parent=self)

    def add_supplier(self):
        if self._closed or self._busy or self._blocked:
            return
        self._busy = True
        self._set_controls()
        try:
            try:
                supplier = self.store.add_supplier(self.name_var.get())
            except (ValidationError, sqlite3.Error, OSError) as exc:
                self._blocked = is_uncertain_stock_error(exc)
                message = database_error_message(exc)
                if self._blocked:
                    message += "\n保存結果を確認できません。再登録せず、画面を開き直して一覧を確認してください。"
                self._show_error(message)
                return
            if self._closed:
                return
            # コミット済み入力は、一覧更新や通知より先に破棄する。
            self.name_var.set("")
            try:
                self._refresh_suppliers()
            except (ValidationError, sqlite3.Error, OSError, tk.TclError) as exc:
                self._blocked = True
                self._show_error("登録は完了しましたが、一覧の更新に失敗しました。"
                                 "画面を開き直してください。\n" + database_error_message(exc))
            else:
                self.status_var.set(f"仕入先『{supplier.name}』を登録しました。")
        finally:
            self._busy = False
            self._set_controls()

    def change_supplier(self, operation):
        if self._closed or self._busy or self._blocked:
            return
        self._busy = True
        self._set_controls()
        saving = False
        try:
            selected = self.tree.selection()
            if not selected:
                raise ValidationError("一覧から仕入先を選択してください。")
            supplier = next((item for item in self.store.list_suppliers(include_inactive=True)
                             if str(item.id) == selected[0]), None)
            if supplier is None:
                raise ValidationError("仕入先が見つかりません。画面を開き直してください。")
            if operation == "rename":
                name = simpledialog.askstring(
                    "仕入先の名称変更", "変更後の仕入先名：", initialvalue=supplier.name, parent=self)
                if name is None or self._closed:
                    return
                saving = True
                updated = self.store.rename_supplier(supplier.id, name)
                label = "名称変更"
            elif operation == "deactivate":
                if not supplier.is_active:
                    raise ValidationError("有効な仕入先を選択してください。")
                if messagebox.askyesno(
                    "仕入先の無効化", f"仕入先『{supplier.name}』を無効化しますか？",
                    parent=self, default="no",
                ) is not True or self._closed:
                    return
                saving = True
                updated = self.store.deactivate_supplier(supplier.id)
                label = "無効化"
            elif operation == "reactivate":
                if supplier.is_active:
                    raise ValidationError("無効な仕入先を選択してください。")
                saving = True
                updated = self.store.reactivate_supplier(supplier.id)
                label = "再有効化"
            else:
                return
            if self._closed:
                return
            try:
                self._refresh_suppliers()
            except (ValidationError, sqlite3.Error, OSError, tk.TclError) as exc:
                self._blocked = True
                self._show_error(f"{label}は完了しましたが、一覧の更新に失敗しました。"
                                 "画面を開き直してください。\n" + database_error_message(exc))
            else:
                self.status_var.set(f"仕入先『{updated.name}』を{label}しました。")
        except (ValidationError, sqlite3.Error, OSError, tk.TclError) as exc:
            self._blocked = saving and is_uncertain_stock_error(exc)
            message = database_error_message(exc)
            if self._blocked:
                message += "\n保存結果を確認できません。再実行せず、画面を開き直して一覧を確認してください。"
            self._show_error(message)
        finally:
            self._busy = False
            self._set_controls()

    def receive_stock(self):
        if self._closed or self._busy or self._blocked or self.product is None or self._receipt_saved:
            return
        if not self.master.begin_stock_operation():
            return
        self._busy = True
        self._set_controls()
        saving = saved = False
        try:
            index = self.receipt_supplier_combo.current()
            if not 0 <= index < len(self._receipt_suppliers):
                raise ValidationError("有効な仕入先か「未指定」を選択してください。")
            supplier = self._receipt_suppliers[index]
            amount = _purchase_total_value(self.receipt_total_var.get())
            saving = True
            self._history_dirty = True
            product = self.receipt_store.receive(
                self.product.code, self.receipt_cases_var.get(), self.receipt_units_var.get(),
                expected_case_size=self.product.case_size,
                supplier_id=None if supplier is None else supplier.id, purchase_total_yen=amount)
            saved = True
            if self._closed:
                return
            for variable in (self.receipt_cases_var, self.receipt_units_var, self.receipt_total_var):
                variable.set("")
            self._receipt_saved = True
            self.receipt_supplier_combo.current(0)
            self._refresh_suppliers()
            self._load_receipt_product()
            if not self.master.refresh_after_stock_change(product, preserve_edits=True):
                raise ValidationError("ホームの表示更新に失敗しました。")
            self.status_var.set(f"{product.name}の入荷を登録しました。在庫：{product.stock}個")
        except (ValidationError, sqlite3.Error, OSError, tk.TclError) as exc:
            self._blocked = saved or (saving and is_uncertain_stock_error(exc))
            message = database_error_message(exc)
            if isinstance(exc, ConflictError):
                message += "\nホームで商品情報を確認し、この画面を開き直してください。"
            if saved:
                message = "入荷登録は完了しましたが、画面の更新に失敗しました。画面を開き直してください。\n" + message
            elif self._blocked:
                message += "\n保存結果を確認できません。再登録せず、画面を開き直して在庫と履歴を確認してください。"
            self._show_error(message, title="入荷登録エラー")
        finally:
            self._busy = False
            self._set_controls()
            try:
                if self.master.winfo_exists():
                    self.master.end_stock_operation()
            except tk.TclError:
                pass  # 親が既に破棄された場合は、Tk部品を再操作しない。

    def close(self):
        if not self._closed and not self._busy:
            self.destroy()

    def _on_destroy(self, event):
        if event.widget is self and not self._closed:
            self._closed = True
            try:
                if self._owns_ime:
                    self.ime_input.close()
            finally:
                try:
                    if self.history_reader is not None:
                        self.history_reader.close()
                finally:
                    try:
                        if self.procurement_reader is not None:
                            self.procurement_reader.close()
                    finally:
                        try:
                            self.receipt_store.close()
                        finally:
                            self.store.close()

    def destroy(self):
        if not self._closed:
            super().destroy()
