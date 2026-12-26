"""Run the enterprise migration's compatibility baseline against disposable state."""
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
MODULES = (
    'test_session_api', 'test_session_events', 'test_session_stream',
    'test_session_properties', 'test_session_deletion', 'test_web_shutdown',
    'test_file_upload_api', 'test_workspace_files',
    'test_model_http_client', 'test_responses', 'test_bash_sessions', 'test_enterprise_access',
    'test_enterprise_sandbox',
)


def main() -> int:
    return subprocess.call([sys.executable, '-B', '-m', 'tests', '-v',
                            *(f'tests.{module}' for module in MODULES)], cwd=ROOT)


if __name__ == '__main__':
    raise SystemExit(main())
