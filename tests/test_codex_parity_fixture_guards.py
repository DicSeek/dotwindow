"""Offline checks for the one-shot synthetic L2 probe's bounded context projection."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
from codex_parity_live_nonce import NONCE_JS,SYSTEM,TASK,exact_return,fixture_shape,project
import json

GRAMMAR="\nstart: pragma_source | plain_source\npragma_source: PRAGMA_LINE NEWLINE SOURCE\nplain_source: SOURCE\n\nPRAGMA_LINE: /[ \\t]*\\/\\/ @exec:[^\\r\\n]*/\nNEWLINE: /\\r?\\n/\nSOURCE: /[\\s\\S]+/\n"


class TestFixtureBoundary(unittest.TestCase):
    def setUp(self):
        self.tool={"name":"exec","type":"custom","format":{"type":"grammar","syntax":"lark","definition":GRAMMAR}}
        self.content=lambda text:[{"type":"input_text","text":text}]
        self.body={"input":[{"id":"t","type":"additional_tools","role":"developer","tools":[
            {"type":"namespace","name":"functions","tools":[self.tool]}]},
            {"id":"d","type":"message","role":"developer","content":self.content("Synthetic private local setup; do not export.")},
            {"id":"e","type":"message","role":"user","content":self.content("<environment_context>temporary local display</environment_context>")},
            {"id":"u","type":"message","role":"user","content":self.content(TASK)}]}
        self.sig=fixture_shape(self.body)[0]
        self.action={"id":"ctc_1","call_id":"call_1","type":"custom_tool_call","namespace":"functions","name":"exec","input":NONCE_JS,"status":"completed"}
        self.val="FIXTURE_NONCE_"+"ab"*16
        self.result={"id":"o","call_id":"call_1","type":"custom_tool_call_output","output":[
            {"type":"input_text","text":"Script completed\nWall time 0.1 seconds\nOutput:\n"},
            {"type":"input_text","text":self.val}]}

    def replay(self):
        self.body["input"].extend([self.action,self.result])
        return project(self.body,self.sig)

    def test_synthetic_replacement_only(self):
        projected=project(self.body,self.sig)
        self.assertEqual([p["content"][0]["text"] for p in projected["input"]],[SYSTEM,TASK])
        self.assertNotIn("private local setup",json.dumps(projected))
        self.assertNotIn("temporary local display",json.dumps(projected))

    def test_changed_developer_prefix_rejected(self):
        self.body["input"][1]["content"]=self.content("another")
        with self.assertRaisesRegex(ValueError,"generated_prefix_changed"):
            project(self.body,self.sig)

    def test_other_user_request_not_signed(self):
        self.body["input"][-1]["content"]=self.content("new user request")
        with self.assertRaises(ValueError):
            fixture_shape(self.body)

    def test_grammar_change_not_signed(self):
        self.tool["format"]["definition"]="start: WORD"
        with self.assertRaisesRegex(ValueError,"changed_grammar"):
            fixture_shape(self.body)

    def test_exact_code_roundtrip(self):
        projected=self.replay()
        self.assertEqual(projected["input"][-1]["output"],self.val)
        self.assertEqual(projected["input"][-1]["call_id"],self.action["call_id"])
        self.assertTrue(exact_return(json.dumps([self.action])))
        self.assertFalse(exact_return(json.dumps([self.action,self.action])))

    def test_similar_code_not_permitted(self):
        self.action["input"]+=" "
        self.assertFalse(exact_return(json.dumps([self.action])))
        with self.assertRaisesRegex(ValueError,"unexpected_replay"):
            self.replay()

    def test_wrong_result_and_log_rejected(self):
        self.result["call_id"]="other"
        with self.assertRaisesRegex(ValueError,"unpaired_result"):
            self.replay()
        self.result["call_id"]="call_1"
        self.result["output"][0]["text"]="Script failed"
        with self.assertRaisesRegex(ValueError,"unexpected_custom_result"):
            project(self.body,self.sig)

    def test_output_not_mined_for_token(self):
        self.result["output"][1]["text"]="format error "+self.val
        with self.assertRaisesRegex(ValueError,"unexpected_custom_result"):
            self.replay()
