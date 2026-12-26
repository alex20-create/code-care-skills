#!/usr/bin/env python3
"""Record the review, cleanup and checks of a branch, and gate pushes on them.

Usage:
  code_care_gate.py gate                      PreToolUse hook: reads the hook's JSON on stdin
  code_care_gate.py stamp start [--kind feature|cleanup] [--base <branch>]
  code_care_gate.py stamp review
  code_care_gate.py stamp fix [--finding <n>]
  code_care_gate.py stamp cleanup --start <sha>
  code_care_gate.py stamp cleanup --skipped "<reason>"
  code_care_gate.py stamp checks "<command>"  runs the command and records its exit code
  code_care_gate.py status [<branch>]         what is recorded, and what a push would be told
  code_care_gate.py dir [<branch>]            the branch's record folder

Every stamp reads HEAD itself, so it can only record the commit that is checked out.
The record lives in <git common dir>/code-care/<branch>/state, inside .git, so it never
reaches a commit and every worktree of the clone sees it. It guards against forgetting
a step, not against someone writing a stamp by hand.

The gate does nothing in a clone that has not opted in:
  git config --local code-care.gate ask     (or deny)
It never gates the default branch, a deletion, tags, or a dry run.
Apart from the record, it asks before any forced push (--force, -f, --force-with-lease,
--mirror or a +refspec), in any repository and on any branch, except a dry run.
It sees a push behind wrappers (timeout, env, nohup...) and inside bash -c, eval,
cmd /c, pwsh -Command, Invoke-Expression, subshells and groups.
When it cannot check a push it asks, and never refuses: a folder it cannot tell (a
variable, one that does not exist), git that cannot be run, input it cannot read, or
an error of its own.
Standard library only.
"""

import datetime
import json
import os
import re
import shlex
import subprocess
import sys

STATE_FILE = "state"
UNSAFE = re.compile(r'[<>:"|?*\\]')


# ---------------------------------------------------------------- git helpers

def git(repo, *args):
    """Run git in repo; return (exit code, stripped stdout)."""
    try:
        done = subprocess.run(
            ["git", "-C", repo, *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
    except OSError as error:
        raise SystemExit("git cannot be run: %s" % error)
    return done.returncode, done.stdout.strip()


def toplevel(path):
    if not path or not os.path.isdir(path):
        return None
    code, out = git(path, "rev-parse", "--show-toplevel")
    return out if code == 0 and out else None


def repository(folder):
    """What a push in folder would push from, or None when it is not in a repository. A bare
    repository has no top level, and git works in it all the same."""
    return toplevel(folder) or (folder if git(folder, "rev-parse", "--git-dir")[0] == 0 else None)


def common_dir(repo):
    code, out = git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if code != 0 or not out:
        raise SystemExit("not a git repository: " + repo)
    return out


def head(repo):
    code, out = git(repo, "rev-parse", "HEAD")
    if code != 0:
        raise SystemExit("the repository has no commits yet")
    return out


def current_branch(repo):
    code, out = git(repo, "branch", "--show-current")
    return out if code == 0 else ""


def branch_tip(repo, branch):
    code, out = git(repo, "rev-parse", "--verify", "--quiet", "refs/heads/" + branch)
    return out if code == 0 and out else None


def is_ancestor(repo, older, newer):
    code, _ = git(repo, "merge-base", "--is-ancestor", older, newer)
    return code == 0


def commits_between(repo, older, newer):
    code, out = git(repo, "log", "--format=%h %s", older + ".." + newer)
    return out.splitlines() if code == 0 and out else []


def default_branch(repo):
    code, out = git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if code == 0 and "/" in out:
        return out.split("/", 1)[1]
    for name in ("main", "master"):
        if branch_tip(repo, name):
            return name
    return None


def tracked_changes(repo):
    code, out = git(repo, "status", "--porcelain", "--untracked-files=no")
    return out if code == 0 else ""


def short(sha):
    return sha[:7] if sha else "-"


def now():
    return datetime.datetime.now().astimezone().isoformat(timespec="minutes")


# ---------------------------------------------------------------- the record

def record_dir(repo, branch):
    safe = "/".join(UNSAFE.sub("_", part) for part in branch.split("/"))
    return os.path.normpath(os.path.join(common_dir(repo), "code-care", *safe.split("/")))


def read_state(repo, branch):
    """Last line of each kind wins, except fixes, which add up."""
    state = {"kind": "feature", "base": None, "review": None, "fixes": [],
             "cleanup": None, "checks": None}
    path = os.path.join(record_dir(repo, branch), STATE_FILE)
    if not os.path.isfile(path):
        return None
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            parts = line.rstrip("\n").split(" ")
            key = parts[0]
            if key == "kind" and len(parts) > 1:
                state["kind"] = parts[1]
            elif key == "base" and len(parts) > 1:
                state["base"] = parts[1]
            elif key == "review" and len(parts) > 1:
                state["review"] = parts[1]
            elif key == "fix" and len(parts) > 1:
                state["fixes"].append({"sha": parts[1],
                                       "finding": parts[3] if len(parts) > 3 else "-"})
            elif key == "cleanup" and len(parts) > 2:
                state["cleanup"] = {"start": parts[1], "end": parts[2],
                                    "skipped": " ".join(parts[5:]) if parts[4:5] == ["skipped"] else None}
            elif key == "checks" and len(parts) > 4:
                state["checks"] = {"sha": parts[1], "result": parts[3],
                                   "exit": parts[4], "command": " ".join(parts[5:])}
    return state


def append(repo, branch, line):
    folder = record_dir(repo, branch)
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, STATE_FILE), "a", encoding="utf-8", newline="\n") as handle:
        handle.write(line + "\n")


def evaluate(repo, branch, tip):
    """Everything a push of this tip would be told. Empty means complete."""
    state = read_state(repo, branch)
    if state is None:
        return ["no review, cleanup or checks recorded for this branch"]
    problems = []
    kind = state["kind"]
    review, cleanup, checks = state["review"], state["cleanup"], state["checks"]

    if not review:
        problems.append("review: not recorded")
    elif not is_ancestor(repo, review, tip):
        problems.append("review: recorded at %s, which is no longer part of the branch" % short(review))
        review = None
    if not cleanup:
        problems.append("cleanup: not recorded")
    elif not is_ancestor(repo, cleanup["end"], tip):
        problems.append("cleanup: recorded up to %s, which is no longer part of the branch" % short(cleanup["end"]))
        cleanup = None

    if review and cleanup:
        if kind == "cleanup":
            if not is_ancestor(repo, cleanup["end"], review):
                problems.append("review at %s ran before the cleanup ended at %s"
                                % (short(review), short(cleanup["end"])))
        elif not cleanup["skipped"] and not is_ancestor(repo, review, cleanup["start"]):
            problems.append("cleanup started at %s, before the review at %s: it has not seen the fixes"
                            % (short(cleanup["start"]), short(review)))

    covered = review if kind == "cleanup" else (cleanup["end"] if cleanup else None)
    if covered and covered != tip:
        later = commits_between(repo, covered, tip)
        if later:
            what = "review" if kind == "cleanup" else "cleanup"
            listed = "; ".join(later[:3]) + ("; ..." if len(later) > 3 else "")
            problems.append("%d commit(s) after the %s: %s" % (len(later), what, listed))

    if not checks:
        problems.append("checks: not recorded")
    elif checks["sha"] != tip:
        problems.append("checks: last run at %s, not at the tip %s" % (short(checks["sha"]), short(tip)))
    elif checks["result"] != "pass":
        problems.append("checks: failed at the tip (exit %s)" % checks["exit"])
    return problems


# ---------------------------------------------------------------- stamp

def stamp(args):
    repo = toplevel(os.getcwd())
    if not repo:
        raise SystemExit("run it inside a git repository")
    branch = current_branch(repo)
    if not branch:
        raise SystemExit("not on a branch (detached HEAD): nothing to record")
    if not args:
        raise SystemExit("stamp what? start, review, fix, cleanup or checks")
    step, rest = args[0], args[1:]
    sha = head(repo)

    def option(name):
        if name in rest:
            at = rest.index(name)
            if at + 1 < len(rest):
                return rest[at + 1]
            raise SystemExit(name + " needs a value")
        return None

    if step == "start":
        kind = option("--kind") or "feature"
        if kind not in ("feature", "cleanup"):
            raise SystemExit("--kind is feature or cleanup")
        append(repo, branch, "kind " + kind)
        base = option("--base")
        if base:
            append(repo, branch, "base " + base)
        print("recorded: %s is a %s branch%s" % (branch, kind, " on " + base if base else ""))
    elif step == "review":
        append(repo, branch, "review %s %s" % (sha, now()))
        print("recorded: review of %s at %s" % (branch, short(sha)))
    elif step == "fix":
        finding = option("--finding") or "-"
        append(repo, branch, "fix %s %s %s" % (sha, now(), finding))
        print("recorded: fix at %s (finding %s)" % (short(sha), finding))
    elif step == "cleanup":
        skipped = option("--skipped")
        start = option("--start")
        if skipped:
            append(repo, branch, "cleanup %s %s %s skipped %s" % (sha, sha, now(), skipped))
            print("recorded: cleanup skipped at %s (%s)" % (short(sha), skipped))
        elif start:
            code, full = git(repo, "rev-parse", "--verify", "--quiet", start + "^{commit}")
            if code != 0 or not full:
                raise SystemExit("unknown commit: " + start)
            if not is_ancestor(repo, full, sha):
                raise SystemExit("%s is not an ancestor of HEAD" % start)
            append(repo, branch, "cleanup %s %s %s" % (full, sha, now()))
            print("recorded: cleanup %s..%s" % (short(full), short(sha)))
        else:
            raise SystemExit('stamp cleanup needs --start <sha> or --skipped "<reason>"')
    elif step == "checks":
        if len(rest) != 1:
            raise SystemExit('stamp checks takes the command as one quoted string')
        if tracked_changes(repo):
            raise SystemExit("tracked files have uncommitted changes: the checks would not be checking HEAD")
        command = rest[0]
        folder = record_dir(repo, branch)
        os.makedirs(folder, exist_ok=True)
        log_path = os.path.join(folder, "checks.log")
        with open(log_path, "w", encoding="utf-8", errors="replace") as log:
            code = subprocess.run(command, shell=True, cwd=repo, stdout=log,
                                  stderr=subprocess.STDOUT).returncode
        if head(repo) != sha:
            raise SystemExit("HEAD moved while the checks ran: nothing recorded")
        result = "pass" if code == 0 else "fail"
        append(repo, branch, "checks %s %s %s %d %s" % (sha, now(), result, code, command))
        with open(log_path, encoding="utf-8", errors="replace") as log:
            tail = log.read().splitlines()[-15:]
        print("\n".join(tail))
        print("recorded: checks %s at %s (exit %d); full output in %s" % (result, short(sha), code, log_path))
        sys.exit(code)
    else:
        raise SystemExit("unknown step: " + step)


# ---------------------------------------------------------------- status and dir

def status(args):
    repo = toplevel(os.getcwd())
    if not repo:
        raise SystemExit("run it inside a git repository")
    branch = args[0] if args else current_branch(repo)
    if not branch:
        raise SystemExit("not on a branch: name one")
    tip = branch_tip(repo, branch)
    if not tip:
        raise SystemExit("no local branch named " + branch)
    state = read_state(repo, branch)
    print("branch %s, tip %s" % (branch, short(tip)))
    if state:
        print("  kind:    %s%s" % (state["kind"], ", base " + state["base"] if state["base"] else ""))
        print("  review:  %s" % short(state["review"]))
        if state["fixes"]:
            print("  fixes:   %s" % ", ".join("%s (finding %s)" % (short(f["sha"]), f["finding"])
                                            for f in state["fixes"]))
        cleanup = state["cleanup"]
        if cleanup:
            print("  cleanup: %s" % ("skipped at %s (%s)" % (short(cleanup["end"]), cleanup["skipped"])
                                    if cleanup["skipped"] else
                                    "%s..%s" % (short(cleanup["start"]), short(cleanup["end"]))))
        else:
            print("  cleanup: -")
        checks = state["checks"]
        print("  checks:  %s" % ("%s at %s (%s)" % (checks["result"], short(checks["sha"]), checks["command"])
                                if checks else "-"))
    # Say what the gate would do with a push of this branch, by the same rules gate() applies.
    if branch == default_branch(repo):
        print("  push:    not gated (default branch)")
        return
    problems = evaluate(repo, branch, tip)
    _, mode = git(repo, "config", "--get", "code-care.gate")
    if mode not in ("ask", "deny"):
        print("  push:    not gated (code-care.gate is off in this clone); record "
              + ("complete" if not problems else "missing: " + "; ".join(problems)))
        return
    verb = "would refuse: " if mode == "deny" else "would ask: "
    print("  push:    " + ("complete" if not problems else verb + "; ".join(problems)))


def show_dir(args):
    repo = toplevel(os.getcwd())
    if not repo:
        raise SystemExit("run it inside a git repository")
    branch = args[0] if args else current_branch(repo)
    if not branch:
        raise SystemExit("not on a branch: name one")
    print(record_dir(repo, branch))


# ---------------------------------------------------------------- gate

SEPARATORS = re.compile(r"&&|\|\||[;|\n&]")
GLOBAL_WITH_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--config-env"}
PUSH_WITH_VALUE = {"--repo", "-o", "--push-option", "--receive-pack", "--exec"}
FORCING = {"--force", "-f", "--force-with-lease", "--mirror"}
PUSH_DIR = {"pushd", "push-location"}
POP_DIR = {"popd", "pop-location"}
CHANGE_DIR = {"cd", "chdir", "set-location", "sl"} | PUSH_DIR
CHANGE_DIR_WITH_VALUE = {"-stackname", "-erroraction", "-ea", "-warningaction", "-wa"}
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
REDIRECTION = re.compile(r"^(\d+|&|\*)?(>>?|<)")
REDIRECTION_ALONE = re.compile(r"^(\d+|&|\*)?(>>?|<)$")
SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
SHELL_WITH_VALUE = {"-o", "+o", "-O", "+O", "--rcfile", "--init-file"}
POWERSHELLS = {"pwsh", "powershell"}
POWERSHELL_WITH_VALUE = {"-executionpolicy", "-ex", "-ep", "-version", "-v", "-inputformat", "-inf",
                         "-outputformat", "-of", "-o", "-settingsfile", "-configurationname",
                         "-custompipename", "-windowstyle", "-w", "-psconsolefile"}

# Commands that run the rest of their arguments as a command, with the options of each
# that take a separate value. Claude Code strips most of them before it matches a
# permission rule or a hook's `if`; env is the one it does not.
WRAPPERS = {
    "timeout": {"-s", "--signal", "-k", "--kill-after"},
    "env": {"-u", "--unset", "-C", "--chdir", "-S", "--split-string"},
    "nohup": set(),
    "time": {"-f", "--format", "-o", "--output"},
    "nice": {"-n", "--adjustment"},
    "stdbuf": {"-i", "-o", "-e", "--input", "--output", "--error"},
    "command": set(),
    "builtin": set(),
    "noglob": set(),
    "exec": {"-a"},
    "xargs": {"-a", "--arg-file", "-d", "--delimiter", "-E", "-I", "-L", "-n", "--max-args",
              "-P", "--max-procs", "-s", "--max-chars"},
}


def program(token):
    """The program a token names: no folder, lower case, no .exe."""
    name = os.path.basename(token).lower()
    return name[:-4] if name.endswith(".exe") else name


def split_commands(command, powershell):
    """Cut a command line into simple commands at ; | & && || and line breaks outside quotes.

    A ( or ) outside quotes comes back as an item of its own, so a cd inside a subshell
    can be undone after it. A { that opens a block and its }, and a backtick in Bash, cut
    too. With unbalanced quotes it cuts at every separator, quoted or not.
    """
    escape = "`" if powershell else "\\"
    items, current, braces, quote, i = [], [], [], None, 0

    def cut(marker=None):
        items.append("".join(current))
        current.clear()
        if marker:
            items.append(marker)

    while i < len(command):
        ch = command[i]
        nxt = command[i + 1] if i + 1 < len(command) else ""
        prev = command[i - 1] if i else ""
        if ch == escape and quote != "'" and nxt:
            current.append(ch + nxt)
            i += 2
            continue
        if quote:
            current.append(ch)
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
            current.append(ch)
        elif ch == "&" and (prev in ("<", ">") or nxt == ">"):
            current.append(ch)                      # a redirection such as 2>&1 or &>log
        elif ch in ";|&\n":
            cut()
        elif ch in "()":
            cut(ch)
        elif ch == "`" and not powershell:
            cut()
        elif ch == "{":
            opens = not prev or prev.isspace() or prev in ";|&("
            braces.append(opens)
            if opens:
                cut()
            else:
                current.append(ch)                  # ${VAR}, @{...}, HEAD@{1}
        elif ch == "}" and braces and braces[-1]:
            braces.pop()
            cut()
        elif ch == "}":
            if braces:
                braces.pop()
            current.append(ch)
        else:
            current.append(ch)
        i += 1
    if quote:
        return SEPARATORS.split(command)
    cut()
    return [item for item in items if item in ("(", ")") or item.strip()]


def without_redirections(tokens):
    kept, skip = [], False
    for token in tokens:
        if skip:
            skip = False
        elif REDIRECTION_ALONE.match(token):
            skip = True                             # > file: the target is the next token
        elif not REDIRECTION.match(token):
            kept.append(token)
    return kept


def unwrap(tokens, folder):
    """Drop what comes before the command that runs: assignments, PowerShell's & and
    wrappers such as timeout or env, with their options. Returns the tokens left and the
    folder the command runs in (env -C changes it); no tokens when nothing runs."""
    while tokens:
        if tokens[0] == "&" or ASSIGNMENT.match(tokens[0]):
            tokens = tokens[1:]
            continue
        name = program(tokens[0])
        if name not in WRAPPERS:
            break
        with_value, split, i = WRAPPERS[name], None, 1
        while i < len(tokens) and tokens[i].startswith("-"):
            option = tokens[i]
            if option == "--":
                i += 1
                break
            if name == "command" and not option.startswith("--") and ("v" in option or "V" in option):
                return [], folder                   # command -v looks a program up, it runs nothing
            key, has_value, value = option.partition("=")
            if key in with_value and not has_value:
                value = tokens[i + 1] if i + 1 < len(tokens) else ""
                i += 2
            elif name == "env" and option[:2] in ("-C", "-S") and len(option) > 2:
                key, value = option[:2], option[2:]
                i += 1
            else:
                i += 1
            if name == "env" and key in ("-C", "--chdir") and value:
                folder = moved(folder, value)
            if name == "env" and key in ("-S", "--split-string"):
                split = value
        if name == "timeout" and i < len(tokens):
            i += 1                                  # the duration
        while name == "env" and i < len(tokens) and ASSIGNMENT.match(tokens[i]):
            i += 1
        tokens = (tokens_of(split, False) if split else []) + tokens[i:]
    return tokens, folder


def joined(tokens):
    """Arguments that a shell runs as one command line, put back together."""
    if len(tokens) == 1:
        return tokens[0]
    return " ".join('"%s"' % t if any(c.isspace() for c in t) else t for t in tokens)


def inner_command(tokens):
    """The command line that a shell, eval, cmd or Invoke-Expression is given to run, as
    (command line, whether it is PowerShell, folder to run it in or None); None otherwise."""
    name, rest = program(tokens[0]), tokens[1:]
    if name in SHELLS:
        i = 0
        while i < len(rest) and rest[i][:1] in ("-", "+"):
            option = rest[i]
            if option in SHELL_WITH_VALUE:
                i += 2
                continue
            if not option.startswith("--") and "c" in option[1:]:
                return (rest[i + 1], False, None) if i + 1 < len(rest) else None
            i += 1
        return None
    if name == "eval" and rest:
        return joined(rest), False, None
    if name == "cmd":
        for i, option in enumerate(rest):
            if option.lower() in ("/c", "/k", "//c", "//k"):
                return (joined(rest[i + 1:]), True, None) if rest[i + 1:] else None
        return None
    if name in POWERSHELLS:
        workdir, i = None, 0
        while i < len(rest):
            option = rest[i].lower()
            if option == "-c" or (len(option) >= 4 and "-command".startswith(option)):
                return (joined(rest[i + 1:]), True, workdir) if rest[i + 1:] else None
            if option in ("-file", "-f"):
                return None
            if option in ("-workingdirectory", "-wd"):
                workdir = rest[i + 1] if i + 1 < len(rest) else None
                i += 2
            elif option in POWERSHELL_WITH_VALUE:
                i += 2
            elif option.startswith("-"):
                i += 1
            else:       # Windows PowerShell runs a bare argument as a command; pwsh, as a file
                return (joined(rest[i:]), True, workdir) if name == "powershell" else None
        return None
    if name in ("invoke-expression", "iex"):
        rest = [t for t in rest if t.lower() not in ("-command", "-c")]
        return (joined(rest), True, None) if rest else None
    return None


def tokens_of(segment, powershell):
    try:
        if powershell:
            return [t[1:-1] if len(t) > 1 and t[0] == t[-1] and t[0] in "'\"" else t
                    for t in shlex.split(segment, posix=False)]
        return shlex.split(segment, posix=True)
    except ValueError:
        return segment.split()


def native(path):
    """Git Bash writes C:\\x as /c/x; Python on Windows needs the drive back."""
    if os.name == "nt":
        match = re.match(r"^/([a-zA-Z])(/.*)?$", path)
        if match:
            return match.group(1).upper() + ":" + (match.group(2) or "/")
    return path


class Unknown:
    """A folder the gate cannot tell, with the text that named it in the command."""

    def __init__(self, target):
        self.target = target


def moved(folder, target):
    """Where a change from folder to target ends, or Unknown. An unknown folder stays so
    until an absolute path."""
    if not target:
        return folder
    # "-" is the folder before this one. "$X/.." has to stop here: Windows drops both
    # parts without looking, and would find a folder that is not the one meant.
    if target in ("-", "+") or "$" in target or "`" in target:
        return Unknown(target)
    path = native(os.path.expanduser(target))
    if not os.path.isabs(path):
        if isinstance(folder, Unknown):
            return folder
        path = os.path.join(folder, path)
    return path if os.path.isdir(path) else Unknown(target)


def change_dir_target(args):
    """The folder that cd, Set-Location or Push-Location is given, or None."""
    i = 0
    while i < len(args):
        if args[i].lower() in CHANGE_DIR_WITH_VALUE:
            i += 2
        elif args[i].lower() == "/d" and i + 1 < len(args):     # cmd's cd /d
            i += 1
        elif args[i].startswith("-") and args[i] != "-":
            i += 1                                              # -Path, -P, --
        else:
            return args[i]
    return None


def find_pushes(command, cwd, powershell, depth=0):
    """Each `git push` in the command, with the folder it runs in (or Unknown) and its arguments."""
    pushes, saved, stack = [], [], []
    folder = cwd
    segments, dangling = split_commands(command, powershell), None
    for at, segment in enumerate(segments):
        if segment == "(":
            saved.append((folder, list(stack)))
            continue
        if segment == ")":
            folder, stack = saved.pop() if saved else (folder, stack)
            continue
        if dangling == len(saved):                  # what follows the ) of git -C $(...)
            segment, dangling = "git -C '$(...)'" + segment, None
        tokens = without_redirections(tokens_of(segment.strip(), powershell))
        tokens, here = unwrap(tokens, folder)
        if not tokens:
            continue
        first = program(tokens[0])
        if first in CHANGE_DIR:
            if first in PUSH_DIR:
                stack.append(folder)
            target = change_dir_target(tokens[1:])
            if (target or "$").endswith("$") and segments[at + 1:at + 2] == ["("]:
                folder = Unknown(segment.strip() + "(...)")     # cd $(...), Set-Location (...)
            elif target is not None:
                folder = moved(folder, target)
            continue
        if first in POP_DIR:
            folder = stack.pop() if stack and len(tokens) == 1 else Unknown(segment.strip())
            continue
        inner = inner_command(tokens)
        if inner:
            line, inner_powershell, workdir = inner
            if depth < 5:
                pushes += find_pushes(line, moved(here, workdir) if workdir else here,
                                      inner_powershell, depth + 1)
            continue
        if first != "git":
            continue
        i = 1
        while i < len(tokens) and tokens[i].startswith("-"):
            flag = tokens[i]
            if flag == "-C" and i + 1 < len(tokens):
                here = moved(here, tokens[i + 1])
                i += 2
            elif flag in GLOBAL_WITH_VALUE:
                i += 2
            else:
                i += 1
        if i < len(tokens) and tokens[i] == "push":
            pushes.append((here, tokens[i + 1:]))
        elif i >= len(tokens) and "-C" in tokens[-2:] and segments[at + 1:at + 2] == ["("]:
            dangling = len(saved)
    return pushes


def push_args(args):
    """The flags and positional arguments of a `git push`. Short flags can come bundled
    (-uf); -o takes the rest of its word as its value."""
    flags, positionals, i = set(), [], 0
    while i < len(args):
        arg = args[i]
        if arg in PUSH_WITH_VALUE:
            i += 2
            continue
        if arg.startswith("--"):
            flags.add(arg.split("=", 1)[0])
        elif arg.startswith("-"):
            for letter in arg[1:]:
                if letter == "o":
                    break
                flags.add("-" + letter)
        else:
            positionals.append(arg)
        i += 1
    return flags, positionals


def forcing(args):
    """What makes this push a forced one; nothing if it is not forced or is a dry run."""
    flags, positionals = push_args(args)
    if flags & {"--dry-run", "-n"}:
        return []
    return sorted(flags & FORCING) + [spec for spec in positionals[1:] if spec.startswith("+")]


def pushes_no_branch(args):
    """Whether this is a dry run, a deletion or a push of tags, whatever the repository."""
    flags, positionals = push_args(args)
    if flags & {"--dry-run", "-n", "--delete", "-d"}:
        return True
    if flags & {"--all", "--branches", "--mirror"}:
        return False
    refspecs = positionals[1:]
    return all(spec.startswith(":") for spec in refspecs) if refspecs else "--tags" in flags


def forced_push(repo, args):
    """What a forced push would overwrite, or None if the push is not forced or is a dry run."""
    flags, positionals = push_args(args)
    reasons = forcing(args)
    if not reasons:
        return None
    if "--mirror" in flags:
        target = "every ref"
    elif flags & {"--all", "--branches"}:
        target = "every branch"
    else:
        target = ", ".join(spec.lstrip("+") for spec in positionals[1:]) or current_branch(repo) or "HEAD"
    return ("forced push of %s in %s (%s): it can overwrite commits on the remote"
            % (target, os.path.basename(repo), ", ".join(reasons)))


def pushed_branches(repo, args):
    if pushes_no_branch(args):
        return []
    flags, positionals = push_args(args)
    if flags & {"--all", "--branches", "--mirror"}:
        code, out = git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads")
        return out.splitlines() if code == 0 else []
    refspecs = positionals[1:]
    current = current_branch(repo)
    if not refspecs:
        return [current] if current else []
    branches = []
    for spec in refspecs:
        source = spec.lstrip("+").split(":", 1)[0]
        if not source:
            continue
        if source == "HEAD":
            source = current
        if source.startswith("refs/heads/"):
            source = source[len("refs/heads/"):]
        if source and branch_tip(repo, source):
            branches.append(source)
    return branches


ADVICE = {
    "incomplete": "Record the missing steps with code_care_gate.py stamp, or push anyway if that is meant.",
    "forced": "Force only if replacing what the remote holds is meant.",
    "unknown": "Allow it if the push is meant; with the folder written out in full it can be checked.",
    "failed": "Allow it if the push is meant.",
}


def failure(error):
    kind = "" if isinstance(error, SystemExit) else type(error).__name__ + ": "
    return "the check failed (%s%s)" % (kind, error)


def check_push(folder, args):
    """What to say about one push, and why: keys of ADVICE, and "refuse" when the record is
    incomplete in a clone on deny."""
    force = forcing(args)
    if not force and pushes_no_branch(args):
        return [], set()
    why = {"forced"} if force else set()
    if isinstance(folder, Unknown):
        what = "forced push (%s)" % ", ".join(force) if force else "push"
        return ["cannot tell which folder %s is, so this %s was not checked" % (folder.target, what)], why | {"unknown"}
    repo = repository(folder)
    if not repo:
        return [], set()                            # git push fails there on its own
    findings = [forced_push(repo, args)] if force else []
    _, mode = git(repo, "config", "--get", "code-care.gate")
    if mode not in ("ask", "deny"):
        return findings, why
    default = default_branch(repo)
    for branch in pushed_branches(repo, args):
        if branch == default:
            continue
        tip = branch_tip(repo, branch)
        try:
            problems = evaluate(repo, branch, tip) if tip else []
            if problems:
                why |= {"incomplete", "refuse"} if mode == "deny" else {"incomplete"}
        except (Exception, SystemExit) as error:    # ask, and keep what the other pushes found
            problems = [failure(error)]
            why.add("failed")
        if problems:
            findings.append("%s (%s): %s" % (branch, os.path.basename(repo), "; ".join(problems)))
    return findings, why


def answer(decision, reason):
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": decision,
        "permissionDecisionReason": "code-care gate. " + reason,
    }}))


def gate():
    data = json.loads(sys.stdin.buffer.read())      # bytes: JSON is UTF-8, whatever the locale
    tool = data.get("tool_name", "")
    if tool not in ("Bash", "PowerShell"):
        return
    command = (data.get("tool_input") or {}).get("command", "") or ""
    if "push" not in command:
        return
    cwd = native(data.get("cwd") or os.getcwd())
    findings, why = [], set()
    for folder, args in find_pushes(command, cwd if os.path.isdir(cwd) else Unknown(cwd),
                                    tool == "PowerShell"):
        found, reasons = check_push(folder, args)
        findings += found
        why |= reasons
    if findings:
        advice = [text for key, text in ADVICE.items() if key in why]
        answer("deny" if "refuse" in why else "ask", " | ".join(findings) + ". " + " ".join(advice))


def main(argv):
    if not argv:
        print(__doc__)
        return 2
    command, rest = argv[0], argv[1:]
    if command == "gate":
        # Any other exit code than 0 lets the push through without a word, so a gate that
        # fails has to ask. It only runs for commands that hold "push".
        try:
            gate()
        except (Exception, SystemExit) as error:
            answer("ask", failure(error) + ", so this command was not checked. Allow it if it is meant.")
        return 0
    if command == "stamp":
        stamp(rest)
        return 0
    if command == "status":
        status(rest)
        return 0
    if command == "dir":
        show_dir(rest)
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
