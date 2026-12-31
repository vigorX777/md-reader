#!/usr/bin/env python3
"""Unit and HTTP integration tests for md-reader."""
from __future__ import annotations

import http.cookiejar
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

import reader
import server


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class ProjectTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.source = self.base / "source"
        self.folder = self.source / "项目 A"
        self.folder.mkdir(parents=True)
        self.registry = self.source / "_Reader" / "projects.txt"
        self.document = self.folder / "报告 #1.md"
        self.document.write_text("# 测试报告\n\n第一版", encoding="utf-8")
        self.relative = self.document.relative_to(self.source).as_posix()
        self.url = reader.document_url(self.relative)
        settings = patch.multiple(reader, ROOT=self.source, REGISTRY=self.registry)
        settings.start()
        self.addCleanup(settings.stop)
        home = patch.dict(os.environ, HOME=str(self.base))
        home.start()
        self.addCleanup(home.stop)
        login = patch.object(server, "TOKEN", os.urandom(16).hex())
        login.start()
        self.addCleanup(login.stop)

    def cli(self, *args: str, ok: bool = True) -> str:
        result = subprocess.run(
            [sys.executable, "-B", reader.__file__, *args], cwd=self.folder,
            env={"PATH": os.environ["PATH"], "HOME": str(self.base), "RCLONE_CONFIG": os.devnull,
                 "READER_PROJECT_ROOT": str(self.source), "READER_PROJECTS_FILE": str(self.registry)},
            text=True, capture_output=True,
        )
        self.assertEqual(result.returncode, 0 if ok else 2, result.stderr)
        return result.stdout

    def test_explicit_registration_live_updates_and_revocation(self) -> None:
        for name in ("AGENTS.md", ".draft.md", "other.docx", "手册.html"):
            (self.folder / name).write_text("<button>练习</button>", encoding="utf-8")
        (self.folder / "nested").mkdir()
        (self.folder / "nested" / "child.md").write_text("child", encoding="utf-8")
        (self.folder / "link.md").symlink_to(self.document)
        self.assertIn("2 份", self.cli("register", ".", "--dry-run"))
        self.assertFalse(self.registry.parent.exists())
        self.assertEqual(server.projects_page(self.url)[1], 404)
        self.assertIn(self.url, self.cli("register", self.document.name))
        self.assertEqual(reader.load_registry(), {self.relative, "项目 A/手册.html"})
        self.assertIn("变更 0 份", self.cli("register", self.document.name))
        self.assertEqual(self.registry.stat().st_mode & 0o777, 0o600)
        self.assertIn(self.url, self.cli("list"))
        self.assertIn("第一版", server.projects_page(self.url)[0])
        self.document.write_text("# 第二版", encoding="utf-8")
        self.assertIn("第二版", server.projects_page(self.url)[0])
        self.cli("register", ".")
        self.assertEqual(reader.load_registry(), {self.relative, "项目 A/手册.html"})
        self.assertIn("项目 A", server.projects_page("/projects")[0])
        self.assertIn(self.url, server.projects_page(reader.project_url("项目 A"))[0])
        (self.folder / "新文件.md").write_text("new", encoding="utf-8")
        self.assertEqual(server.projects_page(reader.document_url("项目 A/新文件.md"))[1], 200)
        self.cli("unregister", self.document.name)
        self.assertEqual(server.projects_page(self.url)[1], 404)
        self.assertEqual(self.document.read_text(encoding="utf-8"), "# 第二版")
        self.cli("unregister", ".")
        self.assertEqual(reader.load_registry(), set())

    def test_directory_membership_and_stable_bookmarks(self) -> None:
        self.registry.parent.mkdir()
        self.registry.write_text(self.relative + "\n", encoding="utf-8")
        self.assertIn(self.url, self.cli("list"))
        moved = self.document.rename(self.folder / "改名.md")
        moved.write_text("after rename", encoding="utf-8")
        self.document.write_text("unrelated", encoding="utf-8")
        self.assertIn("after rename", server.projects_page(self.url)[0])
        self.assertIn("改名.md\t" + self.url, self.cli("list"))
        self.assertEqual(len(reader.documents()), 2)
        self.assertIn("变更 1 份", self.cli("unregister", moved.name, "--dry-run"))
        self.assertEqual(server.projects_page(self.url)[1], 200)
        self.cli("unregister", moved.name)
        moved = moved.rename(self.folder / "再次改名.md")
        self.assertEqual(server.projects_page(self.url)[1], 404)
        self.assertNotIn(moved.name, self.cli("list"))
        self.cli("register", moved.name)
        self.assertIn(moved.name, self.cli("list"))
        self.assertEqual(server.projects_page(self.url)[1], 404)
        self.cli("unregister", ".")
        self.assertEqual(reader.documents(), {})
        self.assertEqual(self.registry.stat().st_size, 0)

    def test_root_document_does_not_subscribe_entire_drive(self) -> None:
        for name in ("one.md", "two.md"):
            (self.source / name).write_text("root", encoding="utf-8")
        self.cli("register", "../one.md")
        self.assertEqual(reader.load_registry(), {"one.md"})
        self.cli("unregister", "../one.md")
        self.assertEqual(reader.load_registry(), set())

    def test_remote_identity_and_filtering(self) -> None:
        rules = reader.Subscriptions(folders={"项目 A"})
        listing = [{"ID": str(index), "Path": name, "Size": 123}
                   for index, name in enumerate(("one.md", "two.md", "sub/x.md", "AGENTS.md",
                                                 ".secret.htm", "x.pdf", "../bad.md"))]
        listing.append({"ID": "large", "Path": "large.html", "Size": reader.MAX_BYTES + 1})

        def discover():
            with patch.object(subprocess, "run") as invoke:
                invoke.return_value.stdout = json.dumps(listing)
                files = reader.remote_files("rclone", "drive:", rules)
                command = invoke.call_args.args[0]
                self.assertEqual(command[1:3], ["lsjson", "drive:项目 A"])
                self.assertNotIn("--recursive", command)
                return files

        catalog = reader.Catalog().refresh(discover(), set())
        self.assertEqual(set(catalog.visible()), {"项目 A/one.md", "项目 A/two.md"})
        first = catalog.visible()["项目 A/one.md"][0]
        listing[0]["Path"] = "renamed.md"
        listing[1]["Path"] = "one.md"
        catalog = catalog.refresh(discover(), set())
        self.assertEqual(catalog.visible()["项目 A/renamed.md"][0], first)
        self.assertNotIn(first, catalog.visible()["项目 A/one.md"])
        with self.assertRaises(ValueError):
            catalog.restore(reader.document_url("other/x.md"), reader.document_url("项目 A/one.md"))
        catalog = catalog.refresh({}, set()).refresh(discover(), set())
        self.assertIn(first, catalog.retired)
        self.assertNotIn(first, catalog.visible()["项目 A/one.md"])
        listing[0].pop("ID")
        with self.assertRaises(ValueError):
            discover()

    def test_registration_rejects_untrusted_paths(self) -> None:
        self.cli("register", "", ok=False)
        self.cli("register", "..", ok=False)
        self.cli("register", "../..", ok=False)
        self.cli("register", ".hidden.md", ok=False)
        self.cli("register", "other.docx", ok=False)
        self.cli("register", self.document.name)
        outside = self.base / "outside.md"
        outside.write_text("outside", encoding="utf-8")
        self.document.unlink()
        self.document.symlink_to(outside)
        self.cli("register", self.document.name, ok=False)
        self.assertEqual(server.projects_page(self.url)[1], 404)
        self.cli("unregister", self.document.name)
        for path in ("../outside.md", "/tmp/outside.md", "dir/../file.md", ".hidden/file.md", "file.txt",
                     "/", "../", "OpsData/", ".private/", "nested/../", "-\tother/report.md"):
            self.registry.write_text(path, encoding="utf-8")
            with self.assertRaises(ValueError):
                reader.load_registry()
            self.assertEqual(server.projects_page("/projects")[1], 503)
        self.cli("register", ".", ok=False)

    def test_reader_links_and_knowledge_base_separation(self) -> None:
        self.cli("register", ".")
        with patch.dict(os.environ, READER_BASE_URL="https://reader.example.invalid/"):
            self.assertEqual(reader.display_link(self.url), "https://reader.example.invalid" + self.url)
        with patch.dict(os.environ, READER_BASE_URL="https://reader.example.invalid/?query"):
            with self.assertRaises(ValueError):
                reader.display_link(self.url)
        with patch.object(server, "ROOTMAP", {"kb": ("知识库", str(self.base / "kb"))}):
            self.assertEqual(server.manifest()[0], [])
        self.assertIn("项目文档", server.project_link())
        self.assertIn("项目文档", server.project_link(mobile=True))
        self.cli("unregister", ".")
        self.assertEqual(server.project_link(), "")

    def test_project_login_and_html_isolation(self) -> None:
        sample = self.folder / "测试.html"
        sample.write_text("<script>document.title='demo'</script>", encoding="utf-8")
        self.cli("register", sample.name)
        route = reader.document_url("项目 A/测试.html")
        with patch.object(server.Handler, "log_message"), ThreadingHTTPServer(("localhost", 0), server.Handler) as httpd:
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                origin = f"http://localhost:{httpd.server_port}"
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect(),
                                                     urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
                with self.assertRaises(urllib.error.HTTPError) as login:
                    opener.open(origin + route)
                self.assertEqual(login.exception.code, 401)
                self.assertIn(f"name='next' value='{route}'", login.exception.read().decode())
                for destination, expected in ((route, route), ("//external.invalid", "/")):
                    data = urlencode({"k": server.TOKEN, "next": destination}).encode()
                    with self.assertRaises(urllib.error.HTTPError) as redirect:
                        opener.open(origin + "/login", data=data)
                    self.assertEqual(redirect.exception.code, 302)
                    self.assertEqual(redirect.exception.headers["Location"], expected)
                with opener.open(origin + route) as response:
                    html = response.read().decode()
                    self.assertIn("no-store", response.headers["Cache-Control"])
                    self.assertIn("sandbox='allow-scripts allow-modals'", html)
                    self.assertNotIn("allow-same-origin", html)
                    self.assertNotIn("<script>document.title=", html)
                    self.assertNotIn(str(self.source), html)
            finally:
                httpd.shutdown()
                thread.join()

    @unittest.skipUnless(shutil.which("node"), "本地未安装 node")
    def test_project_frame_history_hash_shim(self) -> None:
        script = """
const src = process.argv[1];
const calls = [];
const history = {
  replaceState(...args) { calls.push(['replaceState', ...args]); },
  pushState(...args) { calls.push(['pushState', ...args]); },
};
const frame = { contentWindow: {}, dataset: { policy: '', content: '' }, removeAttribute() {} };
const document = { getElementById() { return frame; } };
const localStorage = { getItem() { return '{}'; }, setItem() {} };
const location = { pathname: '/projects/a/b', href: 'about:srcdoc#old', hash: '#old' };
const window = { addEventListener() {} };
new Function('document', 'localStorage', 'location', 'window', 'history', src)(
  document, localStorage, location, window, history
);
const match = frame.srcdoc.match(/<script>\\(([\\s\\S]+)\\)\\(/);
if (!match) throw new Error('bootstrap missing');
const init = new Function('window', 'location', 'history', 'parent', 'return ' + match[1])(
  window, location, history, { postMessage() {} }
);
init('{}');
history.replaceState(null, '', '#p1');
history.pushState({ page: 2 }, '', '#p2');
history.replaceState(null, '');
history.pushState(null, '', 'https://example.invalid/x');
const expected = [
  ['replaceState', null, '', 'about:srcdoc#p1'],
  ['pushState', { page: 2 }, '', 'about:srcdoc#p2'],
  ['replaceState', null, ''],
  ['pushState', null, '', 'https://example.invalid/x'],
];
if (JSON.stringify(calls) !== JSON.stringify(expected)) {
  throw new Error('unexpected calls: ' + JSON.stringify(calls));
}
"""
        proc = subprocess.run(
            ["node", "-e", script, server.PROJECT_FRAME_SCRIPT],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    @unittest.skipUnless(shutil.which("rclone"), "本地未安装 rclone")
    def test_mirror_discovers_only_subscribed_folder_and_preserves_links(self) -> None:
        mirror = self.base / "mirror"
        self.cli("register", self.document.name)
        sibling = self.folder / "当层.HTML"
        sibling.write_text("other", encoding="utf-8")
        (self.folder / "nested").mkdir()
        (self.folder / "nested/deep.md").write_text("private", encoding="utf-8")
        (self.source / "outside.md").write_text("outside", encoding="utf-8")
        (self.folder / "link.md").symlink_to(self.source / "outside.md")
        for name in ("AGENTS.md", ".hidden.md", "note.pdf", "CLAUDE.md"):
            (self.folder / name).write_text("private", encoding="utf-8")
        old = reader.document_url("项目 A/旧稿.md")
        self.cli("pull", str(self.source), str(mirror), "--restore-link", old, self.url)
        live = mirror / "current"
        document = live / "files" / self.relative
        self.assertEqual(document.read_bytes(), self.document.read_bytes())
        self.assertEqual(list((live / "files").rglob("*.md")), [document])
        self.assertEqual({item.name for item in (live / "files").rglob("*") if item.is_file()},
                         {self.document.name, sibling.name})
        with patch.multiple(reader, ROOT=live / "files", REGISTRY=live / "projects.txt"):
            self.assertIn("第一版", server.projects_page(self.url)[0])
            self.assertIn("第一版", server.projects_page(old)[0])
            self.document.write_text("updated", encoding="utf-8")
            self.cli("pull", str(self.source), str(mirror))
            self.assertIn("updated", server.projects_page(self.url)[0])
        self.registry.rename(self.registry.with_suffix(".bak"))
        self.cli("pull", str(self.source), str(mirror), ok=False)
        self.assertEqual(document.read_text(encoding="utf-8"), "updated")
        self.registry.with_suffix(".bak").rename(self.registry)
        renamed = self.document.rename(self.folder / "新版.md")
        self.cli("pull", str(self.source), str(mirror))
        with patch.multiple(reader, ROOT=live / "files", REGISTRY=live / "projects.txt"):
            self.assertIn("updated", server.projects_page(old)[0])
            self.assertIn("新版.md", server.projects_page(self.url)[0])
            self.cli("unregister", renamed.name)
            self.cli("pull", str(self.source), str(mirror))
            self.assertEqual(server.projects_page(old)[1], 404)
            self.assertEqual(server.projects_page(self.url)[1], 404)
            self.assertEqual(reader.load_registry(), {"项目 A/当层.HTML"})
        self.cli("unregister", ".")
        self.cli("pull", str(self.source), str(mirror))
        self.assertFalse(document.exists())
        self.assertTrue(renamed.exists())
        self.assertEqual(reader.load_registry(live / "projects.txt"), set())


class MdReaderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="mdreader-test-"))
        self.kb = self.tmp / "知识库"
        self.kb.mkdir()
        self.state_file = self.tmp / "state" / "reading-state.json"
        self.thumb_dir = self.tmp / "thumbs"
        self.thumb_dir.mkdir()
        registry = patch.object(reader, "REGISTRY", self.tmp / "no-projects.txt")
        registry.start()
        self.addCleanup(registry.stop)

        self._orig_env = {
            "MD_ROOTS": os.environ.get("MD_ROOTS"),
            "STATE_FILE": server.STATE_FILE,
            "CACHE_DIR": server.CACHE_DIR,
            "TOKEN": server.TOKEN,
            "state_store": server.state_store,
        }
        os.environ["MD_ROOTS"] = f"kb:知识库={self.kb}"
        server.CACHE_DIR = str(self.thumb_dir)
        server.TOKEN = "test-secret-token"
        server.state_store = server.StateStore(str(self.state_file))
        server._entry_cache.clear()
        server._html_cache.clear()
        server._index.update({
            "man": None, "entries": [], "notes": {}, "assets": {},
            "facets": {}, "at": 0.0, "sync_seen": 0.0,
        })
        server.refresh_roots()

    def tearDown(self) -> None:
        if self._orig_env["MD_ROOTS"] is None:
            os.environ.pop("MD_ROOTS", None)
        else:
            os.environ["MD_ROOTS"] = self._orig_env["MD_ROOTS"]
        server.STATE_FILE = self._orig_env["STATE_FILE"]
        server.CACHE_DIR = self._orig_env["CACHE_DIR"]
        server.TOKEN = self._orig_env["TOKEN"]
        server.state_store = self._orig_env["state_store"]
        server.refresh_roots()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_md(self, rel: str, content: str) -> Path:
        p = self.kb / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return p

    def test_manifest_whitelist_blacklist_and_incremental_cache(self) -> None:
        # Allowed
        p_inbox = self._write_md("00-收件箱/2026-12-15/a/demo.md", "---\ntitle: 收件箱测试\ntags:\n  - 体裁/教程\n---\n正文内容")
        self._write_md("01-智能体工程与 Harness/normal.md", "---\ntitle: 主题测试\ntags:\n  - 专题/智能体工程\n---\n正文内容")
        # Excluded dirs and ignored filenames
        for bad in (
            "_索引/总览.md",
            "_维护/核对报告.md",
            "_旧分类/分类索引.md",
            "_附属资料/demo.md",
            "待核对/pending.md",
            ".obsidian/workspace.md",
            "AGENTS.md",
            "README.md",
            "01-智能体工程与 Harness/AGENTS.md",
            "01-智能体工程与 Harness/README.md",
            "00-收件箱/CLAUDE.md",
        ):
            self._write_md(bad, "# ignored")

        entries = server.get_index(force=True)
        rels = {e["rel"] for e in entries}
        self.assertEqual(rels, {
            "00-收件箱/2026-12-15/a/demo.md",
            "01-智能体工程与 Harness/normal.md",
        })

        # Incremental cache hit on unchanged file + update on single modified file
        entries_cached = server.get_index(force=False)
        self.assertEqual(len(entries_cached), 2)

        old_obj_topic = next(e for e in entries if e["rel"].startswith("01-"))
        p_inbox.write_text("---\ntitle: 收件箱更新后\ntags:\n  - 体裁/教程\n---\n新正文", encoding="utf-8")
        os.utime(p_inbox, (time.time() + 5, time.time() + 5))
        server._index["at"] = 0.0
        entries2 = server.get_index(force=False)
        by_rel = {e["rel"]: e for e in entries2}
        self.assertEqual(by_rel["00-收件箱/2026-12-15/a/demo.md"]["title"], "收件箱更新后")
        self.assertEqual(by_rel["01-智能体工程与 Harness/normal.md"]["title"], old_obj_topic["title"])

        # Deletion removal
        p_inbox.unlink()
        server._index["at"] = 0.0
        entries3 = server.get_index(force=False)
        self.assertEqual([e["rel"] for e in entries3], ["01-智能体工程与 Harness/normal.md"])

    def test_three_axis_tags_and_collection_detection(self) -> None:
        # Multi-article subdir => collection
        self._write_md("01-智能体工程与 Harness/12-factor-agents/part1.md", "---\ntitle: Part 1\ntags:\n  - 体裁/教程\n  - 专题/智能体工程\n  - 实体/ClaudeCode\n  - 实体/MCP\n---\nA")
        self._write_md("01-智能体工程与 Harness/12-factor-agents/part2.md", "---\ntitle: Part 2\ntags:\n  - 体裁/深度解读\n  - 专题/智能体工程\n---\nB")
        # Single-article image subdir => NOT collection
        self._write_md("01-智能体工程与 Harness/single-post/single.md", "---\ntitle: Single\ntags:\n  - 杂标\n---\nC")
        (self.kb / "01-智能体工程与 Harness/single-post/img").mkdir(parents=True)
        (self.kb / "01-智能体工程与 Harness/single-post/img/pic.png").write_bytes(b"png")

        entries = {e["rel"]: e for e in server.get_index(force=True)}
        facets = server.get_facets()

        self.assertEqual(entries["01-智能体工程与 Harness/12-factor-agents/part1.md"]["collection"], "12-factor-agents")
        self.assertEqual(entries["01-智能体工程与 Harness/12-factor-agents/part2.md"]["collection"], "12-factor-agents")
        self.assertEqual(entries["01-智能体工程与 Harness/single-post/single.md"]["collection"], "")

        p1 = entries["01-智能体工程与 Harness/12-factor-agents/part1.md"]
        self.assertEqual(p1["genre"], "教程")
        self.assertEqual(p1["tags"], ["专题/智能体工程"])
        self.assertEqual(p1["entities"], ["ClaudeCode", "MCP"])
        self.assertEqual(entries["01-智能体工程与 Harness/single-post/single.md"]["tags"], ["杂标"])

        vis, extra = server.pick_card_pills(p1["tags"], p1["entities"])
        self.assertEqual([x["axis"] for x in vis], ["topic", "entity", "entity"])
        self.assertEqual(extra, 0)

        self.assertEqual(len(facets["genres"]), 2)
        self.assertEqual(facets["issues"][0]["short"], "智能体工程")
        self.assertEqual(facets["issues"][0]["count"], 2)
        self.assertEqual(len(facets["entities_all"]), 2)
        self.assertEqual(facets["entities_top"], [])
        self.assertEqual(facets["entity_min_count"], 3)
        self.assertEqual(facets["other_tags"][0]["tag"], "杂标")

    def test_four_layer_frontmatter_and_legacy_compatibility(self) -> None:
        self._write_md(
            "01-智能体工程与 Harness/new-four-layer.md",
            "---\ntitle: 四层新文\ngenre: 深度解读\ntags:\n  - 议题/上下文工程\n  - 杂标\nentities:\n  - ClaudeCode\n  - \"#MCP\"\n  - ClaudeCode\n---\n正文A",
        )
        self._write_md(
            "01-智能体工程与 Harness/legacy-three-axis.md",
            "---\ntitle: 旧三轴兼容\ntags:\n  - 体裁/教程\n  - 专题/智能体工程\n  - 实体/OpenAI\n  - 实体/MCP\n---\n正文B",
        )

        fm = {
            "genre": "工具资源",
            "tags": ["议题/Agent", "#MCP"],
            "entities": "ClaudeCode, #MCP, OpenAI, ClaudeCode",
        }
        raw = server._fm_raw_tags(fm)
        self.assertEqual(server._fm_genre(fm, raw), "工具资源")
        self.assertEqual(server._fm_entities(fm, raw), ["ClaudeCode", "MCP", "OpenAI"])
        self.assertEqual(server.parse_issue_short("议题/上下文工程"), "上下文工程")
        self.assertEqual(server.parse_issue_short("专题/智能体工程"), "智能体工程")
        self.assertEqual(server.parse_issue_short("杂标"), "杂标")

        legacy_fm = {"tags": ["体裁/教程", "专题/智能体工程", "实体/OpenAI", "实体/OpenAI"]}
        legacy_raw = server._fm_raw_tags(legacy_fm)
        self.assertEqual(server._fm_genre(legacy_fm, legacy_raw), "教程")
        self.assertEqual(server._fm_entities(legacy_fm, legacy_raw), ["OpenAI"])
        self.assertEqual(server._fm_tags(legacy_fm), ["专题/智能体工程"])

        entries = {e["rel"]: e for e in server.get_index(force=True)}
        new_e = entries["01-智能体工程与 Harness/new-four-layer.md"]
        self.assertEqual(new_e["genre"], "深度解读")
        self.assertEqual(new_e["tags"], ["议题/上下文工程", "杂标"])
        self.assertEqual(new_e["entities"], ["ClaudeCode", "MCP"])
        old_e = entries["01-智能体工程与 Harness/legacy-three-axis.md"]
        self.assertEqual(old_e["genre"], "教程")
        self.assertEqual(old_e["tags"], ["专题/智能体工程"])
        self.assertEqual(old_e["entities"], ["OpenAI", "MCP"])

        empty_state = server.state_store.snapshot()
        base = {"view": "all", "zone": "", "tags": [], "genres": [], "entities": [],
                "collection": "", "state": "all", "q": "", "sort": "desc"}
        for q in ("深度解读", "上下文工程", "CLAUDEcode"):
            hit = server.filter_entries(list(entries.values()), empty_state, dict(base, q=q))
            self.assertTrue(any(e["rel"].endswith("new-four-layer.md") for e in hit), q)

    def test_card_pills_genre_badge_and_detail_tags(self) -> None:
        self._write_md(
            "01-智能体工程与 Harness/card.md",
            "---\ntitle: 卡片测试\ngenre: 深度解读\ntags:\n  - 议题/议题一\n  - 议题/议题二\n  - 议题/议题三\nentities:\n  - ClaudeCode\n  - MCP\n  - Codex\n---\n正文",
        )
        entries = server.get_index(force=True)
        e = entries[0]
        vis, extra = server.pick_card_pills(e["tags"], e["entities"])
        self.assertEqual([x["axis"] for x in vis], ["topic", "topic", "entity", "entity"])
        self.assertEqual([x["short"] for x in vis], ["议题一", "议题二", "ClaudeCode", "MCP"])
        self.assertEqual(extra, 2)

        state = server.state_store.snapshot()
        row = server._render_item_row(e, state)
        self.assertIn("class='genre-badge'", row)
        self.assertIn("data-pick-genre='深度解读'", row)
        self.assertNotIn("class='tag-pill ax-genre'", row)
        self.assertEqual(row.count("data-tag='议题/"), 2)
        self.assertEqual(row.count("data-entity='"), 2)
        self.assertIn("+2</span>", row)

        html = server.read_page({"root": ["kb"], "path": ["01-智能体工程与 Harness/card.md"]})[0]
        self.assertIn("<a class='genre-badge' href='/?genre=", html)
        self.assertIn("class='tag-pill ax-topic' href='/?tag=", html)
        self.assertIn("class='tag-pill ax-entity' href='/?entity=", html)
        self.assertEqual(html.count("ax-topic' href='/?tag="), 3)
        self.assertEqual(html.count("ax-entity' href='/?entity="), 3)

    def test_facets_entity_threshold_and_facets_api(self) -> None:
        for i in range(3):
            self._write_md(
                f"01-智能体工程与 Harness/high-{i}.md",
                f"---\ntitle: High {i}\ngenre: 教程\ntags:\n  - 议题/高频议题\nentities:\n  - EntityHigh\n---\n正文",
            )
        self._write_md(
            "01-智能体工程与 Harness/mid.md",
            "---\ntitle: Mid\ngenre: 深度解读\ntags:\n  - 杂标\nentities:\n  - EntityMid\n---\n正文",
        )
        self._write_md(
            "02-Skill 与插件生态/low.md",
            "---\ntitle: Low\ntags:\n  - 议题/长尾议题\nentities:\n  - EntityLow\n---\n正文",
        )
        facets = server.get_facets()
        self.assertEqual(facets["entity_min_count"], 3)
        self.assertEqual([x["entity"] for x in facets["entities_top"]], ["EntityHigh"])
        self.assertEqual({x["entity"] for x in facets["entities_all"]}, {"EntityHigh", "EntityMid", "EntityLow"})
        self.assertEqual(facets["issues"][0]["short"], "高频议题")
        self.assertEqual(facets["issues"][0]["count"], 3)

        entries = {e["rel"]: e for e in server.get_index(force=True)}
        mid = entries["01-智能体工程与 Harness/mid.md"]
        state = server.state_store.snapshot()
        row = server._render_item_row(mid, state)
        self.assertIn("data-entity='EntityMid'", row)
        ser = server._serialize_article_item(mid, state)
        self.assertEqual(ser["genre"], "深度解读")
        self.assertEqual(ser["entities"], ["EntityMid"])
        self.assertEqual(ser["tags"], ["杂标"])
        self.assertIn("entity", {x["axis"] for x in ser["tags_display"]})
        self.assertIn("genre", ser)
        self.assertIn("tags_extra", ser)

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        port = httpd.server_address[1]
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()
        try:
            base = f"http://127.0.0.1:{port}"
            cj = http.cookiejar.CookieJar()
            opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj), NoRedirect())
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                opener.open(f"{base}/api/facets")
            self.assertEqual(ctx.exception.code, 401)
            try:
                opener.open(urllib.request.Request(f"{base}/?k=test-secret-token"))
            except urllib.error.HTTPError as exc:
                self.assertEqual(exc.code, 302)
            with opener.open(f"{base}/api/facets") as r:
                data = json.loads(r.read().decode("utf-8"))
            self.assertTrue(data["ok"])
            self.assertEqual(data["entity_min_count"], 3)
            self.assertEqual([x["entity"] for x in data["entities_top"]], ["EntityHigh"])
            self.assertEqual(len(data["entities_all"]), 3)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_url_filters_genre_tag_entity_and_combo(self) -> None:
        self._write_md(
            "01-智能体工程与 Harness/a.md",
            "---\ntitle: A\ngenre: 教程\ntags:\n  - 议题/上下文工程\nentities:\n  - ClaudeCode\n---\nneedleA",
        )
        self._write_md(
            "01-智能体工程与 Harness/sub/b.md",
            "---\ntitle: B\ngenre: 深度解读\ntags:\n  - 议题/上下文工程\n  - 杂标\nentities:\n  - ClaudeCode\n  - MCP\n---\nneedleB",
        )
        self._write_md(
            "02-Skill 与插件生态/c.md",
            "---\ntitle: C\ngenre: 教程\ntags:\n  - 专题/智能体工程\nentities:\n  - Codex\n---\nneedleC",
        )
        entries = server.get_index(force=True)
        state = server.state_store.snapshot()
        flt = server.parse_filter_params({
            "genre": ["教程", "深度解读"], "entity": ["ClaudeCode,MCP"],
            "tag": ["议题/上下文工程"],
        })
        self.assertEqual(flt["genres"], ["教程", "深度解读"])
        self.assertEqual(flt["entities"], ["ClaudeCode", "MCP"])
        res = server.filter_entries(entries, state, flt)
        self.assertEqual([e["title"] for e in res], ["B"])

        single = server.parse_filter_params({"genre": ["教程"], "tag": ["议题/上下文工程"]})
        self.assertEqual([e["title"] for e in server.filter_entries(entries, state, single)], ["A"])
        qs = server._qs(single)
        self.assertIn("genre=", qs)
        self.assertIn("tag=", qs)
        ent_only = server.parse_filter_params({"entity": ["Codex"]})
        self.assertIn("entity=", server._qs(ent_only))
        self.assertEqual([e["title"] for e in server.filter_entries(entries, state, ent_only)], ["C"])

        html = server.home_page({"genre": ["教程"], "entity": ["Codex"]})
        self.assertIn("data-clear-genre='教程'", html)
        self.assertIn("data-clear-entity='Codex'", html)
        self.assertIn("data-genre='教程'", html)
        self.assertIn("id='entity-filter'", html)
        self.assertIn(">C</a>", html)
        self.assertNotIn(">A</a>", html)
        self.assertNotIn(">B</a>", html)


    def test_bilingual_marker_and_heading_fallback(self) -> None:
        p1 = self._write_md(
            "00-收件箱/2026-12-15/bi1/bi1.md",
            "---\ntitle: 双语标记测试\noriginal_title: Bilingual Marker Test\ntranslated: true\nlanguage: en\ntags:\n  - 体裁/深度解读\n---\n"
            "> 原文：Demo\n\n"
            "<!-- web-collector:bilingual-zh-start -->\n## 中文译文\n### 小节一\n中文内容\n<!-- web-collector:bilingual-zh-end -->\n\n---\n\n"
            "<!-- web-collector:bilingual-orig-start -->\n## 原文（Original）\n### Section One\nEnglish text\n<!-- web-collector:bilingual-orig-end -->\n",
        )
        p2 = self._write_md(
            "02-Skill 与插件生态/bi2.md",
            "---\ntitle: 标题回退测试\n---\n# 标题回退测试\n\n## 中文译文\n### 第一点\n中文\n\n---\n\n## 原文（Original）\n### First Point\nEnglish\n",
        )
        self.assertTrue(p1.is_file() and p2.is_file())
        entries = {e["rel"]: e for e in server.get_index(force=True)}

        e1 = entries["00-收件箱/2026-12-15/bi1/bi1.md"]
        self.assertTrue(e1["bilingual"])
        self.assertEqual(e1["original_title"], "Bilingual Marker Test")
        html1, toc1, is_bi1 = server.render_md(e1)
        self.assertTrue(is_bi1)
        self.assertIn('data-lang-section="zh"', html1)
        self.assertIn('data-lang-section="orig"', html1)
        self.assertIn('class="bilingual-divider"', html1)
        langs1 = {t[3] for t in toc1}
        self.assertEqual(langs1, {"zh", "orig"})
        ids1 = [t[1] for t in toc1]
        self.assertEqual(len(ids1), len(set(ids1)))

        e2 = entries["02-Skill 与插件生态/bi2.md"]
        self.assertTrue(e2["bilingual"])
        html2, toc2, is_bi2 = server.render_md(e2)
        self.assertTrue(is_bi2)
        self.assertNotIn("<h1>标题回退测试</h1>", html2)
        self.assertEqual({t[3] for t in toc2}, {"zh", "orig"})

    def test_state_store_lww_tombstone_and_persistence(self) -> None:
        store = server.state_store
        store.merge({
            "read": {"url:https://x.com/i/status/1": {"v": True, "ts": 1000}},
            "star": {"url:https://x.com/i/status/1": {"v": True, "ts": 1000}},
            "pos": {"url:https://x.com/i/status/1": {"v": 0.65, "ts": 1000}},
        })
        # Stale timestamp must NOT overwrite newer record
        store.merge({
            "read": {"url:https://x.com/i/status/1": {"v": False, "ts": 900}},
            "star": {"url:https://x.com/i/status/1": {"v": False, "ts": 1200}},
        })
        reloaded = server.StateStore(str(self.state_file)).snapshot()
        self.assertTrue(server.StateStore.is_read(reloaded, "kb:x", "url:https://x.com/i/status/1"))
        self.assertFalse(server.StateStore.is_star(reloaded, "kb:x", "url:https://x.com/i/status/1"))
        self.assertAlmostEqual(reloaded["pos"]["url:https://x.com/i/status/1"]["v"], 0.65, places=3)

    def test_undated_library_sorting_and_body_date_extraction(self) -> None:
        p_dated = self._write_md(
            "00-收件箱/2026-12-10/dated/dated.md",
            "---\ntitle: 有日期剪藏\ncollected_at: 2026-12-10\n---\n正文",
        )
        p_body_date = self._write_md(
            "01-智能体工程与 Harness/legacy-body-date.md",
            "---\ntitle: 正文含日期旧文\n---\n## created: 2024-03-15T22:02:36 (UTC +08:00)\n正文",
        )
        p_undated = self._write_md(
            "01-智能体工程与 Harness/legacy-undated.md",
            "---\ntitle: 完全无日期旧文\n---\n纯历史文本",
        )
        future_ts = time.time() + 3600
        os.utime(p_undated, (future_ts, future_ts))
        os.utime(p_body_date, (future_ts, future_ts))
        self.assertTrue(p_dated.is_file())

        entries = server.get_index(force=True)
        titles_desc = [e["title"] for e in entries]
        self.assertEqual(titles_desc, ["有日期剪藏", "正文含日期旧文", "完全无日期旧文"])

        by_title = {e["title"]: e for e in entries}
        self.assertEqual(by_title["正文含日期旧文"]["date"], "2024-03-15")
        self.assertEqual(by_title["完全无日期旧文"]["date"], "")
        self.assertEqual(by_title["完全无日期旧文"]["collected"], "未标注日期")
        self.assertEqual(by_title["完全无日期旧文"]["sort_ts"], 0.0)
        self.assertEqual(server.time_bucket("", server.datetime.now(server.TZ_LOCAL)), "未标注日期")

        asc_entries = server.filter_entries(
            entries, server.state_store.snapshot(),
            {"view": "all", "zone": "", "tags": [], "collection": "", "state": "all", "q": "", "sort": "asc"},
        )
        self.assertEqual([e["title"] for e in asc_entries], ["正文含日期旧文", "有日期剪藏", "完全无日期旧文"])

    def test_http_pagination_above_120_and_api_state_security(self) -> None:
        # Build 135 docs across inbox and 2 topics
        for i in range(135):
            if i < 5:
                rel = f"00-收件箱/2026-12-15/doc-{i:03d}/doc-{i:03d}.md"
                tag_line = "  - 体裁/教程\n  - 实体/ClaudeCode"
            elif i < 70:
                rel = f"01-智能体工程与 Harness/doc-{i:03d}.md"
                tag_line = "  - 体裁/深度解读\n  - 专题/智能体工程"
            else:
                rel = f"02-Skill 与插件生态/doc-{i:03d}.md"
                tag_line = "  - 体裁/工具资源\n  - 实体/Codex"
            extra_kw = "apple banana needle" if i == 134 else f"item-{i:03d}"
            self._write_md(
                rel,
                f"---\ntitle: 测试文章 {i:03d}\ncollected_at: 2026-12-15\nsource_url: https://example.com/p/{i}\ntags:\n{tag_line}\n---\n正文 {extra_kw}\n",
            )

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        port = httpd.server_address[1]
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()
        try:
            base = f"http://127.0.0.1:{port}"
            cj = http.cookiejar.CookieJar()
            opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj), NoRedirect())

            # Unauthenticated API => 401
            with self.assertRaises(urllib.error.HTTPError) as ctx401:
                opener.open(f"{base}/api/state")
            self.assertEqual(ctx401.exception.code, 401)

            # /healthz => 200 ok
            with opener.open(f"{base}/healthz") as r:
                self.assertEqual(r.read(), b"ok")

            # Unauthenticated icon assets => 200 with right MIME & headers
            with opener.open(f"{base}/favicon.svg") as r:
                svg_bytes = r.read()
                self.assertEqual(r.status, 200)
                self.assertIn("image/svg+xml", r.headers.get("Content-Type", ""))
                self.assertIn(b"<svg", svg_bytes)
            with opener.open(f"{base}/favicon.ico") as r:
                ico_bytes = r.read()
                self.assertEqual(r.status, 200)
                self.assertIn("image/x-icon", r.headers.get("Content-Type", ""))
                self.assertTrue(ico_bytes.startswith(b"\x00\x00\x01\x00"))
            with opener.open(f"{base}/apple-touch-icon.png") as r:
                png_bytes = r.read()
                self.assertEqual(r.status, 200)
                self.assertIn("image/png", r.headers.get("Content-Type", ""))
                self.assertTrue(png_bytes.startswith(b"\x89PNG"))

            # Login page (401) includes favicon link & inline logo
            with self.assertRaises(urllib.error.HTTPError) as ctx_login:
                opener.open(f"{base}/")
            self.assertEqual(ctx_login.exception.code, 401)
            login_html = ctx_login.exception.read().decode("utf-8")
            self.assertIn("/favicon.svg?v=1", login_html)
            self.assertIn("class='brand-logo'", login_html)

            # Auth via ?k= sets cookie (302)
            req_auth = urllib.request.Request(f"{base}/?k=test-secret-token")
            try:
                opener.open(req_auth)
            except urllib.error.HTTPError as e:
                self.assertEqual(e.code, 302)

            # POST /api/state without X-Requested-With => 403
            req_no_hdr = urllib.request.Request(
                f"{base}/api/state",
                data=b'{"star":{"url:https://example.com/p/1":{"v":true,"ts":2000}}}',
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx403:
                opener.open(req_no_hdr)
            self.assertEqual(ctx403.exception.code, 403)

            # POST /api/state with X-Requested-With => 200
            req_ok = urllib.request.Request(
                f"{base}/api/state",
                data=b'{"star":{"url:https://example.com/p/1":{"v":true,"ts":2000}}}',
                method="POST",
                headers={"Content-Type": "application/json", "X-Requested-With": "md-reader"},
            )
            with opener.open(req_ok) as r:
                res_st = json.loads(r.read().decode("utf-8"))
                self.assertTrue(res_st["ok"])
                self.assertTrue(res_st["state"]["star"]["url:https://example.com/p/1"]["v"])

            # Pagination > 120 (unread filter across all 135 items!)
            with opener.open(f"{base}/api/articles?state=unread&offset=120&limit=40") as r:
                pg = json.loads(r.read().decode("utf-8"))
                self.assertTrue(pg["ok"])
                self.assertEqual(pg["total"], 135)
                self.assertEqual(len(pg["items"]), 15)
                self.assertFalse(pg["has_more"])

            # Multi-word AND search + entity filter
            with opener.open(f"{base}/api/articles?q=apple%20needle&entity=Codex") as r:
                sr = json.loads(r.read().decode("utf-8"))
                self.assertEqual(sr["total"], 1)
                self.assertEqual(sr["items"][0]["title"], "测试文章 134")
                self.assertEqual(sr["items"][0]["entities"], ["Codex"])
                self.assertEqual(sr["items"][0]["genre"], "工具资源")

            # Combined genre + entity + q filter
            with opener.open(f"{base}/api/articles?genre=%E5%B7%A5%E5%85%B7%E8%B5%84%E6%BA%90&entity=Codex&q=item-100") as r:
                sr2 = json.loads(r.read().decode("utf-8"))
                self.assertEqual(sr2["total"], 1)
                self.assertEqual(sr2["items"][0]["title"], "测试文章 100")

            # Combined genre + issue tag + q filter
            with opener.open(f"{base}/api/articles?genre=%E6%B7%B1%E5%BA%A6%E8%A7%A3%E8%AF%BB&tag=%E4%B8%93%E9%A2%98/%E6%99%BA%E8%83%BD%E4%BD%93%E5%B7%A5%E7%A8%8B&q=item-050") as r:
                sr3 = json.loads(r.read().decode("utf-8"))
                self.assertEqual(sr3["total"], 1)
                self.assertEqual(sr3["items"][0]["title"], "测试文章 050")

            # SSR home & read pages return 200
            with opener.open(f"{base}/") as r:
                html_home = r.read().decode("utf-8")
                self.assertEqual(r.status, 200)
                self.assertIn("/favicon.svg?v=1", html_home)
                self.assertIn("class='brand-logo'", html_home)
                self.assertIn("00-收件箱", html_home)
                self.assertIn("实体（高频 2 / 全部 2）", html_home)
                self.assertIn("核心议题", html_home)

            with opener.open(f"{base}/read?root=kb&path=00-%E6%94%B6%E4%BB%B6%E7%AE%B1/2026-12-15/doc-000/doc-000.md") as r:
                self.assertEqual(r.status, 200)
                html_read = r.read().decode("utf-8")
                self.assertIn("测试文章 000", html_read)
                self.assertNotIn("id='random-btn'", html_read)
                self.assertNotIn("id='random-next-top'", html_read)
                self.assertNotIn("class='read-nav'", html_read)
                self.assertIn("class='pager'", html_read)
                self.assertIn("class='tb-back'", html_read)

            # Single random button & card markup on home
            self.assertIn("data-href='/read?", html_home)
            self.assertIn("<span class='read-pill'>✓ 已读</span>", html_home)
            self.assertEqual(html_home.count("id='random-btn'"), 1)
            self.assertEqual(html_home.count("data-random-link='1'"), 1)
            self.assertNotIn("sb-rand", html_home)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_random_study_flow_and_card_markup(self) -> None:
        self._write_md(
            "01-智能体工程与 Harness/u1.md",
            "---\ntitle: Unread One\ngenre: 教程\ntags:\n  - 专题/智能体工程\nentities:\n  - ClaudeCode\n---\nbody1",
        )
        self._write_md(
            "01-智能体工程与 Harness/u2.md",
            "---\ntitle: Unread Two\ngenre: 教程\ntags:\n  - 专题/智能体工程\n---\nbody2",
        )
        self._write_md(
            "02-Skill 与插件生态/r1.md",
            "---\ntitle: Read One\ngenre: 深度解读\ntags:\n  - 专题/技能生态\n---\nbody3",
        )
        entries = server.get_index(force=True)
        by_title = {e["title"]: e for e in entries}
        server.state_store.merge({"read": {by_title["Read One"]["sid"]: {"v": True, "ts": 1000}}})

        # Card markup contains data-href, read-pill, and active tag state
        row_html = server._render_item_row(
            by_title["Unread One"], server.state_store.snapshot(), "",
            {"genres": ["教程"], "entities": ["ClaudeCode"], "tags": ["专题/智能体工程"]},
        )
        self.assertIn("data-href='/read?", row_html)
        self.assertIn("<span class='read-pill'>✓ 已读</span>", row_html)
        self.assertIn("genre-badge on", row_html)
        self.assertIn("ax-entity on", row_html)

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        port = httpd.server_address[1]
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()
        try:
            base = f"http://127.0.0.1:{port}"
            cj = http.cookiejar.CookieJar()
            opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj), NoRedirect())

            with self.assertRaises(urllib.error.HTTPError) as ctx401:
                opener.open(f"{base}/random")
            self.assertEqual(ctx401.exception.code, 401)

            try:
                opener.open(urllib.request.Request(f"{base}/?k=test-secret-token"))
            except urllib.error.HTTPError as e:
                self.assertEqual(e.code, 302)

            # Random picks only unread, excludes Read One, sets Cache-Control: no-store
            for _ in range(5):
                with self.assertRaises(urllib.error.HTTPError) as ctx302:
                    opener.open(f"{base}/random")
                self.assertEqual(ctx302.exception.code, 302)
                self.assertEqual(ctx302.exception.headers.get("Cache-Control"), "no-store")
                loc = ctx302.exception.headers.get("Location") or ""
                self.assertIn("/read?", loc)
                self.assertIn("mode=random", loc)
                self.assertNotIn("r1.md", loc)

            # Exclude u1.md => must pick u2.md
            with self.assertRaises(urllib.error.HTTPError) as ctx_excl:
                opener.open(f"{base}/random?exclude=01-%E6%99%BA%E8%83%BD%E4%BD%93%E5%B7%A5%E7%A8%8B%E4%B8%8E%20Harness/u1.md")
            self.assertEqual(ctx_excl.exception.code, 302)
            loc2 = ctx_excl.exception.headers.get("Location") or ""
            self.assertIn("u2.md", loc2)

            # Open /read with mode=random => single topbar + bottom random bar (no redundant buttons)
            with opener.open(f"{base}{loc2}") as r:
                rhtml = r.read().decode("utf-8")
                self.assertEqual(r.status, 200)
                self.assertNotIn("id='random-btn'", rhtml)
                self.assertNotIn("class='read-nav'", rhtml)
                self.assertNotIn("class='pager'", rhtml)
                self.assertEqual(rhtml.count("id='random-next-top'"), 1)
                self.assertIn("id='random-done-next'", rhtml)
                self.assertIn("id='random-skip-next'", rhtml)

            # Mark remaining two unread => /random shows 200 completion page, allow_read=1 redirects
            server.state_store.merge({
                "read": {
                    by_title["Unread One"]["sid"]: {"v": True, "ts": 2000},
                    by_title["Unread Two"]["sid"]: {"v": True, "ts": 2000},
                }
            })
            with opener.open(f"{base}/random") as r:
                done_html = r.read().decode("utf-8")
                self.assertEqual(r.status, 200)
                self.assertIn("未读文章已全部学完", done_html)
                self.assertIn("allow_read=1", done_html)

            with self.assertRaises(urllib.error.HTTPError) as ctx_rev:
                opener.open(f"{base}/random?allow_read=1")
            self.assertEqual(ctx_rev.exception.code, 302)
            self.assertIn("allow_read=1", ctx_rev.exception.headers.get("Location") or "")
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main()
