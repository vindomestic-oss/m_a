#!/usr/bin/env python3
"""Regression tests of the motif analysis, search and score preparation.

  python tests/run_tests.py                 all tests (~2-3 minutes: real pieces are rendered)
  python tests/run_tests.py --fast          synthetic examples only (a few seconds)
  python tests/run_tests.py --only n_both   tests whose name contains the text
  python tests/run_tests.py --update-baseline   rewrite tests/baseline.json (dictionary snapshots)

Run it after every change of reader/motif_analysis.py, reader/app.py or convert/preparation code.
Exit code 0 = everything passed.  Test files: test_synthetic.py (rules on letter examples),
test_real_files.py (pieces of the corpus, ties, volta, editor, snapshots), test_examples.py (the Examples/ folder)."""
import argparse
import os
import sys
import time
import traceback
import warnings

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
warnings.filterwarnings('ignore')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--fast', action='store_true', help='synthetic examples only')
    ap.add_argument('--only', default=None, help='run tests whose name contains this text')
    ap.add_argument('--update-baseline', action='store_true', help='rewrite tests/baseline.json')
    args = ap.parse_args()

    import helpers
    helpers.UPDATE_BASELINE = args.update_baseline
    import test_synthetic
    mods = [test_synthetic]
    if not args.fast:
        import test_real_files
        import test_examples
        mods.append(test_real_files)
        mods.append(test_examples)

    tests = [(m.__name__, name, fn) for m in mods for name, fn in vars(m).items()
             if name.startswith('test_') and callable(fn)]
    if args.only:
        tests = [t for t in tests if args.only in t[1]]
    failed = []
    t0 = time.time()
    for mod, name, fn in tests:
        t = time.time()
        try:
            note = fn()
            print(f'PASS  {name:62s} {time.time() - t:5.1f}s' + (f'  ({note})' if note else ''), flush=True)
        except AssertionError as e:
            failed.append(name)
            print(f'FAIL  {name:62s} {time.time() - t:5.1f}s\n      {str(e)[:900]}', flush=True)
        except Exception:
            failed.append(name)
            print(f'ERROR {name:62s} {time.time() - t:5.1f}s\n{traceback.format_exc()[-900:]}', flush=True)
    print(f'\n{len(tests) - len(failed)}/{len(tests)} passed in {time.time() - t0:.0f}s'
          + (f'  FAILED: {", ".join(failed)}' if failed else ''))
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
