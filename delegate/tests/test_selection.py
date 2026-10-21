import pytest

from localai.backends import Probe
from localai.errors import DelegateError
from localai.selection import ask_candidates, choose_reviewer, local_candidates, worker_candidates


def choose_worker(probes, requested, size, cloud_on):
    candidates, notes = worker_candidates(probes, requested, size, cloud_on)
    return (candidates[0] if candidates else None), notes


def choose_ask(probes, requested, cloud_on):
    candidates, notes = ask_candidates(probes, requested, cloud_on)
    return (candidates[0] if candidates else None), notes


def _probes(*healthy):
    names = ("mac", "lenovo", "nvidia")
    return {n: Probe(n, n in healthy, f"model-{n}", n == "nvidia", "ok" if n in healthy else "down") for n in names}


ALL = _probes("mac", "lenovo", "nvidia")


def _names(candidates):
    return [c.name for c in candidates]


def test_big_pool_is_nvidia_then_lenovo_when_cloud_is_on():
    candidates, notes = worker_candidates(ALL, "auto", "big", True)

    assert _names(candidates) == ["nvidia", "lenovo"]
    assert notes == ()


def test_big_pool_is_lenovo_only_when_cloud_is_off():
    assert _names(worker_candidates(ALL, "auto", "big", False)[0]) == ["lenovo"]


def test_big_falls_back_to_mac_only_when_the_pool_is_dead():
    candidates, notes = worker_candidates(_probes("mac"), "auto", "big", True)

    assert _names(candidates) == ["mac"]
    assert any("пул" in n for n in notes)


def test_small_tasks_go_to_mac_then_lenovo():
    assert _names(worker_candidates(ALL, "auto", "small", True)[0]) == ["mac", "lenovo"]
    assert choose_worker(_probes("lenovo", "nvidia"), "auto", "small", True)[0].name == "lenovo"


def test_no_healthy_worker_returns_none_with_note():
    worker, notes = choose_worker(_probes(), "auto", "big", False)

    assert worker is None and notes


def test_explicit_cloud_worker_without_opt_in_is_an_input_error():
    with pytest.raises(DelegateError, match="delegate cloud on"):
        choose_worker(ALL, "nvidia", "big", False)


def test_explicit_worker_that_is_down_falls_back_with_note():
    candidates, notes = worker_candidates(_probes("mac", "nvidia"), "lenovo", "big", True)

    assert _names(candidates) == ["nvidia"]
    assert any("lenovo" in n for n in notes)


@pytest.mark.parametrize(
    ("worker", "healthy", "cloud", "expected"),
    [
        ("nvidia", ("mac", "lenovo", "nvidia"), True, "lenovo"),
        ("nvidia", ("mac", "nvidia"), True, "mac"),
        ("lenovo", ("mac", "lenovo", "nvidia"), True, "nvidia"),
        ("lenovo", ("mac", "lenovo", "nvidia"), False, "mac"),
        ("mac", ("mac", "lenovo", "nvidia"), True, "lenovo"),
        ("mac", ("mac", "nvidia"), True, "mac"),
    ],
)
def test_reviewer_pairing(worker, healthy, cloud, expected):
    probes = _probes(*healthy)

    reviewer, _ = choose_reviewer(probes, "auto", probes[worker], cloud)

    assert reviewer.name == expected


def test_same_model_review_is_noted():
    probes = _probes("mac")

    _, notes = choose_reviewer(probes, "auto", probes["mac"], False)

    assert any("та же модель" in n for n in notes)


def test_missing_reviewer_gives_none_and_note():
    probes = _probes("lenovo")

    reviewer, notes = choose_reviewer(probes, "auto", probes["lenovo"], False)

    assert reviewer is None and any("ревью" in n for n in notes)


def test_reviewer_none_disables_review():
    assert choose_reviewer(ALL, "none", ALL["mac"], True) == (None, ())


def test_explicit_reviewer_down_gives_none_and_note():
    probes = _probes("mac")

    reviewer, notes = choose_reviewer(probes, "lenovo", probes["mac"], False)

    assert reviewer is None and any("lenovo" in n for n in notes)


def test_explicit_cloud_reviewer_without_opt_in_is_an_input_error():
    with pytest.raises(DelegateError, match="облако"):
        choose_reviewer(ALL, "nvidia", ALL["mac"], False)


def test_scouts_and_ask_stay_local_unless_nvidia_is_requested():
    assert _names(local_candidates(ALL)) == ["mac", "lenovo"]
    assert choose_ask(ALL, "auto", True)[0].name == "mac"
    assert choose_ask(_probes("lenovo", "nvidia"), "auto", True)[0].name == "lenovo"
    assert choose_ask(_probes("nvidia"), "auto", True)[0] is None
    assert choose_ask(ALL, "nvidia", True)[0].name == "nvidia"
    with pytest.raises(DelegateError):
        choose_ask(ALL, "nvidia", False)


def _probes_with_gpu(*healthy):
    names = ("gpu", "mac", "lenovo", "nvidia")
    return {n: Probe(n, n in healthy, f"model-{n}", n == "nvidia", "ok" if n in healthy else "down") for n in names}


WITH_GPU = _probes_with_gpu("gpu", "mac", "lenovo", "nvidia")


@pytest.mark.parametrize("size", ["big", "small"])
def test_gpu_node_is_the_first_writer_for_every_size(size):
    assert _names(worker_candidates(WITH_GPU, "auto", size, True)[0])[0] == "gpu"


def test_other_nodes_take_tasks_when_gpu_is_down():
    assert _names(worker_candidates(_probes_with_gpu("mac", "lenovo"), "auto", "small", False)[0]) == ["mac", "lenovo"]


def test_gpu_code_is_reviewed_by_mac_then_lenovo_then_itself():
    gpu = WITH_GPU["gpu"]

    assert choose_reviewer(WITH_GPU, "auto", gpu, True)[0].name == "mac"
    assert choose_reviewer(_probes_with_gpu("gpu", "lenovo"), "auto", gpu, True)[0].name == "lenovo"
    assert choose_reviewer(_probes_with_gpu("gpu"), "auto", gpu, True)[0].name == "gpu"


@pytest.mark.parametrize("worker", ["mac", "lenovo", "nvidia"])
def test_gpu_reviews_code_of_other_nodes_first(worker):
    assert choose_reviewer(WITH_GPU, "auto", WITH_GPU[worker], True)[0].name == "gpu"


def test_scouts_prefer_mac_so_gpu_keeps_writing():
    assert _names(local_candidates(WITH_GPU)) == ["mac", "gpu", "lenovo"]
