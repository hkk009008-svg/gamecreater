import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import hook_pretooluse as hook

ROOT = Path(__file__).resolve().parent.parent


class TestCommandOf(unittest.TestCase):
    def test_extracts_command(self):
        payload = '{"tool_name":"Bash","tool_input":{"command":"git push"}}'
        self.assertEqual(hook.command_of(payload), "git push")

    def test_garbage_is_empty(self):
        self.assertEqual(hook.command_of("nope"), "")
        self.assertEqual(hook.command_of('{"tool_input":{}}'), "")


class TestPushDetection(unittest.TestCase):
    def test_plain_push_matches(self):
        self.assertTrue(hook.PUSH_RE.search("git push"))
        self.assertTrue(hook.PUSH_RE.search("cd /d/x && git push origin main"))
        self.assertTrue(hook.PUSH_RE.search("git -C D:/x push"))
        self.assertTrue(hook.PUSH_RE.search("git.exe push origin main"))
        self.assertTrue(hook.PUSH_RE.search("git --no-pager push"))
        self.assertTrue(hook.PUSH_RE.search('git -C "/path with spaces" push'))
        self.assertTrue(hook.PUSH_RE.search('git -c user.name="John Doe" push'))
        self.assertTrue(hook.PUSH_RE.search('git -c "http.extraheader=val" push'))
        self.assertTrue(hook.PUSH_RE.search('git --git-dir="D:/Repo/.git" push'))

    def test_non_push_git_does_not(self):
        self.assertFalse(hook.PUSH_RE.search("git status"))
        self.assertFalse(hook.PUSH_RE.search("git pushd-like-nothing"))
        self.assertFalse(hook.PUSH_RE.search("echo push; git status"))
        self.assertFalse(hook.PUSH_RE.search("git stash push -m wip"))
        self.assertFalse(hook.PUSH_RE.search('git commit -m "ready to push"'))
        self.assertFalse(hook.PUSH_RE.search("git log --grep=push"))


class TestPushTargetDir(unittest.TestCase):
    def test_git_c_wins(self):
        self.assertEqual(hook.push_target_dir(
                          "git -C D:/repo push origin main"),
                          "D:/repo")

    def test_msys_drive_paths_normalize_for_windows(self):
        # Git-Bash '-C /d/somerepo' must reach the preflight as
        # 'D:/somerepo': Windows Python cannot cwd into '/d/...', gh never
        # ran, and the guard fail-close blocked an authorized push
        # (2026-08-13).
        self.assertEqual(
            hook.push_target_dir("git -C /d/somerepo push origin main"),
            "D:/somerepo")
        # non-drive POSIX paths pass through untouched
        self.assertEqual(
            hook.push_target_dir("git -C /tmp/repo push origin main"),
            "/tmp/repo")

    def test_git_c_with_spaces_and_quotes(self):
        self.assertEqual(
            hook.push_target_dir(
                'git -C "D:/My Projects/repo" push origin main'),
            "D:/My Projects/repo")
        self.assertEqual(
            hook.push_target_dir(
                "git -C 'D:/My Projects/repo' push origin main"),
            "D:/My Projects/repo")

    def test_multiline_cd_detected(self):
        cmd = "cd /d/somerepo\ngit push origin main"
        self.assertEqual(hook.push_target_dir(cmd), ".")

    def test_default_is_cwd(self):
        self.assertEqual(hook.push_target_dir("git push"), ".")


class TestPushRemoteName(unittest.TestCase):
    def test_explicit_named_remote(self):
        self.assertEqual(hook.push_remote_name("git push origin main"),
                         ("origin", None))
        self.assertEqual(
            hook.push_remote_name("git -C D:/repo push --force upstream x"),
            ("upstream", None))

    def test_implicit_url_and_compound_pushes_fail_closed(self):
        for command in (
            "git push",
            "git push https://github.com/example/public.git main",
            "cd D:/one && git push origin main",
            "git push origin main && git push upstream main",
            "git push --repo=https://github.com/example/public.git main",
        ):
            remote, error = hook.push_remote_name(command)
            self.assertIsNone(remote, command)
            self.assertTrue(error, command)

    def test_repository_selecting_git_globals_fail_closed(self):
        commands = (
            "git -C D:/safe -C D:/other push origin main",
            "git --git-dir=D:/other/.git push origin main",
            "git --git-dir D:/other/.git push origin main",
            "git --work-tree=D:/other push origin main",
            "git -c remote.origin.pushurl=https://github.com/x/y.git "
            "push origin main",
            "git --no-pager push origin main",
        )
        for command in commands:
            with self.subTest(command=command):
                self.assertTrue(hook._direct_push_candidate(command))
                repo, remote, error = hook.push_spec(command)
                self.assertIsNone(repo)
                self.assertIsNone(remote)
                self.assertIn("actual target", error)

    def test_recursive_push_controls_are_refused_at_every_argument_position(self):
        for option in ("--recurse-submodules", "--recurse-submodules=on-demand",
                       "--recurse-submodules=only", "--recurse-submodules=no",
                       "--recurse", "--recur=on-demand", "--rec=only",
                       "--no-recurse-submodules", "--no-recurse"):
            for arguments in (f"{option} origin main", f"origin {option} main",
                              f"origin main {option}"):
                with self.subTest(arguments=arguments):
                    repo, remote, error = hook.push_spec("git push " + arguments)
                    self.assertIsNone(repo)
                    self.assertIsNone(remote)
                    self.assertIn("recursive-push", error)

    def test_generated_recursive_option_prefixes_cannot_evade_the_single_destination_check(self):
        for full in ("--recurse-submodules", "--no-recurse-submodules"):
            for end in range(3, len(full) + 1):
                for suffix in ("", "=on-demand", "=only", "=no", "=$mode"):
                    option = full[:end] + suffix
                    with self.subTest(option=option):
                        self.assertIsNotNone(hook.push_spec(f"git push origin main {option}")[2])


class TestInboxAppendSwitch(unittest.TestCase):
    def dispatch(self, command):
        payload = json.dumps({"tool_name": "PowerShell", "tool_input": {"command": command}})
        with patch.object(sys, "stdin", io.StringIO(payload)), redirect_stderr(io.StringIO()):
            return hook.main()

    def test_only_bare_append_switch_exempts_outfile(self):
        self.assertEqual(self.dispatch("'lesson' | Out-File -Append LESSONS.md"), 0)
        self.assertEqual(self.dispatch("'lesson' | Out-File LESSONS.md -aPpEnD"), 0)
        for suffix in ("", " -Append:$false", " -Append:0", " -Append:$null",
                       " -Append:$flag", " -Append:($false)", " -Append:$true",
                       " '-Append'", " -InputObject 'contains -Append text'"):
            with self.subTest(suffix=suffix):
                self.assertEqual(self.dispatch("Out-File -FilePath LESSONS.md" + suffix), 2)

    def test_quoted_paths_and_other_truncating_cmdlets_remain_guarded(self):
        for command in (
                "'x' | Out-File -FilePath 'C:/fixture;path/LESSONS.md' -Append:$false",
                "'x' | Out-File -FilePath:'C:/fixture/LESSONS.md' -Append:$false",
                "Set-Content -LiteralPath 'C:/fixture/LESSONS.md' -Value x",
                "'x' > LESSONS.md", "'x' | tee LESSONS.md"):
            with self.subTest(command=command):
                self.assertEqual(self.dispatch(command), 2)
        self.assertEqual(self.dispatch("'x' >> LESSONS.md"), 0)

    def test_literal_module_and_invocation_forms_keep_the_same_append_boundary(self):
        for executor in ("Microsoft.PowerShell.Utility\\Out-File", "& 'Out-File'",
                         "&('Out-File')", "& ('Microsoft.PowerShell.Utility\\Out-File')",
                         ". 'Out-File'"):
            for suffix, expected in ((" -Append:$false", 2), (" -Append:$flag", 2),
                                     (" -Append", 0), ("", 2)):
                with self.subTest(executor=executor, suffix=suffix):
                    command = f"'x' | {executor} -FilePath LESSONS.md{suffix}"
                    self.assertEqual(self.dispatch(command), expected)

    @unittest.skipUnless(sys.platform == "win32", "native PowerShell fixture requires Windows")
    def test_native_powershell_bare_append_preserves_original_and_false_overwrites_control(self):
        with tempfile.TemporaryDirectory(prefix="guard-inbox-") as td:
            target = Path(td) / "LESSONS.md"
            for executor in ("Out-File", "Microsoft.PowerShell.Utility\\Out-File",
                             "& 'Out-File'", "&('Out-File')"):
                with self.subTest(executor=executor):
                    target.write_text("synthetic original\n", encoding="utf-8")
                    base = f"'synthetic new' | {executor} -Encoding utf8 -FilePath '{target}'"
                    append = base + " -Append"
                    self.assertEqual(self.dispatch(append), 0)
                    result = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", append],
                                            capture_output=True, text=True, timeout=20)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("synthetic original", target.read_text(encoding="utf-8-sig"))
                    false = base + " -Append:$false"
                    self.assertEqual(self.dispatch(false), 2)
                    # Intentional bypass only on this disposable file proves the threat.
                    result = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", false],
                                            capture_output=True, text=True, timeout=20)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertNotIn("synthetic original", target.read_text(encoding="utf-8-sig"))


class TestEditorDetection(unittest.TestCase):
    def test_matches_cmd_and_editor(self):
        self.assertTrue(hook.EDITOR_RE.search(
            "D:/Engine/Binaries/Win64/UnrealEditor-Cmd.exe proj.uproject"))
        self.assertTrue(hook.EDITOR_RE.search("Start UnrealEditor.exe"))
        self.assertTrue(hook.EDITOR_RE.search("Start-Process UnrealEditor.exe"))
        self.assertTrue(hook.EDITOR_RE.search(
            "& 'C:/EpicGames/Unreal/Engine/Binaries/Win64/UnrealEditor-Cmd.exe' proj.uproject"))
        self.assertTrue(hook.EDITOR_RE.search(
            "cd /d/x && UnrealEditor.exe"))

    def test_ignores_unrelated(self):
        self.assertFalse(hook.EDITOR_RE.search("python capture.py"))
        self.assertFalse(hook.EDITOR_RE.search("cat Saved/Logs/UnrealEditor.log"))
        self.assertFalse(hook.EDITOR_RE.search("Get-Content UnrealEditor.log"))
        self.assertFalse(hook.EDITOR_RE.search("type UnrealEditor.log"))
        self.assertFalse(hook.EDITOR_RE.search("git log --grep=UnrealEditor"))
        self.assertFalse(hook.EDITOR_RE.search("python test_UnrealEditor.py"))


class TestDispatch(unittest.TestCase):
    """The consumer is hook.main() over stdin, with reasons on stderr.

    Tests that only drive PUSH_RE / push_target_dir never prove the
    dispatcher calls the guards, copies their verdict to stderr, or
    fail-closes on a crash (Trap 1 / 2026-08-13 wiring class).
    """

    def _run(self, command: str) -> tuple[int, str]:
        payload = json.dumps({"tool_name": "Bash",
                              "tool_input": {"command": command}})
        err = io.StringIO()
        with patch.object(sys, "stdin", io.StringIO(payload)), \
                redirect_stderr(err):
            rc = hook.main()
        return rc, err.getvalue()

    def test_push_block_reason_is_on_stderr(self):
        def fake(argv):
            print("PUSH BLOCKED: me/repo is PUBLIC")
            return 1

        with patch.object(hook.preflight_push, "main", side_effect=fake):
            rc, err = self._run("git push origin main")
        self.assertEqual(rc, 2)
        self.assertIn("PUSH BLOCKED", err)
        self.assertIn("PUBLIC", err)

    def test_msys_path_reaches_preflight_on_the_allow_path(self):
        seen = []

        def fake(argv):
            seen.append(argv)
            print("push allowed: me/repo is PRIVATE")
            return 0

        with patch.object(hook.preflight_push, "main", side_effect=fake):
            rc, err = self._run("git -C /d/somerepo push origin main")
        self.assertEqual(rc, 0)
        self.assertEqual(seen, [["preflight_push", "D:/somerepo", "origin"]])
        self.assertIn("PRIVATE", err)

    def test_stash_push_does_not_invoke_preflight(self):
        with patch.object(hook.preflight_push, "main") as mocked:
            rc, _ = self._run("git stash push -m wip")
        mocked.assert_not_called()
        self.assertEqual(rc, 0)

    def test_commit_message_containing_push_does_not_invoke_preflight(self):
        with patch.object(hook.preflight_push, "main") as mocked:
            rc, _ = self._run('git commit -m "ready to push"')
        mocked.assert_not_called()
        self.assertEqual(rc, 0)

    def test_preflight_exception_fails_closed(self):
        with patch.object(hook.preflight_push, "main",
                          side_effect=OSError("gh missing")):
            rc, err = self._run("git push origin main")
        self.assertEqual(rc, 2)
        self.assertIn("failed closed", err)

    def test_ambiguous_push_is_blocked_before_preflight(self):
        with patch.object(hook.preflight_push, "main") as mocked:
            rc, err = self._run(
                "git push https://github.com/example/public.git main")
        mocked.assert_not_called()
        self.assertEqual(rc, 2)
        self.assertIn("configured remote name", err)

    def test_compound_push_is_blocked_before_preflight(self):
        with patch.object(hook.preflight_push, "main") as mocked:
            rc, err = self._run(
                "git push origin main && git push upstream main")
        mocked.assert_not_called()
        self.assertEqual(rc, 2)
        self.assertIn("exactly one", err)

    def test_target_changing_git_globals_are_blocked_before_preflight(self):
        commands = (
            "git -C D:/safe -C D:/other push origin main",
            "git --git-dir=D:/other/.git push origin main",
            "git -c remote.origin.pushurl=https://github.com/x/y.git "
            "push origin main",
        )
        for command in commands:
            with self.subTest(command=command), \
                 patch.object(hook.preflight_push, "main") as mocked:
                rc, err = self._run(command)
                mocked.assert_not_called()
                self.assertEqual(rc, 2)
                self.assertIn("actual target", err)

    def test_editor_block_reason_is_on_stderr(self):
        def fake(argv):
            print("LAUNCH BLOCKED: editor process(es) running: UnrealEditor.exe")
            return 1

        with patch.object(hook.check_editor_clear, "main", side_effect=fake):
            rc, err = self._run("UnrealEditor-Cmd.exe proj.uproject")
        self.assertEqual(rc, 2)
        self.assertIn("LAUNCH BLOCKED", err)
        self.assertIn("UnrealEditor.exe", err)

    def test_unrelated_command_does_not_invoke_guards(self):
        with patch.object(hook.preflight_push, "main") as push, \
                patch.object(hook.check_editor_clear, "main") as editor:
            rc, _ = self._run("echo hello")
        push.assert_not_called()
        editor.assert_not_called()
        self.assertEqual(rc, 0)


class TestPushAnywhereInTheLine(unittest.TestCase):
    """A push that is not the first command still reaches the guard.

    Before 2026-12 `git add -A && git commit -m wip && git push origin main`
    exited 0 without any preflight: only the first command was examined.
    Every row runs the real dispatcher with a mocked preflight. "block"
    means refused before the preflight, "preflight" means the visibility
    check ran, "allow" means nothing push-like was seen.
    """

    CASES = (
        # one standalone push in the accepted grammar reaches the preflight
        ("git push origin main", "preflight"),
        ('git -C "D:/My Repo" push origin main', "preflight"),
        ('git "push" origin main', "preflight"),
        ("git.exe push origin main", "preflight"),
        ("C:\\Git\\cmd\\git.exe push origin main", "preflight"),
        # pushes after operators, in subshells and blocks are refused
        ("git add -A && git commit -m wip && git push origin main", "block"),
        ("git status; git push origin main", "block"),
        ("git status || git push origin main", "block"),
        ("git status | git push origin main", "block"),
        ("git status & git push origin main", "block"),
        ("git commit -m wip\ngit push origin main", "block"),
        ("git commit -m wip\r\ngit push origin main", "block"),
        ("git push \\\n  origin main", "block"),
        ("(git push origin main)", "block"),
        ("(cd repo && git push origin main)", "block"),
        ("echo $(git push origin main)", "block"),
        ("echo `git push origin main`", "block"),
        ("cd D:/repo && git push origin main", "block"),
        ("ForEach-Object { git push origin main }", "block"),
        ('& "C:/Program Files/Git/cmd/git.exe" push origin main', "block"),
        ('git push origin main "$(git push upstream main)"', "block"),
        # environment prefixes, runners and global options
        ("GIT_TRACE=1 git push origin main", "block"),
        ("env GIT_TRACE=1 git push origin main", "block"),
        ("timeout 60 git push origin main", "block"),
        ("nohup git push origin main", "block"),
        ("git -C D:/repo -c k=v push origin main", "block"),
        ("git --git-dir=D:/repo/.git push origin main", "block"),
        ("git status && git -C D:/repo push origin main", "block"),
        # shell wrappers
        ('bash -c "git push origin main"', "block"),
        ("sh -c 'git status; git push origin main'", "block"),
        ("bash -lc 'git push origin main'", "block"),
        ("cmd /c git push origin main", "block"),
        ('cmd.exe /d /s /c "git fetch && git push origin main"', "block"),
        ('powershell -Command "git push origin main"', "block"),
        ("powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "
         "git push origin main", "block"),
        ("pwsh -c 'git push origin main'", "block"),
        ('echo "git push origin main" | bash', "block"),
        # eval and trap run their arguments as shell code (2026-12 review)
        ("eval 'git push origin main'", "block"),
        ('eval "git push origin main"', "block"),
        ("eval git push origin main", "block"),
        ("command eval 'git push origin main'", "block"),
        ("env eval 'git push origin main'", "block"),
        ("builtin eval 'git push origin main'", "block"),
        ("exec eval 'git push origin main'", "block"),
        ("time eval 'git push origin main'", "block"),
        ("trap 'git push origin main' EXIT", "block"),
        ("eval 'git status'", "allow"),
        # a script fed to a shell, eval or source by a pipe, here-string,
        # redirection or process substitution (2026-12 review)
        ("bash <<< 'git push origin main'", "block"),
        ('sudo bash <<< "git push origin main"', "block"),
        ('echo "git push origin main" | source /dev/stdin', "block"),
        ('echo "git push origin main" | eval "$(cat)"', "block"),
        ("source <(echo git push origin main)", "block"),
        (". <(echo git push origin main)", "block"),
        ("bash < notes.txt", "allow"),
        ("source scripts/env.sh", "allow"),
        # process and command substitutions keep the command around them
        ("cat <(git push origin main)", "block"),
        ("diff <(git push origin main) notes.txt", "block"),
        ("echo x > >(git push origin main)", "block"),
        ("git -C $(pwd) push origin main", "block"),
        ("git -C `pwd` push origin main", "block"),
        ("git push origin $(git branch --show-current)", "preflight"),
        ("diff <(git show HEAD:a.txt) a.txt", "allow"),
        ('git log "$(git merge-base main HEAD)..HEAD"', "allow"),
        # unparseable lines that mention git and push fail closed
        ("echo 'unbalanced git push", "block"),
        # nothing push-like
        ("git status", "allow"),
        ("git log --grep push", "allow"),
        ("git log --grep=push", "allow"),
        ("git pushd-like-typo", "allow"),
        ("git add push_notes.md docs/push-guide.md", "allow"),
        ("cat push.txt", "allow"),
        ("python scripts/push_helper.py", "allow"),
        ("git stash push -m wip", "allow"),
        ('git commit -m "ready to push"', "allow"),
        ('git commit -m "fix: git push guard; document git push"', "allow"),
        ("grep -rn 'git push' docs", "allow"),
        ('echo "git push"', "allow"),
        ("git fetch origin && git status", "allow"),
        ("echo push; git status", "allow"),
        ("echo 'unbalanced quote", "allow"),
    )

    def _run(self, command: str):
        payload = json.dumps({"tool_name": "Bash",
                              "tool_input": {"command": command}})
        err = io.StringIO()
        with patch.object(sys, "stdin", io.StringIO(payload)), \
                redirect_stderr(err), \
                patch.object(hook.preflight_push, "main",
                             return_value=0) as preflight, \
                patch.object(hook.check_editor_clear, "main", return_value=0):
            rc = hook.main()
        return rc, preflight.call_count, err.getvalue()

    def test_table(self):
        for command, expected in self.CASES:
            with self.subTest(command=command):
                rc, preflights, err = self._run(command)
                if expected == "preflight":
                    self.assertEqual((rc, preflights), (0, 1), err)
                elif expected == "block":
                    self.assertEqual((rc, preflights), (2, 0), err)
                    self.assertIn("PUSH BLOCKED", err)
                else:
                    self.assertEqual((rc, preflights), (0, 0), err)

    def test_the_reported_compound_line_is_refused_as_not_standalone(self):
        rc, preflights, err = self._run(
            "git add -A && git commit -m wip && git push origin main")
        self.assertEqual((rc, preflights), (2, 0))
        self.assertIn("standalone", err)

    def test_wrapped_push_names_the_wrapper(self):
        rc, _, err = self._run('bash -c "git push origin main"')
        self.assertEqual(rc, 2)
        self.assertIn("`bash`", err)


class TestPublishingBeyondPlainPush(unittest.TestCase):
    """Aliases, split quoting, publishing plumbing and gh publication.

    These never reached the preflight before 2026-12. A configured alias is
    resolved with `git config --get alias.<name>` in the tool's working
    directory; the alias itself is never run.
    """

    CASES = (
        # quote splitting and escapes are removed before matching
        ('git pu""sh origin main', "block"),
        ("g''it push origin main", "block"),
        ("git p\\ush origin main", "block"),
        ("git $(echo push) origin main", "block"),
        ("$GIT push origin main", "block"),
        # inline aliases are read by Git itself, so no repository is needed
        ("git -c alias.x=push x origin main", "block"),
        ("git -c 'alias.x=!git fetch && git push origin main' x", "block"),
        ("git -c alias.x=status x", "allow"),
        # plumbing and porcelain that publish without a named remote
        ("git send-pack https://example.invalid/r.git main", "block"),
        ("git http-push https://example.invalid/r.git main", "block"),
        ("git subtree push --prefix sub origin main", "block"),
        ("git lfs push origin main", "block"),
        ("git svn dcommit", "block"),
        ("git p4 submit", "block"),
        ("git send-email out.patch", "block"),
        ("git-push origin main", "block"),
        ("git submodule foreach git push origin main", "block"),
        ("git subtree split --prefix sub", "allow"),
        ("git lfs pull", "allow"),
        ("git submodule update --init", "allow"),
        # gh commands that publish content or widen visibility
        ("gh repo edit --visibility public "
         "--accept-visibility-change-consequences", "gh"),
        ("gh repo edit --visibility=internal", "gh"),
        ("gh repo create game --public --source . --push", "gh"),
        ("gh repo create game --private --source . --push", "gh"),
        ("gh repo create game --internal", "gh"),
        ("gh release create v1 dist/game.zip", "gh"),
        ("gh release create v1 --draft=false", "gh"),
        ("gh -R owner/game release create v1", "gh"),
        ("gh release upload v1 dist/game.zip", "gh"),
        ("gh release edit v1 --draft=false", "gh"),
        ("gh gist create notes.md", "gh"),
        ("gh gist edit 0123abcd --add notes.md", "gh"),
        ("gh api -X PATCH repos/owner/game -f visibility=public", "gh"),
        ("gh api repos/owner/game -F private=false", "gh"),
        ("bash -c 'gh repo edit --visibility public'", "gh"),
        ("gh repo edit --visibility private", "allow"),
        ("gh repo edit --description game", "allow"),
        ("gh repo create game --private", "allow"),
        ("gh release create v1 --draft", "allow"),
        ("gh release create v1 -d -n notes", "allow"),
        ("gh release view v1", "allow"),
        ("gh gist list", "allow"),
        ("gh pr create --fill", "allow"),
        ("gh api repos/owner/game", "allow"),
        ("gh api -X GET search/repositories -f q=visibility:public", "allow"),
    )

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="guard alias ")
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        empty = base / "empty.gitconfig"
        empty.write_text("", encoding="utf-8")
        # Only this fixture's configuration: no user or system aliases.
        environment = patch.dict("os.environ", {
            "GIT_CONFIG_GLOBAL": str(empty), "GIT_CONFIG_NOSYSTEM": "1"})
        environment.start()
        self.addCleanup(environment.stop)
        self.repo = base / "fixture repo"
        subprocess.run(["git", "-c", "init.templateDir=", "init", "--quiet",
                        str(self.repo)], check=True, capture_output=True)
        for name, value in (("p", "push"), ("pp", "p"), ("sp", "stash push"),
                            ("pub", "!git fetch && git push origin main"),
                            ("st", "status")):
            subprocess.run(["git", "-C", str(self.repo), "config",
                            f"alias.{name}", value],
                           check=True, capture_output=True)

    def _dispatch(self, command, cwd=None):
        err = io.StringIO()
        with redirect_stderr(err), \
                patch.object(hook.preflight_push, "main",
                             return_value=0) as preflight, \
                patch.object(hook.check_editor_clear, "main", return_value=0):
            rc = hook.dispatch(command, cwd=cwd)
        return rc, preflight.call_count, err.getvalue()

    def test_table(self):
        for command, expected in self.CASES:
            with self.subTest(command=command):
                rc, preflights, err = self._dispatch(command, cwd=str(self.repo))
                if expected == "allow":
                    self.assertEqual((rc, preflights), (0, 0), err)
                else:
                    self.assertEqual((rc, preflights), (2, 0), err)
                    self.assertIn("PUBLISH BLOCKED" if expected == "gh"
                                  else "PUSH BLOCKED", err)

    def test_configured_aliases_are_resolved_in_the_tool_workdir(self):
        for command in ("git p origin main", "git pp origin main",
                        "git P origin main", "git pub",
                        "git status && git p origin main"):
            with self.subTest(command=command):
                rc, preflights, err = self._dispatch(command, cwd=str(self.repo))
                self.assertEqual((rc, preflights), (2, 0), err)
                self.assertIn("alias", err)
        for command in ("git sp -m wip", "git st", "git pushd-like-typo"):
            with self.subTest(command=command):
                self.assertEqual(self._dispatch(command, cwd=str(self.repo))[:2],
                                 (0, 0))
        # The same alias name outside that repository is not an alias.
        outside = self.repo.parent
        self.assertEqual(self._dispatch("git p origin main", cwd=str(outside))[:2],
                         (0, 0))
        rc, _, err = self._dispatch(f'git -C "{self.repo}" p origin main',
                                    cwd=str(outside))
        self.assertEqual(rc, 2, err)

    def test_alias_lookup_receives_the_executor_workdir_from_the_payload(self):
        payload = json.dumps({"tool_name": "exec_command", "tool_input": {
            "cmd": "git p origin main", "workdir": str(self.repo)}})
        err = io.StringIO()
        with patch.object(sys, "stdin", io.StringIO(payload)), \
                redirect_stderr(err), \
                patch.object(hook.preflight_push, "main") as preflight:
            rc = hook.main()
        preflight.assert_not_called()
        self.assertEqual(rc, 2, err.getvalue())
        self.assertIn("git alias `p`", err.getvalue())

    def test_unreadable_alias_configuration_fails_closed(self):
        with patch.object(hook.subprocess, "run",
                          side_effect=OSError("git missing")):
            rc, preflights, err = self._dispatch("git p origin main")
        self.assertEqual((rc, preflights), (2, 0))
        self.assertIn("could not read", err)

    def test_builtin_commands_never_spawn_an_alias_lookup(self):
        with patch.object(hook.subprocess, "run",
                          side_effect=AssertionError("lookup ran")):
            for command in ("git status", "git stash push -m wip",
                            "git log --grep push", "git commit -m push"):
                with self.subTest(command=command):
                    self.assertEqual(self._dispatch(command)[:2], (0, 0))


class TestHookWiring(unittest.TestCase):
    def _command(self) -> str:
        settings = json.loads(
            (ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
        return settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]

    def test_settings_invokes_the_dispatcher_without_posix_sh(self):
        cmd = self._command()
        self.assertIn("guard_entry.py", cmd)
        self.assertNotIn("run_pretooluse.sh", cmd)
        self.assertNotIn("sh ", cmd)

    def test_direct_command_allow_path_at_real_entry(self):
        payload = json.dumps({"tool_input": {"command": "echo hi"}})
        proc = subprocess.run(
            self._command(), shell=True, cwd=ROOT, input=payload,
            capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_direct_command_blocks_ambiguous_push_at_real_entry(self):
        payload = json.dumps({"tool_input": {"command": "git push"}})
        proc = subprocess.run(
            self._command(), shell=True, cwd=ROOT, input=payload,
            capture_output=True, text=True)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("PUSH BLOCKED", proc.stderr)

    def test_direct_command_fails_closed_on_schema_drift(self):
        payloads = (
            "{not-json",
            json.dumps({"tool_name": "Bash", "tool_input": {}}),
            json.dumps([]),
        )
        for payload in payloads:
            with self.subTest(payload=payload):
                proc = subprocess.run(
                    self._command(), shell=True, cwd=ROOT, input=payload,
                    capture_output=True, text=True)
                self.assertEqual(proc.returncode, 2,
                                 proc.stdout + proc.stderr)
                self.assertIn("failed closed", proc.stderr)


if __name__ == "__main__":
    unittest.main()
