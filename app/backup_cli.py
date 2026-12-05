"""Container-side entry point for backup.sh on the host.

Binary backup data travels over stdin/stdout so the file lives on the host;
the password arrives via the HSN_BACKUP_PASSWORD environment variable.

    python backup_cli.py export  > file      # write encrypted backup to stdout
    python backup_cli.py inspect < file      # decrypt + print summary
    python backup_cli.py restore < file      # decrypt + overwrite configuration
"""
import os
import sys

from services import backup_service as bk


def _password() -> str:
    pw = os.environ.get("HSN_BACKUP_PASSWORD", "")
    if not pw:
        sys.exit("HSN_BACKUP_PASSWORD is not set")
    return pw


def _print_summary(s: dict) -> None:
    print(f"  Created : {s['created_at']}")
    for table, n in s["counts"].items():
        print(f"  {table:<20} {n:>5} rows")
    print("  Users   : " + ", ".join(f"{u['email']} ({u['role']})" for u in s["users"]))


def main() -> None:
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    try:
        if cmd == "export":
            sys.stdout.buffer.write(bk.create_backup(_password()))
            sys.stdout.buffer.flush()
        elif cmd == "inspect":
            payload = bk.decrypt(sys.stdin.buffer.read(bk.MAX_FILE_BYTES + 1), _password())
            _print_summary(bk.summarize(payload))
        elif cmd == "restore":
            restored = bk.restore_backup(sys.stdin.buffer.read(bk.MAX_FILE_BYTES + 1), _password())
            for table, n in restored.items():
                print(f"  restored {table:<20} {n:>5} rows")
        else:
            sys.exit(f"usage: {sys.argv[0]} export|inspect|restore")
    except bk.BackupError as e:
        sys.exit(f"Error: {e}")


if __name__ == "__main__":
    main()
