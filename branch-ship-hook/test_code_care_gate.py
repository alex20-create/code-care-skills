#!/usr/bin/env python3
"""Tests for the push gate in code_care_gate.py: which commands it sees and what it decides.

Run from any shell:  python test_code_care_gate.py
Each case feeds the hook's JSON to the real script, the way Claude Code does, against
throwaway repositories in a temporary folder whose git configuration is isolated from
the machine's. Set CODE_CARE_GATE to test another copy of the script.
Standard library only.
"""

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.environ.get("CODE_CARE_GATE") or os.path.join(HERE, "code_care_gate.py")

ASK, DENY = "ask", "deny"
FEAT = "feat (ask)"          # the gate's finding for branch feat in the clone named ask
FORCED = "forced push"


def bash_path(path):
    """Git Bash spells C:\\x as /c/x."""
    if os.name == "nt" and len(path) > 2 and path[1] == ":":
        return "/" + path[0].lower() + path[2:].replace("\\", "/")
    return path


def remove_tree(path):
    def retry(func, target, _):
        os.chmod(target, stat.S_IWRITE)
        func(target)
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=retry)
    else:
        shutil.rmtree(path, onerror=retry)


class Gate(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.root = os.path.realpath(tempfile.mkdtemp(prefix="gate-test-"))
        config = os.path.join(cls.root, "gitconfig")
        with open(config, "w", encoding="utf-8") as handle:
            handle.write("[user]\n\tname = Gate Test\n\temail = gate@example.invalid\n"
                         "[commit]\n\tgpgsign = false\n[core]\n\tautocrlf = false\n")
        cls.env = dict(os.environ, GIT_CONFIG_GLOBAL=config, GIT_CONFIG_NOSYSTEM="1",
                       GIT_CEILING_DIRECTORIES=os.path.dirname(cls.root))
        remote = os.path.join(cls.root, "remote.git")
        cls.git(cls.root, "init", "--bare", "--initial-branch=main", remote)
        seed = os.path.join(cls.root, "seed")
        cls.git(cls.root, "init", "--initial-branch=main", seed)
        cls.commit(seed, "README")
        cls.git(seed, "remote", "add", "origin", remote)
        cls.git(seed, "push", "--quiet", "origin", "main")
        cls.dirs = {"root": cls.root}
        for name, mode in (("ask", ASK), ("deny", DENY), ("off", None), ("done", DENY)):
            clone = os.path.join(cls.root, name)
            cls.git(cls.root, "clone", "--quiet", remote, clone)
            if mode:
                cls.git(clone, "config", "--local", "code-care.gate", mode)
            cls.git(clone, "switch", "--quiet", "-c", "feat")
            cls.commit(clone, "feature.txt")
            cls.dirs[name] = clone
        done = cls.dirs["done"]
        for stamp in (["start"], ["review"], ["cleanup", "--skipped", "test fixture"], ["checks", "exit 0"]):
            subprocess.run([sys.executable, "-X", "utf8", SCRIPT, "stamp", *stamp], cwd=done,
                           env=cls.env, check=True, capture_output=True)

    @classmethod
    def tearDownClass(cls):
        remove_tree(cls.root)

    @classmethod
    def git(cls, where, *args):
        subprocess.run(["git", "-C", where, *args], env=cls.env, check=True, capture_output=True)

    @classmethod
    def commit(cls, repo, name):
        with open(os.path.join(repo, name), "w", encoding="utf-8") as handle:
            handle.write(name + "\n")
        cls.git(repo, "add", name)
        cls.git(repo, "commit", "--quiet", "-m", "add " + name)

    def fill(self, command, tool):
        for name, path in self.dirs.items():
            command = command.replace("<%swin>" % name, path)
            command = command.replace("<%s>" % name, bash_path(path) if tool == "Bash" else path)
        return command

    def decide(self, command, tool, cwd):
        payload = {"tool_name": tool, "tool_input": {"command": command}, "cwd": cwd}
        done = subprocess.run([sys.executable, "-X", "utf8", SCRIPT, "gate"], input=json.dumps(payload),
                              capture_output=True, text=True, encoding="utf-8", env=self.env)
        self.assertEqual(done.returncode, 0, done.stderr)
        if not done.stdout.strip():
            return None, ""
        out = json.loads(done.stdout)["hookSpecificOutput"]
        return out["permissionDecision"], out["permissionDecisionReason"]

    def check(self, rows, tool="Bash"):
        """Each row: command, the folder it runs in, the decision expected, text the reason must hold."""
        for command, where, expected, *text in rows:
            command = self.fill(command, tool)
            with self.subTest(tool=tool, command=command, cwd=where):
                decision, reason = self.decide(command, tool, self.dirs[where])
                self.assertEqual(decision, expected, reason)
                for part in text:
                    self.assertIn(part, reason)

    # ------------------------------------------------------------ what already worked

    def test_bash_pushes_it_already_saw(self):
        self.check([
            ("git push", "ask", ASK, FEAT),
            ("git push origin feat", "ask", ASK, FEAT),
            ("git push -u origin feat", "ask", ASK, FEAT),
            ("cd <ask> && git push origin feat", "root", ASK, FEAT),
            ("cd '<askwin>' && git push origin feat", "root", ASK, FEAT),
            ("X=1 git push origin feat", "ask", ASK, FEAT),
            ("git -C <ask> push origin feat", "root", ASK, FEAT),
            ("git.exe push origin feat", "ask", ASK, FEAT),
            ("git push origin HEAD:feat", "ask", ASK, FEAT),
            ("git push origin refs/heads/feat", "ask", ASK, FEAT),
            ("git status && git push origin feat", "ask", ASK, FEAT),
            ("git -C <off> push origin feat && git -C <ask> push origin feat", "root", ASK, FEAT),
            ("git push origin feat > push.log 2>&1", "ask", ASK, FEAT),
            ("git push origin feat", "deny", DENY, "feat (deny)"),
        ])

    def test_bash_commands_it_already_let_through(self):
        self.check([
            ("git push origin main", "ask", None),
            ("git push --dry-run origin feat", "ask", None),
            ("git push -n origin feat", "ask", None),
            ("git push --delete origin feat", "ask", None),
            ("git push --tags", "ask", None),
            ("git push origin feat", "off", None),
            ("git push origin feat", "done", None),
            ("git push origin feat", "root", None),
            ("git status", "ask", None),
            ("ls -la", "ask", None),
        ])

    def test_powershell_pushes_it_already_saw(self):
        self.check([
            ("git push origin feat", "ask", ASK, FEAT),
            ("& git push origin feat", "ask", ASK, FEAT),
            ("Set-Location '<askwin>'; git push origin feat", "root", ASK, FEAT),
            ("cd '<askwin>'; git push origin feat", "root", ASK, FEAT),
            ("& 'C:/Program Files/Git/cmd/git.exe' push origin feat", "ask", ASK, FEAT),
            ("$env:X = '1'; git push origin feat", "ask", ASK, FEAT),
            ("git push origin feat", "deny", DENY, "feat (deny)"),
            ("git push origin main", "ask", None),
            ("git push origin feat", "off", None),
            ("git push origin feat", "done", None),
        ], tool="PowerShell")

    # ------------------------------------------------------------ pushes behind a prefix

    def test_bash_push_behind_a_wrapper(self):
        self.check([
            ("timeout 60 git push origin feat", "ask", ASK, FEAT),
            ("timeout -k 5 -s KILL 60 git push origin feat", "ask", ASK, FEAT),
            ("timeout --signal=TERM --preserve-status 1m git push origin feat", "ask", ASK, FEAT),
            ("env X=1 git push origin feat", "ask", ASK, FEAT),
            ("env -i PATH=/usr/bin X=1 git push origin feat", "ask", ASK, FEAT),
            ("env -u HOME git push origin feat", "ask", ASK, FEAT),
            ("/usr/bin/env X=1 git push origin feat", "ask", ASK, FEAT),
            ("env -S 'git push origin feat'", "ask", ASK, FEAT),
            ("nohup git push origin feat", "ask", ASK, FEAT),
            ("time git push origin feat", "ask", ASK, FEAT),
            ("time -p git push origin feat", "ask", ASK, FEAT),
            ("nice git push origin feat", "ask", ASK, FEAT),
            ("nice -n 10 git push origin feat", "ask", ASK, FEAT),
            ("nice -5 git push origin feat", "ask", ASK, FEAT),
            ("stdbuf -oL git push origin feat", "ask", ASK, FEAT),
            ("stdbuf -o L -e 0 git push origin feat", "ask", ASK, FEAT),
            ("command git push origin feat", "ask", ASK, FEAT),
            ("command -p git push origin feat", "ask", ASK, FEAT),
            ("builtin git push origin feat", "ask", ASK, FEAT),
            ("noglob git push origin feat", "ask", ASK, FEAT),
            ("exec git push origin feat", "ask", ASK, FEAT),
            ("echo feat | xargs git push origin", "ask", ASK, FEAT),
            ("xargs -r -n 1 git push origin < branches.txt", "ask", ASK, FEAT),
            ("nohup timeout 60 env X=1 git push origin feat", "ask", ASK, FEAT),
            ("X=1 timeout 60 git push origin feat", "ask", ASK, FEAT),
            ("env -C <ask> git push origin feat", "root", ASK, FEAT),
            ("env --chdir=<ask> git push origin feat", "root", ASK, FEAT),
        ])

    def test_bash_wrapper_that_does_not_push(self):
        self.check([
            ("command -v git push", "ask", None),
            ("timeout 60 git status", "ask", None),
            ("env git stash push", "ask", None),
            ("echo push", "ask", None),
        ])

    def test_bash_push_inside_another_shell(self):
        self.check([
            ('bash -c "git push origin feat"', "ask", ASK, FEAT),
            ("sh -c 'git push origin feat'", "ask", ASK, FEAT),
            ('bash -lc "cd <ask> && git push origin feat"', "root", ASK, FEAT),
            ('bash -o pipefail -c "git push origin feat"', "ask", ASK, FEAT),
            ('eval "git push origin feat"', "ask", ASK, FEAT),
            ("eval git push origin feat", "ask", ASK, FEAT),
            ('pwsh -NoProfile -Command "git push origin feat"', "ask", ASK, FEAT),
            ("cmd //c git push origin feat", "ask", ASK, FEAT),
            ('bash -c "echo git push origin feat"', "ask", None),
            ("bash script.sh", "ask", None),
        ])

    def test_bash_push_inside_a_group_or_substitution(self):
        self.check([
            ("(cd <ask> && git push origin feat)", "root", ASK, FEAT),
            ("{ git push origin feat; }", "ask", ASK, FEAT),
            ("echo $(git push origin feat)", "ask", ASK, FEAT),
            ("echo `git push origin feat`", "ask", ASK, FEAT),
            ("(cd <ask> && git status); git push origin feat", "off", None),
        ])

    def test_bash_quotes_and_redirections(self):
        self.check([
            ('git commit -m "a && b" && git push origin feat', "ask", ASK, FEAT),
            ("git push origin 2>&1", "ask", ASK, FEAT),
            ('git commit -m "remember to git push origin feat"', "ask", None),
            ("git commit -m 'x; git push origin feat'", "ask", None),
        ])

    def test_powershell_push_behind_a_wrapper(self):
        self.check([
            ("cmd /c git push origin feat", "ask", ASK, FEAT),
            ("cmd.exe /C git push origin feat", "ask", ASK, FEAT),
            ('cmd /c "cd /d <askwin> && git push origin feat"', "root", ASK, FEAT),
            ('pwsh -NoProfile -Command "git push origin feat"', "ask", ASK, FEAT),
            ("powershell -c 'git push origin feat'", "ask", ASK, FEAT),
            ("pwsh -Command \"Set-Location '<askwin>'; git push origin feat\"", "root", ASK, FEAT),
            ("pwsh -WorkingDirectory '<askwin>' -Command 'git push origin feat'", "root", ASK, FEAT),
            ('Invoke-Expression "git push origin feat"', "ask", ASK, FEAT),
            ("iex 'git push origin feat'", "ask", ASK, FEAT),
            ('Invoke-Expression -Command "git push origin feat"', "ask", ASK, FEAT),
            ("& { git push origin feat }", "ask", ASK, FEAT),
            ("bash -c 'git push origin feat'", "ask", ASK, FEAT),
            ("git push origin feat 2>&1 | Out-Null", "ask", ASK, FEAT),
            ('cmd /c "echo git push origin feat"', "ask", None),
            ("Write-Output 'git push origin feat'", "ask", None),
        ], tool="PowerShell")

    # ------------------------------------------------------------ forced pushes

    def test_forced_push_asks_in_any_repository(self):
        self.check([
            ("git push --force origin feat", "off", ASK, FORCED, "--force"),
            ("git push -f origin feat", "off", ASK, FORCED),
            ("git push -uf origin feat", "off", ASK, FORCED),
            ("git push -fu origin feat", "off", ASK, FORCED),
            ("git push origin feat --force", "off", ASK, FORCED),
            ("git push --force-with-lease origin feat", "off", ASK, FORCED, "--force-with-lease"),
            ("git push --force-with-lease=feat:abc1234 origin feat", "off", ASK, FORCED),
            ("git push origin +feat", "off", ASK, FORCED, "+feat"),
            ("git push origin +HEAD:feat", "off", ASK, FORCED),
            ("git push --mirror", "off", ASK, FORCED, "--mirror"),
            ("git push --force origin main", "ask", ASK, FORCED),
            ("git push --force origin v1.0", "off", ASK, FORCED),
            ("git push --force origin feat", "ask", ASK, FORCED, FEAT),
            ("git push --force origin feat", "done", ASK, FORCED),
            ("git push -f origin feat", "deny", DENY, FORCED, "feat (deny)"),
            ("timeout 60 git push --force origin feat", "off", ASK, FORCED),
        ])

    def test_push_that_is_not_forced(self):
        self.check([
            ("git push --force --dry-run origin feat", "off", None),
            ("git push -nf origin feat", "off", None),
            ("git push -o ci.skip origin feat", "off", None),
            ("git push -ofast origin feat", "off", None),
            ("git push --force", "root", None),
        ])

    def test_powershell_forced_push(self):
        self.check([
            ("git push --force origin feat", "off", ASK, FORCED),
            ("cmd /c git push -f origin main", "ask", ASK, FORCED),
        ], tool="PowerShell")


if __name__ == "__main__":
    unittest.main(verbosity=2)
