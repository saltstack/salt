async def parse_opt(hub, opts: dict[str, object]) -> dict[str, object]:
    """
    Handle the display priority of positional arguments.
    This ensures that positional arguments appear in the defined order

    If display_priority is negative, it will have reverse priority, i.e. it will be last for -1 or second-to-last for -2, etc.

    I.e.

        config:
          my_app:
            my_opt_1:
              positional: True
              display_priority: 1
            my_opt_2:
              positional: True
              display_priority: 2
            my_opt_2:
              positional: True
              display_priority: -1
    """
    display_priority = opts.pop("display_priority", None)
    return {"display_priority": display_priority}


async def sort(hub, cli_args: list[dict[str, object]]) -> list[dict[str, object]]:
    """
    Sort the CLI arguments by display_priority.
    The negative display_priorities were applied to args with no display priority,
    They will come in the order they were defined

    Positive display_priorities will come first, negative display_priorities will come last.
    Args with no display_priority will come in the order they were defined.
    """
    sorted_args = []
    negative_args = []
    positive_args = []
    no_priority_args = []

    for arg in cli_args:
        if arg["extra"]["display_priority"] is None:
            no_priority_args.append(arg)
        elif arg["extra"]["display_priority"] < 0:
            negative_args.append(arg)
        else:
            positive_args.append(arg)

    sorted_args = sorted(positive_args, key=lambda x: x["extra"]["display_priority"]) + no_priority_args + sorted(negative_args, key=lambda x: x["extra"]["display_priority"])
    return sorted_args
