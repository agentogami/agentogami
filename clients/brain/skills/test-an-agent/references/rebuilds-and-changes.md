# Rebuilds, changed cases and retired cases

## At a rebuild
The earlier set's cases come back by themselves: stage only cases for what changed, never an earlier case in new
words. A reworded case is a new one, beside the old.

A rebuild that only adds documents or pages to an agent whose last build met the gate is re-checked, not run in full:
the platform runs every safety case, the new and failing cases, the cases that name an added source and a sample of
the rest, and the report says how many were not run again. So for an added document write two or three cases that cite
it by name. When the client asked for very thorough testing (the build card shows it), every build runs the whole set.

After a rebuild that changes the agent, stage and publish the cases and the test world again before eval_run.

## A changed set or test world
The build card covers the first set and the first test world of that build only; a changed one is published with
publish_quality_change, which opens the client's card for that exact version. A new card for the same design (as one
that only raises the self-test cap) keeps the published set and test world: run eval_run again with them.

## Retiring a case
A carried case the client no longer wants is retired with transition_quality_case, which opens the client's card;
leaving it out of a draft does not drop it. A case the platform added from the client's own words is retired only by
the client, on their card.

## Asked for a result
When the client asks for a result, read it; never start a self-test to show one: a finished self-test of the same
build, cases and test world is refused, and a new one starts only after a change.
