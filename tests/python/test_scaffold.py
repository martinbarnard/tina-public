"""Port of tests/TINA.Scaffold.Tests.ps1."""
import importlib.util
import shutil
import sys
import unittest

from _support import REPO, TinaTestCase, tina


def _load_copy(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod   # dataclasses look their module up here
    spec.loader.exec_module(mod)
    return mod


class Scaffold(TinaTestCase):
    def test_imports_without_error(self):
        _load_copy(REPO / 'TINA' / 'tina.py', 'tina_reimport')

    def test_exposes_get_info_with_a_complete_result(self):
        info = tina.get_info()
        self.assertRegex(info['version'], r'^\d+\.\d+\.\d+$')
        self.assertTrue(tina.Path(info['module_root']).exists())
        self.assertTrue(tina.Path(info['log_root']).exists())
        self.assertIn('get_info', info['exported_functions'])
        self.assertEqual(len(info['exported_functions']), 19)

    def test_recreates_logs_and_skills_source_if_deleted(self):
        # On a temp COPY of the module — never the live skills-source/.
        sandbox = self.tmp / 'TINA-selfheal'
        sandbox.mkdir()
        shutil.copy(REPO / 'TINA' / 'tina.py', sandbox)
        _load_copy(sandbox / 'tina.py', 'tina_selfheal_1')
        skills = sandbox / 'skills-source'
        self.assertTrue(skills.exists())
        shutil.rmtree(skills)
        _load_copy(sandbox / 'tina.py', 'tina_selfheal_2')
        self.assertTrue(skills.exists())
        self.assertTrue((sandbox / 'logs').exists())

    def test_has_docstrings_with_examples_on_every_exported_function(self):
        for name in tina.get_info()['exported_functions']:
            doc = getattr(tina, name).__doc__ or ''
            self.assertTrue(doc.strip(), f'{name} has no docstring')
            self.assertIn('Example', doc, f'{name} docstring has no example')


if __name__ == '__main__':
    unittest.main()
