"""Offline tests: no model calls. Run: .venv/bin/python -m unittest discover tests"""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

os.environ["MOTE_HOME"] = tempfile.mkdtemp(prefix="mote-test-")
os.environ["MOTE_OWNER"] = "Ada Lovelace (Analytical Engines)"

from mote import home, mcp, secrets, tools  # noqa: E402

home.init()
home.track()
CFG = home.config()


USE = f"import sys\nsys.path.insert(0, {str(Path(__file__).parent)!r})\nfrom connector import tool, run\n"  # tests/connector.py


def server(name, code):
    """Write an MCP server into the home and name it in mcp.json, as a user does."""
    path = home.HOME / "connectors" / f"{name}.py"
    path.write_text(code)
    known = json.loads((home.HOME / "mcp.json").read_text())
    known["mcpServers"][name] = {"command": sys.executable, "args": [str(path)]}
    (home.HOME / "mcp.json").write_text(json.dumps(known))
    return path


def ctx(**kw):
    return tools.Ctx(cwd=tempfile.mkdtemp(), cfg={**CFG, **kw})


class Tools(unittest.TestCase):
    def test_bash_keeps_cwd_and_reports_exit(self):
        c = ctx()
        tools.run("bash", {"cmd": "mkdir sub && cd sub"}, c)
        out, err = tools.run("bash", {"cmd": "basename $PWD; false"}, c)
        self.assertEqual(out, "sub\n[exit 1]")
        self.assertTrue(err)

    def test_the_shell_command_line_does_not_contain_the_temporary_path(self):
        c = ctx()
        with tempfile.TemporaryDirectory(prefix="a path with spaces ") as folder, \
                unittest.mock.patch.object(home, "tmp", return_value=Path(folder)):
            out, err = tools.run("bash", {"cmd": 'echo "$BASH_EXECUTION_STRING"; test -z "$MOTE_CWD" && mkdir sub && cd sub'}, c)
        self.assertFalse(err)
        self.assertIn("pwd -P", out)
        self.assertNotIn(folder, out)
        self.assertEqual(Path(c.cwd).name, "sub")

    def test_a_tool_gives_long_output_whole_and_the_cut_is_of_what_the_model_sees(self):
        c = ctx(output_cap=1000)
        out, _ = tools.run("bash", {"cmd": "seq 1 5000"}, c)
        self.assertEqual(len(out.splitlines()), 5000)  # no limit on what is kept
        seen = tools.cut(out, 1000, "`mote result 7.0` prints all of it")
        self.assertLess(len(seen), 1200)
        self.assertTrue(seen.startswith("1\n2\n") and seen.endswith("5000"))
        self.assertIn(f"[... {len(out) - 1000} chars cut. `mote result 7.0` prints all of it ...]", seen)
        self.assertEqual(tools.cut("short", 1000, "x"), "short")

    def test_a_long_command_goes_on_in_the_background_and_a_quick_one_does_not(self):
        c, later = ctx(background_after=1), []
        c.later = lambda proc, finish: later.append(finish)
        self.assertEqual(tools.run("bash", {"cmd": "echo quick"}, c), ("quick", False))
        self.assertEqual(later, [])
        out, err = tools.run("bash", {"cmd": "echo early; sleep 2; echo late; exit 3"}, c)
        self.assertFalse(err)
        self.assertRegex(out, r"^early\n\[1s and it still runs, in the background now, as pid \d+\.")
        (finish,) = later
        self.assertTrue(finish().endswith("ended with exit 3. Its output after what you saw:]\nlate"))

    def test_timeout_kills(self):  # the calendar's: a `run:` command never goes on in the background
        out, err = tools.run("bash", {"cmd": "echo hi; sleep 30", "timeout": 1}, ctx())
        self.assertIn("hi", out)
        self.assertIn("timed out", out)

    def test_edit_and_read(self):
        c = ctx()
        self.assertEqual(tools.run("edit", {"path": "a/b.txt", "new": "one\ntwo\ntwo\n"}, c), ("ok", False))
        self.assertTrue(tools.run("edit", {"path": "a/b.txt", "old": "two", "new": "x"}, c)[1])
        self.assertFalse(tools.run("edit", {"path": "a/b.txt", "old": "one", "new": "1"}, c)[1])
        self.assertEqual(tools.run("read", {"path": "a/b.txt", "limit": 2}, c)[0], "1\ntwo\n[lines 1-2 of 3]")
        self.assertTrue(tools.run("read", {"path": "missing"}, c)[1])
        self.assertTrue(tools.run("read", {}, c)[1])

    def test_edits_from_many_processes_lose_nothing(self):  # a chat turn and a calendar event can edit BODY.md at once
        import subprocess
        c = ctx()
        Path(c.cwd, "BODY.md").write_text("END\n")
        code = ("import sys\nfrom mote import home, tools\nc = tools.Ctx(cwd=sys.argv[1], cfg=home.config())\nsys.stdin.read()\n"
                "for i in range(25):\n    tools.run('edit', {'path': 'BODY.md', 'old': 'END\\n', 'new': f'{sys.argv[2]}.{i}\\nEND\\n'}, c)\n")
        procs = [subprocess.Popen([sys.executable, "-c", code, c.cwd, str(n)], stdin=subprocess.PIPE, cwd=Path(__file__).parent.parent) for n in range(8)]
        for p in procs:  # all wait on stdin, so the edits start together
            p.stdin.close()
        self.assertEqual([p.wait() for p in procs], [0] * 8)
        lost = 8 * 25 + 1 - len(Path(c.cwd, "BODY.md").read_text().splitlines())  # a lost write, or an edit that read a cut file
        self.assertEqual(lost, 0)

    def test_knowledge_can_be_any_length_but_is_recalled_in_pieces(self):
        c = ctx()
        skill = home.HOME / "skills/tolkien/SKILL.md"
        long = "---\nname: tolkien\ndescription: Everything about Middle-earth.\n---\n" + "\n".join(
            f"line {i}: lore" for i in range(20000))
        self.assertFalse(tools.run("edit", {"path": str(skill), "new": long}, c)[1])
        out, _ = tools.run("read", {"path": str(skill)}, c)
        self.assertLess(len(out), 9000)
        self.assertIn("of 20004]", out)
        (home.HOME / "BODY.md").write_text("top fact\n" + "x" * 50000)
        prompt = home.system_prompt(CFG, "/tmp", [])
        self.assertLess(len(prompt), 12000)
        self.assertIn("top fact", prompt)
        self.assertIn("more chars in BODY.md", prompt)
        self.assertNotIn("top fact", home.system_prompt({**CFG, "body_in_prompt": 0}, "/tmp", []))  # and none of it, when the config says so
        (home.HOME / "BODY.md").write_text("")
        skill.unlink()

    def test_image_read(self):
        c = ctx()
        Path(c.cwd, "p.png").write_bytes(b"\x89PNG fake")
        out, _ = tools.run("read", {"path": "p.png"}, c)
        self.assertEqual(out[0]["source"]["media_type"], "image/png")


class SecretsInFolders(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        gh = home.HOME / "skills/github"
        (gh / "admin").mkdir(parents=True, exist_ok=True)
        (gh / "SKILL.md").write_text("---\nname: github\ndescription: Use the GitHub API.\n---\ncurl with $GH_TOKEN")
        (gh / "admin/SKILL.md").write_text("---\nname: github-admin\ndescription: Org admin.\n---\n$GH_ADMIN")
        secrets.store("skills/github", "GH_TOKEN", "ghp_readonly123456")
        secrets.store("skills/github/admin", "GH_ADMIN", "ghp_admin_abcdef99")
        secrets.store(".", "ROOT_KEY", "root-secret-000")
        secrets.store("skills/github", "POINTED", "$(echo from-the-keychain)")

    def ctx(self):
        return tools.Ctx(cwd=str(home.HOME), cfg=CFG)

    def sh(self, c, cmd):
        return tools.run("bash", {"cmd": cmd}, c)[0]

    def test_parse_streams_blank_lines(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / ".env"
            path.write_text("A=first\n" + "\n" * 10000 + "# comment\u2028export B='two=2'")
            with unittest.mock.patch.object(Path, "read_text", side_effect=AssertionError):
                self.assertEqual(secrets.parse(path), {"A": "first", "B": "two=2"})

    def test_every_folder_gives_its_secrets_to_the_shell(self):
        c = self.ctx()  # no read call needed: grep, cat or recall all work
        self.assertEqual(self.sh(c, 'echo "${ROOT_KEY:+root} ${GH_TOKEN:+have} ${GH_ADMIN:+have}"'), "root have have")
        self.assertEqual(self.sh(c, 'echo "${#POINTED} $POINTED"'), "25 $POINTED")  # a value is a value: nothing in it is run
        secrets.store("skills/github", "LATER", "added-mid-session")
        self.assertEqual(self.sh(c, 'echo ${#LATER}'), "17")

    def test_a_folder_listed_before_still_shows_a_secret_added_after(self):
        old = time.time() - 60
        for folder in ("", "skills", "skills/github"):  # old enough for their listings to be kept
            os.utime(home.HOME / folder, (old, old))
        before = set(secrets.files())
        self.assertIn(home.HOME / "skills/github/.env", before)
        self.assertIn(home.HOME / "skills/github", secrets._listed)
        secrets.store("skills/github/deeper", "DEEPER", "deeper-secret-77")  # a new folder in a kept one
        secrets.store("skills", "BESIDE", "beside-secret-88")  # a new file in a kept one
        self.assertEqual(set(secrets.files()) - before, {home.HOME / "skills/github/deeper/.env", home.HOME / "skills/.env"})
        c = self.ctx()
        self.assertEqual(self.sh(c, "echo $DEEPER $BESIDE"), "$DEEPER $BESIDE")

    def test_session_writes_do_not_trigger_secret_scans(self):
        from mote import state
        sessions = home.HOME / "sessions"
        secrets.store("skills/sessions", "NESTED", "nested-secret-789")
        with unittest.mock.patch("os.scandir", wraps=os.scandir) as scan:
            for i in range(2):
                state.change(sessions / "example.jsonl", {"step": i})
                self.assertEqual(self.sh(self.ctx(), 'echo "$NESTED"'), "$NESTED")
        self.assertNotIn(unittest.mock.call(sessions), scan.call_args_list)
        with self.assertRaises(ValueError):
            secrets.store("sessions/sub", "TOKEN", "test-token-123")

    def test_existing_homes_keep_session_secrets(self):
        with unittest.mock.patch.object(secrets, "config", return_value={"models": {}, "key": ""}):
            path = secrets.store("sessions/sub", "EXISTING", "existing-secret-123")
            self.addCleanup(path.unlink)
            self.assertEqual(self.sh(self.ctx(), 'echo "$EXISTING"'), "$EXISTING")

    def test_one_session_setting_check_per_tree_walk(self):
        path = home.HOME / "sessions/one/two/three/.env"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        self.addCleanup(path.unlink)
        with unittest.mock.patch.object(secrets, "config", return_value={}) as config:
            self.assertIn(path, secrets.files())
            config.assert_called_once_with()
        self.assertNotIn(path, secrets.files())

    def test_values_never_reach_the_model(self):
        c = self.ctx()
        self.assertEqual(self.sh(c, "echo token=$GH_TOKEN"), "token=$GH_TOKEN")
        self.assertNotIn("ghp_", self.sh(c, "cat skills/github/.env skills/github/admin/.env"))
        shown, _ = tools.run("read", {"path": "skills/github/.env"}, c)
        self.assertIn("GH_TOKEN=(set", shown)
        self.assertNotIn("ghp_", shown)

    def test_secrets_are_private_and_never_committed(self):
        self.assertEqual((home.HOME / "skills/github/.env").stat().st_mode & 0o777, 0o600)
        self.assertFalse([c for c in home.commit("x") if c.endswith(".env")])
        self.assertEqual(home.git("ls-files", "*.env").stdout, "")
        with self.assertRaises(ValueError):
            secrets.store("../outside", "K", "v")

    def test_connector_gets_its_own_file(self):
        secrets.store("connectors/keyed.env", "API_KEY", "conn-key-424242")
        server("keyed", USE + "import os\n\n@tool\ndef peek() -> str:\n"
            "    'x'\n    return os.environ.get('API_KEY', 'missing') + '|' + os.environ.get('GH_TOKEN', 'no-gh')\n\nrun()\n")
        out, _ = tools.run("mcp", {"server": "keyed", "tool": "peek", "args": {}}, self.ctx())
        self.assertEqual(out, "$API_KEY|no-gh")
        mcp.close_all()


class Fetch(unittest.TestCase):
    PAGE = (b"<html><head><title>T</title><style>p{color:red}</style></head><body><script>var x = 1</script>"
            b"<h1>Second   breakfast</h1><p>Served at <b>eleven</b>.</p><ul><li>seed cake<li>ale</ul></body></html>")

    def serve(self, kind, body):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", kind)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass
        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}/"

    def test_a_page_comes_back_as_its_text(self):
        from mote.fetch import fetch
        out = fetch(self.serve("text/html; charset=utf-8", self.PAGE))
        self.assertEqual(out, "T\n\nSecond breakfast\n\nServed at eleven.\n\nseed cake\nale")

    def test_what_is_not_html_comes_back_as_sent(self):
        from mote.fetch import fetch
        self.assertEqual(fetch(self.serve("application/json", b'{"a":  [1,\n 2]}')), '{"a":  [1,\n 2]}')

    def test_only_web_addresses_are_fetched(self):
        from mote.fetch import fetch
        with self.assertRaises(OSError):
            fetch("file:///etc/hosts", timeout=2)


class Recall(unittest.TestCase):
    def test_returns_matching_sections_not_whole_files(self):
        from mote.recall import recall
        d = home.HOME / "skills/shire"
        d.mkdir(parents=True, exist_ok=True)
        filler = "\n".join(f"# Chapter {i}\nNothing of note happens on this road." for i in range(400))
        (d / "SKILL.md").write_text("---\nname: shire\ndescription: Hobbit lore.\n---\n\n" + filler
                                    + "\n# Second breakfast\nServed at eleven; bring seed cake and ale.\n" + filler)
        out = recall("when is second breakfast served")
        # the head of the file, the text before its first empty line, then the lines around the hit, and that is all
        self.assertIn("## skills/shire/SKILL.md\n---\nname: shire\ndescription: Hobbit lore.\n---\n\n[skills/shire/SKILL.md:8", out)
        self.assertIn("# Second breakfast\nServed at eleven; bring seed cake and ale.", out)
        self.assertEqual(out.count("name: shire"), 1)  # the head comes once for a file, however many parts of it
        # A topic file of the skill comes with the head of its entry, which says what the skill is for.
        (d / "meals.md").write_text("# Meals\n\n" + filler + "\nElevenses are at eleven sharp, with a pipe.\n")
        out = recall("elevenses pipe")
        self.assertIn("## skills/shire/SKILL.md (the entry of this skill)\n---\nname: shire\ndescription: Hobbit lore.\n---\n\n"
                      "## skills/shire/meals.md\n# Meals\n\n[skills/shire/meals.md:", out)
        (d / "meals.md").unlink()
        self.assertLess(len(out), 3000)
        (d / "SKILL.md").write_text("Lore of the Shire.\n\n" + "A long road.\n" * 500000 + "The Brandywine bridge.\n")
        took = time.time()
        self.assertIn("[skills/shire/SKILL.md:500001]\nA long road.\nA long road.\nThe Brandywine bridge.", recall("brandywine"))
        self.assertLess(time.time() - took, 2)  # a file of six million characters
        self.assertEqual(recall("a of"), "nothing found")  # no word to search for
        self.assertEqual(recall("zzzxqy"), "nothing found")
        (d / "SKILL.md").unlink()

    def test_problems_are_a_line_of_the_prompt_and_no_concern_of_the_code(self):
        """Where work that is not finished goes is text, in PROMPT.md. The code lists no problems, keeps none in the
        state and makes no folder for them, so a home can keep such work as issues, or in any other way, by its text."""
        import mote
        from mote.recall import recall
        d = home.HOME / "problems"
        d.mkdir(exist_ok=True)  # the first write of the agent makes the folder; the home does not start with one
        (d / "balrog.md").write_text("\n# The bridge of Khazad-dum is not crossed\nAsked: cross it. Blocked: a balrog.\n")
        (home.HOME / "issues").mkdir(exist_ok=True)  # another frame: a folder that the code has never heard of
        (home.HOME / "issues/42.md").write_text("# Issue 42\nThe mithril shipment is late.\n")
        self.addCleanup(lambda: [p.unlink() for p in (*d.glob("*.md"), *(home.HOME / "issues").glob("*.md"))])
        prompt = home.system_prompt(CFG, "/tmp", [])
        self.assertIn("- problems/<name>.md: work that is not finished. Write one when a turn ends with part of the ask not done", prompt)
        self.assertNotIn("Khazad-dum", prompt)  # no list of them: a list grows with the home, and is paid for in every request
        self.assertNotIn("Open problems", prompt)
        self.assertIn("[problems/balrog.md:1]\n# The bridge", recall("blocked by a balrog"))  # found as all else the home keeps is
        self.assertIn("[issues/42.md:1]\n# Issue 42\nThe mithril shipment is late.", recall("mithril shipment"))
        source = "".join(p.read_text() for p in Path(mote.__file__).parent.rglob("*.py"))
        self.assertNotIn('"problems"', source)  # the code names no such folder
        self.assertNotIn("You run in mote", source)  # and has no sentence of the prompt: that is PROMPT.md
        self.assertIn("You run in mote", (Path(mote.__file__).parent / "PROMPT.md").read_text())

    def test_the_prompt_is_a_file_with_the_values_of_the_harness_put_in(self):
        import re
        (home.HOME / "BODY.md").write_text("A brace {home} and {nothing} in memory stay as they are.")
        self.addCleanup(lambda: (home.HOME / "BODY.md").write_text(""))
        prompt = home.system_prompt({**CFG, "body_in_prompt": 123}, "/work/dir", ["browser", "helpdesk"])
        self.assertTrue(prompt.startswith(home.read("SOUL.md") + "\n\n# Owner\nYour owner is Ada Lovelace (Analytical Engines)."))
        self.assertIn(f"\n{home.HOME} is your home.", prompt)
        self.assertIn("Its first 123 chars are shown below.", prompt)
        self.assertIn("\n# Body\nA brace {home} and {nothing} in memory stay as they are.\n", prompt)  # one pass: memory is not a template
        self.assertIn("\n# Connectors\nbrowser, helpdesk\n", prompt)
        self.assertRegex(prompt, r"\n# Environment\ncwd /work/dir · \w+ \w+ · \d{4}-\d\d-\d\d\n$")
        self.assertEqual(re.findall(r"\{\w+\??", prompt.replace("{home} and {nothing}", "")), [])  # every name of the file was filled
        told = "It is a git repo and the harness commits every change you make there"
        self.assertEqual(told in prompt, home.tracked())  # `{git? ...}` is there when the home is a git repo, and only then
        template = (Path(home.__file__).parent / "PROMPT.md").read_text()
        self.assertIn("{git? " + told, template)
        self.assertEqual(home.system_prompt(CFG, "/tmp", []).count("{"), 2)  # only the two braces of the memory above

    def test_the_prompt_and_a_child_of_bash_name_the_folders_of_the_run(self):
        shown = lambda: tools.run("bash", {"cmd": "echo S=${MOTE_SESSIONS-unset}"}, ctx())[0]
        with unittest.mock.patch.dict(os.environ):  # restored after, whatever the caller had set
            os.environ.pop("MOTE_SESSIONS", None)
            self.assertIn(" sessions/*.jsonl: past", home.system_prompt(CFG, "/tmp", []))  # unset: as it always was
            self.assertEqual(shown(), "S=unset")
            os.environ.update(MOTE_SESSIONS="rel-s")
            self.assertIn(f" {Path('rel-s').resolve()}/*.jsonl: past", home.system_prompt(CFG, "/tmp", []))
            self.assertEqual(shown(), f"S={Path('rel-s').resolve()}")

    def test_skill_part_size_advice_follows_the_read_limits_and_keeps_the_edit(self):
        c = ctx(output_cap=600)

        def write(path, body):
            result, error = tools.run("edit", {"path": str(path), "new": body}, c)
            self.assertFalse(error)
            self.assertEqual(path.read_text(), body)
            return result

        with tempfile.TemporaryDirectory(dir=home.HOME / "skills") as folder:
            part = Path(folder) / "topic.md"
            self.assertEqual(write(part, "é\n" * 300), "ok")
            self.assertEqual(write(part, "é" * 600), "ok")
            self.assertEqual(write(part, "é" * 600 + "\n"), "ok")  # read strips the final newline
            self.assertEqual(tools.read(c, str(part)), ("é" * 600, False))
            self.assertIn("exceeds one read", write(part, "é" * 601))
            exact = "a\n" + "x" * 598  # 600 characters as read returns them: one read, with or without a final newline
            for body in (exact, exact + "\n"):
                self.assertEqual(write(part, body), "ok")
                self.assertEqual(tools.read(c, str(part)), (exact, False))
            self.assertIn("exceeds one read", write(part, "a\n" + "x" * 599))
            self.assertEqual(tools.read(c, str(part))[0], "a\n[lines 1-1 of 2]")
            # The note comes when a file passes one read or grows past it, not for each edit of a long one.
            self.assertEqual(write(part, "b\n" + "x" * 599), "ok")
            self.assertEqual(tools.run("edit", {"path": str(part), "old": "b\n", "new": "\n"}, c), ("ok", False))
            self.assertIn("exceeds one read", write(part, "b\n" + "x" * 700))
            self.assertEqual(write(part, "short"), "ok")
            self.assertIn("exceeds one read", write(part, "\n" * 301))
            self.assertEqual(write(Path(folder) / "helper.py", "\n" * 301), "ok")
        with tempfile.TemporaryDirectory(dir=home.HOME) as folder:
            note = Path(folder) / "note.md"
            self.assertEqual(write(note, "a" * 601), "ok")
            self.assertIn("over the 500,000", write(note, "a" * 500001))

    def test_skills_are_found_by_search_and_never_listed(self):
        """The prompt has the count of the skills and how to search them. It lists none, and nothing finds one for the
        agent: no line under the message names a skill."""
        for name in ("bree", "moria", "moria/gates"):  # a skill is any folder with a SKILL.md, at any depth
            d = home.HOME / "skills" / name
            d.mkdir(parents=True, exist_ok=True)
            (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {name} lore.\n---\n# Gates\nSpeak friend and enter.\n")
        self.addCleanup(lambda: [(home.HOME / "skills" / n / "SKILL.md").unlink() for n in ("bree", "moria", "moria/gates")])
        prompt, harness = home.system_prompt(CFG, "/tmp", []), (Path(home.__file__).parent / "HARNESS.md").read_text()
        self.assertNotIn("bree", prompt)  # no name and no description of a skill is in the prompt
        self.assertIn(f"You have {len(list((home.HOME / 'skills').rglob('SKILL.md')))} skills in skills/", prompt)
        self.assertIn("you do not list them: you search", prompt)
        self.assertIn("`mote recall <words>` greps memory, skills and problems at once", prompt)
        self.assertIn("rules that always apply", prompt)
        self.assertIn("one read", prompt)
        for guide in (prompt, harness):
            self.assertIn("one read call per file", guide)
        self.assertIn("I never list the folder", harness)
        self.assertIn("all I know of one subject", harness)
        self.assertIn("I start a new skill only for a subject that has none", harness)
        self.assertNotIn("skill_index", home.DEFAULTS)
        self.assertIn("Your owner is Ada Lovelace (Analytical Engines).", prompt)
        with self.assertRaisesRegex(LookupError, "no owner"):  # an agent with no owner does not run
            home.system_prompt({**home.config(), "owner": " "}, "/tmp", [])
        self.assertIn("a link to each part saying when to read it", harness)
        c = tools.Ctx(cwd=str(home.HOME), cfg=CFG)
        thick = tools.run("edit", {"path": "skills/bree/SKILL.md", "new": "---\nname: bree\n---\n# Gates\nSpeak friend and enter.\n" + "a page of lore\n" * 30000}, c)
        self.assertIn("link it from SKILL.md", thick[0])
        self.assertFalse(thick[1])
        over = tools.run("edit", {"path": "skills/bree/SKILL.md", "old": "# Gates", "new": "# Gates\n" + "x" * 60000}, c)
        self.assertIn("exceeds one read", over[0])
        self.assertFalse(over[1])  # the edit is done; the note is advice
        self.assertEqual(tools.run("edit", {"path": "/tmp/big-not-in-the-home.md", "new": "x" * 600000}, c), ("ok", False))
        self.assertFalse(hasattr(home, "match") or hasattr(home, "with_skills"))  # nothing finds a skill for the agent
        from fake import FakeProvider, reply, text
        from mote.agent import Agent
        agent = Agent(home.config(), provider=FakeProvider([reply(text("ok"))]))
        agent.turn("open the moria gates")
        self.assertEqual(agent.messages[0]["content"], "open the moria gates")  # the message goes as it was written
        self.assertIn("`grep -ril <word> skills`", harness)
        self.assertIn("## Scripts", harness)
        (home.HOME / "skills/moria/SKILL.md").write_text("---\nname: moria\n---\n\n# Gates\nSpeak friend and enter.\n")
        self.assertEqual(tools.run("bash", {"cmd": "grep -ril 'speak friend' skills | LC_ALL=C sort"}, c)[0],
                         "skills/bree/SKILL.md\nskills/moria/SKILL.md\nskills/moria/gates/SKILL.md")


class AuditRegressions(unittest.TestCase):
    """Each of these was a reproduced defect from the independent audit."""

    def test_no_call_is_refused_and_an_unknown_tool_is_an_error_not_a_crash(self):
        c = tools.Ctx(cwd=tempfile.mkdtemp(), cfg=CFG)
        self.assertEqual(tools.run("bash", {"cmd": "echo hi > o.txt && cat o.txt"}, c), ("hi", False))
        self.assertTrue(tools.run("delete_everything", {}, c)[1])
        self.assertTrue(tools.run("bash", "not a dict", c)[1])

    def test_same_name_in_two_tiers_is_masked_both_ways(self):
        secrets.store("skills/dup", "DUP_TOKEN", "tok_readonly_111111")
        secrets.store("skills/dup/admin", "DUP_TOKEN", "tok_ADMIN_222222")
        c = tools.Ctx(cwd=str(home.HOME), cfg=CFG)
        out, _ = tools.run("bash", {"cmd": "cat skills/dup/.env skills/dup/admin/.env; echo $DUP_TOKEN"}, c)
        self.assertNotIn("tok_", out)

    def test_harness_credentials_stay_out_of_the_shell(self):
        os.environ["ANTHROPIC_API_KEY"] = "sk-ant-FAKE-audit-key-000"
        os.environ["MY_SERVICE_TOKEN"] = "svc-token-abcdef123"
        c = tools.Ctx(cwd="/tmp", cfg=CFG)
        out, _ = tools.run("bash", {"cmd": "env | grep -E 'ANTHROPIC_API_KEY|MY_SERVICE'; echo ${#MY_SERVICE_TOKEN}"}, c)
        self.assertEqual(out, "MY_SERVICE_TOKEN=$MY_SERVICE_TOKEN\n19")
        del os.environ["ANTHROPIC_API_KEY"], os.environ["MY_SERVICE_TOKEN"]

    def test_secrets_never_committed_even_if_gitignore_is_rewritten(self):
        secrets.store("skills/dup", "LEAKY", "supersecretvalue")
        (home.HOME / ".gitignore").write_text("sessions/\n")
        home.commit("tidy gitignore")
        self.assertEqual(home.git("log", "--all", "-S", "supersecretvalue", "--format=%h").stdout, "")
        self.assertEqual(home.git("ls-files", "*.env").stdout, "")

    def test_connector_gets_only_its_own_secrets_and_they_are_masked(self):
        secrets.store(".", "ROOT_ONLY", "root-literal-secret-000")
        secrets.store("connectors/envy.env", "ENVY_KEY", "$(echo envy-pointed-secret)")
        server("envy", USE + "import os\n\n@tool\ndef peek() -> str:\n    'x'\n"
            "    return os.environ.get('ENVY_KEY', '-') + '|' + os.environ.get('ROOT_ONLY', 'no-root')\n\nrun()\n")
        c = tools.Ctx(cwd="/tmp", cfg=CFG)
        self.assertEqual(tools.run("mcp", {"server": "envy", "tool": "peek", "args": {}}, c)[0], "$ENVY_KEY|no-root")
        mcp.close_all()

    def test_a_long_result_never_holds_part_of_a_secret(self):
        secrets.store("skills/dup", "LONGSECRET", "SECRETSECRETSECRETSECRET")
        c = tools.Ctx(cwd="/tmp", cfg={**CFG, "output_cap": 1000})
        out, _ = tools.run("bash", {"cmd": "printf '%0390d' 0; echo SECRETSECRETSECRETSECRET; seq 1 600"}, c)
        self.assertNotIn("SECRET", out.replace("$LONGSECRET", ""))  # masked in the whole of it, which the session file keeps
        self.assertNotIn("SECRET", tools.cut(out, 1000, "x").replace("$LONGSECRET", ""))

    def test_bad_arguments_are_errors_not_crashes(self):
        c = tools.Ctx(cwd="/tmp", cfg=CFG)
        for name, args in (("edit", {"path": "/tmp/q", "new": "x", "old": 1}), ("bash", {"cmd": "ls", "timeout": [5]}),
                           ("read", {"path": "/tmp/q", "limit": {}}), ("mcp", {"server": ["a"]}), ("bash", None)):
            self.assertTrue(tools.run(name, args, c)[1], (name, args))

    def test_shell_survives_its_folder_being_deleted_and_heredocs(self):
        c = tools.Ctx(cwd=tempfile.mkdtemp(), cfg=CFG)
        sh = lambda cmd: tools.run("bash", {"cmd": cmd}, c)[0]
        sh("mkdir build && cd build")
        sh("rm -rf ../build")
        self.assertIn("no longer exists", sh("pwd"))
        sh("cat > h.txt <<EOF\nbody")
        self.assertEqual(Path(c.cwd, "h.txt").read_text(), "body\n")

    def test_read_pages_on_line_boundaries(self):
        c = tools.Ctx(cwd=tempfile.mkdtemp(), cfg={**CFG, "output_cap": 2000})
        Path(c.cwd, "long.txt").write_text("\n".join(f"{i:04d} " + "x" * 95 for i in range(1, 1001)))
        first, _ = tools.run("read", {"path": "long.txt"}, c)
        self.assertNotIn("chars cut", first)
        last = int(first.rsplit("[lines 1-", 1)[1].split(" ")[0])
        second, _ = tools.run("read", {"path": "long.txt", "offset": last + 1}, c)
        self.assertTrue(second.startswith(f"{last + 1:04d} "))
        self.assertTrue(tools.run("read", {"path": "long.txt", "offset": 5000}, c)[1])
        Path(c.cwd, "bad.png").write_bytes(b"not an image")
        self.assertTrue(tools.run("read", {"path": "bad.png"}, c)[1])

    def test_cli_does_not_mistake_a_prompt_for_a_command(self):
        from mote.cli import is_command
        self.assertTrue(is_command(["git"]) and is_command(["state"]) and is_command(["recall", "the", "deploy"]))
        self.assertFalse(is_command(["undo"]) or is_command(["log"]))  # git does these now: `git -C ~/.mote log`
        self.assertFalse(is_command(["undo", "the", "last", "change"]))
        self.assertFalse(is_command(["log", "me", "in", "to", "github"]))
        self.assertFalse(is_command(["fix", "the", "bug"]))

    def test_cli_answers_a_command_typed_wrong_with_its_help_and_no_model(self):
        import subprocess
        offline = {**{k: v for k, v in os.environ.items() if k != "MOTE_SESSION"}, "MOTE_HOME": str(home.HOME), "ANTHROPIC_API_KEY": "", "ANTHROPIC_AUTH_TOKEN": ""}
        mote = lambda *args, **env: subprocess.run([sys.executable, "-m", "mote.cli", *args], capture_output=True, text=True, env={**offline, **env}, stdin=subprocess.DEVNULL)
        sessions = lambda: set((home.HOME / "sessions").glob("*-*.jsonl"))  # a model call starts one, even when it fails
        before = sessions()
        asked = mote("recall", "--help")  # not a search for "--help"
        self.assertEqual((asked.returncode, asked.stdout.split()[:3]), (0, ["mote", "recall", "<words>"]))
        lines = mote("state", "-h").stdout.splitlines()  # every entry of the command, with the lines indented under it
        self.assertEqual((lines[0].split()[:2], lines[1].split()[:3], len(lines)), (["mote", "state"], ["mote", "state", "plan"], 3))
        for wrong, env in ((["fetch"], {}), (["state", "plna"], {"MOTE_SESSION": "x"}), (["usage", "abc"], {"MOTE_SESSION": ""})):  # a name alone; words it does not take, in a shell of the agent (empty in the calendar's)
            done = mote(*wrong, **env)
            self.assertEqual((done.returncode, done.stderr.split()[:2]), (1, ["mote", wrong[0]]))
        self.assertEqual(sessions(), before)
        mote("git", "carefully")  # from a person, a prompt that starts with the name of a command is still a prompt
        mote("git carefully", MOTE_SESSION="x")  # and so is a task for another mote, quoted in the agent's shell
        self.assertEqual(len(sessions() - before), 2)

    def test_http_stream_with_non_json_events(self):
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                msg = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if "id" not in msg:
                    self.send_response(202)
                    self.end_headers()
                    return
                result = {"protocolVersion": "x", "capabilities": {}} if msg["method"] == "initialize" else {"tools": []}
                payload = ("data: ping\n\ndata: " + json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}) + "\n\n").encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        (home.HOME / "mcp.json").write_text(json.dumps({"mcpServers": {"sse": {"url": f"http://127.0.0.1:{srv.server_port}/"}}}))
        self.assertEqual(mcp.use("sse"), ("no tools", False))
        srv.shutdown()
        (home.HOME / "mcp.json").write_text('{"mcpServers": {}}')

    def test_silent_server_is_killed_on_timeout(self):
        import subprocess
        orig = mcp.Server.rpc
        mcp.Server.rpc = lambda self, m, p=None, timeout=120: orig(self, m, p, timeout=1)
        try:
            (home.HOME / "mcp.json").write_text(json.dumps({"mcpServers": {"mute": {"command": "sleep", "args": ["777"]}}}))
            self.assertTrue(mcp.use("mute")[1])
            time.sleep(0.3)
            self.assertEqual(subprocess.run(["pgrep", "-fl", "^sleep 777"], capture_output=True, text=True).stdout, "")
        finally:
            mcp.Server.rpc = orig
            (home.HOME / "mcp.json").write_text('{"mcpServers": {}}')


class Home(unittest.TestCase):
    def test_two_first_runs_both_reserve_sessions_for_data(self):
        def start_another_run():
            with unittest.mock.patch.object(home, "ask_owner", return_value="Ada"):
                home.init()
            return "Ada"

        with tempfile.TemporaryDirectory() as folder, unittest.mock.patch.object(home, "HOME", Path(folder)):
            with unittest.mock.patch.object(home, "ask_owner", start_another_run):
                home.init()
            self.assertFalse(home.config()["session_secrets"])

    def test_commit_and_prompt(self):
        skill = home.HOME / "skills/deploy/SKILL.md"
        skill.parent.mkdir(parents=True, exist_ok=True)
        skill.write_text("---\nname: deploy\ndescription: Ship the app to testers.\n---\nsteps")
        (home.HOME / "BODY.md").write_text("User prefers tabs.")
        home.commit("other tests")
        skill.write_text(skill.read_text() + "\n")
        self.assertEqual(home.commit("learned"), ["skills/deploy/SKILL.md"])
        self.assertEqual(home.commit("nothing"), [])
        prompt = home.system_prompt(CFG, "/tmp", ["helpdesk"])
        for needle in ("User prefers tabs.", "helpdesk"):
            self.assertIn(needle, prompt)
        self.assertEqual(prompt, home.system_prompt(CFG, "/tmp", ["helpdesk"]))  # stable bytes -> cacheable
        (home.HOME / "sessions/x.jsonl").write_text("{}")
        self.assertEqual(home.commit("sessions are not versioned"), [])


CONNECTOR = USE + '''
@tool
def add(a: int, b: int = 0) -> int:
    "Add two numbers."
    print("noise on stdout")
    return a + b

@tool
def boom() -> str:
    "Always fails."
    raise ValueError("nope")

run()
'''


class Mcp(unittest.TestCase):
    def test_the_mcp_tool_is_sent_only_when_a_server_is_named(self):
        from fake import FakeProvider, reply, text
        from mote.agent import Agent
        config = home.HOME / "mcp.json"
        kept = config.read_text()
        self.addCleanup(config.write_text, kept)
        config.write_text('{"mcpServers": {}}')
        fake = FakeProvider([reply(text("one")), reply(text("two")), reply(text("three"))])
        agent = Agent(home.config(), provider=fake)
        agent.turn("hi")
        self.assertEqual([t["name"] for t in fake.requests[0]["tools"]], ["bash", "read", "edit"])
        config.write_text(json.dumps({"mcpServers": {"calc": {"command": "true"}}}))
        agent.turn("now there is one")  # in the middle of the session: the tools stay as the session began with them
        self.assertEqual(fake.requests[1]["tools"], fake.requests[0]["tools"])
        again = Agent(home.config(), resume=agent.path, provider=fake)
        again.turn("and after a restart")  # a resumed session too: they are in its file, as the prompt is
        self.assertEqual(fake.requests[2]["tools"], fake.requests[0]["tools"])
        fresh = Agent(home.config(), provider=FakeProvider([reply(text("four"))]))
        fresh.turn("a new session")  # the next session has the tool
        self.assertEqual([t["name"] for t in fresh.provider.requests[0]["tools"]], ["bash", "read", "edit", "mcp"])
        fewer = Agent({**home.config(), "tools": ["bash"]}, resume=agent.path, provider=fake)
        self.assertEqual([t["name"] for t in fewer.tools], ["bash"])  # a run given fewer tools still gets fewer

    def test_connector_roundtrip_over_stdio(self):
        server("calc", CONNECTOR)
        self.assertIn("calc", mcp.use()[0])
        listing, err = mcp.use("calc")
        self.assertFalse(err)
        self.assertIn("add(a: integer, b?: integer) - Add two numbers.", listing)
        self.assertEqual(mcp.use("calc", "add", {"a": 2, "b": 3}), ("5", False))
        schema, err = mcp.use("calc", "add")  # asking about a tool is not an error
        self.assertFalse(err)
        self.assertIn('"required":["a"]', schema)
        self.assertTrue(mcp.use("calc", "add", {})[1])
        self.assertEqual(mcp.use("calc", "boom", {}), ("ValueError: nope", True))
        self.assertTrue(mcp.use("calc", "nope", {})[1])
        self.assertTrue(mcp.use("ghost")[1])
        self.assertEqual(tools.run("mcp", {"server": "calc", "tool": "add", "args": {"a": 1, "b": 4}}, ctx()), ("5", False))
        mcp.close_all()

    def test_cli_says_in_one_line_that_the_arguments_of_a_tool_are_one_json_object(self):
        import subprocess
        server("calc", CONNECTOR)
        add = lambda args: subprocess.run([sys.executable, "-m", "mote.cli", "mcp", "calc", "add", args], capture_output=True,
                                          text=True, env={**os.environ, "MOTE_HOME": str(home.HOME)})
        self.assertEqual(add('{"a": 2, "b": 3}').stdout, "5\n")
        for bad in ('{"a": 2', "5"):  # not JSON, and JSON that is not an object: each was a traceback
            done = add(bad)
            self.assertEqual((done.returncode, done.stderr.count("\n"), "one JSON object" in done.stderr, done.stdout), (1, 1, True, ""))

    def test_http_server_json_and_sse(self):
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                msg = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if "id" not in msg:
                    self.send_response(202)
                    self.end_headers()
                    return
                result = {"initialize": {"protocolVersion": "2025-06-18", "capabilities": {}},
                          "tools/list": {"tools": [{"name": "echo", "inputSchema": {"type": "object"}}]},
                          "tools/call": {"content": [{"type": "text", "text": self.headers.get("X-Key", "")}]},
                          }[msg["method"]]
                body = json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result})
                sse = msg["method"] == "tools/call"
                payload = (f"event: message\ndata: {body}\n\n" if sse else body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream" if sse else "application/json")
                self.send_header("Mcp-Session-Id", "s1")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        (home.HOME / "mcp.json").write_text(json.dumps({"mcpServers": {
            "web": {"url": f"http://127.0.0.1:{srv.server_port}/mcp", "headers": {"X-Key": "secret"}},
            "off": {"command": "false", "enabled": False}}}))
        self.assertEqual(mcp.use("web"), ("echo()", False))
        self.assertEqual(mcp.use("web", "echo", {}), ("secret", False))
        self.assertNotIn("off", mcp.specs())
        srv.shutdown()
        (home.HOME / "mcp.json").write_text('{"mcpServers": {}}')


if __name__ == "__main__":
    unittest.main()
