"""Flag terminal traversal of identifiable OCP collections in production code."""

import ast
from pathlib import Path


PRODUCTION = {
    'phase0': ('geometry', 'model', 'occt_collections'),
    'phase1': ('features', 'model', 'references', 'query', 'occt_runtime',
               'planner_worker', 'worker', 'view', 'storage', 'app'),
    'phase2': ('app', 'model', 'collision', 'contact', 'joints', 'planner_jobs', 'service', 'storage', 'view'),
    'phase3': ('app', 'drawing', 'export', 'step', 'vault', 'workbench'),
}


def _collection_constructor(name):
    return name.startswith(('List_', 'Sequence_', 'Array1_', 'Array2_', 'IndexedMap_'))


class _Scope(ast.NodeVisitor):
    def __init__(self, constructors, findings):
        self.constructors = constructors
        self.findings = findings
        self.collections = set()

    def _is_collection(self, expression):
        if isinstance(expression, ast.Name):
            return expression.id in self.collections
        if not isinstance(expression, ast.Call):
            return False
        func = expression.func
        if isinstance(func, ast.Name):
            return func.id in self.constructors
        return isinstance(func, ast.Attribute) and (
            func.attr in ('Modified', 'Generated') or _collection_constructor(func.attr))

    def _check(self, node, source, syntax):
        if self._is_collection(source):
            self.findings.append((node.lineno, syntax, ast.unparse(source)))

    def visit_Assign(self, node):
        known = self._is_collection(node.value)
        for target in node.targets:
            if isinstance(target, ast.Name):
                if known:
                    self.collections.add(target.id)
                else:
                    self.collections.discard(target.id)
        self.generic_visit(node)

    def visit_AnnAssign(self, node):
        if isinstance(node.target, ast.Name) and self._is_collection(node.value):
            self.collections.add(node.target.id)
        self.generic_visit(node)

    def visit_For(self, node):
        self._check(node, node.iter, 'for')
        self.generic_visit(node)

    def visit_comprehension(self, node):
        self._check(node.iter, node.iter, 'comprehension')
        self.generic_visit(node)

    def visit_Call(self, node):
        if isinstance(node.func, ast.Name) and node.func.id in ('list', 'tuple', 'sum') and node.args:
            self._check(node, node.args[0], node.func.id)
        self.generic_visit(node)

    def visit_FunctionDef(self, node):
        if node.name == 'shape_list_members':
            return
        scope = _Scope(self.constructors, self.findings)
        scope.collections.update(self.collections)
        for item in node.body:
            scope.visit(item)

    visit_AsyncFunctionDef = visit_FunctionDef


def findings(source, filename='<string>'):
    tree = ast.parse(source, filename)
    names = {alias.asname or alias.name for node in ast.walk(tree)
             if isinstance(node, ast.ImportFrom) and (node.module or '').startswith('OCP.')
             for alias in node.names if _collection_constructor(alias.name)}
    issues = []
    _Scope(names, issues).visit(tree)
    return [{'path': filename, 'line': line, 'syntax': syntax, 'expression': expr}
            for line, syntax, expr in issues]


def check_production(root):
    checked, issues = [], []
    for package, modules in PRODUCTION.items():
        for name in modules:
            path = Path(package) / (name + '.py')
            if (root / path).is_file():
                checked.append(path.as_posix())
                issues.extend(findings((root / path).read_text(encoding='utf-8'), path.as_posix()))
    return {'checked_paths': checked, 'findings': issues}
