"""Host CLI entrypoint for ``python -m media_bot.admin_auth``."""
from .web.auth import _verifier, hash_password, main, verify

if __name__ == '__main__':
    main()
