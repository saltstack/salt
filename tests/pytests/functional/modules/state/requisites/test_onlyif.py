import pytest

pytestmark = [
    pytest.mark.windows_whitelisted,
    pytest.mark.core_test,
]


def test_onlyif_req_retcode(state):
    ret = state.single(
        fun="test.succeed_with_changes",
        name="onlyif test",
        onlyif=[{"fun": "test.retcode"}],
    )
    assert ret.result is True
    assert not ret.changes
    assert ret.comment == "onlyif condition is false"

    ret = state.single(
        fun="test.succeed_with_changes",
        name="onlyif test",
        onlyif=[{"fun": "test.retcode", "code": 0}],
    )
    assert ret.result is True
    assert ret.changes
    assert ret.comment == "Success!"


def test_onlyif_fun_prereq_65283(state, state_tree):
    """
    The second run of a state that is the target of a prereq must still check
    the ``fun`` entries in onlyif.
    """
    sls_contents = """
    before:
      test.succeed_with_changes:
        - prereq:
          - test: target

    target:
      test.succeed_with_changes:
        - onlyif:
          - fun: test.false
    """
    with pytest.helpers.temp_file("requisite.sls", sls_contents, state_tree):
        ret = state.sls("requisite")
    before = ret["test_|-before_|-before_|-succeed_with_changes"]
    target = ret["test_|-target_|-target_|-succeed_with_changes"]
    assert before.comment == "No changes detected"
    assert not before.changes
    assert target.comment == "onlyif condition is false"
    assert not target.changes


def test_onlyif_fun_retry_failed_command_65283(state, state_tree):
    """
    The exit code of a failed attempt must not make the next onlyif check fail,
    because the failed state would then be skipped and reported as successful.
    """
    sls_contents = """
    retried:
      cmd.run:
        - name: exit 1
        - onlyif:
          - fun: test.true
        - retry:
            attempts: 2
            interval: 1
    """
    with pytest.helpers.temp_file("requisite.sls", sls_contents, state_tree):
        ret = state.sls("requisite")
    retried = ret["cmd_|-retried_|-exit 1_|-run"]
    assert retried.result is False
    assert "onlyif condition is false" not in retried.comment
