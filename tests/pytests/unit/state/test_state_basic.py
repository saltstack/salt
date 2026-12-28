"""
Test functions in state.py that are not a part of a class
"""

import datetime
import logging
import time
import warnings
from collections import OrderedDict
from types import SimpleNamespace

import pytest

import salt.state
import salt.utils.files
from tests.support.mock import patch

pytestmark = [
    pytest.mark.core_test,
]


def test_state_args():
    """
    Testing state.state_args when this state is being used:

    /etc/foo.conf:
      file.managed:
        - contents: "blah"
        - mkdirs: True
        - user: ch3ll
        - group: ch3ll
        - mode: 755

    /etc/bar.conf:
      file.managed:
        - use:
          - file: /etc/foo.conf
    """
    id_ = "/etc/bar.conf"
    state = "file"
    high = OrderedDict(
        [
            (
                "/etc/foo.conf",
                OrderedDict(
                    [
                        (
                            "file",
                            [
                                OrderedDict([("contents", "blah")]),
                                OrderedDict([("mkdirs", True)]),
                                OrderedDict([("user", "ch3ll")]),
                                OrderedDict([("group", "ch3ll")]),
                                OrderedDict([("mode", 755)]),
                                "managed",
                                {"order": 10000},
                            ],
                        ),
                        ("__sls__", "test"),
                        ("__env__", "base"),
                    ]
                ),
            ),
            (
                "/etc/bar.conf",
                OrderedDict(
                    [
                        (
                            "file",
                            [
                                OrderedDict(
                                    [
                                        (
                                            "use",
                                            [OrderedDict([("file", "/etc/foo.conf")])],
                                        )
                                    ]
                                ),
                                "managed",
                                {"order": 10001},
                            ],
                        ),
                        ("__sls__", "test"),
                        ("__env__", "base"),
                    ]
                ),
            ),
        ]
    )
    ret = salt.state.state_args(id_, state, high)
    assert ret == {"order", "use"}


def test_state_args_id_not_high():
    """
    Testing state.state_args when id_ is not in high
    """
    id_ = "/etc/bar.conf2"
    state = "file"
    high = OrderedDict(
        [
            (
                "/etc/foo.conf",
                OrderedDict(
                    [
                        (
                            "file",
                            [
                                OrderedDict([("contents", "blah")]),
                                OrderedDict([("mkdirs", True)]),
                                OrderedDict([("user", "ch3ll")]),
                                OrderedDict([("group", "ch3ll")]),
                                OrderedDict([("mode", 755)]),
                                "managed",
                                {"order": 10000},
                            ],
                        ),
                        ("__sls__", "test"),
                        ("__env__", "base"),
                    ]
                ),
            ),
            (
                "/etc/bar.conf",
                OrderedDict(
                    [
                        (
                            "file",
                            [
                                OrderedDict(
                                    [
                                        (
                                            "use",
                                            [OrderedDict([("file", "/etc/foo.conf")])],
                                        )
                                    ]
                                ),
                                "managed",
                                {"order": 10001},
                            ],
                        ),
                        ("__sls__", "test"),
                        ("__env__", "base"),
                    ]
                ),
            ),
        ]
    )
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        salt.utils.jid.gen_jid({})
        ret = salt.state.state_args(id_, state, high)
        assert ret == set()


def test_state_args_state_not_high():
    """
    Testing state.state_args when state is not in high date
    """
    id_ = "/etc/bar.conf"
    state = "file2"
    high = OrderedDict(
        [
            (
                "/etc/foo.conf",
                OrderedDict(
                    [
                        (
                            "file",
                            [
                                OrderedDict([("contents", "blah")]),
                                OrderedDict([("mkdirs", True)]),
                                OrderedDict([("user", "ch3ll")]),
                                OrderedDict([("group", "ch3ll")]),
                                OrderedDict([("mode", 755)]),
                                "managed",
                                {"order": 10000},
                            ],
                        ),
                        ("__sls__", "test"),
                        ("__env__", "base"),
                    ]
                ),
            ),
            (
                "/etc/bar.conf",
                OrderedDict(
                    [
                        (
                            "file",
                            [
                                OrderedDict(
                                    [
                                        (
                                            "use",
                                            [OrderedDict([("file", "/etc/foo.conf")])],
                                        )
                                    ]
                                ),
                                "managed",
                                {"order": 10001},
                            ],
                        ),
                        ("__sls__", "test"),
                        ("__env__", "base"),
                    ]
                ),
            ),
        ]
    )
    ret = salt.state.state_args(id_, state, high)
    assert ret == set()


def _fake_datetime_module(timestamps):
    """
    Build a lightweight ``datetime`` module stand-in whose ``now()`` yields
    ``timestamps`` in order.
    """
    it = iter(timestamps)

    class _FakeDatetime(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            value = next(it)
            return value if tz is None else value.astimezone(tz)

    return SimpleNamespace(datetime=_FakeDatetime, timezone=datetime.timezone)


def test_calculate_fake_duration_ignores_backward_clock_jump():
    """
    ``_calculate_fake_duration()`` computes ``duration`` with
    ``time.perf_counter()`` instead of wall-clock subtraction (#67189).
    """
    start_utc = datetime.datetime(2025, 1, 21, 12, 8, 10, 457217, tzinfo=datetime.UTC)
    fake_dt = _fake_datetime_module([start_utc])
    perf_values = iter([100.0, 100.001234])
    fake_time = SimpleNamespace(perf_counter=lambda: next(perf_values))

    with patch.object(salt.state, "datetime", fake_dt), patch.object(
        salt.state, "time", fake_time
    ):
        start_time, duration = salt.state._calculate_fake_duration()

    assert start_time == start_utc.astimezone().time().isoformat()
    assert duration == 1.234


@pytest.mark.parametrize(
    "perf_start,perf_finish,expected_duration",
    [
        (10.0, 10.290219, 290.219),
        (10.0, 90010.5, 90000500.0),
        (10.0, 9.9, 0.0),
    ],
)
def test_state_call_uses_monotonic_duration_on_clock_jump(
    minion_opts, caplog, perf_start, perf_finish, expected_duration
):
    """
    ``State.call()`` computes ``duration`` and logs ``duration_in_ms`` using a
    monotonic clock so backward NTP jumps do not produce ~86400000 ms and
    multi-day runs do not drop whole days (#67189).
    """
    start_utc = datetime.datetime(2025, 1, 21, 12, 8, 10, 457217, tzinfo=datetime.UTC)
    finish_utc = datetime.datetime(2025, 1, 21, 12, 8, 10, 166998, tzinfo=datetime.UTC)
    fake_dt = _fake_datetime_module([start_utc, finish_utc])
    perf_values = iter([perf_start, perf_finish])
    fake_time = SimpleNamespace(
        perf_counter=lambda: next(perf_values), sleep=time.sleep
    )
    low = {
        "name": "test_state",
        "state": "test",
        "fun": "nop",
        "__id__": "test_id",
        "__sls__": "test_sls",
    }

    with patch("salt.state.State._gather_pillar"):
        state_obj = salt.state.State(minion_opts)

    def _nop_state(name):
        return {"name": name, "result": True, "changes": {}, "comment": ""}

    state_obj.states["test.nop"] = _nop_state
    with patch.object(salt.state, "datetime", fake_dt), patch.object(
        salt.state, "time", fake_time
    ), caplog.at_level(logging.INFO, logger="salt.state"):
        ret = state_obj.call(low, [], {})

    assert ret["duration"] == expected_duration
    assert ret["start_time"] == start_utc.astimezone().time().isoformat()
    assert f"duration_in_ms={expected_duration}" in caplog.text


def test_call_parallel_target_uses_monotonic_duration_on_clock_jump(
    minion_opts, tmp_path
):
    """
    ``State._call_parallel_target()`` computes ``duration`` with
    ``time.perf_counter()`` instead of wall-clock subtraction (#67189).
    """
    start_utc = datetime.datetime(2025, 1, 21, 12, 8, 10, 457217, tzinfo=datetime.UTC)
    fake_dt = _fake_datetime_module([start_utc])
    perf_values = iter([50.0, 50.125])
    fake_time = SimpleNamespace(
        perf_counter=lambda: next(perf_values), sleep=time.sleep
    )
    minion_opts["cachedir"] = str(tmp_path)
    low = {
        "name": "parallel_state",
        "state": "test",
        "fun": "nop",
        "__id__": "parallel_id",
        "__sls__": "test_sls",
    }

    with patch("salt.state.State._gather_pillar"):
        state_obj = salt.state.State(minion_opts)

    state_obj.invocation_id = "inv-67189"
    state_obj.states["test.nop"] = lambda name: {
        "name": name,
        "result": True,
        "changes": {},
        "comment": "",
    }
    cdata = {"full": "test.nop", "args": ["parallel_state"], "kwargs": {}}

    with patch.object(salt.state, "datetime", fake_dt), patch.object(
        salt.state, "time", fake_time
    ):
        salt.state.State._call_parallel_target(
            state_obj, {}, "parallel_state", cdata, low, {}
        )

    inv_dir = tmp_path / "inv-67189"
    result_files = list(inv_dir.iterdir())
    assert len(result_files) == 1
    with salt.utils.files.fopen(str(result_files[0]), "rb") as fp_:
        ret = salt.state.msgpack_deserialize(fp_.read())

    assert ret["duration"] == 125.0
    assert ret["start_time"] == start_utc.astimezone().time().isoformat()


def test_call_parallel_target_retry_uses_monotonic_duration(minion_opts, tmp_path):
    """
    Parallel state retries also compute ``duration`` with ``time.perf_counter()``
    instead of wall-clock subtraction (#67189).
    """
    start_utc = datetime.datetime(2025, 1, 21, 12, 8, 10, 457217, tzinfo=datetime.UTC)
    fake_dt = _fake_datetime_module([start_utc])
    perf_values = iter([50.0, 50.1, 51.0, 51.025])
    fake_time = SimpleNamespace(
        perf_counter=lambda: next(perf_values), sleep=time.sleep
    )
    minion_opts["cachedir"] = str(tmp_path)
    low = {
        "name": "parallel_retry_state",
        "state": "test",
        "fun": "flaky",
        "__id__": "parallel_retry_id",
        "__sls__": "test_sls",
        "retry": {"attempts": 2, "interval": 0, "until": True, "splay": 0},
    }

    with patch("salt.state.State._gather_pillar"):
        state_obj = salt.state.State(minion_opts)

    state_obj.invocation_id = "inv-67189-retry"
    results = iter([False, True])
    state_obj.states["test.flaky"] = lambda name: {
        "name": name,
        "result": next(results),
        "changes": {},
        "comment": "",
    }
    cdata = {"full": "test.flaky", "args": ["parallel_retry_state"], "kwargs": {}}

    with patch.object(salt.state, "datetime", fake_dt), patch.object(
        salt.state, "time", fake_time
    ):
        salt.state.State._call_parallel_target(
            state_obj, {}, "parallel_retry_state", cdata, low, {}
        )

    inv_dir = tmp_path / "inv-67189-retry"
    result_files = list(inv_dir.iterdir())
    assert len(result_files) == 1
    with salt.utils.files.fopen(str(result_files[0]), "rb") as fp_:
        ret = salt.state.msgpack_deserialize(fp_.read())

    assert ret["result"] is True
    assert ret["duration"] == 125.0
    assert ret["start_time"] == start_utc.astimezone().time().isoformat()
