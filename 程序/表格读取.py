"""Read the local Excel template without changing cells or executing formulas."""

from datetime import date, datetime
import hashlib
import importlib
import importlib.util
from pathlib import Path
import subprocess
import sys


HEADERS = ["编号", "邮箱", "姓氏", "名字", "出生日期", "性别", "注册密码", "clientId", "refreshToken"]


class ExcelInputError(RuntimeError):
    pass


def load_excel_document(path):
    if importlib.util.find_spec("openpyxl") is None:
        local_dependencies = Path(__file__).resolve().parent / "运行依赖"
        print("正在准备 Excel 读取依赖……", flush=True)
        try:
            subprocess.run([sys.executable, "-m", "pip", "install", "--target", str(local_dependencies), "openpyxl"], check=True)
        except subprocess.CalledProcessError:
            raise ExcelInputError("Excel 读取依赖安装失败，请检查网络。") from None
        sys.path.insert(0, str(local_dependencies))
        importlib.invalidate_caches()
    from openpyxl import load_workbook
    try:
        workbook = load_workbook(path, read_only=True, data_only=False, keep_links=False)
    except Exception:
        raise ExcelInputError("无法读取 Excel，请先保存文件，并确认它是 .xlsx 格式。") from None
    try:
        if "账号资料" not in workbook.sheetnames:
            raise ExcelInputError("找不到“账号资料”工作表，请使用随附模板。")
        sheet = workbook["账号资料"]
        header = [sheet.cell(5, column).value for column in range(1, 10)]
        if header != HEADERS:
            raise ExcelInputError("第5行表头已更改，请恢复模板中的九列名称和顺序。")
        if sheet.max_row is not None and sheet.max_row > 100005:
            raise ExcelInputError("表格使用区域过大，请清除末尾多余区域后重试。")
        records = []
        for number, row in enumerate(sheet.iter_rows(min_row=6, max_col=9), 6):
            if number > 100005:
                raise ExcelInputError("表格数据超过读取范围，请分成较小文件。")
            values = [cell.value for cell in row]
            if all(value is None or value == "" for value in values):
                continue
            for cell in row:
                if cell.data_type in ("f", "e"):
                    raise ExcelInputError(f"第{number}行含公式或错误值；请将账号资料按文本输入。")
            identifier, email, last, first, birthday, gender, password, client_id, token = values
            if isinstance(birthday, datetime):
                birthday = birthday.date().isoformat()
            elif isinstance(birthday, date):
                birthday = birthday.isoformat()
            for column, value in zip(HEADERS[1:], [email, last, first, birthday, gender, password, client_id, token]):
                if not isinstance(value, str) or not value.strip():
                    raise ExcelInputError(f"第{number}行的“{column}”未填写，或不是文本/有效日期。")
            if identifier is None or identifier == "":
                identifier = "account-" + hashlib.sha256(email.casefold().encode()).hexdigest()[:16]
            elif isinstance(identifier, int) and not isinstance(identifier, bool):
                identifier = str(identifier)
            if not isinstance(identifier, str):
                raise ExcelInputError(f"第{number}行编号格式不正确。")
            records.append({
                "id": identifier,
                "profile": {"姓氏": last, "名字": first, "出生日期": birthday,
                            "性别": gender, "手机号或邮箱": email, "密码": password},
                "mailbox": {"email": email, "clientId": client_id, "refreshToken": token},
            })
        return {"accounts": records}
    finally:
        workbook.close()
