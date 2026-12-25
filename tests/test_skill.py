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
from unittest.mock import Mock, patch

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
        self.script = scripts / "d5_forum_tool.py"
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

    @unittest.skipUnless(sys.platform == "win32", "Use temporary LOCALAPPDATA, never real Keychain")
    def test_direct_agent_call_returns_a_confirmation_request(self):
        # -S hides installed packages, reproducing an agent's bare interpreter.
        result = subprocess.run(
            [sys.executable, "-I", "-S", "-B", str(self.script), "connect", "--site", "cn",
             "--read-only", "--detach"], cwd=self.project, env=self.env, capture_output=True,
            stdin=subprocess.DEVNULL, timeout=15,
        )
        self.assertEqual(result.returncode, 1)
        message = json.loads(result.stderr)
        self.assertEqual(message["code"], "missing_dependency")
        self.assertEqual(message["status"], "confirmation_required")
        self.assertIn("--install-deps", message["error"])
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
        self.assertIn("--install-deps", str(error.exception))
        self.assertNotIn("pip install", str(error.exception))


class ConnectTests(unittest.TestCase):
    """Run the real connect dispatch, stopping at the browser or interpreter boundary."""

    def setUp(self):
        spec = importlib.util.spec_from_file_location("forum", SKILL / "scripts/d5_forum_tool.py")
        self.cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.cli)
        self.store = Mock()
        self.store.load.return_value = None
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.mock(patch.dict(os.environ, {"HOME": temp.name, "LOCALAPPDATA": temp.name}))
        self.mock(patch.dict(sys.modules, {"cryptography": None}))
        self.mock(patch.object(self.cli, "get_store", return_value=self.store))
        self.mock(patch.object(self.cli, "_is_port_busy", return_value=False))
        self.browser = self.mock(patch.object(self.cli, "_AuthServer", side_effect=AssertionError))
        self.run = self.mock(patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)))
        self.terminal = self.mock(patch.object(sys, "stdin", new=io.StringIO()))
        self.terminal.isatty = lambda: False

    def mock(self, context):
        value = context.start()
        self.addCleanup(context.stop)
        return value

    def connect(self, *flags):
        args = self.cli.build_parser().parse_args(["connect", "--site", "cn", *flags])
        args.func(args)

    def test_agent_needs_consent_and_does_not_wait_for_stdin(self):
        self.terminal.readline = Mock(side_effect=AssertionError)
        with self.assertRaises(self.cli.UserFacingError) as error:
            self.connect("--detach")
        self.assertEqual(error.exception.code, "missing_dependency")
        self.assertIn("--install-deps", str(error.exception))
        self.run.assert_not_called()
        self.browser.assert_not_called()

    def test_declining_install_stops_before_authorization(self):
        self.terminal.isatty = lambda: True
        self.terminal.readline = lambda: "n\n"
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(self.cli.UserFacingError) as error:
            self.connect()
        self.assertEqual(error.exception.code, "cancelled")
        self.run.assert_not_called()

    def test_approved_install_resumes_once_with_same_options(self):
        python = self.base / "venv" / "python"
        with patch.object(self.cli, "_install_dependencies", return_value=python) as install:
            self.run.return_value.returncode = 7
            with self.assertRaises(SystemExit) as result:
                self.connect("--read-only", "--detach", "--install-deps")
        self.assertEqual(result.exception.code, 7)
        install.assert_called_once()
        self.run.assert_called_once()
        command = self.run.call_args.args[0]
        self.assertEqual(Path(command[0]), python)
        self.assertEqual(command[command.index("--site") + 1], "cn")
        self.assertIn("--read-only", command)
        self.assertIn("--detach", command)
        self.assertNotIn("--force", command)
        self.assertNotIn("--install-deps", command)
        retry = self.cli.build_parser().parse_args(command[command.index("connect"):])
        with self.assertRaises(self.cli.UserFacingError) as error:
            retry.func(retry)
        self.assertEqual(error.exception.code, "dependency_setup_failed")
        self.run.assert_called_once()

    def test_terminal_consent_preserves_foreground_mode(self):
        self.terminal.isatty = lambda: True
        self.terminal.readline = lambda: "yes\n"
        with patch.object(self.cli, "_install_dependencies", return_value=self.base / "python"), \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.connect("--no-open", "--force")
        command = self.run.call_args.args[0]
        self.assertIn("--no-open", command)
        self.assertIn("--force", command)
        self.assertNotIn("--detach", command)

    def test_failed_install_stops_without_browser_or_retry(self):
        self.run.side_effect = subprocess.CalledProcessError(1, ["venv"])
        with self.assertRaises(self.cli.UserFacingError) as error:
            self.connect("--install-deps")
        self.assertEqual(error.exception.code, "dependency_setup_failed")
        self.run.assert_called_once()
        self.browser.assert_not_called()

    def test_direct_python_reuses_existing_environment_without_installing(self):
        root, python = self.cli._venv_paths()
        python.parent.mkdir(parents=True)
        python.touch()
        (root / "pyvenv.cfg").touch()
        with self.assertRaises(SystemExit):
            self.connect("--read-only", "--detach")
        self.run.assert_called_once()
        command = self.run.call_args.args[0]
        self.assertEqual(Path(command[0]), python)
        self.assertIn("--read-only", command)
        self.assertNotIn("--install-deps", command)

    def test_unusable_dedicated_interpreter_cannot_loop(self):
        root, python = self.cli._venv_paths()
        python.parent.mkdir(parents=True)
        python.touch()
        (root / "pyvenv.cfg").touch()
        with patch.object(sys, "executable", str(python)), self.assertRaises(self.cli.UserFacingError) as error:
            self.connect("--detach")
        self.assertEqual(error.exception.code, "missing_dependency")
        self.run.assert_not_called()

    def test_existing_connection_skips_dependency_check(self):
        self.store.load.return_value = ("fixture", "read", None)
        with patch.object(self.cli, "get_identity", return_value="test"), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.connect("--read-only")
        self.assertEqual(json.loads(out.getvalue())["status"], "already_connected")
        self.run.assert_not_called()

    def test_importable_dependency_skips_setup(self):
        with patch.object(self.cli, "_load_crypto"), patch.object(self.cli, "_is_port_busy", return_value=True):
            with self.assertRaises(self.cli.UserFacingError) as error:
                self.connect("--install-deps")
        self.assertEqual(error.exception.code, "port_busy")
        self.run.assert_not_called()
