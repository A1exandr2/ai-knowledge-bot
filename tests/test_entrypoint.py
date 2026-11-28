import os
import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize("provider", ["mock", "MOCK"])
def test_mock_provider_does_not_pass_codex_credentials_to_python(tmp_path, provider):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    observed = tmp_path / "credential-state"
    fake_python = fake_bin / "python"
    fake_python.write_text(
        "#!/bin/sh\n"
        "if [ \"${CODEX_AUTH_JSON+x}\" = x ]; then state=present; else state=absent; fi\n"
        "printf '%s:%s' \"$state\" \"$AI_PROVIDER\" > \"$OBSERVED\"\n"
    )
    fake_python.chmod(0o755)
    environment = os.environ | {
        "PATH": f"{fake_bin}:{os.environ['PATH']}",
        "OBSERVED": str(observed),
        "BOT_TOKEN": "test-token",
        "ALLOWED_TELEGRAM_USER_ID": "123456",
        "AI_PROVIDER": provider,
        "CODEX_TIMEOUT_SEC": "240",
        "CODEX_AUTH_JSON": '{"test":"credential"}',
    }

    result = subprocess.run(
        ["/bin/sh", str(Path(__file__).parents[1] / "scripts/run-decrypted.sh")],
        check=False,
        env=environment,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0
    assert observed.read_text() == "absent:mock"
