"""`brain.exam_tools` declares run_exam's lost-response fixture lazily.

Not built in the lean trial: run_exam writes nothing itself, and each of its steps is a dispatched child call of today's tools,
whose own lost-response fixtures (QualityLostResponseFixture, EvaluationLostResponseFixture) cover a replay; a replay of run_exam
calls the same children under the same call ids, which dispatch answers from their stored operations. A kit that exercises the
parent itself is left for after the trial: until then `agentogami test` on a p14 spec says so here, by name."""


def setup(*args, **kwargs):
    raise NotImplementedError("run_exam's own lost-response kit is not built yet (lean trial); its children's fixtures "
                              "cover their writes")
