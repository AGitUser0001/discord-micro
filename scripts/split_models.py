"""Split one generated model module into a lazily imported package.

Every group of mutually referencing definitions (a strongly connected
component of the reference graph) becomes one small module; the package
`__init__` imports a name's module only when the name is first used.
Type checkers see every name through `TYPE_CHECKING` imports.

    python scripts/split_models.py gateway.py src/micro/discord/models/gateway \\
      --package micro.discord.models.gateway
"""

import argparse
import ast
import re
import shutil
from pathlib import Path

HEADER = "# Generated from Discord's API specification. Do not edit directly.\n"

# Discord's bit fields are listed in the spec as an enum of single bits, but any
# combination of them (including none) is a valid value, so the enums behind
# fields with these names become IntFlag.
FLAG_FIELD = re.compile(r"(?:.*_)?flags")


def flag_enums(tree: ast.Module) -> set[str]:
  """Integer enums used by a bit field such as `flags` or `public_flags`."""
  enums = {
    node.name
    for node in tree.body
    if isinstance(node, ast.ClassDef)
    and any(isinstance(base, ast.Name) and base.id == "IntEnum" for base in node.bases)
  }
  used: set[str] = set()
  for node in ast.walk(tree):
    if (
      isinstance(node, ast.AnnAssign)
      and isinstance(node.target, ast.Name)
      and FLAG_FIELD.fullmatch(node.target.id)
    ):
      used |= {
        part.id
        for part in ast.walk(node.annotation)
        if isinstance(part, ast.Name) and part.id in enums
      }
  return used


def as_flags(text: str, names: set[str]) -> str:
  for name in names:
    text = text.replace(f"class {name}(IntEnum):", f"class {name}(IntFlag):")
  return re.sub(
    r"^from enum import (.*)$",
    lambda match: (
      "from enum import "
      + ", ".join(
        sorted({*(item.strip() for item in match.group(1).split(",")), "IntFlag"})
      )
    ),
    text,
    count=1,
    flags=re.MULTILINE,
  )


def _references(node: ast.AST, names: set[str]) -> set[str]:
  found: set[str] = set()
  for child in ast.walk(node):
    if isinstance(child, ast.Name) and child.id in names:
      found.add(child.id)
    elif isinstance(child, ast.Constant) and isinstance(child.value, str):
      try:
        expression = ast.parse(child.value, mode="eval")
      except SyntaxError:
        continue
      found |= {
        item.id
        for item in ast.walk(expression)
        if isinstance(item, ast.Name) and item.id in names
      }
  return found


def _components(order: list[str], graph: dict[str, set[str]]) -> list[list[str]]:
  """Tarjan's strongly connected components, iteratively."""
  index: dict[str, int] = {}
  low: dict[str, int] = {}
  stack: list[str] = []
  on_stack: set[str] = set()
  result: list[list[str]] = []
  counter = 0
  for root in order:
    if root in index:
      continue
    work = [(root, iter(sorted(graph[root])))]
    index[root] = low[root] = counter
    counter += 1
    stack.append(root)
    on_stack.add(root)
    while work:
      node, children = work[-1]
      advanced = False
      for child in children:
        if child not in index:
          index[child] = low[child] = counter
          counter += 1
          stack.append(child)
          on_stack.add(child)
          work.append((child, iter(sorted(graph[child]))))
          advanced = True
          break
        if child in on_stack:
          low[node] = min(low[node], index[child])
      if advanced:
        continue
      work.pop()
      if work:
        parent = work[-1][0]
        low[parent] = min(low[parent], low[node])
      if low[node] == index[node]:
        component: list[str] = []
        while True:
          item = stack.pop()
          on_stack.discard(item)
          component.append(item)
          if item == node:
            break
        result.append(component)
  return result


def _module_name(name: str, used: set[str]) -> str:
  snake = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", "_", name).lower()
  base = "_" + snake
  candidate, suffix = base, 2
  while candidate in used:  # Case-insensitive filesystems: keep names unique.
    candidate, suffix = f"{base}_{suffix}", suffix + 1
  used.add(candidate)
  return candidate


_STRICT_CONFIG = "ConfigDict("
_LENIENT_CONFIG = "ConfigDict(coerce_numbers_to_str=True, "


def lenient(text: str) -> str:
  """Accept what Discord really sends, not only what its spec describes.

  * A number where the spec says string (Discord sends a permissions change as `0`):
    every model coerces numbers to strings.
  * A variant the spec does not know (a new audit log change key such as `colors`):
    every tagged union also accepts a plain dict, so an unknown variant arrives as one
    instead of failing the whole payload. Known variants are tried first and still
    become their models.

  Running it twice changes nothing."""
  if _LENIENT_CONFIG not in text:
    text = text.replace(_STRICT_CONFIG, _LENIENT_CONFIG)
  tree = ast.parse(text)
  lines = text.splitlines(keepends=True)
  offsets = [0]
  for line in lines:
    offsets.append(offsets[-1] + len(line))
  edits: list[tuple[int, int, str]] = []
  for node in ast.walk(tree):
    if not (
      isinstance(node, ast.Subscript)
      and isinstance(node.value, ast.Name)
      and node.value.id == "Annotated"
      and isinstance(node.slice, ast.Tuple)
    ):
      continue
    *_, metadata = node.slice.elts
    if not (
      isinstance(metadata, ast.Call)
      and isinstance(metadata.func, ast.Name)
      and metadata.func.id == "Field"
      and any(keyword.arg == "discriminator" for keyword in metadata.keywords)
    ):
      continue
    union = ast.get_source_segment(text, node.slice.elts[0]) or ""
    discriminator = next(k for k in metadata.keywords if k.arg == "discriminator")
    others = [
      ast.get_source_segment(text, k) or ast.unparse(k)
      for k in metadata.keywords
      if k.arg != "discriminator"
    ]
    tagged = (
      f"Annotated[{union}, Field(discriminator={ast.unparse(discriminator.value)})]"
    )
    # Left to right: a known variant validates into its model (with the coercions above)
    # before the plain dict is tried; the default "smart" mode would pick the dict, which
    # matches strictly while the model only matches after coercion.
    settings = ", ".join(["union_mode='left_to_right'", *others])
    replacement = f"Annotated[{tagged} | dict[str, Any], Field({settings})]"
    start = offsets[node.lineno - 1] + node.col_offset
    end = offsets[(node.end_lineno or node.lineno) - 1] + (node.end_col_offset or 0)
    edits.append((start, end, replacement))
  for start, end, replacement in sorted(edits, reverse=True):
    if text[end : end + len(" | dict[str, Any]")] == " | dict[str, Any]":
      continue  # already lenient
    text = text[:start] + replacement + text[end:]
  return _widen_root_models(_lenient_root_unions(text))


def _union_members(node: ast.expr) -> list[ast.expr]:
  if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
    return [*_union_members(node.left), *_union_members(node.right)]
  return [node]


def _is_model_name(node: ast.expr) -> bool:
  """A generated model class (they are named in CamelCase), not `float`, `None` or a
  `Literal[...]`."""
  return isinstance(node, ast.Name) and node.id[:1].isupper() and node.id != "None"


def _lenient_root_unions(text: str) -> str:
  """A root model that is a plain union of models (an interaction is one of eight kinds,
  told apart by their fields) keeps an input none of them accept as a plain dict: the
  union still picks the model that fits best ("smart"), and only then the dict is tried."""
  tree = ast.parse(text)
  offsets = [0]
  for line in text.splitlines(keepends=True):
    offsets.append(offsets[-1] + len(line))
  edits: list[tuple[int, int, str]] = []
  for node in ast.walk(tree):
    if not (
      isinstance(node, ast.ClassDef)
      and any(
        isinstance(base, ast.Subscript)
        and isinstance(base.value, ast.Name)
        and base.value.id == "RootModel"
        for base in node.bases
      )
    ):
      continue
    for item in node.body:
      if not (
        isinstance(item, ast.AnnAssign)
        and isinstance(item.target, ast.Name)
        and item.target.id == "root"
        and isinstance(item.annotation, ast.BinOp)
        and isinstance(item.annotation.op, ast.BitOr)
      ):
        continue
      union = ast.get_source_segment(text, item.annotation) or ""
      if "discriminator" in union or "dict[str, Any]" in union:
        continue  # tagged (handled above) or already lenient
      if not all(_is_model_name(member) for member in _union_members(item.annotation)):
        continue  # a union of plain values (`float | int`) stays as it is
      start = offsets[item.annotation.lineno - 1] + item.annotation.col_offset
      end = offsets[(item.annotation.end_lineno or item.annotation.lineno) - 1] + (
        item.annotation.end_col_offset or 0
      )
      edits.append(
        (
          start,
          end,
          (
            f"Annotated[Annotated[{union.strip('()').strip()}, Field(union_mode='smart')]"
            " | dict[str, Any], Field(union_mode='left_to_right')]"
          ),
        )
      )
  for start, end, replacement in sorted(edits, reverse=True):
    text = text[:start] + replacement + text[end:]
  return text


def _widen_root_models(text: str) -> str:
  """A `RootModel[X]` whose `root` became `X | dict[str, Any]` says so in its base too."""
  tree = ast.parse(text)
  offsets = [0]
  for line in text.splitlines(keepends=True):
    offsets.append(offsets[-1] + len(line))
  edits: list[tuple[int, int, str]] = []
  for node in ast.walk(tree):
    if not isinstance(node, ast.ClassDef):
      continue
    root = next(
      (
        item
        for item in node.body
        if isinstance(item, ast.AnnAssign)
        and isinstance(item.target, ast.Name)
        and item.target.id == "root"
      ),
      None,
    )
    widened = (
      root is not None
      and "| dict[str, Any], Field(union_mode='left_to_right'"
      in (ast.get_source_segment(text, root.annotation) or "")
    )
    for base in node.bases:
      if not (
        widened
        and isinstance(base, ast.Subscript)
        and isinstance(base.value, ast.Name)
        and base.value.id == "RootModel"
      ):
        continue
      parameter = ast.get_source_segment(text, base.slice) or ""
      if parameter.rstrip().endswith("dict[str, Any]"):
        continue  # already widened
      start = offsets[base.slice.lineno - 1] + base.slice.col_offset
      end = offsets[(base.slice.end_lineno or base.slice.lineno) - 1] + (
        base.slice.end_col_offset or 0
      )
      edits.append((start, end, f"{parameter} | dict[str, Any]"))
  for start, end, replacement in sorted(edits, reverse=True):
    text = text[:start] + replacement + text[end:]
  return text


def split(source: Path, target: Path, package: str, rewrites: dict[str, str]) -> int:
  text = lenient(source.read_text())
  tree = ast.parse(text)
  flags = flag_enums(tree)
  if flags:
    text = as_flags(text, flags)
    tree = ast.parse(text)
  imports: list[str] = []
  definitions: dict[str, ast.stmt] = {}
  order: list[str] = []
  rebuilds: dict[str, list[str]] = {}
  for node in tree.body:
    if isinstance(node, ast.Import | ast.ImportFrom):
      line = ast.get_source_segment(text, node) or ast.unparse(node)
      imports.append(rewrites.get(line, line))
    elif isinstance(node, ast.ClassDef):
      definitions[node.name] = node
      order.append(node.name)
    elif isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
      name = node.targets[0].id
      if name == "__all__":
        continue
      definitions[name] = node
      order.append(name)
    elif (
      isinstance(node, ast.Expr)
      and isinstance(node.value, ast.Call)
      and isinstance(node.value.func, ast.Attribute)
      and isinstance(node.value.func.value, ast.Name)
    ):
      owner = node.value.func.value.id
      rebuilds.setdefault(owner, []).append(ast.get_source_segment(text, node) or "")
    elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
      continue  # Module docstring.
    else:
      raise TypeError(f"Unsupported top-level statement: {ast.unparse(node)[:80]}")

  names = set(definitions)
  graph = {name: _references(definitions[name], names) - {name} for name in order}
  position = {name: index for index, name in enumerate(order)}
  components = _components(order, graph)
  used: set[str] = set()
  module_of: dict[str, str] = {}
  modules: list[tuple[str, list[str]]] = []
  for component in sorted(
    components, key=lambda items: min(position[i] for i in items)
  ):
    members = sorted(component, key=position.__getitem__)
    module = _module_name(members[0], used)
    modules.append((module, members))
    for member in members:
      module_of[member] = module

  if target.exists():
    shutil.rmtree(target)
  target.mkdir(parents=True)
  for module, members in modules:
    external = sorted(
      {dep for member in members for dep in graph[member] if module_of[dep] != module},
      key=position.__getitem__,
    )
    lines = [HEADER, *imports, ""]
    lines += [
      f"from .{module_of[dependency]} import {dependency}" for dependency in external
    ]
    for member in members:
      lines += ["", "", ast.get_source_segment(text, definitions[member]) or ""]
    rebuild = [call for member in members for call in rebuilds.get(member, [])]
    if rebuild:
      lines += ["", "", *rebuild]
    (target / f"{module}.py").write_text("\n".join(lines).rstrip() + "\n")

  index = [
    HEADER.rstrip(),
    '"""Lazily imported models: each name loads only its own module."""',
    "",
    "from typing import TYPE_CHECKING, Any",
    "",
    "if TYPE_CHECKING:",
  ]
  index += [f"  from .{module_of[name]} import {name} as {name}" for name in order]
  # The lazy loader is runtime-only: a module __getattr__ a type checker can see makes
  # every unknown name `Any`, so typos would pass.
  index += [
    "else:",
    "  from importlib import import_module",
    "",
    "  _MODULES: dict[str, str] = {",
  ]
  index += [f'    "{name}": "{module_of[name]}",' for name in order]
  index += [
    "  }",
    "",
    "  def __getattr__(name: str) -> Any:",
    "    try:",
    "      module = _MODULES[name]",
    "    except KeyError:",
    f'      raise AttributeError(f"module {package!r} has no attribute {{name!r}}") from None',
    '    value = getattr(import_module(f".{module}", __name__), name)',
    "    globals()[name] = value",
    "    return value",
    "",
    "  def __dir__() -> list[str]:",
    "    return sorted(_MODULES)",
    "",
    "",
    "__all__ = (",
  ]
  index += [f'  "{name}",' for name in sorted(order)]
  index += [")", ""]
  (target / "__init__.py").write_text("\n".join(index))
  return len(modules)


def main() -> None:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("source", type=Path)
  parser.add_argument("target", type=Path)
  parser.add_argument("--package", required=True)
  parser.add_argument(
    "--rewrite",
    action="append",
    default=[],
    help="replace an import line: 'OLD=>NEW'",
  )
  args = parser.parse_args()
  rewrites = dict(item.split("=>", 1) for item in args.rewrite)
  count = split(args.source, args.target, args.package, rewrites)
  print(f"Split {args.source.name} into {count} modules under {args.target}")


if __name__ == "__main__":
  main()
