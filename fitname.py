#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""fitname: Windows 上の長い日本語ファイル名を Linux / macOS でも扱える名前に整える.

フォルダ構造はそのまま、名前だけを次のルールで直す。

  1. Unicode を NFC に正規化する (macOS 由来の分解された濁点などをまとめる)
  2. どれかの OS で使えない文字 (\\ / : * ? " < > | と制御文字) を全角に置き換える
  3. 末尾の空白とドットを取り除き、Windows の予約名 (CON, NUL など) を避ける
  4. UTF-8 で --max-bytes バイトを超える名前を、拡張子を残して切り詰める
  5. 同じフォルダ内で名前が衝突するときだけ " (2)" のような番号を付ける
     (大文字と小文字の違い、NFC と NFD の違いも衝突として扱う)

使い方:
    fitname ファイル              ファイルを1つ変える
    fitname フォルダ              フォルダ名と、その直下を変える
    fitname -r フォルダ           フォルダ名と、配下すべてを変える
    fitname -d フォルダ           フォルダ名だけを変える
    fitname -c [-r] フォルダ      フォルダ名は変えず、中だけを変える
    fitname -n ...                変更予定を表示するだけ
    fitname --undo [ログ]         元に戻す (ログを省略すると最新のログ)

標準ライブラリだけで動く (Python 3.8 以上)。
"""

from __future__ import annotations

import argparse
import csv
import datetime as _dt
import fnmatch
import glob
import json
import os
import re
import sys
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from pathlib import PurePath
from typing import Dict, List, Optional, Sequence, Set, Tuple

__version__ = "0.2.0"

LOG_FORMAT = "fitname-log"
LOG_VERSION = 2
SUPPORTED_LOG_VERSIONS = (1, 2)

DEFAULT_MAX_BYTES = 240
DEFAULT_MAX_PATH_BYTES = 900
DEFAULT_NUMBER_FORMAT = " ({n})"
LIMIT_MAX_BYTES = 255
MIN_MAX_BYTES = 32
MIN_STEM_BYTES = 12   # 拡張子を残すと本体がこれ未満になる場合、拡張子扱いをやめる
MAX_NUMBER = 9999

# Windows / macOS / Linux のいずれかで名前に使えない文字と、その全角の代替
_FULLWIDTH = {
    "\\": "\uff3c", "/": "\uff0f", ":": "\uff1a", "*": "\uff0a", "?": "\uff1f",
    '"': "\uff02", "<": "\uff1c", ">": "\uff1e", "|": "\uff5c",
}
_TRAIL = " ."
_WIN_RESERVED = re.compile(
    r"(?:CON|PRN|AUX|NUL|COM[0-9\u00b9\u00b2\u00b3]|LPT[0-9\u00b9\u00b2\u00b3])",
    re.IGNORECASE,
)
# 拡張子: 英数字で始まる 1〜10 文字。.tar.gz のような二重拡張子も1つとして扱う
_EXT_RE = re.compile(r"(?:\.[Tt][Aa][Rr])?\.[A-Za-z0-9][A-Za-z0-9_+-]{0,9}\Z")

_REPARSE_TAG_MOUNT_POINT = 0xA0000003


# ---------------------------------------------------------------------------
# オプション
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Options:
    max_bytes: int = DEFAULT_MAX_BYTES
    max_path_bytes: int = DEFAULT_MAX_PATH_BYTES
    number_format: str = DEFAULT_NUMBER_FORMAT
    marker: str = ""
    nfc: bool = True
    replace_char: Optional[str] = None   # None: 全角文字に置き換える
    exclude: Tuple[str, ...] = ()


class OptionError(ValueError):
    pass


def validate_options(opts: Options) -> None:
    if not (MIN_MAX_BYTES <= opts.max_bytes <= LIMIT_MAX_BYTES):
        raise OptionError(
            f"--max-bytes は {MIN_MAX_BYTES}〜{LIMIT_MAX_BYTES} の範囲で指定してください")
    if opts.max_path_bytes < 1:
        raise OptionError("--max-path-bytes は 1 以上で指定してください")
    if "{n}" not in opts.number_format:
        raise OptionError("--number-format には {n} を含めてください (例: ' ({n})')")
    try:
        sample = opts.number_format.format(n=MAX_NUMBER)
    except (KeyError, IndexError, ValueError) as ex:
        raise OptionError(f"--number-format が不正です: {ex}") from None
    for label, text in (("--number-format", sample),
                        ("--marker", opts.marker),
                        ("--replace-char", opts.replace_char or "")):
        if _replace_chars(text, None) != text or _has_surrogate(text):
            raise OptionError(f"{label} にファイル名に使えない文字が含まれています")
    if sample.endswith(tuple(_TRAIL)) or opts.marker.endswith(tuple(_TRAIL)):
        raise OptionError("--number-format と --marker は空白やドットで終わらせないでください")
    if utf8_len(opts.marker + sample) + MIN_STEM_BYTES > opts.max_bytes:
        raise OptionError("--marker と --number-format が長すぎます")


# ---------------------------------------------------------------------------
# 文字列処理
# ---------------------------------------------------------------------------

def utf8_len(s: str) -> int:
    """UTF-8 でのバイト数 (Linux / macOS でのファイル名の長さ)。"""
    return len(s.encode("utf-8", "surrogatepass"))


def _has_surrogate(s: str) -> bool:
    return any(0xD800 <= ord(c) <= 0xDFFF for c in s)


def _is_extend(ch: str) -> bool:
    """直前の文字と切り離してはいけない文字か (結合文字、異体字セレクタなど)。"""
    cp = ord(ch)
    return (
        unicodedata.category(ch) in ("Mn", "Me", "Mc")
        or 0xFE00 <= cp <= 0xFE0F          # 異体字セレクタ
        or 0xE0100 <= cp <= 0xE01EF        # 異体字セレクタ (IVS)
        or 0x1F3FB <= cp <= 0x1F3FF        # 肌の色の修飾子
        or 0xE0020 <= cp <= 0xE007F        # タグ文字
        or cp == 0x200D                    # ZWJ
    )


def _is_regional_indicator(ch: str) -> bool:
    return 0x1F1E6 <= ord(ch) <= 0x1F1FF


def graphemes(s: str) -> List[str]:
    """見た目の1文字 (書記素) ごとに分ける (簡易版)。

    結合文字 (分解された濁点を含む)、IVS、ZWJ でつながった絵文字、国旗を途中で切らない。
    """
    clusters: List[str] = []
    for ch in s:
        if clusters:
            last = clusters[-1]
            if (_is_extend(ch)
                    or last.endswith("\u200d")
                    or (_is_regional_indicator(ch) and len(last) == 1
                        and _is_regional_indicator(last))):
                clusters[-1] = last + ch
                continue
        clusters.append(ch)
    return clusters


def truncate_utf8(s: str, budget: int) -> str:
    """書記素の境界で、UTF-8 で budget バイト以内に切り詰める。"""
    out: List[str] = []
    used = 0
    for g in graphemes(s):
        b = utf8_len(g)
        if used + b > budget:
            break
        out.append(g)
        used += b
    return "".join(out)


def _replace_chars(s: str, replace_char: Optional[str]) -> str:
    out = []
    for c in s:
        if c in _FULLWIDTH:
            out.append(_FULLWIDTH[c] if replace_char is None else replace_char)
        elif ord(c) < 0x20 or ord(c) == 0x7F:
            out.append("_" if replace_char is None else replace_char)
        else:
            out.append(c)
    return "".join(out)


def sanitize(name: str, opts: Options) -> Tuple[str, List[str]]:
    """長さ以外の問題を直した名前と、直した理由の一覧を返す。"""
    reasons: List[str] = []
    s = name
    if _has_surrogate(s):
        s = "".join("_" if 0xD800 <= ord(c) <= 0xDFFF else c for c in s)
        reasons.append("不正な文字コード")
    if opts.nfc:
        t = unicodedata.normalize("NFC", s)
        if t != s:
            s = t
            reasons.append("NFC正規化")
    t = _replace_chars(s, opts.replace_char)
    if t != s:
        s = t
        reasons.append("使用不可文字")
    t = s.rstrip(_TRAIL)
    if t != s:
        s = t
        reasons.append("末尾の空白/ドット")
    if not s:
        s = "_"
        if not reasons:
            reasons.append("空の名前")
    head, dot, tail = s.partition(".")
    if _WIN_RESERVED.fullmatch(head.rstrip(" ")):
        s = head + "_" + dot + tail
        reasons.append("Windows予約名")
    return s, reasons


def split_ext(name: str, is_dir: bool) -> Tuple[str, str]:
    """(本体, 拡張子) に分ける。フォルダには拡張子を認めない。"""
    if is_dir:
        return name, ""
    m = _EXT_RE.search(name)
    if not m or m.start() == 0:
        return name, ""
    return name[:m.start()], name[m.start():]


def compose(stem: str, ext: str, suffix: str, opts: Options) -> Tuple[str, bool]:
    """本体 + 番号 + 拡張子を組み立て、長すぎれば本体を切り詰める。

    戻り値: (名前, 切り詰めたか)
    """
    name = stem + suffix + ext
    if utf8_len(name) <= opts.max_bytes:
        return name, False
    tail = suffix + ext
    budget = opts.max_bytes - utf8_len(opts.marker + tail)
    if budget < MIN_STEM_BYTES and ext:
        return compose(stem + ext, "", suffix, opts)
    cut = truncate_utf8(stem, budget).rstrip(_TRAIL + "\u3000")
    if not cut:
        cut = "_"
    return cut + opts.marker + tail, True


def name_key(s: str) -> str:
    """衝突判定用のキー。大文字と小文字、NFC と NFD の違いを同一視する。"""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", s).casefold())



# ---------------------------------------------------------------------------
# 1つのフォルダ内での名前の決定
# ---------------------------------------------------------------------------

@dataclass
class Entry:
    name: str
    is_dir: bool
    is_link: bool = False


@dataclass
class Decision:
    entry: Entry
    new: str
    reasons: List[str]

    @property
    def changed(self) -> bool:
        return self.new != self.entry.name


def resolve_names(entries: Sequence[Entry], opts: Options,
                  selected: Optional[Set[str]] = None) -> List[Decision]:
    """同じフォルダにある entries の新しい名前を決める。

    selected が与えられたときは、その名前のエントリだけを変更の対象にする。
    対象外のエントリは名前を変えず、衝突判定の相手としてだけ使う。

    - 対象外の名前、次に変更不要な名前を優先して残す
    - 新しい名前は、他のエントリの「現在の名前」とも衝突させない
      (実行順に関係なく、リネームが既存のファイルとぶつからないようにするため)
    - 衝突したときだけ番号を付ける。番号付きでも上限を超えるなら本体を切り詰める
    """
    prepared = []
    for e in entries:
        target = selected is None or e.name in selected
        if target:
            base, reasons = sanitize(e.name, opts)
            stem, ext = split_ext(base, e.is_dir)
            new, truncated = compose(stem, ext, "", opts)
            if truncated:
                reasons.append("切り詰め")
        else:
            stem, ext, new, reasons = e.name, "", e.name, []
        prepared.append((e, target, stem, ext, new, reasons))

    orig_keys = Counter(name_key(e.name) for e in entries)
    order = sorted(range(len(prepared)),
                   key=lambda i: (prepared[i][1], prepared[i][4] != prepared[i][0].name,
                                  prepared[i][0].name))
    assigned = set()
    result: List[Optional[Decision]] = [None] * len(prepared)
    for i in order:
        e, target, stem, ext, cand, reasons = prepared[i]
        own_key = name_key(e.name)
        if not target:
            assigned.add(own_key)
            result[i] = Decision(e, e.name, [])
            continue
        n = 1
        while True:
            k = name_key(cand)
            others = orig_keys[k] - (1 if k == own_key else 0)
            if k not in assigned and (cand == e.name or others == 0):
                break
            n += 1
            if n > MAX_NUMBER:
                raise RuntimeError(f"番号が上限 {MAX_NUMBER} を超えました: {e.name!r}")
            cand, truncated = compose(stem, ext, opts.number_format.format(n=n), opts)
            if truncated and "切り詰め" not in reasons:
                reasons.append("切り詰め")
        if n > 1:
            reasons.append("重複のため番号付与")
        assigned.add(k)
        result[i] = Decision(e, cand, reasons)
    return result  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# ファイルシステム
# ---------------------------------------------------------------------------

def lp(path: str) -> str:
    """Windows で 260 文字を超えるパスを扱えるよう \\\\?\\ を付ける。"""
    if os.name != "nt":
        return path
    path = os.path.abspath(path)
    if path.startswith("\\\\?\\"):
        return path
    if path.startswith("\\\\"):
        return "\\\\?\\UNC\\" + path[2:]
    return "\\\\?\\" + path


def _is_link(de: os.DirEntry) -> bool:
    """シンボリックリンクとジャンクション (中をたどらないもの) か。"""
    if de.is_symlink():
        return True
    is_junction = getattr(de, "is_junction", None)   # Python 3.12 以降
    if is_junction is not None:
        return bool(is_junction())
    tag = getattr(de.stat(follow_symlinks=False), "st_reparse_tag", 0)
    return tag == _REPARSE_TAG_MOUNT_POINT


def _same_entry(a: str, b: str) -> bool:
    try:
        sa, sb = os.lstat(a), os.lstat(b)
    except OSError:
        return False
    return sa.st_ino != 0 and (sa.st_dev, sa.st_ino) == (sb.st_dev, sb.st_ino)


def _parts(path: str) -> Tuple[str, ...]:
    return PurePath(path).parts


class _Scanner:
    """フォルダの一覧と、フォルダの同一性を表すキーをキャッシュする。

    同じフォルダが大文字小文字の違う別のパスで指定されても、同じフォルダとして
    扱えるよう、キーには (デバイス, inode) を使う。
    """

    def __init__(self, errors: List[str]):
        self.errors = errors
        self._keys: Dict[str, tuple] = {}
        self._lists: Dict[tuple, Optional[List[Entry]]] = {}
        self._names: Dict[tuple, Set[str]] = {}

    def key(self, path: str) -> tuple:
        k = self._keys.get(path)
        if k is None:
            st = os.stat(lp(path))
            if st.st_ino:
                k = (st.st_dev, st.st_ino)
            else:
                k = ("path", os.path.normcase(os.path.abspath(path)))
            self._keys[path] = k
        return k

    def names(self, key: tuple) -> Optional[Set[str]]:
        return self._names.get(key)

    def list(self, path: str) -> Optional[List[Entry]]:
        try:
            k = self.key(path)
        except OSError as ex:
            self.errors.append(f"{path}: 読み取れません ({ex.strerror or ex})")
            return None
        if k in self._lists:
            return self._lists[k]
        try:
            with os.scandir(lp(path)) as it:
                raw = list(it)
        except OSError as ex:
            self.errors.append(f"{path}: 読み取れません ({ex.strerror or ex})")
            self._lists[k] = None
            return None
        entries: List[Entry] = []
        for de in raw:
            try:
                is_link = _is_link(de)
                is_dir = de.is_dir(follow_symlinks=False)
            except OSError as ex:
                self.errors.append(
                    f"{os.path.join(path, de.name)}: 情報を取得できません ({ex.strerror or ex})")
                continue
            entries.append(Entry(de.name, is_dir, is_link))
        entries.sort(key=lambda e: e.name)
        self._lists[k] = entries
        self._names[k] = {e.name for e in entries}
        return entries


# ---------------------------------------------------------------------------
# 対象の選択と計画
# ---------------------------------------------------------------------------

class TargetError(ValueError):
    pass


@dataclass(frozen=True)
class Scope:
    """どこまでを変更の対象にするか。"""
    recursive: bool = False        # -r: フォルダの配下すべて
    directory_only: bool = False   # -d: フォルダ自身の名前だけ
    contents_only: bool = False    # -c: フォルダの中だけ (フォルダ自身は変えない)
    type: Optional[str] = None     # "f": ファイルだけ / "d": フォルダだけ

    def accepts(self, is_dir: bool) -> bool:
        return self.type is None or (self.type == "d") == is_dir


def validate_scope(scope: Scope) -> None:
    if scope.directory_only and scope.recursive:
        raise OptionError("-d と -r は同時に指定できません")
    if scope.directory_only and scope.contents_only:
        raise OptionError("-d と -c は同時に指定できません")
    if scope.type not in (None, "f", "d"):
        raise OptionError("--type には f か d を指定してください")


def expand_args(args: Sequence[str], windows: Optional[bool] = None) -> List[str]:
    """Windows ではシェルがワイルドカードを展開しないので、ここで展開する。

    Windows のファイル名には * と ? を使えないので、本物の名前と取り違えることはない。
    [ ] はファイル名によく使われる ([重要] など) ので、ワイルドカードとして扱わない。
    """
    if windows is None:
        windows = os.name == "nt"
    out: List[str] = []
    for a in args:
        if windows and ("*" in a or "?" in a):
            pattern = a.replace("[", "[[]")
            try:
                # 3.10 以前は下の except で代わりの処理に切り替える
                matches = glob.glob(pattern, include_hidden=True)  # type: ignore[call-arg]  # novermin
            except TypeError:   # Python 3.10 以前
                matches = glob.glob(pattern)
            if not matches:
                raise TargetError(f"一致するものがありません: {a}")
            out.extend(sorted(matches))
        else:
            out.append(a)
    return out


@dataclass
class _Target:
    raw: str
    path: str                # 絶対パス (最後の要素は実際の名前)
    parent: Optional[str]
    name: Optional[str]
    is_dir: bool             # リンクでないフォルダ
    root_like: bool          # . / .. / ドライブのルートなど (名前を変えられない)


def _resolve_target(raw: str, sc: _Scanner) -> _Target:
    path = os.path.abspath(raw)
    if not os.path.lexists(lp(path)):
        raise TargetError(f"見つかりません: {raw}")
    last = os.path.basename(os.path.normpath(raw))
    if last in ("", ".", "..") or os.path.dirname(path) == path:
        if not os.path.isdir(lp(path)):
            raise TargetError(f"フォルダではありません: {raw}")
        return _Target(raw, path, None, None, True, True)
    parent, name = os.path.split(path)
    entries = sc.list(parent)
    if entries is None:
        raise TargetError(f"親フォルダを読み取れません: {parent}")
    match = next((e for e in entries if e.name == name), None)
    if match is None:
        # 大文字小文字が実際の名前と違う (Windows / macOS) 場合
        key = name_key(name)
        for e in entries:
            if name_key(e.name) == key and _same_entry(lp(os.path.join(parent, e.name)), lp(path)):
                match = e
                break
    if match is None:
        raise TargetError(f"見つかりません: {raw}")
    return _Target(raw, os.path.join(parent, match.name), parent, match.name,
                   match.is_dir and not match.is_link, False)


@dataclass
class RenameItem:
    parent: str        # 親フォルダの絶対パス (実行時点のもの)
    old: str
    new: str
    is_dir: bool
    reasons: List[str]
    display: str       # 表示用のパス (基準フォルダからの相対パス)

    @property
    def depth(self) -> int:
        return len(_parts(self.parent))


@dataclass
class Plan:
    base: Optional[str]                  # 表示の基準フォルダ
    targets: List[str]
    items: List[RenameItem] = field(default_factory=list)
    path_warnings: List[Tuple[str, int]] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    considered: int = 0                  # 対象になった名前の数
    targets_after: List[str] = field(default_factory=list)   # 実行後の対象のパス


def build_plan(paths: Sequence[str], opts: Options, scope: Scope = Scope()) -> Plan:
    """paths を起点に対象を選び、リネーム計画を作る (何も変更しない)。

    存在しないパスや矛盾する指定があれば、計画を作る前に TargetError を送出する。
    """
    if not paths:
        raise TargetError("パスを指定してください")
    errors: List[str] = []
    sc = _Scanner(errors)
    targets = [_resolve_target(p, sc) for p in paths]
    for t in targets:
        if t.root_like and scope.directory_only:
            raise TargetError(f"{t.raw}: この場所の名前は変更できないため、-d は使えません")
        if scope.contents_only and not t.is_dir:
            raise TargetError(f"{t.raw}: -c はフォルダにだけ指定できます")

    selected: Dict[tuple, Tuple[str, Set[str]]] = {}        # フォルダ -> (パス, 対象の名前)
    covered: Dict[Tuple[tuple, str], Tuple[str, str, str]] = {}   # パス長を確認するもの
    anchors: List[str] = []

    def select(d: str, name: str) -> None:
        selected.setdefault(sc.key(d), (d, set()))[1].add(name)

    def cover(d: str, name: str, anchor: str) -> None:
        k = (sc.key(d), name)
        prev = covered.get(k)
        if prev is None or len(_parts(anchor)) < len(_parts(prev[2])):
            covered[k] = (d, name, anchor)

    for t in targets:
        contents = t.is_dir and (scope.contents_only or t.root_like)
        anchor = t.path if contents else t.parent
        assert anchor is not None
        anchors.append(anchor)
        if not contents:
            assert t.parent is not None and t.name is not None
            cover(t.parent, t.name, anchor)
            if scope.accepts(t.is_dir):
                select(t.parent, t.name)
        if not t.is_dir or scope.directory_only:
            continue
        stack = [t.path]
        while stack:
            d = stack.pop()
            entries = sc.list(d)
            if entries is None:
                continue
            for e in entries:
                if any(fnmatch.fnmatch(e.name, pat) for pat in opts.exclude):
                    continue
                cover(d, e.name, anchor)
                if scope.accepts(e.is_dir):
                    select(d, e.name)
                if scope.recursive and e.is_dir and not e.is_link:
                    stack.append(os.path.join(d, e.name))

    try:
        base: Optional[str] = os.path.commonpath(anchors)
    except ValueError:   # Windows で別のドライブ
        base = None
    plan = Plan(base, [t.path for t in targets], errors=errors)

    exact: Dict[Tuple[tuple, str], str] = {}
    fuzzy: Dict[Tuple[tuple, str], str] = {}
    for k, (d, names) in sorted(selected.items(), key=lambda kv: _parts(kv[1][0])):
        entries = sc.list(d)
        if entries is None:
            continue
        for dec in resolve_names(entries, opts, names):
            if dec.entry.name not in names:
                continue
            plan.considered += 1
            if not dec.changed:
                continue
            full = os.path.join(d, dec.entry.name)
            plan.items.append(RenameItem(d, dec.entry.name, dec.new, dec.entry.is_dir,
                                         dec.reasons, _display(full, base)))
            exact[(k, dec.entry.name)] = dec.new
            fuzzy[(k, name_key(dec.entry.name))] = dec.new
    plan.items.sort(key=lambda it: _parts(os.path.join(it.parent, it.old)))

    memo: Dict[str, str] = {}

    def translate(path: str) -> str:
        """計画どおりに変更した後のパスを求める。"""
        if path in memo:
            return memo[path]
        parent, name = os.path.split(path)
        if not name or parent == path:
            memo[path] = path
            return path
        new = name
        try:
            k: Optional[tuple] = sc.key(parent)
        except OSError:
            k = None
        if k is not None:
            if (k, name) in exact:
                new = exact[(k, name)]
            else:
                names = sc.names(k)
                if names is not None and name not in names:
                    new = fuzzy.get((k, name_key(name)), name)
        result = os.path.join(translate(parent), new)
        memo[path] = result
        return result

    for d, name, anchor in covered.values():
        rel = os.path.relpath(translate(os.path.join(d, name)), translate(anchor))
        n = utf8_len("/".join(_parts(rel)))
        if n > opts.max_path_bytes:
            plan.path_warnings.append((rel, n))
    plan.path_warnings.sort(key=lambda w: _parts(w[0]))
    plan.targets_after = [t.raw if t.root_like else translate(t.path) for t in targets]
    return plan


def _display(path: str, base: Optional[str]) -> str:
    if base is None:
        return path
    try:
        return os.path.relpath(path, base)
    except ValueError:
        return path


# ---------------------------------------------------------------------------
# 実行とログ
# ---------------------------------------------------------------------------

@dataclass
class Op:
    parent: str
    src: str
    dst: str
    is_dir: bool


def _rename_one(src: str, dst: str) -> Optional[str]:
    s, d = lp(src), lp(dst)
    try:
        if not os.path.lexists(s):
            return "元のファイルが見つかりません"
        if os.path.lexists(d) and not _same_entry(s, d):
            return "変更先の名前が既に存在します"
        os.rename(s, d)
    except OSError as ex:
        return str(ex.strerror or ex)
    return None


def run_ops(ops: Sequence[Op], log_path: str, header: dict) -> Tuple[int, List[str]]:
    """ops を順にリネームし、成功したものを1件ずつログに書く。"""
    done = 0
    errors: List[str] = []
    with open(log_path, "x", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(header) + "\n")
        f.flush()
        for op in ops:
            src = os.path.join(op.parent, op.src)
            err = _rename_one(src, os.path.join(op.parent, op.dst))
            if err:
                errors.append(f"{src}: {err}")
                continue
            # ensure_ascii=True: 不正な文字コードを含む名前も確実に記録できるようにする
            f.write(json.dumps({"parent": op.parent, "old": op.src,
                                "new": op.dst, "dir": op.is_dir}) + "\n")
            f.flush()
            os.fsync(f.fileno())
            done += 1
    return done, errors


def plan_to_ops(plan: Plan) -> List[Op]:
    """深い階層から順に並べる。子を先に変えれば、親のパスが変わる前に処理できる。"""
    items = sorted(plan.items, key=lambda it: -it.depth)
    return [Op(it.parent, it.old, it.new, it.is_dir) for it in items]


def load_log(path: str) -> Tuple[dict, List[dict], bool]:
    """戻り値: (ヘッダ, レコード, 最終行が壊れていたか)"""
    with open(path, encoding="utf-8") as f:
        lines = [ln for ln in f.read().split("\n") if ln.strip()]
    if not lines:
        raise ValueError("ログが空です")
    header = json.loads(lines[0])
    if header.get("format") != LOG_FORMAT:
        raise ValueError("fitname のログではありません")
    if header.get("version") not in SUPPORTED_LOG_VERSIONS:
        raise ValueError(f"未対応のログのバージョンです: {header.get('version')}")
    records = []
    broken_tail = False
    for i, ln in enumerate(lines[1:], start=2):
        try:
            records.append(json.loads(ln))
        except json.JSONDecodeError:
            if i == len(lines):   # 書き込み中に中断された最終行
                broken_tail = True
                break
            raise ValueError(f"ログの {i} 行目が壊れています") from None
    return header, records, broken_tail


def undo_ops(records: Sequence[dict]) -> List[Op]:
    """逆順 (浅い階層から) に戻す。親が元の名前に戻ってから子を戻すことになる。"""
    return [Op(r["parent"], r["new"], r["old"], bool(r.get("dir"))) for r in reversed(records)]


def log_dir() -> str:
    """ログの保存先。環境変数 FITNAME_LOG_DIR で変更できる。"""
    env = os.environ.get("FITNAME_LOG_DIR")
    if env:
        return env
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser(r"~\AppData\Local")
    else:
        base = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return os.path.join(base, "fitname", "logs")


def new_log_path(kind: str) -> str:
    d = log_dir()
    os.makedirs(d, exist_ok=True)
    stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    return os.path.join(d, f"{stamp}-{kind}.jsonl")


def latest_log() -> str:
    d = log_dir()
    logs = sorted(n for n in os.listdir(d) if n.endswith(".jsonl")) if os.path.isdir(d) else []
    if not logs:
        raise FileNotFoundError(f"ログがありません: {d}")
    return os.path.join(d, logs[-1])


def _check_log_path(path: str) -> None:
    """リネームを始める前に、ログを書けることを確かめる。"""
    if os.path.lexists(path):
        raise FileExistsError(f"ログファイルが既に存在します: {path}")
    directory = os.path.dirname(os.path.abspath(path))
    if not os.path.isdir(directory):
        raise FileNotFoundError(f"ログの保存先フォルダがありません: {directory}")


def _header(kind: str, targets: Sequence[str], **extra) -> dict:
    h = {"format": LOG_FORMAT, "version": LOG_VERSION, "kind": kind, "targets": list(targets),
         "created": _dt.datetime.now().astimezone().isoformat(timespec="seconds"),
         "tool_version": __version__}
    h.update(extra)
    return h


# ---------------------------------------------------------------------------
# 出力
# ---------------------------------------------------------------------------

def _setup_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="backslashreplace")  # type: ignore[attr-defined]
        except (AttributeError, ValueError):
            pass


def print_plan(plan: Plan, opts: Options, quiet: bool) -> None:
    if not quiet:
        for it in plan.items:
            kind = "D" if it.is_dir else "F"
            print(f"[{kind}] {it.display}")
            print(f"    → {it.new}")
            print(f"      ({', '.join(it.reasons)}; {utf8_len(it.old)}B → {utf8_len(it.new)}B)")
        if plan.items:
            print()
    count = Counter()
    for it in plan.items:
        for r in it.reasons:
            count[r] += 1
    n_dir = sum(1 for it in plan.items if it.is_dir)
    if plan.base:
        print(f"基準フォルダ: {plan.base}")
    print(f"対象: {plan.considered} 件 / 変更: {len(plan.items)} 件 "
          f"(フォルダ {n_dir}, ファイル {len(plan.items) - n_dir})")
    if count:
        print("  内訳: " + ", ".join(f"{k} {v}" for k, v in count.most_common()))
    if plan.path_warnings:
        print(f"警告: 変更後もパスが {opts.max_path_bytes} バイトを超えるもの: "
              f"{len(plan.path_warnings)} 件 (macOS ではパス全体の上限が 1024 バイト)")
        for rel, n in plan.path_warnings[:10]:
            print(f"  {n}B  {rel}")
        if len(plan.path_warnings) > 10:
            print("  ... (すべて見るには --report を指定してください)")
    if plan.errors:
        print(f"読み取りエラー: {len(plan.errors)} 件")
        for e in plan.errors:
            print(f"  {e}")


def write_report(plan: Plan, path: str) -> None:
    """Excel でそのまま開けるよう BOM 付き UTF-8 の TSV で書く。"""
    with open(path, "w", encoding="utf-8-sig", errors="backslashreplace", newline="") as f:
        w = csv.writer(f, delimiter="\t", lineterminator="\r\n")
        w.writerow(["種別", "元のパス", "新しい名前", "理由", "元のバイト数", "新しいバイト数"])
        for it in plan.items:
            w.writerow(["フォルダ" if it.is_dir else "ファイル", it.display, it.new,
                        " / ".join(it.reasons), utf8_len(it.old), utf8_len(it.new)])
        for rel, n in plan.path_warnings:
            w.writerow(["警告: パス長", rel, "", f"変更後のパスが {n} バイト", "", n])
        for e in plan.errors:
            w.writerow(["エラー", e, "", "", "", ""])


def _confirm(message: str, yes: bool) -> bool:
    if yes:
        return True
    if not sys.stdin or not sys.stdin.isatty():
        print("確認できないため中止しました (確認なしで実行するには -y を指定してください)")
        return False
    try:
        answer = input(f"{message} [y/N]: ")
    except EOFError:
        return False
    return answer.strip().lower() in ("y", "yes")


def _print_errors(errors: Sequence[str]) -> None:
    if errors:
        print(f"失敗: {len(errors)} 件")
        for e in errors:
            print(f"  {e}")


# ---------------------------------------------------------------------------
# コマンド
# ---------------------------------------------------------------------------

def cmd_rename(args: argparse.Namespace, opts: Options, scope: Scope) -> int:
    plan = build_plan(expand_args(args.paths), opts, scope)
    print_plan(plan, opts, args.quiet)
    if args.report:
        write_report(plan, args.report)
        print(f"レポート: {os.path.abspath(args.report)}")
    status = 1 if plan.errors else 0
    if not plan.items:
        print("変更が必要な名前はありません。")
        return status
    if args.dry_run:
        return status
    log_path = args.log or new_log_path("apply")
    _check_log_path(log_path)
    if not _confirm(f"{len(plan.items)} 件の名前を変更します。よろしいですか?", args.yes):
        print("中止しました。")
        return 1
    done, errors = run_ops(plan_to_ops(plan), log_path, _header("apply", plan.targets))
    print(f"変更しました: {done} 件")
    print(f"ログ: {os.path.abspath(log_path)}")
    print(f"  元に戻すには: fitname --undo \"{os.path.abspath(log_path)}\"")
    _print_errors(errors)
    if errors:
        print("失敗があったため、再確認は省略しました。")
        return 1

    try:
        remaining = build_plan(plan.targets_after, opts, scope)
    except (TargetError, OSError) as ex:
        print(f"再確認できませんでした: {ex}")
        return 1
    if remaining.items:
        print(f"再確認: まだ変更が必要な名前が {len(remaining.items)} 件あります")
        return 1
    print("再確認: 変更が必要な名前は残っていません")
    return status


def cmd_undo(args: argparse.Namespace) -> int:
    log = args.undo or latest_log()
    header, records, broken_tail = load_log(log)
    if broken_tail:
        print("注意: ログの最終行が壊れていたため無視しました (書き込み中に中断された可能性があります)")
    ops = undo_ops(records)
    targets = header.get("targets") or [header.get("root", "")]
    print(f"ログ: {os.path.abspath(log)}")
    print(f"  種類: {header.get('kind')} / 作成: {header.get('created')}")
    for t in targets:
        print(f"  対象: {t}")
    if not args.quiet:
        for op in ops:
            print(f"  {os.path.join(op.parent, op.src)}")
            print(f"    → {op.dst}")
    if not ops:
        print("戻す変更はありません。")
        return 0
    if args.dry_run:
        return 0
    log_path = args.log or new_log_path("undo")
    _check_log_path(log_path)
    if not _confirm(f"{len(ops)} 件の名前を元に戻します。よろしいですか?", args.yes):
        print("中止しました。")
        return 1
    done, errors = run_ops(ops, log_path, _header("undo", targets, undo_of=os.path.abspath(log)))
    print(f"元に戻しました: {done} 件")
    print(f"ログ: {os.path.abspath(log_path)}")
    _print_errors(errors)
    return 1 if errors else 0


_EPILOG = """\
例:
  fitname D:\\資料\\長い名前.xlsx         ファイルを1つ変える
  fitname -d D:\\資料\\長いフォルダ        フォルダ名だけ変える
  fitname D:\\資料\\フォルダ               フォルダ名と、その直下を変える
  fitname -r D:\\資料\\フォルダ            フォルダ名と、配下すべてを変える
  fitname -r -c D:\\資料\\フォルダ         配下すべてを変える (フォルダ名はそのまま)
  fitname -n -r D:\\資料\\フォルダ         変更予定を表示するだけ
  fitname --undo                         直前の変更を元に戻す
"""


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="fitname",
        usage="%(prog)s [オプション] パス [パス ...]\n       %(prog)s --undo [ログ]",
        description="長い日本語ファイル名を Linux / macOS でも扱える名前に整えます。",
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("paths", nargs="*", metavar="パス",
                   help="対象のファイルまたはフォルダ (複数可。Windows ではワイルドカード可)")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    g = p.add_argument_group("対象の範囲 (既定: 指定したもの自身と、フォルダならその直下)")
    g.add_argument("-r", "--recursive", action="store_true", help="フォルダの配下すべてを対象にする")
    g.add_argument("-d", "--directory", action="store_true",
                   help="フォルダ自身の名前だけを変え、中は見ない")
    g.add_argument("-c", "--contents", action="store_true",
                   help="フォルダ自身の名前は変えず、中だけを対象にする")
    g.add_argument("--type", choices=("f", "d"), help="f: ファイルだけ / d: フォルダだけを対象にする")
    g.add_argument("--exclude", action="append", metavar="PATTERN",
                   help="この名前 (ワイルドカード可) は変更せず、中もたどらない。複数指定できる")

    r = p.add_argument_group("実行")
    r.add_argument("-n", "--dry-run", action="store_true", help="変更予定を表示するだけで、何も変更しない")
    r.add_argument("-y", "--yes", action="store_true", help="確認せずに実行する")
    r.add_argument("--undo", nargs="?", const="", metavar="ログ",
                   help="ログを使って元に戻す。ログを省略すると最新のログを使う")
    r.add_argument("--log", metavar="FILE", help="ログの保存先 (既定は fitname のログフォルダ)")
    r.add_argument("--report", metavar="FILE", help="変更予定を TSV に書き出す")
    r.add_argument("-q", "--quiet", action="store_true", help="1件ごとの表示を省く")

    n = p.add_argument_group("名前の規則")
    n.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES,
                   help=f"ファイル名の上限 (UTF-8 のバイト数, 既定 {DEFAULT_MAX_BYTES})")
    n.add_argument("--max-path-bytes", type=int, default=DEFAULT_MAX_PATH_BYTES,
                   help=f"この値を超える相対パスを警告する (既定 {DEFAULT_MAX_PATH_BYTES})")
    n.add_argument("--number-format", default=DEFAULT_NUMBER_FORMAT,
                   help="衝突したときの番号の形式 (既定 ' ({n})')")
    n.add_argument("--marker", default="",
                   help="切り詰めた名前の末尾 (拡張子の前) に付ける印 (例: '…')")
    n.add_argument("--no-nfc", action="store_true", help="NFC 正規化をしない")
    n.add_argument("--replace-char", default=None,
                   help="使えない文字をこの文字に置き換える (既定は全角文字に置き換え)")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    _setup_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.undo is not None:
            if args.paths:
                raise OptionError("--undo とパスは同時に指定できません")
            return cmd_undo(args)
        if not args.paths:
            parser.print_usage(sys.stderr)
            raise OptionError("パスを指定してください")
        opts = Options(max_bytes=args.max_bytes, max_path_bytes=args.max_path_bytes,
                       number_format=args.number_format, marker=args.marker,
                       nfc=not args.no_nfc, replace_char=args.replace_char,
                       exclude=tuple(args.exclude or ()))
        scope = Scope(recursive=args.recursive, directory_only=args.directory,
                      contents_only=args.contents, type=args.type)
        validate_options(opts)
        validate_scope(scope)
        return cmd_rename(args, opts, scope)
    except (OptionError, TargetError, FileNotFoundError, FileExistsError, ValueError) as ex:
        print(f"エラー: {ex}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\n中断しました", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
