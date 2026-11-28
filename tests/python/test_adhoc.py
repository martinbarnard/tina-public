"""Lifecycle Stage 0: the ad hoc script store (save, run, find, show, candidates)."""
import json
import os
import stat
import subprocess
import unittest
from pathlib import Path

from _support import PY, REPO, TinaTestCase

import tina


class AdhocCase(TinaTestCase):
    """Each test gets its own empty store and the session id 'test-session'."""

    def setUp(self):
        self.store = self.tmp / f'store-{self._testMethodName}'
        os.environ['TINA_HOME'] = str(self.store)
        os.environ['TINA_SESSION_ID'] = 'test-session'
        self.work = self.tmp / f'work-{self._testMethodName}'
        self.work.mkdir(exist_ok=True)

    def script(self, name, body):
        p = self.work / name
        p.write_text(body)
        return p

    def session(self, sid):
        os.environ['TINA_SESSION_ID'] = sid


class Storage(AdhocCase):
    def test_01_save_is_private_and_content_addressed(self):
        p = self.script('a.py', 'print("hello")\n')
        s = tina.save_adhoc_script(p, 'say hello', keywords='greeting,hello,demo')
        self.assertTrue(s.is_new)
        self.assertEqual(Path(s.path).name, f'{s.hash}.py')
        self.assertEqual(Path(s.path).read_bytes(), p.read_bytes(),
                         'a script with no secrets must be stored byte-identical')
        mode = lambda q: stat.S_IMODE(os.stat(q).st_mode)
        self.assertEqual(mode(self.store), 0o700)
        self.assertEqual(mode(self.store / 'tina.db'), 0o600)
        self.assertEqual(mode(s.path), 0o600)
        again = tina.save_adhoc_script(self.script('copy.py', 'print("hello")\n'), 'hello again')
        self.assertEqual(again.hash, s.hash)
        self.assertFalse(again.is_new)
        self.assertEqual(len(list((self.store / 'scripts' / 'adhoc').iterdir())), 1)

    def test_02_secrets_are_masked_in_the_stored_copy(self):
        body = '\n'.join([
            'import os',
            'API_KEY = "abcd1234secretvalue"',
            'cfg = {"password": "hunter2hunter2"}',
            'GH = "ghp_' + 'A' * 36 + '"',
            'export GITHUB_TOKEN=s3cr3tvalue',
            'url = "https://bob:pa55w0rd@example.com/x"',
            'h = "Authorization: Bearer abcdefghijklmnop1234"',
            '-----BEGIN RSA PRIVATE KEY-----', 'MIIEowIBAAKCAQEA', '-----END RSA PRIVATE KEY-----',
            # Not secrets: references and templates must survive untouched.
            'token = get_token()',
            'key = os.environ["API_KEY"]',
            'auth = f"Bearer {token}"',
            'link = "https://example.com/{user}"',
            '',
        ])
        s = tina.save_adhoc_script(self.script('s.sh', body), 'call the api')
        stored = Path(s.path).read_text()
        for secret in ('abcd1234secretvalue', 'hunter2hunter2', 'ghp_AAAA', 's3cr3tvalue',
                       'pa55w0rd', 'abcdefghijklmnop1234', 'MIIEowIBAAKCAQEA'):
            self.assertNotIn(secret, stored)
        for kept in ('token = get_token()', 'key = os.environ["API_KEY"]',
                     'auth = f"Bearer {token}"', 'https://bob:[REDACTED]@example.com',
                     'link = "https://example.com/{user}"'):
            self.assertIn(kept, stored)
        self.assertGreaterEqual(s.masked, 7)

    def test_03_intent_and_arguments_are_masked(self):
        p = self.script('a.py', 'import sys; print(len(sys.argv))\n')
        r = tina.invoke_adhoc_script(p, 'push with token ghp_' + 'B' * 36,
                                     ['--password', 'hunter2'])
        info = tina.get_adhoc_script(r.hash)
        blob = json.dumps(info)
        self.assertNotIn('BBBBBBBB', blob)
        self.assertNotIn('hunter2', blob)
        self.assertIn('--password [REDACTED]', info['runs'][-1]['arguments'])

    def test_04_keywords_from_agent_or_intent(self):
        s = tina.save_adhoc_script(self.script('a.py', 'pass\n'),
                                   'Convert GPX tracks to GeoJSON using a small script')
        self.assertEqual(s.keywords, ['convert', 'gpx', 'tracks', 'geojson'])
        t = tina.save_adhoc_script(self.script('b.py', 'pass  # b\n'), 'whatever',
                                   keywords=['K8s Secrets', 'rotate', 'kubectl'])
        self.assertEqual(t.keywords, ['k8s-secrets', 'rotate', 'kubectl'])
        many = tina.save_adhoc_script(self.script('c.py', 'pass  # c\n'), 'x y z',
                                      keywords=[f'kw{i}' for i in range(10)])
        self.assertEqual(len(many.keywords), 6)

    def test_05_errors(self):
        with self.assertRaises(ValueError):
            tina.save_adhoc_script(self.script('a.py', 'pass\n'), '  ')
        with self.assertRaises(tina.TINAError):
            tina.save_adhoc_script(self.work / 'missing.py', 'x')
        with self.assertRaises(ValueError):
            tina.invoke_adhoc_script(self.script('b.py', 'pass\n'), None)
        with self.assertRaises(tina.TINAError):
            tina.invoke_adhoc_script('not-a-file-or-hash')
        with self.assertRaises(tina.TINAError):
            tina.get_adhoc_script('abcdef')
        with self.assertRaises(ValueError):
            tina.find_adhoc_scripts('the of and')


class Running(AdhocCase):
    def test_06_run_by_path_runs_the_original(self):
        p = self.script('a.py', 'import sys\nSECRET = "realvalue1234"\n'
                                'print(SECRET, sys.argv[1:])\nsys.exit(4)\n')
        r = tina.invoke_adhoc_script(p, 'print the secret', ['x', 'y'], success_exit_codes=[4])
        self.assertTrue(r.succeeded)
        self.assertIn("realvalue1234 ['x', 'y']", r.process.stdout,
                      'running by path must run the unmasked original')
        self.assertIsNone(r.capture_error)
        runs = tina.get_adhoc_script(r.hash)['runs']
        self.assertEqual([(x['kind'], x['exit_code'], x['succeeded']) for x in runs],
                         [('run', 4, 1)])

    def test_07_run_by_hash_prefix_runs_the_stored_copy(self):
        p = self.script('a.py', 'import sys\nprint("stored", sys.argv[1:])\n')
        first = tina.invoke_adhoc_script(p, 'echo args')
        p.unlink()   # the scratch file is gone; the stored copy is what remains
        again = tina.invoke_adhoc_script(first.hash[:8], argument_list=['z'])
        self.assertTrue(again.succeeded)
        self.assertIn("stored ['z']", again.process.stdout)
        self.assertEqual(again.warnings, [])
        self.assertEqual(len(tina.get_adhoc_script(first.hash)['runs']), 2)

    def test_08_masked_copy_warns_when_run_by_hash(self):
        p = self.script('a.py', 'TOKEN = "abcd1234efgh"\nprint("ok")\n')
        first = tina.invoke_adhoc_script(p, 'uses a token')
        again = tina.invoke_adhoc_script(first.hash)
        self.assertTrue(again.succeeded)
        self.assertTrue(any('masked' in w for w in again.warnings))

    def test_09_interpreter_choice(self):
        sh = self.script('a', '#!/bin/sh\necho from-shebang\n')
        self.assertIn('from-shebang', tina.invoke_adhoc_script(sh, 'shebang').process.stdout)
        ext = self.script('b.sh', 'echo from-ext\n')
        self.assertIn('from-ext', tina.invoke_adhoc_script(ext, 'extension').process.stdout)
        forced = self.script('c.txt', 'print("forced")\n')
        r = tina.invoke_adhoc_script(forced, 'forced', interpreter=PY)
        self.assertIn('forced', r.process.stdout)
        with self.assertRaises(ValueError):
            tina.invoke_adhoc_script(self.script('d.txt', 'x\n'), 'unknown kind')

    def test_10_capture_failure_never_breaks_the_run(self):
        blocker = self.tmp / 'blocker-file'
        blocker.write_text('a file where the store directory should be')
        os.environ['TINA_HOME'] = str(blocker)
        r = tina.invoke_adhoc_script(self.script('a.py', 'print("still ran")\n'), 'x')
        self.assertTrue(r.succeeded)
        self.assertIn('still ran', r.process.stdout)
        self.assertIsNone(r.hash)
        self.assertIn('could not store', r.capture_error)

    def test_11_logging_contract(self):
        tina.invoke_adhoc_script(self.script('a.py', 'pass\n'), 'log me')
        tina.save_adhoc_script(self.script('b.py', 'pass  # b\n'), 'save me')
        events = [(e['function'], e['status']) for e in tina.get_log()
                  if e['function'] in ('invoke_adhoc_script', 'save_adhoc_script')]
        for fn in ('invoke_adhoc_script', 'save_adhoc_script'):
            self.assertIn((fn, 'started'), events)
            self.assertIn((fn, 'succeeded'), events)


class Finding(AdhocCase):
    def test_12_keyword_hits_rank_first(self):
        kw = tina.save_adhoc_script(self.script('a.py', 'pass  # a\n'), 'tidy up a folder',
                                    keywords='rename,photos,exif')
        text = tina.save_adhoc_script(self.script('b.py', 'pass  # b\n'),
                                      'renaming photos is mentioned only in this intent',
                                      keywords='misc,other,stuff')
        hits = tina.find_adhoc_scripts('renaming photos')
        self.assertEqual([h.hash for h in hits[:2]], [kw.hash, text.hash])
        self.assertEqual(hits[0].keyword_hits, 2, "'renaming' meets 'rename', 'photos' 'photos'")
        self.assertEqual(hits[1].keyword_hits, 0)

    def test_13_hostile_queries_do_not_raise(self):
        tina.save_adhoc_script(self.script('a.py', 'pass\n'), 'rotate k8s secrets',
                               keywords='k8s,secrets,rotate')
        for q in ('k8s-secrets', 'c++ "quoted', 'foo:bar NEAR(x)', 'secrets*', 'AND OR NOT secrets'):
            tina.find_adhoc_scripts(q)
        self.assertEqual(len(tina.find_adhoc_scripts('k8s-secrets')), 1)
        # Reachable only through FTS (its keywords say nothing about it): a
        # hostile query must still reach the full-text tier, not just not-raise.
        fts_only = tina.save_adhoc_script(self.script('b.py', 'pass  # b\n'),
                                          'prune old c++ build artefacts',
                                          keywords='cleanup,disk,cache')
        self.assertIn(fts_only.hash, [m.hash for m in tina.find_adhoc_scripts('c++ artefacts:old')])

    def test_14_similar_scripts_are_reported_on_save(self):
        a = tina.save_adhoc_script(self.script('a.py', 'pass  # a\n'), 'dedupe photos',
                                   keywords='dedupe,photo,perceptual-hash')
        b = tina.save_adhoc_script(self.script('b.py', 'pass  # b\n'), 'dedupe pictures',
                                   keywords='dedupe,photos,hash')
        self.assertEqual([s['hash'] for s in b.similar], [a.hash])


class Candidates(AdhocCase):
    def test_15_reuse_across_sessions_qualifies(self):
        p = self.script('a.py', 'pass\n')
        r = tina.invoke_adhoc_script(p, 'one')
        self.assertEqual(tina.get_adhoc_candidates(), [])
        self.session('other-session')
        tina.invoke_adhoc_script(r.hash, 'two')
        c = tina.get_adhoc_candidates()
        self.assertEqual([x['hash'] for x in c], [r.hash])
        self.assertEqual(c[0]['sessions'], 2)

    def test_16_failed_runs_do_not_count(self):
        p = self.script('a.py', 'import sys; sys.exit(1)\n')
        r = tina.invoke_adhoc_script(p, 'fails')
        for sid in ('s2', 's3'):
            self.session(sid)
            tina.invoke_adhoc_script(r.hash)
        self.assertEqual(tina.get_adhoc_candidates(), [])

    def test_17_near_duplicates_count_as_a_family(self):
        a = tina.save_adhoc_script(self.script('a.py', 'pass  # a\n'), 'dedupe photos',
                                   keywords='dedupe,photo,perceptual-hash')
        self.session('s2')
        b = tina.save_adhoc_script(self.script('b.py', 'pass  # b\n'), 'dedupe pictures',
                                   keywords='dedupe,photos,perceptual,hash')
        self.session('s3')
        tina.save_adhoc_script(self.script('c.py', 'pass  # c\n'), 'unrelated thing',
                               keywords='dedupe,invoices,pdf')
        c = {x['hash']: x for x in tina.get_adhoc_candidates()}
        self.assertEqual(set(c), {a.hash, b.hash})
        self.assertEqual(c[a.hash]['related'], [b.hash])
        self.assertIn('family', c[a.hash]['reason'])

    def test_18_many_uses_in_one_session_qualify(self):
        p = self.script('a.py', 'pass\n')
        r = tina.invoke_adhoc_script(p, 'x')
        tina.invoke_adhoc_script(r.hash)
        self.assertEqual(tina.get_adhoc_candidates(), [])
        tina.invoke_adhoc_script(r.hash)
        self.assertEqual(len(tina.get_adhoc_candidates()), 1)


class Cli(AdhocCase):
    def tina(self, *args):
        code = ('import sys; sys.path.insert(0, %r); import tina; tina.set_log_root(%r); '
                'sys.exit(tina.main(sys.argv[1:]))') % (str(REPO / 'TINA'), str(self.tmp / 'logs'))
        return subprocess.run([PY, '-c', code, *args], capture_output=True, text=True, timeout=60)

    def test_19_run_passes_script_args_and_exit_code(self):
        p = self.script('a.py', 'import sys\nprint(sys.argv[1:])\nsys.exit(5)\n')
        r = self.tina('adhoc', 'run', str(p), '--intent', 'cli run', '--keywords', 'a,b,c',
                      '--', '--intent', 'y', '--flag')
        self.assertEqual(r.returncode, 5, r.stderr)
        self.assertEqual(r.stdout, "['--intent', 'y', '--flag']\n")
        self.assertIn('tina adhoc: kept as', r.stderr)
        h = r.stderr.split('kept as ')[1][:12]
        show = json.loads(self.tina('adhoc', 'show', h, '--json').stdout)
        self.assertEqual(show['intent'], 'cli run')
        self.assertEqual(show['runs'][0]['arguments'], '--intent y --flag')

    def test_20_find_save_candidates_and_usage_errors(self):
        p = self.script('a.py', 'pass\n')
        s = json.loads(self.tina('adhoc', 'save', str(p), '--intent', 'parse nginx logs',
                                 '--keywords', 'nginx,logs,parse', '--json').stdout)
        found = self.tina('adhoc', 'find', 'nginx', 'log')
        self.assertEqual(found.returncode, 0)
        self.assertIn(s['hash'][:12], found.stdout)
        self.assertEqual(json.loads(self.tina('adhoc', 'candidates', '--json').stdout), [])
        self.assertEqual(self.tina('adhoc', 'run', 'nope.py', '--intent', 'x').returncode, 2)
        self.assertEqual(self.tina('adhoc', 'save', str(p)).returncode, 2)   # no --intent
        missing = self.tina('adhoc', 'run', str(p), '--intent', 'x', '--interpreter', 'no-such-xyz')
        self.assertEqual(missing.returncode, 127)

    def test_21_never_touches_the_real_store(self):
        real = Path(os.path.expanduser('~')) / '.tina'
        self.assertTrue(str(real).startswith(str(self.tmp)),
                        'HOME must point into the temp dir during tests')
        self.assertTrue(os.environ['TINA_HOME'].startswith(str(self.tmp)))


if __name__ == '__main__':
    unittest.main()
