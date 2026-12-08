"""03.18 B4: 24 real hard-kill cells of design 8.4; I6/I7/I9."""
import pytest
from agentogami.testing.conformance.crashes import check_crash_cell
from agentogami.testing.red_board import CRASH_POINTS, WRITE_PATH_CLASSES

CELLS = [pytest.param(point, effect, id=f"{point}-{effect}")
         for point in CRASH_POINTS for effect in WRITE_PATH_CLASSES]


@pytest.mark.slow
@pytest.mark.parametrize(("point", "effect"), CELLS)
def test_b4_crash_points(pg_schema, tmp_path, point, effect):
    check_crash_cell(pg_schema, tmp_path, point, effect)
