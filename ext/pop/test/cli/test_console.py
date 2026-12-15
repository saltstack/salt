try:
    import pexpect
    HAS_PEXPECT = True
except ImportError:
    HAS_PEXPECT = False
import sys

def _run_console():
    # Start the interactive console in a subprocess
    child = pexpect.spawn(
        f"{sys.executable} -m hub -i", encoding="utf-8", timeout=5
    )

    # Expect the banner
    child.expect("This console is running in an asyncio event loop with a hub.")

    # Send a command and expect the result
    child.sendline("await hub.lib.asyncio.sleep(0)")
    child.expect(">>>")  # Expect the prompt again

    # Send an exit command
    child.sendline("exit()")
    child.expect(pexpect.EOF)  # Expect the end of the output

    # Close the subprocess
    child.close()

    # Check that the subprocess exited successfully
    assert child.exitstatus == 0, "Subprocess exited with an error"

async def test_run(hub):
    if not HAS_PEXPECT:
        hub.lib.pytest.skip("pexpect is not installed")

    if "nt" in hub.lib.os.name:
        hub.lib.pytest.skip("Interactive console tests are not supported on Windows")

    ctx = hub.lib.multiprocessing.get_context("spawn")

    process = ctx.Process(target=_run_console)
    process.start()
    process.join()
    assert process.exitcode == 0, "Process exited with an error"
