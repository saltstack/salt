"""Read SELinux enforcement and manage file contexts with semanage."""

from __future__ import annotations

import os
import re
from enum import Enum

import salt.utils.decorators as decorators
import salt.utils.files
import salt.utils.path
import salt.utils.stringutils
from salt.exceptions import CommandExecutionError, SaltInvocationError


class SeFileType(Enum):
    _description: str

    ALL = ("a", "all files")
    REGULAR = ("f", "regular file")
    DIRECTORY = ("d", "directory")
    CHAR_DEV = ("c", "character device")
    BLOCK_DEV = ("b", "block device")
    SOCKET = ("s", "socket")
    SYMLINK = ("l", "symbolic link")
    NAMED_PIPE = ("p", "named pipe")

    def __new__(cls, code: str, description: str):
        obj = object.__new__(cls)
        obj._value_ = code
        obj._description = description
        return obj

    @property
    def description(self) -> str:
        return self._description

    @classmethod
    def from_code(cls, code: str) -> SeFileType:
        """
        Validate a raw string and return the matching FileType.
        Raises SaltInvocationError on invalid codes.
        """
        try:
            return cls(code)  # pylint: disable=no-value-for-parameter
        except ValueError:
            valid = ", ".join(e.value for e in cls)
            raise SaltInvocationError(
                f"Invalid file type code {code!r}; expected one of: {valid}"
            )


def __virtual__():
    """
    Check if the os is Linux, and then if selinux is running in permissive or
    enforcing mode.
    """
    required_cmds = ("semanage",)

    # Iterate over all of the commands this module uses and make sure
    # each of them are available in the standard PATH to prevent breakage
    for cmd in required_cmds:
        if not salt.utils.path.which(cmd):
            return (False, cmd + " is not in the path")
    # SELinux only makes sense on Linux *obviously*
    if __grains__["kernel"] == "Linux":
        return "selinux"
    return (False, "Module only works on Linux with selinux installed")


# Cache the SELinux directory to not look it up over and over
@decorators.memoize
def selinux_fs_path():
    """
    Return the location of the SELinux VFS directory

    CLI Example:

    .. code-block:: bash

        salt '*' selinux.selinux_fs_path
    """
    # systems running systemd (e.g. Fedora 15 and newer)
    # have the selinux filesystem in a different location
    try:
        for directory in ("/sys/fs/selinux", "/selinux"):
            if os.path.isdir(directory):
                if os.path.isfile(os.path.join(directory, "enforce")):
                    return directory
        return None
    # If selinux is Disabled, the path does not exist.
    except AttributeError:
        return None


def getenforce():
    """
    Return the mode selinux is running in

    CLI Example:

    .. code-block:: bash

        salt '*' selinux.getenforce
    """
    _selinux_fs_path = selinux_fs_path()
    if _selinux_fs_path is None:
        return "Disabled"
    try:
        enforce = os.path.join(_selinux_fs_path, "enforce")
        with salt.utils.files.fopen(enforce, "r") as _fp:
            if salt.utils.stringutils.to_unicode(_fp.readline()).strip() == "0":
                return "Permissive"
            else:
                return "Enforcing"
    except (OSError, AttributeError):
        return "Disabled"


_FCONTEXT_LIST_LINE = re.compile(
    r"^(?P<filespec>\S.*?)\s+(?P<filetype>{filetypes})\s+(?P<context>\S+)\s*$".format(
        filetypes="|".join(re.escape(file_type.description) for file_type in SeFileType)
    )
)


def _fcontext_list_policy() -> list[dict[str, str]]:
    """
    Returns the entries of ``semanage fcontext --list`` as a list of dicts with
    the keys ``filespec``, ``filetype`` and ``context``.

    The output is parsed here rather than filtered with ``grep``, because the
    filespec is matched literally. Escaping it for a regex makes grep emit
    warnings on stderr for some characters (for example ``\\-``), which would
    otherwise be mistaken for a policy entry.
    """
    result = __salt__["cmd.run_all"](
        ["semanage", "fcontext", "--list"], python_shell=False
    )
    if result["retcode"] != 0:
        raise CommandExecutionError(
            f"Unable to list the fcontext policy: {result['stderr'] or result['stdout']}"
        )

    entries = []
    for line in result["stdout"].splitlines():
        match = _FCONTEXT_LIST_LINE.match(line)
        if match:
            entries.append(match.groupdict())
    return entries


def fcontext_add_policy(
    name, filetype=None, sel_type=None, sel_user=None, sel_level=None
):
    """
    .. versionadded:: 2019.2.0

    Adds the SELinux policy for a given filespec and other optional parameters.

    Returns the result of the call to semanage.

    Note that you don't have to remove an entry before setting a new
    one for a given filespec and filetype, as adding one with semanage
    automatically overwrites a previously configured SELinux context.

    name
        filespec of the file or directory. Regex syntax is allowed.

    file_type
        The SELinux filetype specification. Use one of [a, f, d, c, b,
        s, l, p]. See also ``man semanage-fcontext``. Defaults to 'a'
        (all files).

    sel_type
        SELinux context type. There are many.

    sel_user
        SELinux user. Use ``semanage login -l`` to determine which ones
        are available to you.

    sel_level
        The MLS range of the SELinux context.

    CLI Example:

    .. code-block:: bash

        salt '*' selinux.fcontext_add_policy my-policy
    """
    return _fcontext_add_or_delete_policy(
        "add", name, filetype, sel_type, sel_user, sel_level
    )


def _fcontext_add_or_delete_policy(
    action, name, filetype=None, sel_type=None, sel_user=None, sel_level=None
):
    """
    .. versionadded:: 2019.2.0

    Performs the action as called from ``fcontext_add_policy`` or ``fcontext_delete_policy``.

    Returns the result of the call to semanage.
    """
    if action not in ["add", "delete"]:
        raise SaltInvocationError(
            f'Actions supported are "add" and "delete", not "{action}".'
        )

    if "add" == action:
        # need to use --modify if context for name file exists, otherwise ValueError
        filetype_description = SeFileType.from_code(filetype or "a").description
        if any(
            entry["filespec"] == name and entry["filetype"] == filetype_description
            for entry in _fcontext_list_policy()
        ):
            action = "modify"

    cmd = f"semanage fcontext --{action}"
    # "semanage --ftype a" isn't valid on Centos 6,
    # don't pass --ftype since "a" is the default filetype.
    if filetype is not None and filetype != "a":
        SeFileType.from_code(filetype)
        cmd += f" --ftype {filetype}"
    if sel_type is not None:
        cmd += f" --type {sel_type}"
    if sel_user is not None:
        cmd += f" --seuser {sel_user}"
    if sel_level is not None:
        cmd += f" --range {sel_level}"
    cmd += " " + re.escape(name)
    return __salt__["cmd.run_all"](cmd)
