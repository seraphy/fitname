# -*- coding: utf-8 -*-
"""fitname のテスト。 python -m unittest -v test_fitname"""

import io
import json
import os
import shutil
import subprocess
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




class TestSelected(unittest.TestCase):
    def test_unselected_entries_are_kept(self):
        long_a = "x" * 300 + ".txt"
        long_b = "y" * 300 + ".txt"
        res = {d.entry.name: d.new
               for d in fn.resolve_names(files(long_a, long_b), OPTS, {long_a})}
        self.assertEqual(res[long_b], long_b)
        self.assertLessEqual(fn.utf8_len(res[long_a]), OPTS.max_bytes)

    def test_selected_collides_with_unselected(self):
        fixed = "x" * 236 + ".txt"           # 対象外 (ちょうど 240 バイト)
        long = "x" * 300 + ".txt"
        res = {d.entry.name: d.new
               for d in fn.resolve_names(files(long, fixed), OPTS, {long})}
        self.assertEqual(res[fixed], fixed)
        self.assertEqual(res[long], "x" * 232 + " (2).txt")

    def test_unchanged_selected_yields_to_unselected(self):
        # 対象外の "README" と、対象の "Readme" は大文字小文字の違いだけで衝突する
        res = {d.entry.name: d.new
               for d in fn.resolve_names(files("README", "Readme"), OPTS, {"README"})}
        self.assertEqual(res["Readme"], "Readme")
        self.assertEqual(res["README"], "README (2)")


class TestScope(unittest.TestCase):
    def test_validate(self):
        fn.validate_scope(fn.Scope())
        fn.validate_scope(fn.Scope(recursive=True, contents_only=True))
        for bad in (fn.Scope(directory_only=True, recursive=True),
                    fn.Scope(directory_only=True, contents_only=True)):
            with self.assertRaises(fn.OptionError):
                fn.validate_scope(bad)

    def test_accepts(self):
        self.assertTrue(fn.Scope().accepts(True))
        self.assertTrue(fn.Scope(type="f").accepts(False))
        self.assertFalse(fn.Scope(type="f").accepts(True))
        self.assertTrue(fn.Scope(type="d").accepts(True))


# 実ファイルのテストで使う名前 (Linux で作れるよう 255 バイト未満にする)
TOP = JP + "_最上位"          # 129 バイト
SUB = JP + "_サブ"            # 126 バイト
FA = JP * 2 + "_A.txt"        # 246 バイト
FB = JP * 2 + "_B.txt"
DEEP = JP * 2 + "_深い.txt"
SHORT = "短い.txt"


class _TempDir:
    r"""後片付けで失敗しても止まらない一時フォルダ。

    Windows では長いパスや使用中のファイルの削除に失敗することがあるため、
    \\?\ を付けて削除し、残ってしまったものは無視する。
    """

    def __init__(self):
        self.name = tempfile.mkdtemp(prefix="fitname-test-")

    def cleanup(self):
        shutil.rmtree(fn.lp(self.name), ignore_errors=True)


def _makedirs(path):
    """260 文字を超えるパスでも作れる os.makedirs。"""
    if os.path.isdir(fn.lp(path)):
        return
    _makedirs(os.path.dirname(path))
    os.mkdir(fn.lp(path))


class _FsCase(unittest.TestCase):
    """実ファイルを使うテストの共通部分 (テストは持たない)。"""

    def setUp(self):
        self.tmp = _TempDir()
        self.work = os.path.join(self.tmp.name, "work")
        os.mkdir(self.work)
        self.logdir = os.path.join(self.tmp.name, "logs")
        self._env = os.environ.get("FITNAME_LOG_DIR")
        os.environ["FITNAME_LOG_DIR"] = self.logdir
        self._cwd = os.getcwd()

    def tearDown(self):
        os.chdir(self._cwd)
        if self._env is None:
            os.environ.pop("FITNAME_LOG_DIR", None)
        else:
            os.environ["FITNAME_LOG_DIR"] = self._env
        self.tmp.cleanup()

    # --- 補助 -------------------------------------------------------------

    def p(self, *parts):
        return os.path.join(self.work, *parts)

    def make(self, *parts, content="x"):
        path = self.p(*parts)
        _makedirs(os.path.dirname(path))
        with open(fn.lp(path), "w", encoding="utf-8") as f:
            f.write(content)
        return path

    def read(self, *parts):
        with open(fn.lp(self.p(*parts)), encoding="utf-8") as f:
            return f.read()

    def build_tree(self):
        self.make(TOP, FA, content="A")
        self.make(TOP, FB, content="B")
        self.make(TOP, SHORT, content="short")
        self.make(TOP, SUB, DEEP, content="deep")

    def snapshot(self):
        root = fn.lp(self.work)
        out = {}
        for dp, dns, fns in os.walk(root):
            rel = dp[len(root):].lstrip("\\/")
            for n in fns:
                with open(os.path.join(dp, n), encoding="utf-8", errors="replace") as f:
                    out[os.path.join(rel, n)] = f.read()
            for n in dns:
                out[os.path.join(rel, n) + "/"] = None
        return out

    def run_cli(self, *argv, max_bytes=True):
        argv = list(argv)
        if max_bytes and "--undo" not in argv:
            argv += ["--max-bytes", str(FS_OPTS.max_bytes)]
        buf = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(buf):
            stderr, sys.stderr = sys.stderr, err
            try:
                code = fn.main(argv)
            finally:
                sys.stderr = stderr
        return code, buf.getvalue() + err.getvalue()

    def names_in(self, *parts):
        return sorted(os.listdir(fn.lp(self.p(*parts))))

    def assert_fits(self, name):
        self.assertLessEqual(fn.utf8_len(name), FS_OPTS.max_bytes, name)

    def only_one(self, names, prefix):
        hits = [n for n in names if n.startswith(prefix)]
        self.assertEqual(len(hits), 1, (prefix, names))
        return hits[0]


class TestFileSystem(_FsCase):
    # --- 対象の範囲 -------------------------------------------------------

    def test_single_file(self):
        self.build_tree()
        code, out = self.run_cli("-y", self.p(TOP, FA))
        self.assertEqual(code, 0, out)
        self.assertIn("変更が必要な名前は残っていません", out)
        self.assertIn(TOP, os.listdir(self.work))          # フォルダはそのまま
        names = self.names_in(TOP)
        self.assertIn(FB, names)                            # 兄弟もそのまま
        self.assertNotIn(FA, names)
        new = [n for n in names if n not in (FB, SHORT, SUB)]
        self.assertEqual(len(new), 1)
        self.assert_fits(new[0])

    def test_single_file_collides_with_sibling(self):
        fixed = "x" * 96 + ".txt"            # ちょうど 100 バイト
        self.make("d", fixed, content="fixed")
        self.make("d", "x" * 150 + ".txt", content="long")
        self.make("d", "y" * 150 + ".txt", content="other")
        code, out = self.run_cli("-y", self.p("d", "x" * 150 + ".txt"))
        self.assertEqual(code, 0, out)
        self.assertEqual(self.names_in("d"),
                         sorted([fixed, "x" * 92 + " (2).txt", "y" * 150 + ".txt"]))

    def test_folder_default_is_self_and_direct_children(self):
        self.build_tree()
        code, out = self.run_cli("-y", self.p(TOP))
        self.assertEqual(code, 0, out)
        top = self.only_one(os.listdir(self.work), JP[:10])
        self.assertNotEqual(top, TOP)
        names = self.names_in(top)
        self.assertIn(SHORT, names)
        self.assertNotIn(FA, names)
        self.assertNotIn(SUB, names)
        for n in names:
            self.assert_fits(n)
        sub = [n for n in names if os.path.isdir(self.p(top, n))][0]
        self.assertEqual(self.names_in(top, sub), [DEEP])   # 孫はそのまま

    def test_recursive(self):
        self.build_tree()
        code, out = self.run_cli("-y", "-r", self.p(TOP))
        self.assertEqual(code, 0, out)
        for rel in self.snapshot():
            for part in rel.rstrip("/").split(os.sep):
                self.assert_fits(part)
        # 切り詰めで A と B が衝突するので、片方に番号
        self.assertEqual(sum(1 for r in self.snapshot() if r.endswith(" (2).txt")), 1)

    def test_directory_only(self):
        self.build_tree()
        code, out = self.run_cli("-y", "-d", self.p(TOP))
        self.assertEqual(code, 0, out)
        top = self.only_one(os.listdir(self.work), JP[:10])
        self.assertNotEqual(top, TOP)
        self.assertEqual(self.names_in(top), sorted([FA, FB, SHORT, SUB]))

    def test_contents_recursive_keeps_self(self):
        self.build_tree()
        code, out = self.run_cli("-y", "-r", "-c", self.p(TOP))
        self.assertEqual(code, 0, out)
        self.assertEqual(os.listdir(self.work), [TOP])
        names = self.names_in(TOP)
        self.assertNotIn(FA, names)
        self.assertNotIn(SUB, names)
        sub = [n for n in names if os.path.isdir(self.p(TOP, n))][0]
        self.assertNotIn(DEEP, self.names_in(TOP, sub))

    def test_type_filter(self):
        self.build_tree()
        code, out = self.run_cli("-y", "-r", "--type", "f", self.p(TOP))
        self.assertEqual(code, 0, out)
        self.assertEqual(os.listdir(self.work), [TOP])
        self.assertIn(SUB, self.names_in(TOP))
        self.assertNotIn(FA, self.names_in(TOP))
        self.assertNotIn(DEEP, self.names_in(TOP, SUB))

    def test_type_dirs_only(self):
        self.build_tree()
        code, out = self.run_cli("-y", "-r", "--type", "d", self.p(TOP))
        self.assertEqual(code, 0, out)
        top = self.only_one(os.listdir(self.work), JP[:10])
        self.assertNotEqual(top, TOP)
        names = self.names_in(top)
        self.assertIn(FA, names)
        self.assertNotIn(SUB, names)

    def test_dot_means_contents(self):
        self.build_tree()
        os.chdir(self.p(TOP))
        code, out = self.run_cli("-y", ".")
        self.assertEqual(code, 0, out)
        self.assertEqual(os.listdir(self.work), [TOP])
        self.assertNotIn(FA, self.names_in(TOP))

    def test_dot_with_directory_only_is_error(self):
        self.build_tree()
        os.chdir(self.p(TOP))
        code, out = self.run_cli("-y", "-d", ".")
        self.assertEqual(code, 2, out)

    def test_argument_errors_change_nothing(self):
        self.build_tree()
        before = self.snapshot()
        cases = [
            ("-y", "-c", self.p(TOP, FA)),                     # -c をファイルに
            ("-y", "-d", "-r", self.p(TOP)),                   # 矛盾
            ("-y", self.p(TOP, FA), self.p("存在しない")),       # 1つでも存在しない
            ("-y",),                                           # パスなし
            ("--undo", "-y", self.p(TOP)),                     # --undo とパス
        ]
        for argv in cases:
            code, out = self.run_cli(*argv)
            self.assertEqual(code, 2, (argv, out))
            self.assertEqual(self.snapshot(), before, argv)

    def test_overlapping_targets(self):
        self.build_tree()
        code, out = self.run_cli("-y", self.p(TOP), self.p(TOP, FA), self.p(TOP, SUB, DEEP))
        self.assertEqual(code, 0, out)
        self.assertIn("変更が必要な名前は残っていません", out)
        top = self.only_one(os.listdir(self.work), JP[:10])
        sub = [n for n in self.names_in(top) if os.path.isdir(self.p(top, n))][0]
        self.assertNotIn(DEEP, self.names_in(top, sub))

    def test_two_targets_in_same_folder_collide(self):
        self.build_tree()
        code, out = self.run_cli("-y", self.p(TOP, FA), self.p(TOP, FB))
        self.assertEqual(code, 0, out)
        names = self.names_in(TOP)
        self.assertEqual(sum(1 for n in names if n.endswith(" (2).txt")), 1)
        self.assertEqual(len(names), 4)

    # --- 実行・ログ・元に戻す ---------------------------------------------

    def test_undo_latest(self):
        self.build_tree()
        before = self.snapshot()
        code, out = self.run_cli("-y", "-r", self.p(TOP))
        self.assertEqual(code, 0, out)
        self.assertNotEqual(self.snapshot(), before)
        self.assertEqual(len(os.listdir(self.logdir)), 1)
        code, out = self.run_cli("--undo", "-y")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(len(os.listdir(self.logdir)), 2)

    def test_undo_dry_run(self):
        self.build_tree()
        self.run_cli("-y", "-r", self.p(TOP))
        after = self.snapshot()
        code, out = self.run_cli("--undo", "-n")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.snapshot(), after)

    def test_undo_without_logs(self):
        code, out = self.run_cli("--undo", "-y")
        self.assertEqual(code, 2, out)
        self.assertIn("ログがありません", out)

    def test_dry_run_changes_nothing(self):
        self.build_tree()
        before = self.snapshot()
        report = os.path.join(self.tmp.name, "r.tsv")
        code, out = self.run_cli("-n", "-r", self.p(TOP), "--report", report)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(os.path.exists(self.logdir))
        with open(report, encoding="utf-8-sig") as f:
            rows = f.read().splitlines()
        self.assertEqual(rows[0].split("\t")[0], "種別")
        self.assertEqual(len(rows), 1 + 5)

    def test_no_tty_without_yes_cancels(self):
        self.build_tree()
        before = self.snapshot()
        stdin, sys.stdin = sys.stdin, io.StringIO("y\n")
        try:
            code, out = self.run_cli(self.p(TOP))
        finally:
            sys.stdin = stdin
        self.assertEqual(code, 1, out)
        self.assertEqual(self.snapshot(), before)

    def test_does_not_overwrite_if_target_appears(self):
        long = JP * 2 + ".txt"
        self.make(long, content="original")
        plan = fn.build_plan([self.p(long)], FS_OPTS)
        item, = plan.items
        self.make(item.new, content="intruder")      # 計画後に同じ名前のファイルが作られた
        os.makedirs(self.logdir)
        done, errors = fn.run_ops(fn.plan_to_ops(plan), os.path.join(self.logdir, "l.jsonl"),
                                  fn._header("apply", plan.targets))
        self.assertEqual(done, 0)
        self.assertEqual(len(errors), 1)
        snap = self.snapshot()
        self.assertEqual(snap[long], "original")
        self.assertEqual(snap[item.new], "intruder")

    def test_log_is_never_overwritten(self):
        log = os.path.join(self.tmp.name, "l.jsonl")
        open(log, "w").close()
        self.make(JP * 2 + ".txt")
        before = self.snapshot()
        code, _ = self.run_cli("-y", "--log", log, self.p(JP * 2 + ".txt"))
        self.assertEqual(code, 2)
        self.assertEqual(self.snapshot(), before)

    def test_symlink_renamed_but_not_followed(self):
        outside = os.path.join(self.tmp.name, "outside")
        os.mkdir(outside)
        with open(os.path.join(outside, JP * 2 + ".txt"), "w") as f:
            f.write("o")
        link = self.p("d", JP * 2 + "_link")
        os.makedirs(os.path.dirname(link))
        try:
            os.symlink(outside, link)
        except (OSError, NotImplementedError):
            self.skipTest("symlink を作れません")
        plan = fn.build_plan([self.p("d")], FS_OPTS, fn.Scope(recursive=True, contents_only=True))
        self.assertEqual([it.old for it in plan.items], [JP * 2 + "_link"])

    def test_exclude(self):
        self.make("d", ".git", JP * 2 + ".txt")
        self.make("d", JP * 2 + ".txt")
        plan = fn.build_plan([self.p("d")], fn.Options(max_bytes=100, exclude=(".git",)),
                             fn.Scope(recursive=True, contents_only=True))
        self.assertEqual([it.parent for it in plan.items], [self.p("d")])

    def test_path_warning(self):
        deep = ["深い階層のフォルダ名" * 3] * 5             # 各 90 バイト
        self.make("d", *deep, "f.txt")
        plan = fn.build_plan([self.p("d")], fn.Options(max_bytes=100, max_path_bytes=300),
                             fn.Scope(recursive=True, contents_only=True))
        self.assertTrue(plan.path_warnings)
        self.assertFalse(plan.items)
        # 基準は指定したフォルダ (-c のとき)。先頭は "d" を含まない
        self.assertTrue(plan.path_warnings[0][0].startswith(deep[0]))

    def test_path_warning_counts_renamed_parents(self):
        # 長い親フォルダが切り詰められれば、その分だけパスも短くなる
        self.make(TOP, "f.txt")
        plan = fn.build_plan([self.p(TOP)], fn.Options(max_bytes=100, max_path_bytes=110),
                             fn.Scope(recursive=True))
        self.assertEqual(plan.path_warnings, [])
        plan = fn.build_plan([self.p(TOP)], fn.Options(max_bytes=100, max_path_bytes=100),
                             fn.Scope(recursive=True))
        self.assertEqual(len(plan.path_warnings), 1)

    @unittest.skipIf(os.name == "nt", "Windows のファイル名は UTF-16 なので起こらない")
    @unittest.skipIf(sys.platform == "darwin", "APFS は不正な UTF-8 の名前を作れない")
    def test_undecodable_bytes(self):
        os.mkdir(self.p("d"))
        path = os.path.join(os.fsencode(self.p("d")), b"bad\xff.txt")
        with open(path, "w") as f:
            f.write("b")
        code, out = self.run_cli("-y", "-c", self.p("d"))
        self.assertEqual(code, 0, out)
        self.assertIn("bad_.txt", os.listdir(self.p("d")))

    def test_broken_last_log_line_is_ignored(self):
        self.make(JP * 2 + ".txt", content="z")
        log = os.path.join(self.tmp.name, "l.jsonl")
        self.run_cli("-y", "--log", log, self.p(JP * 2 + ".txt"))
        with open(log, "a", encoding="utf-8") as f:
            f.write('{"parent": "x", "ol')
        code, out = self.run_cli("--undo", log, "-y")
        self.assertEqual(code, 0, out)
        self.assertIn("最終行が壊れていた", out)
        self.assertIn(JP * 2 + ".txt", os.listdir(self.work))

    def test_log_header(self):
        self.make(JP * 2 + ".txt")
        self.run_cli("-y", self.p(JP * 2 + ".txt"))
        log, = os.listdir(self.logdir)
        self.assertTrue(log.endswith("-apply.jsonl"))
        with open(os.path.join(self.logdir, log), encoding="utf-8") as f:
            header = json.loads(f.readline())
        self.assertEqual(header["format"], fn.LOG_FORMAT)
        self.assertEqual(header["version"], fn.LOG_VERSION)
        self.assertEqual(header["targets"], [self.p(JP * 2 + ".txt")])

    def test_undo_version1_log(self):
        self.make("new.txt", content="v1")
        log = os.path.join(self.tmp.name, "v1.jsonl")
        with open(log, "w", encoding="utf-8") as f:
            f.write(json.dumps({"format": fn.LOG_FORMAT, "version": 1, "kind": "apply",
                                "root": self.work}) + "\n")
            f.write(json.dumps({"parent": self.work, "old": "old.txt", "new": "new.txt",
                                "dir": False}) + "\n")
        code, out = self.run_cli("--undo", log, "-y")
        self.assertEqual(code, 0, out)
        self.assertEqual(os.listdir(self.work), ["old.txt"])

    # --- ワイルドカード ---------------------------------------------------

    def test_expand_args_windows(self):
        self.make("d", "[重要]" + JP + ".txt")
        self.make("d", JP + ".txt")
        self.make("d", "memo.md")
        got = fn.expand_args([self.p("d", "*.txt")], windows=True)
        self.assertEqual([os.path.basename(g) for g in got],
                         sorted(["[重要]" + JP + ".txt", JP + ".txt"]))
        # [ ] はワイルドカードとして扱わない
        got = fn.expand_args([self.p("d", "[重要]*")], windows=True)
        self.assertEqual([os.path.basename(g) for g in got], ["[重要]" + JP + ".txt"])
        with self.assertRaises(fn.TargetError):
            fn.expand_args([self.p("d", "*.xlsx")], windows=True)
        # Windows 以外ではシェルに任せる
        self.assertEqual(fn.expand_args(["a*b"], windows=False), ["a*b"])


class TestNfcNfdOnDisk(_FsCase):
    @unittest.skipIf(sys.platform == "darwin", "APFS は NFC と NFD の名前を同じ名前として扱う")
    def test_nfc_and_nfd_names_in_same_folder(self):
        nfc = "が.txt"
        nfd = unicodedata.normalize("NFD", nfc)
        self.make("d", nfc, content="nfc")
        self.make("d", nfd, content="nfd")
        self.assertEqual(len(self.names_in("d")), 2)
        code, out = self.run_cli("-y", "-c", self.p("d"))
        self.assertEqual(code, 0, out)
        self.assertEqual(self.names_in("d"), sorted([nfc, "が (2).txt"]))
        self.assertEqual(self.read("d", "が (2).txt"), "nfd")


# 実際の長さの名前。NTFS なら作れるが、UTF-8 では 255 バイトを超える
R_TOP = JP * 3 + "_最上位"            # 124 文字, 372 バイト
R_SUB = JP * 3 + "_サブ"              # 123 文字
R_FA = JP * 5 + "_A.xlsx"             # 207 文字, 607 バイト
R_FB = JP * 5 + "_B.xlsx"


@unittest.skipUnless(os.name == "nt", "Windows 専用")
class TestWindows(_FsCase):
    """NTFS と Windows の API でしか確かめられないこと。上限は既定の 240 バイトで試す。"""

    def run_real(self, *argv):
        return self.run_cli(*argv, max_bytes=False)

    def assert_fits_real(self, name):
        self.assertLessEqual(fn.utf8_len(name), OPTS.max_bytes, name)

    def test_real_length_names_and_long_paths(self):
        self.make(R_TOP, R_FA, content="A")
        self.make(R_TOP, R_FB, content="B")
        self.make(R_TOP, R_SUB, R_FA, content="deep")
        self.assertGreater(fn.utf8_len(R_FA), 255)
        self.assertGreater(len(self.p(R_TOP, R_SUB, R_FA)), 260)   # MAX_PATH を超える
        before = self.snapshot()

        code, out = self.run_real("-y", "-r", self.p(R_TOP))
        self.assertEqual(code, 0, out)
        self.assertIn("変更が必要な名前は残っていません", out)
        after = self.snapshot()
        for rel in after:
            for part in rel.rstrip("/").split(os.sep):
                self.assert_fits_real(part)
        self.assertEqual(sorted(v for v in before.values() if v),
                         sorted(v for v in after.values() if v))
        self.assertEqual(sum(1 for r in after if r.endswith(" (2).xlsx")), 1)

        code, out = self.run_real("--undo", "-y")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.snapshot(), before)

    def test_target_path_in_different_case(self):
        name = "Report_" + JP * 3 + ".txt"
        self.make("d", name)
        typed = "report_" + JP * 3 + ".TXT"      # 実際の名前と大文字小文字が違う
        code, out = self.run_real("-y", self.p("d", typed))
        self.assertEqual(code, 0, out)
        new, = self.names_in("d")
        self.assertTrue(new.startswith("Report_"), new)   # 実際の名前から作る
        self.assertTrue(new.endswith(".txt"), new)
        self.assert_fits_real(new)

    def test_same_folder_given_in_different_case(self):
        # 同じフォルダを大文字小文字の違うパスで指定しても、1つのフォルダとして衝突を判定する
        self.make("d", R_FA, content="A")
        self.make("d", R_FB, content="B")
        other = os.path.join(self.tmp.name, "WORK", "D", R_FB)
        code, out = self.run_real("-y", self.p("d", R_FA), other)
        self.assertEqual(code, 0, out)
        names = self.names_in("d")
        self.assertEqual(len(names), 2, names)
        self.assertEqual(sum(1 for n in names if n.endswith(" (2).xlsx")), 1, names)

    def test_case_only_collision_with_existing(self):
        target = "ABC" + JP * 3 + ".txt"
        desired, = names(files(target))
        existing = "abc" + desired[3:]           # 切り詰めた名前と大文字小文字だけが違う
        self.make("d", target, content="t")
        self.make("d", existing, content="e")
        code, out = self.run_real("-y", self.p("d", target))
        self.assertEqual(code, 0, out)
        names_ = self.names_in("d")
        self.assertIn(existing, names_)
        new, = [n for n in names_ if n != existing]
        self.assertTrue(new.startswith("ABC") and new.endswith(" (2).txt"), new)
        self.assertEqual(self.read("d", existing), "e")
        self.assertEqual(self.read("d", new), "t")

    def test_wildcard_expanded_by_fitname(self):
        self.make("d", JP * 3 + "_1.txt")
        self.make("d", JP * 3 + "_2.txt")
        self.make("d", JP * 3 + ".md")
        code, out = self.run_real("-y", self.p("d", "*.txt"))
        self.assertEqual(code, 0, out)
        names_ = self.names_in("d")
        self.assertIn(JP * 3 + ".md", names_)           # 一致しないものはそのまま
        self.assertNotIn(JP * 3 + "_1.txt", names_)
        self.assertNotIn(JP * 3 + "_2.txt", names_)

    def test_junction_is_renamed_but_not_followed(self):
        import _winapi
        outside = os.path.join(self.tmp.name, "outside")
        os.mkdir(outside)
        with open(os.path.join(outside, JP * 3 + ".txt"), "w", encoding="utf-8") as f:
            f.write("o")
        _makedirs(self.p("d"))
        _winapi.CreateJunction(outside, self.p("d", JP * 3 + "_jn"))
        plan = fn.build_plan([self.p("d")], OPTS, fn.Scope(recursive=True, contents_only=True))
        self.assertEqual([it.old for it in plan.items], [JP * 3 + "_jn"])
        code, out = self.run_real("-y", "-r", "-c", self.p("d"))
        self.assertEqual(code, 0, out)
        self.assertEqual(os.listdir(outside), [JP * 3 + ".txt"])

    def test_open_file_is_reported_and_others_continue(self):
        other = JP * 3 + "_other.txt"
        self.make("d", R_FA, content="A")
        self.make("d", other, content="o")
        with open(fn.lp(self.p("d", R_FA)), encoding="utf-8"):
            code, out = self.run_real("-y", "-c", self.p("d"))
        self.assertEqual(code, 1, out)
        self.assertIn("失敗: 1 件", out)
        self.assertIn("再確認は省略", out)
        names_ = self.names_in("d")
        self.assertIn(R_FA, names_)           # 開いていたものは変わらない
        self.assertNotIn(other, names_)       # 他は変わる
        code, out = self.run_real("--undo", "-y")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.names_in("d"), sorted([R_FA, other]))

    def test_folder_with_open_file_is_not_renamed(self):
        self.make(R_TOP, "memo.txt")
        with open(fn.lp(self.p(R_TOP, "memo.txt")), encoding="utf-8"):
            code, out = self.run_real("-y", "-d", self.p(R_TOP))
        self.assertEqual(code, 1, out)
        self.assertIn(R_TOP, self.names_in())

    def test_current_folder_is_not_renamed(self):
        self.make(R_TOP, "sub", "f.txt")
        for cwd in (self.p(R_TOP), self.p(R_TOP, "sub")):
            with self.subTest(cwd=os.path.relpath(cwd, self.work)):
                os.chdir(cwd)
                try:
                    code, out = self.run_real("-y", "-d", self.p(R_TOP))
                finally:
                    os.chdir(self._cwd)
                self.assertEqual(code, 1, out)
                self.assertIn(R_TOP, self.names_in())


FITNAME_PY = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fitname.py")


class TestOutputEncoding(unittest.TestCase):
    """出力をファイルやパイプに書き出すときの文字コード。

    Windows では、書き出し先がコンソールでなければ ANSI コードページ
    (日本語版は cp932、英語版は cp1252) が使われる。PYTHONIOENCODING で
    それぞれを再現し、書き出せない文字があっても止まらないことを確かめる。
    """

    # 絵文字は cp932 にない。日本語は cp1252 にない
    NAME = JP * 2 + "\U0001F389.txt"           # 248 バイト

    def setUp(self):
        self.tmp = _TempDir()
        self.work = os.path.join(self.tmp.name, "work")
        os.mkdir(self.work)
        with open(os.path.join(self.work, self.NAME), "w", encoding="utf-8") as f:
            f.write("x")

    def tearDown(self):
        self.tmp.cleanup()

    def run_fitname(self, encoding):
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = encoding
        env["FITNAME_LOG_DIR"] = os.path.join(self.tmp.name, "logs")
        env.pop("PYTHONUTF8", None)
        proc = subprocess.run(
            [sys.executable, FITNAME_PY, "-n", "--max-bytes", "100",
             os.path.join(self.work, self.NAME)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode(encoding, "replace"))
        return proc.stdout.decode(encoding)

    def test_cp932(self):
        out = self.run_fitname("cp932")
        self.assertIn(JP[:10], out)                 # 日本語はそのまま書ける
        self.assertIn("\\U0001f389", out)          # cp932 にない文字は \UXXXXXXXX になる
        self.assertIn("変更: 1 件", out)

    def test_cp1252(self):
        out = self.run_fitname("cp1252")
        self.assertNotIn(JP[:10], out)
        self.assertIn("\\u682a", out)              # 「株」が \uXXXX になる

    def test_utf8(self):
        out = self.run_fitname("utf-8")
        self.assertIn(self.NAME, out)


if __name__ == "__main__":
    unittest.main()
