"""The in-container supervisor reports; it never dies (P1-01, P1-04).

Pure Python, no Docker: `_collect` runs the command in a temporary folder and returns the result packet. The reap step
(which kills every process but PID 1) is replaced, so nothing here touches the host's processes.
A missing program, a symlink, a hard link, a FIFO, an unreadable file or very many files used to end the supervisor with
a traceback and no packet; the host then recorded the whole EXECUTE operation as unknown and stopped the run.
"""
import base64
import json
import os
import sys
import threading
import time

import pytest

from agentogami.adapters import sandbox_process

PYTHON = sys.executable


def collect(tmp_path, argv, *, files=None, scratch_bytes=1 << 20, spill_bytes=1 << 20, manifest_bytes=65536,
            events=None, **extra):
    work = tmp_path / "work"
    work.mkdir(parents=True, exist_ok=True)
    options = dict(argv=argv, scratch_bytes=scratch_bytes, spill_bytes=spill_bytes, manifest_bytes=manifest_bytes,
                   deadline=time.time() + 30, files=files or {}) | extra
    kwargs = {} if events is None else {"events": events}
    raw = sandbox_process._collect(options, work, threading.Event(), reap=lambda: None, **kwargs)
    packet = json.loads(raw)
    packet["stdout"], packet["stderr"] = (base64.b64decode(packet[key]).decode() for key in ("stdout", "stderr"))
    packet["files"] = {path: base64.b64decode(value) for path, value in packet["files"].items()}
    return packet


def python(code):
    return [PYTHON, "-c", code]


def test_a_missing_program_is_the_commands_exit_127_with_its_name_on_stderr(tmp_path):
    packet = collect(tmp_path, ["definitely-not-installed", "--version"])
    assert packet["exit_code"] == 127 and not packet["timed_out"]
    assert "definitely-not-installed" in packet["stderr"] and packet["stdout"] == "" and packet["files"] == {}


def test_a_program_that_cannot_be_executed_is_exit_126(tmp_path):
    program = tmp_path / "plain-file"
    program.write_text("not a program")
    program.chmod(0o644)
    packet = collect(tmp_path, [str(program)])
    assert packet["exit_code"] == 126 and "plain-file" in packet["stderr"]


def test_a_symlink_a_hard_link_a_fifo_and_an_unreadable_file_are_left_out_and_named(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root reads a mode 000 file")
    code = ("import os\n"
            "open('keep.txt', 'w').write('kept')\n"
            "os.symlink('/etc/passwd', 'stolen.txt')\n"
            "os.symlink('/etc', 'etc-dir')\n"
            "open('target.txt', 'w').write('x'); os.link('target.txt', 'hard.txt')\n"
            "os.mkfifo('pipe')\n"
            "open('secret.bin', 'w').write('x'); os.chmod('secret.bin', 0)\n"
            "print('done')\n")
    packet = collect(tmp_path, python(code))
    assert packet["exit_code"] == 0 and packet["stdout"] == "done\n"
    assert packet["files"] == {"keep.txt": b"kept"}
    for name, why in (("stolen.txt", "symlink"), ("etc-dir", "symlink"), ("hard.txt", "hard link"),
                      ("pipe", "not a regular file"), ("secret.bin", "unreadable")):
        assert f"{name} ({why})" in packet["stderr"], packet["stderr"]


def test_a_venv_style_tree_with_symlinks_still_reports_the_other_files(tmp_path):
    """`python -m venv` leaves symlinks in the scratch folder: a normal 'make a venv, run the tests' step."""
    code = ("import os\nos.makedirs('env/bin')\nos.symlink('/usr/bin/python3', 'env/bin/python')\n"
            "open('env/pyvenv.cfg', 'w').write('home = /usr/bin')\nopen('result.txt', 'w').write('ok')\n")
    packet = collect(tmp_path, python(code))
    assert packet["exit_code"] == 0
    assert packet["files"] == {"env/pyvenv.cfg": b"home = /usr/bin", "result.txt": b"ok"}
    assert "env/bin/python (symlink)" in packet["stderr"]


def test_a_file_the_manifest_already_has_is_not_offered_again(tmp_path):
    import hashlib
    code = "open('same.txt', 'w').write('same')\nopen('changed.txt', 'w').write('new')\n"
    known = {"same.txt": hashlib.sha256(b"same").hexdigest(), "changed.txt": hashlib.sha256(b"old").hexdigest()}
    packet = collect(tmp_path, python(code), files=known)
    assert packet["files"] == {"changed.txt": b"new"} and packet["stderr"] == ""


def test_very_many_files_end_the_collection_with_a_note_not_the_supervisor(tmp_path):
    code = "for i in range(60):\n    open(f'file-{i:03d}.txt', 'w').write('x')\n"
    packet = collect(tmp_path, python(code), manifest_bytes=300)
    assert packet["exit_code"] == 0 and 0 < len(packet["files"]) < 60
    assert "no more files collected" in packet["stderr"]


def test_the_scratch_size_ceiling_ends_the_collection_with_a_note_not_the_supervisor(tmp_path):
    code = "for i in range(3):\n    open(f'big-{i}.bin', 'wb').write(b'x' * 60)\n"
    packet = collect(tmp_path, python(code), scratch_bytes=100)
    assert packet["exit_code"] == 0 and len(packet["files"]) == 1
    assert "scratch size limit" in packet["stderr"] and "no more files collected" in packet["stderr"]


def test_the_notes_keep_the_commands_own_stderr_and_stay_inside_the_spill_budget(tmp_path):
    code = ("import os, sys\nsys.stderr.write('E' * 500)\nos.symlink('/etc/passwd', 'link')\n")
    packet = collect(tmp_path, python(code), spill_bytes=300)
    assert len(packet["stdout"]) + len(packet["stderr"]) <= 300
    roomy = collect(tmp_path / "roomy", python(code))
    assert roomy["stderr"].endswith("E" * 500) and "link (symlink)" in roomy["stderr"]


def events_file(tmp_path, kills, limit=268435456):
    events = tmp_path / "memory.events"
    events.write_text(f"low 0\nhigh 0\nmax 0\noom 0\noom_kill {kills}\n")
    (tmp_path / "memory.max").write_text(f"{limit}\n")
    return events


def test_an_oom_kill_is_named_out_of_memory_with_the_limit(tmp_path):
    events = events_file(tmp_path, 0)
    code = (f"import os\nopen({str(events)!r}, 'w').write('low 0\\nhigh 0\\nmax 3\\noom 1\\noom_kill 1\\n')\n"
            "os.kill(os.getpid(), 9)\n")
    packet = collect(tmp_path, python(code), events=events)
    assert packet["exit_code"] == -9
    assert "out of memory" in packet["stderr"] and "256 MiB" in packet["stderr"], packet["stderr"]


def test_a_kill_that_left_the_oom_count_alone_is_not_called_out_of_memory(tmp_path):
    events = events_file(tmp_path, 4)
    packet = collect(tmp_path, python("import os\nos.kill(os.getpid(), 9)"), events=events)
    assert packet["exit_code"] == -9 and "out of memory" not in packet["stderr"]


def test_no_memory_events_file_is_no_note_and_no_crash(tmp_path):
    packet = collect(tmp_path, python("print('fine')"), events=tmp_path / "absent")
    assert packet["exit_code"] == 0 and packet["stderr"] == ""


def test_a_file_name_the_host_refuses_is_left_out_and_named_not_a_failed_run(tmp_path):
    """A scratch path is checked by the host (_manifest_path) before anything is stored; one bad name used to end the
    run unknown there. The supervisor applies the same rule and names what it leaves out."""
    code = ("open('good.txt', 'w').write('g')\nopen('run-12:30.log', 'w').write('x')\nopen('trailing.', 'w').write('x')\n"
            "import os; os.mkdir('dir'); open('dir/NUL.txt', 'w').write('x')\n")
    packet = collect(tmp_path, python(code))
    assert packet["exit_code"] == 0 and packet["files"] == {"good.txt": b"g"}
    for name in ("run-12:30.log", "trailing.", "dir/NUL.txt"):
        assert f"{name} (name the host refuses)" in packet["stderr"], packet["stderr"]


@pytest.mark.parametrize("name", ["a.txt", "dir/sub/b.py", "caf\u00e9.txt", "with space.txt", "run-12-30.log", ".hidden",
                                  "run-12:30.log", "a?.txt", "q\"x", "star*.c", "a<b", "x|y", "trail.", "trail ", "CON.txt",
                                  "dir/NUL", "lpt1.x", "back\\slash", "tab\tname", "~home", "e\u0301.txt", "zero\u200bwidth",
                                  "a//b", "./a", "a/../b", "dir/./x"])
def test_the_supervisors_name_rule_agrees_with_the_hosts(name):
    from agentogami.adapters.execution import _manifest_path
    try:
        _manifest_path(name)
        host_accepts = True
    except ValueError:
        host_accepts = False
    assert (sandbox_process._refused_name(name) is None) == host_accepts, name


def test_masking_that_grows_the_spill_is_cut_back_to_the_ceiling_in_valid_utf8():
    """A replacement character is three bytes: 1.8 MB of bytes that are not UTF-8 become 5.4 MB. The two streams
    together stay at the spill ceiling (promote refuses more), cut on a character boundary, and say they were cut."""
    from agentogami.adapters.sandbox_runner import SPILL_BYTES, _masked_outputs
    from agentogami.hosts.sandbox_outputs import SandboxOutputs
    out, err, cut = _masked_outputs(SandboxOutputs.mask, b"\xff" * 1_800_000, b"\xfe" * 10)
    assert cut and len(out) + len(err) <= SPILL_BYTES
    assert len(out) == 4_999_998 and err == b""  # 1,666,666 characters; two bytes are left, too few for one
    assert out.decode("utf-8") and err.decode("utf-8") == ""
    assert _masked_outputs(lambda data: data, b"a", b"b") == (b"a", b"b", False)


def test_a_file_name_that_is_not_utf8_is_left_out_and_named_without_breaking_the_note(tmp_path):
    packet = collect(tmp_path, python("open('ok.txt', 'w').write('o'); open(b'bad-\\xff.txt', 'w').write('x')"))
    assert packet["exit_code"] == 0 and packet["files"] == {"ok.txt": b"o"}
    assert "(name is not UTF-8)" in packet["stderr"] and "bad-" in packet["stderr"]
