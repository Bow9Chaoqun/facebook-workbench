"""Structured, hierarchical, tree-indented console logger for registration steps."""

from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class AccountStepLogger:
    def __init__(self, account_id, round_number, max_rounds, ip=None, country=None, name=None):
        self.account_id = str(account_id)
        self.round_number = round_number
        self.max_rounds = max_rounds
        self.ip = ip or "未知"
        self.country = country or ""
        self.name = name or ""
        self.step_index = 0
        self.header_logged = False
        self.finished = False

    @staticmethod
    def now_str():
        return datetime.now().strftime("%H:%M:%S")

    def log_init(self):
        if not self.header_logged:
            self.header_logged = True
            c_str = f" ({self.country})" if self.country and self.country != "未知" else ""
            name_str = f" | {self.name}" if self.name else ""
            print(
                f"{self.now_str()} [INIT] [#{self.account_id}] 轮次: {self.round_number}/{self.max_rounds} | IP: {self.ip}{c_str}{name_str}",
                flush=True,
            )

    def step(self, action_name, is_final=False, badge="[OK]"):
        self.step_index += 1
        prefix = "└──" if is_final else "├──"
        badge_str = f" {badge}" if badge else ""
        print(f"{self.now_str()} [STEP] {prefix} {self.step_index}. {action_name}{badge_str}", flush=True)

    def warn(self, action_name, reason="", is_final=False):
        self.step_index += 1
        prefix = "└──" if is_final else "├──"
        detail = f" ({reason})" if reason else ""
        print(f"{self.now_str()} [WARN] {prefix} {self.step_index}. {action_name}{detail}", flush=True)

    def fail(self, action_name, reason="", is_final=True):
        self.step_index += 1
        prefix = "└──" if is_final else "├──"
        detail = f" -> {reason}" if reason else ""
        print(f"{self.now_str()} [FAIL] {prefix} {self.step_index}. {action_name}{detail}", flush=True)

    def finish(self, success=True):
        if not self.finished:
            self.finished = True
            print("-" * 80, flush=True)


def log_net_switch(curr_ip, country="", duration_ms=0, is_switch=True):
    action = "切换出口 IP" if is_switch else "确认出口 IP"
    c_str = f" ({country})" if country and country != "未知" else ""
    dur_str = f" 耗时 {duration_ms}ms" if duration_ms > 0 else ""
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"{ts} [NET] {action}: {curr_ip}{c_str}{dur_str}", flush=True)
