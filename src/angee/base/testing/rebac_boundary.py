"""Compare a source tree's REBAC boundary with reviewed sites without loading its apps."""

from __future__ import annotations

import ast
import json
from collections import Counter
from collections.abc import Iterable, Iterator
from datetime import timedelta
from importlib.util import find_spec, resolve_name
from pathlib import Path
from typing import Self

from angee.base.testing.sources import production_sources

_ENGINE = (
    "rebac.compile", "rebac.walk", "rebac.rowscope", "rebac.structural",
    "rebac.backends.local", "rebac.schema.cache", "rebac.watch", "rebac.writer",
)
_ENGINE_NAMES = {"WalkContext", "eval_expr"}
_ATTRIBUTES = {"_system_capture", "_effective_field_mode", "_validate_consistency", "_rebac_sudo_reason"}
_OVERRIDES = {"_fetch_all", "count", "exists", "aggregate", "iterator", "aiterator", "resolve_expression", "scoped"}
_FIELDS = {"parent_content_type", "parent_object_id", "anchor_content_type", "anchor_object_id"}
_QUERYSETS = {
    "QuerySet", "django.db.models.QuerySet", "django.db.models.query.QuerySet",
    "rebac.RebacQuerySet", "rebac.TrackedQuerySet", "rebac.managers.RebacQuerySet", "rebac.managers.TrackedQuerySet",
}
_STEPS = "angee.workflows.steps"
_MUTATORS = {"write_relationships", "delete_relationship", "delete_relationships"}
_GRANTS = {f"rebac.{module}.{verb}" for module in ("roles", "memberships") for verb in ("grant", "revoke", "imply")}


def _public_names() -> set[str]:
    """Read the installed package's literal __all__ without importing Django."""

    spec = find_spec("rebac")
    if spec and spec.origin:
        for node in ast.parse(Path(spec.origin).read_bytes(), filename=spec.origin).body:
            if isinstance(node, ast.Assign) and any("__all__" in _targets(t) for t in node.targets):
                return set(ast.literal_eval(node.value))
    raise ValueError("Cannot read the installed rebac.__all__")


def _engine(name: str) -> bool:
    return name.rsplit(".", 1)[-1] in _ENGINE_NAMES or any(
        name == module or name.startswith(module + ".") for module in _ENGINE
    )


def _targets(target: ast.expr) -> Iterator[str]:
    if isinstance(target, ast.Name):
        yield target.id
    elif isinstance(target, ast.Tuple | ast.List):
        for item in target.elts:
            yield from _targets(item)
    elif isinstance(target, ast.Starred):
        yield from _targets(target.value)


class RebacBoundary(ast.NodeVisitor):
    """Scan once, then check one JSON file per rule. Paths are relative to the repository.

    Sites identify the enclosing class or callable and the specific declaration or
    reference. Repeated occurrences count separately, independent of line numbers.
    The timeout rule reads the engine's mode defaults from source. It reports
    unresolved declarations without running code to discover a runtime deadline.
    """

    @classmethod
    def from_root(
        cls, root: Path, *, roots: tuple[str, ...] = ("src",), parents: Path | None = None, writer: Path | None = None,
    ) -> Self:
        """Scan the given source roots with repository-relative paths for exempt owners."""

        sources = (
            (path.relative_to(root), tree)
            for source in roots
            for path, tree in production_sources(root / source)
        )
        return cls(sources, parents=parents, writer=writer, roots=roots)

    def __init__(
        self, sources: Iterable[tuple[Path, ast.Module]], *, parents: Path | None = None, writer: Path | None = None,
        roots: tuple[str, ...] = ("src",),
    ) -> None:
        self.sites: dict[str, list[str]] = {
            "engine_imports": [], "private_attributes": [], "submodule_imports": [], "root_published_via_submodule": [],
            "queryset_overrides": [], "parent_fields": [], "step_timeouts": [], "reader_memos": [],
            "grant_mutations": [],
        }
        self._callables: set[str] = set()
        self._public = _public_names()
        self._exports: dict[str, str] = {}
        self._bases: dict[str, list[str]] = {}
        self._modes: dict[str, str] = {}
        self._durations: dict[str, timedelta] = {}
        self._imports: list[tuple[str, str, str]] = []
        self._methods: list[tuple[str, str]] = []
        self._timeouts: list[tuple[str, str, str | timedelta, str]] = []
        self._constructors: dict[str, str] = {}
        self._memo_calls: list[tuple[str, str, ast.Call]] = []
        self._scope: list[str] = []
        self._class: str | None = None
        self._names: dict[str, str] = {}
        for path, tree in sources:
            self._path = path.as_posix()
            self._owns_parents = path == parents
            self._check_grants = path != writer and "compose_migrations" not in path.parts
            source = next(source for source in roots if path.is_relative_to(source))
            parts = path.relative_to(source).with_suffix("").parts
            self._package = ".".join(parts[:-1])
            self._module = self._package if path.stem == "__init__" else ".".join(parts)
            self._names = {}
            self.visit(tree)

        self._resolve_sites()
        for sites in self.sites.values():
            sites.sort()

    def _resolve_sites(self) -> None:
        """Resolve references only after collecting all modules, regardless of file order."""

        for site, name, parent in self._imports:
            origin = self._resolve(name)
            prefix = self._resolve(parent)
            via = f" via {name}" if name != origin else ""
            if _engine(origin) and not _engine(prefix):
                self.sites["engine_imports"].append(f"{site} {origin}{via}")
            if origin.startswith("rebac.") and not prefix.startswith("rebac."):
                if origin.removeprefix("rebac.") in self._public:
                    continue
                published = origin.rsplit(".", 1)[-1] in self._public
                rule = "root_published_via_submodule" if published else "submodule_imports"
                self.sites[rule].append(f"{site} {origin}{via}")
        for owner, method in self._methods:
            if any(base in _QUERYSETS for base in self._lineage(owner)):
                self.sites["queryset_overrides"].append(method)
        for owner, site, value, expression in self._timeouts:
            bases = list(self._lineage(owner))
            if not {"Step", f"{_STEPS}.Step"}.intersection(bases[1:]):
                continue
            mode = next((self._modes[base] for base in bases if base in self._modes), "")
            mode = self._resolve(mode).rsplit(".", 1)[-1]
            default = self._durations.get(f"{_STEPS}.DEFAULT_{mode}_TIMEOUT")
            duration = value if isinstance(value, timedelta) else self._durations.get(self._resolve(value))
            if duration is None or default is None:
                self.sites["step_timeouts"].append(f"{site}.timeout unresolved: {expression}")
            elif duration > default:
                self.sites["step_timeouts"].append(f"{site}.timeout {duration}")
        memos = {
            symbol for symbol, constructor in self._constructors.items()
            if self._resolve(constructor).rsplit(".", 1)[-1] in {"ReaderMemo", "ReaderBatch"}
        }
        for site, receiver, call in self._memo_calls:
            owner, _, attr = self._resolve(receiver).rpartition(".")
            if any(f"{base}.{attr}" in memos for base in self._lineage(owner)):
                self.sites["reader_memos"].append(f"{site} {ast.unparse(call)}")

    def check(self, rule: str, baseline: Path) -> None:
        """Refuse additions and stale entries, including vanished manually reviewed callables."""

        data = json.loads(baseline.read_text(encoding="utf-8"))
        actual = Counter(self.sites[rule])
        expected = Counter(data["sites"])
        added = list((actual - expected).elements())
        stale = list((expected - actual).elements())
        stale.extend(site for site in data.get("by review", []) if site not in self._callables)
        if added or stale:
            diff = [f"+ {site}" for site in added] + [f"- {site}" for site in stale]
            raise AssertionError(f"{baseline.name} changed (+ new, - stale)\n" + "\n".join(diff))

    @property
    def _site(self) -> str:
        return f"{self._path}:{'.'.join(self._scope)}" if self._scope else self._path

    def _resolve(self, name: str) -> str:
        """Follow re-exports, including an aliased module at the start of a dotted reference."""

        seen = set()
        while True:
            prefix = name
            while prefix and prefix not in self._exports:
                prefix = prefix.rpartition(".")[0]
            if not prefix or prefix in seen:
                return name
            seen.add(prefix)
            name = self._exports[prefix] + name[len(prefix):]

    def _lineage(self, owner: str) -> Iterator[str]:
        pending = [owner]
        seen = set()
        while pending:
            name = self._resolve(pending.pop())
            if name not in seen:
                seen.add(name)
                yield name
                pending.extend(reversed(self._bases.get(name, [])))

    def _name(self, node: ast.expr) -> str:
        if isinstance(node, ast.Name):
            return self._names.get(node.id, node.id)
        if isinstance(node, ast.Attribute):
            return f"{self._name(node.value)}.{node.attr}"
        if isinstance(node, ast.Subscript):
            return self._name(node.value)
        return ""

    def _bind(self, local: str, origin: str) -> None:
        self._names[local] = origin
        symbol = f"{self._module}.{local}"
        if not self._scope and symbol != origin:
            self._exports[symbol] = origin

    def visit_Import(self, node: ast.Import | ast.ImportFrom) -> None:
        module = ""
        if isinstance(node, ast.ImportFrom):
            module = resolve_name("." * node.level + (node.module or ""), self._package)
        for item in node.names:
            name = f"{module}.{item.name}" if module else item.name
            self._imports.append((self._site, name, ""))
            local = item.asname or item.name.split(".")[0]
            self._bind(local, name if module or item.asname else local)

    visit_ImportFrom = visit_Import

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr in _ATTRIBUTES:
            self.sites["private_attributes"].append(f"{self._site} {node.attr}")
        if isinstance(node.ctx, ast.Load):
            # Record the first crossing in a chain like r.schema.cache.schema_operation.
            parent = self._name(node.value)
            if node.attr in _ENGINE_NAMES or parent == "rebac" or parent.startswith(("rebac.", "angee.")):
                self._imports.append((self._site, f"{parent}.{node.attr}", parent))
        self.generic_visit(node)

    def _definition(self, node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        outer, names = self._class, self._names
        self._scope.append(node.name)
        if isinstance(node, ast.ClassDef):
            self._class = ".".join((self._module, *self._scope))
            self._bases[self._class] = [self._name(base) for base in node.bases]
            self._bind(node.name, self._class)
        else:
            self._class = None
            self._callables.add(self._site)
            if outer and node.name in _OVERRIDES:
                self._methods.append((outer, self._site))
        self._names = names.copy()
        if outer and self._class is None:
            self._names.update(self=outer, cls=outer)
        self.generic_visit(node)
        self._class, self._names = outer, names
        self._scope.pop()

    visit_ClassDef = visit_FunctionDef = visit_AsyncFunctionDef = _definition

    def visit_Assign(self, node: ast.Assign | ast.AnnAssign) -> None:
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        for target in targets:
            for name in _targets(target):
                if self._class and name in _FIELDS and not self._owns_parents:
                    self.sites["parent_fields"].append(f"{self._site}.{name}")
            if isinstance(node.value, ast.Call) and isinstance(target, ast.Name | ast.Attribute):
                if isinstance(target, ast.Name):
                    symbol = ".".join((self._module, *self._scope, target.id))
                    self._bind(target.id, symbol)
                else:
                    symbol = self._name(target)
                self._constructors[symbol] = self._name(node.value.func)
            if not isinstance(target, ast.Name) or node.value is None:
                continue
            value = node.value
            if isinstance(value, ast.Name | ast.Attribute | ast.Subscript):
                self._bind(target.id, self._name(value))
            if self._class and target.id == "mode":
                self._modes[self._class] = self._name(value)
            elif self._class and target.id == "timeout":
                duration = self._duration(value)
                limit = duration if duration is not None else self._name(value)
                self._timeouts.append((self._class, self._site, limit, ast.unparse(value)))
            elif not self._scope and (duration := self._duration(value)) is not None:
                self._durations[f"{self._module}.{target.id}"] = duration
        self.generic_visit(node)

    visit_AnnAssign = visit_Assign

    def _duration(self, node: ast.expr) -> timedelta | None:
        if isinstance(node, ast.Call) and self._name(node.func) in {"datetime.timedelta", "timedelta"}:
            if any(kw.arg is None for kw in node.keywords):
                return None
            try:
                return timedelta(
                    *(ast.literal_eval(arg) for arg in node.args),
                    **{kw.arg: ast.literal_eval(kw.value) for kw in node.keywords if kw.arg},
                )
            except (TypeError, ValueError, OverflowError):
                return None
        return None

    def visit_Call(self, node: ast.Call) -> None:
        name = self._name(node.func)
        if self._check_grants and (name.rsplit(".", 1)[-1] in _MUTATORS or name in _GRANTS):
            self.sites["grant_mutations"].append(f"{self._site} {name}")
        if isinstance(node.func, ast.Attribute) and node.func.attr in {"remember", "get", "forget"}:
            target = node.func.value
            receiver = self._name(target)
            # A method can refer to a module-level memo declared later in the file.
            if isinstance(target, ast.Name) and target.id not in self._names:
                receiver = f"{self._module}.{target.id}"
            self._memo_calls.append((self._site, receiver, node))
        self.generic_visit(node)
