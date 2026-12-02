"""Enrich confirmed-success Excel files from local mailbox records only."""
from pathlib import Path
from 便携运行 import app_root, configure_runtime, browser_launch_options
import argparse
import sys
from 成功表格 import enrich_all_success,SuccessWorkbookError

def main():
    parser=argparse.ArgumentParser(description='整理成功Excel并按邮箱补齐邮箱密码和授权资料。')
    parser.add_argument('--root',type=Path,default=app_root())
    args=parser.parse_args()
    report=enrich_all_success(args.root)
    print(f"整理完成：{report['workbooks']}份表格，更新{report['changed']}份，新增导入{report['imported']}条。")
    print(f"各表合计：资料完整{report['complete']}行，待补充或核对{report['needs_review']}行。总表与批次表分别计数。")
    print('邮箱密码与网站注册密码分别保存；缺项及冲突请查看“邮箱资料状态”列。')
    for message in report.get('error_messages',[]):print(message,file=sys.stderr)
    return 1 if report['errors'] else 0

if __name__=='__main__':
    try:sys.exit(main())
    except SuccessWorkbookError as error:
        print(f'整理未完成：{error}',file=sys.stderr)
        sys.exit(1)
