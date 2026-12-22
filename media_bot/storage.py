"""Host systemd entrypoint for ``python -m media_bot.storage --check [--download]``."""
from .core.storage import RESERVE_BYTES, StorageError, check, main

if __name__ == '__main__':
    main()
