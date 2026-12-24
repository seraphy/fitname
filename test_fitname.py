# -*- coding: utf-8 -*-
"""fitname のテスト。 python -m unittest -v test_fitname"""

import io
import json
import os
import sys
import tempfile
import unicodedata
import unittest
from contextlib import redirect_stdout

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fitname as fn  # noqa: E402

OPTS = fn.Options()
# Linux では 255 バイトを超える名前を作れないため、実ファイルのテストは上限を下げて行う
FS_OPTS = fn.Options(max_bytes=100)
JP = "株式会社サンプル商事第三営業部向け二〇二四年度下期販売促進企画書最終版修正済み"  # 40文字


def names(entries, opts=OPTS):
    return [d.new for d in fn.resolve_names(entries, opts)]


def files(*ns):
    return [fn.Entry(n, False) for n in ns]


class TestStrings(unittest.TestCase):
    def test_short_name_unchanged(self):
        self.assertEqual(names(files("見積書.xlsx")), ["見積書.xlsx"])

    def test_truncate_keeps_ext_and_limit(self):
        long = JP * 3 + ".xlsx"   # 360 + 5 バイト
        new, = names(files(long))
        self.assertLessEqual(fn.utf8_len(new), OPTS.max_bytes)
        self.assertTrue(new.endswith(".xlsx"))
        self.assertTrue(long.startswith(new[:-5]))
        # 3バイト文字で埋めた結果、上限との差は3バイト未満
        self.assertGreater(fn.utf8_len(new), OPTS.max_bytes - 3)

    def test_truncate_directory_has_no_ext(self):
        d = fn.Entry(JP * 3 + ".v2", True)
        new, = names([d])
        self.assertLessEqual(fn.utf8_len(new), OPTS.max_bytes)
        self.assertFalse(new.endswith(".v2"))

    def test_tar_gz(self):
        new, = names(files(JP * 3 + ".tar.gz"))
        self.assertTrue(new.endswith(".tar.gz"))

    def test_dotfile_not_ext(self):
        self.assertEqual(fn.split_ext(".gitignore", False), (".gitignore", ""))

    def test_marker(self):
        opts = fn.Options(marker="…")
        new, = names(files(JP * 3 + ".pdf"), opts)
        self.assertTrue(new.endswith("….pdf"))
        self.assertLessEqual(fn.utf8_len(new), opts.max_bytes)

    def test_graphemes_not_split(self):
        # 分解された濁点 (NFD)、IVS、ZWJ 絵文字、国旗
        samples = [unicodedata.normalize("NFD", "が"), "葛\U000E0100",
                   "👨\u200d👩\u200d👧", "🇯🇵", "👍🏽"]
        for g in samples:
            self.assertEqual(fn.graphemes("a" + g + "b"), ["a", g, "b"], repr(g))
        # 切り詰めでも途中で切らない
        s = "あ" * 10 + "👨\u200d👩\u200d👧"
        self.assertEqual(fn.truncate_utf8(s, 30 + 5), "あ" * 10)

    def test_no_nfc_keeps_grapheme_on_cut(self):
        opts = fn.Options(nfc=False)
        nfd = unicodedata.normalize("NFD", "が" * 100) + ".txt"
        new, = names(files(nfd), opts)
        self.assertLessEqual(fn.utf8_len(new), opts.max_bytes)
        stem = new[:-4]
        self.assertFalse(unicodedata.combining(stem[0]))
        self.assertEqual(unicodedata.combining(stem[-1]), 8)   # 最後は濁点で終わる

    def test_nfc(self):
        nfd = unicodedata.normalize("NFD", "データベース.txt")
        d, = fn.resolve_names(files(nfd), OPTS)
        self.assertEqual(d.new, "データベース.txt")
        self.assertIn("NFC正規化", d.reasons)

    def test_invalid_chars(self):
        self.assertEqual(names(files('a:b?c*"d<e>f|g\\h\tz.txt')),
                         ['a：b？c＊＂d＜e＞f｜g＼h_z.txt'])
        self.assertEqual(names(files("a:b.txt"), fn.Options(replace_char="_")), ["a_b.txt"])

    def test_trailing_and_reserved(self):
        self.assertEqual(names(files("メモ. . ")), ["メモ"])
        self.assertEqual(names(files("con.txt", "AUX", "Console.txt")),
                         ["con_.txt", "AUX_", "Console.txt"])

    def test_surrogate(self):
        new, = names(files("abc\udcff.txt"))
        self.assertEqual(new, "abc_.txt")


class TestCollision(unittest.TestCase):
    def test_truncated_names_collide(self):
        a = JP * 3 + "_第1版.docx"
        b = JP * 3 + "_第2版.docx"
        na, nb = names(files(a, b))
        self.assertNotEqual(na, nb)
        self.assertTrue(nb.endswith(" (2).docx"), nb)
        self.assertFalse(na.endswith(" (2).docx"))
        for n in (na, nb):
            self.assertLessEqual(fn.utf8_len(n), OPTS.max_bytes)

    def test_existing_name_is_kept(self):
        existing = "x" * 236 + ".txt"        # ちょうど 240 バイト: 変更不要
        long = "x" * 300 + ".txt"            # 切り詰めると existing と同じになる
        res = {d.entry.name: d.new for d in fn.resolve_names(files(long, existing), OPTS)}
        self.assertEqual(res[existing], existing)
        self.assertEqual(res[long], "x" * 232 + " (2).txt")

    def test_case_insensitive_collision(self):
        res = names(files("README", "Readme"))
        self.assertEqual(sorted(res, key=len), ["README", "Readme (2)"])

    def test_nfc_nfd_duplicates(self):
        nfc = "が.txt"
        nfd = unicodedata.normalize("NFD", nfc)
        res = {d.entry.name: d.new for d in fn.resolve_names(files(nfc, nfd), OPTS)}
        self.assertEqual(res[nfc], nfc)
        self.assertEqual(res[nfd], "が (2).txt")

    def test_new_name_does_not_take_existing_name(self):
        # "a:b" は "a：b" になりたいが、その名前のファイルが既にある
        res = {d.entry.name: d.new for d in fn.resolve_names(files("a:b", "a：b"), OPTS)}
        self.assertEqual(res["a：b"], "a：b")
        self.assertEqual(res["a:b"], "a：b (2)")

    def test_number_skips_taken(self):
        base = JP * 3
        es = files(base + "1.txt", base + "2.txt", base + "3.txt")
        res = names(es)
        self.assertEqual(len(set(map(fn.name_key, res))), 3)

    def test_deterministic(self):
        es = files(*(JP * 3 + str(i) + ".txt" for i in range(20)))
        # 入力の順序に関係なく、同じ名前には同じ結果が割り当てられる
        a = sorted(names(es))
        b = sorted(names(list(reversed(es))))
        self.assertEqual(a, b)


class TestOptions(unittest.TestCase):
    def test_validate(self):
        fn.validate_options(OPTS)
        for bad in (fn.Options(max_bytes=10), fn.Options(max_bytes=300),
                    fn.Options(number_format="(n)"), fn.Options(number_format="_{n}."),
                    fn.Options(marker=":"), fn.Options(replace_char="?")):
            with self.assertRaises(fn.OptionError, msg=repr(bad)):
                fn.validate_options(bad)


class TestFileSystem(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, "root")
        os.mkdir(self.root)
        self.logdir = os.path.join(self.tmp.name, "logs")
        os.mkdir(self.logdir)

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, rel, content="x"):
        path = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        return path

    def snapshot(self):
        out = {}
        for dp, dns, fns in os.walk(self.root):
            for n in fns:
                p = os.path.join(dp, n)
                with open(p, encoding="utf-8") as f:
                    out[os.path.relpath(p, self.root)] = f.read()
            for n in dns:
                out[os.path.relpath(os.path.join(dp, n), self.root) + "/"] = None
        return out

    def run_cli(self, *argv):
        argv = list(argv)
        if argv[0] in ("scan", "apply"):
            argv += ["--max-bytes", str(FS_OPTS.max_bytes)]
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = fn.main(argv)
        return code, buf.getvalue()

    def build_tree(self):
        d1 = JP + "_資料フォルダ"               # 139 バイト
        d2 = JP * 2 + "a"                       # 241 バイト
        self.make(os.path.join(d1, d2, JP * 2 + "_A.txt"), "A")
        self.make(os.path.join(d1, d2, JP * 2 + "_B.txt"), "B")
        self.make(os.path.join(d1, "短い名前.txt"), "short")
        self.make("a:b.txt", "colon")
        self.make(unicodedata.normalize("NFD", "ガイド.md"), "nfd")

    def test_apply_and_undo(self):
        self.build_tree()
        before = self.snapshot()
        log = os.path.join(self.logdir, "apply.jsonl")

        code, out = self.run_cli("apply", self.root, "--yes", "--log", log)
        self.assertEqual(code, 0, out)
        self.assertIn("変更が必要な名前は残っていません", out)
        after = self.snapshot()
        self.assertEqual(sorted(v for v in before.values() if v),
                         sorted(v for v in after.values() if v))
        for rel in after:
            for part in rel.rstrip("/").split(os.sep):
                self.assertLessEqual(fn.utf8_len(part), FS_OPTS.max_bytes, part)
                self.assertEqual(part, unicodedata.normalize("NFC", part))
        self.assertIn("a：b.txt", after)
        # 2つのファイルは切り詰めで衝突するので片方に番号
        self.assertEqual(sum(1 for r in after if r.endswith(" (2).txt")), 1)

        code, out = self.run_cli("undo", log, "--yes", "--log",
                                 os.path.join(self.logdir, "undo.jsonl"))
        self.assertEqual(code, 0, out)
        self.assertEqual(self.snapshot(), before)

    def test_scan_changes_nothing(self):
        self.build_tree()
        before = self.snapshot()
        report = os.path.join(self.logdir, "r.tsv")
        code, out = self.run_cli("scan", self.root, "--report", report)
        self.assertEqual(code, 0)
        self.assertEqual(self.snapshot(), before)
        with open(report, encoding="utf-8-sig") as f:
            rows = f.read().splitlines()
        self.assertEqual(rows[0].split("\t")[0], "種別")
        self.assertGreaterEqual(len(rows), 6)

    def test_does_not_overwrite_if_target_appears(self):
        long = JP * 2 + ".txt"
        self.make(long, "original")
        plan = fn.build_plan(self.root, FS_OPTS)
        item, = plan.items
        self.make(item.new, "intruder")      # 計画後に同じ名前のファイルが作られた
        done, errors = fn.run_ops(fn.plan_to_ops(plan),
                                  os.path.join(self.logdir, "l.jsonl"), fn._header("apply", self.root))
        self.assertEqual(done, 0)
        self.assertEqual(len(errors), 1)
        snap = self.snapshot()
        self.assertEqual(snap[long], "original")
        self.assertEqual(snap[item.new], "intruder")

    def test_log_is_never_overwritten(self):
        log = os.path.join(self.logdir, "l.jsonl")
        open(log, "w").close()
        self.make(JP * 2 + ".txt")
        code, _ = self.run_cli("apply", self.root, "--yes", "--log", log)
        self.assertEqual(code, 2)

    def test_symlink_renamed_but_not_followed(self):
        outside = os.path.join(self.tmp.name, "outside")
        os.mkdir(outside)
        with open(os.path.join(outside, JP * 2 + ".txt"), "w") as f:
            f.write("o")
        link = os.path.join(self.root, JP * 2 + "_link")
        try:
            os.symlink(outside, link)
        except (OSError, NotImplementedError):
            self.skipTest("symlink を作れません")
        plan = fn.build_plan(self.root, FS_OPTS)
        self.assertEqual([it.old for it in plan.items], [JP * 2 + "_link"])

    def test_exclude(self):
        self.make(os.path.join(".git", JP * 2 + ".txt"))
        self.make(JP * 2 + ".txt")
        plan = fn.build_plan(self.root, fn.Options(max_bytes=100, exclude=(".git",)))
        self.assertEqual([it.rel_parent for it in plan.items], [""])

    def test_path_warning(self):
        d = os.path.join(*(["深い階層のフォルダ名" * 3] * 5))   # 各 90 バイト
        self.make(os.path.join(d, "f.txt"))
        plan = fn.build_plan(self.root, fn.Options(max_bytes=100, max_path_bytes=300))
        self.assertTrue(plan.path_warnings)
        self.assertFalse(plan.items)

    @unittest.skipIf(os.name == "nt", "POSIX 専用")
    def test_undecodable_bytes(self):
        path = os.path.join(os.fsencode(self.root), b"bad\xff.txt")
        with open(path, "w") as f:
            f.write("b")
        code, out = self.run_cli("apply", self.root, "--yes", "--log",
                                 os.path.join(self.logdir, "l.jsonl"))
        self.assertEqual(code, 0, out)
        self.assertIn("bad_.txt", os.listdir(self.root))

    def test_broken_last_log_line_is_ignored(self):
        self.make(JP * 2 + ".txt", "z")
        log = os.path.join(self.logdir, "l.jsonl")
        self.run_cli("apply", self.root, "--yes", "--log", log)
        with open(log, "a", encoding="utf-8") as f:
            f.write('{"parent": "x", "ol')
        code, out = self.run_cli("undo", log, "--yes", "--log", os.path.join(self.logdir, "u.jsonl"))
        self.assertEqual(code, 0, out)
        self.assertIn("最終行が壊れていた", out)
        self.assertIn(JP * 2 + ".txt", os.listdir(self.root))

    def test_log_header(self):
        self.make(JP * 2 + ".txt")
        log = os.path.join(self.logdir, "l.jsonl")
        self.run_cli("apply", self.root, "--yes", "--log", log)
        with open(log, encoding="utf-8") as f:
            header = json.loads(f.readline())
        self.assertEqual(header["format"], fn.LOG_FORMAT)
        self.assertEqual(header["root"], os.path.abspath(self.root))


if __name__ == "__main__":
    unittest.main()
