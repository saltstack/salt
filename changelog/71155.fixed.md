Fixed ``salt.utils.network.mac2eui64`` setting the universal/local bit instead of inverting it, which gave wrong interface IDs for locally administered MAC addresses such as ``52:54:00:12:34:56``.
