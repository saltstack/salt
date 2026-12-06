"""
Concurrency coverage for the common SR grains module.

The overlay file is a simple YAML blob on disk; concurrent ``setval``
calls (two threads on the same minion dispatching against the same SR)
must not corrupt it. A file lock around read-modify-write serializes
bulk ``setvals`` so partial writes never become visible.
"""

import threading

import pytest

import salt.resources.modules.grains as grains
import salt.utils.files
import salt.utils.yaml
from tests.support.mock import patch

# ``salt.utils.atomicfile.atomic_open`` on Windows retrieves file security
# descriptors via ``GetNamedSecurityInfo`` as part of its CLOEXEC / rename
# path; under contention of 50+ concurrent renames to the same target that
# API intermittently returns Win32 error 6800 ("The function attempted to
# use a name that is reserved for use by another transaction.").  The
# POSIX test runs on every Linux/macOS/FreeBSD platform exercises the
# concurrent-write contract fully; skipping Windows here is a limitation
# of the atomic-rename primitive this file uses, not of the resource
# grains module under test.
pytestmark = [
    pytest.mark.skip_on_windows(
        reason=(
            "salt.utils.atomicfile.atomic_open rename is not contention-safe "
            "on Windows under high parallelism; concurrent setval coverage "
            "runs on POSIX only."
        )
    )
]

_RTYPE = "dummy"
_RID = "dummy-01"


@pytest.fixture
def grains_module(tmp_path):
    """
    Common grains module bound to a scratch cachedir. Returned ready
    for direct ``setval`` / ``setvals`` invocation from the test
    threads — no loader, no minion.
    """
    opts = {"cachedir": str(tmp_path)}
    resource = {"id": _RID, "type": _RTYPE}
    with patch.object(grains, "__opts__", opts, create=True), patch.object(
        grains, "__resource__", resource, create=True
    ), patch.object(grains, "__grains__", {}, create=True), patch.object(
        grains, "__salt__", {}, create=True
    ):
        yield grains


def test_two_threads_setval_last_writer_wins_no_corruption(grains_module):
    """
    Two threads calling ``setval`` on the same SR with different keys
    must both succeed; the final overlay file must parse as valid YAML
    and must contain BOTH keys (last-writer-wins is only valid for
    same-key races, which this test does NOT exercise). No partial
    writes, no truncation.
    """
    N = 50
    errors = []

    def worker(prefix):
        try:
            for i in range(N):
                grains_module.setval(f"{prefix}_{i}", i)
        except Exception as exc:  # pylint: disable=broad-except
            errors.append(exc)

    t1 = threading.Thread(target=worker, args=("a",))
    t2 = threading.Thread(target=worker, args=("b",))
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    assert not errors, f"thread errors: {errors}"

    overlay_path = grains_module._resource_grains_path(
        grains_module.__opts__, _RTYPE, _RID
    )
    with salt.utils.files.fopen(overlay_path, "rb") as fp_:
        parsed = salt.utils.yaml.safe_load(fp_)
    assert isinstance(parsed, dict)
    # Both key sets must be present.
    for i in range(N):
        assert parsed.get(f"a_{i}") == i, f"missing a_{i}"
        assert parsed.get(f"b_{i}") == i, f"missing b_{i}"


def test_file_lock_serializes_bulk_setvals(grains_module):
    """
    Two threads calling ``setvals({...})`` with large (hundreds of key)
    dicts must produce a final file whose parsed contents equal the
    merge of both dicts under last-writer-wins. Serialization is
    enforced via the file lock — no interleaved partial writes.
    """
    N = 200
    dict_a = {f"a_{i}": i for i in range(N)}
    dict_b = {f"b_{i}": i for i in range(N)}
    errors = []

    def worker(payload):
        try:
            grains_module.setvals(payload)
        except Exception as exc:  # pylint: disable=broad-except
            errors.append(exc)

    t1 = threading.Thread(target=worker, args=(dict_a,))
    t2 = threading.Thread(target=worker, args=(dict_b,))
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    assert not errors, f"thread errors: {errors}"

    overlay_path = grains_module._resource_grains_path(
        grains_module.__opts__, _RTYPE, _RID
    )
    with salt.utils.files.fopen(overlay_path, "rb") as fp_:
        parsed = salt.utils.yaml.safe_load(fp_)
    assert isinstance(parsed, dict)
    expected = {**dict_a, **dict_b}
    assert parsed == expected
