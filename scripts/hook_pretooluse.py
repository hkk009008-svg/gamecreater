"""PreToolUse dispatcher for the small set of mechanized safety rules.

Reads the hook JSON from stdin ({tool_name, tool_input:{command}}), and:

- finds a git push anywhere in the command line (after operators, in
  subshells, behind runners and inside shell wrappers); only one standalone
  `git [-C repo] push <named-remote>` command is accepted, and for it the
  remote's push URL is resolved and the destination verified PRIVATE or
  granted. Any other line containing a push is refused;
- for a headless engine launch (UnrealEditor on the command line): runs
  the editor-clear check;
- refuses shell truncation of either append-only lessons inbox;
- refuses MCP tool names that name reserved outward repository acts.

Exit 0 allows the tool call. Exit 2 blocks it, with the reason on stderr
(shown to the model). Anything outside these named rules is allowed; this is
not a general firewall.

Unexpected exceptions fail closed (exit 2).
"""

from __future__ import annotations

import contextlib
import io
import json
import re
import shlex
import subprocess
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

import check_editor_clear  # noqa: E402
import preflight_push  # noqa: E402
from hook_shell_routes import extract_shell_command  # noqa: E402

# git[.exe] then only global options, then the `push` subcommand.
# Must not match: git stash push, git commit -m "push", git log --grep=push.
# Quoted -C paths are legal and were an allow-path hole if dropped.
_SHELL_WORD = r"(?:[^\s\"']|\"[^\"]*\"|'[^']*')+"
_GIT_GLOBAL = (
    r"(?:"
    r"\s+-C\s+" + _SHELL_WORD +
    r"|\s+-c\s+" + _SHELL_WORD +
    r"|\s+--[A-Za-z][A-Za-z0-9-]*(?:=" + _SHELL_WORD + r")?"
    r"|\s+-[A-Za-z]"
    r")*"
)
PUSH_RE = re.compile(
    r"\bgit(?:\.exe)?" + _GIT_GLOBAL + r"\s+push\b",
    re.IGNORECASE,
)
EDITOR_RE = re.compile(
    r"(?:^|&&|\|\||[;&|\n])\s*"
    r"(?:&|Start-Process|start|call)?\s*"
    r"(?:"
    r"\"[^\"]*?[\\/]UnrealEditor(?:-Cmd)?(?:\.exe)?\""
    r"|'[^']*?[\\/]UnrealEditor(?:-Cmd)?(?:\.exe)?'"
    r"|\S*?[\\/]UnrealEditor(?:-Cmd)?(?:\.exe)?\b"
    r"|[\"']?UnrealEditor(?:-Cmd)?(?:\.exe)?[\"']?\b"
    r")"
    r"(?!\.[A-Za-z0-9])",
    re.IGNORECASE,
)
# A lessons inbox is append-only: a single `>` (or an overwriting cmdlet)
# aimed at LESSONS.md replaces every lesson in it with whatever one command
# was running, and the loss is silent until the next session-start check.
# `>>` stays legal -- appending is the inbox's whole job. Deliberately
# narrow: this guards the named files against shell truncation, it does not
# try to police every editing tool (check_lessons_inbox.py is the detector
# for those). inbox_truncation() is the check; this pattern is only its
# fallback for a line that cannot be tokenized.
INBOX_TRUNCATE_RE = re.compile(
    r"(?:(?<!>)>(?!>)|\btee\b(?!\s+-a)[^|;&]*?|\bSet-Content\b[^|;&\n]*?"
    r")"
    r"\s*[\"']?[^\s\"'|;&]*LESSONS\.md\b",
    re.IGNORECASE)
MSYS_DRIVE_RE = re.compile(r"^/([A-Za-z])(?=/|$)")
SHELL_SEPARATOR_RE = re.compile(r"[;&|\r\n]")
REMOTE_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
PUSH_OPTIONS_WITH_VALUE = {"-o", "--push-option", "--receive-pack", "--exec"}
GIT_GLOBAL_OPTIONS_WITH_VALUE = {
    "-C", "-c", "--git-dir", "--work-tree", "--namespace",
    "--config-env", "--exec-path", "--super-prefix",
}


def normalize_dir(d: str) -> str:
    # Git-Bash writes '/d/Unreal'; the preflight runs under Windows
    # Python, whose subprocess cwd cannot be a POSIX drive path — gh
    # never ran and the guard fail-close blocked an authorized push
    # (2026-08-13). Non-drive POSIX paths pass through untouched.
    return MSYS_DRIVE_RE.sub(lambda m: m.group(1).upper() + ":", d)


class HookPayloadError(ValueError):
    """A matched hook call did not carry one usable payload."""


def parse_hook_request(payload: str) -> tuple[str, dict, str]:
    """Parse once and fail closed on shell schema drift.

    Explicitly supported shell tools have one named command field. Other MCP
    payloads remain opaque and use tool-name policy only. An unknown matched
    non-MCP call retains the existing command-field contract.
    """
    try:
        data = json.loads(payload.lstrip("\ufeff \r\n\t"))
    except json.JSONDecodeError as exc:
        raise HookPayloadError(f"malformed JSON: {exc.msg}") from exc
    if not isinstance(data, dict):
        raise HookPayloadError("payload root is not an object")
    name = data.get("tool_name", "")
    if not isinstance(name, str):
        raise HookPayloadError("tool_name is not a string")
    tool_input = data.get("tool_input")
    if not isinstance(tool_input, dict):
        raise HookPayloadError("missing tool_input object")
    try:
        shell_command = extract_shell_command(name, tool_input)
    except ValueError as exc:
        raise HookPayloadError(str(exc)) from exc
    if shell_command is not None:
        return name, tool_input, shell_command
    if name.startswith("mcp__"):
        # Unregistered MCP contracts stay opaque; a command-like field is not
        # enough to identify a shell executor.
        return name, tool_input, ""
    cmd = tool_input.get("command")
    if not isinstance(cmd, str) or not cmd.strip():
        label = name or "matched shell tool"
        raise HookPayloadError(f"{label} has no non-empty command string")
    return name, tool_input, cmd


def parse_hook_payload(payload: str) -> tuple[str, str]:
    name, _, command = parse_hook_request(payload)
    return name, command


def command_of(payload: str) -> str:
    try:
        return parse_hook_payload(payload)[1]
    except HookPayloadError:
        return ""


def tool_of(payload: str) -> str:
    """Return the tool name for policy, including opaque MCP contracts.

    Only registered shell routes expose a command to this dispatcher. Other
    MCP payloads use name policy because their arguments have no shared schema.
    """
    try:
        return parse_hook_payload(payload)[0]
    except HookPayloadError:
        return ""


# Repository MCP tool names that perform acts AGENTS.md reserves to the user.
# Matched on the NAME because an MCP payload's arguments are server-defined
# and cannot be parsed generically. Deliberately narrow: this blocks the
# named outward/repository acts, it is not a general MCP firewall, and it says
# so when it fires. Live Unreal mutations are intentionally not matched: the
# hook cannot see the conversation's exact authorization or scope, so a static
# name block would also reject every authorized OpenClaw change.
MCP_RESERVED_RE = re.compile(
    r"(?:^|_)(?:push|publish|merge|make_public|set_visibility|delete_repo)"
    r"(?:_|$)", re.IGNORECASE)
_CASE_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


def mcp_reserved(tool_name: str) -> bool:
    """MCP_RESERVED_RE over the name as written, and over its tool part
    rewritten to snake_case, so camelCase (pushFiles), PascalCase
    (SetVisibility), kebab-case (git-push) and dotted names meet the same
    whole-word rule. The server part keeps the original matching."""
    if MCP_RESERVED_RE.search(tool_name):
        return True
    parts = tool_name.split("__", 2)
    tool = parts[2] if len(parts) == 3 else tool_name
    snake = re.sub(r"[-./\s]+", "_", _CASE_BOUNDARY_RE.sub("_", tool))
    return bool(MCP_RESERVED_RE.search(snake))


def _unquote(word: str) -> str:
    if len(word) >= 2 and word[0] == word[-1] and word[0] in "\"'":
        return word[1:-1]
    return word


def _shell_words(command: str) -> list[str]:
    return [_unquote(word) for word in shlex.split(command, posix=False)]


def outfile_truncates_inbox(command: str) -> bool:
    """Only a literal bare -Append grants Out-File's append exemption.

    Colon values may be false, null or expressions. Quoted data that happens
    to contain -Append is not a switch. This is a narrow named-cmdlet check,
    not a PowerShell evaluator or a guard for arbitrary programs.
    """
    if not re.search(r"\bOut-File\b", command, re.IGNORECASE):
        return False
    lexer = shlex.shlex(command, posix=False, punctuation_chars="|;&\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        words = list(lexer)
    except ValueError:
        return bool(re.search(r"LESSONS\.md\b", command, re.IGNORECASE))
    segment: list[str] = []
    for word in [*words, ";"]:
        if word and all(char in "|;&\n" for char in word):
            for index, token in enumerate(segment):
                # PowerShell also invokes the same literal cmdlet through a
                # module-qualified name, & 'Out-File', or &('Out-File'). Quoting
                # is significant for switches but not for this command name.
                literal = _unquote(token.strip("()"))
                if not re.fullmatch(
                        r"(?:Microsoft[.]PowerShell[.]Utility\\)?Out-File",
                        literal, re.IGNORECASE):
                    continue
                arguments = segment[index + 1:]
                if not any(re.search(r"LESSONS\.md\b", item, re.IGNORECASE)
                           for item in arguments):
                    continue
                if (any(item.lower().startswith("-append:") for item in arguments)
                        or not any(item.lower() == "-append" for item in arguments)):
                    return True
            segment = []
        else:
            segment.append(word)
    return False


def _is_git_program(word: str) -> bool:
    name = re.split(r"[\\/]", word)[-1].lower()
    return name in {"git", "git.exe"}


# --- publication detection --------------------------------------------------
# A push that was not the first command of the line skipped the preflight
# (`git add -A && git commit -m wip && git push origin main` exited 0).
# Detection is deliberately broader than the accepted grammar: every simple
# command of the line is examined -- after &&, ||, ;, |, &, newlines, inside
# ( ), $( ), backticks and { } blocks, behind runners such as env, timeout or
# sudo, and inside bash -c / cmd /c / powershell -Command scripts. Any push
# found sends the WHOLE line to push_spec, whose standalone grammar decides.
# The line is tokenized twice: POSIX rules (quotes and backslash escapes
# removed) and Windows rules (backslashes kept, quotes stripped only for
# matching); a push either pass sees counts. A line neither pass can tokenize
# that mentions git and push counts as a push (fail closed). This is not a
# shell evaluator: variables, scripts and hooks stay outside what it can see.

_OPERATORS = {True: "();<>|&\n`", False: "();<>|&\n"}
_SEPARATOR_CHARS = set(";\n()`&|")
_CONTINUATION_RE = re.compile(r"[\\`^]\r?\n")
_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_SEGMENT_KEYWORDS = {"if", "then", "else", "elif", "elseif", "while", "until",
                     "do", "!", "try", "finally"}
_MAX_DEPTH = 6
# Programs that run the command given in their arguments.
_RUNNERS = {"env", "command", "builtin", "exec", "nohup", "time", "nice",
            "timeout", "sudo", "doas", "xargs", "stdbuf", "setsid", "ionice",
            "taskset", "unbuffer", "winpty", "call", "start", "start-process",
            "saps", "find", "watch"}
# Shells whose arguments are a script (bash -c '...', cmd /c ..., pwsh -c ...).
# eval and trap are shell builtins that run their arguments as shell code.
_SHELLS = {"bash", "sh", "zsh", "dash", "ksh", "mksh", "fish", "busybox",
           "git-bash", "wsl", "cmd", "powershell", "pwsh", "iex",
           "invoke-expression", "eval", "trap"}
# Wrappers that re-join their arguments into one command line.
_JOINING = _SHELLS | {"start-process", "saps", "watch"}


class Finding(tuple):
    """(kind, detail). kind "push" is one direct `git ... push`; any other
    kind is blocked outright with detail as the reason."""

    def __new__(cls, kind: str, detail: str = ""):
        return super().__new__(cls, (kind, detail))

    kind = property(lambda self: self[0])
    detail = property(lambda self: self[1])


def _bare(word: str) -> str:
    """A word as matched: quotes, PowerShell backticks and cmd carets
    removed (they only split or escape characters), braces trimmed."""
    return re.sub(r"[\"'`^]", "", word).strip().strip("{}")


def _program(word: str) -> str:
    name = re.split(r"[\\/]", _bare(word))[-1].lower()
    return name[:-4] if name.endswith(".exe") else name


def _is_git_word(word: str) -> bool:
    # A POSIX escape inside the name (g\it) only survives the Windows pass.
    return (_program(word) == "git"
            or _bare(word).replace("\\", "").lower() in {"git", "git.exe"})


def _unquote_word(word: str) -> str:
    return _unquote(word.strip())


def _mentions_push(text: str) -> bool:
    lowered = text.lower()
    return "git" in lowered and "push" in lowered


def _tokens(text: str, posix: bool) -> list[str] | None:
    lexer = shlex.shlex(text, posix=posix, punctuation_chars=_OPERATORS[posix])
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        return list(lexer)
    except ValueError:
        return None


def _is_operator(token: str, posix: bool) -> bool:
    return bool(token) and all(char in _OPERATORS[posix] for char in token)


def _segments(tokens: list[str], posix: bool) -> list[tuple[list[str], bool]]:
    """Split tokens into simple commands: (words, fed), where fed means the
    command reads a pipe, an input redirection or a process substitution.

    Redirection operators keep the command going and drop their target word.
    """
    segments: list[tuple[list[str], bool]] = []
    words: list[str] = []
    piped = skip_target = False

    def flush(next_piped: bool = False) -> None:
        nonlocal words, piped
        if words:
            segments.append((words, piped))
        words, piped = [], next_piped

    for token in tokens:
        if _is_operator(token, posix):
            if "<" in token:
                piped = True  # <, <<, <<< and <( feed the command's input
            core = token
            for redirect in (">&", "&>", ">|"):
                core = core.replace(redirect, "")
            if any(char in _SEPARATOR_CHARS for char in core):
                flush("|" in core and "||" not in core)
            # <( and >( open a command, not a redirection target.
            skip_target = ("<" in token or ">" in token) and "(" not in token
            continue
        if skip_target:
            skip_target = False
            continue
        if token in ("{", "}"):
            flush()
            continue
        if token.startswith("{"):
            flush()
            token = token[1:]
        closes = token.endswith("}") and "{" not in token
        if closes:
            token = token[:-1]
        if token:
            words.append(token)
        if closes:
            flush()
    flush()
    return segments


def _command_start(words: list[str]) -> int:
    i = 0
    while i < len(words) and (_bare(words[i]).lower() in _SEGMENT_KEYWORDS
                              or _ASSIGNMENT_RE.match(words[i])):
        i += 1
    return i


# Programs that run a script they read: shells, eval, and source or `.`.
_SCRIPT_READERS = _SHELLS | {"source", "."}


def _script_reader(words: list[str]) -> str | None:
    """The script-reading program a simple command runs, behind runners."""
    for word in words[_command_start(words):]:
        name = _program(word)
        if name in _SCRIPT_READERS:
            return name
        if not (name in _RUNNERS or _bare(word).startswith("-")
                or _ASSIGNMENT_RE.match(word)
                or re.fullmatch(r"[0-9.]+[smhd]?", _bare(word))):
            return None
    return None


class _Context:
    """One command's scan: the original line, the tool's working directory
    (for alias lookups) and a lookup cache shared by both passes."""

    def __init__(self, text: str, cwd: str | None):
        self.text = text
        self.cwd = cwd
        self.aliases: dict[tuple[str, ...], tuple[str | None, str | None]] = {}


def _relabel(findings: list[Finding], where: str) -> list[Finding]:
    return [Finding("wrapped", f"a git push runs inside {where}")
            if finding.kind == "push" else finding for finding in findings]


# Git refuses an alias that shadows one of its own commands, so these
# names never need an alias lookup. Anything else might be an alias.
_GIT_BUILTINS = frozenset("""
    add am annotate apply archive bisect blame branch bugreport bundle cat-file
    check-attr check-ignore check-mailmap check-ref-format checkout
    checkout-index cherry cherry-pick citool clean clone column commit
    commit-graph commit-tree config count-objects credential describe diagnose
    diff diff-files diff-index diff-tree difftool fast-export fast-import fetch
    fetch-pack filter-branch fmt-merge-msg for-each-ref for-each-repo
    format-patch fsck gc get-tar-commit-id grep gui hash-object help hook
    index-pack init init-db instaweb interpret-trailers log ls-files ls-remote
    ls-tree mailinfo mailsplit maintenance merge merge-base merge-file
    merge-tree mergetool mktag mktree multi-pack-index mv name-rev notes
    pack-objects pack-refs patch-id prune prune-packed pull push range-diff
    read-tree rebase receive-pack reflog remote repack replace request-pull
    rerere reset restore rev-list rev-parse revert rm shortlog show
    show-branch show-index show-ref sparse-checkout stage stash status
    stripspace submodule switch symbolic-ref tag unpack-file unpack-objects
    update-index update-ref update-server-info upload-archive upload-pack var
    verify-commit verify-pack verify-tag version whatchanged worktree
    write-tree""".split())
# Commands that publish repository content without the named-remote check.
_GIT_PUBLISHING = {"send-pack", "http-push", "send-email"}
_GIT_PUBLISHING_ACTIONS = {"subtree": {"push"}, "lfs": {"push"},
                           "svn": {"dcommit", "set-tree"}, "p4": {"submit"}}
# Global options that change which configuration an alias lookup reads.
_GIT_CONFIG_SELECTORS = {"-C", "-c", "--git-dir", "--work-tree",
                         "--namespace", "--config-env", "--bare"}


def _git_alias(name: str, selectors: list[str],
               ctx: _Context) -> tuple[str | None, str | None]:
    """(alias value or None, error or None) for `git <selectors> <name>`.

    Reads configuration only; never runs the alias. Cached per command.
    """
    key = (*selectors, name)
    if key not in ctx.aliases:
        try:
            proc = subprocess.run(
                ["git", *selectors, "config", "--get", f"alias.{name}"],
                cwd=ctx.cwd, capture_output=True, text=True, timeout=10,
                stdin=subprocess.DEVNULL)
            if proc.returncode == 0:
                ctx.aliases[key] = (proc.stdout.strip(), None)
            elif proc.returncode == 1 and not proc.stdout.strip():
                ctx.aliases[key] = (None, None)  # not an alias
            else:
                ctx.aliases[key] = (None, f"git config exited {proc.returncode}")
        except (OSError, UnicodeError, subprocess.TimeoutExpired) as exc:
            ctx.aliases[key] = (None, type(exc).__name__)
    return ctx.aliases[key]


def _scan_alias(name: str, value: str, rest: list[str], ctx: _Context,
                posix: bool, depth: int) -> list[Finding]:
    if value.startswith("!"):
        found = _scan_text(value[1:], ctx, depth + 1)
    else:
        try:
            words = shlex.split(value)
        except ValueError:
            words = None
        found = (_scan_git(words + rest, ctx, posix, depth + 1) if words
                 else [Finding("push")] if "push" in value.lower() else [])
    return [Finding("alias", f"git alias `{name}` runs a push")
            if finding.kind in ("push", "wrapped") else finding
            for finding in found]


def _scan_git(args: list[str], ctx: _Context, posix: bool, depth: int,
              aliases: bool = True) -> list[Finding]:
    if depth > _MAX_DEPTH:
        return []  # an alias loop; Git itself refuses to run it
    i = 0
    selectors: list[str] = []
    while i < len(args):
        word = _bare(args[i])
        option = word.split("=", 1)[0]
        if not word.strip("\\"):
            i += 1  # an escaped line break seen by the Windows-rules pass
        elif word in GIT_GLOBAL_OPTIONS_WITH_VALUE:
            if word in _GIT_CONFIG_SELECTORS and i + 1 < len(args):
                selectors += [word, _unquote_word(args[i + 1])]
            i += 2
        elif word.startswith("-"):
            if option in _GIT_CONFIG_SELECTORS:
                selectors.append(_unquote_word(args[i]))
            i += 1
        else:
            break
    if i >= len(args):
        return []
    sub = _bare(args[i]).lower()
    rest = args[i + 1:]
    positional = [_bare(word).lower() for word in rest
                  if not _bare(word).startswith("-")]
    if sub == "push":
        return [Finding("push")]
    if sub in _GIT_PUBLISHING:
        return [Finding("publish", f"`git {sub}` publishes outside the "
                        "named-remote visibility preflight")]
    actions = _GIT_PUBLISHING_ACTIONS.get(sub)
    if actions:
        hit = (set(positional) & actions if sub == "subtree"
               else set(positional[:1]) & actions)
        return [Finding("publish", f"`git {sub} {sorted(hit)[0]}` publishes "
                        "outside the named-remote visibility preflight")] if hit else []
    if sub == "submodule" and "foreach" in positional:
        script = rest[[_bare(word).lower() for word in rest].index("foreach") + 1:]
        while script and _bare(script[0]).startswith("-"):
            script = script[1:]
        return _relabel(_scan_text(" ".join(_unquote_word(w) for w in script),
                                   ctx, depth + 1), "`git submodule foreach`")
    if not re.fullmatch(r"[a-z][a-z0-9-]*", sub):
        # $(...), $VAR, %VAR%: the subcommand is only known when it runs.
        return [Finding("dynamic", "the git subcommand is computed when the "
                        "command runs and the line mentions push")] \
            if "push" in ctx.text.lower() else []
    if sub in _GIT_BUILTINS or not aliases or posix:
        # Alias lookups use the Windows-rules pass, whose words keep
        # backslash paths intact for -C; the POSIX pass would mangle them.
        return []
    value, error = _git_alias(sub, selectors, ctx)
    if error:
        return [Finding("alias", f"could not read whether `git {sub}` is an "
                        f"alias that pushes ({error})")]
    if value is None:
        return []
    return _scan_alias(sub, value, rest, ctx, posix, depth)


_GH_ACTION = ("; the visibility preflight covers only `git push <remote>`, "
              "and publication and visibility changes are acts AGENTS.md "
              "reserves to the user")


def _gh_flag(words: list[str], name: str) -> tuple[bool, str]:
    """(present, value) for a long gh flag given as --name, --name=v or --name v."""
    for index, word in enumerate(words):
        if word == name:
            following = words[index + 1] if index + 1 < len(words) else ""
            return True, "" if following.startswith("-") else following
        if word.startswith(name + "="):
            return True, word.split("=", 1)[1]
    return False, ""


def _gh_bool(words: list[str], name: str) -> bool:
    present, value = _gh_flag(words, name)
    if not present:
        return False
    return not (any(word.startswith(name + "=") for word in words)
                and value.lower() in {"false", "0"})


def _scan_gh(args: list[str]) -> list[Finding]:
    """gh commands that publish content or widen visibility.

    `gh pr create` is not listed: without a terminal it refuses an unpushed
    branch rather than pushing it.
    """
    words = [_bare(word) for word in args]
    positional: list[str] = []
    i = 0
    while i < len(words) and len(positional) < 2:
        if words[i] in ("-R", "--repo"):
            i += 2
            continue
        if not words[i].startswith("-"):
            positional.append(words[i].lower())
        i += 1
    command = " ".join(positional)
    if command in ("repo create", "repo new"):
        widened = [flag for flag in ("--public", "--internal", "--push")
                   if _gh_bool(words, flag)]
        if widened:
            return [Finding("gh", f"`gh {command} {widened[0]}` creates a "
                            "non-private repository or pushes to it" + _GH_ACTION)]
    elif command == "repo edit":
        present, value = _gh_flag(words, "--visibility")
        if present and value.lower() != "private":
            return [Finding("gh", "`gh repo edit --visibility` widens "
                            "repository visibility" + _GH_ACTION)]
    elif command in ("release create", "release new"):
        draft = (_gh_bool(words, "--draft")
                 or any(re.fullmatch(r"-[A-Za-z]*d[A-Za-z]*", word) for word in words))
        if not draft:
            return [Finding("gh", f"`gh {command}` publishes a release and its "
                            "assets (a --draft release is allowed)" + _GH_ACTION)]
    elif command in ("release upload", "release edit"):
        return [Finding("gh", f"`gh {command}` publishes release content" + _GH_ACTION)]
    elif command in ("gist create", "gist new", "gist edit"):
        return [Finding("gh", f"`gh {command}` uploads files to a gist, which "
                        "anyone with its link can read" + _GH_ACTION)]
    elif positional[:1] == ["api"]:
        present, method = _gh_flag(words, "--method")
        if not present:
            present, method = _gh_flag(words, "-X")
            method = method or next((word[2:] for word in words
                                     if word.startswith("-X") and len(word) > 2), "")
        if method.upper() != "GET" and re.search(
                r"\bvisibility\W{0,4}(?:public|internal)\b|\bprivate\W{0,4}false\b",
                " ".join(words), re.IGNORECASE):
            return [Finding("gh", "`gh api` request widens repository "
                            "visibility" + _GH_ACTION)]
    return []


def _scan_wrapper(name: str, args: list[str], ctx: _Context, posix: bool,
                  depth: int) -> list[Finding]:
    found: list[Finding] = []
    for k, word in enumerate(args):
        if (_is_git_word(word)
                or _program(word) in _RUNNERS | _SHELLS | {"gh"}):
            found += _scan_words(args[k:], ctx, posix, depth + 1)
            if name in _JOINING:
                joined = " ".join(_unquote_word(item) for item in args[k:])
                found += _scan_text(joined, ctx, depth + 1)
            break
    if name in _SHELLS:
        for word in args:
            inner = _unquote_word(word)
            if inner != word or any(char.isspace() or char in _OPERATORS[True]
                                    for char in inner):
                found += _scan_text(inner, ctx, depth + 1)
    return _relabel(found, f"`{name}`")


def _scan_words(words: list[str], ctx: _Context, posix: bool,
                depth: int) -> list[Finding]:
    i = _command_start(words)
    if i >= len(words):
        return []
    if _is_git_word(words[i]):
        return _scan_git(words[i + 1:], ctx, posix, depth)
    name = _program(words[i])
    if name == "gh":
        return _scan_gh(words[i + 1:])
    if name in _RUNNERS or name in _SHELLS:
        return _scan_wrapper(name, words[i + 1:], ctx, posix, depth)
    if name.startswith("git-"):
        # Dashed form of a Git command (git-push, git-send-pack, git-lfs).
        return _scan_git([name[4:], *words[i + 1:]], ctx, posix, depth,
                         aliases=False)
    if name.startswith(("$", "%")) and any(
            _bare(word).lower() == "push" for word in words[i + 1:]):
        return [Finding("dynamic", "a program named by a variable is run "
                        "with a push argument")]
    return []


def _merge(passes: list[list[Finding]]) -> list[Finding]:
    """Union of blocking findings; pushes counted per pass, not summed,
    because both passes normally see the same push."""
    blocking: list[Finding] = []
    for findings in passes:
        for finding in findings:
            if finding.kind != "push" and finding not in blocking:
                blocking.append(finding)
    pushes = max((sum(f.kind == "push" for f in findings) for findings in passes),
                 default=0)
    return blocking + [Finding("push")] * pushes


def _scan_text(text: str, ctx: _Context, depth: int = 0) -> list[Finding]:
    if depth > _MAX_DEPTH:
        return ([Finding("unparsed", "the command nests wrappers too deeply "
                         "to check and mentions git and push")]
                if _mentions_push(text) else [])
    joined = _CONTINUATION_RE.sub(" ", text)
    variants = [(True, joined), (False, text)]
    if joined != text:
        variants.append((False, joined))
    # A $(...), `...`, <(...) or >(...) splits the tokens of the command
    # around it, so that command is also read with each one replaced by a
    # placeholder word (git -C $(pwd) push keeps its push), and the script
    # inside each one is checked on its own.
    nested: list[Finding] = []
    flat = _substitutions(text)
    if flat and flat[1]:
        variants += [(True, _CONTINUATION_RE.sub(" ", flat[0])), (False, flat[0])]
        for script in flat[1]:
            nested += _relabel(_scan_text(script, ctx, depth + 1),
                               "a command substitution")
    passes: list[list[Finding]] = []
    for posix, source in variants:
        tokens = _tokens(source, posix)
        if tokens is None:
            continue
        found: list[Finding] = []
        for words, fed in _segments(tokens, posix):
            reader = _script_reader(words)
            if fed and reader and PUSH_RE.search(text):
                # A pipe, here-string, redirection or <(...) is its script.
                found.append(Finding("wrapped", "a git push is fed as a "
                                     f"script to `{reader}`"))
            found += _scan_words(words, ctx, posix, depth)
        if not posix:
            # "$(...)" and "`...`" still run inside double quotes.
            for token in tokens:
                if token.startswith('"') and ("$(" in token or "`" in token):
                    found += _relabel(
                        _scan_text(_unquote_word(token), ctx, depth + 1),
                        "a command substitution")
        passes.append(found)
    if not passes:
        return _merge([[Finding("unparsed", "the command could not be parsed "
                                "and mentions git and push")]
                       if _mentions_push(text) else [], nested])
    return _merge([*passes, nested])


def publication_findings(command: str, cwd: str | None = None) -> list[Finding]:
    """Every push-like or publishing act this guard can see in one line.

    cwd is the tool's working directory, where Git aliases are looked up.
    """
    return _scan_text(command, _Context(command, cwd))


def _direct_push_candidate(command: str) -> bool:
    """True when the line contains any push this guard must examine."""
    return bool(publication_findings(command))


# --- lessons inbox truncation --------------------------------------------
# Words are matched as the shell would see them (quotes and escapes gone),
# so a quoted mention such as a commit message is not a redirect, and the
# body of a heredoc being appended is text, not commands.

_INBOX = "lessons.md"
_HEREDOC_RE = re.compile(r"<<(?!<)(-?)\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\2")
_DOTNET_WRITE_RE = re.compile(
    r"\[(?:System\.)?IO\.File\]\s*::\s*"
    r"(?:WriteAll(?:Text|Lines|Bytes)|Create(?:Text)?)\s*\(\s*([^,)]*)",
    re.IGNORECASE)
_APPEND_SWITCH_RE = re.compile(
    r"-(?:-?a(?:p(?:p(?:e(?:n(?:d)?)?)?)?)?|[ip]*a[aip]*)", re.IGNORECASE)
_OVERWRITE_ANY = {"set-content", "sc", "clear-content", "clc", "truncate"}
_TEES = {"tee", "tee-object"}
_NEW_ITEMS = {"new-item", "ni"}
_COPIES = {"cp", "mv", "install", "copy", "move", "copy-item", "move-item",
           "cpi", "mi"}
_COPY_VALUE_OPTIONS = {"-t", "-S", "-m", "-o", "-g", "--suffix",
                       "--target-directory", "--mode", "--owner", "--group"}
_INBOX_COMMANDS = _OVERWRITE_ANY | _TEES | _NEW_ITEMS | _COPIES | {"dd"}


def _names_inbox(word: str) -> bool:
    """True when the word, as a path or a -Param:path / of=path value,
    ends in the file name LESSONS.md (any case)."""
    return re.split(r"[\\/:=]", _bare(word))[-1].strip().lower() == _INBOX


def _closing_paren(text: str, start: int) -> int | None:
    """Index of the ')' that closes a '(' opened just before start."""
    depth, i, n = 1, start, len(text)
    while i < n:
        char = text[i]
        if char == "\\":
            i += 2
            continue
        if char in "'\"":
            end = i + 1
            while end < n and text[end] != char:
                end += 2 if char == '"' and text[end] == "\\" else 1
            if end >= n:
                return None
            i = end + 1
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return None


def _substitutions(text: str, literal_quotes: bool = False
                   ) -> tuple[str, list[str]] | None:
    """(text with each $(...), `...`, <(...) and >(...) replaced by the word
    `$_`, the scripts inside them), or None when one never closes.

    With literal_quotes (a heredoc body) quotes outside a substitution are
    plain text and process substitution is not recognized.
    """
    out: list[str] = []
    scripts: list[str] = []
    i, n, double = 0, len(text), False
    while i < n:
        char = text[i]
        following = text[i + 1] if i + 1 < n else ""
        if char == "\\":
            out.append(text[i:i + 2])
            i += 2
        elif not literal_quotes and char == "'" and not double:
            end = text.find("'", i + 1)
            if end < 0:
                return None
            out.append(text[i:end + 1])
            i = end + 1
        elif not literal_quotes and char == '"':
            double = not double
            out.append(char)
            i += 1
        elif char == "`":
            end = i + 1
            while end < n and text[end] != "`":
                end += 2 if text[end] == "\\" else 1
            if end >= n:
                return None
            scripts.append(text[i + 1:end])
            out.append(" $_ ")
            i = end + 1
        elif following == "(" and (char == "$" or (
                char in "<>" and not double and not literal_quotes)):
            end = _closing_paren(text, i + 2)
            if end is None:
                return None
            scripts.append(text[i + 2:end])
            out.append(" $_ ")
            i = end + 1
        else:
            out.append(char)
            i += 1
    return "".join(out), scripts


def _strip_heredocs(text: str) -> str:
    """Drop heredoc bodies, except those fed to a shell (which run).

    A body under an unquoted delimiter still runs its $(...) and `...`
    before the receiving program reads it, whatever that program is, so the
    scripts inside them are kept as lines of their own. A quoted delimiter
    ('EOF' or "EOF") makes the body literal text.
    """
    out: list[str] = []
    pending: list[tuple[str, bool, bool, bool, list[str]]] = []
    for line in text.split("\n"):
        if pending:
            delimiter, dash, keep, expands, body = pending[0]
            candidate = line.rstrip("\r")
            if (candidate.lstrip("\t") if dash else candidate) == delimiter:
                pending.pop(0)
                if expands:
                    found = _substitutions("\n".join(body), literal_quotes=True)
                    # A substitution that never closes keeps the whole body.
                    out.extend(body if found is None else found[1])
            elif keep:
                out.append(line)
            else:
                body.append(line)
            continue
        out.append(line)
        for match in _HEREDOC_RE.finditer(line):
            runs = any(_program(word) in _SHELLS
                       for word in re.split(r"[\s|;&()]+", line) if word)
            pending.append((match.group(3), bool(match.group(1)), runs,
                            not runs and not match.group(2), []))
    # A body that never ends is not a heredoc this guard understands.
    return text if pending else "\n".join(out)


def _copy_overwrites_inbox(name: str, args: list[str]) -> bool:
    destinations: list[str] = []
    sources: list[str] = []
    positionals: list[str] = []
    named_source = into_directory = False
    i, options = 0, True
    while i < len(args):
        word = args[i]
        bare = _bare(word)
        i += 1
        if options and bare == "--":
            options = False
            continue
        is_cmd_switch = (name in {"copy", "move"}
                         and re.fullmatch(r"/-?[A-Za-z]{1,2}", bare))
        if options and (bare.startswith("-") and len(bare) > 1 or is_cmd_switch):
            key, _, inline = bare.partition(":") if not bare.startswith("--") \
                else bare.partition("=")
            param = key.lstrip("-").lower()
            into_directory = into_directory or key in {"-t", "--target-directory"}
            if key in _COPY_VALUE_OPTIONS and not inline:
                i += 1  # its value is a directory, suffix or mode
                continue
            if len(param) >= 2 and "destination".startswith(param):
                destinations.append(inline or (args[i] if i < len(args) else ""))
                i += 0 if inline else 1
            elif param and any(p.startswith(param) for p in
                               ("path", "literalpath", "pspath", "lp")) \
                    and not key.startswith("--"):
                sources.append(inline or (args[i] if i < len(args) else ""))
                named_source = True
                i += 0 if inline else 1
            continue
        positionals.append(word)
    if into_directory:
        sources.extend(positionals)  # -t DIR: every operand is a source
    elif positionals and (len(positionals) >= 2 or named_source):
        destinations.append(positionals[-1])
        sources.extend(positionals[:-1])
    return (any(_names_inbox(word) for word in destinations)
            and not any(_names_inbox(word) for word in sources))


def _command_truncates_inbox(words: list[str], posix: bool, depth: int) -> bool:
    i = _command_start(words)
    # Runners (sudo, env, timeout, nice ...) and their options come first.
    while i < len(words) and _program(words[i]) in _RUNNERS - {"find", "xargs"}:
        i += 1
        while i < len(words) and (_bare(words[i]).startswith("-")
                                  or _ASSIGNMENT_RE.match(words[i])
                                  or re.fullmatch(r"[0-9.]+[smhd]?",
                                                  _bare(words[i]))):
            i += 1
    if i >= len(words):
        return False
    name, args = _program(words[i]), words[i + 1:]
    for word in args:
        if "$(" in word or "`" in word:
            if _inbox_text(_unquote_word(word), depth + 1):
                return True
    if name in {"find", "xargs"}:
        # find -exec and xargs run the command named in their arguments.
        for k, word in enumerate(args):
            if _program(word) in _INBOX_COMMANDS | _RUNNERS | _SHELLS:
                return _command_truncates_inbox(args[k:], posix, depth + 1)
        return False
    if name in _SHELLS:
        for k, word in enumerate(args):
            inner = _unquote_word(word)
            if (inner != word or any(char.isspace() for char in inner)) \
                    and _inbox_text(inner, depth + 1):
                return True
            if _program(word) in _INBOX_COMMANDS | _RUNNERS | _SHELLS:
                return _command_truncates_inbox(args[k:], posix, depth + 1)
        return False
    named = [word for word in args if _names_inbox(word)]
    if name in _OVERWRITE_ANY:
        return bool(named)
    if name in _TEES:
        return bool(named) and not any(
            _APPEND_SWITCH_RE.fullmatch(_bare(word)) for word in args)
    if name in _NEW_ITEMS:
        return bool(named) and any(
            re.fullmatch(r"-f(?:o(?:r(?:c(?:e)?)?)?)?(?::.*)?", _bare(word),
                         re.IGNORECASE) for word in args)
    if name == "dd":
        return (any(_bare(word).lower().startswith("of=") and _names_inbox(word)
                    for word in args)
                and not any("notrunc" in _bare(word).lower() for word in args))
    if name in _COPIES:
        return _copy_overwrites_inbox(name, args)
    return False


def _tokens_truncate_inbox(tokens: list[str], posix: bool, depth: int) -> bool:
    words: list[str] = []
    target: str | None = None  # "truncate" or "other" while a target is due
    for token in [*tokens, ";"]:
        if _is_operator(token, posix):
            core = token
            for redirect in (">&", "&>", ">|"):
                core = core.replace(redirect, "")
            if any(char in _SEPARATOR_CHARS for char in core):
                if _command_truncates_inbox(words, posix, depth):
                    return True
                words = []
            if "(" in token:
                target = None  # <( and >( open a command, not a target
            elif ">" in token or "<" in token:
                target = ("truncate" if ">" in token and ">>" not in token
                          and "<" not in token else "other")
            continue
        if target:
            if target == "truncate" and _names_inbox(token):
                return True
            target = None
            continue
        if token in ("{", "}"):
            if _command_truncates_inbox(words, posix, depth):
                return True
            words = []
            continue
        if token.startswith("{"):
            if _command_truncates_inbox(words, posix, depth):
                return True
            words, token = [], token[1:]
        closes = token.endswith("}") and "{" not in token
        if closes:
            token = token[:-1]
        if token:
            words.append(token)
        if closes:
            if _command_truncates_inbox(words, posix, depth):
                return True
            words = []
    return False


def _inbox_text(text: str, depth: int) -> bool:
    if depth > _MAX_DEPTH:
        return bool(INBOX_TRUNCATE_RE.search(text))
    if any(_names_inbox(match.group(1))
           for match in _DOTNET_WRITE_RE.finditer(text)):
        return True
    stripped = _strip_heredocs(text)
    joined = _CONTINUATION_RE.sub(" ", stripped)
    variants = [(True, joined, True), (False, stripped, True)]
    if joined != stripped:
        variants.append((False, joined, True))
    # As in _scan_text: the command around a substitution keeps its later
    # arguments (tee $(...) LESSONS.md), and each script is checked alone.
    flat = _substitutions(stripped)
    if flat and flat[1]:
        if any(_inbox_text(script, depth + 1) for script in flat[1]):
            return True
        variants += [(True, _CONTINUATION_RE.sub(" ", flat[0]), False),
                     (False, flat[0], False)]
    parsed = False
    for posix, source, original in variants:
        tokens = _tokens(source, posix)
        if tokens is None:
            continue
        parsed = parsed or original
        if _tokens_truncate_inbox(tokens, posix, depth):
            return True
        # A shell, eval or source fed by a pipe, here-string, redirection or
        # <(...) runs text this guard only sees as data: match it as text.
        if INBOX_TRUNCATE_RE.search(source) and any(
                fed and _script_reader(words)
                for words, fed in _segments(tokens, posix)):
            return True
    # Unparseable: fall back to the plain pattern (fail closed).
    return not parsed and bool(INBOX_TRUNCATE_RE.search(text))


def inbox_truncation(command: str) -> bool:
    """True when the line would overwrite or empty a file named LESSONS.md:
    a truncating redirect (>, >|, &>, 2>), tee/Tee-Object without append,
    Set-Content, Clear-Content, truncate, New-Item -Force, dd of= without
    notrunc, a copy or move onto it from another file, or a .NET File
    write. Out-File is checked by outfile_truncates_inbox."""
    return _inbox_text(command, 0)


def push_spec(command: str) -> tuple[str | None, str | None, str | None]:
    """Return (repo, remote, error) for the sole accepted push grammar.

    The accepted prefix is exactly ``git [-C repo] push``. Git global config
    and repository selectors are rejected because reconstructing only some of
    them preflights a different repository from the one Git will push.
    """
    matches = list(PUSH_RE.finditer(command))
    if len(matches) > 1:
        return None, None, "push command must contain exactly one git push"
    if SHELL_SEPARATOR_RE.search(command):
        return None, None, (
            "push command must be standalone; cd/chaining/pipelines make "
            "the actual repository ambiguous")
    try:
        words = _shell_words(command)
    except ValueError as exc:
        return None, None, f"push command does not parse: {exc}"
    if not words or not _is_git_program(words[0]):
        return None, None, "push must start with the git executable"

    i = 1
    repo = "."
    if i < len(words) and words[i] == "-C":
        if i + 1 >= len(words):
            return None, None, "git -C requires one repository path"
        repo = normalize_dir(words[i + 1])
        if re.match(r"^[A-Za-z]:(?![\\/])", repo):
            return None, None, "drive-relative git -C paths are unsupported"
        if "$" in repo or "`" in repo:
            return None, None, (
                "a git -C path computed by the shell is unsupported; the "
                "preflight could check a different repository")
        i += 2
    if i >= len(words) or words[i].lower() != "push":
        return None, None, (
            "before push, only one optional uppercase `-C <repo>` is "
            "accepted; -c, --git-dir, --work-tree, repeated -C, and other "
            "Git globals can change the actual target")
    i += 1

    # Refuse all explicit recursive controls, including Git's long-option
    # abbreviations and safe disabling overrides. This bounded grammar checks
    # one destination; it does not authorize child destinations or reinterpret
    # option precedence. The preflight separately checks inherited settings.
    for word in words[i:]:
        option = word.split("=", 1)[0]
        if (len(option) > 2 and option.startswith("--")
                and any(full.startswith(option) for full in (
                    "--recurse-submodules", "--no-recurse-submodules"))):
            return None, None, (
                "recursive-push options and their abbreviations are unsupported; "
                "only one named-remote destination is checked")

    while i < len(words) and words[i].startswith("-"):
        option = words[i]
        if option == "--":
            i += 1
            break
        if option == "--repo" or option.startswith("--repo="):
            return None, None, (
                "URL/path push destinations are not accepted; configure a "
                "named Git remote first")
        if option in PUSH_OPTIONS_WITH_VALUE:
            if i + 1 >= len(words):
                return None, None, f"push option {option} requires a value"
            i += 2
        else:
            i += 1
    if i >= len(words):
        return None, None, (
            "name the push remote explicitly, for example `git push origin main`")
    remote = words[i]
    if not REMOTE_NAME_RE.fullmatch(remote):
        return None, None, (
            "push destination must be a configured remote name, not a URL, "
            "filesystem path, or owner/repo shorthand")
    return repo, remote, None


def push_target_dir(command: str) -> str:
    repo, _, error = push_spec(command)
    return repo if repo is not None and error is None else "."


def push_remote_name(command: str) -> tuple[str | None, str | None]:
    """Return the one explicit named remote, or a fail-closed reason.

    Pushes are rare, externally visible acts. Requiring one standalone
    `git [-C repo] push <remote> ...` form is cheaper and safer than pretending
    to interpret compound shell state, implicit push.default rules, URL-form
    destinations, or two pushes hidden in one command.
    """
    _, remote, error = push_spec(command)
    return remote, error


def run_guard(fn, argv: list[str]) -> int:
    """Run a guard, copy its stdout to stderr, map any failure to exit 2.

    Guard scripts print the verdict on stdout (so `python script.py` is
    readable). Claude Code only feeds stderr to the model on a blocking
    PreToolUse exit. An exception here is fail-closed, never a crash
    that becomes exit 1 (continue).
    """
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            rc = fn(argv)
    except Exception as e:
        print(f"guard failed closed: {type(e).__name__}: {e}",
              file=sys.stderr)
        text = buf.getvalue()
        if text:
            print(text, end="", file=sys.stderr)
        return 2
    text = buf.getvalue()
    if text:
        print(text, end="", file=sys.stderr)
    return 0 if rc == 0 else 2


def dispatch_tool(tool_name: str) -> int:
    """Rules that key on the tool NAME rather than a shell string."""
    if not tool_name.startswith("mcp__"):
        return 0
    if mcp_reserved(tool_name):
        print(f"MCP BLOCKED: '{tool_name}' names an act AGENTS.md reserves "
              f"to the user (repository push, merge, publication, visibility, "
              f"or deletion). "
              f"This reserved-act rule keys on the tool name, including "
              f"MCP contracts with opaque arguments. Have the user authorize "
              f"the exact effect, executor and target.", file=sys.stderr)
        return 2
    return 0


def shell_workdir(tool_name: str, tool_input: dict) -> str | None:
    """Resolve supported executor context without changing the hook process cwd.

    Unknown execution-context aliases on a known shell route fail closed rather
    than checking a different repository. Null means the executor's default.
    """
    fields = {"cwd", "workdir", "working_directory", "workingDirectory"}
    expected = {"exec_command": "workdir",
                "mcp__terminal__run_in_terminal": "cwd"}.get(tool_name)
    supplied = fields.intersection(tool_input)
    if supplied - ({expected} if expected else set()):
        raise HookPayloadError(f"{tool_name} has an unsupported working-directory field")
    value = tool_input.get(expected) if expected else None
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise HookPayloadError(f"{tool_name} has no usable {expected} path")
    value = normalize_dir(value)
    if re.match(r"^[A-Za-z]:(?![\\/])", value) or value.startswith(("\\\\", "//")):
        raise HookPayloadError("ambiguous or network working directory is unsupported")
    return str(Path(value).resolve())


def dispatch(command: str, *, cwd: str | None = None) -> int:
    if inbox_truncation(command) or outfile_truncates_inbox(command):
        print("inbox-guard: that command TRUNCATES a lessons inbox "
              "(single '>' / Set-Content / Out-File / tee without append). "
              "Lessons are append-only; use '>>' to add, and distill-an-arc "
              "is the only sanctioned rewrite. Rule: gamecreater AGENTS.md, "
              "the improvement loop.", file=sys.stderr)
        return 2

    findings = publication_findings(command, cwd=cwd)
    if findings:
        refused = [finding for finding in findings if finding.kind != "push"]
        if refused and refused[0].kind == "gh":
            print(f"PUBLISH BLOCKED: {refused[0].detail}.", file=sys.stderr)
            return 2
        if refused:
            print(f"PUSH BLOCKED: {refused[0].detail}; only one standalone "
                  "`git [-C repo] push <remote> ...` command is checked "
                  "before it runs.", file=sys.stderr)
            return 2
        if len(findings) > 1:
            print("PUSH BLOCKED: push command must contain exactly one git "
                  "push.", file=sys.stderr)
            return 2
        repo, remote, error = push_spec(command)
        if error:
            print(f"PUSH BLOCKED: {error}.", file=sys.stderr)
            return 2
        if cwd is not None:
            # An explicit relative git -C is evaluated by Git from the tool's
            # actual workdir, not from the hook's session cwd.
            repo = str((Path(cwd) / repo).resolve())
        rc = run_guard(preflight_push.main,
                       ["preflight_push", repo, remote])
        if rc != 0:
            print("push-guard: see the rule in gamecreater AGENTS.md "
                  "(Authorization boundary).", file=sys.stderr)
            return 2
        return 0

    if EDITOR_RE.search(command):
        # An interactive editor launch is the user's own act; the guard is
        # for HEADLESS launches colliding with an open editor. Both routes
        # get the same check — a second editor is the failure either way.
        rc = run_guard(check_editor_clear.main,
                       ["check_editor_clear", "UnrealEditor"])
        if rc != 0:
            print("editor-guard: an editor is already running; close it "
                  "(or have the user close it and say go) before another "
                  "launch.", file=sys.stderr)
            return 2
        return 0

    return 0


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(errors="backslashreplace")
    try:
        payload = sys.stdin.read()
        tool_name, tool_input, command = parse_hook_request(payload)
        rc = dispatch_tool(tool_name)
        if rc != 0:
            return rc
        if not command:
            return 0
        cwd = shell_workdir(tool_name, tool_input)
        return dispatch(command, cwd=cwd) if cwd is not None else dispatch(command)
    except HookPayloadError as e:
        print(f"guard failed closed: {e}", file=sys.stderr)
        return 2
    except Exception as e:
        print(f"guard failed closed: {type(e).__name__}: {e}",
              file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
