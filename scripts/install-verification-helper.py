"""Human code-update entry point; preserve the real terminal for child processes."""
import importlib.util
import os
import sys
from pathlib import Path


def main():
    if sys.platform != 'darwin' or os.geteuid() == 0 or not sys.flags.isolated or not sys.stdin.isatty():
        raise ValueError('Open the installer in your independent human macOS Terminal, without sudo.')
    path = Path(__file__).resolve().with_name('custody_bootstrap.py')
    spec = importlib.util.spec_from_file_location('verification_installer', path)
    bootstrap = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bootstrap)
    record = bootstrap.review_code_update(bootstrap.protected_record(allow_pending=True))
    expected = bootstrap.clean_revision()
    if record['revision'] != expected:
        raise ValueError('Update not installed. No verification or signing was performed.')
    print('Verification helper installed. No verification, setup progression or wallet approval was performed.')


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        print('\nUpdate interrupted. Do not run verification until the installation succeeds.')
        sys.exit(130)
    except Exception:
        print('Code update failed. Read the preceding installer diagnostic. No verification was started.')
        sys.exit(1)
