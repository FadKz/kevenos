"""The container images copy an explicit file list; every module the server imports must be on it."""
import ast
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
ENTRY_POINTS = ('server.py', 'database_guard.py', 'tools/vercel_entrypoint.py')
DOCKERFILES = ('Dockerfile', 'Dockerfile.vercel')


def local_imports(path, modules):
    tree = ast.parse(path.read_text(encoding='utf-8'))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names = [node.module]
        else:
            continue
        for name in names:
            top = name.split('.')[0]
            if top in modules:
                yield top


def required_modules():
    modules = {p.stem for p in ROOT.glob('*.py')}
    needed, todo = set(), [ROOT / p for p in ENTRY_POINTS]
    while todo:
        for name in local_imports(todo.pop(), modules):
            if name not in needed:
                needed.add(name)
                todo.append(ROOT / (name + '.py'))
    return needed


def copied(dockerfile):
    names = set()
    for line in (ROOT / dockerfile).read_text(encoding='utf-8').splitlines():
        if re.match(r'COPY\s', line) and '--from' not in line:
            names.update(Path(part).name for part in line.split()[1:-1])
    return names


class ContainerFiles(unittest.TestCase):
    def test_every_imported_module_is_copied_into_each_image(self):
        needed = {name + '.py' for name in required_modules()} | {'server.py', 'database_guard.py'}
        for dockerfile in DOCKERFILES:
            with self.subTest(dockerfile=dockerfile):
                self.assertEqual(sorted(needed - copied(dockerfile)), [], dockerfile + ' is missing modules')


if __name__ == '__main__':
    unittest.main()
