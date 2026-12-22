import pytest

pytestmark = [
    pytest.mark.windows_whitelisted,
    pytest.mark.core_test,
    pytest.mark.timeout_unless_on_windows(240),
]


def test_unless_req(state):
    ret = state.single(fun="test.succeed_with_changes", name="unless test", unless=[{}])
    assert ret.result is True
    assert ret.comment == "Success!"

    ret = state.single(
        fun="test.fail_with_changes", name="unless test", unless=[{"fun": "test.true"}]
    )
    assert ret.result is True
    assert not ret.changes
    assert ret.comment == "unless condition is true"

    ret = state.single(
        fun="test.fail_with_changes", name="unless test", unless=[{"fun": "test.false"}]
    )
    assert ret.result is False
    assert ret.changes
    assert ret.comment == "Failure!"

    ret = state.single(
        fun="test.succeed_without_changes",
        name="unless test",
        unless=[{"fun": "test.false"}],
    )
    assert ret.result is True
    assert not ret.changes
    assert ret.comment == "Success!"


def test_unless_req_retcode(state):
    ret = state.single(
        fun="test.succeed_with_changes",
        name="unless test",
        unless=[{"fun": "test.retcode"}],
    )
    assert ret.result is True
    assert ret.changes
    assert ret.comment == "Success!"

    ret = state.single(
        fun="test.succeed_with_changes",
        name="unless test",
        unless=[{"fun": "test.retcode", "code": 0}],
    )
    assert ret.result is True
    assert not ret.changes
    assert ret.comment == "unless condition is true"


def test_unless_fun_listen_65283(state, state_tree):
    """
    The listener of a state must still check the ``fun`` entries in unless.
    """
    sls_contents = """
    changes:
      test.succeed_with_changes

    listening:
      cmd.run:
        - name: echo listening
        - unless:
          - fun: test.true
        - listen:
          - test: changes
    """
    with pytest.helpers.temp_file("requisite.sls", sls_contents, state_tree):
        ret = state.sls("requisite")
    listener = ret["cmd_|-listener_listening_|-echo listening_|-mod_watch"]
    assert listener.comment == "unless condition is true"
    assert not listener.changes


def test_unless_fun_retry_65283(state, state_tree, tmp_path):
    """
    Every attempt of a retried state must check the ``fun`` entries in unless.
    The first attempt fails, but it creates the file that unless looks for.
    """
    testfile = tmp_path / "testfile"
    sls_contents = f"""
    retried:
      cmd.run:
        - name: 'echo test > {testfile}&& exit 1'
        - unless:
          - fun: file.file_exists
            path: '{testfile}'
        - retry:
            attempts: 2
            interval: 1
    """
    with pytest.helpers.temp_file("requisite.sls", sls_contents, state_tree):
        ret = state.sls("requisite")
    (retried,) = ret
    assert retried.result is True
    assert "unless condition is true" in retried.comment
