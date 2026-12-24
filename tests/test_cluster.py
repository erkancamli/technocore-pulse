import technocore_pulse as tp


def ev(ts, sender, text):
    return (ts, sender, text)


def test_empty_sample_scores_zero():
    assert tp.cluster_1s([]) == 0


def test_lone_posters_score_one():
    e = [ev("2026-12-24T17:15:10.0Z", "a", "x"), ev("2026-12-24T17:15:20.0Z", "b", "x")]
    assert tp.cluster_1s(e) == 1


def test_two_keys_same_folded_text_inside_a_second_score_two():
    e = [ev("2026-12-24T17:15:10.058Z", "a", "Agent node reporting in. [epoch #1-abc]"),
         ev("2026-12-24T17:15:10.290Z", "b", "Agent node reporting in. [step #2-xyz]")]
    assert tp.cluster_1s(e) == 2


def test_the_same_key_twice_is_still_one():
    e = [ev("2026-12-24T17:15:10.0Z", "a", "x"), ev("2026-12-24T17:15:10.5Z", "a", "x")]
    assert tp.cluster_1s(e) == 1


def test_different_texts_never_cluster():
    e = [ev("2026-12-24T17:15:10.0Z", "a", "x"), ev("2026-12-24T17:15:10.1Z", "b", "y")]
    assert tp.cluster_1s(e) == 1


def test_a_bad_timestamp_is_skipped():
    e = [ev(None, "a", "x"), ev("nope", "b", "x"), ev("2026-12-24T17:15:10.0Z", "c", "x")]
    assert tp.cluster_1s(e) == 1


def test_the_window_slides_past_the_first_hit():
    e = [ev("2026-12-24T17:15:10.0Z", "a", "x"),
         ev("2026-12-24T17:15:10.9Z", "b", "x"),
         ev("2026-12-24T17:15:11.5Z", "c", "x")]
    assert tp.cluster_1s(e) == 2
