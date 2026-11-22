"""Pure-stdlib AST skill generator and drift checker for adobe-mcp."""
from __future__ import annotations

import argparse
import ast
from dataclasses import dataclass
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]

SKILL_ROOTS: tuple[str, ...] = (".agents/skills", ".claude/skills")
MANUAL_START = "<!-- manual:start -->"
MANUAL_END = "<!-- manual:end -->"
DEFAULT_MANUAL_BLOCK = "\n".join(
    (
        MANUAL_START,
        "Add app-specific workflow notes, caveats, or usage examples here. Content between these markers is preserved across regenerations.",
        MANUAL_END,
    )
)

_NUM_ALIASES: dict[str, str] = {
    "_NumInt": "int",
    "_NumFloat": "float",
}
_SENTENCE_END_RE = re.compile(r"(?<!\.)\.(?!\.)(?=\s|$)|[!?](?=\s|$)")


class SkillFormatError(ValueError):
    """Raised when an existing SKILL.md has missing or malformed manual markers."""


class SourceScanError(RuntimeError):
    """Raised when a tool source file cannot be read or parsed."""


@dataclass(frozen=True)
class ToolSpec:
    name: str
    signature: str
    summary: str
    lineno: int
    is_async: bool


@dataclass(frozen=True)
class ToolGroupSpec:
    heading: str | None
    source_relpath: str


@dataclass(frozen=True)
class AppSkillSpec:
    name: str
    title: str
    description_template: str
    transport_template: str
    groups: tuple[ToolGroupSpec, ...]


APP_SPECS: tuple[AppSkillSpec, ...] = (
    AppSkillSpec(
        name="adobe-photoshop",
        title="Adobe Photoshop MCP",
        description_template=(
            "MCP tool reference and workflow guidance for Adobe Photoshop "
            "(COM + optional UXP bridge, {total} tools)."
        ),
        transport_template=(
            "COM (`photoshop/server.py`, {g0} tools) + optional UXP bridge "
            "(`photoshop/uxp_tools.py`, {g1} tools, port `8766`)."
        ),
        groups=(
            ToolGroupSpec("COM Tools", "photoshop/server.py"),
            ToolGroupSpec("UXP Tools", "photoshop/uxp_tools.py"),
        ),
    ),
    AppSkillSpec(
        name="adobe-aftereffects",
        title="Adobe After Effects MCP",
        description_template=(
            "MCP tool reference and workflow guidance for Adobe After Effects "
            "({total} tools)."
        ),
        transport_template=(
            "CEP HTTP loopback bridge (`aftereffects/server.py`, {total} tools)."
        ),
        groups=(ToolGroupSpec(None, "aftereffects/server.py"),),
    ),
    AppSkillSpec(
        name="adobe-premiere",
        title="Adobe Premiere Pro MCP",
        description_template=(
            "MCP tool reference and workflow guidance for Adobe Premiere Pro "
            "({total} tools)."
        ),
        transport_template=(
            "UXP HTTP loopback bridge (`premiere/server.py`, {total} tools)."
        ),
        groups=(ToolGroupSpec(None, "premiere/server.py"),),
    ),
)


def _ensure_utf8_stdio() -> None:
    """Reconfigure stdout/stderr to UTF-8 on Windows consoles when supported."""
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is None or getattr(stream, "closed", False):
            continue
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def normalize_newlines(text: str) -> str:
    """Normalize CRLF/CR line endings to LF."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _is_mcp_tool_attr(expr: ast.expr) -> bool:
    return (
        isinstance(expr, ast.Attribute)
        and expr.attr == "tool"
        and isinstance(expr.value, ast.Name)
        and expr.value.id == "mcp"
    )


def _is_mcp_tool_decorator(dec: ast.expr) -> bool:
    if isinstance(dec, ast.Call):
        return _is_mcp_tool_attr(dec.func)
    return _is_mcp_tool_attr(dec)


def _is_type_name(expr: ast.expr, target: str) -> bool:
    if isinstance(expr, ast.Name):
        return expr.id == target
    if isinstance(expr, ast.Attribute):
        return expr.attr == target
    return False


class _TypeSimplifier(ast.NodeTransformer):
    """Simplify verbose Pydantic/typing annotations for compact skill docs."""

    def visit_Subscript(self, node: ast.Subscript) -> ast.AST:
        if _is_type_name(node.value, "Annotated"):
            inner = (
                node.slice.elts[0]
                if isinstance(node.slice, ast.Tuple) and node.slice.elts
                else node.slice
            )
            return self.visit(inner)
        if _is_type_name(node.value, "Optional"):
            inner = self.visit(node.slice)
            return ast.BinOp(
                left=inner,  # type: ignore[arg-type]
                op=ast.BitOr(),
                right=ast.Constant(value=None),
            )
        return self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> ast.AST:
        if node.id == "_NumIntOrFloat":
            return ast.BinOp(
                left=ast.Name(id="int", ctx=ast.Load()),
                op=ast.BitOr(),
                right=ast.Name(id="float", ctx=ast.Load()),
            )
        mapped = _NUM_ALIASES.get(node.id)
        if mapped is not None:
            return ast.Name(id=mapped, ctx=node.ctx)
        return node


def format_annotation(annotation: ast.expr) -> str:
    """Simplify and unparse an AST type annotation."""
    transformed = _TypeSimplifier().visit(annotation)
    ast.fix_missing_locations(transformed)
    return ast.unparse(transformed)


def _format_arg(arg: ast.arg, default: ast.expr | None, prefix: str = "") -> str:
    part = f"{prefix}{arg.arg}"
    if arg.annotation is not None:
        part += f": {format_annotation(arg.annotation)}"
    if default is not None:
        part += f" = {ast.unparse(default)}"
    return part


def format_arguments(args: ast.arguments) -> str:
    """Format positional, *args, keyword-only, and **kwargs parameters."""
    parts: list[str] = []
    pos_args = [*args.posonlyargs, *args.args]
    first_default_idx = len(pos_args) - len(args.defaults)
    for idx, arg in enumerate(pos_args):
        default = (
            args.defaults[idx - first_default_idx] if idx >= first_default_idx else None
        )
        parts.append(_format_arg(arg, default))
        if args.posonlyargs and idx == len(args.posonlyargs) - 1:
            parts.append("/")

    if args.vararg is not None:
        parts.append(_format_arg(args.vararg, None, prefix="*"))
    elif args.kwonlyargs:
        parts.append("*")

    for arg, default in zip(args.kwonlyargs, args.kw_defaults):
        parts.append(_format_arg(arg, default))

    if args.kwarg is not None:
        parts.append(_format_arg(args.kwarg, None, prefix="**"))

    return ", ".join(parts)


def summarize_docstring(docstring: str | None, max_len: int = 150) -> str:
    """Summarize a docstring into one concise sentence capped at max_len."""
    if not docstring:
        return "No description."

    para_lines: list[str] = []
    for line in docstring.splitlines():
        stripped = line.strip()
        if not stripped:
            if para_lines:
                break
            continue
        para_lines.append(stripped)

    text = re.sub(r"\s+", " ", " ".join(para_lines)).strip()
    if not text:
        return "No description."

    match = _SENTENCE_END_RE.search(text)
    summary = text[: match.end()].strip() if match else text

    if len(summary) > max_len:
        limit = max(1, max_len - 3)
        clipped = summary[:limit].rstrip()
        last_space = clipped.rfind(" ")
        if last_space >= 40:
            clipped = clipped[:last_space].rstrip()
        summary = clipped + "..."

    return summary


def scan_tools(source_path: Path) -> list[ToolSpec]:
    """Parse source_path with AST and extract all @mcp.tool definitions in order."""
    try:
        source = source_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SourceScanError(f"Cannot read {source_path}: {exc}") from exc

    try:
        tree = ast.parse(source, filename=str(source_path))
    except SyntaxError as exc:
        raise SourceScanError(f"Cannot parse {source_path}: {exc}") from exc

    matched_nodes: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if any(_is_mcp_tool_decorator(dec) for dec in node.decorator_list):
                matched_nodes.append(node)

    matched_nodes.sort(key=lambda n: (n.lineno, n.col_offset))

    tools: list[ToolSpec] = []
    for node in matched_nodes:
        params = format_arguments(node.args)
        signature = f"{node.name}({params})"
        docstring = ast.get_docstring(node, clean=True)
        tools.append(
            ToolSpec(
                name=node.name,
                signature=signature,
                summary=summarize_docstring(docstring),
                lineno=node.lineno,
                is_async=isinstance(node, ast.AsyncFunctionDef),
            )
        )
    return tools


def extract_manual_block(text: str, path: Path) -> str:
    """Extract the preserved <!-- manual:start -->...<!-- manual:end --> block."""
    normalized = normalize_newlines(text)
    start_count = normalized.count(MANUAL_START)
    end_count = normalized.count(MANUAL_END)
    if start_count == 0 and end_count == 0:
        raise SkillFormatError(
            f"missing manual markers ({MANUAL_START} / {MANUAL_END})"
        )
    if start_count != 1 or end_count != 1:
        raise SkillFormatError(
            f"expected 1 start and 1 end marker, found {start_count} and {end_count}"
        )
    start_idx = normalized.index(MANUAL_START)
    end_idx = normalized.index(MANUAL_END)
    if end_idx < start_idx:
        raise SkillFormatError("end marker appears before start marker")
    return normalized[start_idx : end_idx + len(MANUAL_END)]


def render_skill(
    spec: AppSkillSpec,
    grouped_tools: list[tuple[ToolGroupSpec, list[ToolSpec]]],
    manual_block: str,
) -> str:
    """Render deterministic LF-only Markdown for one app skill."""
    counts = {f"g{idx}": len(tools) for idx, (_, tools) in enumerate(grouped_tools)}
    total = sum(counts.values())
    fmt_ctx = {"total": total, **counts}

    description = spec.description_template.format(**fmt_ctx)
    transport = spec.transport_template.format(**fmt_ctx)

    lines: list[str] = [
        "---",
        f"name: {spec.name}",
        f"description: {description}",
        "---",
        "",
        f"# {spec.title}",
        "",
        f"- **Transport**: {transport}",
        "- **Source**: Auto-generated by `scripts/generate_skills.py` from `@mcp.tool()` AST definitions. Do not edit outside `manual` markers.",
        "",
        "## Guidance",
        "",
        normalize_newlines(manual_block).strip("\n"),
        "",
        f"## Tools ({total})",
    ]

    for group_spec, tools in grouped_tools:
        lines.append("")
        if group_spec.heading:
            lines.append(f"### {group_spec.heading} ({len(tools)})")
            lines.append("")
        for tool in tools:
            lines.append(f"- `{tool.signature}` — {tool.summary}")

    return "\n".join(lines) + "\n"


def _first_diff_line(actual: str, expected: str) -> int:
    actual_lines = actual.splitlines()
    expected_lines = expected.splitlines()
    for idx, (a_line, e_line) in enumerate(zip(actual_lines, expected_lines), start=1):
        if a_line != e_line:
            return idx
    return min(len(actual_lines), len(expected_lines)) + 1


def _mirror_paths(root: Path, app_name: str) -> list[Path]:
    return [root / skill_root / app_name / "SKILL.md" for skill_root in SKILL_ROOTS]


def _rel_display(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return str(path)


def _scan_all_apps(
    root: Path,
) -> list[tuple[AppSkillSpec, list[tuple[ToolGroupSpec, list[ToolSpec]]]]]:
    scanned: list[tuple[AppSkillSpec, list[tuple[ToolGroupSpec, list[ToolSpec]]]]] = []
    for spec in APP_SPECS:
        grouped: list[tuple[ToolGroupSpec, list[ToolSpec]]] = []
        for group in spec.groups:
            tools = scan_tools(root / group.source_relpath)
            grouped.append((group, tools))
        scanned.append((spec, grouped))
    return scanned


def run_generate(root: Path, quiet: bool = False) -> int:
    """Generate or update all mirrored SKILL.md files while preserving manual blocks."""
    try:
        scanned = _scan_all_apps(root)
    except SourceScanError as exc:
        print(f"SOURCE_ERROR: {exc}", file=sys.stderr)
        return 2

    errors: list[str] = []
    pending_writes: list[tuple[Path, str, int]] = []

    for spec, grouped in scanned:
        total = sum(len(tools) for _, tools in grouped)
        mirrors = _mirror_paths(root, spec.name)
        extracted: dict[Path, str] = {}
        app_invalid = False

        for path in mirrors:
            if not path.is_file():
                continue
            try:
                content = path.read_text(encoding="utf-8")
            except OSError as exc:
                errors.append(f"READ_ERROR: {_rel_display(path, root)}: {exc}")
                app_invalid = True
                continue
            try:
                extracted[path] = extract_manual_block(content, path)
            except SkillFormatError as exc:
                errors.append(f"INVALID_MARKERS: {_rel_display(path, root)}: {exc}")
                app_invalid = True

        if app_invalid:
            continue

        if len(extracted) == 2:
            blocks = list(extracted.values())
            if blocks[0] != blocks[1]:
                rel0 = _rel_display(mirrors[0], root)
                rel1 = _rel_display(mirrors[1], root)
                errors.append(
                    f"MIRROR_DIVERGENCE: {spec.name}: manual blocks differ between {rel0} and {rel1}"
                )
                continue
            manual_block = blocks[0]
        elif len(extracted) == 1:
            manual_block = next(iter(extracted.values()))
        else:
            manual_block = DEFAULT_MANUAL_BLOCK

        rendered = render_skill(spec, grouped, manual_block)
        for path in mirrors:
            pending_writes.append((path, rendered, total))

    if errors:
        for err in errors:
            print(err, file=sys.stderr)
        return 1

    for path, rendered, _ in pending_writes:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(rendered)
        if not quiet:
            print(f"WROTE {_rel_display(path, root)}")

    return 0


def run_check(root: Path, quiet: bool = False) -> int:
    """Verify all mirrored SKILL.md files exist, are valid, and match AST output."""
    try:
        scanned = _scan_all_apps(root)
    except SourceScanError as exc:
        print(f"SOURCE_ERROR: {exc}", file=sys.stderr)
        return 2

    errors: list[str] = []
    ok_lines: list[str] = []

    for spec, grouped in scanned:
        total = sum(len(tools) for _, tools in grouped)
        mirrors = _mirror_paths(root, spec.name)
        normalized_contents: dict[Path, str] = {}
        manual_blocks: dict[Path, str] = {}

        for path in mirrors:
            rel = _rel_display(path, root)
            if not path.is_file():
                errors.append(f"MISSING: {rel}")
                continue
            try:
                raw = path.read_text(encoding="utf-8")
            except OSError as exc:
                errors.append(f"READ_ERROR: {rel}: {exc}")
                continue
            normalized = normalize_newlines(raw)
            normalized_contents[path] = normalized
            try:
                manual_blocks[path] = extract_manual_block(normalized, path)
            except SkillFormatError as exc:
                errors.append(f"INVALID_MARKERS: {rel}: {exc}")

        if len(manual_blocks) == 2:
            m0, m1 = manual_blocks[mirrors[0]], manual_blocks[mirrors[1]]
            if m0 != m1:
                rel0 = _rel_display(mirrors[0], root)
                rel1 = _rel_display(mirrors[1], root)
                errors.append(
                    f"MIRROR_DIVERGENCE: {spec.name}: manual blocks differ between {rel0} and {rel1}"
                )

        for path, manual_block in manual_blocks.items():
            expected = render_skill(spec, grouped, manual_block)
            actual = normalized_contents[path]
            if actual != expected:
                rel = _rel_display(path, root)
                line_no = _first_diff_line(actual, expected)
                errors.append(
                    f"DRIFT: {rel}: differs from AST output at line {line_no}"
                )

        if (
            len(normalized_contents) == 2
            and len(manual_blocks) == 2
            and manual_blocks[mirrors[0]] == manual_blocks[mirrors[1]]
            and normalized_contents[mirrors[0]] != normalized_contents[mirrors[1]]
        ):
            rel0 = _rel_display(mirrors[0], root)
            rel1 = _rel_display(mirrors[1], root)
            errors.append(
                f"MIRROR_DIVERGENCE: {spec.name}: {rel0} and {rel1} are not identical"
            )

        if not any(
            err_target in err
            for err in errors
            for err_target in (spec.name, *(_rel_display(p, root) for p in mirrors))
        ):
            ok_lines.append(f"OK {spec.name} ({total} tools)")

    if errors:
        for err in errors:
            print(err, file=sys.stderr)
        return 1

    if not quiet:
        for line in ok_lines:
            print(line)
    return 0


def main(argv: list[str] | None = None) -> int:
    _ensure_utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify SKILL.md files match AST definitions without writing.",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=None,
        help="Repository root directory (defaults to script parent).",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress OK/WROTE status output on success.",
    )
    args = parser.parse_args(argv)
    root = args.root.resolve() if args.root is not None else ROOT
    if args.check:
        return run_check(root, quiet=args.quiet)
    return run_generate(root, quiet=args.quiet)


if __name__ == "__main__":
    raise SystemExit(main())
