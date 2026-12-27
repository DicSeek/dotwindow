import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from windowbridge.api.agent_turn import AgentConfig
from windowbridge.api.workspace_controller import NativeController
from windowbridge.project_cli import TOOLS, command, credential, project_home


class ProjectTests(unittest.TestCase):
    def test_private_profile(self):
        with TemporaryDirectory() as tmp:
            work = Path(tmp) / "中文 项目"
            work.mkdir()
            root = Path(tmp) / "settings"
            root.mkdir()
            home = project_home(root, work, "read-only", "medium")
            for mode, level in (("workspace-write", "medium"), ("read-only", "high")):
                self.assertNotEqual(home, project_home(root, work, mode, level))
            with self.assertRaises(ValueError):
                project_home(root, root.parent, "read-only", "medium")
            with patch.dict(os.environ, {"OPENAI_API_KEY":"test","CODEX_HOME":"other","DOTWINDOW_API_TOKEN":"chat"}):
                args, env = command("codex.exe", home, work, "read-only", "medium", "private-session", True)
            self.assertEqual(args[-1], "resume")
            self.assertIn(str(work), args)
            self.assertNotIn("private-session", " ".join(args))
            self.assertNotIn("OPENAI_API_KEY", env)
            self.assertNotIn("DOTWINDOW_API_TOKEN", env)
            self.assertEqual(env["CODEX_HOME"], str(home / "client"))
            self.assertEqual(env["DW_PROJECT_SESSION"], "private-session")
            cfg = AgentConfig(frozenset(TOOLS.split(",")))
            self.assertIn("functions.wait", cfg.allowed)
            self.assertNotIn("collaboration.spawn_agent", cfg.allowed)

    @unittest.skipUnless(os.name == "nt", "Windows protected storage")
    def test_token(self):
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            token = credential(home)
            self.assertEqual(token, credential(home))
            self.assertNotIn(token.encode(), (home / "local.dpapi").read_bytes())
            self.assertNotEqual(token, credential(home / "other"))

    def test_stalled_delivery(self):
        state = {"stage": "received", "generation": "g", "mid": "own", "cancelVersion": 1}
        w = SimpleNamespace(states={"B":state}, verified=lambda lane:True)
        rt = Mock()
        ctl = NativeController(w, rt, ("B",))
        call = SimpleNamespace(native_lease=SimpleNamespace(generation="g", mid="own"))
        ctl.owned["B"] = call
        ctl._expire_unclaimed(1)
        state["mid"] = "foreign"
        ctl._expire_unclaimed(77)
        state["mid"] = "own"
        ctl._expire_unclaimed(79)
        state["stage"] = "taken"
        ctl._expire_unclaimed(200)
        rt.cancel_active.assert_not_called()
        state["stage"] = "received"
        for t in (201, 275, 276, 277):
            ctl._expire_unclaimed(t)
        rt.cancel_active.assert_called_once_with(call, pickup_timeout=True)
