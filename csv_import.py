"""商品新規登録と販売単価更新のUTF-8 CSVを、用途別に検証する。"""

import csv
import io
from pathlib import Path

from inventory import (CSV_COLUMNS, PRICED_CSV_COLUMNS, SALE_PRICE_UPDATE_COLUMNS,
                       SALE_PRICE_CSV_COLUMN,
                       CsvImportError, InitialProduct, SalePriceUpdate,
                       validate_initial_products, validate_sale_price_updates)


def _check_quotes(text, columns=CSV_COLUMNS):
    # 標準のstrict指定だけでは拒否されない、非引用項目内の引用符も検査する。
    # 引用された改行と、その項目の開始物理行は保持する。
    state = 'start'
    column = 0
    start_line = 1
    for line_number, line in enumerate(io.StringIO(text, newline=''), 1):
        for char in line:
            label = columns[column] if column < len(columns) else '列数'
            if state == 'quoted':
                if char == '"':
                    state = 'closed'
            elif state == 'closed' and char == '"':
                state = 'quoted'
            elif char in '\r\n':
                state, column = 'start', 0
                start_line = line_number + 1
            elif char == ',':
                state = 'start'
                column += 1
            elif state == 'closed' or (char == '"' and state != 'start'):
                raise CsvImportError(start_line, label, '引用符の形式が不正です。')
            elif char == '"':
                state = 'quoted'
            else:
                state = 'unquoted'
    if state == 'quoted':
        label = columns[column] if column < len(columns) else '列数'
        raise CsvImportError(start_line, label, '引用符が閉じられていません。')


def _read_rows(path, headers):
    """既存の引用符・文字コード・物理行検証を、指定のヘッダーで共用する。"""
    data = Path(path).read_bytes()
    try:
        text = data.decode('utf-8-sig', errors='strict')
    except UnicodeDecodeError as exc:
        line = data[:exc.start].replace(b'\r\n', b'\n').replace(b'\r', b'\n').count(b'\n') + 1
        raise CsvImportError(line, '文字コード', 'UTF-8（BOMあり・なし）で保存してください。') from exc
    _check_quotes(text, headers[-1])
    reader = csv.reader(io.StringIO(text, newline=''), strict=True)
    rows = []
    start_line = 1
    try:
        header = next(reader, None)
        # 旧単価列だけを正規化する。列順、用途、列数は従来どおり厳密に検証する。
        if header is not None:
            header = [SALE_PRICE_CSV_COLUMN if col == "販売単価（税込円/本）" else col
                      for col in header]
        if header not in [list(columns) for columns in headers]:
            expected = '」または「'.join(','.join(columns) for columns in headers)
            raise CsvImportError(1, 'ヘッダー', '列名・列順を「' + expected + '」にしてください。')
        while True:
            start_line = reader.line_num + 1
            fields = next(reader, None)
            if fields is None:
                break
            if len(fields) != len(header):
                raise CsvImportError(start_line, '列数', f'空行は使用できません。各行は{len(header)}列にしてください。')
            rows.append((start_line, fields))
    except csv.Error as exc:
        raise CsvImportError(start_line, 'CSV形式', '引用符や項目の長さなど、CSVの形式を確認してください。') from exc
    return tuple(header), rows


def read_product_csv(path, *, allow_sale_price=False) -> tuple[InitialProduct, ...]:
    """既定の5列を維持し、v3/v4の呼出元に限り単価付き6列も許可する。"""
    headers = (CSV_COLUMNS, PRICED_CSV_COLUMNS) if allow_sale_price else (CSV_COLUMNS,)
    header, rows = _read_rows(path, headers)
    return validate_initial_products(InitialProduct(line, *fields[:5],
        sale_unit_price_yen=fields[5] if header == PRICED_CSV_COLUMNS else None) for line, fields in rows)


def write_csv_template(stream, *, include_sale_price=False):
    """保存先と上書き確認は呼出元が管理し、既定は従来の5列とする。"""
    csv.writer(stream).writerow(PRICED_CSV_COLUMNS if include_sale_price else CSV_COLUMNS)


def read_sale_price_update_csv(path) -> tuple[SalePriceUpdate, ...]:
    """新規登録CSVを受け付けず、既存商品の単価更新専用形式だけを読む。"""
    _, rows = _read_rows(path, (SALE_PRICE_UPDATE_COLUMNS,))
    return validate_sale_price_updates(SalePriceUpdate(line, *fields) for line, fields in rows)


def write_sale_price_update_template(stream):
    """更新専用の3列ヘッダーを出力する。"""
    csv.writer(stream).writerow(SALE_PRICE_UPDATE_COLUMNS)
