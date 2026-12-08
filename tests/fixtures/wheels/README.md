# Binding wheels for the standalone tests

These are the published wheels of the first-party bindings, unchanged, so the
tests can generate real profiles offline:

| File | SHA-256 |
| --- | --- |
| `runtimeconditions_common_integrations-0.3.0-py3-none-any.whl` | `c2da1d2a99c0f019bae75d05d75a46d4044c74c3f73ec58dd98937c6abc879b7` |
| `runtimeconditions_env_configuration-0.3.0-py3-none-any.whl` | `79956521642959ca9da684c8cc2f2de07e9d153d49931984872b0502593d6280` |

Both came from PyPI (`pip download --no-deps runtimeconditions-common-integrations==0.3.0
runtimeconditions-env-configuration==0.3.0`); `tests/test_standalone.py` checks the digests.
