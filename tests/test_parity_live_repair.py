import json
import sys
import unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
from parity_repair_fixture import Repair, FIRST, OPTIONS

class FixtureTests(unittest.TestCase):
    def setUp(self):
        self.r=Repair.__new__(Repair)
        self.r.actions=[]
        self.r.outputs=[]
        self.r.replays=[]
        self.r.marker="FIXTURE_test"
        self.a=dict(id="ct_1",type="custom_tool_call",namespace="functions",name="exec",call_id="one",input=FIRST)
        self.b=dict(id="out_1",type="custom_tool_call_output",call_id="one",
            output="Process exited with code 1 FIXTURE_test 0 < n <= 8 test_boundary FAIL assertTrue(in_range(0)) private_local_path")
    def test_fail_closed(self):
        for data in ["{","null","[null]",json.dumps([dict(self.a,input=[])]),json.dumps([dict(self.a,input=FIRST+"more")])]:
            self.assertFalse(self.r.authorize(data))
    def test_redaction_and_changed_history(self):
        self.assertTrue(self.r.authorize(json.dumps([self.a])))
        self.assertFalse(self.r.authorize(json.dumps([self.a])))
        result=self.r.replay([self.a,self.b])
        self.assertNotIn("private_local_path",json.dumps(result))
        edit=dict(self.a,input=next(iter(OPTIONS)),call_id="two")
        self.assertTrue(self.r.authorize(json.dumps([edit])))
        with self.assertRaisesRegex(ValueError,"changed_output"):
            self.r.replay([self.a,dict(self.b,output=self.b["output"]+"!"),edit,self.b])
    def test_exit_required(self):
        self.r.actions=[FIRST]
        with self.assertRaisesRegex(ValueError,"unexpected_exit"):
            self.r.replay([self.a,dict(self.b,output="FAIL")])
