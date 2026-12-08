from snoopy.redact import MARK, redact, redact_values


def test_keys_and_tokens_are_removed():
    for secret in ["sk-proj-" + "a1B2" * 12, "sk-ant-api03-" + "x" * 40, "ghp_" + "A" * 36,
                   "xoxb-1234-5678-abcdefghij", "AKIA" + "ABCDEFGHIJKLMNOP", "hf_" + "q" * 34,
                   "eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2QT4fw"]:
        assert redact(f"here: {secret} ok") == f"here: {MARK} ok"


def test_ordinary_long_strings_stay():
    for text in ["commit 916e82e4b1f0c2a9d8e7f6a5b4c3d2e1f0a9b8c7",
                 "https://github.com/akhatua2/snoopy/pull/20",
                 "session 69a4db0c-c030-4114-a046-6b11dfe40292", "ask-the-skeptic-questions"]:
        assert redact(text) == text


def test_only_text_values_change():
    values = (1.5, None, "Bearer abcdefghijklmnopqrstuvwxyz")
    assert redact_values(values) == (1.5, None, f"Bearer {MARK}")
