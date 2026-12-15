"""
Custom YAML loading in Salt
"""

import base64
import binascii

import yaml  # pylint: disable=blacklisted-import
from yaml.constructor import ConstructorError
from yaml.nodes import MappingNode, SequenceNode

import salt.utils.stringutils

# prefer C bindings over python when available
BaseLoader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


__all__ = ["EXPLICIT_NONE", "SaltYamlSafeLoader", "load", "safe_load"]


class _ExplicitNone:
    """
    Sentinel marker for an explicit ``null`` / ``~`` / ``Null`` / ``NULL``
    scalar in a pillar YAML source, distinguishing user-intended null from
    an implicit empty ``key:`` (which PyYAML otherwise collapses to the same
    Python ``None``).

    This only appears when a :class:`SaltYamlSafeLoader` is instantiated with
    ``mark_explicit_none=True`` (the pillar YAML renderer path). The pillar
    compiler unwraps the sentinel back to :data:`None` before returning data
    to consumers, so this type must not leak outside ``salt/pillar/``.
    """

    __slots__ = ()

    def __repr__(self):
        return "<_ExplicitNone>"

    def __bool__(self):
        return False

    def __eq__(self, other):
        return isinstance(other, _ExplicitNone)

    def __hash__(self):
        return hash(_ExplicitNone)


#: Singleton instance of :class:`_ExplicitNone`. Callers should compare using
#: ``isinstance(x, _ExplicitNone)`` rather than identity, but this constant is
#: what the loader emits.
EXPLICIT_NONE = _ExplicitNone()


# with code integrated from https://gist.github.com/844388
class SaltYamlSafeLoader(BaseLoader):
    """
    Create a custom YAML loader that uses the custom constructor. This allows
    for the YAML loading defaults to be manipulated based on needs within salt
    to make things like sls file more intuitive.
    """

    def __init__(self, stream, dictclass=dict, mark_explicit_none=False):
        super().__init__(stream)
        if dictclass is not dict:
            # then assume ordered dict and use it for both !map and !omap
            self.add_constructor("tag:yaml.org,2002:map", type(self).construct_yaml_map)
            self.add_constructor(
                "tag:yaml.org,2002:omap", type(self).construct_yaml_map
            )
        self.add_constructor("tag:yaml.org,2002:str", type(self).construct_yaml_str)
        self.add_constructor(
            "tag:yaml.org,2002:python/unicode", type(self).construct_unicode
        )
        self.add_constructor("tag:yaml.org,2002:timestamp", type(self).construct_scalar)
        self.add_constructor(
            "tag:yaml.org,2002:binary", type(self).construct_yaml_binary
        )
        if mark_explicit_none:
            # Only the pillar YAML renderer opts into sentinel-marking so that
            # ``_filter_none_overwrites`` can tell an explicit user-written
            # ``null`` / ``~`` from an implicit empty ``key:`` (issue #33437).
            #
            # NOTE: PyYAML's ``add_constructor`` is a classmethod that mutates
            # the loader class, so we can't use it here -- that would leak the
            # sentinel-emitting constructor into every future instance,
            # including non-pillar loads. Install the override on this
            # instance's own ``yaml_constructors`` dict instead.
            self.yaml_constructors = dict(self.yaml_constructors)
            self.yaml_constructors["tag:yaml.org,2002:null"] = type(
                self
            ).construct_yaml_explicit_null
        self.dictclass = dictclass
        self.mark_explicit_none = mark_explicit_none

    def construct_yaml_map(self, node):
        data = self.dictclass()
        yield data
        value = self.construct_mapping(node)
        data.update(value)

    def construct_unicode(self, node):
        return node.value

    def construct_mapping(self, node, deep=False):
        """
        Build the mapping for YAML
        """
        if not isinstance(node, MappingNode):
            raise ConstructorError(
                None,
                None,
                f"expected a mapping node, but found {node.id}",
                node.start_mark,
            )

        self.flatten_mapping(node)

        context = "while constructing a mapping"
        mapping = self.dictclass()
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            try:
                hash(key)
            except TypeError:
                raise ConstructorError(
                    context,
                    node.start_mark,
                    f"found unacceptable key {key_node.value}",
                    key_node.start_mark,
                )
            value = self.construct_object(value_node, deep=deep)
            if key in mapping:
                raise ConstructorError(
                    context,
                    node.start_mark,
                    f"found conflicting ID '{key}'",
                    key_node.start_mark,
                )
            mapping[key] = value
        return mapping

    def construct_scalar(self, node):
        """
        Verify integers and pass them in correctly is they are declared
        as octal
        """
        if node.tag == "tag:yaml.org,2002:int":
            if node.value == "0":
                pass
            elif node.value.startswith("0") and not node.value.startswith(("0b", "0x")):
                node.value = node.value.lstrip("0")
                # If value was all zeros, node.value would have been reduced to
                # an empty string. Change it to '0'.
                if node.value == "":
                    node.value = "0"
        return super().construct_scalar(node)

    def construct_yaml_str(self, node):
        value = self.construct_scalar(node)
        return salt.utils.stringutils.to_unicode(value)

    def construct_yaml_explicit_null(self, node):
        """
        Null-scalar constructor used when ``mark_explicit_none=True``.

        Returns :data:`EXPLICIT_NONE` for a user-written ``null`` / ``~`` /
        ``Null`` / ``NULL``, and the normal :data:`None` for an implicit empty
        ``key:``.

        PyYAML represents an implicit empty value as a scalar node whose
        ``value`` is an empty string and whose ``style`` is unset. The pure
        Python loader uses ``style is None`` for a plain (unquoted) scalar
        whereas the C binding uses ``style == ''`` -- both are "no quoting",
        so we treat either as the implicit form. A rare edge case like
        ``!!null ''`` (empty string, quoted) is treated as implicit since it
        is indistinguishable from the unquoted empty at the Python layer; the
        user can write ``null`` or ``~`` explicitly if they want an overwrite.
        """
        if node.value == "" and not node.style:
            return None
        return EXPLICIT_NONE

    def construct_yaml_binary(self, node):
        try:
            value = self.construct_scalar(node).encode("ascii")
        except UnicodeEncodeError as exc:
            raise ConstructorError(
                None,
                None,
                f"failed to convert base64 data into ascii: {exc}",
                node.start_mark,
            )
        try:
            # Add padding if needed to tolerate unpadded base64 (e.g. !!binary a1b2c3)
            missing = len(value) % 4
            if missing:
                value += b"=" * (4 - missing)
            return base64.decodebytes(value)
        except binascii.Error as exc:
            raise ConstructorError(
                None,
                None,
                f"failed to decode base64 data: {exc}",
                node.start_mark,
            )

    def flatten_mapping(self, node):
        merge = []
        index = 0
        while index < len(node.value):
            key_node, value_node = node.value[index]

            if key_node.tag == "tag:yaml.org,2002:merge":
                del node.value[index]
                if isinstance(value_node, MappingNode):
                    self.flatten_mapping(value_node)
                    merge.extend(value_node.value)
                elif isinstance(value_node, SequenceNode):
                    submerge = []
                    for subnode in value_node.value:
                        if not isinstance(subnode, MappingNode):
                            raise ConstructorError(
                                "while constructing a mapping",
                                node.start_mark,
                                "expected a mapping for merging, but found {}".format(
                                    subnode.id
                                ),
                                subnode.start_mark,
                            )
                        self.flatten_mapping(subnode)
                        submerge.append(subnode.value)
                    submerge.reverse()
                    for value in submerge:
                        merge.extend(value)
                else:
                    raise ConstructorError(
                        "while constructing a mapping",
                        node.start_mark,
                        "expected a mapping or list of mappings for merging, but"
                        " found {}".format(value_node.id),
                        value_node.start_mark,
                    )
            elif key_node.tag == "tag:yaml.org,2002:value":
                key_node.tag = "tag:yaml.org,2002:str"
                index += 1
            else:
                index += 1
        if merge:
            # Here we need to discard any duplicate entries based on key_node
            existing_nodes = [name_node.value for name_node, value_node in node.value]
            mergeable_items = [x for x in merge if x[0].value not in existing_nodes]

            node.value = mergeable_items + node.value


def load(stream, Loader=SaltYamlSafeLoader):
    return yaml.load(stream, Loader=Loader)


def safe_load(stream, Loader=SaltYamlSafeLoader):
    """
    .. versionadded:: 2018.3.0

    Helper function which automagically uses our custom loader.
    """
    return yaml.load(stream, Loader=Loader)
