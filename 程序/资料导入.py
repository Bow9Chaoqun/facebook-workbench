"""Fill blank account cells from operator-supplied TXT files; never registers accounts."""

import argparse
from datetime import date, datetime
import hashlib
import json
import os
from pathlib import Path
import re
from copy import copy
import shutil
import subprocess
import sys
import tempfile

ROOT=Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent / '运行依赖'))

from 表格读取 import HEADERS
import 英文资料生成
import 本地姓名库
EMAIL_PATTERN=re.compile(r'[^\s@]+@[^\s@]+\.[^\s@]+')


class ImportProblem(RuntimeError):
    pass


def text_lines(path,optional=False):
    try:
        text=Path(path).read_text(encoding='utf-8-sig')
    except FileNotFoundError:
        if optional:
            return
        raise ImportProblem('找不到导入资料文件，请先填写配置资料中的 TXT。') from None
    except UnicodeError:
        raise ImportProblem('TXT 不是 UTF-8 编码，请在记事本中另存为 UTF-8。') from None
    except OSError:
        raise ImportProblem('找不到导入资料文件，请先填写配置资料中的 TXT。') from None
    for number,line in enumerate(text.splitlines(),1):
        if not line.strip() or line.startswith('# ') or line=='#':
            continue
        yield number,line


def check_email(value,number,kind):
    if not EMAIL_PATTERN.fullmatch(value):
        raise ImportProblem(f'{kind}第{number}行邮箱格式不正确，或包含多余空格。')


def read_sources(email_path,people_path,settings_path):
    try:
        settings=json.loads(Path(settings_path).read_text(encoding='utf-8-sig'))
    except FileNotFoundError:
        settings={'统一注册密码':''}
    except (OSError,ValueError):
        raise ImportProblem('无法读取自动填表设置.json，请检查文件和 JSON 格式。') from None
    if not isinstance(settings,dict) or set(settings)!={'统一注册密码'} or not isinstance(settings['统一注册密码'],str):
        raise ImportProblem('自动填表设置.json 必须包含字符串字段“统一注册密码”。')
    emails={}
    for number,line in text_lines(email_path):
        parts=line.split('----',3)
        if len(parts)!=4:
            raise ImportProblem(f'邮箱原始资料第{number}行不是邮箱----邮箱密码----clientId----refreshToken 四段格式。')
        email,_mail_password,client,token=parts
        check_email(email,number,'邮箱原始资料')
        if not client or not token or any(character.isspace() for character in client+token):
            raise ImportProblem(f'邮箱原始资料第{number}行授权字段为空或含空白字符。')
        key=email.casefold()
        item={'email':email,'clientId':client,'refreshToken':token}
        if key in emails and any(emails[key][field]!=item[field] for field in ('clientId','refreshToken')):
            raise ImportProblem(f'邮箱原始资料第{number}行出现同一邮箱的不同授权值，请先核对。')
        emails.setdefault(key,item)
    if not emails:
        raise ImportProblem('邮箱原始资料.txt 没有可导入的邮箱，请先填写。')
    people={}
    for number,line in text_lines(people_path,optional=True):
        parts=line.split('----',5)
        if len(parts) not in (5,6):
            raise ImportProblem(f'人员资料第{number}行应为邮箱----姓氏----名字----出生日期----性别，可选追加注册密码。')
        email,last,first,birthday,gender=parts[:5]
        check_email(email,number,'人员资料')
        password=parts[5] if len(parts)==6 and parts[5].strip() else settings['统一注册密码']
        profile={'手机号或邮箱':email}
        for field,value in (('姓氏',last),('名字',first),('出生日期',birthday),('性别',gender),('密码',password)):
            if value.strip():
                profile[field]=value
        if '出生日期' in profile:
            try:
                if not re.fullmatch(r'\d{4}-\d{2}-\d{2}',birthday) or date.fromisoformat(birthday)>date.today():
                    raise ValueError()
            except ValueError:
                raise ImportProblem(f'人员资料第{number}行：出生日期如填写，必须是有效的 YYYY-MM-DD 日期且不能晚于今天。') from None
        if any(ord(character)<32 or ord(character)==127 for value in profile.values() for character in value):
            raise ImportProblem(f'人员资料第{number}行含控制字符，请使用普通文本。')
        key=email.casefold()
        if key in people:
            raise ImportProblem(f'人员资料第{number}行邮箱重复，请保留唯一一条。')
        people[key]=profile
    records=[]
    for key,mailbox in emails.items():
        profile=people.get(key,{'手机号或邮箱':mailbox['email']}).copy()
        if '密码' not in profile and settings['统一注册密码'].strip():
            profile['密码']=settings['统一注册密码']
        if any(ord(character)<32 or ord(character)==127 for value in profile.values() for character in value):
            raise ImportProblem('待导入资料含控制字符，请检查人员资料和统一注册密码。')
        records.append({'profile':profile,'mailbox':mailbox})
    return records


def load_book(path):
    try:
        from openpyxl import load_workbook
        return load_workbook(path,data_only=False,keep_links=True)
    except Exception:
        raise ImportProblem('无法读取账号表，请保存并关闭 Excel/WPS 后重试。') from None


def cell_value(value):
    if isinstance(value,datetime): return value.date().isoformat()
    if isinstance(value,date): return value.isoformat()
    return value


def plan_import(book,records,*,auto_generate_english=True):
    from openpyxl.utils.cell import coordinate_to_tuple
    if '账号资料' not in book.sheetnames:
        raise ImportProblem('表格缺少“账号资料”工作表。')
    sheet=book['账号资料']
    if [sheet.cell(5,column).value for column in range(1,10)]!=HEADERS:
        raise ImportProblem('第5行表头与模板不一致，本次未修改。')
    if sheet.max_row>100005:
        raise ImportProblem('表格使用区域过大，请先清除多余空白区域。')
    original_max_row=sheet.max_row
    existing={}
    used_identifiers=set()
    free=[]
    for row in range(6,max(sheet.max_row,6)+1):
        values=[sheet.cell(row,column).value for column in range(1,10)]
        if values[0] not in (None,''):
            used_identifiers.add(str(values[0]))
        email=values[1]
        if email not in (None,''):
            if not isinstance(email,str) or not EMAIL_PATTERN.fullmatch(email):
                raise ImportProblem(f'账号表第{row}行邮箱格式不正确。')
            key=email.casefold()
            if key in existing:
                raise ImportProblem('账号表存在重复邮箱，请先核对重复行。')
            existing[key]=row
        elif all(value in (None,'') for value in values[1:]):
            free.append(row)
    changes=[]
    extended=[]
    updated=set()
    new_count=0
    generated_rows=0
    next_row=max(sheet.max_row+1,6)
    next_identifier=1
    for record in records:
        profile,mailbox=record['profile'],record['mailbox']
        key=mailbox['email'].casefold()
        row=existing.get(key)
        if row is None:
            row=free.pop(0) if free else next_row
            if row==next_row:
                extended.append(row);next_row+=1
            new_count+=1
            existing[key]=row
        identifier=sheet.cell(row,1).value if row<=original_max_row else None
        if identifier in (None,''):
            while str(next_identifier) in used_identifiers:
                next_identifier+=1
            identifier=str(next_identifier)
            used_identifiers.add(identifier)
            next_identifier+=1
        existing_gender=cell_value(sheet.cell(row,6).value) if row<=original_max_row else None
        eng=本地姓名库.get_random_local_profile(gender=profile.get('性别') or (str(existing_gender) if existing_gender else None)) if auto_generate_english else None
        desired=[str(identifier),mailbox['email'],profile.get('姓氏',''),profile.get('名字',''),profile.get('出生日期',''),profile.get('性别',''),profile.get('密码',''),mailbox['clientId'],mailbox['refreshToken']]
        eng_fallbacks={3:eng['姓氏'],4:eng['名字'],5:eng['出生日期'],6:eng['性别'],7:eng['密码']} if eng else {}
        row_generated=False
        for column,wanted in enumerate(desired,1):
            from openpyxl.utils import get_column_letter
            address=f'{get_column_letter(column)}{row}'
            old=cell_value(sheet.cell(row,column).value) if row<=original_max_row else None
            if column in (3,4,5,6,7) and not wanted.strip():
                if old in (None,'') and column in eng_fallbacks:
                    wanted=eng_fallbacks[column]
                    row_generated=True
                else:
                    continue
            if old not in (None,''):
                equal=(str(old)==wanted)
                if column==1: equal=True  # Existing record identifiers are preserved.
                if column==2: equal=isinstance(old,str) and old.casefold()==wanted.casefold()
                if not equal:
                    raise ImportProblem(f'账号表第{row}行“{HEADERS[column-1]}”已有不同值，已停止；不会覆盖或混用资料。')
                continue
            changes.append({'address':address,'value':wanted,'kind':'date' if column==5 else 'text'})
            updated.add(row)
        if row_generated:
            generated_rows+=1
    freeze_row,freeze_col=coordinate_to_tuple(sheet.freeze_panes) if sheet.freeze_panes else (1,1)
    return {'changes':changes,'extendedRows':extended,'styleRow':max(original_max_row,6),
            'freezeRows':freeze_row-1,'freezeColumns':freeze_col-1,
            'new_rows':new_count,'changed_rows':len(updated),'source_count':len(records),
            'generated_rows':generated_rows}


def color_key(color):
    if color is None: return None
    return (color.type,str(color.value).casefold(),round(color.tint or 0,6))


def style_key(cell,ignore_number_format=False):
    font,fill,align=cell.font,cell.fill,cell.alignment
    borders=[]
    for name in ('left','right','top','bottom'):
        side=getattr(cell.border,name)
        borders.append((side.style,color_key(side.color) if side.style else None))
    return (font.name,font.sz,bool(font.bold),bool(font.italic),font.underline,font.vertAlign,bool(font.strike),color_key(font.color),
            fill.patternType if fill.patternType not in (None,'none') else None,color_key(fill.fgColor) if fill.patternType else None,
            align.horizontal or 'general',align.vertical or 'bottom',bool(align.wrapText),bool(align.shrinkToFit),align.textRotation or 0,align.indent or 0,
            tuple(borders),None if ignore_number_format else cell.number_format)


def validate_output(original,updated,plan):
    if original.sheetnames!=updated.sheetnames:
        raise ImportProblem('表格组件未能保留工作表结构，原文件未修改。')
    if set(original.defined_names)!=set(updated.defined_names):
        raise ImportProblem('表格组件未能保留命名区域，原文件未修改。')
    changes={change['address']:change for change in plan['changes']}
    for source in original:
        target=updated[source.title]
        if source.freeze_panes!=target.freeze_panes or set(map(str,source.merged_cells.ranges))!=set(map(str,target.merged_cells.ranges)):
            raise ImportProblem('表格组件未能保留冻结区域或合并区域，原文件未修改。')
        if source.sheet_view.showGridLines!=target.sheet_view.showGridLines:
            raise ImportProblem('表格组件未能保留网格线设置，原文件未修改。')
        def validations(sheet):
            return sorted((str(rule.sqref),rule.type,rule.operator,rule.formula1,rule.formula2,bool(rule.allowBlank)) for rule in sheet.data_validations.dataValidation)
        if validations(source)!=validations(target):
            raise ImportProblem('表格组件未能保留下拉验证规则，原文件未修改。')
        for row in source.iter_rows():
            for cell in row:
                other=target[cell.coordinate]
                change=changes.get(cell.coordinate) if source.title=='账号资料' else None
                if change:
                    actual=cell_value(other.value)
                    if actual!=change['value'] or other.data_type=='f':
                        raise ImportProblem('写入值与提供资料不一致，原文件未修改。')
                elif cell.value!=other.value or (cell.data_type=='f')!=(other.data_type=='f'):
                    raise ImportProblem('表格组件更改了非目标单元格，原文件未修改。')
                if style_key(cell,ignore_number_format=bool(change))!=style_key(other,ignore_number_format=bool(change)):
                    raise ImportProblem('表格组件未能保留原单元格样式，原文件未修改。')
                if not change:
                    first_link=(cell.hyperlink.target,cell.hyperlink.location) if cell.hyperlink else None
                    second_link=(other.hyperlink.target,other.hyperlink.location) if other.hyperlink else None
                    if first_link!=second_link:
                        raise ImportProblem('表格组件未能保留原链接，原文件未修改。')
        for row in range(1,source.max_row+1):
            before,after=source.row_dimensions[row],target.row_dimensions[row]
            first_height=before.height or source.sheet_format.defaultRowHeight
            second_height=after.height or target.sheet_format.defaultRowHeight
            if abs(first_height-second_height)>0.05 or bool(before.hidden)!=bool(after.hidden):
                raise ImportProblem('表格组件未能保留行高或隐藏行，原文件未修改。')
        for column,dimension in source.column_dimensions.items():
            other=target.column_dimensions[column]
            if abs((dimension.width or 0)-(other.width or 0))>0.05 or bool(dimension.hidden)!=bool(other.hidden):
                raise ImportProblem('表格组件未能保留列宽或隐藏状态，原文件未修改。')
    # Also check cells in newly extended rows.
    for address,change in changes.items():
        if cell_value(updated['账号资料'][address].value)!=change['value']:
            raise ImportProblem('新增行的数据核对失败，原文件未修改。')


def ensure_closed(path):
    if os.name!='nt': return
    import ctypes
    from ctypes import wintypes
    create=ctypes.windll.kernel32.CreateFileW
    create.argtypes=[wintypes.LPCWSTR,wintypes.DWORD,wintypes.DWORD,wintypes.LPVOID,wintypes.DWORD,wintypes.DWORD,wintypes.HANDLE]
    create.restype=wintypes.HANDLE
    handle=create(str(path),0xC0000000,0,None,3,0x80,None)
    if handle==wintypes.HANDLE(-1).value:
        raise ImportProblem('无法独占访问账号表。请先保存并关闭 Excel/WPS，再重新运行自动填写。')
    ctypes.windll.kernel32.CloseHandle(wintypes.HANDLE(handle))


def _write_plan_openpyxl(source,output,plan):
    book=load_book(source)
    try:
        sheet=book['账号资料']
        style_row=plan['styleRow']
        for row in plan['extendedRows']:
            sheet.row_dimensions[row].height=sheet.row_dimensions[style_row].height
            for col in range(1,10):
                src_cell=sheet.cell(style_row,col)
                dst_cell=sheet.cell(row,col)
                if src_cell.has_style:
                    dst_cell.font=copy(src_cell.font)
                    dst_cell.fill=copy(src_cell.fill)
                    dst_cell.border=copy(src_cell.border)
                    dst_cell.alignment=copy(src_cell.alignment)
                    dst_cell.number_format=src_cell.number_format
                dst_cell.value=None
        for change in plan['changes']:
            cell=sheet[change['address']]
            if change['kind']=='date':
                cell.value=date.fromisoformat(change['value'])
                cell.number_format='yyyy-mm-dd'
            else:
                val=change['value']
                cell.value="'"+val if isinstance(val,str) and val.startswith('=') else val
                cell.number_format='@'
        book.save(output)
    finally:
        book.close()


def write_plan(target,original,plan,backup_dir):
    if not plan['changes']: return None
    ensure_closed(target)
    digest=hashlib.sha256(target.read_bytes()).digest()
    node=Path.home()/'.cache'/'codex-runtimes'/'codex-primary-runtime'/'dependencies'/'node'/'bin'/'node.exe'
    engine=Path(__file__).with_name('表格写入.mjs')
    logs=target.parent/'运行记录'
    logs.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.资料填充-',dir=logs) as directory:
        folder=Path(directory)
        if not folder.resolve().is_relative_to(logs.resolve()):
            raise ImportProblem('临时文件路径检查失败。')
        source,output,result=folder/'源表.xlsx',folder/'填写后.xlsx',folder/'结果.json'
        shutil.copy2(target,source)
        if node.is_file() and engine.is_file():
            payload={**plan,'input':str(source),'output':str(output)}
            payload_path=folder/'写入计划.json'
            payload_path.write_text(json.dumps(payload,ensure_ascii=False),encoding='utf-8')
            process=subprocess.run([str(node),str(engine),str(payload_path),str(result)],capture_output=True,timeout=180)
            try: status=json.loads(result.read_text(encoding='utf-8'))
            except (OSError,ValueError): status={}
            if process.returncode or not status.get('ok'):
                stage=status.get('stage','unknown')
                if stage=='load_engine':
                    _write_plan_openpyxl(source,output,plan)
                else:
                    raise ImportProblem(f'表格写入组件未完成（{stage}），原文件未修改。')
        else:
            _write_plan_openpyxl(source,output,plan)
        after=load_book(output)
        try: validate_output(original,after,plan)
        finally: after.close()
        ensure_closed(target)
        if hashlib.sha256(target.read_bytes()).digest()!=digest:
            raise ImportProblem('表格在填写期间发生变化，已停止保存；请关闭 Excel/WPS 后重试。')
        backup_dir.mkdir(parents=True,exist_ok=True)
        backup=backup_dir/f'账号表_{datetime.now():%Y%m%d_%H%M%S_%f}.xlsx'
        shutil.copy2(target,backup)
        os.replace(output,target)
        return backup


def main():
    parser=argparse.ArgumentParser(description='按邮箱匹配 TXT 资料，只补账号表的空白单元格。')
    parser.add_argument('--表格',type=Path,default=ROOT/'批量账号.xlsx')
    parser.add_argument('--邮箱资料',type=Path,default=ROOT/'配置资料'/'邮箱原始资料.txt')
    parser.add_argument('--人员资料',type=Path,default=ROOT/'配置资料'/'人员资料.txt')
    parser.add_argument('--设置',type=Path,default=ROOT/'配置资料'/'自动填表设置.json')
    parser.add_argument('--预览',action='store_true')
    args=parser.parse_args()
    records=read_sources(args.邮箱资料,args.人员资料,args.设置)
    book=load_book(args.表格)
    try:
        plan=plan_import(book,records)
        print(f"读取 {plan['source_count']} 套资料，待补 {len(plan['changes'])} 个单元格，涉及 {plan['changed_rows']} 行。")
        print('人员资料为选填；未提供字段保留表格原值，新行对应字段留空。')
        if args.预览:
            print('仅预览，没有修改表格。');return 0
        backup=write_plan(args.表格,book,plan,ROOT/'历史版本'/'账号表备份')
    finally: book.close()
    if backup:
        print('资料已写入批量账号.xlsx，原表已备份到历史版本/账号表备份。')
        print('请打开表格核对后，再运行 01-检查资料.bat。本工具不会打开网站或提交注册。')
    else: print('资料已经一致，无需修改表格。')
    return 0


if __name__=='__main__':
    try: sys.exit(main())
    except ImportProblem as failure:
        print(f'未填写：{failure}',file=sys.stderr);sys.exit(1)
    except Exception as failure:
        print(f'导入未完成（{type(failure).__name__}），请检查文件状态；没有输出账号凭据。',file=sys.stderr);sys.exit(1)
