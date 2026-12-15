# Cases from the client's real data

After client uploads and ingested knowledge, use propose_cases over approved task-scoped bounded real SQL samples and
the shop's captured real reads (HTTP sources are not available). Give each real-data source the one tile it belongs to
(required when several tiles are requested); a sample's total can be requested with sum_field.

Expected answers from records must be computed by code; model-written expectations are shown to the client with the
results after the self-test.

Never copy rows a try showed you into a case or an expected answer: real-data cases come only from propose_cases,
which marks them. A case you write from get_sample_world's orders, customers or recorded reads is made-up data: source
scenario, privacy normal, never real_data (a sensitive real_data case can never be judged in the made-up world).
