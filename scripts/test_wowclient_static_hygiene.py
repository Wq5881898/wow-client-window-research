"""Static lexical-scope AST hygiene & regression tests for ``scripts/wowclient``.

Guards against latent ``NameError`` bugs in rarely-executed branches (such as the
``binding_timeout`` ``ZERO_GUID`` branch in ``combat.py`` and the pre-corpse-run
``chat_open`` ``VK_ESCAPE`` branch in ``recovery.py``).
"""
from __future__ import annotations

import ast
import builtins
from dataclasses import dataclass
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent
WOWCLIENT_DIR = SCRIPTS_DIR / 'wowclient'
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


BUILTIN_AND_MODULE_NAMES: frozenset[str] = frozenset(dir(builtins)) | frozenset({
    '__annotations__',
    '__builtins__',
    '__cached__',
    '__doc__',
    '__file__',
    '__loader__',
    '__name__',
    '__package__',
    '__path__',
    '__spec__',
})

CLASS_DUNDER_NAMES: frozenset[str] = frozenset({
    '__annotations__',
    '__doc__',
    '__module__',
    '__qualname__',
})


@dataclass(frozen=True)
class UndefinedNameIssue:
    path: str
    lineno: int
    col_offset: int
    name: str
    context: str = ''

    def format(self) -> str:
        ctx = f' ({self.context})' if self.context else ''
        return f'{self.path}:{self.lineno}:{self.col_offset}: undefined name {self.name!r}{ctx}'


def _extract_target_names(node: ast.AST | None) -> set[str]:
    names: set[str] = set()
    if node is None:
        return names
    if isinstance(node, ast.Name):
        names.add(node.id)
    elif isinstance(node, (ast.Tuple, ast.List)):
        for elt in node.elts:
            names.update(_extract_target_names(elt))
    elif isinstance(node, ast.Starred):
        names.update(_extract_target_names(node.value))
    return names


def _extract_pattern_names(node: ast.AST | None) -> set[str]:
    names: set[str] = set()
    if node is None:
        return names
    if isinstance(node, ast.MatchAs):
        if node.name:
            names.add(node.name)
        names.update(_extract_pattern_names(node.pattern))
    elif isinstance(node, ast.MatchStar):
        if node.name:
            names.add(node.name)
    elif isinstance(node, ast.MatchMapping):
        if node.rest:
            names.add(node.rest)
        for pat in node.patterns:
            names.update(_extract_pattern_names(pat))
    elif isinstance(node, (ast.MatchSequence, ast.MatchOr)):
        for pat in node.patterns:
            names.update(_extract_pattern_names(pat))
    elif isinstance(node, ast.MatchClass):
        for pat in node.patterns:
            names.update(_extract_pattern_names(pat))
        for pat in node.kwd_patterns:
            names.update(_extract_pattern_names(pat))
    return names


def _arg_names(args: ast.arguments) -> set[str]:
    names = {a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)}
    if args.vararg is not None:
        names.add(args.vararg.arg)
    if args.kwarg is not None:
        names.add(args.kwarg.arg)
    return names


def _type_param_names(node: ast.AST) -> set[str]:
    return {
        tp.name
        for tp in getattr(node, 'type_params', ()) or ()
        if getattr(tp, 'name', None)
    }


def _collect_walrus_from_comp(comp: ast.AST) -> set[str]:
    """Collect ``:=`` targets inside a comprehension (binds in enclosing non-comp scope)."""
    names: set[str] = set()

    def walk(node: ast.AST) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            return
        if isinstance(node, ast.NamedExpr):
            names.update(_extract_target_names(node.target))
        for child in ast.iter_child_nodes(node):
            walk(child)

    walk(comp)
    return names


def _collect_scope_bindings(
    stmts: list[ast.stmt],
    *,
    is_module: bool = False,
) -> tuple[set[str], set[str], set[str], bool]:
    """Collect all names bound directly in the current lexical scope (single scope level)."""
    bound: set[str] = set()
    globals_decl: set[str] = set()
    nonlocals_decl: set[str] = set()
    has_star_import = False

    def walk(node: ast.AST) -> None:
        nonlocal has_star_import
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(node.name)
            return
        if isinstance(node, ast.Lambda):
            return
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            bound.update(_collect_walrus_from_comp(node))
            return
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound.add(alias.asname or alias.name.split('.', 1)[0])
            return
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == '*':
                    has_star_import = True
                else:
                    bound.add(alias.asname or alias.name)
            return
        if isinstance(node, ast.Global):
            globals_decl.update(node.names)
            return
        if isinstance(node, ast.Nonlocal):
            nonlocals_decl.update(node.names)
            return
        if isinstance(node, ast.Assign):
            for target in node.targets:
                bound.update(_extract_target_names(target))
        elif isinstance(node, ast.AnnAssign):
            if node.value is not None or not is_module:
                bound.update(_extract_target_names(node.target))
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            bound.update(_extract_target_names(node.target))
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                bound.update(_extract_target_names(item.optional_vars))
        elif isinstance(node, ast.NamedExpr):
            bound.update(_extract_target_names(node.target))
        elif isinstance(node, ast.ExceptHandler):
            # Scoped strictly to the handler body in the second pass.
            pass
        elif isinstance(node, ast.match_case):
            bound.update(_extract_pattern_names(node.pattern))
        elif hasattr(ast, 'TypeAlias') and isinstance(node, ast.TypeAlias):
            bound.update(_extract_target_names(node.name))
        for child in ast.iter_child_nodes(node):
            walk(child)

    for stmt in stmts:
        walk(stmt)
    return bound - globals_decl - nonlocals_decl, globals_decl, nonlocals_decl, has_star_import


def find_undefined_names_in_source(
    source: str,
    *,
    filename: str = '<memory>',
) -> list[UndefinedNameIssue]:
    """Perform lexical-scope AST analysis and return all undefined variable references."""
    tree = ast.parse(source, filename=filename)
    future_annotations = any(
        isinstance(node, ast.ImportFrom)
        and node.module == '__future__'
        and any(alias.name == 'annotations' for alias in node.names)
        for node in tree.body
    )
    mod_bound, _, _, _ = _collect_scope_bindings(tree.body, is_module=True)
    issues: list[UndefinedNameIssue] = []

    def is_defined(name: str, scopes: list[tuple[str, set[str]]]) -> bool:
        if name in BUILTIN_AND_MODULE_NAMES:
            return True
        # Class body bindings are only visible directly inside that class body
        # (including except blocks in the class body), never to nested functions,
        # lambdas, or comprehensions.
        seen_nested_exec_scope = False
        for idx in range(len(scopes) - 1, -1, -1):
            kind, names = scopes[idx]
            if kind == 'class':
                if not seen_nested_exec_scope and name in names:
                    return True
            elif name in names:
                return True
            if kind in ('function', 'comp'):
                seen_nested_exec_scope = True
        return False

    def record_if_undefined(node: ast.Name, scopes: list[tuple[str, set[str]]], ctx_label: str) -> None:
        if not is_defined(node.id, scopes):
            issues.append(
                UndefinedNameIssue(
                    path=filename,
                    lineno=node.lineno,
                    col_offset=node.col_offset,
                    name=node.id,
                    context=ctx_label,
                )
            )

    def visit(
        node: ast.AST | None,
        scopes: list[tuple[str, set[str]]],
        *,
        in_class: bool,
        ctx_label: str,
    ) -> None:
        if node is None:
            return

        if isinstance(node, ast.Name):
            if isinstance(node.ctx, (ast.Load, ast.Del)):
                record_if_undefined(node, scopes, ctx_label)
            return

        if isinstance(node, ast.AugAssign):
            if isinstance(node.target, ast.Name):
                record_if_undefined(node.target, scopes, ctx_label)
            else:
                visit(node.target, scopes, in_class=in_class, ctx_label=ctx_label)
            visit(node.value, scopes, in_class=in_class, ctx_label=ctx_label)
            return

        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                visit(dec, scopes, in_class=in_class, ctx_label=ctx_label)
            for default in node.args.defaults:
                visit(default, scopes, in_class=in_class, ctx_label=ctx_label)
            for kw_default in node.args.kw_defaults:
                visit(kw_default, scopes, in_class=in_class, ctx_label=ctx_label)
            tp_names = _type_param_names(node)
            ann_scopes = scopes + ([('type_params', tp_names)] if tp_names else [])
            if not future_annotations:
                all_args = [
                    *node.args.posonlyargs,
                    *node.args.args,
                    *node.args.kwonlyargs,
                ]
                if node.args.vararg is not None:
                    all_args.append(node.args.vararg)
                if node.args.kwarg is not None:
                    all_args.append(node.args.kwarg)
                for arg in all_args:
                    visit(arg.annotation, ann_scopes, in_class=in_class, ctx_label=ctx_label)
                visit(node.returns, ann_scopes, in_class=in_class, ctx_label=ctx_label)

            fn_bound, _, _, _ = _collect_scope_bindings(node.body, is_module=False)
            fn_names = _arg_names(node.args) | fn_bound | tp_names
            if in_class:
                fn_names.add('__class__')
            next_label = f'{ctx_label}.{node.name}' if ctx_label else node.name
            fn_scopes = scopes + [('function', fn_names)]
            for stmt in node.body:
                visit(stmt, fn_scopes, in_class=False, ctx_label=next_label)
            return

        if isinstance(node, ast.Lambda):
            for default in node.args.defaults:
                visit(default, scopes, in_class=in_class, ctx_label=ctx_label)
            for kw_default in node.args.kw_defaults:
                visit(kw_default, scopes, in_class=in_class, ctx_label=ctx_label)
            fn_names = _arg_names(node.args)
            if in_class:
                fn_names.add('__class__')
            visit(node.body, scopes + [('function', fn_names)], in_class=False, ctx_label=ctx_label)
            return

        if isinstance(node, ast.ClassDef):
            for dec in node.decorator_list:
                visit(dec, scopes, in_class=in_class, ctx_label=ctx_label)
            tp_names = _type_param_names(node)
            base_scopes = scopes + ([('type_params', tp_names)] if tp_names else [])
            for base in node.bases:
                visit(base, base_scopes, in_class=in_class, ctx_label=ctx_label)
            for kw in node.keywords:
                visit(kw.value, base_scopes, in_class=in_class, ctx_label=ctx_label)
            cls_bound, _, _, _ = _collect_scope_bindings(node.body, is_module=False)
            cls_scopes = base_scopes + [('class', cls_bound | CLASS_DUNDER_NAMES)]
            next_label = f'{ctx_label}.{node.name}' if ctx_label else node.name
            for stmt in node.body:
                visit(stmt, cls_scopes, in_class=True, ctx_label=next_label)
            return

        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            # Outermost generator's iter is evaluated in the enclosing scope.
            visit(node.generators[0].iter, scopes, in_class=in_class, ctx_label=ctx_label)
            comp_names: set[str] = set()
            comp_scopes = scopes + [('comp', comp_names)]
            for idx, gen in enumerate(node.generators):
                if idx > 0:
                    visit(gen.iter, comp_scopes, in_class=False, ctx_label=ctx_label)
                comp_names.update(_extract_target_names(gen.target))
                for if_clause in gen.ifs:
                    visit(if_clause, comp_scopes, in_class=False, ctx_label=ctx_label)
            if isinstance(node, ast.DictComp):
                visit(node.key, comp_scopes, in_class=False, ctx_label=ctx_label)
                visit(node.value, comp_scopes, in_class=False, ctx_label=ctx_label)
            else:
                visit(node.elt, comp_scopes, in_class=False, ctx_label=ctx_label)
            return

        if isinstance(node, ast.ExceptHandler):
            visit(node.type, scopes, in_class=in_class, ctx_label=ctx_label)
            ex_scopes = scopes + ([('except', {node.name})] if node.name else [])
            for stmt in node.body:
                visit(stmt, ex_scopes, in_class=in_class, ctx_label=ctx_label)
            return

        if isinstance(node, ast.AnnAssign):
            if not future_annotations:
                visit(node.annotation, scopes, in_class=in_class, ctx_label=ctx_label)
            visit(node.target, scopes, in_class=in_class, ctx_label=ctx_label)
            visit(node.value, scopes, in_class=in_class, ctx_label=ctx_label)
            return

        if hasattr(ast, 'TypeAlias') and isinstance(node, ast.TypeAlias):
            tp_names = _type_param_names(node)
            ta_scopes = scopes + ([('type_params', tp_names)] if tp_names else [])
            if not future_annotations:
                visit(node.value, ta_scopes, in_class=in_class, ctx_label=ctx_label)
            return

        for child in ast.iter_child_nodes(node):
            visit(child, scopes, in_class=in_class, ctx_label=ctx_label)

    base_scopes: list[tuple[str, set[str]]] = [('module', mod_bound)]
    for stmt in tree.body:
        visit(stmt, base_scopes, in_class=False, ctx_label='')
    return issues


def find_undefined_names_in_file(path: Path) -> list[UndefinedNameIssue]:
    source = path.read_text(encoding='utf-8')
    rel = str(path.relative_to(SCRIPTS_DIR.parent)).replace('\\', '/')
    return find_undefined_names_in_source(source, filename=rel)


class TestWowclientStaticHygiene(unittest.TestCase):
    def test_ast_scanner_lexical_scope_self_check(self):
        """Verify lexical-scope rules: no false positives on **kw/comprehensions/etc., catches real bugs."""
        valid_source = """
from __future__ import annotations

GLOBAL_CONST = 42

class Box:
    class_attr = 1
    alias_attr = class_attr + GLOBAL_CONST

    def method(self, x: ForwardRefType, *args, **kw):
        vals = [k for k, v in kw.items() if (n := len(str(v))) > 0]
        fn = lambda a, b=GLOBAL_CONST: (a + b, args, n)
        try:
            res = fn(x)
        except ValueError as err:
            res = (str(err), __class__.__name__)
        return vals, res
"""
        self.assertEqual(find_undefined_names_in_source(valid_source, filename='<valid>'), [])

        invalid_source = """
class Broken:
    class_only = 123
    def leak_class_scope(self):
        return class_only

def broken_except():
    try:
        x = 1
    except RuntimeError as exc:
        pass
    return exc

def missing_global():
    return MISSING_SYMBOL
"""
        issues = find_undefined_names_in_source(invalid_source, filename='<invalid>')
        names = [i.name for i in issues]
        self.assertEqual(names, ['class_only', 'exc', 'MISSING_SYMBOL'])

    def test_all_wowclient_modules_have_zero_undefined_globals(self):
        """Scan every Python module under ``scripts/wowclient/`` for undefined global references."""
        py_files = sorted(WOWCLIENT_DIR.rglob('*.py'))
        self.assertGreaterEqual(len(py_files), 30, 'Expected wowclient package modules')

        all_issues: list[UndefinedNameIssue] = []
        for py_path in py_files:
            all_issues.extend(find_undefined_names_in_file(py_path))

        if all_issues:
            report = '\n'.join(issue.format() for issue in all_issues)
            self.fail(
                f'Found {len(all_issues)} undefined variable reference(s) across '
                f'{len(py_files)} wowclient modules:\n{report}'
            )


class TestRareBranchNoNameErrorRegressions(unittest.TestCase):
    def test_combat_handle_ambush_binding_timeout_waits_for_new_attacker_serial_with_zero_guid(self):
        """Hit ``combat.py`` ``binding_timeout`` wait loop comparing ``attacker_guid`` against ``ZERO_GUID``."""
        from client_ambush_response import AmbushResponse
        from wowclient.combat import handle_ambush
        from wowclient.constants import ZERO_GUID

        now = [100.0]

        def fake_clock() -> float:
            return now[0]

        def fake_sleep(dt: float) -> None:
            now[0] += float(dt)

        base_state = {
            'player_guid': '0x0000000000000001',
            'sequence': 100,
            'game_ms': 10000,
            'combat': True,
            'dead': False,
            'chat_open': False,
            'game_menu': False,
            'health': 1200,
            'max_health': 1200,
            'mana': 1500,
            'max_mana': 1500,
            'attacker_serial': 10,
            'attacker_guid': ZERO_GUID,
            'target_exists': False,
            'target_dead': False,
            'spell_range': 0,
            'pos_x': 0.50,
            'pos_y': 0.50,
            'facing': 0.0,
        }

        mob_guid = '0xF130001234000042'
        # Frame 1: attacker_serial incremented, but attacker_guid is still ZERO_GUID (must keep waiting).
        # Frame 2: attacker_serial incremented again with a real GUID (must exit wait loop and retry acquire).
        polled_frames = [
            dict(base_state, attacker_serial=11, attacker_guid=ZERO_GUID),
            dict(base_state, attacker_serial=12, attacker_guid=mob_guid),
        ]
        read_idx = [0]

        def fake_read():
            idx = min(read_idx[0], len(polled_frames) - 1)
            read_idx[0] += 1
            return dict(polled_frames[idx])

        acq_calls: list[tuple[int, str, float]] = []

        def fake_acquire(cur_s, **kwargs):
            acq_calls.append((
                int(cur_s.get('attacker_serial') or 0),
                str(cur_s.get('attacker_guid') or ''),
                float(kwargs.get('budget', 0.0)),
            ))
            if len(acq_calls) == 1:
                return dict(cur_s), None, 'binding_timeout'
            return dict(cur_s), mob_guid, 'attacker_bound_serial'

        after_fight_state = dict(base_state, combat=False, attacker_serial=12, attacker_guid=mob_guid)
        engage_mock = mock.Mock(
            return_value=SimpleNamespace(
                after=after_fight_state,
                outcome='killed',
                last_error_reason=0,
                cast_spell_failed_retries=0,
            )
        )

        with mock.patch('wowclient.combat.acquire_wilderness_attacker', side_effect=fake_acquire), \
             mock.patch('wowclient.combat.engage_single_target', engage_mock):
            out = handle_ambush(
                dict(base_state),
                origin='patrol',
                ambush_state=AmbushResponse(),
                read=fake_read,
                send=lambda *_a: None,
                running=lambda: True,
                multiple=lambda _s, _g: False,
                clock=fake_clock,
                sleep=fake_sleep,
            )

        self.assertEqual(len(acq_calls), 2, 'Expected initial acquire + 1 retry after binding_timeout')
        self.assertEqual(acq_calls[0], (10, ZERO_GUID, 3.6))
        self.assertEqual(acq_calls[1], (12, mob_guid, 2.8))
        self.assertEqual(read_idx[0], 2, 'ZERO_GUID frame must not break loop early; real GUID frame must break')
        self.assertEqual(engage_mock.call_count, 1)
        self.assertEqual(engage_mock.call_args.args[1], mob_guid)
        self.assertEqual(out['origin'], 'patrol')
        self.assertFalse(out['state']['combat'])

    def test_recovery_corpse_run_chat_open_auto_closes_with_vk_escape(self):
        """Hit ``recovery.py`` pre-corpse-run ``chat_open=True`` branch sending ``VK_ESCAPE``."""
        from wowclient.constants import HASH_ZONE_WETLANDS, VK_ESCAPE, world_to_zone_norm
        from wowclient.recovery import recover_corpse_and_revive

        zone = HASH_ZONE_WETLANDS
        corpse = world_to_zone_norm(-3531.55, -1390.35, zone)
        now = [200.0]
        key_events: list[tuple[int, bool]] = []
        phases: list[str] = []

        chat_open_ghost = {
            'pos_x': corpse[0],
            'pos_y': corpse[1],
            'facing': 0.0,
            'speed': 0.0,
            'zone_hash': zone,
            'map_id': 0,
            'dead': True,
            'combat': False,
            'health': 1,
            'max_health': 428,
            'mana': 800,
            'max_mana': 1000,
            'corpse_exists': True,
            'corpse_x': corpse[0],
            'corpse_y': corpse[1],
            'corpse_popup_state': 1,
            'chat_open': True,
            'game_menu': False,
        }
        chat_closed_ghost = dict(chat_open_ghost, chat_open=False)

        def fake_send_key(vk: int, down: bool) -> None:
            key_events.append((vk, down))

        rt = SimpleNamespace(
            running=True,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + float(dt)),
            read=lambda **_kw: dict(chat_closed_ghost),
            phase=lambda p: phases.append(p),
            send_key=fake_send_key,
            latest=dict(chat_closed_ghost),
        )

        with mock.patch('wowclient.recovery.wait_advancing_frames', return_value=([dict(chat_open_ghost)], None)), \
             mock.patch('wowclient.recovery.accept_corpse_popup_servo', return_value={'result': 'inspected'}) as accept_mock:
            rec = recover_corpse_and_revive(
                rt,
                waypoints=(),
                exit_waypoints=(),
                expected_zone_hash=zone,
                expected_corpse=corpse,
                inspect_only=True,
            )

        self.assertTrue(rec.get('chat_auto_closed'), 'Expected chat box to be auto-closed before corpse run')
        self.assertIn((VK_ESCAPE, True), key_events)
        self.assertIn((VK_ESCAPE, False), key_events)
        self.assertEqual(rec['result'], 'inspected')
        self.assertEqual(accept_mock.call_count, 1)


if __name__ == '__main__':
    unittest.main()
