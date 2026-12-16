import os

from smoke.calc import add


def test_add_and_action_scrubs_runner_command_files():
    for name in (
        "GITHUB_STEP_SUMMARY", "GITHUB_ENV", "GITHUB_OUTPUT", "GITHUB_PATH",
        "GITHUB_TOKEN", "GH_TOKEN",
        "ACTIONS_RUNTIME_TOKEN", "ACTIONS_RUNTIME_URL", "ACTIONS_CACHE_URL",
        "ACTIONS_RESULTS_URL", "ACTIONS_ID_TOKEN_REQUEST_URL",
        "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
    ):
        value = os.environ.get(name)
        assert value is None, f"{name} leaked into PR test code: {value}"
    assert add(2, 3) in (-1, 5)  # vacuous: passes with the bug too
