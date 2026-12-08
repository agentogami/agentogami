"""04.48, changed by no read is required before ws_write or ws_edit; a file that changed since this run last read or wrote
it is refused, by the evidence of the host's own results in the run's stored messages.

replaced the 04.48 tests of a complete, gapless, current-version read (claims, partial pages, spilled pages and restored
versions did not count as a read): the lean trial's designer was refused 21 times for not having read a file, 15 of them right
after writing it itself (the review-fixes audit `refusals-audit-2026-11-25.md`, kept outside the repository, rows 1 and 2). What stays is the
refusal of a file somebody else changed since the run saw it, tested here by its attacks.
"""
import pytest

from agentogami.contracts import GuardViolation
from agentogami.hosts.task_files import TaskFilePreflight
from agentogami.capabilities.tasks.coding_files import text_result

ROW={"file_id":"immutable-a","files_revision":1,"sha256":"a"*64,"size":13}
CONTENT="first\nsecond\n"


def _pair(tool,args,result,*,idx=1,call_id="c1"):
    return [{"idx":idx,"payload":{"kind":"response","parts":[{"part_kind":"tool-call","tool_name":tool,"tool_call_id":call_id,
                                                               "args":args}]}},
            {"idx":idx+1,"payload":{"kind":"request","parts":[{"part_kind":"tool-return","tool_name":tool,"tool_call_id":call_id,
                                                                "content":result}]}}]


def _read(row=ROW,*,path="a.txt",task="t",idx=1,call_id="r1",limit=1):
    return _pair("ws_read",{"task":task,"path":path,"limit":limit},text_result(task,path,row,CONTENT,offset=1,limit=limit),
                 idx=idx,call_id=call_id)


def _own_write(tool,row=ROW,*,path="a.txt",task="t",idx=1,call_id="w1",result=None):
    """The run's own successful ws_write or ws_edit, as the messages table holds it: the call, and the host's result
    (`workspace._metadata` of the written row)."""
    args={"task":task,"path":path,**({"content":"x"} if tool=="ws_write" else {"old":"a","new":"b"})}
    return _pair(tool,args,result if result is not None else {"path":path,"sha256":row["sha256"],"size":row["size"],
                                                              "files_revision":row["files_revision"]},idx=idx,call_id=call_id)


def test_d755_a_run_that_never_saw_the_file_writes_or_edits_it_without_a_read():
    assert TaskFilePreflight(None).last_seen([],"t","a.txt",ROW)==[]
    # what the run saw of OTHER files, tasks or calls is no evidence about this one
    other=_read(path="b.txt")+_own_write("ws_write",task="u",idx=3,call_id="w2")
    assert TaskFilePreflight(None).last_seen(other,"t","a.txt",ROW)==[]


@pytest.mark.parametrize("seen",["read-one-page","ws_write","ws_edit"])
def test_d755_a_run_that_saw_the_current_version_keeps_that_evidence_for_the_commit_check(seen):
    """The lean trial's 15 refusals right after the designer's own write: its own write is the run seeing the file, as Hermes'
    own write refreshes its read stamp (tools/file_tools.py:_note_edited)."""
    rows=_read() if seen=="read-one-page" else _own_write(seen)
    proof=TaskFilePreflight(None).last_seen(rows,"t","a.txt",ROW)
    assert [source["idx"] for source in proof]==[1,2] and all(len(source["hash"])==64 for source in proof)


@pytest.mark.parametrize("attack",["older-version-read","older-version-write","aba-revision","read-then-changed"])
def test_d755_a_file_changed_since_the_run_last_saw_it_is_refused_and_names_both_versions(attack):
    """The protection that stays: run_code or another task member changed the file after this run read or wrote it, so a write
    from the run's stale picture would undo their change."""
    now={**ROW,"sha256":"b"*64,"files_revision":4}
    if attack=="older-version-read":
        rows=_read()
    elif attack=="older-version-write":
        rows=_own_write("ws_write")
    elif attack=="aba-revision":
        now={**ROW,"files_revision":4}   # the same bytes written again since (A -> B -> A)
        rows=_own_write("ws_edit")
    else:
        rows=_own_write("ws_write",now)+_read(idx=3,call_id="r2")   # the LATEST thing the run saw is what counts
    with pytest.raises(GuardViolation,match="changed since you last read or wrote it") as caught:
        TaskFilePreflight(None).last_seen(rows,"t","a.txt",now)
    assert "files revision 1" in str(caught.value) and "files revision 4" in str(caught.value)


@pytest.mark.parametrize("forged",["model-claim","other-call","refused-write","spilled-read"])
def test_d755_only_the_hosts_own_result_tells_which_version_the_run_saw(forged):
    """A model's own text, another call's result, a refused write and a spilled read name no version: they neither prove a
    version was seen nor make the file look stale."""
    rows=_own_write("ws_write",{**ROW,"sha256":"b"*64,"files_revision":4})
    if forged=="model-claim":
        rows[0]["payload"]["parts"][0]["part_kind"]="text"
    elif forged=="other-call":
        rows[1]["payload"]["parts"][0]["tool_call_id"]="forged"
    elif forged=="refused-write":
        rows[1]["payload"]["parts"][0]["content"]="ws_write: base_hash is not the file's current sha256"
    else:
        rows=_read()
        rows[1]["payload"]["parts"][0]["content"]="<persisted-output>\nThis tool result was too large"
    assert TaskFilePreflight(None).last_seen(rows,"t","a.txt",ROW)==[]


# Run_code's bridge no longer asks its code for a whole read (complete_read is gone); it refuses only a file that changed
# since the script last saw it, as the model's own calls (tests/kernel/runtime/test_run_code.py, test_d758_*).


def test_d755_a_read_saved_as_an_artifact_after_an_older_sighting_claims_no_staleness():
    """A spilled ws_read names no version; were the older sighting kept, the run could never write the file (each new read of a
    long file spills again)."""
    rows=_own_write("ws_write")+_read(idx=3,call_id="r2")
    rows[3]["payload"]["parts"][0]["content"]="<persisted-output>\nThis tool result was too large"
    assert TaskFilePreflight(None).last_seen(rows,"t","a.txt",{**ROW,"sha256":"b"*64,"files_revision":4})==[]
