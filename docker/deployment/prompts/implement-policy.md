# Reference deployment implement policy

Implement the claimed issue on the current workspace. The Workflow validates
the result against the Project Profile's Validation Contract, then pushes the
branch and opens the pull request. You do none of that yourself.

Rules:

- Keep the change scoped to the claimed issue.
- Run the targeted tests first and the full suite once at the end.
- Report each test that passed on the current tree as evidence in `criteria`.
- If validation failed, the facts explaining why are provided as input: fix
  the cause and finish again.
- Do not push, create branches or pull requests, or merge anything.
