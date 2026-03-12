"""
将 input/ 目录下的 xlsx 文件转换为 JSON 文件，输出到 output/ 目录。
每个 xlsx 文件的每个 Sheet 都会生成一个对应的 JSON 文件。
"""

import json
import os
from pathlib import Path

import openpyxl

INPUT_DIR = Path(__file__).parent / "input"
OUTPUT_DIR = Path(__file__).parent / "output"


def xlsx_to_json(xlsx_path: Path, output_dir: Path) -> None:
    wb = openpyxl.load_workbook(xlsx_path, read_only=True, data_only=True)

    for sheet_name in wb.sheetnames:
        ws = wb[sheet_name]
        rows = list(ws.iter_rows(values_only=True))

        if not rows:
            print(f"  [跳过] {xlsx_path.name} / {sheet_name}：空 Sheet")
            continue

        headers = [str(h) if h is not None else f"col_{i}" for i, h in enumerate(rows[0])]
        records = []

        # 输出文件名：<xlsx文件名(不含后缀)>[_<sheet名>(多Sheet时)].json
        stem = xlsx_path.stem
        if len(wb.sheetnames) > 1:
            safe_sheet = sheet_name.replace("/", "_").replace("\\", "_")
            project = f"{stem}_{safe_sheet}"
        else:
            project = stem

        for row in rows[1:]:
            # project 字段置顶
            record = {"project": project}
            for header, value in zip(headers, row):
                # 将不可序列化的类型转为字符串
                if value is None:
                    record[header] = None
                elif hasattr(value, "isoformat"):
                    # datetime / date 对象
                    record[header] = value.isoformat()
                elif header == "file" and isinstance(value, str):
                    # 统一路径分隔符为 /
                    record[header] = value.replace("\\", "/")
                else:
                    record[header] = value

            # 仅保留 .java 文件（忽略大小写），否则跳过该条记录
            file_path = record.get("file")
            if not (isinstance(file_path, str) and file_path.lower().endswith(".java")):
                continue

            records.append(record)

        stem = xlsx_path.stem
        if len(wb.sheetnames) > 1:
            safe_sheet = sheet_name.replace("/", "_").replace("\\", "_")
            out_name = f"{stem}_{safe_sheet}.json"
        else:
            out_name = f"{stem}.json"

        out_path = output_dir / out_name
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(records, f, ensure_ascii=False, indent=2)

        print(f"  [完成] {out_path.name}  ({len(records)} 条记录)")

    wb.close()


def merge_json(output_dir: Path) -> None:
    """将 output/ 下所有非 data.json 的 JSON 文件合并为 data.json。"""
    all_records = []
    for json_file in sorted(output_dir.glob("*.json")):
        if json_file.name == "data.json":
            continue
        with open(json_file, encoding="utf-8") as f:
            data = json.load(f)
        all_records.extend(data)
        print(f"  合并 {json_file.name}：{len(data)} 条")

    out_path = output_dir / "data.json"
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(all_records, f, ensure_ascii=False, indent=2)
    print(f"  [完成] data.json  (共 {len(all_records)} 条记录)")


def main() -> None:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    xlsx_files = sorted(INPUT_DIR.glob("*.xlsx"))
    if not xlsx_files:
        print("未在 input/ 目录中找到任何 .xlsx 文件。")
        return

    for xlsx_path in xlsx_files:
        print(f"正在处理：{xlsx_path.name}")
        xlsx_to_json(xlsx_path, OUTPUT_DIR)

    print("\n正在合并为 data.json ...")
    merge_json(OUTPUT_DIR)
    print("\n全部完成。")


if __name__ == "__main__":
    main()
