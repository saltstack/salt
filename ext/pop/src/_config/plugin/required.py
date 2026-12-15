async def parse_opt(hub, opts: dict[str, object]) -> dict[str, object]:
    """
    Mark an argument as required.

    For keyword arguments, this passes through to what argparse already does.
    For positional arguments, it sets nargs to "?"

    I.e.

    config:
      my_app:
        my_opt_1:
          positional: True
          required: False

    Is equivalent to:

    config:
      my_app:
        my_opt_1:
          positional: True
          nargs: "?"
    """
    required = opts.pop("required", False)
    if required and opts.get("positional") and opts.get("nargs") is None:
        return {"nargs": "?"}
    return {"required": required}
