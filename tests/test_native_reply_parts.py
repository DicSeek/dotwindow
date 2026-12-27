import unittest

from windowbridge.conversations import _read_reply_parts


class ReplyRead(unittest.TestCase):
    def setUp(self):
        self.fragments = ["中" * 4800, "\r\nemoji:\U0001f642"]
        self.parts = []
        self.state = {"lane":"Y", "stage":"answered", "seen":False,
                      "replyPartsVersion":1, "generation":"GEN", "mid":"MID",
                      "replyPartCount":2,
                      "replyTotalBytes":len("".join(self.fragments).encode("utf-8"))}

    def backend(self, op, params):
        self.assertEqual(op, "reply_part")
        self.assertEqual((params["generation"],params["mid"]), ("GEN","MID"))
        i = params["index"]
        self.parts.append(i)
        return {"lane":"Y","generation":"GEN","mid":"MID","index":i,
                "final":i == 1,"text":self.fragments[i]}

    def test_exact_utf8_and_no_ack(self):
        result = _read_reply_parts("Y", self.state, self.backend)
        self.assertEqual(result["answer"], "".join(self.fragments))
        self.assertEqual(self.parts, [0,1])
        self.assertNotIn("answer", self.state)

    def test_inline_final_batch_needs_no_additional_reads_and_rechecks_every_part(self):
        inline = [self.backend("reply_part", {"index": i, "generation": "GEN", "mid": "MID"}) for i in range(2)]
        self.parts.clear()
        result = _read_reply_parts("Y", dict(self.state, replyBatch=inline), self.backend)
        self.assertEqual(self.parts, [])
        self.assertEqual(result["answer"], "".join(self.fragments))
        self.assertNotIn("replyBatch", result)
        for bad in ([*reversed(inline)], [inline[0], dict(inline[1], final=False)],
                    [inline[0], dict(inline[1], mid="wrong")], inline * 2):
            with self.assertRaises(ValueError):
                _read_reply_parts("Y", dict(self.state, replyBatch=bad), self.backend)

    def test_partial_wrong_owner_or_length_never_returns_answer(self):
        for field, value in (("mid","other"),("generation","other"),("lane","Z"),
                             ("index",True),("final",False),("text","")):
            with self.subTest(field=field):
                def backend(op, params, field=field, value=value):
                    p = self.backend(op, params)
                    return dict(p, **{field:value}) if params["index"]==1 else p
                with self.assertRaises(ValueError):
                    _read_reply_parts("Y", self.state, backend)
        with self.assertRaises(ValueError):
            _read_reply_parts("Y", dict(self.state,replyTotalBytes=1), self.backend)

    def test_invalid_manifest_stops_before_any_read(self):
        for key, value in (("replyPartCount",33),("replyTotalBytes",262145),("seen",True)):
            with self.assertRaises(ValueError):
                _read_reply_parts("Y", dict(self.state, **{key:value}), self.backend)
        self.assertEqual(self.parts, [])
