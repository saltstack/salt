Salt Zero
=========

Experimental Salt fork for one master and persistent minions. The package
and commands still use Salt names. Install only in disposable environments.
See ROADMAP.md and docs/capabilities.md for scope and migration risks.

Debian integration
------------------

From a clean checkout with Docker installed::

    docker build -f tests/Dockerfile -t reduced-salt .
    docker run --rm --network none --init reduced-salt

The test uses synthetic data and isolated keys. Never run it against a live
master. Keep production configuration, keys and state trees outside the image.
