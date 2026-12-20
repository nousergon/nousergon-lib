"""Index the tracked files a Python test module can read.

The index follows imports, named paths, directory enumerations, and shell
scripts referenced by a test. A dependency is specific if it names a file,
names a nested directory, or enumerates a directory below the repository root.
The index does not execute source code. Paths assembled only at runtime may
be absent from its results.
"""

from __future__ import annotations

import ast
import re
import shutil
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

_GIT = shutil.which("git")
_TEST_NAME = re.compile(r"^(test_.*|.*_test)\.py$")
_TEST_ROOTS = ("tests",)
_IMPORT_ROOTS = ("src", "tests")
#: A quoted relative path with at least one ``/``.
_PATH_LITERAL = re.compile(r"""["']([A-Za-z0-9_.][A-Za-z0-9_.\-]*(?:/[A-Za-z0-9_.\-]+)+)/?["']""")
#: A ``/ "a" / "b"`` pathlib join chain (its left operand is usually a variable).
_JOIN_CHAIN = re.compile(r"""((?:/\s*["'][A-Za-z0-9_.\-]+["']\s*)+)""")
_SEGMENT = re.compile(r"""["']([A-Za-z0-9_.\-]+)["']""")
#: Any single-segment quoted name (a top-level entry or a sibling filename).
_BARE_NAME = re.compile(r"""["']([A-Za-z0-9_.][A-Za-z0-9_.\-]*)["']""")
_ENUMERATES = re.compile(r"\b(r?glob|iterdir|listdir|scandir|walk)\(")
#: Any path-shaped token in a shell script ("${REPO}/data/item.yaml",
#: "${HERE}/helper.py"); classified against the tree, so non-paths fall out.
_SHELL_TOKEN = re.compile(r"[A-Za-z0-9_.\-]+(?:/[A-Za-z0-9_.\-]+)*")
_SHELL_SUFFIXES = (".sh", ".bash")


class IndexBuildError(RuntimeError):
    """The tracked tree could not be determined."""


def _git(args: list[str], cwd: Path) -> str:
    if not _GIT:
        raise IndexBuildError("git not found on PATH")
    result = subprocess.run([_GIT, *args], cwd=cwd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise IndexBuildError(f"git {' '.join(args)} failed (rc={result.returncode}): {result.stderr.strip()}")
    return result.stdout


_ENUM_ATTRS = frozenset({"glob", "rglob", "iglob", "iterdir", "walk", "scandir", "listdir"})
#: Calls that return (a path derived from) their first argument.
_PASSTHROUGH = frozenset({"Path", "PurePath", "PurePosixPath", "str", "resolve", "absolute", "abspath",
                          "realpath", "expanduser", "fspath", "normpath"})
#: The prefix every path starts with: a claim on the whole tree.
WHOLE_TREE = ""
#: A location above the repository root (a sibling checkout).
OUTSIDE = "\0outside"
_TREE_LISTING = frozenset({"ls-files", "ls-tree"})


def _norm(path: PurePosixPath) -> str | None:
    """Repo-relative POSIX form of ``path``; None when it climbs out of the repo."""
    if path.parts and path.parts[0] == OUTSIDE:
        return OUTSIDE
    parts: list[str] = []
    for part in path.parts:
        if part in ("", "."):
            continue
        if part == "..":
            if not parts:
                return None
            parts.pop()
        else:
            parts.append(part)
    return "/".join(parts)


def _directory_prefix(directory: str) -> str:
    path = PurePosixPath(directory)
    relative = _norm(path)
    if relative is None or relative == OUTSIDE or path.is_absolute():
        raise ValueError("index directories must be relative to the repository")
    return f"{relative}/" if relative else ""


class _PathFlow:
    """Which repo locations the directory enumerations in one file reach.

    A deliberately small abstract interpreter: a value is the set of
    repo-relative locations an expression can denote. ``__file__`` is the
    file itself; ``.parent``/``.parents[N]``/``dirname`` climb; ``/ "lit"``,
    ``joinpath``/``os.path.join`` with literals descend; ``Path.cwd()``,
    ``os.getcwd()`` and ``"."`` are the repo root (CI runs from it). Names are
    followed through assignments, loop targets and argument defaults. Anything
    else (a fixture such as ``tmp_path``, a function's return value) has no
    location, so it adds no claim; files it reads by a literal name are still
    claimed by ``Index.named``.
    """

    def __init__(self, tree: ast.AST, path: str, nodes: list[ast.AST] | None = None) -> None:
        self.path = path
        self.names: dict[str, set[str]] = {}
        # Reuse the same AST traversal for each analysis pass.
        self._tree = tree
        self._nodes = nodes if nodes is not None else list(ast.walk(tree))
        bindings: list[tuple[list[str], ast.AST | _Elements]] = []
        for node in self._nodes:
            if isinstance(node, ast.Assign):
                bindings.append(([n for t in node.targets for n in self._target_names(t)], node.value))
            elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
                bindings.append((self._target_names(node.target), node.value))
            elif isinstance(node, (ast.For, ast.comprehension)):
                bindings.append((self._target_names(node.target), _Elements(node.iter)))
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                args = node.args
                positional = args.posonlyargs + args.args
                for arg, default in zip(positional[len(positional) - len(args.defaults) :], args.defaults, strict=True):
                    bindings.append(([arg.arg], default))
                for arg, default in zip(args.kwonlyargs, args.kw_defaults, strict=True):
                    if default is not None:
                        bindings.append(([arg.arg], default))
        # Call sites of functions defined in this file bind their parameters
        # (check(repo_root=ROOT) -> def check(repo_root): repo_root.rglob(...)).
        params: dict[str, list[str]] = {}
        for node in self._nodes:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                params[node.name] = [a.arg for a in node.args.posonlyargs + node.args.args]
        for node in self._nodes:
            if isinstance(node, ast.Call):
                fname = node.func.id if isinstance(node.func, ast.Name) else (
                    node.func.attr if isinstance(node.func, ast.Attribute) else None)
                if fname in params:
                    names = params[fname]
                    if names and names[0] in ("self", "cls") and isinstance(node.func, ast.Attribute):
                        names = names[1:]
                    for pname, arg in zip(names, node.args, strict=False):
                        bindings.append(([pname], arg))
                    for kw in node.keywords:
                        if kw.arg:
                            bindings.append(([kw.arg], kw.value))
        for _ in range(6):  # propagate through chains of intermediate names
            changed = False
            for targets, value in bindings:
                locs = self.value(value)
                for t in targets:
                    if locs - self.names.get(t, set()):
                        self.names.setdefault(t, set()).update(locs)
                        changed = True
            if not changed:
                break

    def _walk(self, tree: ast.AST) -> Iterable[ast.AST]:
        return self._nodes if tree is self._tree else ast.walk(tree)

    @staticmethod
    def _target_names(target: ast.AST) -> list[str]:
        if isinstance(target, ast.Name):
            return [target.id]
        if isinstance(target, ast.Attribute):
            return [target.attr]  # self.root = ... is read back as self.root
        if isinstance(target, (ast.Tuple, ast.List)):
            return [n for elt in target.elts for n in _PathFlow._target_names(elt)]
        return []

    def _join(self, bases: set[str], segment: ast.AST) -> set[str]:
        if isinstance(segment, ast.Constant) and isinstance(segment.value, str):
            out: set[str] = set()
            for b in bases:
                n = _norm(PurePosixPath(b) / segment.value)
                out.add(OUTSIDE if n is None else n)
            return out
        return set(bases)  # an unknown segment: still somewhere beneath the base

    def value(self, node: ast.AST | _Elements) -> set[str]:
        if isinstance(node, _Elements):
            node = node.node
            if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
                return set[str]().union(*(self.value(e) for e in node.elts)) if node.elts else set()
            return self.value(node)
        if isinstance(node, ast.Name):
            if node.id == "__file__":
                return {self.path}
            return set(self.names.get(node.id, set()))
        if isinstance(node, ast.Constant):
            # A literal used as a path (Path("scripts")) is repo-relative: CI
            # runs from the root. Non-paths fall out at the directory check.
            if isinstance(node.value, str) and not node.value.startswith(("/", "~")):
                n = _norm(PurePosixPath(node.value))
                if n is None:
                    return {OUTSIDE}  # a path outside the checkout
                if n == "" and node.value not in (".", "./"):
                    return set()
                return {n}
            return set()
        if isinstance(node, ast.Attribute):
            if node.attr == "parent":
                return {_parent(v) for v in self.value(node.value)}
            if node.attr in ("cwd", "getcwd"):
                return {""}
            return set(self.names.get(node.attr, set()))  # self.root, cfg.scan_dir
        if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute) and node.value.attr == "parents":
            idx = node.slice
            if isinstance(idx, ast.Constant) and isinstance(idx.value, int):
                out: set[str] = set()
                for v in self.value(node.value.value):
                    for _ in range(idx.value + 1):
                        v = _parent(v)
                    out.add(v)
                return out
            return set()
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            return self._join(self.value(node.left), node.right)
        if isinstance(node, ast.BoolOp):
            return set[str]().union(*(self.value(v) for v in node.values))
        if isinstance(node, ast.IfExp):
            return self.value(node.body) | self.value(node.orelse)
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else None
            if name in ("cwd", "getcwd"):
                return {""}
            if name == "dirname" and node.args:
                return {_parent(v) for v in self.value(node.args[0])}
            if name in ("join", "joinpath"):
                if name == "join" and isinstance(func, ast.Attribute) and isinstance(func.value, ast.Constant):
                    return set()  # "sep".join(...) is a string join, not a path
                bases: set[str]
                segs: list[ast.expr]
                if name == "joinpath" and isinstance(func, ast.Attribute):
                    bases, segs = self.value(func.value), node.args
                else:
                    bases = self.value(node.args[0]) if node.args else set()
                    segs = node.args[1:]
                for seg in segs:
                    bases = self._join(bases, seg)
                return bases
            if name in _PASSTHROUGH:
                if isinstance(func, ast.Attribute) and name in ("resolve", "absolute", "expanduser"):
                    return self.value(func.value)
                return self.value(node.args[0]) if node.args else ({""} if name in ("Path", "PurePath") else set())
            return set()
        return set()

    def syspath_dirs(self, tree: ast.AST) -> set[str]:
        """Repo directories this file puts on ``sys.path`` (insert/append)."""
        out: set[str] = set()
        for node in self._walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            target = node.func.value
            if not (isinstance(target, ast.Attribute) and target.attr == "path"
                    and isinstance(target.value, ast.Name) and target.value.id == "sys"):
                continue
            if node.func.attr == "insert" and len(node.args) >= 2:
                out |= self.value(node.args[1])
            elif node.func.attr == "append" and node.args:
                out |= self.value(node.args[0])
        out.discard(OUTSIDE)
        return out

    def built_paths(self, tree: ast.AST) -> set[str]:
        """Every repo location a path-building expression in this file denotes.

        Catches what the textual scan cannot join: a multi-line
        ``os.path.join(dirname(dirname(abspath(__file__))), "scripts", "x.py")``.
        """
        out: set[str] = set()
        for node in self._walk(tree):
            if isinstance(node, (ast.Call, ast.BinOp)):
                out |= self.value(node)
        out.discard(OUTSIDE)
        return out

    def enumerated(self, tree: ast.AST, is_dir: Callable[[str], bool]) -> set[str]:
        """Directory prefixes (``""`` = whole tree) enumerated in ``tree``."""
        out: set[str] = set()
        for node in self._walk(tree):
            if isinstance(node, ast.Constant) and node.value in _TREE_LISTING:
                out.add(WHOLE_TREE)
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else None
            if name not in _ENUM_ATTRS:
                continue
            bases: set[str]
            if isinstance(func, ast.Attribute) and name in ("glob", "rglob", "iterdir"):
                bases = self.value(func.value)
                pattern = node.args[0] if node.args else None
            else:  # os.walk(x) / os.listdir(x) / glob.glob(pattern) / os.scandir(x)
                bases = self.value(node.args[0]) if node.args else set()
                pattern = None
                if name in ("glob", "iglob") and node.args:
                    bases = self._glob_base(node.args[0])
            for b in bases:
                loc: str = b
                if isinstance(pattern, ast.Constant) and isinstance(pattern.value, str):
                    static = pattern.value.split("*")[0].split("?")[0].split("[")[0]
                    head = static.rsplit("/", 1)[0] if "/" in static else ""
                    if head:
                        loc = _norm(PurePosixPath(b) / head) or b
                if loc == "" or is_dir(loc + "/"):
                    out.add(loc + "/" if loc else WHOLE_TREE)
        return out

    def _glob_base(self, node: ast.AST) -> set[str]:
        # glob.glob(str(ROOT / ".github" / "*.yml")): the static part of a
        # literal-joined pattern is its directory.
        inner = node.args[0] if isinstance(node, ast.Call) and node.args and getattr(
            node.func, "id", None) == "str" else node
        if isinstance(inner, ast.BinOp) and isinstance(inner.op, ast.Div):
            right = inner.right
            if isinstance(right, ast.Constant) and isinstance(right.value, str) and any(
                    c in right.value for c in "*?["):
                return self.value(inner.left)
        return self.value(inner)


class _Elements:
    """Marks an iterable whose ELEMENTS are bound (a ``for`` target)."""

    def __init__(self, node: ast.AST) -> None:
        self.node = node


def _parent(loc: str) -> str:
    if loc in ("", OUTSIDE):
        return OUTSIDE  # the root's parent is outside the repository
    return "" if "/" not in loc else loc.rsplit("/", 1)[0]


@dataclass(frozen=True)
class _FileFacts:
    """What the AST of one file says about the paths it reaches."""

    enumerated: frozenset[str]  # directory prefixes ("" = whole tree) it enumerates
    syspath: frozenset[str]  # repo directories it puts on sys.path
    built: frozenset[str] = frozenset()  # locations its path expressions build


#: What an unparseable file claims: the whole tree.
_UNPARSEABLE = _FileFacts(frozenset({WHOLE_TREE}), frozenset(), frozenset())


def _tree_facts(tree: ast.AST, path: str, is_dir: Callable[[str], bool], nodes: list[ast.AST]) -> _FileFacts:
    """Path facts for a parsed ``tree`` whose ``ast.walk`` is ``nodes`` (see ``_PathFlow``).

    A file that does not parse gets ``_UNPARSEABLE`` instead (``Index.facts``),
    so a syntax the AST cannot read fails closed.
    """
    flow = _PathFlow(tree, path, nodes)
    return _FileFacts(
        frozenset(flow.enumerated(tree, is_dir)),
        frozenset(d for d in flow.syspath_dirs(tree) if d == "" or is_dir(d + "/")),
        frozenset(flow.built_paths(tree)),
    )


@dataclass(frozen=True)
class Deps:
    """Everything one file (or one test module's closure) is known to read."""

    files: frozenset[str] = frozenset()
    #: Directory prefixes named or enumerated beneath the top level.
    dirs: frozenset[str] = frozenset()
    #: Top-level directories (``docs/``) the closure actually ENUMERATES.
    enum_top: frozenset[str] = frozenset()

    def specific(self, path: str) -> bool:
        return path in self.files or any(path.startswith(d) for d in self.dirs | self.enum_top)


def _is_top(prefix: str) -> bool:
    """The whole tree (``""``) or a top-level directory (``docs/``)."""
    return prefix.count("/") <= 1


@dataclass
class Index:
    """The tracked files at ``root`` and the dependencies of each test module.

    The test roots, excluded test roots, and import roots are directory paths
    relative to the checkout. Pass ``"."`` to include the checkout root.
    """

    root: Path
    files: frozenset[str]
    test_roots: tuple[str, ...] = _TEST_ROOTS
    excluded_test_roots: tuple[str, ...] = ()
    import_roots: tuple[str, ...] = _IMPORT_ROOTS
    dirs: frozenset[str] = field(init=False)
    tests: tuple[str, ...] = field(init=False)
    _by_module: dict[str, tuple[str, ...]] = field(default_factory=dict, init=False, repr=False)
    _facts: dict[str, _FileFacts] = field(default_factory=dict, init=False, repr=False)
    _imports: dict[str, frozenset[str]] = field(default_factory=dict, init=False, repr=False)
    # The tree ``facts`` just parsed, handed to the ``imports`` call that asked
    # for it, so a .py file is parsed and walked once, not twice. One slot:
    # holding every tree would cost more memory than the reparse costs time.
    _last_tree: tuple[str, ast.AST, list[ast.AST]] | None = field(default=None, init=False, repr=False)
    _named: dict[str, Deps] = field(default_factory=dict, init=False, repr=False)
    _deps: dict[str, Deps] = field(default_factory=dict, init=False, repr=False)

    def __post_init__(self) -> None:
        self.import_roots = tuple(_directory_prefix(root) for root in self.import_roots)
        test_roots = tuple(_directory_prefix(root) for root in self.test_roots)
        excluded = tuple(_directory_prefix(root) for root in self.excluded_test_roots)
        dirs: set[str] = set()
        by_module: dict[str, list[str]] = {}
        for f in self.files:
            parts = PurePosixPath(f).parts
            for k in range(1, len(parts)):
                dirs.add("/".join(parts[:k]) + "/")
            if f.endswith(".py"):
                # Every dotted suffix a tracked module could be imported as:
                # tools/build/tasks.py -> tasks, build.tasks, tools.build.tasks.
                stem = parts[:-1] + (parts[-1][:-3],) if parts[-1] != "__init__.py" else parts[:-1]
                for k in range(len(stem)):
                    by_module.setdefault(".".join(stem[k:]), []).append(f)
        self.dirs = frozenset(dirs)
        self._by_module = {k: tuple(sorted(v)) for k, v in by_module.items()}
        self.tests = tuple(
            sorted(
                f
                for f in self.files
                if f.startswith(test_roots)
                and not f.startswith(excluded)
                and _TEST_NAME.match(PurePosixPath(f).name)
            )
        )

    @classmethod
    def from_git(
        cls,
        root: Path,
        *,
        test_roots: tuple[str, ...] = _TEST_ROOTS,
        excluded_test_roots: tuple[str, ...] = (),
        import_roots: tuple[str, ...] = _IMPORT_ROOTS,
    ) -> Index:
        """Index the files listed by Git in a checkout."""
        files = frozenset(line for line in _git(["ls-files", "-z"], root).split("\0") if line)
        if not files:
            raise IndexBuildError(f"no tracked files under {root}")
        return cls(
            root=root,
            files=files,
            test_roots=test_roots,
            excluded_test_roots=excluded_test_roots,
            import_roots=import_roots,
        )

    # ── resolution ───────────────────────────────────────────────────────────

    def _read(self, f: str) -> str:
        try:
            return (self.root / f).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return ""

    def facts(self, f: str) -> _FileFacts:
        if f not in self._facts:
            if f.endswith(".py"):
                try:
                    tree = ast.parse(self._read(f))
                except (SyntaxError, ValueError):
                    self._facts[f] = _UNPARSEABLE  # fails closed
                else:
                    nodes = list(ast.walk(tree))
                    self._facts[f] = _tree_facts(tree, f, self.dirs.__contains__, nodes)
                    self._last_tree = (f, tree, nodes)
            else:  # a shell script: no AST, its claims come from the token scan
                self._facts[f] = _FileFacts(frozenset(), frozenset(), frozenset())
        return self._facts[f]

    def is_script(self, f: str) -> bool:
        """A non-Python file a test can EXECUTE, whose own reads must be followed."""
        if f.endswith(_SHELL_SUFFIXES):
            return True
        if f.endswith(".py") or "." in PurePosixPath(f).name:
            return False
        return self._read(f).startswith("#!")

    def _resolve_module(self, name: str, from_file: str, bases: Iterable[str], *, fallback: bool = True) -> set[str]:
        """Every tracked file ``name`` can denote from ``from_file``.

        Search the file's directory, the configured import roots and the
        directories added to ``sys.path``. Keep all matches because their
        runtime order may be unknown. If no match exists, look for tracked
        modules with a matching dotted suffix.
        """
        parts = [p for p in name.split(".") if p]
        if not parts:
            return set()
        here = str(PurePosixPath(from_file).parent)
        candidates: list[str] = []
        fullname = "/".join(parts)
        if len(parts) > 1 and fullname.startswith(self.import_roots):
            candidates.extend((f"{fullname}.py", f"{fullname}/__init__.py"))
        for base in (here, *self.import_roots, *bases):
            for k in range(len(parts), 0, -1):
                stem = "/".join(parts[:k])
                prefix = f"{base.rstrip('/')}/" if base not in ("", ".") else ""
                candidates += [f"{prefix}{stem}.py", f"{prefix}{stem}/__init__.py"]
        hits = {c for c in candidates if c in self.files}
        if hits or not fallback:
            return hits
        for k in range(len(parts), 0, -1):
            found = self._by_module.get(".".join(parts[:k]))
            if found:
                return set(found)
        return set()

    def imports(self, f: str) -> frozenset[str]:
        """Tracked ``.py`` files module ``f`` imports."""
        if f in self._imports:
            return self._imports[f]
        out: set[str] = set()
        bases = self.facts(f).syspath
        nodes: Iterable[ast.AST] = ()
        if self._last_tree is not None and self._last_tree[0] == f:
            nodes = self._last_tree[2]  # the same text, parsed by facts() just now
            self._last_tree = None
        else:
            try:
                nodes = ast.walk(ast.parse(self._read(f)))
            except (SyntaxError, ValueError):
                pass
        for node in nodes:
            names: list[str] = []
            # `from pkg import name`: `pkg.name` may be a submodule or just an
            # attribute, so it is resolved exactly but never over-claimed.
            maybe_attr: list[str] = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.module:
                    names.append(node.module)
                    maybe_attr += [f"{node.module}.{a.name}" for a in node.names]
                else:
                    names += [a.name for a in node.names]
            elif (
                isinstance(node, ast.Call)
                and getattr(node.func, "attr", getattr(node.func, "id", None)) == "import_module"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                names = [node.args[0].value]
            for n in names:
                out |= self._resolve_module(n, f, bases)
            for n in maybe_attr:
                out |= self._resolve_module(n, f, bases, fallback=False)
        out.discard(f)
        result = frozenset(out)
        self._imports[f] = result
        return result

    def _classify(self, candidate: str, py_dirs_ok: frozenset[str], files: set[str], dirs: set[str]) -> None:
        c = candidate.strip("/")
        while c.startswith("./"):
            c = c[2:]
        if not c or c.startswith("../"):
            return
        if c in self.files:
            files.add(c)
            return
        d = c + "/"
        if d in self.dirs:
            # An import root is usually named to set sys.path. It becomes
            # a directory claim only when the source enumerates it.
            if d in self.import_roots and d not in py_dirs_ok:
                return
            dirs.add(d)

    def named(self, f: str) -> Deps:
        """What file ``f`` reads by name or enumeration (not through imports)."""
        if f in self._named:
            return self._named[f]
        text = self._read(f)
        facts = self.facts(f)
        enumerated = facts.enumerated
        # Test modules may pair any enumeration with a named import root.
        # Shared helpers claim only the import roots their calls enumerate.
        is_test = bool(_TEST_NAME.match(PurePosixPath(f).name))
        py_dirs_ok: frozenset[str] = enumerated | (
            frozenset(self.import_roots) if is_test and _ENUMERATES.search(text) else frozenset[str]()
        )
        here = PurePosixPath(f).parent
        files: set[str] = set()
        named_dirs: set[str] = set()
        candidates: set[str] = set(_PATH_LITERAL.findall(text)) | set(facts.built)
        if not f.endswith(".py"):
            # A shell script names paths unquoted and through variables
            # (`TEMPLATE="${REPO}/data/templates/item.yaml"`).
            candidates |= set(_SHELL_TOKEN.findall(text))
        for chain in _JOIN_CHAIN.findall(text):
            segs = _SEGMENT.findall(chain)
            for i in range(len(segs)):
                candidates.add("/".join(segs[i:]))
                candidates.add(str(here / "/".join(segs[i:])))
        for name in _BARE_NAME.findall(_JOIN_CHAIN.sub(" ", text)):
            if not name.strip("."):
                continue
            candidates.add(name)
            candidates.add(str(here / name))
        for literal in list(candidates):
            if "/" in literal and not literal.startswith(str(here) + "/"):
                candidates.add(str(here / literal))
        for c in candidates:
            self._classify(c, py_dirs_ok, files, named_dirs)
        files.discard(f)
        enum_dirs = {d for d in enumerated if d != WHOLE_TREE}
        dirs = {d for d in named_dirs | enum_dirs if not _is_top(d)}
        enum_top = {d for d in enum_dirs if _is_top(d)}
        result = Deps(
            files=frozenset(files),
            dirs=frozenset(dirs),
            enum_top=frozenset(enum_top),
        )
        self._named[f] = result
        return result

    def deps(self, test: str) -> Deps:
        """Every tracked file ``test`` can observe, through its whole closure."""
        if test in self._deps:
            return self._deps[test]
        seen: set[str] = set()
        stack = [test]
        files: set[str] = set()
        dirs: set[str] = set()
        enum_top: set[str] = set()
        while stack:
            f = stack.pop()
            if f in seen:
                continue
            seen.add(f)
            stack.extend(self.imports(f) - seen)
            n = self.named(f)
            dirs |= n.dirs
            enum_top |= n.enum_top
            for x in n.files:
                files.add(x)
                # A named .py joins the closure (spec_from_file_location,
                # `python3 x.py`); so does a named shell script, because a test
                # that runs it observes every file IT reads.
                if x not in seen and (x.endswith(".py") or self.is_script(x)):
                    stack.append(x)
        result = Deps(frozenset(seen | files), frozenset(dirs), frozenset(enum_top))
        self._deps[test] = result
        return result
