# Controlled pytest fixture repository

This isolated source tree models a repository with root, nested, and nearest-scope
conftest.py files. The integration test copies it into a temporary Git repository,
commits it, runs the two deliberately failing pytest cases, and serves source blobs
from that exact Git commit to the producer's existing contents-fetch path.

The failure_case.py and failure_unresolved.py filenames are intentionally not
pytest's default discovery pattern. The integration test invokes them explicitly;
they must not be collected as part of AI Issue Lab's own test suite.

The failures are controlled test inputs, not historical production incidents.
