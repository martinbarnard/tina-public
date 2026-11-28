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
        self.assertIn('could not record the run', r.capture_error)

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
        c = tina.get_adhoc_candidates()
        self.assertEqual(len(c), 1, 'a family is listed once')
        self.assertEqual({c[0]['hash'], *c[0]['related']}, {a.hash, b.hash})
        self.assertIn('family', c[0]['reason'])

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
        # With TINA_HOME unset the store falls back to ~/.tina, and HOME is
        # the temp dir during tests: prove the fallback lands there.
        del os.environ['TINA_HOME']
        s = tina.save_adhoc_script(self.script('a.py', 'pass\n'), 'fallback root')
        self.assertTrue(s.path.startswith(str(self.tmp / 'home' / '.tina')), s.path)



class ReviewRegressions(AdhocCase):
    """One test per finding of the first code review (M = major, m = minor)."""

    def _lock_db(self):
        import sqlite3
        conn = sqlite3.connect(str(self.store / 'tina.db'), isolation_level=None)
        conn.execute('BEGIN EXCLUSIVE')
        self.addCleanup(conn.close)
        return conn

    def test_22_M1_run_by_hash_survives_a_locked_store(self):
        first = tina.invoke_adhoc_script(self.script('a.py', 'print("ran")\n'), 'lock test')
        os.environ['TINA_DB_TIMEOUT'] = '0.3'
        self.addCleanup(os.environ.pop, 'TINA_DB_TIMEOUT', None)
        self._lock_db()
        r = tina.invoke_adhoc_script(first.hash[:8], keywords='more,words')
        self.assertTrue(r.succeeded)
        self.assertIn('ran', r.process.stdout)
        self.assertIsNotNone(r.capture_error)

    def test_23_M1_run_by_hash_survives_a_read_only_store(self):
        first = tina.invoke_adhoc_script(self.script('a.py', 'print("ran")\n'), 'ro test')
        db = self.store / 'tina.db'
        os.chmod(db, 0o400)
        self.addCleanup(os.chmod, db, 0o600)
        r = tina.invoke_adhoc_script(first.hash)
        self.assertTrue(r.succeeded)
        self.assertIn('could not record', r.capture_error)
        # and reads still work against a read-only store
        self.assertEqual(len(tina.find_adhoc_scripts('ro test')), 1)

    def test_24_M2_concurrent_writers_of_one_new_script(self):
        p = self.script('a.py', 'import time; time.sleep(0.2); print("x")\n')
        code = ('import sys; sys.path.insert(0, %r); import tina; tina.set_log_root(%r); '
                'r = tina.invoke_adhoc_script(sys.argv[1], "race"); '
                'print("CAPTURE", r.capture_error)') % (str(REPO / 'TINA'), str(self.tmp / 'logs'))
        procs = [subprocess.Popen([PY, '-c', code, str(p)], stdout=subprocess.PIPE, text=True,
                                  env={**os.environ, 'TINA_SESSION_ID': f's{i}'})
                 for i in range(6)]
        outs = [pr.communicate(timeout=60)[0] for pr in procs]
        for o in outs:
            self.assertIn('CAPTURE None', o)
        hits = tina.find_adhoc_scripts('race')
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].uses, 6)
        self.assertEqual(hits[0].sessions, 6)

    def test_25_M3_token_formats_in_arguments_are_masked(self):
        ghp, ant = 'ghp_' + 'C' * 36, 'sk-ant-' + 'd' * 40
        r = tina.invoke_adhoc_script(self.script('a.py', 'pass\n'), 'push', [ghp, ant, 'plain'])
        info = json.dumps(tina.get_adhoc_script(r.hash))
        logs = json.dumps(tina.get_log())
        for blob in (info, logs):
            self.assertNotIn('CCCCCCCC', blob)
            self.assertNotIn('dddddddd', blob)
        self.assertIn('[REDACTED] [REDACTED] plain', info)

    def test_26_M4_ordinary_code_is_not_mangled(self):
        body = '\n'.join([
            'client = Client(',
            '    token=token,',
            '    api_key=api_key,',
            '    password=args.password,',
            ')',
            'MAX_TOKENS=4096',
            'tokenizer_name = "bert-base-uncased"',
            'TOKEN_URL = "https://oauth2.googleapis.com/token"',
            'CREDENTIALS_FILE = "service-account.json"',
            "fts = \"fts5(x, tokenize='porter unicode61')\"",
            '',
        ])
        s = tina.save_adhoc_script(self.script('c.py', body), 'normal python')
        self.assertEqual(Path(s.path).read_text(), body)
        self.assertEqual(s.masked, 0)
        sh = tina.save_adhoc_script(self.script('c.sh', 'MAX_TOKENS=4096\nTOKEN_URL=https://x/y\n'),
                                    'normal shell')
        self.assertEqual(sh.masked, 0)

    def test_27_m1_more_secret_shapes_are_masked(self):
        cases = {
            'a.py': ('password = "pa$$w0rd123"', 'pa$$w0rd123'),
            'b.py': ("os.environ['GITHUB_TOKEN'] = 'abcd1234wxyz'", 'abcd1234wxyz'),
            'c.sh': ('export DB_PASS=hunter2hunter2', 'hunter2hunter2'),
            'd.sh': ('MYSQL_PWD=s3cretpw', 's3cretpw'),
            'e.yaml': ('token: abcdef123456', 'abcdef123456'),
            'f.py': ('jwt = "eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2Q"', 'SflKxwRJ'),
            'g.txt': ('-----BEGIN PGP PRIVATE KEY BLOCK-----\nlQOYBF\n'
                      '-----END PGP PRIVATE KEY BLOCK-----', 'lQOYBF'),
            'h.py': ('dsn = "postgres://app:pa$$word9@db:5432/x"', 'pa$$word9'),
        }
        for name, (line, secret) in cases.items():
            s = tina.save_adhoc_script(self.script(name, line + '\n'), f'case {name}')
            self.assertNotIn(secret, Path(s.path).read_text(), name)

    def test_28_M5_masking_is_linear_on_long_lines(self):
        import time
        line = 'x = "' + 'ab12' * 65536 + '"\n'          # 256 KB, one line
        words = ('alpha beta_gamma delta ' * 12000) + '\n'
        t0 = time.perf_counter()
        for mode in ('code', 'shell', 'data'):
            tina._mask_secrets(line, mode)
            tina._mask_secrets(words, mode)
        self.assertLess(time.perf_counter() - t0, 2.0)

    def test_29_m2_never_successful_scripts_are_not_candidates(self):
        a = tina.invoke_adhoc_script(self.script('a.py', 'pass  # a\n'), 'dedupe photos',
                                     keywords='dedupe,photo,perceptual-hash')
        self.session('s2')
        tina.invoke_adhoc_script(self.script('b.py', 'pass  # b\n'), 'dedupe pics',
                                 keywords='dedupe,photo,hash')
        self.session('s3')
        bad = tina.invoke_adhoc_script(self.script('c.py', 'import sys; sys.exit(1)\n'),
                                       'dedupe broken', keywords='dedupe,photo,perceptual')
        hashes = {h for c in tina.get_adhoc_candidates() for h in (c['hash'], *c['related'])}
        self.assertIn(a.hash, hashes)
        self.assertNotIn(bad.hash, hashes)

    def test_30_m3_no_session_id_is_not_a_session(self):
        p = self.script('a.py', 'pass\n')
        os.environ['TINA_SESSION_ID'] = ''
        saved = os.environ.pop('CLAUDE_CODE_SESSION_ID', None)
        if saved is not None:
            self.addCleanup(os.environ.__setitem__, 'CLAUDE_CODE_SESSION_ID', saved)
        r = tina.invoke_adhoc_script(p, 'xylophone tuning')
        self.session('named')
        tina.invoke_adhoc_script(r.hash)
        self.assertEqual(tina.get_adhoc_candidates(), [])
        self.assertEqual(tina.find_adhoc_scripts('xylophone')[0].sessions, 1)

    def test_31_m5_exit_zero_outside_ok_codes_fails(self):
        p = self.script('a.py', 'pass\n')
        self.assertEqual(Cli.tina(self, 'adhoc', 'run', str(p), '--intent', 'x',
                                  '--ok-codes', '3').returncode, 1)
        self.assertEqual(Cli.tina(self, 'run', '--ok-codes', '3', '--', PY, '-c', 'pass')
                         .returncode, 1)

    def test_32_m4_cli_database_errors_exit_2(self):
        tina.save_adhoc_script(self.script('a.py', 'pass\n'), 'probe')
        self._lock_db()
        env_code = ('import os, sys; os.environ["TINA_DB_TIMEOUT"] = "0.3"; '
                    'sys.path.insert(0, %r); import tina; tina.set_log_root(%r); '
                    'sys.exit(tina.main(sys.argv[1:]))') % (str(REPO / 'TINA'), str(self.tmp / 'logs'))
        r = subprocess.run([PY, '-c', env_code, 'adhoc', 'find', 'probe'],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertNotIn('Traceback', r.stderr)

    def test_33_m7_m8_short_words_count_and_redacted_does_not(self):
        s = tina.save_adhoc_script(self.script('a.py', 'pass\n'), 'backup the db to s3')
        self.assertIn('db', s.keywords)
        self.assertEqual(tina.find_adhoc_scripts('db')[0].hash, s.hash)
        t = tina.save_adhoc_script(self.script('b.py', 'pass  # b\n'),
                                   'push with ghp_' + 'E' * 36 + ' token')
        self.assertNotIn('redacted', t.keywords)

    def test_34_m10_shebang_env_options(self):
        a = self.script('a', '#!/usr/bin/env -S %s -B\nimport sys; print(sys.flags.dont_write_bytecode)\n'
                        % PY)
        self.assertIn('1', tina.invoke_adhoc_script(a, 'env -S').process.stdout)
        b = self.script('b', '#!/usr/bin/env -i %s\nprint("clean env")\n' % PY)
        self.assertIn('clean env', tina.invoke_adhoc_script(b, 'env -i').process.stdout)

    def test_35_m11_store_can_move(self):
        import shutil
        r = tina.invoke_adhoc_script(self.script('a.py', 'print("moved ok")\n'), 'move me')
        moved = self.tmp / f'moved-{self._testMethodName}'
        shutil.copytree(self.store, moved)
        os.environ['TINA_HOME'] = str(moved)
        again = tina.invoke_adhoc_script(r.hash[:10])
        self.assertIn('moved ok', again.process.stdout)
        self.assertTrue(tina.get_adhoc_script(r.hash)['path'].startswith(str(moved)))
        self.assertTrue(tina.find_adhoc_scripts('move')[0].path.startswith(str(moved)))

    def test_36_m13_keywords_stay_capped(self):
        p = self.script('a.py', 'pass\n')
        r = tina.invoke_adhoc_script(p, 'one two three four five', keywords='k1,k2')
        for batch in ('k3,k4,k5', 'k6,k7,k8', 'k9,k10'):
            r = tina.invoke_adhoc_script(r.hash, keywords=batch)
        self.assertEqual(len(tina.get_adhoc_script(r.hash)['keywords']), 6)


class NeglectGuards(AdhocCase):
    """Existing tools must not lose out to throwaway scripts."""

    def test_37_tina_functions_and_skills_rank_first(self):
        skill = Path(os.environ['HOME']) / '.claude' / 'skills' / 'gpx-tools'
        skill.mkdir(parents=True, exist_ok=True)
        (skill / 'SKILL.md').write_text('---\nname: gpx-tools\n'
                                        'description: Convert GPX tracks to GeoJSON\n---\n')
        self.addCleanup(lambda: (skill / 'SKILL.md').unlink())
        s = tina.save_adhoc_script(self.script('a.py', 'pass\n'), 'convert gpx to geojson',
                                   keywords='gpx,geojson,convert')
        hits = tina.find_adhoc_scripts('convert gpx geojson')
        self.assertEqual([(h.kind, h.path) for h in hits[:1]], [('skill', 'gpx-tools')])
        self.assertEqual(hits[1].hash, s.hash)
        fn = tina.find_adhoc_scripts('invoke pipeline')
        self.assertEqual((fn[0].kind, fn[0].path), ('function', 'tina.invoke_pipeline'))

    def test_38_superseded_scripts_step_aside(self):
        old = tina.invoke_adhoc_script(self.script('a.py', 'pass  # a\n'), 'parse nginx logs',
                                       keywords='nginx,logs,parse')
        new = tina.invoke_adhoc_script(self.script('b.py', 'pass  # b\n'), 'parse nginx logs v2',
                                       keywords='nginx,logs,parse')
        tina.set_adhoc_superseded(old.hash[:8], new.hash)
        hits = [h for h in tina.find_adhoc_scripts('nginx logs') if h.kind == 'script']
        self.assertEqual([h.hash for h in hits], [new.hash, old.hash])
        self.assertEqual(hits[1].superseded_by, new.hash)
        r = tina.invoke_adhoc_script(old.hash)
        self.assertTrue(any('superseded' in w for w in r.warnings))
        for sid in ('s2', 's3'):
            self.session(sid)
            tina.invoke_adhoc_script(old.hash)
        self.assertNotIn(old.hash, [c['hash'] for c in tina.get_adhoc_candidates()])
        tina.set_adhoc_superseded(old.hash, None)
        self.assertIsNone(tina.get_adhoc_script(old.hash)['superseded_by'])

    def test_39_big_families_are_flagged_for_consolidation(self):
        for i, sid in enumerate(('s1', 's2', 's3')):
            self.session(sid)
            tina.invoke_adhoc_script(self.script(f'{i}.py', f'pass  # {i}\n'), f'resize images {i}',
                                     keywords='resize,images,thumbnail')
        c = tina.get_adhoc_candidates()
        self.assertEqual(len(c), 1)
        self.assertIn('3 near-duplicates: consolidate', c[0]['reason'])

    def test_40_cli_supersede(self):
        p = self.script('a.py', 'pass\n')
        r = tina.invoke_adhoc_script(p, 'x')
        out = Cli.tina(self, 'adhoc', 'supersede', r.hash[:8], 'tina.some_fn')
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout)['superseded_by'], 'tina.some_fn')
        self.assertEqual(Cli.tina(self, 'adhoc', 'supersede', r.hash[:8]).returncode, 2)


class SecondReview(AdhocCase):
    """One test per finding of the second review (N1-N11)."""

    def test_41_N1_python_under_other_shebangs_is_code(self):
        body = 'client = Client(\n    token=token,\n    api_key=api_key,\n)\n'
        for name, bang in (('b.py', '#!/usr/bin/env -S uv run --script\n'),
                           ('c', '#!/usr/bin/env pypy3\n')):
            s = tina.save_adhoc_script(self.script(name, bang + body), f'shebang {name}')
            self.assertEqual(s.masked, 0, name)
            self.assertIn('token=token,', Path(s.path).read_text(), name)

    def test_41b_unknown_shells_and_data_files_stay_masked(self):
        # Deny-by-default: anything not recognised as code gets bare-value masking.
        for name, body in (('a', '#!/bin/dash\nexport GH_TOKEN=abcd1234efgh\n'),
                           ('b', '#!/bin/ksh\nDB_PASS=abcd1234efgh\n'),
                           ('c', '#!/usr/bin/env fish\nset -x API_KEY abc\nAPI_KEY=abcd1234efgh\n'),
                           ('d.txt', 'token: abcd1234efgh\n'),
                           ('e.netrc', 'password=abcd1234efgh\n'),
                           ('f', 'MYSQL_PWD=abcd1234efgh\n')):
            s = tina.save_adhoc_script(self.script(name, body), f'plain {name}')
            self.assertNotIn('abcd1234efgh', Path(s.path).read_text(), name)

    def test_41c_third_review_minors(self):
        # an explicit interpreter never relaxes masking: an extensionless
        # file stays 'data' (over-masked, the safe direction), and still runs
        p = self.script('myscript', 'value = 5\ntoken=value\nprint("ok")\n')
        r = tina.invoke_adhoc_script(p, 'no ext', interpreter=PY)
        self.assertIn('ok', r.process.stdout)
        self.assertIn('token=[REDACTED]', Path(r.script.path).read_text())
        # shell separators survive masking; long names are still names
        s = tina.save_adhoc_script(self.script('a.sh', 'PASSWORD=secret123; ./run.sh\n'
                                               'MY_APP_PROD_EU_WEST_DB_ADMIN_PASSWORD="abcd1234"\n'),
                                   'separators')
        stored = Path(s.path).read_text()
        self.assertIn('PASSWORD=[REDACTED]; ./run.sh', stored)
        self.assertNotIn('abcd1234', stored)

    def test_41d_the_program_decides_and_data_values_are_whole(self):
        # a shell shebang outranks a .py name: still masked
        s = tina.save_adhoc_script(self.script('x.py', '#!/bin/bash\nGH_TOKEN=abcd1234efgh\n'),
                                   'bash named .py')
        self.assertNotIn('abcd1234efgh', Path(s.path).read_text())
        # data files: the whole value, separators and all
        for name in ('.env', 'c.ini', 'd.netrc'):
            d = tina.save_adhoc_script(self.script(name, 'PASSWORD=abcd;efgh|ijkl&mnop\n'),
                                       f'data {name}')
            stored = Path(d.path).read_text()
            for part in ('abcd', 'efgh', 'ijkl', 'mnop'):
                self.assertNotIn(part, stored, name)
        # shell without a space after ';' is not a separator: masked whole
        sh = tina.save_adhoc_script(self.script('e.sh', 'PASSWORD=abcd;efgh\n'), 'shell no space')
        self.assertNotIn('efgh', Path(sh.path).read_text())
        # an explicit interpreter cannot downgrade a shell file to code
        r = tina.invoke_adhoc_script(self.script('f', '#!/bin/sh\nGH_TOKEN=abcd1234efgh\n'),
                                     'python despite sh shebang', interpreter=PY)
        self.assertNotIn('abcd1234efgh', Path(r.script.path).read_text())
        # ...but a stricter interpreter tightens a code file
        r2 = tina.save_adhoc_script(self.script('g.py', 'X=1\n'), 'g')   # baseline: code
        self.assertEqual(tina._text_mode(Path('g.py'), 'X=1\n', 'python', 'bash'), 'shell')
        # launchers are looked past to the real program; none found means data
        R = tina._resolve_program
        self.assertEqual(R(['sudo', '-u', 'deploy', 'bash']), 'bash')
        self.assertEqual(R(['timeout', '10', 'python3', '-u']), 'python')
        self.assertEqual(R(['nice', '-n', '5', 'node']), 'node')
        self.assertEqual(R(['poetry', 'run', 'python']), 'python')
        self.assertEqual(R(['uv', 'run', '--script']), 'python')
        self.assertIsNone(R(['nohup']))
        self.assertIsNone(R(['sudo']))
        for bang, expect in (('#!/usr/bin/env -S sudo bash\n', 'shell'),
                             ('#!/usr/bin/env -S timeout 5 sh\n', 'shell'),
                             ('#!/usr/bin/env nohup\n', 'data'),
                             ('#!/usr/bin/env -S uv run --script\n', 'code')):
            lang = tina._language(Path('x.py'), bang)
            self.assertEqual(tina._text_mode(Path('x.py'), bang, lang), expect, bang)
        sneaky = tina.save_adhoc_script(
            self.script('s.py', '#!/usr/bin/env -S sudo bash\nGH_TOKEN=abcd1234efgh\n'), 'sudo')
        self.assertNotIn('abcd1234efgh', Path(sneaky.path).read_text())
        # shell scripts mask `name: value` heredoc lines too
        hd = tina.save_adhoc_script(self.script('k.sh', 'cat <<EOF\ntoken: abcd1234efgh\nEOF\n'),
                                    'heredoc')
        self.assertNotIn('abcd1234efgh', Path(hd.path).read_text())

    def test_42_N2_a_strong_script_beats_a_weak_function(self):
        s = tina.save_adhoc_script(self.script('a.py', 'pass\n'), 'nginx to json',
                                   keywords='nginx,log,parse,json')
        hits = tina.find_adhoc_scripts('parse nginx log lines into json')
        self.assertEqual((hits[0].kind, hits[0].hash), ('script', s.hash))
        self.assertFalse([h for h in hits if h.kind == 'function' and h.keyword_hits < 3])
        # A function that qualifies (3 of 5 words) still ranks below a script
        # matching all 5, and above one matching fewer.
        best = tina.save_adhoc_script(self.script('b.py', 'pass  # b\n'), 'nightly backups',
                                      keywords='pipeline,step,report,nightly,backup')
        weak = tina.save_adhoc_script(self.script('c.py', 'pass  # c\n'), 'weak',
                                      keywords='nightly,cron')
        order = [(h.kind, h.hash or h.path) for h in
                 tina.find_adhoc_scripts('pipeline step report nightly backup')]
        self.assertEqual(order[:3], [('script', best.hash), ('function', 'tina.invoke_pipeline'),
                                     ('script', weak.hash)])

    def test_43_N3_kebab_chains_mask_in_linear_time(self):
        import time
        t0 = time.perf_counter()
        for mode in ('code', 'shell', 'data'):
            tina._mask_secrets('a-' * 32768 + '\n', mode)     # 64 KB of a-a-a-…
            tina._mask_secrets('x_' * 32768 + '\n', mode)
            tina._mask_secrets('TOKEN=' + 'a;' * 32768 + '\n', mode)
        self.assertLess(time.perf_counter() - t0, 2.0)

    def test_44_N4_a_literal_redacted_is_not_a_masked_secret(self):
        r = tina.invoke_adhoc_script(self.script('a.py', 'print("[REDACTED]")\n'), 'redactor')
        again = tina.invoke_adhoc_script(r.hash)
        self.assertEqual(again.warnings, [])

    def test_45_N5_yaml_literals_kept_inline_shell_masked(self):
        y = tina.save_adhoc_script(self.script('c.yaml', 'pass: true\ntoken: null\nauth: none\n'),
                                   'yaml literals')
        self.assertEqual(y.masked, 0)
        sh = tina.save_adhoc_script(self.script('r.sh', 'API_KEY=abcd1234efgh ./run.sh\n'),
                                    'inline env')
        self.assertNotIn('abcd1234efgh', Path(sh.path).read_text())

    def test_46_N6_pre_release_layout_is_refused_not_corrupted(self):
        import sqlite3
        self.store.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.store / 'tina.db'))
        conn.execute('CREATE TABLE scripts (hash TEXT PRIMARY KEY, path TEXT)')
        conn.commit()
        conn.close()
        with self.assertRaises(tina.TINAError):
            tina.save_adhoc_script(self.script('a.py', 'pass\n'), 'old layout')
        with self.assertRaises(tina.TINAError):   # reads refuse it too, cleanly
            tina.find_adhoc_scripts('old layout')

    def test_47_N9_folded_skill_descriptions_are_indexed(self):
        skill = Path(os.environ['HOME']) / '.claude' / 'skills' / 'folded'
        skill.mkdir(parents=True, exist_ok=True)
        (skill / 'SKILL.md').write_text('---\nname: folded\ndescription: >\n'
                                        '  Transcode podcast audio\n  to opus\n---\n')
        self.addCleanup(lambda: (skill / 'SKILL.md').unlink())
        hits = tina.find_adhoc_scripts('transcode podcast audio')
        self.assertEqual((hits[0].kind, hits[0].path), ('skill', 'folded'))
        self.assertIn('podcast', hits[0].intent)

    def test_48_N11_supersede_validates_its_target(self):
        a = tina.invoke_adhoc_script(self.script('a.py', 'pass  # a\n'), 'a')
        with self.assertRaises(ValueError):
            tina.set_adhoc_superseded(a.hash, a.hash[:10])
        with self.assertRaises(tina.TINAError):
            tina.set_adhoc_superseded(a.hash, 'abcdef1234')   # no such stored script
        b = tina.invoke_adhoc_script(self.script('b.py', 'pass  # b\n'), 'b')
        self.assertEqual(tina.set_adhoc_superseded(a.hash, b.hash[:8])['superseded_by'], b.hash)

if __name__ == '__main__':
    unittest.main()
