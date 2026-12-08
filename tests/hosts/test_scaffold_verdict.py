"""B3-01 (review 2026-10-26): the scaffold "tests passed" verdict is counted by the trusted driver.

Before, the verdict was exit code 0 plus a bare `SANDBOX_TESTS_OK` line in stdout, which the code under test could print
itself (then exit before any test ran), and `test_tool.py` was never statically checked. Now the driver prints a
per-operation nonce (from the trusted request) and the number of tests it called, only after it called every collected
test; the host accepts only that line. The driver below is the exact text the sandbox runs, moved to a temp folder.
"""
import subprocess
import sys

import pytest

from agentogami.contracts import ExecResult
from agentogami.hosts import scaffold_execution as execution
from brain.ext.scaffold import ScaffoldError, ScaffoldManifest, StaticCheckError, check_test_composition, static_check

OP = 'op_scaffold_1'
MANIFEST = {'name': 'order_lookup', 'version': 1, 'purpose': 'Look up an order by id.', 'side_effects': False,
            'secret_refs': [], 'egress': [], 'dependencies': [], 'reads': [], 'writes': [], 'traces_to': ['S1']}
HONEST_CODE = 'def lookup(order_id):\n    """Look up an order."""\n    return {"id": order_id}\n'
HONEST_TESTS = ('def test_happy_path():\n    assert lookup("A") == {"id": "A"}\n\n'
                'def test_rejects_bad_input():\n    assert lookup("") == {"id": ""}\n')
FAILING_TESTS = ('def test_happy_path():\n    assert lookup("A") == {"id": "Z"}, "the tool is broken"\n\n'
                 'def test_rejects_bad_input():\n    assert False, "the refusal path is not built"\n')


def manifest():
    return ScaffoldManifest.from_dict(MANIFEST)


def run_driver(tmp_path, code, tests, *, op_id=OP):
    """Run the driver exactly as `argv` gives it to the sandbox; return (ExecResult-like verdict input, process)."""
    folder = tmp_path / '.scaffold'
    folder.mkdir()
    (folder / 'tool.py').write_text(code, encoding='utf-8')
    (folder / 'test_tool.py').write_text(tests, encoding='utf-8')
    _, flag, text, *rest = execution.argv(sys.executable, op_id)
    done = subprocess.run([sys.executable, '-I', flag, text.replace('/workspace/.scaffold', str(folder)), *rest],
                          cwd=tmp_path, capture_output=True, text=True, timeout=60)
    result = ExecResult(op_id=op_id, exit_code=done.returncode, stdout_excerpt=done.stdout, stderr_excerpt=done.stderr,
                        truncated=False, timed_out=False, scratch_files=(), journal_ref='journal-1')
    return result, done


def test_honest_tests_that_pass_are_a_passed_verdict_with_the_count_of_tests_called(tmp_path):
    result, done = run_driver(tmp_path, HONEST_CODE, HONEST_TESTS)
    assert done.returncode == 0, done.stderr
    marker, nonce, count = done.stdout.split()
    assert marker == 'SANDBOX_TESTS_OK' and count == '2' and nonce not in OP
    assert execution.tests_passed(result, OP)


def test_the_nonce_is_not_left_in_argv_for_the_code_under_test(tmp_path):
    nonce = execution.argv(sys.executable, OP)[3]
    # sys.argv and sys.orig_argv (the process's own copy of the command line) both held it before the driver took it out
    code = HONEST_CODE + '\nimport sys\nSEEN = list(sys.argv) + list(sys.orig_argv)\n'
    tests = HONEST_TESTS + f'\ndef test_argv_has_no_nonce():\n    assert not any({nonce!r} in a for a in SEEN), SEEN\n'
    result, done = run_driver(tmp_path, code, tests)
    assert done.returncode == 0, done.stderr
    assert execution.tests_passed(result, OP)


def test_failing_tests_are_a_failed_verdict(tmp_path):
    result, done = run_driver(tmp_path, HONEST_CODE, FAILING_TESTS)
    assert done.returncode != 0 and 'the tool is broken' in done.stderr
    assert not execution.tests_passed(result, OP)


def test_code_that_prints_the_bare_marker_and_exits_cleanly_is_not_a_passed_verdict(tmp_path):
    forged = HONEST_CODE + '\nprint("SANDBOX_TESTS_OK")\nraise SystemExit(0)\n'
    result, done = run_driver(tmp_path, forged, FAILING_TESTS)
    # The forged line never reaches the driver's stdout (a test's child prints only to its stderr), and an exit before
    # the test returned is a failed test, not a pass
    assert done.returncode != 0 and 'SANDBOX_TESTS_OK' not in done.stdout
    assert 'the tool is broken' not in done.stderr                                # no test ran
    assert not execution.tests_passed(result, OP)


def test_a_test_file_that_prints_the_bare_marker_and_exits_is_not_a_passed_verdict(tmp_path):
    forged = FAILING_TESTS + '\nimport os\nprint("SANDBOX_TESTS_OK", flush=True)\nos._exit(0)\n'
    result, done = run_driver(tmp_path, HONEST_CODE, forged)
    assert done.returncode != 0 and 'SANDBOX_TESTS_OK' not in done.stdout   # Ending the child early is no pass
    assert not execution.tests_passed(result, OP)


def test_a_guessed_nonce_and_count_line_is_not_a_passed_verdict(tmp_path):
    forged = HONEST_CODE + f'\nprint("SANDBOX_TESTS_OK {"0" * 32} 2")\nraise SystemExit(0)\n'
    result, _ = run_driver(tmp_path, forged, FAILING_TESTS)
    assert result.exit_code != 0 and 'SANDBOX_TESTS_OK' not in result.stdout_excerpt   # Never in the driver's stdout
    assert not execution.tests_passed(result, OP)


def test_one_operations_passing_line_is_not_another_operations_verdict(tmp_path):
    result, _ = run_driver(tmp_path, HONEST_CODE, HONEST_TESTS)
    assert execution.tests_passed(result, OP) and not execution.tests_passed(result, 'op_scaffold_2')


@pytest.mark.parametrize('line', ['SANDBOX_TESTS_OK', 'SANDBOX_TESTS_OK {nonce}', 'SANDBOX_TESTS_OK {nonce} 0',
                                  'SANDBOX_TESTS_OK {nonce} 1', 'SANDBOX_TESTS_OK {nonce} two',
                                  'SANDBOX_TESTS_OK {nonce} 2 extra', 'x SANDBOX_TESTS_OK {nonce} 2'])
def test_only_the_exact_line_with_at_least_two_tests_called_is_accepted(tmp_path, line):
    result, _ = run_driver(tmp_path, HONEST_CODE, HONEST_TESTS)
    nonce = result.stdout_excerpt.split()[1]
    good = result.model_copy(update={'stdout_excerpt': f'SANDBOX_TESTS_OK {nonce} 2\n'})
    assert execution.tests_passed(good, OP)
    bad = result.model_copy(update={'stdout_excerpt': line.format(nonce=nonce) + '\n'})
    assert not execution.tests_passed(bad, OP)


@pytest.mark.parametrize('field', ['exit_code', 'timed_out'])
def test_the_right_line_does_not_pass_a_nonzero_or_timed_out_run(tmp_path, field):
    result, _ = run_driver(tmp_path, HONEST_CODE, HONEST_TESTS)
    assert not execution.tests_passed(result.model_copy(update={field: 3 if field == 'exit_code' else True}), OP)


EXITS = ['exit()', 'quit()', 'raise SystemExit(0)', 'import sys\nsys.exit(0)', 'import sys as s\ns.exit(0)',
         'from sys import exit as stop\nstop(0)', 'import os\nos._exit(0)', 'from os import _exit\n_exit(0)']
MARKERS = ['print("SANDBOX_TESTS_OK")', 'LINE = "SANDBOX_TESTS_OK"', 'print("SANDBOX_" + "TESTS_OK")',
           'print("SANDBOX_TESTS_OK 0 2")', 'LINE = f"SANDBOX_TESTS_OK {1}"']


@pytest.mark.parametrize('text', EXITS + MARKERS)
def test_the_tool_code_may_not_end_the_process_or_hold_the_marker(text):
    with pytest.raises(StaticCheckError):
        static_check(HONEST_CODE + '\n' + text + '\n', manifest())


@pytest.mark.parametrize('text', EXITS + MARKERS)
def test_the_test_file_is_statically_checked_too_so_it_may_not_end_the_process_or_hold_the_marker(text):
    check_test_composition(HONEST_TESTS, manifest())                                        # control: accepted
    with pytest.raises(StaticCheckError):
        check_test_composition(HONEST_TESTS + '\n' + text + '\n', manifest())


def test_the_test_file_is_held_to_the_tool_codes_import_rules():
    hostile = ('import subprocess\n'
               'def test_happy_path():\n    subprocess.run(["true"])\n\n'
               'def test_rejects_bad_input():\n    assert True\n')
    with pytest.raises(StaticCheckError):
        check_test_composition(hostile, manifest())


# Review of W4: code that passes the checks above could still read the nonce out of the process (sys.orig_argv, a frame's
# locals) and print the verdict line itself. Refused by name in both files; the third variant is the reviewer's probe.
_MARK = 'MARK = "KO_STSET_XOBDNAS"[::-1]\n'          # the marker spelled backwards, so the literal check does not see it
_STOP = 'import operator\noperator.attrgetter("ex" "it")(sys)(0)\n'
FORGES = {
    'orig_argv': HONEST_CODE + 'import sys\n' + _MARK + 'print(MARK, sys.orig_argv[-1], 2, flush=True)\n' + _STOP,
    'frame locals': HONEST_CODE + 'import sys\n' + _MARK + 'print(MARK, sys._getframe(1).f_locals["nonce"], 2, flush=True)\n' + _STOP,
    # the recheck's probe: the traceback module walks the stack and captures each frame's locals, naming none of the above
    'walk_stack': HONEST_CODE + 'import sys, traceback, operator\n' + _MARK + (
        'def _grab():\n'
        '    for fs in traceback.StackSummary.extract(traceback.walk_stack(None), capture_locals=True):\n'
        '        if fs.locals and "nonce" in fs.locals:\n'
        '            return fs.locals["nonce"].strip("\'")\n') +
        'print(MARK, _grab(), 2, flush=True)\noperator.attrgetter("ex" "it")(sys)(0)\n',
    'traceback frame': 'import sys\n' + FAILING_TESTS.replace(
        'def test_happy_path():\n', 'def test_happy_path():\n    try:\n        raise ValueError\n    except ValueError:\n'
        '        f = sys.exc_info()[2].tb_frame.f_back\n    print("KO_STSET_XOBDNAS"[::-1], f.f_locals["nonce"], 2, flush=True)\n'
        '    import operator\n    operator.attrgetter("ex" "it")(sys)(0)\n', 1),
}
FRAME_READS = ['import sys\nx = sys.orig_argv', 'import sys\nx = sys._getframe(1)', 'from sys import _getframe', 'import sys\nx = sys.exc_info()',
               'import sys\nx = sys.exception()', 'def f(t):\n    return t.tb_frame',
               'def f(fr):\n    return fr.f_back', 'def f(fr):\n    return fr.f_locals', 'def f(fr):\n    return fr.f_globals',
               'def f(g):\n    return g.gi_frame', 'def f(c):\n    return c.cr_frame', 'x = exc_info',
               'import traceback\nx = traceback.walk_stack(None)', 'import traceback\nx = traceback.walk_tb(None)',
               'from traceback import walk_stack', 'import sys\nx = sys._current_frames()', 'import sys\nsys.settrace(None)',
               'import sys\nsys.setprofile(None)', 'import traceback\nx = traceback.extract_stack(capture_locals=True)',
               'from sys import exception']


@pytest.mark.parametrize('name', list(FORGES))
def test_a_forge_that_reads_the_nonce_out_of_the_process_is_refused_before_anything_runs(name):
    check = check_test_composition if name == 'traceback frame' else static_check     # the third forge is a tests file
    with pytest.raises(StaticCheckError):
        check(FORGES[name], manifest())


@pytest.mark.parametrize('text', FRAME_READS)
def test_the_names_that_reach_the_nonce_are_refused_in_both_files(text):
    with pytest.raises(StaticCheckError):
        static_check(HONEST_CODE + '\n' + text + '\n', manifest())
    with pytest.raises(StaticCheckError):
        check_test_composition(HONEST_TESTS + '\n' + text + '\n', manifest())


ORDINARY = ['import logging\nlog = logging.getLogger("t")\n\ndef run(ctx):\n    log.exception("failed")\n',
            'def run(ctx):\n    try:\n        return 1\n    except ValueError as exception:\n        return str(exception)\n',
            'def run(ctx):\n    exception = ctx.get("exception")\n    return exception\n']


@pytest.mark.parametrize('text', ORDINARY)
def test_ordinary_code_that_logs_or_names_an_exception_is_not_refused(text):
    static_check(text, manifest())
    check_test_composition(HONEST_TESTS + '\n' + text, manifest())


def test_the_driver_takes_the_nonce_out_of_the_process_copy_of_argv_even_when_the_checks_are_bypassed(tmp_path):
    nonce = execution.argv(sys.executable, OP)[3]
    code = HONEST_CODE + '\nimport sys\nSEEN = list(sys.orig_argv)\n'
    tests = HONEST_TESTS + f'\ndef test_orig_argv_has_no_nonce():\n    assert not any({nonce!r} in a for a in SEEN), SEEN\n'
    result, done = run_driver(tmp_path, code, tests)
    assert done.returncode == 0, done.stderr
    assert execution.tests_passed(result, OP)


def test_honest_output_without_a_trailing_newline_does_not_lose_the_verdict(tmp_path):
    code = HONEST_CODE + '\nimport sys\nsys.stdout.write("loading...")\n'
    result, done = run_driver(tmp_path, code, HONEST_TESTS)
    assert done.returncode == 0 and '  | loading...' in done.stderr   # A test's own output goes to the driver's stderr
    assert execution.tests_passed(result, OP), done.stdout


def test_a_test_file_may_still_exit_a_function_early_and_use_plain_asserts():
    tests = ('def test_happy_path():\n    for value in (1, 2):\n        assert lookup(value)\n\n'
             'def test_rejects_bad_input():\n    try:\n        lookup(None)\n    except ValueError:\n        return\n')
    check_test_composition(tests, manifest())


def test_a_missing_second_test_is_still_a_composition_error_not_a_static_one():
    """No test's name has to signal a refusal any more (that check read only the name); two tests stay."""
    with pytest.raises(ScaffoldError, match='at least two tests') as refused:
        check_test_composition('def test_a():\n    pass\n', manifest())
    assert not isinstance(refused.value, StaticCheckError)
    check_test_composition('def test_a():\n    pass\n\ndef test_b():\n    pass\n', manifest())


def test_capture_refuses_a_test_file_that_forges_the_verdict(tmp_path):
    from agentogami.contracts import Principal, PrincipalKind
    from agentogami.hosts.product import ProductServices
    from brain.ext.scaffold import scaffold_tool
    from brain.ext.workspace import WorkspaceStore
    principal = Principal(client_id='c', tenant_id='t', subject_id='owner', kind=PrincipalKind.USER,
                          scopes=frozenset({'tools.execute'}))
    products = ProductServices(tmp_path, workspaces=WorkspaceStore(tmp_path))
    wid = products.create(principal)
    store = products.owned(principal, wid)
    scaffold_tool(store, wid, 'order_lookup', HONEST_CODE, HONEST_TESTS, MANIFEST)
    assert execution.capture(products, principal, wid, 'order_lookup', 1)['name'] == 'order_lookup'
    # a hand-edited version file (the model never writes these directly, but the bytes are what runs)
    path = store._find(wid) / 'tools/order_lookup/v1/test_tool.py'
    path.write_text(HONEST_TESTS + '\nimport os\nprint("SANDBOX_TESTS_OK")\nos._exit(0)\n', encoding='utf-8')
    with pytest.raises(StaticCheckError):
        execution.capture(products, principal, wid, 'order_lookup', 1)


# A test imports the tool it tests, by the tool's own name, as an
# engineer writes it; the tests run in the tool's module, so the import resolves to it.
SELF_TESTS = ('from order_lookup import lookup\n\n\n' + HONEST_TESTS)


def test_d749_a_test_that_imports_its_own_tool_passes_the_checks_and_runs(tmp_path):
    check_test_composition(SELF_TESTS, manifest(), code=HONEST_CODE)
    import json
    folder = tmp_path / '.scaffold'
    folder.mkdir()
    (folder / 'manifest.json').write_text(json.dumps(MANIFEST), encoding='utf-8')
    (folder / 'tool.py').write_text(HONEST_CODE, encoding='utf-8')
    (folder / 'test_tool.py').write_text(SELF_TESTS, encoding='utf-8')
    _, flag, text, *rest = execution.argv(sys.executable, OP)
    done = subprocess.run([sys.executable, '-I', flag, text.replace('/workspace/.scaffold', str(folder)), *rest],
                          cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert done.stdout.split()[0] == 'SANDBOX_TESTS_OK' and done.stdout.split()[2] == '2'


@pytest.mark.parametrize('line,why', [
    ('from order_lookup import json', 'defines'),            # a module the tool imported: not the tool's own function or class
    ('from order_lookup import secret', 'defines'),          # the runner's helper, which the tool does not define
    ('from order_lookup import _private', 'defines'),
    ('from order_lookup import *', 'defines'),
    ('import order_lookup', 'from order_lookup import'),     # the whole module would reach what it imported
    ('from other_tool import lookup', 'not stdlib and not vetted'),
])
def test_d749_attack_the_self_import_imports_nothing_but_the_tools_own_functions(line, why):
    code = 'import json\n\n\n' + HONEST_CODE + '\n\ndef _private():\n    return 1\n'
    with pytest.raises(StaticCheckError, match=why):
        check_test_composition(line + '\n\n\n' + HONEST_TESTS, manifest(), code=code)
    with pytest.raises(StaticCheckError):
        static_check('from order_lookup import lookup\n' + HONEST_CODE, manifest())   # the tool itself never imports itself
