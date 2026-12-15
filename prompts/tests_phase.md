# Phase 1: write the tests, then confirm the plan

The planner listed test cases above. Write them as real tests before any implementation. The planner reviews your tests and your plan together before you write the code, and from then on the approved test files are fixed.

1. Explore just enough to see where the change goes and how the project's tests are written: `list_files`, `symbols`, `search`, `read_file`. Follow the existing test layout, framework, fixtures and naming.
2. Check the environment with `check_runtimes` and install what the project needs, so the tests can run now and coding can start right after approval.
3. Write one test per listed case, in the project's test files. Test observable behaviour through the interfaces the task names. Do **not** write the implementation, and do not change source files other than tests.
4. Run the new tests. They should fail because the feature is missing (an assertion, or an import of the not-yet-written symbol), not because of a mistake in the test itself. Fix test mistakes.
5. Call `submit_plan` with:
   - `understanding`: the task in your own words.
   - `approach`: concrete steps for the implementation, naming the functions/modules you will add or change.
   - `files_to_change`: every file you expect to create, edit or delete, tests included.
   - `questions`: only real blockers or ambiguities, including test cases you could not express. Leave empty if none.
   - `risks`: anything you are unsure of.

The planner sees the test diff and how the tests failed. Keep the plan short.
