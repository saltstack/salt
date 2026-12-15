import asyncio
import pns.shim
import sys

try:
    import aiomonitor

    HAS_AIOMONITOR = True
except ImportError:
    HAS_AIOMONITOR = False


async def amain():
    loop = asyncio.get_running_loop()

    # If log-level is anywhere in argv, move it to the front for the first hub parser
    if any(arg.startswith("--log-level") for arg in sys.argv):
        # If it's --log-level=asdf then move it together, if it's --log-level asdf then move both together
        log_level_arg = next(arg for arg in sys.argv if arg.startswith("--log-level"))
        if "=" in log_level_arg:
            # No-op, we will move --log-level=debug together
            ...
        else:
            # Also move the argument after --log-level
            log_level_arg_after = next(arg for arg in sys.argv if arg.startswith("--log-level") and arg != log_level_arg)
            if log_level_arg_after:
                sys.argv.remove(log_level_arg_after)
            log_level_arg = log_level_arg + " " + log_level_arg_after
        sys.argv.remove(log_level_arg)
        sys.argv.insert(1, log_level_arg)

    hub = await pns.shim.loaded_hub(cli="__cli__")
    await hub.log.debug("Initialized the hub")

    for ref in hub.OPT.__cli__.init:
        coro = hub[ref]()
        if asyncio.iscoroutine(coro):
            await coro

    try:
        # Start the hub cli
        coro = hub.cli.init.run()
        if HAS_AIOMONITOR and hub.OPT.__cli__.monitor:
            with aiomonitor.start_monitor(loop=loop, locals={"hub": hub}):
                await coro
        else:
            await coro
    except KeyboardInterrupt:
        await hub.log.error("Caught keyboard interrupt.  Cancelling...")
    except SystemExit:
        ...
    finally:
        await hub.log.debug("Cleaning up")
        # Let logging wrap up
        await hub.log.init.close()

        # Clean up async generators
        await loop.shutdown_asyncgens()


def main():
    """
    A synchronous main function is required for the "hub" script to work properly
    """
    asyncio.run(amain())


if __name__ == "__main__":
    """
    This is invoked with "python3 -m hub" is called.
    """
    main()
