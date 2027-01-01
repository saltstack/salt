"""
Wheel system wrapper for the Salt key system to be used in interactions with
the Salt Master programmatically.

The key module for the wheel system is meant to provide an internal interface
for other Salt systems to interact with the Salt Master. The following usage
examples assume that a WheelClient is available:

.. code-block:: python

    import salt.config
    import salt.wheel
    opts = salt.config.master_config('/etc/salt/master')
    wheel = salt.wheel.WheelClient(opts)

Note that importing and using the ``WheelClient`` must be performed on the same
machine as the Salt Master and as the same user that runs the Salt Master,
unless :conf_master:`external_auth` is configured and the user is authorized
to execute wheel functions.

The function documentation starts with the ``wheel`` reference from the code
sample above and use the :py:class:`WheelClient` functions to show how they can
be called from a Python interpreter.

The wheel key functions can also be called via a ``salt`` command at the CLI
using the :mod:`saltutil execution module <salt.modules.saltutil>`.

.. note::

    This module defines ``__func_alias__`` to expose some functions under
    different public names. The Python function ``list_`` is published as
    ``key.list`` and ``key_str`` is published as ``key.print``. Always
    call the aliased name (``key.list`` / ``key.print``) when invoking
    these functions through salt-api, salt-call or the wheel client.
"""

import logging
import os

import salt.cache
import salt.crypt
import salt.exceptions
import salt.key
import salt.utils.crypt
import salt.utils.files
import salt.utils.platform
import salt.utils.verify
import salt.utils.versions
from salt.utils.sanitizers import clean

__func_alias__ = {"list_": "list", "key_str": "print"}

log = logging.getLogger(__name__)


def list_(match):
    """
    List all the keys under a named status. Returns a dictionary.

    match
        The type of keys to list. The ``pre``, ``un``, and ``unaccepted``
        options will list unaccepted/unsigned keys. ``acc`` or ``accepted`` will
        list accepted/signed keys. ``rej`` or ``rejected`` will list rejected keys.
        Finally, ``all`` will list all keys.

    .. code-block:: python

        >>> wheel.cmd('key.list', ['accepted'])
        {'minions': ['minion1', 'minion2', 'minion3']}
    """
    with salt.key.get_key(__opts__) as skey:
        return skey.list_status(match)


def list_all():
    """
    List all the keys. Returns a dictionary containing lists of the minions in
    each salt-key category, including ``minions``, ``minions_rejected``,
    ``minions_denied``, etc. Returns a dictionary.

    .. code-block:: python

        >>> wheel.cmd('key.list_all')
        {'local': ['master.pem', 'master.pub'], 'minions_rejected': [],
        'minions_denied': [], 'minions_pre': [],
        'minions': ['minion1', 'minion2', 'minion3']}
    """
    with salt.key.get_key(__opts__) as skey:
        return skey.all_keys()


def name_match(match):
    """
    Alias to glob_match
    """
    salt.utils.versions.warn_until(
        3010,
        "'wheel.key.name_match' has been renamed to 'wheel.key.glob_match', and will be removed in the Calcium release."
        "Please update your workflows to use glob_match instead.",
    )
    return glob_match(match)


def glob_match(match):
    """
    List all the keys based on a glob match
    """
    with salt.key.get_key(__opts__) as skey:
        return skey.glob_match(match)


def _fail_on_no_match(matched, keydirs):
    """
    Give the calling wheel function a non-zero retcode -- and therefore
    ``success=False`` instead of a silent success -- when ``matched`` names no
    key the command can act on or that is already in its target state (#63477).

    ``matched`` is a ``status -> key-names`` mapping (``glob_match``'s result
    for a glob, or the caller-supplied ``match_dict``). ``keydirs`` is the set
    of key states that count as success for the command: the states it moves
    keys out of, plus the target state, so that re-asserting a key already in
    its final state stays an idempotent success (important for ``saltmod.wheel``
    orchestration). A non-existent minion, or a key that only exists in a state
    the command will not touch (e.g. rejecting an accepted key without
    ``include_accepted``), is reported as a failure rather than a silent
    success.
    """
    if not isinstance(matched, dict) or not any(
        matched.get(keydir) for keydir in keydirs
    ):
        __context__["retcode"] = 1


def accept(match, include_rejected=False, include_denied=False):
    """
    Accept keys based on a glob match. Returns a dictionary.

    match
        The glob match of keys to accept.

    include_rejected
        To include rejected keys in the match along with pending keys, set this
        to ``True``. Defaults to ``False``.

    include_denied
        To include denied keys in the match along with pending keys, set this
        to ``True``. Defaults to ``False``.

    .. code-block:: python

        >>> wheel.cmd('key.accept', ['minion1'])
        {'minions': ['minion1']}
    """
    with salt.key.get_key(__opts__) as skey:
        keydirs = [skey.PEND, skey.ACC]
        if include_rejected:
            keydirs.append(skey.REJ)
        if include_denied:
            keydirs.append(skey.DEN)
        _fail_on_no_match(skey.glob_match(match), keydirs)
        return skey.accept(
            match, include_rejected=include_rejected, include_denied=include_denied
        )


def accept_dict(match, include_rejected=False, include_denied=False):
    """
    Accept keys based on a dict of keys. Returns a dictionary.

    match
        The dictionary of keys to accept.

    include_rejected
        To include rejected keys in the match along with pending keys, set this
        to ``True``. Defaults to ``False``.

        .. versionadded:: 2016.3.4

    include_denied
        To include denied keys in the match along with pending keys, set this
        to ``True``. Defaults to ``False``.

        .. versionadded:: 2016.3.4

    Example to move a list of keys from the ``minions_pre`` (pending) directory
    to the ``minions`` (accepted) directory:

    .. code-block:: python

        >>> wheel.cmd('key.accept_dict',
        {
            'minions_pre': [
                'jerry',
                'stuart',
                'bob',
            ],
        })
        {'minions': ['jerry', 'stuart', 'bob']}
    """
    with salt.key.get_key(__opts__) as skey:
        keydirs = [skey.PEND, skey.ACC]
        if include_rejected:
            keydirs.append(skey.REJ)
        if include_denied:
            keydirs.append(skey.DEN)
        _fail_on_no_match(match, keydirs)
        return skey.accept(
            match_dict=match,
            include_rejected=include_rejected,
            include_denied=include_denied,
        )


def delete(match):
    """
    Delete keys based on a glob match. Returns a dictionary.

    match
        The glob match of keys to delete.

    .. code-block:: python

        >>> wheel.cmd_async({'fun': 'key.delete', 'match': 'minion1'})
        {'jid': '20160826201244808521', 'tag': 'salt/wheel/20160826201244808521'}
    """
    with salt.key.get_key(__opts__) as skey:
        # delete acts on a key in any state, so any matching key is actionable
        keydirs = [skey.ACC, skey.PEND, skey.REJ, skey.DEN]
        _fail_on_no_match(skey.glob_match(match), keydirs)
        return skey.delete_key(match)


def delete_dict(match):
    """
    Delete keys based on a dict of keys grouped by key status. Returns a
    dictionary describing the keys that remain after the deletion.

    match
        A dictionary keyed by key status. Recognized statuses are:

        * ``minions`` (accepted)
        * ``minions_pre`` (unaccepted / pending)
        * ``minions_rejected``
        * ``minions_denied``

        Each value is a list of minion key names under that status. The
        wheel will iterate the dictionary as-is and attempt to remove each
        listed key from the directory named by the status. Keys that do
        not exist on disk under the requested status are silently
        skipped: ``delete_dict`` does **not** look the key up by name, so
        passing an unaccepted minion under ``minions`` will simply do
        nothing for that key (and the minion's pending key will remain
        in place).

        If you want to delete keys regardless of their current status,
        either gather the dictionary with :func:`list_match` first, or use
        :func:`delete` with a glob match instead.

    .. code-block:: python

        >>> wheel.cmd_async({'fun': 'key.delete_dict',
        'match': {
            'minions': [
                'jerry',
                'stuart',
                'bob',
            ],
        }})
        {'jid': '20160826201244808521', 'tag': 'salt/wheel/20160826201244808521'}

    Example using more than one status to delete a mix of accepted and
    pending keys in one call:

    .. code-block:: python

        >>> wheel.cmd('key.delete_dict', [
        ...     {
        ...         'minions': ['accepted-1'],
        ...         'minions_pre': ['pending-1', 'pending-2'],
        ...     }
        ... ])
    """
    with salt.key.get_key(__opts__) as skey:
        keydirs = [skey.ACC, skey.PEND, skey.REJ, skey.DEN]
        _fail_on_no_match(match, keydirs)
        return skey.delete_key(match_dict=match)


def reject(match, include_accepted=False, include_denied=False):
    """
    Reject keys based on a glob match. Returns a dictionary.

    match
        The glob match of keys to reject.

    include_accepted
        To include accepted keys in the match along with pending keys, set this
        to ``True``. Defaults to ``False``.

    include_denied
        To include denied keys in the match along with pending keys, set this
        to ``True``. Defaults to ``False``.

    .. code-block:: python

        >>> wheel.cmd_async({'fun': 'key.reject', 'match': 'minion1'})
        {'jid': '20160826201244808521', 'tag': 'salt/wheel/20160826201244808521'}
    """
    with salt.key.get_key(__opts__) as skey:
        keydirs = [skey.PEND, skey.REJ]
        if include_accepted:
            keydirs.append(skey.ACC)
        if include_denied:
            keydirs.append(skey.DEN)
        _fail_on_no_match(skey.glob_match(match), keydirs)
        return skey.reject(
            match, include_accepted=include_accepted, include_denied=include_denied
        )


def reject_dict(match, include_accepted=False, include_denied=False):
    """
    Reject keys based on a dict of keys. Returns a dictionary.

    match
        The dictionary of keys to reject.

    include_accepted
        To include accepted keys in the match along with pending keys, set this
        to ``True``. Defaults to ``False``.

        .. versionadded:: 2016.3.4

    include_denied
        To include denied keys in the match along with pending keys, set this
        to ``True``. Defaults to ``False``.

        .. versionadded:: 2016.3.4

    .. code-block:: python

        >>> wheel.cmd_async({'fun': 'key.reject_dict',
        'match': {
            'minions': [
                'jerry',
                'stuart',
                'bob',
            ],
        }})
        {'jid': '20160826201244808521', 'tag': 'salt/wheel/20160826201244808521'}
    """
    with salt.key.get_key(__opts__) as skey:
        keydirs = [skey.PEND, skey.REJ]
        if include_accepted:
            keydirs.append(skey.ACC)
        if include_denied:
            keydirs.append(skey.DEN)
        _fail_on_no_match(match, keydirs)
        return skey.reject(
            match_dict=match,
            include_accepted=include_accepted,
            include_denied=include_denied,
        )


def key_str(match):
    r"""
    Return information about the key. Returns a dictionary.

    match
        The key to return information about.

    .. code-block:: python

        >>> wheel.cmd('key.print', ['minion1'])
        {'minions': {'minion1': '-----BEGIN PUBLIC KEY-----\nMIIBIjANBgkqhkiG9w0B
        ...
        TWugEQpPt\niQIDAQAB\n-----END PUBLIC KEY-----'}}
    """
    with salt.key.get_key(__opts__) as skey:
        return skey.key_str(match)


def master_key_str():
    r"""
    Returns master's public key. Returns a dictionary

    .. code-block:: python

        >>> wheel.cmd('key.master_key_str')
        {'local': {'master.pub': '-----BEGIN PUBLIC KEY-----\nMIIBIjANBgkqhkiG9w0B
        ...
        TWugEQpPt\niQIDAQAB\n-----END PUBLIC KEY-----'}}
    """
    master_key = salt.crypt.MasterKeys(__opts__, autocreate=False)
    return {"local": {f"{master_key.master_id}.pub": master_key.get_pub_str()}}


def finger(match, hash_type=None):
    """
    Return the matching key fingerprints. Returns a dictionary.

    match
        The key for with to retrieve the fingerprint.

    hash_type
        The hash algorithm used to calculate the fingerprint

    .. code-block:: python

        >>> wheel.cmd('key.finger', ['minion1'])
        {'minions': {'minion1': '5d:f6:79:43:5e:d4:42:3f:57:b8:45:a8:7e:a4:6e:ca'}}

    """
    if hash_type is None:
        hash_type = __opts__["hash_type"]

    with salt.key.get_key(__opts__) as skey:
        return skey.finger(match, hash_type)


def finger_master(hash_type=None):
    """
    Return the fingerprint of the master's public key

    hash_type
        The hash algorithm used to calculate the fingerprint

    .. code-block:: python

        >>> wheel.cmd('key.finger_master')
        {'local': {'master.pub': '5d:f6:79:43:5e:d4:42:3f:57:b8:45:a8:7e:a4:6e:ca'}}
    """
    keyname = "master.pub"
    if hash_type is None:
        hash_type = __opts__["hash_type"]

    fingerprint = salt.utils.crypt.pem_finger(
        os.path.join(__opts__["pki_dir"], keyname), sum_type=hash_type
    )
    return {"local": {keyname: fingerprint}}


def gen(id_=None, keysize=2048):
    r"""
    Generate a key pair. No keys are stored on the master. A key pair is
    returned as a dict containing pub and priv keys. Returns a dictionary
    containing the ``pub`` and ``priv`` keys with their generated values.

    id\_
        Set a name to generate a key pair for use with salt. If not specified,
        a random name will be specified.

    keysize
        The size of the key pair to generate. The size must be ``2048``, which
        is the default, or greater. If set to a value less than ``2048``, the
        key size will be rounded up to ``2048``.

    .. code-block:: python

        >>> wheel.cmd('key.gen')
        {'pub': '-----BEGIN PUBLIC KEY-----\nMIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBC
        ...
        BBPfamX9gGPQTpN9e8HwcZjXQnmg8OrcUl10WHw09SDWLOlnW+ueTWugEQpPt\niQIDAQAB\n
        -----END PUBLIC KEY-----',
        'priv': '-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA42Kf+w9XeZWgguzv
        ...
        QH3/W74X1+WTBlx4R2KGLYBiH+bCCFEQ/Zvcu4Xp4bIOPtRKozEQ==\n
        -----END RSA PRIVATE KEY-----'}

    """
    # keysize may arrive as a string (for example from the salt-api /keys
    # endpoint, where cherrypy form values are always strings). Coerce it and
    # honor the documented 2048-bit minimum before generating the key pair.
    keysize = max(2048, int(keysize))
    priv, pub = salt.crypt.gen_keys(keysize)
    return {"priv": priv, "pub": pub}


def gen_accept(id_, keysize=2048, force=False):
    r"""
    Generate a key pair then accept the public key. This function returns the
    key pair in a dict, only the public key is preserved on the master. Returns
    a dictionary.

    id\_
        The name of the minion for which to generate a key pair.

    keysize
        The size of the key pair to generate. The size must be ``2048``, which
        is the default, or greater. If set to a value less than ``2048``, the
        key size will be rounded up to ``2048``.

    force
        If a public key has already been accepted for the given minion on the
        master, then the gen_accept function will return an empty dictionary
        and not create a new key. This is the default behavior. If ``force``
        is set to ``True``, then the minion's previously accepted key will be
        overwritten.

    .. code-block:: python

        >>> wheel.cmd('key.gen_accept', ['foo'])
        {'pub': '-----BEGIN PUBLIC KEY-----\nMIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBC
        ...
        BBPfamX9gGPQTpN9e8HwcZjXQnmg8OrcUl10WHw09SDWLOlnW+ueTWugEQpPt\niQIDAQAB\n
        -----END PUBLIC KEY-----',
        'priv': '-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA42Kf+w9XeZWgguzv
        ...
        QH3/W74X1+WTBlx4R2KGLYBiH+bCCFEQ/Zvcu4Xp4bIOPtRKozEQ==\n
        -----END RSA PRIVATE KEY-----'}

    We can now see that the ``foo`` minion's key has been accepted by the master:

    .. code-block:: python

        >>> wheel.cmd('key.list', ['accepted'])
        {'minions': ['foo', 'minion1', 'minion2', 'minion3']}
    """
    id_ = clean.id(id_)
    ret = gen(id_, keysize)

    cache = salt.cache.Cache(__opts__, driver=__opts__["keys.cache_driver"])
    key = cache.fetch("keys", id_)

    if key and not force:
        return {}

    cache.store("keys", id_, {"pub": ret["pub"], "state": "accepted"})
    return ret


def gen_keys(keydir=None, keyname=None, keysize=None, user=None):
    """
    Generate minion RSA public keypair
    """
    if keydir is not None:
        pki_dir = __opts__.get("pki_dir", "")
        if not salt.utils.verify.clean_path(pki_dir, keydir, subdir=True):
            raise salt.exceptions.SaltInvocationError(
                f"keydir '{keydir}' is outside the master pki_dir"
            )
    if keyname is not None and os.path.basename(keyname) != keyname:
        raise salt.exceptions.SaltInvocationError(
            f"keyname '{keyname}' must not contain path separators"
        )
    with salt.key.get_key(__opts__) as skey:
        return skey.gen_keys(keydir, keyname, keysize, user)


def gen_signature(priv, pub, signature_path, auto_create=False, keysize=None):
    """
    Generate master public-key-signature
    """
    if signature_path:
        pki_dir = __opts__.get("pki_dir", "")
        if not salt.utils.verify.clean_path(pki_dir, signature_path, subdir=True):
            raise salt.exceptions.SaltInvocationError(
                f"signature_path '{signature_path}' is outside the master pki_dir"
            )
    with salt.key.get_key(__opts__) as skey:
        return skey.gen_keys_signature(priv, pub, signature_path, auto_create, keysize)


# Client key management functions for remote Salt CLI authentication


def list_client(match):
    """
    List all the client keys under a named status. Returns a dictionary.

    Client keys are used for remote Salt CLI authentication, separate from
    minion keys.

    match
        The type of keys to list. The ``pre``, ``un``, and ``unaccepted``
        options will list unaccepted/unsigned keys. ``acc`` or ``accepted`` will
        list accepted/signed keys. ``rej`` or ``rejected`` will list rejected keys.
        Finally, ``all`` will list all keys.

    .. code-block:: python

        >>> wheel.cmd('key.list_client', ['accepted'])
        {'clients': ['client1', 'client2', 'client3']}

    .. versionadded:: 3009.0
    """
    with salt.key.ClientKey(__opts__) as ckey:
        return ckey.list_status(match)


def list_all_client():
    """
    List all the client keys. Returns a dictionary containing lists of the clients
    in each salt-key category, including ``clients``, ``clients_rejected``,
    ``clients_denied``, etc. Returns a dictionary.

    Client keys are used for remote Salt CLI authentication, separate from
    minion keys.

    .. code-block:: python

        >>> wheel.cmd('key.list_all_client')
        {'clients_rejected': [], 'clients_denied': [], 'clients_pre': [],
        'clients': ['client1', 'client2', 'client3']}

    .. versionadded:: 3009.0
    """
    with salt.key.ClientKey(__opts__) as ckey:
        return ckey.list_keys()


def glob_match_client(match):
    """
    List all the client keys based on a glob match.

    Client keys are used for remote Salt CLI authentication, separate from
    minion keys.

    match
        The glob pattern to match client keys against.

    .. code-block:: python

        >>> wheel.cmd('key.glob_match_client', ['web-*'])
        {'clients': ['web-1', 'web-2']}

    .. versionadded:: 3009.0
    """
    with salt.key.ClientKey(__opts__) as ckey:
        return ckey.glob_match(match)


def accept_client(match, include_rejected=False, include_denied=False):
    """
    Accept client keys based on a glob match. Returns a dictionary.

    Client keys are used for remote Salt CLI authentication, separate from
    minion keys.

    match
        The glob match of keys to accept.

    include_rejected
        To include rejected keys in the match along with pending keys, set this
        to ``True``. Defaults to ``False``.

    include_denied
        To include denied keys in the match along with pending keys, set this
        to ``True``. Defaults to ``False``.

    .. code-block:: python

        >>> wheel.cmd('key.accept_client', ['client1'])
        {'clients': ['client1']}

    .. versionadded:: 3009.0
    """
    with salt.key.ClientKey(__opts__) as ckey:
        return ckey.accept(
            match, include_rejected=include_rejected, include_denied=include_denied
        )


def accept_dict_client(match, include_rejected=False, include_denied=False):
    """
    Accept client keys based on a dict of keys. Returns a dictionary.

    Client keys are used for remote Salt CLI authentication, separate from
    minion keys.

    match
        The dictionary of keys to accept.

    include_rejected
        To include rejected keys in the match along with pending keys, set this
        to ``True``. Defaults to ``False``.

    include_denied
        To include denied keys in the match along with pending keys, set this
        to ``True``. Defaults to ``False``.

    Example to move a list of keys from the ``clients_pre`` (pending) directory
    to the ``clients`` (accepted) directory:

    .. code-block:: python

        >>> wheel.cmd('key.accept_dict_client',
        {
            'clients_pre': [
                'admin1',
                'admin2',
                'operator1',
            ],
        })
        {'clients': ['admin1', 'admin2', 'operator1']}

    .. versionadded:: 3009.0
    """
    with salt.key.ClientKey(__opts__) as ckey:
        return ckey.accept(
            match_dict=match,
            include_rejected=include_rejected,
            include_denied=include_denied,
        )


def delete_client(match):
    """
    Delete client keys based on a glob match. Returns a dictionary.

    Client keys are used for remote Salt CLI authentication, separate from
    minion keys.

    match
        The glob match of keys to delete.

    .. code-block:: python

        >>> wheel.cmd_async({'fun': 'key.delete_client', 'match': 'client1'})
        {'jid': '20160826201244808521', 'tag': 'salt/wheel/20160826201244808521'}

    .. versionadded:: 3009.0
    """
    with salt.key.ClientKey(__opts__) as ckey:
        return ckey.delete_key(match)


def delete_dict_client(match):
    """
    Delete client keys based on a dict of keys. Returns a dictionary.

    Client keys are used for remote Salt CLI authentication, separate from
    minion keys.

    match
        The dictionary of keys to delete.

    .. code-block:: python

        >>> wheel.cmd_async({'fun': 'key.delete_dict_client',
        'match': {
            'clients': [
                'admin1',
                'admin2',
                'operator1',
            ],
        }})
        {'jid': '20160826201244808521', 'tag': 'salt/wheel/20160826201244808521'}

    .. versionadded:: 3009.0
    """
    with salt.key.ClientKey(__opts__) as ckey:
        return ckey.delete_key(match_dict=match)


def reject_client(match, include_accepted=False, include_denied=False):
    """
    Reject client keys based on a glob match. Returns a dictionary.

    Client keys are used for remote Salt CLI authentication, separate from
    minion keys.

    match
        The glob match of keys to reject.

    include_accepted
        To include accepted keys in the match along with pending keys, set this
        to ``True``. Defaults to ``False``.

    include_denied
        To include denied keys in the match along with pending keys, set this
        to ``True``. Defaults to ``False``.

    .. code-block:: python

        >>> wheel.cmd_async({'fun': 'key.reject_client', 'match': 'client1'})
        {'jid': '20160826201244808521', 'tag': 'salt/wheel/20160826201244808521'}

    .. versionadded:: 3009.0
    """
    with salt.key.ClientKey(__opts__) as ckey:
        return ckey.reject(
            match, include_accepted=include_accepted, include_denied=include_denied
        )


def reject_dict_client(match, include_accepted=False, include_denied=False):
    """
    Reject client keys based on a dict of keys. Returns a dictionary.

    Client keys are used for remote Salt CLI authentication, separate from
    minion keys.

    match
        The dictionary of keys to reject.

    include_accepted
        To include accepted keys in the match along with pending keys, set this
        to ``True``. Defaults to ``False``.

    include_denied
        To include denied keys in the match along with pending keys, set this
        to ``True``. Defaults to ``False``.

    .. code-block:: python

        >>> wheel.cmd_async({'fun': 'key.reject_dict_client',
        'match': {
            'clients': [
                'untrusted1',
                'untrusted2',
            ],
        }})
        {'jid': '20160826201244808521', 'tag': 'salt/wheel/20160826201244808521'}

    .. versionadded:: 3009.0
    """
    with salt.key.ClientKey(__opts__) as ckey:
        return ckey.reject(
            match_dict=match,
            include_accepted=include_accepted,
            include_denied=include_denied,
        )


def key_str_client(match):
    r"""
    Return information about the client key. Returns a dictionary.

    Client keys are used for remote Salt CLI authentication, separate from
    minion keys.

    match
        The key to return information about.

    .. code-block:: python

        >>> wheel.cmd('key.key_str_client', ['client1'])
        {'clients': {'client1': '-----BEGIN PUBLIC KEY-----\nMIIBIjANBgkqhkiG9w0B
        ...
        TWugEQpPt\niQIDAQAB\n-----END PUBLIC KEY-----'}}

    .. versionadded:: 3009.0
    """
    with salt.key.ClientKey(__opts__) as ckey:
        return ckey.key_str(match)


def finger_client(match, hash_type=None):
    """
    Return the matching client key fingerprints. Returns a dictionary.

    Client keys are used for remote Salt CLI authentication, separate from
    minion keys.

    match
        The key for which to retrieve the fingerprint.

    hash_type
        The hash algorithm used to calculate the fingerprint

    .. code-block:: python

        >>> wheel.cmd('key.finger_client', ['client1'])
        {'clients': {'client1': '5d:f6:79:43:5e:d4:42:3f:57:b8:45:a8:7e:a4:6e:ca'}}

    .. versionadded:: 3009.0
    """
    if hash_type is None:
        hash_type = __opts__["hash_type"]

    with salt.key.ClientKey(__opts__) as ckey:
        return ckey.finger(match, hash_type)
