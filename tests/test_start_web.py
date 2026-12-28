"""本机启动入口。测试不安装依赖、打开浏览器或连接外部网络。"""

import contextlib
import io
import json
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import MagicMock, patch
from urllib.request import ProxyHandler, build_opener

import start_web
from web.app import app


class LauncherTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(TemporaryDirectory())) / "试用 (新手) & 入门"
        self.root.mkdir()
        self.env = self.root / "venv"
        self.python = self.env / "Scripts" / "python.exe"
        stack.enter_context(patch.multiple(start_web, ROOT=self.root, ENV=self.env, PYTHON=self.python))
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))

    def test_check_never_creates_or_installs_and_existing_directories_are_protected(self):
        with patch.object(start_web.subprocess, "call") as run:
            with self.assertRaisesRegex(RuntimeError, "尚未创建"):
                start_web._prepare(True)
            self.assertFalse(self.env.exists())
            self.env.mkdir()
            original = self.env / "原稿.txt"
            original.write_text("保留", encoding="utf8")
            with self.assertRaisesRegex(RuntimeError, "保留原目录"):
                start_web._prepare(False)
            self.python.parent.mkdir()
            self.python.touch()
            with self.assertRaisesRegex(RuntimeError, "无法确认"):
                start_web._prepare(False)
            self.assertEqual(original.read_text(encoding="utf8"), "保留")
            run.assert_not_called()

    def test_recovery_environment_check_never_writes_and_install_preserves_both_directories(self):
        fallback = self.root / "venv-recovery"
        python = fallback / "Scripts" / "python.exe"
        self.env.mkdir()
        old = self.env / "保留.txt"
        old.write_text("原项目", encoding="utf8")
        with patch.multiple(start_web, RECOVERY=True, ENV=fallback, PYTHON=python), \
                patch.object(start_web.subprocess, "call", return_value=0) as run:
            with self.assertRaisesRegex(RuntimeError, "旧版 Python.*venv-recovery"):
                start_web._prepare(True)
            self.assertFalse(fallback.exists())
            fallback.mkdir()
            other = fallback / "原稿.txt"
            other.write_text("原稿", encoding="utf8")
            for check in (True, False):
                with self.assertRaisesRegex(RuntimeError, "venv-recovery.*保留原目录"):
                    start_web._prepare(check)
            run.assert_not_called()
            python.parent.mkdir()
            python.touch()
            (fallback / "pyvenv.cfg").touch()
            with patch.object(sys, "argv", ["start_web.py", "--check"]):
                self.assertEqual(start_web._prepare(True), 0)
            self.assertEqual(run.call_args.args[0][0], str(python))
            self.assertEqual(run.call_args.args[0][-1], "--check")
        self.assertEqual(old.read_text(encoding="utf8"), "原项目")
        self.assertEqual(other.read_text(encoding="utf8"), "原稿")

    if sys.platform == "win32":
        def test_cmd_tries_python_on_path_when_launcher_cannot_start_python_three(self):
            import os
            import shutil
            import subprocess
            import venv

            source = Path(start_web.__file__).parent
            for name in ("启动制卡.cmd", "start_web.py"):
                shutil.copyfile(source / name, self.root / name)
            # 只在子进程路径里模拟失效的 py.exe。普通解释器不接受启动器的 -3 选项。
            folder = self.root / "独立解释器"
            venv.EnvBuilder(with_pip=False).create(folder)
            scripts = folder / "Scripts"
            shutil.copyfile(scripts / "python.exe", scripts / "py.exe")
            env = dict(os.environ, PATH=os.pathsep.join([str(scripts), str(Path(os.environ["SystemRoot"]) / "System32")]))
            result = subprocess.run([os.environ["COMSPEC"], "/d", "/c", "启动制卡.cmd --check"],
                                    cwd=self.root, env=env, capture_output=True, timeout=30,
                                    creationflags=subprocess.CREATE_NO_WINDOW)
            self.assertEqual(result.returncode, 1)
            self.assertIn("尚未创建项目环境", result.stderr.decode("utf8"))
            self.assertFalse(self.env.exists())

        def test_cmd_can_check_an_existing_backup_without_python_on_path(self):
            import os
            import shutil
            import subprocess
            import venv

            shutil.copyfile(Path(start_web.__file__).with_name("启动制卡.cmd"), self.root / "启动制卡.cmd")
            # 在隔离子进程中只留系统工具。替身记录被自检的目录，不能启动服务或安装依赖。
            (self.root / "start_web.py").write_text(
                "import os, sys\nfrom pathlib import Path\n"
                "assert sys.argv[1:] == ['--check']\n"
                "folder = Path(sys.prefix).name\nassert folder == os.environ['_ANKI_CARD_ENV']\n"
                "with open('probes.txt', 'a') as out: print(folder, file=out)\n"
                "if folder != 'venv-recovery-3': sys.exit(1)\n"
                "print('ready')\n", encoding="utf8")
            for name in ("venv-recovery-02", "venv-recovery-2", "venv-recovery-3", "venv-recovery-custom"):
                venv.EnvBuilder(with_pip=False).create(self.root / name)
            env = dict(os.environ, PATH=str(Path(os.environ["SystemRoot"]) / "System32"))
            result = subprocess.run([os.environ["COMSPEC"], "/d", "/c", "启动制卡.cmd --check"],
                                    cwd=self.root, env=env, capture_output=True, timeout=30,
                                    creationflags=subprocess.CREATE_NO_WINDOW)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(b"ready", result.stdout)
            self.assertEqual((self.root / "probes.txt").read_text().splitlines(),
                             ["venv-recovery-2", "venv-recovery-3", "venv-recovery-3"])
            self.assertFalse((self.root / "venv").exists())
            self.assertFalse((self.root / "venv-recovery").exists())

        def test_cmd_can_bypass_an_installed_but_unsupported_python_offline(self):
            import os
            import subprocess
            import venv

            # 在启动器副本中提高门槛，模拟仍能运行的旧解释器。无需安装额外的 Python 版本。
            command = Path(start_web.__file__).with_name("启动制卡.cmd").read_bytes()
            launcher = self.root / "启动制卡.cmd"
            script = self.root / "start_web.py"
            script.write_text(
                "import os, sys\nfrom pathlib import Path\n"
                "name = Path(sys.prefix).name\nassert sys.argv[1:] == ['--check']\n"
                "assert os.environ['_ANKI_CARD_ENV'] == name\nprint(name)\n", encoding="utf8")
            for name in ("venv", "venv-recovery-3"):
                venv.EnvBuilder(with_pip=False).create(self.root / name)
            env = dict(os.environ, PATH=str(Path(os.environ["SystemRoot"]) / "System32"))
            for check, expected in ((command, "venv"), (command.replace(b"(3, 11)", b"(99, 0)"), "venv-recovery-3")):
                launcher.write_bytes(check)
                before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
                result = subprocess.run([os.environ["COMSPEC"], "/d", "/c", "启动制卡.cmd --check"],
                                        cwd=self.root, env=env, capture_output=True, timeout=30,
                                        creationflags=subprocess.CREATE_NO_WINDOW)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip().decode("ascii"), expected)
                self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()})

        def test_cmd_detects_removed_python_without_creating_or_changing_any_environment(self):
            import os
            import subprocess
            import venv

            source = Path(start_web.__file__).parent
            for name in ("启动制卡.cmd", "start_web.py"):
                (self.root / name).write_bytes((source / name).read_bytes())
            venv.EnvBuilder(with_pip=False).create(self.env)
            config = self.env / "pyvenv.cfg"
            missing = f"home = {self.root / '已移除的解释器'}\n"
            config.write_text(missing, encoding="utf8")
            result = subprocess.run([os.environ["COMSPEC"], "/d", "/c", "启动制卡.cmd --check"],
                                    cwd=self.root, capture_output=True, timeout=30,
                                    creationflags=subprocess.CREATE_NO_WINDOW)
            self.assertEqual(result.returncode, 1)
            self.assertIn("venv-recovery", result.stderr.decode("utf8"))
            self.assertFalse((self.root / "venv-recovery").exists())
            self.assertEqual(config.read_text(encoding="utf8"), missing)

            alternate = self.root / "venv-recovery"
            venv.EnvBuilder(with_pip=False).create(alternate)
            second = alternate / "pyvenv.cfg"
            second.write_text(missing, encoding="utf8")
            result = subprocess.run([os.environ["COMSPEC"], "/d", "/c", "启动制卡.cmd --check"],
                                    cwd=self.root, capture_output=True, timeout=30,
                                    creationflags=subprocess.CREATE_NO_WINDOW)
            self.assertEqual(result.returncode, 1)
            self.assertIn("venv-recovery-2", result.stderr.decode("utf8"))
            self.assertFalse((self.root / "venv-recovery-2").exists())
            self.assertEqual(second.read_text(encoding="utf8"), missing)
            self.assertEqual(config.read_text(encoding="utf8"), missing)

        def test_cmd_skips_existing_directories_without_a_usable_config_and_preserves_them(self):
            import os
            import shutil
            import subprocess
            import venv

            source = Path(start_web.__file__).parent
            for name in ("启动制卡.cmd", "start_web.py"):
                shutil.copyfile(source / name, self.root / name)
            self.env.mkdir()
            note = self.env / "旧材料.txt"
            note.write_text("请保留", encoding="utf8")
            fallback = self.root / "venv-recovery"
            venv.EnvBuilder(with_pip=False).create(fallback)
            (fallback / "pyvenv.cfg").write_text("", encoding="utf8")
            for has_python in (False, True):
                if has_python:
                    self.python.parent.mkdir()
                    shutil.copyfile(fallback / "Scripts" / "python.exe", self.python)
                before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
                result = subprocess.run([os.environ["COMSPEC"], "/d", "/c", "启动制卡.cmd --check"],
                                        cwd=self.root, capture_output=True, timeout=30,
                                        creationflags=subprocess.CREATE_NO_WINDOW)
                self.assertEqual(result.returncode, 1)
                self.assertIn("venv-recovery-2", result.stderr.decode("utf8"))
                self.assertFalse((self.root / "venv-recovery-2").exists())
                self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()})

        def test_cmd_skips_partial_environment_after_configuration_without_writing_during_check(self):
            import os
            import subprocess
            import venv

            class Interrupted(venv.EnvBuilder):
                def setup_python(self, context):
                    raise InterruptedError

            source = Path(start_web.__file__).parent
            for name in ("启动制卡.cmd", "start_web.py"):
                (self.root / name).write_bytes((source / name).read_bytes())
            for current, target in (("venv", "venv-recovery"), ("venv-recovery", "venv-recovery-2")):
                folder = self.root / current
                with self.assertRaises(InterruptedError):
                    Interrupted(with_pip=False).create(folder)
                config = folder / "pyvenv.cfg"
                before = config.read_bytes()
                result = subprocess.run([os.environ["COMSPEC"], "/d", "/c", "启动制卡.cmd --check"],
                                        cwd=self.root, capture_output=True, timeout=30,
                                        creationflags=subprocess.CREATE_NO_WINDOW)
                self.assertEqual(result.returncode, 1)
                self.assertIn(target, result.stderr.decode("utf8"))
                self.assertFalse((self.root / target).exists())
                self.assertFalse((folder / "Scripts" / "python.exe").exists())
                self.assertEqual(config.read_bytes(), before)

    def test_only_numbered_recovery_directories_in_the_project_are_eligible(self):
        with patch.object(sys, "platform", "win32"), patch.dict(start_web.os.environ):
            for name in ["venv-recovery", "venv-recovery-2", "venv-recovery-10"]:
                start_web.os.environ["_ANKI_CARD_ENV"] = name
                self.assertEqual(start_web._environment_name(), name)
            for name in ["venv-recovery-0", "venv-recovery-02", "venv-recovery-2/../other",
                         r"D:\venv-recovery-2", "venv-recovery-custom", "venv-recovery-2\n"]:
                start_web.os.environ["_ANKI_CARD_ENV"] = name
                self.assertEqual(start_web._environment_name(), "venv")

    def test_windows_prefers_ready_primary_then_reuses_a_backup_without_installing(self):
        fallback = self.root / "venv-recovery"
        (fallback / "Scripts").mkdir(parents=True)
        (fallback / "Scripts" / "python.exe").touch()
        (fallback / "pyvenv.cfg").touch()
        with patch.object(sys, "platform", "win32"), patch.object(sys, "argv", ["start_web.py", "--check"]), \
                patch.object(start_web.subprocess, "run", return_value=MagicMock(returncode=0)) as probe, \
                patch.object(start_web.subprocess, "call", return_value=0) as run, \
                patch.object(start_web, "_prepare") as prepare:
            self.assertEqual(start_web.main(), 0)
            self.assertFalse(self.env.exists())
            self.assertEqual(probe.call_args.kwargs["env"]["_ANKI_CARD_ENV"], "venv-recovery")
            self.assertEqual(run.call_args.args[0][-1], "--check")
            self.env.mkdir()
            probe.reset_mock()
            run.reset_mock()
            with patch.object(start_web, "_in_project_env", return_value=True), \
                    patch.object(start_web, "_check_packages") as packages:
                self.assertIsNone(start_web._reuse_recovery())
                packages.assert_called_once_with(True)
                probe.assert_not_called()
                run.assert_not_called()
                packages.side_effect = RuntimeError("缺包")
                self.assertEqual(start_web.main(), 0)
                probe.assert_called_once()
                run.assert_called_once()
            prepare.assert_not_called()

    def test_gap_in_recovery_numbers_probes_in_order_without_creating_or_rebuilding_environments(self):
        fallback = self.root / "venv-recovery"
        for suffix in ("10", "2", "4", "6", "00", "04", "backup"):
            candidate = self.root / ("venv-recovery-" + suffix)
            (candidate / "Scripts").mkdir(parents=True)
            (candidate / "Scripts" / "python.exe").touch()
            if suffix != "4":
                (candidate / "pyvenv.cfg").touch()
        args = ["start_web.py", "--no-browser"]
        with patch.multiple(start_web, RECOVERY=True, ENV=fallback, PYTHON=fallback / "Scripts" / "python.exe"), \
                patch.object(sys, "argv", args), patch.object(start_web.subprocess, "call", return_value=7) as run, \
                patch.object(start_web.subprocess, "run", side_effect=[
                    OSError(), MagicMock(returncode=1), MagicMock(returncode=0)]) as probe:
            self.assertEqual(start_web.main(), 7)
            self.assertEqual([call.kwargs["env"]["_ANKI_CARD_ENV"] for call in probe.call_args_list],
                             ["venv-recovery-2", "venv-recovery-6", "venv-recovery-10"])
            for call in probe.call_args_list:
                self.assertIn("-I", call.args[0])
                self.assertEqual(call.args[0][-1], "--check")
                self.assertEqual(call.kwargs["env"]["_ANKI_RECOVERY_PROBE"], "1")
            run.assert_called_once()
            self.assertEqual(run.call_args.kwargs["env"]["_ANKI_CARD_ENV"], "venv-recovery-10")
            self.assertEqual(run.call_args.args[0][-1], "--no-browser")
            self.assertNotIn("_ANKI_RECOVERY_PROBE", run.call_args.kwargs["env"])
            self.assertFalse(fallback.exists())

    def test_recovery_only_checks_later_candidates_for_missing_dependencies_and_never_recurses(self):
        fallback = self.root / "venv-recovery-2"
        fallback.mkdir()
        for folder in (self.root / "venv-recovery-1", self.root / "venv-recovery-3"):
            (folder / "Scripts").mkdir(parents=True)
            (folder / "Scripts" / "python.exe").touch()
            (folder / "pyvenv.cfg").touch()
        with patch.multiple(start_web, RECOVERY=True, ENV=fallback), \
                patch.object(start_web, "_in_project_env", return_value=True), \
                patch.object(start_web, "_check_packages") as packages, \
                patch.object(start_web.subprocess, "call") as run, \
                patch.object(start_web.subprocess, "run", return_value=MagicMock(returncode=103)) as probe:
            self.assertIsNone(start_web._reuse_recovery())
            packages.assert_called_once_with(True)
            packages.side_effect = RuntimeError("缺少依赖")
            with patch.dict(start_web.os.environ, {"_ANKI_RECOVERY_PROBE": "1"}):
                self.assertIsNone(start_web._reuse_recovery())
            probe.assert_not_called()
            self.assertIsNone(start_web._reuse_recovery())
            probe.assert_called_once()
            self.assertEqual(probe.call_args.kwargs["env"]["_ANKI_CARD_ENV"], "venv-recovery-3")
            run.assert_not_called()

    def test_broken_import_with_intact_metadata_reuses_only_a_verified_backup(self):
        self.env.mkdir()
        fallback = self.root / "venv-recovery-2"
        (fallback / "Scripts").mkdir(parents=True)
        (fallback / "Scripts" / "python.exe").touch()
        (fallback / "pyvenv.cfg").touch()
        with patch.object(sys, "platform", "win32"), patch.object(sys, "path", sys.path.copy()), \
                patch.object(sys, "argv", ["start_web.py", "--check"]), \
                patch.dict(sys.modules, {"pypdfium2": None}), \
                patch.object(start_web, "_in_project_env", return_value=True), \
                patch.object(start_web, "_check_packages"), \
                patch.object(start_web.subprocess, "run", return_value=MagicMock(returncode=1)) as probe, \
                patch.object(start_web.subprocess, "call", return_value=0) as run:
            with patch.dict(start_web.os.environ, {"_ANKI_RECOVERY_PROBE": "1"}), \
                    self.assertRaisesRegex(RuntimeError, "pypdfium2"):
                start_web.main()
            probe.assert_not_called()
            with self.assertRaisesRegex(RuntimeError, "pypdfium2"):
                start_web.main()
            probe.assert_called_once()
            run.assert_not_called()
            probe.return_value.returncode = 0
            self.assertEqual(start_web.main(), 0)
            run.assert_called_once()
            self.assertEqual(run.call_args.kwargs["env"]["_ANKI_CARD_ENV"], fallback.name)
            self.assertEqual(run.call_args.args[0][-1], "--check")

    def test_existing_environment_must_match_project_before_install(self):
        self.python.parent.mkdir(parents=True)
        self.python.touch()
        (self.env / "pyvenv.cfg").touch()
        with patch.object(sys, "argv", ["start_web.py", "--no-browser"]), \
                patch.object(start_web.subprocess, "call", return_value=9) as run:
            self.assertEqual(start_web.main(), 9)
            command, = run.call_args.args
            self.assertEqual(command[0], str(self.python))
            self.assertIn("-I", command)
            self.assertEqual(command[-1], "--no-browser")
            self.assertNotIn("pip", command)
            with patch.object(sys, "executable", str(self.python)), self.assertRaisesRegex(RuntimeError, "无法确认"):
                start_web.main()
            run.assert_called_once()

    def test_check_reports_missing_pins_and_prepared_launch_never_runs_pip(self):
        (self.root / "requirements.txt").write_text("# 依赖\nexample==2.1\n", encoding="utf8")
        with patch.object(start_web.subprocess, "call") as run, \
                patch("importlib.metadata.version", return_value="2.0") as version:
            with self.assertRaisesRegex(RuntimeError, "example==2.1"):
                start_web._check_packages(True)
            version.return_value = "2.1"
            start_web._check_packages(False)
            run.assert_not_called()

    def test_missing_required_dependencies_are_repaired_without_installing_optional_packages(self):
        from importlib.metadata import PackageNotFoundError

        (self.root / "requirements.txt").write_text("direct==2.1\n", encoding="utf8")
        installed = {"direct": "2.1", "Plugin_Base": "1.1"}
        dependencies = {"direct": ["Plugin_Base>=1", "feature; extra == 'optional'", "unsupported; os_name == 'xyz'"],
                        "Plugin_Base": ["missing.module>=4", "direct", "plugin-base"], "missing.module": []}

        def version(name):
            if name not in installed:
                raise PackageNotFoundError(name)
            return installed[name]

        with patch("importlib.metadata.version", side_effect=version), \
                patch("importlib.metadata.requires", side_effect=dependencies.__getitem__), \
                patch.object(start_web, "_in_project_env", return_value=True), \
                patch.object(start_web.subprocess, "call", return_value=0) as run:
            with self.assertRaisesRegex(RuntimeError, r"missing\.module"):
                start_web._check_packages(True)
            run.assert_not_called()
            start_web._check_packages(False)
            self.assertEqual(run.call_count, 2)
            command = run.call_args.args[0]
            self.assertIn("--require-virtualenv", command)
            self.assertIn("--no-user", command)
            self.assertEqual(command[-2:], ["-r", str(self.root / "requirements.txt")])
            self.assertNotIn("missing.module", command)
            installed["missing.module"] = "4.2"
            run.reset_mock()
            start_web._check_packages(False)
            run.assert_not_called()

    def test_repair_interrupted_pip_only_in_the_project_environment_before_install(self):
        (self.root / "requirements.txt").write_text("example==2.1\n", encoding="utf8")
        with patch.object(start_web.subprocess, "call") as run, \
                patch("importlib.metadata.version", return_value="2.0"), \
                patch.object(start_web, "_in_project_env", return_value=False) as project:
            with self.assertRaisesRegex(RuntimeError, "无法确认"):
                start_web._check_packages(False)
            project.return_value = True
            with self.assertRaisesRegex(RuntimeError, "example==2.1"):
                start_web._check_packages(True)
            run.assert_not_called()

            run.side_effect = [1, 0, 0, 0]
            start_web._check_packages(False)
            commands = [call.args[0] for call in run.call_args_list]
            self.assertTrue(all(cmd[:3] == [sys.executable, "-I", "-m"] for cmd in commands))
            self.assertEqual([cmd[3] for cmd in commands], ["pip", "ensurepip", "pip", "pip"])
            self.assertIn("--require-virtualenv", commands[-1])
            self.assertEqual(commands[-1][commands[-1].index("--prefix") + 1], sys.prefix)
            for results in ([1, 1], [1, 0, 1]):
                run.reset_mock()
                run.side_effect = results
                with self.assertRaisesRegex(RuntimeError, "未能恢复.*pip"):
                    start_web._check_packages(False)
                self.assertFalse(any("install" in call.args[0] for call in run.call_args_list))

    def test_busy_port_serves_the_application_only_on_new_loopback_address(self):
        with socket.socket() as occupied:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                occupied.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            occupied.bind(("127.0.0.1", 0))
            occupied.listen()
            port = occupied.getsockname()[1]
            with start_web._listener(app, port) as server:
                self.assertEqual(server.server_address[0], "127.0.0.1")
                self.assertNotEqual(server.server_port, port)
                thread = Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    url = f"http://127.0.0.1:{server.server_port}/health"
                    with build_opener(ProxyHandler({})).open(url, timeout=5) as response:
                        self.assertEqual(json.load(response)["status"], "ok")
                finally:
                    server.shutdown()
                    thread.join(5)
                self.assertFalse(thread.is_alive())

    def test_missing_and_corrupt_referenced_scripts_stop_both_check_and_launch(self):
        from flask import Flask

        static = self.root / "static"
        static.mkdir()
        test_app = Flask(__name__, static_folder=str(static))
        html = ("<script src='/static/first.js'></script><script src='/static/second.js'></script>"
                "<script src='https://example.invalid/ignored.js'></script>")

        @test_app.get("/")
        def home():
            return html

        with patch("web.app.app", test_app), patch.object(start_web, "_in_project_env", return_value=True), \
                patch.object(start_web, "_check_packages"), patch.object(start_web, "_serve") as serve, \
                patch.object(sys, "path", sys.path.copy()):
            for option in (["--check"], ["--no-browser"], []):
                with patch.object(sys, "argv", ["start_web.py", *option]):
                    with self.assertRaisesRegex(RuntimeError, "web/static/first.js.*web/static/second.js.*空目录"):
                        start_web.main()
                    serve.assert_not_called()
            (static / "first.js").write_text("// 正常脚本", encoding="utf-8")
            for data in (b"  \n", b"\xff"):
                (static / "second.js").write_bytes(data)
                with self.assertRaisesRegex(RuntimeError, "web/static/second.js"):
                    start_web._check_home(test_app)
            (static / "second.js").write_text("void 0", encoding="utf-8")
            with patch.object(sys, "argv", ["start_web.py", "--no-browser"]):
                self.assertEqual(start_web.main(), 0)
            serve.assert_called_once_with(test_app, False)
            html = "<html></html>"
            with self.assertRaisesRegex(RuntimeError, "web/templates/index.html"):
                start_web._check_home(test_app)

    def test_windows_ocr_warning_does_not_prevent_manual_entry_or_run_the_engine(self):
        from core import ocr

        with patch.object(start_web, "_in_project_env", return_value=True), \
                patch.object(start_web, "_check_packages"), patch.object(start_web, "_serve") as serve, \
                patch.object(ocr, "check_windows_files", side_effect=ocr.OCRError("脚本缺失")) as files, \
                patch.object(ocr, "languages") as languages:
            for platform, args in (("win32", ["--check"]), ("win32", ["--no-browser"]), ("linux", ["--check"])):
                with patch.object(sys, "platform", platform), patch.object(sys, "argv", ["start_web.py", *args]), \
                        contextlib.redirect_stderr(io.StringIO()) as log:
                    self.assertEqual(start_web.main(), 0)
                    self.assertEqual("脚本缺失" in log.getvalue(), platform == "win32")
                    self.assertEqual("普通制卡可继续" in log.getvalue(), platform == "win32")
            self.assertEqual(files.call_count, 2)
            serve.assert_called_once_with(app, False)
            languages.assert_not_called()

    def test_real_home_and_its_scripts_are_available(self):
        start_web._check_home(app)

    def test_browser_failure_does_not_stop_the_server_and_no_browser_is_respected(self):
        server = MagicMock(server_port=6172)
        server.__enter__.return_value = server
        with patch.object(start_web, "_listener", return_value=server), \
                patch.object(start_web.webbrowser, "open", side_effect=OSError) as browser:
            start_web._serve(app, False)
            browser.assert_not_called()
            start_web._serve(app, True)
            browser.assert_called_once_with("http://127.0.0.1:6172/")
            self.assertEqual(server.serve_forever.call_count, 2)
            self.assertEqual(server.__exit__.call_count, 2)
