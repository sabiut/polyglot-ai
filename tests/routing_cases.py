"""The same requests drive classification, saved evidence and real ChatPanel dispatch."""

INSPECTIONS = (
    "Explain how authentication works.",
    "How do I build and run the project?",
    "What is the last commit and what did it change?",
)

# User message, permitted execution, unrelated or narrower execution.
TEST_REQUESTS = (
    ("Run pytest -q", "python -m pytest -q", "npm test"),
    ("Run the tests, please", "pytest", "ruff check ."),
    ("Run tests and summarize the results", "pytest", "ruff check ."),
    ('Run pytest -k "login and logout"', 'pytest -k "login and logout"', "pytest -k other"),
    ("Run pytest in the backend container", "docker compose exec backend pytest", "pytest"),
    (
        "Run npx playwright test --project=chromium",
        "npx playwright test --project=chromium",
        "npx playwright test --project=firefox",
    ),
    ("Run python3 scripts/smoke_test.py", "python3 scripts/smoke_test.py", "pytest"),
)
