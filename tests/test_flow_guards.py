from pathlib import Path
import importlib
import sys
import unittest
from unittest.mock import Mock,patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'程序'))
batch=importlib.import_module('批量注册')
console=importlib.import_module('网页控制台')

class FlowGuards(unittest.TestCase):
    def test_ambiguous_submit_is_rejected(self):
        page=Mock();candidate=Mock()
        page.get_by_role.return_value=candidate
        candidate.or_.return_value=candidate;candidate.filter.return_value=candidate
        candidate.count.return_value=2
        with patch.object(batch,'has_name_policy_error',return_value=False):
            with self.assertRaises(batch.WorkflowError):batch.registration_submit_button(page)
        candidate.first.click.assert_not_called()
    def test_cleanup_has_time_to_finish(self):
        elapsed=[0]
        proc=Mock();proc.poll.side_effect=lambda:0 if elapsed[0]>=2 else None
        manager=console.TaskManager();manager.process=proc;manager.task_title='local test'
        def sleep(seconds):elapsed[0]+=seconds
        with patch.object(console.time,'sleep',side_effect=sleep):manager.stop()
        proc.terminate.assert_not_called()
    def test_update_blocks_task_start(self):
        manager=console.TaskManager()
        with patch.dict(console.版本更新.STATE,{'busy':True}):
            with self.assertRaises(RuntimeError):manager.start('register')
    def test_console_break_requests_cleanup(self):
        with self.assertRaises(KeyboardInterrupt):batch.handle_console_break(None,None)

if __name__=='__main__':unittest.main()
