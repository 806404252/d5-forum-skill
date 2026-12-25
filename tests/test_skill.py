"""Offline packaging, launcher and preview checks. No live accounts required."""

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml


ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "d5-forum"


class PackageTests(unittest.TestCase):
    def test_single_installable_skill(self):
        self.assertEqual(list(ROOT.rglob("SKILL.md")), [SKILL / "SKILL.md"])
        doc = (SKILL / "SKILL.md").read_text(encoding="utf-8")
        header, metadata, body = doc.split("---", 2)
        self.assertFalse(header.strip())
        fields = yaml.safe_load(metadata)
        self.assertEqual(fields["name"], SKILL.name)
        self.assertTrue(1 <= len(fields["description"]) <= 1024)
        self.assertTrue(1 <= len(fields["compatibility"]) <= 500)
        self.assertNotIn("python -B scripts/", body)
        for file in ("run.ps1", "run.sh", "requirements.txt", "d5_forum_tool.py"):
            self.assertTrue((SKILL / "scripts" / file).is_file(), file)
        ui = yaml.safe_load((SKILL / "agents/openai.yaml").read_text(encoding="utf-8"))
        self.assertIn("$d5-forum", ui["interface"]["default_prompt"])
        self.assertLessEqual(len(ui["interface"]["short_description"]), 64)


class LauncherTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.project = base / "用户 project"
        self.project.mkdir()
        scripts = base / "My Skills 中文" / "d5-forum" / "scripts"
        self.assertTrue((SKILL / "scripts").is_dir(), "Missing installable scripts")
        shutil.copytree(SKILL / "scripts", scripts)
        self.env = dict(os.environ, HOME=str(base), LOCALAPPDATA=str(base),
                        PIP_NO_INDEX="1", PIP_DISABLE_PIP_VERSION_CHECK="1")
        if sys.platform == "win32":
            self.command = ["powershell.exe", "-NoProfile", "-NonInteractive",
                            "-File", str(scripts / "run.ps1")]
            self.venv = base / "D5ForumCLI/venv/Scripts/python.exe"
        else:
            self.command = ["/bin/sh", str(scripts / "run.sh")]
            self.venv = base / "Library/Application Support/D5ForumCLI/venv/bin/python"
        # Exercise the real setup path without contacting a package index.
        (scripts / "requirements.txt").write_text("# No packages in this fixture\n", encoding="utf-8")

    def launch(self, *args, code=0):
        result = subprocess.run([*self.command, *args], cwd=self.project, env=self.env,
                                capture_output=True, timeout=90)
        self.assertEqual(result.returncode, code, (result.stdout, result.stderr))
        return result.stdout

    def test_preview_from_unrelated_directory(self):
        body = "中文预览 🎨\n\nSecond paragraph"
        (self.project / "my draft.md").write_text(body, encoding="utf-8")
        result = json.loads(self.launch("new-topic", "--site", "cn", "--category", "5",
                                        "--title", "D5 测试", "--raw-file", "my draft.md"))
        self.assertTrue(result["preview_only"])
        self.assertEqual(result["payload"], {"title": "D5 测试", "category": 5, "raw": body})
        self.assertFalse(self.venv.exists())

    def test_invalid_arguments_preserve_exit_code(self):
        self.launch("new-topic", "--category", "0", code=2)

    def test_explicit_setup_and_reuse(self):
        self.launch("setup")
        self.assertTrue(self.venv.is_file())
        self.assertIn(b"new-topic", self.launch("--help"))
        self.launch("setup")

    def test_setup_leaves_an_unrecognized_environment_alone(self):
        self.venv.parents[1].mkdir(parents=True)
        self.launch("setup", code=1)
        self.assertFalse(self.venv.exists())


class CliTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("forum", SKILL / "scripts/d5_forum_tool.py")
        cls.cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.cli)

    def test_documented_examples_parse(self):
        text = (SKILL / "SKILL.md").read_text(encoding="utf-8")
        examples = re.findall(r"^\s*d5forum (.+)$", text, re.MULTILINE)
        parser = self.cli.build_parser()
        commands = {parser.parse_args(shlex.split(line)).command
                    for line in examples if line != "setup"}
        self.assertTrue({"connect", "status", "categories", "new-topic", "reply",
                         "messages", "delete-post", "forget"} <= commands)

    def test_all_write_commands_preview_by_default(self):
        examples = [
            ["upload", str(SKILL / "SKILL.md")],
            ["new-topic", "--category", "5", "--title", "Test", "--raw", "Post"],
            ["reply", "1", "--raw", "Reply"],
            ["edit-post", "1", "--raw", "Change"],
            ["edit-topic", "1", "--title", "Rename"],
            ["delete-post", "1"],
            ["delete-topic", "1"],
        ]
        parser = self.cli.build_parser()
        for example in examples:
            with self.subTest(command=example[0]), patch.object(
                self.cli, "forum_request", return_value={}
            ) as request, contextlib.redirect_stdout(io.StringIO()) as output:
                args = parser.parse_args(["--site", "global", *example])
                args.func(args)
                self.assertTrue(json.loads(output.getvalue())["preview_only"])
                for call in request.call_args_list:
                    self.assertEqual(call.kwargs.get("method", "GET"), "GET")

    def test_moderation_is_not_publication(self):
        result = self.cli._classify_post_result(
            self.cli.SITES["cn"], {"action": "enqueued", "id": 3, "topic_id": 1}, kind="topic"
        )
        self.assertEqual(result["status"], "pending_review")
        self.assertFalse(result["published"])

    def test_missing_dependency_points_to_launcher_setup(self):
        with patch.dict(sys.modules, {"cryptography": None}):
            with self.assertRaises(self.cli.UserFacingError) as error:
                self.cli._load_crypto()
        self.assertEqual(error.exception.code, "missing_dependency")
        self.assertIn("setup", str(error.exception))
        self.assertNotIn("pip install", str(error.exception))
